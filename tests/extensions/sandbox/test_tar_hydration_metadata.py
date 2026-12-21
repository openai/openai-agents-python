from __future__ import annotations

import io
import tarfile
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from agents import RunConfig, Runner
from agents.sandbox import Manifest, SandboxAgent, SandboxRunConfig
from agents.sandbox.capabilities import Capability
from agents.sandbox.entries import Dir, InContainerMountStrategy, MountpointMountPattern, S3Mount
from agents.sandbox.errors import MountConfigError, WorkspaceArchiveWriteError
from agents.sandbox.files import EntryKind
from agents.sandbox.snapshot import LocalSnapshot, NoopSnapshot
from agents.testing import ScriptedModel
from tests.test_responses import get_final_output_message


@pytest.fixture(params=["e2b", "daytona"])
async def reconnect_backend(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[Any, Any]]:
    # Use provider doubles for live backend lookup without starting a remote sandbox.
    if request.param == "e2b":
        import test_e2b as e2b

        session, live = e2b._session(workspace_root_ready=True)
        live.commands.exec_root_ready = True
        monkeypatch.setattr(
            e2b.e2b_module,
            "_import_sandbox_class",
            lambda _: AsyncMock(connect=AsyncMock(return_value=live)),
        )
        yield e2b.E2BSandboxClient(), session.state
    else:
        import test_daytona as daytona

        module = daytona._load_daytona_module(monkeypatch)
        async with module.DaytonaSandboxClient() as client:
            created = await client.create(
                manifest=Manifest(root="/workspace"), options=module.DaytonaSandboxClientOptions()
            )
            state = created.state
            state.workspace_root_ready = True
            yield client, state


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["add", "source", "access"])
async def test_resume_capability_mount_changes(
    reconnect_backend: tuple[Any, Any], change: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Use the provider reconnect doubles and observe activation without starting a FUSE process.
    activated: list[Path] = []

    async def activate(self: S3Mount, session: Any, dest: Path, base_dir: Path) -> list[Any]:
        activated.append(dest)
        return []

    monkeypatch.setattr(S3Mount, "apply", activate)
    mount = S3Mount(
        bucket="bucket",
        ephemeral=False,
        mount_strategy=InContainerMountStrategy(pattern=MountpointMountPattern()),
    )

    class Update(Capability):
        def process_manifest(self, manifest: Manifest) -> Manifest:
            existing = manifest.entries["existing"]
            assert isinstance(existing, S3Mount)
            if change == "source":
                existing.bucket = "other"
            elif change == "access":
                existing.read_only = False
            tmp = manifest.entries["tmp"]
            assert isinstance(tmp, Dir)
            tmp.children["new"] = mount.model_copy(deep=True)
            return manifest

    manifest = Manifest(root="/workspace", entries={"existing": mount, "tmp": Dir(ephemeral=True)})

    client, state = reconnect_backend
    state.manifest = manifest
    agent = SandboxAgent(
        name="worker",
        capabilities=[Update(type="add-mount")],
        model=ScriptedModel([[get_final_output_message("done")]]),
    )
    config = RunConfig(sandbox=SandboxRunConfig(client=client, session_state=state))
    if change != "add":
        resume = AsyncMock(wraps=client.resume)
        monkeypatch.setattr(client, "resume", resume)
        with pytest.raises(ValueError, match="existing mount"):
            await Runner.run(agent, "go", run_config=config)
        resume.assert_not_awaited()
        assert not activated
        return
    await Runner.run(agent, "go", run_config=config)
    assert activated == [Path("/workspace/tmp/new")]


@pytest.mark.asyncio
async def test_resume_rejects_retained_mount_with_rebound_credentials(
    reconnect_backend: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def manifest(key: str) -> Manifest:
        mount = S3Mount(
            bucket="bucket",
            ephemeral=False,
            access_key_id=f"test-id-{key}",
            secret_access_key=f"test-secret-{key}",
            mount_strategy=InContainerMountStrategy(pattern=MountpointMountPattern()),
        )
        return Manifest(
            root="/workspace", entries={"tmp": Dir(ephemeral=True, children={"data": mount})}
        ).with_in_container_mount_credential_exposure_acknowledged("tmp/data")

    client, state = reconnect_backend
    state.sandbox_id = "sb-original"
    state.pause_on_exit = True
    state.manifest = manifest("broad")
    state.snapshot = NoopSnapshot(id="snapshot")
    payload = client.serialize_session_state(state)
    assert "test-secret" not in repr(payload)
    restored = client.deserialize_session_state(payload)
    rebound = restored.rebind_persisted_mount_authority(
        manifest("narrow"), provider_backend_id=client.backend_id
    )
    factory = None
    if client.backend_id == "e2b":
        import test_e2b as e2b

        # E2B connect wakes a paused sandbox, even if the caller later rejects the handle.
        factory = AsyncMock(
            get_info=AsyncMock(return_value=SimpleNamespace(state="paused")),
            connect=AsyncMock(),
            create=AsyncMock(return_value=e2b._FakeE2BSandbox()),
        )
        monkeypatch.setattr(e2b.e2b_module, "_import_sandbox_class", lambda _: factory)
        monkeypatch.setattr(
            e2b.e2b_module,
            "_e2b_exception_types",
            lambda *names: (LookupError,) if "SandboxNotFoundException" in names else (),
        )
    with pytest.raises(MountConfigError, match="fresh session") as error:
        await client.resume(rebound)
    assert "test-secret" not in str(error.value)
    assert error.value.__context__ is None

    activated: list[Path] = []

    async def activate(self: S3Mount, session: Any, dest: Path, base_dir: Path) -> list[Any]:
        assert self.access_key_id == "test-id-narrow"
        activated.append(dest)
        return []

    monkeypatch.setattr(S3Mount, "apply", activate)
    # Simulate losing the original backend before retrying with the same state.
    with monkeypatch.context() as missing:
        if factory is not None:
            factory.connect.assert_not_awaited()
            factory.create.assert_not_awaited()
            missing.setattr(factory.get_info, "side_effect", LookupError("gone"))
            factory.connect.return_value = factory.create.return_value
        else:
            import test_daytona as daytona

            missing.setattr(daytona._FakeAsyncDaytona, "get_error", RuntimeError("gone"))

        replacement = await client.resume(rebound)

    await replacement.start()
    assert activated == [Path("/workspace/tmp/data")]
    await replacement.shutdown()
    backend = replacement._inner._sandbox
    if factory is not None:
        assert backend.pause_calls == 1
    else:
        assert backend.state == "stopped"

    resumed = await client.resume(replacement.state)
    await resumed.start()
    assert resumed._inner._sandbox is backend
    assert rebound.sandbox_id == "sb-original"
    assert rebound.mount_authority_rebound
    assert resumed.state.sandbox_id != rebound.sandbox_id
    assert activated == [Path("/workspace/tmp/data")]
    await resumed.shutdown()

    # A new serialized handoff must protect the replacement's live helper again.
    saved = client.serialize_session_state(resumed.state)
    assert "test-secret" not in repr(saved)
    next_state = client.deserialize_session_state(saved).rebind_persisted_mount_authority(
        manifest("rotated"), provider_backend_id=client.backend_id
    )
    with pytest.raises(MountConfigError, match="fresh session"):
        await client.resume(next_state)
    if factory is not None:
        factory.connect.assert_awaited_once_with(
            sandbox_id=backend.sandbox_id, timeout=replacement.state.sandbox_timeout
        )
        factory.create.assert_awaited_once()
    else:
        import test_daytona as daytona

        assert daytona._FakeAsyncDaytona.get_calls[-2:] == [backend.id, backend.id]
        assert len(backend.start_calls) == 1
        assert backend.state == "stopped"


@pytest.mark.asyncio
async def test_resume_validates_tar_before_cleanup_after_probe_timeout(
    reconnect_backend: tuple[Any, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client, state = reconnect_backend
    state.workspace_root_ready = False
    state.manifest = Manifest(
        root="/workspace",
        entries={
            "data": S3Mount(
                bucket="bucket",
                ephemeral=False,
                mount_strategy=InContainerMountStrategy(pattern=MountpointMountPattern()),
            )
        },
    )
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w") as tar:
        tar.addfile(tarfile.TarInfo("data/old-file"))
    archive.seek(0)
    state.snapshot = LocalSnapshot(id="snapshot", base_path=tmp_path)
    await state.snapshot.persist(archive)
    session = await client.resume(state)
    inner = session._inner
    original_exec = inner.exec
    timed_out = False
    files = {"/workspace/keep"}

    async def exec_with_timeout(*cmd: Any, **kwargs: Any) -> Any:
        nonlocal timed_out
        if not timed_out and cmd[:2] == ("test", "-d"):
            timed_out = True
            raise TimeoutError
        return await original_exec(*cmd, **kwargs)

    async def ls(path: Path) -> list[object]:
        return [SimpleNamespace(path=name, kind=EntryKind.FILE) for name in files]

    async def rm(path: Path, *, recursive: bool) -> None:
        files.remove(path.as_posix())

    monkeypatch.setattr(inner, "exec", exec_with_timeout)
    monkeypatch.setattr(inner, "ls", ls)
    monkeypatch.setattr(inner, "rm", rm)
    with pytest.raises(WorkspaceArchiveWriteError) as error:
        await session.start()
    assert error.value.context["member"] == "data/old-file"
    assert timed_out
    assert files == {"/workspace/keep"}


async def _hydrate_with_transport_double(
    backend: str, raw: bytes, monkeypatch: pytest.MonkeyPatch, *, mounted_root: bool = False
) -> bytes:
    # Provider-wire interception is required: do not restore privilege bits on a real filesystem.
    session: Any
    sandbox: Any

    async def hydrate(session: Any) -> None:
        if mounted_root:
            session.state.manifest = Manifest(
                root="/workspace",
                entries={
                    "volume": S3Mount(
                        bucket="bucket",
                        mount_path=Path("."),
                        ephemeral=False,
                        mount_strategy=InContainerMountStrategy(pattern=MountpointMountPattern()),
                    )
                },
            )
        await session.hydrate_workspace(io.BytesIO(raw))

    if backend == "blaxel":
        import test_blaxel as helpers

        sandbox = helpers._FakeSandboxInstance()
        session = helpers._make_session(sandbox)
        await hydrate(session)
        return (
            cast(bytes, sandbox.fs.write_binary_calls[-1][1])
            if sandbox.fs.write_binary_calls
            else b""
        )
    if backend in {"cloudflare", "cloudflare-snapshot"}:
        import test_cloudflare as cloudflare_helpers

        http = cloudflare_helpers._FakeHttp({"POST /exec": cloudflare_helpers._exec_ok_response()})
        session = cloudflare_helpers._make_session(fake_http=http)
        if backend == "cloudflare-snapshot":
            session.state.snapshot = cloudflare_helpers._RestorableSnapshot(
                id="snapshot", payload=raw
            )
            await session.start()
        else:
            await session.hydrate_workspace(io.BytesIO(raw))
        [upload] = [
            call["data"]
            for call in http.calls
            if call["method"] == "POST" and call["url"].endswith("/hydrate")
        ]
        return cast(bytes, upload)
    if backend == "daytona":
        import test_daytona as daytona_helpers

        module = daytona_helpers._load_daytona_module(monkeypatch)
        sandbox = daytona_helpers._FakeDaytonaSandbox()
        session = module.DaytonaSandboxSession.from_state(
            module.DaytonaSandboxSessionState(
                manifest=Manifest(root="/workspace"),
                snapshot=NoopSnapshot(id="snapshot"),
                sandbox_id=sandbox.id,
            ),
            sandbox=sandbox,
        )
        await hydrate(session)
        return (
            cast(bytes, sandbox.fs.upload_file_calls[-1][0])
            if sandbox.fs.upload_file_calls
            else b""
        )
    if backend == "e2b":
        import test_e2b as e2b_helpers

        session, sandbox = e2b_helpers._session(workspace_root_ready=True)
        write = AsyncMock()
        monkeypatch.setattr(sandbox.files, "write", write)
        await hydrate(session)
        return cast(bytes, write.call_args.args[1]) if write.call_args else b""
    if backend == "modal":
        import test_modal as modal_helpers

        module, _, _ = modal_helpers._load_modal_module(monkeypatch)
        sandbox = modal_helpers._RecordingHydrationSandbox()
        session = modal_helpers._hydration_session(module, monkeypatch, sandbox)
        await hydrate(session)
        return b"".join(sandbox.payloads)
    if backend == "vercel":
        import test_vercel as vercel_helpers

        module = vercel_helpers._load_vercel_module(monkeypatch)
        sandbox = vercel_helpers._FakeAsyncSandbox(sandbox_id="synthetic-hydration")
        session = module.VercelSandboxSession.from_state(
            module.VercelSandboxSessionState(
                manifest=Manifest(root="/workspace"),
                snapshot=NoopSnapshot(id="snapshot"),
                sandbox_id=sandbox.sandbox_id,
                workspace_persistence="tar",
            ),
            sandbox=sandbox,
        )
        await session.hydrate_workspace(io.BytesIO(raw))
        return cast(bytes, sandbox.write_files_calls[-1][0]["content"])
    raise AssertionError(backend)


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["blaxel", "daytona", "e2b", "modal"])
async def test_provider_hydration_protects_mounted_root_metadata(
    backend: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w") as tar:
        root = tarfile.TarInfo(".")
        root.type = tarfile.DIRTYPE
        root.mode = 0o700
        tar.addfile(root)

    assert (
        await _hydrate_with_transport_double(
            backend, archive.getvalue(), monkeypatch, mounted_root=True
        )
        == b""
    )
    with pytest.raises(WorkspaceArchiveWriteError):
        await _hydrate_with_transport_double(backend, b"invalid", monkeypatch, mounted_root=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "backend",
    ["blaxel", "cloudflare", "cloudflare-snapshot", "daytona", "e2b", "modal", "vercel"],
)
@pytest.mark.parametrize(("archived_mode", "expected_mode"), [(0o6755, 0o755), (0o660, 0o660)])
async def test_provider_tar_hydration_preserves_data_without_file_privilege_bits(
    backend: str, archived_mode: int, expected_mode: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = io.BytesIO()
    with tarfile.open(fileobj=source, mode="w") as archive:
        directory = tarfile.TarInfo("shared")
        directory.type = tarfile.DIRTYPE
        directory.mode = 0o3770
        archive.addfile(directory)
        member = tarfile.TarInfo("shared/notes.txt")
        member.mode = archived_mode
        member.uid, member.gid = 12345, 23456
        member.uname, member.gname = "synthetic-worker", "synthetic-team"
        member.size = 5
        archive.addfile(member, io.BytesIO(b"notes"))
    raw = source.getvalue()
    uploaded = await _hydrate_with_transport_double(backend, raw, monkeypatch)
    if archived_mode == 0o660:
        assert uploaded == raw
    with tarfile.open(fileobj=io.BytesIO(uploaded), mode="r:*") as archive:
        assert archive.getmember("shared").mode == 0o3770
        member = archive.getmember("shared/notes.txt")
        assert member.mode == expected_mode
        assert (member.uid, member.gid) == (12345, 23456)
        assert (member.uname, member.gname) == ("synthetic-worker", "synthetic-team")
        payload = archive.extractfile(member)
        assert payload is not None
        assert payload.read() == b"notes"
