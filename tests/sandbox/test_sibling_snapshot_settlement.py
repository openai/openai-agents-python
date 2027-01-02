"""Exercise sibling save order with in-memory sessions and a byte store."""

from __future__ import annotations

import asyncio
import hashlib
import io
import sys
import uuid
from collections.abc import Awaitable
from typing import Any

import pytest
from openai.types.responses import ResponseCustomToolCall

from agents import Agent, CustomTool, FunctionTool, RunConfig, RunHooks, Runner, RunState, Tool
from agents.decorators import tool
from agents.exceptions import UserError
from agents.run import CallModelData, ModelInputData
from agents.run_config import ToolExecutionConfig
from agents.run_internal import tool_planning
from agents.sandbox import Manifest, RemoteSnapshotSpec, SandboxAgent, SandboxRunConfig
from agents.sandbox.session import Dependencies
from agents.testing import ModelStep, ScriptedModel, assistant_message, function_call
from tests.sandbox._runtime_fakes import _FakeClient, _FakeSession
from tests.utils.run_cancellation import after_tool_category_failure


# Scripted sandbox sessions do not hydrate or persist named workspaces.
class _MemorySession(_FakeSession):
    def __init__(self, name: str, *, start_gate: asyncio.Event | None = None) -> None:
        super().__init__(Manifest(), start_gate=start_gate)
        self.state.snapshot = RemoteSnapshotSpec(client_dependency_key="store").build("project")
        self.name = name

    async def stop(self) -> None:
        await self._persist_snapshot()

    def _should_compute_snapshot_fingerprint_on_persist(self) -> bool:
        return False

    async def persist_workspace(self) -> io.BytesIO:
        return io.BytesIO(self.name.encode())


class _MemoryClient(_FakeClient):
    def __init__(self, session: _MemorySession, store: object) -> None:
        self._dependencies = Dependencies().bind_value("store", store)
        super().__init__(session)


def _worker_config(session: _MemorySession, store: object) -> RunConfig:
    return RunConfig(
        sandbox=SandboxRunConfig(
            client=_MemoryClient(session, store), options={}, snapshot=session.state.snapshot
        ),
        tracing_disabled=True,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "direct_last",
        "capture_last",
        "tool_error",
        "upload_error",
        "queued_policy",
        "custom_error",
        "during_upload",
        "concurrent_errors",
        "cancel_upload",
    ],
)
async def test_completed_sibling_snapshot(
    case: str, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    capture_last = case in {"capture_last", "during_upload", "cancel_upload"}
    waiting = asyncio.Event()
    release_upload = asyncio.Event()
    upload_cancelled = asyncio.Event()
    native_failed = asyncio.Event()
    upload_started = asyncio.Event()
    if case in {"during_upload", "concurrent_errors"}:
        after_tool_category_failure(monkeypatch, release_upload.set)
    if case == "concurrent_errors":
        # Hold delivery after the native category exits, until the function error
        # has started publication. Both failures must share one stream owner.
        gather = tool_planning.gather_with_cancel

        async def deliver(work: Awaitable[Any]) -> Any:
            try:
                return await work
            except ValueError:
                native_failed.set()
                await asyncio.wait_for(upload_started.wait(), 5)
                raise

        async def coordinate(
            functions: Awaitable[Any], *native: Awaitable[Any], **kwargs: Any
        ) -> Any:
            return await gather(functions, *(deliver(work) for work in native), **kwargs)

        monkeypatch.setattr(tool_planning, "gather_with_cancel", coordinate)
    first_stopping = asyncio.Event()
    direct_saved = asyncio.Event()
    attempts: list[str] = []
    uploads: list[tuple[str, bytes]] = []
    exports: list[io.BytesIO] = []

    class Store:
        async def upload(self, snapshot_id: str, data: io.IOBase) -> None:
            attempts.append(snapshot_id)
            if case == "upload_error":
                raise RuntimeError("upload failed")
            prefix = data.read(1)
            if case == "concurrent_errors" or (
                case in {"during_upload", "cancel_upload"} and direct_saved.is_set()
            ):
                # Suspend after a partial read so replaying the upload would lose bytes.
                upload_started.set()
                try:
                    await asyncio.wait_for(release_upload.wait(), 5)
                except asyncio.CancelledError:
                    upload_cancelled.set()
                    raise
            uploads.append((snapshot_id, prefix + data.read()))
            direct_saved.set()

    store = Store()

    class Session(_MemorySession):
        async def stop(self) -> None:
            if self.name == "alpha":
                first_stopping.set()
                if capture_last:
                    await asyncio.wait_for(direct_saved.wait(), 5)
            await super().stop()

        async def persist_workspace(self) -> io.BytesIO:
            data = await super().persist_workspace()
            exports.append(data)
            return data

    async def approval(context: object, arguments: object) -> bool:
        raise AssertionError("The queued call must not evaluate its approval policy.")

    def worker(name: str) -> FunctionTool:
        agent = SandboxAgent(name=name, model=ScriptedModel([[assistant_message(name)]]))
        return agent.as_tool(
            name,
            name,
            run_config=_worker_config(
                Session(name, start_gate=first_stopping if name == "beta" else None), store
            ),
            failure_error_function=None,
            needs_approval=approval if case == "queued_policy" and name == "beta" else False,
        )

    primary = ValueError("other tool failed")

    @tool(failure_error_function=None)
    async def fail() -> str:
        if case == "concurrent_errors":
            waiting.set()
            await asyncio.wait_for(native_failed.wait(), 5)
            raise ValueError("function failed")
        if case == "custom_error":
            waiting.set()
            await asyncio.wait_for(asyncio.Event().wait(), 5)
        raise primary

    beta_queued = case in {
        "tool_error",
        "upload_error",
        "queued_policy",
        "custom_error",
        "concurrent_errors",
    }
    names = ["alpha", "fail", "beta"] if beta_queued else ["alpha", "beta"]
    calls = [
        function_call(name, {} if name == "fail" else {"input": "go"}, call_id=name)
        for name in names
    ]
    tools: list[Tool] = [worker("alpha"), fail, worker("beta")]
    if case in {"custom_error", "during_upload", "concurrent_errors"}:
        # Fail while the function category is executing a tool or publishing its capture.
        async def fail_after_output(context: object) -> None:
            signal = upload_started if case == "during_upload" else waiting
            await asyncio.wait_for(signal.wait(), 5)
            raise primary

        tools.append(
            CustomTool(
                name="notify",
                description="Notify",
                on_invoke_tool=lambda ctx, text: "ok",
                custom_data_extractor=fail_after_output,
            )
        )
        calls.append(
            ResponseCustomToolCall(
                type="custom_tool_call", name="notify", call_id="notify", input=""
            )
        )

    parent = Agent(
        name="parent",
        tools=tools,
        model=ScriptedModel([calls, [assistant_message("done")]]),
    )
    config = RunConfig(
        tracing_disabled=True,
        tool_execution=ToolExecutionConfig(max_function_tool_concurrency=2 if capture_last else 1),
    )
    if case == "cancel_upload":
        run = asyncio.create_task(Runner.run(parent, "go", run_config=config))
        try:
            await asyncio.wait_for(upload_started.wait(), 5)
        finally:
            run.cancel()
            with pytest.raises(asyncio.CancelledError):
                await run
    elif case in {"custom_error", "during_upload", "concurrent_errors"}:
        with pytest.raises(ValueError) as custom_exc:
            await Runner.run(parent, "go", run_config=config)
        assert custom_exc.value is primary
    elif beta_queued:
        with pytest.raises(UserError, match="other tool failed") as exc:
            await Runner.run(parent, "go", run_config=config)
        assert exc.value.__cause__ is primary
    else:
        await Runner.run(parent, "go", run_config=config)

    if case == "upload_error":
        assert "Failed to save completed sandbox workspace" in caplog.text
        assert uploads == []
    elif beta_queued:
        assert uploads == [("project", b"alpha")]
    elif case in {"capture_last", "during_upload"}:
        assert uploads == [("project", b"beta"), ("project", b"alpha")]
    else:
        assert uploads == [("project", b"beta")]
    if case == "concurrent_errors":
        assert attempts == ["project"]
    assert len(exports) == (1 if beta_queued else 2)
    assert upload_cancelled.is_set() == (case == "cancel_upload")
    assert all(data.closed for data in exports)


class _MemoryStore:
    def __init__(self) -> None:
        self.contents = {"project": b"seed"}

    async def upload(self, snapshot_id: str, data: io.IOBase) -> None:
        self.contents[snapshot_id] = data.read()

    async def download(self, snapshot_id: str) -> io.BytesIO:
        return io.BytesIO(self.contents[snapshot_id])

    async def exists(self, snapshot_id: str) -> bool:
        return snapshot_id in self.contents


class _RetiringStore(_MemoryStore):
    def delete_sibling_snapshot(self, snapshot_id: str) -> None:
        del self.contents[snapshot_id]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "startup_error", "failures"),
    [
        ("memory", False, 1),
        ("json", False, 1),
        ("json", True, 1),
        ("json", True, 2),
        ("json", False, 2),
        ("deferred", False, 1),
        ("deferred", True, 1),
    ],
)
async def test_sibling_retry_keeps_original_seed(
    mode: str, startup_error: bool, failures: int
) -> None:
    names = ["alpha", "beta", "gamma"] if startup_error and failures == 2 else ["alpha", "beta"]
    store = _RetiringStore()
    contents = store.contents
    reads: list[tuple[str, bytes]] = []

    class Session(_MemorySession):
        async def start(self) -> None:
            await super().start()
            with await self.state.snapshot.restore(dependencies=self.dependencies) as data:
                reads.append((self.name, data.read()))
            if startup_error and self.name == names[-1]:
                raise RuntimeError("synthetic startup failure")

    def worker(name: str) -> FunctionTool:
        agent = SandboxAgent(name=name, model=ScriptedModel([[assistant_message(name)]]))
        return agent.as_tool(
            name,
            name,
            needs_approval=mode != "deferred",
            run_config=_worker_config(Session(name), store),
        )

    class Hooks(RunHooks[Any]):
        async def on_tool_end(
            self, context: Any, agent: Agent[Any], tool: Tool, result: Any
        ) -> None:
            if tool.name in names[:failures]:
                raise ValueError("post-output failure")

    config = RunConfig(
        tracing_disabled=True, tool_execution=ToolExecutionConfig(max_function_tool_concurrency=1)
    )
    calls = [function_call(name, {"input": "go"}, call_id=name) for name in names]
    if mode == "deferred":
        from tests.test_run_state_pending_input import _make_after_turn_state

        def defer(data: CallModelData[Any]) -> ModelInputData:
            return ModelInputData(
                input=data.model_data.input[:-1], instructions=data.model_data.instructions
            )

        model, parent, state, _ = await _make_after_turn_state(auto_previous_response_id=True)
        parent.tools.extend(worker(name) for name in names)
        state.add_input("Follow up")
        config.call_model_input_filter = defer
        model.extend(
            [ModelStep(output=calls, response_id="resp-workers"), [assistant_message("done")]]
        )
    else:
        parent = Agent(
            name="parent",
            tools=[worker(name) for name in names],
            model=ScriptedModel([calls, [assistant_message("done")]]),
        )
        paused = await Runner.run(parent, "go", run_config=config)
        state = paused.to_state()
        for item in paused.interruptions:
            state.approve(item)
    for index in range(failures):
        with pytest.raises(UserError, match="post-output failure"):
            await Runner.run(parent, state, run_config=config, hooks=Hooks())
        assert reads == [(name, b"seed") for name in names[: index + 1]]
        if index + 1 < len(names):
            assert contents["project"] == b"seed"
        assert names[index].encode() in contents.values()
        config.call_model_input_filter = None
        if mode != "memory":
            state = await RunState.from_json(parent, state.to_json())
    result = await Runner.run(parent, state, run_config=config)
    assert result.final_output == "done"
    assert reads == [(name, b"seed") for name in names]
    last_writer = names[-2] if startup_error else names[-1]
    assert contents == {"project": last_writer.encode()}


@pytest.mark.asyncio
@pytest.mark.parametrize("pending", [False, True])
async def test_failed_promotion_preserves_other_destination(pending: bool) -> None:
    from agents.sandbox.errors import SnapshotPersistError

    class Store(_RetiringStore):
        fail_promotion = True

        async def upload(self, snapshot_id: str, data: io.IOBase) -> None:
            if snapshot_id == "other" and self.fail_promotion:
                raise RuntimeError("other promotion failed")
            await super().upload(snapshot_id, data)

    store = Store()
    store.contents["other"] = b"seed"
    started: list[str] = []

    class Session(_MemorySession):
        async def start(self) -> None:
            await super().start()
            started.append(self.name)
            if self.name == "last":
                raise RuntimeError("synthetic startup failure")

    def worker(name: str) -> FunctionTool:
        session = Session(name)
        if name.startswith("other"):
            session.state.snapshot = session.state.snapshot.model_copy(update={"id": "other"})
        agent = SandboxAgent(name=name, model=ScriptedModel([[assistant_message(name)]]))
        return agent.as_tool(
            name,
            name,
            needs_approval=name in ("new", "last", "other_last"),
            run_config=_worker_config(session, store),
        )

    names = ["first", "other_first", "new", "last", "other_last"]
    calls = [function_call(name, {"input": "go"}, call_id=name) for name in names]
    parent = Agent(
        name="parent",
        tools=[worker(name) for name in names],
        model=ScriptedModel([calls, [assistant_message("done")]]),
    )
    config = RunConfig(
        tracing_disabled=True, tool_execution=ToolExecutionConfig(max_function_tool_concurrency=1)
    )
    result = await Runner.run(parent, "go", run_config=config)
    state = result.to_state()
    for item in result.interruptions:
        if item.tool_name == "other_last":
            state.reject(item)
        elif item.tool_name == "new" or not pending:
            state.approve(item)
    with pytest.raises(SnapshotPersistError):
        await Runner.run(parent, state, run_config=config)
    assert store.contents["project"] == (b"seed" if pending else b"new")
    assert b"new" in store.contents.values()
    store.fail_promotion = False
    state = await RunState.from_json(parent, state.to_json())
    if pending:
        state.reject(next(item for item in state.get_interruptions() if item.tool_name == "last"))
    result = await Runner.run(parent, state, run_config=config)
    assert result.final_output == "done"
    assert started == (names[:3] if pending else names[:4])
    assert store.contents == {"project": b"new", "other": b"other_first"}


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="Shared workspace identity is Unix-only.")
@pytest.mark.parametrize("failure", ["hook", "promotion", "promotion_json"])
async def test_retry_keeps_latest_shared_save(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    from agents.sandbox import runtime_session_manager
    from agents.sandbox.errors import SnapshotPersistError
    from agents.sandbox.sandboxes.unix_local import UnixLocalSandboxSessionState
    from agents.tracing import custom_span, trace
    from tests.testing_processor import fetch_ordered_spans

    # Only model the shared root identity. All reads and writes use the in-memory store.
    monkeypatch.setattr(runtime_session_manager, "_same_workspace", lambda a, b: a == b)

    class Store(_RetiringStore):
        fail_promotion = False

        async def upload(self, snapshot_id: str, data: io.IOBase) -> None:
            if snapshot_id == "project" and self.fail_promotion:
                raise RuntimeError("promotion failed")
            await super().upload(snapshot_id, data)

        def delete_sibling_snapshot(self, snapshot_id: str) -> None:
            name = "shared" if self.contents[snapshot_id] == b"seed alpha beta" else "independent"
            with custom_span(name):
                super().delete_sibling_snapshot(snapshot_id)

    store = Store()
    reads: list[tuple[str, bytes]] = []

    class Client(_MemoryClient):
        backend_id = "unix_local"

    class Session(_MemorySession):
        async def start(self) -> None:
            await super().start()
            with await self.state.snapshot.restore(dependencies=self.dependencies) as data:
                self.initial = data.read()
                reads.append((self.name, self.initial))

        async def persist_workspace(self) -> io.BytesIO:
            return io.BytesIO(self.initial + b" " + self.name.encode())

    def worker(name: str) -> FunctionTool:
        session = Session(name)
        agent = SandboxAgent(name=name, model=ScriptedModel([[assistant_message(name)]]))
        config = _worker_config(session, store)
        config.tracing_disabled = name == "beta"
        if name != "gamma":
            manifest = Manifest(root="/shared")
            session.state = UnixLocalSandboxSessionState(
                manifest=manifest, snapshot=session.state.snapshot
            )
            config.sandbox = SandboxRunConfig(
                client=Client(session, store),
                options={},
                manifest=manifest,
                snapshot=session.state.snapshot,
            )
        return agent.as_tool(
            name,
            name,
            needs_approval=name != "alpha",
            run_config=config,
            failure_error_function=None,
        )

    class Hooks(RunHooks[Any]):
        async def on_tool_end(
            self, context: Any, agent: Agent[Any], tool: Tool, result: Any
        ) -> None:
            if tool.name == "beta":
                raise ValueError("post-output failure")

    names = ["alpha", "beta", "gamma"]
    parent = Agent(
        name="parent",
        tools=[worker(name) for name in names],
        model=ScriptedModel(
            [
                [function_call(name, {"input": "go"}, call_id=name) for name in names],
                [assistant_message("done")],
            ]
        ),
    )
    config = RunConfig(tool_execution=ToolExecutionConfig(max_function_tool_concurrency=1))
    result = await Runner.run(parent, "go", run_config=config)
    state = result.to_state()
    state.approve(next(item for item in result.interruptions if item.tool_name == "gamma"))
    result = await Runner.run(parent, state, run_config=config)
    assert store.contents["project"] == b"seed"
    state = result.to_state()
    state.approve(result.interruptions[0])
    if failure == "hook":
        with pytest.raises(UserError, match="post-output failure"):
            await Runner.run(parent, state, run_config=config, hooks=Hooks())
    else:
        store.fail_promotion = True
        with pytest.raises(SnapshotPersistError):
            await Runner.run(parent, state, run_config=config)
        store.fail_promotion = False
    assert store.contents["project"] == b"seed"
    assert b"seed alpha beta" in store.contents.values()
    if failure != "promotion":
        state = await RunState.from_json(parent, state.to_json())
    with trace("caller"), custom_span("caller-span"):
        result = await Runner.run(parent, state, run_config=config)
    assert result.final_output == "done"
    assert reads == [("alpha", b"seed"), ("gamma", b"seed"), ("beta", b"seed alpha")]
    assert store.contents == {"project": b"seed alpha beta"}
    spans = [getattr(item.span_data, "name", None) for item in fetch_ordered_spans()]
    assert "shared" not in spans
    assert spans.count("independent") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "promote",
        "replace",
        "stream",
        "retry",
        "late_failure",
        "cleanup_error",
        "legacy_store",
        "legacy_state",
        "unknown_storage",
    ],
)
async def test_retire_temporary_sibling_snapshot(
    case: str, caplog: pytest.LogCaptureFixture
) -> None:
    from agents.sandbox.errors import SnapshotPersistError

    released: list[str] = []
    fail_promotion = case == "retry"
    fail_result = case == "late_failure"

    class Hooks(RunHooks[Any]):
        async def on_agent_end(self, context: Any, agent: Agent[Any], output: Any) -> None:
            if fail_result and agent.name == "parent":
                raise ValueError("late failure")

    class Store(_MemoryStore):
        async def upload(self, snapshot_id: str, data: io.IOBase) -> None:
            if fail_promotion and snapshot_id == "project":
                raise RuntimeError("unavailable")
            await super().upload(snapshot_id, data)

        async def delete_sibling_snapshot(self, snapshot_id: str) -> None:
            released.append(snapshot_id)
            if case == "cleanup_error":
                raise RuntimeError("private provider data")
            del self.contents[snapshot_id]

    store = _MemoryStore() if case == "legacy_store" else Store()
    store.contents["other"] = b"unrelated"

    def worker(name: str) -> FunctionTool:
        agent = SandboxAgent(name=name, model=ScriptedModel([[assistant_message(name)]]))
        return agent.as_tool(
            name,
            name,
            needs_approval=name == "beta",
            run_config=_worker_config(_MemorySession(name), store),
            failure_error_function=None,
        )

    parent = Agent(
        name="parent",
        tools=[worker("alpha"), worker("beta")],
        model=ScriptedModel(
            [
                [function_call(name, {"input": "go"}, call_id=name) for name in ("alpha", "beta")],
                [assistant_message("done")],
            ]
        ),
    )
    config = RunConfig(
        tracing_disabled=True, tool_execution=ToolExecutionConfig(max_function_tool_concurrency=1)
    )
    paused = await Runner.run(parent, "go", run_config=config)
    saved = paused.to_state().to_json()
    (private,) = store.contents.keys() - {"project", "other"}
    if case == "unknown_storage":
        saved["last_processed_response"]["functions"][0]["sibling_fork"]["storage"] = "future"
        with pytest.raises(UserError, match="Invalid sandbox checkpoint storage"):
            await RunState.from_json(parent, saved)
        return
    if case == "legacy_state":
        # The previous revision of the PR wrote fallback receipts without a storage marker.
        receipt = saved["last_processed_response"]["functions"][0]["sibling_fork"]
        del receipt["storage"]
        seed = RemoteSnapshotSpec(client_dependency_key="store").build("project")
        legacy = (
            uuid.UUID(hex=receipt["proof"]).bytes
            + b"\x01"
            + seed.model_dump_json().encode()
            + b"\0"
        )
        original = hashlib.sha256(legacy).hexdigest()[:32]
        store.contents[original] = store.contents.pop(private)
        private = original
    assert store.contents[private] == b"alpha"
    assert store.contents["project"] == b"seed"
    assert not released

    async def resume() -> None:
        state = await RunState.from_json(parent, saved)
        question = state.get_interruptions()[0]
        if case == "replace":
            state.approve(question)
        else:
            state.reject(question)
        if case == "stream":
            stream = Runner.run_streamed(parent, state, run_config=config)
            async for _ in stream.stream_events():
                pass
            assert stream.final_output == "done"
        else:
            assert (
                await Runner.run(parent, state, run_config=config, hooks=Hooks())
            ).final_output == "done"

    if fail_result:
        with pytest.raises(ValueError, match="late failure"):
            await resume()
        assert not released
        assert store.contents[private] == b"alpha"
        fail_result = False
        assert isinstance(parent.model, ScriptedModel)
        parent.model.enqueue([assistant_message("done")])
    if fail_promotion:
        with pytest.raises(SnapshotPersistError):
            await resume()
        assert not released
        assert store.contents[private] == b"alpha"
        fail_promotion = False
    await resume()
    assert store.contents["project"] == (b"beta" if case == "replace" else b"alpha")
    assert store.contents["other"] == b"unrelated"
    legacy_storage = case in {"legacy_store", "legacy_state"}
    assert released == ([] if legacy_storage else [private])
    assert (private in store.contents) == (legacy_storage or case == "cleanup_error")
    if case == "cleanup_error":
        assert "Failed to retire a temporary sandbox snapshot" in caplog.text
        assert "private provider data" not in caplog.text


@pytest.mark.asyncio
async def test_local_temporary_snapshot_retirement(monkeypatch: pytest.MonkeyPatch) -> None:
    from pathlib import Path
    from unittest.mock import Mock

    from agents.sandbox import LocalSnapshot

    # The path double records the disposal request without touching a host directory.
    archive = Mock(spec=Path)
    snapshot = LocalSnapshot(id="temporary", base_path=Path("memory"))
    monkeypatch.setattr(LocalSnapshot, "_path", lambda self: archive)
    await snapshot._retire_sibling_snapshot(Dependencies())
    archive.unlink.assert_called_once_with(missing_ok=True)


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="Shared workspace identity is Unix-only.")
async def test_shared_remote_resume_with_distinct_dependency_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agents.sandbox import runtime_session_manager
    from agents.sandbox.sandboxes.unix_local import UnixLocalSandboxSessionState

    # Model a shared root and two aliases of the same store without opening a workspace.
    monkeypatch.setattr(runtime_session_manager, "_same_workspace", lambda a, b: a == b)
    store = _MemoryStore()
    finished: list[str] = []

    class Client(_FakeClient):
        backend_id = "unix_local"

        def __init__(self, session: _MemorySession) -> None:
            self._dependencies = Dependencies().bind_value(session.name, store)
            super().__init__(session)

        def deserialize_session_state(
            self, payload: dict[str, object]
        ) -> UnixLocalSandboxSessionState:
            return UnixLocalSandboxSessionState.model_validate(payload)

    def worker(name: str) -> FunctionTool:
        @tool(needs_approval=True)
        def finish() -> str:
            finished.append(name)
            return name

        session = _MemorySession(name)
        manifest = Manifest(root="/shared")
        snapshot = RemoteSnapshotSpec(client_dependency_key=name).build("project")
        session.state = UnixLocalSandboxSessionState(manifest=manifest, snapshot=snapshot)
        config = RunConfig(
            sandbox=SandboxRunConfig(
                client=Client(session), options={}, manifest=manifest, snapshot=snapshot
            ),
            tracing_disabled=True,
        )
        agent = SandboxAgent(
            name=name,
            tools=[finish],
            tool_use_behavior="stop_on_first_tool",
            model=ScriptedModel([[function_call("finish", {}, call_id=f"finish-{name}")]]),
        )
        return agent.as_tool(name, name, run_config=config, failure_error_function=None)

    names = ["alpha", "beta"]
    calls = [function_call(name, {"input": "go"}, call_id=name) for name in names]
    parent = Agent(
        name="parent",
        tools=[worker(name) for name in names],
        model=ScriptedModel([calls, [assistant_message("done")]]),
    )
    config = RunConfig(
        tracing_disabled=True, tool_execution=ToolExecutionConfig(max_function_tool_concurrency=1)
    )
    result = await Runner.run(parent, "go", run_config=config)
    state = await RunState.from_json(parent, result.to_state().to_json())
    assert len(state.get_interruptions()) == 2
    for item in state.get_interruptions():
        state.approve(item)
    assert (await Runner.run(parent, state, run_config=config)).final_output == "done"
    assert finished == names


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="Shared workspace identity is Unix-only.")
@pytest.mark.parametrize("join", [True, False])
async def test_paused_sibling_uses_actual_snapshot(
    join: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agents.sandbox import runtime_session_manager
    from agents.sandbox.sandboxes.unix_local import UnixLocalSandboxSessionState

    # Model shared workspace identity and saved bytes without a host workspace.
    monkeypatch.setattr(runtime_session_manager, "_same_workspace", lambda a, b: a == b)
    store = _RetiringStore()

    class Client(_MemoryClient):
        backend_id = "unix_local"

    @tool(needs_approval=True)
    def finish() -> str:
        return "ok"

    def config_for(name: str) -> RunConfig:
        session = _MemorySession(name)
        manifest = Manifest(root="/shared" if name != "gamma" else "/independent")
        session.state = UnixLocalSandboxSessionState(
            manifest=manifest, snapshot=session.state.snapshot
        )
        return RunConfig(
            sandbox=SandboxRunConfig(
                client=Client(session, store),
                options={},
                manifest=manifest,
                snapshot=session.state.snapshot,
            ),
            tracing_disabled=True,
        )

    paused_name = "beta" if join else "gamma"

    def worker(name: str) -> FunctionTool:
        agent = SandboxAgent(
            name=name,
            tools=[finish],
            model=ScriptedModel(
                [
                    *(
                        [[function_call("finish", {}, call_id="inner")]]
                        if name == paused_name
                        else []
                    ),
                    [assistant_message(name)],
                ]
            ),
        )
        return agent.as_tool(
            name,
            name,
            needs_approval=name != "alpha",
            run_config=None if name == "beta" else config_for(name),
            failure_error_function=None,
        )

    @tool(needs_approval=True)
    def other() -> str:
        return "ok"

    names = ["alpha", "beta", "gamma"] + (["other"] if join else [])
    parent = Agent(
        name="parent",
        tools=[other if name == "other" else worker(name) for name in names],
        model=ScriptedModel(
            [
                [
                    function_call(name, {} if name == "other" else {"input": "go"}, call_id=name)
                    for name in names
                ],
                [assistant_message("done")],
            ]
        ),
    )
    config = config_for("beta")
    config.tool_execution = ToolExecutionConfig(max_function_tool_concurrency=1)
    result = await Runner.run(parent, "go", run_config=config)
    (private,) = store.contents.keys() - {"project"}
    for decision in ["beta", "other" if join else "gamma", "finish"]:
        if decision == "other":
            assert config.sandbox is not None
            config.sandbox = SandboxRunConfig(client=config.sandbox.client)
        state = await RunState.from_json(parent, result.to_state().to_json())
        if join and decision == "beta":
            state.reject(next(q for q in state.get_interruptions() if q.tool_name == "gamma"))
        state.approve(next(q for q in state.get_interruptions() if q.tool_name == decision))
        result = await Runner.run(parent, state, run_config=config)
        if decision == "other":
            assert store.contents == {"project": b"seed", private: b"beta"}
        elif decision == "gamma":
            assert store.contents == {"project": b"gamma"}
            parent.tools = [t for t in parent.tools if t.name != "alpha"]
    assert result.final_output == "done"
    assert store.contents == {"project": paused_name.encode()}


@pytest.mark.asyncio
@pytest.mark.parametrize("retry", ["same", "disabled", "removed", "client_only"])
async def test_retirement_after_late_category_failure(
    retry: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _RetiringStore()
    settled = asyncio.Event()
    gather = tool_planning.gather_with_cancel

    # Deliver the native failure only after the entire function batch returns.
    async def coordinate(functions: Awaitable[Any], *native: Awaitable[Any], **kwargs: Any) -> Any:
        async def complete() -> Any:
            value = await functions
            settled.set()
            return value

        return await gather(complete(), *native, **kwargs)

    async def fail(context: object) -> None:
        await asyncio.wait_for(settled.wait(), 5)
        raise ValueError("late category failure")

    original = _worker_config(_MemorySession("alpha"), store)

    def worker(name: str) -> FunctionTool:
        agent = SandboxAgent(name=name, model=ScriptedModel([[assistant_message(name)]]))
        return agent.as_tool(
            name,
            name,
            needs_approval=name == "beta",
            run_config=original if name == "alpha" else _worker_config(_MemorySession(name), store),
            failure_error_function=None,
        )

    alpha = worker("alpha")
    notify = CustomTool(
        name="notify",
        description="Notify",
        on_invoke_tool=lambda ctx, text: "ok",
        custom_data_extractor=fail,
        needs_approval=True,
    )
    parent = Agent(
        name="parent",
        tools=[alpha, worker("beta"), notify],
        model=ScriptedModel(
            [
                [
                    function_call("alpha", {"input": "go"}, call_id="alpha"),
                    function_call("beta", {"input": "go"}, call_id="beta"),
                    ResponseCustomToolCall(
                        type="custom_tool_call", name="notify", call_id="notify", input=""
                    ),
                ],
                [assistant_message("done")],
            ]
        ),
    )
    config = RunConfig(
        tracing_disabled=True, tool_execution=ToolExecutionConfig(max_function_tool_concurrency=1)
    )
    result = await Runner.run(parent, "go", run_config=config)
    state = result.to_state()
    for item in result.interruptions:
        if item.tool_name == "beta":
            state.reject(item)
        else:
            state.approve(item)
    monkeypatch.setattr(tool_planning, "gather_with_cancel", coordinate)
    with pytest.raises(ValueError, match="late category failure"):
        await Runner.run(parent, state, run_config=config)
    assert store.contents["project"] == b"alpha"
    assert len(store.contents) == 2
    if retry == "removed":
        saved = state.to_json()
        parent.tools.remove(alpha)
        state = await RunState.from_json(parent, saved)
    elif retry == "disabled":
        alpha.is_enabled = False
    elif retry == "client_only":
        assert original.sandbox is not None
        original.sandbox = SandboxRunConfig(client=original.sandbox.client)
    assert (await Runner.run(parent, state, run_config=config)).final_output == "done"
    assert store.contents["project"] == b"alpha"
    assert len(store.contents) == (1 if retry == "same" else 2)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("route", "streamed", "parent_disabled", "child_disabled"),
    [
        ("approval", False, False, True),
        ("approval", True, True, False),
        ("approval", False, True, True),
        ("approval", True, False, False),
        ("recovery", False, False, True),
        ("recovery", True, True, False),
        ("handoff", False, True, True),
        ("handoff", True, False, True),
        ("ambiguous", True, True, True),
    ],
)
async def test_retirement_tracing_and_session_recovery(
    route: str, streamed: bool, parent_disabled: bool, child_disabled: bool
) -> None:
    from agents.tracing import custom_span, get_current_span, get_current_trace, trace
    from tests.deferred_session_writes.helpers import _FailingResumeSession
    from tests.testing_processor import fetch_ordered_spans

    class Capture(io.BytesIO):
        def close(self) -> None:
            with custom_span("capture-close"):
                super().close()

    class Session(_MemorySession):
        async def persist_workspace(self) -> io.BytesIO:
            return Capture(self.name.encode())

    class Store(_RetiringStore):
        async def aclose(self) -> None:
            with custom_span("store-close"):
                pass

        async def upload(self, snapshot_id: str, data: io.IOBase) -> None:
            with custom_span("promotion" if snapshot_id == "project" else "publication"):
                await super().upload(snapshot_id, data)

        async def download(self, snapshot_id: str) -> io.BytesIO:
            with custom_span("promotion-read"):
                return await super().download(snapshot_id)

        def delete_sibling_snapshot(self, snapshot_id: str) -> None:
            with custom_span("store-retirement"):
                super().delete_sibling_snapshot(snapshot_id)

    handoff = route in ("handoff", "ambiguous")
    ambiguous = route == "ambiguous"
    store = Store()
    session = _FailingResumeSession()

    def resolve_store(_: Dependencies) -> Store:
        with custom_span("store-resolve"):
            return store

    class Client(_FakeClient):
        # The shared factory lets the test observe resolution and cleanup in separate tasks.
        _dependencies = Dependencies().bind_factory("store", resolve_store, owns_result=True)

    def worker(name: str) -> FunctionTool:
        child = SandboxAgent(name=name, model=ScriptedModel([[assistant_message(name)]]))
        capture = Session(name)
        worker_config = RunConfig(
            tracing_disabled=child_disabled,
            sandbox=SandboxRunConfig(
                client=Client(capture), options={}, snapshot=capture.state.snapshot
            ),
        )
        return child.as_tool(
            name,
            name,
            needs_approval=name == "beta",
            run_config=worker_config,
            failure_error_function=None,
        )

    delegate = Agent(name="delegate", model=ScriptedModel([[assistant_message("delegated")]]))
    calls = [function_call(name, {"input": "go"}, call_id=name) for name in ("alpha", "beta")]
    if handoff:
        calls.append(function_call("transfer_to_delegate", {}, call_id="handoff"))
    parent = Agent(
        handoffs=[delegate] if handoff else [],
        name="parent",
        tools=[worker("alpha"), worker("beta")],
        model=ScriptedModel(
            [
                calls,
                [assistant_message("done")],
            ]
        ),
    )
    config = RunConfig(
        tracing_disabled=parent_disabled,
        tool_execution=ToolExecutionConfig(max_function_tool_concurrency=1),
    )
    paused = await Runner.run(parent, "go", run_config=config, session=session)
    state = paused.to_state()
    state.reject(paused.interruptions[0])

    async def resume() -> Any:
        nonlocal state
        if streamed:
            result = Runner.run_streamed(parent, state, run_config=config, session=session)
            try:
                async for _ in result.stream_events():
                    pass
            except RuntimeError:
                state = result.to_state()
                raise
            return result.final_output
        return (await Runner.run(parent, state, run_config=config, session=session)).final_output

    if route != "approval":
        session.failure = "before"
        with pytest.raises(RuntimeError, match="session append failed"):
            await resume()
        assert store.contents["project"] == b"alpha"
        assert len(store.contents) == 2
    if streamed:
        saved = state.to_json()
        if ambiguous:
            # The same wrapper is now configured on two possible source agents.
            delegate.tools.append(parent.tools[0])
        state = await RunState.from_json(parent, saved)
    with trace("caller") as caller, custom_span("caller-span") as span:
        assert await resume() == ("delegated" if handoff else "done")
        assert get_current_trace() is caller
        assert get_current_span() is span
    assert store.contents["project"] == b"alpha"
    assert len(store.contents) == (2 if ambiguous else 1)
    spans = [getattr(item.span_data, "name", None) for item in fetch_ordered_spans()]
    enabled = not (parent_disabled or child_disabled)
    assert spans.count("store-resolve") == spans.count("store-close") == (3 if enabled else 0)
    for operation in (
        "publication",
        "capture-close",
        "promotion-read",
        "promotion",
        "store-retirement",
    ):
        assert spans.count(operation) == (1 if enabled else 0), operation


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="Shared workspace identity is Unix-only.")
@pytest.mark.parametrize(
    ("join", "disabled"),
    [("now", True), ("later", True), ("now", False), ("durable", True), ("durable", False)],
)
async def test_shared_snapshot_preserves_joiner_opt_out(
    join: str, disabled: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agents.sandbox import runtime_session_manager
    from agents.sandbox.sandboxes.unix_local import UnixLocalSandboxSessionState
    from agents.tracing import custom_span, trace
    from tests.testing_processor import fetch_ordered_spans

    # Model only shared identity. The provider, archive and trace processor stay in memory.
    monkeypatch.setattr(runtime_session_manager, "_same_workspace", lambda a, b: a == b)

    class Client(_MemoryClient):
        backend_id = "unix_local"

    class Store(_RetiringStore):
        async def upload(self, snapshot_id: str, data: io.IOBase) -> None:
            with custom_span("shared-promotion" if snapshot_id == "project" else "shared-save"):
                await super().upload(snapshot_id, data)

        def delete_sibling_snapshot(self, snapshot_id: str) -> None:
            with custom_span("shared-retirement"):
                super().delete_sibling_snapshot(snapshot_id)

    store = Store()

    @tool(needs_approval=True)
    def finish() -> str:
        return "ok"

    def worker(name: str) -> FunctionTool:
        session = _MemorySession(name)
        config = _worker_config(session, store)
        config.tracing_disabled = disabled and name == "beta"
        if name != "gamma":
            manifest = Manifest(root="/shared")
            session.state = UnixLocalSandboxSessionState(
                manifest=manifest, snapshot=session.state.snapshot
            )
            config.sandbox = SandboxRunConfig(
                client=Client(session, store),
                options={},
                manifest=manifest,
                snapshot=session.state.snapshot,
            )
        steps = [ModelStep(output=[assistant_message(name)])]
        if name == "alpha" and join == "durable":
            steps.insert(0, ModelStep(output=[function_call("finish", {}, call_id="inner")]))
        child = SandboxAgent(name=name, tools=[finish], model=ScriptedModel(steps))
        return child.as_tool(
            name,
            name,
            run_config=config,
            failure_error_function=None,
            needs_approval=name == "gamma" or (name == "beta" and join != "now"),
        )

    names = ["alpha", "beta", "gamma"]
    agent = Agent(
        name="parent",
        tools=[worker(name) for name in names],
        model=ScriptedModel(
            [
                [function_call(name, {"input": "go"}, call_id=name) for name in names],
                [assistant_message("done")],
            ]
        ),
    )
    config = RunConfig(tool_execution=ToolExecutionConfig(max_function_tool_concurrency=1))
    result = await Runner.run(agent, "go", run_config=config)
    if join == "durable":
        # An interrupted child saves a resumable copy that must survive promotion.
        state = await RunState.from_json(agent, result.to_state().to_json())
        state.approve(
            next(item for item in state.get_interruptions() if item.tool_name == "finish")
        )
        result = await Runner.run(agent, state, run_config=config)
    if join != "now":
        state = await RunState.from_json(agent, result.to_state().to_json())
        state.approve(next(item for item in state.get_interruptions() if item.tool_name == "beta"))
        result = await Runner.run(agent, state, run_config=config)
    (private,) = store.contents.keys() - {"project"}
    assert store.contents == {"project": b"seed", private: b"beta"}
    state = await RunState.from_json(agent, result.to_state().to_json())
    state.reject(state.get_interruptions()[0])
    with trace("caller"), custom_span("caller-span"):
        assert (await Runner.run(agent, state, run_config=config)).final_output == "done"
    expected = {"project": b"beta"}
    if join == "durable":
        expected[private] = b"beta"
    assert store.contents == expected
    spans = [getattr(item.span_data, "name", None) for item in fetch_ordered_spans()]
    assert spans.count("shared-promotion") == (0 if disabled else 1)
    assert spans.count("shared-retirement") == (0 if disabled or join == "durable" else 1)
