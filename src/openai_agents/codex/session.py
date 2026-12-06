from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Sequence
from contextlib import AbstractAsyncContextManager, aclosing, nullcontext
from copy import deepcopy
from os import PathLike
from types import EllipsisType
from typing import TYPE_CHECKING
from uuid import uuid4

from typing_extensions import deprecated as _deprecated

from openai_agents.codex.engine import Engine, _Callbacks, _Interrupted, _TurnControl
from openai_agents.codex.environment import Environment, LocalEnvironment, _resolve_environment
from openai_agents.codex.errors import EngineError, RunError, _is_resumable_refusal
from openai_agents.codex.events import RunEvent, _drain, _turn_input
from openai_agents.codex.extensions.skills import SkillInput, _SkillBinding, _SkillTurn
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


class _TurnNotStarted(Exception):
    """Carry an admission failure through storage rollback before publishing it."""

    def __init__(self, failure: BaseException) -> None:
        super().__init__(failure)
        self.failure = failure


class _Turn:
    def __init__(self) -> None:
        self.control = _TurnControl()
        self.events: asyncio.Queue[RunEvent | BaseException] = asyncio.Queue()
        self.advance = asyncio.Event()
        self.reader: asyncio.Task[BaseException | None]

    async def stop(self) -> None:
        if self.reader.done():
            return
        self.advance.set()
        self.control.interrupt()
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
        self._lifecycle = asyncio.Lock()
        self._entered = False
        self._closing: asyncio.Task[None] | None = None
        self._turn: _Turn | None = None
        self._skill_bindings: dict[tuple[object, str], _SkillBinding] = {}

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
                        if new_record or (settings is not None and settings["version"] in (2, 3)):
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

    async def run(
        self,
        input: str | SkillInput | Sequence[str | SkillInput] | None = None,
        *,
        text: str | None = None,
    ) -> RunResult:
        """Run one turn on this conversation.

        Use ``asyncio.wait_for(session.run(...), timeout=...)`` for a local deadline.
        Cancellation interrupts this turn and waits for callback and snapshot cleanup
        before propagating, leaving the session usable after a successful interruption.
        Cleanup can exceed the deadline; callbacks must cooperate with cancellation.
        No successor turn is started automatically.

        `text=` is deprecated. Pass the prompt positionally or use `input=`.
        """
        value = _turn_input(input, text)
        return await _drain(self.stream(value))

    @_turn_stream
    async def stream(
        self,
        input: str | SkillInput | Sequence[str | SkillInput] | None = None,
        *,
        text: str | None = None,
    ) -> AsyncGenerator[RunEvent, None]:
        """Yield one turn's events and final result. Closing the iterator stops that turn.

        `text=` is deprecated. Pass the prompt positionally or use `input=`.
        """
        value = _turn_input(input, text)
        if self._callbacks is None or self._closing is not None:
            raise EngineError("Session is closed. Open it with 'async with agent.session()'.")
        if self._turn is not None:
            raise EngineError("Session already has an active turn")
        selected = None if isinstance(value, str) else _SkillTurn.parse(value)
        if isinstance(value, str) and not value.strip():
            raise RunError("Turn input is required", code="invalid_input")
        if self._lifecycle.locked():
            raise EngineError("Session lifecycle is busy")
        # No await separates the idle check from registering this turn for interruption.
        turn = self._turn = _Turn()
        turn.reader = asyncio.create_task(
            self._read_turn(
                turn, value if isinstance(value, str) else "", self._callbacks, selected
            )
        )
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
        self, turn: _Turn, text: str, callbacks: _Callbacks, selected: _SkillTurn | None = None
    ) -> BaseException | None:
        outcome: RunResult | RunError | None = None
        try:
            async with self._lock() as record:
                if record.state != self._state:
                    raise RunError(
                        "Stored session changed. Reopen it by ID.", code="session_changed"
                    )
                try:
                    outcome = await self._forward(turn, text, callbacks, selected)
                except RunError as stopped:
                    if not isinstance(stopped, _Interrupted) and not _is_resumable_refusal(stopped):
                        raise
                    outcome = stopped
                record.state = deepcopy(outcome.state)
            self._state = record.state
            turn.events.put_nowait(outcome)
            return None
        except (Exception, asyncio.CancelledError) as caught:
            failure: BaseException = caught
            if isinstance(failure, _TurnNotStarted):
                if failure.__cause__ is failure.failure:
                    turn.events.put_nowait(failure.failure)
                    return None
                # Restore our carrier before forwarding cleanup, whose context can point
                # back to it. This removes the cycle without losing admission diagnostics
                # or replacing the backend's own cause (for example a Redis WatchError).
                cleanup = failure.__cause__
                failure.__cause__ = failure.failure
                failure.__context__ = None
                if cleanup is not None:
                    cleanup.__context__ = failure.failure
                failure = cleanup or failure.failure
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
            self._turn = None

    async def _forward(
        self, turn: _Turn, text: str, callbacks: _Callbacks, selected: _SkillTurn | None = None
    ) -> RunResult:
        # Resolve capabilities after the storage lock, immediately before dispatch.
        parts = None
        try:
            if selected is not None:
                parts, authorize = await selected.request(self)

                async def authorize_skills(revalidate_sources: bool = True) -> None:
                    if turn.control.stopping:
                        raise asyncio.CancelledError
                    await authorize(revalidate_sources)
                    if turn.control.stopping:
                        raise asyncio.CancelledError

                callbacks = _Callbacks(callbacks.functions, callbacks.approve, authorize_skills)
            if turn.control.stopping:
                raise asyncio.CancelledError
        except (Exception, asyncio.CancelledError) as failure:
            denied = (
                RunError("Turn interrupted", code="turn_aborted")
                if turn.control.stopping
                else failure
            )
            raise _TurnNotStarted(denied) from denied
        try:
            async with aclosing(
                self._engine._stream_turn(text, callbacks, turn.control, skill_input=parts)
            ) as events:
                async for event in events:
                    if isinstance(event, RunResult):
                        return event
                    turn.advance.clear()
                    turn.events.put_nowait(event)
                    # Follow the consumer's pace until stop takes over draining events.
                    if not turn.control.stopping:
                        await turn.advance.wait()
        except RunError as failure:
            if (
                parts is not None
                and failure.turn_id is None
                and failure.code in ("skill_authorization_denied", "skill_unavailable")
            ):
                raise _TurnNotStarted(failure) from failure
            raise
        raise EngineError("Stream ended before the result")

    def _check_skill_workspace(self) -> None:
        if self._callbacks is None or self._closing is not None:
            raise EngineError("Open a live session before materializing skills")
        if self._turn is not None:
            raise EngineError("Skill materialization requires an idle session")
        if not isinstance(self._environment, (LocalEnvironment, Sandbox)):
            raise EngineError("Skill materialization requires an explicitly selected executor")

    async def _materialize_skill(
        self, registry: object, binding: _SkillBinding, files: dict[str, bytes]
    ) -> None:
        # Serialize retirement and installation with provisioning and turn admission.
        async with self._lifecycle:
            self._check_skill_workspace()
            binding.check()
            key = (registry, binding.receipt.source)
            previous = self._skill_bindings.get(key)
            try:
                await self._engine._request(
                    "materialize_skill",
                    {
                        "directory": binding.receipt.path,
                        "name": binding.name,
                        "description": binding.bundle.description,
                        "owner": binding.owner,
                        "previous": (
                            {"directory": previous.receipt.path, "owner": previous.owner}
                            if previous is not None
                            else None
                        ),
                        "files": {name: list(data) for name, data in files.items()},
                    },
                )
                binding.check()
                self._skill_bindings[key] = binding
            except BaseException:
                # Never reuse a session after an uncertain executor operation.
                self._callbacks = None
                try:
                    await self._engine._close()
                except BaseException:
                    pass
                raise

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
                self._skill_bindings.clear()
                await self._engine._close()
