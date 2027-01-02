from __future__ import annotations

import asyncio
import grp
import hashlib
import io
import json
import os
import subprocess
import tarfile
import uuid
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Literal
from unittest.mock import AsyncMock

import pytest
from pydantic import PrivateAttr, ValidationError

from agents import (
    Agent,
    ComputerProvider,
    ComputerTool,
    RunConfig,
    Runner,
    RunState,
    ToolExecutionConfig,
    UserError,
)
from agents.decorators import tool
from agents.sandbox import (
    LocalSnapshotSpec,
    Manifest,
    RemoteSnapshot,
    RemoteSnapshotSpec,
    SandboxAgent,
    SandboxRunConfig,
    resolve_snapshot,
)
from agents.sandbox.entries import (
    BaseEntry,
    Dir,
    File,
    InContainerMountStrategy,
    LocalDir,
    MountpointMountPattern,
    S3Mount,
)
from agents.sandbox.errors import SnapshotPersistError, SnapshotRestoreError
from agents.sandbox.materialization import MaterializationResult
from agents.sandbox.runtime import SandboxRuntime
from agents.sandbox.sandboxes.unix_local import UnixLocalSandboxClient, UnixLocalSandboxSessionState
from agents.sandbox.session import (
    CallbackSink,
    Dependencies,
    Instrumentation,
    SandboxSessionEvent,
    SandboxSessionState,
)
from agents.sandbox.session.base_sandbox_session import BaseSandboxSession
from agents.sandbox.session.sandbox_session import SandboxSession
from agents.sandbox.snapshot import LocalSnapshot, NoopSnapshot, SnapshotBase
from agents.sandbox.types import ExecResult, Group, Permissions, User
from agents.testing import ModelStep, ScriptedModel, assistant_message
from tests.test_computer_tool_lifecycle import FakeComputer
from tests.test_responses import get_function_tool_call, get_handoff_tool_call
from tests.utils.factories import TestSessionState


class TestNoopSnapshot(SnapshotBase):
    __test__ = False
    type: Literal["test-noop"] = "test-noop"

    async def persist(self, data: io.IOBase, *, dependencies: Dependencies | None = None) -> None:
        _ = (data, dependencies)

    async def restore(self, *, dependencies: Dependencies | None = None) -> io.IOBase:
        _ = dependencies
        raise FileNotFoundError(Path("<test-noop>"))

    async def restorable(self, *, dependencies: Dependencies | None = None) -> bool:
        _ = dependencies
        return False


class TestRestorableSnapshot(SnapshotBase):
    __test__ = False
    type: Literal["test-restorable"] = "test-restorable"
    payload: bytes = b"restored-workspace"

    async def persist(self, data: io.IOBase, *, dependencies: Dependencies | None = None) -> None:
        _ = (data, dependencies)

    async def restore(self, *, dependencies: Dependencies | None = None) -> io.IOBase:
        _ = dependencies
        return io.BytesIO(self.payload)

    async def restorable(self, *, dependencies: Dependencies | None = None) -> bool:
        _ = dependencies
        return True


class _TrackingBytesIO(io.BytesIO):
    def __init__(self, payload: bytes) -> None:
        super().__init__(payload)
        self.close_calls = 0

    def close(self) -> None:
        self.close_calls += 1
        super().close()


class TestClosingRestoreSnapshot(SnapshotBase):
    __test__ = False
    type: Literal["test-closing-restore"] = "test-closing-restore"
    payload: bytes = b"restored-workspace"
    _stream: _TrackingBytesIO = PrivateAttr()

    def model_post_init(self, __context: object) -> None:
        del __context
        self._stream = _TrackingBytesIO(self.payload)

    async def persist(self, data: io.IOBase, *, dependencies: Dependencies | None = None) -> None:
        _ = (data, dependencies)

    async def restore(self, *, dependencies: Dependencies | None = None) -> io.IOBase:
        _ = dependencies
        return self._stream

    async def restorable(self, *, dependencies: Dependencies | None = None) -> bool:
        _ = dependencies
        return True


def test_sandbox_session_state_roundtrip_preserves_custom_snapshot_type() -> None:
    state = TestSessionState(
        manifest=Manifest(),
        snapshot=TestNoopSnapshot(id="custom-snapshot"),
        snapshot_fingerprint="deadbeef",
        snapshot_fingerprint_version="workspace_tar_sha256_v1",
    )

    payload = state.model_dump_json()
    restored = SandboxSessionState.model_validate_json(payload)

    assert isinstance(restored.snapshot, TestNoopSnapshot)
    assert restored.snapshot.id == "custom-snapshot"
    assert restored.snapshot_fingerprint == "deadbeef"
    assert restored.snapshot_fingerprint_version == "workspace_tar_sha256_v1"


def test_sandbox_session_state_model_dump_preserves_snapshot_subclass_fields() -> None:
    state = TestSessionState(
        manifest=Manifest(),
        snapshot=LocalSnapshot(id="local-snapshot", base_path=Path("/tmp/snapshots")),
    )

    payload = state.model_dump()

    assert payload["snapshot"] == {
        "type": "local",
        "id": "local-snapshot",
        "base_path": Path("/tmp/snapshots"),
    }


def test_sandbox_session_state_model_dump_exclude_unset_preserves_snapshot_fields() -> None:
    state = TestSessionState(
        manifest=Manifest(),
        snapshot=LocalSnapshot(id="local-snapshot", base_path=Path("/tmp/snapshots")),
    )

    payload = state.model_dump(exclude_unset=True)

    assert payload["snapshot"] == {
        "type": "local",
        "id": "local-snapshot",
        "base_path": Path("/tmp/snapshots"),
    }


def test_backend_session_state_model_dump_roundtrip_preserves_local_snapshot_fields() -> None:
    state = UnixLocalSandboxSessionState(
        manifest=Manifest(),
        snapshot=LocalSnapshot(id="local-snapshot", base_path=Path("/tmp/snapshots")),
    )

    payload = state.model_dump()
    restored = UnixLocalSandboxSessionState.model_validate(payload)

    assert isinstance(restored.snapshot, LocalSnapshot)
    assert restored.snapshot.base_path == Path("/tmp/snapshots")


def test_snapshot_exclude_unset_preserves_type_discriminator() -> None:
    payload = LocalSnapshot(id="local-snapshot", base_path=Path("/tmp/snapshots")).model_dump(
        exclude_unset=True
    )

    assert payload == {
        "type": "local",
        "id": "local-snapshot",
        "base_path": Path("/tmp/snapshots"),
    }


@pytest.mark.asyncio
async def test_local_snapshot_restorable_requires_file(tmp_path: Path) -> None:
    snapshot = LocalSnapshot(id="local-snapshot", base_path=tmp_path)
    snapshot_path = tmp_path / "local-snapshot.tar"

    assert await snapshot.restorable() is False

    snapshot_path.mkdir()

    assert await snapshot.restorable() is False

    snapshot_path.rmdir()
    snapshot_path.write_bytes(b"workspace")

    assert await snapshot.restorable() is True


def test_snapshot_parse_uses_registered_custom_snapshot_type() -> None:
    parsed = SnapshotBase.parse({"type": "test-noop", "id": "registered"})

    assert isinstance(parsed, TestNoopSnapshot)
    assert parsed.id == "registered"


def test_snapshot_models_are_frozen() -> None:
    snapshot = LocalSnapshot(id="local-snapshot", base_path=Path("/tmp/snapshots"))

    with pytest.raises(ValidationError) as exc_info:
        snapshot.id = "changed"

    assert exc_info.value.errors(include_url=False) == [
        {
            "type": "frozen_instance",
            "loc": ("id",),
            "msg": "Instance is frozen",
            "input": "changed",
        }
    ]


def test_duplicate_snapshot_type_registration_raises() -> None:
    class TestDuplicateSnapshotA(SnapshotBase):
        __test__ = False
        type: Literal["test-duplicate"] = "test-duplicate"

        async def persist(
            self, data: io.IOBase, *, dependencies: Dependencies | None = None
        ) -> None:
            _ = (data, dependencies)

        async def restore(self, *, dependencies: Dependencies | None = None) -> io.IOBase:
            _ = dependencies
            raise FileNotFoundError(Path("<test-duplicate-a>"))

        async def restorable(self, *, dependencies: Dependencies | None = None) -> bool:
            _ = dependencies
            return False

    _ = TestDuplicateSnapshotA

    with pytest.raises(TypeError, match="already registered"):

        class TestDuplicateSnapshotB(SnapshotBase):
            __test__ = False
            type: Literal["test-duplicate"] = "test-duplicate"

            async def persist(
                self, data: io.IOBase, *, dependencies: Dependencies | None = None
            ) -> None:
                _ = (data, dependencies)

            async def restore(self, *, dependencies: Dependencies | None = None) -> io.IOBase:
                _ = dependencies
                raise FileNotFoundError(Path("<test-duplicate-b>"))

            async def restorable(self, *, dependencies: Dependencies | None = None) -> bool:
                _ = dependencies
                return False


def test_snapshot_subclasses_require_type_discriminator_default() -> None:
    with pytest.raises(TypeError, match="must define a non-empty string default for `type`"):

        class TestMissingTypeSnapshot(SnapshotBase):
            __test__ = False

            async def persist(
                self, data: io.IOBase, *, dependencies: Dependencies | None = None
            ) -> None:
                _ = (data, dependencies)

            async def restore(self, *, dependencies: Dependencies | None = None) -> io.IOBase:
                _ = dependencies
                raise FileNotFoundError(Path("<test-missing-type>"))

            async def restorable(self, *, dependencies: Dependencies | None = None) -> bool:
                _ = dependencies
                return False


class _PersistTrackingSession(BaseSandboxSession):
    # Scripted sessions skip the persistence and archive cleanup exercised by stop().
    def __init__(self, snapshot: SnapshotBase) -> None:
        self.state = TestSessionState(manifest=Manifest(), snapshot=snapshot)
        self.persist_workspace_calls = 0
        self.archive = _TrackingBytesIO(b"tracked")

    def _should_compute_snapshot_fingerprint_on_persist(self) -> bool:
        return False

    async def _exec_internal(
        self,
        *command: str | Path,
        timeout: float | None = None,
    ) -> ExecResult:
        pytest.fail("In-memory snapshot persistence must not execute workspace commands.")

    async def read(self, path: Path, *, user: object = None) -> io.IOBase:
        _ = (path, user)
        raise AssertionError("read() should not be called in this test")

    async def write(self, path: Path, data: io.IOBase, *, user: object = None) -> None:
        _ = (path, data, user)
        raise AssertionError("write() should not be called in this test")

    async def running(self) -> bool:
        return True

    async def persist_workspace(self) -> io.IOBase:
        self.persist_workspace_calls += 1
        return self.archive

    async def hydrate_workspace(self, data: io.IOBase) -> None:
        _ = data

    async def shutdown(self) -> None:
        return


class _ResumeTrackingSession(BaseSandboxSession):
    def __init__(
        self,
        *,
        snapshot: SnapshotBase | None = None,
        running: bool = True,
        workspace_root: Path,
        workspace_state_preserved: bool = True,
        system_state_preserved: bool = False,
        workspace_root_ready: bool | None = None,
    ) -> None:
        self.state = TestSessionState(
            manifest=Manifest(root=str(workspace_root)),
            snapshot=snapshot or TestRestorableSnapshot(id="resume-snapshot"),
        )
        self.state.workspace_root_ready = (
            workspace_state_preserved if workspace_root_ready is None else workspace_root_ready
        )
        self._running = running
        self._set_start_state_preserved(
            workspace_state_preserved,
            system=system_state_preserved,
        )
        self.clear_calls = 0
        self.hydrate_payloads: list[bytes] = []
        self.apply_manifest_calls: list[bool] = []
        self.apply_manifest_provision_accounts_calls: list[bool] = []
        self.provision_manifest_accounts_calls = 0

    async def _exec_internal(
        self,
        *command: str | Path,
        timeout: float | None = None,
    ) -> ExecResult:
        _ = timeout
        process = await asyncio.create_subprocess_exec(
            *(str(part) for part in command),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await process.communicate()
        return ExecResult(
            stdout=stdout or b"",
            stderr=stderr or b"",
            exit_code=process.returncode or 0,
        )

    async def read(self, path: Path, *, user: object = None) -> io.IOBase:
        _ = (path, user)
        raise AssertionError("read() should not be called in this test")

    async def write(self, path: Path, data: io.IOBase, *, user: object = None) -> None:
        _ = (path, data, user)
        raise AssertionError("write() should not be called in this test")

    async def running(self) -> bool:
        return self._running

    async def persist_workspace(self) -> io.IOBase:
        return io.BytesIO(b"persisted-workspace")

    async def hydrate_workspace(self, data: io.IOBase) -> None:
        payload = data.read()
        assert isinstance(payload, bytes)
        self.hydrate_payloads.append(payload)

    async def shutdown(self) -> None:
        return

    async def _apply_manifest(
        self,
        *,
        only_ephemeral: bool = False,
        provision_accounts: bool = True,
    ) -> MaterializationResult:
        self.apply_manifest_calls.append(only_ephemeral)
        self.apply_manifest_provision_accounts_calls.append(provision_accounts)
        return MaterializationResult(files=[])

    async def apply_manifest(self, *, only_ephemeral: bool = False) -> MaterializationResult:
        return await self._apply_manifest(
            only_ephemeral=only_ephemeral,
            provision_accounts=not only_ephemeral,
        )

    async def provision_manifest_accounts(self) -> None:
        self.provision_manifest_accounts_calls += 1

    async def _clear_workspace_root_on_resume(self) -> None:
        self.clear_calls += 1


@pytest.mark.asyncio
async def test_noop_snapshot_stop_skips_workspace_persist() -> None:
    session = _PersistTrackingSession(NoopSnapshot(id="noop"))

    await session.stop()

    assert session.persist_workspace_calls == 0


@pytest.mark.asyncio
async def test_non_noop_snapshot_stop_persists_workspace() -> None:
    snapshot = TestNoopSnapshot(id="custom-snapshot")
    session = _PersistTrackingSession(snapshot)

    await session.stop()

    assert session.persist_workspace_calls == 1


@pytest.mark.asyncio
async def test_stop_closes_persisted_workspace_archive() -> None:
    snapshot = TestNoopSnapshot(id="custom-snapshot")
    session = _PersistTrackingSession(snapshot)

    await session.stop()

    assert session.archive.close_calls == 1
    assert session.archive.closed


@pytest.mark.asyncio
async def test_non_noop_snapshot_stop_records_snapshot_fingerprint(tmp_path: Path) -> None:
    (tmp_path / "tracked.txt").write_bytes(b"tracked")
    snapshot = TestNoopSnapshot(id="custom-snapshot")
    session = _ResumeTrackingSession(snapshot=snapshot, workspace_root=tmp_path)

    await session.stop()

    assert session.state.snapshot_fingerprint is not None
    assert session.state.snapshot_fingerprint_version == "workspace_tar_sha256_v2"
    cache_payload = session._parse_snapshot_fingerprint_record(
        session._snapshot_fingerprint_cache_path().read_text()
    )
    assert cache_payload["fingerprint"] == session.state.snapshot_fingerprint
    assert cache_payload["version"] == session.state.snapshot_fingerprint_version


@pytest.mark.asyncio
async def test_start_skips_snapshot_restore_when_live_workspace_fingerprint_matches(
    tmp_path: Path,
) -> None:
    session = _ResumeTrackingSession(workspace_root=tmp_path)
    (tmp_path / "tracked.txt").write_bytes(b"tracked")

    await session.stop()

    await session.start()

    assert session.clear_calls == 0
    assert session.hydrate_payloads == []
    assert session.provision_manifest_accounts_calls == 0
    assert session.apply_manifest_calls == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize("workspace_drifted", [False, True])
async def test_start_compares_legacy_fingerprint_before_restoring_workspace(
    tmp_path: Path, workspace_drifted: bool
) -> None:
    workspace = tmp_path / "workspace"
    (workspace / "data").mkdir(parents=True)
    (workspace / "app/data").mkdir(parents=True)
    durable = workspace / "app/data/users.csv"
    durable.write_bytes(b"id,name")
    ordinary = workspace / "app/main.py"
    ordinary.write_bytes(b"print(1)")
    (workspace / "data/scratch.txt").write_bytes(b"scratch")
    # Capture the released archive and fingerprint independently of the current helper.
    legacy_archive = subprocess.run(
        [
            "tar",
            "--exclude=data",
            "--exclude=./data",
            "-C",
            str(workspace),
            "-cf",
            "-",
            ".",
        ],
        check=True,
        capture_output=True,
    ).stdout
    session = _ResumeTrackingSession(
        workspace_root=workspace,
        snapshot=TestRestorableSnapshot(id="legacy", payload=legacy_archive),
    )
    session.state.manifest = Manifest(
        root=workspace.as_posix(), entries={"data": Dir(ephemeral=True)}
    )
    archive_hash = hashlib.sha256(legacy_archive).hexdigest()
    legacy_hash = hashlib.sha256(
        f"{archive_hash}\n{session._resume_manifest_digest()}\n".encode()
    ).hexdigest()
    session.state.snapshot_fingerprint = legacy_hash
    session.state.snapshot_fingerprint_version = "workspace_tar_sha256_v1"
    if workspace_drifted:
        ordinary.write_bytes(b"print(2)")

    await session.start()

    assert session.clear_calls == int(workspace_drifted)
    assert session.hydrate_payloads == ([legacy_archive] if workspace_drifted else [])
    if not workspace_drifted:
        assert durable.read_bytes() == b"id,name"
        await session.stop()
        assert session.state.snapshot_fingerprint_version == "workspace_tar_sha256_v2"


@pytest.mark.asyncio
async def test_start_closes_restored_workspace_archive(tmp_path: Path) -> None:
    snapshot = TestClosingRestoreSnapshot(id="resume-snapshot")
    session = _ResumeTrackingSession(snapshot=snapshot, running=False, workspace_root=tmp_path)

    await session.start()

    assert snapshot._stream.close_calls == 1
    assert snapshot._stream.closed


@pytest.mark.asyncio
async def test_start_restores_snapshot_when_live_workspace_fingerprint_mismatches(
    tmp_path: Path,
) -> None:
    session = _ResumeTrackingSession(workspace_root=tmp_path)
    tracked = tmp_path / "tracked.txt"
    tracked.write_bytes(b"tracked")

    await session.stop()
    tracked.write_bytes(b"drifted")

    await session.start()

    assert session.clear_calls == 1
    assert session.hydrate_payloads == [b"restored-workspace"]
    assert session.provision_manifest_accounts_calls == 1
    assert session.apply_manifest_calls == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize("manifest_mutation", ["ephemeral_entry", "user"])
async def test_start_restores_snapshot_when_resume_manifest_changes(
    tmp_path: Path,
    manifest_mutation: str,
) -> None:
    session = _ResumeTrackingSession(workspace_root=tmp_path)
    (tmp_path / "tracked.txt").write_bytes(b"tracked")

    await session.stop()

    if manifest_mutation == "ephemeral_entry":
        session.state.manifest.entries["ephemeral.txt"] = File(content=b"temp", ephemeral=True)
    else:
        session.state.manifest.users.append(User(name="sandbox-user"))

    await session.start()

    assert session.clear_calls == 1
    assert session.hydrate_payloads == [b"restored-workspace"]
    assert session.provision_manifest_accounts_calls == 1
    assert session.apply_manifest_calls == [True]


@pytest.mark.asyncio
async def test_start_applies_full_manifest_for_fresh_non_restorable_backend(
    tmp_path: Path,
) -> None:
    session = _ResumeTrackingSession(
        snapshot=NoopSnapshot(id="fresh"),
        workspace_root=tmp_path,
        workspace_state_preserved=False,
    )

    await session.start()

    assert session.clear_calls == 0
    assert session.hydrate_payloads == []
    assert session.provision_manifest_accounts_calls == 0
    assert session.apply_manifest_calls == [False]
    assert session.apply_manifest_provision_accounts_calls == [True]


@pytest.mark.asyncio
async def test_start_reapplies_only_ephemeral_manifest_for_preserved_non_restorable_backend(
    tmp_path: Path,
) -> None:
    session = _ResumeTrackingSession(
        snapshot=NoopSnapshot(id="preserved"),
        workspace_root=tmp_path,
        workspace_state_preserved=True,
    )

    await session.start()

    assert session.clear_calls == 0
    assert session.hydrate_payloads == []
    assert session.provision_manifest_accounts_calls == 0
    assert session.apply_manifest_calls == [True]
    assert session.apply_manifest_provision_accounts_calls == [False]


@pytest.mark.asyncio
async def test_start_reapplies_only_ephemeral_manifest_when_preserved_probe_succeeds(
    tmp_path: Path,
) -> None:
    session = _ResumeTrackingSession(
        snapshot=NoopSnapshot(id="preserved-probed"),
        workspace_root=tmp_path,
        workspace_state_preserved=True,
        workspace_root_ready=False,
    )

    await session.start()

    assert session.clear_calls == 0
    assert session.hydrate_payloads == []
    assert session.provision_manifest_accounts_calls == 0
    assert session.apply_manifest_calls == [True]
    assert session.apply_manifest_provision_accounts_calls == [False]


@pytest.mark.asyncio
async def test_start_applies_full_manifest_when_preserved_non_restorable_workspace_unproven(
    tmp_path: Path,
) -> None:
    session = _ResumeTrackingSession(
        snapshot=NoopSnapshot(id="unproven"),
        workspace_root=tmp_path / "missing-workspace",
        workspace_state_preserved=True,
        workspace_root_ready=False,
    )

    await session.start()

    assert session.clear_calls == 0
    assert session.hydrate_payloads == []
    assert session.provision_manifest_accounts_calls == 0
    assert session.apply_manifest_calls == [False]
    assert session.apply_manifest_provision_accounts_calls == [True]


@pytest.mark.asyncio
async def test_start_applies_full_manifest_without_accounts_when_system_state_preserved(
    tmp_path: Path,
) -> None:
    session = _ResumeTrackingSession(
        snapshot=NoopSnapshot(id="system-preserved"),
        workspace_root=tmp_path / "missing-workspace",
        workspace_state_preserved=True,
        system_state_preserved=True,
        workspace_root_ready=False,
    )

    await session.start()

    assert session.clear_calls == 0
    assert session.hydrate_payloads == []
    assert session.provision_manifest_accounts_calls == 0
    assert session.apply_manifest_calls == [False]
    assert session.apply_manifest_provision_accounts_calls == [False]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "snapshot_id",
    [
        "../escape",
        "..\\escape",
        "nested/escape",
        "../",
        "..//",
        "..\\",
        "nested/",
        "nested//",
        "nested\\",
    ],
)
async def test_local_snapshot_rejects_non_basename_ids(
    tmp_path: Path,
    snapshot_id: str,
) -> None:
    snapshot = LocalSnapshot(id=snapshot_id, base_path=tmp_path / "snapshots")

    with pytest.raises(ValueError, match="single path segment"):
        await snapshot.persist(io.BytesIO(b"payload"))

    with pytest.raises(ValueError, match="single path segment"):
        await snapshot.restore()

    assert list(tmp_path.rglob("*.tar")) == []


@pytest.mark.asyncio
async def test_local_snapshot_persist_is_atomic_on_copy_failure(tmp_path: Path) -> None:
    class _FailingSnapshotSource(io.BytesIO):
        def __init__(self) -> None:
            super().__init__(b"new-snapshot")
            self._reads = 0

        def read(self, size: int | None = -1) -> bytes:
            self._reads += 1
            if self._reads == 1:
                return b"new"
            raise OSError("copy failed")

    snapshot = LocalSnapshot(id="atomic", base_path=tmp_path)
    path = tmp_path / "atomic.tar"
    path.write_bytes(b"previous-snapshot")

    with pytest.raises(SnapshotPersistError):
        await snapshot.persist(_FailingSnapshotSource())

    assert path.read_bytes() == b"previous-snapshot"
    assert {p.name for p in tmp_path.iterdir()} == {"atomic.tar"}


class _FakeRemoteSnapshotClient:
    def __init__(self) -> None:
        self.uploads: list[tuple[str, bytes]] = []
        self.downloads: list[str] = []
        self.exists_calls: list[str] = []
        self._stored: dict[str, bytes] = {}

    async def upload(self, snapshot_id: str, data: io.IOBase) -> None:
        payload = data.read()
        assert isinstance(payload, bytes)
        self.uploads.append((snapshot_id, payload))
        self._stored[snapshot_id] = payload

    async def download(self, snapshot_id: str) -> io.IOBase:
        self.downloads.append(snapshot_id)
        return io.BytesIO(self._stored[snapshot_id])

    async def exists(self, snapshot_id: str) -> bool:
        self.exists_calls.append(snapshot_id)
        return snapshot_id in self._stored


class _UploadDownloadOnlyRemoteSnapshotClient:
    def __init__(self) -> None:
        self.uploads: list[tuple[str, bytes]] = []

    async def upload(self, snapshot_id: str, data: io.IOBase) -> None:
        payload = data.read()
        assert isinstance(payload, bytes)
        self.uploads.append((snapshot_id, payload))

    async def download(self, snapshot_id: str) -> io.IOBase:
        return io.BytesIO(b"downloaded")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "streamed,outcome",
    [(s, o) for s in (False, True) for o in ("local", "remote", "model_error")]
    + [(True, "cancelled")],
)
async def test_handoff_rejects_conflicting_snapshots_before_saving(
    tmp_path: Path, streamed: bool, outcome: str
) -> None:
    roots: list[Path] = []

    def write_note(event: SandboxSessionEvent, session: BaseSandboxSession) -> None:
        if event.op == "start" and event.phase == "finish":
            root = Path(session.state.manifest.root)
            roots.append(root)
            (root / "note.txt").write_text(str(len(roots)))

    store = _FakeRemoteSnapshotClient()
    client = UnixLocalSandboxClient(
        dependencies=Dependencies().bind_value("store", store),
        instrumentation=Instrumentation(sinks=[CallbackSink(write_note)]),
        inherit_host_environment=False,
    )
    snapshot = (
        LocalSnapshotSpec(base_path=tmp_path).build("project")
        if outcome == "local"
        else RemoteSnapshotSpec(client_dependency_key="store").build("project")
    )
    config = RunConfig(
        sandbox=SandboxRunConfig(client=client, snapshot=snapshot), tracing_disabled=True
    )
    model = ScriptedModel()
    worker = SandboxAgent(name="worker", model=model)
    router = SandboxAgent(
        name="router", handoffs=[worker], model=ScriptedModel([[get_handoff_tool_call(worker)]])
    )
    if outcome == "model_error":
        model.enqueue(ModelStep.raise_error(ValueError("model failed")))
    elif outcome == "cancelled":

        async def cancelled_dependency(_: object) -> ModelStep:
            dependency: asyncio.Future[ModelStep] = asyncio.get_running_loop().create_future()
            dependency.cancel()
            return await dependency

        model.enqueue(ModelStep.respond(cancelled_dependency))
    else:
        model.enqueue([assistant_message("done")])
    expected = (
        (ValueError, "model failed") if outcome == "model_error" else (UserError, "same snapshot")
    )
    with nullcontext() if outcome == "cancelled" else pytest.raises(expected[0], match=expected[1]):
        if streamed:
            result = Runner.run_streamed(router, "go", run_config=config)
            async for _ in result.stream_events():
                pass
            if outcome == "cancelled":
                assert result.final_output is None
                assert result.run_loop_task is not None and result.run_loop_task.cancelled()
        else:
            await Runner.run(router, "go", run_config=config)
    assert len(set(roots)) == 2
    assert all(not root.exists() for root in roots)
    assert store.uploads == []
    assert not (tmp_path / "project.tar").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["pause", "dispose", "memory", "memory_control"])
async def test_streamed_handoff_preserves_teardown_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    roots: list[Path] = []

    def record(event: SandboxSessionEvent, session: BaseSandboxSession) -> None:
        if event.op == "start" and event.phase == "finish":
            roots.append(Path(session.state.manifest.root))

    client = UnixLocalSandboxClient(
        instrumentation=Instrumentation(sinks=[CallbackSink(record)]),
        inherit_host_environment=False,
    )
    spec = LocalSnapshotSpec(base_path=tmp_path)
    config = RunConfig(
        sandbox=SandboxRunConfig(
            client=client, snapshot=spec if stage == "memory_control" else spec.build("project")
        ),
        tracing_disabled=True,
    )
    worker = SandboxAgent(name="worker", model=ScriptedModel([[assistant_message("done")]]))
    if stage in {"pause", "dispose"}:
        dispose = AsyncMock(side_effect=asyncio.CancelledError if stage == "dispose" else None)
        provider = ComputerProvider[FakeComputer](
            create=AsyncMock(return_value=FakeComputer()), dispose=dispose
        )
        worker.tools = [ComputerTool(computer=provider)]
        worker.model = ScriptedModel([ModelStep(checkpoint_reason="reasoning_deadline_exceeded")])
    else:
        # Cancel the inline writer after worker success without starting memory generation.
        save = AsyncMock(side_effect=asyncio.CancelledError)
        monkeypatch.setattr(SandboxRuntime, "enqueue_memory_result", save)
    router = SandboxAgent(
        name="router", handoffs=[worker], model=ScriptedModel([[get_handoff_tool_call(worker)]])
    )
    result = Runner.run_streamed(router, "go", run_config=config)

    async def drain() -> None:
        async for _ in result.stream_events():
            pass

    if stage == "pause":
        with pytest.raises(UserError, match="same snapshot"):
            await drain()
    elif stage == "dispose":
        await drain()
        assert result.checkpoint_reason == "reasoning_deadline_exceeded"
        assert result.run_loop_task is not None and result.run_loop_task.cancelled()
    else:
        with pytest.raises(asyncio.CancelledError):
            await drain()
    assert len(set(roots)) == 2 and all(not root.exists() for root in roots)
    assert len(list(tmp_path.glob("*.tar"))) == (2 if stage == "memory_control" else 0)


@pytest.mark.asyncio
async def test_failed_handoff_start_leaves_one_snapshot_writer(tmp_path: Path) -> None:
    started = False

    def fail_second_start(event: SandboxSessionEvent, session: BaseSandboxSession) -> None:
        nonlocal started
        if event.op == "start" and event.phase == "start" and started:
            raise ValueError("start failed")
        if event.op == "start" and event.phase == "finish":
            started = True
            (Path(session.state.manifest.root) / "note.txt").write_bytes(b"router")

    client = UnixLocalSandboxClient(
        instrumentation=Instrumentation(sinks=[CallbackSink(fail_second_start, on_error="raise")]),
        inherit_host_environment=False,
    )
    snapshot = LocalSnapshot(base_path=tmp_path, id="project")
    config = RunConfig(
        sandbox=SandboxRunConfig(client=client, snapshot=snapshot), tracing_disabled=True
    )
    worker = SandboxAgent(name="worker", model=ScriptedModel())
    router = SandboxAgent(
        name="router", handoffs=[worker], model=ScriptedModel([[get_handoff_tool_call(worker)]])
    )
    with pytest.raises(RuntimeError, match="sandbox event sink failed"):
        await Runner.run(router, "go", run_config=config)
    with tarfile.open(tmp_path / "project.tar") as archive:
        assert any(Path(name).name == "note.txt" for name in archive.getnames())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "target",
    [
        "same",
        "case",
        "other",
        "remote",
        "offline_local",
        "new_case",
        "new_parent",
        "alias",
        "distinct",
        "symlink",
        "intermediate",
        "directory_link",
        "short_name",
        "short_backup",
        "backup",
    ],
)
async def test_handoff_protects_snapshots_on_resume(
    tmp_path: Path, target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    @tool(needs_approval=True)
    def publish() -> str:
        return "approved"

    last = SandboxAgent(name="last", model=ScriptedModel([[assistant_message("done")]]))
    offline = target in {"remote", "offline_local"}
    worker_type = Agent if offline else SandboxAgent
    worker = worker_type(
        name="worker",
        tools=[publish],
        handoffs=[last],
        model=ScriptedModel(
            [
                [get_function_tool_call("publish", "{}", call_id="approve")],
                [get_handoff_tool_call(last, call_id="last")],
            ]
        ),
    )
    router = SandboxAgent(
        name="router",
        handoffs=[worker],
        model=ScriptedModel([[get_handoff_tool_call(worker)]]),
    )
    started: list[str] = []
    workspaces: list[Path] = []

    def write_marker(event: SandboxSessionEvent, session: BaseSandboxSession) -> None:
        if event.op == "start" and event.phase == "finish":
            started.append(session.state.snapshot.id)
            root = Path(session.state.manifest.root)
            workspaces.append(root)
            (root / "note.txt").write_text(str(len(started)))

    store = _FakeRemoteSnapshotClient()
    client = UnixLocalSandboxClient(
        dependencies=Dependencies().bind_value("store", store),
        instrumentation=Instrumentation(sinks=[CallbackSink(write_marker)]),
        inherit_host_environment=False,
    )
    directory = tmp_path / "old" / "snapshots" if offline else tmp_path / "snapshots"
    spec = LocalSnapshotSpec(base_path=directory)
    config = RunConfig(
        sandbox=SandboxRunConfig(client=client, snapshot=spec), tracing_disabled=True
    )
    pause = await Runner.run(router, "go", run_config=config)
    state = await RunState.from_string(router, pause.to_state().to_string())
    router_id = started[0]
    if not offline:
        assert len(started) == 2 and router_id != started[1]
    archive = directory / f"{router_id}.tar"
    original = archive.read_bytes()

    state.approve(state.get_interruptions()[0])
    # Only the last agent is fresh. The router stays idle throughout the resumed run.
    if offline:
        # The resumed worker has a file where the original worker had a directory.
        directory.parent.rename(tmp_path / "offline")
        directory.parent.touch()
        new = tmp_path / "new" / "snapshots"
        snapshot = (
            RemoteSnapshot(id=router_id, client_dependency_key="store")
            if target == "remote"
            else LocalSnapshot(base_path=new, id=router_id)
        )
        config = RunConfig(
            sandbox=SandboxRunConfig(client=client, snapshot=snapshot),
            tracing_disabled=True,
        )
        result = await Runner.run(router, state, run_config=config)
        assert result.final_output == "done"
        if target == "remote":
            assert [key for key, _ in store.uploads] == [router_id]
        else:
            with tarfile.open(new / archive.name) as saved:
                note = next(item for item in saved if Path(item.name).name == "note.txt")
                data = saved.extractfile(note)
                assert data is not None and data.read() == b"2"
        assert (tmp_path / "offline" / "snapshots" / archive.name).read_bytes() == original
        assert all(not root.exists() for root in workspaces)
        return

    worker_id = started[1]
    worker_archive = directory / f"{worker_id}.tar"
    worker_original = worker_archive.read_bytes()
    target_dir = directory
    target_id = router_id.upper() if target == "case" else router_id
    # Replacing the backup is independent. Its existence must not hide a case alias.
    other = tmp_path / "other"
    other.mkdir()
    (other / archive.name).hardlink_to(archive)
    if target == "other":
        target_dir = other
    elif target == "backup":
        (directory / "backup.tar").hardlink_to(archive)
        target_id = "BACKUP"
    elif target in {"short_name", "short_backup"}:
        # Model the host lookup for an existing Windows 8.3 alias on a POSIX test host.
        target_dir = other
        report = other / "quarterly-report.tar"
        backup = other / "backup-copy.tar"
        (other / archive.name).rename(report)
        backup.hardlink_to(report)
        archive.unlink()
        archive.symlink_to(report)
        target_id = "QUARTE~1" if target == "short_name" else "BACKUP~1"
        short = other / f"{target_id}.tar"
        primary = report if target == "short_name" else backup
        lstat, resolve_alias, replace = Path.lstat, Path.resolve, Path.replace

        def lookup(path: Path) -> os.stat_result:
            return lstat(primary if path == short else path)

        def expand(path: Path, strict: bool = False) -> Path:
            return resolve_alias(primary if path == short else path, strict=strict)

        def replace_alias(path: Path, destination: Path) -> Path:
            return replace(path, primary if destination == short else destination)

        monkeypatch.setattr(Path, "lstat", lookup)
        monkeypatch.setattr(Path, "resolve", expand)
        monkeypatch.setattr(Path, "replace", replace_alias)
    elif target in {"symlink", "intermediate", "directory_link"}:
        # Restore follows both links. Replacing either entry would change the idle workspace.
        target_dir = other
        link = other / "redirect.tar"
        archive.unlink()
        if target == "directory_link":
            link.symlink_to(".", target_is_directory=True)
            archive.symlink_to(link / archive.name)
        else:
            link.symlink_to(archive.name)
            archive.symlink_to(link)
        if target != "symlink":
            target_id = "redirect"
    elif target == "new_parent":
        target_dir = directory / "missing" / ".."
    elif target == "new_case":
        # Both active writers start without an archive on this worker.
        worker_archive.unlink()
        target_id = worker_id.upper()
    elif target in {"alias", "distinct"}:
        directory.rename(tmp_path / "offline")
        target_id = worker_id
        target_dir = other / directory.name
        if target == "alias":
            # Model a bind mount without host privileges. The directories share identity
            # but resolving either path preserves its spelling.
            mount = tmp_path / "mount"
            mount.symlink_to(tmp_path, target_is_directory=True)
            target_dir = mount / directory.name
            resolve = Path.resolve

            def resolve_mount(path: Path, strict: bool = False) -> Path:
                return path if path == target_dir else resolve(path, strict=strict)

            monkeypatch.setattr(Path, "resolve", resolve_mount)
    destination = LocalSnapshotSpec(base_path=target_dir).build(target_id)
    path = target_dir / f"{target_id}.tar"
    conflict = target in {
        "same",
        "new_case",
        "new_parent",
        "alias",
        "symlink",
        "intermediate",
        "directory_link",
        "short_name",
    } or (target == "case" and path.exists())
    resume = RunConfig(
        sandbox=SandboxRunConfig(client=client, snapshot=destination),
        tracing_disabled=True,
    )
    if conflict:
        with pytest.raises(UserError, match="same snapshot"):
            await Runner.run(router, state, run_config=resume)
        if target in {"new_case", "alias"}:
            assert not worker_archive.exists() and not path.exists()
        else:
            assert worker_archive.read_bytes() == worker_original
        assert not (directory / "missing").exists()
        if target == "short_name":
            assert not path.exists()
    else:
        result = await Runner.run(router, state, run_config=resume)
        assert result.final_output == "done"
        saved = other / "backup-copy.tar" if target == "short_backup" else path
        assert saved.read_bytes() != original
    assert started == [router_id, worker_id, worker_id, destination.id]
    assert all(not root.exists() for root in workspaces)
    if target == "directory_link":
        assert path.is_symlink() and path.is_dir()
    if target == "distinct":
        assert worker_archive.read_bytes() != path.read_bytes()
    if target in {"alias", "distinct"}:
        archive = tmp_path / "offline" / archive.name
    assert archive.read_bytes() == original


@pytest.mark.asyncio
async def test_handoff_protects_directory_link_after_parent_creation(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    redirect = tmp_path / "redirect.tar"
    redirect.symlink_to(real, target_is_directory=True)
    alias = tmp_path / "alias"
    alias.symlink_to(redirect.name, target_is_directory=True)
    missing = tmp_path / "new"
    destinations = iter(
        [
            LocalSnapshot(base_path=missing / ".." / "alias", id="first"),
            LocalSnapshot(base_path=tmp_path, id="redirect"),
        ]
    )

    class LinkedSpec(LocalSnapshotSpec):
        def build(self, snapshot_id: str) -> LocalSnapshot:
            return next(destinations)

    roots: list[Path] = []

    def record(event: SandboxSessionEvent, session: BaseSandboxSession) -> None:
        if event.op == "start" and event.phase == "finish":
            roots.append(Path(session.state.manifest.root))

    client = UnixLocalSandboxClient(
        instrumentation=Instrumentation(sinks=[CallbackSink(record)]),
        inherit_host_environment=False,
    )
    worker = SandboxAgent(
        name="worker",
        model=ScriptedModel([ModelStep(checkpoint_reason="reasoning_deadline_exceeded")]),
    )
    router = SandboxAgent(
        name="router", handoffs=[worker], model=ScriptedModel([[get_handoff_tool_call(worker)]])
    )
    config = RunConfig(
        sandbox=SandboxRunConfig(client=client, snapshot=LinkedSpec(base_path=tmp_path)),
        tracing_disabled=True,
    )
    with pytest.raises(UserError, match="same snapshot"):
        await Runner.run(router, "go", run_config=config)
    assert not missing.exists() and not (real / "first.tar").exists()
    assert alias.is_symlink() and redirect.is_symlink() and alias.is_dir()
    assert len(set(roots)) == 2 and all(not root.exists() for root in roots)


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", ["original", "mixed", "other_session"])
async def test_legacy_resume_replaces_original_agent_id_on_next_pause(
    tmp_path: Path, legacy: str
) -> None:
    @tool(needs_approval=True)
    def publish() -> str:
        return "approved"

    def make_agent(call_id: str) -> SandboxAgent:
        return SandboxAgent(
            name="worker",
            tools=[publish],
            model=ScriptedModel([[get_function_tool_call("publish", "{}", call_id=call_id)]]),
        )

    config = RunConfig(
        sandbox=SandboxRunConfig(
            client=UnixLocalSandboxClient(inherit_host_environment=False),
            snapshot=LocalSnapshotSpec(base_path=tmp_path),
        ),
        tracing_disabled=True,
    )
    original = make_agent("first")
    pause = await Runner.run(original, "go", run_config=config)
    state = pause.to_state()
    assert state._sandbox is not None
    payload = state._sandbox["session_state"]
    assert isinstance(payload, dict)
    old_id = str(id(original))
    if legacy == "original":
        state._sandbox = {
            "backend_id": "unix_local",
            "current_agent_id": id(original),
            "session_state": payload,
            "sessions_by_agent": {old_id: payload},
        }
    else:
        # A prior resume could leave a stale raw entry alongside the updated named session.
        entries = state._sandbox["sessions_by_agent"]
        assert isinstance(entries, dict)
        old = {**payload, "snapshot_fingerprint": None, "snapshot_fingerprint_version": None}
        if legacy == "other_session":
            old["session_id"] = str(uuid.uuid4())
        entries[old_id] = old
    worker = make_agent("second")
    restored = await RunState.from_string(worker, state.to_string())
    restored.approve(restored.get_interruptions()[0])
    if legacy == "other_session":
        archive = next(tmp_path.glob("*.tar"))
        before = archive.stat()
        with pytest.raises(UserError, match="same snapshot"):
            await Runner.run(worker, restored, run_config=config)
        assert os.path.samestat(before, archive.stat())
        return
    resumed = await Runner.run(worker, restored, run_config=config)
    assert len(resumed.interruptions) == 1
    saved = resumed.to_state()._sandbox
    assert saved is not None
    entries = saved["sessions_by_agent"]
    assert isinstance(entries, dict) and set(entries) == {"worker"}
    assert isinstance(saved["session_state"], dict)
    assert saved["session_state"]["snapshot"] == payload["snapshot"]


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize(
    "case",
    [
        "nested",
        "top_level",
        "edited",
        "local_dir",
        "missing_child",
        "restored",
        "conflict",
        "ancestor",
        "alias",
        "metadata",
        "missing_group",
        "temporary_alias",
        "temporary_root",
        "invalid_member",
        "archive_name",
        "mounted_root",
        "root_alias",
        "unicode_alias",
        "subpath",
    ],
)
async def test_shared_handoff_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, streamed: bool, case: str
) -> None:
    # Avoid a nested sandbox for entries applied through the ordinary manifest path.
    async def metadata(entry: BaseEntry, session: BaseSandboxSession, dest: Path) -> None:
        dest.chmod(entry.permissions.to_mode())

    monkeypatch.setattr(BaseEntry, "_apply_metadata", metadata)
    root = tmp_path / "workspace"
    base = root if case == "archive_name" else tmp_path
    archive = base / "work.tar"

    def on_start(event: SandboxSessionEvent, session: BaseSandboxSession) -> None:
        if (
            event.op == "start"
            and event.phase == "finish"
            and session.state.manifest.root == str(root)
            and "brief.txt" not in session.state.manifest.entries
        ):
            if case == "edited":
                (root / "preexisting").unlink()
                (root / "copied").unlink()
            if case == "alias":
                (root / "Brief.txt/note").unlink()
                (root / "Brief.txt").rmdir()

    client = UnixLocalSandboxClient(
        inherit_host_environment=False,
        instrumentation=Instrumentation(sinks=[CallbackSink(on_start, on_error="raise")]),
    )

    def config(name: str) -> RunConfig:
        return RunConfig(
            sandbox=SandboxRunConfig(
                client=client,
                snapshot=LocalSnapshot(id=name, base_path=base if name == "work" else tmp_path),
            ),
            tracing_disabled=True,
        )

    previous: dict[str | Path, BaseEntry] = {}
    inputs: dict[str | Path, BaseEntry] = {"brief.txt": File(content=b"new input")}
    expected = {"brief.txt": b"new input"}
    if case == "missing_group":

        def missing_group(name: str) -> grp.struct_group:
            raise KeyError(name)

        monkeypatch.setattr(grp, "getgrnam", missing_group)
        inputs["second"] = File(content=b"second", group=Group(name="missing", users=[]))
    if case == "metadata":
        # Exercise named group selection without requiring a host group or changing ownership.
        group_targets: list[os.stat_result] = []
        chmod = os.fchmod

        def lookup(name: str) -> grp.struct_group:
            assert name == "team"
            return grp.struct_group((name, "", 12345, []))

        def assign_group(fd: int, uid: int, gid: int) -> None:
            assert (uid, gid) == (-1, 12345)
            group_targets.append(os.fstat(fd))

        def fail_chmod(fd: int, mode: int) -> None:
            assert os.path.samestat(group_targets[-1], os.fstat(fd))
            assert mode == 0o640
            raise OSError("metadata failed")

        monkeypatch.setattr(grp, "getgrnam", lookup)
        monkeypatch.setattr(os, "fchown", assign_group)
        monkeypatch.setattr(os, "fchmod", fail_chmod)
        inputs["brief.txt"] = File(
            content=b"new input",
            group=Group(name="team", users=[]),
            permissions=Permissions.from_mode(0o640),
        )
        root.mkdir()
        (root / "note").write_bytes(b"edited")
        expected["note"] = b"edited"
    if case == "root_alias":
        (tmp_path / "target").mkdir()
        root.symlink_to("target", target_is_directory=True)
    # A rejected handoff must never activate a real mount.
    apply_mount = AsyncMock(side_effect=AssertionError("Unexpected mount activation"))
    if case == "mounted_root":
        monkeypatch.setattr(S3Mount, "apply", apply_mount)
        inputs["logical"] = S3Mount(
            bucket="bucket",
            mount_path=Path("."),
            ephemeral=False,
            mount_strategy=InContainerMountStrategy(pattern=MountpointMountPattern()),
        )
    if case == "archive_name":
        inputs["work.tar"] = File(content=b"conflict")
    if case == "invalid_member":
        inputs[Path(r"reports\draft.txt")] = File(content=b"invalid")
    if case == "temporary_root":
        inputs["."] = LocalDir(ephemeral=True)
    if case == "temporary_alias":
        inputs["Brief.txt"] = File(content=b"temporary", ephemeral=True)
    if case == "unicode_alias":
        inputs["caf\u00e9"] = File(content=b"first")
        inputs["cafe\u0301"] = File(content=b"second")
    if case == "subpath":
        inputs["scratch"] = File(content=b"temporary", ephemeral=True)
        # LocalDir does not reapply separately declared descendants as ephemeral inputs.
        inputs["data"] = LocalDir(ephemeral=True)
        inputs["data/new/input.txt"] = File(content=b"nested")
    if case in ("conflict", "alias"):
        inputs = {"first": File(content=b"first"), **inputs}
    if case == "alias":
        previous["Brief.txt/note"] = File(content=b"initial")
    if case in ("local_dir", "missing_child"):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "inputs").mkdir()
        (tmp_path / "inputs/input.txt").write_bytes(b"initial")
        previous["data"] = LocalDir(src=Path("inputs"))
        child = "data/input.txt" if case == "local_dir" else "data/missing.txt"
        inputs[child] = File(content=b"default")
        expected["data/input.txt"] = b"edited"
    if case == "edited":
        previous = {"note": File(content=b"initial"), "deleted": File(content=b"initial")}
        root.mkdir()
        (root / "preexisting").touch()
        monkeypatch.chdir(tmp_path)
        (tmp_path / "inputs").mkdir()
        (tmp_path / "inputs/copied").write_bytes(b"initial")
        inputs["copied"] = File(content=b"default")
        inputs["preexisting"] = File(content=b"default")
        inputs.update(previous)
        previous["."] = LocalDir(src=Path("inputs"))
        inputs["created"] = File(content=b"default")
        expected.update(note=b"edited", created=b"live")
    if case == "restored":
        seed = tmp_path / "seed"
        seed.write_bytes(b"saved")
        with tarfile.open(archive, "w") as saved:
            saved.add(seed, arcname="note")
        expected = {"note": b"edited"}
        inputs["note"] = File(content=b"default")
    if case in ("edited", "restored"):
        inputs["scratch"] = File(content=b"temporary", ephemeral=True)

    reads: list[dict[str, bytes]] = []

    def observe(_: object) -> ModelStep:
        if case == "metadata":
            current = (root / "brief.txt").stat()
            assert current.st_mode & 0o777 == 0o640
            assert len(group_targets) == 2 and os.path.samestat(group_targets[-1], current)
        reads.append(
            {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}
        )
        return ModelStep(output=[assistant_message("done")])

    worker = SandboxAgent(
        name="worker",
        default_manifest=Manifest(root=str(root), entries=inputs),
        model=ScriptedModel([ModelStep.respond(observe)]),
    )

    def transfer(_: object) -> ModelStep:
        if case in ("local_dir", "missing_child"):
            assert (root / "data/input.txt").read_bytes() == b"initial"
            (root / "data/input.txt").write_bytes(b"edited")
        if case == "edited":
            assert not (root / "preexisting").exists()
            (root / "deleted").unlink()
            (root / "created").write_bytes(b"live")
        if case == "restored":
            assert (root / "note").read_bytes() == b"saved"
        if case in ("edited", "restored"):
            (root / "note").write_bytes(b"edited")
        if case == "conflict" and not (root / "brief.txt").exists():
            (root / "brief.txt").mkdir()
        return ModelStep(output=[get_handoff_tool_call(worker)])

    router = SandboxAgent(
        name="router",
        default_manifest=Manifest(root=str(root), entries=previous),
        handoffs=[worker],
        model=ScriptedModel([ModelStep.respond(transfer)]),
    )
    agent, run_config = router, config("work")

    def delegate(_: object) -> ModelStep:
        if case == "ancestor":
            (root / "brief.txt").unlink()
        return ModelStep(output=[get_function_tool_call("ask", '{"input":"go"}', call_id="ask")])

    if case != "top_level":
        agent = SandboxAgent(
            name="outer",
            default_manifest=Manifest(root=str(root), entries=inputs)
            if case == "ancestor"
            else Manifest(root=str(tmp_path / "outer")),
            tools=[
                router.as_tool(
                    "ask",
                    "Ask.",
                    run_config=run_config,
                    failure_error_function=None,
                    on_stream=(lambda _: None) if streamed else None,
                )
            ],
            model=ScriptedModel([ModelStep.respond(delegate)]),
            tool_use_behavior="stop_on_first_tool",
        )
        if case != "ancestor":
            run_config = config("outer")
    rejected = case in (
        "ancestor",
        "alias",
        "conflict",
        "metadata",
        "missing_group",
        "subpath",
        "missing_child",
        "temporary_alias",
        "temporary_root",
        "invalid_member",
        "archive_name",
        "mounted_root",
        "root_alias",
        "unicode_alias",
    )

    async def run(prompt: str) -> None:
        if streamed:
            result = Runner.run_streamed(agent, prompt, run_config=run_config)
            async for _ in result.stream_events():
                pass
            assert result.final_output == "done"
        else:
            assert (await Runner.run(agent, prompt, run_config=run_config)).final_output == "done"

    error = "metadata failed" if case == "metadata" else "shared UnixLocal"
    with pytest.raises(UserError, match=error) if rejected else nullcontext():
        await run("go")
    if rejected:
        assert reads == []
        if case == "missing_child":
            assert (root / "data/input.txt").read_bytes() == b"edited"
            assert not (root / "data/missing.txt").exists()
            assert not (root / "brief.txt").exists()
            assert not archive.exists()
            return
        if case == "mounted_root":
            apply_mount.assert_not_called()
        if case == "root_alias":
            assert root.is_symlink()
        if case not in ("ancestor", "conflict", "metadata", "missing_group"):
            assert not list(root.iterdir())
            assert not archive.exists()
            return
        if case == "ancestor":
            assert not (root / "brief.txt").exists()
            return
        assert not archive.exists()
        if case == "metadata":
            assert list(root.iterdir()) == [root / "note"]
            monkeypatch.setattr(os, "fchmod", chmod)
        elif case == "missing_group":
            assert not list(root.iterdir())
            expected = {"brief.txt": b"corrected", "second": b"second"}
            worker.default_manifest = Manifest(
                root=str(root),
                entries={name: File(content=data) for name, data in expected.items()},
            )
        else:
            assert (root / "brief.txt").is_dir()
            assert not (root / "first").exists()
            (root / "brief.txt").rmdir()
            expected["first"] = b"first"
        # Retry without a partial file or archive suppressing the worker inputs.
        assert isinstance(agent.model, ScriptedModel)
        assert isinstance(router.model, ScriptedModel)
        agent.model.enqueue(ModelStep.respond(delegate))
        router.model.enqueue([get_handoff_tool_call(worker)])
        await run("retry")

    persisted = {}
    with tarfile.open(archive) as saved:
        for member in saved:
            if member.isfile():
                contents = saved.extractfile(member)
                assert contents is not None
                persisted[Path(member.name).as_posix()] = contents.read()
                if case == "metadata" and Path(member.name).name == "brief.txt":
                    assert member.mode & 0o777 == 0o640
    visible = expected.copy()
    if "scratch" in inputs:
        visible["scratch"] = b"temporary"
    assert (reads, persisted) == ([visible], expected)


@pytest.mark.asyncio
async def test_handled_handoff_rejection_preserves_nested_owner(tmp_path: Path) -> None:
    root = tmp_path / "work"
    config = RunConfig(
        sandbox=SandboxRunConfig(
            client=UnixLocalSandboxClient(inherit_host_environment=False),
            snapshot=LocalSnapshot(id="work", base_path=tmp_path),
        ),
        tracing_disabled=True,
    )
    worker = SandboxAgent(
        name="worker",
        default_manifest=Manifest(root=str(root), entries={"data/input": File(content=b"input")}),
        model=ScriptedModel([]),
    )
    router = SandboxAgent(
        name="router",
        default_manifest=Manifest(root=str(root)),
        handoffs=[worker],
        model=ScriptedModel([[get_handoff_tool_call(worker)]]),
    )

    def delegate(_: object) -> ModelStep:
        (root / "note").write_bytes(b"edited")
        return ModelStep(output=[get_function_tool_call("ask", '{"input":"go"}', call_id="ask")])

    def resume(_: object) -> ModelStep:
        assert not (tmp_path / "work.tar").exists()
        assert not (root / "data").exists()
        assert (root / "note").read_bytes() == b"edited"
        (root / "note").write_bytes(b"continued")
        return ModelStep(output=[assistant_message("done")])

    owner = SandboxAgent(
        name="owner",
        default_manifest=Manifest(root=str(root)),
        tools=[router.as_tool("ask", "Ask.", run_config=config)],
        model=ScriptedModel([ModelStep.respond(delegate), ModelStep.respond(resume)]),
    )
    outer = SandboxAgent(
        name="outer",
        default_manifest=Manifest(root=str(tmp_path / "outer")),
        tools=[owner.as_tool("join", "Join.", run_config=config, failure_error_function=None)],
        model=ScriptedModel([[get_function_tool_call("join", '{"input":"go"}', call_id="join")]]),
        tool_use_behavior="stop_on_first_tool",
    )
    outer_config = RunConfig(
        sandbox=SandboxRunConfig(
            client=UnixLocalSandboxClient(inherit_host_environment=False),
            snapshot=LocalSnapshot(id="outer", base_path=tmp_path),
        ),
        tracing_disabled=True,
    )
    assert (await Runner.run(outer, "go", run_config=outer_config)).final_output == "done"
    with tarfile.open(tmp_path / "work.tar") as saved:
        note = saved.extractfile("./note")
        assert note is not None and note.read() == b"continued"


@pytest.mark.asyncio
@pytest.mark.parametrize("shared", [True, False], ids=["shared", "distinct"])
async def test_handoff_snapshot_with_custom_unix_roots(tmp_path: Path, shared: bool) -> None:
    @tool(needs_approval=True)
    def publish() -> str:
        return "approved"

    starts = 0

    def write_marker(event: SandboxSessionEvent, session: BaseSandboxSession) -> None:
        nonlocal starts
        if event.op == "start" and event.phase == "finish":
            starts += 1
            (Path(session.state.manifest.root) / f"marker-{starts}").touch()

    client = UnixLocalSandboxClient(
        instrumentation=Instrumentation(sinks=[CallbackSink(write_marker, on_error="raise")]),
        inherit_host_environment=False,
    )
    root = tmp_path / "project"
    worker = SandboxAgent(
        name="worker",
        default_manifest=Manifest(root=str(root if shared else tmp_path / "other")),
        tools=[publish],
        model=ScriptedModel(
            [
                [get_function_tool_call("publish", "{}", call_id="approve")],
                [assistant_message("done")],
            ]
        ),
    )
    router = SandboxAgent(
        name="router",
        default_manifest=Manifest(root=str(root)),
        handoffs=[worker],
        model=ScriptedModel([[get_handoff_tool_call(worker)]]),
    )
    config = RunConfig(
        sandbox=SandboxRunConfig(
            client=client, snapshot=LocalSnapshot(base_path=tmp_path, id="save")
        ),
        tracing_disabled=True,
    )
    archive = tmp_path / "save.tar"
    if not shared:
        with pytest.raises(UserError, match="same snapshot"):
            await Runner.run(router, "go", run_config=config)
        assert not archive.exists()
        return

    pause = await Runner.run(router, "go", run_config=config)
    with tarfile.open(archive) as saved:
        assert {"marker-1", "marker-2"} <= {Path(name).name for name in saved.getnames()}
    state = await RunState.from_string(router, pause.to_state().to_string())
    state.approve(state.get_interruptions()[0])
    # Only the worker resumes, but the idle router still refers to the shared archive.
    result = await Runner.run(router, state, run_config=config)
    assert result.final_output == "done"
    with tarfile.open(archive) as saved:
        assert {"marker-1", "marker-2", "marker-3"} <= {
            Path(name).name for name in saved.getnames()
        }


@pytest.mark.asyncio
async def test_handoff_shares_one_caller_owned_snapshot(tmp_path: Path) -> None:
    client = UnixLocalSandboxClient(inherit_host_environment=False)
    snapshot = LocalSnapshotSpec(base_path=tmp_path).build("project")
    session = await client.create(snapshot=snapshot)
    try:
        async with session:
            worker = SandboxAgent(name="worker", model=ScriptedModel([[assistant_message("done")]]))
            router = SandboxAgent(
                name="router",
                handoffs=[worker],
                model=ScriptedModel([[get_handoff_tool_call(worker)]]),
            )
            config = RunConfig(sandbox=SandboxRunConfig(session=session), tracing_disabled=True)
            assert (await Runner.run(router, "go", run_config=config)).final_output == "done"
            assert await session.running()
            assert not (tmp_path / "project.tar").exists()
        assert (tmp_path / "project.tar").is_file()
    finally:
        await client.delete(session)


@pytest.mark.asyncio
async def test_cancelled_reader_preserves_snapshot_for_next_run() -> None:
    uploading = asyncio.Event()
    release = asyncio.Event()
    workspaces: list[Path] = []
    restored: list[bytes] = []

    # Keep real UnixLocal archive creation and restoration, blocking only the upload.
    class Store(_FakeRemoteSnapshotClient):
        async def upload(self, snapshot_id: str, data: io.IOBase) -> None:
            uploading.set()
            await release.wait()
            await super().upload(snapshot_id, data)

    def use_workspace(event: SandboxSessionEvent, session: BaseSandboxSession) -> None:
        if event.op == "start" and event.phase == "finish":
            root = Path(session.state.manifest.root)
            workspaces.append(root)
            report = root / "report.txt"
            if len(workspaces) == 1:
                report.write_bytes(b"nine rows")
            else:
                restored.append(report.read_bytes())

    store = Store()
    client = UnixLocalSandboxClient(
        dependencies=Dependencies().bind_value("store", store),
        instrumentation=Instrumentation(sinks=[CallbackSink(use_workspace)]),
        inherit_host_environment=False,
    )
    config = RunConfig(
        sandbox=SandboxRunConfig(
            client=client, snapshot=RemoteSnapshot(id="chat", client_dependency_key="store")
        ),
        tracing_disabled=True,
    )
    model = ScriptedModel([[assistant_message("done")], [assistant_message("again")]])
    agent = SandboxAgent(name="dev", model=model)
    result = Runner.run_streamed(agent, "write", run_config=config)

    async def consume() -> None:
        async for _ in result.stream_events():
            pass

    reader = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(uploading.wait(), timeout=5)
        reader.cancel()
        # Let cancellation reach the run wrapper before allowing the upload to finish.
        assert result.run_loop_task is not None
        await asyncio.wait_for(asyncio.wait((result.run_loop_task,)), timeout=5)
        assert workspaces[0].exists()
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(reader, return_exceptions=True), timeout=5)

    assert reader.cancelled()
    assert not workspaces[0].exists()
    assert len(store.uploads) == 1
    await Runner.run(agent, "read", run_config=config)
    assert store.downloads == ["chat"]
    assert restored == [b"nine rows"]


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True], ids=["run", "run_streamed"])
async def test_failed_snapshot_resume_preserves_files_for_retry(streamed: bool) -> None:
    # Use real UnixLocal archives and inject only a transient storage failure.
    class Store(_FakeRemoteSnapshotClient):
        async def download(self, snapshot_id: str) -> io.IOBase:
            if not self.downloads:
                self.downloads.append(snapshot_id)
                raise ConnectionError("Download unavailable")
            return await super().download(snapshot_id)

    store = Store()
    client = UnixLocalSandboxClient(
        dependencies=Dependencies().bind_value("store", store), inherit_host_environment=False
    )
    session = await client.create(snapshot=RemoteSnapshotSpec(client_dependency_key="store"))
    root = Path(session.state.manifest.root)
    try:
        async with session:
            (root / "report.txt").write_bytes(b"work")
        saved = client.serialize_session_state(session.state)
    finally:
        await client.delete(session)
    assert not root.exists()
    assert len(store.uploads) == 1

    agent = SandboxAgent(name="dev", model=ScriptedModel([[assistant_message("done")]]))
    config = RunConfig(
        sandbox=SandboxRunConfig(
            client=client, session_state=client.deserialize_session_state(saved)
        ),
        tracing_disabled=True,
    )
    with pytest.raises(SnapshotRestoreError):
        if streamed:
            result = Runner.run_streamed(agent, "resume", run_config=config)
            async for _ in result.stream_events():
                pass
        else:
            await Runner.run(agent, "resume", run_config=config)

    assert not root.exists()
    assert len(store.uploads) == 1
    retry = await client.resume(client.deserialize_session_state(saved))
    try:
        async with retry:
            assert (root / "report.txt").read_bytes() == b"work"
    finally:
        await client.delete(retry)
    assert len(store.uploads) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("nested", [False, True], ids=["separate", "nested"])
async def test_snapshot_restores_current_ephemeral_directory_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, nested: bool
) -> None:
    # Keep real UnixLocal writes and archives without launching a nested sandbox for chmod.
    monkeypatch.setattr(BaseEntry, "_apply_metadata", AsyncMock())

    def manifest(content: bytes) -> Manifest:
        scratch = Dir(ephemeral=True)
        entries: dict[str | Path, BaseEntry] = {
            "scratch": scratch,
            "scratch-old/note.txt": File(content=b"original"),
            "removed.txt": File(content=b"remove"),
        }
        if nested:
            scratch.children["input.txt"] = File(content=content)
        else:
            entries["scratch/input.txt"] = File(content=content)
        return Manifest(entries=entries)

    client = UnixLocalSandboxClient(inherit_host_environment=False)
    spec = LocalSnapshotSpec(base_path=tmp_path)
    first = await client.create(manifest=manifest(b"old"), snapshot=spec)
    try:
        async with first:
            saved_id = first.state.snapshot.id
            root = Path(first.state.manifest.root)
            assert (root / "scratch/input.txt").read_bytes() == b"old"
            (root / "scratch-old/note.txt").write_bytes(b"edited")
            (root / "removed.txt").unlink()
    finally:
        await client.delete(first)

    with tarfile.open(tmp_path / f"{saved_id}.tar") as archive:
        assert not any(Path(name).is_relative_to("scratch") for name in archive.getnames())

    second = await client.create(manifest=manifest(b"current"), snapshot=spec.build(saved_id))
    try:
        async with second:
            root = Path(second.state.manifest.root)
            assert (root / "scratch/input.txt").read_bytes() == b"current"
            assert (root / "scratch-old/note.txt").read_bytes() == b"edited"
            assert not (root / "removed.txt").exists()
    finally:
        await client.delete(second)


@pytest.mark.asyncio
async def test_failed_start_event_preserves_seed_snapshot(tmp_path: Path) -> None:
    def fail_start(event: SandboxSessionEvent, _session: BaseSandboxSession) -> None:
        if event.op == "start" and event.phase == "start":
            raise ValueError("Start sink failed")

    snapshot = LocalSnapshot(id="seed", base_path=tmp_path)
    client = UnixLocalSandboxClient(inherit_host_environment=False)
    seed = await client.create(snapshot=snapshot)
    try:
        async with seed:
            (Path(seed.state.manifest.root) / "report.txt").write_bytes(b"work")
    finally:
        await client.delete(seed)
    archive = tmp_path / "seed.tar"
    original = archive.read_bytes()

    instrumented = UnixLocalSandboxClient(
        instrumentation=Instrumentation(sinks=[CallbackSink(fail_start, on_error="raise")]),
        inherit_host_environment=False,
    )
    agent = SandboxAgent(name="dev", model=ScriptedModel([[assistant_message("done")]]))
    config = RunConfig(
        sandbox=SandboxRunConfig(client=instrumented, snapshot=snapshot), tracing_disabled=True
    )
    with pytest.raises(RuntimeError, match="sandbox event sink failed"):
        await Runner.run(agent, "resume", run_config=config)
    assert archive.read_bytes() == original
    retry = await client.create(snapshot=snapshot)
    try:
        async with retry:
            assert (Path(retry.state.manifest.root) / "report.txt").read_bytes() == b"work"
    finally:
        await client.delete(retry)


@pytest.mark.asyncio
async def test_failed_restore_on_preserved_workspace_can_retry_same_session(tmp_path: Path) -> None:
    # Interrupt hydration after the previous workspace has already been cleared.
    class Session(_ResumeTrackingSession):
        async def hydrate_workspace(self, data: io.IOBase) -> None:
            if self.clear_calls == 1:
                raise asyncio.CancelledError
            await super().hydrate_workspace(data)

    store = _FakeRemoteSnapshotClient()
    await store.upload("saved", io.BytesIO(b"last good workspace"))
    session = Session(
        snapshot=RemoteSnapshot(id="saved", client_dependency_key="store"),
        workspace_root=tmp_path,
    )
    session.set_dependencies(Dependencies().bind_value("store", store))
    with pytest.raises(asyncio.CancelledError):
        await session.start()
    await session.stop()
    assert store.uploads == [("saved", b"last good workspace")]

    await session.start()
    assert session.hydrate_payloads == [b"last good workspace"]
    await session.stop()
    assert store.uploads[-1] == ("saved", b"persisted-workspace")


@pytest.mark.asyncio
async def test_preserved_workspace_still_saves_after_ephemeral_setup_fails(tmp_path: Path) -> None:
    # Fail after reuse has been selected, without touching the durable workspace.
    class Session(_ResumeTrackingSession):
        async def _reapply_ephemeral_manifest_on_resume(self) -> None:
            raise RuntimeError("Ephemeral setup failed")

    store = _FakeRemoteSnapshotClient()
    session = Session(
        snapshot=RemoteSnapshot(id="saved", client_dependency_key="store"),
        workspace_root=tmp_path,
    )
    session.set_dependencies(Dependencies().bind_value("store", store))
    with pytest.raises(RuntimeError, match="Ephemeral setup failed"):
        await session.start()
    await session.aclose()
    assert store.uploads == [("saved", b"persisted-workspace")]


@pytest.mark.asyncio
async def test_remote_snapshot_persist_restore_and_restorable_use_injected_dependency() -> None:
    client = _FakeRemoteSnapshotClient()
    dependencies = Dependencies().bind_value("tests.remote_snapshot_client", client)
    snapshot = RemoteSnapshot(id="snap-123", client_dependency_key="tests.remote_snapshot_client")

    assert await snapshot.restorable(dependencies=dependencies) is False

    await snapshot.persist(io.BytesIO(b"workspace-tar"), dependencies=dependencies)

    assert client.uploads == [("snap-123", b"workspace-tar")]
    assert await snapshot.restorable(dependencies=dependencies) is True
    assert client.exists_calls == ["snap-123", "snap-123"]

    restored = await snapshot.restore(dependencies=dependencies)

    assert client.downloads == ["snap-123"]
    assert restored.read() == b"workspace-tar"


def test_remote_snapshot_spec_builds_remote_snapshot() -> None:
    snapshot = resolve_snapshot(
        RemoteSnapshotSpec(client_dependency_key="tests.remote_snapshot_client"),
        "snap-123",
    )

    assert isinstance(snapshot, RemoteSnapshot)
    assert snapshot.id == "snap-123"
    assert snapshot.client_dependency_key == "tests.remote_snapshot_client"


def test_remote_snapshot_serializes_through_session_state_without_dependencies() -> None:
    state = TestSessionState(
        manifest=Manifest(root="/workspace"),
        snapshot=RemoteSnapshot(
            id="snap-123", client_dependency_key="tests.remote_snapshot_client"
        ),
    )

    payload = state.model_dump(mode="json")

    assert payload["snapshot"] == {
        "type": "remote",
        "id": "snap-123",
        "client_dependency_key": "tests.remote_snapshot_client",
    }

    restored = SandboxSessionState.model_validate(payload)

    assert isinstance(restored.snapshot, RemoteSnapshot)
    assert restored.snapshot.id == "snap-123"
    assert restored.snapshot.client_dependency_key == "tests.remote_snapshot_client"
    assert not hasattr(restored.snapshot, "persisted")


@pytest.mark.asyncio
async def test_remote_snapshot_without_exists_requires_check_method() -> None:
    client = _UploadDownloadOnlyRemoteSnapshotClient()
    dependencies = Dependencies().bind_value("tests.remote_snapshot_client", client)
    snapshot = RemoteSnapshot(id="snap-123", client_dependency_key="tests.remote_snapshot_client")
    expected_error = "Remote snapshot client must implement `exists(snapshot_id, ...)`"

    with pytest.raises(TypeError) as exc_info:
        await snapshot.restorable(dependencies=dependencies)

    assert str(exc_info.value) == expected_error

    await snapshot.persist(io.BytesIO(b"workspace-tar"), dependencies=dependencies)

    assert client.uploads == [("snap-123", b"workspace-tar")]

    with pytest.raises(TypeError) as exc_info:
        await snapshot.restorable(dependencies=dependencies)

    assert str(exc_info.value) == expected_error


@pytest.mark.asyncio
async def test_session_set_dependencies_passes_remote_snapshot_client() -> None:
    client = _FakeRemoteSnapshotClient()
    session = _PersistTrackingSession(
        RemoteSnapshot(id="snap-123", client_dependency_key="tests.remote_snapshot_client"),
    )

    session.set_dependencies(Dependencies().bind_value("tests.remote_snapshot_client", client))

    await session.stop()

    assert client.uploads == [("snap-123", b"tracked")]


@pytest.mark.asyncio
async def test_sandbox_session_set_dependencies_delegates_to_inner_session() -> None:
    client = _FakeRemoteSnapshotClient()
    inner = _PersistTrackingSession(
        RemoteSnapshot(id="snap-123", client_dependency_key="tests.remote_snapshot_client"),
    )
    session = SandboxSession(inner)

    session.set_dependencies(Dependencies().bind_value("tests.remote_snapshot_client", client))

    await session.stop()

    assert client.uploads == [("snap-123", b"tracked")]


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", [False, True])
@pytest.mark.parametrize("retry", [None, "run", "stream"])
async def test_failed_fresh_edit_preserves_seed(
    tmp_path: Path, remote: bool, retry: str | None
) -> None:
    from agents.exceptions import ModelTimeoutError

    roots: list[Path] = []

    def started(event: SandboxSessionEvent, session: BaseSandboxSession) -> None:
        if event.op == "start" and event.phase == "finish":
            roots.append(Path(session.state.manifest.root))
            if len(roots) == 1:
                (roots[-1] / "note").write_bytes(b"original")
            restored.append((roots[-1] / "note").read_bytes())

    restored: list[bytes] = []

    @tool
    def edit() -> str:
        with (roots[-1] / "note").open("ab") as note:
            note.write(b"edited")
        return "edited"

    store = _FakeRemoteSnapshotClient()
    client = UnixLocalSandboxClient(
        dependencies=Dependencies().bind_value("store", store),
        instrumentation=Instrumentation(sinks=[CallbackSink(started)]),
        inherit_host_environment=False,
    )
    snapshot = (
        RemoteSnapshot(id="project", client_dependency_key="store")
        if remote
        else LocalSnapshot(id="project", base_path=tmp_path)
    )
    config = RunConfig(
        sandbox=SandboxRunConfig(client=client, snapshot=snapshot), tracing_disabled=True
    )
    call = get_function_tool_call("edit", "{}", call_id="edit")
    model = ScriptedModel(
        [[assistant_message("seed")], [call], ModelStep.raise_error(ModelTimeoutError(1))]
    )
    agent = SandboxAgent(name="worker", model=model, tools=[edit])
    await Runner.run(agent, "seed", run_config=config)

    def archive(key: str = "project") -> bytes:
        return store._stored[key] if remote else (tmp_path / f"{key}.tar").read_bytes()

    def snapshot_id(saved: str) -> str:
        return str(json.loads(saved)["sandbox"]["session_state"]["snapshot"]["id"])

    streamed = retry is not None
    original = archive()
    with pytest.raises(ModelTimeoutError):
        if streamed:
            failed = Runner.run_streamed(agent, "edit", run_config=config)
            async for _ in failed.stream_events():
                pass
        else:
            await Runner.run(agent, "edit", run_config=config)
    assert archive() == original
    assert not roots[-1].exists()
    if streamed:
        incoming = failed.to_state().to_string()
        checkpoint = snapshot_id(incoming)
        previous = archive(checkpoint)
        state = await RunState.from_string(agent, incoming)
        resume_config = RunConfig(sandbox=SandboxRunConfig(client=client), tracing_disabled=True)
        model.extend(
            [
                [get_function_tool_call("edit", "{}", call_id="retry")],
                ModelStep.raise_error(ModelTimeoutError(1)),
            ]
        )
        with pytest.raises(ModelTimeoutError):
            if retry == "stream":
                failed = Runner.run_streamed(agent, state, run_config=resume_config)
                async for _ in failed.stream_events():
                    pass
            else:
                await Runner.run(agent, state, run_config=resume_config)
        assert archive() == original
        assert archive(checkpoint) == previous
        recovery = (failed.to_state() if retry == "stream" else state).to_string()
        assert snapshot_id(recovery) not in ("project", checkpoint)
        for saved, expected in [(recovery, b"originaleditededited"), (incoming, b"originaledited")]:
            state = await RunState.from_string(agent, saved)
            model.enqueue([assistant_message("recovered")])
            recovered = await Runner.run(agent, state, run_config=config)
            assert recovered.final_output == "recovered"
            assert restored[-1] == expected
            assert snapshot_id(recovered.to_state().to_string()) == snapshot_id(saved)
            assert archive(snapshot_id(saved))
            assert archive() == original
    else:
        assert len(store.uploads if remote else list(tmp_path.glob("*.tar"))) == 1

    model.extend([[call], [assistant_message("done")]])
    if streamed:
        async for _ in Runner.run_streamed(agent, "edit", run_config=config).stream_events():
            pass
    else:
        await Runner.run(agent, "edit", run_config=config)
    with tarfile.open(fileobj=io.BytesIO(archive())) as saved:
        member = next(name for name in saved.getnames() if Path(name).name == "note")
        contents = saved.extractfile(member)
        assert contents is not None and contents.read() == b"originaledited"


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["automatic-id", "session-state", "reconnected"])
async def test_failed_resume_snapshot_destination(
    tmp_path: Path, source: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agents.exceptions import ModelTimeoutError

    root = tmp_path / "workspace"
    root.mkdir()
    note = root / "note"
    note.write_bytes(b"original")

    @tool(needs_approval=True)
    def approve() -> str:
        return "approved"

    @tool
    def edit() -> str:
        note.write_bytes(b"edited")
        return "edited"

    model = ScriptedModel(
        [
            [get_function_tool_call("approve", "{}", call_id="approval")],
            [get_function_tool_call("edit", "{}", call_id="edit")],
            ModelStep.raise_error(ModelTimeoutError(1)),
        ]
    )
    agent = SandboxAgent(
        name="worker", model=model, tools=[approve, edit], default_manifest=Manifest(root=str(root))
    )
    client = UnixLocalSandboxClient(inherit_host_environment=False)
    snapshot = (
        LocalSnapshot(id="project", base_path=tmp_path)
        if source != "automatic-id"
        else LocalSnapshotSpec(base_path=tmp_path)
    )
    config = RunConfig(
        sandbox=SandboxRunConfig(client=client, snapshot=snapshot), tracing_disabled=True
    )
    paused = await Runner.run(agent, "go", run_config=config)
    state = await RunState.from_string(agent, paused.to_state().to_string())
    state.approve(state.get_interruptions()[0])
    (archive,) = tmp_path.glob("*.tar")
    previous = archive.read_bytes()
    explicit = source == "session-state"
    if explicit:
        payload = json.loads(state.to_string())["sandbox"]["session_state"]
        config = RunConfig(
            sandbox=SandboxRunConfig(
                client=client, session_state=client.deserialize_session_state(payload)
            ),
            tracing_disabled=True,
        )
    incoming = state.to_string()
    with monkeypatch.context() as patch:
        if source == "reconnected":
            # Blaxel skips workspace setup on reconnect. Keep real archive I/O and cold restore.
            patch.setattr(BaseSandboxSession, "_start_workspace", AsyncMock())
        with pytest.raises(ModelTimeoutError):
            await Runner.run(agent, "edit" if explicit else state, run_config=config)
    if source == "reconnected":
        assert archive.read_bytes() == previous
        for saved_state, expected in [(state.to_string(), b"edited"), (incoming, b"original")]:
            note.unlink()
            model.enqueue([assistant_message("done")])
            await Runner.run(
                agent, await RunState.from_string(agent, saved_state), run_config=config
            )
            assert note.read_bytes() == expected
        return
    assert list(tmp_path.glob("*.tar")) == [archive]
    with tarfile.open(archive) as saved:
        contents = saved.extractfile(next(n for n in saved.getnames() if Path(n).name == "note"))
        assert contents is not None and contents.read() == b"edited"


@pytest.mark.asyncio
@pytest.mark.parametrize("join", ["matching", "different", "trailing_slash", "symlink"])
async def test_shared_recovery_keeps_live_edits_when_a_participant_joins(
    tmp_path: Path, join: str
) -> None:
    from agents.items import TResponseInputItem
    from tests.utils.simple_session import SimpleListSession

    root = tmp_path / "workspace"
    root.mkdir()
    note = root / "note"
    note.write_bytes(b"original")
    manifest = Manifest(root=str(root))
    snapshot = LocalSnapshot(base_path=tmp_path, id="project")
    client = UnixLocalSandboxClient(inherit_host_environment=False)
    config = RunConfig(
        sandbox=SandboxRunConfig(client=client, snapshot=snapshot), tracing_disabled=True
    )
    effects: list[bytes] = []

    @tool
    def edit() -> str:
        effects.append(note.read_bytes())
        note.write_bytes(b"edited")
        return "edited"

    @tool(needs_approval=True)
    def publish() -> str:
        effects.append(note.read_bytes())
        note.write_bytes(b"published-edit")
        return "published"

    # Lose the acknowledgement after committing the approval and its sibling's edit.
    class History(SimpleListSession):
        async def add_items(self, items: list[TResponseInputItem]) -> None:
            await super().add_items(items)
            if any(
                item.get("call_id") == "approval" and item.get("type") == "function_call"
                for item in items
            ):
                raise ValueError("lost acknowledgement")

    history = History()
    join_root = str(root)
    if join == "trailing_slash":
        join_root += "/"
    elif join == "symlink":
        alias = tmp_path / "alias"
        alias.symlink_to(root, target_is_directory=True)
        join_root = str(alias)
    newcomer = SandboxAgent(
        name="new",
        default_manifest=Manifest(root=join_root),
        model=ScriptedModel([[assistant_message("done")]]),
    )
    worker = SandboxAgent(
        name="worker",
        default_manifest=manifest,
        tools=[edit, publish],
        handoffs=[newcomer],
        model=ScriptedModel(
            [
                [
                    get_function_tool_call("edit", "{}", call_id="edit"),
                    get_function_tool_call("publish", "{}", call_id="approval"),
                ],
                [get_handoff_tool_call(newcomer)],
            ]
        ),
    )
    router = SandboxAgent(
        name="router",
        default_manifest=manifest,
        handoffs=[worker],
        model=ScriptedModel(
            [
                [assistant_message("seed")],
                [get_handoff_tool_call(worker)],
            ]
        ),
    )
    await Runner.run(router, "seed", run_config=config)
    original = (tmp_path / "project.tar").read_bytes()
    failed = Runner.run_streamed(router, "go", session=history, run_config=config)
    with pytest.raises(ValueError, match="lost acknowledgement"):
        async for _ in failed.stream_events():
            pass
    assert (tmp_path / "project.tar").read_bytes() == original
    (fork,) = [p for p in tmp_path.glob("*.tar") if p.stem != "project"]
    state = await RunState.from_string(router, failed.to_state().to_string())
    note.unlink()
    pause = await Runner.run(router, state, session=history, run_config=config)
    state = await RunState.from_string(router, pause.to_state().to_string())
    state.approve(state.get_interruptions()[0])
    if join == "matching":
        config = RunConfig(
            sandbox=SandboxRunConfig(
                client=client, snapshot=LocalSnapshot(base_path=tmp_path, id=fork.stem)
            ),
            tracing_disabled=True,
        )
        assert (
            await Runner.run(router, state, session=history, run_config=config)
        ).final_output == "done"
    else:
        previous = fork.read_bytes()
        with pytest.raises(UserError, match="shared UnixLocal workspace"):
            if join == "different":
                # Scoped runs hide the previous session during handoff preparation.
                from agents.run_internal.run_cancellation import _run_with_cancellation

                await _run_with_cancellation(
                    lambda: Runner.run(router, state, session=history, run_config=config)
                )
            else:
                await Runner.run(router, state, session=history, run_config=config)
        assert fork.read_bytes() == previous
        sandbox = json.loads(state.to_string())["sandbox"]
        recovery = sandbox["session_state"]["snapshot"]["id"]
        assert recovery not in ("project", fork.stem)
        entries = sandbox["sessions_by_agent"].values()
        assert len(entries) == 2
        assert {entry["session_state"]["snapshot"]["id"] for entry in entries} == {recovery}
        fork = tmp_path / f"{recovery}.tar"
    assert effects == [b"original", b"edited"]
    assert note.read_bytes() == b"published-edit"
    with tarfile.open(fork) as saved:
        contents = saved.extractfile(next(n for n in saved.getnames() if Path(n).name == "note"))
        assert contents is not None and contents.read() == b"published-edit"
    assert (tmp_path / "project.tar").read_bytes() == original


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome", ["cancel_run", "cancel_stream", "failed_recovery", "retry_quota"]
)
async def test_interrupted_fresh_workspace_keeps_existing_archive(
    tmp_path: Path, outcome: str
) -> None:
    entered = asyncio.Event()
    root = tmp_path / "workspace"
    root.mkdir()
    note = root / "note"
    note.write_bytes(b"original")

    @tool
    def edit() -> str:
        note.write_bytes(b"edited")
        return "edited"

    async def wait_for_cancel(_: object) -> ModelStep:
        entered.set()
        await asyncio.Future()
        raise AssertionError("Expected cancellation")

    # Reject only the recovery upload, leaving real archive capture and restoration intact.
    class Store(_FakeRemoteSnapshotClient):
        async def upload(self, snapshot_id: str, data: io.IOBase) -> None:
            if outcome == "failed_recovery" and snapshot_id != "project":
                raise OSError("upload failed")
            if (
                outcome == "retry_quota"
                and snapshot_id not in self._stored
                and len(self._stored) >= 2
            ):
                raise OSError("snapshot quota exceeded")
            await super().upload(snapshot_id, data)

    store = Store()
    client = UnixLocalSandboxClient(
        dependencies=Dependencies().bind_value("store", store), inherit_host_environment=False
    )
    config = RunConfig(
        sandbox=SandboxRunConfig(
            client=client, snapshot=RemoteSnapshot(id="project", client_dependency_key="store")
        ),
        tracing_disabled=True,
    )
    model = ScriptedModel(
        [
            [assistant_message("seed")],
            [get_function_tool_call("edit", "{}", call_id="edit")],
            ModelStep.raise_error(ValueError("model failed"))
            if outcome in ("failed_recovery", "retry_quota")
            else ModelStep.respond(wait_for_cancel),
        ]
    )
    agent = SandboxAgent(
        name="worker", default_manifest=Manifest(root=str(root)), tools=[edit], model=model
    )
    await Runner.run(agent, "seed", run_config=config)
    original = store._stored["project"]
    if outcome == "cancel_run":
        task = asyncio.create_task(Runner.run(agent, "edit", run_config=config))
        try:
            await asyncio.wait_for(entered.wait(), 5)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    else:
        stream = Runner.run_streamed(agent, "edit", run_config=config)
        if outcome == "cancel_stream":
            try:
                await asyncio.wait_for(entered.wait(), 5)
            finally:
                stream.cancel()
                async for _ in stream.stream_events():
                    pass
        else:
            with pytest.raises(ValueError, match="model failed"):
                async for _ in stream.stream_events():
                    pass
            state = await RunState.from_string(agent, stream.to_state().to_string())
            if outcome == "retry_quota":
                previous = dict(store._stored)
                assert len(previous) == 2
                model.enqueue(ModelStep.raise_error(ValueError("retry failed")))
                with pytest.raises(ValueError, match="retry failed"):
                    await Runner.run(agent, state, run_config=config)
                assert store._stored == previous
                state = await RunState.from_string(agent, state.to_string())
            with pytest.raises(UserError, match="unrecoverable"):
                await Runner.run(agent, state, run_config=config)
    assert store._stored["project"] == original
    assert note.read_bytes() == b"edited"


@pytest.mark.asyncio
@pytest.mark.parametrize("handled", [False, True])
@pytest.mark.parametrize("boundary", ["limit", "verdict", "cancel_after_verdict"])
async def test_delayed_reader_sees_settled_snapshot_outcome(
    tmp_path: Path, handled: bool, boundary: str
) -> None:
    from agents import GuardrailFunctionOutput, InputGuardrail
    from agents.exceptions import InputGuardrailTripwireTriggered, MaxTurnsExceeded

    root = tmp_path / "workspace"
    root.mkdir()
    note = root / "note"
    note.write_bytes(b"original")

    @tool
    def edit() -> str:
        note.write_bytes(b"edited")
        return "edited"

    config = RunConfig(
        sandbox=SandboxRunConfig(
            client=UnixLocalSandboxClient(inherit_host_environment=False),
            snapshot=LocalSnapshot(base_path=tmp_path, id="project"),
        ),
        tracing_disabled=True,
    )
    model = ScriptedModel([[assistant_message("seed")], [get_function_tool_call("edit", "{}")]])
    agent = SandboxAgent(
        name="worker", model=model, tools=[edit], default_manifest=Manifest(root=str(root))
    )
    await Runner.run(agent, "seed", run_config=config)
    archive = tmp_path / "project.tar"
    original = archive.read_bytes()

    async def check_input(ctx: object, agent: object, value: object) -> GuardrailFunctionOutput:
        # Publish the verdict after the worker accepts the terminal tool output.
        while not stream.is_complete:
            await asyncio.sleep(0)
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=not handled)

    guarded = boundary != "limit"
    if guarded:
        agent.input_guardrails = [InputGuardrail(guardrail_function=check_input)]
        agent.tool_use_behavior = "stop_on_first_tool"
    stream = Runner.run_streamed(
        agent,
        "edit",
        run_config=config,
        max_turns=1,
        error_handlers={"max_turns": lambda _: "done"} if handled else None,
    )
    assert stream.run_loop_task is not None
    cancelled = boundary == "cancel_after_verdict"
    if cancelled:
        # Cancel between worker settlement and cleanup, when notifications can be discarded.
        worker = stream._sandbox_wrapped_run_loop_task
        assert worker is not None
        worker.add_done_callback(lambda _: stream.cancel())
        await asyncio.wait_for(asyncio.wait((stream.run_loop_task,)), 5)
    else:
        await asyncio.wait_for(stream.run_loop_task, 5)
    expected = InputGuardrailTripwireTriggered if guarded else MaxTurnsExceeded
    with nullcontext() if handled or cancelled else pytest.raises(expected):
        async for _ in stream.stream_events():
            pass
    assert note.read_bytes() == b"edited"
    if guarded:
        assert list(tmp_path.glob("*.tar")) == [archive]
    if handled:
        assert stream.final_output == ("edited" if guarded else "done")
        with tarfile.open(archive) as saved:
            contents = saved.extractfile(
                next(n for n in saved.getnames() if Path(n).name == "note")
            )
            assert contents is not None and contents.read() == b"edited"
    else:
        assert archive.read_bytes() == original


@pytest.mark.asyncio
@pytest.mark.parametrize("pause_again", [False, True])
async def test_sibling_snapshot_retry_after_approval(pause_again: bool) -> None:
    first, second = _FakeRemoteSnapshotClient(), _FakeRemoteSnapshotClient()
    waiting = asyncio.Event()
    calls: list[str] = []

    def config(store: _FakeRemoteSnapshotClient) -> RunConfig:
        return RunConfig(
            tracing_disabled=True,
            tool_execution=ToolExecutionConfig(max_function_tool_concurrency=1),
            sandbox=SandboxRunConfig(
                client=UnixLocalSandboxClient(
                    dependencies=Dependencies.with_values({"store": store}),
                    inherit_host_environment=False,
                ),
                snapshot=RemoteSnapshotSpec(client_dependency_key="store").build("project"),
            ),
        )

    @tool(needs_approval=True)
    def approve_work(name: str) -> str:
        calls.append(name)
        return name

    async def wait_for_cancellation(_: object) -> ModelStep:
        waiting.set()
        await asyncio.Event().wait()
        return ModelStep()

    # After handoff the pending run retains its sandbox without reopening it on approval.
    reviewer = Agent(
        name="reviewer",
        tools=[approve_work],
        model=ScriptedModel(
            [
                [get_function_tool_call("approve_work", '{"name":"alpha"}', call_id="first")],
                [get_function_tool_call("approve_work", '{"name":"later"}', call_id="later")]
                if pause_again
                else ModelStep.respond(wait_for_cancellation),
                [assistant_message("done")],
            ]
        ),
    )
    alpha = SandboxAgent(
        name="alpha",
        handoffs=[reviewer],
        model=ScriptedModel([[get_handoff_tool_call(reviewer)]]),
    )
    beta = SandboxAgent(
        name="beta",
        tools=[approve_work],
        tool_use_behavior="stop_on_first_tool",
        model=ScriptedModel(
            [[get_function_tool_call("approve_work", '{"name":"beta"}', call_id="second")]]
        ),
    )
    fail_next_input = False

    def beta_input(_: object) -> str:
        nonlocal fail_next_input
        if fail_next_input:
            fail_next_input = False
            raise UserError("beta input unavailable")
        return "go"

    parent = Agent(
        name="parent",
        tools=[
            alpha.as_tool("alpha", "Alpha", run_config=config(first)),
            beta.as_tool("beta", "Beta", input_builder=beta_input, failure_error_function=None),
        ],
        tool_use_behavior="stop_on_first_tool",
        model=ScriptedModel(
            [
                [
                    get_function_tool_call(name, '{"input":"go"}', call_id=name)
                    for name in ("alpha", "beta")
                ]
            ]
        ),
    )
    pause = await Runner.run(parent, "go", run_config=config(second))
    state = pause.to_state()
    questions = {item.agent.name: item for item in state.get_interruptions()}
    state.approve(questions["reviewer"])
    if pause_again:
        # Alpha publishes another interruption before beta fails the same batch.
        state.approve(questions["beta"])
        fail_next_input = True
        with pytest.raises(UserError, match="beta input unavailable"):
            await Runner.run(parent, state, run_config=config(second))
    else:
        task = asyncio.create_task(Runner.run(parent, state, run_config=config(second)))
        try:
            await asyncio.wait_for(waiting.wait(), timeout=5)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        state.approve(questions["beta"])
    assert calls == ["alpha"]
    before = (first.downloads.copy(), first.uploads.copy())
    with pytest.raises(UserError, match="same remote snapshot"):
        await Runner.run(parent, state, run_config=config(first))
    assert (first.downloads, first.uploads) == before
    assert calls == ["alpha"]
    downloads = len(second.downloads)
    await Runner.run(parent, state, run_config=config(second))
    assert calls == ["alpha", "beta"]
    assert second.downloads[downloads:] == ["project"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "partial",
        "streamed",
        "separate",
        "shared",
        "distinct_ids",
        "aliases",
        "malformed",
        "committed",
        "sandbox_parent",
    ],
)
async def test_sibling_remote_snapshot_resume(
    tmp_path: Path, case: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    stores = [_FakeRemoteSnapshotClient(), _FakeRemoteSnapshotClient()]
    roots: dict[str, Path] = {}
    reads: dict[str, str] = {}
    resumed: list[str] = []
    streamed = case == "streamed"
    parent_store = _FakeRemoteSnapshotClient() if case == "sandbox_parent" else None

    def config(name: str, store: _FakeRemoteSnapshotClient, *, fresh: bool) -> RunConfig:
        # Observe real session restoration and keep the storage boundary offline.
        class Client(UnixLocalSandboxClient):
            async def resume(self, state: SandboxSessionState) -> SandboxSession:
                resumed.append(name)
                return await super().resume(state)

        def observe(event: SandboxSessionEvent, session: BaseSandboxSession) -> None:
            if event.op == "start" and event.phase == "finish":
                root = Path(session.state.manifest.root)
                roots[name] = root
                if fresh:
                    (root / "note").write_text("common" if case == "shared" else name)

        key = name if streamed else "store"
        snapshot_id = name if case == "distinct_ids" else "project"
        client = Client(
            dependencies=Dependencies.with_values({key: store}),
            instrumentation=Instrumentation(sinks=[CallbackSink(observe)]),
            inherit_host_environment=False,
        )
        return RunConfig(
            tracing_disabled=True,
            tool_execution=ToolExecutionConfig(max_function_tool_concurrency=1)
            if case in ("partial", "shared")
            else None,
            sandbox=SandboxRunConfig(
                client=client,
                snapshot=RemoteSnapshotSpec(client_dependency_key=key).build(snapshot_id)
                if fresh
                else None,
            ),
        )

    def worker(name: str, override: RunConfig | None):
        @tool(needs_approval=True)
        def read() -> str:
            reads[name] = (roots[name] / "note").read_text()
            return reads[name]

        manifest = Manifest()
        if case in ("shared", "aliases"):
            manifest = Manifest(root=str(tmp_path / ("shared" if case == "shared" else name)))
        child = SandboxAgent(
            name=name,
            default_manifest=manifest,
            tools=[read],
            tool_use_behavior="stop_on_first_tool",
            model=ScriptedModel([[get_function_tool_call("read", "{}", call_id=f"read-{name}")]]),
        )
        return child.as_tool(
            name, name, run_config=override, on_stream=(lambda _: None) if streamed else None
        )

    def parent_config(*, fresh: bool) -> RunConfig:
        if parent_store is not None:
            return config("parent", parent_store, fresh=fresh)
        return config("alpha", stores[0], fresh=fresh)

    def parent(*, fresh: bool, separate: bool) -> Agent:
        other = stores[1] if separate else stores[0]
        alpha_config = config("alpha", stores[0], fresh=fresh) if parent_store is not None else None
        parent_type = SandboxAgent if parent_store is not None else Agent
        return parent_type(
            name="parent",
            tools=[
                worker("alpha", alpha_config),
                worker("beta", config("beta", other, fresh=fresh)),
            ],
            tool_use_behavior="stop_on_first_tool",
            model=ScriptedModel(
                [
                    [
                        get_function_tool_call(name, '{"input":"go"}', call_id=name)
                        for name in ("alpha", "beta")
                    ]
                ]
            ),
        )

    pause = await Runner.run(
        parent(fresh=True, separate=case not in ("shared", "distinct_ids")),
        "go",
        run_config=parent_config(fresh=True),
    )
    assert len(pause.interruptions) == 2
    agent = parent(fresh=False, separate=case in ("separate", "committed"))
    saved = pause.to_state().to_string()
    if case == "sandbox_parent":
        # The current entry is valid. A stale fallback must not derail parent recovery.
        checkpoint = json.loads(saved)
        fallback = checkpoint["last_processed_response"]["functions"][0]["agent_run_state"][
            "sandbox"
        ]["session_state"]
        fallback["snapshot"]["client_dependency_key"] = {"invalid": "synthetic-sentinel"}
        saved = json.dumps(checkpoint)
    if case in ("partial", "streamed"):
        # Exercise each saved session representation without its duplicate.
        checkpoint = json.loads(saved)
        for call in checkpoint["last_processed_response"]["functions"]:
            sandbox = call["agent_run_state"]["sandbox"]
            if case == "partial":
                # Legacy session-only checkpoints use the current agent name.
                sandbox.pop("sessions_by_agent")
                sandbox.pop("current_agent_key")
            else:
                sandbox.pop("session_state")
        saved = json.dumps(checkpoint)
    run_config = parent_config(fresh=False)
    if case == "malformed":
        # Leave invalid saved input to the session deserializer until a child is approved.
        def invalidate_snapshot(data: dict[str, Any]) -> dict[str, Any]:
            if data.get("type") == "remote":
                data["client_dependency_key"] = {"invalid": "synthetic-sentinel"}
            return data

        saved = json.dumps(json.loads(saved, object_hook=invalidate_snapshot))
        assert "synthetic-sentinel" in saved
        deferred = await RunState.from_string(agent, saved)
        result = await Runner.run(agent, deferred, run_config=run_config)
        assert len(result.interruptions) == 2
        assert not resumed and not reads
        return

    state = await RunState.from_string(agent, saved)
    for question in state.get_interruptions():
        if case not in ("partial", "aliases") or question.agent.name == "beta":
            state.approve(question)
    if case == "committed":
        # Stop after the missing-tool formatter commits, before any child starts.
        # A scripted model cannot suspend the parent at this dispatch boundary.
        from agents.run_internal.run_cancellation import _run_with_cancellation

        alpha = agent.tools.pop(0)
        run_config.tool_not_found_behavior = "return_error_to_model"
        run_config.tool_error_formatter = lambda _: "alpha unavailable"
        with monkeypatch.context() as patch:
            patch.setattr(
                "agents.run_internal.turn_resolution._execute_tool_plan",
                AsyncMock(side_effect=RuntimeError("dispatch interrupted")),
            )
            with pytest.raises(RuntimeError, match="dispatch interrupted"):
                await _run_with_cancellation(
                    lambda: Runner.run(agent, state, run_config=run_config)
                )
        assert not resumed and not reads

        # Alpha's retained cache no longer owns a restore, even if its wrapper returns.
        agent.tools.insert(0, alpha)
        result = await Runner.run(agent, state, run_config=config("alpha", stores[1], fresh=False))
        assert [getattr(item, "output", None) for item in result.new_items].count(
            "alpha unavailable"
        ) == 1
        assert resumed == ["beta"]
        assert reads == {"beta": "beta"}
        return

    async def finish() -> None:
        if streamed:
            result = Runner.run_streamed(agent, state, run_config=run_config)
            async for _ in result.stream_events():
                pass
        else:
            await Runner.run(agent, state, run_config=run_config)

    if case in ("separate", "shared", "distinct_ids"):
        await finish()
        assert reads == {name: "common" if case == "shared" else name for name in ("alpha", "beta")}
        return

    assert all(list(store._stored) == ["project"] for store in stores)
    before = [
        (store.uploads.copy(), store.downloads.copy(), store.exists_calls.copy())
        for store in stores
    ]
    for attempt in range(2):
        if case == "partial" and attempt == 1:
            # A missing tool still owns its pending workspace until its output commits.
            agent.tools = agent.tools[1:]
            run_config.tool_not_found_behavior = "return_error_to_model"
        with monkeypatch.context() as patch:
            if case == "aliases":
                # Simulate another worker only for the failed attempts. Recovery
                # uses the original worker's distinct roots and storage bindings.
                patch.setattr(
                    "agents.sandbox.runtime_session_manager._same_workspace", lambda *_: True
                )
            with pytest.raises(UserError, match="same remote snapshot"):
                await finish()
        assert "synthetic-sentinel" not in caplog.text
        assert resumed == (["parent"] * (attempt + 1) if parent_store is not None else [])
        assert not reads
        assert [(store.uploads, store.downloads, store.exists_calls) for store in stores] == before

    # Correcting the bindings must recover both original workspaces after repeated failures.
    corrected = parent(fresh=False, separate=True)
    restored = await RunState.from_string(corrected, state.to_string())
    for item in restored.get_interruptions():
        if case in ("partial", "aliases") and item.agent.name == "alpha":
            restored.approve(item)
    await Runner.run(corrected, restored, run_config=run_config)
    assert reads == {"alpha": "alpha", "beta": "beta"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "streamed"),
    [
        ("local", False),
        ("remote", False),
        ("local", True),
        ("remote", True),
        ("seed", False),
        ("auto", False),
        ("separate", False),
        ("factory", False),
        ("legacy_factory", False),
        ("legacy_local", False),
        ("legacy", False),
        ("legacy", True),
        ("provided", False),
        ("shared", False),
    ],
)
async def test_nested_approval_restores_independent_workspaces(
    tmp_path: Path, case: str, streamed: bool
) -> None:
    roots: dict[str, Path] = {}
    names: dict[str, str] = {}
    remote = case not in ("local", "legacy_local")
    seeds: list[str] = []

    def observe(event: SandboxSessionEvent, session: BaseSandboxSession) -> None:
        if event.phase == "finish":
            if event.op == "start":
                sid = str(session.state.session_id)
                root = Path(session.state.manifest.root)
                if sid not in names:
                    names[sid] = "child" if names else "parent"
                    if case == "seed":
                        seeds.append((root / "seed").read_text())
                    (root / "note").write_text(names[sid])
                roots[names[sid]] = root

    store = _FakeRemoteSnapshotClient()

    async def resolve_store(deps: Dependencies) -> object:
        return await deps.require("backend")

    def factory(backend: _FakeRemoteSnapshotClient) -> Dependencies:
        return Dependencies().bind_value("backend", backend).bind_factory("store", resolve_store)

    template = factory(store) if case == "separate" else Dependencies().bind_value("store", store)
    client = UnixLocalSandboxClient(
        dependencies=template,
        instrumentation=Instrumentation(sinks=[CallbackSink(observe)]),
        inherit_host_environment=False,
    )
    spec = (
        RemoteSnapshotSpec(client_dependency_key="store")
        if remote
        else LocalSnapshotSpec(base_path=tmp_path)
    )
    if case == "seed":
        data = io.BytesIO()
        with tarfile.open(fileobj=data, mode="w") as archive:
            entry = tarfile.TarInfo("seed")
            entry.size = 4
            archive.addfile(entry, io.BytesIO(b"seed"))
        store._stored["project"] = data.getvalue()
    config = RunConfig(
        sandbox=SandboxRunConfig(
            client=client, snapshot=spec if case == "auto" else spec.build("project")
        ),
        tracing_disabled=True,
    )
    child_config = None
    other = _FakeRemoteSnapshotClient()
    provided = None
    if case in ("separate", "factory", "legacy_factory"):
        child_client = UnixLocalSandboxClient(
            dependencies=template.clone().bind_value("backend", other, overwrite=True)
            if case == "separate"
            else factory(store),
            instrumentation=Instrumentation(sinks=[CallbackSink(observe)]),
            inherit_host_environment=False,
        )
        child_config = RunConfig(
            sandbox=SandboxRunConfig(client=child_client, snapshot=spec.build("project")),
            tracing_disabled=True,
        )
    if case in ("provided", "shared"):
        provided = await client.create(snapshot=spec.build("project"))
        if case == "provided":
            child_config = config
        config = RunConfig(sandbox=SandboxRunConfig(session=provided), tracing_disabled=True)
    reads: list[str] = []

    @tool(needs_approval=True)
    def read_child() -> str:
        reads.append((roots["parent" if case == "shared" else "child"] / "note").read_text())
        return reads[-1]

    @tool
    def read_parent() -> str:
        reads.append((roots["parent"] / "note").read_text())
        return reads[-1]

    child = SandboxAgent(
        name="child",
        default_manifest=Manifest(root=str(tmp_path / "workspace"))
        if case == "legacy_factory"
        else Manifest(),
        tools=[read_child],
        tool_use_behavior="stop_on_first_tool",
        model=ScriptedModel([[get_function_tool_call("read_child", "{}", call_id="read")]]),
    )
    parent = SandboxAgent(
        name="parent",
        tools=[
            child.as_tool(
                "ask",
                "Ask.",
                on_stream=(lambda _: None) if streamed else None,
                run_config=child_config,
            ),
            read_parent,
        ],
        model=ScriptedModel(
            [
                [get_function_tool_call("ask", '{"input":"go"}', call_id="ask")],
                [get_function_tool_call("read_parent", "{}", call_id="check")],
                [assistant_message("done")],
            ]
        ),
    )

    async def run(value: str | RunState) -> RunState:
        if streamed:
            result = Runner.run_streamed(parent, value, run_config=config)
            async for _ in result.stream_events():
                pass
            return result.to_state()
        return (await Runner.run(parent, value, run_config=config)).to_state()

    try:
        pause = await run("go")
        if provided is None and case != "legacy_factory":
            assert not any(root.exists() for root in roots.values())
        saved = pause.to_string()
        if case in ("legacy", "legacy_factory", "legacy_local"):
            # Older checkpoints recorded the parent's ID in both child session entries.
            child_id = (
                store.uploads[0][0]
                if remote
                else next(path.stem for path in tmp_path.glob("*.tar") if path.stem != "project")
            )
            saved = saved.replace(child_id, "project")
        state = await RunState.from_string(parent, saved)
        (question,) = state.get_interruptions()
        state.approve(question)
        if case in ("legacy", "legacy_factory", "legacy_local"):
            from agents.sandbox.capabilities.capability import Capability

            class Unavailable(Capability):
                def bind(self, session: BaseSandboxSession) -> None:
                    raise ValueError("binding failed")

            # Preparation can fail before the child has checked the incoming archive.
            approved = state.to_string()
            parent.capabilities.append(Unavailable(type="unavailable"))
            config = RunConfig(sandbox=SandboxRunConfig(client=client), tracing_disabled=True)
            with pytest.raises(ValueError, match="binding failed"):
                if streamed:
                    failed = Runner.run_streamed(parent, state, run_config=config)
                    async for _ in failed.stream_events():
                        pass
                else:
                    await run(state)
            parent.capabilities.pop()
            incoming = (failed.to_state() if streamed else state).to_string()
            assert json.loads(incoming)["sandbox"] == json.loads(saved)["sandbox"]
            with pytest.raises(UserError, match="unrecoverable"):
                await run(await RunState.from_string(parent, incoming))
            state = await RunState.from_string(parent, approved)
            with pytest.raises(UserError, match="independent nested workspaces"):
                await run(state)
            assert not reads
            with pytest.raises(UserError):
                await run(await RunState.from_string(parent, state.to_string()))
            assert not reads
            assert not store.uploads[2:]
            if not remote:
                assert len(list(tmp_path.glob("*.tar"))) == 2
            if case == "legacy_factory":
                assert (roots["child"] / "note").read_text() == "child"
            else:
                assert not any(root.exists() for root in roots.values())
            return
        await run(state)
        assert reads == ["parent" if case == "shared" else "child", "parent"]
        if case == "seed":
            assert seeds == ["seed", "seed"]
        if provided is not None:
            assert provided.state.snapshot.id == "project"
            assert await provided.running()
    finally:
        if provided is not None:
            await provided.aclose()
            await client.delete(provided)

    saves = [key for key, _ in store.uploads]
    if case == "local":
        assert (tmp_path / "project.tar").is_file()
        assert len(list(tmp_path.glob("*.tar"))) == 2
    elif case == "shared":
        assert saves == ["project"]
    elif case == "separate":
        assert saves == [key for key, _ in other.uploads] == ["project", "project"]
    elif case == "provided":
        assert saves[0] != "project"
        assert saves == [saves[0], saves[0], "project"]
    else:
        parent_id = saves[1] if case == "auto" else "project"
        assert saves[0] != parent_id
        assert saves == [saves[0], parent_id, saves[0], parent_id]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["failure", "shared", "unstarted"])
async def test_nested_fresh_edit_preserves_seed_or_joins_live_workspace(
    tmp_path: Path, case: str
) -> None:
    from agents.exceptions import ModelTimeoutError

    shared_root = case != "failure"
    store = _FakeRemoteSnapshotClient()
    roots: list[Path] = []

    def started(event: SandboxSessionEvent, session: BaseSandboxSession) -> None:
        if event.op == "start" and event.phase == "finish":
            roots.append(Path(session.state.manifest.root))
            if len(roots) == 1 or (len(roots) == 2 and case != "unstarted"):
                (roots[-1] / "note").write_text("seed" if len(roots) == 1 else "live")

    client = UnixLocalSandboxClient(
        dependencies=Dependencies().bind_value("store", store),
        instrumentation=Instrumentation(sinks=[CallbackSink(started)]),
        inherit_host_environment=False,
    )
    config = RunConfig(
        sandbox=SandboxRunConfig(
            client=client, snapshot=RemoteSnapshot(id="project", client_dependency_key="store")
        ),
        tracing_disabled=True,
    )
    manifest = Manifest(root=str(tmp_path / "workspace")) if shared_root else Manifest()
    parent_model = ScriptedModel(
        [
            [assistant_message("seed")],
            [get_function_tool_call("ask", '{"input":"go"}', call_id="ask")],
        ]
    )
    child = SandboxAgent(
        name="child",
        default_manifest=manifest,
        model=ScriptedModel(
            [[assistant_message("ok")]]
            if shared_root
            else [ModelStep.raise_error(ModelTimeoutError(1))]
        ),
    )
    parent = SandboxAgent(
        name="parent",
        default_manifest=manifest,
        model=parent_model,
        tools=[child.as_tool("ask", "Ask.", failure_error_function=None)],
        tool_use_behavior="stop_on_first_tool",
    )
    await Runner.run(parent, "seed", run_config=config)
    if case == "unstarted":
        (roots[0] / "note").unlink()
        session = await client.create(
            manifest=manifest, snapshot=RemoteSnapshot(id="project", client_dependency_key="store")
        )
        caller = Agent(
            name="caller",
            model=parent_model,
            tools=[child.as_tool("ask", "Ask.", run_config=config)],
            tool_use_behavior="stop_on_first_tool",
        )
        try:
            await Runner.run(
                caller,
                "join",
                run_config=RunConfig(
                    sandbox=SandboxRunConfig(session=session), tracing_disabled=True
                ),
            )
            assert (roots[-1] / "note").read_text() == "seed"
            assert [key for key, _ in store.uploads] == ["project"] * 2
        finally:
            await session.shutdown()
            await client.delete(session)
    elif shared_root:
        await Runner.run(parent, "join", run_config=config)
        assert (roots[-1] / "note").read_text() == "live"
        assert [key for key, _ in store.uploads] == ["project"] * 3
    else:
        with pytest.raises(ModelTimeoutError):
            await Runner.run(parent, "fail", run_config=config)
        assert len(store.uploads) == 1
        assert not any(root.exists() for root in roots)


@pytest.mark.asyncio
async def test_nested_join_after_fork_preserves_approved_edit(tmp_path: Path) -> None:
    root = tmp_path / "child"
    manifest = Manifest(root=str(root))
    config = RunConfig(
        sandbox=SandboxRunConfig(
            client=UnixLocalSandboxClient(inherit_host_environment=False),
            snapshot=LocalSnapshot(id="project", base_path=tmp_path),
        ),
        tracing_disabled=True,
    )

    @tool(needs_approval=True)
    def edit() -> str:
        (root / "note").write_text("approved")
        return "edited"

    peer = SandboxAgent(
        name="peer", default_manifest=manifest, model=ScriptedModel([[assistant_message("ok")]])
    )
    child = SandboxAgent(
        name="child",
        default_manifest=manifest,
        tools=[edit, peer.as_tool("join", "Join.", failure_error_function=None)],
        model=ScriptedModel(
            [
                [get_function_tool_call("edit", "{}", call_id="edit")],
                [get_function_tool_call("join", '{"input":"go"}', call_id="join")],
                [assistant_message("done")],
            ]
        ),
    )
    parent = SandboxAgent(
        name="parent",
        tools=[child.as_tool("ask", "Ask.", failure_error_function=None)],
        model=ScriptedModel([[get_function_tool_call("ask", '{"input":"go"}', call_id="ask")]]),
        tool_use_behavior="stop_on_first_tool",
    )
    pause = await Runner.run(parent, "go", run_config=config)
    state = await RunState.from_string(parent, pause.to_state().to_string())
    state.approve(state.get_interruptions()[0])
    with pytest.raises(UserError, match="different snapshot"):
        await Runner.run(parent, state, run_config=config)
    assert (root / "note").read_text() == "approved"


@pytest.mark.asyncio
async def test_nested_shared_fork_preserves_later_pre_stop_edit(tmp_path: Path) -> None:
    root = tmp_path / "shared"
    manifest = Manifest(root=str(root))
    snapshot = LocalSnapshot(id="project", base_path=tmp_path)

    async def edit() -> None:
        (root / "note").write_text("child edit")

    class ChildClient(UnixLocalSandboxClient):
        # Register on the runner-owned wrapper so the edit follows the grandchild's save.
        async def create(self, **kwargs: Any) -> SandboxSession:
            session = await super().create(**kwargs)
            session.register_pre_stop_hook(edit)
            return session

    root.mkdir()
    (root / "note").write_text("initial")
    owner = UnixLocalSandboxClient(inherit_host_environment=False)
    peer_config = RunConfig(
        sandbox=SandboxRunConfig(client=owner, snapshot=snapshot), tracing_disabled=True
    )

    @tool(needs_approval=True)
    def read() -> str:
        return (root / "note").read_text()

    grandchild = SandboxAgent(
        name="grandchild",
        default_manifest=manifest,
        tools=[read],
        model=ScriptedModel([[get_function_tool_call("read", "{}", call_id="read")]]),
        tool_use_behavior="stop_on_first_tool",
    )
    child = SandboxAgent(
        name="child",
        default_manifest=manifest,
        tools=[
            grandchild.as_tool("join", "Join.", run_config=peer_config, failure_error_function=None)
        ],
        model=ScriptedModel([[get_function_tool_call("join", '{"input":"go"}', call_id="join")]]),
        tool_use_behavior="stop_on_first_tool",
    )
    client = ChildClient(inherit_host_environment=False)
    nested = RunConfig(
        sandbox=SandboxRunConfig(client=client, snapshot=snapshot), tracing_disabled=True
    )
    parent = SandboxAgent(
        name="parent",
        tools=[child.as_tool("ask", "Ask.", run_config=nested, failure_error_function=None)],
        model=ScriptedModel([[get_function_tool_call("ask", '{"input":"go"}', call_id="ask")]]),
        tool_use_behavior="stop_on_first_tool",
    )
    session = await owner.create(snapshot=snapshot)
    config = RunConfig(sandbox=SandboxRunConfig(session=session), tracing_disabled=True)
    try:
        pause = await Runner.run(parent, "go", run_config=config)
        assert (root / "note").read_text() == "child edit"
        state = await RunState.from_string(parent, pause.to_state().to_string())
        state.approve(state.get_interruptions()[0])
        result = await Runner.run(parent, state, run_config=config)
        assert result.final_output == "child edit"
        assert len(list(tmp_path.glob("*.tar"))) == 1
        assert session.state.snapshot == snapshot
    finally:
        await session.aclose()
        await owner.delete(session)


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
async def test_nested_terminal_child_does_not_leave_untracked_archive(
    tmp_path: Path, streamed: bool
) -> None:
    child = SandboxAgent(name="child", model=ScriptedModel([[assistant_message("ok")]]))
    parent = SandboxAgent(
        name="parent",
        tools=[child.as_tool("ask", "Ask.", on_stream=(lambda _: None) if streamed else None)],
        model=ScriptedModel([[get_function_tool_call("ask", '{"input":"go"}', call_id="ask")]]),
        tool_use_behavior="stop_on_first_tool",
    )
    config = RunConfig(
        sandbox=SandboxRunConfig(
            client=UnixLocalSandboxClient(inherit_host_environment=False),
            snapshot=LocalSnapshot(id="project", base_path=tmp_path),
        ),
        tracing_disabled=True,
    )
    result = await Runner.run(parent, "go", run_config=config)
    assert result.final_output == "ok"
    assert [path.name for path in tmp_path.glob("*.tar")] == ["project.tar"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["retry", "both", "terminal", "delayed", "manifest", "overlapping"]
)
async def test_nested_siblings_share_fork_across_partial_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    root = tmp_path / "shared"
    root.mkdir()
    note = root / "note"
    note.write_text("initial")
    delayed = case in ("delayed", "manifest")
    manifest = Manifest(root=str(root))
    if case == "manifest":
        # Keep real file writes without launching a nested sandbox for chmod.
        monkeypatch.setattr(BaseEntry, "_apply_metadata", AsyncMock())
        manifest = Manifest(root=str(root), entries={"note": File(content=b"initial")})
        note.unlink()
    second_pauses = case != "terminal"
    snapshot: LocalSnapshot | RemoteSnapshot = LocalSnapshot(id="project", base_path=tmp_path)
    if case == "delayed":
        with tarfile.open(tmp_path / "project.tar", "w") as seed:
            seed.add(note, arcname="note")
        note.unlink()
    second_started = asyncio.Event()
    first_saved = asyncio.Event()
    reads: list[str] = []

    first_upload = asyncio.Event()
    edited = asyncio.Event()
    second_stop = asyncio.Event()
    second_uploaded = asyncio.Event()

    class DelayedStore(_FakeRemoteSnapshotClient):
        async def upload(self, snapshot_id: str, data: io.IOBase) -> None:
            if not first_upload.is_set():
                first_upload.set()
                await asyncio.wait_for(edited.wait(), timeout=5)
                # If both stops entered, publish the older capture last.
                if second_stop.is_set():
                    await asyncio.wait_for(second_uploaded.wait(), timeout=5)
                await super().upload(snapshot_id, data)
            else:
                await super().upload(snapshot_id, data)
                second_uploaded.set()

    def observe(event: SandboxSessionEvent, session: BaseSandboxSession) -> None:
        if event.op == "stop" and event.phase == "start":
            second_stop.set()

    store = DelayedStore()
    dependencies = Dependencies().bind_value("store", store)
    if case == "overlapping":
        snapshot = RemoteSnapshot(id="project", client_dependency_key="store")

    @tool(needs_approval=True)
    def read() -> str:
        reads.append(note.read_text())
        if case == "retry" and len(reads) == 1:
            note.write_text("approved edit")
        return reads[-1]

    # Order the two real saves without depending on which runner starts first.
    class SiblingClient(UnixLocalSandboxClient):
        async def create(self, **kwargs: Any) -> SandboxSession:
            if self is first and not second_pauses:
                await asyncio.wait_for(second_started.wait(), timeout=5)
            if self is second and delayed:
                await asyncio.wait_for(first_saved.wait(), timeout=5)
            session = await super().create(**kwargs)

            async def before_save() -> None:
                if delayed:
                    if self is first:
                        assert note.read_text() == "initial"
                        note.write_text("later edit")
                    return
                if self is first:
                    await asyncio.wait_for(second_started.wait(), timeout=5)
                else:
                    second_started.set()
                    ready = first_upload if case == "overlapping" else first_saved
                    await asyncio.wait_for(ready.wait(), timeout=5)
                    note.write_text("later edit")
                    edited.set()

            session.register_pre_stop_hook(before_save)
            return session

        async def delete(self, session: SandboxSession) -> SandboxSession:
            result = await super().delete(session)
            if self is first:
                first_saved.set()
            return result

    first = SiblingClient(inherit_host_environment=False, dependencies=dependencies)
    second = SiblingClient(
        inherit_host_environment=False,
        dependencies=dependencies,
        instrumentation=Instrumentation(sinks=[CallbackSink(observe)]),
    )
    retry_model = ScriptedModel(
        [
            [get_function_tool_call("read", "{}", call_id="first")],
            ModelStep.raise_error(ValueError("model failed")),
        ]
    )
    workers = [
        SandboxAgent(
            name=name,
            default_manifest=manifest,
            tools=[read],
            model=retry_model
            if case == "retry" and client is first
            else ScriptedModel(
                [[get_function_tool_call("read", "{}", call_id=name)]]
                if client is first or second_pauses
                else [[assistant_message("done")]]
            ),
            tool_use_behavior="run_llm_again"
            if case == "retry" and client is first
            else "stop_on_first_tool",
        ).as_tool(
            name,
            "Read.",
            failure_error_function=None,
            run_config=RunConfig(
                sandbox=SandboxRunConfig(client=client, snapshot=snapshot), tracing_disabled=True
            ),
        )
        for name, client in (("first", first), ("second", second))
    ]
    parent = SandboxAgent(
        name="parent",
        tools=workers,
        model=ScriptedModel(
            [
                [
                    get_function_tool_call(
                        worker.name, '{"input":"go"}', call_id=f"ask_{worker.name}"
                    )
                    for worker in workers
                ]
            ]
        ),
        tool_use_behavior="stop_on_first_tool",
    )
    owner = UnixLocalSandboxClient(inherit_host_environment=False, dependencies=dependencies)
    session = await owner.create(snapshot=snapshot)
    config = RunConfig(sandbox=SandboxRunConfig(session=session), tracing_disabled=True)
    try:
        pause = await Runner.run(parent, "go", run_config=config)
        assert note.read_text() == "later edit"
        state = await RunState.from_string(parent, pause.to_state().to_string())
        approvals = {item.agent.name: item for item in state.get_interruptions()}
        pending = ["second"] if second_pauses else []
        assert set(approvals) == {"first", *pending}
        state.approve(approvals["first"])
        if case == "retry":
            (archive,) = tmp_path.glob("*.tar")
            previous = archive.read_bytes()
            with pytest.raises(UserError, match="model failed"):
                await Runner.run(parent, state, run_config=config)
            assert archive.read_bytes() == previous
            assert list(tmp_path.glob("*.tar")) == [archive]
            with pytest.raises(UserError, match="unrecoverable"):
                await Runner.run(parent, state, run_config=config)
            assert reads == ["later edit"]
            assert note.read_text() == "approved edit"
            return
        resumed = await Runner.run(parent, state, run_config=config)
        assert reads == ["later edit"]
        assert [item.agent.name for item in resumed.interruptions] == pending
        assert note.read_text() == "later edit"
        if case == "overlapping":
            assert len(store._stored) == 1
            assert "project" not in store._stored
        else:
            assert len(list(tmp_path.glob("*.tar"))) == (2 if case == "delayed" else 1)
        assert session.state.snapshot == snapshot
    finally:
        second_started.set()
        first_saved.set()
        edited.set()
        first_upload.set()
        second_uploaded.set()
        await session.aclose()
        await owner.delete(session)
