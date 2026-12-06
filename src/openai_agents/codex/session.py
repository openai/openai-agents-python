from __future__ import annotations

import asyncio
import inspect
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, aclosing, nullcontext
from copy import deepcopy
from os import PathLike
from types import EllipsisType
from typing import TYPE_CHECKING
from uuid import uuid4

from typing_extensions import deprecated as _deprecated

from openai_agents.codex.engine import Engine, _Callbacks, _Interrupted, _TurnControl
from openai_agents.codex.environment import Environment, _resolve_environment
from openai_agents.codex.errors import EngineError, RunError, _is_resumable_refusal
from openai_agents.codex.events import RunEvent, _drain, _turn_input
from openai_agents.codex.items import ContextCompactionItem
from openai_agents.codex.provider import ModelProvider, _provider
from openai_agents.codex.result import ConversationState, RunResult
from openai_agents.codex.sandbox import Sandbox
from openai_agents.codex.store import (
    SessionNotFound,
    SessionStorage,
    StoredConversation,
    _validate_id,
)
from openai_agents.codex.stream import _turn_stream
from openai_agents.codex.usage import Usage

if TYPE_CHECKING:
    from openai_agents.codex.agent import Agent


class _Turn:
    def __init__(self) -> None:
        self.control = _TurnControl()
        self.events: asyncio.Queue[RunEvent | BaseException] = asyncio.Queue()
        self.advance = asyncio.Event()
        self.reader: asyncio.Task[BaseException | None]
        self.decision: asyncio.Task[bool] | None = None
        self.observed_compaction: RunResult | None = None
        self.post_turn_outcome: RunResult | BaseException | None = None

    async def stop(self) -> None:
        if self.reader.done():
            return
        self.advance.set()
        self.control.interrupt()
        if self.decision is not None:
            self.decision.cancel()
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
        provider: ModelProvider | None = None,
    ) -> None:
        self._agent = agent
        self._provider = _provider(provider)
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
        self._callbacks: _Callbacks | None = None
        self._compaction_predicate: Callable[[ConversationState], bool | Awaitable[bool]] | None = (
            None
        )
        self._lifecycle = asyncio.Lock()
        self._entered = False
        self._closing: asyncio.Task[None] | None = None
        self._turn: _Turn | None = None

    @classmethod
    def resume(
        cls,
        session_id: str,
        *,
        storage: SessionStorage,
        environment: Environment | EllipsisType = ...,
        provider: ModelProvider | None = None,
    ) -> Session:
        """Resume without an executor. Use agent.session() for current tools and permissions."""
        _validate_id(session_id)
        return cls(
            None, storage=storage, session_id=session_id, environment=environment, provider=provider
        )

    def _bind(self) -> Agent:
        if self._resuming and self._state is not None and "sdk_settings" in self._state:
            from openai_agents.codex._settings import SessionSettings

            settings = SessionSettings.read(self._state["sdk_settings"])
            if self._environment is ...:
                settings.require_no_executor()
                self._environment = None
            agent = settings.bind(self._agent)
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
                    agent = self._bind()
                    # Bind the decision with the settings before startup or storage can suspend.
                    predicate = agent.should_trigger_compaction
                    callbacks, self._state = await self._engine._open_session(
                        agent,
                        self._environment,
                        self._state,
                        save_settings=self._storage is not None,
                        provider=self._provider,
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
                        if new_record or (
                            settings is not None and settings["version"] in (2, 3, 4)
                        ):
                            self._engine._save_settings(self._state)
                        record.state = self._state
                # A store may replace the checkpoint at commit, just as it can after a turn.
                if record.state is not None:
                    self._state = record.state
                self._callbacks = callbacks
                self._compaction_predicate = predicate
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

    async def run(self, input: str | None = None, *, text: str | None = None) -> RunResult:
        """Run one turn on this conversation.

        Use ``asyncio.wait_for(session.run(...), timeout=...)`` for a local deadline.
        Cancellation interrupts this turn and waits for callback and snapshot cleanup
        before propagating, leaving the session usable after a successful interruption.
        Cleanup can exceed the deadline; callbacks must cooperate with cancellation.
        No successor turn is started automatically.

        With should_trigger_compaction, this call waits for the decision and
        any approved compaction. The result keeps the user turn's answer and ID.
        Its items, usage and state include the completed compaction.

        A compaction RunError retains the user turn's committed state, items and response usage.
        Other failures retain this evidence in a RunError cause and keep their original type.

        Cancellation during the post-turn decision keeps CancelledError and exposes
        the committed user turn's evidence in its RunError cause.

        details["completed_turn_id"] identifies that user turn.

        turn_id identifies compaction when the error supplies an ID.

        Thread usage is the latest reported cumulative total.

        `text=` is deprecated. Pass the prompt positionally or use `input=`.
        """
        text = _turn_input(input, text)
        return await _drain(self.stream(text))

    @_turn_stream
    async def stream(
        self, input: str | None = None, *, text: str | None = None
    ) -> AsyncGenerator[RunEvent, None]:
        """Yield one turn's events and final result. Closing the iterator stops that turn.

        With should_trigger_compaction, approved compaction events arrive before
        the final result and carry a separate turn ID. The result keeps the user
        turn's ID and answer and includes the committed compacted state.

        Compaction failures retain completed user-turn evidence as described in run().

        `text=` is deprecated. Pass the prompt positionally or use `input=`.
        """
        text = _turn_input(input, text)
        if not isinstance(text, str) or not text.strip():
            raise RunError("Turn input is required", code="invalid_input")
        async with aclosing(self._events(text)) as events:
            async for event in events:
                yield event

    async def compact(
        self,
        *,
        expected: ConversationState | None = None,
        predicate: Callable[[ConversationState], bool | Awaitable[bool]] | None = None,
        force: bool = False,
    ) -> RunResult | None:
        """Request native compaction of idle history and await its committed checkpoint.

        This can incur a model charge. The same core, model, reasoning settings
        and session-wide compaction prompt apply. No second history is created.
        You can call compact() even when automatic compaction is off. If the
        predicate returns False, the call returns None without making a request.
        Passing force=True skips only the predicate. The SDK still checks the
        checkpoint, and the runtime or provider can refuse the request.
        Unless force=True, both the agent's should_trigger_compaction callback
        and this call's predicate must approve when supplied.

        For example, an application can request compaction between turns.

            from openai_agents.codex import Agent, RunLimits

            async with Agent(model="gpt-5.4", limits=RunLimits()).session() as session:
                await session.run("Remember these facts.")
                await session.compact()
                await session.run("Continue using those facts.")

        Pass the snapshot used by your application as expected. The SDK checks
        it again after an async predicate and under the storage lock. The SDK
        returns a result only after compaction finishes and storage commits.

        A predicate failure or cancellation leaves the session usable.
        Cancellation before storage admission submits no request.

        A native or store failure preserves the old checkpoint and closes the live engine.
        Reopen the saved checkpoint before continuing.
        Store failures retain observed compaction evidence in a RunError cause.

        After dispatch, cancellation interrupts the turn and waits for settlement.
        An already pending commit may succeed and remain committed.
        The SDK does not resubmit failed or interrupted compaction requests.

        A store must honor SessionStorage's rollback-on-exception contract.
        """
        if self._callbacks is None or self._closing is not None:
            raise EngineError("Session is closed. Open it with 'async with agent.session()'.")
        if self._turn is not None:
            raise EngineError("Session already has an active turn")
        if type(force) is not bool:
            raise TypeError("force must be a boolean")
        before = self.snapshot()
        if before is None or (expected is not None and expected != before):
            raise RunError("Compaction requires a current checkpoint", code="session_changed")
        if not force:
            for check in (self._compaction_predicate, predicate):
                if check is not None and not await self._decide(check, before):
                    return None
        if self._state != before:
            raise RunError("Session changed during compaction review", code="session_changed")
        return await _drain(self._events(None))

    @staticmethod
    async def _decide(
        predicate: Callable[[ConversationState], bool | Awaitable[bool]], before: ConversationState
    ) -> bool:
        verdict = predicate(deepcopy(before))
        if inspect.isawaitable(verdict):
            verdict = await verdict
        if type(verdict) is not bool:
            raise TypeError("Compaction predicate must return a boolean")
        return verdict

    async def _events(self, text: str | None) -> AsyncGenerator[RunEvent, None]:
        if self._callbacks is None or self._closing is not None:
            raise EngineError("Session is closed. Open it with 'async with agent.session()'.")
        if self._turn is not None:
            raise EngineError("Session already has an active turn")
        if text is not None and (not isinstance(text, str) or not text.strip()):
            raise RunError("Turn input is required", code="invalid_input")
        turn = self._turn = _Turn()
        turn.reader = asyncio.create_task(self._read_turn(turn, text, self._callbacks))
        try:
            while True:
                event = await turn.events.get()
                if isinstance(event, BaseException):
                    raise event
                yield event
                if isinstance(event, RunResult):
                    return
                turn.advance.set()
        except asyncio.CancelledError as cancelled:
            if (
                text is None
                or self._compaction_predicate is not None
                or turn.post_turn_outcome is not None
            ):
                try:
                    await turn.stop()
                except Exception as cleanup:
                    raise cancelled from cleanup
                outcome = turn.post_turn_outcome
                if isinstance(outcome, RunResult):
                    evidence = RunError(
                        "Turn interrupted after completion",
                        code="turn_aborted",
                        details={"completed_turn_id": outcome.turn_id},
                    )
                    evidence.state = deepcopy(outcome.state)
                    evidence.turn_id = outcome.turn_id
                    evidence.new_items = list(outcome.new_items)
                    evidence.usage = outcome.usage
                    outcome = evidence
                if outcome is not None and outcome is not cancelled:
                    raise cancelled from outcome
            raise
        finally:
            await turn.stop()

    async def _read_turn(
        self, turn: _Turn, text: str | None, callbacks: _Callbacks
    ) -> BaseException | None:
        outcome: RunResult | RunError | None = None
        try:
            outcome = await self._commit_turn(turn, text, callbacks)
            if (
                text is not None
                and isinstance(outcome, RunResult)
                and self._compaction_predicate is not None
                and not turn.control.stopping
            ):
                # Retain committed work even if cancellation prevents queue delivery.
                turn.post_turn_outcome = outcome
                before = self.snapshot()
                assert before is not None
                outcome.state = deepcopy(before)
                turn.decision = asyncio.create_task(
                    self._decide(self._compaction_predicate, before)
                )
                failed = False
                try:
                    approved = await turn.decision
                except asyncio.CancelledError:
                    approved = False
                    turn.control.interrupt()
                except Exception:
                    approved = False
                    failed = True
                finally:
                    turn.decision = None
                if failed or turn.control.stopping:
                    error = RunError(
                        "Compaction decision failed"
                        if failed
                        else "Compaction decision interrupted",
                        code="compaction_decision_failed" if failed else "turn_aborted",
                    )
                    error.state = self.snapshot()
                    error.turn_id = outcome.turn_id
                    error.new_items = outcome.new_items
                    error.usage = outcome.usage
                    outcome = error
                elif approved:
                    # The user turn is committed. Retain its ownership until compaction commits.
                    turn.control = _TurnControl()
                    compacted = await self._commit_turn(turn, None, callbacks)
                    if isinstance(compacted, RunError):
                        self._retain_completed_turn(compacted, outcome)
                        outcome = compacted
                    else:
                        outcome.state = compacted.state
                        outcome.new_items = [*outcome.new_items, *compacted.new_items]
                        outcome.usage = Usage(
                            responses=[*outcome.usage.responses, *compacted.usage.responses],
                            thread=compacted.usage.thread,
                            model_context_window=compacted.usage.model_context_window,
                        )
                turn.post_turn_outcome = outcome
            turn.events.put_nowait(outcome)
            return None
        except (Exception, asyncio.CancelledError) as failure:
            if turn.observed_compaction is not None or isinstance(outcome, RunResult):
                evidence = (
                    failure
                    if isinstance(failure, RunError)
                    else RunError("Compaction failed", code="compaction_failed")
                )
                if turn.observed_compaction is not None:
                    observed = turn.observed_compaction
                    evidence.state = self.snapshot()
                    evidence.turn_id = observed.turn_id
                    evidence.new_items = list(observed.new_items)
                    evidence.usage = observed.usage
                if isinstance(outcome, RunResult):
                    self._retain_completed_turn(evidence, outcome)
                if evidence is not failure:
                    # Keep the original exception and its existing explicit cause chain.
                    evidence.__cause__ = failure.__cause__
                    failure.__cause__ = evidence
            if (
                isinstance(outcome, RunError)
                and _is_resumable_refusal(outcome)
                and isinstance(failure, Exception)
            ):
                failure.__cause__ = outcome
            # The live thread may have progressed beyond the last portable snapshot.
            self._callbacks = None
            self._compaction_predicate = None
            if turn.post_turn_outcome is not None:
                turn.post_turn_outcome = failure
            turn.events.put_nowait(failure)
            await self._engine._close()
            return failure
        finally:
            self._turn = None

    def _retain_completed_turn(self, failure: RunError, completed: RunResult) -> None:
        failure.state = self.snapshot()
        failure.details = {**failure.details, "completed_turn_id": completed.turn_id}
        failure.new_items = [*completed.new_items, *failure.new_items]
        failure.usage = Usage(
            responses=[*completed.usage.responses, *failure.usage.responses],
            thread=failure.usage.thread
            if failure.usage.thread is not None
            else completed.usage.thread,
            model_context_window=failure.usage.model_context_window
            if failure.usage.model_context_window is not None
            else completed.usage.model_context_window,
        )

    async def _commit_turn(
        self, turn: _Turn, text: str | None, callbacks: _Callbacks
    ) -> RunResult | RunError:
        outcome: RunResult | RunError | None = None
        try:
            async with self._lock() as record:
                if record.state != self._state:
                    raise RunError(
                        "Stored session changed. Reopen it by ID.", code="session_changed"
                    )
                if text is None and turn.control.stopping:
                    stopped = RunError(
                        "Compaction interrupted before submission", code="turn_aborted"
                    )
                    stopped.state = self.snapshot()
                    return stopped
                try:
                    outcome = await self._forward(turn, text, callbacks)
                    if text is None:
                        # Completion evidence survives validation and a failed store exit.
                        turn.observed_compaction = outcome
                except RunError as stopped:
                    if text is None:
                        stopped.state = self.snapshot()
                        raise
                    if not isinstance(stopped, _Interrupted) and not _is_resumable_refusal(stopped):
                        raise
                    outcome = stopped
                if text is None and not any(
                    isinstance(item, ContextCompactionItem) for item in outcome.new_items
                ):
                    raise RunError("No matching compaction completed", code="compaction_failed")
                record.state = deepcopy(outcome.state)
        except Exception as failure:
            # Storage exit can fail before the caller receives this pending refusal.
            if isinstance(outcome, RunError) and _is_resumable_refusal(outcome):
                failure.__cause__ = outcome
            raise
        assert outcome is not None
        if text is None and isinstance(outcome, RunResult):
            if record.state is None:
                raise RunError(
                    "Store did not retain the compacted checkpoint", code="compaction_failed"
                )
            outcome.state = deepcopy(record.state)
        self._state = record.state
        return outcome

    async def _forward(self, turn: _Turn, text: str | None, callbacks: _Callbacks) -> RunResult:
        async with aclosing(
            self._engine._stream_turn(text, callbacks, turn.control, checkpoint=self._state)
        ) as events:
            async for event in events:
                if isinstance(event, RunResult):
                    return event
                turn.advance.clear()
                turn.events.put_nowait(event)
                # Follow the consumer's pace until stop takes over draining events.
                if not turn.control.stopping:
                    await turn.advance.wait()
        raise EngineError("Stream ended before the result")

    async def interrupt(self) -> None:
        """Stop the active turn and wait until its snapshot is ready. Idle calls do nothing."""
        if self._turn is not None:
            await self._turn.stop()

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
                self._compaction_predicate = None
                await self._engine._close()
