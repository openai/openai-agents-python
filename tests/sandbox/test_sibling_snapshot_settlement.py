"""Exercise sibling save order with in-memory sessions and a byte store."""

from __future__ import annotations

import asyncio
import io
import sys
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
    store = _MemoryStore()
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
    assert contents["project"] == last_writer.encode()


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="Shared workspace identity is Unix-only.")
async def test_retry_keeps_latest_shared_save(monkeypatch: pytest.MonkeyPatch) -> None:
    from agents.sandbox import runtime_session_manager
    from agents.sandbox.sandboxes.unix_local import UnixLocalSandboxSessionState

    # Only model the shared root identity. All reads and writes use the in-memory store.
    monkeypatch.setattr(runtime_session_manager, "_same_workspace", lambda a, b: a == b)
    store = _MemoryStore()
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
    config = RunConfig(
        tracing_disabled=True, tool_execution=ToolExecutionConfig(max_function_tool_concurrency=1)
    )
    result = await Runner.run(parent, "go", run_config=config)
    state = result.to_state()
    state.approve(next(item for item in result.interruptions if item.tool_name == "gamma"))
    result = await Runner.run(parent, state, run_config=config)
    assert store.contents["project"] == b"seed"
    state = result.to_state()
    state.approve(result.interruptions[0])
    with pytest.raises(UserError, match="post-output failure"):
        await Runner.run(parent, state, run_config=config, hooks=Hooks())
    restored = await RunState.from_json(parent, state.to_json())
    result = await Runner.run(parent, restored, run_config=config)
    assert result.final_output == "done"
    assert reads == [("alpha", b"seed"), ("gamma", b"seed"), ("beta", b"seed alpha")]
    assert store.contents["project"] == b"seed alpha beta"
