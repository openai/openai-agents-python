"""One reusable native thread, with a portable snapshot at each settled turn."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from copy import deepcopy
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from ..._redaction import current_redactor
from ...exceptions import UserError
from ...memory.resumable_session import ResumableSessionError
from ...memory.session import await_session_mutation
from .._codex_inputs import prepare_codex_history
from ..codex import CodexProvider
from .bindings import Bindings, bind
from .events import (
    ConversationState,
    EngineError,
    ItemCompleted,
    ResponseCompleted,
    RunError,
    RunEvent,
    RunResult,
    TurnStarted,
    TurnStream,
    Usage,
    parse_error,
    parse_event,
    parse_result,
)

if TYPE_CHECKING:
    from ...agent import Agent
    from ...memory.resumable_session import ResumableSessionStore


def _busy(session_id: str) -> RunError:
    return RunError(
        "Conversation already has an active turn",
        code="conversation_busy",
        details={"conversation_id": session_id},
    )


class _Store:
    """Claim a single ID before native work and commit only a settled snapshot."""

    def __init__(
        self,
        store: ResumableSessionStore,
        session_id: str,
        record: Any = None,
        *,
        keyed: bool = False,
    ) -> None:
        self.format = "codex.conversation.v1" if keyed else "codex.live.v1"
        self.record = record
        self.store = store
        self.id = session_id
        self.raw: str | None = None
        self._reopen: tuple[str, str] | None = None

    async def _load(self) -> str | None:
        try:
            return await self.store.load(self.id)
        except Exception:
            pass
        raise RunError("Could not read the session", code="session_unavailable")

    async def read(self) -> ConversationState | None:
        self.raw = self.record.value if self.record is not None else await self._load()
        if self.raw is None:
            return None
        try:
            record = json.loads(self.raw)
            if (
                record["format"] != self.format
                or not isinstance(record["revision"], str)
                or record["status"] not in ("active", "ready")
            ):
                raise ValueError
            if record["status"] == "active":
                raise _busy(self.id)
            state = ConversationState.from_json(json.dumps(record["state"], allow_nan=False))
            if state.session_id != self.id:
                raise ValueError
            if self.format == "codex.conversation.v1":
                if "sdk_settings" in state:
                    raise ValueError
            elif not isinstance(state.get("sdk_settings"), dict):
                raise ValueError
            return state
        except (KeyError, TypeError, ValueError):
            pass
        raise RunError("Invalid live session record", code="invalid_state")

    async def release_reopen(self) -> None:
        if self._reopen is not None:
            previous, claim = self._reopen
            await self.store.save(self.id, previous, expected=claim)

    async def write(
        self, status: str, state: ConversationState | None, *, reopening: bool = False
    ) -> None:
        if self.record is not None and status == "active":
            # The transaction already excludes other writers, including on first creation.
            return
        value = json.dumps(
            {"format": self.format, "revision": uuid4().hex, "status": status, "state": state},
            allow_nan=False,
            separators=(",", ":"),
        )
        if self.record is not None:
            self.record.value = value
            return
        if reopening and self.raw is not None:
            # The write may commit even if the caller never gets its acknowledgement.
            self._reopen = (self.raw, value)
        committed = None
        try:
            committed = await await_session_mutation(
                self.store.save(self.id, value, expected=self.raw)
            )
        except Exception:
            pass
        # A unique revision makes an acknowledged readback proof of this exact write.
        if committed is not True and await self._load() != value:
            if committed is None:
                raise RunError("Could not confirm the session write", code="session_unavailable")
            raise RunError("Stored session changed. Reopen it by ID.", code="session_changed")
        self.raw = value


@asynccontextmanager
async def _transaction(
    store: ResumableSessionStore | None, session_id: str | None, *, keyed: bool = False
) -> AsyncIterator[_Store | None]:
    if store is None:
        yield None
        return
    assert session_id is not None
    lock = getattr(store, "lock", None)
    if lock is None:
        yield _Store(store, session_id, keyed=keyed)
        return
    try:
        async with lock(session_id) as record:
            yield _Store(store, session_id, record, keyed=keyed)
    except ResumableSessionError as error:
        if error.reason == "active":
            raise _busy(session_id) from error
        if error.reason == "conflict":
            raise RunError(
                "Stored session changed. Reopen it by ID.", code="session_changed"
            ) from error
        raise


def _native_state(state: ConversationState | None) -> str | None:
    if state is None:
        return None
    return json.dumps(
        {k: v for k, v in state.items() if k not in ("sdk_settings", "session_id")},
        allow_nan=False,
    )


class _Turn:
    """The reader owns the native event stream, even while its consumer is paused."""

    def __init__(self, thread: Any, bindings: Bindings) -> None:
        self.thread = thread
        self.bindings = bindings
        self.events: asyncio.Queue[RunEvent | BaseException] = asyncio.Queue()
        self.advance = asyncio.Event()
        self.reader: asyncio.Task[BaseException | None]
        self.stopping = False
        self.started = False
        self.interrupt_task: asyncio.Task[None] | None = None
        self.pending: dict[str, asyncio.Task[None]] = {}
        self.tasks: set[asyncio.Task[None]] = set()
        self.failure: BaseException | None = None

    def cancel_callback(self, key: str) -> None:
        task = self.pending.pop(key, None)
        if task is not None:
            task.cancel()

    def request_stop(self) -> None:
        self.stopping = True
        self.advance.set()
        for key in list(self.pending):
            self.cancel_callback(key)
        if self.started and self.interrupt_task is None:
            self.interrupt_task = asyncio.create_task(self._interrupt())

    async def _interrupt(self) -> None:
        try:
            await self.thread.interrupt()
        except (Exception, asyncio.CancelledError) as error:
            if self.failure is None:
                self.failure = error
            # There may never be a terminal event after a failed interrupt.
            self.reader.cancel()

    async def stop(self) -> None:
        if self.reader.done():
            return
        self.request_stop()
        # A callback may itself request shutdown. Let cancellation unwind its entire call tree.
        failure = await asyncio.shield(self.reader)
        if failure is not None:
            raise failure

    async def _respond(self, key: str, params: dict[str, Any]) -> None:
        # Register the task before invoking user code, including with eager task factories.
        await asyncio.sleep(0)
        try:
            answer = await self.bindings.respond(params)
            if key in self.pending:
                await self.thread._respond_live(key, json.dumps(answer, allow_nan=False))
        except (Exception, asyncio.CancelledError) as error:
            if self.pending.pop(key, None) is not None:
                self.failure = error
                self.request_stop()
        finally:
            self.pending.pop(key, None)

    async def forward(self, text: str) -> RunResult | _Interrupted:
        _, inputs = prepare_codex_history(text)
        items = []
        responses = []
        turn_id = None
        try:
            submitted = await self.thread.start_turn(json.dumps(inputs), "null")
            self.started = True
            if self.stopping:
                self.request_stop()
            while True:
                reply = json.loads(await self.thread._next_live_event())
                method = reply.get("method")
                if method is None:
                    self.started = False
                    break
                params = reply["params"]
                if method == "callback/request":
                    if not self.stopping:
                        key = reply["id"]
                        task = asyncio.create_task(self._respond(key, params))
                        self.pending[key] = task
                        self.tasks.add(task)
                        task.add_done_callback(self.tasks.discard)
                    continue
                if method == "callback/cancel":
                    self.cancel_callback(params["id"])
                    continue
                event = parse_event(method, params)
                if isinstance(event, TurnStarted):
                    turn_id = event.turn_id
                elif isinstance(event, ItemCompleted):
                    items.append(event.item)
                elif isinstance(event, ResponseCompleted):
                    responses.append(event.response)
                self.advance.clear()
                self.events.put_nowait(event)
                if not self.stopping:
                    await self.advance.wait()

            if self.failure is not None:
                raise self.failure
            if "error" in reply:
                raise parse_error(reply["error"])
            data = reply["result"]
            interrupted = data.get("interrupted", False)
            if (
                data["turn_id"] != submitted
                or (turn_id is not None and turn_id != submitted)
                or (turn_id is None and not interrupted)
            ):
                raise EngineError("Unexpected terminal turn")
            if interrupted:
                failure = _Interrupted(ConversationState(data["state"]))
                failure.turn_id = submitted
                failure.new_items = items
                failure.usage = Usage(responses=responses)
                return failure
            return parse_result(data, new_items=items, responses=responses)
        except RunError as failure:
            failure.turn_id = turn_id
            failure.new_items = items
            failure.usage = Usage(responses=responses)
            raise
        finally:
            self.started = False
            for key in list(self.pending):
                self.cancel_callback(key)
            if self.tasks:
                await asyncio.gather(*self.tasks, return_exceptions=True)
            if self.interrupt_task is not None:
                await self.interrupt_task


class _Interrupted(RunError):
    def __init__(self, state: ConversationState) -> None:
        super().__init__("Turn interrupted", code="turn_aborted")
        self.state = state


class Session:
    """Own a single live root. Only settled snapshots may cross session boundaries."""

    def __init__(
        self,
        agent: Agent[Any] | None,
        provider: CodexProvider,
        *,
        state: dict[str, Any] | None = None,
        store: ResumableSessionStore | None = None,
        session_id: str | None = None,
        environment: Any = ...,
        approval_handler: Any = None,
        approval_policy: str | None = None,
        guardian: bool | None = None,
        subagents: bool | None = None,
        hooks: Any = None,
    ) -> None:
        if session_id is not None:
            if not isinstance(session_id, str) or not session_id.strip():
                raise ValueError("Expected a non-empty session ID")
            if store is None or state is not None:
                raise ValueError("Resume by session_id requires store and excludes state")
        self._agent = agent
        self._provider = provider
        self._options = {
            "environment": environment,
            "approval_handler": approval_handler,
            "approval_policy": approval_policy,
            "guardian": guardian,
            "subagents": subagents,
            "hooks": hooks,
        }
        self._state = (
            ConversationState.from_json(json.dumps(state, allow_nan=False))
            if state is not None
            else None
        )
        self._resuming = session_id is not None
        self._id = session_id
        self._store = store
        if store is not None:
            self._id = session_id or f"sess_{uuid4().hex}"
        self._lifecycle = asyncio.Lock()
        self._resources = AsyncExitStack()
        self._entered = False
        self._closing: asyncio.Task[None] | None = None
        self._thread: Any = None
        self._bindings: Bindings | None = None
        self._turn: _Turn | None = None

    @property
    def id(self) -> str:
        if self._id is None:
            raise EngineError("Open the session to get its ID")
        return self._id

    def snapshot(self) -> ConversationState | None:
        """Copy the last settled state without exposing the live runtime."""
        return deepcopy(self._state)

    async def _discard(self, store: _Store | None = None) -> None:
        self._bindings = None

        async def close() -> None:
            await self._resources.aclose()
            if store is not None:
                await store.release_reopen()

        with suppress(Exception):
            await await_session_mutation(close())

    @asynccontextmanager
    async def _claim(self) -> AsyncIterator[_Store | None]:
        async with _transaction(self._store, self._id) as store:
            try:
                yield store
            except BaseException:
                # A failed native operation may still be running. Join it before releasing the ID.
                await self._discard(store)
                raise

    async def __aenter__(self) -> Session:
        async with self._lifecycle:
            if self._entered or self._closing is not None:
                raise EngineError("A session can only be opened once")
            self._entered = True
            try:
                async with self._claim() as store:
                    state, bindings = await self._open(store)
                self._state = state
                self._bindings = bindings
                if self._closing is not None:
                    raise EngineError("Session closed while opening")
            except BaseException:
                await self._discard()
                raise
        return self

    async def _open(self, store: _Store | None) -> tuple[ConversationState | None, Bindings]:
        state = self.snapshot()
        if store is not None:
            stored = await store.read()
            if self._resuming:
                if stored is None:
                    raise RunError(
                        f"Session {self.id!r} was not found",
                        code="session_not_found",
                        details={"session_id": self.id},
                    )
                state = stored
            elif stored is not None:
                raise RunError("Session already exists", code="session_changed")
        provider = self._provider
        if provider._closed:
            raise EngineError("CodexProvider is closed.")
        bindings = bind(self._agent, provider, state=deepcopy(state), **self._options)
        settings = dict(bindings.settings, _thread_state=_native_state(state))
        tools_json = json.dumps(bindings.tools, allow_nan=False)
        settings_json = json.dumps(settings, allow_nan=False)
        # The caller's provider can serve other threads. This session closes only its own manager.
        owner = CodexProvider(
            cwd=provider._cwd,
            config_overrides=provider._config_overrides,
            api_key=provider._api_key,
            children=provider._children,
        )
        self._resources.push_async_callback(owner.aclose)
        if store is not None:
            await store.write("active", state if self._resuming else None, reopening=self._resuming)
        manager = owner._native_manager()
        try:
            thread = await manager.start_thread(tools_json, bindings.instructions, settings_json)
        except ConnectionError:
            if bindings.saved.get("sandbox_id") is None:
                raise
            thread = None
        if thread is None:
            raise RunError("Could not attach the current sandbox.", code="sandbox_unavailable")
        self._resources.push_async_callback(thread.close)
        self._thread = thread
        if state is not None and state.thread_id != thread._thread_id:
            raise EngineError("Native thread did not restore the requested state")
        if store is not None:
            if state is None:
                state = ConversationState.from_json(await thread._prepare_live())
            if not self._resuming:
                state = self._scope(state, bindings)
            if not self._resuming or store.record is None:
                await store.write("ready", state)
        else:
            self._id = state.session_id if state is not None else thread._thread_id
        return state, bindings

    def _scope(self, state: ConversationState, bindings: Bindings) -> ConversationState:
        if state.thread_id != self._thread._thread_id:
            raise EngineError("Snapshot belongs to a different native thread")
        if self.id != state.thread_id:
            state["session_id"] = self.id
        if self._store is not None or (self._state is not None and "sdk_settings" in self._state):
            state["sdk_settings"] = deepcopy(bindings.saved)
        return state

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    def stream(self, input: str | None = None, *, text: str | None = None) -> TurnStream:
        if input is not None and text is not None:
            raise TypeError("Pass either input or text")
        value = input if input is not None else text
        if value is None:
            raise TypeError("Missing turn input")
        return _LiveStream(self, value)

    async def run(self, input: str | None = None, *, text: str | None = None) -> RunResult:
        async with self.stream(input, text=text) as stream:
            return await stream.get_final_result()

    def _start(self, text: str) -> _Turn:
        if self._bindings is None or self._closing is not None:
            raise EngineError("Session is closed. Open it with 'async with Session(...)'.")
        if self._turn is not None:
            raise EngineError("Session already has an active turn")
        if current_redactor() is not None:
            raise UserError("Use Runner for redacted turns.")
        if not isinstance(text, str) or not text.strip():
            raise RunError("Turn input is required", code="invalid_input")
        turn = self._turn = _Turn(self._thread, self._bindings)
        turn.reader = asyncio.create_task(self._read_turn(turn, text))
        return turn

    async def _read_turn(self, turn: _Turn, text: str) -> BaseException | None:
        # Publish reader ownership before native work, even with an eager task factory.
        await asyncio.sleep(0)
        try:
            async with self._claim() as store:
                if store is not None:
                    stored = await store.read()
                    if stored != self._state:
                        raise RunError(
                            "Stored session changed. Reopen it by ID.", code="session_changed"
                        )
                    await store.write("active", stored)
                if turn.stopping:
                    # Cancellation during the claim must not start a native turn.
                    outcome: RunResult | RunError = RunError(
                        "Turn interrupted", code="turn_aborted"
                    )
                    state = self._state
                else:
                    settled = await turn.forward(text)
                    state = self._scope(settled.state, turn.bindings)
                    outcome = settled
                if store is not None:
                    await store.write("ready", state)
            self._state = deepcopy(state)
            turn.events.put_nowait(outcome)
            return None
        except (Exception, asyncio.CancelledError) as error:
            # Native work may have gone beyond the last settled snapshot. Never reuse it.
            failure = turn.failure or error
            await self._discard()
            turn.events.put_nowait(failure)
            return failure
        finally:
            self._turn = None

    async def interrupt(self) -> None:
        """Wait for the active turn to settle. Idle calls do nothing."""
        if self._turn is not None:
            await self._turn.stop()

    async def cancel(self) -> None:
        await self.interrupt()

    async def close(self) -> None:
        if self._closing is None:
            self._closing = asyncio.create_task(self._shutdown())
        await asyncio.shield(self._closing)

    async def _shutdown(self) -> None:
        async with self._lifecycle:
            self._bindings = None
            try:
                await self.interrupt()
            finally:
                await self._resources.aclose()


class _LiveStream(TurnStream):
    """Pause between delivered events, or drain the remainder for the final result."""

    def __init__(self, session: Session, text: str) -> None:
        # The generator must not retain its wrapper. Dropping the iterator then finalizes it.
        self._active: list[_Turn] = []
        self._reading = asyncio.Lock()
        super().__init__(self._iterate(session, text, self._active))

    @staticmethod
    async def _iterate(
        session: Session, text: str, active: list[_Turn]
    ) -> AsyncGenerator[RunEvent, None]:
        turn = session._start(text)
        active.append(turn)
        try:
            while True:
                event = await turn.events.get()
                if isinstance(event, BaseException):
                    raise event
                if isinstance(event, RunResult):
                    yield event
                    return
                yield event
                turn.advance.set()
        finally:
            try:
                await turn.stop()
            finally:
                active.clear()

    async def asend(self, value: None, /) -> RunEvent:
        async with self._reading:
            return await super().asend(value)

    async def athrow(self, *args: Any) -> RunEvent:
        async with self._reading:
            return await super().athrow(*args)

    async def aclose(self) -> None:
        # Stop first so a pending read can finish before closing its async generator.
        if self._active:
            await self._active[0].stop()
        async with self._reading:
            await super().aclose()


async def stream_conversation(
    agent: Agent[Any] | None,
    provider: CodexProvider,
    input: str,
    *,
    state: dict[str, Any] | None = None,
    storage: ResumableSessionStore | None = None,
    store: ResumableSessionStore | None = None,
    conversation_id: str | None = None,
    **bindings: Any,
) -> AsyncGenerator[RunEvent, None]:
    """Run one turn and release its root before publishing the result."""
    if store is not None and (storage is not None or bindings.get("session_id") is not None):
        raise ValueError("Pass either store or explicit session storage")
    if (store is None) != (conversation_id is None):
        raise ValueError("Pass store and conversation_id together")
    if store is not None:
        if state is not None:
            raise ValueError("Pass either state or a stored conversation")
        if not isinstance(conversation_id, str) or not conversation_id.strip():
            raise ValueError("Expected a non-empty conversation ID")
        if not callable(getattr(store, "lock", None)):
            # A two-method CAS store cannot roll back creation of a previously absent key.
            raise ValueError("A keyed conversation requires a store with lock(session_id)")
    async with _transaction(store, conversation_id, keyed=True) as checkpoint:
        if checkpoint is not None:
            state = await checkpoint.read()
        resources = AsyncExitStack()
        try:
            session = await resources.enter_async_context(
                Session(agent, provider, state=state, store=storage, **bindings)
            )
            async with session.stream(input) as events:
                async for event in events:
                    if isinstance(event, RunResult):
                        result = event
                        break
                    yield event
                else:
                    raise EngineError("Stream ended before the result")
        finally:
            # Finish native shutdown before releasing the key or publishing a result.
            await await_session_mutation(resources.aclose())
        if checkpoint is not None:
            result.state["session_id"] = checkpoint.id
            await checkpoint.write("ready", result.state)
    yield result
