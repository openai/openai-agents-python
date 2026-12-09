from __future__ import annotations

import asyncio
import inspect
import json
import os
import sys
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import aclosing, nullcontext
from copy import deepcopy
from dataclasses import dataclass, field, replace
from importlib import import_module
from pathlib import Path
from types import EllipsisType, ModuleType
from typing import TYPE_CHECKING, Any, Protocol, cast

from typing_extensions import deprecated as _deprecated

from openai_agents.codex.approvals import ApprovalHandler, ApprovalRequest, _approve
from openai_agents.codex.audio import WavInput
from openai_agents.codex.chat_completions import ChatCompletionsProvider
from openai_agents.codex.environment import Environment, LocalEnvironment, _resolve_environment
from openai_agents.codex.errors import (
    _DEFAULT_MAX_TURNS,
    EngineError,
    MaxTurnsExceeded,
    RunError,
    ToolError,
    _error_info,
    _validate_max_turns,
)
from openai_agents.codex.events import (
    ItemCompleted,
    ItemStarted,
    ResponseCompleted,
    RunEvent,
    TurnStarted,
    _drain,
    _parse_event,
    _turn_input,
)
from openai_agents.codex.hooks import RunHooks, ToolInvocation, _hook_config, _mcp_hook_servers
from openai_agents.codex.input_guardrail import UserInputGuardrail
from openai_agents.codex.items import MessageItem, RunItem
from openai_agents.codex.provider import (
    CallbackProvider,
    ChatGPTProvider,
    ResponsesProvider,
    _provider,
)
from openai_agents.codex.result import ConversationState, RunResult
from openai_agents.codex.sandbox import Sandbox
from openai_agents.codex.skills import _has_skill_settings, _skill_options
from openai_agents.codex.store import ConversationStore, _lock_conversation
from openai_agents.codex.stream import _next_turn_event, _turn_stream
from openai_agents.codex.tool import (
    FunctionTool,
    WebSearchTool,
    _BeforeCall,
    _InvalidToolArguments,
    _MCPHandler,
    _MCPResultTool,
    _MCPReviewRevoked,
    _with_numeric_tuple_items,
)
from openai_agents.codex.usage import TokenUsage, Usage
from openai_agents.codex.version import __version__

if TYPE_CHECKING:
    from openai_agents.codex._filtered_requests import _FilteredRequests
    from openai_agents.codex.agent import Agent


class _NativeEngine(Protocol):
    def send(self, message: str) -> None: ...
    def receive(self) -> Awaitable[str]: ...
    def close(self) -> Awaitable[None]: ...
    def steer(self, text: str, turn_id: str) -> Awaitable[bool]: ...
    def review_mcp(self, request: str) -> Awaitable[bool]: ...


def _native() -> ModuleType:
    try:
        return import_module("openai_agents.codex._native")
    except ImportError as exc:
        raise EngineError(
            "Could not load Codex. Reinstall the openai-agents preview wheel for your platform."
        ) from exc


def codex_version() -> str:
    """Return the Codex version linked into this SDK."""
    return str(_native().codex_version)


class _Interrupted(RunError):
    def __init__(self, state: ConversationState | None) -> None:
        message = "Turn interrupted" if state is not None else "Handoff interrupted"
        super().__init__(message, code="turn_aborted")
        self.state = state


@dataclass
class _Callbacks:
    functions: dict[str, FunctionTool]
    approve: ApprovalHandler | None
    agent: Agent
    handoffs: dict[str, Agent]
    environment: Environment
    default_provider: ResponsesProvider | CallbackProvider | ChatGPTProvider | None
    input_guardrail: UserInputGuardrail | None
    mcp_reviews: dict[str, _MCPHandler] = field(default_factory=dict)
    audio_input: bool = False
    codex_home: str | None = None


class _TurnControl:
    """Dispatch callbacks while continuing to read requests and cancellations."""

    def __init__(self, hooks: RunHooks | None = None, context: Any = None) -> None:
        self._hooks = hooks
        self._context = context
        self.stopping = False
        self._stop_after_step = False
        self._engine: _NativeEngine | None = None
        self._request_id: int | None = None
        self.failure: BaseException | None = None
        self._pending: dict[str, asyncio.Task[Any]] = {}
        self._steering = 0
        self._stale_reviews: set[str] = set()
        self._tasks: set[asyncio.Task[None]] = set()
        self._tool_slots: dict[str, asyncio.Semaphore] = {}
        self.pending_approval: (
            Callable[[ApprovalRequest, FunctionTool, dict[str, Any]], Awaitable[None]] | None
        ) = None
        self.checkpoint: (
            Callable[[ApprovalRequest, dict[str, Any], dict[str, Any] | None], Awaitable[None]]
            | None
        ) = None

    def bind(self, engine: _NativeEngine, request_id: int) -> None:
        self._engine = engine
        self._request_id = request_id
        if self.stopping:
            self._send_interrupt()
        elif self._stop_after_step:
            self.stop_after_step()

    def stop_after_step(self) -> None:
        self._stop_after_step = True
        if self._engine is not None and not self.stopping:
            _write(
                self._engine,
                {"method": "stop_after_step", "params": {"request_id": self._request_id}},
            )

    def interrupt(self) -> None:
        if self.stopping:
            return
        self.stopping = True
        for key in list(self._pending):
            self.cancel(key)
        if self._engine is not None:
            self._send_interrupt()

    def _send_interrupt(self) -> None:
        assert self._engine is not None
        # The run reply acknowledges the stop. There is no second reader.
        _write(self._engine, {"method": "interrupt", "params": {"request_id": self._request_id}})

    async def steer(self, text: str, turn_id: str) -> bool:
        if self.stopping or self._engine is None:
            return False
        # A correction can arrive during review, a tool hook or a transport wait.
        # Revoke outstanding decisions before yielding, even if the caller cancels.
        self._stale_reviews.update(self._pending)
        self._steering += 1
        try:
            return await self._engine.steer(text, turn_id)
        except RuntimeError as error:
            raise EngineError("Could not submit correction") from error
        finally:
            self._steering -= 1

    def cancel(self, key: str) -> None:
        task = self._pending.pop(key, None)
        if task is not None:
            task.cancel()

    def in_callback(self) -> bool:
        """A callback interrupting its own turn must not wait for itself."""
        return asyncio.current_task() in self._tasks

    def _fail(self, key: str, error: BaseException) -> None:
        if self._pending.pop(key, None) is not None:
            self.failure = error
            self.interrupt()

    async def finish(self) -> None:
        for key in list(self._pending):
            self.cancel(key)
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tool_slots.clear()
        # A failed turn can close the native session before Python finishes forwarding its error.
        self._engine = None

    def dispatch(self, callbacks: _Callbacks, reply: dict[str, Any], limit: int | None) -> None:
        if self.stopping:
            return
        key = reply["id"]
        request = ApprovalRequest(**reply["params"])
        if (
            limit is not None
            and request.kind == "function_tool"
            and request.thread_id not in self._tool_slots
        ):
            self._tool_slots[request.thread_id] = asyncio.Semaphore(limit)
        if self._steering:
            self._stale_reviews.add(key)
        task = asyncio.create_task(self._respond(key, callbacks, request))
        self._pending[key] = task
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def resume_approval(
        self, callbacks: _Callbacks, request: ApprovalRequest, approval_current: Callable[[], bool]
    ) -> dict[str, Any]:
        async def invoke() -> dict[str, Any]:
            # Register before invoking callbacks, including under eager task factories.
            await asyncio.sleep(0)
            return await self._invoke(
                "resume", callbacks, request, approval_current=approval_current
            )

        task = asyncio.create_task(invoke())
        self._pending["resume"] = task
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # Revoke dispatch authority before cancelling application code, which
            # can catch cancellation and return a late approval or result.
            self.interrupt()
            while not task.done():
                try:
                    await asyncio.shield(task)
                except (Exception, asyncio.CancelledError):
                    pass
            if not task.cancelled():
                task.exception()
            raise
        finally:
            self._pending.pop("resume", None)

    async def _respond(self, key: str, callbacks: _Callbacks, request: ApprovalRequest) -> None:
        # Even with an eager task factory, dispatch must register the task before it runs.
        await asyncio.sleep(0)
        assert self._engine is not None
        output: bool | dict[str, Any]
        try:
            if request.kind == "function_tool":
                # Waiting for a slot must not block reading cancellations or other threads.
                async with self._tool_slots.get(request.thread_id) or nullcontext():
                    output = await self._invoke(key, callbacks, request)
            else:
                output = await _approve(callbacks.approve, request)
            if key in self._pending:
                _write(self._engine, {"id": key, "result": output})
        except (Exception, asyncio.CancelledError) as error:
            self._fail(key, error)
        finally:
            self._pending.pop(key, None)
            self._stale_reviews.discard(key)

    async def _invoke(
        self,
        key: str,
        callbacks: _Callbacks,
        request: ApprovalRequest,
        *,
        approval_current: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        call = request.details
        tool = callbacks.functions.get(call["tool"])
        namespace = (
            "direct_tools"
            if tool is not None and tool.direct_only and callbacks.agent.tool_mode != "direct"
            else None
        )
        if call.get("namespace") != namespace or tool is None or tool.handler is None:
            raise EngineError(f"Unknown function tool {call['tool']!r}")

        hooks = self._hooks
        invocation: ToolInvocation | None = None

        async def start(arguments: dict[str, Any]) -> None:
            nonlocal invocation
            if hooks is not None:
                invocation = ToolInvocation(
                    name=call["tool"],
                    thread_id=request.thread_id,
                    turn_id=request.turn_id,
                    call_id=request.call_id,
                    arguments=deepcopy(arguments),
                )
                try:
                    await hooks.on_tool_start(self._context, callbacks.agent, deepcopy(invocation))
                except Exception as error:
                    # Preserve observer failures before tool policies redact errors.
                    self._fail(key, error)
                    raise
            if key not in self._pending:
                raise asyncio.CancelledError
            if self.checkpoint is not None:
                try:
                    await self.checkpoint(request, arguments, None)
                except Exception as error:
                    self._fail(key, error)
                    raise
            if key not in self._pending or self.stopping:
                raise asyncio.CancelledError

        before_call = start if hooks is not None or self.checkpoint is not None else None
        review_mcp = callbacks.mcp_reviews.get(call["tool"])
        if review_mcp is not None and key in self._stale_reviews:
            return _rejected()
        if (
            tool._has_policy
            or review_mcp is not None
            or approval_current is not None
            or (self.pending_approval is not None and tool.approval_revision is not None)
        ):
            output = await self._invoke_with_policy(
                key,
                callbacks,
                request,
                tool,
                before_call,
                approval_current=approval_current,
                review_mcp=review_mcp,
            )
        else:
            if tool.needs_approval:
                approved = await _approve(callbacks.approve, deepcopy(request))
                if not approved or key not in self._pending:
                    return _rejected()
            output = await _call_function(
                tool,
                call["arguments"],
                request.call_id,
                recover_argument_errors=not tool.needs_approval,
                before_call=before_call,
            )
        if self.checkpoint is not None and key in self._pending:
            await self.checkpoint(request, call["arguments"], output)
        if hooks is not None and invocation is not None and key in self._pending:
            await hooks.on_tool_end(
                self._context, callbacks.agent, invocation, output["contentItems"][0]["text"]
            )
        return output

    async def _review_mcp(
        self, request: ApprovalRequest, binding: _MCPHandler, arguments: dict[str, Any]
    ) -> bool:
        # Only bound, valid calls that passed the app's checks may reach Guardian.
        if self._engine is None:
            return False
        try:
            binding.validate(arguments)
            payload = json.dumps(
                {
                    "thread_id": request.thread_id,
                    "turn_id": request.turn_id,
                    "call_id": request.call_id,
                    "server": binding.server,
                    "tool": binding.tool,
                    "description": binding.description,
                    "arguments": arguments,
                },
                allow_nan=False,
            )
            if not await self._engine.review_mcp(payload):
                return False
            # A reconnect or policy change can revoke the approval while we wait.
            binding.check_connection()
            return True
        except Exception:
            # Keep provider errors and review details out of results and history.
            return False

    async def _invoke_with_policy(
        self,
        key: str,
        callbacks: _Callbacks,
        request: ApprovalRequest,
        tool: FunctionTool,
        before_call: _BeforeCall | None,
        *,
        review_mcp: _MCPHandler | None,
        approval_current: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        from openai_agents.codex._tool_policy import _apply_policy, _check_guardrail

        timeout = tool.policy_timeout if tool.policy_timeout is not None else 30.0
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout if tool._has_policy else float("inf")
        arguments = deepcopy(request.details["arguments"])
        if tool.input_transform is not None and approval_current is None:
            arguments = await _apply_policy(
                tool.input_transform,
                arguments,
                deadline=deadline,
                tool_name=tool.name,
                call_id=request.call_id,
            )
            if not isinstance(arguments, dict):
                raise ToolError(
                    "Input policy must return arguments",
                    tool_name=tool.name,
                    call_id=request.call_id,
                )
            # Neither a retained policy value nor approval-handler mutation may
            # change the arguments after their approval.
            arguments = deepcopy(arguments)
        if tool.needs_approval:
            save_approval = self.pending_approval if tool.approval_revision is not None else None
            if save_approval is not None and approval_current is None:
                await save_approval(request, tool, arguments)
            review = deepcopy(request)
            review.details["arguments"] = deepcopy(arguments)
            approved = False
            if review_mcp is not None and not tool._has_policy:
                approved = await _approve(callbacks.approve, review)
            elif callbacks.approve is not None:
                approved = await _apply_policy(
                    callbacks.approve,
                    review,
                    deadline=deadline,
                    tool_name=tool.name,
                    call_id=request.call_id,
                    pending_approval=save_approval is not None or approval_current is not None,
                )
                if not isinstance(approved, bool):
                    raise ToolError(
                        "Approval policy must return a boolean",
                        tool_name=tool.name,
                        call_id=request.call_id,
                    )
            if not approved:
                return _rejected()

        if tool.input_guardrail is not None:
            feedback = await _check_guardrail(
                tool.input_guardrail,
                deepcopy(arguments),
                phase="input",
                deadline=deadline,
                tool_name=tool.name,
                call_id=request.call_id,
            )
            if feedback is not None:
                return _rejected(feedback)

        def check() -> None:
            if review_mcp is not None and key in self._stale_reviews:
                raise _MCPReviewRevoked
            if key not in self._pending or self.stopping or loop.time() >= deadline:
                raise ToolError(
                    "Function tool policy expired", tool_name=tool.name, call_id=request.call_id
                )
            # Also runs at invocation, after the SQLite save and any wait for a worker.
            if approval_current is not None and not approval_current():
                self.failure = RunError(
                    "Pending approval bindings changed", code="approval_bindings_changed"
                )
                raise self.failure

        if review_mcp is not None:
            if key in self._stale_reviews or tool._mcp_review(True) is not review_mcp:
                return _rejected()
            check()
            try:
                approved = await asyncio.wait_for(
                    self._review_mcp(request, review_mcp, arguments),
                    timeout=deadline - loop.time() if tool._has_policy else None,
                )
            except asyncio.TimeoutError:
                return _rejected()
            if (
                not approved
                or key in self._stale_reviews
                or tool._mcp_review(True) is not review_mcp
            ):
                return _rejected()
        check()
        output = None
        cancelled = False
        try:
            output = await _call_function(
                tool, arguments, request.call_id, check=check, before_call=before_call
            )
        except _MCPReviewRevoked:
            return _rejected()
        except asyncio.CancelledError:
            cancelled = True
        except Exception:
            pass
        if cancelled:
            # Preserve cancellation without leaking a handler's message or exception chain.
            raise asyncio.CancelledError
        if output is None:
            if approval_current is not None and self.failure is not None:
                # Resume has no native turn reader to report a failed pre-dispatch check.
                raise self.failure
            # Handler failures can include data that an output policy would have
            # removed. Raise outside the handler's exception context.
            raise ToolError("Function tool failed", tool_name=tool.name, call_id=request.call_id)
        output_deadline = loop.time() + timeout
        if tool.output_transform is not None:
            text = await _apply_policy(
                tool.output_transform,
                output["contentItems"][0].pop("text"),
                deadline=output_deadline,
                tool_name=tool.name,
                call_id=request.call_id,
            )
            if not isinstance(text, str):
                del text  # An invalid return value may still contain the unfiltered output.
                raise ToolError(
                    "Output policy must return text", tool_name=tool.name, call_id=request.call_id
                )
            output["contentItems"][0]["text"] = text
            del text
        if tool.output_guardrail is not None:
            text = output["contentItems"][0].pop("text")
            try:
                feedback = await _check_guardrail(
                    tool.output_guardrail,
                    text,
                    phase="output",
                    deadline=output_deadline,
                    tool_name=tool.name,
                    call_id=request.call_id,
                )
                # PostToolUse runs only for completed calls. Keep the handler's
                # success status and publish only the text the guardrail allows.
                output["contentItems"][0]["text"] = text if feedback is None else feedback
            finally:
                del text
        return output


def _resolve_codex_home(home: str | os.PathLike[str]) -> str:
    directory = Path(home).resolve()
    if not os.fspath(home) or not directory.is_dir():
        raise ValueError("codex_home must be an existing directory")
    return str(directory)


def _rejected(message: str = "Rejected by application") -> dict[str, Any]:
    return {"success": False, "contentItems": [{"type": "inputText", "text": message}]}


@_deprecated("Use agent.run(), agent.stream(), or agent.session().", category=None)
class Engine:
    """Deprecated. Use `agent.run()` or `agent.stream()` for one turn.

    Use `agent.session()` for a live conversation and `openai_agents.codex.codex_version()`
    to check the embedded runtime version.
    """

    def __init__(self) -> None:
        self.codex_version: str | None = None
        self._native: _NativeEngine | None = None
        self._filter: _FilteredRequests | None = None
        self._request_id = 0
        self._busy = False

    async def __aenter__(self) -> Engine:
        if self._native is not None or self._busy:
            raise EngineError("Engine is already open")
        native = _native()
        try:
            executable = import_module("codex_cli_bin").bundled_codex_path()
            self._native = native.Engine(executable)
        except (ImportError, OSError, RuntimeError) as exc:
            raise EngineError(f"Codex startup failed: {exc}") from exc
        self.codex_version = native.codex_version
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self._close()

    async def _close(self) -> None:
        native, self._native = self._native, None
        if native is not None:
            try:
                await native.close()
            except RuntimeError as exc:
                raise EngineError(f"Codex shutdown failed: {exc}") from exc
            finally:
                if self._filter is not None:
                    await self._filter.close()
                    self._filter = None

    async def run(
        self,
        agent: Agent,
        input: str | WavInput | None = None,
        *,
        max_turns: int | None = _DEFAULT_MAX_TURNS,
        text: str | None = None,
        environment: Environment | EllipsisType = ...,
        workspace: str | os.PathLike[str] | None = None,
        sandbox: Sandbox | None = None,
        state: ConversationState | None = None,
        store: ConversationStore | None = None,
        conversation_id: str | None = None,
        provider: ResponsesProvider | CallbackProvider | ChatGPTProvider | None = None,
        codex_home: str | os.PathLike[str] | None = None,
    ) -> RunResult:
        """Deprecated. Use `await agent.run(prompt)` and see `Agent.run` for keyword migrations."""
        prompt = _turn_input(input, text)
        return await _drain(
            self.stream(
                agent,
                prompt,
                max_turns=max_turns,
                environment=environment,
                workspace=workspace,
                sandbox=sandbox,
                state=state,
                store=store,
                conversation_id=conversation_id,
                provider=provider,
                codex_home=codex_home,
            )
        )

    @_turn_stream
    async def stream(
        self,
        agent: Agent,
        input: str | WavInput | None = None,
        *,
        max_turns: int | None = _DEFAULT_MAX_TURNS,
        text: str | None = None,
        environment: Environment | EllipsisType = ...,
        workspace: str | os.PathLike[str] | None = None,
        sandbox: Sandbox | None = None,
        state: ConversationState | None = None,
        store: ConversationStore | None = None,
        conversation_id: str | None = None,
        provider: ResponsesProvider | CallbackProvider | ChatGPTProvider | None = None,
        codex_home: str | os.PathLike[str] | None = None,
    ) -> AsyncGenerator[RunEvent, None]:
        """Deprecated. Use `agent.stream(prompt)` and see `Agent.stream` for keyword migrations.

        Closing this stream early shuts down the engine.
        """
        prompt = _turn_input(input, text)
        if self._busy:
            raise EngineError("Engine is already busy")
        if agent.output_type is not None and agent.output_type is not str:
            raise ValueError("Use Agent.run() or Agent.stream() for structured answers.")
        _validate_max_turns(max_turns)
        self._busy = True
        result = None
        try:
            async with _lock_conversation(store, conversation_id, state) as conversation:
                target = _resolve_environment(environment, workspace, sandbox)
                callbacks, _ = await self._open_session(
                    agent,
                    target,
                    conversation.state,
                    provider=_provider(provider),
                    codex_home=codex_home,
                )
                async with aclosing(
                    self._stream_turn(prompt, callbacks, max_turns=max_turns)
                ) as events:
                    while True:
                        event = await _next_turn_event(events)
                        if isinstance(event, (RunResult, RunError)):
                            result = event
                            break
                        yield event
                await self._request("close", {})
                conversation.state = result.state
                if conversation_id is not None and result.state is not None:
                    result.state["session_id"] = conversation_id
        except Exception as error:
            if isinstance(result, RunError):
                raise error from result
            raise
        finally:
            if self._filter is not None:
                await self._filter.close()
                self._filter = None
            self._busy = False
        if isinstance(result, RunError):
            raise result
        yield result

    async def _open_session(
        self,
        agent: Agent,
        environment: Environment | EllipsisType,
        state: ConversationState | None,
        *,
        save_settings: bool = False,
        input_guardrail: UserInputGuardrail | None = None,
        output_guarded: bool = False,
        provider: ResponsesProvider | CallbackProvider | ChatGPTProvider | None = None,
        codex_home: str | os.PathLike[str] | None = None,
        handoff: bool = False,
    ) -> tuple[_Callbacks, ConversationState | None]:
        recovery_state = state if state is not None and "sdk_recovery" in state else None
        if state is not None:
            from openai_agents.codex._recovery import restore

            state = restore(state)
        # Keep omission distinct from explicit None until resume checks have run.
        if environment is ...:
            environment = None
        self._function_limit = agent._function_limit(default=1)
        default_provider = provider
        provider = _provider(agent.provider) if agent.provider is not None else provider
        chatgpt = isinstance(provider, ChatGPTProvider)
        _check_chatgpt_provider(
            agent, environment, self._filter is not None, provider, default_provider
        )
        # Keep the binding checks and native registration on the same immutable hooks across awaits.
        launch = replace(agent, hooks=list(agent.hooks))
        params, functions = _prepare_session(launch, environment, state)
        if chatgpt:
            params["chatgpt_login"] = True
        audio_input = isinstance(provider, ChatCompletionsProvider)
        if audio_input:
            params["audio_input"] = True
        targets = _add_handoffs(agent, params)
        has_agent_providers = _has_agent_provider(agent)
        controls = isinstance(provider, ResponsesProvider) and provider._has_request_controls
        if isinstance(provider, ResponsesProvider) and (provider.standard_responses or controls):
            params["standard_responses"] = True
        if self._filter is None and (
            isinstance(provider, CallbackProvider) or has_agent_providers or controls
        ):
            from openai_agents.codex._filtered_requests import _FilteredRequests

            assert not isinstance(provider, ChatGPTProvider)
            self._filter = await _FilteredRequests.open(None, provider)
        if codex_home is not None:
            codex_home = await asyncio.to_thread(_resolve_codex_home, codex_home)
            params["codex_home"] = codex_home
        if isinstance(provider, ResponsesProvider):
            params["provider"] = {"base_url": provider.base_url, "api_key": provider.api_key}
        if provider is not None or codex_home is not None:
            from openai_agents.codex.agent import _AgentToolHandler

            for name, tool in functions.items():
                if isinstance(tool.handler, _AgentToolHandler):
                    # Keep the reusable tool and its policies independent of any one session.
                    bound = tool.handler.bind(provider, codex_home)
                    functions[name] = replace(tool, handler=bound._handler_for_call(None))
        if self._filter is not None:
            assert not isinstance(provider, ChatGPTProvider)
            params["provider"] = self._filter.connection_for(provider)
        self._settings = None
        if state is not None:
            if "_step_context" in state:
                from openai_agents.experimental._step_context import expand_context

                state = ConversationState(await expand_context(self, params))
                params["state"] = state
            from openai_agents.codex._settings import _reject_stored_provider

            saved = state.get("sdk_settings")
            _reject_stored_provider(saved)
            saved_version = saved.get("version") if isinstance(saved, dict) else None
            protected_versions = (2, 3, 4, 5, 6, 7, 8, 11, 12, 13)
            protected = saved_version in protected_versions
            binding_snapshot = isinstance(saved, dict) and (
                "required_subagent_roles" in saved
                or "needs_output_type" in saved
                or "required_blocking_hooks" in saved
            )
            if protected or binding_snapshot or state.get("version") in protected_versions:
                from openai_agents.codex._settings import SessionSettings

                if not protected or state.get("version") != saved_version:
                    raise RunError("Invalid policy snapshot", code="invalid_state")
                settings = SessionSettings.read(saved)
                if (
                    settings.version == 6 or settings.needs_input_guardrail
                ) and input_guardrail is None:
                    raise RunError(
                        "Supply input_guardrail= to resume this session",
                        code="session_bindings_required",
                    )
                if (
                    settings.version == 5 or settings.needs_output_guardrail
                ) and not output_guarded:
                    raise RunError(
                        "Supply output_guardrail= to resume this session",
                        code="session_bindings_required",
                    )
                if settings.version == 2 and not settings.tool_policies:
                    raise RunError("Missing tool policy requirements", code="invalid_state")
                if (
                    (settings.version == 3 or settings.needs_provider)
                    and default_provider is None
                    and (settings.handoffs or agent.handoffs)
                ):
                    raise RunError(
                        "Supply provider= to resume a provider-bound session with handoffs",
                        code="session_bindings_required",
                    )
                settings.require_model_bindings(provider, codex_home)
                settings.bind(launch, interrupted=recovery_state is not None)
                # Only a binding-aware reader may unwrap this snapshot for the
                # native version-1 reader. Keep the caller's checkpoint intact.
                params["state"] = {**state, "version": 1}
        mcp_reviews = {
            name: binding
            for name, tool in functions.items()
            if (binding := tool._mcp_review(agent.guardian)) is not None
        }
        if (
            save_settings
            or mcp_reviews
            or input_guardrail is not None
            or output_guarded
            or bool(agent.subagent_roles)
            or any(hook.on_failure == "block" for hook in launch.hooks)
            or agent.output_type is not None
            or _has_skill_settings(agent)
            or provider is not None
            or has_agent_providers
            or codex_home is not None
            or (state is not None and "sdk_settings" in state)
            # A routing restriction must survive a plain result.state round trip
            # without opting that handler into policy timeouts.
            or any(t.direct_only or t._has_policy for t in functions.values())
        ):
            from openai_agents.codex._settings import settings_for

            self._settings = settings_for(
                launch,
                environment,
                provider_required=provider is not None or has_agent_providers,
                codex_home_required=codex_home is not None,
                input_guarded=input_guardrail is not None,
                output_guarded=output_guarded,
            )
        callbacks = _Callbacks(
            functions,
            agent.approval_handler,
            agent,
            targets,
            environment,
            default_provider,
            input_guardrail,
            mcp_reviews,
            audio_input=audio_input,
            codex_home=codex_home,
        )
        if self._filter is not None and self._filter.history is not None:
            params["remote_history"] = True
            # Some models otherwise add collaboration tools when local functions are present.
            params["subagents"] = False
        opened = await self._request("handoff" if handoff else "open", params)
        if not handoff:
            snapshot: dict[str, Any] = state or {}
            self._session_id = snapshot.get("session_id", opened["thread_id"])
        return callbacks, recovery_state if recovery_state is not None else state

    def _save_settings(self, state: dict[str, Any]) -> None:
        if self._settings is not None:
            state["sdk_settings"] = deepcopy(self._settings)
            # Older readers can skip sdk_settings. Their native version check
            # must reject snapshots requiring newer bindings or restrictions.
            if "sdk_recovery" in state:
                state["sdk_recovery"]["state_version"] = self._settings["version"]
                state["version"] = (
                    10
                    if any("approval" in c for c in state["sdk_recovery"]["calls"].values())
                    else 9
                )
            else:
                state["version"] = self._settings["version"]

    async def _request(self, method: str, params: dict[str, Any]) -> Any:
        try:
            native = self._start_request(method, params)
            result = self._result(await _receive(native))
            if self._filter is not None and method in ("open", "handoff"):
                self._filter.thread_id = result["thread_id"]
            return result
        except RunError:
            raise
        except BaseException:
            await self._close()
            raise

    async def _compact(self, control: _TurnControl) -> ConversationState:
        native = self._start_request("compact", {})
        control.bind(native, self._request_id)
        while True:
            reply = await _receive(native)
            # Compaction is not a user turn and does not publish model observations.
            if reply.get("method") == "model/response":
                continue
            return ConversationState(self._result(reply))

    def _start_request(self, method: str, params: dict[str, Any]) -> _NativeEngine:
        native = self._native
        if native is None:
            raise EngineError("Engine is closed. Open it with 'async with Engine()'.")
        self._request_id += 1
        _write(native, {"id": self._request_id, "method": method, "params": params})
        return native

    def _result(self, reply: dict[str, Any]) -> Any:
        if reply.get("id") != self._request_id:
            raise EngineError("Unexpected engine response ID")
        if "error" in reply:
            failure = reply["error"]
            code, details = _error_info(failure.get("data"))
            if code == "max_turns_exceeded":
                raise MaxTurnsExceeded()
            raise RunError(failure["message"], code=code, details=details)
        if "result" not in reply:
            raise EngineError("Missing engine result")
        return reply["result"]

    async def _stream_turn(
        self,
        text: str | WavInput,
        callbacks: _Callbacks,
        control: _TurnControl | None = None,
        *,
        max_turns: int | None,
        on_handoff: Callable[[_Callbacks], Awaitable[None]] | None = None,
        on_model_response: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        on_checkpoint: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        check_output: Callable[[str], Awaitable[bool | None]] | None = None,
        output_schema: dict[str, Any] | None = None,
    ) -> AsyncGenerator[RunEvent, None]:
        audio_url = None
        if isinstance(text, WavInput):
            if not callbacks.audio_input:
                raise ValueError("WAV input requires a ChatCompletionsProvider")
            audio_url = text._audio_url()
            text = text.text
        items: list[RunItem] = []
        turn_id = None
        usage = Usage(responses=[])
        finished = False
        try:
            method = "run" if check_output is None else "run_guarded"
            observe = {}
            if on_checkpoint is not None:
                observe["checkpoint_during_turn"] = True
            if self._filter is not None and (
                self._filter.observe is not None or self._filter.history is not None
            ):
                observe["observe_model_responses"] = on_model_response is not None
            params: dict[str, Any] = {"text": text, "max_turns": max_turns, **observe}
            if audio_url is not None:
                params["audio_url"] = audio_url
            if output_schema is not None:
                params["output_schema"] = output_schema
            native = self._start_request(method, params)
            if control is None:
                control = _TurnControl()
            control.bind(native, self._request_id)
            while True:
                if self._native is not native:
                    raise EngineError("Engine closed during the turn")
                reply = await _receive(native)
                if reply.get("method") == "turn/checkpoint" and on_checkpoint is not None:
                    self._save_settings(reply["params"]["state"])
                    await on_checkpoint(reply["params"])
                    del reply
                    continue
                if reply.get("method") == "model/response" and on_model_response is not None:
                    await on_model_response(reply["params"])
                    del reply
                    continue
                if reply.get("method") == "callback/request":
                    control.dispatch(callbacks, reply, self._function_limit)
                    continue
                if reply.get("method") == "callback/cancel":
                    control.cancel(reply["params"]["id"])
                    continue
                if "method" not in reply:
                    usage._subagent_tokens.extend(
                        TokenUsage(**counts) if counts is not None else None
                        for counts in reply.get("subagent_usage", ())
                    )
                    if control.failure is not None:
                        raise control.failure
                    data = self._result(reply)
                    if "handoff" not in data:
                        break
                    target = callbacks.handoffs.get(data["handoff"])
                    if target is None or turn_id is None or data["turn_id"] != turn_id:
                        raise EngineError("Unexpected handoff")
                    await control.finish()
                    if control.stopping:
                        raise _Interrupted(None)
                    callbacks, _ = await self._open_session(
                        target,
                        callbacks.environment,
                        None,
                        handoff=True,
                        save_settings=self._settings is not None,
                        input_guardrail=callbacks.input_guardrail,
                        output_guarded=check_output is not None,
                        provider=callbacks.default_provider,
                        codex_home=callbacks.codex_home,
                    )
                    if on_handoff is not None:
                        await on_handoff(callbacks)
                    if control.stopping:
                        raise _Interrupted(None)
                    native = self._start_request(method, observe)
                    control.bind(native, self._request_id)
                    continue
                event = _parse_event(reply["method"], reply["params"])
                if isinstance(event, TurnStarted):
                    turn_id = event.turn_id
                elif isinstance(event, ItemCompleted):
                    items.append(event.item)
                elif isinstance(event, ResponseCompleted):
                    usage.responses.append(event.response)
                if check_output is not None and (
                    event.type in ("text_delta", "plan_delta")
                    or isinstance(event, (ItemStarted, ItemCompleted))
                    and _assistant_text(event.item)
                ):
                    del event
                    continue
                yield event

            output_error = None
            if check_output is not None:
                await control.finish()
                output_error = await _decide_output(data, items, control, check_output)
                data.update(
                    await self._request(
                        "finish_guarded_turn",
                        {"turn_id": data["turn_id"], "accepted": "final_output" in data},
                    )
                )
            self._save_settings(data["state"])
            if self._session_id != data["state"]["thread_id"]:
                data["state"]["session_id"] = self._session_id
            if data.get("interrupted") and control.stopping:
                # An immediate stop can precede the turn/started notification.
                if turn_id is not None and turn_id != data["turn_id"]:
                    raise EngineError("Unexpected interrupted turn")
                turn_id = data["turn_id"]
                raise _Interrupted(ConversationState(data["state"]))
            if turn_id is None or data["turn_id"] != turn_id:
                raise EngineError("Unexpected completed turn")
            counts = data["thread_usage"]
            usage = replace(
                usage,
                thread=TokenUsage(**counts) if counts is not None else None,
                model_context_window=data["model_context_window"],
            )
            state = ConversationState(data["state"])
            if output_error is not None:
                output_error.state = state
                raise output_error
            result = _turn_result(data, items, usage, state)
            finished = True
        except RunError as failure:
            finished = control is None or control.failure is None
            failure.turn_id = turn_id
            if check_output is not None:
                items[:] = [item for item in items if not _assistant_text(item)]
            failure.new_items = items
            failure.usage = usage
            raise
        except (KeyError, TypeError, ValueError, OSError) as error:
            if control is not None and control.failure is error:
                raise
            raise EngineError(f"Engine exchange failed: {error}") from error
        finally:
            if control is not None:
                await control.finish()
                if control.stopping and self._filter is not None:
                    await self._filter.interrupt()
            if not finished:
                await self._close()
        yield result


def _assistant_text(item: RunItem) -> bool:
    return item.type == "plan" or (isinstance(item, MessageItem) and item.role == "assistant")


async def _decide_output(
    data: dict[str, Any],
    items: list[RunItem],
    control: _TurnControl,
    check: Callable[[str], Awaitable[bool | None]],
) -> RunError | None:
    if "final_output" not in data:
        return None  # The native turn was interrupted or refused.
    candidate = data.pop("final_output")
    last = next((item for item in reversed(items) if _assistant_text(item)), None)
    decision: bool | None = False
    if isinstance(candidate, str) and not (
        isinstance(last, MessageItem) and last.phase == "commentary"
    ):
        decision = await check(candidate)
    if control.stopping:
        data["interrupted"] = True
    elif decision is True:
        data["final_output"] = candidate
    elif decision is False:
        return RunError("Final output rejected", code="output_rejected")
    else:
        return RunError("Final output guardrail failed", code="output_guardrail_failed")
    return None


def _turn_result(
    data: dict[str, Any], items: list[RunItem], usage: Usage, state: ConversationState
) -> RunResult:
    if "refusal" in data:
        refusal = data["refusal"]
        if refusal["code"] != "cyber_policy":
            raise EngineError("Unexpected terminal refusal")
        error = RunError(
            refusal["message"],
            code=refusal["code"],
            details={"response_id": refusal["response_id"]},
        )
        error.turn_id = data["turn_id"]
        error.new_items = items
        error.usage = usage
        error.state = state
        raise error
    return RunResult(
        turn_id=data["turn_id"],
        final_output=None if data.get("stopped") else data["final_output"],
        stopped=data.get("stopped", False),
        new_items=items,
        usage=usage,
        state=state,
    )


def _model_parameters(tool: FunctionTool) -> dict[str, Any]:
    original = tool.parameters
    if tool._decorated_handler() is None:
        return original
    candidate = _with_numeric_tuple_items(original)
    if candidate != original and _native().tool_schema_survives_compaction(json.dumps(candidate)):
        return candidate
    return original


def _add_handoffs(agent: Agent, params: dict[str, Any]) -> dict[str, Agent]:
    if not agent.handoffs:
        return {}
    from openai_agents.classic.util._transforms import transform_string_function_style
    from openai_agents.codex.agent import Agent

    tools = params["dynamic_tools"]
    used = {
        function["name"]
        for tool in tools
        for function in (tool["tools"] if tool["type"] == "namespace" else [tool])
    }
    targets = {}
    for target in agent.handoffs:
        if (
            not isinstance(target, Agent)
            or not isinstance(target.name, str)
            or not target.name.strip()
        ):
            raise ValueError("Each handoff target must be an Agent with a name")
        if target.handoff_history == "messages" and (agent.guardian or target.guardian):
            raise ValueError("Messages-only handoffs cannot enter or leave a Guardian agent")
        if target.output_type is not None and target.output_type is not str:
            raise ValueError("Structured answers cannot cross handoffs. Use Agent.as_tool().")
        name = transform_string_function_style(
            f"transfer_to_{target.name}", warn_on_whitespace=False
        )
        if name in used or len(name) > 64:
            raise ValueError(f"Duplicate or too long handoff tool name: {name!r}")
        used.add(name)
        targets[name] = target
        tools.append(
            {
                "type": "function",
                "name": name,
                "description": f"Transfer the conversation to {target.name}.",
                "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
                "deferLoading": False,
            }
        )
    params["handoff_tools"] = list(targets)
    return targets


def _subagent_roles(agent: Agent) -> dict[str, Any]:
    from pydantic import TypeAdapter

    from openai_agents.codex.agent import SubagentRole, _read_subagent_role

    roles = {name: _read_subagent_role(role) for name, role in agent.subagent_roles.items()}
    for name, role in roles.items():
        if not name or not all(c.isascii() and (c.isalnum() or c in "_-") for c in name):
            raise ValueError("Role names must contain only ASCII letters, digits, '_' or '-'")
        if not role.description.strip():
            raise ValueError(f"Role {name!r} needs a non-empty description")
    adapter: TypeAdapter[dict[str, SubagentRole]] = TypeAdapter(dict[str, SubagentRole])
    return cast(dict[str, Any], adapter.dump_python(roles, mode="json"))


def _prepare_session(
    agent: Agent,
    environment: Environment,
    state: ConversationState | None,
) -> tuple[dict[str, Any], dict[str, FunctionTool]]:
    functions: dict[str, FunctionTool] = {}
    web_search = False
    for tool in agent.tools:
        if isinstance(tool, WebSearchTool):
            web_search = True
        elif isinstance(tool, FunctionTool):
            if tool.name in functions:
                raise ValueError(f"Duplicate function tool {tool.name!r}")
            if tool.handler is None:
                raise ValueError(f"Function tool {tool.name!r} needs a handler")
            if not agent.guardian and tool._mcp_review(False) is not None:
                raise ValueError(f"MCP tool {tool.name!r} requires Agent(guardian=True)")
            if tool.direct_only and tool.defer_loading:
                raise ValueError("direct_only cannot be combined with defer_loading")
            functions[tool.name] = tool
        else:
            raise TypeError(f"Unsupported tool: {type(tool).__name__}")

    policy = agent.approval_policy
    if policy is None:
        policy = "on-request" if agent.guardian or agent.approval_handler is not None else "never"
    if policy not in ("never", "on-request", "untrusted"):
        raise ValueError(f"Unknown approval policy {policy!r}")
    if agent.instructions_mode not in ("custom", "codex"):
        raise ValueError("instructions_mode must be 'custom' or 'codex'")
    if agent.tool_mode not in (None, "direct"):
        raise ValueError("tool_mode must be 'direct' or None")
    if agent.handoff_history not in ("all", "messages"):
        raise ValueError("handoff_history must be 'all' or 'messages'")
    limit = agent.auto_compact_token_limit
    if limit is not None and (type(limit) is not int or not 0 < limit < 2**63):
        raise ValueError("auto_compact_token_limit must be a positive 64-bit integer")
    append = agent.instructions_mode == "codex"
    cell_budget = agent.code_mode_max_output_tokens
    if cell_budget is not None and (type(cell_budget) is not int or not 0 <= cell_budget < 2**53):
        raise ValueError("code_mode_max_output_tokens must be a non-negative safe integer")
    history_budget = agent.tool_output_token_limit
    if history_budget is not None and (
        type(history_budget) is not int or not 0 <= history_budget < 2**63
    ):
        raise ValueError("tool_output_token_limit must be a non-negative 64-bit integer")
    params: dict[str, Any] = {
        "sdk_version": __version__,
        "approval_policy": policy,
        "hooks": _hook_config(agent.hooks),
        "handoff_messages_only": agent.handoff_history == "messages",
        "guardian": agent.guardian,
        "subagents": agent.subagents,
        "subagent_roles": _subagent_roles(agent),
        "model": agent.model,
        "base_instructions": None if append else agent.instructions,
        "instructions": (agent.instructions or None) if append else None,
        "load_config": agent.load_config,
        "load_user_instructions": agent.load_user_instructions,
        "skip_project_instructions": not agent.load_project_instructions,
        "reasoning_effort": agent.reasoning.effort if agent.reasoning else None,
        "reasoning_summary": agent.reasoning.summary if agent.reasoning else None,
        "auto_compact_token_limit": limit,
        "prompt_cache_key": agent.prompt_cache_key,
        "prompt_cache_ttl": agent.prompt_cache_ttl,
        "tool_mode": agent.tool_mode,
        "code_mode_max_output_tokens": cell_budget,
        "tool_output_token_limit": history_budget,
        "dynamic_tools": [
            {
                "type": "function",
                "name": f.name,
                "description": f.description,
                "inputSchema": _model_parameters(f),
                "deferLoading": f.defer_loading,
            }
            for f in functions.values()
            if not f.direct_only or agent.tool_mode == "direct"
        ],
        "web_search": web_search,
        "skill_options": _skill_options(agent),
        "state": state,
    }
    direct_tools = [
        {
            "type": "function",
            "name": f.name,
            "description": f.description,
            "inputSchema": _model_parameters(f),
            "deferLoading": False,
        }
        for f in functions.values()
        if f.direct_only and agent.tool_mode != "direct"
    ]
    if direct_tools:
        params["dynamic_tools"].append(
            {
                "type": "namespace",
                "name": "direct_tools",
                "description": "Functions callable directly outside Code Mode.",
                "tools": direct_tools,
            }
        )
    if servers := _mcp_hook_servers(agent.hooks):
        if not isinstance(environment, LocalEnvironment):
            raise RunError("MCP hooks require a LocalEnvironment", code="invalid_input")
        params["mcp_hook_servers"] = servers
    mcp_results = [f.name for f in functions.values() if isinstance(f, _MCPResultTool)]
    if mcp_results:
        params["mcp_result_tools"] = mcp_results
    if isinstance(environment, LocalEnvironment):
        params["workspace"] = str(Path(environment.workspace_directory).resolve())
        if "PostToolUse" in params["hooks"]:
            params["hook_python"] = sys.executable
    elif isinstance(environment, Sandbox):
        params["sandbox"] = environment._params()
    elif environment is not None:
        raise TypeError("Expected a LocalEnvironment, Sandbox or None")
    return params, functions


async def _receive(native: _NativeEngine) -> dict[str, Any]:
    try:
        reply = json.loads(await native.receive())
    except (RuntimeError, ValueError) as exc:
        raise EngineError("Cannot read from the Codex engine") from exc
    if not isinstance(reply, dict):
        raise EngineError("Expected a JSON object from engine")
    return reply


def _write(native: _NativeEngine, message: dict[str, Any]) -> None:
    try:
        native.send(json.dumps(message, allow_nan=False))
    except (RuntimeError, TypeError, ValueError) as exc:
        raise EngineError("Cannot send to the Codex engine") from exc


async def _call_function(
    tool: FunctionTool,
    arguments: dict[str, Any],
    call_id: str,
    *,
    check: Callable[[], None] | None = None,
    recover_argument_errors: bool = False,
    before_call: _BeforeCall | None = None,
) -> dict[str, Any]:
    handler = tool._handler_for_call(
        check, recover_argument_errors=recover_argument_errors, before_call=before_call
    )
    try:
        output: str | Awaitable[str]
        output = handler(arguments)
        if inspect.isawaitable(output):
            output = await output
        if not isinstance(output, str):
            raise TypeError("Handler must return text")
    except _MCPReviewRevoked:
        raise
    except _InvalidToolArguments:
        return {
            "success": False,
            "invalidArguments": True,
            "contentItems": [
                {
                    "type": "inputText",
                    "text": (
                        f"Invalid tool arguments for {tool.name}. The tool did not run. "
                        "Check the parameter types and constraints, then try again."
                    ),
                }
            ],
        }
    except Exception as error:
        raise ToolError(
            f"Function tool {tool.name!r} failed: {error}", tool_name=tool.name, call_id=call_id
        ) from error
    return {"success": True, "contentItems": [{"type": "inputText", "text": output}]}


def _has_agent_provider(agent: Agent) -> bool:
    pending = [agent]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current.provider, (ResponsesProvider, CallbackProvider)):
            return True
        pending.extend(current.handoffs)
    return False


def _check_chatgpt_provider(
    agent: Agent,
    environment: Environment,
    filtered: bool,
    provider: ResponsesProvider | CallbackProvider | ChatGPTProvider | None,
    default_provider: ResponsesProvider | CallbackProvider | ChatGPTProvider | None,
) -> None:
    # An unbound handoff target inherits the session default. Without an
    # explicit default that would silently switch to API-key billing.
    providers = [provider]
    pending = [agent]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        providers.append(current.provider if current.provider is not None else default_provider)
        pending.extend(current.handoffs)
    if not isinstance(default_provider, ChatGPTProvider) and not any(
        isinstance(p, ChatGPTProvider) for p in providers
    ):
        return
    if (default_provider is not None and not isinstance(default_provider, ChatGPTProvider)) or any(
        not isinstance(p, ChatGPTProvider) for p in providers
    ):
        raise ValueError("ChatGPTProvider cannot be combined with other providers")
    if filtered or (environment is not None and not isinstance(environment, LocalEnvironment)):
        raise ValueError(
            "ChatGPTProvider requires local execution without model input filters, "
            "model request/response hooks, or remote history"
        )
