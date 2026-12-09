from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Coroutine
from contextlib import AbstractAsyncContextManager, aclosing, nullcontext
from copy import deepcopy
from os import PathLike
from types import EllipsisType
from typing import TYPE_CHECKING, Any, TypeVar
from uuid import uuid4

from pydantic_core import to_jsonable_python
from typing_extensions import deprecated as _deprecated

from openai_agents.codex._structured_output import OutputType, StructuredOutput
from openai_agents.codex.audio import WavInput
from openai_agents.codex.engine import Engine, _Callbacks, _Interrupted, _TurnControl
from openai_agents.codex.environment import Environment, _resolve_environment
from openai_agents.codex.errors import (
    _DEFAULT_MAX_TURNS,
    EngineError,
    RunError,
    _is_resumable_refusal,
    _validate_max_turns,
)
from openai_agents.codex.events import RunEvent, TurnStarted, _drain, _turn_input
from openai_agents.codex.hooks import ModelRequest, ModelResponse, RunHooks, ToolArgumentsDelta
from openai_agents.codex.input_guardrail import UserInputGuardrail
from openai_agents.codex.items import _parse_item
from openai_agents.codex.model_input import ModelInputFilter
from openai_agents.codex.output_guardrail import FinalOutputGuardrail
from openai_agents.codex.provider import (
    CallbackProvider,
    ChatGPTProvider,
    ResponsesProvider,
    _provider,
)
from openai_agents.codex.result import ConversationState, RunResult
from openai_agents.codex.sandbox import Sandbox
from openai_agents.codex.sqlite import _Checkpoint
from openai_agents.codex.store import (
    SessionNotFound,
    SessionStorage,
    StoredConversation,
    _validate_id,
)
from openai_agents.codex.stream import _turn_stream
from openai_agents.codex.usage import TokenUsage

if TYPE_CHECKING:
    from openai_agents.codex._remote_history import RemoteHistory
    from openai_agents.codex.agent import Agent
    from openai_agents.codex.approvals import ApprovalRequest
    from openai_agents.codex.tool import FunctionTool


_T = TypeVar("_T")


async def _check_text_guardrail(
    check: UserInputGuardrail | FinalOutputGuardrail, text: str
) -> bool | None:
    from openai_agents.codex._tool_policy import _start_policy

    task = _start_policy(check, text)
    if task is None:
        return None
    try:
        ok, decision = await asyncio.shield(task)
        return decision if ok and type(decision) is bool else None
    finally:
        task.cancel()


class _Turn:
    def __init__(self, max_turns: int | None, hooks: RunHooks | None, context: Any) -> None:
        self.id: str | None = None
        self.max_turns = max_turns
        self.control = _TurnControl(hooks, context)
        self.events: asyncio.Queue[RunEvent | BaseException] = asyncio.Queue()
        self.advance = asyncio.Event()
        self.reader: asyncio.Task[BaseException | None]
        self.observer: asyncio.Task[Any] | None = None
        self.record: _Checkpoint | None = None
        self.progress: ConversationState | None = None
        self.progress_lock = asyncio.Lock()
        self.model_attempts: dict[str, tuple[Agent, str, str, str]] = {}
        self.guarded_observations: list[tuple[Agent, ModelRequest | ModelResponse]] = []
        self.output: StructuredOutput | None = None
        self.protect_output = False

    async def observe(self, callback: Coroutine[Any, Any, _T]) -> _T | None:
        if self.control.stopping:
            callback.close()
            return None

        async def invoke() -> _T | None:
            # Register the observer before it can interrupt its own turn, even
            # if the event loop starts tasks eagerly.
            await asyncio.sleep(0)
            return None if self.control.stopping else await callback

        task = asyncio.create_task(invoke())
        self.observer = task
        try:
            return await task
        except asyncio.CancelledError:
            if not self.control.stopping:
                raise
            return None
        finally:
            callback.close()  # The task may have been cancelled before awaiting it.
            self.observer = None

    async def stop(self) -> None:
        if self.reader.done():
            return
        self.advance.set()
        self.control.interrupt()
        if self.observer is asyncio.current_task() or self.control.in_callback():
            return
        if self.observer is not None:
            self.observer.cancel()
        cancelled = False
        while not self.reader.done():
            try:
                await asyncio.shield(self.reader)
            except asyncio.CancelledError:
                # Repeated cancellation must not abandon callback or snapshot cleanup.
                cancelled = True
        if cancelled:
            raise asyncio.CancelledError
        failure = self.reader.result()
        if failure is not None:
            raise failure


class Session:
    """One live conversation. Open with `async with agent.session() as session`.

    `workspace=path` and `sandbox=box` are deprecated. Use
    `environment=LocalEnvironment(workspace_directory=path)` or `environment=box`.
    """

    def __init__(
        self,
        agent: Agent | None,
        *,
        environment: Environment | EllipsisType = ...,
        workspace: str | PathLike[str] | None = None,
        sandbox: Sandbox | None = None,
        state: ConversationState | None = None,
        storage: SessionStorage | None = None,
        session_id: str | None = None,
        hooks: RunHooks | None = None,
        context: Any = None,
        provider: ResponsesProvider | CallbackProvider | ChatGPTProvider | None = None,
        codex_home: str | PathLike[str] | None = None,
        model_input_filter: ModelInputFilter | None = None,
        input_guardrail: UserInputGuardrail | None = None,
        output_guardrail: FinalOutputGuardrail | None = None,
    ) -> None:
        if input_guardrail is not None and not callable(input_guardrail):
            raise TypeError("input_guardrail must be callable")
        self._input_guardrail = input_guardrail
        if output_guardrail is not None and not callable(output_guardrail):
            raise TypeError("output_guardrail must be callable")
        self._output_guardrail = output_guardrail
        self._agent = agent
        self._hooks = hooks
        self._observe_requests = (
            hooks is not None and type(hooks).on_model_request is not RunHooks.on_model_request
        )
        self._observe_responses = (
            hooks is not None and type(hooks).on_model_response is not RunHooks.on_model_response
        )
        self._observe_arguments = (
            hooks is not None
            and type(hooks).on_tool_arguments_delta is not RunHooks.on_tool_arguments_delta
        )
        self._context = context
        self._provider = _provider(provider)
        self._codex_home = codex_home
        if session_id is not None:
            _validate_id(session_id)
            if storage is None or state is not None:
                raise ValueError("Resume by session_id requires storage and excludes state")
        self._storage = storage
        self._resuming = session_id is not None
        self._id = session_id
        if storage is not None and session_id is None:
            self._id = f"sess_{uuid4().hex}"
        self._environment = _resolve_environment(environment, workspace, sandbox)
        self._state = ConversationState(deepcopy(state)) if state is not None else None
        self._engine = Engine()
        self._input_filter = model_input_filter
        self._remote_history: RemoteHistory | None = None
        self._callbacks: _Callbacks | None = None
        self._lifecycle = asyncio.Lock()
        self._entered = False
        self._closing: asyncio.Task[None] | None = None
        self._turn: _Turn | None = None

    def _with_remote_history(self, history: RemoteHistory | None) -> Session:
        self._remote_history = history
        return self

    @classmethod
    def resume(
        cls,
        session_id: str,
        *,
        storage: SessionStorage,
        environment: Environment | EllipsisType = ...,
        provider: ResponsesProvider | CallbackProvider | ChatGPTProvider | None = None,
        codex_home: str | PathLike[str] | None = None,
        model_input_filter: ModelInputFilter | None = None,
        input_guardrail: UserInputGuardrail | None = None,
        output_guardrail: FinalOutputGuardrail | None = None,
    ) -> Session:
        """Resume without an executor. Use agent.session() for current tools and permissions."""
        _validate_id(session_id)
        return cls(
            None,
            storage=storage,
            session_id=session_id,
            environment=environment,
            provider=provider,
            codex_home=codex_home,
            model_input_filter=model_input_filter,
            input_guardrail=input_guardrail,
            output_guardrail=output_guardrail,
        )

    def _bind(self) -> Agent:
        if self._resuming and self._state is not None and "sdk_settings" in self._state:
            from openai_agents.codex._settings import SessionSettings

            settings = SessionSettings.read(self._state["sdk_settings"])
            if self._environment is ...:
                settings.require_no_executor()
                self._environment = None
            agent = settings.bind(self._agent, interrupted="sdk_recovery" in self._state)
            if self._environment is not None and self._agent is None:
                raise RunError(
                    "Supply an agent with agent.session() to resume with an executor",
                    code="session_bindings_required",
                )
            return agent
        if self._agent is None:
            raise RunError("Supply an agent with agent.session()", code="session_bindings_required")
        if self._resuming and self._environment is ...:
            raise RunError(
                "Supply environment= to resume this session", code="session_bindings_required"
            )
        return self._agent

    async def __aenter__(self) -> Session:
        async with self._lifecycle:
            if self._entered or self._closing is not None:
                raise EngineError("A session can only be opened once")
            self._entered = True
            await self._engine.__aenter__()
            try:
                async with self._lock() as record:
                    if self._resuming:
                        if record.state is None:
                            raise SessionNotFound(self.id)
                        self._state = record.state
                    elif self._storage is not None and record.state is not None:
                        raise EngineError(f"Session {self.id!r} already exists")
                    if self._state is not None:
                        from openai_agents.codex._recovery import check

                        check(self._state)
                    agent = self._bind()
                    if isinstance(record, _Checkpoint):
                        from openai_agents.codex.tool import FunctionTool

                        if (
                            agent.tool_mode != "direct"
                            or agent.subagents is not False
                            or self._environment not in (..., None)
                            or agent.handoffs
                            or agent.guardian
                            or any(not isinstance(tool, FunctionTool) for tool in agent.tools)
                        ):
                            raise RunError(
                                "Turn checkpoints require direct local functions, subagents=False, "
                                "no executor, no Guardian and no handoffs",
                                code="unsupported_checkpoint_mode",
                            )
                    if (
                        self._input_filter is not None
                        or self._remote_history is not None
                        or self._observe_requests
                        or self._observe_responses
                        or self._observe_arguments
                    ):
                        filtered_provider = (
                            agent.provider if agent.provider is not None else self._provider
                        )
                        if isinstance(filtered_provider, ChatGPTProvider):
                            raise ValueError(
                                "ChatGPTProvider does not support model input filters, "
                                "model request/response hooks, tool argument hooks, "
                                "or remote history"
                            )
                        from openai_agents.codex._filtered_requests import _FilteredRequests

                        self._engine._filter = await _FilteredRequests.open(
                            self._input_filter,
                            filtered_provider,
                        )
                        self._engine._filter.history = self._remote_history
                        if (
                            self._observe_requests
                            or self._observe_responses
                            or self._observe_arguments
                        ):
                            self._engine._filter.observe = self._model_request
                        if self._observe_arguments:
                            self._engine._filter.observe_arguments = self._tool_arguments_delta
                    callbacks, self._state = await self._engine._open_session(
                        agent,
                        self._environment,
                        self._state,
                        save_settings=self._storage is not None,
                        provider=self._provider,
                        codex_home=self._codex_home,
                        input_guardrail=self._input_guardrail,
                        output_guarded=self._output_guardrail is not None,
                    )
                    if self._storage is not None:
                        if self._state is None:
                            self._state = ConversationState(
                                await self._engine._request("prepare", {})
                            )
                        self._state["session_id"] = self.id
                        self._engine._session_id = self.id
                    else:
                        self._id = self._engine._session_id
                    if self._state is not None:
                        new_record = self._storage is not None and not self._resuming
                        settings = self._engine._settings
                        if new_record or (settings is not None and settings["version"] != 1):
                            self._engine._save_settings(self._state)
                        record.state = self._state
                # A store may replace the checkpoint at commit, just as it can after a turn.
                if record.state is not None:
                    self._state = record.state
                self._callbacks = callbacks
            except BaseException:
                await self._engine._close()
                raise
            if self._closing is not None:
                raise EngineError("Session closed while opening")
        return self

    def _lock(self) -> AbstractAsyncContextManager[StoredConversation]:
        if self._storage is None:
            return nullcontext(StoredConversation(self._state))
        return self._storage.lock(self.id)

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    @property
    def id(self) -> str:
        """The conversation's stable ID, available from entry through shutdown."""
        if self._id is None:
            raise EngineError("Open the session to get its ID")
        return self._id

    def snapshot(self) -> ConversationState | None:
        """Copy the latest committed snapshot, including a settled policy refusal."""
        return deepcopy(self._state)

    async def compact(self) -> None:
        """Compact an open, idle session and save its replacement history.

        For a post-turn decision, inspect the result first. For example, an
        application can compact after a turn that used many tokens.

        ```python
        result = await session.run("Summarize the reports.")
        if result.usage.turn and result.usage.turn.total_tokens > 32_000:
            await session.compact()
        ```

        Failure keeps the previous snapshot. Reopen the session to continue.
        Cancellation waits for cleanup. A save already in progress can complete.
        The input filter still runs. Turn hooks and output guardrails do not run.
        """
        if self._callbacks is None or self._closing is not None:
            raise EngineError("Session is closed. Open it with 'async with agent.session()'.")
        if self._turn is not None:
            raise EngineError("Session already has an active turn")
        turn = self._turn = _Turn(None, None, self._context)
        turn.reader = asyncio.create_task(self._read_compaction(turn))
        try:
            await asyncio.shield(turn.reader)
            if not turn.events.empty():
                failure = turn.events.get_nowait()
                assert isinstance(failure, BaseException)
                raise failure
        finally:
            await turn.stop()

    async def _read_compaction(self, turn: _Turn) -> BaseException | None:
        relay = self._engine._filter
        observe = relay.observe if relay is not None else None
        observe_arguments = relay.observe_arguments if relay is not None else None
        if relay is not None:
            relay.observe = None
            relay.observe_arguments = None
        try:
            async with self._lock() as record:
                if record.state != self._state:
                    raise RunError(
                        "Stored session changed. Reopen it by ID.", code="session_changed"
                    )
                if turn.control.stopping:
                    raise RunError("Compaction interrupted", code="turn_aborted")
                state = await self._engine._compact(turn.control)
                if turn.control.stopping:
                    raise RunError("Compaction interrupted", code="turn_aborted")
                self._engine._save_settings(state)
                if state["thread_id"] != self.id:
                    state["session_id"] = self.id
                record.state = state
            self._state = record.state
            return None
        except (Exception, asyncio.CancelledError) as failure:
            self._callbacks = None
            await self._engine._close()
            turn.events.put_nowait(failure)
            return None
        finally:
            if relay is not None:
                relay.observe = observe
                relay.observe_arguments = observe_arguments
            self._turn = None

    async def run(
        self,
        input: str | WavInput | None = None,
        *,
        text: str | None = None,
        max_turns: int | None = _DEFAULT_MAX_TURNS,
        output_type: OutputType | None = None,
    ) -> RunResult:
        """Run one turn on this conversation. `output_type` works as in `Agent.run`.

        Use ``asyncio.wait_for(session.run(...), timeout=...)`` for a local deadline.
        Cancellation interrupts this turn and waits for callback and snapshot cleanup
        before propagating. If the turn started and you use an output guardrail,
        reopen the saved session. Otherwise you can continue in the same session
        after a successful interruption. Cleanup can exceed the deadline.
        No successor turn is started automatically.

        Each run starts with no model call limit unless you set `max_turns`, as in `Agent.run`.
        `text=` is deprecated. Pass the prompt positionally or use `input=`.
        """
        prompt = _turn_input(input, text)
        return await _drain(self.stream(prompt, max_turns=max_turns, output_type=output_type))

    @_turn_stream
    async def stream(
        self,
        input: str | WavInput | None = None,
        *,
        text: str | None = None,
        max_turns: int | None = _DEFAULT_MAX_TURNS,
        output_type: OutputType | None = None,
    ) -> AsyncGenerator[RunEvent, None]:
        """Yield one turn's events and final result. Closing the iterator stops that turn.

        `text=` is deprecated. Pass the prompt positionally or use `input=`.
        """
        prompt = _turn_input(input, text)
        if self._callbacks is None or self._closing is not None:
            raise EngineError("Session is closed. Open it with 'async with agent.session()'.")
        if self._turn is not None:
            raise EngineError("Session already has an active turn")
        if isinstance(prompt, WavInput):
            if self._input_guardrail is not None:
                raise ValueError("Text input guardrails cannot inspect WAV recordings")
            if not self._callbacks.audio_input:
                raise ValueError("WAV input requires a ChatCompletionsProvider")
        elif not isinstance(prompt, str) or not prompt.strip():
            raise RunError("Turn input is required", code="invalid_input")
        _validate_max_turns(max_turns)
        turn = _Turn(max_turns, self._hooks, self._context)
        declaration = self._callbacks.agent.output_type if output_type is None else output_type
        if declaration is not None and declaration is not str:
            if self._callbacks.handoffs:
                raise ValueError("Structured answers cannot cross handoffs. Use Agent.as_tool().")
            turn.output = StructuredOutput(declaration)
        turn.protect_output = self._output_guardrail is not None or turn.output is not None
        if self._observe_arguments and turn.protect_output:
            raise ValueError("Live tool argument hooks cannot observe guarded or structured output")
        self._turn = turn
        turn.reader = asyncio.create_task(self._read_turn(turn, prompt, self._callbacks))
        try:
            while True:
                event = await turn.events.get()
                if isinstance(event, BaseException):
                    raise event
                yield event
                if isinstance(event, RunResult):
                    return
                turn.advance.set()
        finally:
            await turn.stop()

    async def _read_turn(
        self, turn: _Turn, text: str | WavInput, callbacks: _Callbacks
    ) -> BaseException | None:
        outcome: RunResult | RunError | None = None
        try:
            if callbacks.input_guardrail is not None:
                assert isinstance(text, str)
                # Reserve the session while checking, but don't submit a turn or
                # write a checkpoint. An accepted prompt still needs the lock below.
                decision = await turn.observe(
                    _check_text_guardrail(callbacks.input_guardrail, text)
                )
                if turn.control.stopping or decision is not True:
                    if turn.control.stopping:
                        error = RunError("Turn interrupted", code="turn_aborted")
                    elif decision is False:
                        error = RunError("User input rejected", code="input_rejected")
                    else:
                        error = RunError("Input guardrail failed", code="input_guardrail_failed")
                    error.state = self.snapshot()
                    turn.events.put_nowait(error)
                    return None
            async with self._lock() as record:
                if record.state != self._state:
                    raise RunError(
                        "Stored session changed. Reopen it by ID.", code="session_changed"
                    )
                if record.state is not None:
                    from openai_agents.codex._recovery import check

                    # Unknown effects also block another turn in this session.
                    check(record.state)
                if isinstance(record, _Checkpoint):
                    turn.record = record
                    turn.control.checkpoint = self._checkpoint_tool
                    turn.control.pending_approval = self._checkpoint_approval
                try:
                    outcome = await self._forward(turn, text, callbacks)
                except RunError as stopped:
                    if not isinstance(stopped, _Interrupted) and not _is_resumable_refusal(stopped):
                        raise
                    outcome = stopped
                if isinstance(outcome, _Interrupted) and outcome.state is None:
                    # A suspended transfer has no portable checkpoint. Keep the last
                    # committed state and close without submitting a target request.
                    self._callbacks = None
                    await self._engine._close()
                else:
                    from openai_agents.codex._recovery import has_unknown

                    if turn.progress is not None and (
                        isinstance(outcome, _Interrupted) or has_unknown(turn.progress)
                    ):
                        record.state = deepcopy(turn.progress)
                        outcome.state = deepcopy(turn.progress)
                    else:
                        record.state = deepcopy(outcome.state)
            self._state = record.state
            if turn.protect_output and isinstance(outcome, RunError):
                # The native thread can still contain messages omitted from the snapshot.
                self._callbacks = None
                await self._engine._close()
            elif turn.record is not None and isinstance(outcome, _Interrupted):
                # Reopen to restore receipts saved just before callback cancellation.
                self._callbacks = None
                await self._engine._close()
            if (
                self._hooks is not None
                and isinstance(outcome, RunResult)
                and outcome.output_text is not None
            ):
                assert self._callbacks is not None
                for agent, observation in turn.guarded_observations:
                    if isinstance(observation, ModelRequest):
                        await turn.observe(
                            self._hooks.on_model_request(self._context, agent, observation)
                        )
                    else:
                        await turn.observe(
                            self._hooks.on_model_response(self._context, agent, observation)
                        )
                await turn.observe(
                    self._hooks.on_final_output(
                        self._context, self._callbacks.agent, outcome.output_text
                    )
                )
            turn.events.put_nowait(outcome)
            return None
        except (Exception, asyncio.CancelledError) as failure:
            if (
                isinstance(outcome, RunError)
                and _is_resumable_refusal(outcome)
                and isinstance(failure, Exception)
            ):
                failure.__cause__ = outcome
            # The live thread may have progressed beyond the last portable snapshot.
            self._callbacks = None
            turn.events.put_nowait(failure)
            await self._engine._close()
            return failure
        finally:
            turn.output = None
            turn.guarded_observations.clear()
            turn.model_attempts.clear()
            self._turn = None

    async def _checkpoint_progress(self, data: dict[str, Any]) -> None:
        from openai_agents.codex._recovery import progress

        turn = self._turn
        assert turn is not None and turn.record is not None
        async with turn.progress_lock:
            state = progress(data["state"], data["turn_id"], turn.progress)
            state["session_id"] = self.id
            await self._save_progress(turn, state)

    async def _save_progress(self, turn: _Turn, state: ConversationState) -> None:
        assert turn.record is not None
        try:
            await turn.record.checkpoint(state)
        finally:
            # Publish a completed save even when its acknowledgment was cancelled.
            if turn.record.state == state:
                turn.progress = state
                self._state = deepcopy(state)

    async def _checkpoint_approval(
        self, request: ApprovalRequest, tool: FunctionTool, arguments: dict[str, Any]
    ) -> None:
        from openai_agents.codex._pending_approval import declaration
        from openai_agents.codex._recovery import version_for

        turn = self._turn
        assert turn is not None and turn.record is not None
        async with turn.progress_lock:
            assert turn.progress is not None
            state = ConversationState(deepcopy(turn.progress))
            calls = state["sdk_recovery"]["calls"]
            if request.call_id in calls:
                raise RunError("Repeated tool call identity", code="invalid_state")
            reviewed = deepcopy(request.details)
            original_arguments = reviewed["arguments"]
            reviewed["arguments"] = to_jsonable_python(arguments)
            calls[request.call_id] = {
                "name": tool.name,
                "arguments": reviewed["arguments"],
                "approval": {
                    "declaration": declaration(tool, arguments),
                    "request": reviewed,
                    "original_arguments": original_arguments,
                },
            }
            state["version"] = version_for(calls)
            await self._save_progress(turn, state)

    async def _checkpoint_tool(
        self, request: ApprovalRequest, arguments: dict[str, Any], output: dict[str, Any] | None
    ) -> None:
        from openai_agents.codex._recovery import _read, version_for

        turn = self._turn
        assert turn is not None and turn.record is not None
        async with turn.progress_lock:
            assert turn.progress is not None
            state = ConversationState(deepcopy(turn.progress))
            recovery = _read(state)
            assert recovery is not None and recovery["turn_id"] == request.turn_id
            if output is None:
                pending = recovery["calls"].get(request.call_id)
                if pending is not None:
                    from openai_agents.codex._pending_approval import declaration

                    assert self._callbacks is not None
                    tool = self._callbacks.functions[request.details["tool"]]
                    if (
                        "approval" not in pending
                        or declaration(tool, arguments) != pending["approval"]["declaration"]
                        or to_jsonable_python(arguments) != pending["arguments"]
                    ):
                        raise RunError(
                            "Pending approval bindings changed", code="approval_bindings_changed"
                        )
                    del pending["approval"]
                else:
                    recovery["calls"][request.call_id] = {
                        "name": request.details["tool"],
                        "arguments": to_jsonable_python(arguments),
                    }
            elif request.call_id in recovery["calls"]:
                recovery["calls"][request.call_id].pop("approval", None)
                recovery["calls"][request.call_id]["output"] = deepcopy(output)
            else:
                return  # Approval or validation rejected the call before dispatch.
            state["version"] = version_for(recovery["calls"])
            await self._save_progress(turn, state)

    async def _model_request(self, generation: str, request: ModelRequest) -> None:
        turn = self._turn
        assert turn is not None and self._callbacks is not None and self._hooks is not None
        if turn.control.stopping:
            raise asyncio.CancelledError
        agent = self._callbacks.agent
        if self._observe_responses:
            # Only the last HTTP attempt for a generation can complete. Never
            # retain the prompt just to identify the response.
            turn.model_attempts[generation] = (
                agent,
                request.request_id,
                request.thread_id,
                request.turn_id,
            )
        if self._observe_requests:
            request = deepcopy(request)
            if turn.protect_output:
                turn.guarded_observations.append((agent, request))
                return
            try:
                # The relay cancels this callback if the engine closes the request.
                await self._hooks.on_model_request(self._context, agent, request)
            except Exception as error:
                turn.control.failure = error
                turn.control.interrupt()
            if turn.control.stopping:
                raise asyncio.CancelledError

    async def _tool_arguments_delta(self, event: ToolArgumentsDelta) -> None:
        turn = self._turn
        assert turn is not None and self._callbacks is not None and self._hooks is not None
        if turn.control.stopping:
            raise asyncio.CancelledError
        # Only application functions are public. Native and namespaced internal
        # tools can also produce function-call events in the provider stream.
        tool = self._callbacks.functions.get(event.name)
        allowed_namespaces = (
            ("direct_tools",)
            if getattr(tool, "direct_only", False) is True
            and self._callbacks.agent.tool_mode != "direct"
            else (None, "functions")
        )
        if tool is None or event.namespace not in allowed_namespaces:
            return
        try:
            await self._hooks.on_tool_arguments_delta(self._context, self._callbacks.agent, event)
        except Exception as error:
            turn.control.failure = error
            turn.control.interrupt()
        if turn.control.stopping:
            raise asyncio.CancelledError

    async def _model_response(self, data: dict[str, Any]) -> None:
        turn = self._turn
        assert turn is not None and self._hooks is not None
        if turn.control.stopping:
            return
        agent, request_id, thread_id, turn_id = turn.model_attempts.pop(data["generation"])
        counts = data["token_usage"]
        response = ModelResponse(
            request_id=request_id,
            thread_id=thread_id,
            turn_id=turn_id,
            response_id=data["response_id"],
            tokens=TokenUsage(**counts) if counts is not None else None,
            output=[_parse_item(item) for item in data["items"]],
        )
        if turn.protect_output:
            turn.guarded_observations.append((agent, response))
        else:
            try:
                await turn.observe(self._hooks.on_model_response(self._context, agent, response))
            except Exception as error:
                turn.control.failure = error
                turn.control.interrupt()
                raise

    async def _forward(self, turn: _Turn, text: str | WavInput, callbacks: _Callbacks) -> RunResult:
        async def activate(next_callbacks: _Callbacks) -> None:
            previous = self._callbacks
            self._callbacks = next_callbacks
            if self._hooks is not None:
                if previous is not None and previous is not next_callbacks:
                    await turn.observe(
                        self._hooks.on_handoff(self._context, previous.agent, next_callbacks.agent)
                    )
                await turn.observe(self._hooks.on_agent_start(self._context, next_callbacks.agent))

        async def check_output(candidate: str) -> bool | None:
            if turn.output is not None:
                if not await turn.output.matches(candidate):
                    return False
                if not await turn.observe(_check_text_guardrail(turn.output.parse, candidate)):
                    return False
            if self._output_guardrail is None:
                return True
            return await turn.observe(_check_text_guardrail(self._output_guardrail, candidate))

        await activate(callbacks)
        if self._hooks is not None and turn.control.stopping:
            state = self.snapshot()
            if state is None:
                state = ConversationState(await self._engine._request("prepare", {}))
                self._engine._save_settings(state)
            raise _Interrupted(state)
        async with aclosing(
            self._engine._stream_turn(
                text,
                callbacks,
                turn.control,
                on_handoff=activate,
                on_model_response=self._model_response if self._observe_responses else None,
                on_checkpoint=self._checkpoint_progress if turn.record is not None else None,
                max_turns=turn.max_turns,
                check_output=check_output if turn.protect_output else None,
                output_schema=turn.output.schema if turn.output is not None else None,
            )
        ) as events:
            async for event in events:
                if isinstance(event, RunResult):
                    if turn.output is not None:
                        event._structured_text = event.final_output
                        event.final_output = turn.output.value
                    return event
                if isinstance(event, TurnStarted):
                    turn.id = event.turn_id
                turn.advance.clear()
                turn.events.put_nowait(event)
                # Follow the consumer's pace until stop takes over draining events.
                if not turn.control.stopping:
                    await turn.advance.wait()
        raise EngineError("Stream ended before the result")

    async def stop_after_step(self) -> None:
        """Request a stop before the next model request, letting current tools finish.

        Returns immediately; await the run or stream result for the saved checkpoint.
        A stopped result has ``stopped=True`` and no final output. If the turn finishes
        an answer first, normal output validation applies and ``stopped`` is false.
        Idle calls do nothing. Use ``interrupt()`` to cancel active tools immediately.
        """
        if self._turn is not None:
            self._turn.control.stop_after_step()
            self._turn.advance.set()

    async def interrupt(self) -> None:
        """Stop the active turn and wait until its snapshot is ready. Idle calls do nothing."""
        if self._turn is not None:
            if self._engine._filter is not None and self._engine._filter.interrupt_from_filter():
                # The turn waits for this callback to finish during cleanup.
                self._turn.advance.set()
                self._turn.control.interrupt()
                return
            await self._turn.stop()

    @property
    def active_turn_id(self) -> str | None:
        """The running turn's ID after it starts, or None while idle or starting."""
        return self._turn.id if self._turn is not None else None

    async def steer(self, input: str, *, turn_id: str) -> None:
        """Check and submit a correction to this exact active turn.

        Return when Codex accepts the correction. To confirm it reached history,
        wait for the turn to finish and inspect its state or ``snapshot()``.
        The input guardrail checks this text separately. Stale or idle IDs raise a
        ``RunError`` with code ``stale_turn`` without starting another turn.
        Cancellation before submission prevents steering. Codex may accept a
        correction submitted before cancellation. Inspect the settled checkpoint before retrying.
        """
        if not isinstance(input, str) or not input.strip():
            raise RunError("Correction text is required", code="invalid_input")
        if not isinstance(turn_id, str) or not turn_id.strip():
            raise RunError("An active turn ID is required", code="invalid_input")
        turn = self._turn
        if turn is None or turn.id != turn_id or turn.control.stopping or self._closing is not None:
            raise RunError("The target turn is no longer active", code="stale_turn")
        if self._input_guardrail is not None:
            decision = await _check_text_guardrail(self._input_guardrail, input)
            if decision is not True:
                code = "input_rejected" if decision is False else "input_guardrail_failed"
                raise RunError("Correction input rejected", code=code)
        if self._turn is not turn or turn.control.stopping or self._closing is not None:
            raise RunError("The target turn is no longer active", code="stale_turn")
        if not await turn.control.steer(input, turn_id):
            raise RunError("The target turn is no longer active", code="stale_turn")

    @_deprecated("Use await session.interrupt().", category=None)
    async def cancel(self) -> None:
        """Deprecated. Call `await session.interrupt()` to stop the turn and await its snapshot."""
        await self.interrupt()

    async def close(self) -> None:
        """Stop active work and shut down the session. Safe to call more than once."""
        if self._closing is None:
            self._closing = asyncio.create_task(self._shutdown())
        await asyncio.shield(self._closing)

    async def _shutdown(self) -> None:
        async with self._lifecycle:
            try:
                await self.interrupt()
                if self._callbacks is not None:
                    await self._engine._request("close", {})
            finally:
                self._callbacks = None
                await self._engine._close()
