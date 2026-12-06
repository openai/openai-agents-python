from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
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
from openai_agents.codex.extensions.controls import _is_required_input_check
from openai_agents.codex.messages import InputCheck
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

if TYPE_CHECKING:
    from openai_agents.codex.agent import Agent


def _require_input_checks(
    admitted: tuple[InputCheck, ...], current: tuple[InputCheck, ...]
) -> None:
    if len(admitted) != len(current) or any(a is not b for a, b in zip(admitted, current)):
        raise RunError("Input policy changed before submission", code="input_rejected")


async def _approve_input(text: str, checks: tuple[InputCheck, ...]) -> None:
    """Apply all required checks under one deadline, without retaining policy errors."""
    from openai_agents.codex._tool_policy import _apply_policy
    from openai_agents.codex.errors import ToolError

    deadline = asyncio.get_running_loop().time() + 30
    for check in checks:
        accepted = False
        try:
            decision: bool = await _apply_policy(
                check, text, deadline=deadline, tool_name="input", call_id="input"
            )
            accepted = decision is True
        except ToolError:
            pass
        if not accepted:
            raise RunError("Input rejected by application", code="input_rejected")


class _Turn:
    def __init__(self) -> None:
        self.control = _TurnControl()
        self.events: asyncio.Queue[RunEvent | BaseException] = asyncio.Queue()
        self.advance = asyncio.Event()
        self.checking: asyncio.Task[None] | None = None
        self.reader: asyncio.Task[BaseException | None]

    async def stop(self) -> None:
        if self.reader.done():
            return
        self.advance.set()
        self.control.interrupt()
        if self.checking is not None:
            self.checking.cancel()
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
        input_check: InputCheck | None = None,
    ) -> None:
        self._agent = agent
        self._run_input_check = input_check
        self._input_check_roles: tuple[bool | None, bool | None] | None = None
        self._initial_check: tuple[tuple[InputCheck, ...], str] | None = None
        self._staged_storage: StoredConversation | None = None
        self._input_checks()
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
            agent = settings.bind(self._agent, input_check=self._run_input_check)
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

    def _input_checks(self) -> tuple[InputCheck, ...]:
        checks = (
            self._agent.input_check if self._agent is not None else None,
            self._run_input_check,
        )
        if any(check is not None and not callable(check) for check in checks):
            raise TypeError("input_check requires a callable")
        roles = (
            _is_required_input_check(checks[0]) if checks[0] is not None else None,
            _is_required_input_check(checks[1]) if checks[1] is not None else None,
        )
        if self._input_check_roles is not None and roles != self._input_check_roles:
            raise RunError("Input check roles changed. Reopen the session.", code="input_rejected")
        return tuple(check for check in checks if check is not None)

    async def __aenter__(self) -> Session:
        async with self._lifecycle:
            if self._entered or self._closing is not None:
                raise EngineError("A session can only be opened once")
            self._entered = True
            await self._engine.__aenter__()
            try:
                async with self._lock() as record:
                    if self._storage is not None and self._initial_check is not None:
                        # Opening a one-shot call must not commit before final admission.
                        self._staged_storage = StoredConversation(deepcopy(record.state))
                    if self._resuming:
                        if record.state is None:
                            raise SessionNotFound(self.id)
                        self._state = deepcopy(record.state)
                    elif self._storage is not None and record.state is not None:
                        raise EngineError(f"Session {self.id!r} already exists")
                    agent = self._bind()
                    self._agent = agent
                    checks = self._input_checks()
                    self._input_check_roles = (
                        _is_required_input_check(agent.input_check)
                        if agent.input_check is not None
                        else None,
                        _is_required_input_check(self._run_input_check)
                        if self._run_input_check is not None
                        else None,
                    )
                    if self._initial_check is not None:
                        _require_input_checks(self._initial_check[0], checks)
                    callbacks, self._state = await self._engine._open_session(
                        agent,
                        self._environment,
                        self._state,
                        save_settings=self._storage is not None,
                        provider=self._provider,
                        input_check=self._run_input_check,
                    )
                    _require_input_checks(checks, self._input_checks())
                    if self._storage is not None:
                        if self._state is None:
                            self._state = ConversationState(
                                await self._engine._request("prepare", {})
                            )
                        self._state["session_id"] = self.id
                        self._engine._session_id = self.id
                    else:
                        self._id = self._engine._session_id
                    _require_input_checks(checks, self._input_checks())
                    if self._state is not None:
                        new_record = self._storage is not None and not self._resuming
                        settings = self._engine._settings
                        if new_record or (
                            settings is not None and settings["version"] in (2, 3, 4)
                        ):
                            self._engine._save_settings(self._state)
                        if self._staged_storage is None:
                            record.state = self._state
                        else:
                            # None skips the write while preserving any stored checkpoint.
                            record.state = None
                # A store may replace the checkpoint at commit, just as it can after a turn.
                if self._staged_storage is None and record.state is not None:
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

    async def run(self, input: str | None = None, *, text: str | None = None) -> RunResult:
        """Run one turn on this conversation.

        Use ``asyncio.wait_for(session.run(...), timeout=...)`` for a local deadline.
        Cancellation interrupts this turn and waits for callback and snapshot cleanup
        before propagating, leaving the session usable after a successful interruption.
        Cleanup can exceed the deadline; callbacks must cooperate with cancellation.
        No successor turn is started automatically.

        `text=` is deprecated. Pass the prompt positionally or use `input=`.
        """
        text = _turn_input(input, text)
        return await _drain(self.stream(text))

    @_turn_stream
    async def stream(
        self, input: str | None = None, *, text: str | None = None
    ) -> AsyncGenerator[RunEvent, None]:
        """Yield one turn's events and final result. Closing the iterator stops that turn.

        `text=` is deprecated. Pass the prompt positionally or use `input=`.
        """
        text = _turn_input(input, text)
        if self._callbacks is None or self._closing is not None:
            raise EngineError("Session is closed. Open it with 'async with agent.session()'.")
        if self._turn is not None:
            raise EngineError("Session already has an active turn")
        if not isinstance(text, str) or not text.strip():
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
        finally:
            await turn.stop()

    async def _read_turn(
        self, turn: _Turn, text: str, callbacks: _Callbacks
    ) -> BaseException | None:
        outcome: RunResult | RunError | None = None
        started = False
        try:
            if turn.control.stopping:
                raise RunError("Turn interrupted before submission", code="turn_aborted")
            checks = self._input_checks()
            initial, self._initial_check = self._initial_check, None
            if initial is not None:
                _require_input_checks(initial[0], checks)
                if initial[1] != text:
                    raise RunError("Input policy changed before submission", code="input_rejected")
            else:
                turn.checking = asyncio.create_task(_approve_input(text, checks))
                try:
                    await turn.checking
                finally:
                    turn.checking = None
            if turn.control.stopping:
                raise RunError("Turn interrupted before submission", code="turn_aborted")
            _require_input_checks(checks, self._input_checks())
            async with self._lock() as record:
                expected = (
                    self._staged_storage.state if self._staged_storage is not None else self._state
                )
                if record.state != expected:
                    raise RunError(
                        "Stored session changed. Reopen it by ID.", code="session_changed"
                    )
                if turn.control.stopping:
                    raise RunError("Turn interrupted before submission", code="turn_aborted")
                _require_input_checks(checks, self._input_checks())
                try:
                    started = True
                    outcome = await self._forward(turn, text, callbacks)
                except RunError as stopped:
                    if not isinstance(stopped, _Interrupted) and not _is_resumable_refusal(stopped):
                        raise
                    outcome = stopped
                record.state = deepcopy(outcome.state)
            self._state = record.state
            self._staged_storage = None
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
            if not started and turn.control.stopping:
                turn.events.put_nowait(
                    RunError("Turn interrupted before submission", code="turn_aborted")
                )
                return None
            turn.events.put_nowait(failure)
            if started:
                self._callbacks = None
                await self._engine._close()
            return failure
        finally:
            self._turn = None

    async def _forward(self, turn: _Turn, text: str, callbacks: _Callbacks) -> RunResult:
        async with aclosing(self._engine._stream_turn(text, callbacks, turn.control)) as events:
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
                await self._engine._close()
