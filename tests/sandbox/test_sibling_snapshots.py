from __future__ import annotations

import asyncio
import io
import json
import tarfile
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
from agents.sandbox.entries import File
from agents.sandbox.manifest import Environment
from agents.sandbox.sandboxes.unix_local import UnixLocalSandboxClient, UnixLocalSandboxSessionState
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
        "disabled_owner",
        "replaced_owner",
        "late_join",
        "resume_together",
        "moved_owner",
        "moved_named",
        "incompatible_join",
        "static_join",
        "client_only",
        "incompatible_static",
        "fresh_first",
        "compatible_first",
        "still_paused",
        "deferred_custom",
        "deferred_latest",
        "second_upload",
        "promotion_download",
        "promotion_upload",
        "promotion_close",
        "parallel_alias",
        "deferred_failure",
        "deferred_success",
        "stop_notification",
        "capture_notification",
        "first_upload",
        "deferred_rejection",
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
        "replaced_link",
        "case_alias",
        "external_link",
        "bad_root",
        "completed_bad_root",
        "handoff",
        "late_handoff",
        "foreign_id",
        "gated_shared",
        "missing_paused_owner",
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
    tmp_path: Path, case: str, request: pytest.FixtureRequest, caplog: pytest.LogCaptureFixture
) -> None:
    moves = case in {"moved_owner", "moved_named"}
    fresh_first = case in {"fresh_first", "still_paused", "compatible_first"}
    static_join = fresh_first or case in {"static_join", "incompatible_static", "client_only"}
    simultaneous = static_join or case in {"resume_together", "incompatible_join"}
    incompatible = case in {
        "fresh_first",
        "still_paused",
        "incompatible_static",
        "incompatible_join",
    }
    roots: dict[str, Path] = {}
    starts: dict[str, set[str]] = {}
    reads: dict[str, tuple[str, set[str]]] = {}
    saves: dict[str, list[str]] = {}
    named_saved = asyncio.Event()
    uploading = asyncio.Event()
    late_created = asyncio.Event()
    late_started = asyncio.Event()
    late_uploaded = asyncio.Event()
    producer_enabled = True
    promotion = case.startswith("promotion_")
    edited = asyncio.Event()
    joined_after_edit = asyncio.Event()
    deferred_save = promotion or case in {
        "deferred_latest",
        "second_upload",
        "deferred_custom",
        "deferred_failure",
        "deferred_success",
        "stop_notification",
        "capture_notification",
        "first_upload",
        "deferred_rejection",
    }
    both_created = asyncio.Event()
    created = 0

    class Client(UnixLocalSandboxClient):
        # Force both equivalent bindings to reach startup in the same batch.
        async def create(self, **kwargs):
            nonlocal created
            session = await super().create(**kwargs)
            if case == "late_join" and "beta" in session.state.manifest.environment.value:
                await asyncio.wait_for(uploading.wait(), 5)
                late_created.set()
            if (
                simultaneous
                and not fresh_first
                and "beta" in session.state.manifest.environment.value
            ):
                await asyncio.wait_for(edited.wait(), 5)
            if case == "parallel_alias" and "seed" not in session.state.manifest.environment.value:
                created += 1
                if created == 2:
                    both_created.set()
                await asyncio.wait_for(both_created.wait(), 5)
            return session

        # Hold the original owner until the fresh sibling has completed or failed startup.
        async def resume(self, state):
            if fresh_first and "alpha" in state.manifest.environment.value:
                await asyncio.wait_for(late_started.wait(), 5)
            return await super().resume(state)

        async def delete(self, session):
            if fresh_first and "beta" in session.state.manifest.environment.value:
                late_started.set()
            return await super().delete(session)

    # Control remote publication order while using real UnixLocal archives.
    class Store(_FakeRemoteSnapshotClient):
        async def download(self, snapshot_id: str) -> io.IOBase:
            if case == "promotion_download":
                raise RuntimeError("synthetic provider detail")
            if case in {"promotion_upload", "promotion_close"}:

                class Stream(io.BytesIO):
                    def close(self) -> None:
                        super().close()
                        raise OSError("download close failed")

                return Stream(self._stored[snapshot_id])
            return await super().download(snapshot_id)

        async def upload(self, snapshot_id: str, data: io.IOBase) -> None:
            if case == "second_upload" and len(self.uploads) == 1 and snapshot_id != "project":
                raise RuntimeError("replacement upload failed")
            if case == "first_upload" and snapshot_id != "project":
                raise RuntimeError("first upload failed")
            if case == "promotion_upload" and snapshot_id == "project":
                raise RuntimeError("synthetic provider detail")
            if case == "remote" and snapshot_id != "project":
                await asyncio.wait_for(named_saved.wait(), 5)
            if case == "late_join" and snapshot_id != "project":
                if not uploading.is_set():
                    uploading.set()
                    await asyncio.wait_for(late_created.wait(), 5)
                    # If both sessions entered, force the older archive to arrive last.
                    if late_started.is_set():
                        await asyncio.wait_for(late_uploaded.wait(), 5)
                else:
                    await super().upload(snapshot_id, data)
                    late_uploaded.set()
                    return
            await super().upload(snapshot_id, data)
            if snapshot_id == "project":
                named_saved.set()

    def markers(root: Path) -> set[str]:
        return {name for name in ("alpha", "beta", "gamma", "seed") if (root / name).exists()}

    def observe(event: SandboxSessionEvent, session: BaseSandboxSession) -> None:
        if (
            case == "late_join"
            and event.op == "start"
            and event.phase == "start"
            and "beta" in session.state.manifest.environment.value
        ):
            late_started.set()
        if event.phase != "finish" or not event.ok:
            return
        name = next(iter(session.state.manifest.environment.value))
        root = Path(session.state.manifest.root)
        if event.op == "start":
            if simultaneous and name == "beta":
                joined_after_edit.set()
            if case == "mixed_remote" and name == "beta":
                assert (root / "settled").exists()
            roots[name] = root
            if name not in starts:
                if case == "completed_effective" and name == "beta":
                    assert (root / "note").read_text() == "alpha"
                starts[name] = markers(root)
                (root / name).touch()
                (root / "note").write_text(name)
                if case == "failed" and name == "alpha":
                    raise RuntimeError("start notification failed")
        elif event.op == "stop":
            saves.setdefault(name, []).append(session.state.snapshot.id)
            if (name == "beta" and case == "stop_notification") or (
                name == "alpha" and case == "capture_notification"
            ):
                raise RuntimeError("stop notification failed")

    store = Store()

    def config(
        snapshot_id: str = "project", *, base_path: Path = tmp_path, key: str = "store"
    ) -> RunConfig:
        client = Client(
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
                "parallel_alias",
                "late_join",
                "remote",
                "distinct",
                "factory",
                "first_upload",
                "second_upload",
                "promotion_download",
                "promotion_upload",
                "promotion_close",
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
                if simultaneous
                or case
                in {
                    "parallel",
                    "remote",
                    "stream",
                    "parallel_alias",
                    "late_join",
                }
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
    finish_both = deferred_save or case in {
        "parallel_alias",
        "completed_bad_root",
        "completed_three",
        "hook",
        "completed_remote",
        "completed_separate",
        "completed_effective",
    }
    joined = case in {"joined_reader", "joined_remote"}
    three = joined or case in {"three_readers", "completed_three"}
    mixed = (three and not finish_both) or case in {"mixed_shared", "mixed_remote"}
    completed = mixed or case in {"completed_shared", "disabled_owner", "replaced_owner"}
    gated = (
        completed
        or simultaneous
        or case
        in {
            "gated_shared",
            "moved_owner",
            "moved_named",
            "missing_paused_owner",
            "handoff",
            "late_handoff",
            "foreign_id",
        }
    )
    linked = case in {"link", "reverse_link", "external_link"}
    sharing = (
        gated or linked or case in {"case_alias", "alias", "store_alias", "effective", "late_join"}
    )
    seeded = case == "parallel_alias" or sharing or case in {"seed", "separate", "replaced_link"}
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

    names = (
        ("alpha", "gamma", "beta")
        if three or case in {"deferred_latest", "second_upload"}
        else ("alpha", "beta")
    )
    shared = tmp_path / "shared"
    shared.mkdir()
    moved = tmp_path / "moved"
    alias_dir = tmp_path / "external" if case == "external_link" else tmp_path
    if linked or case == "replaced_link":
        alias_dir.mkdir(exist_ok=True)
        (alias_dir / "alias.tar").symlink_to(tmp_path / "project.tar")
    if case in {"bad_root", "completed_bad_root", "deferred_failure"}:
        (tmp_path / "file").touch()

    class SelectRoot(Capability):
        type: str = "select-root"

        def process_manifest(self, manifest: Manifest) -> Manifest:
            label = next(iter(manifest.environment.value))
            if moves and label == "alpha" and moved.exists():
                return manifest.model_copy(update={"root": str(moved)})
            target = (
                shared
                if sharing or case == "completed_effective" or label == "alpha"
                else tmp_path / "other"
            )
            return manifest.model_copy(update={"root": str(target)})

    handled: list[str] = []

    def handle_failure(context, error):
        handled.append(context.tool_name)
        return "failed"

    workers = []
    for name in names:

        def reader(label: str):
            @tool(needs_approval=True)
            async def read() -> str:
                root = roots[label]
                if simultaneous and label == "alpha":
                    (root / "approved").touch()
                    edited.set()
                    if not incompatible:
                        await asyncio.wait_for(joined_after_edit.wait(), 5)
                if linked and label == "beta":
                    (root / "approved").touch()
                reads[label] = ((root / "note").read_text(), markers(root))
                return reads[label][0]

            return read

        manifest = Manifest(environment=Environment(value={name: "1"}))
        if case == "completed_effective":
            # Exercise real manifest writes without launching a nested sandbox for chmod.
            async def skip_metadata(*args):
                pass

            request.getfixturevalue("monkeypatch").setattr(File, "_apply_metadata", skip_metadata)
            manifest.entries["note"] = File(content=b"initial")
        if (
            static_join
            or (case == "moved_named" and name == "beta")
            or (three and name != "gamma")
            or linked
            or case
            in {
                "case_alias",
                "shared",
                "parallel_alias",
                "alias",
                "store_alias",
                "separate",
                "bad_root",
            }
        ):
            manifest.root = str(
                shared / ".." / "shared" if case == "alias" and name == "beta" else shared
            )
        if case in {"bad_root", "completed_bad_root", "deferred_failure"} and name == "beta":
            manifest.root = str(tmp_path / "file" / "invalid")
        child = SandboxAgent(
            name=name,
            default_manifest=manifest,
            tools=[reader(name)],
            tool_use_behavior="stop_on_first_tool",
            model=ScriptedModel([[assistant_message(name)]])
            if finish_both
            or (completed and name != "beta")
            or (case == "replaced_link" and name == "beta")
            else ScriptedModel([[function_call("read", {}, call_id="read-" + name)]]),
        )
        if (
            (joined and name == "gamma")
            or (case == "joined_remote" and name == "beta")
            or (
                gated
                and not three
                and not static_join
                and not (case == "moved_named" and name == "beta")
            )
            or case
            in {
                "effective",
                "late_join",
                "separate",
                "deferred_custom",
                "completed_separate",
                "completed_effective",
            }
        ):
            child.capabilities = [SelectRoot()]
        if case == "replaced_link" and name == "alpha":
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
            config(key="alternate")
            if (case == "joined_remote" and name == "gamma")
            or (case in {"parallel_alias", "late_join"} and name == "beta")
            else None
        )
        if case == "replaced_link" or (
            linked and name == ("alpha" if case == "reverse_link" else "beta")
        ):
            child_config = config("alias", base_path=alias_dir)
        elif name == "beta":
            if case == "case_alias":
                if not (tmp_path / "PROJECT.tar").exists():
                    pytest.skip("Requires a case-insensitive filesystem.")
                child_config = config("PROJECT")
            elif case == "store_alias":
                child_config = config(base_path=shared / "..")
            elif case in {"distinct", "parallel", "stream", "remote", "invalid", "client_only"}:
                child_config = config("bad/id" if case == "invalid" else "project")
        workers.append(
            child.as_tool(
                name,
                name,
                session=session if name == "alpha" else None,
                is_enabled=(lambda *_: producer_enabled) if name == "alpha" else True,
                needs_approval=(lambda *_: False)
                if case == "completed_separate" and name == "beta"
                else (gated and not (mixed and name != "beta"))
                or (deferred_save and name != "alpha")
                or case == "deferred"
                or (case == "invalid" and name == "beta"),
                run_config=child_config,
                on_stream=(lambda _: None) if case == "stream" else None,
                failure_error_function=handle_failure
                if case
                in {
                    "stop_notification",
                    "capture_notification",
                    "first_upload",
                    "failed",
                    "bad_root",
                    "completed_bad_root",
                    "deferred_failure",
                    "external_link",
                }
                else None,
            )
        )

    if case == "replaced_owner":
        replacement = SandboxAgent(name="replacement", model=ScriptedModel([]))
        workers.append(
            replacement.as_tool("alpha", "alpha", is_enabled=lambda *_: not producer_enabled)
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

    async def read_named() -> None:
        await Runner.run(
            SandboxAgent(
                name="probe",
                default_manifest=Manifest(environment=Environment(value={"probe": "1"})),
                model=ScriptedModel([[assistant_message("done")]]),
            ),
            "go",
            run_config=settings,
        )

    pause = await run("go")
    if case == "parallel_alias":
        assert not pause.get_interruptions()
        assert store.downloads == ["project"]
        with tarfile.open(fileobj=io.BytesIO(store._stored["project"])) as archive:
            assert {"alpha", "beta", "seed"} <= {Path(member.name).name for member in archive}
        return
    if deferred_save:
        assert not (tmp_path / "project.tar").exists()
        state = await RunState.from_string(parent, pause.to_string())
        if case == "first_upload":
            assert not handled
            assert "Failed to save completed sandbox workspace" in caplog.text
            assert [q.tool_name for q in state.get_interruptions()] == ["beta"]
            assert any(getattr(item, "output", None) == "alpha" for item in state._generated_items)
            state.approve(state.get_interruptions()[0])
            assert not (await run(state)).get_interruptions()
            assert starts["beta"] == set()
            assert [key for key, _ in store.uploads] == ["project"]
            return
        if case in {"deferred_latest", "second_upload"}:
            state.approve(next(q for q in state.get_interruptions() if q.tool_name == "gamma"))
            state = await RunState.from_string(parent, (await run(state)).to_string())
            state.reject(state.get_interruptions()[0])
            assert not (await run(state)).get_interruptions()
            if case == "second_upload":
                assert "Failed to save completed sandbox workspace" in caplog.text
            await read_named()
            assert starts["probe"] == ({"alpha"} if case == "second_upload" else {"gamma"})
            return
        if promotion:
            state.reject(state.get_interruptions()[0])
            from agents.sandbox.errors import SnapshotPersistError, SnapshotRestoreError

            if case == "promotion_close":
                assert not (await run(state)).get_interruptions()
                with tarfile.open(fileobj=io.BytesIO(store._stored["project"])) as archive:
                    assert "alpha" in {Path(member.name).name for member in archive}
                return
            error = SnapshotPersistError if case == "promotion_upload" else SnapshotRestoreError
            with pytest.raises(error) as failure:
                await run(state)
            assert failure.value.__cause__ is None
            assert failure.value.__context__ is None
            assert "synthetic provider detail" not in repr(vars(failure.value))
            return
        decide = (
            state.reject
            if case in {"deferred_rejection", "deferred_custom", "capture_notification"}
            else state.approve
        )
        decide(state.get_interruptions()[0])
        assert not (await run(state)).get_interruptions()
        with tarfile.open(tmp_path / "project.tar") as archive:
            expected = "beta" if case in {"deferred_success", "stop_notification"} else "alpha"
            assert expected in {Path(member.name).name for member in archive}
        if case in {"deferred_success", "stop_notification"}:
            assert starts["beta"] == set()
            await read_named()
            assert starts["probe"] == {"beta"}
        if case == "capture_notification":
            assert "Failed to clean up sandbox resources after run" in caplog.text
            await read_named()
            assert starts["probe"] == {"alpha"}
        return
    if case == "completed_bad_root":
        assert not pause.get_interruptions()
        assert "beta" not in starts
        with tarfile.open(tmp_path / "project.tar") as archive:
            assert "alpha" in {Path(member.name).name for member in archive}
        return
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
    if case == "replaced_link":
        assert not (tmp_path / "alias.tar").is_symlink()
        state = await RunState.from_string(parent, pause.to_string())
        (question,) = state.get_interruptions()
        state.approve(question)
        assert not (await run(state)).get_interruptions()
        assert reads["alpha"] == ("alpha", {"alpha", "seed"})
        settings = config("alias")
        await read_named()
        assert starts["probe"] == {"beta", "seed"}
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
            resumed_state = await run(state)
            serialized = resumed_state.to_string()
            if completed and name == "alpha":
                saved = json.loads(serialized)
                assert saved["$schemaVersion"] == "1.31"
                assert "sibling_fork" not in json.dumps(saved["generated_items"])
                saved["$schemaVersion"] = "1.29"
                with pytest.raises(UserError, match="1.31"):
                    await RunState.from_json(parent, saved)
            if case in {"disabled_owner", "replaced_owner"} and name == "alpha":
                loaded = await RunState.from_string(parent, serialized)
                loaded.approve(loaded.get_interruptions()[0])
                producer_enabled = False
                with pytest.raises(UserError, match="sandbox"):
                    await run(loaded)
                with pytest.raises(UserError, match="nested agent tool"):
                    await RunState.from_string(parent, serialized)
                assert "beta" not in starts
                return
            if case == "missing_paused_owner":
                loaded = await RunState.from_string(parent, serialized)
                for question in loaded.get_interruptions():
                    loaded.approve(question)
                settings.tool_not_found_behavior = "return_error_to_model"
                producer_enabled = False
                with pytest.raises(UserError, match="sandbox"):
                    await run(loaded)
                assert "beta" not in starts
                producer_enabled = True
                resumed = await run(loaded)
                assert starts["beta"] == {"seed", "alpha"}
                assert [q.agent.name for q in resumed.get_interruptions()] == ["beta"]
                return
            if moves:
                assert (saves["alpha"] == ["project"]) == (case == "moved_named")
                moved.mkdir()
                loaded = await RunState.from_string(parent, serialized)
                loaded.approve(next(q for q in loaded.get_interruptions() if q.tool_name == "read"))
                with pytest.raises(UserError, match="different root"):
                    await run(loaded)
                assert not list(moved.iterdir())
                assert (shared / "alpha").exists()
                assert len(saves["alpha"]) == 1
                return
            if simultaneous:
                if case in {"client_only", "still_paused"}:
                    assert settings.sandbox is not None
                    settings.sandbox = SandboxRunConfig(client=settings.sandbox.client)
                    if case == "still_paused":
                        # The stored child session takes priority over this explicit fallback.
                        settings.sandbox.session_state = UnixLocalSandboxSessionState(
                            manifest=Manifest(root=str(tmp_path / "fallback")),
                            snapshot=LocalSnapshotSpec(base_path=tmp_path).build("fallback"),
                        )
                loaded = (
                    resumed_state
                    if case == "still_paused"
                    else await RunState.from_string(parent, serialized)
                )
                for question in loaded.get_interruptions():
                    if case != "still_paused" or question.tool_name == "beta":
                        loaded.approve(question)
                if incompatible:
                    (tmp_path / "foreign").write_text("unrelated")
                    with tarfile.open(tmp_path / "other.tar", "w") as archive:
                        archive.add(tmp_path / "foreign", arcname="foreign")
                    parent.tools[-1] = child.as_tool(
                        "beta",
                        "beta",
                        needs_approval=True,
                        run_config=config("other"),
                        failure_error_function=None,
                    )
                    with pytest.raises(UserError, match="different snapshot"):
                        await run(loaded)
                    assert "beta" not in starts
                    assert (shared / ("alpha" if fresh_first else "approved")).exists()
                    assert not (shared / "foreign").exists()
                    with tarfile.open(tmp_path / "project.tar") as archive:
                        assert "foreign" not in {Path(entry.name).name for entry in archive}
                    return
                settled = await run(loaded)
                assert [q.agent.name for q in settled.get_interruptions()] == ["beta"]
                assert (shared / "approved").exists()
                if fresh_first:
                    assert starts["beta"] == {"seed", "alpha"}
                with tarfile.open(tmp_path / f"{saves['beta'][0]}.tar") as archive:
                    assert "approved" in {Path(member.name).name for member in archive}
                return
            if case == "foreign_id" and name == "alpha":
                # An unrelated archive in the configured store must remain untouched.
                saved = json.loads(serialized)
                receipt = saved["last_processed_response"]["functions"][0]["sibling_fork"]
                assert receipt["proof"] not in saves["alpha"][0]
                # A different receipt cannot select an existing archive by its public name.
                receipt["proof"] = saves["alpha"][0]
                changed = await RunState.from_json(parent, saved)
                changed.approve(
                    next(q for q in changed.get_interruptions() if q.tool_name == "beta")
                )
                with pytest.raises(UserError, match="checkpoint"):
                    await run(changed)
                assert "beta" not in starts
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
    if case == "queued" or linked:
        state.approve(next(q for q in state.get_interruptions() if q.agent.name == "alpha"))
        state = await RunState.from_string(parent, (await run(state)).to_string())
        assert [q.agent.name for q in state.get_interruptions()] == ["beta"]
        if linked:
            assert (tmp_path / "alias.tar").is_symlink()
    for question in state.get_interruptions():
        state.approve(question)
    final = await run(state)
    assert not final.get_interruptions()
    if linked:
        name = "alias" if case == "reverse_link" else "project"
        with tarfile.open(tmp_path / f"{name}.tar") as archive:
            assert "approved" in {Path(member.name).name for member in archive}
    if case == "late_join":
        assert late_uploaded.is_set()
        with tarfile.open(fileobj=io.BytesIO(store._stored["project"])) as archive:
            assert {"alpha", "beta", "seed"} <= {Path(member.name).name for member in archive}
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
@pytest.mark.parametrize(
    ("calls", "inner", "decisions", "expected"),
    [
        # The independent named save retires both private writers, including the idle standby.
        (
            "delta epsilon beta other",
            "delta epsilon",
            "beta delta.finish epsilon.finish other",
            "beta",
        ),
        # A default workspace can finish last even when a shared save was staged later.
        ("delta alpha beta", "delta alpha", "beta alpha.finish delta.finish", "delta approved"),
        ("delta beta", "delta", "delta.finish -beta", "delta approved"),
        ("delta beta", "delta", "delta.finish beta", "beta"),
        ("alpha beta", "", "beta", "alpha beta"),
        ("alpha beta gamma", "", "beta -gamma", "alpha beta"),
        ("alpha beta gamma", "", "beta gamma", "gamma"),
        ("alpha beta gamma", "gamma", "beta gamma gamma.finish", "gamma approved"),
        ("alpha beta", "beta", "beta beta.finish", "alpha beta approved"),
        ("alpha beta", "alpha", "beta alpha.finish", "alpha beta approved"),
        ("alpha beta", "alpha", "alpha.finish", "alpha beta approved"),
        # Gamma can only stage its edits while beta still needs the seed.
        ("alpha beta gamma", "", "gamma beta", "alpha beta"),
        # Here gamma owns the named archive before the final shared edit.
        ("alpha beta gamma other", "beta", "beta gamma beta.finish other", "gamma"),
        ("gamma alpha beta", "alpha", "alpha alpha.finish beta", "alpha beta approved"),
        ("gamma alpha beta", "gamma alpha", "all", "alpha beta approved"),
        (
            "gamma alpha beta",
            "gamma alpha",
            "beta gamma.finish alpha.finish",
            "alpha beta approved",
        ),
        ("gamma alpha beta", "gamma alpha", "beta alpha.finish gamma.finish", "gamma approved"),
    ],
)
async def test_named_snapshot_after_shared_approval(
    tmp_path: Path, calls: str, inner: str, decisions: str, expected: str
) -> None:
    """Read the configured ID from a new workspace after the approval batch finishes."""
    shared = tmp_path / "shared"
    shared.mkdir()
    independent = tmp_path / "other"
    independent.mkdir()
    snapshot = LocalSnapshotSpec(base_path=tmp_path).build("project")
    observed: dict[str, set[str]] = {}
    current_roots: dict[str, Path] = {}

    class SelectRoot(Capability):
        type: str = "select-root"

        def process_manifest(self, manifest: Manifest) -> Manifest:
            root = independent if "gamma" in manifest.environment.value else shared
            return manifest.model_copy(update={"root": str(root)})

    def observe(event: SandboxSessionEvent, session: BaseSandboxSession) -> None:
        if event.op != "start" or event.phase != "finish" or not event.ok:
            return
        name = next(iter(session.state.manifest.environment.value))
        root = Path(session.state.manifest.root)
        current_roots[name] = root
        observed.setdefault(name, {entry.name for entry in root.glob("*.edit")})
        if name != "probe":
            (root / f"{name}.edit").touch()

    config = RunConfig(
        sandbox=SandboxRunConfig(
            client=UnixLocalSandboxClient(
                instrumentation=Instrumentation(sinks=[CallbackSink(observe)]),
                inherit_host_environment=False,
            ),
            snapshot=snapshot,
        ),
        tool_execution=ToolExecutionConfig(max_function_tool_concurrency=1),
        tracing_disabled=True,
    )

    @tool(needs_approval=True)
    def finish(label: str) -> str:
        root = current_roots[label]
        (root / "approved.edit").touch()
        return "done"

    def worker(name: str) -> SandboxAgent:
        pauses = name in inner.split()
        return SandboxAgent(
            name=name,
            default_manifest=Manifest(environment=Environment(value={name: "1"})),
            capabilities=[SelectRoot()]
            if name in {"alpha", "beta"} or (name == "gamma" and pauses)
            else [],
            tools=[finish] if pauses else [],
            tool_use_behavior="stop_on_first_tool",
            model=ScriptedModel(
                [[function_call("finish", {"label": name}, call_id=f"inner-{name}")]]
                if pauses
                else [[assistant_message(name)]]
            ),
        )

    @tool(needs_approval=True)
    def other() -> str:
        return "done"

    names = calls.split()
    gated = {"beta"} if decisions == "all" else {step.lstrip("-") for step in decisions.split()}
    parent = Agent(
        name="parent",
        tools=[
            other
            if name == "other"
            else worker(name).as_tool(name, name, needs_approval=name in gated)
            for name in names
        ],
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
    result = await Runner.run(parent, "go", run_config=config)
    for decision in decisions.split():
        assert result.interruptions
        named = tmp_path / "project.tar"
        serialized = result.to_state().to_string()
        independent_pause = decision == "gamma.finish" and inner == "gamma"
        if decision == "other" or independent_pause:
            parent.tools = [tool for tool in parent.tools if tool.name != names[0]]
        if (
            independent_pause
            or (decision in {"beta.finish", "other"} and "gamma" in observed)
            or ("epsilon" in names and "beta" in observed)
        ):
            assert named.exists()
        else:
            assert not named.exists()
        state = await RunState.from_string(parent, serialized)
        questions = state.get_interruptions()
        if decision == "all":
            for question in questions:
                state.approve(question)
        else:
            question = next(
                q
                for q in questions
                if (f"{q.agent.name}.finish" if q.tool_name == "finish" else q.tool_name)
                == decision.lstrip("-")
            )
            if decision.startswith("-"):
                state.reject(question)
            else:
                state.approve(question)
        result = await Runner.run(parent, state, run_config=config)

    assert not result.interruptions
    if "alpha" in names:
        assert "alpha.edit" in observed["beta"]
    if "beta" in observed:
        assert not {"gamma.edit", "delta.edit", "epsilon.edit"} & observed["beta"]
    if "gamma" in observed:
        assert observed["gamma"] == set()
    await Runner.run(worker("probe"), "read", run_config=config)
    assert observed["probe"] == {f"{name}.edit" for name in expected.split()}


@pytest.mark.asyncio
@pytest.mark.parametrize("injected", [True, False])
async def test_live_parent_without_child_archive_ownership(tmp_path: Path, injected: bool) -> None:
    """A live join must still persist if the parent will not save to the child's store."""
    manifest = Manifest(root=str(tmp_path / "workspace"))
    snapshot = RemoteSnapshotSpec(client_dependency_key="store").build("project")
    store = _FakeRemoteSnapshotClient()
    observed: list[bool] = []

    def edit(event: SandboxSessionEvent, session: BaseSandboxSession) -> None:
        if event.op == "start" and event.phase == "finish" and event.ok:
            path = Path(session.state.manifest.root) / "edit"
            observed.append(path.exists())
            path.touch()

    parent_client = UnixLocalSandboxClient(
        dependencies=Dependencies().bind_value(
            "store", store if injected else _FakeRemoteSnapshotClient()
        ),
        inherit_host_environment=False,
    )
    child_config = RunConfig(
        sandbox=SandboxRunConfig(
            client=UnixLocalSandboxClient(
                dependencies=Dependencies().bind_value("store", store),
                instrumentation=Instrumentation(sinks=[CallbackSink(edit)]),
                inherit_host_environment=False,
            ),
            snapshot=snapshot,
        ),
        tracing_disabled=True,
    )

    @tool
    def other() -> str:
        return "ok"

    def worker(name: str) -> SandboxAgent:
        return SandboxAgent(
            name=name,
            default_manifest=manifest if name == "child" else Manifest(),
            model=ScriptedModel([[assistant_message("done")]]),
        )

    parent = SandboxAgent(
        name="parent",
        default_manifest=manifest,
        tools=[
            worker("child").as_tool(
                "child", "child", run_config=child_config, failure_error_function=None
            ),
            other,
        ],
        model=ScriptedModel(
            [
                [
                    function_call("child", {"input": "go"}, call_id="child"),
                    function_call("other", {}, call_id="other"),
                ],
                [assistant_message("done")],
            ]
        ),
    )
    session = await parent_client.create(manifest=manifest, snapshot=snapshot) if injected else None
    try:
        if session is not None:
            await session.start()
        sandbox = (
            SandboxRunConfig(session=session)
            if session is not None
            else SandboxRunConfig(client=parent_client, snapshot=snapshot)
        )
        await Runner.run(parent, "go", run_config=RunConfig(sandbox=sandbox, tracing_disabled=True))
        await Runner.run(worker("probe"), "read", run_config=child_config)
        assert observed == [False, True]
        if session is not None:
            assert await session.running()
    finally:
        if session is not None:
            await session.shutdown()
            await parent_client.delete(session)


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["approve", "reject", "nested"])
async def test_shared_parent_saves_after_sibling_decision(tmp_path: Path, decision: str) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    snapshot = LocalSnapshotSpec(base_path=tmp_path).build("project")

    class SelectRoot(Capability):
        type: str = "select-root"

        def process_manifest(self, manifest: Manifest) -> Manifest:
            return manifest.model_copy(update={"root": str(root)})

    restored: set[str] = set()

    @tool(needs_approval=True)
    def finish() -> str:
        (root / "approved").touch()
        return "ok"

    def edit(event: SandboxSessionEvent, session: BaseSandboxSession) -> None:
        if event.op != "start" or event.phase != "finish" or not event.ok:
            return
        name = next(iter(session.state.manifest.environment.value))
        if name == "probe":
            restored.update(p.name for p in Path(session.state.manifest.root).iterdir())
        elif name == "parent":
            if (root / "alpha").exists():
                (root / "parent").touch()
        else:
            (root / name).touch()

    config = RunConfig(
        sandbox=SandboxRunConfig(
            client=UnixLocalSandboxClient(
                instrumentation=Instrumentation(sinks=[CallbackSink(edit)]),
                inherit_host_environment=False,
            ),
            snapshot=snapshot,
        ),
        tracing_disabled=True,
    )
    names = ["alpha", "beta"]
    parent = SandboxAgent(
        name="parent",
        default_manifest=Manifest(root=str(root), environment=Environment(value={"parent": "1"})),
        tools=[
            SandboxAgent(
                name=name,
                default_manifest=Manifest(environment=Environment(value={name: "1"})),
                capabilities=[SelectRoot()],
                tools=[finish],
                tool_use_behavior="stop_on_first_tool",
                model=ScriptedModel(
                    [[function_call("finish", {}, call_id="inner")]]
                    if name == "alpha" and decision == "nested"
                    else [[assistant_message(name)]]
                ),
            ).as_tool(name, name, needs_approval=name == "beta", failure_error_function=None)
            for name in names
        ],
        model=ScriptedModel(
            [
                [function_call(name, {"input": "go"}, call_id=name) for name in names],
                [assistant_message("done")],
            ]
        ),
    )
    pause = await Runner.run(parent, "go", run_config=config)
    state = await RunState.from_string(parent, pause.to_state().to_string())
    question = next(q for q in state.get_interruptions() if q.tool_name == "beta")
    if decision == "reject":
        state.reject(question)
    else:
        state.approve(question)
    final = await Runner.run(parent, state, run_config=config)
    if decision == "nested":
        state = await RunState.from_string(parent, final.to_state().to_string())
        (question,) = state.get_interruptions()
        state.approve(question)
        final = await Runner.run(parent, state, run_config=config)
    assert not final.interruptions
    probe = SandboxAgent(
        name="probe",
        default_manifest=Manifest(environment=Environment(value={"probe": "1"})),
        model=ScriptedModel([[assistant_message("ok")]]),
    )
    await Runner.run(probe, "read", run_config=config)
    assert {"alpha", "parent"} <= restored
    assert ("beta" in restored) == (decision != "reject")
    assert ("approved" in restored) == (decision == "nested")


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["named", "fork", "failed_upload", "failed_replacement"])
async def test_shared_workspace_stop_order(tmp_path: Path, case: str) -> None:
    root = tmp_path / "shared"
    root.mkdir()
    hook_started = asyncio.Event()
    saved = asyncio.Event()
    failed = asyncio.Event()
    failing = {"failed_upload": "alpha", "failed_replacement": "beta"}.get(case)
    restored: set[str] = set()

    class SelectRoot(Capability):
        type: str = "select-root"

        def process_manifest(self, manifest: Manifest) -> Manifest:
            return manifest.model_copy(update={"root": str(root)})

    # Control the first fork upload and the relative timing of real session stops.
    class Store(_FakeRemoteSnapshotClient):
        async def upload(self, snapshot_id: str, data: io.IOBase) -> None:
            if failing and not failed.is_set():
                assert snapshot_id != "project"
                failed.set()
                raise RuntimeError("initial upload failed")
            await super().upload(snapshot_id, data)
            saved.set()

    class Client(UnixLocalSandboxClient):
        async def create(self, **kwargs):
            session = await super().create(**kwargs)
            label = next(iter(session.state.manifest.environment.value))
            if label == "beta" and not failing:
                await asyncio.wait_for(hook_started.wait(), 5)

            async def edit() -> None:
                if label == "probe":
                    restored.update(
                        entry.name for entry in Path(session.state.manifest.root).iterdir()
                    )
                    return
                if label == "alpha" and not failing:
                    hook_started.set()
                    await asyncio.wait_for(saved.wait(), 5)
                (root / label).touch()

            session.register_pre_stop_hook(edit)
            return session

    store = Store()
    config = RunConfig(
        sandbox=SandboxRunConfig(
            client=Client(
                dependencies=Dependencies().bind_value("store", store),
                inherit_host_environment=False,
            ),
            snapshot=RemoteSnapshotSpec(client_dependency_key="store").build("project"),
        ),
        tool_execution=ToolExecutionConfig(max_function_tool_concurrency=1 if failing else None),
        tracing_disabled=True,
    )

    @tool(needs_approval=True)
    def finish() -> str:
        return "ok"

    def worker(name: str) -> SandboxAgent:
        pause = name == failing or (name == "beta" and case == "fork")
        return SandboxAgent(
            name=name,
            default_manifest=Manifest(environment=Environment(value={name: "1"})),
            capabilities=[] if name == "probe" else [SelectRoot()],
            tools=[finish],
            tool_use_behavior="stop_on_first_tool",
            model=ScriptedModel(
                [[function_call("finish", {}, call_id="inner")]]
                if pause
                else [[assistant_message(name)]]
            ),
        )

    names = ["alpha", "beta"]
    if case in {"fork", "failed_replacement"}:
        names.append("gamma")
    parent = Agent(
        name="parent",
        tools=[
            worker(name).as_tool(
                name,
                name,
                needs_approval=name == "gamma",
                failure_error_function=(lambda *_: "handled") if name == failing else None,
            )
            for name in names
        ],
        model=ScriptedModel(
            [
                [function_call(name, {"input": "go"}, call_id=name) for name in names],
                [assistant_message("done")],
            ]
        ),
    )
    result = await Runner.run(parent, "go", run_config=config)
    if case in {"fork", "failed_replacement"}:
        state = await RunState.from_string(parent, result.to_state().to_string())
        for question in state.get_interruptions():
            if question.tool_name == "gamma":
                state.reject(question)
            else:
                state.approve(question)
        result = await Runner.run(parent, state, run_config=config)
    assert failed.is_set() == bool(failing)
    assert not result.interruptions
    await Runner.run(worker("probe"), "read", run_config=config)
    assert "alpha" in restored
    assert ("beta" in restored) == (case != "failed_replacement")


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
            await workspace._publish(
                state,
                data,
                bindings,
                fork=True,
                on_saved=lambda: pytest.fail("A failed upload must not confirm a save."),
            )
    assert exc.value.__cause__ is None
    assert exc.value.__context__ is None
    assert "synthetic provider detail" not in repr(vars(exc.value))
    assert not workspace.receipt
