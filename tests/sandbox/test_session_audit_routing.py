from __future__ import annotations

import asyncio
import io
import json
import sys
from copy import copy
from pathlib import Path
from uuid import uuid4

import pytest

from agents.sandbox import LocalSnapshotSpec
from agents.sandbox.errors import WorkspaceArchiveReadError
from agents.sandbox.manifest import Manifest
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
@pytest.mark.skipif(sys.platform == "win32", reason="Unix local sandbox is Unix-specific")
@pytest.mark.parametrize(
    "checkpoint", ["live", "streamed", "json", "replacement", "entry", "client"]
)
async def test_runner_resumes_only_live_workspace_records(tmp_path: Path, checkpoint: str) -> None:
    from agents import RunConfig, Runner, RunState, function_tool
    from agents.sandbox import SandboxAgent, SandboxRunConfig
    from agents.sandbox.sandboxes.unix_local import UnixLocalSandboxClient
    from agents.sandbox.session import JsonlOutboxSink
    from agents.sandbox.snapshot import NoopSnapshotSpec
    from agents.testing import ScriptedModel, assistant_message, function_call

    @function_tool(needs_approval=True)
    def approve_me() -> str:
        return "approved"

    root = tmp_path / "workspace"
    outbox = tmp_path / "host.jsonl"
    instrumentation = Instrumentation(
        sinks=[JsonlOutboxSink(outbox, mode="sync"), WorkspaceJsonlSink(mode="sync")]
    )
    client = UnixLocalSandboxClient(inherit_host_environment=False, instrumentation=instrumentation)
    agent = SandboxAgent(
        name="worker",
        tools=[approve_me],
        capabilities=[],
        model=ScriptedModel(
            [[function_call("approve_me", {}, call_id="approval")], [assistant_message("done")]]
        ),
    )
    config = RunConfig(
        tracing_disabled=True,
        sandbox=SandboxRunConfig(
            client=client, manifest=Manifest(root=str(root)), snapshot=NoopSnapshotSpec()
        ),
    )
    if checkpoint == "streamed":
        streamed = Runner.run_streamed(agent, "start", run_config=config)
        async for _ in streamed.stream_events():
            pass
        state = streamed.to_state()
    else:
        result = await Runner.run(agent, "start", run_config=config)
        state = result.to_state()

    # The first shutdown finishes after the workspace stops accepting writes.
    finish = json.loads(outbox.read_bytes().splitlines()[-1])
    assert (finish["op"], finish["phase"]) == ("shutdown", "finish")
    path = root / "logs" / f"events-{finish['session_id']}.jsonl"
    if checkpoint == "json":
        state = await RunState.from_string(agent, state.to_string())
    elif checkpoint == "replacement":
        assert state._sandbox is not None
        state._sandbox = json.loads(json.dumps(state._sandbox))
    elif checkpoint == "entry":
        assert state._sandbox is not None
        entry = state._sandbox["sessions_by_agent"][agent.name]
        entry["session_state"] = dict(entry["session_state"])
    elif checkpoint == "client":
        assert config.sandbox is not None
        config.sandbox.client = copy(client)

    state.approve(state.get_interruptions()[0])
    resumed = await Runner.run(agent, state, run_config=config)
    assert resumed.final_output == "done"
    rows = [json.loads(line) for line in path.read_bytes().splitlines()]
    assert all(row["session_id"] == finish["session_id"] for row in rows)
    assert rows.count(finish) == (1 if checkpoint in ("live", "streamed") else 0)


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="Unix local sandbox is Unix-specific")
@pytest.mark.parametrize("with_snapshot", [False, True])
async def test_workspace_audit_survives_unix_local_close_and_resume(
    tmp_path: Path, with_snapshot: bool
) -> None:
    from agents.sandbox.sandboxes.unix_local import UnixLocalSandboxClient

    root = tmp_path / "workspace"
    instrumentation = Instrumentation(sinks=[WorkspaceJsonlSink()])
    client = UnixLocalSandboxClient(inherit_host_environment=False, instrumentation=instrumentation)
    first = await client.create(
        manifest=Manifest(root=str(root)),
        snapshot=LocalSnapshotSpec(base_path=tmp_path / "snapshots") if with_snapshot else None,
    )
    async with first:
        await first.write(Path("first"), io.BytesIO(b"saved"))
    assert (root / "first").read_bytes() == b"saved"
    if with_snapshot:
        (root / "first").write_bytes(b"changed after snapshot")

    # Closing can leave accepted events buffered while the workspace is stopped.
    resumed = await client.resume(first.state)
    assert resumed.state.session_id == first.state.session_id
    async with resumed:
        assert (root / "first").read_bytes() == b"saved"
        await resumed.write(Path("second"), io.BytesIO(b"new"))
        await resumed.stop()
        await instrumentation.flush()
        assert (root / "first").read_bytes() == b"saved"
        assert (root / "second").read_bytes() == b"new"
        log = root / "logs" / f"events-{first.state.session_id}.jsonl"
        records = [json.loads(line) for line in log.read_bytes().splitlines()]
        assert all(record["session_id"] == str(first.state.session_id) for record in records)
        assert any(record["op"] == "shutdown" and record["phase"] == "finish" for record in records)
        for path in ("first", "second"):
            assert [
                record["phase"]
                for record in records
                if record["op"] == "write" and record["data"].get("path") == path
            ] == ["start", "finish"]


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="Unix local sandbox is Unix-specific")
@pytest.mark.parametrize("change", ["round_trip", "root", "session_id"])
async def test_pending_audit_requires_the_same_live_local_workspace(
    tmp_path: Path, change: str
) -> None:
    from agents.sandbox.sandboxes.unix_local import UnixLocalSandboxClient

    client = UnixLocalSandboxClient(inherit_host_environment=False)
    root = tmp_path / "workspace"
    first = await client.create(manifest=Manifest(root=str(root)))
    old, new = Path("old.jsonl"), Path("new.jsonl")
    sink = WorkspaceJsonlSink(workspace_relpath=old, ephemeral=True)
    sink.bind(first)
    await sink.handle(event(first, "pending"))
    state = first.state
    if change == "round_trip":
        other = client.deserialize_session_state(client.serialize_session_state(state))
        assert other == state
    elif change == "root":
        other = state.model_copy(update={"manifest": Manifest(root=str(tmp_path / "other"))})
    else:
        other = state.model_copy(update={"session_id": uuid4()})

    async with await client.resume(other) as unrelated:
        sink.bind(unrelated)
        await sink.handle(event(unrelated, "unrelated"))
        log = Path(other.manifest.root) / old
        assert [json.loads(line)["span_id"] for line in log.read_bytes().splitlines()] == [
            "unrelated"
        ]

    # The runtime updates the manifest with a shallow copy of the live state.
    sink.workspace_relpath = new
    async with await client.resume(
        state.model_copy(update={"manifest": state.manifest.model_copy()})
    ) as resumed:
        sink.bind(resumed)
        await sink.handle(event(resumed, "resumed"))
        assert [json.loads(line)["span_id"] for line in (root / new).read_bytes().splitlines()] == [
            "pending",
            "resumed",
        ]
        skipped = resumed._inner._persist_workspace_skip_relpaths()
        assert new in skipped
        assert old not in skipped


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["unchanged", "worker_url", "sandbox_id", "client", "copy"])
async def test_pending_audit_requires_the_same_cloudflare_client_and_destination(
    monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    from agents.extensions.sandbox.cloudflare import (
        CloudflareSandboxClient,
        CloudflareSandboxSession,
        CloudflareSandboxSessionState,
    )
    from agents.sandbox.snapshot import NoopSnapshot

    async def stopped(self: CloudflareSandboxSession) -> bool:
        return False

    monkeypatch.setattr(CloudflareSandboxSession, "running", stopped)
    client = CloudflareSandboxClient()
    state = CloudflareSandboxSessionState(
        session_id=uuid4(),
        manifest=Manifest(),
        snapshot=NoopSnapshot(id="snapshot"),
        worker_url="https://worker.example",
        sandbox_id="sandbox",
    )
    first = await client.resume(state)
    sink = WorkspaceJsonlSink(workspace_relpath=Path("audit.jsonl"))
    sink.bind(first)
    await sink.handle(event(first, "pending"))

    async def deliver(session: SandboxSession) -> list[str]:
        workspace = MemorySession()
        path = Path("audit.jsonl")
        workspace.files[path] = b'{"span_id":"persisted"}\n'
        monkeypatch.setattr(session._inner, "running", workspace.running)
        monkeypatch.setattr(session._inner, "read", workspace.read)
        monkeypatch.setattr(session._inner, "write", workspace.write)
        sink.bind(session)
        await sink.handle(event(session, "resumed"))
        await sink.handle(event(session, "again"))
        return [json.loads(line)["span_id"] for line in workspace.files[path].splitlines()]

    other = state.model_copy(update={"manifest": state.manifest.model_copy()})
    other_client = client
    if change == "worker_url":
        other.worker_url = "https://other-worker.example"
    elif change == "sandbox_id":
        other.sandbox_id = "different"
    elif change == "client":
        other_client = CloudflareSandboxClient()
    elif change == "copy":
        other_client = copy(client)
    markers = await deliver(await other_client.resume(other))
    if change != "unchanged":
        assert markers == ["persisted", "resumed", "again"]
        markers = await deliver(await client.resume(state))
    assert markers == ["persisted", "pending", "resumed", "again"]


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


@pytest.mark.asyncio
async def test_nested_chain_setup_preserves_direct_callback_binding() -> None:
    origin, direct = MemorySession(), MemorySession()
    bindings: list[BaseSandboxSession] = []
    seen: list[BaseSandboxSession] = []

    class BoundChain(ChainedSink):
        def bind(self, session: BaseSandboxSession) -> None:
            bindings.append(session)

    callback = CallbackSink(lambda e, session: seen.append(session))
    callback.bind(direct)
    instrumentation = Instrumentation(sinks=[ChainedSink(BoundChain(callback))])
    wrapped = SandboxSession(origin, instrumentation=instrumentation)
    assert bindings == [origin]
    await wrapped.write(Path("file"), io.BytesIO(b"saved"))
    await instrumentation.emit(event(direct, "standalone"))
    assert seen == [origin, origin, direct]


@pytest.mark.asyncio
async def test_nested_workspace_excludes_each_outbox_on_its_own_session() -> None:
    origin, direct = MemorySession(), MemorySession()
    path = Path("audit.jsonl")
    sink = WorkspaceJsonlSink(workspace_relpath=path, ephemeral=True, on_error="raise")
    sink.bind(direct)
    instrumentation = Instrumentation(sinks=[ChainedSink(ChainedSink(sink))])
    wrapped = SandboxSession(origin, instrumentation=instrumentation)
    await wrapped.write(Path("file"), io.BytesIO(b"saved"))
    await instrumentation.emit(event(direct, "standalone"))
    assert origin.files[Path("file")] == b"saved"
    for session in (origin, direct):
        assert path in session._persist_workspace_skip_relpaths()
    records = [json.loads(line) for line in origin.files[path].splitlines()]
    assert [record["phase"] for record in records] == ["start", "finish"]
    assert json.loads(direct.files[path])["span_id"] == "standalone"


@pytest.mark.asyncio
async def test_nested_chain_applies_policies_at_each_leaf_and_preserves_order() -> None:
    from agents.sandbox.session import EventPayloadPolicy, SandboxSessionFinishEvent

    inner = MemorySession()
    seen: list[tuple[str, SandboxSessionEvent, BaseSandboxSession]] = []

    async def capture(name: str, e: SandboxSessionEvent, s: BaseSandboxSession) -> None:
        await asyncio.sleep(0)
        seen.append((name, e, s))

    hidden = CallbackSink(lambda e, s: capture("hidden", e, s), mode="best_effort")
    visible = CallbackSink(
        lambda e, s: capture("visible", e, s),
        mode="async",
        payload_policy=EventPayloadPolicy(include_exec_output=True, max_stdout_chars=3),
    )
    metadata = CallbackSink(
        lambda e, s: capture("metadata", e, s),
        payload_policy=EventPayloadPolicy(include_write_len=True),
    )
    instrumentation = Instrumentation(
        sinks=[ChainedSink(ChainedSink(hidden, visible), metadata)],
        payload_policy=EventPayloadPolicy(include_exec_output=True),
        payload_policy_by_op={
            "exec": EventPayloadPolicy(include_exec_output=False, include_write_len=False)
        },
    )
    wrapped = SandboxSession(inner, instrumentation=instrumentation)
    original = SandboxSessionFinishEvent(
        session_id=inner.state.session_id,
        seq=1,
        op="exec",
        span_id="policy",
        ok=True,
        duration_ms=0,
        stdout_bytes=b"synthetic-output",
        data={"bytes": 42},
    )

    # Use the wrapper's public operation emission scope without starting a process.
    async def execute(*args: object, **kwargs: object) -> ExecResult:
        return ExecResult(stdout=b"synthetic-output", stderr=b"", exit_code=0)

    inner.exec = execute  # type: ignore[method-assign]
    await wrapped.exec("synthetic")
    finishes = [(name, e, s) for name, e, s in seen if e.phase == "finish"]
    assert [name for name, _, _ in finishes] == ["hidden", "visible", "metadata"]
    assert all(s is inner for _, _, s in finishes)
    assert [e.stdout for _, e, _ in finishes] == [None, "syn…", None]
    seen.clear()
    # Standalone emission has no originating wrapper. Callers bind the nested callbacks.
    hidden.bind(inner)
    visible.bind(inner)
    await instrumentation.emit(original)
    assert [name for name, _, _ in seen] == ["hidden", "visible", "metadata"]
    assert [e.data for _, e, _ in seen] == [{}, {}, {"bytes": 42}]
    assert original.stdout_bytes == b"synthetic-output" and original.data == {"bytes": 42}


@pytest.mark.asyncio
async def test_nested_chain_uses_each_leaf_error_policy() -> None:
    inner = MemorySession()
    seen: list[str] = []

    def fail(e: SandboxSessionEvent, s: BaseSandboxSession) -> None:
        raise ValueError("synthetic failure")

    ignored = CallbackSink(fail, on_error="ignore")
    best_effort = CallbackSink(fail, mode="best_effort", on_error="raise")
    final = CallbackSink(lambda e, s: seen.append("survived"))
    instrumentation = Instrumentation(sinks=[ChainedSink(ChainedSink(ignored, best_effort), final)])
    wrapped = SandboxSession(inner, instrumentation=instrumentation)
    await wrapped.write(Path("synthetic"), io.BytesIO(b"a"))
    assert seen == ["survived", "survived"]


@pytest.mark.asyncio
async def test_shared_workspace_pending_limit_applies_across_sessions() -> None:
    from agents.sandbox.session.utils import event_to_json_line

    first, second = MemorySession(), MemorySession()
    first_event, second_event = event(first, "one"), event(second, "two")
    budget = max(len(event_to_json_line(e).encode()) for e in (first_event, second_event))
    sink = WorkspaceJsonlSink(flush_every=100, max_bytes=budget)
    sink.bind(first)
    await sink.handle(first_event)
    sink.bind(second)
    with pytest.raises(RuntimeError, match="delivery stopped"):
        await sink.handle(second_event)
    sink.bind(first)
    await sink.handle(first_event)
    assert not sink._buf and not first.files and not second.files


@pytest.mark.asyncio
@pytest.mark.parametrize("late", [False, True])
async def test_workspace_registration_failure_does_not_publish_state(late: bool) -> None:
    first, second = MemorySession(), MemorySession()
    sink = WorkspaceJsonlSink(ephemeral=True, mode="sync", on_error="raise")
    sink.bind(first)
    instrumentation = Instrumentation()
    wrapper = SandboxSession(second, instrumentation=instrumentation)
    instrumentation.add_sink(sink)
    original_register = second.register_persist_workspace_skip_path
    attempts = 0

    def register(path: Path) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ValueError("synthetic registration failure")
        original_register(path)

    second.register_persist_workspace_skip_path = register  # type: ignore[method-assign]
    if late:
        with pytest.raises(RuntimeError, match="sandbox event sink failed"):
            await wrapper.write(Path("attempt"), io.BytesIO(b"a"))
    else:
        with pytest.raises(ValueError, match="registration failure"):
            sink.bind(second)
    assert not second.files
    await sink.handle(event(first, "direct-survives"))
    assert Path(f"logs/events-{first.state.session_id}.jsonl") in first.files
    if late:
        await wrapper.write(Path("retry"), io.BytesIO(b"b"))
    else:
        sink.bind(second)
        await sink.handle(event(second, "retry"))
    path = Path(f"logs/events-{second.state.session_id}.jsonl")
    assert attempts == 2
    assert path in second._persist_workspace_skip_relpaths()
    assert len(second.files[path].splitlines()) == (2 if late else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("nested", [False, True])
async def test_custom_chain_handle_keeps_filtered_view_and_independent_binding(
    nested: bool,
) -> None:
    from agents.sandbox.session import SandboxSessionFinishEvent

    origin, direct = MemorySession(), MemorySession()
    seen: list[tuple[SandboxSessionEvent, BaseSandboxSession]] = []
    callback = CallbackSink(lambda e, s: seen.append((e, s)))
    callback.bind(direct)
    hooks: list[SandboxSessionEvent] = []

    class CustomChain(ChainedSink):
        async def handle(self, e: SandboxSessionEvent) -> None:
            hooks.append(e)
            await super().handle(e)

    custom = CustomChain(callback)
    instrumentation = Instrumentation(sinks=[ChainedSink(custom) if nested else custom])
    SandboxSession(origin, instrumentation=instrumentation)
    original = SandboxSessionFinishEvent(
        session_id=origin.state.session_id,
        seq=1,
        op="exec",
        span_id="custom",
        ok=True,
        duration_ms=0,
        stdout_bytes=b"synthetic-private-output",
    )
    await instrumentation.emit(original)
    if nested:
        assert len(hooks) == 1 and hooks[0].stdout_bytes is None
        assert len(seen) == 1 and seen[0][0] == hooks[0] and seen[0][1] is direct
    else:
        # Released top-level dispatch skips the override and binds its child.
        assert not hooks
        assert len(seen) == 1 and seen[0][0].stdout_bytes is None and seen[0][1] is origin
    assert original.stdout_bytes == b"synthetic-private-output"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["none", "error", "cancel"])
async def test_workspace_budget_releases_only_flushed_events(failure: str) -> None:
    from agents.sandbox.session.utils import event_to_json_line

    first, second = MemorySession(), MemorySession()
    a, b = event(first, "first"), event(second, "other")
    budget = 2 * max(len(event_to_json_line(e).encode()) for e in (a, b))
    sink = WorkspaceJsonlSink(max_bytes=budget)
    sink.bind(first)
    original_read = first.read
    entered = asyncio.Event()

    async def fail(path: Path, *, user: str | User | None = None) -> io.IOBase:
        entered.set()
        if failure == "cancel":
            await asyncio.Event().wait()
        raise OSError("synthetic read failure")

    if failure != "none":
        first.read = fail  # type: ignore[method-assign]
        if failure == "cancel":
            task = asyncio.create_task(sink.handle(a))
            await entered.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(WorkspaceArchiveReadError):
                await sink.handle(a)
        first.read = original_read  # type: ignore[method-assign]
    await sink.handle(a)
    path = Path(f"logs/events-{first.state.session_id}.jsonl")
    assert len(first.files[path].splitlines()) == (1 if failure == "none" else 2)
    # A full budget is available after flushing; ordinary rebinding discards nothing.
    sink.bind(second)
    second.active = False
    await sink.handle(b)
    await sink.handle(b)
    second.active = True
    sink.bind(first)
    with pytest.raises(RuntimeError, match="delivery stopped"):
        await sink.handle(a)
    assert len(first.files[path].splitlines()) == (1 if failure == "none" else 2)
    assert not second.files


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="Unix local sandbox is Unix-specific")
async def test_workspace_budget_releases_retired_client_with_retained_state(tmp_path: Path) -> None:
    import gc
    import weakref

    from agents.sandbox.sandboxes.unix_local import UnixLocalSandboxClient
    from agents.sandbox.session.utils import event_to_json_line

    client = UnixLocalSandboxClient(inherit_host_environment=False)
    first = await client.create(manifest=Manifest(root=str(tmp_path / "first")))
    state = first.state
    second = MemorySession()
    a, b = event(first, "first"), event(second, "other")
    budget = max(len(event_to_json_line(e).encode()) for e in (a, b))
    sink = WorkspaceJsonlSink(max_bytes=budget)
    sink.bind(first)
    await sink.handle(a)
    sink.bind(second)
    # A shallow copy cannot resume the original client's buffered records.
    other_client = copy(client)
    old = weakref.ref(client)
    del first, client
    gc.collect()
    assert old() is None
    assert state.session_id == a.session_id
    await sink.handle(b)
    log = second.files[Path(f"logs/events-{second.state.session_id}.jsonl")]
    assert json.loads(log)["span_id"] == "other"
    assert (await other_client.resume(state)).state.session_id == state.session_id


@pytest.mark.asyncio
async def test_workspace_budget_releases_garbage_collected_session() -> None:
    import gc
    import weakref

    from agents.sandbox.session.utils import event_to_json_line

    first, second = MemorySession(), MemorySession()
    a, b = event(first, "first"), event(second, "other")
    budget = 2 * max(len(event_to_json_line(e).encode()) for e in (a, b))
    sink = WorkspaceJsonlSink(max_bytes=budget, flush_every=2)
    sink.bind(first)
    await sink.handle(a)
    sink.bind(second)
    old = weakref.ref(first)
    del first
    gc.collect()
    assert old() is None
    await sink.handle(b)
    await sink.handle(b)
    path = Path(f"logs/events-{second.state.session_id}.jsonl")
    assert len(second.files[path].splitlines()) == 2


@pytest.mark.asyncio
async def test_workspace_relpath_change_registers_before_redirecting_pending_events() -> None:
    inner = MemorySession()
    old, new = Path("old.jsonl"), Path("new.jsonl")
    sink = WorkspaceJsonlSink(workspace_relpath=old, ephemeral=True, flush_every=2)
    sink.bind(inner)
    await sink.handle(event(inner, "pending"))
    sink.workspace_relpath = new
    original_register = inner.register_persist_workspace_skip_path

    def fail(path: Path) -> None:
        raise ValueError("synthetic registration failure")

    inner.register_persist_workspace_skip_path = fail  # type: ignore[method-assign]
    with pytest.raises(ValueError, match="synthetic"):
        sink.bind(inner)
    await sink.handle(event(inner, "old-flush"))
    assert [json.loads(line)["span_id"] for line in inner.files[old].splitlines()] == [
        "pending",
        "old-flush",
    ]
    assert new not in inner.files
    inner.register_persist_workspace_skip_path = original_register  # type: ignore[method-assign]
    sink.bind(inner)
    await sink.handle(event(inner, "new-pending"))
    await sink.handle(event(inner, "new-flush"))
    assert new in inner._persist_workspace_skip_relpaths()
    assert [json.loads(line)["span_id"] for line in inner.files[new].splitlines()] == [
        "new-pending",
        "new-flush",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("copy_event", [False, True])
async def test_custom_chain_delegation_honors_leaf_policy_and_hook_edits(
    nested: bool,
    copy_event: bool,
) -> None:
    from agents.sandbox.session import EventPayloadPolicy, SandboxSessionFinishEvent

    inner = MemorySession()
    outbox = WorkspaceJsonlSink(
        workspace_relpath=Path("audit.jsonl"),
        mode="sync",
        on_error="raise",
        payload_policy=EventPayloadPolicy(include_exec_output=False).model_copy(deep=True),
    )
    # Nested custom chains did not bind their descendants in the release.
    if nested:
        outbox.bind(inner)
    seen: list[SandboxSessionEvent] = []
    hooks: list[SandboxSessionEvent] = []
    callback = CallbackSink(lambda e, s: seen.append(e))
    callback.bind(inner)

    class CustomChain(ChainedSink):
        async def handle(self, e: SandboxSessionEvent) -> None:
            hooks.append(e.model_copy(deep=True))
            forwarded = e.model_copy(deep=True) if copy_event else e
            forwarded.data["hook"] = "kept"
            if isinstance(forwarded, SandboxSessionFinishEvent):
                forwarded.stderr_bytes = None
                forwarded.stderr = None
            await super().handle(forwarded)

    custom = CustomChain(outbox, callback)
    instrumentation = Instrumentation(
        sinks=[ChainedSink(custom) if nested else custom],
        payload_policy=EventPayloadPolicy(include_exec_output=True),
    )
    SandboxSession(inner, instrumentation=instrumentation)
    original = SandboxSessionFinishEvent(
        session_id=inner.state.session_id,
        seq=1,
        op="exec",
        span_id="custom-policy",
        ok=True,
        duration_ms=0,
        stdout_bytes=b"synthetic-private-stdout",
        stderr_bytes=b"synthetic-private-stderr",
    )
    await instrumentation.emit(original)
    record = json.loads(inner.files[Path("audit.jsonl")])
    assert record["stdout"] is None and record["stderr"] is None
    assert len(seen) == 1
    assert isinstance(seen[0], SandboxSessionFinishEvent)
    assert seen[0].stdout == "synthetic-private-stdout"
    assert seen[0].stderr == (None if nested else "synthetic-private-stderr")
    assert seen[0].data == ({"hook": "kept"} if nested else {})
    assert len(hooks) == (1 if nested else 0)
    assert original.data == {} and original.stderr_bytes == b"synthetic-private-stderr"


@pytest.mark.asyncio
async def test_custom_chain_delegation_keeps_order_leaf_errors_and_independent_dispatch() -> None:
    from agents.sandbox.session import EventPayloadPolicy

    origin, independent = MemorySession(), MemorySession()
    order: list[str] = []
    direct_seen: list[BaseSandboxSession] = []
    direct = CallbackSink(lambda e, s: direct_seen.append(s))
    direct.bind(independent)
    unrelated = ChainedSink(direct)

    def fail(e: SandboxSessionEvent, s: BaseSandboxSession) -> None:
        order.append("failed")
        raise ValueError("synthetic failure")

    async def capture(e: SandboxSessionEvent, s: BaseSandboxSession) -> None:
        await asyncio.sleep(0)
        order.append("captured")
        assert s is origin
        e.data["mutated"] = True
        await unrelated.handle(e)

    seen: list[dict[str, object]] = []
    first = CallbackSink(fail, on_error="ignore")
    second = CallbackSink(capture, mode="best_effort")
    third = CallbackSink(lambda e, s: seen.append(e.data.copy()), mode="async")
    for sink in (first, second, third):
        sink.bind(independent)

    class CustomChain(ChainedSink):
        async def handle(self, e: SandboxSessionEvent) -> None:
            order.append("hook")
            await super().handle(e.model_copy(deep=True))

    custom = CustomChain(first, second, third)
    instrumentation = Instrumentation(
        sinks=[ChainedSink(custom)],
        payload_policy=EventPayloadPolicy(include_write_len=False),
    )
    wrapped = SandboxSession(origin, instrumentation=instrumentation)
    await wrapped.write(Path("synthetic"), io.BytesIO(b"a"))
    assert order == ["hook", "failed", "captured"] * 2
    assert direct_seen == [independent, independent]
    assert all("bytes" not in data and "mutated" not in data for data in seen)
    # The scoped dispatcher must not remain active for direct users after delivery.
    with pytest.raises(ValueError, match="synthetic failure"):
        await custom.handle(event(independent, "direct"))
    assert order[-2:] == ["hook", "failed"]


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_custom_chain_failure_restores_dispatch_scope(cancel: bool) -> None:
    from agents.sandbox.session import EventPayloadPolicy

    origin, direct = MemorySession(), MemorySession()
    entered = asyncio.Event()
    seen: list[tuple[dict[str, object], BaseSandboxSession]] = []
    callback = CallbackSink(lambda e, s: seen.append((e.data.copy(), s)))
    callback.bind(direct)

    class CustomChain(ChainedSink):
        fail = True

        async def handle(self, e: SandboxSessionEvent) -> None:
            if self.fail:
                entered.set()
                if cancel:
                    await asyncio.Event().wait()
                raise ValueError("synthetic hook failure")
            await super().handle(e)

    custom = CustomChain(callback)
    instrumentation = Instrumentation(
        sinks=[ChainedSink(custom)],
        payload_policy=EventPayloadPolicy(include_write_len=False),
    )
    wrapper = SandboxSession(origin, instrumentation=instrumentation)
    if cancel:
        task = asyncio.create_task(wrapper.write(Path("attempt"), io.BytesIO(b"a")))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(RuntimeError, match="sandbox event sink failed"):
            await wrapper.write(Path("attempt"), io.BytesIO(b"a"))
    custom.fail = False
    direct_event = event(direct, "direct").model_copy(update={"data": {"bytes": 42}})
    await custom.handle(direct_event)
    assert seen == [({"bytes": 42}, direct)]
    await wrapper.write(Path("survivor"), io.BytesIO(b"b"))
    assert len(seen) == 3
    assert all("bytes" not in data and session is origin for data, session in seen[1:])


@pytest.mark.asyncio
@pytest.mark.parametrize("copy_event", [False, True])
@pytest.mark.parametrize(
    ("stdout", "stderr", "limited_stdout", "limited_stderr"),
    [
        ("masked stdout", "masked stderr", "mas…", "mask…"),
        ("", None, "", None),
        (None, "", None, ""),
    ],
)
async def test_custom_chain_preserves_forwarded_output_text(
    copy_event: bool,
    stdout: str | None,
    stderr: str | None,
    limited_stdout: str | None,
    limited_stderr: str | None,
) -> None:
    from agents.sandbox.session import EventPayloadPolicy, SandboxSessionFinishEvent

    inner = MemorySession()

    async def execute(*args: object, **kwargs: object) -> ExecResult:
        return ExecResult(stdout=b"original stdout", stderr=b"original stderr", exit_code=0)

    inner.exec = execute  # type: ignore[method-assign]
    limited: list[SandboxSessionEvent] = []
    full: list[SandboxSessionEvent] = []
    ordinary: list[SandboxSessionEvent] = []
    hidden = WorkspaceJsonlSink(
        workspace_relpath=Path("hidden.jsonl"),
        mode="sync",
        on_error="raise",
        payload_policy=EventPayloadPolicy(include_exec_output=False),
    )
    hidden.bind(inner)
    limited_sink = CallbackSink(
        lambda e, s: limited.append(e),
        payload_policy=EventPayloadPolicy(max_stdout_chars=3, max_stderr_chars=4),
    )
    full_sink = CallbackSink(lambda e, s: full.append(e))
    for sink in (limited_sink, full_sink):
        sink.bind(inner)

    class ForwardingChain(ChainedSink):
        async def handle(self, e: SandboxSessionEvent) -> None:
            await super().handle(e.model_copy(deep=True))

    class EditingChain(ChainedSink):
        async def handle(self, e: SandboxSessionEvent) -> None:
            forwarded = e.model_copy(deep=True) if copy_event else e
            if isinstance(forwarded, SandboxSessionFinishEvent):
                forwarded.stdout = stdout
                forwarded.stderr = stderr
                forwarded.stdout_bytes = b"changed stdout bytes"
                forwarded.stderr_bytes = b"changed stderr bytes"
            await super().handle(forwarded)

    custom = EditingChain(ChainedSink(ForwardingChain(limited_sink, full_sink, hidden)))
    instrumentation = Instrumentation(
        sinks=[ChainedSink(custom, CallbackSink(lambda e, s: ordinary.append(e)))],
        payload_policy=EventPayloadPolicy(include_exec_output=True),
    )
    wrapped = SandboxSession(inner, instrumentation=instrumentation)
    await wrapped.exec("synthetic")
    limited_event, full_event, ordinary_event = limited[-1], full[-1], ordinary[-1]
    assert isinstance(limited_event, SandboxSessionFinishEvent)
    assert isinstance(full_event, SandboxSessionFinishEvent)
    assert isinstance(ordinary_event, SandboxSessionFinishEvent)
    assert (limited_event.stdout, limited_event.stderr) == (limited_stdout, limited_stderr)
    assert (full_event.stdout, full_event.stderr) == (stdout, stderr)
    assert full_event.stdout_bytes == limited_event.stdout_bytes == b"changed stdout bytes"
    assert full_event.stderr_bytes == limited_event.stderr_bytes == b"changed stderr bytes"
    assert (ordinary_event.stdout, ordinary_event.stderr) == ("original stdout", "original stderr")
    assert ordinary_event.stdout_bytes == b"original stdout"
    records = [json.loads(line) for line in inner.files[Path("hidden.jsonl")].splitlines()]
    assert records[-1]["stdout"] is None and records[-1]["stderr"] is None


@pytest.mark.asyncio
async def test_custom_chain_keeps_prior_truncation_after_byte_edits() -> None:
    from agents.sandbox.session import EventPayloadPolicy, SandboxSessionFinishEvent

    inner = MemorySession()

    async def execute(*args: object, **kwargs: object) -> ExecResult:
        return ExecResult(stdout=b"original stdout", stderr=b"original stderr", exit_code=0)

    inner.exec = execute  # type: ignore[method-assign]
    full: list[SandboxSessionEvent] = []
    shorter: list[SandboxSessionEvent] = []
    ordinary: list[SandboxSessionEvent] = []
    full_sink = CallbackSink(
        lambda e, s: full.append(e),
        payload_policy=EventPayloadPolicy(max_stdout_chars=100, max_stderr_chars=100),
    )
    shorter_sink = CallbackSink(
        lambda e, s: shorter.append(e),
        payload_policy=EventPayloadPolicy(max_stdout_chars=1, max_stderr_chars=0),
    )
    for sink in (full_sink, shorter_sink):
        sink.bind(inner)

    class ByteEditingChain(ChainedSink):
        async def handle(self, e: SandboxSessionEvent) -> None:
            if isinstance(e, SandboxSessionFinishEvent):
                e.stdout_bytes = b"replacement stdout"
                e.stderr_bytes = b"replacement stderr"
            await super().handle(e)

    instrumentation = Instrumentation(
        sinks=[
            ChainedSink(
                ByteEditingChain(full_sink, shorter_sink),
                CallbackSink(
                    lambda e, s: ordinary.append(e),
                    payload_policy=EventPayloadPolicy(max_stdout_chars=7),
                ),
            )
        ],
        payload_policy=EventPayloadPolicy(
            include_exec_output=True, max_stdout_chars=3, max_stderr_chars=3
        ),
    )
    wrapped = SandboxSession(inner, instrumentation=instrumentation)
    await wrapped.exec("synthetic")
    full_event, shorter_event, ordinary_event = full[-1], shorter[-1], ordinary[-1]
    assert isinstance(full_event, SandboxSessionFinishEvent)
    assert isinstance(shorter_event, SandboxSessionFinishEvent)
    assert isinstance(ordinary_event, SandboxSessionFinishEvent)
    assert (full_event.stdout, full_event.stderr) == ("ori…", "ori…")
    assert (shorter_event.stdout, shorter_event.stderr) == ("o…", "…")
    assert full_event.stdout_bytes == b"replacement stdout"
    assert full_event.stderr_bytes == b"replacement stderr"
    assert (ordinary_event.stdout, ordinary_event.stderr) == ("origina…", "ori…")
