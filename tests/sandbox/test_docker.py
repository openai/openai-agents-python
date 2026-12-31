from __future__ import annotations

import asyncio
import builtins
import bz2
import errno
import gzip
import io
import os
import queue
import shutil
import socket
import ssl
import sys
import tarfile
import threading
import time
import uuid
import zipfile
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, Mock

import docker.errors  # type: ignore[import-untyped]
import pytest
from pydantic import Field, PrivateAttr

import agents.sandbox.sandboxes.docker as docker_sandbox
from agents import Agent, RunConfig, Runner, UserError
from agents.run_context import RunContextWrapper
from agents.run_state import CURRENT_SCHEMA_VERSION, RunState
from agents.sandbox import SandboxAgent, SandboxPathGrant, SandboxRunConfig
from agents.sandbox._mount_security import REDACTED_MOUNT_AUTHORITY_KEY
from agents.sandbox.capabilities import Capability
from agents.sandbox.config import DEFAULT_PYTHON_SANDBOX_IMAGE
from agents.sandbox.entries import (
    AzureBlobMount,
    BoxMount,
    Dir,
    DockerVolumeMountStrategy,
    File,
    GCSMount,
    InContainerMountStrategy,
    Mount,
    MountpointMountPattern,
    MountStrategy,
    RcloneMountPattern,
    S3FilesMount,
    S3FilesMountPattern,
    S3Mount,
)
from agents.sandbox.entries.mounts.base import InContainerMountAdapter
from agents.sandbox.errors import (
    ErrorCode,
    ExecTimeoutError,
    ExecTransportError,
    InvalidManifestPathError,
    MountConfigError,
    PtySessionNotFoundError,
    WorkspaceArchiveReadError,
    WorkspaceArchiveWriteError,
    WorkspaceReadNotFoundError,
)
from agents.sandbox.files import EntryKind, FileEntry
from agents.sandbox.manifest import Environment, Manifest
from agents.sandbox.materialization import MaterializedFile
from agents.sandbox.sandboxes.docker import (
    DockerSandboxClient,
    DockerSandboxClientOptions,
    DockerSandboxSession,
    DockerSandboxSessionState,
)
from agents.sandbox.session import SandboxSession
from agents.sandbox.session.base_sandbox_session import BaseSandboxSession
from agents.sandbox.session.runtime_helpers import RESOLVE_WORKSPACE_PATH_COMMAND
from agents.sandbox.session.workspace_payloads import _LENGTH_FRAMED_STDIN_SCRIPT
from agents.sandbox.snapshot import LocalSnapshot, LocalSnapshotSpec, NoopSnapshot
from agents.sandbox.types import ExecResult, Permissions
from agents.testing import ModelStep, ScriptedModel
from tests.sandbox._pty_ownership import hold_pty_update
from tests.test_responses import get_handoff_tool_call


class _FakeDockerContainer:
    def __init__(self, host_root: Path, *, archive_error: Exception | None = None) -> None:
        self._host_root = host_root
        self.client: object | None = None
        self.id = "container"
        self.status = "running"
        self.archive_calls: list[str] = []
        self.archive_error = archive_error

    def reload(self) -> None:
        return

    def get_archive(self, path: str) -> tuple[object, dict[str, object]]:
        self.archive_calls.append(path)
        if self.archive_error is not None:
            raise self.archive_error
        if path == "/workspace":
            raise docker.errors.APIError("root archive unsupported")

        host_path = self._host_path(path)
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            tar.add(host_path, arcname=Path(path).name)
        buf.seek(0)
        return iter([buf.getvalue()]), {}

    def _host_path(self, path: str | Path) -> Path:
        container_path = Path(path)
        return self._host_root / container_path.relative_to("/")


class _PullRecorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str | None, bool]] = []

    def pull(self, repo: str, *, tag: str | None = None, all_tags: bool = False) -> None:
        self.calls.append((repo, tag, all_tags))


class _FakeDockerClient:
    def __init__(self) -> None:
        self.images = _PullRecorder()


class _StreamingArchiveResponse:
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self.headers: dict[str, str] = {}
        self.close_calls = 0

    def iter_content(self, chunk_size: int, decode: bool) -> Iterator[bytes]:
        del chunk_size, decode
        return iter(self._chunks)

    def close(self) -> None:
        self.close_calls += 1


class _StreamingArchiveAPI:
    def __init__(self, response: _StreamingArchiveResponse) -> None:
        self._response = response
        self.get_calls: list[dict[str, object]] = []
        self.stream_calls: list[tuple[int, bool]] = []

    def _url(self, template: str, container_id: str) -> str:
        return template.format(container_id)

    def _get(
        self,
        url: str,
        *,
        params: dict[str, str],
        stream: bool,
        headers: dict[str, str],
    ) -> _StreamingArchiveResponse:
        self.get_calls.append(
            {
                "url": url,
                "params": dict(params),
                "stream": stream,
                "headers": dict(headers),
            }
        )
        return self._response

    def _raise_for_status(self, response: _StreamingArchiveResponse) -> None:
        assert response is self._response

    def _stream_raw_result(
        self,
        response: _StreamingArchiveResponse,
        *,
        chunk_size: int,
        decode: bool,
    ) -> Iterator[bytes]:
        assert response is self._response
        self.stream_calls.append((chunk_size, decode))
        yield from response.iter_content(chunk_size, decode)


class _StreamingArchiveContainerClient:
    def __init__(self, api: _StreamingArchiveAPI) -> None:
        self.api = api


class _SocketStartResponse:
    def __init__(self) -> None:
        self.close_calls = 0

    def close(self) -> None:
        self.close_calls += 1


class _SocketStartSocket:
    def __init__(self) -> None:
        self.close_calls = 0

    def close(self) -> None:
        self.close_calls += 1


class _SocketStartAPI:
    def __init__(self) -> None:
        self.response = _SocketStartResponse()
        self.sock = _SocketStartSocket()
        self.post_calls: list[dict[str, object]] = []

    def _url(self, template: str, exec_id: str) -> str:
        return template.format(exec_id)

    def _post_json(
        self,
        url: str,
        *,
        headers: dict[str, str],
        data: dict[str, object],
        stream: bool,
    ) -> _SocketStartResponse:
        self.post_calls.append(
            {
                "url": url,
                "headers": dict(headers),
                "data": dict(data),
                "stream": stream,
            }
        )
        return self.response

    def _get_raw_response_socket(self, response: _SocketStartResponse) -> _SocketStartSocket:
        assert response is self.response
        return self.sock


class _CreateRecorder:
    def __init__(self, container: object) -> None:
        self._container = container
        self.calls: list[dict[str, object]] = []

    def create(self, **kwargs: object) -> object:
        self.calls.append(dict(kwargs))
        return self._container


class _FakeCreateDockerClient(_FakeDockerClient):
    def __init__(self, container: object) -> None:
        super().__init__()
        self.containers = _CreateRecorder(container)


class _DeleteVolume:
    def __init__(self) -> None:
        self.remove_calls = 0
        self._on_remove: Callable[[], None] | None = None

    def bind_remove(self, callback: Callable[[], None]) -> None:
        self._on_remove = callback

    def remove(self) -> None:
        self.remove_calls += 1
        if self._on_remove is not None:
            self._on_remove()


class _FailingDeleteVolume(_DeleteVolume):
    def __init__(self, error: BaseException) -> None:
        super().__init__()
        self._error = error

    def remove(self) -> None:
        self.remove_calls += 1
        raise self._error


class _DeleteVolumeCollection:
    def __init__(self, volumes: dict[str, _DeleteVolume]) -> None:
        self._volumes: dict[str, _DeleteVolume] = {}
        self.get_calls: list[str] = []
        for name, volume in volumes.items():
            self.set(name, volume)

    def set(self, name: str, volume: _DeleteVolume) -> None:
        self._volumes[name] = volume

        def remove_from_collection() -> None:
            self._volumes.pop(name, None)

        volume.bind_remove(remove_from_collection)

    def get(self, name: str) -> _DeleteVolume:
        self.get_calls.append(name)
        try:
            return self._volumes[name]
        except KeyError as exc:
            raise docker.errors.NotFound("volume not found") from exc


class _DeleteContainer:
    id = "container"

    def __init__(self) -> None:
        self.status = "exited"
        self.remove_calls: list[dict[str, object]] = []
        self.stop_calls = 0

    def reload(self) -> None:
        return None

    def stop(self) -> None:
        self.stop_calls += 1

    def remove(self, **kwargs: object) -> None:
        self.remove_calls.append(kwargs)


class _FailingDeleteContainer(_DeleteContainer):
    def __init__(self, error: BaseException) -> None:
        super().__init__()
        self._error = error

    def remove(self, **kwargs: object) -> None:
        super().remove(**kwargs)
        raise self._error


class _FailedStartContainer(_DeleteContainer):
    id = "failed-start-container"

    def start(self) -> None:
        raise RuntimeError("container startup failed")


class _StartedContainer(_DeleteContainer):
    id = "started-container"

    def __init__(self) -> None:
        super().__init__()
        self.start_calls = 0

    def start(self) -> None:
        self.start_calls += 1


class _DeleteContainerCollection:
    def __init__(self, container: _DeleteContainer) -> None:
        self._container = container
        self.get_calls: list[str] = []

    def get(self, container_id: str) -> _DeleteContainer:
        self.get_calls.append(container_id)
        return self._container


class _DeleteDockerClient(_FakeDockerClient):
    def __init__(
        self,
        *,
        container: _DeleteContainer,
        volumes: dict[str, _DeleteVolume],
    ) -> None:
        super().__init__()
        self.containers = _DeleteContainerCollection(container)
        self.volumes = _DeleteVolumeCollection(volumes)


class _MissingDeleteContainerCollection:
    def get(self, container_id: str) -> object:
        _ = container_id
        raise docker.errors.NotFound("container not found")


class _FailingDeleteContainerCollection:
    def __init__(self, error: BaseException) -> None:
        self._error = error
        self.get_calls: list[str] = []

    def get(self, container_id: str) -> object:
        self.get_calls.append(container_id)
        raise self._error


class _MissingDeleteDockerClient(_FakeDockerClient):
    def __init__(self, *, volumes: dict[str, _DeleteVolume]) -> None:
        super().__init__()
        self.containers = _MissingDeleteContainerCollection()
        self.volumes = _DeleteVolumeCollection(volumes)


class _HostBackedDockerSession(DockerSandboxSession):
    def __init__(
        self,
        *,
        host_root: Path,
        manifest: Manifest,
        event_log: list[tuple[str, str]] | None = None,
        archive_error: Exception | None = None,
        read_probe_exit_code: int | None = None,
    ) -> None:
        container = _FakeDockerContainer(host_root, archive_error=archive_error)
        state = DockerSandboxSessionState(
            manifest=manifest,
            snapshot=NoopSnapshot(id="snapshot"),
            image=DEFAULT_PYTHON_SANDBOX_IMAGE,
            container_id="container",
        )
        super().__init__(
            docker_client=object(),
            container=container,
            state=state,
        )
        self._host_root = host_root
        self._fake_container = container
        self._event_log = event_log if event_log is not None else []
        self._read_probe_exit_code = read_probe_exit_code
        self._read_probe_users: list[str | None] = []

    async def _exec_internal_for_user(
        self,
        *command: str | Path,
        timeout: float | None = None,
        user: str | None = None,
        kill_on_timeout: bool = False,
    ) -> ExecResult:
        cmd = [str(part) for part in command]
        if cmd[:2] == ["sh", "-c"] and "READ_PATH_PROBE_V3" in cmd[2]:
            self._read_probe_users.append(user)
        return await self._exec_internal(*command, timeout=timeout)

    async def _exec_internal(
        self,
        *command: str | Path,
        timeout: float | None = None,
    ) -> ExecResult:
        _ = timeout
        cmd = [str(part) for part in command]
        if cmd[:2] == ["sh", "-c"] and "READ_PATH_PROBE_V3" in cmd[2]:
            if self._read_probe_exit_code is not None:
                return ExecResult(
                    stdout=b"",
                    stderr=b"",
                    exit_code=self._read_probe_exit_code,
                )
            exists = self._host_path(cmd[4]).exists()
            return ExecResult(stdout=b"", stderr=b"", exit_code=0 if exists else 1)
        if tuple(cmd[:4]) == RESOLVE_WORKSPACE_PATH_COMMAND:
            cmd = cmd[3:]
            for_write = cmd[3]
            candidate = self._host_path(cmd[2]).resolve(strict=False)
            workspace_root = self._host_path(cmd[1]).resolve(strict=False)
            try:
                candidate.relative_to(workspace_root)
            except ValueError:
                pass
            else:
                return ExecResult(
                    stdout=self._container_path(candidate).as_posix().encode("utf-8"),
                    stderr=b"",
                    exit_code=0,
                )

            best_root: Path | None = None
            best_original = ""
            best_read_only = False
            grant_args = cmd[4:]
            assert len(grant_args) % 2 == 0
            for original_root, read_only_text in zip(
                grant_args[::2],
                grant_args[1::2],
                strict=False,
            ):
                root = self._host_path(original_root).resolve(strict=False)
                if root == root.parent:
                    return ExecResult(
                        stdout=b"",
                        stderr=(
                            f"extra path grant must not resolve to filesystem root: {original_root}"
                        ).encode(),
                        exit_code=113,
                    )
                try:
                    candidate.relative_to(root)
                except ValueError:
                    continue
                if best_root is None or len(root.parts) > len(best_root.parts):
                    best_root = root
                    best_original = original_root
                    best_read_only = read_only_text == "1"
            if best_root is not None:
                if for_write == "1" and best_read_only:
                    return ExecResult(
                        stdout=b"",
                        stderr=(
                            f"read-only extra path grant: {best_original}\n"
                            f"resolved path: {self._container_path(candidate).as_posix()}\n"
                        ).encode(),
                        exit_code=114,
                    )
                return ExecResult(
                    stdout=self._container_path(candidate).as_posix().encode("utf-8"),
                    stderr=b"",
                    exit_code=0,
                )
            return ExecResult(stdout=b"", stderr=b"workspace escape", exit_code=111)
        if cmd[:2] == ["mkdir", "-p"]:
            self._host_path(cmd[2]).mkdir(parents=True, exist_ok=True)
            return ExecResult(stdout=b"", stderr=b"", exit_code=0)
        if cmd[:3] == ["cp", "-R", "--"]:
            self._event_log.append(("cp", cmd[3]))
            src = self._host_path(cmd[3])
            dst = self._host_path(cmd[4])
            if src.is_dir():
                # Like `cp -R`, keep symlinks as symlinks instead of following them.
                shutil.copytree(src, dst, symlinks=True)
            else:
                shutil.copy2(src, dst, follow_symlinks=False)
            return ExecResult(stdout=b"", stderr=b"", exit_code=0)
        if cmd[:2] == ["cat", "--"]:
            src = self._host_path(cmd[2])
            try:
                return ExecResult(stdout=src.read_bytes(), stderr=b"", exit_code=0)
            except OSError as exc:
                return ExecResult(stdout=b"", stderr=str(exc).encode(), exit_code=1)
        if cmd[:2] == ["rm", "--"] or cmd[:3] == ["rm", "-rf", "--"]:
            recursive = cmd[1] == "-rf"
            target = self._host_path(cmd[3] if recursive else cmd[2])
            if target.is_symlink() or target.is_file():
                try:
                    target.unlink()
                except FileNotFoundError:
                    pass
                return ExecResult(stdout=b"", stderr=b"", exit_code=0)
            if target.is_dir() and recursive:
                shutil.rmtree(target, ignore_errors=True)
                return ExecResult(stdout=b"", stderr=b"", exit_code=0)
            return ExecResult(stdout=b"", stderr=b"is a directory", exit_code=1)
        raise AssertionError(f"Unexpected command: {cmd!r}")

    async def ls(
        self,
        path: Path | str,
        *,
        user: object = None,
    ) -> list[FileEntry]:
        _ = user
        container_path = await self._validate_path_access(path)
        host_path = self._host_path(container_path)
        entries: list[FileEntry] = []
        for child in sorted(host_path.iterdir()):
            if child.is_dir():
                kind = EntryKind.DIRECTORY
            elif child.is_symlink():
                kind = EntryKind.SYMLINK
            else:
                kind = EntryKind.FILE
            entries.append(
                FileEntry(
                    path=(container_path / child.name).as_posix(),
                    permissions=Permissions.from_mode(child.stat().st_mode),
                    owner="root",
                    group="root",
                    size=child.stat().st_size,
                    kind=kind,
                )
            )
        return entries

    def _host_path(self, path: str | Path) -> Path:
        container_path = Path(path)
        return self._host_root / container_path.relative_to("/")

    def _container_path(self, path: Path) -> Path:
        return Path("/") / path.relative_to(self._host_root)


class _CleanupTrackingDockerSession(_HostBackedDockerSession):
    def __init__(self, *, host_root: Path, manifest: Manifest) -> None:
        super().__init__(host_root=host_root, manifest=manifest)
        self.stage_cleanup_calls: list[Path] = []
        self.last_staging_parent: Path | None = None

    async def _stage_workspace_copy(
        self,
        *,
        skip_rel_paths: set[Path],
    ) -> tuple[Path, Path]:
        staging_parent, staging_workspace = await super()._stage_workspace_copy(
            skip_rel_paths=skip_rel_paths
        )
        self.last_staging_parent = staging_parent
        return staging_parent, staging_workspace

    async def _rm_best_effort(self, path: Path) -> None:
        self.stage_cleanup_calls.append(path)
        await super()._rm_best_effort(path)


@pytest.fixture(autouse=True)
def _trust_recording_mounts_for_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    from agents.sandbox import _mount_security

    original = _mount_security._mount_class_is_trusted
    monkeypatch.setattr(
        _mount_security,
        "_mount_class_is_trusted",
        lambda mount: isinstance(mount, _RecordingMount) or original(mount),
    )


class _RecordingMount(Mount):
    type: str = f"recording_mount_{uuid.uuid4().hex}"
    mount_strategy: MountStrategy = Field(
        default_factory=lambda: InContainerMountStrategy(pattern=MountpointMountPattern())
    )
    remove_on_unmount: bool = True
    remount_marker: str | None = None
    _events: list[tuple[str, str]] = PrivateAttr(default_factory=list)

    def bind_events(self, events: list[tuple[str, str]]) -> _RecordingMount:
        self._events = events
        return self

    def supported_in_container_patterns(
        self,
    ) -> tuple[builtins.type[MountpointMountPattern], ...]:
        return (MountpointMountPattern,)

    def supported_docker_volume_drivers(self) -> frozenset[str]:
        return frozenset({"rclone"})

    def build_docker_volume_driver_config(
        self,
        strategy: DockerVolumeMountStrategy,
    ) -> tuple[str, dict[str, str], bool]:
        _ = strategy
        raise MountConfigError(
            message="docker-volume mounts are not supported for this mount type",
            context={"mount_type": self.type},
        )

    def in_container_adapter(self) -> InContainerMountAdapter:
        mount = self

        class _Adapter(InContainerMountAdapter):
            def validate(self, strategy: InContainerMountStrategy) -> None:
                _ = strategy

            async def activate(
                self,
                strategy: InContainerMountStrategy,
                session: BaseSandboxSession,
                dest: Path,
                base_dir: Path,
            ) -> list[MaterializedFile]:
                _ = (strategy, base_dir)
                mount_path = mount._resolve_mount_path(session, dest)
                host_path = cast(_HostBackedDockerSession, session)._host_path(mount_path)
                host_path.mkdir(parents=True, exist_ok=True)
                mount._events.append(("mount", mount_path.as_posix()))
                if mount.remount_marker is not None:
                    (host_path / mount.remount_marker).write_text("remounted", encoding="utf-8")
                return []

            async def deactivate(
                self,
                strategy: InContainerMountStrategy,
                session: BaseSandboxSession,
                dest: Path,
                base_dir: Path,
            ) -> None:
                _ = (strategy, base_dir)
                mount_path = mount._resolve_mount_path(session, dest)
                await self.teardown_for_snapshot(strategy, session, mount_path)

            async def teardown_for_snapshot(
                self,
                strategy: InContainerMountStrategy,
                session: BaseSandboxSession,
                path: Path,
            ) -> None:
                _ = strategy
                host_path = cast(_HostBackedDockerSession, session)._host_path(path)
                mount._events.append(("unmount", path.as_posix()))
                if not mount.remove_on_unmount:
                    return
                shutil.rmtree(host_path, ignore_errors=True)

            async def restore_after_snapshot(
                self,
                strategy: InContainerMountStrategy,
                session: BaseSandboxSession,
                path: Path,
            ) -> None:
                _ = strategy
                host_path = cast(_HostBackedDockerSession, session)._host_path(path)
                host_path.mkdir(parents=True, exist_ok=True)
                mount._events.append(("mount", path.as_posix()))
                if mount.remount_marker is not None:
                    (host_path / mount.remount_marker).write_text("remounted", encoding="utf-8")

        return _Adapter(self)


def _archive_member_names(archive: io.IOBase) -> list[str]:
    payload = archive.read()
    if not isinstance(payload, bytes):
        raise AssertionError(f"Expected bytes archive payload, got {type(payload)!r}")
    with tarfile.open(fileobj=io.BytesIO(payload), mode="r:*") as tar:
        return tar.getnames()


def _tar_bytes(*members: str) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name in members:
            payload = b"pwned"
            info = tarfile.TarInfo(name=name)
            info.size = len(payload)
            tar.addfile(info, io.BytesIO(payload))
    return buf.getvalue()


def _tar_symlink_bytes(*, name: str, target: str) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        info = tarfile.TarInfo(name=name)
        info.type = tarfile.SYMTYPE
        info.linkname = target
        tar.addfile(info)
    return buf.getvalue()


class _RejectUnboundedRead(io.BytesIO):
    def read(self, size: int | None = -1) -> bytes:
        if size is None or size < 0:
            raise AssertionError("hydrate_workspace() must read archive streams in bounded chunks")
        return super().read(size)


@pytest.mark.asyncio
async def test_docker_persist_workspace_stages_copy_before_get_archive(
    tmp_path: Path,
) -> None:
    host_root = tmp_path / "container"
    workspace = host_root / "workspace"
    workspace.mkdir(parents=True)
    (workspace / "README.md").write_text("hello from workspace", encoding="utf-8")

    session = _HostBackedDockerSession(
        host_root=host_root,
        manifest=Manifest(root="/workspace"),
    )

    archive = await session.persist_workspace()

    names = _archive_member_names(archive)

    assert "/workspace" not in session._fake_container.archive_calls
    assert "." in names
    assert "README.md" in names
    assert not any(name == "workspace" or name.startswith("workspace/") for name in names)


@pytest.mark.asyncio
async def test_docker_persist_and_hydrate_keep_absolute_workspace_symlinks_resolving(
    tmp_path: Path,
) -> None:
    """Persist stages the workspace with `cp -R`, the daemon archives the copy, and the
    archive is normalized for the strict hydrate extractor. An absolute in-workspace
    symlink whose target is a plain path the archive establishes comes back relative
    (`/workspace/sub/data.txt` from `sub/abs_up` as `../sub/data.txt`); a target whose
    destination depends on another link (`/workspace/alias/../data.txt`) is left absolute
    and refused by strict hydration, see the sibling test."""
    host_root = tmp_path / "container"
    workspace = host_root / "workspace"
    (workspace / "sub" / "deep").mkdir(parents=True)
    (workspace / "data.txt").write_text("wrong", encoding="utf-8")
    (workspace / "sub" / "data.txt").write_text("right", encoding="utf-8")
    (workspace / "alias").symlink_to("sub/deep")
    (workspace / "sub" / "abs_up").symlink_to("/workspace/sub/data.txt")
    session = _HostBackedDockerSession(host_root=host_root, manifest=Manifest(root="/workspace"))

    archive = await session.persist_workspace()

    restored_host_root = tmp_path / "restored-container"
    (restored_host_root / "workspace").mkdir(parents=True)
    restored = _HostBackedDockerSession(
        host_root=restored_host_root, manifest=Manifest(root="/workspace")
    )

    async def _extract_like_tar(
        *,
        cmd: list[str],
        stream: io.IOBase,
        error_path: Path,
        user: object = None,
    ) -> None:
        _ = (error_path, user)
        assert cmd[:3] == ["tar", "-x", "-C"]
        # The container runs GNU tar, which restores link targets verbatim. Spell that out
        # instead of relying on `extractall`, whose default filter rewrites symlink targets
        # on Python 3.14.
        root = restored._host_path(cmd[3])
        with tarfile.open(fileobj=stream, mode="r|*") as tar:
            for member in tar:
                dest = root / member.name
                if member.isdir():
                    dest.mkdir(parents=True, exist_ok=True)
                elif member.issym():
                    os.symlink(member.linkname, dest)
                elif member.isreg():
                    payload = tar.extractfile(member)
                    assert payload is not None
                    with payload:
                        dest.write_bytes(payload.read())
                else:
                    raise AssertionError(f"unexpected member type: {member.name}")

    restored._stream_into_exec = _extract_like_tar  # type: ignore[method-assign]
    await restored.hydrate_workspace(archive)

    # Assert on the restored link metadata: the targets are POSIX paths that only the
    # sandbox's own filesystem resolves the way these assertions describe.
    restored_workspace = restored_host_root / "workspace"
    assert os.readlink(restored_workspace / "sub" / "abs_up") == "../sub/data.txt"
    assert os.readlink(restored_workspace / "alias") == "sub/deep"
    assert (restored_workspace / "sub" / "data.txt").read_text(encoding="utf-8") == "right"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "target", ["/workspace/alias/../data.txt", "/workspace/sub/deep", "/workspace"]
)
async def test_docker_persist_keeps_unsupported_symlink_targets_absolute_for_hydrate(
    tmp_path: Path,
    target: str,
) -> None:
    """Directory and link-dependent targets stay absolute for strict hydration to refuse."""
    host_root = tmp_path / "container"
    workspace = host_root / "workspace"
    (workspace / "sub" / "deep").mkdir(parents=True)
    (workspace / "data.txt").write_text("wrong", encoding="utf-8")
    (workspace / "sub" / "data.txt").write_text("right", encoding="utf-8")
    (workspace / "alias").symlink_to("sub/deep")
    (workspace / "abs_alias").symlink_to(target)
    session = _HostBackedDockerSession(host_root=host_root, manifest=Manifest(root="/workspace"))

    archive = await session.persist_workspace()

    with tarfile.open(fileobj=archive, mode="r:*") as tar:
        assert tar.getmember("abs_alias").linkname == target
        assert tar.getmember("alias").linkname == "sub/deep"
    archive.seek(0)

    restored_host_root = tmp_path / "restored-container"
    (restored_host_root / "workspace").mkdir(parents=True)
    restored = _HostBackedDockerSession(
        host_root=restored_host_root, manifest=Manifest(root="/workspace")
    )
    with pytest.raises(WorkspaceArchiveWriteError):
        await restored.hydrate_workspace(archive)


@pytest.mark.asyncio
async def test_docker_persist_workspace_closes_archive_http_response_after_normalization(
    tmp_path: Path,
) -> None:
    host_root = tmp_path / "container"
    workspace = host_root / "workspace"
    workspace.mkdir(parents=True)
    (workspace / "README.md").write_text("hello from workspace", encoding="utf-8")

    session = _HostBackedDockerSession(
        host_root=host_root,
        manifest=Manifest(root="/workspace"),
    )
    payload = _tar_bytes("workspace/README.md")
    response = _StreamingArchiveResponse([payload])
    api = _StreamingArchiveAPI(response)
    session._fake_container.client = _StreamingArchiveContainerClient(api)
    session._fake_container.id = "container"

    archive = await session.persist_workspace()

    assert response.close_calls == 1
    assert _archive_member_names(archive) == ["README.md"]
    assert response.close_calls == 1


@pytest.mark.asyncio
async def test_docker_persist_workspace_defers_stage_cleanup_until_archive_close(
    tmp_path: Path,
) -> None:
    host_root = tmp_path / "container"
    workspace = host_root / "workspace"
    workspace.mkdir(parents=True)
    (workspace / "README.md").write_text("hello from workspace", encoding="utf-8")

    session = _CleanupTrackingDockerSession(
        host_root=host_root,
        manifest=Manifest(root="/workspace"),
    )

    archive = await session.persist_workspace()

    assert session.last_staging_parent is not None
    assert session.stage_cleanup_calls == []

    _ = archive.read()
    await session._wait_for_cleanup_tasks()

    assert session.stage_cleanup_calls == [session.last_staging_parent]
    assert session._cleanup_tasks == set()


@pytest.mark.asyncio
async def test_docker_shutdown_drains_deferred_cleanup_before_backend_stop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host_root = tmp_path / "container"
    host_root.mkdir()
    session = _CleanupTrackingDockerSession(
        host_root=host_root,
        manifest=Manifest(root="/workspace"),
    )
    cleanup_started = asyncio.Event()
    release_cleanup = asyncio.Event()
    events: list[str] = []

    async def blocked_cleanup(_path: Path) -> None:
        cleanup_started.set()
        await release_cleanup.wait()
        events.append("cleanup")

    async def shutdown_backend() -> None:
        events.append("shutdown")

    monkeypatch.setattr(session, "_rm_best_effort", blocked_cleanup)
    monkeypatch.setattr(session, "_shutdown_backend", shutdown_backend)

    session._schedule_rm_best_effort(Path("/tmp/stage"))
    await cleanup_started.wait()

    shutdown_task = asyncio.create_task(session.shutdown())
    await asyncio.sleep(0)

    assert events == []

    release_cleanup.set()
    await shutdown_task

    assert events == ["cleanup", "shutdown"]
    assert session._cleanup_tasks == set()


@pytest.mark.asyncio
async def test_docker_after_stop_bounds_deferred_cleanup_wait(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host_root = tmp_path / "container"
    host_root.mkdir()
    session = _CleanupTrackingDockerSession(
        host_root=host_root,
        manifest=Manifest(root="/workspace"),
    )
    cleanup_started = asyncio.Event()
    cleanup_cancelled = asyncio.Event()
    release_cleanup = asyncio.Event()

    async def stalled_cleanup(_path: Path) -> None:
        cleanup_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cleanup_cancelled.set()
            await release_cleanup.wait()

    monkeypatch.setattr(docker_sandbox, "_DEFERRED_CLEANUP_TIMEOUT_S", 0.01)
    monkeypatch.setattr(session, "_rm_best_effort", stalled_cleanup)

    session._schedule_rm_best_effort(Path("/tmp/stage"))
    cleanup_task = next(iter(session._cleanup_tasks))
    await cleanup_started.wait()

    await asyncio.wait_for(session._after_stop(), timeout=0.5)
    await asyncio.wait_for(cleanup_cancelled.wait(), timeout=0.5)

    assert cleanup_task in session._cleanup_tasks
    assert not cleanup_task.done()

    release_cleanup.set()
    await cleanup_task
    await asyncio.sleep(0)

    assert session._cleanup_tasks == set()


def test_docker_start_exec_socket_closes_underlying_http_response() -> None:
    api = _SocketStartAPI()

    exec_socket = DockerSandboxSession._start_exec_socket(api=api, exec_id="exec-123", tty=True)

    assert api.post_calls == [
        {
            "url": "/exec/exec-123/start",
            "headers": {"Connection": "Upgrade", "Upgrade": "tcp"},
            "data": {"Tty": True, "Detach": False},
            "stream": True,
        }
    ]
    assert exec_socket.sock is api.sock
    assert exec_socket.raw_sock is api.sock

    exec_socket.close()

    assert api.sock.close_calls == 1
    assert api.response.close_calls == 1


class _RecordingStreamSocket:
    """Exec socket that records stdin bytes and returns EOF immediately, as a
    real daemon does once the (length-bounded) in-container command exits."""

    def __init__(self) -> None:
        self.sent = bytearray()
        self.shutdown_calls: list[int] = []
        self.closed = False

    @property
    def _sock(self) -> _RecordingStreamSocket:
        return self

    def sendall(self, data: bytes) -> None:
        self.sent.extend(data)

    def shutdown(self, how: int) -> None:
        self.shutdown_calls.append(how)

    def recv(self, _n: int) -> bytes:
        return b""

    def close(self) -> None:
        self.closed = True


class _RecordingStreamAPI:
    def __init__(self) -> None:
        self.exec_create_calls: list[dict[str, object]] = []
        self.sock = _RecordingStreamSocket()

    def exec_create(self, container_id: str, cmd: list[str], **kwargs: object) -> dict[str, str]:
        self.exec_create_calls.append({"container_id": container_id, "cmd": cmd, **kwargs})
        return {"Id": "exec-stream"}

    def exec_start(self, exec_id: str, *, socket: bool = False, tty: bool = False) -> object:
        return self.sock

    def exec_inspect(self, exec_id: str) -> dict[str, int]:
        return {"ExitCode": 0}


def _make_streaming_session(api: _RecordingStreamAPI) -> DockerSandboxSession:
    class _Client:
        def __init__(self) -> None:
            self.api = api

    class _Container:
        def __init__(self) -> None:
            self.client = _Client()
            self.id = "container"

    def _coerce(user: object = None) -> str:
        return ""

    session = object.__new__(DockerSandboxSession)
    session._container = _Container()
    session._coerce_exec_user = _coerce  # type: ignore[method-assign]
    return session


@pytest.mark.asyncio
async def test_executable_write_streams_to_docker_without_creating_a_sibling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Capture Docker's framed stdin and user rather than simulating a workspace upload.
    api = _RecordingStreamAPI()
    session = _make_streaming_session(api)
    dest = Path("/workspace/scripts/run")
    payload = b"#!/bin/sh\nexit 0\n"

    async def validate(path: Path, *, for_write: bool = False) -> Path:
        assert for_write and path == dest
        return path

    monkeypatch.setattr(session, "_validate_path_access", validate)
    monkeypatch.setattr(session, "_coerce_exec_user", DockerSandboxSession._coerce_exec_user)
    await session._write_with_execute_bits(
        dest, io.BytesIO(payload), execute_bits=0o100, checksum="unused", user="sandbox-user"
    )
    (call,) = api.exec_create_calls
    assert call["user"] == "sandbox-user"
    assert cast(list[str], call["cmd"])[-2:] == ["/workspace/scripts/run", "u+x"]
    assert bytes(api.sock.sent) == payload


@pytest.mark.asyncio
async def test_stream_into_exec_length_frames_stdin_payload() -> None:
    """The in-container command is wrapped in ``head -c <n>`` so it terminates on
    a byte count rather than a stdin half-close (which is unreliable over a TLS
    DOCKER_HOST — see the DinD hang this guards against). Regression test."""
    api = _RecordingStreamAPI()
    session = _make_streaming_session(api)
    payload = b"hello-\x00\xff-world" * 500  # includes NULs / non-utf8 bytes

    await session._stream_into_exec(
        cmd=["tar", "-x", "-C", "/workspace"],
        stream=io.BytesIO(payload),
        error_path=Path("/workspace"),
    )

    assert len(api.exec_create_calls) == 1
    framed = cast("list[str]", api.exec_create_calls[0]["cmd"])
    assert framed == [
        "sh",
        "-c",
        _LENGTH_FRAMED_STDIN_SCRIPT,
        "sh",
        str(len(payload)),
        "tar",
        "-x",
        "-C",
        "/workspace",
    ]
    # The framing script bounds the read by byte count (`head -c`) and preflights
    # `head -c` so a missing head OR a POSIX-only head that rejects `-c` is fatal
    # (exit 98) instead of silently writing an empty file — no temp file involved.
    assert 'head -c "$n"' in framed[2]
    assert "head -c 1" in framed[2] and "exit 98" in framed[2]
    # Exactly the payload is streamed, and the count matches the head -c bound —
    # so completion never depends on the stdin half-close working.
    assert bytes(api.sock.sent) == payload
    assert framed[4] == str(len(api.sock.sent))
    assert api.sock.shutdown_calls == [socket.SHUT_WR]


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["named_pipe", "tls"])
@pytest.mark.parametrize("exit_code", [0, 1])
async def test_docker_write_waits_for_completion_without_half_close(
    monkeypatch: pytest.MonkeyPatch, transport: str, exit_code: int
) -> None:
    # Scripted sessions cannot control when Docker signals completion on the exec socket.
    reading = threading.Event()
    complete = threading.Event()

    class _UploadSocket(_RecordingStreamSocket):
        def shutdown(self, how: int) -> None:
            super().shutdown(how)
            if transport == "named_pipe":
                self.close()

        def recv(self, _n: int) -> bytes:
            reading.set()
            assert complete.wait(5), "Test did not release the synthetic writer."
            if self.closed:
                raise OSError("Named pipe was closed before completion.")
            return b""

    class _API(_RecordingStreamAPI):
        def exec_inspect(self, exec_id: str) -> dict[str, int | None]:
            return {"ExitCode": exit_code if complete.is_set() else None}

    api = _API()
    upload = _UploadSocket()
    if transport == "tls":
        api.sock = Mock(spec=ssl.SSLSocket, wraps=upload)
    else:
        api.sock = upload
        monkeypatch.setattr(docker_sandbox.docker_socket, "NpipeSocket", _UploadSocket)
    session = _make_streaming_session(api)

    async def validate(path: Path, **_kwargs: object) -> Path:
        return path

    monkeypatch.setattr(session, "_validate_path_access", validate)
    payload = b"synthetic upload"
    write = asyncio.create_task(
        session.write(Path("/workspace/file"), io.BytesIO(payload), user="user")
    )
    try:
        assert await asyncio.to_thread(reading.wait, 5)
        assert not write.done()
        assert not upload.closed
        assert not upload.shutdown_calls
        complete.set()
        if exit_code:
            with pytest.raises(WorkspaceArchiveWriteError):
                await write
        else:
            await write
        assert upload.sent == payload
        assert upload.closed
    finally:
        complete.set()
        await asyncio.gather(write, return_exceptions=True)


@pytest.mark.asyncio
async def test_stream_into_exec_requires_completed_exit_status() -> None:
    class _API(_RecordingStreamAPI):
        def exec_inspect(self, exec_id: str) -> dict[str, int | None]:
            return {"ExitCode": None}

    api = _API()
    session = _make_streaming_session(api)
    with pytest.raises(WorkspaceArchiveWriteError):
        await session._stream_into_exec(
            cmd=["cat"], stream=io.BytesIO(b"synthetic"), error_path=Path("/workspace/file")
        )
    assert api.sock.closed


@pytest.mark.asyncio
async def test_docker_extract_zip_avoids_decoded_spill(monkeypatch: pytest.MonkeyPatch) -> None:
    # Record actual Docker framing while stubbing unrelated container filesystem commands.
    api = _RecordingStreamAPI()
    session = _make_streaming_session(api)

    async def validate(path: Path, **_kwargs: object) -> Path:
        return path

    async def execute(*args: object, **kwargs: object) -> ExecResult:
        return ExecResult(stdout=b"", stderr=b"", exit_code=0)

    def reject_rollover(*args: object, **kwargs: object) -> None:
        pytest.fail("Decoded ZIP content spilled to host disk.")

    monkeypatch.setattr(session, "_validate_path_access", validate)
    monkeypatch.setattr(session, "exec", execute)
    monkeypatch.setattr(docker_sandbox, "_STREAM_SPOOL_MAX_SIZE", 32)
    monkeypatch.setattr(docker_sandbox.tempfile.SpooledTemporaryFile, "rollover", reject_rollover)
    payload = b"member data" * 64
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("member.txt", payload)
    data.seek(0)
    await session.extract(Path("/workspace/input.zip"), data, archive_limits=None)
    assert api.sock.sent == data.getvalue() + payload
    assert [cast("list[str]", call["cmd"])[4] for call in api.exec_create_calls] == [
        str(len(data.getvalue())),
        str(len(payload)),
    ]


@pytest.mark.asyncio
async def test_docker_write_checks_gzip_integrity_before_framing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The recording transport exposes the framed length and bytes sent to Docker.
    api = _RecordingStreamAPI()
    session = _make_streaming_session(api)

    async def validate(path: Path, **_kwargs: object) -> Path:
        return path

    monkeypatch.setattr(session, "_validate_path_access", validate)
    path = Path("/workspace/file")
    monkeypatch.setattr(docker_sandbox, "_STREAM_SPOOL_MAX_SIZE", 8)
    payload = b"compressed upload" * 8
    compressed = gzip.compress(payload)
    damaged = bytearray(compressed)
    damaged[-8] ^= 1  # Corrupt the trailer CRC.
    with gzip.GzipFile(fileobj=io.BytesIO(damaged)) as stream:
        with pytest.raises(WorkspaceArchiveWriteError) as exc_info:
            await session.write(path, stream, user="user")
    assert isinstance(exc_info.value.cause, gzip.BadGzipFile)
    assert not api.exec_create_calls

    with io.BufferedReader(gzip.GzipFile(fileobj=io.BytesIO(compressed))) as stream:
        assert stream.read(3) == payload[:3]
        await session.write(path, stream, user="user")
    framed = cast("list[str]", api.exec_create_calls[0]["cmd"])
    assert framed[4] == str(len(payload[3:]))
    assert bytes(api.sock.sent) == payload[3:]


@pytest.mark.asyncio
async def test_docker_write_bounds_one_way_decoder(monkeypatch: pytest.MonkeyPatch) -> None:
    # A gzip reader reports seekability even on a pipe, whereas a bzip2 reader does not.
    class OneWay(io.BytesIO):
        def seekable(self) -> bool:
            return False

        def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
            raise io.UnsupportedOperation("Cannot rewind this source")

    api = _RecordingStreamAPI()
    session = _make_streaming_session(api)

    async def validate(path: Path, **_kwargs: object) -> Path:
        return path

    monkeypatch.setattr(session, "_validate_path_access", validate)
    monkeypatch.setattr(docker_sandbox, "_STREAM_SPOOL_MAX_SIZE", 8)
    path = Path("/workspace/file")
    with gzip.GzipFile(fileobj=OneWay(gzip.compress(b"123456789"))) as stream:
        with pytest.raises(WorkspaceArchiveWriteError) as exc_info:
            await session.write(path, stream, user="user")
        assert isinstance(exc_info.value.cause, io.UnsupportedOperation)
        assert not stream.closed
    assert not api.exec_create_calls
    with gzip.GzipFile(fileobj=OneWay(gzip.compress(b"12345678"))) as stream:
        await session.write(path, stream, user="user")
        assert not stream.closed
    assert bytes(api.sock.sent) == b"12345678"

    # Explicitly non-seekable readers have always supported uploads beyond the memory threshold.
    api.sock = _RecordingStreamSocket()
    with bz2.BZ2File(OneWay(bz2.compress(b"123456789"))) as decoder:
        await session.write(path, decoder, user="user")
    assert bytes(api.sock.sent) == b"123456789"


@pytest.mark.asyncio
async def test_stream_into_exec_frames_non_seekable_stream() -> None:
    """A non-seekable stream is buffered so the byte count is still correct."""

    class _NonSeekable(io.RawIOBase):
        def __init__(self, data: bytes) -> None:
            self._data = data
            self._read = False

        def readable(self) -> bool:
            return True

        def seekable(self) -> bool:
            return False

        def seek(self, *_a: object, **_k: object) -> int:
            raise OSError("not seekable")

        def read(self, _size: int = -1) -> bytes:
            if self._read:
                return b""
            self._read = True
            return self._data

    api = _RecordingStreamAPI()
    session = _make_streaming_session(api)
    payload = b"x" * 1234

    await session._stream_into_exec(
        cmd=["sh", "-lc", 'cat > "$1"', "sh", "/workspace/f"],
        stream=cast(io.IOBase, _NonSeekable(payload)),
        error_path=Path("/workspace/f"),
    )

    framed = cast("list[str]", api.exec_create_calls[0]["cmd"])
    assert framed[:4] == ["sh", "-c", _LENGTH_FRAMED_STDIN_SCRIPT, "sh"]
    assert framed[4] == str(len(payload))
    assert bytes(api.sock.sent) == payload


@pytest.mark.asyncio
async def test_stream_into_exec_fails_when_stream_ends_before_measured_length() -> None:
    """If the stream yields fewer bytes than measured (e.g. truncated after
    _measure_stream), fail loudly and send at most the framed count — never
    short-feed `head -c` and re-introduce the TLS stdin hang."""

    class _ShrinkingStream(io.RawIOBase):
        """Reports length 100 via seek/tell but only yields 10 bytes."""

        def __init__(self) -> None:
            self._pos = 0
            self._served = False

        def seekable(self) -> bool:
            return True

        def readable(self) -> bool:
            return True

        def tell(self) -> int:
            return self._pos

        def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
            self._pos = 100 if whence == io.SEEK_END else offset
            return self._pos

        def read(self, _size: int = -1) -> bytes:
            if self._served:
                return b""
            self._served = True
            return b"x" * 10

    api = _RecordingStreamAPI()
    session = _make_streaming_session(api)

    with pytest.raises(WorkspaceArchiveWriteError):
        await session._stream_into_exec(
            cmd=["sh", "-lc", 'cat > "$1"', "sh", "/workspace/f"],
            stream=cast(io.IOBase, _ShrinkingStream()),
            error_path=Path("/workspace/f"),
        )

    # It framed for 100 bytes but sent at most what the stream produced (10) —
    # never more than the measured count.
    framed = cast("list[str]", api.exec_create_calls[0]["cmd"])
    assert framed[4] == "100"
    assert len(api.sock.sent) == 10


@pytest.mark.asyncio
async def test_stream_into_exec_clamps_length_when_position_past_end() -> None:
    """A stream positioned past its end measures to a negative delta; clamp to 0
    so it never becomes `head -c -N` (which reads to EOF and re-hangs over TLS)."""
    api = _RecordingStreamAPI()
    session = _make_streaming_session(api)
    stream = io.BytesIO(b"abc")
    stream.seek(10)  # past EOF -> end - start would be negative

    await session._stream_into_exec(
        cmd=["tar", "-x", "-C", "/workspace"],
        stream=stream,
        error_path=Path("/workspace"),
    )

    framed = cast("list[str]", api.exec_create_calls[0]["cmd"])
    assert framed[4] == "0"  # not "-7"
    assert api.sock.sent == bytearray()  # nothing sent; no unbounded read


def test_measure_stream_closes_spool_when_copy_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """If reading a non-seekable stream into the spool raises, _measure_stream
    must close the spool itself — the caller never receives it to close."""
    created: list[object] = []

    class _RecordingSpool:
        def __init__(self, *args: object, **kwargs: object) -> None:
            self.closed = False

        def write(self, _data: bytes) -> int:
            return 0

        def seek(self, *_a: object, **_k: object) -> int:
            return 0

        def close(self) -> None:
            self.closed = True

    def _factory(*_a: object, **_k: object) -> _RecordingSpool:
        spool = _RecordingSpool()
        created.append(spool)
        return spool

    monkeypatch.setattr("tempfile.SpooledTemporaryFile", _factory)

    class _ExplodingNonSeekable(io.RawIOBase):
        def seekable(self) -> bool:
            return False

        def readable(self) -> bool:
            return True

        def seek(self, *_a: object, **_k: object) -> int:
            raise OSError("not seekable")  # forces the spool branch

        def read(self, *_a: object, **_k: object) -> bytes:
            raise RuntimeError("read boom")

    with pytest.raises(RuntimeError, match="read boom"):
        docker_sandbox._measure_stream(cast(io.IOBase, _ExplodingNonSeekable()))

    assert created, "expected a spool to be created"
    assert cast("_RecordingSpool", created[0]).closed, "spool was leaked (not closed)"


@pytest.mark.asyncio
async def test_docker_persist_workspace_prunes_ephemeral_entries_from_staged_copy(
    tmp_path: Path,
) -> None:
    host_root = tmp_path / "container"
    workspace = host_root / "workspace"
    workspace.mkdir(parents=True)
    (workspace / "keep.txt").write_text("keep", encoding="utf-8")
    (workspace / "skip.txt").write_text("skip", encoding="utf-8")

    session = _HostBackedDockerSession(
        host_root=host_root,
        manifest=Manifest(
            root="/workspace",
            entries={
                "skip.txt": File(content=b"skip", ephemeral=True),
            },
        ),
    )

    archive = await session.persist_workspace()

    names = _archive_member_names(archive)

    assert "keep.txt" in names
    assert "skip.txt" not in names


@pytest.mark.asyncio
async def test_docker_persist_workspace_prunes_mount_paths_without_mount_lifecycle(
    tmp_path: Path,
) -> None:
    host_root = tmp_path / "container"
    workspace = host_root / "workspace"
    mount_dir = workspace / "repo" / "mount"
    mount_dir.mkdir(parents=True)
    (mount_dir / "remote.txt").write_text("remote", encoding="utf-8")

    events: list[tuple[str, str]] = []
    mount = _RecordingMount(remount_marker="remounted.txt").bind_events(events)
    session = _HostBackedDockerSession(
        host_root=host_root,
        manifest=Manifest(
            root="/workspace",
            entries={
                "repo": Dir(
                    children={
                        "mount": mount,
                    }
                )
            },
        ),
        event_log=events,
    )

    archive = await session.persist_workspace()

    names = _archive_member_names(archive)

    assert events == []
    assert not any(name.endswith("repo/mount/remote.txt") for name in names)
    assert not (mount_dir / "remounted.txt").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("ancestor", [False, True])
async def test_docker_persist_workspace_skips_workspace_root_mount_without_traversing_remote_data(
    tmp_path: Path,
    ancestor: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host_root = tmp_path / "container"
    root = "/mnt/data/work" if ancestor else "/workspace"
    workspace = host_root / root.lstrip("/")
    workspace.mkdir(parents=True)
    (workspace / "remote.txt").write_text("remote", encoding="utf-8")

    session = _HostBackedDockerSession(
        host_root=host_root,
        manifest=Manifest(
            root=root,
            entries={
                "root-mount": S3Mount(
                    bucket="bucket",
                    ephemeral=False,
                    read_only=False,
                    mount_path=Path("//mnt/data"),
                    mount_strategy=DockerVolumeMountStrategy(driver="rclone"),
                )
                if ancestor
                else _RecordingMount(mount_path=Path("/workspace")),
            },
        ),
    )

    archive = await session.persist_workspace()

    payload = archive.read()
    names = _archive_member_names(io.BytesIO(payload))

    assert "." in names
    assert "remote.txt" not in names

    async def unexpected_extract(**kwargs: object) -> None:
        pytest.fail("Extracting the staging directory would change mounted root metadata.")

    monkeypatch.setattr(session, "_stream_into_exec", unexpected_extract)
    await session._clear_workspace_root_on_resume()
    await session.hydrate_workspace(io.BytesIO(payload))
    with pytest.raises(WorkspaceArchiveWriteError):
        await session.hydrate_workspace(io.BytesIO(_tar_bytes("remote.txt")))
    assert (workspace / "remote.txt").read_text(encoding="utf-8") == "remote"


@pytest.mark.asyncio
async def test_docker_persist_workspace_pruned_copy_skips_mount_subtree_but_copies_siblings(
    tmp_path: Path,
) -> None:
    host_root = tmp_path / "container"
    workspace = host_root / "workspace"
    repo_dir = workspace / "repo"
    mount_dir = repo_dir / "mount"
    mount_dir.mkdir(parents=True)
    (repo_dir / "keep.txt").write_text("keep", encoding="utf-8")
    (mount_dir / "remote.txt").write_text("remote", encoding="utf-8")

    events: list[tuple[str, str]] = []
    session = _HostBackedDockerSession(
        host_root=host_root,
        manifest=Manifest(
            root="/workspace",
            entries={
                "repo": Dir(
                    children={
                        "mount": _RecordingMount().bind_events(events),
                    }
                )
            },
        ),
        event_log=events,
    )

    archive = await session.persist_workspace()

    names = _archive_member_names(archive)

    assert ("cp", "/workspace/repo/keep.txt") in events
    assert not any(
        path.startswith("/workspace/repo/mount") for kind, path in events if kind == "cp"
    )
    assert "repo/keep.txt" in names
    assert "repo/mount/remote.txt" not in names


@pytest.mark.asyncio
async def test_docker_persist_workspace_prunes_runtime_only_skip_paths_from_staged_copy(
    tmp_path: Path,
) -> None:
    host_root = tmp_path / "container"
    workspace = host_root / "workspace"
    logs = workspace / "logs"
    logs.mkdir(parents=True)
    (logs / "keep.txt").write_text("keep", encoding="utf-8")
    (logs / "events.jsonl").write_text("skip", encoding="utf-8")

    session = _HostBackedDockerSession(
        host_root=host_root,
        manifest=Manifest(root="/workspace"),
    )
    session.register_persist_workspace_skip_path(Path("logs/events.jsonl"))

    archive = await session.persist_workspace()

    names = _archive_member_names(archive)

    assert "logs/keep.txt" in names
    assert "logs/events.jsonl" not in names


@pytest.mark.asyncio
async def test_docker_persist_workspace_prunes_explicit_mount_path_from_staged_copy(
    tmp_path: Path,
) -> None:
    host_root = tmp_path / "container"
    workspace = host_root / "workspace"
    actual_mount_path = workspace / "actual"
    actual_mount_path.mkdir(parents=True)
    (actual_mount_path / "remote.txt").write_text("remote", encoding="utf-8")

    mount = _RecordingMount(mount_path=Path("actual"), remove_on_unmount=False)
    session = _HostBackedDockerSession(
        host_root=host_root,
        manifest=Manifest(
            root="/workspace",
            entries={
                "logical": mount,
            },
        ),
    )

    archive = await session.persist_workspace()

    names = _archive_member_names(archive)

    assert "actual/remote.txt" not in names
    assert (actual_mount_path / "remote.txt").read_text(encoding="utf-8") == "remote"


@pytest.mark.asyncio
async def test_docker_persist_workspace_prunes_nested_mount_paths_without_mount_lifecycle(
    tmp_path: Path,
) -> None:
    host_root = tmp_path / "container"
    workspace = host_root / "workspace"
    parent_mount_dir = workspace / "repo"
    child_mount_dir = parent_mount_dir / "sub"
    child_mount_dir.mkdir(parents=True)
    (child_mount_dir / "remote.txt").write_text("remote", encoding="utf-8")

    events: list[tuple[str, str]] = []
    session = _HostBackedDockerSession(
        host_root=host_root,
        manifest=Manifest(
            root="/workspace",
            entries={
                "repo": _RecordingMount(
                    remount_marker="parent-remounted.txt",
                ).bind_events(events),
                "child": _RecordingMount(
                    mount_path=Path("repo/sub"),
                    remount_marker="child-remounted.txt",
                ).bind_events(events),
            },
        ),
        event_log=events,
    )

    archive = await session.persist_workspace()

    names = _archive_member_names(archive)

    assert events == []
    assert "repo/remote.txt" not in names
    assert "repo/sub/remote.txt" not in names
    assert not (parent_mount_dir / "parent-remounted.txt").exists()
    assert not (child_mount_dir / "child-remounted.txt").exists()


@pytest.mark.asyncio
async def test_docker_read_and_write_reject_paths_outside_workspace_root(tmp_path: Path) -> None:
    host_root = tmp_path / "container"
    workspace = host_root / "workspace"
    workspace.mkdir(parents=True)

    session = _HostBackedDockerSession(
        host_root=host_root,
        manifest=Manifest(root="/workspace"),
    )

    with pytest.raises(InvalidManifestPathError, match="must not escape root"):
        await session.read(Path("../secret.txt"))
    with pytest.raises(InvalidManifestPathError, match="must not escape root"):
        await session.write(Path("../secret.txt"), io.BytesIO(b"nope"))


@pytest.mark.asyncio
async def test_docker_read_returns_file_bytes_without_archive_api(tmp_path: Path) -> None:
    host_root = tmp_path / "container"
    workspace = host_root / "workspace"
    workspace.mkdir(parents=True)
    (workspace / "hello.bin").write_bytes(b"hello\x00world")

    session = _HostBackedDockerSession(
        host_root=host_root,
        manifest=Manifest(root="/workspace"),
    )

    data = await session.read(Path("hello.bin"))

    assert data.read() == b"hello\x00world"
    assert session._fake_container.archive_calls == []


@pytest.mark.asyncio
async def test_docker_read_missing_path_raises_not_found_error(tmp_path: Path) -> None:
    host_root = tmp_path / "container"
    (host_root / "workspace").mkdir(parents=True)
    session = _HostBackedDockerSession(
        host_root=host_root,
        manifest=Manifest(root="/workspace"),
    )

    with pytest.raises(WorkspaceReadNotFoundError):
        await session.read(Path("missing.txt"))


@pytest.mark.asyncio
async def test_docker_read_existing_unreadable_path_raises_archive_error(tmp_path: Path) -> None:
    host_root = tmp_path / "container"
    unreadable_path = host_root / "workspace" / "directory"
    unreadable_path.mkdir(parents=True)
    session = _HostBackedDockerSession(
        host_root=host_root,
        manifest=Manifest(root="/workspace"),
    )

    with pytest.raises(WorkspaceArchiveReadError):
        await session.read(Path("directory"))


@pytest.mark.asyncio
async def test_docker_read_indeterminate_probe_raises_archive_error(tmp_path: Path) -> None:
    host_root = tmp_path / "container"
    (host_root / "workspace").mkdir(parents=True)
    session = _HostBackedDockerSession(
        host_root=host_root,
        manifest=Manifest(root="/workspace"),
        read_probe_exit_code=2,
    )

    with pytest.raises(WorkspaceArchiveReadError):
        await session.read(Path("inaccessible/missing.txt"))


@pytest.mark.asyncio
async def test_docker_read_probe_uses_requested_user(tmp_path: Path) -> None:
    host_root = tmp_path / "container"
    (host_root / "workspace").mkdir(parents=True)
    session = _HostBackedDockerSession(
        host_root=host_root,
        manifest=Manifest(root="/workspace"),
    )

    with pytest.raises(WorkspaceReadNotFoundError):
        await session.read(Path("missing.txt"), user="sandbox-user")

    assert session._read_probe_users == ["sandbox-user"]


@pytest.mark.asyncio
async def test_docker_normalize_path_preserves_safe_leaf_symlink_path(tmp_path: Path) -> None:
    host_root = tmp_path / "container"
    workspace = host_root / "workspace"
    workspace.mkdir(parents=True)
    target = workspace / "target.txt"
    target.write_text("hello", encoding="utf-8")
    (workspace / "link.txt").symlink_to(target)

    session = _HostBackedDockerSession(
        host_root=host_root,
        manifest=Manifest(root="/workspace"),
    )

    normalized = await session._validate_path_access(Path("link.txt"))  # noqa: SLF001

    assert normalized == Path("/workspace/link.txt")


@pytest.mark.asyncio
async def test_docker_read_uses_sandbox_target_for_split_path_grant(tmp_path: Path) -> None:
    host_root = tmp_path / "container"
    workspace = host_root / "workspace"
    extra_root = host_root / "tmp"
    native_source = tmp_path / "native-source"
    workspace.mkdir(parents=True)
    extra_root.mkdir(parents=True)
    native_source.mkdir()
    (extra_root / "result.txt").write_text("scratch output", encoding="utf-8")

    session = _HostBackedDockerSession(
        host_root=host_root,
        manifest=Manifest(
            root="/workspace",
            extra_path_grants=(SandboxPathGrant(path="/tmp", host_path=str(native_source)),),
        ),
    )

    data = await session.read(Path("/tmp/result.txt"))

    assert data.read() == b"scratch output"


@pytest.mark.asyncio
async def test_docker_write_rejects_read_only_extra_path_grant(tmp_path: Path) -> None:
    host_root = tmp_path / "container"
    workspace = host_root / "workspace"
    extra_root = host_root / "tmp"
    workspace.mkdir(parents=True)
    extra_root.mkdir(parents=True)

    session = _HostBackedDockerSession(
        host_root=host_root,
        manifest=Manifest(
            root="/workspace",
            extra_path_grants=(SandboxPathGrant(path="/tmp", read_only=True),),
        ),
    )

    with pytest.raises(WorkspaceArchiveWriteError) as exc_info:
        await session.write(Path("/tmp/result.txt"), io.BytesIO(b"scratch output"))

    assert str(exc_info.value) == "failed to write archive for path: /tmp/result.txt"
    assert exc_info.value.context == {
        "path": "/tmp/result.txt",
        "reason": "read_only_extra_path_grant",
        "grant_path": "/tmp",
    }


@pytest.mark.asyncio
async def test_docker_write_rejects_workspace_symlink_to_read_only_extra_path_grant(
    tmp_path: Path,
) -> None:
    host_root = tmp_path / "container"
    workspace = host_root / "workspace"
    extra_root = host_root / "tmp"
    workspace.mkdir(parents=True)
    extra_root.mkdir(parents=True)
    (workspace / "tmp-link").symlink_to(extra_root, target_is_directory=True)

    session = _HostBackedDockerSession(
        host_root=host_root,
        manifest=Manifest(
            root="/workspace",
            extra_path_grants=(SandboxPathGrant(path="/tmp", read_only=True),),
        ),
    )

    with pytest.raises(WorkspaceArchiveWriteError) as exc_info:
        await session.write(Path("tmp-link/result.txt"), io.BytesIO(b"scratch output"))

    assert str(exc_info.value) == "failed to write archive for path: /workspace/tmp-link/result.txt"
    assert exc_info.value.context == {
        "path": "/workspace/tmp-link/result.txt",
        "reason": "read_only_extra_path_grant",
        "grant_path": "/tmp",
        "resolved_path": "/tmp/result.txt",
    }


@pytest.mark.asyncio
async def test_docker_write_rejects_workspace_symlink_to_nested_read_only_extra_path_grant(
    tmp_path: Path,
) -> None:
    host_root = tmp_path / "container"
    workspace = host_root / "workspace"
    extra_root = host_root / "tmp"
    protected_root = extra_root / "protected"
    workspace.mkdir(parents=True)
    protected_root.mkdir(parents=True)
    (workspace / "tmp-link").symlink_to(extra_root, target_is_directory=True)

    session = _HostBackedDockerSession(
        host_root=host_root,
        manifest=Manifest(
            root="/workspace",
            extra_path_grants=(
                SandboxPathGrant(path="/tmp"),
                SandboxPathGrant(path="/tmp/protected", read_only=True),
            ),
        ),
    )

    with pytest.raises(WorkspaceArchiveWriteError) as exc_info:
        await session.write(
            Path("tmp-link/protected/result.txt"),
            io.BytesIO(b"scratch output"),
        )

    assert (
        str(exc_info.value)
        == "failed to write archive for path: /workspace/tmp-link/protected/result.txt"
    )
    assert exc_info.value.context == {
        "path": "/workspace/tmp-link/protected/result.txt",
        "reason": "read_only_extra_path_grant",
        "grant_path": "/tmp/protected",
        "resolved_path": "/tmp/protected/result.txt",
    }


@pytest.mark.asyncio
async def test_docker_rm_unlinks_safe_internal_leaf_symlink(tmp_path: Path) -> None:
    host_root = tmp_path / "container"
    workspace = host_root / "workspace"
    workspace.mkdir(parents=True)
    target = workspace / "target.txt"
    target.write_text("hello", encoding="utf-8")
    link = workspace / "link.txt"
    link.symlink_to(target)

    session = _HostBackedDockerSession(
        host_root=host_root,
        manifest=Manifest(root="/workspace"),
    )

    await session.rm(Path("link.txt"))

    assert target.read_text(encoding="utf-8") == "hello"
    assert not link.exists()


@pytest.mark.asyncio
async def test_docker_workspace_file_ops_reject_symlink_escape(tmp_path: Path) -> None:
    host_root = tmp_path / "container"
    workspace = host_root / "workspace"
    outside = host_root / "outside"
    workspace.mkdir(parents=True)
    outside.mkdir(parents=True)
    (outside / "secret.txt").write_text("secret", encoding="utf-8")
    (workspace / "link").symlink_to(outside, target_is_directory=True)

    session = _HostBackedDockerSession(
        host_root=host_root,
        manifest=Manifest(root="/workspace"),
    )

    with pytest.raises(InvalidManifestPathError, match="must not escape root"):
        await session.read(Path("link/secret.txt"))
    with pytest.raises(InvalidManifestPathError, match="must not escape root"):
        await session.write(Path("link/secret.txt"), io.BytesIO(b"overwrite"))
    with pytest.raises(InvalidManifestPathError, match="must not escape root"):
        await session.ls(Path("link"))
    with pytest.raises(InvalidManifestPathError, match="must not escape root"):
        await session.mkdir(Path("link/newdir"), parents=True)
    with pytest.raises(InvalidManifestPathError, match="must not escape root"):
        await session.rm(Path("link/secret.txt"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("member_name", "reason"),
    [
        ("/etc/passwd", "absolute path"),
        ("../escape.txt", "parent traversal"),
    ],
)
async def test_docker_hydrate_workspace_rejects_unsafe_tar_members(
    tmp_path: Path,
    member_name: str,
    reason: str,
) -> None:
    session = _HostBackedDockerSession(
        host_root=tmp_path / "container",
        manifest=Manifest(root="/workspace"),
    )

    with pytest.raises(WorkspaceArchiveWriteError) as exc_info:
        await session.hydrate_workspace(io.BytesIO(_tar_bytes(member_name)))

    assert str(exc_info.value) == "failed to write archive for path: /workspace"
    assert exc_info.value.context == {
        "path": "/workspace",
        "reason": reason,
        "member": member_name,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["remove", "move"])
async def test_docker_resume_rejects_displaced_volume_before_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    # Back the reconnected volume with a real sentinel to expose recursive workspace cleanup.
    host_root = tmp_path / "container"
    sentinel = host_root / "workspace" / "data" / "report"
    sentinel.parent.mkdir(parents=True)
    sentinel.write_bytes(b"external")
    mount = S3Mount(
        bucket="bucket",
        ephemeral=False,
        read_only=False,
        mount_strategy=DockerVolumeMountStrategy(driver="rclone"),
    )
    session = _HostBackedDockerSession(
        host_root=host_root, manifest=Manifest(root="/workspace", entries={"data": mount})
    )
    session.state.workspace_root_ready = True
    snapshot = LocalSnapshot(id="docker-snapshot", base_path=tmp_path / "snapshots")
    await snapshot.persist(io.BytesIO(_tar_bytes("restored")))
    session.state.snapshot = snapshot

    class Update(Capability):
        def process_manifest(self, manifest: Manifest) -> Manifest:
            old = manifest.entries.pop("data")
            if change == "move":
                manifest.entries["moved"] = old
            return manifest

    async def resume(state: DockerSandboxSessionState) -> DockerSandboxSession:
        session.state.manifest = state.manifest
        return session

    client = DockerSandboxClient(docker_client=object())
    monkeypatch.setattr(client, "resume", resume)
    agent = SandboxAgent(
        name="worker", capabilities=[Update(type="change-volume")], model=ScriptedModel([])
    )
    config = RunConfig(sandbox=SandboxRunConfig(client=client, session_state=session.state))
    with pytest.raises(ValueError, match="existing mount"):
        await Runner.run(agent, "go", run_config=config)
    assert sentinel.read_bytes() == b"external"


@pytest.mark.asyncio
async def test_docker_resume_validates_before_clearing_live_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "container" / "workspace"
    remote = workspace / "data" / "report"
    remote.parent.mkdir(parents=True)
    remote.write_bytes(b"external")
    local = workspace / "local"
    local.write_bytes(b"live")
    mount = S3Mount(
        bucket="bucket",
        ephemeral=False,
        mount_strategy=DockerVolumeMountStrategy(driver="rclone"),
    )
    session = _HostBackedDockerSession(
        host_root=tmp_path / "container",
        manifest=Manifest(root="/workspace", entries={"data": mount}),
    )
    snapshot = LocalSnapshot(id="docker-snapshot", base_path=tmp_path / "snapshots")
    session.state.snapshot = snapshot
    await snapshot.persist(io.BytesIO(_tar_bytes("data/report")))

    # Use the host-backed filesystem for cleanup and record only the final container stream.
    extracted: list[str] = []

    async def extract(*, cmd: list[str], stream: io.IOBase, error_path: Path) -> None:
        assert not local.exists()
        with tarfile.open(fileobj=stream) as tar:
            extracted.extend(tar.getnames())

    monkeypatch.setattr(session, "_stream_into_exec", extract)
    with pytest.raises(WorkspaceArchiveWriteError):
        await session.start()
    assert local.read_bytes() == b"live"
    assert remote.read_bytes() == b"external"
    assert not extracted

    await snapshot.persist(io.BytesIO(_tar_bytes("restored")))
    await session.start()
    assert extracted == ["restored"]
    assert remote.read_bytes() == b"external"


@pytest.mark.asyncio
async def test_docker_hydration_rejects_legacy_archive_member_under_mount(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "container" / "workspace"
    sentinel = workspace / "data" / "old-report"
    sentinel.parent.mkdir(parents=True)
    sentinel.write_bytes(b"external")
    (workspace / "local").write_bytes(b"workspace")
    mount = S3Mount(
        bucket="bucket",
        ephemeral=False,
        read_only=False,
        mount_path=Path("//workspace/data"),
        mount_strategy=DockerVolumeMountStrategy(driver="rclone"),
    )
    session = _HostBackedDockerSession(
        host_root=tmp_path / "container",
        manifest=Manifest(root="/workspace", entries={"volume": mount}),
    )

    names = _archive_member_names(await session.persist_workspace())
    assert "local" in names
    assert "data/old-report" not in names
    await session._clear_workspace_root_on_resume()
    assert not (workspace / "local").exists()
    assert sentinel.read_bytes() == b"external"

    async def unexpected_extract(**kwargs: object) -> None:
        pytest.fail("Mounted files must be rejected before streaming data into tar.")

    monkeypatch.setattr(session, "_stream_into_exec", unexpected_extract)
    with pytest.raises(WorkspaceArchiveWriteError):
        await session.hydrate_workspace(io.BytesIO(_tar_bytes("data/old-report")))
    assert sentinel.read_bytes() == b"external"


@pytest.mark.asyncio
async def test_docker_hydrate_workspace_rejects_workspace_root_symlink(
    tmp_path: Path,
) -> None:
    session = _HostBackedDockerSession(
        host_root=tmp_path / "container",
        manifest=Manifest(root="/workspace"),
    )

    async def _unexpected_stream_into_exec(
        *,
        cmd: list[str],
        stream: io.IOBase,
        error_path: Path,
        user: object = None,
    ) -> None:
        _ = (cmd, stream, error_path, user)
        raise AssertionError("unsafe archive must be rejected before raw tar extraction")

    session._stream_into_exec = _unexpected_stream_into_exec  # type: ignore[method-assign]

    with pytest.raises(WorkspaceArchiveWriteError) as exc_info:
        await session.hydrate_workspace(
            io.BytesIO(_tar_symlink_bytes(name=".", target="/tmp/outside"))
        )

    assert exc_info.value.context == {
        "path": "/workspace",
        "reason": "archive root symlink",
        "member": ".",
    }


@pytest.mark.asyncio
async def test_docker_hydrate_workspace_reads_archive_in_bounded_chunks(tmp_path: Path) -> None:
    host_root = tmp_path / "container"
    workspace = host_root / "workspace"
    workspace.mkdir(parents=True)
    session = _HostBackedDockerSession(
        host_root=host_root,
        manifest=Manifest(root="/workspace"),
    )

    streamed = bytearray()
    stream_cmd: list[str] | None = None

    async def _fake_stream_into_exec(
        *,
        cmd: list[str],
        stream: io.IOBase,
        error_path: Path,
        user: object = None,
    ) -> None:
        nonlocal stream_cmd
        _ = (error_path, user)
        stream_cmd = cmd
        while True:
            chunk = stream.read(7)
            if not chunk:
                break
            assert isinstance(chunk, bytes)
            streamed.extend(chunk)

    session._stream_into_exec = _fake_stream_into_exec  # type: ignore[method-assign]

    await session.hydrate_workspace(_RejectUnboundedRead(_tar_bytes("hello.txt")))

    assert bytes(streamed) == _tar_bytes("hello.txt")
    assert stream_cmd == ["tar", "-x", "-C", "/workspace"]


@pytest.mark.asyncio
@pytest.mark.parametrize("second_parent", [None, "Reports", "other"])
async def test_docker_handoff_checks_snapshot_before_checkpoint(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, second_parent: str | None
) -> None:
    # Stub Docker I/O while keeping real session creation, snapshot resolution and release.
    containers = {"first": _StartedContainer(), "second": _StartedContainer()}
    for name, container in containers.items():
        container.id = name
    docker = Mock()
    docker.containers.get.side_effect = containers.__getitem__
    client = DockerSandboxClient(docker_client=docker)
    monkeypatch.setattr(client, "_create_container", AsyncMock(side_effect=containers.values()))
    monkeypatch.setattr(DockerSandboxSession, "start", AsyncMock())
    persist = AsyncMock(side_effect=(io.BytesIO(_tar_bytes(name)) for name in containers))
    monkeypatch.setattr(DockerSandboxSession, "persist_workspace", persist)
    # Docker can run on a Windows host where Path equality ignores directory case.
    first = tmp_path / "reports"
    second = tmp_path / (second_parent or "reports")
    first.mkdir()
    independent = not second.exists()
    second.mkdir(exist_ok=True)
    parents = iter((first, second))

    class ParentSpec(LocalSnapshotSpec):
        def build(self, snapshot_id: str) -> LocalSnapshot:
            return LocalSnapshot(base_path=next(parents), id="project")

    config = RunConfig(
        sandbox=SandboxRunConfig(
            client=client,
            options=DockerSandboxClientOptions(image=DEFAULT_PYTHON_SANDBOX_IMAGE),
            snapshot=ParentSpec(base_path=tmp_path)
            if second_parent is not None
            else LocalSnapshot(base_path=tmp_path, id="project"),
        ),
        tracing_disabled=True,
    )
    worker = SandboxAgent(
        name="worker",
        model=ScriptedModel([ModelStep(checkpoint_reason="reasoning_deadline_exceeded")]),
    )
    router = SandboxAgent(
        name="router", handoffs=[worker], model=ScriptedModel([[get_handoff_tool_call(worker)]])
    )
    if independent:
        result = await Runner.run(router, "go", run_config=config)
        assert result.checkpoint_reason == "reasoning_deadline_exceeded"
        assert persist.await_count == 2
        assert (first / "project.tar").read_bytes() == _tar_bytes("first")
        assert (second / "project.tar").read_bytes() == _tar_bytes("second")
    else:
        with pytest.raises(UserError, match="same snapshot"):
            await Runner.run(router, "go", run_config=config)
        persist.assert_not_awaited()
    assert all(len(container.remove_calls) == 1 for container in containers.values())


@pytest.mark.asyncio
async def test_docker_create_container_parses_registry_port_image_refs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    docker_client = _FakeDockerClient()
    client = DockerSandboxClient(docker_client=cast(object, docker_client))

    def _missing_image(_image: str) -> bool:
        return False

    monkeypatch.setattr(client, "image_exists", _missing_image)
    with pytest.raises(AssertionError):
        await client._create_container("localhost:5000/myimg:latest")

    assert docker_client.images.calls == [("localhost:5000/myimg", "latest", False)]


@pytest.mark.asyncio
async def test_docker_create_container_publishes_exposed_ports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    container = _ResumeContainer(status="created")
    docker_client = _FakeCreateDockerClient(container)
    client = DockerSandboxClient(docker_client=cast(object, docker_client))

    monkeypatch.setattr(client, "image_exists", lambda _image: True)

    created = await client._create_container(
        DEFAULT_PYTHON_SANDBOX_IMAGE, exposed_ports=(8765, 9000)
    )

    assert created is container
    assert docker_client.containers.calls == [
        {
            "init": True,
            "entrypoint": ["tail"],
            "image": DEFAULT_PYTHON_SANDBOX_IMAGE,
            "detach": True,
            "command": ["-f", "/dev/null"],
            "environment": None,
            "ports": {
                "8765/tcp": ("127.0.0.1", None),
                "9000/tcp": ("127.0.0.1", None),
            },
        }
    ]


@pytest.mark.asyncio
async def test_docker_create_container_applies_labels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    container = _ResumeContainer(status="created")
    docker_client = _FakeCreateDockerClient(container)
    client = DockerSandboxClient(docker_client=cast(object, docker_client))
    labels = {"com.example.owner": "worker-123"}

    monkeypatch.setattr(client, "image_exists", lambda _image: True)

    created = await client._create_container(
        DEFAULT_PYTHON_SANDBOX_IMAGE,
        labels=labels,
    )

    assert created is container
    assert docker_client.containers.calls[0]["labels"] == labels


@pytest.mark.asyncio
async def test_docker_create_container_omits_empty_labels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    container = _ResumeContainer(status="created")
    docker_client = _FakeCreateDockerClient(container)
    client = DockerSandboxClient(docker_client=cast(object, docker_client))

    monkeypatch.setattr(client, "image_exists", lambda _image: True)

    await client._create_container(DEFAULT_PYTHON_SANDBOX_IMAGE, labels={})

    assert "labels" not in docker_client.containers.calls[0]


def test_docker_session_state_roundtrip_preserves_labels() -> None:
    client = DockerSandboxClient(docker_client=cast(object, _FakeDockerClient()))
    labels = {"com.example.owner": "worker-123"}
    state = DockerSandboxSessionState(
        manifest=Manifest(),
        snapshot=NoopSnapshot(id="snapshot"),
        image=DEFAULT_PYTHON_SANDBOX_IMAGE,
        container_id="container",
        labels=labels,
    )

    restored = client.deserialize_session_state(client.serialize_session_state(state))

    assert isinstance(restored, DockerSandboxSessionState)
    assert restored.labels == labels


def test_docker_session_state_without_labels_preserves_old_payloads() -> None:
    client = DockerSandboxClient(docker_client=cast(object, _FakeDockerClient()))
    state = DockerSandboxSessionState(
        manifest=Manifest(),
        snapshot=NoopSnapshot(id="snapshot"),
        image=DEFAULT_PYTHON_SANDBOX_IMAGE,
        container_id="container",
    )
    payload = client.serialize_session_state(state)
    payload.pop("labels", None)

    restored = client.deserialize_session_state(payload)

    assert isinstance(restored, DockerSandboxSessionState)
    assert restored.labels == {}


@pytest.mark.asyncio
async def test_docker_labels_roundtrip_through_run_state() -> None:
    agent = Agent(name="sandbox")
    labels = {"com.example.owner": "worker-123"}
    run_state = RunState(
        context=RunContextWrapper(context={}),
        original_input="resume sandbox",
        starting_agent=agent,
    )
    run_state._sandbox = {
        "backend_id": "docker",
        "current_agent_name": agent.name,
        "session_state": DockerSandboxSessionState(
            manifest=Manifest(),
            snapshot=NoopSnapshot(id="snapshot"),
            image=DEFAULT_PYTHON_SANDBOX_IMAGE,
            container_id="container",
            labels=labels,
        ).model_dump(mode="json"),
    }

    serialized = run_state.to_json()
    restored = await RunState.from_json(agent, serialized)

    assert serialized["$schemaVersion"] == CURRENT_SCHEMA_VERSION
    assert restored._sandbox is not None
    restored_session_state = restored._sandbox["session_state"]
    assert isinstance(restored_session_state, dict)
    assert restored_session_state["labels"] == labels


@pytest.mark.asyncio
async def test_docker_create_persists_configured_labels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    container = _StartedContainer()
    client = DockerSandboxClient(docker_client=cast(object, _FakeDockerClient()))
    labels = {"com.example.owner": "worker-123"}
    forwarded_labels: list[dict[str, str] | None] = []

    async def _fake_create_container(
        image: str,
        *,
        manifest: Manifest | None = None,
        exposed_ports: tuple[int, ...] = (),
        network_mode: str | None = None,
        session_id: uuid.UUID | None = None,
        labels: dict[str, str] | None = None,
    ) -> _StartedContainer:
        _ = (image, manifest, exposed_ports, network_mode, session_id)
        forwarded_labels.append(labels)
        return container

    monkeypatch.setattr(client, "_create_container", _fake_create_container)

    session = await client.create(
        options=DockerSandboxClientOptions(
            image=DEFAULT_PYTHON_SANDBOX_IMAGE,
            labels=labels,
        )
    )

    assert isinstance(session._inner, DockerSandboxSession)
    assert session._inner.state.labels == labels
    assert forwarded_labels == [labels]


@pytest.mark.asyncio
@pytest.mark.parametrize("root", ["/workspace", "/mnt/sibling/../workspace"])
async def test_docker_create_container_mounts_explicit_host_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    root: str,
) -> None:
    host_path = tmp_path / "shared-data"
    host_path.mkdir()
    container = _ResumeContainer(status="created")
    docker_client = _FakeCreateDockerClient(container)
    client = DockerSandboxClient(docker_client=cast(object, docker_client))
    manifest = Manifest(
        root=root,
        extra_path_grants=(
            SandboxPathGrant(
                path="/mnt/shared-data",
                host_path=str(host_path),
                read_only=True,
            ),
        ),
    )

    monkeypatch.setattr(client, "image_exists", lambda _image: True)

    created = await client._create_container(
        DEFAULT_PYTHON_SANDBOX_IMAGE,
        manifest=manifest,
    )

    assert created is container
    mounts = cast(list[dict[str, object]], docker_client.containers.calls[0]["mounts"])
    assert mounts == [
        {
            "Target": "/mnt/shared-data",
            "Source": str(host_path),
            "Type": "bind",
            "ReadOnly": True,
        }
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["create", "resume"])
@pytest.mark.parametrize(
    "storage_mount",
    [
        S3Mount(
            bucket="bucket", mount_strategy=InContainerMountStrategy(pattern=RcloneMountPattern())
        ),
        S3Mount(
            bucket="bucket",
            read_only=False,
            mount_strategy=InContainerMountStrategy(pattern=RcloneMountPattern(mode="nfs")),
        ),
        S3FilesMount(
            file_system_id="fs-1234567890abcdef0",
            mount_strategy=InContainerMountStrategy(pattern=S3FilesMountPattern()),
        ),
    ],
    ids=["read-only-rclone-fuse", "writable-rclone-nfs", "s3-files"],
)
async def test_docker_rejects_in_container_storage_before_side_effects(
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    storage_mount: Mount,
) -> None:
    container = _StartedContainer()
    docker_client = _FakeCreateDockerClient(container)
    client = DockerSandboxClient(docker_client=cast(object, docker_client))
    manifest = Manifest(entries={"nested": Dir(children={"data": storage_mount})})
    if isinstance(storage_mount, S3FilesMount):
        manifest = manifest.with_in_container_mount_broad_credential_exposure_acknowledged(
            "nested/data"
        )
    state = DockerSandboxSessionState(
        manifest=manifest,
        snapshot=NoopSnapshot(id="snapshot"),
        image=DEFAULT_PYTHON_SANDBOX_IMAGE,
        container_id="existing-container",
        workspace_root_ready=True,
    )
    original_session_id = state.session_id

    def unexpected_provider_access(*args: object, **kwargs: object) -> None:
        pytest.fail("unsupported mounts must fail before Docker access or cleanup")

    async def unexpected_environment_resolution(self: Environment) -> dict[str, str]:
        pytest.fail("unsupported mounts must fail before environment resolution")

    monkeypatch.setattr(client, "image_exists", unexpected_provider_access)
    monkeypatch.setattr(client, "get_container", unexpected_provider_access)
    monkeypatch.setattr(client, "_cleanup_failed_create_resources", unexpected_provider_access)
    monkeypatch.setattr(Environment, "resolve", unexpected_environment_resolution)

    with pytest.raises(
        MountConfigError, match="Docker does not support in-container storage mounts"
    ):
        if operation == "create":
            await client.create(
                manifest=manifest,
                options=DockerSandboxClientOptions(image=DEFAULT_PYTHON_SANDBOX_IMAGE),
            )
        else:
            await client.resume(state)

    assert docker_client.containers.calls == []
    assert container.start_calls == 0
    assert state.session_id == original_session_id
    assert state.container_id == "existing-container"
    assert state.workspace_root_ready is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("storage", "explicit_host_path", "read_only"),
    [
        ("none", True, True),
        ("none", True, False),
        ("none", False, True),
        ("docker-volume", True, True),
    ],
    ids=["ordinary-read-only-bind", "writable-bind", "path-only-grant", "external-storage"],
)
async def test_docker_create_preserves_compatible_host_grants_and_storage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    storage: str,
    explicit_host_path: bool,
    read_only: bool,
) -> None:
    container = _StartedContainer()
    docker_client = _FakeCreateDockerClient(container)
    client = DockerSandboxClient(docker_client=cast(object, docker_client))
    manifest = Manifest(
        extra_path_grants=(
            SandboxPathGrant(
                path="/mnt/shared-data",
                host_path=str(tmp_path) if explicit_host_path else None,
                read_only=read_only,
            ),
        ),
    )
    if storage == "docker-volume":
        manifest.entries["data"] = S3Mount(
            bucket="bucket",
            mount_strategy=DockerVolumeMountStrategy(driver="rclone"),
        )
    monkeypatch.setattr(client, "image_exists", lambda _image: True)

    session = await client.create(
        manifest=manifest,
        options=DockerSandboxClientOptions(image=DEFAULT_PYTHON_SANDBOX_IMAGE),
    )

    assert isinstance(session._inner, DockerSandboxSession)
    assert container.start_calls == 1
    kwargs = docker_client.containers.calls[0]
    mounts = cast(list[dict[str, object]], kwargs.get("mounts", []))
    binds = [mount for mount in mounts if mount["Type"] == "bind"]
    assert binds == (
        [
            {
                "Target": "/mnt/shared-data",
                "Source": str(tmp_path),
                "Type": "bind",
                "ReadOnly": read_only,
            }
        ]
        if explicit_host_path
        else []
    )
    assert not {"cap_add", "devices", "privileged", "security_opt"} & kwargs.keys()
    assert any(mount["Type"] == "volume" for mount in mounts) == (storage == "docker-volume")


@pytest.mark.asyncio
async def test_docker_create_container_keeps_path_only_grant_unmounted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    container = _ResumeContainer(status="created")
    docker_client = _FakeCreateDockerClient(container)
    client = DockerSandboxClient(docker_client=cast(object, docker_client))
    manifest = Manifest(extra_path_grants=(SandboxPathGrant(path="/tmp", read_only=True),))

    monkeypatch.setattr(client, "image_exists", lambda _image: True)

    await client._create_container(
        DEFAULT_PYTHON_SANDBOX_IMAGE,
        manifest=manifest,
    )

    assert "mounts" not in docker_client.containers.calls[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit_first", [False, True])
async def test_docker_rejects_duplicate_target_shared_by_split_and_path_only_grants(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    explicit_first: bool,
) -> None:
    path_only = SandboxPathGrant(path="/mnt/shared-data")
    explicit = SandboxPathGrant(
        path="/mnt/shared-data",
        host_path=str(tmp_path),
    )
    grants = (explicit, path_only) if explicit_first else (path_only, explicit)
    client = DockerSandboxClient(docker_client=cast(object, _FakeDockerClient()))
    image_lookups = 0

    def _image_exists(_image: str) -> bool:
        nonlocal image_lookups
        image_lookups += 1
        return True

    monkeypatch.setattr(client, "image_exists", _image_exists)

    with pytest.raises(ValueError, match="duplicate Docker sandbox path grant target"):
        await client._create_container(
            DEFAULT_PYTHON_SANDBOX_IMAGE,
            manifest=Manifest(extra_path_grants=grants),
        )

    assert image_lookups == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("root", "target"),
    [
        ("/workspace", "/workspace/shared-data"),
        ("/workspace/project", "/workspace"),
        ("/mnt/sibling/..", "/mnt/shared-data"),
        ("/mnt/sibling/../shared-data", "/mnt/shared-data"),
        ("/outside/../workspace/project", "/workspace"),
        ("/mnt/sibling/..", PureWindowsPath("/mnt/shared-data")),
        ("//mnt/sibling/..", "/mnt/shared-data"),
        ("/mnt/sibling/..", "//mnt/shared-data"),
        ("//mnt/sibling/../shared-data", "/mnt/shared-data"),
        ("/outside/../mnt/shared-data/project", "//mnt/shared-data"),
    ],
    ids=[
        "target-inside-workspace",
        "target-contains-workspace",
        "normalized-root-contains-target",
        "normalized-root-equals-target",
        "target-contains-normalized-root",
        "windows-path-target",
        "double-slash-root",
        "double-slash-target",
        "double-slash-root-equals-target",
        "double-slash-target-contains-root",
    ],
)
async def test_docker_rejects_host_path_target_overlapping_workspace_before_image_lookup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    root: str,
    target: str | PureWindowsPath,
) -> None:
    client = DockerSandboxClient(docker_client=cast(object, _FakeDockerClient()))
    image_lookups = 0

    def _image_exists(_image: str) -> bool:
        nonlocal image_lookups
        image_lookups += 1
        return True

    monkeypatch.setattr(client, "image_exists", _image_exists)

    with pytest.raises(
        ValueError,
        match="host_path target must be outside the workspace root",
    ):
        await client.create(
            options=DockerSandboxClientOptions(image=DEFAULT_PYTHON_SANDBOX_IMAGE),
            manifest=Manifest(
                root=root,
                extra_path_grants=(
                    SandboxPathGrant(
                        path=cast(str, target),
                        host_path=str(tmp_path),
                    ),
                ),
            ),
        )

    assert image_lookups == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["create", "resume"])
@pytest.mark.parametrize("host_grant", [False, True])
async def test_docker_path_grant_validation_does_not_probe_host_workspace_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    host_grant: bool,
) -> None:
    client = DockerSandboxClient(docker_client=cast(object, _FakeDockerClient()))
    manifest = Manifest(
        root="//container-only/sibling/../workspace",
        extra_path_grants=(
            (SandboxPathGrant(path="/mnt/shared-data", host_path=str(tmp_path)),)
            if host_grant
            else ()
        ),
    )
    state = DockerSandboxSessionState(
        manifest=manifest,
        snapshot=NoopSnapshot(id="snapshot"),
        image=DEFAULT_PYTHON_SANDBOX_IMAGE,
        container_id="container",
    )

    def unexpected_exists(path: Path) -> bool:
        pytest.fail("Docker path comparison must not probe the host filesystem")

    def provider_lookup(_container_id: str) -> None:
        raise RuntimeError("provider reached")

    async def provider_create(*args: object, **kwargs: object) -> None:
        raise RuntimeError("provider reached")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "exists", unexpected_exists)
        patch.setattr(client, "get_container", provider_lookup)
        patch.setattr(client, "_create_container", provider_create)
        with pytest.raises(RuntimeError, match="provider reached"):
            if operation == "create":
                await client.create(
                    manifest=manifest,
                    options=DockerSandboxClientOptions(image=DEFAULT_PYTHON_SANDBOX_IMAGE),
                )
            else:
                await client.resume(state)


@pytest.mark.asyncio
async def test_docker_create_container_mounts_s3_with_volume_driver_ignoring_mount_pattern(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    container = _ResumeContainer(status="created")
    docker_client = _FakeCreateDockerClient(container)
    client = DockerSandboxClient(docker_client=cast(object, docker_client))
    session_id = uuid.UUID("12345678-1234-5678-1234-567812345678")
    manifest = Manifest(
        entries={
            "data": S3Mount(
                bucket="bucket",
                access_key_id="key-id",
                secret_access_key="secret",
                read_only=False,
                prefix="logs/",
                region="us-west-2",
                endpoint_url="https://s3.example.test",
                mount_strategy=DockerVolumeMountStrategy(
                    driver="mountpoint",
                    driver_options={"allow_other": "true"},
                ),
            )
        }
    )

    monkeypatch.setattr(client, "image_exists", lambda _image: True)

    created = await client._create_container(
        DEFAULT_PYTHON_SANDBOX_IMAGE,
        manifest=manifest,
        session_id=session_id,
    )

    assert created is container
    assert docker_client.containers.calls == [
        {
            "init": True,
            "entrypoint": ["tail"],
            "image": DEFAULT_PYTHON_SANDBOX_IMAGE,
            "detach": True,
            "command": ["-f", "/dev/null"],
            "environment": {},
            "mounts": [
                {
                    "Target": "/workspace/data",
                    "Source": (
                        "sandbox_12345678123456781234567812345678_ac6cdb3eb035_workspace_data"
                    ),
                    "Type": "volume",
                    "ReadOnly": False,
                    "VolumeOptions": {
                        "DriverConfig": {
                            "Name": "mountpoint",
                            "Options": {
                                "bucket": "bucket",
                                "access_key_id": "key-id",
                                "secret_access_key": "secret",
                                "endpoint_url": "https://s3.example.test",
                                "region": "us-west-2",
                                "prefix": "logs/",
                                "allow_other": "true",
                            },
                        }
                    },
                }
            ],
        }
    ]


@pytest.mark.asyncio
async def test_docker_create_container_mounts_s3_with_rclone_driver(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    container = _ResumeContainer(status="created")
    docker_client = _FakeCreateDockerClient(container)
    client = DockerSandboxClient(docker_client=cast(object, docker_client))
    session_id = uuid.UUID("12345678-1234-5678-1234-567812345678")
    manifest = Manifest(
        entries={
            "data": S3Mount(
                bucket="bucket",
                access_key_id="key-id",
                secret_access_key="secret",
                mount_strategy=DockerVolumeMountStrategy(driver="rclone"),
            )
        }
    )

    monkeypatch.setattr(client, "image_exists", lambda _image: True)

    created = await client._create_container(
        DEFAULT_PYTHON_SANDBOX_IMAGE,
        manifest=manifest,
        session_id=session_id,
    )

    assert created is container
    assert docker_client.containers.calls == [
        {
            "init": True,
            "entrypoint": ["tail"],
            "image": DEFAULT_PYTHON_SANDBOX_IMAGE,
            "detach": True,
            "command": ["-f", "/dev/null"],
            "environment": {},
            "mounts": [
                {
                    "Target": "/workspace/data",
                    "Source": (
                        "sandbox_12345678123456781234567812345678_ac6cdb3eb035_workspace_data"
                    ),
                    "Type": "volume",
                    "ReadOnly": True,
                    "VolumeOptions": {
                        "DriverConfig": {
                            "Name": "rclone",
                            "Options": {
                                "type": "s3",
                                "s3-provider": "AWS",
                                "path": "bucket",
                                "s3-access-key-id": "key-id",
                                "s3-secret-access-key": "secret",
                            },
                        }
                    },
                }
            ],
        }
    ]


@pytest.mark.asyncio
async def test_docker_create_container_mounts_gcs_with_rclone_driver(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    container = _ResumeContainer(status="created")
    docker_client = _FakeCreateDockerClient(container)
    client = DockerSandboxClient(docker_client=cast(object, docker_client))
    manifest = Manifest(
        entries={
            "data": GCSMount(
                bucket="bucket",
                mount_strategy=DockerVolumeMountStrategy(driver="rclone"),
                service_account_file="/data/config/gcs.json",
            )
        }
    )

    monkeypatch.setattr(client, "image_exists", lambda _image: True)

    created = await client._create_container(DEFAULT_PYTHON_SANDBOX_IMAGE, manifest=manifest)

    assert created is container
    assert docker_client.containers.calls == [
        {
            "init": True,
            "entrypoint": ["tail"],
            "image": DEFAULT_PYTHON_SANDBOX_IMAGE,
            "detach": True,
            "command": ["-f", "/dev/null"],
            "environment": {},
            "mounts": [
                {
                    "Target": "/workspace/data",
                    "Source": "sandbox_ac6cdb3eb035_workspace_data",
                    "Type": "volume",
                    "ReadOnly": True,
                    "VolumeOptions": {
                        "DriverConfig": {
                            "Name": "rclone",
                            "Options": {
                                "type": "google cloud storage",
                                "path": "bucket",
                                "gcs-service-account-file": "/data/config/gcs.json",
                            },
                        }
                    },
                }
            ],
        }
    ]


@pytest.mark.asyncio
async def test_docker_create_container_mounts_gcs_hmac_with_rclone_s3_compat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    container = _ResumeContainer(status="created")
    docker_client = _FakeCreateDockerClient(container)
    client = DockerSandboxClient(docker_client=cast(object, docker_client))
    manifest = Manifest(
        entries={
            "data": GCSMount(
                bucket="bucket",
                access_id="access-id",
                secret_access_key="secret-key",
                prefix="prefix/",
                region="auto",
                mount_strategy=DockerVolumeMountStrategy(driver="rclone"),
                read_only=False,
            )
        }
    )

    monkeypatch.setattr(client, "image_exists", lambda _image: True)

    created = await client._create_container(DEFAULT_PYTHON_SANDBOX_IMAGE, manifest=manifest)

    assert created is container
    assert docker_client.containers.calls == [
        {
            "init": True,
            "entrypoint": ["tail"],
            "image": DEFAULT_PYTHON_SANDBOX_IMAGE,
            "detach": True,
            "command": ["-f", "/dev/null"],
            "environment": {},
            "mounts": [
                {
                    "Target": "/workspace/data",
                    "Source": "sandbox_ac6cdb3eb035_workspace_data",
                    "Type": "volume",
                    "ReadOnly": False,
                    "VolumeOptions": {
                        "DriverConfig": {
                            "Name": "rclone",
                            "Options": {
                                "type": "s3",
                                "path": "bucket/prefix/",
                                "s3-provider": "GCS",
                                "s3-access-key-id": "access-id",
                                "s3-secret-access-key": "secret-key",
                                "s3-endpoint": "https://storage.googleapis.com",
                                "s3-region": "auto",
                            },
                        }
                    },
                }
            ],
        }
    ]


@pytest.mark.asyncio
async def test_docker_create_container_mounts_azure_with_rclone_driver(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    container = _ResumeContainer(status="created")
    docker_client = _FakeCreateDockerClient(container)
    client = DockerSandboxClient(docker_client=cast(object, docker_client))
    manifest = Manifest(
        entries={
            "data": AzureBlobMount(
                account="acct",
                container="container",
                endpoint="https://blob.example.test",
                identity_client_id="client-id",
                account_key="account-key",
                mount_strategy=DockerVolumeMountStrategy(driver="rclone"),
            )
        }
    )

    monkeypatch.setattr(client, "image_exists", lambda _image: True)

    created = await client._create_container(DEFAULT_PYTHON_SANDBOX_IMAGE, manifest=manifest)

    assert created is container
    assert docker_client.containers.calls == [
        {
            "init": True,
            "entrypoint": ["tail"],
            "image": DEFAULT_PYTHON_SANDBOX_IMAGE,
            "detach": True,
            "command": ["-f", "/dev/null"],
            "environment": {},
            "mounts": [
                {
                    "Target": "/workspace/data",
                    "Source": "sandbox_ac6cdb3eb035_workspace_data",
                    "Type": "volume",
                    "ReadOnly": True,
                    "VolumeOptions": {
                        "DriverConfig": {
                            "Name": "rclone",
                            "Options": {
                                "type": "azureblob",
                                "path": "container",
                                "azureblob-account": "acct",
                                "azureblob-endpoint": "https://blob.example.test",
                                "azureblob-msi-client-id": "client-id",
                                "azureblob-key": "account-key",
                            },
                        }
                    },
                }
            ],
        }
    ]


@pytest.mark.asyncio
async def test_docker_create_container_mounts_box_with_rclone_driver(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    container = _ResumeContainer(status="created")
    docker_client = _FakeCreateDockerClient(container)
    client = DockerSandboxClient(docker_client=cast(object, docker_client))
    manifest = Manifest(
        entries={
            "data": BoxMount(
                path="/Shared/Finance",
                client_id="client-id",
                client_secret="client-secret",
                access_token="access-token",
                root_folder_id="12345",
                impersonate="user-42",
                mount_strategy=DockerVolumeMountStrategy(driver="rclone"),
                read_only=False,
            )
        }
    )

    monkeypatch.setattr(client, "image_exists", lambda _image: True)

    created = await client._create_container(DEFAULT_PYTHON_SANDBOX_IMAGE, manifest=manifest)

    assert created is container
    assert docker_client.containers.calls == [
        {
            "init": True,
            "entrypoint": ["tail"],
            "image": DEFAULT_PYTHON_SANDBOX_IMAGE,
            "detach": True,
            "command": ["-f", "/dev/null"],
            "environment": {},
            "mounts": [
                {
                    "Target": "/workspace/data",
                    "Source": "sandbox_ac6cdb3eb035_workspace_data",
                    "Type": "volume",
                    "ReadOnly": False,
                    "VolumeOptions": {
                        "DriverConfig": {
                            "Name": "rclone",
                            "Options": {
                                "type": "box",
                                "path": "Shared/Finance",
                                "box-client-id": "client-id",
                                "box-client-secret": "client-secret",
                                "box-access-token": "access-token",
                                "box-root-folder-id": "12345",
                                "box-impersonate": "user-42",
                            },
                        }
                    },
                }
            ],
        }
    ]


@pytest.mark.asyncio
async def test_docker_delete_removes_generated_docker_volumes() -> None:
    session_id = uuid.UUID("12345678-1234-5678-1234-567812345678")
    manifest = Manifest(
        entries={
            "data": S3Mount(
                bucket="bucket",
                mount_strategy=DockerVolumeMountStrategy(driver="rclone"),
            ),
            "in-container": S3Mount(
                bucket="bucket",
                mount_strategy=InContainerMountStrategy(pattern=RcloneMountPattern()),
            ),
        }
    )
    expected_volume_name = "sandbox_12345678123456781234567812345678_ac6cdb3eb035_workspace_data"
    container = _DeleteContainer()
    volume = _DeleteVolume()
    docker_client = _DeleteDockerClient(
        container=container,
        volumes={expected_volume_name: volume},
    )
    client = DockerSandboxClient(docker_client=cast(object, docker_client))
    inner = DockerSandboxSession(
        docker_client=cast(object, docker_client),
        container=container,
        state=DockerSandboxSessionState(
            manifest=manifest,
            snapshot=NoopSnapshot(id="snapshot"),
            image=DEFAULT_PYTHON_SANDBOX_IMAGE,
            container_id="container",
            session_id=session_id,
        ),
    )
    session = client._wrap_session(inner, instrumentation=client._instrumentation)

    deleted = await client.delete(session)

    assert deleted is session
    assert docker_client.containers.get_calls == ["container"]
    assert container.remove_calls == [{}]
    assert docker_client.volumes.get_calls == [expected_volume_name]
    assert volume.remove_calls == 1


@pytest.mark.asyncio
async def test_docker_direct_persist_redacts_protected_mount_provider_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sentinel = "direct-docker-persist-secret"
    source_error = docker.errors.APIError(f"provider echoed {sentinel}")
    source_args = source_error.args
    manifest = Manifest(
        entries={
            "data": S3Mount(
                bucket="bucket",
                access_key_id="access-key",
                secret_access_key=sentinel,
                mount_strategy=DockerVolumeMountStrategy(driver="rclone"),
            )
        }
    )
    container = _DeleteContainer()
    docker_client = _DeleteDockerClient(container=container, volumes={})
    session = DockerSandboxSession(
        docker_client=cast(object, docker_client),
        container=container,
        state=DockerSandboxSessionState(
            manifest=manifest,
            snapshot=NoopSnapshot(id="snapshot"),
            image=DEFAULT_PYTHON_SANDBOX_IMAGE,
            container_id="container",
        ),
    )

    async def fail_stage_workspace_copy(**_kwargs: object) -> tuple[Path, Path]:
        raise source_error

    monkeypatch.setattr(session, "_stage_workspace_copy", fail_stage_workspace_copy)

    with pytest.raises(
        WorkspaceArchiveReadError, match="protected mount configuration"
    ) as exc_info:
        await session.persist_workspace()

    assert exc_info.value.error_code is ErrorCode.WORKSPACE_ARCHIVE_READ_ERROR
    assert exc_info.value.context == {}
    assert sentinel not in str(exc_info.value)
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None
    assert source_error.args == source_args
    # The provider failure is a cause of the caught SDK error and remains untouched.
    assert source_error.__traceback__ is not None


@pytest.mark.asyncio
async def test_docker_delete_redacts_first_failure_and_settles_all_volumes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_id = uuid.UUID("12345678-1234-5678-1234-567812345678")
    sentinel = "delete-boundary-secret"
    source_error = RuntimeError(f"shutdown echoed {sentinel}")
    source_args = source_error.args
    secondary_error = RuntimeError("secondary container removal failed")
    manifest = Manifest(
        entries={
            "left": S3Mount(
                bucket="left-bucket",
                access_key_id="access-key",
                secret_access_key=sentinel,
                mount_strategy=DockerVolumeMountStrategy(driver="rclone"),
            ),
            "middle": S3Mount(
                bucket="middle-bucket",
                mount_strategy=DockerVolumeMountStrategy(driver="rclone"),
            ),
            "right": S3Mount(
                bucket="right-bucket",
                mount_strategy=DockerVolumeMountStrategy(driver="rclone"),
            ),
        }
    )
    volume_names = docker_sandbox._docker_volume_names_for_manifest(  # noqa: SLF001
        manifest,
        session_id=session_id,
    )
    first_volume = _FailingDeleteVolume(RuntimeError("secondary volume removal failed"))
    second_volume = _DeleteVolume()
    third_volume = _DeleteVolume()
    container = _FailingDeleteContainer(secondary_error)
    docker_client = _DeleteDockerClient(
        container=container,
        volumes=dict(
            zip(
                volume_names,
                (first_volume, second_volume, third_volume),
                strict=True,
            )
        ),
    )
    client = DockerSandboxClient(docker_client=cast(object, docker_client))
    inner = DockerSandboxSession(
        docker_client=cast(object, docker_client),
        container=container,
        state=DockerSandboxSessionState(
            manifest=manifest,
            snapshot=NoopSnapshot(id="snapshot"),
            image=DEFAULT_PYTHON_SANDBOX_IMAGE,
            container_id="container",
            session_id=session_id,
        ),
    )
    session = client._wrap_session(inner, instrumentation=client._instrumentation)

    async def fail_shutdown() -> None:
        raise source_error

    monkeypatch.setattr(inner, "shutdown", fail_shutdown)

    with pytest.raises(RuntimeError, match="protected mount configuration") as exc_info:
        await client.delete(session)

    assert sentinel not in str(exc_info.value)
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None
    assert source_error.args == source_args
    assert source_error.__traceback__ is None
    assert secondary_error.args == ("secondary container removal failed",)
    assert container.remove_calls == [{}]
    assert first_volume.remove_calls == 1
    assert second_volume.remove_calls == 1
    assert third_volume.remove_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "lookup_error",
    [
        docker.errors.NotFound("container not found"),
        RuntimeError("container lookup failed"),
    ],
)
async def test_docker_delete_runs_shutdown_and_volume_cleanup_after_lookup_failure(
    monkeypatch: pytest.MonkeyPatch,
    lookup_error: BaseException,
) -> None:
    session_id = uuid.UUID("12345678-1234-5678-1234-567812345678")
    manifest = Manifest(
        entries={
            "data": S3Mount(
                bucket="bucket",
                mount_strategy=DockerVolumeMountStrategy(driver="rclone"),
            )
        }
    )
    volume_names = docker_sandbox._docker_volume_names_for_manifest(  # noqa: SLF001
        manifest,
        session_id=session_id,
    )
    volume = _DeleteVolume()
    container = _DeleteContainer()
    docker_client = _DeleteDockerClient(
        container=container,
        volumes={volume_names[0]: volume},
    )
    failing_containers = _FailingDeleteContainerCollection(lookup_error)
    docker_client.containers = failing_containers  # type: ignore[assignment]
    client = DockerSandboxClient(docker_client=cast(object, docker_client))
    inner = DockerSandboxSession(
        docker_client=cast(object, docker_client),
        container=container,
        state=DockerSandboxSessionState(
            manifest=manifest,
            snapshot=NoopSnapshot(id="snapshot"),
            image=DEFAULT_PYTHON_SANDBOX_IMAGE,
            container_id="container",
            session_id=session_id,
        ),
    )
    session = client._wrap_session(inner, instrumentation=client._instrumentation)
    shutdown_calls = 0

    async def record_shutdown() -> None:
        nonlocal shutdown_calls
        shutdown_calls += 1

    monkeypatch.setattr(inner, "shutdown", record_shutdown)

    if isinstance(lookup_error, docker.errors.NotFound):
        assert await client.delete(session) is session
    else:
        with pytest.raises(RuntimeError, match="container lookup failed"):
            await client.delete(session)

    assert shutdown_calls == 1
    assert failing_containers.get_calls == ["container"]
    assert docker_client.volumes.get_calls == list(volume_names)
    assert volume.remove_calls == 1


@pytest.mark.asyncio
async def test_docker_create_cleans_generated_volumes_after_start_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_id = uuid.UUID("12345678-1234-5678-1234-567812345678")
    manifest = Manifest(
        entries={
            "data": S3Mount(
                bucket="bucket",
                access_key_id="access-key",
                secret_access_key="secret-key",
                mount_strategy=DockerVolumeMountStrategy(
                    driver="rclone",
                    driver_options={"s3-secret-access-key": "driver-secret"},
                ),
            )
        }
    )
    expected_volume_name = "sandbox_12345678123456781234567812345678_ac6cdb3eb035_workspace_data"
    container = _FailedStartContainer()
    volume = _DeleteVolume()
    docker_client = _DeleteDockerClient(
        container=container,
        volumes={expected_volume_name: volume},
    )
    client = DockerSandboxClient(docker_client=cast(object, docker_client))

    async def create_container(*args: object, **kwargs: object) -> _FailedStartContainer:
        _ = (args, kwargs)
        return container

    monkeypatch.setattr(uuid, "uuid4", lambda: session_id)
    monkeypatch.setattr(client, "_create_container", create_container)

    with pytest.raises(RuntimeError, match="protected mount configuration"):
        await client.create(
            manifest=manifest,
            options=DockerSandboxClientOptions(image=DEFAULT_PYTHON_SANDBOX_IMAGE),
        )

    assert container.remove_calls == [{"force": True}]
    assert docker_client.volumes.get_calls == [expected_volume_name]
    assert volume.remove_calls == 1


@pytest.mark.asyncio
async def test_docker_create_cleans_generated_volumes_when_container_acquisition_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_id = uuid.UUID("12345678-1234-5678-1234-567812345678")
    manifest = Manifest(
        entries={
            "data": S3Mount(
                bucket="bucket",
                access_key_id="access-key",
                secret_access_key="secret-key",
                mount_strategy=DockerVolumeMountStrategy(driver="rclone"),
            )
        }
    )
    expected_volume_name = "sandbox_12345678123456781234567812345678_ac6cdb3eb035_workspace_data"
    volume = _DeleteVolume()
    docker_client = _MissingDeleteDockerClient(volumes={expected_volume_name: volume})
    client = DockerSandboxClient(docker_client=cast(object, docker_client))

    async def create_container(*args: object, **kwargs: object) -> object:
        _ = (args, kwargs)
        raise RuntimeError("container acquisition failed with secret-key")

    monkeypatch.setattr(uuid, "uuid4", lambda: session_id)
    monkeypatch.setattr(client, "_create_container", create_container)

    with pytest.raises(RuntimeError, match="protected mount configuration"):
        await client.create(
            manifest=manifest,
            options=DockerSandboxClientOptions(image=DEFAULT_PYTHON_SANDBOX_IMAGE),
        )

    assert docker_client.volumes.get_calls == [expected_volume_name]
    assert volume.remove_calls == 1


@pytest.mark.asyncio
async def test_docker_create_cleans_resources_after_post_start_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_id = uuid.UUID("12345678-1234-5678-1234-567812345678")
    manifest = Manifest(
        entries={
            "data": S3Mount(
                bucket="bucket",
                access_key_id="access-key",
                secret_access_key="secret-key",
                mount_strategy=DockerVolumeMountStrategy(driver="rclone"),
            )
        }
    )
    expected_volume_name = "sandbox_12345678123456781234567812345678_ac6cdb3eb035_workspace_data"
    container = _StartedContainer()
    volume = _DeleteVolume()
    docker_client = _DeleteDockerClient(
        container=container,
        volumes={expected_volume_name: volume},
    )
    client = DockerSandboxClient(docker_client=cast(object, docker_client))

    async def create_container(*args: object, **kwargs: object) -> _StartedContainer:
        _ = (args, kwargs)
        return container

    def fail_snapshot_resolution(*args: object, **kwargs: object) -> object:
        _ = (args, kwargs)
        raise RuntimeError("snapshot resolution failed with secret-key")

    monkeypatch.setattr(uuid, "uuid4", lambda: session_id)
    monkeypatch.setattr(client, "_create_container", create_container)
    monkeypatch.setattr(docker_sandbox, "resolve_snapshot", fail_snapshot_resolution)

    with pytest.raises(RuntimeError, match="protected mount configuration"):
        await client.create(
            manifest=manifest,
            options=DockerSandboxClientOptions(image=DEFAULT_PYTHON_SANDBOX_IMAGE),
        )

    assert container.start_calls == 1
    assert container.remove_calls == [{"force": True}]
    assert docker_client.volumes.get_calls == [expected_volume_name]
    assert volume.remove_calls == 1


@pytest.mark.asyncio
async def test_docker_resume_uses_fresh_volume_identity_and_cleans_partial_replacement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_id = uuid.UUID("12345678-1234-5678-1234-567812345678")
    replacement_session_id = uuid.UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
    manifest = Manifest(
        entries={
            "data": S3Mount(
                bucket="bucket",
                access_key_id="access-key",
                secret_access_key="secret-key",
                mount_strategy=DockerVolumeMountStrategy(driver="rclone"),
            )
        }
    )
    expected_volume_name = "sandbox_12345678123456781234567812345678_ac6cdb3eb035_workspace_data"
    replacement_volume_name = "sandbox_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa_ac6cdb3eb035_workspace_data"
    stale_volume = _DeleteVolume()
    partial_replacement_volume = _DeleteVolume()
    docker_client = _MissingDeleteDockerClient(volumes={expected_volume_name: stale_volume})
    client = DockerSandboxClient(docker_client=cast(object, docker_client))
    persisted_state = DockerSandboxSessionState(
        session_id=session_id,
        manifest=manifest,
        snapshot=NoopSnapshot(id="snapshot"),
        image=DEFAULT_PYTHON_SANDBOX_IMAGE,
        container_id="missing-container",
        workspace_root_ready=True,
    )
    payload = client.serialize_session_state(persisted_state)
    payload["session_id"] = str(session_id)
    state = cast(
        DockerSandboxSessionState,
        client.deserialize_session_state(payload).rebind_persisted_mount_authority(
            manifest,
            provider_backend_id="docker",
        ),
    )

    async def create_container(
        *args: object, session_id: uuid.UUID | None = None, **kwargs: object
    ) -> object:
        _ = (args, kwargs)
        assert session_id == replacement_session_id
        assert stale_volume.remove_calls == 0
        docker_client.volumes.set(replacement_volume_name, partial_replacement_volume)
        raise RuntimeError("replacement acquisition failed with secret-key")

    monkeypatch.setattr(uuid, "uuid4", lambda: replacement_session_id)
    monkeypatch.setattr(client, "_create_container", create_container)

    with pytest.raises(RuntimeError, match="protected mount configuration"):
        await client.resume(state)

    assert state.container_id == ""
    assert state.session_id == session_id
    assert state.workspace_root_ready is False
    assert docker_client.volumes.get_calls == [replacement_volume_name]
    assert stale_volume.remove_calls == 0
    assert partial_replacement_volume.remove_calls == 1
    assert docker_client.volumes._volumes == {expected_volume_name: stale_volume}


@pytest.mark.asyncio
async def test_docker_resume_applies_current_authority_with_fresh_volume_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_id = uuid.UUID("12345678-1234-5678-1234-567812345678")
    replacement_session_id = uuid.UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
    manifest = Manifest(
        entries={
            "data": S3Mount(
                bucket="bucket",
                access_key_id="current-access-key",
                secret_access_key="current-secret-key",
                mount_strategy=DockerVolumeMountStrategy(driver="rclone"),
            )
        }
    )
    expected_volume_name = "sandbox_12345678123456781234567812345678_ac6cdb3eb035_workspace_data"
    replacement_volume_name = "sandbox_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa_ac6cdb3eb035_workspace_data"
    stale_volume = _DeleteVolume()
    docker_client = _MissingDeleteDockerClient(volumes={expected_volume_name: stale_volume})
    client = DockerSandboxClient(docker_client=cast(object, docker_client))
    persisted_state = DockerSandboxSessionState(
        session_id=session_id,
        manifest=Manifest(
            entries={
                "data": S3Mount(
                    bucket="bucket",
                    access_key_id="previous-access-key",
                    secret_access_key="previous-secret-key",
                    mount_strategy=DockerVolumeMountStrategy(driver="rclone"),
                )
            }
        ),
        snapshot=NoopSnapshot(id="snapshot"),
        image=DEFAULT_PYTHON_SANDBOX_IMAGE,
        container_id="missing-container",
    )
    restored_state = client.deserialize_session_state(
        client.serialize_session_state(persisted_state)
    )
    state = cast(
        DockerSandboxSessionState,
        restored_state.rebind_persisted_mount_authority(
            manifest,
            provider_backend_id="docker",
        ),
    )
    replacement = _StartedContainer()
    replacement_volume = _DeleteVolume()

    async def create_container(
        image: str,
        *,
        manifest: Manifest | None = None,
        exposed_ports: tuple[int, ...] = (),
        network_mode: str | None = None,
        session_id: uuid.UUID | None = None,
        labels: dict[str, str] | None = None,
    ) -> _StartedContainer:
        _ = (image, exposed_ports, labels)
        assert network_mode is None
        assert session_id == replacement_session_id
        assert stale_volume.remove_calls == 0
        assert manifest is state.manifest
        assert manifest is not None
        current_mount = manifest.entries["data"]
        assert isinstance(current_mount, S3Mount)
        assert current_mount.access_key_id == "current-access-key"
        assert current_mount.secret_access_key == "current-secret-key"
        docker_client.volumes.set(replacement_volume_name, replacement_volume)
        return replacement

    monkeypatch.setattr(uuid, "uuid4", lambda: replacement_session_id)
    monkeypatch.setattr(client, "_create_container", create_container)

    resumed = await client.resume(state)

    assert isinstance(resumed._inner, DockerSandboxSession)
    assert state.session_id == replacement_session_id
    assert docker_client.volumes.get_calls == []
    assert stale_volume.remove_calls == 0
    assert docker_client.volumes._volumes == {
        expected_volume_name: stale_volume,
        replacement_volume_name: replacement_volume,
    }


@pytest.mark.asyncio
async def test_docker_resume_does_not_remove_persisted_volume_selected_by_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_id = uuid.UUID("12345678-1234-5678-1234-567812345678")
    replacement_session_id = uuid.UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
    manifest = Manifest(
        entries={
            "data": S3Mount(
                bucket="bucket",
                access_key_id="access-key",
                secret_access_key="secret-key",
                mount_strategy=DockerVolumeMountStrategy(driver="rclone"),
            )
        }
    )
    expected_volume_name = "sandbox_12345678123456781234567812345678_ac6cdb3eb035_workspace_data"
    stale_volume = _FailingDeleteVolume(AssertionError("persisted volume must not be removed"))
    docker_client = _MissingDeleteDockerClient(volumes={expected_volume_name: stale_volume})
    client = DockerSandboxClient(docker_client=cast(object, docker_client))
    state = DockerSandboxSessionState(
        session_id=session_id,
        manifest=manifest,
        snapshot=NoopSnapshot(id="snapshot"),
        image=DEFAULT_PYTHON_SANDBOX_IMAGE,
        container_id="missing-container",
        workspace_root_ready=True,
    )
    replacement = _StartedContainer()

    async def create_container(
        *args: object, session_id: uuid.UUID | None = None, **kwargs: object
    ) -> object:
        _ = (args, kwargs)
        assert session_id == replacement_session_id
        return replacement

    monkeypatch.setattr(uuid, "uuid4", lambda: replacement_session_id)
    monkeypatch.setattr(client, "_create_container", create_container)

    resumed = await client.resume(state)

    assert isinstance(resumed._inner, DockerSandboxSession)
    assert state.container_id == replacement.id
    assert state.session_id == replacement_session_id
    assert state.workspace_root_ready is False
    assert docker_client.volumes.get_calls == []
    assert stale_volume.remove_calls == 0
    assert docker_client.volumes._volumes == {expected_volume_name: stale_volume}


@pytest.mark.asyncio
async def test_docker_resume_preserves_direct_credentialless_volume_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_id = uuid.UUID("12345678-1234-5678-1234-567812345678")
    manifest = Manifest(
        entries={
            "data": S3Mount(
                bucket="bucket",
                mount_strategy=DockerVolumeMountStrategy(driver="rclone"),
            )
        }
    )
    expected_volume_name = "sandbox_12345678123456781234567812345678_ac6cdb3eb035_workspace_data"
    existing_volume = _DeleteVolume()
    docker_client = _MissingDeleteDockerClient(volumes={expected_volume_name: existing_volume})
    client = DockerSandboxClient(docker_client=cast(object, docker_client))
    state = DockerSandboxSessionState(
        session_id=session_id,
        manifest=manifest,
        snapshot=NoopSnapshot(id="snapshot"),
        image=DEFAULT_PYTHON_SANDBOX_IMAGE,
        container_id="missing-container",
    )
    replacement = _StartedContainer()

    async def create_container(
        *args: object, session_id: uuid.UUID | None = None, **kwargs: object
    ) -> _StartedContainer:
        _ = (args, kwargs)
        assert session_id == state.session_id
        return replacement

    monkeypatch.setattr(client, "_create_container", create_container)

    resumed = await client.resume(state)

    assert isinstance(resumed._inner, DockerSandboxSession)
    assert state.session_id == session_id
    assert docker_client.volumes.get_calls == []
    assert existing_volume.remove_calls == 0
    assert docker_client.volumes._volumes == {expected_volume_name: existing_volume}


@pytest.mark.asyncio
async def test_docker_resume_cancellation_cleans_partial_volume_before_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_id = uuid.UUID("12345678-1234-5678-1234-567812345678")
    first_replacement_id = uuid.UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
    second_replacement_id = uuid.UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
    manifest = Manifest(
        entries={
            "data": S3Mount(
                bucket="bucket",
                access_key_id="access-key",
                secret_access_key="secret-key",
                mount_strategy=DockerVolumeMountStrategy(driver="rclone"),
            )
        }
    )
    expected_volume_name = "sandbox_12345678123456781234567812345678_ac6cdb3eb035_workspace_data"
    first_volume_name = "sandbox_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa_ac6cdb3eb035_workspace_data"
    second_volume_name = "sandbox_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb_ac6cdb3eb035_workspace_data"
    stale_volume = _DeleteVolume()
    partial_volume = _DeleteVolume()
    docker_client = _MissingDeleteDockerClient(volumes={expected_volume_name: stale_volume})
    client = DockerSandboxClient(docker_client=cast(object, docker_client))
    state = DockerSandboxSessionState(
        session_id=session_id,
        manifest=manifest,
        snapshot=NoopSnapshot(id="snapshot"),
        image=DEFAULT_PYTHON_SANDBOX_IMAGE,
        container_id="missing-container",
        workspace_root_ready=True,
    )
    replacement = _StartedContainer()
    replacement_volume = _DeleteVolume()
    create_attempts = 0

    async def create_container(
        *args: object, session_id: uuid.UUID | None = None, **kwargs: object
    ) -> _StartedContainer:
        nonlocal create_attempts
        _ = (args, kwargs)
        create_attempts += 1
        if create_attempts == 1:
            assert session_id == first_replacement_id
            docker_client.volumes.set(first_volume_name, partial_volume)
            raise asyncio.CancelledError()
        assert session_id == second_replacement_id
        assert partial_volume.remove_calls == 1
        docker_client.volumes.set(second_volume_name, replacement_volume)
        return replacement

    replacement_ids = iter((first_replacement_id, second_replacement_id))
    monkeypatch.setattr(uuid, "uuid4", lambda: next(replacement_ids))
    monkeypatch.setattr(client, "_create_container", create_container)

    with pytest.raises(asyncio.CancelledError):
        await client.resume(state)

    assert state.container_id == "missing-container"
    assert state.session_id == session_id
    assert state.workspace_root_ready is True
    assert stale_volume.remove_calls == 0
    assert partial_volume.remove_calls == 1

    resumed = await client.resume(state)

    assert isinstance(resumed._inner, DockerSandboxSession)
    assert state.container_id == replacement.id
    assert state.session_id == second_replacement_id
    assert state.workspace_root_ready is False
    assert docker_client.volumes.get_calls == [first_volume_name]
    assert partial_volume.remove_calls == 1
    assert docker_client.volumes._volumes == {
        expected_volume_name: stale_volume,
        second_volume_name: replacement_volume,
    }


@pytest.mark.asyncio
async def test_docker_resume_removes_replacement_volumes_when_wrapping_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_id = uuid.UUID("12345678-1234-5678-1234-567812345678")
    replacement_session_id = uuid.UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
    manifest = Manifest(
        entries={
            "data": S3Mount(
                bucket="bucket",
                access_key_id="access-key",
                secret_access_key="secret-key",
                mount_strategy=DockerVolumeMountStrategy(driver="rclone"),
            )
        }
    )
    expected_volume_name = "sandbox_12345678123456781234567812345678_ac6cdb3eb035_workspace_data"
    replacement_volume_name = "sandbox_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa_ac6cdb3eb035_workspace_data"
    replacement = _StartedContainer()
    stale_volume = _DeleteVolume()
    replacement_volume = _DeleteVolume()
    docker_client = _MissingDeleteDockerClient(volumes={expected_volume_name: stale_volume})
    client = DockerSandboxClient(docker_client=cast(object, docker_client))
    state = DockerSandboxSessionState(
        session_id=session_id,
        manifest=manifest,
        snapshot=NoopSnapshot(id="snapshot"),
        image=DEFAULT_PYTHON_SANDBOX_IMAGE,
        container_id="missing-container",
        workspace_root_ready=True,
    )

    async def create_container(
        *args: object, session_id: uuid.UUID | None = None, **kwargs: object
    ) -> _StartedContainer:
        _ = (args, kwargs)
        assert session_id == replacement_session_id
        assert stale_volume.remove_calls == 0
        docker_client.volumes.set(replacement_volume_name, replacement_volume)
        return replacement

    def fail_wrap(*args: object, **kwargs: object) -> object:
        _ = (args, kwargs)
        raise RuntimeError("instrumentation binding failed with secret-key")

    monkeypatch.setattr(uuid, "uuid4", lambda: replacement_session_id)
    monkeypatch.setattr(client, "_create_container", create_container)
    monkeypatch.setattr(client, "_wrap_session", fail_wrap)

    with pytest.raises(RuntimeError, match="protected mount configuration"):
        await client.resume(state)

    assert state.container_id == "missing-container"
    assert state.session_id == session_id
    assert state.workspace_root_ready is True
    assert replacement.remove_calls == [{"force": True}]
    assert docker_client.volumes.get_calls == [replacement_volume_name]
    assert stale_volume.remove_calls == 0
    assert replacement_volume.remove_calls == 1
    assert docker_client.volumes._volumes == {expected_volume_name: stale_volume}


@pytest.mark.asyncio
async def test_docker_clear_workspace_root_on_resume_preserves_nested_docker_volume_mounts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _LsEntry:
        def __init__(self, path: str, kind: EntryKind) -> None:
            self.path = path
            self.kind = kind

    manifest = Manifest(
        entries={
            "a/b": S3Mount(
                bucket="bucket",
                mount_strategy=DockerVolumeMountStrategy(driver="rclone"),
            ),
        }
    )
    session = DockerSandboxSession(
        docker_client=object(),
        container=_ResumeContainer(status="running", workspace_exists=True),
        state=DockerSandboxSessionState(
            manifest=manifest,
            snapshot=NoopSnapshot(id="snapshot"),
            image=DEFAULT_PYTHON_SANDBOX_IMAGE,
            container_id="container",
        ),
    )
    ls_calls: list[Path] = []
    rm_calls: list[tuple[Path, bool]] = []

    async def _fake_ls(path: Path | str) -> list[_LsEntry]:
        rendered = Path(path)
        ls_calls.append(rendered)
        if rendered == Path("/workspace"):
            return [
                _LsEntry("/workspace/a", EntryKind.DIRECTORY),
                _LsEntry("/workspace/root.txt", EntryKind.FILE),
            ]
        if rendered == Path("/workspace/a"):
            return [
                _LsEntry("/workspace/a/b", EntryKind.DIRECTORY),
                _LsEntry("/workspace/a/local.txt", EntryKind.FILE),
            ]
        raise AssertionError(f"unexpected ls path: {rendered}")

    async def _fake_rm(path: Path | str, *, recursive: bool = False) -> None:
        rm_calls.append((Path(path), recursive))

    monkeypatch.setattr(session, "ls", _fake_ls)
    monkeypatch.setattr(session, "rm", _fake_rm)

    await session._clear_workspace_root_on_resume()

    assert ls_calls == [Path("/workspace"), Path("/workspace/a")]
    assert rm_calls == [
        (Path("/workspace/a/local.txt"), True),
        (Path("/workspace/root.txt"), True),
    ]


def test_docker_volume_name_is_collision_safe_for_separator_aliases() -> None:
    session_id = uuid.UUID("12345678-1234-5678-1234-567812345678")

    assert (
        docker_sandbox._docker_volume_name(
            session_id=session_id,
            mount_path=Path("/workspace/a_b"),
        )
        == "sandbox_12345678123456781234567812345678_e00b2d707edb_workspace_a_b"
    )
    assert (
        docker_sandbox._docker_volume_name(
            session_id=session_id,
            mount_path=Path("/workspace/a/b"),
        )
        == "sandbox_12345678123456781234567812345678_212366248685_workspace_a_b"
    )


def test_docker_volume_name_uses_strictly_safe_suffix_characters() -> None:
    assert (
        docker_sandbox._docker_volume_name(
            session_id=None,
            mount_path=Path("/workspace/data set/@prod"),
        )
        == "sandbox_fe44fda0e4f6_workspace_data_set__prod"
    )


@pytest.mark.asyncio
async def test_docker_create_container_rejects_unknown_mount_subclasses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    container = _ResumeContainer(status="created")
    docker_client = _FakeCreateDockerClient(container)
    client = DockerSandboxClient(docker_client=cast(object, docker_client))
    manifest = Manifest(
        entries={
            "custom": _RecordingMount(mount_strategy=DockerVolumeMountStrategy(driver="rclone"))
        }
    )

    monkeypatch.setattr(client, "image_exists", lambda _image: True)

    with pytest.raises(
        MountConfigError,
        match="docker-volume mounts are not supported for this mount type",
    ):
        await client._create_container(DEFAULT_PYTHON_SANDBOX_IMAGE, manifest=manifest)

    assert docker_client.containers.calls == []


def test_s3_files_mount_rejects_docker_volume_mount() -> None:
    with pytest.raises(
        MountConfigError,
        match="invalid Docker volume driver",
    ):
        S3FilesMount(
            file_system_id="fs-1234567890abcdef0",
            mount_strategy=DockerVolumeMountStrategy(driver="rclone"),
        )


class _ExecRunContainer:
    def __init__(
        self,
        *,
        workspace_exists: bool = False,
        exec_exit_code: int | None = 0,
        exec_output: tuple[bytes | None, bytes | None] = (b"", b""),
    ) -> None:
        self.exec_calls: list[dict[str, object]] = []
        self._workspace_exists = workspace_exists
        self._exec_exit_code = exec_exit_code
        self._exec_output = exec_output

    def exec_run(
        self,
        cmd: list[str],
        demux: bool = True,
        workdir: str | None = None,
        user: str = "",
    ) -> object:
        call: dict[str, object] = {"cmd": cmd, "demux": demux, "workdir": workdir}
        if user:
            call["user"] = user
        self.exec_calls.append(call)
        exit_code = self._exec_exit_code
        if cmd == ["test", "-d", "/workspace"]:
            exit_code = 0 if self._workspace_exists else 1
        return type(
            "_ExecResult",
            (),
            {"output": self._exec_output, "exit_code": exit_code},
        )()


class _ResumeDockerClient:
    def __init__(self, container: object) -> None:
        self._container = container
        self.containers = self

    def get(self, container_id: str) -> object:
        _ = container_id
        if isinstance(self._container, BaseException):
            raise self._container
        return self._container


class _PositionalOnlyMissingDockerClient:
    def __init__(self) -> None:
        self.containers = self

    def get(self, container_id: str, /) -> object:
        _ = container_id
        raise docker.errors.NotFound("missing")


class _ResumeContainer:
    def __init__(
        self,
        *,
        status: str,
        container_id: str = "container",
        workspace_exists: bool = False,
        published_ports: dict[str, list[dict[str, str]] | None] | None = None,
        mounts: list[dict[str, object]] | None = None,
        labels: dict[str, str] | None = None,
    ) -> None:
        self.status = status
        self.id = container_id
        self.exec_calls: list[dict[str, object]] = []
        self._workspace_exists = workspace_exists
        self.attrs: dict[str, object] = {
            "NetworkSettings": {"Ports": published_ports or {}},
            "Mounts": mounts or [],
            "Config": {"Labels": labels or {}},
            "HostConfig": {"Privileged": False, "CapAdd": None},
        }

    def reload(self) -> None:
        return

    def exec_run(
        self,
        cmd: list[str],
        demux: bool = True,
        workdir: str | None = None,
        user: str = "",
    ) -> object:
        call: dict[str, object] = {"cmd": cmd, "demux": demux, "workdir": workdir}
        if user:
            call["user"] = user
        self.exec_calls.append(call)
        exit_code = 0
        if cmd == ["test", "-d", "/workspace"]:
            exit_code = 0 if self._workspace_exists else 1
        return type(
            "_ExecResult",
            (),
            {"output": (b"", b""), "exit_code": exit_code},
        )()


class _FakePtySocket:
    def __init__(self, api: _FakePtyApi, *, initial_chunks: list[bytes] | None = None) -> None:
        self._api = api
        self._chunks: queue.Queue[bytes | None] = queue.Queue()
        self.sent: list[bytes] = []
        self.shutdown_calls: list[int] = []
        self.closed = False
        for chunk in initial_chunks or []:
            self._chunks.put(chunk)

    def settimeout(self, timeout: float) -> None:
        assert timeout > 0

    def recv(self, size: int) -> bytes:
        raise AssertionError("Unexpected socket read.")

    def sendall(self, payload: bytes) -> None:
        self.sent.append(payload)
        self._api.running = False
        self._api.exit_code = 0
        self._chunks.put(payload)
        self._chunks.put(None)

    def close(self) -> None:
        self.closed = True
        self._chunks.put(None)

    def shutdown(self, how: int) -> None:
        self.shutdown_calls.append(how)


class _FakePtyApi:
    def __init__(self, *, socket: _FakePtySocket | None = None) -> None:
        self.exec_id = "exec-123"
        self.socket = socket or _FakePtySocket(self)
        self.running = True
        self.exit_code: int | None = None
        self.exec_create_calls: list[dict[str, object]] = []
        self.exec_start_calls: list[dict[str, object]] = []
        self.exec_inspect_calls: list[str] = []

    def exec_create(self, container_id: str, cmd: list[str], **kwargs: object) -> dict[str, str]:
        self.exec_create_calls.append({"container_id": container_id, "cmd": cmd, **kwargs})
        return {"Id": self.exec_id}

    def exec_start(self, exec_id: str, **kwargs: object) -> _FakePtySocket:
        self.exec_start_calls.append({"exec_id": exec_id, **kwargs})
        return self.socket

    def exec_inspect(self, exec_id: str) -> dict[str, object]:
        self.exec_inspect_calls.append(exec_id)
        return {
            "Running": self.running,
            "ExitCode": self.exit_code,
        }


class _FakePtyDockerClient:
    def __init__(self, api: _FakePtyApi) -> None:
        self.api = api


class _FakePtyContainer:
    def __init__(self, api: _FakePtyApi) -> None:
        self.id = "container"
        self.client = _FakePtyDockerClient(api)
        self.status = "running"
        self.exec_calls: list[dict[str, object]] = []

    def reload(self) -> None:
        return

    def exec_run(
        self,
        cmd: list[str],
        demux: bool = True,
        workdir: str | None = None,
        user: str = "",
    ) -> object:
        call: dict[str, object] = {"cmd": cmd, "demux": demux, "workdir": workdir}
        if user:
            call["user"] = user
        self.exec_calls.append(call)
        return type(
            "_ExecResult",
            (),
            {"output": (b"", b""), "exit_code": 0},
        )()


def _fake_frames_iter(socket: _FakePtySocket, *, tty: bool) -> object:
    _ = tty
    while True:
        chunk = socket._chunks.get(timeout=1)
        if chunk is None:
            return
        yield 1, chunk


def _assert_pty_exec_create_call(
    call: dict[str, object],
    *,
    command_suffix: list[str],
    tty: bool,
) -> None:
    assert call["container_id"] == "container"
    assert call["stdin"] is True
    assert call["stdout"] is True
    assert call["stderr"] is True
    assert call["tty"] is tty
    assert call["workdir"] == "/workspace"
    cmd = cast(list[str], call["cmd"])
    assert cmd[:3] == [
        "sh",
        "-lc",
        'mkdir -p "$1" && printf "%s" "$$" > "$2" && shift 2 && exec "$@"',
    ]
    assert cmd[3] == "sh"
    assert cmd[-len(command_suffix) :] == command_suffix


def _assert_pty_kill_call(call: dict[str, object]) -> None:
    assert call["demux"] is True
    assert call["workdir"] is None
    cmd = cast(list[str], call["cmd"])
    assert cmd[:3] == [
        "sh",
        "-lc",
        (
            'if [ -f "$1" ]; then '
            'pid="$(cat "$1" 2>/dev/null || true)"; '
            'if [ -n "$pid" ]; then kill -KILL "$pid" >/dev/null 2>&1 || true; fi; '
            "fi"
        ),
    ]
    assert cmd[3] == "sh"


def _supervisor_marker(token: bytes) -> bytes:
    marker = b"\0" + token.rstrip() + b"\0"
    return b"\x02\0\0\0" + len(marker).to_bytes(4, "big") + marker


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["attach", "readiness", "running"])
async def test_docker_exec_timeout_uses_shared_executor(
    monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    # Control Docker's blocking attachment and read deadlines without a daemon.
    api = _FakePtyApi()
    container = _FakePtyContainer(api)
    session = _timed_session(container)
    now = 0.0

    def start(exec_id: str, **kwargs: object) -> _FakePtySocket:
        nonlocal now
        assert threading.current_thread().name.startswith("agents-docker-sandbox")
        if phase == "attach":
            now = 11
        return api.socket

    ready = io.BytesIO()

    def receive(size: int) -> bytes:
        nonlocal now
        if not ready.tell():
            ready.write(_supervisor_marker(api.socket.sent[0]))
            ready.seek(0)
        if chunk := ready.read(size):
            if phase == "readiness" and ready.tell() == len(ready.getvalue()):
                now = 10
            return chunk
        if now < 10:
            now = 10
            raise TimeoutError
        api.exit_code = 137 if phase == "running" else 125
        return b""

    monkeypatch.setattr(docker_sandbox, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(api, "exec_start", start)
    monkeypatch.setattr(api.socket, "recv", receive)
    with pytest.raises(ExecTimeoutError) as error:
        await session.exec("sleep 10", timeout=10)
    assert error.value.context["termination_confirmed"] is False
    assert api.socket.closed
    if phase == "attach":
        assert api.socket.sent == [b"\n"]
    elif phase == "readiness":
        assert api.socket.sent[1:] == [b"stop\n"]
    else:
        assert api.socket.sent[1:] == [b"start\n", b"stop\n"]
    assert not container.exec_calls


@pytest.mark.asyncio
@pytest.mark.parametrize("shell", [True, False], ids=["supervised", "native"])
async def test_docker_legacy_named_pipe_timeout_releases_worker(
    monkeypatch: pytest.MonkeyPatch, shell: bool
) -> None:
    # Model docker-py 6.1.1 on Windows. A synchronous read on a silent pipe
    # ignores settimeout and holds the only worker until the test releases it.
    now = 0.0
    release = threading.Event()
    pending = bytearray()

    class LegacyPipe(_FakePtySocket):
        _handle = 123

        def sendall(self, payload: bytes) -> None:
            self.sent.append(payload)
            if len(self.sent) == 1:
                pending.extend(_supervisor_marker(payload))

        def recv_into(self, buf: bytearray) -> int:
            if not pending:
                release.wait(5)
                return 0
            assert len(buf) <= 3
            size = min(len(pending), len(buf))
            buf[:size] = pending[:size]
            del pending[:size]
            return size

    api = _FakePtyApi()
    pipe = LegacyPipe(api)
    api.socket = pipe
    session = _timed_session(_FakePtyContainer(api))
    other = _timed_session(_FakePtyContainer(_FakePtyApi()))

    def peek(handle: int) -> tuple[int, int]:
        assert handle == pipe._handle
        if pipe.sent and pipe.sent[-1] == b"stop\n":
            raise BrokenPipeError
        return min(3, len(pending)), 0

    def advance(seconds: float) -> None:
        nonlocal now
        now += seconds

    monkeypatch.setattr(docker, "__version__", "6.1.1")
    monkeypatch.setattr(docker_sandbox.docker_socket, "NpipeSocket", LegacyPipe)
    monkeypatch.setattr(docker_sandbox, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setitem(sys.modules, "_winapi", SimpleNamespace(PeekNamedPipe=peek))
    monkeypatch.setattr(
        docker_sandbox, "time", SimpleNamespace(monotonic=lambda: now, sleep=advance)
    )

    with ThreadPoolExecutor(max_workers=1) as executor:
        monkeypatch.setattr(docker_sandbox, "_DOCKER_EXECUTOR", executor)
        try:
            with pytest.raises(ExecTimeoutError) as error:
                await session.exec("sleep", "30", shell=shell, timeout=1)
            assert error.value.context["termination_confirmed"] is False
            assert (await asyncio.wait_for(other.exec("true", shell=False), timeout=1)).ok()
            assert pipe.closed
            if shell:
                assert pipe.sent[1:] == [b"start\n", b"stop\n"]
            else:
                assert pipe.sent == []
        finally:
            release.set()


@pytest.mark.asyncio
async def test_docker_exec_times_out_on_silent_ssh_pipe(monkeypatch: pytest.MonkeyPatch) -> None:
    # Docker's external SSH client reads a blocking subprocess pipe. Keep the
    # writer open until stop and split a header to exercise a partial read.
    api = _FakePtyApi()
    session = _timed_session(_FakePtyContainer(api))
    now = 0.0
    reader, writer = os.pipe()
    with os.fdopen(reader, "rb") as stdout, os.fdopen(writer, "wb", buffering=0) as stdin:

        def send(payload: bytes) -> None:
            nonlocal now
            api.socket.sent.append(payload)
            if payload == b"stop\n":
                stdin.close()
                api.exit_code = 137
            elif payload == b"start\n":
                stdin.write(b"\x01")
                now = 9.99
            else:
                stdin.write(_supervisor_marker(payload))

        def advance(seconds: float) -> None:
            nonlocal now
            now += seconds

        monkeypatch.setattr(
            docker_sandbox, "time", SimpleNamespace(monotonic=lambda: now, sleep=advance)
        )
        monkeypatch.setattr(api.socket, "proc", SimpleNamespace(stdout=stdout), raising=False)
        monkeypatch.setattr(api.socket, "sendall", send)
        with pytest.raises(ExecTimeoutError) as error:
            await session.exec("sleep 10", timeout=10)
        assert error.value.context["termination_confirmed"] is False
        assert api.socket.sent[1:] == [b"start\n", b"stop\n"]
        assert api.socket.closed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "late_start_failure", [True, False], ids=["start-error", "inspect-success"]
)
async def test_docker_exec_grace_is_only_for_cleanup(
    monkeypatch: pytest.MonkeyPatch, late_start_failure: bool
) -> None:
    # Control completion time without delaying the event loop or the Docker worker.
    api = _FakePtyApi()
    session = _timed_session(_FakePtyContainer(api))
    now = 0.0

    def start(exec_id: str, **kwargs: object) -> _FakePtySocket:
        nonlocal now
        if late_start_failure:
            now = 10.1
            raise OSError("Late attach failure")
        return api.socket

    def inspect(exec_id: str) -> dict[str, object]:
        nonlocal now
        now = 10.1
        return {"Running": False, "ExitCode": 0}

    monkeypatch.setattr(docker_sandbox, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(api, "exec_start", start)
    frames = io.BytesIO()

    def receive(size: int) -> bytes:
        if not frames.tell():
            frames.write(_supervisor_marker(api.socket.sent[0]) * 2)
            frames.seek(0)
        return frames.read(size)

    monkeypatch.setattr(api.socket, "recv", receive)
    monkeypatch.setattr(api, "exec_inspect", inspect)
    with pytest.raises(ExecTimeoutError) as error:
        await session.exec("true", timeout=10)
    assert error.value.context["termination_confirmed"] is False
    assert now == 10.1


@pytest.mark.asyncio
async def test_docker_native_timeout_with_protected_mount_is_unconfirmed() -> None:
    session = _timed_session(_FakePtyContainer(_FakePtyApi()))
    session.state.manifest = Manifest(
        entries={
            "data": S3Mount(
                bucket="bucket",
                access_key_id="access-key",
                secret_access_key="mount-secret",
                mount_strategy=DockerVolumeMountStrategy(driver="rclone"),
            )
        }
    )
    with pytest.raises(ExecTimeoutError) as error:
        await session.exec("sensitive-command", shell=False, timeout=0)
    assert not error.value.context.get("termination_confirmed", False)
    assert error.value.context == {}
    assert error.value.command == ()


def _timed_session(container: _FakePtyContainer) -> DockerSandboxSession:
    return DockerSandboxSession(
        docker_client=object(),
        container=container,
        state=DockerSandboxSessionState(
            manifest=Manifest(root="/workspace"),
            snapshot=NoopSnapshot(id="snapshot"),
            image=DEFAULT_PYTHON_SANDBOX_IMAGE,
            container_id="container",
            workspace_root_ready=True,
        ),
    )


@pytest.mark.asyncio
async def test_docker_timed_exec_preserves_binary_output_and_argv(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Docker can split the shell's completion marker across arbitrary stream frames.
    api = _FakePtyApi()
    session = _timed_session(_FakePtyContainer(api))

    # As with decrypted TLS data, the final header and payload are buffered
    # together without another descriptor event until the acknowledgement.
    payload = io.BytesIO()

    def frame(channel: int, data: bytes) -> bytes:
        return bytes([channel, 0, 0, 0]) + len(data).to_bytes(4, "big") + data

    def receive(size: int) -> bytes:
        if not payload.tell():
            marker = b"\0" + api.socket.sent[0].rstrip() + b"\0"
            payload.write(_supervisor_marker(api.socket.sent[0]))
            payload.write(frame(2, b"err\0" + marker[:4]))
            payload.write(frame(1, b"out\0"))
            payload.write(frame(2, marker[4:]))
            payload.seek(0)
        chunk = payload.read(min(size, 5))
        if not chunk:
            assert api.socket.sent[-1] == b"done\n"
            api.exit_code = 17
        return chunk

    monkeypatch.setattr(api.socket, "recv", receive)
    result = await session.exec("cmd", "a b", timeout=2, user="worker")
    assert (result.exit_code, result.stdout, result.stderr) == (17, b"out\0", b"err\0")
    [call] = api.exec_create_calls
    assert cast(list[str], call["cmd"])[-3:] == ["sh", "-lc", "cmd 'a b'"]
    assert call["workdir"] == "/workspace"
    assert call["user"] == "worker"
    assert api.socket.sent[1:] == [b"start\n", b"done\n"]
    assert api.socket.closed


@pytest.mark.asyncio
async def test_docker_exec_omits_workdir_until_workspace_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    container = _ExecRunContainer()
    session = DockerSandboxSession(
        docker_client=object(),
        container=container,
        state=DockerSandboxSessionState(
            manifest=Manifest(root="/workspace"),
            snapshot=NoopSnapshot(id="snapshot"),
            image=DEFAULT_PYTHON_SANDBOX_IMAGE,
            container_id="container",
        ),
    )

    loop = asyncio.get_running_loop()

    def fake_run_in_executor(
        executor: object, func: Callable[[], object]
    ) -> asyncio.Future[object]:
        _ = executor
        future: asyncio.Future[object] = asyncio.Future()
        future.set_result(func())
        return future

    monkeypatch.setattr(loop, "run_in_executor", fake_run_in_executor)

    result = await session._exec_internal("find", ".")

    assert result.ok()
    assert container.exec_calls == [
        {
            "cmd": ["find", "."],
            "demux": True,
            "workdir": None,
        }
    ]


@pytest.mark.asyncio
async def test_docker_exec_unknown_exit_code_is_transport_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    container = _ExecRunContainer(
        exec_exit_code=None,
        exec_output=(b"partial stdout", b"partial stderr"),
    )
    session = DockerSandboxSession(
        docker_client=object(),
        container=container,
        state=DockerSandboxSessionState(
            manifest=Manifest(root="/workspace"),
            snapshot=NoopSnapshot(id="snapshot"),
            image=DEFAULT_PYTHON_SANDBOX_IMAGE,
            container_id="container",
        ),
    )

    loop = asyncio.get_running_loop()

    def fake_run_in_executor(
        executor: object, func: Callable[[], object]
    ) -> asyncio.Future[object]:
        _ = executor
        future: asyncio.Future[object] = asyncio.Future()
        future.set_result(func())
        return future

    monkeypatch.setattr(loop, "run_in_executor", fake_run_in_executor)

    with pytest.raises(ExecTransportError) as exc_info:
        await session._exec_internal("find", ".")

    assert exc_info.value.context == {
        "command": ("find", "."),
        "command_str": "find .",
        "reason": "missing_exit_code",
        "stdout": "partial stdout",
        "stderr": "partial stderr",
        "workdir": None,
        "retry_safe": True,
    }
    assert container.exec_calls == [
        {
            "cmd": ["find", "."],
            "demux": True,
            "workdir": None,
        }
    ]


@pytest.mark.asyncio
async def test_docker_exec_uses_manifest_root_as_workdir_after_workspace_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    container = _ExecRunContainer()
    session = DockerSandboxSession(
        docker_client=object(),
        container=container,
        state=DockerSandboxSessionState(
            manifest=Manifest(root="/workspace"),
            snapshot=NoopSnapshot(id="snapshot"),
            image=DEFAULT_PYTHON_SANDBOX_IMAGE,
            container_id="container",
        ),
    )
    session._workspace_root_ready = True

    loop = asyncio.get_running_loop()

    def fake_run_in_executor(
        executor: object, func: Callable[[], object]
    ) -> asyncio.Future[object]:
        _ = executor
        future: asyncio.Future[object] = asyncio.Future()
        future.set_result(func())
        return future

    monkeypatch.setattr(loop, "run_in_executor", fake_run_in_executor)

    result = await session._exec_internal("find", ".")

    assert result.ok()
    assert container.exec_calls == [
        {
            "cmd": ["find", "."],
            "demux": True,
            "workdir": "/workspace",
        }
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("shell", "expected"),
    [(False, ["whoami"]), (["sh", "-lc"], ["sh", "-lc", "whoami"])],
)
async def test_docker_exec_uses_native_docker_user_without_sudo(
    monkeypatch: pytest.MonkeyPatch, shell: bool | list[str], expected: list[str]
) -> None:
    # Native commands must receive no control input, even for a custom sh -lc.
    api = _FakePtyApi()
    session = _timed_session(_FakePtyContainer(api))
    api.exit_code = 17
    api.running = False
    frames = io.BytesIO(b"\x01\0\0\0\0\0\0\x04out\0\x02\0\0\0\0\0\0\x04err\0")
    monkeypatch.setattr(api.socket, "recv", frames.read)
    result = await session.exec("whoami", timeout=5, user="sandbox-user", shell=shell)

    assert (result.exit_code, result.stdout, result.stderr) == (17, b"out\0", b"err\0")
    [call] = api.exec_create_calls
    assert call["cmd"] == expected
    assert call["user"] == "sandbox-user"
    assert call["workdir"] == "/workspace"
    assert call["stdin"] is False
    assert not api.socket.sent
    assert api.socket.closed


@pytest.mark.asyncio
async def test_docker_native_timeout_closes_partial_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    # Keep the remote exec running after a read timeout inside a Docker frame.
    api = _FakePtyApi()
    session = _timed_session(_FakePtyContainer(api))
    frames = io.BytesIO(b"\x01\0\0\0\0\0\0\x04out")

    def receive(size: int) -> bytes:
        if chunk := frames.read(size):
            return chunk
        raise TimeoutError

    monkeypatch.setattr(api.socket, "recv", receive)
    with pytest.raises(ExecTimeoutError) as error:
        await session.exec("slow", shell=False, timeout=5)
    assert error.value.context["termination_confirmed"] is False
    assert api.running
    assert api.socket.closed
    assert not api.socket.sent
    assert not api.exec_inspect_calls


@pytest.mark.asyncio
async def test_docker_resolve_exposed_port_reads_published_port_mapping() -> None:
    session = DockerSandboxSession(
        docker_client=object(),
        container=_ResumeContainer(
            status="running",
            published_ports={
                "8765/tcp": [
                    {
                        "HostIp": "127.0.0.1",
                        "HostPort": "45123",
                    }
                ]
            },
        ),
        state=DockerSandboxSessionState(
            manifest=Manifest(root="/workspace"),
            snapshot=NoopSnapshot(id="snapshot"),
            image=DEFAULT_PYTHON_SANDBOX_IMAGE,
            container_id="container",
            exposed_ports=(8765,),
        ),
    )

    endpoint = await session.resolve_exposed_port(8765)

    assert endpoint.host == "127.0.0.1"
    assert endpoint.port == 45123
    assert endpoint.tls is False


@pytest.mark.asyncio
async def test_docker_resume_preserves_workspace_readiness_from_state() -> None:
    client = DockerSandboxClient(
        docker_client=_ResumeDockerClient(_ResumeContainer(status="running"))
    )
    ready_state = DockerSandboxSessionState(
        manifest=Manifest(root="/workspace"),
        snapshot=NoopSnapshot(id="snapshot"),
        image=DEFAULT_PYTHON_SANDBOX_IMAGE,
        container_id="container",
        workspace_root_ready=True,
    )
    not_ready_state = DockerSandboxSessionState(
        manifest=Manifest(root="/workspace"),
        snapshot=NoopSnapshot(id="snapshot"),
        image=DEFAULT_PYTHON_SANDBOX_IMAGE,
        container_id="container",
        workspace_root_ready=False,
    )

    ready_session = await client.resume(ready_state)
    not_ready_session = await client.resume(not_ready_state)

    assert isinstance(ready_session._inner, DockerSandboxSession)
    assert ready_session._inner._workspace_root_ready is True
    assert ready_session._inner.should_provision_manifest_accounts_on_resume() is False
    assert isinstance(not_ready_session._inner, DockerSandboxSession)
    assert not_ready_session._inner._workspace_root_ready is False
    assert not_ready_session._inner.should_provision_manifest_accounts_on_resume() is False


@pytest.mark.asyncio
async def test_docker_resume_reconnects_serialized_credentialless_external_mount() -> None:
    manifest = Manifest(
        entries={
            "data": S3Mount(
                bucket="example-bucket",
                mount_strategy=DockerVolumeMountStrategy(driver="rclone"),
            )
        }
    )
    client = DockerSandboxClient(
        docker_client=_ResumeDockerClient(_ResumeContainer(status="running"))
    )
    state = DockerSandboxSessionState(
        manifest=manifest,
        snapshot=NoopSnapshot(id="snapshot"),
        image=DEFAULT_PYTHON_SANDBOX_IMAGE,
        container_id="container",
    )

    restored = cast(
        DockerSandboxSessionState,
        client.deserialize_session_state(client.serialize_session_state(state)),
    )
    resumed = await client.resume(restored)

    assert isinstance(resumed._inner, DockerSandboxSession)
    assert restored.mount_authority_redacted is False
    assert restored.mount_authority_rebound is False
    assert restored.session_id == state.session_id
    assert restored.container_id == "container"


@pytest.mark.asyncio
async def test_docker_resume_does_not_reconnect_identity_from_tampered_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest = Manifest(
        entries={
            "data": S3Mount(
                bucket="example-bucket",
                access_key_id="previous-access-key",
                secret_access_key="previous-secret-key",
                mount_strategy=DockerVolumeMountStrategy(driver="rclone"),
            )
        }
    )
    client = DockerSandboxClient(docker_client=_PositionalOnlyMissingDockerClient())
    state = DockerSandboxSessionState(
        manifest=manifest,
        snapshot=NoopSnapshot(id="snapshot"),
        image=DEFAULT_PYTHON_SANDBOX_IMAGE,
        container_id="surviving-container",
    )
    original_session_id = state.session_id
    payload = client.serialize_session_state(state)
    assert payload["container_id"] == ""
    protected_session_id = uuid.UUID(str(payload["session_id"]))
    assert protected_session_id != original_session_id
    payload.pop(REDACTED_MOUNT_AUTHORITY_KEY, None)
    payload_manifest = cast(dict[str, object], payload["manifest"])
    cast(dict[str, object], payload_manifest["entries"]).pop("data")
    restored = cast(DockerSandboxSessionState, client.deserialize_session_state(payload))
    replacement = _StartedContainer()

    async def create_container(*args: object, **kwargs: object) -> _StartedContainer:
        _ = args
        assert kwargs["session_id"] == protected_session_id
        return replacement

    monkeypatch.setattr(client, "_create_container", create_container)

    resumed = await client.resume(restored)

    assert restored.container_id == replacement.id
    assert restored.session_id == protected_session_id
    assert isinstance(resumed._inner, DockerSandboxSession)
    assert resumed._inner._container is replacement  # noqa: SLF001


@pytest.mark.asyncio
async def test_docker_resume_recreates_rebound_authority_for_existing_container(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    previous_manifest = Manifest(
        entries={
            "data": S3Mount(
                bucket="example-bucket",
                access_key_id="previous-access-key",
                secret_access_key="previous-secret-key",
                mount_strategy=DockerVolumeMountStrategy(driver="rclone"),
            )
        }
    )
    current_manifest = Manifest(
        entries={
            "data": S3Mount(
                bucket="example-bucket",
                access_key_id="current-access-key",
                secret_access_key="current-secret-key",
                mount_strategy=DockerVolumeMountStrategy(driver="rclone"),
            )
        }
    )
    client = DockerSandboxClient(
        docker_client=_ResumeDockerClient(_ResumeContainer(status="running"))
    )
    persisted_state = DockerSandboxSessionState(
        manifest=previous_manifest,
        snapshot=NoopSnapshot(id="snapshot"),
        image=DEFAULT_PYTHON_SANDBOX_IMAGE,
        container_id="container",
    )
    restored_state = client.deserialize_session_state(
        client.serialize_session_state(persisted_state)
    )
    rebound_state = cast(
        DockerSandboxSessionState,
        restored_state.rebind_persisted_mount_authority(
            current_manifest,
            provider_backend_id="docker",
        ),
    )
    replacement_session_id = uuid.UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
    replacement = _StartedContainer()

    async def create_container(*args: object, **kwargs: object) -> _StartedContainer:
        _ = args
        assert kwargs["session_id"] == replacement_session_id
        manifest = kwargs["manifest"]
        assert isinstance(manifest, Manifest)
        mount = manifest.entries["data"]
        assert isinstance(mount, S3Mount)
        assert mount.access_key_id == "current-access-key"
        assert mount.secret_access_key == "current-secret-key"
        return replacement

    monkeypatch.setattr(uuid, "uuid4", lambda: replacement_session_id)
    monkeypatch.setattr(client, "_create_container", create_container)

    resumed = await client.resume(rebound_state)

    assert isinstance(resumed._inner, DockerSandboxSession)
    assert rebound_state.mount_authority_rebound is True
    assert rebound_state.session_id == replacement_session_id
    assert rebound_state.container_id == replacement.id


@pytest.mark.asyncio
async def test_docker_resume_accepts_live_credentialless_external_mount() -> None:
    manifest = Manifest(
        entries={
            "data": S3Mount(
                bucket="example-bucket",
                mount_strategy=DockerVolumeMountStrategy(driver="rclone"),
            )
        }
    )
    client = DockerSandboxClient(
        docker_client=_ResumeDockerClient(_ResumeContainer(status="running"))
    )
    state = DockerSandboxSessionState(
        manifest=manifest,
        snapshot=NoopSnapshot(id="snapshot"),
        image=DEFAULT_PYTHON_SANDBOX_IMAGE,
        container_id="container",
    )

    resumed = await client.resume(state)

    assert isinstance(resumed._inner, DockerSandboxSession)
    assert resumed._inner.state.manifest == manifest


@pytest.mark.asyncio
async def test_docker_resume_recreates_direct_state_with_configured_authority(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest = Manifest(
        entries={
            "data": S3Mount(
                bucket="example-bucket",
                access_key_id="current-access-key",
                secret_access_key="current-secret-key",
                mount_strategy=DockerVolumeMountStrategy(driver="rclone"),
            )
        }
    )
    client = DockerSandboxClient(
        docker_client=_ResumeDockerClient(_ResumeContainer(status="running"))
    )
    state = DockerSandboxSessionState(
        manifest=manifest,
        snapshot=NoopSnapshot(id="snapshot"),
        image=DEFAULT_PYTHON_SANDBOX_IMAGE,
        container_id="existing-container",
    )
    replacement_session_id = uuid.UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
    replacement = _StartedContainer()

    async def create_container(*args: object, **kwargs: object) -> _StartedContainer:
        _ = args
        assert kwargs["session_id"] == replacement_session_id
        assert kwargs["manifest"] == manifest
        return replacement

    monkeypatch.setattr(uuid, "uuid4", lambda: replacement_session_id)
    monkeypatch.setattr(client, "_create_container", create_container)

    resumed = await client.resume(state)

    assert isinstance(resumed._inner, DockerSandboxSession)
    assert state.session_id == replacement_session_id
    assert state.container_id == replacement.id
    assert resumed._inner._workspace_state_preserved_on_start() is False  # noqa: SLF001


@pytest.mark.asyncio
async def test_docker_resume_reconnects_serialized_credentialless_state() -> None:
    container = _ResumeContainer(status="running", container_id="container")
    client = DockerSandboxClient(docker_client=_ResumeDockerClient(container))
    state = DockerSandboxSessionState(
        manifest=Manifest(),
        snapshot=NoopSnapshot(id="snapshot"),
        image=DEFAULT_PYTHON_SANDBOX_IMAGE,
        container_id="container",
        workspace_root_ready=True,
    )

    restored = cast(
        DockerSandboxSessionState,
        client.deserialize_session_state(client.serialize_session_state(state)),
    )
    resumed = await client.resume(restored)

    assert isinstance(resumed._inner, DockerSandboxSession)
    assert resumed._inner._container is container  # noqa: SLF001
    assert restored.container_id == "container"
    assert restored.workspace_root_ready is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "host_config",
    [None, {"Privileged": True, "CapAdd": None}, {"Privileged": False, "CapAdd": ["SYS_ADMIN"]}],
    ids=["missing-inspection", "privileged", "legacy-mount-capability"],
)
async def test_docker_resume_rejects_elevated_or_uninspectable_existing_container(
    host_config: dict[str, object] | None,
) -> None:
    container = _ResumeContainer(status="running", container_id="container")
    if host_config is None:
        del container.attrs["HostConfig"]
    else:
        container.attrs["HostConfig"] = host_config
    client = DockerSandboxClient(docker_client=_ResumeDockerClient(container))
    state = DockerSandboxSessionState(
        manifest=Manifest(),
        snapshot=NoopSnapshot(id="snapshot"),
        image=DEFAULT_PYTHON_SANDBOX_IMAGE,
        container_id=container.id,
        workspace_root_ready=True,
    )

    with pytest.raises(ValueError, match="create a fresh sandbox session"):
        await client.resume(state)

    assert container.exec_calls == []
    assert state.container_id == container.id
    assert state.workspace_root_ready is True


@pytest.mark.asyncio
@pytest.mark.parametrize("root", ["/mnt/sibling/..", "//mnt/sibling/.."])
async def test_docker_resume_rejects_host_grant_inside_normalized_persisted_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    root: str,
) -> None:
    client = DockerSandboxClient(docker_client=cast(object, _FakeDockerClient()))
    trusted_manifest = Manifest(
        extra_path_grants=(SandboxPathGrant(path="/mnt/shared-data", host_path=str(tmp_path)),),
    )
    state = DockerSandboxSessionState(
        manifest=trusted_manifest,
        snapshot=NoopSnapshot(id="snapshot"),
        image=DEFAULT_PYTHON_SANDBOX_IMAGE,
        container_id="container",
        workspace_root_ready=True,
    )
    payload = client.serialize_session_state(state)
    manifest_payload = payload["manifest"]
    assert isinstance(manifest_payload, dict)
    manifest_payload["root"] = root
    restored = client.deserialize_session_state(payload).rebind_persisted_path_grants(
        trusted_manifest
    )
    assert isinstance(restored, DockerSandboxSessionState)

    def unexpected_lookup(_container_id: str) -> None:
        pytest.fail("overlapping host grants must be rejected before Docker lookup")

    async def unexpected_create(*args: object, **kwargs: object) -> None:
        pytest.fail("overlapping host grants must be rejected before Docker creation")

    monkeypatch.setattr(client, "get_container", unexpected_lookup)
    monkeypatch.setattr(client, "_create_container", unexpected_create)

    with pytest.raises(ValueError, match="host_path target must be outside the workspace root"):
        await client.resume(restored)

    assert restored.container_id == state.container_id
    assert restored.session_id == state.session_id
    assert restored.workspace_root_ready is True


@pytest.mark.asyncio
@pytest.mark.parametrize("root", ["/workspace", "/mnt/sibling/../workspace"])
async def test_docker_resume_requires_existing_host_mount_to_match_trusted_state(
    tmp_path: Path,
    root: str,
) -> None:
    host_path = tmp_path / "shared-data"
    host_path.mkdir()
    manifest = Manifest(
        root=root,
        extra_path_grants=(
            SandboxPathGrant(
                path="/mnt/shared-data",
                host_path=str(host_path),
                read_only=True,
            ),
        ),
    )
    matching_client = DockerSandboxClient(
        docker_client=_ResumeDockerClient(
            _ResumeContainer(
                status="running",
                mounts=[
                    {
                        "Type": "bind",
                        "Source": str(host_path),
                        "Destination": "/mnt/shared-data",
                        "RW": False,
                    }
                ],
            )
        )
    )
    state = DockerSandboxSessionState(
        manifest=manifest,
        snapshot=NoopSnapshot(id="snapshot"),
        image=DEFAULT_PYTHON_SANDBOX_IMAGE,
        container_id="container",
    )

    await matching_client.resume(state)

    mismatched_client = DockerSandboxClient(
        docker_client=_ResumeDockerClient(_ResumeContainer(status="running"))
    )
    with pytest.raises(ValueError, match="does not match the current trusted manifest"):
        await mismatched_client.resume(state)


@pytest.mark.asyncio
async def test_docker_resume_rejects_stale_bind_mount_for_path_only_grant(
    tmp_path: Path,
) -> None:
    host_path = tmp_path / "shared-data"
    host_path.mkdir()
    client = DockerSandboxClient(
        docker_client=_ResumeDockerClient(
            _ResumeContainer(
                status="running",
                mounts=[
                    {
                        "Type": "bind",
                        "Source": str(host_path),
                        "Destination": "/mnt/shared-data",
                        "RW": True,
                    }
                ],
            )
        )
    )
    state = DockerSandboxSessionState(
        manifest=Manifest(
            extra_path_grants=(SandboxPathGrant(path="/mnt/shared-data"),),
        ),
        snapshot=NoopSnapshot(id="snapshot"),
        image=DEFAULT_PYTHON_SANDBOX_IMAGE,
        container_id="container",
    )

    with pytest.raises(ValueError, match="not present in the current trusted manifest"):
        await client.resume(state)


@pytest.mark.asyncio
async def test_docker_resume_rejects_bind_mount_when_persisted_grants_are_removed(
    tmp_path: Path,
) -> None:
    host_path = tmp_path / "shared-data"
    host_path.mkdir()
    client = DockerSandboxClient(
        docker_client=_ResumeDockerClient(
            _ResumeContainer(
                status="running",
                mounts=[
                    {
                        "Type": "bind",
                        "Source": str(host_path),
                        "Destination": "/mnt/shared-data",
                        "RW": True,
                    }
                ],
            )
        )
    )
    state = DockerSandboxSessionState(
        manifest=Manifest(),
        snapshot=NoopSnapshot(id="snapshot"),
        image=DEFAULT_PYTHON_SANDBOX_IMAGE,
        container_id="container",
    )

    with pytest.raises(ValueError, match="not present in the current trusted manifest"):
        await client.resume(state)


@pytest.mark.asyncio
async def test_docker_resume_resets_workspace_readiness_when_container_is_recreated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = DockerSandboxClient(
        docker_client=cast(object, _ResumeDockerClient(docker.errors.NotFound("missing")))
    )
    replacement = _ResumeContainer(status="created", container_id="replacement")
    create_calls: list[tuple[str, Manifest | None, tuple[int, ...], str | None]] = []

    async def _fake_create_container(
        image: str,
        *,
        manifest: Manifest | None = None,
        exposed_ports: tuple[int, ...] = (),
        network_mode: str | None = None,
        session_id: uuid.UUID | None = None,
        labels: dict[str, str] | None = None,
    ) -> object:
        _ = session_id
        _ = labels
        create_calls.append((image, manifest, exposed_ports, network_mode))
        return replacement

    monkeypatch.setattr(client, "_create_container", _fake_create_container)

    resumed = await client.resume(
        DockerSandboxSessionState(
            manifest=Manifest(root="/workspace"),
            snapshot=NoopSnapshot(id="snapshot"),
            image=DEFAULT_PYTHON_SANDBOX_IMAGE,
            container_id="missing",
            workspace_root_ready=True,
            exposed_ports=(8765,),
        )
    )

    assert isinstance(resumed._inner, DockerSandboxSession)
    inner = resumed._inner
    assert inner.state.container_id == "replacement"
    assert inner.state.workspace_root_ready is False
    assert inner._workspace_root_ready is False
    assert inner.should_provision_manifest_accounts_on_resume() is True
    assert create_calls == [(DEFAULT_PYTHON_SANDBOX_IMAGE, inner.state.manifest, (8765,), None)]


@pytest.mark.asyncio
async def test_docker_resume_forwards_persisted_labels_when_recreating_container(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = DockerSandboxClient(
        docker_client=cast(object, _ResumeDockerClient(docker.errors.NotFound("missing")))
    )
    replacement = _ResumeContainer(status="created", container_id="replacement")
    labels = {"com.example.owner": "worker-123"}
    forwarded_labels: list[dict[str, str] | None] = []

    async def _fake_create_container(
        image: str,
        *,
        manifest: Manifest | None = None,
        exposed_ports: tuple[int, ...] = (),
        network_mode: str | None = None,
        session_id: uuid.UUID | None = None,
        labels: dict[str, str] | None = None,
    ) -> _ResumeContainer:
        _ = (image, manifest, exposed_ports, network_mode, session_id)
        forwarded_labels.append(labels)
        return replacement

    monkeypatch.setattr(client, "_create_container", _fake_create_container)

    resumed = await client.resume(
        DockerSandboxSessionState(
            manifest=Manifest(root="/workspace"),
            snapshot=NoopSnapshot(id="snapshot"),
            image=DEFAULT_PYTHON_SANDBOX_IMAGE,
            container_id="missing",
            labels=labels,
        )
    )

    assert isinstance(resumed._inner, DockerSandboxSession)
    assert forwarded_labels == [labels]


@pytest.mark.asyncio
async def test_docker_resume_reuses_container_with_matching_labels() -> None:
    labels = {"com.example.owner": "worker-123"}
    container = _ResumeContainer(
        status="running",
        labels={**labels, "com.example.extra": "preserved"},
    )
    client = DockerSandboxClient(docker_client=_ResumeDockerClient(container))
    state = DockerSandboxSessionState(
        manifest=Manifest(root="/workspace"),
        snapshot=NoopSnapshot(id="snapshot"),
        image=DEFAULT_PYTHON_SANDBOX_IMAGE,
        container_id=container.id,
        labels=labels,
    )

    resumed = await client.resume(state)

    assert isinstance(resumed._inner, DockerSandboxSession)
    assert resumed._inner._container is container


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "actual_labels",
    [{}, {"com.example.owner": "different"}],
    ids=["missing", "mismatched"],
)
async def test_docker_resume_rejects_mismatched_existing_labels(
    actual_labels: dict[str, str],
) -> None:
    expected_labels = {"com.example.owner": "worker-123"}
    container = _ResumeContainer(status="running", labels=actual_labels)
    client = DockerSandboxClient(docker_client=_ResumeDockerClient(container))
    state = DockerSandboxSessionState(
        manifest=Manifest(root="/workspace"),
        snapshot=NoopSnapshot(id="snapshot"),
        image=DEFAULT_PYTHON_SANDBOX_IMAGE,
        container_id=container.id,
        labels=expected_labels,
    )

    with pytest.raises(ValueError, match="labels"):
        await client.resume(state)


@pytest.mark.asyncio
async def test_docker_resume_recovers_workspace_workdir_for_direct_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    container = _ResumeContainer(status="running", workspace_exists=True)
    client = DockerSandboxClient(docker_client=_ResumeDockerClient(container))

    state = DockerSandboxSessionState(
        manifest=Manifest(root="/workspace"),
        snapshot=NoopSnapshot(id="snapshot"),
        image=DEFAULT_PYTHON_SANDBOX_IMAGE,
        container_id="container",
    )

    resumed = await client.resume(state)
    assert isinstance(resumed._inner, DockerSandboxSession)

    loop = asyncio.get_running_loop()

    def fake_run_in_executor(
        executor: object, func: Callable[[], object]
    ) -> asyncio.Future[object]:
        _ = executor
        future: asyncio.Future[object] = asyncio.Future()
        future.set_result(func())
        return future

    monkeypatch.setattr(loop, "run_in_executor", fake_run_in_executor)

    result = await resumed._inner._exec_internal("find", ".")

    assert result.ok()
    assert resumed._inner.state.workspace_root_ready is True
    assert resumed._inner._workspace_root_ready is True
    assert container.exec_calls == [
        {
            "cmd": ["test", "-d", "/workspace"],
            "demux": True,
            "workdir": None,
        },
        {
            "cmd": ["find", "."],
            "demux": True,
            "workdir": "/workspace",
        },
    ]


@pytest.mark.asyncio
async def test_docker_exists_returns_false_for_missing_container() -> None:
    session = DockerSandboxSession(
        docker_client=cast(object, _PositionalOnlyMissingDockerClient()),
        container=_ResumeContainer(status="running"),
        state=DockerSandboxSessionState(
            manifest=Manifest(root="/workspace"),
            snapshot=NoopSnapshot(id="snapshot"),
            image=DEFAULT_PYTHON_SANDBOX_IMAGE,
            container_id="missing",
        ),
    )

    assert await session.exists() is False


@pytest.mark.asyncio
async def test_docker_pty_exec_write_and_poll(monkeypatch: pytest.MonkeyPatch) -> None:
    api = _FakePtyApi()
    api.socket = _FakePtySocket(api, initial_chunks=[b"ready\n"])
    container = _FakePtyContainer(api)
    session = DockerSandboxSession(
        docker_client=object(),
        container=container,
        state=DockerSandboxSessionState(
            manifest=Manifest(root="/workspace"),
            snapshot=NoopSnapshot(id="snapshot"),
            image=DEFAULT_PYTHON_SANDBOX_IMAGE,
            container_id="container",
            workspace_root_ready=True,
        ),
    )
    monkeypatch.setattr(
        "agents.sandbox.sandboxes.docker.docker_socket.frames_iter",
        _fake_frames_iter,
    )

    started = await session.pty_exec_start(
        "python3",
        shell=False,
        tty=True,
        yield_time_s=0.25,
    )

    assert started.process_id is not None
    assert started.exit_code is None
    assert started.output == b"ready\n"
    assert len(api.exec_create_calls) == 1
    _assert_pty_exec_create_call(
        api.exec_create_calls[0],
        command_suffix=["python3"],
        tty=True,
    )
    assert api.exec_start_calls == [
        {
            "exec_id": "exec-123",
            "socket": True,
            "tty": True,
        }
    ]

    updated = await session.pty_write_stdin(
        session_id=started.process_id,
        chars="hello\n",
        yield_time_s=0.25,
    )

    assert updated.process_id is None
    assert updated.exit_code == 0
    assert updated.output == b"hello\n"
    assert api.socket.sent == [b"hello\n"]

    with pytest.raises(PtySessionNotFoundError):
        await session.pty_write_stdin(session_id=started.process_id, chars="")


@pytest.mark.asyncio
@pytest.mark.parametrize("closed", [False, True])
async def test_docker_late_pty_output(monkeypatch: pytest.MonkeyPatch, closed: bool) -> None:
    api = _FakePtyApi()
    api.socket._chunks.put(b"old")
    if closed:
        api.running = False
        api.exit_code = 7
        api.socket._chunks.put(None)
    container = _FakePtyContainer(api)
    session = DockerSandboxSession(
        docker_client=object(),
        container=container,
        state=DockerSandboxSessionState(
            manifest=Manifest(root="/workspace"),
            snapshot=NoopSnapshot(id="snapshot"),
            image=DEFAULT_PYTHON_SANDBOX_IMAGE,
            container_id="container",
            workspace_root_ready=True,
        ),
    )
    monkeypatch.setattr(docker_sandbox.docker_socket, "frames_iter", _fake_frames_iter)
    try:
        old = session.pty_exec_start("old", tty=True, yield_time_s=0)
        async with hold_pty_update(monkeypatch, docker_sandbox, session, old) as pending:
            replacement = _FakePtyApi()
            replacement.exec_id = "exec-new"
            container.client.api = replacement
            current = await session.pty_exec_start("sh", tty=True, yield_time_s=0)
            assert current.process_id == 1234

        update = await pending
        assert update.output == b"old"
        assert update.exit_code == (7 if closed else None)
        assert update.process_id is None
        assert not replacement.socket.closed
        assert 1234 in session._reserved_pty_process_ids
        fresh = await session.pty_write_stdin(session_id=1234, chars="fresh\n", yield_time_s=2)
        assert replacement.socket.sent == [b"fresh\n"]
        assert fresh.output == b"fresh\n"
        assert fresh.exit_code == 0
    finally:
        await session.pty_terminate_all()


@pytest.mark.asyncio
async def test_docker_pty_exec_uses_native_docker_user_without_sudo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = _FakePtyApi()
    container = _FakePtyContainer(api)
    session = DockerSandboxSession(
        docker_client=object(),
        container=container,
        state=DockerSandboxSessionState(
            manifest=Manifest(root="/workspace"),
            snapshot=NoopSnapshot(id="snapshot"),
            image=DEFAULT_PYTHON_SANDBOX_IMAGE,
            container_id="container",
            workspace_root_ready=True,
        ),
    )
    monkeypatch.setattr(
        "agents.sandbox.sandboxes.docker.docker_socket.frames_iter",
        _fake_frames_iter,
    )

    started = await session.pty_exec_start(
        "whoami",
        shell=False,
        user="sandbox-user",
        yield_time_s=0,
    )

    assert started.process_id is not None
    assert len(api.exec_create_calls) == 1
    _assert_pty_exec_create_call(
        api.exec_create_calls[0],
        command_suffix=["whoami"],
        tty=False,
    )
    assert api.exec_create_calls[0]["user"] == "sandbox-user"
    pty_pid_path = cast(list[str], api.exec_create_calls[0]["cmd"])[5]
    assert container.exec_calls == [
        {
            "cmd": [
                "sh",
                "-lc",
                docker_sandbox._PREPARE_USER_PTY_PID_SCRIPT,
                "sh",
                pty_pid_path,
                "sandbox-user",
            ],
            "demux": True,
            "workdir": "/workspace",
        }
    ]
    await session.pty_terminate_all()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "sendall_error",
    [
        BrokenPipeError(),
        OSError(errno.EPIPE, "broken pipe"),
    ],
)
async def test_docker_pty_write_stdin_ignores_closed_socket_errors_and_returns_exit(
    monkeypatch: pytest.MonkeyPatch,
    sendall_error: OSError,
) -> None:
    api = _FakePtyApi()
    api.socket = _FakePtySocket(api, initial_chunks=[b"ready\n"])
    container = _FakePtyContainer(api)
    session = DockerSandboxSession(
        docker_client=object(),
        container=container,
        state=DockerSandboxSessionState(
            manifest=Manifest(root="/workspace"),
            snapshot=NoopSnapshot(id="snapshot"),
            image=DEFAULT_PYTHON_SANDBOX_IMAGE,
            container_id="container",
            workspace_root_ready=True,
        ),
    )
    monkeypatch.setattr(
        "agents.sandbox.sandboxes.docker.docker_socket.frames_iter",
        _fake_frames_iter,
    )

    started = await session.pty_exec_start(
        "python3",
        shell=False,
        tty=True,
        yield_time_s=0.25,
    )

    assert started.process_id is not None

    def _sendall(_payload: bytes) -> None:
        raise sendall_error

    api.running = False
    api.exit_code = 0
    api.socket._chunks.put(b"tail\n")
    api.socket._chunks.put(None)
    monkeypatch.setattr(api.socket, "sendall", _sendall)

    updated = await session.pty_write_stdin(
        session_id=started.process_id,
        chars="hello\n",
        yield_time_s=0.25,
    )

    assert updated.process_id is None
    assert updated.exit_code == 0
    assert updated.output == b"tail\n"


@pytest.mark.asyncio
async def test_docker_pty_non_tty_rejects_stdin_and_stop_cleans_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = _FakePtyApi()
    api.socket = _FakePtySocket(api, initial_chunks=[b"stdout\n", b"stderr\n"])
    container = _FakePtyContainer(api)
    session = DockerSandboxSession(
        docker_client=object(),
        container=container,
        state=DockerSandboxSessionState(
            manifest=Manifest(root="/workspace"),
            snapshot=NoopSnapshot(id="snapshot"),
            image=DEFAULT_PYTHON_SANDBOX_IMAGE,
            container_id="container",
            workspace_root_ready=True,
        ),
    )
    monkeypatch.setattr(
        "agents.sandbox.sandboxes.docker.docker_socket.frames_iter",
        _fake_frames_iter,
    )

    started = await session.pty_exec_start(
        "sh",
        "-c",
        "sleep 30",
        shell=False,
        tty=False,
        yield_time_s=0.25,
    )

    assert started.process_id is not None
    assert started.exit_code is None
    assert started.output == b"stdout\nstderr\n"
    assert api.socket.shutdown_calls == [socket.SHUT_WR]

    with pytest.raises(RuntimeError, match="stdin is not available for this process"):
        await session.pty_write_stdin(session_id=started.process_id, chars="hello")

    await session.stop()

    assert api.socket.closed is True
    assert len(container.exec_calls) == 2
    _assert_pty_kill_call(container.exec_calls[0])
    assert container.exec_calls[1]["cmd"] == [
        "rm",
        "-rf",
        "--",
        cast(list[str], api.exec_create_calls[0]["cmd"])[5],
    ]

    with pytest.raises(PtySessionNotFoundError):
        await session.pty_write_stdin(session_id=started.process_id, chars="")


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["exec_create", "exec_start"])
async def test_docker_pty_exec_start_times_out_blocking_docker_startup(
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    api = _FakePtyApi()
    container = _FakePtyContainer(api)
    session = DockerSandboxSession(
        docker_client=object(),
        container=container,
        state=DockerSandboxSessionState(
            manifest=Manifest(root="/workspace"),
            snapshot=NoopSnapshot(id="snapshot"),
            image=DEFAULT_PYTHON_SANDBOX_IMAGE,
            container_id="container",
            workspace_root_ready=True,
        ),
    )

    original = getattr(api, operation)

    def _delayed_operation(*args: object, **kwargs: object) -> object:
        time.sleep(0.2)
        return original(*args, **kwargs)

    monkeypatch.setattr(api, operation, _delayed_operation)

    with pytest.raises(ExecTimeoutError):
        await session.pty_exec_start(
            "python3",
            shell=False,
            tty=True,
            timeout=0.01,
            yield_time_s=0.01,
        )

    assert len(container.exec_calls) == 2
    _assert_pty_kill_call(container.exec_calls[0])
    assert container.exec_calls[1]["cmd"] == [
        "rm",
        "-rf",
        "--",
        cast(list[str], container.exec_calls[0]["cmd"])[4],
    ]


@pytest.mark.asyncio
async def test_docker_pty_exec_returns_exit_code_for_fast_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = _FakePtyApi()
    api.running = False
    api.exit_code = 0
    api.socket = _FakePtySocket(api, initial_chunks=[b"done\n"])
    api.socket._chunks.put(None)
    container = _FakePtyContainer(api)
    session = DockerSandboxSession(
        docker_client=object(),
        container=container,
        state=DockerSandboxSessionState(
            manifest=Manifest(root="/workspace"),
            snapshot=NoopSnapshot(id="snapshot"),
            image=DEFAULT_PYTHON_SANDBOX_IMAGE,
            container_id="container",
            workspace_root_ready=True,
        ),
    )
    monkeypatch.setattr(
        "agents.sandbox.sandboxes.docker.docker_socket.frames_iter",
        _fake_frames_iter,
    )

    started = await session.pty_exec_start(
        "sh",
        "-c",
        "printf done",
        shell=False,
        tty=False,
        yield_time_s=0.25,
    )

    assert started.process_id is None
    assert started.exit_code == 0
    assert started.output == b"done\n"
    assert container.exec_calls == [
        {
            "cmd": [
                "rm",
                "-rf",
                "--",
                cast(list[str], api.exec_create_calls[0]["cmd"])[5],
            ],
            "demux": True,
            "workdir": "/workspace",
        }
    ]


@pytest.mark.asyncio
async def test_docker_pty_exec_waits_for_socket_drain_after_process_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = _FakePtyApi()
    api.running = False
    api.exit_code = 0
    api.socket = _FakePtySocket(api)
    container = _FakePtyContainer(api)
    session = DockerSandboxSession(
        docker_client=object(),
        container=container,
        state=DockerSandboxSessionState(
            manifest=Manifest(root="/workspace"),
            snapshot=NoopSnapshot(id="snapshot"),
            image=DEFAULT_PYTHON_SANDBOX_IMAGE,
            container_id="container",
            workspace_root_ready=True,
        ),
    )
    release_output = threading.Event()
    original_exec_inspect = api.exec_inspect

    def _exec_inspect(exec_id: str) -> dict[str, object]:
        release_output.set()
        return original_exec_inspect(exec_id)

    def _delayed_frames_iter(socket: _FakePtySocket, *, tty: bool) -> object:
        _ = tty
        assert release_output.wait(timeout=1)
        yield 1, b"done\n"

    monkeypatch.setattr(api, "exec_inspect", _exec_inspect)
    monkeypatch.setattr(
        "agents.sandbox.sandboxes.docker.docker_socket.frames_iter",
        _delayed_frames_iter,
    )

    started = await session.pty_exec_start(
        "sh",
        "-c",
        "printf done",
        shell=False,
        tty=False,
        yield_time_s=0.25,
    )

    assert started.process_id is None
    assert started.exit_code == 0
    assert started.output == b"done\n"
    assert container.exec_calls == [
        {
            "cmd": [
                "rm",
                "-rf",
                "--",
                cast(list[str], api.exec_create_calls[0]["cmd"])[5],
            ],
            "demux": True,
            "workdir": "/workspace",
        }
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("acquisition", ["create", "replacement"])
async def test_created_session_cleanup_keeps_acquired_resource_targets(
    monkeypatch: pytest.MonkeyPatch,
    acquisition: str,
) -> None:
    manifest = Manifest(
        entries={
            "data": S3Mount(
                bucket="synthetic", mount_strategy=DockerVolumeMountStrategy(driver="rclone")
            )
        }
    )
    container = _StartedContainer()
    volume = _DeleteVolume()
    transport = _DeleteDockerClient(container=container, volumes={})
    client = DockerSandboxClient(docker_client=cast(object, transport))
    acquired_volumes: list[str] = []

    async def create_container(
        *args: object, session_id: uuid.UUID | None = None, **kwargs: object
    ) -> _StartedContainer:
        assert session_id is not None
        acquired_volumes.extend(
            docker_sandbox._docker_volume_names_for_manifest(manifest, session_id=session_id)
        )
        transport.volumes.set(acquired_volumes[0], volume)
        return container

    monkeypatch.setattr(client, "_create_container", create_container)
    if acquisition == "create":
        session = await client.create(
            manifest=manifest, options=DockerSandboxClientOptions(DEFAULT_PYTHON_SANDBOX_IMAGE)
        )
    else:
        monkeypatch.setattr(client, "get_container", lambda container_id: None)
        session = await client.resume(
            DockerSandboxSessionState(
                image=DEFAULT_PYTHON_SANDBOX_IMAGE,
                container_id="missing-original",
                manifest=manifest,
                snapshot=NoopSnapshot(id="synthetic"),
            )
        )
    session.state.container_id = "updated-provider-state"
    session.state.session_id = uuid.uuid4()
    session.state.manifest = Manifest(root="/updated")
    await client.delete(session)

    assert transport.containers.get_calls == [container.id]
    assert container.remove_calls == [{}]
    assert transport.volumes.get_calls == acquired_volumes
    assert volume.remove_calls == 1


@pytest.mark.asyncio
async def test_existing_live_session_cleanup_keeps_live_container_target() -> None:
    container = _DeleteContainer()
    transport = _DeleteDockerClient(container=container, volumes={})
    state = DockerSandboxSessionState(
        image=DEFAULT_PYTHON_SANDBOX_IMAGE,
        container_id=container.id,
        manifest=Manifest(),
        snapshot=NoopSnapshot(id="synthetic"),
    )
    session = SandboxSession(
        DockerSandboxSession(
            docker_client=cast(object, transport), container=cast(object, container), state=state
        )
    )
    state.container_id = "updated-provider-state"
    await DockerSandboxClient(docker_client=cast(object, transport)).delete(session)
    assert transport.containers.get_calls == [container.id]
    assert container.remove_calls == [{}]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("archived_mode", "expected_mode"),
    [(0o4755, 0o755), (0o2640, 0o640), (0o660, 0o660)],
)
async def test_docker_hydrate_suppresses_regular_file_privilege_bits(
    tmp_path: Path, archived_mode: int, expected_mode: int
) -> None:
    # Inspect inert headers at the provider transport boundary; never execute or extract them.
    host_root = tmp_path / "container"
    (host_root / "workspace").mkdir(parents=True)
    session = _HostBackedDockerSession(host_root=host_root, manifest=Manifest(root="/workspace"))
    source = io.BytesIO()
    with tarfile.open(fileobj=source, mode="w") as archive:
        directory = tarfile.TarInfo("shared")
        directory.type = tarfile.DIRTYPE
        directory.mode = 0o3770
        archive.addfile(directory)
        member = tarfile.TarInfo("shared/notes.txt")
        member.mode = archived_mode
        member.uid = 12345
        member.gid = 23456
        member.uname = "synthetic-worker"
        member.gname = "synthetic-team"
        member.size = 5
        archive.addfile(member, io.BytesIO(b"notes"))

    async def inspect_archive(
        *, cmd: list[str], stream: io.IOBase, error_path: Path, user: object = None
    ) -> None:
        assert cmd == ["tar", "-x", "-C", "/workspace"]
        with tarfile.open(fileobj=stream, mode="r:*") as archive:
            assert archive.getmember("shared").mode == 0o3770
            member = archive.getmember("shared/notes.txt")
            assert member.mode == expected_mode
            assert (member.uid, member.gid) == (12345, 23456)
            assert (member.uname, member.gname) == ("synthetic-worker", "synthetic-team")
            payload = archive.extractfile(member)
            assert payload is not None
            assert payload.read() == b"notes"

    session._stream_into_exec = inspect_archive  # type: ignore[method-assign]
    await session.hydrate_workspace(_RejectUnboundedRead(source.getvalue()))
