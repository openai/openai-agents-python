from __future__ import annotations

import asyncio
import io
import json
import uuid
from pathlib import Path

import pytest

from agents import Agent, AgentHooks, RunConfig, Runner, RunState, SQLiteSession
from agents.decorators import tool
from agents.exceptions import UserError
from agents.run_config import ToolExecutionConfig
from agents.sandbox import (
    LocalSnapshotSpec,
    Manifest,
    RemoteSnapshotSpec,
    SandboxAgent,
    SandboxRunConfig,
)
from agents.sandbox.capabilities import Capability
from agents.sandbox.manifest import Environment
from agents.sandbox.sandboxes.unix_local import UnixLocalSandboxClient
from agents.sandbox.session import CallbackSink, Dependencies, Instrumentation, SandboxSessionEvent
from agents.sandbox.session.base_sandbox_session import BaseSandboxSession
from agents.testing import ScriptedModel, assistant_message, function_call
from tests.sandbox.test_snapshot import _FakeRemoteSnapshotClient
from tests.test_responses import get_handoff_tool_call


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "queued",
        "parallel",
        "stream",
        "seed",
        "remote",
        "distinct",
        "automatic",
        "shared",
        "alias",
        "store_alias",
        "link",
        "reverse_link",
        "case_alias",
        "external_link",
        "bad_root",
        "handoff",
        "late_handoff",
        "foreign_id",
        "gated_shared",
        "completed_shared",
        "mixed_shared",
        "mixed_remote",
        "three_readers",
        "joined_reader",
        "joined_remote",
        "completed_three",
        "effective",
        "separate",
        "factory",
        "deferred",
        "invalid",
        "callback",
        "hook",
        "completed_remote",
        "completed_separate",
        "completed_effective",
        "failed",
    ],
)
async def test_sibling_approval_workspaces(
    tmp_path: Path, case: str, request: pytest.FixtureRequest
) -> None:
    roots: dict[str, Path] = {}
    starts: dict[str, set[str]] = {}
    reads: dict[str, tuple[str, set[str]]] = {}
    saves: dict[str, list[str]] = {}
    named_saved = asyncio.Event()

    # Control remote publication order while using real UnixLocal archives.
    class Store(_FakeRemoteSnapshotClient):
        async def upload(self, snapshot_id: str, data: io.IOBase) -> None:
            if case == "remote" and snapshot_id != "project":
                await asyncio.wait_for(named_saved.wait(), 5)
            await super().upload(snapshot_id, data)
            if snapshot_id == "project":
                named_saved.set()

    def markers(root: Path) -> set[str]:
        return {name for name in ("alpha", "beta", "gamma", "seed") if (root / name).exists()}

    def observe(event: SandboxSessionEvent, session: BaseSandboxSession) -> None:
        if event.phase != "finish" or not event.ok:
            return
        name = next(iter(session.state.manifest.environment.value))
        root = Path(session.state.manifest.root)
        if event.op == "start":
            if case == "mixed_remote" and name == "beta":
                assert (root / "settled").exists()
            roots[name] = root
            if name not in starts:
                starts[name] = markers(root)
                (root / name).touch()
                (root / "note").write_text(name)
                if case == "failed" and name == "alpha":
                    raise RuntimeError("start notification failed")
        elif event.op == "stop":
            saves.setdefault(name, []).append(session.state.snapshot.id)

    store = Store()

    def config(
        snapshot_id: str = "project", *, base_path: Path = tmp_path, key: str = "store"
    ) -> RunConfig:
        client = UnixLocalSandboxClient(
            dependencies=Dependencies().bind_factory("store", lambda _: store)
            if case == "factory"
            else Dependencies().bind_value(key, Store() if case == "distinct" else store),
            instrumentation=Instrumentation(sinks=[CallbackSink(observe)]),
            inherit_host_environment=False,
        )
        spec = (
            RemoteSnapshotSpec(client_dependency_key=key)
            if case
            in {
                "remote",
                "distinct",
                "factory",
                "completed_remote",
                "mixed_remote",
                "joined_remote",
            }
            else LocalSnapshotSpec(base_path=base_path)
        )
        return RunConfig(
            sandbox=SandboxRunConfig(
                client=client, snapshot=spec if case == "automatic" else spec.build(snapshot_id)
            ),
            tool_execution=ToolExecutionConfig(
                max_function_tool_concurrency=None
                if case in {"parallel", "remote", "stream"}
                else 1
            ),
            tracing_disabled=True,
        )

    if case == "mixed_remote":
        # Model a final process write at the provider's ordinary pre-capture boundary.
        before_stop = BaseSandboxSession._before_stop

        async def settle(session: BaseSandboxSession) -> None:
            await before_stop(session)
            if "alpha" in session.state.manifest.environment.value:
                (Path(session.state.manifest.root) / "settled").touch()

        request.getfixturevalue("monkeypatch").setattr(BaseSandboxSession, "_before_stop", settle)

    settings = config()
    finish_both = case in {
        "completed_three",
        "hook",
        "completed_remote",
        "completed_separate",
        "completed_effective",
    }
    joined = case in {"joined_reader", "joined_remote"}
    three = joined or case in {"three_readers", "completed_three"}
    mixed = (three and not finish_both) or case in {"mixed_shared", "mixed_remote"}
    completed = mixed or case == "completed_shared"
    gated = completed or case in {"gated_shared", "handoff", "late_handoff", "foreign_id"}
    linked = case in {"link", "reverse_link", "external_link"}
    sharing = gated or linked or case in {"case_alias", "alias", "store_alias", "effective"}
    seeded = sharing or case in {"seed", "separate"}
    if seeded:
        await Runner.run(
            SandboxAgent(
                name="seed",
                default_manifest=Manifest(environment=Environment(value={"seed": "1"})),
                model=ScriptedModel([[assistant_message("done")]]),
            ),
            "go",
            run_config=settings,
        )

    session = None
    callbacks: list[str] = []
    if case == "callback":
        session = SQLiteSession("alpha")
        request.addfinalizer(session.close)
        await session.add_items([{"role": "user", "content": "previous"}])

        async def merge(history, new):
            summary = Agent(name="summary", model=ScriptedModel([[assistant_message("summary")]]))
            result = await Runner.run(
                summary, "summarize", run_config=RunConfig(tracing_disabled=True)
            )
            callbacks.append(result.final_output)
            return history + new

        settings.session_input_callback = merge

    names = ("alpha", "gamma", "beta") if three else ("alpha", "beta")
    shared = tmp_path / "shared"
    shared.mkdir()
    alias_dir = tmp_path / "external" if case == "external_link" else tmp_path
    if linked:
        alias_dir.mkdir(exist_ok=True)
        (alias_dir / "alias.tar").symlink_to(tmp_path / "project.tar")
    if case == "bad_root":
        (tmp_path / "file").touch()

    class SelectRoot(Capability):
        type: str = "select-root"

        def process_manifest(self, manifest: Manifest) -> Manifest:
            label = next(iter(manifest.environment.value))
            target = (
                shared
                if sharing or case == "completed_effective" or label == "alpha"
                else tmp_path / "other"
            )
            return manifest.model_copy(update={"root": str(target)})

    workers = []
    for name in names:

        def reader(label: str):
            @tool(needs_approval=True)
            def read() -> str:
                root = roots[label]
                reads[label] = ((root / "note").read_text(), markers(root))
                return reads[label][0]

            return read

        manifest = Manifest(environment=Environment(value={name: "1"}))
        if (
            (three and name != "gamma")
            or linked
            or case
            in {
                "case_alias",
                "shared",
                "alias",
                "store_alias",
                "separate",
                "bad_root",
            }
        ):
            manifest.root = str(
                shared / ".." / "shared" if case == "alias" and name == "beta" else shared
            )
        if case == "bad_root" and name == "beta":
            manifest.root = str(tmp_path / "file" / "invalid")
        child = SandboxAgent(
            name=name,
            default_manifest=manifest,
            tools=[reader(name)],
            tool_use_behavior="stop_on_first_tool",
            model=ScriptedModel([[assistant_message(name)]])
            if finish_both or (completed and name != "beta")
            else ScriptedModel([[function_call("read", {}, call_id="read-" + name)]]),
        )
        if (
            (joined and name == "gamma")
            or (case == "joined_remote" and name == "beta")
            or (gated and not three)
            or case
            in {
                "effective",
                "separate",
                "completed_separate",
                "completed_effective",
            }
        ):
            child.capabilities = [SelectRoot()]
        if case in {"handoff", "late_handoff"}:
            child = SandboxAgent(
                name=f"{name}-router",
                default_manifest=manifest,
                capabilities=[SelectRoot()],
                handoffs=[child],
                tools=[reader(name)],
                model=ScriptedModel(
                    [
                        [function_call("read", {}, call_id="before-" + name)],
                        [get_handoff_tool_call(child)],
                    ]
                    if case == "late_handoff"
                    else [[get_handoff_tool_call(child)]]
                ),
            )
        child_config = (
            config(key="alternate") if case == "joined_remote" and name == "gamma" else None
        )
        if linked and name == ("alpha" if case == "reverse_link" else "beta"):
            child_config = config("alias", base_path=alias_dir)
        elif name == "beta":
            if case == "case_alias":
                if not (tmp_path / "PROJECT.tar").exists():
                    pytest.skip("Requires a case-insensitive filesystem.")
                child_config = config("PROJECT")
            elif case == "store_alias":
                child_config = config(base_path=shared / "..")
            elif case in {"distinct", "parallel", "stream", "remote", "invalid"}:
                child_config = config("bad/id" if case == "invalid" else "project")
        workers.append(
            child.as_tool(
                name,
                name,
                session=session if name == "alpha" else None,
                needs_approval=(lambda *_: False)
                if case == "completed_separate" and name == "beta"
                else (gated and not (mixed and name != "beta"))
                or case == "deferred"
                or (case == "invalid" and name == "beta"),
                run_config=child_config,
                on_stream=(lambda _: None) if case == "stream" else None,
                failure_error_function=(lambda *_: "failed")
                if case in {"failed", "bad_root", "external_link"}
                else None,
            )
        )

    class Hooks(AgentHooks):
        async def on_tool_start(self, context, agent, tool):
            summary = Agent(name="summary", model=ScriptedModel([[assistant_message("summary")]]))
            await Runner.run(
                summary, "summarize", context=context, run_config=RunConfig(tracing_disabled=True)
            )

    parent = Agent(
        hooks=Hooks() if case == "hook" else None,
        name="parent",
        tools=workers,
        model=ScriptedModel(
            [
                [function_call(name, {"input": "go"}, call_id=name) for name in names],
                [assistant_message("done")],
            ]
        ),
    )

    async def run(value: str | RunState) -> RunState:
        if case == "stream":
            result = Runner.run_streamed(parent, value, run_config=settings)
            async for _ in result.stream_events():
                pass
            return result.to_state()
        return (await Runner.run(parent, value, run_config=settings)).to_state()

    pause = await run("go")
    if finish_both:
        assert not pause.get_interruptions()
        assert starts["beta"] == (
            {"alpha"} if case in {"completed_effective", "completed_three"} else set()
        )
        if case == "completed_remote":
            assert [name for name, _ in store.uploads] == ["project"]
        else:
            assert [p.name for p in tmp_path.glob("*.tar")] == ["project.tar"]
        assert saves["beta"] == ["project"]
        return
    if case == "failed":
        assert [q.agent.name for q in pause.get_interruptions()] == ["beta"]
        assert starts["beta"] == set()
        assert saves == {"beta": ["project"]}
        return
    if case in {"bad_root", "external_link"}:
        assert [q.agent.name for q in pause.get_interruptions()] == ["alpha"]
        state = await RunState.from_string(parent, pause.to_string())
        state.approve(state.get_interruptions()[0])
        assert not (await run(state)).get_interruptions()
        assert reads["alpha"] == ("alpha", {"alpha", "seed"} if seeded else {"alpha"})
        assert "beta" not in starts
        return
    if session is not None:
        assert callbacks == ["summary"]
    assert len(pause.get_interruptions()) == (1 if mixed else 2)
    if case == "shared":
        assert saves == {name: ["project"] for name in names}
        return
    if not sharing and case != "separate":
        assert not any(root.exists() for root in roots.values())
    state = await RunState.from_string(parent, pause.to_string())
    if case == "invalid":
        assert saves == {"alpha": ["project"]}
        return
    if gated or case == "deferred":
        for name in ("beta",) if mixed else names:
            state.approve(next(q for q in state.get_interruptions() if q.tool_name == name))
            serialized = (await run(state)).to_string()
            if completed and name == "alpha":
                saved = json.loads(serialized)
                assert saved["$schemaVersion"] == "1.31"
                assert "sibling_fork" not in json.dumps(saved["generated_items"])
                saved["$schemaVersion"] = "1.29"
                with pytest.raises(UserError, match="1.31"):
                    await RunState.from_json(parent, saved)
            if case == "foreign_id" and name == "alpha":
                # An unrelated archive in the configured store must remain untouched.
                victim = str(uuid.uuid4())
                path = tmp_path / f"{victim}.tar"
                original = (tmp_path / "project.tar").read_bytes()
                path.write_bytes(original)
                state = await RunState.from_string(
                    parent, serialized.replace(saves["alpha"][0], victim)
                )
                state.approve(next(q for q in state.get_interruptions() if q.tool_name == "beta"))
                await run(state)
                assert saves["beta"][0] != victim
                assert path.read_bytes() == original
                return
            state = await RunState.from_string(parent, serialized)
        if case == "late_handoff":
            for question in state.get_interruptions():
                state.approve(question)
            state = await RunState.from_string(parent, (await run(state)).to_string())
        assert {q.agent.name for q in state.get_interruptions()} == (
            {"beta"} if completed else set(names)
        )
    if linked:
        assert (tmp_path / "alias.tar").is_symlink()
    if sharing:
        assert starts["beta"] == ({"alpha", "gamma", "seed"} if joined else {"alpha", "seed"})
        if case == "joined_reader":
            assert [p.name for p in tmp_path.glob("*.tar")] == ["project.tar"]
        elif completed:
            assert saves["beta"][0] != "project"
            if case in {"mixed_remote", "joined_remote"}:
                assert saves["beta"][0] in store.downloads
            else:
                assert (tmp_path / f"{saves['beta'][0]}.tar").exists()
        else:
            assert saves["alpha"][0] == saves["beta"][0]
    if case == "queued":
        state.approve(next(q for q in state.get_interruptions() if q.agent.name == "alpha"))
        state = await RunState.from_string(parent, (await run(state)).to_string())
        assert [q.agent.name for q in state.get_interruptions()] == ["beta"]
    for question in state.get_interruptions():
        state.approve(question)
    final = await run(state)
    assert not final.get_interruptions()
    if sharing:
        for name in ("beta",) if completed else names:
            assert reads[name] == (
                "beta",
                {"seed", "alpha", "beta"} | ({"gamma"} if joined else set()),
            )
        return
    seed = {"seed"} if seeded else set()
    for name in names:
        assert reads[name] == (name, {name} | seed)
        assert starts[name] == seed
        assert saves[name] == [saves[name][0]] * 2
    ids = [saves[name][0] for name in names]
    assert ids.count("project") == (2 if case == "distinct" else 0 if case == "automatic" else 1)


@pytest.mark.asyncio
async def test_skipped_recovery_save_cannot_resume_from_missing_archive(tmp_path: Path) -> None:
    from agents import UserError
    from agents.exceptions import ModelTimeoutError
    from agents.testing import ModelStep

    async def fail() -> None:
        raise RuntimeError("pre-stop failed")

    # Capture the real client wrapper because instrumentation exposes only the inner session.
    sessions: list[BaseSandboxSession] = []

    class Client(UnixLocalSandboxClient):
        async def create(self, **kwargs):
            session = await super().create(**kwargs)
            sessions.append(session)
            return session

    @tool
    async def edit() -> str:
        sessions[-1].register_pre_stop_hook(fail)
        with pytest.raises(RuntimeError, match="pre-stop failed"):
            await sessions[-1].run_pre_stop_hooks()
        return "edited"

    client = Client(inherit_host_environment=False)
    config = RunConfig(
        sandbox=SandboxRunConfig(
            client=client, snapshot=LocalSnapshotSpec(base_path=tmp_path).build("project")
        ),
        tracing_disabled=True,
    )
    worker = SandboxAgent(
        name="worker",
        tools=[edit],
        model=ScriptedModel(
            [
                [assistant_message("seed")],
                [function_call("edit", {}, call_id="edit")],
                ModelStep.raise_error(ModelTimeoutError(1)),
                [assistant_message("unexpected")],
            ]
        ),
    )
    await Runner.run(worker, "seed", run_config=config)
    original = (tmp_path / "project.tar").read_bytes()
    failed = Runner.run_streamed(worker, "edit", run_config=config)
    with pytest.raises(ModelTimeoutError):
        async for _ in failed.stream_events():
            pass
    state = await RunState.from_string(worker, failed.to_state().to_string())
    with pytest.raises(UserError, match="unrecoverable"):
        await Runner.run(worker, state, run_config=config)
    assert (tmp_path / "project.tar").read_bytes() == original


@pytest.mark.asyncio
async def test_deferred_upload_keeps_protected_session_diagnostics_private() -> None:
    # Exercise the publication boundary without acquiring a mount or contacting a provider.
    from agents.sandbox.entries import DockerVolumeMountStrategy, S3Mount
    from agents.sandbox.errors import SnapshotPersistError
    from agents.sandbox.runtime_session_manager import _SiblingWorkspace, _WorkspaceArchive
    from agents.sandbox.session.sandbox_session_state import SandboxSessionState

    class Store(_FakeRemoteSnapshotClient):
        async def upload(self, snapshot_id: str, data: io.IOBase) -> None:
            raise RuntimeError("synthetic provider detail")

    seed = RemoteSnapshotSpec(client_dependency_key="store").build("project")
    bindings = Dependencies().bind_value("store", Store())
    state = SandboxSessionState(
        type="unix_local",
        snapshot=seed,
        manifest=Manifest(
            entries={
                "data": S3Mount(
                    bucket="example-bucket",
                    access_key_id="example-access-key",
                    secret_access_key="synthetic-placeholder",
                    mount_strategy=DockerVolumeMountStrategy(driver="rclone"),
                )
            }
        ),
    )
    archive = _WorkspaceArchive.capture(seed, bindings, ".")
    workspace = _SiblingWorkspace(archive, {1: archive}, gated={1}, receipt={})
    with io.BytesIO() as data:
        workspace.staged = (state, data, bindings)
        with pytest.raises(SnapshotPersistError, match="protected mount configuration") as exc:
            await workspace.publish_deferred()
    assert exc.value.__cause__ is None
    assert exc.value.__context__ is None
    assert "synthetic provider detail" not in repr(vars(exc.value))
    assert not workspace.receipt
