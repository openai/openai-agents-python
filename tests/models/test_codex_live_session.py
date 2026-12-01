"""Control native settlement, callback cancellation, and store acknowledgments independently."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from agents import Agent
from agents.memory.resumable_session import ResumableSession, ResumableSessionError
from agents.models._codex_session import Session, session as live
from agents.models._codex_session.events import ConversationState, EngineError, RunError, RunResult
from agents.models.codex import CodexProvider


class Store:
    def __init__(self) -> None:
        self.rows: dict[str, str] = {}
        self.reject_ready = False
        self.lose_ack = False

    async def load(self, session_id: str) -> str | None:
        return self.rows.get(session_id)

    async def save(self, session_id: str, value: str, *, expected: str | None) -> bool:
        if self.rows.get(session_id) != expected:
            return False
        if self.reject_ready and json.loads(value)["status"] == "ready":
            raise OSError("write failed")
        self.rows[session_id] = value
        if self.lose_ack:
            raise OSError("ack lost")
        return True


class Thread:
    def __init__(self, state: dict[str, Any] | None) -> None:
        self._thread_id = "root" if state is None else state["thread_id"]
        self.items = [] if state is None else state["items"]
        self.events: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.starts: list[str] = []
        self.answers: list[tuple[str, Any]] = []
        self.interrupts = 0
        self.closed = 0
        self.submitting = asyncio.Event()
        self.submit = asyncio.Event()
        self.submit.set()
        self.fail_interrupt = False

    @property
    def turn_id(self) -> str:
        return f"turn-{len(self.starts)}"

    def state(self) -> dict[str, Any]:
        return {"version": 1, "thread_id": self._thread_id, "items": list(self.items)}

    async def _prepare_live(self) -> str:
        return json.dumps(self.state())

    async def start_turn(self, inputs: str, schema: str) -> str:
        assert json.loads(schema) is None
        self.starts.append(json.loads(inputs)[0]["text"])
        self.submitting.set()
        await self.submit.wait()
        self.emit("turn/started", turn_id=self.turn_id)
        return self.turn_id

    def emit(self, method: str, **params: Any) -> None:
        self.events.put_nowait({"method": method, "params": params})

    def callback(self, key: str) -> None:
        self.events.put_nowait(
            {
                "method": "callback/request",
                "id": key,
                "params": {
                    "kind": "function_tool",
                    "thread_id": self._thread_id,
                    "turn_id": self.turn_id,
                    "call_id": key,
                    "details": {},
                },
            }
        )

    def finish(self, interrupted: bool = False) -> None:
        self.items.append(self.starts[-1])
        self.events.put_nowait(
            {
                "result": {
                    "turn_id": self.turn_id,
                    "final_output": None if interrupted else "done",
                    "interrupted": interrupted,
                    "thread_usage": None,
                    "model_context_window": 4096,
                    "state": self.state(),
                }
            }
        )

    async def _next_live_event(self) -> str:
        return json.dumps(await self.events.get())

    async def _respond_live(self, key: str, answer: str) -> None:
        self.answers.append((key, json.loads(answer)))
        self.finish()

    async def interrupt(self) -> None:
        self.interrupts += 1
        if self.fail_interrupt:
            raise RuntimeError("interrupt failed")
        self.finish(interrupted=True)

    async def close(self) -> None:
        self.closed += 1


class Runtime:
    def __init__(self) -> None:
        self.threads: list[Thread] = []
        self.managers_closed = 0
        self.calls: list[str] = []
        self.invalid_binding = False

    async def respond(self, params: dict[str, Any]) -> bool:
        self.calls.append(params["call_id"])
        return True

    def bind(self, *args: Any, **kwargs: Any) -> SimpleNamespace:
        if self.invalid_binding:
            raise ValueError("missing handler")
        return SimpleNamespace(
            settings={"_live_session": {}},
            tools=[],
            instructions=None,
            saved={"version": 1},
            respond=self.respond,
        )

    async def start_thread(self, tools: str, instructions: str | None, settings: str) -> Thread:
        raw = json.loads(settings)["_thread_state"]
        state = json.loads(raw) if raw is not None else None
        if state is not None:
            assert "sdk_settings" not in state and "session_id" not in state
        thread = Thread(state)
        self.threads.append(thread)
        return thread

    async def close(self) -> None:
        self.managers_closed += 1


@pytest.fixture
def runtime(monkeypatch: pytest.MonkeyPatch) -> Runtime:
    runtime = Runtime()

    def manager(provider: CodexProvider) -> Runtime:
        provider._manager = runtime
        return runtime

    monkeypatch.setattr(CodexProvider, "_native_manager", manager)
    monkeypatch.setattr(live, "bind", runtime.bind)
    return runtime


def snapshot(session: Session) -> ConversationState:
    state = session.snapshot()
    assert state is not None
    return state


async def test_reuse_partial_drain_and_portable_resume(runtime: Runtime) -> None:
    provider = CodexProvider()
    async with Session(Agent(name="test"), provider) as session:
        assert session.snapshot() is None
        thread = runtime.threads[0]
        async with session.stream(text="first") as stream:
            assert (await anext(stream)).type == "turn_started"
            thread.emit("response/completed", response_id="response", token_usage=None)
            thread.finish()
            first = await stream.get_final_result()
            assert first.usage.responses[0].response_id == "response"
            assert first.state == session.snapshot()
            assert await stream.get_final_result() is first
            first.state["items"].clear()
        async with session.stream("second") as stream:
            await anext(stream)
            assert snapshot(session)["items"] == ["first"]
            thread.finish()
            events = [event async for event in stream]
            assert isinstance(events[-1], RunResult)
            assert await stream.get_final_result() is events[-1]
        saved = snapshot(session)
        assert saved["items"] == ["first", "second"]
    await session.close()
    assert thread.closed == runtime.managers_closed == 1
    assert not provider._closed
    async with Session(Agent(name="test"), provider, state=saved) as resumed:
        assert resumed.id == session.id
        assert runtime.threads[-1].items == ["first", "second"]


async def test_paused_close_suppresses_callback_and_reuses_root(runtime: Runtime) -> None:
    async with Session(None, CodexProvider()) as session:
        thread = runtime.threads[0]
        stream = session.stream("one")
        await anext(stream)
        thread.callback("never")
        await asyncio.wait_for(stream.aclose(), 2)
        assert not runtime.calls
        assert snapshot(session)["items"] == ["one"]
        async with session.stream("two") as second:
            await anext(second)
            thread.callback("answer")
            assert (await asyncio.wait_for(second.get_final_result(), 2)).final_output == "done"
            assert thread.answers == [("answer", True)]


async def test_cancel_pending_callback_and_commit_interrupted_state(runtime: Runtime) -> None:
    entered, cancelled = asyncio.Event(), asyncio.Event()

    async def wait(params: dict[str, Any]) -> bool:
        entered.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()
        return True

    runtime.respond = wait  # type: ignore[method-assign]
    store = Store()
    async with Session(None, CodexProvider(), store=store) as session:
        thread = runtime.threads[0]
        run = asyncio.create_task(session.run("one"))
        await thread.submitting.wait()
        thread.callback("waiting")
        await asyncio.wait_for(entered.wait(), 2)
        with pytest.raises(EngineError, match="active turn"):
            await session.run("overlap")
        await asyncio.wait_for(session.cancel(), 2)
        assert cancelled.is_set()
        with pytest.raises(RunError) as raised:
            await run
        assert raised.value.code == "turn_aborted"
        assert raised.value.turn_id == "turn-1"
        assert thread.answers == []
        async with Session(None, CodexProvider(), store=store, session_id=session.id) as resumed:
            assert resumed.snapshot() == session.snapshot()
            assert snapshot(resumed)["items"] == ["one"]


async def test_native_callback_cancel_drops_late_answer(runtime: Runtime) -> None:
    entered, cancelled = asyncio.Event(), asyncio.Event()

    async def wait(params: dict[str, Any]) -> bool:
        entered.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled.set()
        return True

    runtime.respond = wait  # type: ignore[method-assign]
    async with Session(None, CodexProvider()) as session:
        thread = runtime.threads[0]
        run = asyncio.create_task(session.run("one"))
        await thread.submitting.wait()
        thread.callback("key")
        await asyncio.wait_for(entered.wait(), 2)
        thread.emit("callback/cancel", id="key")
        await asyncio.wait_for(cancelled.wait(), 2)
        thread.finish()
        assert (await run).final_output == "done"
        assert not thread.answers


async def test_store_zero_turn_stale_busy_and_bad_binding(runtime: Runtime) -> None:
    store = Store()
    provider = CodexProvider()
    async with Session(None, provider, store=store) as original:
        key = original.id
        assert snapshot(original)["items"] == []
        raw = store.rows[key]
        runtime.invalid_binding = True
        with pytest.raises(ValueError, match="missing handler"):
            async with Session(None, provider, store=store, session_id=key):
                pytest.fail("Invalid binding opened")
        assert store.rows[key] == raw
        runtime.invalid_binding = False
        async with Session(None, provider, store=store, session_id=key) as writer:
            async with writer.stream("new") as stream:
                await anext(stream)
                with pytest.raises(RunError) as busy:
                    async with Session(None, provider, store=store, session_id=key):
                        pytest.fail("Opened busy session")
                assert busy.value.code == "conversation_busy"
                runtime.threads[-1].finish()
                await stream.get_final_result()
        with pytest.raises(RunError) as changed:
            await original.run("stale")
        assert changed.value.code == "session_changed"
        assert runtime.threads[0].starts == []
        with pytest.raises(ResumableSessionError):
            await ResumableSession.resume(store, key)
    with pytest.raises(RunError) as missing:
        async with Session(None, provider, store=store, session_id="missing"):
            pytest.fail("Opened missing session")
    assert missing.value.code == "session_not_found"
    ordinary = await ResumableSession.create(store)
    existing = store.rows[ordinary.session_id]
    with pytest.raises(RunError) as wrong_format:
        async with Session(None, provider, store=store, session_id=ordinary.session_id):
            pytest.fail("Opened a Runner checkpoint")
    assert wrong_format.value.code == "invalid_state"
    assert store.rows[ordinary.session_id] == existing


async def test_store_failure_never_publishes_partial_or_success(runtime: Runtime) -> None:
    store = Store()
    async with Session(None, CodexProvider(), store=store) as session:
        saved = session.snapshot()
        async with session.stream("unconfirmed") as stream:
            await anext(stream)
            store.reject_ready = True
            runtime.threads[0].finish()
            with pytest.raises(RunError) as failure:
                await stream.get_final_result()
            assert failure.value.code == "session_unavailable"
        assert session.snapshot() == saved
        assert "unconfirmed" not in store.rows[session.id]
        with pytest.raises(EngineError, match="closed"):
            await session.run("cannot reuse")
        assert runtime.threads[0].closed == runtime.managers_closed == 1


async def test_readback_confirms_lost_ack_and_snapshot_precedes_result(runtime: Runtime) -> None:
    store = Store()
    store.lose_ack = True
    async with Session(None, CodexProvider(), store=store) as session:
        async with session.stream("saved") as stream:
            await anext(stream)
            runtime.threads[0].finish()
            result = await anext(stream)
            assert isinstance(result, RunResult)
            assert json.loads(store.rows[session.id])["state"] == result.state == session.snapshot()


async def test_native_error_preserves_previous_checkpoint(runtime: Runtime) -> None:
    store = Store()
    async with Session(None, CodexProvider(), store=store) as session:
        saved = session.snapshot()
        async with session.stream("partial") as stream:
            await anext(stream)
            thread = runtime.threads[0]
            thread.events.put_nowait({"error": {"message": "failed", "data": {"detail": {"n": 2}}}})
            with pytest.raises(RunError) as failure:
                await stream.get_final_result()
            assert failure.value.code == "detail"
            assert failure.value.details == {"n": 2}
            assert failure.value.turn_id == thread.turn_id
        assert session.snapshot() == saved
        assert "partial" not in store.rows[session.id]
        assert thread.closed == 1


async def test_close_during_start_and_pending_read(runtime: Runtime) -> None:
    session = Session(None, CodexProvider())
    async with session:
        thread = runtime.threads[0]
        thread.submit.clear()
        stream = session.stream("one")
        first = asyncio.ensure_future(anext(stream))
        await thread.submitting.wait()
        closing = asyncio.create_task(session.close())
        thread.submit.set()
        await asyncio.wait_for(closing, 2)
        assert (await first).type == "turn_started"
        with pytest.raises(RunError) as aborted:
            await anext(stream)
        assert aborted.value.code == "turn_aborted"
        assert snapshot(session)["items"] == ["one"]
        assert thread.interrupts == thread.closed == runtime.managers_closed == 1


async def test_stream_aclose_while_anext_is_waiting(runtime: Runtime) -> None:
    async with Session(None, CodexProvider()) as session:
        stream = session.stream("one")
        await anext(stream)
        waiting = asyncio.ensure_future(anext(stream))
        await asyncio.wait_for(stream.aclose(), 2)
        with pytest.raises(RunError) as aborted:
            await waiting
        assert aborted.value.code == "turn_aborted"
        assert snapshot(session)["items"] == ["one"]


async def test_cancel_consumer_joins_before_return(runtime: Runtime) -> None:
    async with Session(None, CodexProvider()) as session:
        thread = runtime.threads[0]
        run = asyncio.create_task(session.run("one"))
        await thread.submitting.wait()
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(run, 2)
        assert snapshot(session)["items"] == ["one"]
        assert thread.interrupts == 1


async def test_interrupt_failure_unblocks_reader_and_closes(runtime: Runtime) -> None:
    async with Session(None, CodexProvider()) as session:
        thread = runtime.threads[0]
        thread.fail_interrupt = True
        stream = session.stream("one")
        await anext(stream)
        with pytest.raises(RuntimeError, match="interrupt failed"):
            await asyncio.wait_for(session.interrupt(), 2)
        with pytest.raises(RuntimeError, match="interrupt failed"):
            await anext(stream)
        assert session.snapshot() is None
        assert thread.closed == runtime.managers_closed == 1


async def test_callback_failure_never_commits_interrupted_snapshot(runtime: Runtime) -> None:
    async def fail(params: dict[str, Any]) -> bool:
        raise ValueError("handler failed")

    runtime.respond = fail  # type: ignore[method-assign]
    store = Store()
    async with Session(None, CodexProvider(), store=store) as session:
        saved = session.snapshot()
        async with session.stream("one") as stream:
            await anext(stream)
            runtime.threads[0].callback("key")
            with pytest.raises(ValueError, match="handler failed"):
                await asyncio.wait_for(stream.get_final_result(), 2)
        assert session.snapshot() == saved
        assert json.loads(store.rows[session.id])["state"] == saved


async def test_real_bindings_reconnect_tools_without_persisting_authority(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agents import function_tool
    from agents.models._codex_session.bindings import bind

    monkeypatch.setattr(live, "bind", bind)
    calls = []

    @function_tool
    async def record(value: int) -> str:
        calls.append(value)
        return "recorded"

    store = Store()
    provider = CodexProvider(api_key="fixture-only")
    agent = Agent(name="test", tools=[record])
    async with Session(agent, provider, store=store, environment=None) as original:
        key = original.id
        before = store.rows[key]
        assert "fixture-only" not in before
    with pytest.raises(RunError, match="record"):
        async with Session(None, provider, store=store, session_id=key):
            pytest.fail("Opened without the current tool")
    assert store.rows[key] == before
    async with Session(agent, provider, store=store, session_id=key) as resumed:
        async with resumed.stream("call") as stream:
            await anext(stream)
            thread = runtime.threads[-1]
            thread.events.put_nowait(
                {
                    "method": "callback/request",
                    "id": "key",
                    "params": {
                        "kind": "function_tool",
                        "thread_id": "root",
                        "turn_id": thread.turn_id,
                        "call_id": "call",
                        "details": {"tool": "record", "arguments": {"value": 7}},
                    },
                }
            )
            result = await asyncio.wait_for(stream.get_final_result(), 2)
            assert calls == [7]
            assert thread.answers[0][1]["contentItems"][0]["text"] == "recorded"
            assert result.session_id == key
            assert "fixture-only" not in store.rows[key]


async def test_two_first_creators_cannot_both_open_native(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    class RacingStore(Store):
        def __init__(self) -> None:
            super().__init__()
            self.first = asyncio.Event()
            self.both = asyncio.Event()

        async def load(self, session_id: str) -> str | None:
            value = await super().load(session_id)
            if not self.first.is_set():
                self.first.set()
                await self.both.wait()
            else:
                self.both.set()
            return value

    store = RacingStore()
    shared = uuid4()
    ids = iter([shared, shared])
    monkeypatch.setattr(live, "uuid4", lambda: next(ids, uuid4()))
    first, second = (Session(None, CodexProvider(), store=store) for _ in range(2))
    assert first.id == second.id

    async def open_session(session: Session) -> str:
        try:
            async with session:
                return "opened"
        except RunError as error:
            return error.code

    outcomes = await asyncio.wait_for(asyncio.gather(open_session(first), open_session(second)), 2)
    assert outcomes.count("opened") == 1
    assert len(runtime.threads) == 1


async def test_wrong_terminal_identity_keeps_last_settled_state(runtime: Runtime) -> None:
    async with Session(None, CodexProvider()) as session:
        async with session.stream("one") as stream:
            await anext(stream)
            thread = runtime.threads[0]
            thread.events.put_nowait({"result": {"turn_id": "different"}})
            with pytest.raises(EngineError, match="terminal turn"):
                await stream.get_final_result()
        assert session.snapshot() is None
        assert thread.closed == 1


@pytest.mark.parametrize("fail", [False, True])
async def test_transaction_exit_precedes_publication(runtime: Runtime, fail: bool) -> None:
    from contextlib import asynccontextmanager

    committing, release = asyncio.Event(), asyncio.Event()

    class LockedStore(Store):
        value: str | None = None
        pause = False

        @asynccontextmanager
        async def lock(self, session_id: str) -> AsyncIterator[SimpleNamespace]:
            row = SimpleNamespace(value=self.value)
            yield row
            if self.pause:
                committing.set()
                await release.wait()
                if fail:
                    raise OSError("commit failed")
            self.value = row.value

    store = LockedStore()
    async with Session(None, CodexProvider(), store=store) as session:
        saved = session.snapshot()
        store.pause = True
        thread = runtime.threads[0]
        run = asyncio.create_task(session.run("new"))
        await thread.submitting.wait()
        thread.finish()
        await asyncio.wait_for(committing.wait(), 2)
        assert not run.done() and session.snapshot() == saved
        release.set()
        if fail:
            with pytest.raises(OSError, match="commit failed"):
                await run
            assert session.snapshot() == saved
        else:
            result = await run
            assert session.snapshot() == result.state
        assert not store.rows
        assert store.value is not None
        assert json.loads(store.value)["state"] == session.snapshot()


async def test_shutdown_from_nested_callback_does_not_deadlock(runtime: Runtime) -> None:
    session = Session(None, CodexProvider())

    async def shutdown(params: dict[str, Any]) -> bool:
        await asyncio.gather(session.close())
        return True

    runtime.respond = shutdown  # type: ignore[method-assign]
    async with session:
        thread = runtime.threads[0]
        run = asyncio.create_task(session.run("one"))
        await thread.submitting.wait()
        thread.callback("close")
        with pytest.raises(RunError) as aborted:
            await asyncio.wait_for(run, 2)
        assert aborted.value.code == "turn_aborted"
    assert thread.closed == runtime.managers_closed == 1


@pytest.mark.parametrize("backend", ["memory", "sqlite"])
async def test_locked_store_resume_busy_rollback_and_runner_isolation(
    runtime: Runtime, tmp_path: Path, backend: str
) -> None:
    from agents.memory._checkpoint_stores import InMemorySessionStore, SQLiteSessionStore

    store = (
        InMemorySessionStore() if backend == "memory" else SQLiteSessionStore(tmp_path / "state")
    )
    other = store if backend == "memory" else SQLiteSessionStore(tmp_path / "state")
    provider = CodexProvider()
    async with Session(None, provider, store=store) as session:
        key = session.id
        assert await store.load(key) is None
        async with session.stream("first") as stream:
            await anext(stream)
            with pytest.raises(RunError) as busy:
                async with Session(None, provider, store=other, session_id=key):
                    pytest.fail("Opened a busy session")
            assert busy.value.code == "conversation_busy"
            runtime.threads[0].finish()
            saved = (await stream.get_final_result()).state
        async with session.stream("unsettled") as stream:
            await anext(stream)
            runtime.threads[0].events.put_nowait({"error": {"message": "failed"}})
            with pytest.raises(RunError, match="failed"):
                await stream.get_final_result()
    async with Session(None, provider, store=other, session_id=key) as resumed:
        assert resumed.snapshot() == saved
        assert await other.load(key) is None


class SlowClaimStore(Store):
    def __init__(self) -> None:
        super().__init__()
        self.pause = False
        self.cancel_ack = False
        self.claiming, self.release = asyncio.Event(), asyncio.Event()

    async def save(self, session_id: str, value: str, *, expected: str | None) -> bool:
        if self.pause and json.loads(value)["status"] == "active":
            self.claiming.set()
            await self.release.wait()
            saved = await super().save(session_id, value, expected=expected)
            if self.cancel_ack:
                raise asyncio.CancelledError
            return saved
        return await super().save(session_id, value, expected=expected)


@pytest.mark.parametrize("ack", ["normal", "lost", "cancelled"])
async def test_cancelled_reopen_releases_its_claim(runtime: Runtime, ack: str) -> None:
    store = SlowClaimStore()
    provider = CodexProvider()
    async with Session(None, provider, store=store) as original:
        key, saved = original.id, original.snapshot()
    before = store.rows[key]

    async def reopen() -> None:
        async with Session(None, provider, store=store, session_id=key):
            pytest.fail("Cancelled open reached the caller")

    store.pause = True
    store.lose_ack = ack == "lost"
    store.cancel_ack = ack == "cancelled"
    opening = asyncio.create_task(reopen())
    await asyncio.wait_for(store.claiming.wait(), 2)
    if not store.cancel_ack:
        opening.cancel()
    store.release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(opening, 2)
    assert len(runtime.threads) == 1
    assert store.rows[key] == before
    store.pause = False
    async with Session(None, provider, store=store, session_id=key) as resumed:
        assert resumed.snapshot() == saved


@pytest.mark.parametrize("cancel", [False, True])
async def test_failed_reopen_waits_for_manager_close_before_release(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch, cancel: bool
) -> None:
    store, provider = Store(), CodexProvider()
    async with Session(None, provider, store=store) as original:
        key, saved = original.id, original.snapshot()
    before = store.rows[key]
    starting, closing, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original_close = runtime.close

    async def start(*args: Any) -> None:
        starting.set()
        if cancel:
            await asyncio.Future()
        raise ConnectionError("executor unavailable")

    async def close() -> None:
        closing.set()
        await release.wait()
        await original_close()

    async def reopen() -> None:
        async with Session(None, provider, store=store, session_id=key):
            pytest.fail("Failed open reached the caller")

    with monkeypatch.context() as patch:
        patch.setattr(runtime, "start_thread", start)
        patch.setattr(runtime, "close", close)
        task = asyncio.create_task(reopen())
        await asyncio.wait_for(starting.wait(), 2)
        if cancel:
            task.cancel()
        try:
            await asyncio.wait_for(closing.wait(), 2)
            with pytest.raises(RunError) as busy:
                await reopen()
            assert busy.value.code == "conversation_busy"
        finally:
            release.set()
            with pytest.raises(asyncio.CancelledError if cancel else ConnectionError):
                await asyncio.wait_for(task, 2)
    assert store.rows[key] == before
    async with Session(None, provider, store=store, session_id=key) as resumed:
        assert resumed.snapshot() == saved


async def test_cancel_during_claim_never_submits(runtime: Runtime) -> None:
    store = SlowClaimStore()
    async with Session(None, CodexProvider(), store=store) as session:
        saved = session.snapshot()
        store.pause = True
        run = asyncio.create_task(session.run("never submit"))
        await asyncio.wait_for(store.claiming.wait(), 2)
        run.cancel()
        # The caller's cancellation reaches the stream before the claim can finish.
        store.release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(run, 2)
        assert not runtime.threads[0].starts
        assert session.snapshot() == saved
        async with Session(None, CodexProvider(), store=store, session_id=session.id) as resumed:
            assert resumed.snapshot() == saved


async def test_abandoned_stream_releases_paused_turn(runtime: Runtime) -> None:
    async with Session(None, CodexProvider()) as session:
        thread = runtime.threads[0]
        stopped = asyncio.Event()
        interrupt = thread.interrupt

        async def observed_interrupt() -> None:
            await interrupt()
            stopped.set()

        thread.interrupt = observed_interrupt  # type: ignore[method-assign]
        async for event in session.stream("abandoned"):
            assert event.type == "turn_started"
            break
        await asyncio.wait_for(stopped.wait(), 2)
        await session.interrupt()
        assert snapshot(session)["items"] == ["abandoned"]


async def test_failed_reader_keeps_lock_until_native_close(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agents.memory._checkpoint_stores import InMemorySessionStore

    closing, release = asyncio.Event(), asyncio.Event()
    original = Thread.close

    async def delayed_close(thread: Thread) -> None:
        if thread is runtime.threads[0]:
            closing.set()
            await release.wait()
        await original(thread)

    monkeypatch.setattr(Thread, "close", delayed_close)
    store = InMemorySessionStore()
    async with Session(None, CodexProvider(), store=store) as session:
        thread = runtime.threads[0]
        run = asyncio.create_task(session.run("one"))
        await thread.submitting.wait()
        thread.events.put_nowait({"error": {"message": "failed"}})
        try:
            await asyncio.wait_for(closing.wait(), 2)
            with pytest.raises(RunError) as busy:
                async with Session(None, CodexProvider(), store=store, session_id=session.id):
                    pytest.fail("Reopened while the failed native root was closing")
            assert busy.value.code == "conversation_busy"
        finally:
            release.set()
            with pytest.raises(RunError, match="failed"):
                await run
        async with Session(None, CodexProvider(), store=store, session_id=session.id) as resumed:
            assert snapshot(resumed)["items"] == []


@pytest.mark.parametrize("backend", ["memory", "sqlite"])
async def test_keyed_first_turn_excludes_competitors_until_result(
    runtime: Runtime, tmp_path: Path, backend: str
) -> None:
    from contextlib import aclosing

    from agents.memory._checkpoint_stores import InMemorySessionStore, SQLiteSessionStore

    store = InMemorySessionStore() if backend == "memory" else SQLiteSessionStore(tmp_path / "keys")
    other = store if backend == "memory" else SQLiteSessionStore(tmp_path / "keys")
    provider = CodexProvider()

    def stream(text: str, key: str = "booking", target: Any = other):
        return live.stream_conversation(None, provider, text, store=target, conversation_id=key)

    async with aclosing(stream("first", target=store)) as first:
        await anext(first)
        with pytest.raises(RunError) as busy:
            await anext(stream("competing"))
        assert busy.value.code == "conversation_busy"
        assert len(runtime.threads) == 1
        async with aclosing(stream("independent", "different")) as independent:
            await anext(independent)
            runtime.threads[-1].finish()
            assert (await anext(independent)).type == "result"
        runtime.threads[0].finish()
        result = await anext(first)
        assert isinstance(result, RunResult) and result.session_id == "booking"
        assert runtime.threads[0].closed == 1
        # The caller is still paused on the first terminal event while the next worker takes over.
        async with aclosing(stream("second")) as second:
            await anext(second)
            assert runtime.threads[-1].items == ["first"]
            runtime.threads[-1].finish()
            assert (await anext(second)).type == "result"
    assert await store.load("booking") is None


async def test_keyed_close_and_cancellation_discard_unsettled_turns(runtime: Runtime) -> None:
    from contextlib import aclosing

    from agents.memory._checkpoint_stores import InMemorySessionStore

    store = InMemorySessionStore()
    provider = CodexProvider()

    def stream(text: str):
        return live.stream_conversation(None, provider, text, store=store, conversation_id="key")

    async with aclosing(stream("abandon first create")) as first:
        await anext(first)
    async with store.lock("key") as row:
        assert row.value is None
    async with aclosing(stream("keep")) as accepted:
        await anext(accepted)
        runtime.threads[-1].finish()
        assert (await anext(accepted)).type == "result"
    async with aclosing(stream("discard close")) as closed:
        await anext(closed)
    entered = asyncio.Event()

    async def consume() -> None:
        async with aclosing(stream("discard cancellation")) as events:
            async for _ in events:
                entered.set()

    task = asyncio.create_task(consume())
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 2)
    async with aclosing(stream("resume")) as resumed:
        await anext(resumed)
        assert runtime.threads[-1].items == ["keep"]
        runtime.threads[-1].finish()
        assert (await anext(resumed)).type == "result"


async def test_keyed_rejects_cas_only_before_native_open(runtime: Runtime) -> None:
    stream = live.stream_conversation(
        None, CodexProvider(), "input", store=Store(), conversation_id="key"
    )
    with pytest.raises(ValueError, match="lock"):
        await anext(stream)
    assert not runtime.threads


async def test_keyed_cancellation_during_shutdown_holds_key_and_rolls_back(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agents.memory._checkpoint_stores import InMemorySessionStore

    closing, release = asyncio.Event(), asyncio.Event()
    original = Thread.close

    async def delayed_close(thread: Thread) -> None:
        closing.set()
        await release.wait()
        await original(thread)

    monkeypatch.setattr(Thread, "close", delayed_close)
    store = InMemorySessionStore()
    provider = CodexProvider()

    def stream():
        return live.stream_conversation(None, provider, "one", store=store, conversation_id="key")

    first = stream()
    await anext(first)
    runtime.threads[0].finish()
    terminal = asyncio.ensure_future(anext(first))
    try:
        await asyncio.wait_for(closing.wait(), 2)
        terminal.cancel()
        with pytest.raises(RunError) as busy:
            await anext(stream())
        assert busy.value.code == "conversation_busy"
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(terminal, 2)
    async with store.lock("key") as row:
        assert row.value is None
    assert runtime.threads[0].closed == 1


async def test_keyed_turn_uses_only_current_agent_and_cannot_adopt_explicit_record(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contextlib import aclosing

    from agents import function_tool
    from agents.memory._checkpoint_stores import InMemorySessionStore
    from agents.models._codex_session.bindings import bind

    monkeypatch.setattr(live, "bind", bind)

    @function_tool
    def previous() -> str:
        return "previous"

    provider = CodexProvider()
    store = InMemorySessionStore()
    original = Agent(name="original", tools=[previous])
    replacement = Agent(name="replacement")

    def keyed(agent: Agent[Any] | None, key: str):
        return live.stream_conversation(agent, provider, "turn", store=store, conversation_id=key)

    async with aclosing(keyed(original, "key")) as first:
        await anext(first)
        runtime.threads[-1].finish()
        result = await anext(first)
        assert isinstance(result, RunResult)
    async with aclosing(keyed(replacement, "key")) as second:
        await anext(second)
        assert "sdk_settings" not in result.state
        assert runtime.threads[-1].items == ["turn"]
        runtime.threads[-1].finish()
        assert (await anext(second)).type == "result"
    with pytest.raises(RunError):
        await anext(keyed(None, "key"))
    with pytest.raises(RunError):
        async with Session(original, provider, store=store, session_id="key"):
            pytest.fail("Keyed history is not an explicit session record")
    async with Session(original, provider, store=store) as explicit:
        key = explicit.id
        saved = explicit.snapshot()
    with pytest.raises(RunError):
        await anext(keyed(replacement, key))
    with pytest.raises(RunError, match="previous"):
        async with Session(replacement, provider, store=store, session_id=key):
            pytest.fail("Missing handler was accepted")
    async with Session(original, provider, store=store, session_id=key) as resumed:
        assert resumed.snapshot() == saved


async def test_one_shot_releases_root_before_result_and_resumes_state(runtime: Runtime) -> None:
    from contextlib import aclosing

    provider = CodexProvider()
    async with aclosing(live.stream_conversation(None, provider, "first")) as first:
        await anext(first)
        runtime.threads[0].finish()
        result = await anext(first)
        assert isinstance(result, RunResult)
        assert runtime.threads[0].closed == runtime.managers_closed == 1
    async with aclosing(
        live.stream_conversation(None, provider, "next", state=result.state)
    ) as second:
        await anext(second)
        assert runtime.threads[-1].items == ["first"]
        runtime.threads[-1].finish()
        resumed = await anext(second)
        assert isinstance(resumed, RunResult)
        assert resumed.state["items"] == ["first", "next"]
        assert runtime.threads[-1].closed == 1


async def test_one_shot_reports_shutdown_failure_before_result(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contextlib import aclosing

    async def failed_close(thread: Thread) -> None:
        raise OSError("shutdown failed")

    monkeypatch.setattr(Thread, "close", failed_close)
    async with aclosing(live.stream_conversation(None, CodexProvider(), "turn")) as events:
        await anext(events)
        runtime.threads[0].finish()
        with pytest.raises(OSError, match="shutdown failed"):
            await anext(events)
    assert runtime.managers_closed == 1


async def test_one_shot_rejects_ambiguous_storage_before_open(runtime: Runtime) -> None:
    from agents.memory._checkpoint_stores import InMemorySessionStore

    provider = CodexProvider()
    store = InMemorySessionStore()
    async with store.lock("key"):
        for mixed in ({"storage": store}, {"session_id": "id"}):
            with pytest.raises(ValueError):
                await anext(
                    live.stream_conversation(
                        None, provider, "turn", store=store, conversation_id="key", **mixed
                    )
                )
    for options in (
        {"store": Store()},
        {"conversation_id": "key"},
        {"store": Store(), "conversation_id": "key", "state": {}},
    ):
        with pytest.raises(ValueError):
            await anext(live.stream_conversation(None, provider, "turn", **options))
    assert not runtime.threads


async def test_explicit_one_shot_preserves_commit_when_close_fails(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from agents.memory._checkpoint_stores import SQLiteSessionStore
    from agents.models._codex_session.events import TurnStream

    provider = CodexProvider()
    storage = SQLiteSessionStore(tmp_path / "sessions")
    seed = {"version": 1, "thread_id": "root", "items": ["seed"]}

    def run(text: str, **options: Any) -> TurnStream:
        return TurnStream(
            live.stream_conversation(None, provider, text, storage=storage, **options)
        )

    async with run("first", state=seed) as first:
        await anext(first)
        runtime.threads[-1].finish()
        saved = await first.get_final_result()
        assert saved.state["items"] == ["seed", "first"]

    close = Thread.close

    async def fail_after_close(thread: Thread) -> None:
        await close(thread)
        raise OSError("shutdown failed")

    with monkeypatch.context() as patch:
        patch.setattr(Thread, "close", fail_after_close)
        async with run("second", session_id=saved.session_id) as second:
            await anext(second)
            runtime.threads[-1].finish()
            with pytest.raises(OSError, match="shutdown failed"):
                await anext(second)
            with pytest.raises(EngineError, match="before the result"):
                await second.get_final_result()

    async with Session(None, provider, store=storage, session_id=saved.session_id) as resumed:
        assert snapshot(resumed)["items"] == ["seed", "first", "second"]
