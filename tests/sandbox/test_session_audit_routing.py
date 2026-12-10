from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path

import pytest

from agents.sandbox.session import (
    CallbackSink,
    ChainedSink,
    Instrumentation,
    SandboxSession,
    SandboxSessionEvent,
    SandboxSessionStartEvent,
    WorkspaceJsonlSink,
)
from agents.sandbox.session.base_sandbox_session import BaseSandboxSession
from agents.sandbox.session.sinks import DeliveryMode, EventSink
from agents.sandbox.types import ExecResult, User
from agents.testing import scripted_sandbox_session


class MemorySession(BaseSandboxSession):
    """Exercise workspace buffering and lifecycle without files, processes, or providers."""

    def __init__(self) -> None:
        self.state = scripted_sandbox_session().state
        self.files: dict[Path, bytes] = {}
        self.active = True

    async def start(self) -> None:
        self.active = True

    async def stop(self) -> None:
        self.active = False

    async def shutdown(self) -> None:
        self.active = False

    async def running(self) -> bool:
        return self.active

    async def read(self, path: Path, *, user: str | User | None = None) -> io.IOBase:
        if path not in self.files:
            raise FileNotFoundError(path)
        return io.BytesIO(self.files[path])

    async def write(self, path: Path, data: io.IOBase, *, user: str | User | None = None) -> None:
        self.files[path] = data.read()

    async def _exec_internal(
        self, *command: str | Path, timeout: float | None = None
    ) -> ExecResult:
        raise AssertionError("No process operations in audit routing tests.")

    async def persist_workspace(self) -> io.IOBase:
        return io.BytesIO()

    async def hydrate_workspace(self, data: io.IOBase) -> None:
        raise AssertionError("No archive operations in audit routing tests.")


def event(session: BaseSandboxSession, marker: str) -> SandboxSessionStartEvent:
    return SandboxSessionStartEvent(
        session_id=session.state.session_id,
        seq=1,
        op="write",
        span_id=marker,
        data={"sentinel": marker},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["sync", "async", "best_effort"])
async def test_shared_callback_routes_wrappers_and_direct_users(mode: DeliveryMode) -> None:
    seen: list[tuple[SandboxSessionEvent, BaseSandboxSession]] = []
    first, second = MemorySession(), MemorySession()
    sink = CallbackSink(lambda e, s: seen.append((e, s)), mode=mode, on_error="log")
    instrumentation = Instrumentation(sinks=[sink])
    a = SandboxSession(first, instrumentation=instrumentation)
    b = SandboxSession(second, instrumentation=instrumentation)
    await a.write(Path("first"), io.BytesIO(b"a"))
    await b.write(Path("second"), io.BytesIO(b"b"))
    await instrumentation.flush()
    assert len(seen) == 4
    assert all(s is (first if e.session_id == first.state.session_id else second) for e, s in seen)
    direct = event(first, "direct")
    sink.bind(first)
    await sink.handle(direct)
    await b.write(Path("second-again"), io.BytesIO(b"b"))
    await instrumentation.flush()
    assert seen[4] == (direct, first)
    assert all(s is second for _, s in seen[5:])


@pytest.mark.asyncio
async def test_shared_workspace_preserves_each_pending_buffer_and_direct_binding() -> None:
    first, second = MemorySession(), MemorySession()
    sink = WorkspaceJsonlSink(flush_every=100, mode="sync", on_error="raise", ephemeral=True)
    instrumentation = Instrumentation(sinks=[sink])
    a = SandboxSession(first, instrumentation=instrumentation)
    await a.write(Path("a"), io.BytesIO(b"a"))
    b = SandboxSession(second, instrumentation=instrumentation)
    await b.write(Path("b"), io.BytesIO(b"b"))
    await a.stop()
    await b.stop()
    for inner in (first, second):
        path = Path(f"logs/events-{inner.state.session_id}.jsonl")
        records = [json.loads(line) for line in inner.files[path].splitlines()]
        assert [r["phase"] for r in records] == ["start", "finish", "start"]
        assert all(r["session_id"] == str(inner.state.session_id) for r in records)
        assert path in inner._persist_workspace_skip_relpaths()
    # Direct users retain ordinary bind/handle delivery and buffered stop records.
    first.active = True
    sink.bind(first)
    await sink.handle(event(first, "direct"))
    await sink.handle(
        SandboxSessionStartEvent(
            session_id=first.state.session_id, seq=2, op="stop", span_id="direct-stop"
        )
    )
    records = [
        json.loads(line)
        for line in first.files[Path(f"logs/events-{first.state.session_id}.jsonl")].splitlines()
    ]
    assert [r["span_id"] for r in records[-2:]] == ["direct", "direct-stop"]
    assert all(r["session_id"] == str(first.state.session_id) for r in records)


@pytest.mark.asyncio
@pytest.mark.parametrize("nested", [False, True])
async def test_shared_chained_sinks_keep_custom_identity_order_and_direct_calls(
    nested: bool,
) -> None:
    a_inner, b_inner, direct_inner = MemorySession(), MemorySession(), MemorySession()
    direct_seen: list[BaseSandboxSession] = []
    direct = CallbackSink(lambda e, s: direct_seen.append(s))
    direct.bind(direct_inner)
    order: list[tuple[str, BaseSandboxSession]] = []

    class CustomSink(EventSink):
        mode = "best_effort"
        on_error = "raise"
        payload_policy = None

        def bind(self, session: BaseSandboxSession) -> None:
            self.bound = session

        async def handle(self, e: SandboxSessionEvent) -> None:
            order.append(("custom", self.bound))
            await direct.handle(e)

    custom = CustomSink()

    async def callback(e: SandboxSessionEvent, s: BaseSandboxSession) -> None:
        order.append(("callback", s))
        await direct.handle(e)

    callback_sink = CallbackSink(callback, mode="best_effort")
    chain = ChainedSink(custom, callback_sink)
    if nested:
        # Nested groups use ChainedSink's direct fallback; callers bind their custom sinks.
        custom.bind(b_inner)
        callback_sink.bind(b_inner)
        chain = ChainedSink(chain)
    instrumentation = Instrumentation(sinks=[chain])
    a = SandboxSession(a_inner, instrumentation=instrumentation)
    b = SandboxSession(b_inner, instrumentation=instrumentation)
    await a.write(Path("a"), io.BytesIO(b"a"))
    await b.write(Path("b"), io.BytesIO(b"b"))
    assert instrumentation.sinks[0] is chain
    group = chain.sinks[0] if nested else chain
    assert isinstance(group, ChainedSink)
    assert group.sinks == [custom, callback_sink]
    assert callback_sink._callback is callback
    assert [kind for kind, _ in order] == ["custom", "callback"] * 4
    assert [s for kind, s in order if kind == "custom"] == [b_inner] * 4
    assert [s for kind, s in order if kind == "callback"] == [a_inner, a_inner, b_inner, b_inner]
    assert direct_seen == [direct_inner] * 8


@pytest.mark.asyncio
async def test_queued_callback_keeps_origin_and_close_flushes_inflight_deliveries() -> None:
    first, second = MemorySession(), MemorySession()
    entered, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
    seen: list[tuple[SandboxSessionEvent, BaseSandboxSession]] = []

    async def callback(e: SandboxSessionEvent, s: BaseSandboxSession) -> None:
        if e.op == "write" and e.phase == "start" and e.session_id == first.state.session_id:
            entered.set()
            await release.wait()
            finished.set()
        seen.append((e, s))

    sink = CallbackSink(callback, mode="best_effort", on_error="raise")
    instrumentation = Instrumentation(sinks=[sink])
    a = SandboxSession(first, instrumentation=instrumentation)
    await a.write(Path("a"), io.BytesIO(b"a"))
    await entered.wait()
    b = SandboxSession(second, instrumentation=instrumentation)
    await b.write(Path("b"), io.BytesIO(b"b"))
    close = asyncio.create_task(a.aclose())
    try:
        # The close operation must reach flush and wait for the suspended callback.
        closing = asyncio.Event()
        original_flush = instrumentation.flush

        async def flush() -> None:
            closing.set()
            await original_flush()

        instrumentation.flush = flush  # type: ignore[method-assign]
        await closing.wait()
        assert not close.done()
    finally:
        release.set()
        await close
    assert finished.is_set()
    await b.write(Path("survivor"), io.BytesIO(b"survives"))
    await instrumentation.flush()
    assert len([e for e, _ in seen if e.op == "write"]) == 6
    assert all(s is (first if e.session_id == first.state.session_id else second) for e, s in seen)
    assert second.files[Path("survivor")] == b"survives"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["sync", "async", "best_effort"])
async def test_workspace_captures_session_across_read_await_and_rebind(mode: DeliveryMode) -> None:
    first, second = MemorySession(), MemorySession()
    entered, release = asyncio.Event(), asyncio.Event()
    original_read = first.read

    async def read(path: Path, *, user: str | User | None = None) -> io.IOBase:
        entered.set()
        await release.wait()
        return await original_read(path, user=user)

    first.read = read  # type: ignore[method-assign]
    sink = WorkspaceJsonlSink(mode=mode, on_error="log")
    instrumentation = Instrumentation(sinks=[sink])
    a = SandboxSession(first, instrumentation=instrumentation)
    task = asyncio.create_task(a.write(Path("a"), io.BytesIO(b"a")))
    await entered.wait()
    b = SandboxSession(second, instrumentation=instrumentation)
    sibling = asyncio.create_task(b.write(Path("b"), io.BytesIO(b"b")))
    release.set()
    await asyncio.gather(task, sibling)
    await instrumentation.flush()
    for inner in (first, second):
        records = [
            json.loads(line)
            for line in inner.files[
                Path(f"logs/events-{inner.state.session_id}.jsonl")
            ].splitlines()
        ]
        assert len(records) == 2
        assert all(r["session_id"] == str(inner.state.session_id) for r in records)


@pytest.mark.asyncio
async def test_disabled_workspace_stays_disabled_after_other_session_binding() -> None:
    first, second = MemorySession(), MemorySession()
    sink = WorkspaceJsonlSink(max_bytes=1, mode="sync", on_error="raise")
    instrumentation = Instrumentation(sinks=[sink])
    a = SandboxSession(first, instrumentation=instrumentation)
    with pytest.raises(RuntimeError, match="sandbox event sink failed"):
        await a.write(Path("a"), io.BytesIO(b"a"))
    b = SandboxSession(second, instrumentation=instrumentation)
    await b.write(Path("b"), io.BytesIO(b"b"))
    sink.bind(first)
    await sink.handle(event(first, "disabled"))
    assert not any(
        str(path).startswith("logs/") for inner in (first, second) for path in inner.files
    )
    assert not sink._buf


@pytest.mark.asyncio
async def test_workspace_direct_rebind_does_not_transfer_pending_records() -> None:
    first, second = MemorySession(), MemorySession()
    sink = WorkspaceJsonlSink(flush_every=2, mode="sync", on_error="raise")
    sink.bind(first)
    await sink.handle(event(first, "first-pending"))
    sink.bind(second)
    await sink.handle(event(second, "second-pending"))
    assert not first.files and not second.files
    sink.bind(first)
    await sink.handle(event(first, "first-flush"))
    sink.bind(second)
    await sink.handle(event(second, "second-flush"))
    for inner, markers in (
        (first, ["first-pending", "first-flush"]),
        (second, ["second-pending", "second-flush"]),
    ):
        records = [
            json.loads(line)
            for line in inner.files[
                Path(f"logs/events-{inner.state.session_id}.jsonl")
            ].splitlines()
        ]
        assert [r["span_id"] for r in records] == markers


@pytest.mark.asyncio
async def test_shared_workspace_uses_session_identity_without_retaining_old_sessions() -> None:
    import gc
    import weakref

    class UnhashableSession(MemorySession):
        __hash__ = None  # type: ignore[assignment]

        def __eq__(self, other: object) -> bool:
            return isinstance(other, UnhashableSession)

    first, second = UnhashableSession(), UnhashableSession()
    sink = WorkspaceJsonlSink(mode="sync", on_error="raise")
    a = SandboxSession(first, instrumentation=Instrumentation(sinks=[sink]))
    b = SandboxSession(second, instrumentation=Instrumentation(sinks=[sink]))
    await a.write(Path("a"), io.BytesIO(b"a"))
    await b.write(Path("b"), io.BytesIO(b"b"))
    assert len(first.files) == len(second.files) == 2
    old = weakref.ref(first)
    del a, first
    gc.collect()
    assert old() is None
    await b.write(Path("survivor"), io.BytesIO(b"b"))


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_callback_failure_restores_context_and_sibling_survives(cancel: bool) -> None:
    first, second = MemorySession(), MemorySession()
    entered = asyncio.Event()
    seen: list[BaseSandboxSession] = []

    async def callback(e: SandboxSessionEvent, s: BaseSandboxSession) -> None:
        if e.session_id == first.state.session_id and e.op == "write":
            if cancel:
                entered.set()
                await asyncio.Event().wait()
            raise ValueError("synthetic failure")
        seen.append(s)

    sink = CallbackSink(callback)
    instrumentation = Instrumentation(sinks=[sink])
    a = SandboxSession(first, instrumentation=instrumentation)
    b = SandboxSession(second, instrumentation=instrumentation)
    if cancel:
        task = asyncio.create_task(a.write(Path("a"), io.BytesIO(b"a")))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(RuntimeError, match="sandbox event sink failed"):
            await a.write(Path("a"), io.BytesIO(b"a"))
    await sink.handle(event(second, "direct-after-failure"))
    await b.write(Path("survivor"), io.BytesIO(b"b"))
    assert seen == [second] * 3


@pytest.mark.asyncio
async def test_no_sinks_and_late_added_builtin_sink() -> None:
    inner = MemorySession()
    instrumentation = Instrumentation()
    wrapped = SandboxSession(inner, instrumentation=instrumentation)
    await wrapped.write(Path("before"), io.BytesIO(b"a"))
    seen: list[BaseSandboxSession] = []
    sink = CallbackSink(lambda e, s: seen.append(s))
    instrumentation.add_sink(sink)
    await wrapped.write(Path("after"), io.BytesIO(b"b"))
    assert seen == [inner, inner]
    # A scoped delivery does not implicitly bind direct users of a late-added sink.
    with pytest.raises(RuntimeError, match="requires a bound session"):
        await sink.handle(event(inner, "unbound-direct"))


@pytest.mark.asyncio
async def test_direct_workspace_delivery_keeps_session_across_await_and_rebind() -> None:
    first, second = MemorySession(), MemorySession()
    entered, release = asyncio.Event(), asyncio.Event()
    original_read = first.read

    async def read(path: Path, *, user: str | User | None = None) -> io.IOBase:
        entered.set()
        await release.wait()
        return await original_read(path, user=user)

    first.read = read  # type: ignore[method-assign]
    sink = WorkspaceJsonlSink(mode="sync", on_error="raise")
    sink.bind(first)
    delivery = asyncio.create_task(sink.handle(event(first, "first")))
    await entered.wait()
    sink.bind(second)
    sibling = asyncio.create_task(sink.handle(event(second, "second")))
    release.set()
    await asyncio.gather(delivery, sibling)
    for inner, marker in ((first, "first"), (second, "second")):
        records = [
            json.loads(line)
            for line in inner.files[
                Path(f"logs/events-{inner.state.session_id}.jsonl")
            ].splitlines()
        ]
        assert [r["span_id"] for r in records] == [marker]
        assert records[0]["session_id"] == str(inner.state.session_id)


@pytest.mark.asyncio
async def test_callback_subclass_keeps_override_and_unrelated_direct_binding() -> None:
    first, second, direct_inner = MemorySession(), MemorySession(), MemorySession()
    seen: list[BaseSandboxSession] = []
    direct_seen: list[BaseSandboxSession] = []
    direct = CallbackSink(lambda e, s: direct_seen.append(s))
    direct.bind(direct_inner)

    class CustomCallback(CallbackSink):
        async def handle(self, e: SandboxSessionEvent) -> None:
            await direct.handle(e)
            await super().handle(e)

    sink = CustomCallback(lambda e, s: seen.append(s))
    a = SandboxSession(first, instrumentation=Instrumentation(sinks=[sink]))
    b = SandboxSession(second, instrumentation=Instrumentation(sinks=[sink]))
    await a.write(Path("a"), io.BytesIO(b"a"))
    await b.write(Path("b"), io.BytesIO(b"b"))
    assert seen == [first, first, second, second]
    assert direct_seen == [direct_inner] * 4


@pytest.mark.asyncio
async def test_subclass_nested_delivery_uses_the_independent_workspace() -> None:
    outer, independent = MemorySession(), MemorySession()
    outbox = WorkspaceJsonlSink(mode="sync", on_error="raise")
    outbox.bind(independent)
    instrumentation = Instrumentation(sinks=[outbox])
    chain = ChainedSink(outbox)
    pending: list[asyncio.Task[None]] = []
    seen: list[BaseSandboxSession] = []

    class ForwardingCallback(CallbackSink):
        async def handle(self, e: SandboxSessionEvent) -> None:
            if e.phase == "start":
                await instrumentation.emit(event(independent, "independent"))
                await chain.handle(event(independent, "chained"))
                pending.append(
                    asyncio.create_task(instrumentation.emit(event(independent, "task")))
                )
            await super().handle(e)

    sink = ForwardingCallback(lambda e, s: seen.append(s))
    wrapper = SandboxSession(outer, instrumentation=Instrumentation(sinks=[sink]))
    await wrapper.write(Path("outer"), io.BytesIO(b"data"))
    await asyncio.gather(*pending)
    assert seen == [outer, outer]
    assert outer.files == {Path("outer"): b"data"}
    path = Path(f"logs/events-{independent.state.session_id}.jsonl")
    assert [json.loads(line)["span_id"] for line in independent.files[path].splitlines()] == [
        "independent",
        "chained",
        "task",
    ]
