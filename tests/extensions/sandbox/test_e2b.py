from __future__ import annotations

import asyncio
import base64
import builtins
import inspect
import io
import logging
import shlex
import sys
import tarfile
import uuid
from collections.abc import AsyncIterator, Coroutine
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import Any, Literal, cast

import pytest
from pydantic import Field, PrivateAttr

import agents.extensions.sandbox.e2b.sandbox as e2b_module
from agents.exceptions import ModelRefusalError
from agents.extensions.sandbox._rclone import (
    ensure_rclone as _ensure_rclone,
    rclone_pattern_for_session as _rclone_pattern_for_session,
)
from agents.extensions.sandbox.e2b.mounts import (
    E2BCloudBucketMountStrategy,
    _assert_e2b_session,
    _ensure_fuse_support,
)
from agents.extensions.sandbox.e2b.sandbox import (
    E2BSandboxClient,
    E2BSandboxClientOptions,
    E2BSandboxSession,
    E2BSandboxSessionState,
    _E2BPtyProcessEntry,
)
from agents.sandbox import Manifest
from agents.sandbox.entries import (
    BaseEntry,
    Dir,
    File,
    InContainerMountStrategy,
    LocalDir,
    Mount,
    MountpointMountPattern,
    RcloneMountPattern,
    S3Mount,
)
from agents.sandbox.entries.mounts.base import InContainerMountAdapter
from agents.sandbox.errors import (
    ExecTimeoutError,
    ExecTransportError,
    InvalidManifestPathError,
    MountConfigError,
    PtySessionNotFoundError,
    WorkspaceArchiveReadError,
    WorkspaceArchiveWriteError,
    WorkspaceStartError,
)
from agents.sandbox.files import EntryKind
from agents.sandbox.materialization import MaterializedFile
from agents.sandbox.session import (
    CallbackSink,
    ChainedSink,
    Instrumentation,
    SandboxSessionEvent,
    WorkspaceJsonlSink,
)
from agents.sandbox.session.base_sandbox_session import BaseSandboxSession
from agents.sandbox.session.dependencies import Dependencies
from agents.sandbox.session.pty_types import PtyExecUpdate
from agents.sandbox.session.runtime_helpers import (
    RESOLVE_WORKSPACE_PATH_COMMAND,
    WORKSPACE_FINGERPRINT_HELPER,
)
from agents.sandbox.session.sandbox_session import SandboxSession
from agents.sandbox.snapshot import LocalSnapshotSpec, NoopSnapshot, SnapshotBase
from agents.sandbox.types import ExecResult, User


def test_e2b_package_re_exports_backend_symbols() -> None:
    package_module = __import__(
        "agents.extensions.sandbox.e2b",
        fromlist=["E2BCloudBucketMountStrategy", "E2BSandboxClient"],
    )

    assert package_module.E2BCloudBucketMountStrategy is E2BCloudBucketMountStrategy
    assert package_module.E2BSandboxClient is E2BSandboxClient


def test_e2b_extension_re_exports_cloud_bucket_strategy() -> None:
    package_module = __import__(
        "agents.extensions.sandbox",
        fromlist=["E2BCloudBucketMountStrategy"],
    )

    assert package_module.E2BCloudBucketMountStrategy is E2BCloudBucketMountStrategy


def test_e2b_mount_strategy_type_and_default_pattern() -> None:
    strategy = E2BCloudBucketMountStrategy()

    assert strategy.type == "e2b_cloud_bucket"
    assert isinstance(strategy.pattern, RcloneMountPattern)
    assert strategy.pattern.mode == "fuse"


def test_e2b_mount_strategy_round_trips_through_manifest() -> None:
    manifest = Manifest.model_validate(
        {
            "root": "/workspace",
            "entries": {
                "bucket": {
                    "type": "s3_mount",
                    "bucket": "my-bucket",
                    "mount_strategy": {"type": "e2b_cloud_bucket"},
                }
            },
        }
    )

    mount = manifest.entries["bucket"]
    assert isinstance(mount, S3Mount)
    assert isinstance(mount.mount_strategy, E2BCloudBucketMountStrategy)


def test_e2b_session_guard_rejects_wrong_type() -> None:
    class _WrongSession:
        pass

    with pytest.raises(MountConfigError, match="E2BSandboxSession"):
        _assert_e2b_session(_WrongSession())  # type: ignore[arg-type]


def test_e2b_session_guard_accepts_correct_type() -> None:
    _assert_e2b_session(_FakeMountSession())


@pytest.mark.asyncio
async def test_e2b_ensure_fuse_uses_root_chmod() -> None:
    session = _FakeMountSession([_exec_ok(), _exec_ok()])

    await _ensure_fuse_support(session)

    assert session.exec_calls == [
        (
            "sh -lc test -c /dev/fuse && grep -qw fuse /proc/filesystems && "
            "(command -v fusermount3 >/dev/null 2>&1 || command -v fusermount >/dev/null 2>&1)"
        ),
        (
            "sudo -u root -- sh -lc chmod a+rw /dev/fuse && "
            "touch /etc/fuse.conf && "
            "(grep -qxF user_allow_other /etc/fuse.conf || "
            "printf '\\nuser_allow_other\\n' >> /etc/fuse.conf)"
        ),
    ]


@pytest.mark.asyncio
async def test_e2b_ensure_rclone_installs_verified_release() -> None:
    session = _FakeMountSession(
        [
            _exec_fail(),  # rclone missing
            _exec_ok(),  # apt-get present
            _exec_ok(stdout=b"x86_64\n"),  # supported release architecture
            _exec_ok(),  # apt-get update succeeds
            _exec_ok(),  # prerequisite install succeeds
            _exec_ok(),  # verified rclone install succeeds
            _exec_ok(),  # rclone now present
        ]
    )

    await _ensure_rclone(session)

    assert session.exec_calls[:2] == [
        "sh -lc command -v rclone >/dev/null 2>&1 || test -x /usr/local/bin/rclone",
        "sh -lc command -v apt-get >/dev/null 2>&1",
    ]
    assert session.exec_calls[2] == "uname -m"
    assert session.exec_calls[3] == (
        "sudo -u root -- sh -lc DEBIAN_FRONTEND=noninteractive "
        "DEBCONF_NOWARNINGS=yes apt-get -o Dpkg::Use-Pty=0 update -qq"
    )
    assert session.exec_calls[4] == (
        "sudo -u root -- sh -lc DEBIAN_FRONTEND=noninteractive "
        "DEBCONF_NOWARNINGS=yes apt-get -o Dpkg::Use-Pty=0 install -y -qq "
        "ca-certificates coreutils curl unzip"
    )
    assert session.exec_calls[5].startswith("sudo -u root -- sh -lc set -eu\n")
    assert "sha256sum --check --strict -" in session.exec_calls[5]
    assert "rclone.org/install.sh" not in session.exec_calls[5]
    assert session.exec_calls[6] == (
        "sh -lc command -v rclone >/dev/null 2>&1 || test -x /usr/local/bin/rclone"
    )


@pytest.mark.asyncio
async def test_e2b_rclone_pattern_adds_fuse_access_args() -> None:
    session = _FakeMountSession([_exec_ok(stdout=b"1000\n1000\n")])

    pattern = await _rclone_pattern_for_session(session, RcloneMountPattern(mode="fuse"))

    assert pattern.extra_args == ["--allow-other", "--uid", "1000", "--gid", "1000"]


@pytest.mark.asyncio
async def test_e2b_rclone_pattern_preserves_explicit_access_args() -> None:
    session = _FakeMountSession([_exec_ok(stdout=b"1000\n1000\n")])
    source_pattern = RcloneMountPattern(
        mode="fuse",
        extra_args=["--allow-other", "--uid", "123", "--gid", "456", "--buffer-size", "0"],
    )

    pattern = await _rclone_pattern_for_session(session, source_pattern)

    assert pattern.extra_args == [
        "--allow-other",
        "--uid",
        "123",
        "--gid",
        "456",
        "--buffer-size",
        "0",
    ]


class _FakeE2BResult:
    def __init__(self, *, stdout: str = "", stderr: str = "", exit_code: int = 0) -> None:
        self.stdout = stdout
        self.stderr = stderr
        self.exit_code = exit_code


class _FakeE2BCommandExitException(Exception):
    def __init__(self, *, exit_code: int) -> None:
        super().__init__(f"command exited with {exit_code}")
        self.exit_code = exit_code


class _FakeE2BAsyncCommandHandle:
    def __init__(
        self,
        *,
        result_exit_code: int = 0,
        initial_exit_code: int | None = None,
        wait_delay_s: float = 0,
        wait_error: BaseException | None = None,
        wait_never: bool = False,
        wait_until_released: bool = False,
    ) -> None:
        self.exit_code = initial_exit_code
        self.result_exit_code = result_exit_code
        self.wait_delay_s = wait_delay_s
        self.wait_error = wait_error
        self.wait_never = wait_never
        self.wait_until_released = wait_until_released
        self.wait_calls = 0
        self.wait_cancelled = False
        self.kill_calls = 0
        self._wait_released = asyncio.Event()

    async def wait(self) -> _FakeE2BResult:
        self.wait_calls += 1
        try:
            if self.wait_never:
                await asyncio.Event().wait()
            if self.wait_until_released:
                await self._wait_released.wait()
            if self.wait_delay_s:
                await asyncio.sleep(self.wait_delay_s)
            if self.wait_error is not None:
                raise self.wait_error
            self.exit_code = self.result_exit_code
            return _FakeE2BResult(exit_code=self.result_exit_code)
        except asyncio.CancelledError:
            self.wait_cancelled = True
            raise

    async def kill(self) -> bool:
        self.kill_calls += 1
        self.exit_code = 0
        return True

    def release_wait(self) -> None:
        self._wait_released.set()


class _FakeE2BFiles:
    def __init__(self) -> None:
        self.make_dir_calls: list[tuple[str, float | None]] = []
        self.make_dir_error: BaseException | None = None

    async def write(
        self,
        path: str,
        data: bytes,
        request_timeout: float | None = None,
    ) -> None:
        _ = (path, data, request_timeout)

    async def remove(self, path: str, request_timeout: float | None = None) -> None:
        _ = (path, request_timeout)

    async def make_dir(self, path: str, request_timeout: float | None = None) -> bool:
        self.make_dir_calls.append((path, request_timeout))
        if self.make_dir_error is not None:
            raise self.make_dir_error
        return True

    async def read(self, path: str, format: str = "bytes") -> bytes:
        _ = (path, format)
        return b""


class _FakeE2BCommands:
    def __init__(self) -> None:
        self.exec_root_ready = False
        self.calls: list[dict[str, object]] = []
        self.mkdir_result: _FakeE2BResult | None = None
        self.next_result = _FakeE2BResult()
        self.background_calls: list[dict[str, object]] = []
        self.background_error: BaseException | None = None
        self.next_async_command_handle: _FakeE2BAsyncCommandHandle | None = None
        self.async_command_stdout_chunks: list[bytes | str] = []

    async def run(
        self,
        command: str,
        background: bool | None = None,
        envs: dict[str, str] | None = None,
        user: str | None = None,
        cwd: str | None = None,
        on_stdout: object | None = None,
        on_stderr: object | None = None,
        stdin: bool | None = None,
        timeout: float | None = None,
        request_timeout: float | None = None,
    ) -> object:
        _ = request_timeout
        if background:
            if self.background_error is not None:
                raise self.background_error
            _ = on_stderr
            self.background_calls.append(
                {
                    "command": command,
                    "timeout": timeout,
                    "cwd": cwd,
                    "envs": envs,
                    "stdin": stdin,
                    "user": user,
                    "background": background,
                }
            )
            if callable(on_stdout):
                for chunk in self.async_command_stdout_chunks:
                    result = on_stdout(chunk)
                    if inspect.isawaitable(result):
                        await result

            return self.next_async_command_handle or _FakeE2BAsyncCommandHandle()

        self.calls.append(
            {
                "command": command,
                "timeout": timeout,
                "cwd": cwd,
                "envs": envs,
                "user": user,
            }
        )
        parts = shlex.split(command)
        if _is_helper_install_command(command):
            return _FakeE2BResult()
        if _is_helper_present_command(command):
            return _FakeE2BResult()
        if tuple(parts[:4]) == RESOLVE_WORKSPACE_PATH_COMMAND:
            return _FakeE2BResult(stdout=parts[5])
        if parts and parts[0] == str(WORKSPACE_FINGERPRINT_HELPER.install_path):
            return _FakeE2BResult(
                stdout='{"fingerprint":"fake-workspace-fingerprint","version":"workspace_tar_sha256_v1"}\n'
            )
        if command == "test -d /workspace" and cwd in (None, "/"):
            exit_code = 0 if self.exec_root_ready else 1
            return _FakeE2BResult(exit_code=exit_code)
        if command == "mkdir -p -- /workspace" and cwd == "/":
            result = self.mkdir_result or _FakeE2BResult()
            if result.exit_code == 0:
                self.exec_root_ready = True
            self.mkdir_result = None
            return result
        if cwd == "/workspace" and not self.exec_root_ready:
            raise ValueError("cwd '/workspace' does not exist")
        result = self.next_result
        self.next_result = _FakeE2BResult()
        return result


class _FakeE2BPtyHandle(_FakeE2BAsyncCommandHandle):
    def __init__(
        self,
        *,
        result_exit_code: int = 0,
        wait_delay_s: float = 0,
        wait_error: BaseException | None = None,
        wait_never: bool = True,
    ) -> None:
        super().__init__(
            result_exit_code=result_exit_code,
            wait_delay_s=wait_delay_s,
            wait_error=wait_error,
            wait_never=wait_never,
        )
        self.pid = "pty-123"
        self.stdin_payloads: list[bytes] = []


class _FakeE2BPty:
    def __init__(self) -> None:
        self.handle = _FakeE2BPtyHandle()
        self.on_data: object | None = None
        self.stdin_output_chunks: list[bytes | str] = []
        self.create_error: BaseException | None = None
        self.send_stdin_error: BaseException | None = None

    async def create(
        self,
        *,
        size: object,
        cwd: str | None = None,
        envs: dict[str, str] | None = None,
        timeout: float | None = None,
        on_data: object | None = None,
    ) -> _FakeE2BPtyHandle:
        _ = (size, cwd, envs, timeout)
        if self.create_error is not None:
            raise self.create_error
        self.on_data = on_data
        return self.handle

    async def send_stdin(
        self,
        pid: object,
        data: bytes,
        request_timeout: float | None = None,
    ) -> None:
        _ = (pid, request_timeout)
        if self.send_stdin_error is not None:
            raise self.send_stdin_error
        self.handle.stdin_payloads.append(data)
        if callable(self.on_data):
            for chunk in self.stdin_output_chunks:
                result = self.on_data(chunk)
                if inspect.isawaitable(result):
                    await result
            self.stdin_output_chunks.clear()


class _FakeE2BSandbox:
    def __init__(self) -> None:
        self.sandbox_id = "sb-123"
        self.files = _FakeE2BFiles()
        self.commands = _FakeE2BCommands()
        self.pty = _FakeE2BPty()
        self.created_snapshot_id = "snap-123"
        self.pause_error: BaseException | None = None
        self.kill_error: BaseException | None = None
        self.pause_calls = 0
        self.kill_calls = 0

    async def pause(self) -> None:
        self.pause_calls += 1
        if self.pause_error is not None:
            raise self.pause_error
        return

    async def kill(self) -> None:
        self.kill_calls += 1
        if self.kill_error is not None:
            raise self.kill_error
        return

    async def is_running(self, request_timeout: float | None = None) -> bool:
        _ = request_timeout
        return True

    def get_host(self, port: int) -> str:
        return f"{port}-{self.sandbox_id}.sandbox.example.test"

    async def create_snapshot(self) -> object:
        return type("SnapshotInfo", (), {"snapshot_id": self.created_snapshot_id})()


class _FakeMountSession(BaseSandboxSession):
    __name__ = "E2BSandboxSession"

    def __init__(self, results: list[ExecResult] | None = None) -> None:
        self.state = E2BSandboxSessionState(
            session_id=uuid.uuid4(),
            manifest=Manifest(root="/workspace"),
            snapshot=NoopSnapshot(id="snapshot"),
            sandbox_id="sb-123",
        )
        self._results = list(results or [])
        self.exec_calls: list[str] = []

    async def _exec_internal(
        self,
        *command: str | Path,
        timeout: float | None = None,
    ) -> ExecResult:
        _ = timeout
        cmd_str = " ".join(str(c) for c in command)
        self.exec_calls.append(cmd_str)
        if self._results:
            return self._results.pop(0)
        return ExecResult(stdout=b"", stderr=b"", exit_code=0)

    async def read(self, path: Path, *, user: str | User | None = None) -> io.IOBase:
        _ = (path, user)
        return io.BytesIO(b"")

    async def write(self, path: Path, data: io.IOBase, *, user: str | User | None = None) -> None:
        _ = (path, data, user)

    async def persist_workspace(self) -> io.IOBase:
        raise AssertionError("not expected")

    async def hydrate_workspace(self, data: io.IOBase) -> None:
        _ = data
        raise AssertionError("not expected")

    async def running(self) -> bool:
        return True


_FakeMountSession.__name__ = "E2BSandboxSession"


def _exec_ok(stdout: bytes = b"") -> ExecResult:
    return ExecResult(stdout=stdout, stderr=b"", exit_code=0)


def _exec_fail() -> ExecResult:
    return ExecResult(stdout=b"", stderr=b"", exit_code=1)


class _RestorableSnapshot(SnapshotBase):
    type: Literal["test-restorable-e2b"] = "test-restorable-e2b"
    payload: bytes = b"restored"

    async def persist(self, data: io.IOBase, *, dependencies: Dependencies | None = None) -> None:
        _ = (data, dependencies)

    async def restore(self, *, dependencies: Dependencies | None = None) -> io.IOBase:
        _ = dependencies
        return io.BytesIO(self.payload)

    async def restorable(self, *, dependencies: Dependencies | None = None) -> bool:
        _ = dependencies
        return True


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
    type: str = "recording_mount"
    mount_strategy: InContainerMountStrategy = Field(
        default_factory=lambda: InContainerMountStrategy(pattern=MountpointMountPattern())
    )
    _mounted_paths: list[Path] = PrivateAttr(default_factory=list)
    _unmounted_paths: list[Path] = PrivateAttr(default_factory=list)
    _events: list[tuple[str, str]] = PrivateAttr(default_factory=list)

    def bind_events(self, events: list[tuple[str, str]]) -> _RecordingMount:
        self._events = events
        return self

    def supported_in_container_patterns(
        self,
    ) -> tuple[builtins.type[MountpointMountPattern], ...]:
        return (MountpointMountPattern,)

    def build_docker_volume_driver_config(
        self,
        strategy: object,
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
                _ = (strategy, session, base_dir)
                path = mount._resolve_mount_path(session, dest)
                mount._events.append(("mount", path.as_posix()))
                mount._mounted_paths.append(path)
                return []

            async def deactivate(
                self,
                strategy: InContainerMountStrategy,
                session: BaseSandboxSession,
                dest: Path,
                base_dir: Path,
            ) -> None:
                _ = (strategy, session, base_dir)
                path = mount._resolve_mount_path(session, dest)
                mount._events.append(("unmount", path.as_posix()))
                mount._unmounted_paths.append(path)

            async def teardown_for_snapshot(
                self,
                strategy: InContainerMountStrategy,
                session: BaseSandboxSession,
                path: Path,
            ) -> None:
                _ = (strategy, session)
                mount._events.append(("unmount", path.as_posix()))
                mount._unmounted_paths.append(path)

            async def restore_after_snapshot(
                self,
                strategy: InContainerMountStrategy,
                session: BaseSandboxSession,
                path: Path,
            ) -> None:
                _ = (strategy, session)
                mount._events.append(("mount", path.as_posix()))
                mount._mounted_paths.append(path)

        return _Adapter(self)


class _FailingUnmountMount(_RecordingMount):
    type: str = "failing_unmount_mount"

    def in_container_adapter(self) -> InContainerMountAdapter:
        mount = self
        base_adapter = super().in_container_adapter()

        class _Adapter(InContainerMountAdapter):
            def validate(self, strategy: InContainerMountStrategy) -> None:
                base_adapter.validate(strategy)

            async def activate(
                self,
                strategy: InContainerMountStrategy,
                session: BaseSandboxSession,
                dest: Path,
                base_dir: Path,
            ) -> list[MaterializedFile]:
                return await base_adapter.activate(strategy, session, dest, base_dir)

            async def deactivate(
                self,
                strategy: InContainerMountStrategy,
                session: BaseSandboxSession,
                dest: Path,
                base_dir: Path,
            ) -> None:
                _ = (strategy, session, base_dir)
                path = mount._resolve_mount_path(session, dest)
                mount._events.append(("unmount_fail", path.as_posix()))
                raise RuntimeError("boom while unmounting second mount")

            async def teardown_for_snapshot(
                self,
                strategy: InContainerMountStrategy,
                session: BaseSandboxSession,
                path: Path,
            ) -> None:
                _ = (strategy, session)
                mount._events.append(("unmount_fail", path.as_posix()))
                raise RuntimeError("boom while unmounting second mount")

            async def restore_after_snapshot(
                self,
                strategy: InContainerMountStrategy,
                session: BaseSandboxSession,
                path: Path,
            ) -> None:
                await base_adapter.restore_after_snapshot(strategy, session, path)

        return _Adapter(self)


class _FailingRemountMount(_RecordingMount):
    type: str = "failing_remount_mount"

    def in_container_adapter(self) -> InContainerMountAdapter:
        mount = self
        base_adapter = super().in_container_adapter()

        class _Adapter(InContainerMountAdapter):
            def validate(self, strategy: InContainerMountStrategy) -> None:
                base_adapter.validate(strategy)

            async def activate(
                self,
                strategy: InContainerMountStrategy,
                session: BaseSandboxSession,
                dest: Path,
                base_dir: Path,
            ) -> list[MaterializedFile]:
                _ = (strategy, session, base_dir)
                path = mount._resolve_mount_path(session, dest)
                mount._events.append(("mount_fail", path.as_posix()))
                raise RuntimeError("boom while remounting second mount")

            async def deactivate(
                self,
                strategy: InContainerMountStrategy,
                session: BaseSandboxSession,
                dest: Path,
                base_dir: Path,
            ) -> None:
                return await base_adapter.deactivate(strategy, session, dest, base_dir)

            async def teardown_for_snapshot(
                self,
                strategy: InContainerMountStrategy,
                session: BaseSandboxSession,
                path: Path,
            ) -> None:
                await base_adapter.teardown_for_snapshot(strategy, session, path)

            async def restore_after_snapshot(
                self,
                strategy: InContainerMountStrategy,
                session: BaseSandboxSession,
                path: Path,
            ) -> None:
                _ = (strategy, session)
                mount._events.append(("mount_fail", path.as_posix()))
                raise RuntimeError("boom while remounting second mount")

        return _Adapter(self)


def _session(
    *,
    workspace_root_ready: bool = False,
    exposed_ports: tuple[int, ...] = (),
) -> tuple[E2BSandboxSession, _FakeE2BSandbox]:
    sandbox = _FakeE2BSandbox()
    state = E2BSandboxSessionState(
        session_id=uuid.uuid4(),
        manifest=Manifest(root="/workspace"),
        snapshot=NoopSnapshot(id="snapshot"),
        sandbox_id=sandbox.sandbox_id,
        workspace_root_ready=workspace_root_ready,
        exposed_ports=exposed_ports,
    )
    return E2BSandboxSession.from_state(state, sandbox=sandbox), sandbox


def _tar_bytes() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        info = tarfile.TarInfo("note.txt")
        payload = b"hello"
        info.size = len(payload)
        tar.addfile(info, io.BytesIO(payload))
    return buf.getvalue()


@pytest.mark.asyncio
async def test_e2b_sandbox_connect_prefers_full_sandbox_wrapper() -> None:
    class _FakeSandboxClass:
        calls: list[tuple[str, str, int | None]] = []

        @classmethod
        async def connect(cls, *, sandbox_id: str, timeout: int | None = None) -> str:
            cls.calls.append(("connect", sandbox_id, timeout))
            return "full-sandbox-wrapper"

        @classmethod
        async def _cls_connect_sandbox(cls, *, sandbox_id: str, timeout: int | None = None) -> str:
            cls.calls.append(("_cls_connect_sandbox", sandbox_id, timeout))
            return "private-full-sandbox-wrapper"

        @classmethod
        async def _cls_connect(cls, *, sandbox_id: str, timeout: int | None = None) -> str:
            cls.calls.append(("_cls_connect", sandbox_id, timeout))
            return "low-level-api-model"

    connected = await e2b_module._sandbox_connect(
        cast(e2b_module._E2BSandboxFactoryAPI, _FakeSandboxClass),
        sandbox_id="sb-123",
        timeout=300,
    )

    assert connected == "full-sandbox-wrapper"
    assert _FakeSandboxClass.calls == [("connect", "sb-123", 300)]


def test_e2b_import_resolves_sdk_sandbox_classes_for_canonical_types(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    imports: list[str] = []

    real_import = builtins.__import__

    def _fake_import(
        name: str,
        globals: dict[str, object] | None = None,
        locals: dict[str, object] | None = None,
        fromlist: tuple[str, ...] = (),
        level: int = 0,
    ) -> object:
        if name == "e2b_code_interpreter":
            imports.append(name)
            return type("FakeCodeInterpreterModule", (), {"AsyncSandbox": object()})()
        if name == "e2b":
            imports.append(name)
            return type("FakeE2BModule", (), {"AsyncSandbox": object()})()
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", _fake_import)

    assert e2b_module._import_sandbox_class(e2b_module.E2BSandboxType.CODE_INTERPRETER) is not None
    assert e2b_module._import_sandbox_class(e2b_module.E2BSandboxType.E2B) is not None
    assert imports == ["e2b_code_interpreter", "e2b"]


def _visible_command_calls(sandbox: _FakeE2BSandbox) -> list[dict[str, object]]:
    return [
        call
        for call in sandbox.commands.calls
        if not _is_helper_install_command(str(call["command"]))
        and not _is_helper_present_command(str(call["command"]))
        and not _is_helper_invoke_command(str(call["command"]))
    ]


def _is_helper_install_command(command: str) -> bool:
    return WORKSPACE_FINGERPRINT_HELPER.install_marker in command


def _is_helper_invoke_command(command: str) -> bool:
    parts = shlex.split(command)
    return (
        tuple(parts[:4]) == RESOLVE_WORKSPACE_PATH_COMMAND
        or bool(parts)
        and parts[0].startswith("/tmp/openai-agents/bin/")
    )


def _is_helper_present_command(command: str) -> bool:
    parts = shlex.split(command)
    return (
        len(parts) == 3
        and parts[:2] == ["test", "-x"]
        and parts[2].startswith("/tmp/openai-agents/bin/")
    )


@pytest.mark.asyncio
async def test_e2b_exec_omits_cwd_until_workspace_ready() -> None:
    session, sandbox = _session(workspace_root_ready=False)

    result = await session._exec_internal("find", ".", timeout=0.01)  # noqa: SLF001

    assert result.ok()
    assert sandbox.commands.calls == [
        {
            "command": "find .",
            "timeout": 0.01,
            "cwd": None,
            "envs": {},
            "user": None,
        }
    ]


@pytest.mark.asyncio
async def test_e2b_exec_uses_manifest_root_after_workspace_ready() -> None:
    session, sandbox = _session(workspace_root_ready=True)
    sandbox.commands.exec_root_ready = True

    result = await session._exec_internal("find", ".", timeout=0.01)  # noqa: SLF001

    assert result.ok()
    assert sandbox.commands.calls == [
        {
            "command": "find .",
            "timeout": 0.01,
            "cwd": "/workspace",
            "envs": {},
            "user": None,
        }
    ]


@pytest.mark.asyncio
async def test_e2b_start_prepares_workspace_root_for_command_cwd() -> None:
    session, sandbox = _session(workspace_root_ready=False)

    await session.start()
    result = await session._exec_internal("pwd", timeout=0.01)  # noqa: SLF001

    assert result.ok()
    assert sandbox.files.make_dir_calls == [("/workspace", 10)]
    assert session.state.workspace_root_ready is True
    assert session._workspace_root_ready is True  # noqa: SLF001
    assert _visible_command_calls(sandbox) == [
        {
            "command": "test -d /workspace",
            "timeout": 10.0,
            "cwd": None,
            "envs": {},
            "user": None,
        },
        {
            "command": "mkdir -p -- /workspace",
            "timeout": 10,
            "cwd": "/",
            "envs": {},
            "user": None,
        },
        {
            "command": "pwd",
            "timeout": 0.01,
            "cwd": "/workspace",
            "envs": {},
            "user": None,
        },
    ]


@pytest.mark.asyncio
async def test_e2b_start_skips_files_api_when_workspace_root_exists() -> None:
    session, sandbox = _session(workspace_root_ready=False)
    sandbox.commands.exec_root_ready = True
    sandbox.files.make_dir_error = TimeoutError("files API unavailable")

    await session.start()

    assert sandbox.files.make_dir_calls == []
    assert session.state.workspace_root_ready is True
    assert session._workspace_root_ready is True  # noqa: SLF001
    assert _visible_command_calls(sandbox)[:2] == [
        {
            "command": "test -d /workspace",
            "timeout": 10.0,
            "cwd": None,
            "envs": {},
            "user": None,
        },
        {
            "command": "mkdir -p -- /workspace",
            "timeout": 10,
            "cwd": "/",
            "envs": {},
            "user": None,
        },
    ]


@pytest.mark.asyncio
async def test_e2b_mkdir_recreates_workspace_root_when_readiness_is_stale() -> None:
    session, sandbox = _session(workspace_root_ready=False)
    sandbox.commands.exec_root_ready = True

    await session.start()
    sandbox.commands.exec_root_ready = False
    command_calls_before_recovery = list(sandbox.commands.calls)
    await session.mkdir("/workspace", parents=True)

    assert sandbox.files.make_dir_calls == [("/workspace", 10)]
    assert sandbox.commands.calls == command_calls_before_recovery


@pytest.mark.asyncio
async def test_e2b_mkdir_probes_the_parent_with_a_posix_path() -> None:
    """The parent probe must stay POSIX so `mkdir` works from a Windows host.

    A Windows host resolves the sandbox path to a native one, so stringifying its parent sent
    `test -d \\workspace` into the Linux sandbox. That probe always fails, and every `mkdir` without
    `parents=True` then raised `ExecNonZeroError` even though the parent existed.
    """
    session, sandbox = _session(workspace_root_ready=False)
    sandbox.commands.exec_root_ready = True
    await session.start()

    await session.mkdir("sub/dir")

    probe_commands = [
        str(call["command"]) for call in sandbox.commands.calls if "test -d" in str(call["command"])
    ]
    assert "test -d /workspace/sub" in probe_commands
    assert not any("\\" in command for command in probe_commands)


@pytest.mark.asyncio
async def test_e2b_start_needs_no_resolver_installation() -> None:
    session, sandbox = _session(workspace_root_ready=False)

    await session.start()

    assert not any(
        _is_helper_install_command(str(call["command"])) for call in sandbox.commands.calls
    )


@pytest.mark.asyncio
async def test_e2b_start_raises_on_nonzero_workspace_root_setup_exit() -> None:
    session, sandbox = _session(workspace_root_ready=False)
    sandbox.commands.mkdir_result = _FakeE2BResult(stderr="mkdir failed", exit_code=2)

    with pytest.raises(WorkspaceStartError) as exc_info:
        await session.start()

    assert exc_info.value.context["reason"] == "workspace_root_nonzero_exit"
    assert exc_info.value.context["exit_code"] == 2
    assert session.state.workspace_root_ready is False
    assert session._workspace_root_ready is False  # noqa: SLF001


@pytest.mark.asyncio
async def test_e2b_preserved_start_still_prepares_workspace_root_for_resumed_exec_cwd() -> None:
    session, sandbox = _session(workspace_root_ready=False)
    session._set_start_state_preserved(True)  # noqa: SLF001

    await session.start()
    result = await session._exec_internal("pwd", timeout=0.01)  # noqa: SLF001

    assert result.ok()
    assert session.state.workspace_root_ready is True
    assert session._workspace_root_ready is True  # noqa: SLF001
    assert session._can_reuse_preserved_workspace_on_resume() is False  # noqa: SLF001
    assert session.should_provision_manifest_accounts_on_resume() is False
    assert _visible_command_calls(sandbox) == [
        {
            "command": "test -d /workspace",
            "timeout": 10.0,
            "cwd": None,
            "envs": {},
            "user": None,
        },
        {
            "command": "mkdir -p -- /workspace",
            "timeout": 10,
            "cwd": "/",
            "envs": {},
            "user": None,
        },
        {
            "command": "pwd",
            "timeout": 0.01,
            "cwd": "/workspace",
            "envs": {},
            "user": None,
        },
    ]


@pytest.mark.asyncio
async def test_e2b_preserved_start_uses_shared_resume_gate_for_restore() -> None:
    session, _sandbox = _session(workspace_root_ready=True)
    session.state.snapshot = _RestorableSnapshot(id="snapshot")
    session._set_start_state_preserved(True)  # noqa: SLF001
    events: list[object] = []

    async def _gate(*, is_running: bool) -> bool:
        events.append(("gate", is_running))
        return False

    async def _restore() -> None:
        events.append("restore")

    async def _reapply() -> None:
        events.append("reapply")

    session._can_skip_snapshot_restore_on_resume = _gate  # type: ignore[method-assign]
    session._restore_snapshot_into_workspace_on_resume = _restore  # type: ignore[method-assign]
    session._reapply_ephemeral_manifest_on_resume = _reapply  # type: ignore[method-assign]

    await session.start()

    assert session.state.workspace_root_ready is True
    assert session._workspace_root_ready is True  # noqa: SLF001
    assert events == [("gate", True), "restore", "reapply"]


@pytest.mark.asyncio
async def test_e2b_running_requires_workspace_root_ready() -> None:
    session, _sandbox = _session(workspace_root_ready=False)

    assert await session.running() is False


@pytest.mark.asyncio
async def test_e2b_running_checks_remote_after_workspace_ready() -> None:
    session, sandbox = _session(workspace_root_ready=True)
    sandbox.commands.exec_root_ready = True

    assert await session.running() is True


@pytest.mark.asyncio
async def test_e2b_resolve_exposed_port_uses_backend_host() -> None:
    session, _sandbox = _session(workspace_root_ready=True, exposed_ports=(8765,))

    endpoint = await session.resolve_exposed_port(8765)

    assert endpoint.host == "8765-sb-123.sandbox.example.test"
    assert endpoint.port == 443
    assert endpoint.tls is True


@pytest.mark.asyncio
async def test_e2b_client_create_enables_public_traffic_for_exposed_ports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    create_calls: list[dict[str, object]] = []

    class _FakeSandboxFactory:
        @staticmethod
        async def create(
            *,
            template: str | None = None,
            timeout: int | None = None,
            metadata: dict[str, str] | None = None,
            envs: dict[str, str] | None = None,
            secure: bool = True,
            allow_internet_access: bool = True,
            network: dict[str, object] | None = None,
            lifecycle: dict[str, object] | None = None,
            mcp: dict[str, dict[str, str]] | None = None,
        ) -> _FakeE2BSandbox:
            _ = (
                template,
                timeout,
                metadata,
                envs,
                secure,
                allow_internet_access,
                network,
                lifecycle,
                mcp,
            )
            create_calls.append(
                {
                    "template": template,
                    "timeout": timeout,
                    "metadata": metadata,
                    "envs": envs,
                    "secure": secure,
                    "allow_internet_access": allow_internet_access,
                    "network": network,
                    "lifecycle": lifecycle,
                    "mcp": mcp,
                }
            )
            return _FakeE2BSandbox()

    monkeypatch.setattr(
        e2b_module, "_import_sandbox_class", lambda _sandbox_type: _FakeSandboxFactory
    )

    client = E2BSandboxClient()
    session = await client.create(
        options=E2BSandboxClientOptions(
            sandbox_type="e2b",
            exposed_ports=(8765,),
        )
    )

    assert create_calls
    assert create_calls[0]["network"] == {"allow_public_traffic": True}
    assert create_calls[0]["lifecycle"] == {"on_timeout": "pause", "auto_resume": True}
    assert isinstance(session.state, E2BSandboxSessionState)
    assert session.state.exposed_ports == (8765,)
    assert session.state.on_timeout == "pause"
    assert session.state.auto_resume is True


@pytest.mark.asyncio
async def test_e2b_client_create_omits_auto_resume_for_kill_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    create_calls: list[dict[str, object]] = []

    class _FakeSandboxFactory:
        @staticmethod
        async def create(
            *,
            template: str | None = None,
            timeout: int | None = None,
            metadata: dict[str, str] | None = None,
            envs: dict[str, str] | None = None,
            secure: bool = True,
            allow_internet_access: bool = True,
            network: dict[str, object] | None = None,
            lifecycle: dict[str, object] | None = None,
            mcp: dict[str, dict[str, str]] | None = None,
        ) -> _FakeE2BSandbox:
            _ = (
                template,
                timeout,
                metadata,
                envs,
                secure,
                allow_internet_access,
                network,
                lifecycle,
                mcp,
            )
            create_calls.append({"lifecycle": lifecycle})
            return _FakeE2BSandbox()

    monkeypatch.setattr(
        e2b_module, "_import_sandbox_class", lambda _sandbox_type: _FakeSandboxFactory
    )

    client = E2BSandboxClient()
    session = await client.create(
        options=E2BSandboxClientOptions(
            sandbox_type="e2b",
            on_timeout="kill",
        )
    )

    assert create_calls == [{"lifecycle": {"on_timeout": "kill"}}]
    assert isinstance(session.state, E2BSandboxSessionState)
    assert session.state.on_timeout == "kill"
    assert session.state.auto_resume is True


@pytest.mark.asyncio
async def test_e2b_client_create_passes_mcp_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    create_calls: list[dict[str, object]] = []

    class _FakeSandboxFactory:
        @staticmethod
        async def create(
            *,
            template: str | None = None,
            timeout: int | None = None,
            metadata: dict[str, str] | None = None,
            envs: dict[str, str] | None = None,
            secure: bool = True,
            allow_internet_access: bool = True,
            network: dict[str, object] | None = None,
            lifecycle: dict[str, object] | None = None,
            mcp: dict[str, dict[str, str]] | None = None,
        ) -> _FakeE2BSandbox:
            _ = (
                template,
                timeout,
                metadata,
                envs,
                secure,
                allow_internet_access,
                network,
                lifecycle,
                mcp,
            )
            create_calls.append({"mcp": mcp})
            return _FakeE2BSandbox()

    monkeypatch.setattr(
        e2b_module, "_import_sandbox_class", lambda _sandbox_type: _FakeSandboxFactory
    )

    client = E2BSandboxClient()
    await client.create(
        options=E2BSandboxClientOptions(
            sandbox_type="e2b",
            mcp={
                "exa": {"apiKey": "exa-key"},
                "browserbase": {
                    "apiKey": "browserbase-key",
                    "geminiApiKey": "gemini-key",
                    "projectId": "project-id",
                },
            },
        )
    )

    assert create_calls == [
        {
            "mcp": {
                "exa": {"apiKey": "exa-key"},
                "browserbase": {
                    "apiKey": "browserbase-key",
                    "geminiApiKey": "gemini-key",
                    "projectId": "project-id",
                },
            }
        }
    ]


def test_e2b_deserialize_session_state_defaults_missing_mcp() -> None:
    state = E2BSandboxSessionState(
        session_id=uuid.uuid4(),
        manifest=Manifest(root="/workspace"),
        snapshot=NoopSnapshot(id="snapshot"),
        sandbox_id="sb-123",
        mcp={"exa": {"apiKey": "exa-key"}},
    )
    payload = state.model_dump(mode="python")
    payload.pop("mcp")

    restored = E2BSandboxClient().deserialize_session_state(cast(dict[str, object], payload))

    assert isinstance(restored, E2BSandboxSessionState)
    assert restored.mcp is None


def test_e2b_client_options_preserves_positional_exposed_ports() -> None:
    options = E2BSandboxClientOptions(
        "e2b",
        None,
        None,
        None,
        None,
        True,
        True,
        None,
        False,
        (8765,),
    )

    assert options.exposed_ports == (8765,)
    assert options.workspace_persistence == "tar"
    assert options.on_timeout == "pause"
    assert options.auto_resume is True


@pytest.mark.asyncio
async def test_e2b_resume_reuses_paused_timeout_lifecycle_sandbox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created: list[dict[str, object]] = []
    connected: list[tuple[str, int | None]] = []

    class _FakeSandboxFactory:
        @staticmethod
        async def create(**kwargs: object) -> _FakeE2BSandbox:
            created.append(dict(kwargs))
            return _FakeE2BSandbox()

        @staticmethod
        async def connect(*, sandbox_id: str, timeout: int | None = None) -> _FakeE2BSandbox:
            connected.append((sandbox_id, timeout))
            sandbox = _FakeE2BSandbox()
            sandbox.sandbox_id = sandbox_id
            return sandbox

    monkeypatch.setattr(
        e2b_module, "_import_sandbox_class", lambda _sandbox_type: _FakeSandboxFactory
    )

    client = E2BSandboxClient()
    state = E2BSandboxSessionState(
        session_id=uuid.uuid4(),
        manifest=Manifest(root="/workspace"),
        snapshot=NoopSnapshot(id="snapshot"),
        sandbox_id="sb-paused",
        sandbox_timeout=15,
        on_timeout="pause",
        auto_resume=True,
        pause_on_exit=False,
    )
    state = cast(
        E2BSandboxSessionState,
        client.deserialize_session_state(client.serialize_session_state(state)),
    )

    resumed = await client.resume(state)

    assert connected == [("sb-paused", 15)]
    assert created == []
    assert isinstance(resumed.state, E2BSandboxSessionState)
    assert resumed.state.sandbox_id == "sb-paused"
    assert isinstance(resumed._inner, E2BSandboxSession)
    assert resumed._inner._workspace_state_preserved_on_start() is True  # noqa: SLF001
    assert resumed._inner._system_state_preserved_on_start() is True  # noqa: SLF001


@pytest.mark.asyncio
async def test_e2b_resume_reuses_live_kill_timeout_sandbox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created: list[dict[str, object]] = []
    connected: list[tuple[str, int | None]] = []

    class _LiveSandbox(_FakeE2BSandbox):
        async def is_running(self, request_timeout: float | None = None) -> bool:
            _ = request_timeout
            return True

    live = _LiveSandbox()
    live.commands.exec_root_ready = True

    class _FakeSandboxFactory:
        @staticmethod
        async def create(**kwargs: object) -> _FakeE2BSandbox:
            created.append(dict(kwargs))
            return _FakeE2BSandbox()

        @staticmethod
        async def connect(*, sandbox_id: str, timeout: int | None = None) -> _LiveSandbox:
            connected.append((sandbox_id, timeout))
            live.sandbox_id = sandbox_id
            return live

    monkeypatch.setattr(
        e2b_module, "_import_sandbox_class", lambda _sandbox_type: _FakeSandboxFactory
    )

    client = E2BSandboxClient()
    events: list[tuple[str, str]] = []
    mount = _RecordingMount(ephemeral=False).bind_events(events)
    state = E2BSandboxSessionState(
        session_id=uuid.uuid4(),
        manifest=Manifest(
            root="/workspace",
            entries={
                "data": mount,
                "tmp": Dir(
                    ephemeral=True,
                    children={
                        "volume": S3Mount(
                            bucket="bucket",
                            access_key_id="test-only-id",
                            secret_access_key="test-only-secret",
                            ephemeral=False,
                            mount_strategy=E2BCloudBucketMountStrategy(),
                        )
                    },
                ),
            },
        ).with_in_container_mount_credential_exposure_acknowledged("tmp/volume"),
        snapshot=NoopSnapshot(id="snapshot"),
        sandbox_id="sb-live",
        sandbox_timeout=15,
        workspace_root_ready=True,
        on_timeout="kill",
        auto_resume=True,
        pause_on_exit=False,
    )

    resumed = await client.resume(state)

    assert connected == [("sb-live", 15)]
    assert created == []
    assert isinstance(resumed.state, E2BSandboxSessionState)
    assert resumed.state.sandbox_id == "sb-live"
    assert resumed._inner._workspace_state_preserved_on_start() is True  # noqa: SLF001
    assert resumed._inner._system_state_preserved_on_start() is True  # noqa: SLF001

    await resumed.start()
    assert events == []
    live.commands.next_result = _FakeE2BResult(
        stdout=base64.b64encode(_tar_bytes()).decode("ascii")
    )
    await resumed._inner.persist_workspace()
    command = str(live.commands.calls[-1]["command"])
    assert f"--exclude=./.sandbox-rclone-config/{state.session_id.hex}" in command
    assert not any("rclone mount" in str(call["command"]) for call in live.commands.calls)


@pytest.mark.asyncio
async def test_e2b_overlapping_resumes_release_their_own_providers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = _FakeE2BSandbox()
    replacement = _FakeE2BSandbox()
    replacement.sandbox_id = "sb-replacement"
    client, original = await _create_e2b_session(monkeypatch, sandbox, pause_on_exit=True)
    await original.start()
    saved = client.deserialize_session_state(client.serialize_session_state(original.state))
    creating = asyncio.Event()
    connecting = asyncio.Event()
    release = asyncio.Event()

    class Factory:
        @staticmethod
        async def connect(*, sandbox_id: str, timeout: int | None = None) -> _FakeE2BSandbox:
            if not creating.is_set():
                raise RuntimeError("transient connect failure")
            assert sandbox_id == sandbox.sandbox_id
            connecting.set()
            await release.wait()
            return sandbox

        @staticmethod
        async def create(**kwargs: object) -> _FakeE2BSandbox:
            # Publish the fallback while a second connection to the original is in flight.
            creating.set()
            await connecting.wait()
            return replacement

    monkeypatch.setattr(e2b_module, "_import_sandbox_class", lambda _: Factory)
    fallback = asyncio.create_task(client.resume(saved))
    await asyncio.wait_for(creating.wait(), timeout=5)
    reconnect = asyncio.create_task(client.resume(saved))
    try:
        created = await asyncio.wait_for(fallback, timeout=5)
    finally:
        release.set()
    connected = await asyncio.wait_for(reconnect, timeout=5)
    for session in (created, connected, original, created, connected):
        await asyncio.wait_for(client.delete(session), timeout=5)
    assert (replacement.pause_calls, sandbox.pause_calls) == (1, 1)
    assert isinstance(created.state, E2BSandboxSessionState)
    assert isinstance(connected.state, E2BSandboxSessionState)
    assert created.state.sandbox_id == replacement.sandbox_id
    assert connected.state.sandbox_id == sandbox.sandbox_id


@pytest.mark.asyncio
async def test_e2b_resume_recreates_dead_kill_timeout_sandbox_and_preserves_mcp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created: list[dict[str, object]] = []
    connected: list[tuple[str, int | None]] = []

    class _DeadSandbox(_FakeE2BSandbox):
        async def is_running(self, request_timeout: float | None = None) -> bool:
            _ = request_timeout
            return False

    class _CreatedSandbox(_FakeE2BSandbox):
        def __init__(self) -> None:
            super().__init__()
            self.sandbox_id = "sb-recreated"

    class _FakeSandboxFactory:
        @staticmethod
        async def create(
            *,
            template: str | None = None,
            timeout: int | None = None,
            metadata: dict[str, str] | None = None,
            envs: dict[str, str] | None = None,
            secure: bool = True,
            allow_internet_access: bool = True,
            network: dict[str, object] | None = None,
            lifecycle: dict[str, object] | None = None,
            mcp: dict[str, dict[str, str]] | None = None,
        ) -> _CreatedSandbox:
            _ = (
                template,
                timeout,
                metadata,
                envs,
                secure,
                allow_internet_access,
                network,
                lifecycle,
                mcp,
            )
            created.append(
                {
                    "template": template,
                    "timeout": timeout,
                    "metadata": metadata,
                    "envs": envs,
                    "secure": secure,
                    "allow_internet_access": allow_internet_access,
                    "network": network,
                    "lifecycle": lifecycle,
                    "mcp": mcp,
                }
            )
            return _CreatedSandbox()

        @staticmethod
        async def connect(*, sandbox_id: str, timeout: int | None = None) -> _DeadSandbox:
            connected.append((sandbox_id, timeout))
            sandbox = _DeadSandbox()
            sandbox.sandbox_id = sandbox_id
            return sandbox

    monkeypatch.setattr(
        e2b_module, "_import_sandbox_class", lambda _sandbox_type: _FakeSandboxFactory
    )

    client = E2BSandboxClient()
    events: list[tuple[str, str]] = []
    mount = _RecordingMount(ephemeral=False).bind_events(events)
    state = E2BSandboxSessionState(
        session_id=uuid.uuid4(),
        manifest=Manifest(root="/workspace", entries={"data": mount}),
        snapshot=NoopSnapshot(id="snapshot"),
        sandbox_id="sb-dead",
        sandbox_timeout=15,
        workspace_root_ready=True,
        on_timeout="kill",
        auto_resume=True,
        pause_on_exit=False,
        mcp={"exa": {"apiKey": "exa-key"}},
    )

    resumed = await client.resume(state)

    assert connected == [("sb-dead", 15)]
    assert created == [
        {
            "template": None,
            "timeout": 15,
            "metadata": None,
            "envs": None,
            "secure": True,
            "allow_internet_access": True,
            "network": None,
            "lifecycle": {"on_timeout": "kill"},
            "mcp": {"exa": {"apiKey": "exa-key"}},
        }
    ]
    assert isinstance(resumed.state, E2BSandboxSessionState)
    assert resumed.state.sandbox_id == "sb-recreated"
    assert resumed.state.workspace_root_ready is False
    assert resumed._inner._workspace_state_preserved_on_start() is False  # noqa: SLF001
    assert resumed._inner._system_state_preserved_on_start() is False  # noqa: SLF001

    await resumed.start()
    assert events == [("mount", "/workspace/data")]


@pytest.mark.asyncio
async def test_e2b_normalize_path_preserves_safe_leaf_symlink_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session, _sandbox = _session(workspace_root_ready=True)

    async def _fake_exec(
        *command: object,
        timeout: float | None = None,
        shell: bool | list[str] = True,
        user: object | None = None,
    ) -> ExecResult:
        _ = (timeout, shell, user)
        rendered = [str(part) for part in command]
        if tuple(rendered[:4]) == RESOLVE_WORKSPACE_PATH_COMMAND:
            return ExecResult(stdout=b"/workspace/target.txt", stderr=b"", exit_code=0)
        raise AssertionError(f"unexpected command: {rendered!r}")

    monkeypatch.setattr(session, "exec", _fake_exec)

    normalized = await session._validate_path_access("link.txt")  # noqa: SLF001

    assert normalized == Path("/workspace/link.txt")


@pytest.mark.asyncio
async def test_e2b_normalize_path_rejects_symlink_escape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session, _sandbox = _session(workspace_root_ready=True)

    async def _fake_exec(
        *command: object,
        timeout: float | None = None,
        shell: bool | list[str] = True,
        user: object | None = None,
    ) -> ExecResult:
        _ = (timeout, shell, user)
        rendered = [str(part) for part in command]
        if tuple(rendered[:4]) == RESOLVE_WORKSPACE_PATH_COMMAND:
            return ExecResult(stdout=b"", stderr=b"workspace escape", exit_code=111)
        raise AssertionError(f"unexpected command: {rendered!r}")

    monkeypatch.setattr(session, "exec", _fake_exec)

    with pytest.raises(InvalidManifestPathError, match="must not escape root"):
        await session._validate_path_access("link/secret.txt")  # noqa: SLF001


@pytest.mark.asyncio
async def test_e2b_persist_workspace_raises_on_nonzero_snapshot_exit() -> None:
    session, sandbox = _session(workspace_root_ready=True)
    sandbox.commands.exec_root_ready = True
    sandbox.commands.next_result = _FakeE2BResult(stderr="tar failed", exit_code=2)

    with pytest.raises(WorkspaceArchiveReadError) as exc_info:
        await session.persist_workspace()

    assert exc_info.value.context["reason"] == "snapshot_nonzero_exit"
    assert exc_info.value.context["exit_code"] == 2
    assert exc_info.value.retryable is False


@pytest.mark.asyncio
async def test_e2b_persist_workspace_excludes_runtime_skip_paths() -> None:
    session, sandbox = _session(workspace_root_ready=True)
    sandbox.commands.exec_root_ready = True
    session.register_persist_workspace_skip_path(Path("logs/events.jsonl"))
    sandbox.commands.next_result = _FakeE2BResult(
        stdout=base64.b64encode(b"fake-tar-bytes").decode("ascii")
    )

    archive = await session.persist_workspace()

    assert archive.read() == b"fake-tar-bytes"
    expected_command = "tar --exclude=./logs/events.jsonl -C /workspace -cf - . | base64 -w0"
    assert sandbox.commands.calls == [
        {
            "command": expected_command,
            "timeout": session.state.timeouts.snapshot_tar_s,
            "cwd": "/",
            "envs": {},
            "user": None,
        }
    ]


@pytest.mark.asyncio
async def test_e2b_persist_workspace_native_snapshot_returns_snapshot_ref() -> None:
    session, sandbox = _session(workspace_root_ready=True)
    session.state.workspace_persistence = "snapshot"

    archive = await session.persist_workspace()

    assert archive.read() == e2b_module._encode_e2b_snapshot_ref(snapshot_id="snap-123")
    assert sandbox.commands.calls == []


@pytest.mark.asyncio
async def test_e2b_persist_workspace_native_snapshot_times_out_and_remounts_mounts() -> None:
    events: list[tuple[str, str]] = []
    mount = _RecordingMount().bind_events(events)

    class _SlowSnapshotSandbox(_FakeE2BSandbox):
        async def create_snapshot(self) -> object:
            await asyncio.sleep(0.2)
            return await super().create_snapshot()

    sandbox = _SlowSnapshotSandbox()
    state = E2BSandboxSessionState(
        session_id=uuid.uuid4(),
        manifest=Manifest(root="/workspace", entries={"mount": mount}),
        snapshot=NoopSnapshot(id="snapshot"),
        sandbox_id=sandbox.sandbox_id,
        workspace_root_ready=True,
        workspace_persistence="snapshot",
    )
    state.timeouts.snapshot_tar_s = 0.01
    session = E2BSandboxSession.from_state(state, sandbox=sandbox)

    with pytest.raises(WorkspaceArchiveReadError) as exc_info:
        await session.persist_workspace()

    assert exc_info.value.context["reason"] == "native_snapshot_failed"
    assert type(exc_info.value.cause).__name__ == "TimeoutError"
    assert events == [
        ("unmount", "/workspace/mount"),
        ("mount", "/workspace/mount"),
    ]


@pytest.mark.asyncio
async def test_e2b_persist_workspace_native_snapshot_falls_back_to_tar_for_plain_skip_paths() -> (
    None
):
    session, sandbox = _session(workspace_root_ready=True)
    session.state.workspace_persistence = "snapshot"
    session.register_persist_workspace_skip_path(Path("logs/events.jsonl"))
    sandbox.commands.exec_root_ready = True
    sandbox.commands.next_result = _FakeE2BResult(
        stdout=base64.b64encode(b"fake-tar-bytes").decode("ascii")
    )

    archive = await session.persist_workspace()

    assert archive.read() == b"fake-tar-bytes"
    assert sandbox.commands.calls


@pytest.mark.asyncio
async def test_e2b_rejects_legacy_archive_before_clearing_retained_mount(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session, live = _session(workspace_root_ready=True)
    live.commands.exec_root_ready = True
    session._set_start_state_preserved(True)  # noqa: SLF001
    session.state.manifest = Manifest(entries={"data": _RecordingMount(ephemeral=False)})
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w") as tar:
        tar.addfile(tarfile.TarInfo("data/old-file"))
    session.state.snapshot = _RestorableSnapshot(id="snapshot", payload=archive.getvalue())

    async def unexpected_clear() -> None:
        pytest.fail("The overlapping archive must be rejected before clearing the workspace.")

    monkeypatch.setattr(session, "_clear_workspace_root_on_resume", unexpected_clear)
    with pytest.raises(WorkspaceArchiveWriteError) as error:
        await session.start()
    assert "overlaps protected path" in str(error.value.context["detail"])


@pytest.mark.asyncio
async def test_e2b_image_replacing_connected_backend_reapplies_mount(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[tuple[str, str]] = []
    session, live = _session(workspace_root_ready=True)
    live.commands.exec_root_ready = True
    session._set_start_state_preserved(True)  # noqa: SLF001
    session.state.manifest = Manifest(
        entries={"data": _RecordingMount(ephemeral=False).bind_events(events)}
    )
    session.state.snapshot = _RestorableSnapshot(
        id="snapshot", payload=e2b_module._encode_e2b_snapshot_ref(snapshot_id="snap-123")
    )

    class _Factory:
        @staticmethod
        async def create(**kwargs: object) -> _FakeE2BSandbox:
            replacement = _FakeE2BSandbox()
            replacement.sandbox_id = "sb-replacement"
            replacement.commands.exec_root_ready = True
            return replacement

    monkeypatch.setattr(e2b_module, "_import_sandbox_class", lambda _sandbox_type: _Factory)
    await session.start()
    assert session.state.sandbox_id == "sb-replacement"
    assert events == [("mount", "/workspace/data")]


@pytest.mark.asyncio
async def test_e2b_direct_image_hydration_reconnect_activates_missing_mount(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Reconnect to the actual replacement double with an existing root and no live FUSE helper.
    events: list[tuple[str, str]] = []
    session, _ = _session(workspace_root_ready=True)
    session.state.manifest = Manifest(
        entries={"data": _RecordingMount(ephemeral=False).bind_events(events)}
    )
    replacement = _FakeE2BSandbox()
    replacement.sandbox_id = "sb-replacement"
    replacement.commands.exec_root_ready = True

    class Factory:
        @staticmethod
        async def create(**kwargs: object) -> _FakeE2BSandbox:
            return replacement

        @staticmethod
        async def connect(*, sandbox_id: str, timeout: int | None = None) -> _FakeE2BSandbox:
            assert sandbox_id == replacement.sandbox_id
            return replacement

    monkeypatch.setattr(e2b_module, "_import_sandbox_class", lambda _: Factory)
    await session.hydrate_workspace(
        io.BytesIO(e2b_module._encode_e2b_snapshot_ref(snapshot_id="snap-123"))
    )
    assert not session.state.workspace_root_ready
    resumed = await E2BSandboxClient().resume(session.state)
    await resumed.start()
    assert events == [("mount", "/workspace/data")]
    assert resumed.state.workspace_root_ready


@pytest.mark.asyncio
async def test_e2b_hydrate_workspace_native_snapshot_recreates_from_snapshot_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session, sandbox = _session(workspace_root_ready=True)
    session.state.workspace_persistence = "snapshot"
    session.state.mcp = {"exa": {"apiKey": "exa-key"}}

    created: list[dict[str, object]] = []

    class _CreatedSandbox(_FakeE2BSandbox):
        def __init__(self) -> None:
            super().__init__()
            self.sandbox_id = "sb-from-snapshot"

    class _FakeSandboxFactory:
        @staticmethod
        async def create(**kwargs: object) -> _CreatedSandbox:
            created.append(dict(kwargs))
            return _CreatedSandbox()

    monkeypatch.setattr(
        e2b_module, "_import_sandbox_class", lambda _sandbox_type: _FakeSandboxFactory
    )

    payload = io.BytesIO(e2b_module._encode_e2b_snapshot_ref(snapshot_id="snap-123"))

    await session.hydrate_workspace(payload)

    assert created == [
        {
            "template": "snap-123",
            "timeout": session.state.sandbox_timeout,
            "metadata": session.state.metadata,
            "envs": None,
            "secure": session.state.secure,
            "allow_internet_access": session.state.allow_internet_access,
            "network": None,
            "lifecycle": {"on_timeout": "pause", "auto_resume": True},
            "mcp": {"exa": {"apiKey": "exa-key"}},
        }
    ]
    assert session.state.sandbox_id == "sb-from-snapshot"
    assert session.state.workspace_root_ready is True


@pytest.mark.asyncio
async def test_e2b_hydrate_workspace_raises_on_nonzero_extract_exit() -> None:
    session, sandbox = _session(workspace_root_ready=False)
    sandbox.commands.next_result = _FakeE2BResult(stderr="tar failed", exit_code=2)

    with pytest.raises(WorkspaceArchiveWriteError) as exc_info:
        await session.hydrate_workspace(io.BytesIO(_tar_bytes()))

    assert exc_info.value.context["reason"] == "hydrate_nonzero_exit"
    assert exc_info.value.context["exit_code"] == 2
    assert session.state.workspace_root_ready is False
    assert session._workspace_root_ready is False  # noqa: SLF001


@pytest.mark.asyncio
@pytest.mark.parametrize("native", [False, True])
async def test_e2b_cancelled_capture_keeps_excluded_mount_attached(
    monkeypatch: pytest.MonkeyPatch,
    native: bool,
) -> None:
    session, _ = _session(workspace_root_ready=True)
    events: list[tuple[str, str]] = []
    mount = _RecordingMount(ephemeral=False).bind_events(events)
    session.state.manifest = Manifest(entries={"remote": mount})
    started = asyncio.Event()

    # Suspend tar capture to check that cancellation leaves the volume attached.
    async def capture(*args: object, **kwargs: object) -> None:
        assert "--exclude=./remote" in str(args[0])
        started.set()
        await asyncio.Event().wait()

    if native:
        session.state.workspace_persistence = "snapshot"
    monkeypatch.setattr(session, "_run_persist_workspace_command", capture)
    task = asyncio.create_task(session.persist_workspace())
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert events == []


@pytest.mark.asyncio
async def test_e2b_persist_workspace_remounts_mounts_after_snapshot() -> None:
    mount = _RecordingMount()
    sandbox = _FakeE2BSandbox()
    sandbox.commands.exec_root_ready = True
    sandbox.commands.next_result = _FakeE2BResult(
        stdout=base64.b64encode(b"fake-tar-bytes").decode("ascii")
    )
    state = E2BSandboxSessionState(
        session_id=uuid.uuid4(),
        manifest=Manifest(root="/workspace", entries={"mount": mount}),
        snapshot=NoopSnapshot(id="snapshot"),
        sandbox_id=sandbox.sandbox_id,
        workspace_root_ready=True,
    )
    session = E2BSandboxSession.from_state(state, sandbox=sandbox)

    archive = await session.persist_workspace()

    assert archive.read() == b"fake-tar-bytes"
    assert mount._unmounted_paths == [Path("/workspace/mount")]
    assert mount._mounted_paths == [Path("/workspace/mount")]


@pytest.mark.asyncio
async def test_e2b_persist_workspace_uses_nested_mount_targets_and_resolved_excludes() -> None:
    parent_mount = _RecordingMount(mount_path=Path("repo"))
    child_mount = _RecordingMount(mount_path=Path("repo/sub"))
    events: list[tuple[str, str]] = []
    sandbox = _FakeE2BSandbox()
    sandbox.commands.exec_root_ready = True
    sandbox.commands.next_result = _FakeE2BResult(
        stdout=base64.b64encode(b"fake-tar-bytes").decode("ascii")
    )
    state = E2BSandboxSessionState(
        session_id=uuid.uuid4(),
        manifest=Manifest(
            root="/workspace",
            entries={
                "parent": parent_mount.bind_events(events),
                "nested": Dir(children={"child": child_mount.bind_events(events)}),
            },
        ),
        snapshot=NoopSnapshot(id="snapshot"),
        sandbox_id=sandbox.sandbox_id,
        workspace_root_ready=True,
    )
    session = E2BSandboxSession.from_state(state, sandbox=sandbox)

    archive = await session.persist_workspace()

    assert archive.read() == b"fake-tar-bytes"
    assert [path for kind, path in events if kind == "unmount"] == [
        "/workspace/repo/sub",
        "/workspace/repo",
    ]
    assert [path for kind, path in events if kind == "mount"] == [
        "/workspace/repo",
        "/workspace/repo/sub",
    ]
    tar_command = str(sandbox.commands.calls[-1]["command"])
    assert "--exclude=./repo" in tar_command
    assert "--exclude=./repo/sub" in tar_command


@pytest.mark.asyncio
async def test_e2b_persist_workspace_remounts_prior_mounts_after_unmount_failure() -> None:
    events: list[tuple[str, str]] = []
    sandbox = _FakeE2BSandbox()
    sandbox.commands.exec_root_ready = True
    state = E2BSandboxSessionState(
        session_id=uuid.uuid4(),
        manifest=Manifest(
            root="/workspace",
            entries={
                "repo": Dir(
                    children={
                        "mount1": _RecordingMount().bind_events(events),
                        "mount2": _FailingUnmountMount().bind_events(events),
                    }
                )
            },
        ),
        snapshot=NoopSnapshot(id="snapshot"),
        sandbox_id=sandbox.sandbox_id,
        workspace_root_ready=True,
    )
    session = E2BSandboxSession.from_state(state, sandbox=sandbox)

    with pytest.raises(WorkspaceArchiveReadError):
        await session.persist_workspace()

    assert [kind for kind, _path in events] == [
        "unmount",
        "unmount_fail",
        "mount",
    ]
    assert sandbox.commands.calls == []


@pytest.mark.asyncio
async def test_e2b_persist_workspace_keeps_remounting_and_raises_remount_error_first() -> None:
    events: list[tuple[str, str]] = []
    sandbox = _FakeE2BSandbox()
    sandbox.commands.exec_root_ready = True
    sandbox.commands.next_result = _FakeE2BResult(stderr="tar failed", exit_code=2)
    state = E2BSandboxSessionState(
        session_id=uuid.uuid4(),
        manifest=Manifest(
            root="/workspace",
            entries={
                "repo": Dir(
                    children={
                        "a": _RecordingMount().bind_events(events),
                        "b": _FailingRemountMount().bind_events(events),
                    }
                )
            },
        ),
        snapshot=NoopSnapshot(id="snapshot"),
        sandbox_id=sandbox.sandbox_id,
        workspace_root_ready=True,
    )
    session = E2BSandboxSession.from_state(state, sandbox=sandbox)

    with pytest.raises(WorkspaceArchiveReadError) as exc_info:
        await session.persist_workspace()

    assert isinstance(exc_info.value.cause, RuntimeError)
    assert str(exc_info.value.cause) == "boom while remounting second mount"
    assert exc_info.value.context["snapshot_error_before_remount_corruption"] == {
        "message": "failed to read archive for path: /workspace",
    }
    assert [kind for kind, _path in events] == [
        "unmount",
        "unmount",
        "mount_fail",
        "mount",
    ]


@pytest.mark.asyncio
async def test_e2b_clear_workspace_root_on_resume_preserves_nested_mounts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session, _sandbox = _session()
    session.state.manifest = Manifest(
        root="/workspace",
        entries={
            "a/b": _RecordingMount(),
        },
    )
    ls_calls: list[Path] = []
    rm_calls: list[tuple[Path, bool]] = []

    async def _fake_ls(path: Path | str) -> list[object]:
        rendered = Path(path)
        ls_calls.append(rendered)
        if rendered == Path("/workspace"):
            return [
                type("Entry", (), {"path": "/workspace/a", "kind": EntryKind.DIRECTORY})(),
                type("Entry", (), {"path": "/workspace/root.txt", "kind": EntryKind.FILE})(),
            ]
        if rendered == Path("/workspace/a"):
            return [
                type("Entry", (), {"path": "/workspace/a/b", "kind": EntryKind.DIRECTORY})(),
                type("Entry", (), {"path": "/workspace/a/local.txt", "kind": EntryKind.FILE})(),
            ]
        raise AssertionError(f"unexpected ls path: {rendered}")

    async def _fake_rm(path: Path | str, *, recursive: bool = False) -> None:
        rm_calls.append((Path(path), recursive))

    monkeypatch.setattr(session, "ls", _fake_ls)
    monkeypatch.setattr(session, "rm", _fake_rm)

    await session._clear_workspace_root_on_resume()  # noqa: SLF001

    assert ls_calls == [Path("/workspace"), Path("/workspace/a")]
    assert rm_calls == [
        (Path("/workspace/a/local.txt"), True),
        (Path("/workspace/root.txt"), True),
    ]


@pytest.mark.asyncio
async def test_e2b_pty_start_and_write_stdin() -> None:
    sandbox = _FakeE2BSandbox()
    sandbox.pty.stdin_output_chunks = [b">>> "]
    state = E2BSandboxSessionState(
        session_id=uuid.uuid4(),
        manifest=Manifest(root="/workspace"),
        snapshot=NoopSnapshot(id="snapshot"),
        sandbox_id=sandbox.sandbox_id,
        workspace_root_ready=True,
    )
    session = E2BSandboxSession.from_state(state, sandbox=sandbox)

    started = await session.pty_exec_start("python3", shell=False, tty=True, yield_time_s=0.05)

    assert started.process_id is not None
    assert b">>>" in started.output

    sandbox.pty.stdin_output_chunks = [b"10\n"]
    updated = await session.pty_write_stdin(
        session_id=started.process_id,
        chars="5 + 5\n",
        yield_time_s=0.05,
    )

    assert updated.process_id == started.process_id
    assert b"10" in updated.output
    assert sandbox.pty.handle.stdin_payloads == [b"python3\n", b"5 + 5\n"]

    await session.pty_terminate_all()


@pytest.mark.asyncio
async def test_e2b_pty_start_non_tty_uses_commands_run_in_background() -> None:
    sandbox = _FakeE2BSandbox()
    sandbox.commands.async_command_stdout_chunks = ["started\n"]
    state = E2BSandboxSessionState(
        session_id=uuid.uuid4(),
        manifest=Manifest(root="/workspace"),
        snapshot=NoopSnapshot(id="snapshot"),
        sandbox_id=sandbox.sandbox_id,
        workspace_root_ready=True,
    )
    session = E2BSandboxSession.from_state(state, sandbox=sandbox)

    started = await session.pty_exec_start("python3", shell=False, tty=False, yield_time_s=0.05)

    assert started.process_id is None
    assert b"started" in started.output
    assert sandbox.commands.background_calls == [
        {
            "command": "python3",
            "timeout": float(session.state.timeouts.exec_timeout_unbounded_s),
            "cwd": "/workspace",
            "envs": {},
            "stdin": False,
            "user": None,
            "background": True,
        }
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "repeats"),
    [(None, 6000), (None, 0), ("stdin", 6000), ("exit", 6000)],
    ids=["binary", "empty", "stdin-error", "nonzero-exit"],
)
async def test_e2b_executable_upload_uses_command_user_and_binary_stdin(
    monkeypatch: pytest.MonkeyPatch, failure: str | None, repeats: int
) -> None:
    session, sandbox = _session()
    chunks: list[bytes] = []
    payload = b"private bytes\x00\xff" * repeats

    # E2B raises on a nonzero exit and includes command output in the exception.
    monkeypatch.setattr(
        e2b_module, "_import_command_exit_exception", lambda: _FakeE2BCommandExitException
    )
    exit_error = _FakeE2BCommandExitException(exit_code=7)
    exit_error.args = ("private stderr",)

    class Upload(_FakeE2BAsyncCommandHandle):
        async def send_stdin(self, data: bytes) -> None:
            chunks.append(data)
            if failure == "stdin":
                raise RuntimeError("private bytes")

        async def close_stdin(self) -> None:
            pytest.fail("E2B templates with envd before 0.5.2 cannot close stdin.")

    handle = Upload(wait_error=exit_error if failure == "exit" else None)
    sandbox.commands.next_async_command_handle = handle
    operation = session._write_with_execute_bits(
        Path("run report"),
        io.BytesIO(payload),
        execute_bits=0o110,
        checksum="unused",
        user=User(name="sandbox-user"),
    )
    if failure:
        with pytest.raises(WorkspaceArchiveWriteError) as error:
            await operation
        assert error.value.__context__ is None
        assert "private bytes" not in repr(error.value)
        assert "private stderr" not in repr(error.value.context)
        if failure == "exit":
            assert error.value.context["exit_code"] == 7
            assert handle.kill_calls == 0
        else:
            assert error.value.context["exit_code"] is None
            assert handle.kill_calls == 1
    else:
        await operation
        assert b"".join(chunks) == payload
        assert handle.wait_calls == 1

    (call,) = sandbox.commands.background_calls
    assert call["user"] == "sandbox-user"
    assert call["stdin"] is True
    command = shlex.split(str(call["command"]))
    assert 'head -c "$n"' in command[2]
    assert command[4] == str(len(payload))
    assert command[-2:] == ["/workspace/run report", "ug+x"]
    assert "private bytes" not in repr(call)


@pytest.mark.asyncio
async def test_e2b_pty_start_non_tty_wakes_when_exit_follows_last_output() -> None:
    sandbox = _FakeE2BSandbox()
    handle = _FakeE2BAsyncCommandHandle(wait_delay_s=0.01)
    sandbox.commands.next_async_command_handle = handle
    sandbox.commands.async_command_stdout_chunks = ["started\n"]
    state = E2BSandboxSessionState(
        session_id=uuid.uuid4(),
        manifest=Manifest(root="/workspace"),
        snapshot=NoopSnapshot(id="snapshot"),
        sandbox_id=sandbox.sandbox_id,
        workspace_root_ready=True,
    )
    session = E2BSandboxSession.from_state(state, sandbox=sandbox)

    started = await asyncio.wait_for(
        session.pty_exec_start("python3", shell=False, tty=False, yield_time_s=10),
        timeout=1,
    )

    assert started.process_id is None
    assert started.exit_code == 0
    assert started.output == b"started\n"
    assert handle.wait_calls == 1
    assert handle.kill_calls == 0


@pytest.mark.asyncio
async def test_e2b_pty_start_tty_wakes_when_session_exits_after_output() -> None:
    sandbox = _FakeE2BSandbox()
    handle = _FakeE2BPtyHandle(wait_never=False, wait_delay_s=0.01)
    sandbox.pty.handle = handle
    sandbox.pty.stdin_output_chunks = [b"bye\n"]
    state = E2BSandboxSessionState(
        session_id=uuid.uuid4(),
        manifest=Manifest(root="/workspace"),
        snapshot=NoopSnapshot(id="snapshot"),
        sandbox_id=sandbox.sandbox_id,
        workspace_root_ready=True,
    )
    session = E2BSandboxSession.from_state(state, sandbox=sandbox)

    started = await asyncio.wait_for(
        session.pty_exec_start("exit", shell=False, tty=True, yield_time_s=10),
        timeout=1,
    )

    assert started.process_id is None
    assert started.exit_code == 0
    assert started.output == b"bye\n"
    assert handle.stdin_payloads == [b"exit\n"]
    assert handle.wait_calls == 1
    assert handle.kill_calls == 0


@pytest.mark.asyncio
async def test_e2b_pty_start_non_tty_wakes_on_quiet_exit() -> None:
    sandbox = _FakeE2BSandbox()
    handle = _FakeE2BAsyncCommandHandle(wait_delay_s=0.01)
    sandbox.commands.next_async_command_handle = handle
    state = E2BSandboxSessionState(
        session_id=uuid.uuid4(),
        manifest=Manifest(root="/workspace"),
        snapshot=NoopSnapshot(id="snapshot"),
        sandbox_id=sandbox.sandbox_id,
        workspace_root_ready=True,
    )
    session = E2BSandboxSession.from_state(state, sandbox=sandbox)

    started = await asyncio.wait_for(
        session.pty_exec_start("true", shell=False, tty=False, yield_time_s=10),
        timeout=1,
    )

    assert started.process_id is None
    assert started.exit_code == 0
    assert started.output == b""
    assert handle.wait_calls == 1
    assert handle.kill_calls == 0


@pytest.mark.asyncio
async def test_e2b_pty_start_non_tty_wakes_on_nonzero_wait_exit() -> None:
    sandbox = _FakeE2BSandbox()
    handle = _FakeE2BAsyncCommandHandle(
        wait_delay_s=0.01,
        wait_error=_FakeE2BCommandExitException(exit_code=2),
    )
    sandbox.commands.next_async_command_handle = handle
    state = E2BSandboxSessionState(
        session_id=uuid.uuid4(),
        manifest=Manifest(root="/workspace"),
        snapshot=NoopSnapshot(id="snapshot"),
        sandbox_id=sandbox.sandbox_id,
        workspace_root_ready=True,
    )
    session = E2BSandboxSession.from_state(state, sandbox=sandbox)

    started = await asyncio.wait_for(
        session.pty_exec_start("false", shell=False, tty=False, yield_time_s=10),
        timeout=1,
    )

    assert started.process_id is None
    assert started.exit_code == 2
    assert started.output == b""
    assert handle.wait_calls == 1
    assert handle.kill_calls == 0


@pytest.mark.asyncio
async def test_e2b_pty_start_non_tty_keeps_session_until_waiter_closes_output() -> None:
    sandbox = _FakeE2BSandbox()
    handle = _FakeE2BAsyncCommandHandle(initial_exit_code=0, wait_until_released=True)
    sandbox.commands.next_async_command_handle = handle
    state = E2BSandboxSessionState(
        session_id=uuid.uuid4(),
        manifest=Manifest(root="/workspace"),
        snapshot=NoopSnapshot(id="snapshot"),
        sandbox_id=sandbox.sandbox_id,
        workspace_root_ready=True,
    )
    session = E2BSandboxSession.from_state(state, sandbox=sandbox)

    started = await asyncio.wait_for(
        session.pty_exec_start("true", shell=False, tty=False, yield_time_s=0.25),
        timeout=1,
    )

    assert started.process_id is not None
    assert started.exit_code is None
    assert started.output == b""
    assert handle.kill_calls == 0

    for _ in range(10):
        if handle.wait_calls:
            break
        await asyncio.sleep(0)

    assert handle.wait_calls == 1
    assert not handle.wait_cancelled

    handle.release_wait()
    await asyncio.sleep(0)
    finished = await session.pty_write_stdin(
        session_id=started.process_id,
        chars="",
        yield_time_s=0,
    )

    assert finished.process_id is None
    assert finished.exit_code == 0
    assert finished.output == b""


@pytest.mark.asyncio
async def test_e2b_waiter_closes_output_after_pending_callback_append() -> None:
    sandbox = _FakeE2BSandbox()
    entry = _E2BPtyProcessEntry(handle=_FakeE2BAsyncCommandHandle(), tty=False, sandbox=sandbox)
    await entry.output_lock.acquire()

    async def append_terminal_tail() -> None:
        async with entry.output_lock:
            entry.output_chunks.append(b"tail")

    callback_task = asyncio.create_task(append_terminal_tail())
    await asyncio.sleep(0)
    session = E2BSandboxSession.from_state(
        E2BSandboxSessionState(
            session_id=uuid.uuid4(),
            manifest=Manifest(root="/workspace"),
            snapshot=NoopSnapshot(id="snapshot"),
            sandbox_id="sandbox-id",
            workspace_root_ready=True,
        ),
        sandbox=sandbox,
    )
    waiter_task = asyncio.create_task(session._run_pty_waiter(entry))  # noqa: SLF001
    await asyncio.sleep(0)

    assert entry.output_closed.is_set() is False

    entry.output_lock.release()
    await callback_task
    await waiter_task

    assert entry.output_closed.is_set() is True
    assert list(entry.output_chunks) == [b"tail"]


def test_e2b_prune_prefers_settled_output_over_exit_visible_entry() -> None:
    from agents.sandbox.session.pty_types import PTY_PROCESSES_MAX

    sandbox = _FakeE2BSandbox()
    session = E2BSandboxSession.from_state(
        E2BSandboxSessionState(
            session_id=uuid.uuid4(),
            manifest=Manifest(root="/workspace"),
            snapshot=NoopSnapshot(id="snapshot"),
            sandbox_id=sandbox.sandbox_id,
            workspace_root_ready=True,
        ),
        sandbox=sandbox,
    )
    exit_visible = _E2BPtyProcessEntry(
        sandbox=sandbox,
        handle=_FakeE2BAsyncCommandHandle(initial_exit_code=0),
        tty=False,
        last_used=0,
    )
    settled = _E2BPtyProcessEntry(
        sandbox=sandbox,
        handle=_FakeE2BAsyncCommandHandle(initial_exit_code=0),
        tty=False,
        last_used=1,
    )
    settled.output_closed.set()
    session._pty_processes = {1: exit_visible, 2: settled}  # noqa: SLF001
    for process_id in range(3, PTY_PROCESSES_MAX + 1):
        session._pty_processes[process_id] = _E2BPtyProcessEntry(  # noqa: SLF001
            sandbox=sandbox,
            handle=_FakeE2BAsyncCommandHandle(),
            tty=False,
            last_used=float(process_id),
        )
    session._reserved_pty_process_ids = set(session._pty_processes)  # noqa: SLF001

    removed = session._prune_pty_processes_if_needed()  # noqa: SLF001

    assert removed is settled
    assert 1 in session._pty_processes  # noqa: SLF001
    assert 2 not in session._pty_processes  # noqa: SLF001


@pytest.mark.asyncio
async def test_e2b_pty_start_non_tty_running_command_cleans_up_waiter() -> None:
    sandbox = _FakeE2BSandbox()
    handle = _FakeE2BAsyncCommandHandle(wait_never=True)
    sandbox.commands.next_async_command_handle = handle
    state = E2BSandboxSessionState(
        session_id=uuid.uuid4(),
        manifest=Manifest(root="/workspace"),
        snapshot=NoopSnapshot(id="snapshot"),
        sandbox_id=sandbox.sandbox_id,
        workspace_root_ready=True,
    )
    session = E2BSandboxSession.from_state(state, sandbox=sandbox)

    started = await session.pty_exec_start("sleep", "60", shell=False, tty=False, yield_time_s=0.01)

    assert started.process_id is not None
    assert started.exit_code is None
    assert handle.wait_calls == 1
    assert handle.kill_calls == 0

    await session.pty_terminate_all()

    assert handle.wait_cancelled
    assert handle.kill_calls == 1


@pytest.mark.asyncio
async def test_e2b_pty_start_non_tty_wraps_background_run_failures() -> None:
    sandbox = _FakeE2BSandbox()
    sandbox.commands.background_error = RuntimeError("background failed")
    state = E2BSandboxSessionState(
        session_id=uuid.uuid4(),
        manifest=Manifest(root="/workspace"),
        snapshot=NoopSnapshot(id="snapshot"),
        sandbox_id=sandbox.sandbox_id,
        workspace_root_ready=True,
    )
    session = E2BSandboxSession.from_state(state, sandbox=sandbox)

    with pytest.raises(ExecTransportError) as exc_info:
        await session.pty_exec_start("python3", shell=False, tty=False)

    assert isinstance(exc_info.value.__cause__, RuntimeError)
    assert str(exc_info.value.__cause__) == "background failed"


async def _create_e2b_session(
    monkeypatch: pytest.MonkeyPatch,
    sandbox: _FakeE2BSandbox,
    *,
    pause_on_exit: bool = False,
    workspace_persistence: Literal["tar", "snapshot"] = "tar",
    snapshot: LocalSnapshotSpec | None = None,
    manifest: Manifest | None = None,
    instrumentation: Instrumentation | None = None,
    cleanup_s: float | None = None,
) -> tuple[E2BSandboxClient, SandboxSession]:
    # The fake provider exposes remote lifecycle calls and live PTYs behind the public client.
    class Factory:
        @staticmethod
        async def create(**kwargs: object) -> _FakeE2BSandbox:
            return sandbox

    monkeypatch.setattr(e2b_module, "_import_sandbox_class", lambda _: Factory)
    client = E2BSandboxClient(instrumentation=instrumentation)
    session = await client.create(
        options=E2BSandboxClientOptions(
            sandbox_type="e2b",
            pause_on_exit=pause_on_exit,
            workspace_persistence=workspace_persistence,
            timeouts={"cleanup_s": cleanup_s} if cleanup_s is not None else None,
        ),
        snapshot=snapshot,
        manifest=manifest,
    )
    return client, session


class _BackgroundCommandEntry(BaseEntry):
    type: Literal["test-e2b-background-command"] = "test-e2b-background-command"

    async def apply(
        self, session: BaseSandboxSession, dest: Path, base_dir: Path
    ) -> list[MaterializedFile]:
        await session.pty_exec_start("server", shell=False, tty=False, yield_time_s=0)
        return []


@pytest.mark.asyncio
@pytest.mark.parametrize("exit_code", [None, 0], ids=["running", "exited-with-open-stream"])
async def test_e2b_delete_releases_process_started_by_manifest(
    monkeypatch: pytest.MonkeyPatch, exit_code: int | None
) -> None:
    sandbox = _FakeE2BSandbox()
    handle = _FakeE2BAsyncCommandHandle(initial_exit_code=exit_code, wait_never=True)
    sandbox.commands.next_async_command_handle = handle
    client, session = await _create_e2b_session(
        monkeypatch, sandbox, manifest=Manifest(entries={"server": _BackgroundCommandEntry()})
    )

    await asyncio.wait_for(session.start(), timeout=5)
    assert handle.wait_calls == 1
    await client.delete(session)
    assert handle.wait_cancelled
    assert handle.kill_calls == (1 if exit_code is None else 0)
    assert sandbox.kill_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("pause_on_exit", [False, True], ids=["kill", "pause"])
async def test_e2b_delete_releases_live_session_once(
    monkeypatch: pytest.MonkeyPatch, pause_on_exit: bool
) -> None:
    sandbox = _FakeE2BSandbox()
    client, session = await _create_e2b_session(monkeypatch, sandbox, pause_on_exit=pause_on_exit)
    await session.start()
    started = await session.pty_exec_start("python3", shell=False, tty=True, yield_time_s=0)
    assert started.process_id is not None

    deleted_session = await client.delete(session)
    assert deleted_session is session
    assert sandbox.pty.handle.exit_code == 0
    await client.delete(session)
    assert (sandbox.pause_calls, sandbox.kill_calls) == ((1, 0) if pause_on_exit else (0, 1))


@pytest.mark.asyncio
async def test_e2b_delete_before_start_falls_back_to_kill_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = _FakeE2BSandbox()
    client, session = await _create_e2b_session(monkeypatch, sandbox, pause_on_exit=True)
    sandbox.pause_error = RuntimeError("pause failed")

    await client.delete(session)
    await client.delete(session)
    assert (sandbox.pause_calls, sandbox.kill_calls) == (1, 1)


@pytest.mark.asyncio
async def test_e2b_delete_after_failed_context_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    sandbox = _FakeE2BSandbox()
    client, session = await _create_e2b_session(monkeypatch, sandbox)
    sandbox.commands.mkdir_result = _FakeE2BResult(stderr="mkdir failed", exit_code=2)

    with pytest.raises(WorkspaceStartError):
        async with session:
            pytest.fail("Workspace setup should fail before context entry.")
    await client.delete(session)
    assert sandbox.kill_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operation, cleanup",
    [
        ("start", "stop"),
        ("start", "shutdown"),
        ("persist_workspace", "shutdown"),
        ("hydrate_workspace", "shutdown"),
        ("stop", "shutdown"),
    ],
)
async def test_e2b_start_callback_rejects_reentrant_cleanup(
    monkeypatch: pytest.MonkeyPatch, operation: str, cleanup: str
) -> None:
    entered = asyncio.Event()
    deleting = asyncio.Event()
    exited = asyncio.Event()
    sandbox = _FakeE2BSandbox()

    async def on_event(event: SandboxSessionEvent, inner: BaseSandboxSession) -> None:
        if event.op == operation and event.phase == "start":
            entered.set()
            await deleting.wait()
            try:
                if cleanup == "stop":
                    await inner.stop()
                elif operation == "persist_workspace":
                    await inner.shutdown()
                elif operation == "stop":
                    # A callback can also capture the public wrapper.
                    await asyncio.gather(session.shutdown())
                else:
                    await asyncio.gather(inner.shutdown())
            finally:
                exited.set()

    client, session = await _create_e2b_session(
        monkeypatch, sandbox, instrumentation=Instrumentation(sinks=[CallbackSink(on_event)])
    )

    if operation != "start":
        await session.start()
    initial_commands = list(sandbox.commands.calls)

    async def run() -> None:
        with pytest.raises(RuntimeError, match="sandbox event sink failed") as raised:
            if operation == "start":
                await session.start()
            elif operation == "stop":
                await session.stop()
            elif operation == "hydrate_workspace":
                await session.hydrate_workspace(io.BytesIO(_tar_bytes()))
            else:
                await session.persist_workspace()
        cause = raised.value.__context__
        assert isinstance(cause, RuntimeError)
        assert "start callback" in str(cause)

    async def delete() -> None:
        await entered.wait()
        deleting.set()
        await client.delete(session)
        assert exited.is_set()

    await asyncio.wait_for(asyncio.gather(run(), delete()), timeout=5)
    assert sandbox.commands.calls == initial_commands
    assert sandbox.kill_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("child", [False, True], ids=["direct", "gather"])
@pytest.mark.parametrize("outer_close", [False, True], ids=["stop", "aclose"])
async def test_e2b_stop_finish_rejects_recursive_close(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, outer_close: bool, child: bool
) -> None:
    saved = asyncio.Event()
    deleting = asyncio.Event()
    sandbox = _FakeE2BSandbox()

    async def close(session: BaseSandboxSession) -> None:
        if child:
            await asyncio.gather(session.aclose())
        else:
            await session.aclose()

    async def observe(event: SandboxSessionEvent, session: BaseSandboxSession) -> None:
        if event.op == "stop" and event.phase == "finish":
            assert await session.state.snapshot.restorable()
            saved.set()
            if outer_close:
                with pytest.raises(RuntimeError, match="recursive.*aclose"):
                    await close(session)
                assert sandbox.kill_calls == 0
            else:
                await deleting.wait()
                assert sandbox.kill_calls == 0
                await close(session)

    client, session = await _create_e2b_session(
        monkeypatch,
        sandbox,
        snapshot=LocalSnapshotSpec(base_path=tmp_path),
        instrumentation=Instrumentation(sinks=[CallbackSink(observe)]),
    )
    await session.start()
    sandbox.commands.next_result = _FakeE2BResult(stdout=base64.b64encode(_tar_bytes()).decode())

    async def stop() -> None:
        with pytest.raises(RuntimeError, match="sandbox event sink failed") as raised:
            await session.stop()
        assert isinstance(raised.value.__context__, RuntimeError)
        assert "aclose" in str(raised.value.__context__)

    async def delete() -> None:
        await saved.wait()
        deleting.set()
        await client.delete(session)

    if outer_close:
        await asyncio.wait_for(session.aclose(), timeout=5)
    else:
        await asyncio.wait_for(asyncio.gather(stop(), delete()), timeout=5)
    assert saved.is_set()
    assert await session.state.snapshot.restorable()
    assert sandbox.kill_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("context_exit", [False, True], ids=["stop", "context-exit"])
@pytest.mark.parametrize("phase", ["start", "finish"])
async def test_e2b_stop_callback_rejects_delete_and_allows_shutdown_after_save(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, context_exit: bool, phase: str
) -> None:
    entered = asyncio.Event()
    deleting = asyncio.Event()
    finished = asyncio.Event()
    sandbox = _FakeE2BSandbox()

    async def observe(event: SandboxSessionEvent, inner: BaseSandboxSession) -> None:
        if event.op == "stop" and event.phase == phase:
            entered.set()
            await deleting.wait()
            assert sandbox.kill_calls == 0
            with pytest.raises(RuntimeError, match="recursive.*delete"):
                if phase == "start":
                    await client.delete(session)
                else:
                    await asyncio.gather(client.delete(session))
            assert sandbox.kill_calls == 0
            if phase == "start":
                with pytest.raises(RuntimeError, match="start callback"):
                    await asyncio.gather(inner.shutdown())
                with pytest.raises(RuntimeError, match="start callback"):
                    await inner.shutdown()
        if event.op == "stop" and event.phase == "finish":
            assert await inner.state.snapshot.restorable()
            assert sandbox.kill_calls == 0
            if phase == "finish":
                await asyncio.gather(inner.shutdown())
                assert sandbox.kill_calls == 1
            finished.set()

    client, session = await _create_e2b_session(
        monkeypatch,
        sandbox,
        snapshot=LocalSnapshotSpec(base_path=tmp_path),
        instrumentation=Instrumentation(sinks=[CallbackSink(observe)]),
    )
    archive = _FakeE2BResult(stdout=base64.b64encode(_tar_bytes()).decode())

    async def checkpoint() -> None:
        if context_exit:
            async with session:
                sandbox.commands.next_result = archive
        else:
            await session.start()
            sandbox.commands.next_result = archive
            await session.stop()

    async def delete() -> None:
        await entered.wait()
        deleting.set()
        await client.delete(session)
        assert finished.is_set()

    await asyncio.wait_for(asyncio.gather(checkpoint(), delete()), timeout=5)
    assert sandbox.kill_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["direct", "gather", "checkpoint"])
async def test_e2b_shutdown_callback_shares_close_with_awaited_cleanup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mode: str
) -> None:
    entered = asyncio.Event()
    deleting = asyncio.Event()
    finished = asyncio.Event()
    sandbox = _FakeE2BSandbox()

    async def observe(event: SandboxSessionEvent, inner: BaseSandboxSession) -> None:
        if event.op == "stop" and event.phase == "finish":
            assert await inner.state.snapshot.restorable()
            assert sandbox.kill_calls == 0
            await asyncio.gather(inner.shutdown())
        if event.op != "shutdown":
            return
        if event.phase == "start":
            entered.set()
            await deleting.wait()
            assert sandbox.kill_calls == 0
            if mode == "checkpoint":
                # A checkpoint inside the notification must preserve the outer shutdown target.
                await session.stop()
            elif mode == "gather":
                await asyncio.gather(inner.shutdown())
            else:
                await inner.shutdown()
            assert sandbox.kill_calls == 1
        else:
            finished.set()

    client, session = await _create_e2b_session(
        monkeypatch,
        sandbox,
        snapshot=LocalSnapshotSpec(base_path=tmp_path) if mode == "checkpoint" else None,
        instrumentation=Instrumentation(sinks=[CallbackSink(observe)]),
    )
    await session.start()
    if mode == "checkpoint":
        sandbox.commands.next_result = _FakeE2BResult(
            stdout=base64.b64encode(_tar_bytes()).decode()
        )

    async def delete() -> None:
        await entered.wait()
        deleting.set()
        await client.delete(session)
        assert finished.is_set()

    await asyncio.wait_for(asyncio.gather(session.shutdown(), delete()), timeout=5)
    assert sandbox.kill_calls == 1


@pytest.mark.asyncio
async def test_e2b_shutdown_callback_keeps_original_target_after_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered = asyncio.Event()
    restarted = asyncio.Event()
    sandbox = _FakeE2BSandbox()

    async def observe(event: SandboxSessionEvent, inner: BaseSandboxSession) -> None:
        if event.op == "shutdown" and event.phase == "start":
            entered.set()
            await restarted.wait()
            # A captured wrapper must not emit the shutdown event recursively.
            await asyncio.gather(session.shutdown())

    client, session = await _create_e2b_session(
        monkeypatch, sandbox, instrumentation=Instrumentation(sinks=[CallbackSink(observe)])
    )
    await session.start()

    async def restart() -> None:
        await entered.wait()
        await session.start()
        restarted.set()

    await asyncio.wait_for(asyncio.gather(session.shutdown(), restart()), timeout=5)
    assert sandbox.kill_calls == 0
    await client.delete(session)
    assert sandbox.kill_calls == 1


@pytest.mark.asyncio
async def test_e2b_background_start_callback_can_wait_for_shutdown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requested = asyncio.Event()
    sandbox = _AutoResumingSandbox()

    async def cleanup(event: SandboxSessionEvent, session: BaseSandboxSession) -> None:
        if event.op == "start" and event.phase == "start":
            requested.set()
            await session.shutdown()

    async def observe(event: SandboxSessionEvent, session: BaseSandboxSession) -> None:
        if event.op == "start" and event.phase == "start":
            await requested.wait()
            assert sandbox.pause_calls == 0

    instrumentation = Instrumentation(
        sinks=[CallbackSink(cleanup, mode="best_effort"), CallbackSink(observe)]
    )
    _, session = await _create_e2b_session(
        monkeypatch, sandbox, pause_on_exit=True, instrumentation=instrumentation
    )
    await asyncio.wait_for(session.start(), timeout=5)
    await asyncio.wait_for(instrumentation.flush(), timeout=5)
    assert sandbox.commands.calls
    assert sandbox.paused
    assert sandbox.pause_calls == 1


@pytest.mark.asyncio
async def test_e2b_failed_start_event_preserves_seed_snapshot(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def fail_start(event: SandboxSessionEvent, inner: BaseSandboxSession) -> None:
        if event.op == "start" and event.phase == "start":
            raise RuntimeError("Start sink failed")

    sandbox = _FakeE2BSandbox()
    client, session = await _create_e2b_session(
        monkeypatch,
        sandbox,
        snapshot=LocalSnapshotSpec(base_path=tmp_path),
        instrumentation=Instrumentation(sinks=[CallbackSink(fail_start)]),
    )
    seed = _tar_bytes()
    await session.state.snapshot.persist(io.BytesIO(seed))
    with pytest.raises(RuntimeError, match="sandbox event sink failed"):
        await session.start()
    await session.aclose()
    await client.delete(session)
    with await session.state.snapshot.restore() as archive:
        assert archive.read() == seed
    assert sandbox.kill_calls == 1


@pytest.mark.asyncio
async def test_e2b_failed_start_callback_can_shutdown(monkeypatch: pytest.MonkeyPatch) -> None:
    killing = asyncio.Event()
    deleting = asyncio.Event()

    class Sandbox(_FakeE2BSandbox):
        # Hold the callback's release until external deletion has also requested cleanup.
        async def kill(self) -> None:
            killing.set()
            await deleting.wait()
            await super().kill()

    sandbox = Sandbox()
    sandbox.commands.mkdir_result = _FakeE2BResult(stderr="mkdir failed", exit_code=2)
    failures: list[BaseException | None] = []

    async def on_event(event: SandboxSessionEvent, session: BaseSandboxSession) -> None:
        if event.op == "start" and event.phase == "finish" and not event.ok:
            failures.append(sys.exc_info()[1])
            await session.shutdown()

    client, session = await _create_e2b_session(
        monkeypatch, sandbox, instrumentation=Instrumentation(sinks=[CallbackSink(on_event)])
    )

    async def start() -> None:
        with pytest.raises(WorkspaceStartError) as raised:
            await session.start()
        assert raised.value.context["reason"] == "workspace_root_nonzero_exit"
        assert len(failures) == 1 and raised.value is failures[0]

    async def delete() -> None:
        await killing.wait()
        deleting.set()
        await client.delete(session)

    await asyncio.wait_for(asyncio.gather(start(), delete()), timeout=5)
    assert sandbox.kill_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "persistence, pause, block_event",
    [
        pytest.param("tar", False, True, id="start-notification"),
        pytest.param("tar", False, False, id="kill-tar"),
        pytest.param("tar", True, False, id="pause-tar"),
        pytest.param("snapshot", False, False, id="kill-snapshot"),
        pytest.param("snapshot", True, False, id="pause-snapshot"),
    ],
)
async def test_e2b_delete_waits_for_direct_workspace_export(
    monkeypatch: pytest.MonkeyPatch,
    persistence: Literal["tar", "snapshot"],
    pause: bool,
    block_event: bool,
) -> None:
    exporting = asyncio.Event()
    release = asyncio.Event()
    deleting = asyncio.Event()
    events: list[SandboxSessionEvent] = []

    async def block() -> None:
        exporting.set()
        await release.wait()

    async def observe(event: SandboxSessionEvent, session: BaseSandboxSession) -> None:
        if event.op != "persist_workspace":
            return
        events.append(event)
        if block_event and event.phase == "start":
            await block()

    sandbox = _FakeE2BSandbox()
    client, session = await _create_e2b_session(
        monkeypatch,
        sandbox,
        pause_on_exit=pause,
        workspace_persistence=persistence,
        instrumentation=Instrumentation(sinks=[CallbackSink(observe)]),
    )
    await session.start()

    # Suspend either the initial inline notification or the actual provider export.
    async def export(*args: object, **kwargs: object) -> object:
        if not block_event:
            await block()
        if persistence == "snapshot":
            return await create_snapshot()
        return _FakeE2BResult(stdout=base64.b64encode(payload).decode())

    async def delete() -> None:
        deleting.set()
        await client.delete(session)

    create_snapshot = sandbox.create_snapshot
    if persistence == "snapshot":
        payload = e2b_module._encode_e2b_snapshot_ref(snapshot_id=sandbox.created_snapshot_id)
        monkeypatch.setattr(sandbox, "create_snapshot", export)
    else:
        payload = _tar_bytes()
        monkeypatch.setattr(sandbox.commands, "run", export)
    saving = asyncio.create_task(session.persist_workspace())
    try:
        await asyncio.wait_for(exporting.wait(), timeout=5)
        deletion = asyncio.create_task(delete())
        await deleting.wait()
        releases_during_export = sandbox.pause_calls + sandbox.kill_calls
    finally:
        release.set()
    with await asyncio.wait_for(saving, timeout=5) as archive:
        assert archive.read() == payload
    await asyncio.wait_for(deletion, timeout=5)
    assert [event.phase for event in events] == ["start", "finish"]
    assert events[0].data["workspace_root"] == str(session.state.manifest.root)
    assert events[1].data["bytes"] == len(payload)
    assert releases_during_export == 0
    assert (sandbox.pause_calls, sandbox.kill_calls) == ((1, 0) if pause else (0, 1))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cleanup, pause, block_event",
    [("delete", False, False), ("aclose", True, False), ("both", False, True)],
)
async def test_e2b_cleanup_waits_for_direct_native_restore(
    monkeypatch: pytest.MonkeyPatch, cleanup: str, pause: bool, block_event: bool
) -> None:
    original = _FakeE2BSandbox()
    replacement = _FakeE2BSandbox()
    replacement.sandbox_id = "sb-replacement"
    blocked = asyncio.Event()
    release = asyncio.Event()
    events: list[SandboxSessionEvent] = []

    async def block() -> None:
        blocked.set()
        await release.wait()

    async def observe(event: SandboxSessionEvent, inner: BaseSandboxSession) -> None:
        if event.op == "hydrate_workspace":
            events.append(event)
            if block_event and event.phase == "start":
                await block()

    client, session = await _create_e2b_session(
        monkeypatch,
        original,
        pause_on_exit=pause,
        workspace_persistence="snapshot",
        instrumentation=Instrumentation(sinks=[CallbackSink(observe)]),
    )
    await session.start()
    archive = await session.persist_workspace()

    # Suspend provider creation after the old sandbox has already been retired.
    class Factory:
        @staticmethod
        async def create(**kwargs: object) -> _FakeE2BSandbox:
            if not block_event:
                await block()
            return replacement

    monkeypatch.setattr(e2b_module, "_import_sandbox_class", lambda _: Factory)
    started = asyncio.Event()

    async def close(operation: str) -> None:
        started.set()
        if operation == "delete":
            await client.delete(session)
        else:
            await session.aclose()

    closing: list[asyncio.Task[None]] = []
    with archive:
        restoring = asyncio.create_task(session.hydrate_workspace(archive))
        try:
            await asyncio.wait_for(blocked.wait(), timeout=5)
            for operation in ["aclose", "delete"] if cleanup == "both" else [cleanup]:
                started.clear()
                closing.append(asyncio.create_task(close(operation)))
                await started.wait()
            early = (original.kill_calls, original.pause_calls, any(t.done() for t in closing))
        finally:
            release.set()
            await asyncio.wait_for(asyncio.gather(restoring, *closing), timeout=5)

    assert early == (0 if block_event else 1, 0, False)
    assert [event.phase for event in events] == ["start", "finish"]
    assert events[0].data["untar_dir"] == str(session.state.manifest.root)
    assert isinstance(session.state, E2BSandboxSessionState)
    assert session.state.sandbox_id == replacement.sandbox_id
    assert (original.kill_calls, original.pause_calls) == (1, 0)
    assert (replacement.kill_calls, replacement.pause_calls) == ((0, 1) if pause else (1, 0))
    await client.delete(session)
    assert replacement.kill_calls + replacement.pause_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["extract", "remove", "failure", "cancel"])
async def test_e2b_cleanup_waits_for_direct_tar_restore(
    monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    sandbox = _FakeE2BSandbox()
    client, session = await _create_e2b_session(monkeypatch, sandbox)
    await session.start()
    blocked = asyncio.Event()
    release = asyncio.Event()
    closing = asyncio.Event()
    order: list[str] = []

    # Observe the actual extraction and temporary file removal requests.
    async def run(command: str, **kwargs: object) -> _FakeE2BResult:
        step = "remove" if command.startswith("rm -f --") else "extract"
        order.append(step)
        if step == "extract" and phase == "failure":
            return _FakeE2BResult(exit_code=2)
        if step == ("extract" if phase in ("extract", "cancel") else "remove"):
            blocked.set()
            await release.wait()
        if step == "remove":
            order.append("removed")
        return _FakeE2BResult()

    async def close() -> None:
        closing.set()
        if phase == "extract":
            await client.delete(session)
        else:
            await session.aclose()
        order.append("closed")

    monkeypatch.setattr(sandbox.commands, "run", run)
    restoring = asyncio.create_task(session.hydrate_workspace(io.BytesIO(_tar_bytes())))
    try:
        await asyncio.wait_for(blocked.wait(), timeout=5)
        cleanup = asyncio.create_task(close())
        await closing.wait()
        early_kills = sandbox.kill_calls
        if phase == "cancel":
            restoring.cancel()
    finally:
        release.set()
    if phase == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(restoring, timeout=5)
    elif phase == "failure":
        with pytest.raises(WorkspaceArchiveWriteError) as exc:
            await asyncio.wait_for(restoring, timeout=5)
        assert exc.value.context["reason"] == "hydrate_nonzero_exit"
    else:
        await asyncio.wait_for(restoring, timeout=5)
    await asyncio.wait_for(cleanup, timeout=5)
    assert early_kills == 0
    assert order == ["extract", "remove", "removed", "closed"]
    assert sandbox.kill_calls == 1


@pytest.mark.asyncio
async def test_e2b_restore_finish_can_shutdown_after_failed_native_creation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = _FakeE2BSandbox()
    finished = asyncio.Event()

    async def observe(event: SandboxSessionEvent, inner: BaseSandboxSession) -> None:
        if event.op == "hydrate_workspace" and event.phase == "finish":
            await asyncio.gather(inner.shutdown())
            finished.set()

    client, session = await _create_e2b_session(
        monkeypatch, sandbox, instrumentation=Instrumentation(sinks=[CallbackSink(observe)])
    )

    class Factory:
        @staticmethod
        async def create(**kwargs: object) -> _FakeE2BSandbox:
            raise RuntimeError("creation failed")

    monkeypatch.setattr(e2b_module, "_import_sandbox_class", lambda _: Factory)
    archive = io.BytesIO(e2b_module._encode_e2b_snapshot_ref(snapshot_id="snap-123"))
    with pytest.raises(WorkspaceArchiveWriteError) as exc:
        await asyncio.wait_for(session.hydrate_workspace(archive), timeout=5)
    assert exc.value.context["reason"] == "native_snapshot_restore_failed"
    assert finished.is_set()
    await client.delete(session)
    assert isinstance(session.state, E2BSandboxSessionState)
    assert session.state.sandbox_id == sandbox.sandbox_id


@pytest.mark.asyncio
async def test_e2b_delete_after_shutdown_does_not_pause_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = _FakeE2BSandbox()
    client, session = await _create_e2b_session(monkeypatch, sandbox, pause_on_exit=True)

    await session.shutdown()
    sandbox.pause_error = RuntimeError("unexpected second pause")
    await client.delete(session)
    assert (sandbox.pause_calls, sandbox.kill_calls) == (1, 0)

    sandbox.pause_error = None
    await session.start()
    await client.delete(session)
    assert (sandbox.pause_calls, sandbox.kill_calls) == (2, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["wrapper", "bound-session", "runner"])
async def test_e2b_pre_stop_hook_rejects_direct_shutdown_before_snapshot(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, entry: str
) -> None:
    sandbox = _FakeE2BSandbox()
    bound: list[BaseSandboxSession] = []

    async def observe(event: SandboxSessionEvent, inner: BaseSandboxSession) -> None:
        if event.op == "start" and event.phase == "finish":
            bound.append(inner)

    _, session = await _create_e2b_session(
        monkeypatch,
        sandbox,
        snapshot=LocalSnapshotSpec(base_path=tmp_path),
        instrumentation=Instrumentation(sinks=[CallbackSink(observe)]),
    )
    await session.start()
    target = bound[0] if entry == "bound-session" else session

    async def flush() -> None:
        with pytest.raises(RuntimeError, match="pre-stop"):
            await target.shutdown()
        assert sandbox.kill_calls == 0
        sandbox.commands.next_result = _FakeE2BResult(
            stdout=base64.b64encode(_tar_bytes()).decode()
        )

    target.register_pre_stop_hook(flush)
    if entry == "runner":
        # Runner-owned sessions execute hooks separately from stop and shutdown.
        await asyncio.wait_for(target.run_pre_stop_hooks(), timeout=5)
        await target.stop()
        await target.shutdown()
    else:
        await asyncio.wait_for(target.aclose(), timeout=5)
    assert await session.state.snapshot.restorable()
    assert sandbox.kill_calls == 1


@pytest.mark.asyncio
async def test_e2b_pre_stop_hook_rejects_child_cleanup_while_independent_delete_waits(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sandbox = _FakeE2BSandbox()
    client, session = await _create_e2b_session(
        monkeypatch, sandbox, snapshot=LocalSnapshotSpec(base_path=tmp_path)
    )
    await session.start()
    entered = asyncio.Event()
    deleting = asyncio.Event()
    flushed = asyncio.Event()

    async def flush() -> None:
        entered.set()
        await deleting.wait()
        with pytest.raises(RuntimeError, match="recursive.*delete"):
            await asyncio.gather(client.delete(session))
        with pytest.raises(RuntimeError, match="recursive.*aclose"):
            await asyncio.gather(session.aclose())
        with pytest.raises(RuntimeError, match="E2B cleanup"):
            await asyncio.gather(session.shutdown())
        assert sandbox.kill_calls == 0
        sandbox.commands.next_result = _FakeE2BResult(
            stdout=base64.b64encode(_tar_bytes()).decode()
        )
        flushed.set()

    async def delete() -> None:
        await entered.wait()
        deleting.set()
        await client.delete(session)
        assert flushed.is_set()
        assert await session.state.snapshot.restorable()

    session.register_pre_stop_hook(flush)
    await asyncio.wait_for(asyncio.gather(session.aclose(), delete()), timeout=5)
    assert sandbox.kill_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operation, restart, failed_kill",
    [
        ("shutdown", False, False),
        ("delete", False, False),
        ("delete", True, False),
        ("delete", False, True),
        ("delete", True, True),
    ],
)
async def test_e2b_cleanup_waits_for_close_and_preserves_restart(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    operation: str,
    restart: bool,
    failed_kill: bool,
) -> None:
    sandbox = _FakeE2BSandbox()
    if failed_kill:
        sandbox.kill_error = RuntimeError("temporary failure")
    client, session = await _create_e2b_session(
        monkeypatch,
        sandbox,
        pause_on_exit=not failed_kill,
        snapshot=LocalSnapshotSpec(base_path=tmp_path),
    )
    await session.start()
    flushing = asyncio.Event()
    release = asyncio.Event()
    cleaning = asyncio.Event()

    async def flush() -> None:
        flushing.set()
        await release.wait()
        await session.exec("true", shell=False)
        sandbox.commands.next_result = _FakeE2BResult(
            stdout=base64.b64encode(_tar_bytes()).decode()
        )

    async def cleanup() -> None:
        cleaning.set()
        if operation == "shutdown":
            await session.shutdown()
        else:
            await client.delete(session)

    async def close() -> None:
        await session.aclose()
        sandbox.kill_error = None
        if restart:
            # Restart before the pending cleanup gets another turn on the event loop.
            await session.start()

    session.register_pre_stop_hook(flush)
    closing = asyncio.create_task(close())
    try:
        await asyncio.wait_for(flushing.wait(), timeout=5)
        pending = asyncio.create_task(cleanup())
        await cleaning.wait()
        releases_during_flush = sandbox.pause_calls + sandbox.kill_calls
    finally:
        release.set()
        await asyncio.wait_for(closing, timeout=5)
    await pending
    assert releases_during_flush == 0
    assert await session.state.snapshot.restorable()
    if failed_kill:
        # Retry only if the failed close still owns the session.
        assert sandbox.kill_calls == (1 if restart else 2)
        await client.delete(session)
        assert sandbox.kill_calls == 2
        return
    assert sandbox.pause_calls == 1
    if restart:
        await client.delete(session)
        assert sandbox.pause_calls == 2
        return

    # Remote snapshot commands can auto-resume a paused sandbox.
    sandbox.commands.calls.clear()
    await session.aclose()
    await client.delete(session)
    assert sandbox.commands.calls == []
    assert (sandbox.pause_calls, sandbox.kill_calls) == (1, 0)


class _AutoResumingSandbox(_FakeE2BSandbox):
    # Model command and health requests waking a paused E2B sandbox.
    paused = False

    def __init__(self) -> None:
        super().__init__()
        run = self.commands.run

        async def resume_and_run(*args: Any, **kwargs: Any) -> object:
            self.paused = False
            return await run(*args, **kwargs)

        self.commands.run = resume_and_run

    async def pause(self) -> None:
        await super().pause()
        self.paused = True

    async def is_running(self, request_timeout: float | None = None) -> bool:
        self.paused = False
        return True


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="Requires POSIX execute bits.")
async def test_e2b_delete_waits_for_executable_upload(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sandbox = _AutoResumingSandbox()
    client, session = await _create_e2b_session(monkeypatch, sandbox, pause_on_exit=True)
    await session.start()
    source = tmp_path / "bin"
    source.mkdir()
    executable = source / "run"
    executable.write_bytes(b"x" * 65537)
    executable.chmod(0o700)
    sending = asyncio.Event()
    deleting = asyncio.Event()

    class Upload(_FakeE2BAsyncCommandHandle):
        # Each stdin request can wake the provider, including the one after deletion starts.
        async def send_stdin(self, data: bytes) -> None:
            sandbox.paused = False
            sending.set()
            await deleting.wait()

    async def delete() -> None:
        await sending.wait()
        deleting.set()
        await client.delete(session)

    upload = Upload()
    sandbox.commands.next_async_command_handle = upload
    await asyncio.wait_for(
        asyncio.gather(
            LocalDir(src=source).apply(session, Path("bin"), tmp_path, user="sandbox-user"),
            delete(),
        ),
        timeout=5,
    )
    assert upload.exit_code == 0
    assert sandbox.paused
    await client.delete(session)
    assert (sandbox.pause_calls, sandbox.kill_calls) == (1, 0)


@pytest.mark.asyncio
async def test_e2b_stop_finish_child_cannot_pause_a_restarted_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = _AutoResumingSandbox()
    started = asyncio.Event()
    resume = asyncio.Event()
    child: asyncio.Task[None] | None = None
    paused_during_hook: list[bool] = []

    async def observe(event: SandboxSessionEvent, inner: BaseSandboxSession) -> None:
        nonlocal child
        if event.op == "stop" and event.phase == "finish" and child is None:
            # Use the captured wrapper so a nested notification could outlive this callback.
            child = asyncio.create_task(session.shutdown())
            child.add_done_callback(lambda _: started.set())
            await started.wait()
        elif event.op == "shutdown" and event.phase == "start" and asyncio.current_task() is child:
            started.set()
            await resume.wait()

    _, session = await _create_e2b_session(
        monkeypatch,
        sandbox,
        pause_on_exit=True,
        instrumentation=Instrumentation(sinks=[CallbackSink(observe)]),
    )

    async def flush() -> None:
        assert child is not None
        resume.set()
        await child
        paused_during_hook.append(sandbox.paused)

    async def restart_and_close() -> None:
        await session.start()
        await session.stop()
        await session.start()
        await session.exec("true", shell=False)
        assert not sandbox.paused
        session.register_pre_stop_hook(flush)
        await session.aclose()

    await asyncio.wait_for(restart_and_close(), timeout=5)
    assert paused_during_hook == [False]
    assert sandbox.paused


@pytest.mark.asyncio
@pytest.mark.parametrize("remote_work", [False, True], ids=["local-hook", "remote-hook"])
async def test_e2b_close_after_shutdown_persists_reactivated_workspace(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, remote_work: bool
) -> None:
    sandbox = _AutoResumingSandbox()
    client, session = await _create_e2b_session(
        monkeypatch, sandbox, pause_on_exit=True, snapshot=LocalSnapshotSpec(base_path=tmp_path)
    )
    await session.start()

    async def flush() -> None:
        if remote_work:
            await session.exec("true", shell=False)
            assert not sandbox.paused
            sandbox.commands.next_result = _FakeE2BResult(
                stdout=base64.b64encode(_tar_bytes()).decode()
            )

    session.register_pre_stop_hook(flush)
    await session.shutdown()
    assert sandbox.paused
    await session.aclose()
    assert sandbox.paused
    assert await session.state.snapshot.restorable() is remote_work
    await client.delete(session)
    assert sandbox.pause_calls == (2 if remote_work else 1)
    assert sandbox.kill_calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["failed-snapshot", "workspace-sink"])
async def test_e2b_queued_delete_releases_workspace_reactivated_during_close(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, source: str
) -> None:
    blocked = asyncio.Event()
    release = asyncio.Event()
    closing = asyncio.Event()
    deleting = asyncio.Event()

    async def block() -> None:
        blocked.set()
        await release.wait()

    class Sandbox(_AutoResumingSandbox):
        async def pause(self) -> None:
            if source == "failed-snapshot":
                await block()
            await super().pause()

    sandbox = Sandbox()
    client, session = await _create_e2b_session(
        monkeypatch,
        sandbox,
        pause_on_exit=True,
        snapshot=LocalSnapshotSpec(base_path=tmp_path) if source == "failed-snapshot" else None,
        instrumentation=Instrumentation(sinks=[WorkspaceJsonlSink(mode="sync")])
        if source == "workspace-sink"
        else None,
    )
    await session.start()

    async def flush() -> None:
        if source == "failed-snapshot":
            await session.exec("true", shell=False)
            sandbox.commands.next_result = _FakeE2BResult(exit_code=1, stderr="snapshot failed")
        else:
            await block()

    async def close() -> None:
        closing.set()
        await session.aclose()

    async def delete() -> SandboxSession:
        deleting.set()
        return await client.delete(session)

    session.register_pre_stop_hook(flush)
    shutdown = None
    if source == "failed-snapshot":
        shutdown = asyncio.create_task(session.shutdown())
        await asyncio.wait_for(blocked.wait(), timeout=5)
    close_task = asyncio.create_task(close())
    try:
        await closing.wait()
        await asyncio.wait_for(blocked.wait(), timeout=5)
        deletion = asyncio.create_task(delete())
        await deleting.wait()
        assert not deletion.done()
    finally:
        release.set()
    if shutdown is not None:
        await shutdown
        with pytest.raises(WorkspaceArchiveReadError):
            await close_task
    else:
        await close_task
    assert await deletion is session
    assert sandbox.paused
    await client.delete(session)
    assert (sandbox.pause_calls, sandbox.kill_calls) == (2, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "phase", ["close", "delete", "shutdown-finish", "failed-hook", "failed-snapshot"]
)
async def test_e2b_cleanup_bounds_stalled_workspace_delivery(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, phase: str
) -> None:
    sandbox = _AutoResumingSandbox()
    stop_finished = asyncio.Event()

    async def observe(event: SandboxSessionEvent, inner: BaseSandboxSession) -> None:
        if event.op == "stop" and event.phase == "finish":
            stop_finished.set()

    instrumentation = Instrumentation(sinks=[WorkspaceJsonlSink(), CallbackSink(observe)])
    client, session = await _create_e2b_session(
        monkeypatch,
        sandbox,
        pause_on_exit=True,
        instrumentation=instrumentation,
        cleanup_s=1,
        snapshot=LocalSnapshotSpec(base_path=tmp_path) if phase == "failed-snapshot" else None,
    )
    await session.start()
    await instrumentation.flush()
    after_pause = phase in ("shutdown-finish", "failed-hook")
    if phase == "failed-hook":
        session.register_pre_stop_hook(session.shutdown)
    reading = asyncio.Event()
    cancelled = asyncio.Event()
    resume = asyncio.Event()
    finished = asyncio.Event()
    writes: list[str] = []

    async def read(path: str, format: str = "bytes") -> bytes:
        if after_pause and not sandbox.pause_calls:
            return b""
        # Model a provider that takes longer than the cleanup budget to unwind cancellation.
        task = asyncio.current_task()
        assert task is not None
        task.add_done_callback(lambda _: finished.set())
        reading.set()
        try:
            await resume.wait()
        except asyncio.CancelledError:
            cancelled.set()
            await resume.wait()
        # Even a read that returns after cancellation can wake the workspace.
        sandbox.paused = False
        return b""

    async def write(path: str, data: bytes, request_timeout: float | None = None) -> None:
        if reading.is_set():
            writes.append(path)

    monkeypatch.setattr(sandbox.files, "read", read)
    monkeypatch.setattr(sandbox.files, "write", write)
    if not after_pause:
        await session.running()
        await asyncio.wait_for(reading.wait(), timeout=5)
    if phase == "failed-snapshot":
        sandbox.commands.next_result = _FakeE2BResult(exit_code=1, stderr="snapshot failed")
    cleanup = (
        asyncio.create_task(client.delete(session))
        if phase == "delete"
        else asyncio.create_task(session.aclose())
    )
    try:
        if phase == "failed-snapshot":
            await asyncio.wait_for(stop_finished.wait(), timeout=5)
            # Wait for close to release the lock, then enqueue more logs during its final wait.
            await asyncio.wait_for(session.run_pre_stop_hooks(), timeout=5)
            await session.running()
        # A timeout must let the test unblock the outbox before waiting for cleanup to settle.
        _, pending = await asyncio.wait({cleanup}, timeout=4)
        assert not pending
        await asyncio.wait_for(cancelled.wait(), timeout=2)
        assert sandbox.paused is (phase != "failed-snapshot")
        pauses_before_return = 2 if after_pause else int(phase != "failed-snapshot")
        assert sandbox.pause_calls == pauses_before_return
        assert not finished.is_set()
    finally:
        resume.set()
        if phase == "failed-hook":
            with pytest.raises(RuntimeError, match="pre-stop"):
                await asyncio.wait_for(cleanup, timeout=5)
        elif phase == "failed-snapshot":
            with pytest.raises(WorkspaceArchiveReadError):
                await asyncio.wait_for(cleanup, timeout=5)
        else:
            await asyncio.wait_for(cleanup, timeout=5)
        await asyncio.wait_for(finished.wait(), timeout=5)
        await asyncio.wait_for(instrumentation.flush(), timeout=5)
    await client.delete(session)
    assert not writes
    assert sandbox.paused
    assert sandbox.pause_calls == pauses_before_return + 1
    assert sandbox.kill_calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "order", ["current-close", "original-close", "restart", "replacement", "other-emitter"]
)
async def test_e2b_reconnect_before_workspace_probe_expires(
    monkeypatch: pytest.MonkeyPatch, order: str
) -> None:
    sandbox = _AutoResumingSandbox()
    replacement = _AutoResumingSandbox()
    replacement.sandbox_id = "sb-replacement"
    instrumentation = Instrumentation(sinks=[WorkspaceJsonlSink()])
    client, emitter = await _create_e2b_session(
        monkeypatch,
        replacement if order == "other-emitter" else sandbox,
        pause_on_exit=True,
        instrumentation=instrumentation,
        cleanup_s=1,
    )
    await emitter.start()
    await instrumentation.flush()
    probing = asyncio.Event()
    cancelled = asyncio.Event()
    finish = asyncio.Event()
    settled = asyncio.Event()
    is_running = sandbox.is_running

    async def probe(request_timeout: float | None = None) -> bool:
        # Keep the original handle's request alive past the new owner's cleanup deadline.
        task = asyncio.current_task()
        assert task is not None
        task.add_done_callback(lambda _: settled.set())
        probing.set()
        try:
            await finish.wait()
        except asyncio.CancelledError:
            cancelled.set()
            await finish.wait()
        return await is_running(request_timeout)

    class Factory:
        @staticmethod
        async def connect(*, sandbox_id: str, timeout: int | None = None) -> _FakeE2BSandbox:
            if order == "replacement":
                raise RuntimeError("connect failed")
            handle = _FakeE2BSandbox()
            handle.sandbox_id = sandbox_id
            monkeypatch.setattr(handle, "pause", sandbox.pause)
            monkeypatch.setattr(handle, "is_running", is_running)
            return handle

        @staticmethod
        async def create(**kwargs: object) -> _FakeE2BSandbox:
            return sandbox if order == "other-emitter" else replacement

    monkeypatch.setattr(e2b_module, "_import_sandbox_class", lambda _: Factory)
    session = emitter
    if order == "other-emitter":
        # A shared sink uses its most recent binding even for another session's events.
        session = await client.create(
            options=E2BSandboxClientOptions(
                sandbox_type="e2b", pause_on_exit=True, timeouts={"cleanup_s": 1}
            )
        )
        await session.start()
        await instrumentation.flush()
    saved = client.serialize_session_state(session.state)
    monkeypatch.setattr(sandbox, "is_running", probe)
    await emitter.exec("true", shell=False)
    try:
        await asyncio.wait_for(probing.wait(), timeout=5)
        resumed = await client.resume(client.deserialize_session_state(saved))
        if order != "other-emitter":
            await resumed.start()
        if order in ("original-close", "restart"):
            # The old wrapper can expire the shared delivery while flushing its final events.
            await asyncio.wait_for(session.aclose(), timeout=5)
            await asyncio.wait_for(cancelled.wait(), timeout=2)
            assert not sandbox.paused
        if order == "other-emitter":
            # Delete before startup emits any events with the destination's session ID.
            await asyncio.wait_for(client.delete(resumed), timeout=5)
        else:
            await asyncio.wait_for(resumed.aclose(), timeout=5)
        await asyncio.wait_for(cancelled.wait(), timeout=2)
        if order == "replacement":
            assert replacement.paused
            await asyncio.wait_for(client.delete(session), timeout=5)
        assert sandbox.paused
        if order == "restart":
            await resumed.start()
            assert await resumed.running()
            assert not sandbox.paused
    finally:
        finish.set()
        await asyncio.wait_for(settled.wait(), timeout=5)
    assert sandbox.paused is (order != "restart")
    assert sandbox.pause_calls == (1 if order == "restart" else 2)
    await client.delete(resumed)
    assert sandbox.paused
    assert (sandbox.pause_calls, sandbox.kill_calls) == (2, 0)
    if order == "replacement":
        assert replacement.paused
        assert replacement.pause_calls == 1
    if order == "other-emitter":
        assert not replacement.paused
        assert await emitter.running()
        await client.delete(emitter)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "probe_on_start, restart",
    [
        (True, "none"),
        (False, "none"),
        (False, "start"),
        (False, "restart-delete"),
        (False, "resume"),
        (False, "resumed-delete"),
        (False, "resumed-shutdown"),
        (False, "cancel-flush"),
        (False, "during-pause"),
        (False, "failed-pause"),
        (False, "retry"),
        (False, "fallback"),
    ],
)
async def test_e2b_late_workspace_probe_after_delete(
    monkeypatch: pytest.MonkeyPatch, probe_on_start: bool, restart: str
) -> None:
    sandbox = _AutoResumingSandbox()
    instrumentation = Instrumentation(sinks=[WorkspaceJsonlSink()])
    client, session = await _create_e2b_session(
        monkeypatch, sandbox, pause_on_exit=True, instrumentation=instrumentation, cleanup_s=1
    )
    await session.start()
    await instrumentation.flush()
    saved = client.serialize_session_state(session.state)
    probing = asyncio.Event()
    cancelled = asyncio.Event()
    resume = asyncio.Event()
    settled = asyncio.Event()
    is_running = sandbox.is_running
    pausing = asyncio.Event()
    finish_pause = asyncio.Event()
    connecting = asyncio.Event()
    fail_connect = asyncio.Event()
    awake = asyncio.Event()
    pause = sandbox.pause
    overlap = restart in ("during-pause", "failed-pause")
    fail_release = restart in ("failed-pause", "retry")

    async def delayed_pause() -> None:
        if overlap and sandbox.pause_calls == 1:
            pausing.set()
            await finish_pause.wait()
        await pause()

    # Separate handles address the same remote sandbox when connect succeeds.
    class Factory:
        @staticmethod
        async def connect(*, sandbox_id: str, timeout: int | None = None) -> _FakeE2BSandbox:
            if restart == "cancel-flush":
                connecting.set()
                await fail_connect.wait()
            if restart in ("fallback", "cancel-flush"):
                raise RuntimeError("connect failed")
            if probe_on_start:
                await is_running()
                return sandbox
            handle = _FakeE2BSandbox()
            handle.sandbox_id = sandbox_id
            monkeypatch.setattr(handle, "pause", pause)
            await is_running()
            return handle

        @staticmethod
        async def create(**kwargs: object) -> _FakeE2BSandbox:
            replacement = _FakeE2BSandbox()
            replacement.sandbox_id = "sb-replacement"
            return replacement

    async def probe(request_timeout: float | None = None) -> bool:
        # Hold the first health request past deletion, even after the sink is cancelled.
        if not probing.is_set():
            task = asyncio.current_task()
            assert task is not None
            task.add_done_callback(lambda _: settled.set())
            probing.set()
            try:
                await resume.wait()
            except asyncio.CancelledError:
                cancelled.set()
                await resume.wait()
        result = await is_running(request_timeout)
        awake.set()
        return result

    monkeypatch.setattr(sandbox, "is_running", probe)
    monkeypatch.setattr(sandbox, "pause", delayed_pause)
    monkeypatch.setattr(e2b_module, "_import_sandbox_class", lambda _: Factory)
    if probe_on_start:
        # The restored workspace is ready before its first start notification completes.
        async def observe(event: SandboxSessionEvent, inner: BaseSandboxSession) -> None:
            if event.op == "start" and event.phase == "start":
                await asyncio.wait_for(probing.wait(), timeout=5)

        await client.delete(session)
        instrumentation.add_sink(CallbackSink(observe))
        session = await client.resume(client.deserialize_session_state(saved))
        await asyncio.wait_for(session.start(), timeout=5)
    elif restart == "resumed-shutdown":
        # This request retains the original cleanup context even after the successor pauses.
        await session.stop()
    else:
        await session.exec("true", shell=False)
    await asyncio.wait_for(probing.wait(), timeout=5)
    prior_pauses = sandbox.pause_calls
    original = session
    flush = asyncio.create_task(instrumentation.flush()) if restart == "cancel-flush" else None
    deletion = asyncio.create_task(client.delete(session))
    try:
        _, pending = await asyncio.wait({deletion}, timeout=4)
        assert not pending
        await deletion
        await asyncio.wait_for(cancelled.wait(), timeout=2)
        assert sandbox.paused
        assert sandbox.pause_calls == prior_pauses + 1
        if fail_release:
            sandbox.pause_error = RuntimeError("pause failed")
            sandbox.kill_error = RuntimeError("kill failed")
        if restart in ("start", "restart-delete"):
            await session.start()
            assert not sandbox.paused
        elif restart not in ("none", "retry"):
            state = client.deserialize_session_state(saved)
            if flush is not None:
                reconnect = asyncio.create_task(client.resume(state))
                await asyncio.wait_for(connecting.wait(), timeout=5)
                resume.set()
                await asyncio.wait_for(awake.wait(), timeout=5)
                flush.cancel()
                fail_connect.set()
                session = await asyncio.wait_for(reconnect, timeout=5)
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(flush, timeout=5)
            elif overlap:
                resume.set()
                await asyncio.wait_for(pausing.wait(), timeout=5)
                # Let resume finish its asynchronous setup before unblocking the old pause.
                ready = asyncio.Event()

                async def resolve(environment: object) -> dict[str, str]:
                    ready.set()
                    return {}

                monkeypatch.setattr(type(state.manifest.environment), "resolve", resolve)
                reconnect = asyncio.create_task(client.resume(state))
                await asyncio.wait_for(ready.wait(), timeout=5)
                finish_pause.set()
                session = await asyncio.wait_for(reconnect, timeout=5)
            else:
                session = await asyncio.wait_for(client.resume(state), timeout=5)
            await session.start()
        if restart in ("resumed-delete", "restart-delete"):
            await client.delete(session)
            assert sandbox.paused
        elif restart == "resumed-shutdown":
            await session.shutdown()
            assert sandbox.paused
    finally:
        fail_connect.set()
        finish_pause.set()
        resume.set()
        await asyncio.wait_for(settled.wait(), timeout=5)
        await asyncio.wait_for(deletion, timeout=5)

    if fail_release:
        assert sandbox.kill_calls == 1
        sandbox.pause_error = sandbox.kill_error = None
        if restart == "retry":
            # A failed bind must leave the caller's only session able to retry deletion.
            class FailingSink(WorkspaceJsonlSink):
                def bind(self, session: BaseSandboxSession) -> None:
                    raise RuntimeError("binding failed")

            instrumentation.add_sink(FailingSink())
            with pytest.raises(RuntimeError, match="binding failed"):
                await client.resume(client.deserialize_session_state(saved))
        await client.delete(original)
        assert sandbox.paused is (restart == "retry")
        assert sandbox.pause_calls == (3 if restart == "retry" else 2)
        await client.delete(session)
        assert sandbox.paused
        assert sandbox.pause_calls == 3
        return
    if restart in ("resumed-delete", "restart-delete", "resumed-shutdown"):
        assert sandbox.paused
        await client.delete(session)
        assert sandbox.pause_calls == 3
        return
    assert sandbox.paused is (restart in ("none", "fallback", "cancel-flush"))
    assert sandbox.pause_calls == prior_pauses + (1 if restart in ("start", "resume") else 2)
    await client.delete(session)
    assert sandbox.paused
    assert sandbox.pause_calls == prior_pauses + (3 if restart == "during-pause" else 2)
    assert sandbox.kill_calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["runner", "queued-sync", "queued-best-effort", "delete-first"])
async def test_e2b_runner_delete_settles_pending_workspace_delivery(
    monkeypatch: pytest.MonkeyPatch, order: str
) -> None:
    pausing = asyncio.Event()
    release = asyncio.Event()
    deleting = asyncio.Event()

    class Sandbox(_AutoResumingSandbox):
        async def pause(self) -> None:
            pausing.set()
            await release.wait()
            await super().pause()

    sandbox = Sandbox()
    sink = (
        WorkspaceJsonlSink(mode="sync")
        if order in ("queued-sync", "delete-first")
        else WorkspaceJsonlSink()
    )
    instrumentation = Instrumentation(sinks=[] if order == "queued-sync" else [sink])
    client, session = await _create_e2b_session(
        monkeypatch, sandbox, pause_on_exit=True, instrumentation=instrumentation
    )
    await session.start()
    await instrumentation.flush()
    if order == "queued-sync":
        # Applications can bind a sink to an existing public session.
        sink.bind(session)
        instrumentation.add_sink(sink)

    async def queued_cleanup() -> None:
        deleting.set()
        if order == "delete-first":
            await session.shutdown()
        else:
            await client.delete(session)

    if order == "runner":
        # Runner releases a client-owned session without calling the wrapper's aclose.
        release.set()
        await session.shutdown()
        await client.delete(session)
    else:
        first = asyncio.create_task(
            client.delete(session) if order == "delete-first" else session.shutdown()
        )
        try:
            await asyncio.wait_for(pausing.wait(), timeout=5)
            await instrumentation.flush()
            second = asyncio.create_task(queued_cleanup())
            await deleting.wait()
            assert not second.done()
        finally:
            release.set()
        await asyncio.wait_for(asyncio.gather(first, second), timeout=5)
    await instrumentation.flush()
    assert sandbox.paused
    assert sandbox.pause_calls == (1 if order == "delete-first" else 2)
    assert sandbox.kill_calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True], ids=["overlap", "cancel"])
async def test_e2b_shutdown_does_not_block_on_background_observers(
    monkeypatch: pytest.MonkeyPatch, cancel: bool
) -> None:
    finishes: dict[str, asyncio.Event] = {}
    paired: set[str] = set()
    late_health: list[bool] = []
    blocked = asyncio.Event()
    release = asyncio.Event()
    requested = asyncio.Event()

    async def block() -> None:
        blocked.set()
        await release.wait()

    class Sandbox(_AutoResumingSandbox):
        async def pause(self) -> None:
            if cancel:
                await block()
            await super().pause()

    async def observe(event: SandboxSessionEvent, session: BaseSandboxSession) -> None:
        if event.op != "shutdown":
            return
        finish = finishes.setdefault(event.span_id, asyncio.Event())
        if event.phase == "start":
            await finish.wait()
            paired.add(event.span_id)
            if cancel:
                late_health.extend(await asyncio.gather(session.running()))
        else:
            finish.set()

    sandbox = Sandbox()
    instrumentation = Instrumentation(sinks=[CallbackSink(observe, mode="best_effort")])
    client, session = await _create_e2b_session(
        monkeypatch, sandbox, pause_on_exit=True, instrumentation=instrumentation
    )
    await session.start()

    async def shutdown() -> None:
        requested.set()
        await session.shutdown()

    if not cancel:
        session.register_pre_stop_hook(block)
    first = asyncio.create_task(session.shutdown() if cancel else session.aclose())
    try:
        await asyncio.wait_for(blocked.wait(), timeout=5)
        if cancel:
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            release.set()
        else:
            second = asyncio.create_task(shutdown())
            await requested.wait()
            release.set()
            await asyncio.wait_for(asyncio.gather(first, second), timeout=5)
        await asyncio.wait_for(client.delete(session), timeout=5)
        assert sandbox.paused
        assert (sandbox.pause_calls, sandbox.kill_calls) == (1, 0)
        if not cancel:
            await instrumentation.flush()
            assert len(paired) == 2
    finally:
        # Cancellation can leave an observer without its matching finish event.
        release.set()
        for finish in finishes.values():
            finish.set()
        await instrumentation.flush()
    if cancel:
        assert late_health == [False]
        assert sandbox.paused


@pytest.mark.asyncio
@pytest.mark.parametrize("observer", [False, True], ids=["application", "observer-child"])
async def test_e2b_delete_waits_for_request_without_joining_observer(
    monkeypatch: pytest.MonkeyPatch, observer: bool
) -> None:
    probing = asyncio.Event()
    release = asyncio.Event()
    observed = asyncio.Event()
    finish = asyncio.Event()
    deleting = asyncio.Event()

    class Sandbox(_AutoResumingSandbox):
        async def is_running(self, request_timeout: float | None = None) -> bool:
            probing.set()
            await release.wait()
            return await super().is_running(request_timeout)

    async def observe(event: SandboxSessionEvent, session: BaseSandboxSession) -> None:
        if event.op == "shutdown" and event.phase == "finish":
            await asyncio.gather(session.running(), finish.wait())
            observed.set()

    sandbox = Sandbox()
    instrumentation = Instrumentation(
        sinks=[CallbackSink(observe, mode="best_effort")] if observer else []
    )
    client, session = await _create_e2b_session(
        monkeypatch, sandbox, pause_on_exit=True, instrumentation=instrumentation
    )
    await session.start()
    await session.shutdown()
    health = None if observer else asyncio.create_task(session.running())

    async def delete() -> None:
        deleting.set()
        await client.delete(session)

    try:
        await asyncio.wait_for(probing.wait(), timeout=5)
        deletion = asyncio.create_task(delete())
        await deleting.wait()
        assert not deletion.done()
        release.set()
        await asyncio.wait_for(deletion, timeout=5)
        assert sandbox.paused
        assert not observed.is_set()
    finally:
        release.set()
        finish.set()
        await instrumentation.flush()
        if health is not None:
            await health
    assert observed.is_set() is observer
    await client.delete(session)
    assert sandbox.paused
    assert (sandbox.pause_calls, sandbox.kill_calls) == (2, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("background, connected", [(False, False), (True, False), (False, True)])
async def test_e2b_delete_waits_for_activity_during_reconnect(
    monkeypatch: pytest.MonkeyPatch, background: bool, connected: bool
) -> None:
    sandbox = _AutoResumingSandbox()
    instrumentation = Instrumentation(sinks=[WorkspaceJsonlSink()] if background else [])
    client, session = await _create_e2b_session(
        monkeypatch, sandbox, pause_on_exit=True, instrumentation=instrumentation
    )
    await session.start()
    await instrumentation.flush()
    state = client.deserialize_session_state(client.serialize_session_state(session.state))
    connecting = asyncio.Event()
    deleting = asyncio.Event()
    probing = asyncio.Event()
    finish = asyncio.Event()
    is_running = sandbox.is_running

    class Factory:
        @staticmethod
        async def connect(*, sandbox_id: str, timeout: int | None = None) -> _FakeE2BSandbox:
            # Hold the reconnect until deletion is queued and the health request has started.
            connecting.set()
            await probing.wait()
            if connected:
                handle = _FakeE2BSandbox()
                handle.sandbox_id = sandbox_id
                monkeypatch.setattr(handle, "pause", sandbox.pause)
                return handle
            raise RuntimeError("connection failed")

        @staticmethod
        async def create(**kwargs: object) -> _FakeE2BSandbox:
            replacement = _FakeE2BSandbox()
            replacement.sandbox_id = "sb-replacement"
            return replacement

    async def probe(request_timeout: float | None = None) -> bool:
        probing.set()
        await finish.wait()
        return await is_running(request_timeout)

    async def delete() -> None:
        deleting.set()
        await client.delete(session)

    monkeypatch.setattr(e2b_module, "_import_sandbox_class", lambda _: Factory)
    monkeypatch.setattr(sandbox, "is_running", probe)
    reconnect = asyncio.create_task(client.resume(state))
    await asyncio.wait_for(connecting.wait(), timeout=5)
    deletion = asyncio.create_task(delete())
    await asyncio.wait_for(deleting.wait(), timeout=5)
    health = None if background else asyncio.create_task(session.running())
    try:
        if background:
            await session.exec("true", shell=False)
        replacement = await asyncio.wait_for(reconnect, timeout=5)
        if connected:
            await asyncio.wait_for(deletion, timeout=5)
            deletion = asyncio.create_task(client.delete(replacement))
            await asyncio.sleep(0)
        assert not deletion.done()
        assert not sandbox.paused
    finally:
        finish.set()
        if health is not None:
            await asyncio.wait_for(health, timeout=5)
        await asyncio.wait_for(deletion, timeout=5)
        await asyncio.wait_for(instrumentation.flush(), timeout=5)
    assert sandbox.paused
    await client.delete(session)
    await client.delete(replacement)
    assert (sandbox.pause_calls, sandbox.kill_calls) == (1, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("observer", [False, True], ids=["application", "observer"])
async def test_e2b_delayed_health_request_across_reconnect(
    monkeypatch: pytest.MonkeyPatch, observer: bool
) -> None:
    started = asyncio.Event()
    allow_request = asyncio.Event()
    paused = asyncio.Event()
    respond = asyncio.Event()
    observed: list[bool] = []
    sandbox = _AutoResumingSandbox()

    async def observe(event: SandboxSessionEvent, inner: BaseSandboxSession) -> None:
        if event.op == "running" and event.phase == "start":
            started.set()
            await allow_request.wait()
            if observer:
                observed.append(await inner.running())

    async def pause() -> None:
        # Both handles see the same remote pause before the provider acknowledges it.
        await sandbox.pause()
        paused.set()
        await respond.wait()

    class Factory:
        @staticmethod
        async def connect(*, sandbox_id: str, timeout: int | None = None) -> _FakeE2BSandbox:
            handle = _FakeE2BSandbox()
            handle.sandbox_id = sandbox_id
            monkeypatch.setattr(handle, "pause", pause)
            return handle

    sink = CallbackSink(observe, mode="best_effort" if observer else "sync")
    instrumentation = Instrumentation(sinks=[sink])
    client, session = await _create_e2b_session(
        monkeypatch, sandbox, pause_on_exit=True, instrumentation=instrumentation
    )
    await session.start()
    await instrumentation.flush()
    state = client.deserialize_session_state(client.serialize_session_state(session.state))
    monkeypatch.setattr(e2b_module, "_import_sandbox_class", lambda _: Factory)
    health = asyncio.create_task(session.running())
    deletion = None
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        resumed = await client.resume(state)
        await client.delete(session)
        deletion = asyncio.create_task(client.delete(resumed))
        await asyncio.wait_for(paused.wait(), timeout=5)
        if observer:
            respond.set()
            await asyncio.wait_for(deletion, timeout=5)
        allow_request.set()
        assert await asyncio.wait_for(health, timeout=5)
        if not observer:
            assert not sandbox.paused
    finally:
        allow_request.set()
        respond.set()
        await asyncio.wait_for(health, timeout=5)
        if deletion is not None:
            await asyncio.wait_for(deletion, timeout=5)
        await asyncio.wait_for(instrumentation.flush(), timeout=5)
    assert observed == ([False] if observer else [])
    assert sandbox.paused
    await client.delete(resumed)
    assert (sandbox.pause_calls, sandbox.kill_calls) == (1 if observer else 2, 0)


@pytest.mark.asyncio
async def test_e2b_delete_rechecks_activity_during_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    paused = asyncio.Event()
    respond = asyncio.Event()

    class Sandbox(_AutoResumingSandbox):
        async def pause(self) -> None:
            await super().pause()
            paused.set()
            await respond.wait()

    sandbox = Sandbox()
    client, session = await _create_e2b_session(monkeypatch, sandbox, pause_on_exit=True)
    await session.start()
    deletion = asyncio.create_task(client.delete(session))
    try:
        await asyncio.wait_for(paused.wait(), timeout=5)
        assert await session.running()
        assert not sandbox.paused
    finally:
        respond.set()
        await asyncio.wait_for(deletion, timeout=5)
    assert sandbox.paused
    await client.delete(session)
    assert (sandbox.pause_calls, sandbox.kill_calls) == (2, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery", ["callback", "buffered-write"])
async def test_e2b_releases_workspace_after_shutdown_start_io(
    monkeypatch: pytest.MonkeyPatch, delivery: str
) -> None:
    entered = asyncio.Event()
    release = asyncio.Event()
    finished = asyncio.Event()

    class Sandbox(_AutoResumingSandbox):
        async def pause(self) -> None:
            # Model the provider suspending the sandbox before returning its response.
            await entered.wait()
            await super().pause()
            await finished.wait()

    sandbox = Sandbox()

    async def on_event(event: SandboxSessionEvent, session: BaseSandboxSession) -> None:
        if event.op == "shutdown" and event.phase == "start":
            entered.set()
            await release.wait()
            await session.exec("true", shell=False)
            finished.set()

    async def write(path: str, data: bytes, request_timeout: float | None = None) -> None:
        # A buffered shutdown-start write can reach the provider after the pause request.
        entered.set()
        await release.wait()
        sandbox.paused = False
        finished.set()

    sink = (
        CallbackSink(on_event, mode="best_effort")
        if delivery != "buffered-write"
        else WorkspaceJsonlSink(flush_every=100)
    )
    instrumentation = Instrumentation(sinks=[sink])
    client, session = await _create_e2b_session(
        monkeypatch, sandbox, pause_on_exit=True, instrumentation=instrumentation
    )
    await session.start()
    await instrumentation.flush()
    monkeypatch.setattr(sandbox.files, "write", write)
    shutdown = asyncio.create_task(session.shutdown())
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
    finally:
        release.set()
    await asyncio.wait_for(shutdown, timeout=5)
    await client.delete(session)
    await instrumentation.flush()
    assert sandbox.paused
    await client.delete(session)
    assert sandbox.pause_calls == (1 if delivery == "buffered-write" else 2)
    assert sandbox.kill_calls == 0


class _BlockingKillHandle(_FakeE2BPtyHandle):
    def __init__(self) -> None:
        super().__init__()
        self.killing = asyncio.Event()
        self.release = asyncio.Event()

    async def kill(self) -> bool:
        self.killing.set()
        await self.release.wait()
        return await super().kill()


@pytest.mark.asyncio
@pytest.mark.parametrize("cleanup", ["stop", "hook"])
async def test_e2b_old_stop_probe_completes_during_successor_cleanup(
    monkeypatch: pytest.MonkeyPatch, cleanup: str
) -> None:
    sandbox = _AutoResumingSandbox()
    probing = asyncio.Event()
    finish = asyncio.Event()
    deleting = asyncio.Event()
    observed: list[bool] = []
    is_running = sandbox.is_running

    async def probe(request_timeout: float | None = None) -> bool:
        probing.set()
        await finish.wait()
        return await is_running(request_timeout)

    async def observe(event: SandboxSessionEvent, inner: BaseSandboxSession) -> None:
        if cleanup == "stop" and event.op == "stop" and event.phase == "start":
            observed.append(await inner.running())

    class Factory:
        @staticmethod
        async def connect(*, sandbox_id: str, timeout: int | None = None) -> _FakeE2BSandbox:
            return sandbox

    client, original = await _create_e2b_session(
        monkeypatch,
        sandbox,
        pause_on_exit=True,
        instrumentation=Instrumentation(sinks=[CallbackSink(observe)]),
    )
    await original.start()
    monkeypatch.setattr(e2b_module, "_import_sandbox_class", lambda _: Factory)
    resumed = await client.resume(
        client.deserialize_session_state(client.serialize_session_state(original.state))
    )
    await resumed.start()
    monkeypatch.setattr(sandbox, "is_running", probe)

    async def delete() -> None:
        deleting.set()
        await client.delete(resumed)

    async def hook() -> None:
        observed.append(await original.running())

    original.register_pre_stop_hook(hook)
    deletion = None
    stopping = asyncio.create_task(original.stop() if cleanup == "stop" else original.aclose())
    try:
        await asyncio.wait_for(probing.wait(), timeout=5)
        if cleanup == "stop":
            await asyncio.wait_for(resumed.shutdown(), timeout=5)
            deletion = asyncio.create_task(delete())
            await asyncio.wait_for(deleting.wait(), timeout=5)
            assert not deletion.done()
        else:
            await asyncio.wait_for(resumed.aclose(), timeout=5)
        assert sandbox.paused
    finally:
        finish.set()
        await asyncio.wait_for(stopping, timeout=5)
    if deletion is not None:
        await asyncio.wait_for(deletion, timeout=5)
    assert sandbox.paused
    assert observed == [True]
    await client.delete(resumed)
    assert (sandbox.pause_calls, sandbox.kill_calls) == (2, 0)


@pytest.mark.asyncio
async def test_e2b_cancelled_stop_closes_bounded_read_before_repausing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx

    pytest.importorskip("e2b")
    from e2b.sandbox.filesystem.filesystem import AsyncFileStreamReader

    # E2B hands off an open response as soon as the headers arrive.
    class Body(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b"data"

    sandbox = _AutoResumingSandbox()
    response = httpx.Response(200, stream=Body())
    reading = asyncio.Event()
    headers = asyncio.Event()
    repausing = asyncio.Event()
    release = asyncio.Event()
    pause = sandbox.pause

    async def read(path: str, *, format: str) -> AsyncFileStreamReader:
        assert format == "stream"
        reading.set()
        await headers.wait()
        sandbox.paused = False
        return AsyncFileStreamReader(response)

    async def delayed_pause() -> None:
        if sandbox.pause_calls:
            repausing.set()
            await release.wait()
        await pause()

    async def observe(event: SandboxSessionEvent, inner: BaseSandboxSession) -> None:
        if event.op == "stop" and event.phase == "start":
            await inner.read_bounded(Path("out"), max_bytes=2)

    class Factory:
        @staticmethod
        async def connect(*, sandbox_id: str, timeout: int | None = None) -> _FakeE2BSandbox:
            return sandbox

    client, original = await _create_e2b_session(
        monkeypatch,
        sandbox,
        pause_on_exit=True,
        instrumentation=Instrumentation(sinks=[CallbackSink(observe)]),
    )
    await original.start()
    monkeypatch.setattr(e2b_module, "_import_sandbox_class", lambda _: Factory)
    resumed = await client.resume(
        client.deserialize_session_state(client.serialize_session_state(original.state))
    )
    await resumed.start()
    monkeypatch.setattr(sandbox.files, "read", read)
    monkeypatch.setattr(sandbox, "pause", delayed_pause)
    stopping = asyncio.create_task(original.stop())
    try:
        await asyncio.wait_for(reading.wait(), timeout=5)
        await asyncio.wait_for(resumed.shutdown(), timeout=5)
        assert sandbox.paused
        headers.set()
        await asyncio.wait_for(repausing.wait(), timeout=5)
        closed_before_pause = response.is_closed
    finally:
        stopping.cancel()
        headers.set()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(stopping, timeout=5)
    await asyncio.wait_for(client.delete(resumed), timeout=5)
    assert sandbox.paused and sandbox.pause_calls == 2
    assert closed_before_pause and response.is_closed


@pytest.mark.asyncio
@pytest.mark.parametrize("successor", ["active", "closed", "deleted"])
async def test_e2b_old_close_preserves_resumed_workspace(
    monkeypatch: pytest.MonkeyPatch, successor: str
) -> None:
    sandbox = _AutoResumingSandbox()
    finishes: list[str] = []
    probes: list[bool] = []

    async def observe(event: SandboxSessionEvent, inner: BaseSandboxSession) -> None:
        if event.phase == "finish":
            finishes.append(event.op)

    instrumentation = Instrumentation(
        sinks=[WorkspaceJsonlSink(flush_every=100), CallbackSink(observe)]
    )
    client, original = await _create_e2b_session(
        monkeypatch, sandbox, pause_on_exit=True, instrumentation=instrumentation
    )
    await original.start()
    await instrumentation.flush()

    async def probe() -> None:
        probes.append(await original.running())

    class Resource:
        async def aclose(self) -> None:
            # Dependency cleanup follows shutdown and can delegate work to a child task.
            await asyncio.gather(probe())

    original.register_pre_stop_hook(probe)
    original.dependencies.bind_factory("resource", lambda _: Resource(), owns_result=True)
    await original.dependencies.get("resource")

    class Factory:
        @staticmethod
        async def connect(*, sandbox_id: str, timeout: int | None = None) -> _FakeE2BSandbox:
            handle = _FakeE2BSandbox()
            handle.sandbox_id = sandbox_id
            monkeypatch.setattr(handle, "pause", sandbox.pause)
            monkeypatch.setattr(handle, "is_running", sandbox.is_running)
            return handle

    monkeypatch.setattr(e2b_module, "_import_sandbox_class", lambda _: Factory)
    resumed = await client.resume(
        client.deserialize_session_state(client.serialize_session_state(original.state))
    )
    await resumed.start()
    closed = successor != "active"
    if closed:
        await asyncio.wait_for(resumed.aclose(), timeout=5)
    if successor == "deleted":
        await client.delete(resumed)
    assert sandbox.paused is closed
    finishes.clear()
    await asyncio.wait_for(original.aclose(), timeout=5)
    await asyncio.wait_for(instrumentation.flush(), timeout=5)
    assert "stop" in finishes and "shutdown" in finishes
    assert probes == [not closed, not closed]
    assert sandbox.paused is closed
    await client.delete(resumed)
    assert sandbox.paused
    assert (sandbox.pause_calls, sandbox.kill_calls) == (1, 0)


@pytest.mark.asyncio
async def test_e2b_close_callback_can_use_an_independent_sandbox(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    other = _AutoResumingSandbox()
    sandbox = _AutoResumingSandbox()
    sandbox.sandbox_id = "sb-independent"

    async def observe(event: SandboxSessionEvent, inner: BaseSandboxSession) -> None:
        if event.op == "stop" and event.phase == "start":
            await independent.exec("true", shell=False)

    client, independent = await _create_e2b_session(
        monkeypatch,
        other,
        pause_on_exit=True,
        instrumentation=Instrumentation(sinks=[CallbackSink(observe)]),
    )
    await independent.start()
    await independent.shutdown()
    assert other.paused

    class Factory:
        @staticmethod
        async def create(**kwargs: object) -> _FakeE2BSandbox:
            return sandbox

    monkeypatch.setattr(e2b_module, "_import_sandbox_class", lambda _: Factory)
    session = await client.create(
        options=E2BSandboxClientOptions(sandbox_type="e2b", pause_on_exit=True),
        snapshot=LocalSnapshotSpec(base_path=tmp_path),
    )
    await session.start()
    sandbox.commands.next_result = _FakeE2BResult(stdout=base64.b64encode(_tar_bytes()).decode())
    await asyncio.wait_for(session.aclose(), timeout=5)
    assert await session.state.snapshot.restorable()
    assert sandbox.paused and not other.paused
    await client.delete(independent)
    assert other.paused
    assert (sandbox.pause_calls, other.pause_calls) == (1, 2)


@pytest.mark.asyncio
async def test_e2b_repeated_close_after_reconnect_keeps_saved_snapshot(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sandbox = _AutoResumingSandbox()
    client, session = await _create_e2b_session(
        monkeypatch, sandbox, pause_on_exit=True, snapshot=LocalSnapshotSpec(base_path=tmp_path)
    )
    await session.start()
    sandbox.commands.next_result = _FakeE2BResult(stdout=base64.b64encode(_tar_bytes()).decode())
    await session.aclose()
    assert sandbox.paused
    assert await session.state.snapshot.restorable()

    class Factory:
        @staticmethod
        async def connect(*, sandbox_id: str, timeout: int | None = None) -> _FakeE2BSandbox:
            await sandbox.is_running()
            return sandbox

    monkeypatch.setattr(e2b_module, "_import_sandbox_class", lambda _: Factory)
    resumed = await client.resume(
        client.deserialize_session_state(client.serialize_session_state(session.state))
    )
    await client.delete(resumed)
    assert sandbox.paused
    calls = len(sandbox.commands.calls)
    await session.aclose()
    assert len(sandbox.commands.calls) == calls
    assert sandbox.paused
    assert (sandbox.pause_calls, sandbox.kill_calls) == (2, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", [False, True], ids=["failed-bind", "partial-bind"])
async def test_e2b_delete_after_reconnect_binding_failure(
    monkeypatch: pytest.MonkeyPatch, partial: bool
) -> None:
    sandbox = _AutoResumingSandbox()
    instrumentation = Instrumentation(sinks=[WorkspaceJsonlSink()] if partial else [])
    client, session = await _create_e2b_session(
        monkeypatch, sandbox, pause_on_exit=True, instrumentation=instrumentation, cleanup_s=1
    )
    await session.start()
    await instrumentation.flush()
    saved = client.serialize_session_state(session.state)
    if not partial:
        await client.delete(session)
        assert sandbox.paused

    class Factory:
        @staticmethod
        async def connect(*, sandbox_id: str, timeout: int | None = None) -> _FakeE2BSandbox:
            # E2B resumes the remote environment before local sink binding can fail.
            await sandbox.is_running()
            return sandbox

    class FailingSink(WorkspaceJsonlSink):
        def bind(self, session: BaseSandboxSession) -> None:
            raise RuntimeError("binding failed")

    monkeypatch.setattr(e2b_module, "_import_sandbox_class", lambda _: Factory)
    instrumentation.add_sink(FailingSink())
    with pytest.raises(RuntimeError, match="binding failed"):
        await client.resume(client.deserialize_session_state(saved))
    if partial:
        # The first sink can retain the new handle even though the next sink failed to bind.
        probing = asyncio.Event()
        finish = asyncio.Event()
        settled = asyncio.Event()
        is_running = sandbox.is_running

        async def probe(request_timeout: float | None = None) -> bool:
            if not probing.is_set():
                task = asyncio.current_task()
                assert task is not None
                task.add_done_callback(lambda _: settled.set())
                probing.set()
                try:
                    await finish.wait()
                except asyncio.CancelledError:
                    await finish.wait()
            return await is_running(request_timeout)

        monkeypatch.setattr(sandbox, "is_running", probe)
        await session.exec("true", shell=False)
        try:
            await asyncio.wait_for(probing.wait(), timeout=5)
            await asyncio.wait_for(session.aclose(), timeout=5)
            await asyncio.wait_for(client.delete(session), timeout=5)
            assert sandbox.paused
        finally:
            finish.set()
            await asyncio.wait_for(settled.wait(), timeout=5)
        assert sandbox.paused
    await client.delete(session)
    await client.delete(session)
    assert sandbox.paused
    assert (sandbox.pause_calls, sandbox.kill_calls) == (2, 0)


@pytest.mark.asyncio
async def test_e2b_stop_after_reconnect_terminates_only_its_own_pty(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sandbox = _AutoResumingSandbox()
    client, original = await _create_e2b_session(
        monkeypatch, sandbox, pause_on_exit=True, snapshot=LocalSnapshotSpec(base_path=tmp_path)
    )
    await original.start()
    await original.pty_exec_start("python3", shell=False, tty=True, yield_time_s=0)
    first = sandbox.pty.handle

    class Factory:
        @staticmethod
        async def connect(*, sandbox_id: str, timeout: int | None = None) -> _FakeE2BSandbox:
            return sandbox

    monkeypatch.setattr(e2b_module, "_import_sandbox_class", lambda _: Factory)
    resumed = await client.resume(
        client.deserialize_session_state(client.serialize_session_state(original.state))
    )
    await resumed.start()
    second = sandbox.pty.handle = _FakeE2BPtyHandle()
    await resumed.pty_exec_start("python3", shell=False, tty=True, yield_time_s=0)
    calls = len(sandbox.commands.calls)
    await asyncio.wait_for(original.stop(), timeout=5)
    assert (first.kill_calls, second.kill_calls) == (1, 0)
    assert len(sandbox.commands.calls) == calls
    assert (sandbox.pause_calls, sandbox.kill_calls) == (0, 0)
    await client.delete(resumed)
    assert (first.kill_calls, second.kill_calls) == (1, 1)
    assert sandbox.paused


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["draining", "active", "resumed-first"])
async def test_e2b_delete_across_reconnect_with_live_pty(
    monkeypatch: pytest.MonkeyPatch, order: str
) -> None:
    sandbox = _AutoResumingSandbox()
    client, session = await _create_e2b_session(monkeypatch, sandbox, pause_on_exit=True)
    await session.start()
    saved = client.serialize_session_state(session.state)

    class Handle(_BlockingKillHandle):
        async def kill(self) -> bool:
            # Sending the remote signal can wake the same sandbox through the old handle.
            result = await super().kill()
            sandbox.paused = False
            return result

    class Factory:
        @staticmethod
        async def connect(*, sandbox_id: str, timeout: int | None = None) -> _FakeE2BSandbox:
            handle = _FakeE2BSandbox()
            handle.sandbox_id = sandbox_id
            monkeypatch.setattr(handle, "pause", sandbox.pause)
            return handle

    monkeypatch.setattr(e2b_module, "_import_sandbox_class", lambda _: Factory)
    handle = Handle()
    sandbox.pty.handle = handle
    await session.pty_exec_start("python3", shell=False, tty=True, yield_time_s=0)
    original = successor = None
    try:
        if order != "resumed-first":
            original = asyncio.create_task(client.delete(session))
            await asyncio.wait_for(handle.killing.wait(), timeout=5)
        resumed = await asyncio.wait_for(client.resume(client.deserialize_session_state(saved)), 5)
        if order == "resumed-first":
            handle.release.set()
            await asyncio.wait_for(client.delete(resumed), timeout=5)
            await asyncio.wait_for(client.delete(session), timeout=5)
        elif order == "draining":
            successor = asyncio.create_task(client.delete(resumed))
            await asyncio.sleep(0)
            assert not successor.done()
    finally:
        handle.release.set()
        if original is not None:
            await asyncio.wait_for(original, timeout=5)
        if successor is not None:
            await asyncio.wait_for(successor, timeout=5)
    assert handle.kill_calls == 1
    assert sandbox.paused is (order != "active")
    await client.delete(resumed)
    assert sandbox.paused
    assert (sandbox.pause_calls, sandbox.kill_calls) == (1, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["delete", "pty-terminate-all", "rollback"])
async def test_e2b_delete_waits_for_cancelled_pty_cleanup(
    monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    sandbox = _FakeE2BSandbox()
    client, session = await _create_e2b_session(monkeypatch, sandbox, pause_on_exit=True)
    disconnecting = asyncio.Event()
    release_stream = asyncio.Event()

    class StreamingHandle(_BlockingKillHandle):
        # E2B starts a reader at acquisition, before the SDK calls wait().
        async def disconnect(self) -> None:
            disconnecting.set()
            await release_stream.wait()
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)

    reader = asyncio.create_task(asyncio.Event().wait())
    first = StreamingHandle()
    handles = [first] if operation == "rollback" else [first, _FakeE2BPtyHandle()]

    async def cleanup_pty() -> None:
        if operation == "rollback":
            sandbox.pty.handle = first
            sandbox.pty.send_stdin_error = RuntimeError("send failed")
            await session.pty_exec_start("python3", shell=False, tty=True, yield_time_s=0)
            return
        for handle in handles:
            sandbox.pty.handle = handle
            await session.pty_exec_start("python3", shell=False, tty=True, yield_time_s=0)
        if operation == "pty-terminate-all":
            await session.pty_terminate_all()
        else:
            await client.delete(session)

    deleting = asyncio.Event()

    async def delete() -> None:
        deleting.set()
        await client.delete(session)

    cleanup = asyncio.create_task(cleanup_pty())
    try:
        await asyncio.wait_for(first.killing.wait(), timeout=5)
        cleanup.cancel()
        deletion = asyncio.create_task(delete())
        await deleting.wait()
        paused_during_drain = sandbox.pause_calls
        first.release.set()
        await asyncio.wait_for(disconnecting.wait(), timeout=5)
        paused_during_disconnect = sandbox.pause_calls
    finally:
        first.release.set()
        release_stream.set()
        if not disconnecting.is_set():
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
    with pytest.raises(asyncio.CancelledError):
        await cleanup
    await deletion
    assert paused_during_drain == paused_during_disconnect == 0
    assert reader.cancelled()
    for handle in handles:
        assert handle.kill_calls == 1
        if operation != "rollback":
            assert handle.wait_cancelled
    assert (sandbox.pause_calls, sandbox.kill_calls) == (1, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "phase", ["queued-start", "cancelled-close", "restoring", "independent-restore"]
)
async def test_e2b_delete_waits_for_native_restore_even_if_start_fails(
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
) -> None:
    original = _FakeE2BSandbox()
    restored = _FakeE2BSandbox()
    restored.sandbox_id = "sb-restored"
    restored.commands.exec_root_ready = True
    replacement = _FakeE2BSandbox()
    replacement.sandbox_id = "sb-independent"
    blocked = asyncio.Event()
    release = asyncio.Event()
    deleting = asyncio.Event()

    async def block() -> None:
        blocked.set()
        await release.wait()

    class Factory:
        @staticmethod
        async def create(**kwargs: object) -> _FakeE2BSandbox:
            if kwargs.get("template") == "snap-123":
                if phase == "restoring":
                    await block()
                return restored
            if kwargs.get("template") == "snap-independent":
                return replacement
            return original

    async def fail_write(*args: object, **kwargs: object) -> None:
        if phase == "independent-restore":
            await block()
        raise RuntimeError("ephemeral file upload failed")

    monkeypatch.setattr(e2b_module, "_import_sandbox_class", lambda _: Factory)
    monkeypatch.setattr(restored.files, "write", fail_write)
    client = E2BSandboxClient()
    session = await client.create(
        options=E2BSandboxClientOptions(
            sandbox_type="e2b", workspace_persistence="snapshot", pause_on_exit=True
        ),
        manifest=Manifest(entries={"demo.txt": File(content=b"demo", ephemeral=True)}),
        snapshot=_RestorableSnapshot(
            id="native", payload=e2b_module._encode_e2b_snapshot_ref(snapshot_id="snap-123")
        ),
    )

    async def delete() -> None:
        deleting.set()
        await client.delete(session)

    pause = None
    if phase in {"queued-start", "cancelled-close"}:
        # Hold the lifecycle lock until both the restart and its cleanup have queued.
        monkeypatch.setattr(original, "pause", block)
        pause = asyncio.create_task(session.shutdown())
        await asyncio.wait_for(blocked.wait(), timeout=5)
    startup = asyncio.create_task(session.start())
    try:
        await asyncio.wait_for(blocked.wait(), timeout=5)
        closing = asyncio.create_task(session.aclose()) if phase == "cancelled-close" else None
        deletion = asyncio.create_task(delete())
        await deleting.wait()
        if closing is not None:
            # The close is queued behind the earlier startup. Deletion still owns its result.
            closing.cancel()
            with pytest.raises(asyncio.CancelledError):
                await closing
        if phase == "independent-restore":
            await session.hydrate_workspace(
                io.BytesIO(e2b_module._encode_e2b_snapshot_ref(snapshot_id="snap-independent"))
            )
    finally:
        release.set()
        if pause is not None:
            await pause
        with pytest.raises(WorkspaceArchiveWriteError, match="demo.txt"):
            await startup
    await deletion
    assert original.kill_calls == 1
    if phase == "independent-restore":
        assert restored.kill_calls == 1
        assert (replacement.pause_calls, replacement.kill_calls) == (0, 0)
        await client.delete(session)
        assert replacement.pause_calls == 1
    else:
        assert restored.pause_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("public_drain", [False, True], ids=["delete", "close-after-drain"])
async def test_e2b_delete_does_not_release_replacement_during_pty_cleanup(
    monkeypatch: pytest.MonkeyPatch, public_drain: bool
) -> None:
    sandbox = _FakeE2BSandbox()
    client, session = await _create_e2b_session(monkeypatch, sandbox)
    handle = _BlockingKillHandle()
    sandbox.pty.handle = handle
    await session.pty_exec_start("python3", shell=False, tty=True, yield_time_s=0)
    replacement = _FakeE2BSandbox()
    replacement.sandbox_id = "sb-restored"

    class Factory:
        @staticmethod
        async def create(**kwargs: object) -> _FakeE2BSandbox:
            return replacement

    monkeypatch.setattr(e2b_module, "_import_sandbox_class", lambda _: Factory)
    queued = asyncio.Event()

    async def delete_again() -> None:
        queued.set()
        await client.delete(session)

    drain = asyncio.create_task(
        session.pty_terminate_all() if public_drain else client.delete(session)
    )
    closing = None
    try:
        await asyncio.wait_for(handle.killing.wait(), timeout=5)
        if public_drain:
            closing = asyncio.create_task(session.aclose())
        repeated = asyncio.create_task(delete_again())
        await queued.wait()
        await session.hydrate_workspace(
            io.BytesIO(e2b_module._encode_e2b_snapshot_ref(snapshot_id="snap-123"))
        )
    finally:
        handle.release.set()
        await drain
    if closing is not None:
        await closing
    await repeated
    assert isinstance(session.state, E2BSandboxSessionState)
    assert session.state.sandbox_id == "sb-restored"
    assert replacement.kill_calls == 0
    await client.delete(session)
    assert replacement.kill_calls == 1


async def _restore_e2b_snapshot(
    monkeypatch: pytest.MonkeyPatch, session: SandboxSession, snapshot: io.IOBase
) -> _FakeE2BSandbox:
    replacement = _FakeE2BSandbox()
    replacement.sandbox_id = "sb-restored"

    class Factory:
        @staticmethod
        async def create(**kwargs: object) -> _FakeE2BSandbox:
            return replacement

    monkeypatch.setattr(e2b_module, "_import_sandbox_class", lambda _: Factory)
    await session.hydrate_workspace(snapshot)
    return replacement


@asynccontextmanager
async def _hold_pty_output(
    monkeypatch: pytest.MonkeyPatch, operation: Coroutine[Any, Any, PtyExecUpdate]
) -> AsyncIterator[asyncio.Task[PtyExecUpdate]]:
    # Provider callbacks cannot suspend the caller between output collection and finalization.
    collected = asyncio.Event()
    release = asyncio.Event()
    collect = e2b_module.collect_pty_output

    async def delayed_collect(**kwargs: Any) -> tuple[bytes, int | None, bool]:
        result = await collect(**kwargs)
        collected.set()
        await release.wait()
        return result

    with monkeypatch.context() as patch:
        patch.setattr(e2b_module, "collect_pty_output", delayed_collect)
        pending = asyncio.create_task(operation)
        try:
            await asyncio.wait_for(collected.wait(), timeout=5)
        except BaseException:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
            raise
    try:
        yield pending
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["start", "write", "restore"])
async def test_e2b_late_pty_output_omits_stale_id(
    monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    sandbox = _FakeE2BSandbox()
    client, session = await _create_e2b_session(
        monkeypatch, sandbox, pause_on_exit=True, workspace_persistence="snapshot"
    )
    try:
        await session.start()
        if phase == "write":
            started = await session.pty_exec_start("sh", shell=False, tty=True, yield_time_s=0)
            assert started.process_id is not None
            operation = session.pty_write_stdin(
                session_id=started.process_id, chars="next\n", yield_time_s=0
            )
        else:
            operation = session.pty_exec_start("sh", shell=False, tty=True, yield_time_s=0)

        sandbox.pty.stdin_output_chunks = [b"old output"]
        async with _hold_pty_output(monkeypatch, operation) as pending:
            if phase == "restore":
                await _restore_e2b_snapshot(monkeypatch, session, await session.persist_workspace())
            else:
                await asyncio.wait_for(client.delete(session), timeout=5)
                assert sandbox.pty.handle.wait_cancelled
                assert sandbox.pause_calls == 1

        update = await pending
        assert update.process_id is None
        assert update.output == b"old output"
        assert update.exit_code is None
    finally:
        await client.delete(session)


@pytest.mark.asyncio
async def test_e2b_late_pty_output_cannot_terminate_reused_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = _FakeE2BSandbox()
    client, session = await _create_e2b_session(monkeypatch, sandbox)
    monkeypatch.setattr(e2b_module, "allocate_pty_process_id", lambda used: 1234)
    try:
        await session.start()
        sandbox.pty.handle = _FakeE2BPtyHandle(result_exit_code=7, wait_never=False)
        operation = session.pty_exec_start("exit 7", tty=True, yield_time_s=5)
        async with _hold_pty_output(monkeypatch, operation) as pending:
            await session.pty_terminate_all()
            sandbox.pty.handle = _FakeE2BPtyHandle()
            current = await session.pty_exec_start("sh", shell=False, tty=True, yield_time_s=0)
            assert current.process_id == 1234

        update = await pending
        assert update.process_id is None
        assert update.exit_code == 7
        assert sandbox.pty.handle.kill_calls == 0
        fresh = await session.pty_write_stdin(session_id=1234, chars="fresh\n", yield_time_s=0)
        assert fresh.process_id == 1234
        assert sandbox.pty.handle.stdin_payloads == [b"sh\n", b"fresh\n"]
    finally:
        await client.delete(session)


@pytest.mark.asyncio
async def test_e2b_native_restore_rejects_input_to_registered_pty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = _FakeE2BSandbox()
    client, session = await _create_e2b_session(
        monkeypatch, original, workspace_persistence="snapshot"
    )
    try:
        await session.start()
        snapshot = await session.persist_workspace()
        old = await session.pty_exec_start("sh", shell=False, tty=True, yield_time_s=0)
        assert old.process_id is not None
        replacement = await _restore_e2b_snapshot(monkeypatch, session, snapshot)

        with pytest.raises(PtySessionNotFoundError):
            await session.pty_write_stdin(
                session_id=old.process_id, chars="stale\n", yield_time_s=0
            )
        assert original.pty.handle.stdin_payloads == [b"sh\n"]
        assert replacement.pty.handle.stdin_payloads == []

        current = await session.pty_exec_start("sh", shell=False, tty=True, yield_time_s=0)
        assert current.process_id is not None
        update = await session.pty_write_stdin(
            session_id=current.process_id, chars="fresh\n", yield_time_s=0
        )
        assert update.process_id == current.process_id
        assert replacement.pty.handle.stdin_payloads == [b"sh\n", b"fresh\n"]
    finally:
        await client.delete(session)


@pytest.mark.asyncio
async def test_e2b_native_restore_rolls_back_unregistered_pty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = _FakeE2BSandbox()
    client, session = await _create_e2b_session(monkeypatch, sandbox)
    await session.start()
    replacement = _FakeE2BSandbox()
    replacement.sandbox_id = "sb-restored"
    creating = asyncio.Event()
    release = asyncio.Event()

    class Factory:
        @staticmethod
        async def create(**kwargs: object) -> _FakeE2BSandbox:
            return replacement

    async def create(**kwargs: object) -> _FakeE2BPtyHandle:
        creating.set()
        await release.wait()
        return sandbox.pty.handle

    monkeypatch.setattr(e2b_module, "_import_sandbox_class", lambda _: Factory)
    monkeypatch.setattr(sandbox.pty, "create", create)
    launch = asyncio.create_task(
        session.pty_exec_start("python3", shell=False, tty=True, yield_time_s=0)
    )
    try:
        await asyncio.wait_for(creating.wait(), timeout=5)
        await session.hydrate_workspace(
            io.BytesIO(e2b_module._encode_e2b_snapshot_ref(snapshot_id="snap-123"))
        )
    finally:
        release.set()
    with pytest.raises(ExecTransportError, match="replaced"):
        await asyncio.wait_for(launch, timeout=5)
    assert sandbox.pty.handle.kill_calls == 1
    assert not replacement.pty.handle.stdin_payloads
    await client.delete(session)
    assert replacement.kill_calls == 1


@pytest.mark.asyncio
async def test_e2b_queued_pty_launch_uses_restored_sandbox_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = _AutoResumingSandbox()
    client, session = await _create_e2b_session(monkeypatch, sandbox, pause_on_exit=True)
    await session.start()
    handle = _BlockingKillHandle()
    sandbox.pty.handle = handle
    await session.pty_exec_start("python3", shell=False, tty=True, yield_time_s=0)
    replacement = _AutoResumingSandbox()
    replacement.sandbox_id = "sb-restored"
    entered = asyncio.Event()
    release = asyncio.Event()
    deleting = asyncio.Event()

    class Factory:
        @staticmethod
        async def create(**kwargs: object) -> _FakeE2BSandbox:
            return replacement

    async def send(*args: object, **kwargs: object) -> None:
        # Completing the first input can wake the replacement before registration.
        entered.set()
        await release.wait()
        replacement.paused = False

    async def delete() -> None:
        deleting.set()
        await client.delete(session)

    monkeypatch.setattr(e2b_module, "_import_sandbox_class", lambda _: Factory)
    monkeypatch.setattr(replacement.pty, "send_stdin", send)
    drain = asyncio.create_task(session.pty_terminate_all())
    await asyncio.wait_for(handle.killing.wait(), timeout=5)
    launch = asyncio.create_task(
        session.pty_exec_start("python3", shell=False, tty=True, yield_time_s=0)
    )
    try:
        await asyncio.sleep(0)
        await asyncio.wait_for(
            session.hydrate_workspace(
                io.BytesIO(e2b_module._encode_e2b_snapshot_ref(snapshot_id="snap-123"))
            ),
            timeout=5,
        )
        handle.release.set()
        await asyncio.wait_for(entered.wait(), timeout=5)
        deletion = asyncio.create_task(delete())
        await deleting.wait()
        early_pauses = replacement.pause_calls
    finally:
        handle.release.set()
        release.set()
        await asyncio.wait_for(asyncio.gather(drain, launch), timeout=5)
    await asyncio.wait_for(deletion, timeout=5)
    await client.delete(session)
    assert early_pauses == 0
    assert replacement.pty.handle.kill_calls == 1
    assert replacement.paused
    assert replacement.pause_calls == 1


@pytest.mark.asyncio
async def test_e2b_delete_retries_failed_shutdown(monkeypatch: pytest.MonkeyPatch) -> None:
    sandbox = _FakeE2BSandbox()
    client, session = await _create_e2b_session(monkeypatch, sandbox)
    sandbox.kill_error = RuntimeError("temporary failure")
    await session.shutdown()

    sandbox.kill_error = None
    await client.delete(session)
    assert sandbox.kill_calls == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operation", ["start", "cancel-start", "stop", "stop-child", "stop-shutdown"]
)
async def test_e2b_delete_waits_for_public_lifecycle_event(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, operation: str
) -> None:
    saving = operation.startswith("stop")
    cancel = operation == "cancel-start"
    entered = asyncio.Event()
    release = asyncio.Event()
    deleting = asyncio.Event()
    child: asyncio.Task[None] | None = None

    async def observe(event: SandboxSessionEvent, session: BaseSandboxSession) -> None:
        nonlocal child
        if event.op == ("stop" if saving else "start") and event.phase == "start":
            if operation == "stop-child":
                # The child inherits the active callback even when the parent does not await it.
                child = asyncio.create_task(cleanup())
            entered.set()
            await release.wait()

    sandbox = _AutoResumingSandbox()
    client, session = await _create_e2b_session(
        monkeypatch,
        sandbox,
        pause_on_exit=not saving,
        snapshot=LocalSnapshotSpec(base_path=tmp_path) if saving else None,
        instrumentation=Instrumentation(sinks=[CallbackSink(observe)]),
    )

    async def cleanup() -> None:
        deleting.set()
        if operation == "stop-shutdown":
            await session.shutdown()
        else:
            await client.delete(session)

    if saving:
        await session.start()
        sandbox.commands.next_result = _FakeE2BResult(
            stdout=base64.b64encode(_tar_bytes()).decode()
        )
    pending = asyncio.create_task(session.stop() if saving else session.start())
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        deletion = child if child is not None else asyncio.create_task(cleanup())
        await deleting.wait()
        released_during_notification = sandbox.pause_calls + sandbox.kill_calls
        if cancel:
            pending.cancel()
    finally:
        release.set()
    if cancel:
        with pytest.raises(asyncio.CancelledError):
            await pending
    else:
        await pending
    if operation == "stop-child":
        with pytest.raises(RuntimeError, match="recursive.*delete"):
            await asyncio.wait_for(deletion, timeout=5)
        await client.delete(session)
    else:
        await asyncio.wait_for(deletion, timeout=5)
    assert released_during_notification == 0
    if saving:
        assert await session.state.snapshot.restorable()
        assert (sandbox.pause_calls, sandbox.kill_calls) == (0, 1)
    else:
        assert sandbox.paused
        assert (sandbox.pause_calls, sandbox.kill_calls) == (1, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["failed-entry", "pty-registration", "pty-input"])
async def test_e2b_delete_waits_for_acquisition_or_input(
    monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    sandbox = _FakeE2BSandbox()
    client, session = await _create_e2b_session(monkeypatch, sandbox, pause_on_exit=True)
    acquiring = asyncio.Event()
    release = asyncio.Event()
    deleting = asyncio.Event()

    async def block(*args: object, **kwargs: object) -> None:
        acquiring.set()
        await release.wait()

    async def acquire() -> None:
        if phase == "failed-entry":
            monkeypatch.setattr(sandbox.files, "make_dir", block)
            sandbox.commands.mkdir_result = _FakeE2BResult(stderr="mkdir failed", exit_code=2)
            with pytest.raises(WorkspaceStartError):
                await session.start()
        else:
            await session.start()
            if phase == "pty-registration":
                monkeypatch.setattr(sandbox.pty, "send_stdin", block)
            started = await session.pty_exec_start("python3", shell=False, tty=True, yield_time_s=0)
            if phase == "pty-input":
                assert started.process_id is not None
                monkeypatch.setattr(sandbox.pty, "send_stdin", block)
                await session.pty_write_stdin(
                    session_id=started.process_id, chars="a", yield_time_s=0
                )

    async def delete() -> None:
        deleting.set()
        await client.delete(session)

    acquisition = asyncio.create_task(acquire())
    try:
        await asyncio.wait_for(acquiring.wait(), timeout=5)
        deletion = asyncio.create_task(delete())
        await deleting.wait()
        paused_during_acquisition = sandbox.pause_calls
    finally:
        release.set()
        await acquisition
    await deletion
    assert paused_during_acquisition == 0
    assert (sandbox.pause_calls, sandbox.kill_calls) == (1, 0)
    if phase != "failed-entry":
        assert sandbox.pty.handle.kill_calls == 1
        assert sandbox.pty.handle.wait_cancelled


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["shutdown", "restore", "dependency"])
async def test_e2b_delete_waits_for_cleanup_and_releases_current_sandbox(
    monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    blocked = asyncio.Event()
    release = asyncio.Event()
    deleting = asyncio.Event()

    async def block() -> None:
        blocked.set()
        await release.wait()

    class BlockingSandbox(_FakeE2BSandbox):
        async def pause(self) -> None:
            await super().pause()
            if phase != "dependency":
                await block()

    sandbox = BlockingSandbox()
    client, session = await _create_e2b_session(monkeypatch, sandbox, pause_on_exit=True)
    await session.start()
    if phase == "dependency":

        class Resource:
            async def aclose(self) -> None:
                await block()

        session.dependencies.bind_factory("resource", lambda _: Resource(), owns_result=True)
        await session.dependencies.get("resource")

    async def delete() -> SandboxSession:
        deleting.set()
        return await client.delete(session)

    current: _FakeE2BSandbox = sandbox
    cleanup = asyncio.create_task(session.shutdown() if phase == "shutdown" else session.aclose())
    try:
        await asyncio.wait_for(blocked.wait(), timeout=5)
        if phase == "restore":
            current = _FakeE2BSandbox()
            current.sandbox_id = "sb-restored"

            class Factory:
                @staticmethod
                async def create(**kwargs: object) -> _FakeE2BSandbox:
                    return current

            monkeypatch.setattr(e2b_module, "_import_sandbox_class", lambda _: Factory)
            await session.hydrate_workspace(
                io.BytesIO(e2b_module._encode_e2b_snapshot_ref(snapshot_id="snap-123"))
            )
        deletion = asyncio.create_task(delete())
        await deleting.wait()
        waited_for_cleanup = not deletion.done()
    finally:
        release.set()
        await cleanup
    assert await deletion is session
    assert waited_for_cleanup
    assert (current.pause_calls, current.kill_calls) == (1, 0)
    assert sandbox.pause_calls == 1


@pytest.mark.asyncio
async def test_e2b_stop_terminates_live_pty_sessions() -> None:
    sandbox = _FakeE2BSandbox()
    state = E2BSandboxSessionState(
        session_id=uuid.uuid4(),
        manifest=Manifest(root="/workspace"),
        snapshot=NoopSnapshot(id="snapshot"),
        sandbox_id=sandbox.sandbox_id,
        workspace_root_ready=True,
    )
    session = E2BSandboxSession.from_state(state, sandbox=sandbox)

    started = await session.pty_exec_start("python3", shell=False, tty=True, yield_time_s=0.05)
    assert started.process_id is not None

    await session.stop()

    assert sandbox.pty.handle.exit_code == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("chained", [False, True])
async def test_e2b_deleted_session_sink_error_redacts_active_refusal(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, chained: bool
) -> None:
    monkeypatch.setattr("agents._debug.DONT_LOG_MODEL_DATA", True)
    monkeypatch.setattr("agents._debug.DONT_LOG_TOOL_DATA", False)

    async def on_event(event: SandboxSessionEvent, session: BaseSandboxSession) -> None:
        if event.op == "shutdown" and event.phase == "start":
            await session.exec("true", shell=False)

    sandbox = _AutoResumingSandbox()
    sink = CallbackSink(on_event, on_error="log")
    client, session = await _create_e2b_session(
        monkeypatch,
        sandbox,
        pause_on_exit=True,
        instrumentation=Instrumentation(sinks=[ChainedSink(sink) if chained else sink]),
    )
    await session.start()
    await client.delete(session)
    refusal = ModelRefusalError("PRIVATE_SINK_REFUSAL")
    with pytest.raises(ModelRefusalError) as raised:
        async with AsyncExitStack() as cleanup:
            cleanup.push_async_callback(session.shutdown)
            raise refusal
    assert raised.value is refusal
    records = [
        record for record in caplog.records if record.name == "agents.sandbox.session.manager"
    ]
    assert len(records) == 1
    record = records[0]
    assert record.exc_info is None
    assert "openai_agents_diagnostic_context" not in vars(record)
    assert "PRIVATE_SINK_REFUSAL" not in repr(vars(record))
    assert "PRIVATE_SINK_REFUSAL" not in logging.Formatter().format(record)
    await client.delete(session)
    assert sandbox.paused
    assert (sandbox.pause_calls, sandbox.kill_calls) == (1, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("pause", [False, True])
async def test_e2b_delete_keeps_model_failure_out_of_tool_diagnostics(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, pause: bool
) -> None:
    monkeypatch.setattr("agents._debug.DONT_LOG_MODEL_DATA", True)
    monkeypatch.setattr("agents._debug.DONT_LOG_TOOL_DATA", False)
    sandbox = _FakeE2BSandbox()
    client, session = await _create_e2b_session(monkeypatch, sandbox, pause_on_exit=pause)
    sandbox.pause_error = RuntimeError("pause failed")
    sandbox.kill_error = RuntimeError("kill failed")
    refusal = ModelRefusalError("PRIVATE_REFUSAL")
    with caplog.at_level(logging.WARNING, logger=e2b_module.__name__):
        with pytest.raises(ModelRefusalError) as raised:
            async with AsyncExitStack() as cleanup:
                cleanup.push_async_callback(client.delete, session)
                raise refusal
    assert raised.value is refusal
    records = [record for record in caplog.records if record.name == e2b_module.__name__]
    assert len(records) == (2 if pause else 1)
    for record in records:
        assert record.exc_info is None
        assert "openai_agents_diagnostic_context" not in vars(record)
        assert "PRIVATE_REFUSAL" not in repr(vars(record))
        assert "PRIVATE_REFUSAL" not in logging.Formatter().format(record)
    sandbox.pause_error = sandbox.kill_error = None
    await client.delete(session)
    assert (sandbox.pause_calls, sandbox.kill_calls) == ((2, 1) if pause else (0, 2))


@pytest.mark.asyncio
@pytest.mark.parametrize("redacted", [True, False])
async def test_e2b_shutdown_logs_pause_failure_and_falls_back_to_kill(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    redacted: bool,
) -> None:
    monkeypatch.setattr("agents._debug.DONT_LOG_TOOL_DATA", redacted)
    sandbox = _FakeE2BSandbox()
    sandbox.pause_error = RuntimeError("SECRET_E2B_PAUSE_FAILURE")
    state = E2BSandboxSessionState(
        session_id=uuid.uuid4(),
        manifest=Manifest(root="/workspace"),
        snapshot=NoopSnapshot(id="snapshot"),
        sandbox_id=sandbox.sandbox_id,
        workspace_root_ready=True,
        pause_on_exit=True,
    )
    session = E2BSandboxSession.from_state(state, sandbox=sandbox)

    caplog.set_level(logging.WARNING, logger=e2b_module.__name__)

    await session.shutdown()

    assert sandbox.pause_calls == 1
    assert sandbox.kill_calls == 1
    assert "Failed to pause E2B sandbox on shutdown; falling back to kill." in caplog.text
    assert ("SECRET_E2B_PAUSE_FAILURE" not in caplog.text) is redacted
    record = caplog.records[-1]
    assert ("openai_agents_diagnostic_context" in record.__dict__) is not redacted
    if not redacted:
        assert record.__dict__["openai_agents_diagnostic_context"] == {
            "sandbox_id": sandbox.sandbox_id,
            "pause_on_exit": True,
        }


@pytest.mark.asyncio
@pytest.mark.parametrize("redacted", [True, False])
async def test_e2b_shutdown_logs_kill_failure_after_pause_fallback(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    redacted: bool,
) -> None:
    monkeypatch.setattr("agents._debug.DONT_LOG_TOOL_DATA", redacted)
    sandbox = _FakeE2BSandbox()
    sandbox.pause_error = RuntimeError("pause failed")
    sandbox.kill_error = RuntimeError("kill failed")
    state = E2BSandboxSessionState(
        session_id=uuid.uuid4(),
        manifest=Manifest(root="/workspace"),
        snapshot=NoopSnapshot(id="snapshot"),
        sandbox_id=sandbox.sandbox_id,
        workspace_root_ready=True,
        pause_on_exit=True,
    )
    session = E2BSandboxSession.from_state(state, sandbox=sandbox)

    caplog.set_level(logging.WARNING, logger=e2b_module.__name__)

    await session.shutdown()

    assert sandbox.pause_calls == 1
    assert sandbox.kill_calls == 1
    assert "Failed to kill E2B sandbox after pause fallback failure." in caplog.text
    record = caplog.records[-1]
    assert ("openai_agents_diagnostic_context" in record.__dict__) is not redacted
    if not redacted:
        assert record.__dict__["openai_agents_diagnostic_context"] == {
            "sandbox_id": sandbox.sandbox_id,
            "pause_on_exit": True,
        }


@pytest.mark.asyncio
@pytest.mark.parametrize("redacted", [True, False])
async def test_e2b_shutdown_logs_direct_kill_failure(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    redacted: bool,
) -> None:
    monkeypatch.setattr("agents._debug.DONT_LOG_TOOL_DATA", redacted)
    sandbox = _FakeE2BSandbox()
    sandbox.kill_error = RuntimeError("kill failed")
    state = E2BSandboxSessionState(
        session_id=uuid.uuid4(),
        manifest=Manifest(root="/workspace"),
        snapshot=NoopSnapshot(id="snapshot"),
        sandbox_id=sandbox.sandbox_id,
        workspace_root_ready=True,
        pause_on_exit=False,
    )
    session = E2BSandboxSession.from_state(state, sandbox=sandbox)

    caplog.set_level(logging.WARNING, logger=e2b_module.__name__)

    await session.shutdown()

    assert sandbox.pause_calls == 0
    assert sandbox.kill_calls == 1
    assert "Failed to kill E2B sandbox on shutdown." in caplog.text
    record = caplog.records[-1]
    assert ("openai_agents_diagnostic_context" in record.__dict__) is not redacted
    if not redacted:
        assert record.__dict__["openai_agents_diagnostic_context"] == {
            "sandbox_id": sandbox.sandbox_id,
            "pause_on_exit": False,
        }


@pytest.mark.asyncio
async def test_e2b_pty_start_wraps_startup_failures() -> None:
    sandbox = _FakeE2BSandbox()
    sandbox.pty.create_error = FileNotFoundError("missing-shell")
    state = E2BSandboxSessionState(
        session_id=uuid.uuid4(),
        manifest=Manifest(root="/workspace"),
        snapshot=NoopSnapshot(id="snapshot"),
        sandbox_id=sandbox.sandbox_id,
        workspace_root_ready=True,
    )
    session = E2BSandboxSession.from_state(state, sandbox=sandbox)

    with pytest.raises(ExecTransportError):
        await session.pty_exec_start("python3", shell=False, tty=True)


@pytest.mark.asyncio
async def test_e2b_pty_start_cleans_up_partially_created_session_on_failure() -> None:
    sandbox = _FakeE2BSandbox()
    sandbox.pty.send_stdin_error = RuntimeError("send failed")
    state = E2BSandboxSessionState(
        session_id=uuid.uuid4(),
        manifest=Manifest(root="/workspace"),
        snapshot=NoopSnapshot(id="snapshot"),
        sandbox_id=sandbox.sandbox_id,
        workspace_root_ready=True,
    )
    session = E2BSandboxSession.from_state(state, sandbox=sandbox)

    with pytest.raises(ExecTransportError):
        await session.pty_exec_start("python3", shell=False, tty=True)

    assert sandbox.pty.handle.exit_code == 0


@pytest.mark.asyncio
async def test_e2b_pty_start_cleans_up_partially_created_session_on_cancellation() -> None:
    sandbox = _FakeE2BSandbox()
    sandbox.pty.send_stdin_error = asyncio.CancelledError()
    state = E2BSandboxSessionState(
        session_id=uuid.uuid4(),
        manifest=Manifest(root="/workspace"),
        snapshot=NoopSnapshot(id="snapshot"),
        sandbox_id=sandbox.sandbox_id,
        workspace_root_ready=True,
    )
    session = E2BSandboxSession.from_state(state, sandbox=sandbox)

    with pytest.raises(asyncio.CancelledError):
        await session.pty_exec_start("python3", shell=False, tty=True)

    assert sandbox.pty.handle.exit_code == 0
    assert session._pty_processes == {}  # noqa: SLF001


@pytest.mark.asyncio
async def test_e2b_pty_start_maps_timeout_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = _FakeE2BSandbox()
    timeout_error_types = e2b_module._e2b_timeout_error_types()
    if timeout_error_types:
        timeout_exc = timeout_error_types[0]
    else:

        class _FakeTimeout(Exception):
            pass

        timeout_exc = _FakeTimeout
        monkeypatch.setattr(
            e2b_module,
            "_e2b_timeout_error_types",
            lambda: (_FakeTimeout,),
        )
    sandbox.pty.create_error = timeout_exc("timed out")
    state = E2BSandboxSessionState(
        session_id=uuid.uuid4(),
        manifest=Manifest(root="/workspace"),
        snapshot=NoopSnapshot(id="snapshot"),
        sandbox_id=sandbox.sandbox_id,
        workspace_root_ready=True,
    )
    session = E2BSandboxSession.from_state(state, sandbox=sandbox)

    with pytest.raises(ExecTimeoutError):
        await session.pty_exec_start("python3", shell=False, tty=True, timeout=2.0)


@pytest.mark.asyncio
async def test_e2b_exec_timeout_preserves_provider_details(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeTimeout(Exception):
        def __init__(self) -> None:
            super().__init__("context deadline exceeded")
            self.stderr = "chrome stderr"

    sandbox = _FakeE2BSandbox()
    state = E2BSandboxSessionState(
        session_id=uuid.uuid4(),
        manifest=Manifest(root="/workspace"),
        snapshot=NoopSnapshot(id="snapshot"),
        sandbox_id=sandbox.sandbox_id,
        workspace_root_ready=True,
    )
    session = E2BSandboxSession.from_state(state, sandbox=sandbox)

    monkeypatch.setattr(
        e2b_module,
        "_e2b_timeout_error_types",
        lambda: (_FakeTimeout,),
    )

    async def _raise_timeout(*args: object, **kwargs: object) -> object:
        _ = (args, kwargs)
        raise _FakeTimeout()

    monkeypatch.setattr(e2b_module, "_sandbox_run_command", _raise_timeout)

    with pytest.raises(ExecTimeoutError) as exc_info:
        await session._exec_internal("python3", "build.py", timeout=2.0)  # noqa: SLF001

    assert exc_info.value.context["provider_error"] == "context deadline exceeded"
    assert exc_info.value.context["stderr"] == "chrome stderr"


@pytest.mark.asyncio
async def test_e2b_exec_maps_httpcore_read_timeout_to_timeout_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class ReadTimeout(Exception):
        pass

    ReadTimeout.__module__ = "httpcore"

    sandbox = _FakeE2BSandbox()
    state = E2BSandboxSessionState(
        session_id=uuid.uuid4(),
        manifest=Manifest(root="/workspace"),
        snapshot=NoopSnapshot(id="snapshot"),
        sandbox_id=sandbox.sandbox_id,
        workspace_root_ready=True,
    )
    session = E2BSandboxSession.from_state(state, sandbox=sandbox)

    async def _raise_timeout(*args: object, **kwargs: object) -> object:
        _ = (args, kwargs)
        raise ReadTimeout()

    monkeypatch.setattr(e2b_module, "_sandbox_run_command", _raise_timeout)

    with pytest.raises(ExecTimeoutError) as exc_info:
        await session._exec_internal("python3", "build.py", timeout=2.0)  # noqa: SLF001

    assert exc_info.value.context["reason"] == "stream_read_timeout"
    assert exc_info.value.context["provider_error"] == "ReadTimeout"


@pytest.mark.asyncio
async def test_e2b_exec_maps_missing_sandbox_not_found_to_transport_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeNotFound(Exception):
        pass

    sandbox = _FakeE2BSandbox()
    state = E2BSandboxSessionState(
        session_id=uuid.uuid4(),
        manifest=Manifest(root="/workspace"),
        snapshot=NoopSnapshot(id="snapshot"),
        sandbox_id=sandbox.sandbox_id,
        workspace_root_ready=True,
    )
    session = E2BSandboxSession.from_state(state, sandbox=sandbox)

    monkeypatch.setattr(
        e2b_module,
        "_e2b_non_retryable_error_types",
        lambda: (_FakeNotFound,),
    )
    monkeypatch.setattr(e2b_module, "_e2b_retryable_error_types", lambda: ())
    monkeypatch.setattr(e2b_module, "_e2b_timeout_error_types", lambda: ())

    async def _raise_not_found(*args: object, **kwargs: object) -> object:
        _ = (args, kwargs)
        raise _FakeNotFound("The sandbox was not found: request failed")

    monkeypatch.setattr(e2b_module, "_sandbox_run_command", _raise_not_found)

    with pytest.raises(ExecTransportError) as exc_info:
        await session._exec_internal("python3", "build.py", timeout=2.0)  # noqa: SLF001

    assert exc_info.value.context["provider_error"] == "The sandbox was not found: request failed"
    assert exc_info.value.context["reason"] == "_FakeNotFound"
    assert exc_info.value.retryable is False


@pytest.mark.asyncio
async def test_e2b_exec_marks_rate_limit_retryable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeRateLimit(Exception):
        pass

    sandbox = _FakeE2BSandbox()
    state = E2BSandboxSessionState(
        session_id=uuid.uuid4(),
        manifest=Manifest(root="/workspace"),
        snapshot=NoopSnapshot(id="snapshot"),
        sandbox_id=sandbox.sandbox_id,
        workspace_root_ready=True,
    )
    session = E2BSandboxSession.from_state(state, sandbox=sandbox)

    monkeypatch.setattr(e2b_module, "_e2b_retryable_error_types", lambda: (_FakeRateLimit,))
    monkeypatch.setattr(e2b_module, "_e2b_non_retryable_error_types", lambda: ())
    monkeypatch.setattr(e2b_module, "_e2b_timeout_error_types", lambda: ())

    async def _raise_rate_limit(*args: object, **kwargs: object) -> object:
        _ = (args, kwargs)
        raise _FakeRateLimit("rate limit exceeded")

    monkeypatch.setattr(e2b_module, "_sandbox_run_command", _raise_rate_limit)

    with pytest.raises(ExecTransportError) as exc_info:
        await session._exec_internal("python3", "build.py", timeout=2.0)  # noqa: SLF001

    assert exc_info.value.context["provider_error"] == "rate limit exceeded"
    assert exc_info.value.context["reason"] == "_FakeRateLimit"
    assert exc_info.value.retryable is True


@pytest.mark.asyncio
async def test_e2b_exec_marks_deterministic_provider_errors_non_retryable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeGitAuth(Exception):
        pass

    sandbox = _FakeE2BSandbox()
    state = E2BSandboxSessionState(
        session_id=uuid.uuid4(),
        manifest=Manifest(root="/workspace"),
        snapshot=NoopSnapshot(id="snapshot"),
        sandbox_id=sandbox.sandbox_id,
        workspace_root_ready=True,
    )
    session = E2BSandboxSession.from_state(state, sandbox=sandbox)

    monkeypatch.setattr(e2b_module, "_e2b_retryable_error_types", lambda: ())
    monkeypatch.setattr(e2b_module, "_e2b_non_retryable_error_types", lambda: (_FakeGitAuth,))
    monkeypatch.setattr(e2b_module, "_e2b_timeout_error_types", lambda: ())

    async def _raise_git_auth(*args: object, **kwargs: object) -> object:
        _ = (args, kwargs)
        raise _FakeGitAuth("git authentication failed")

    monkeypatch.setattr(e2b_module, "_sandbox_run_command", _raise_git_auth)

    with pytest.raises(ExecTransportError) as exc_info:
        await session._exec_internal("python3", "build.py", timeout=2.0)  # noqa: SLF001

    assert exc_info.value.context["provider_error"] == "git authentication failed"
    assert exc_info.value.context["reason"] == "_FakeGitAuth"
    assert exc_info.value.retryable is False


@pytest.mark.asyncio
async def test_e2b_exec_transport_preserves_provider_details(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = _FakeE2BSandbox()
    state = E2BSandboxSessionState(
        session_id=uuid.uuid4(),
        manifest=Manifest(root="/workspace"),
        snapshot=NoopSnapshot(id="snapshot"),
        sandbox_id=sandbox.sandbox_id,
        workspace_root_ready=True,
    )
    session = E2BSandboxSession.from_state(state, sandbox=sandbox)

    async def _raise_transport(*args: object, **kwargs: object) -> object:
        _ = (args, kwargs)
        raise RuntimeError("connection closed while reading HTTP status line")

    monkeypatch.setattr(e2b_module, "_sandbox_run_command", _raise_transport)

    with pytest.raises(ExecTransportError) as exc_info:
        await session._exec_internal("python3", "build.py", timeout=2.0)  # noqa: SLF001

    assert (
        exc_info.value.context["provider_error"]
        == "connection closed while reading HTTP status line"
    )


@pytest.mark.asyncio
async def test_e2b_pty_start_maps_httpcore_read_timeout_to_timeout_error() -> None:
    class ReadTimeout(Exception):
        pass

    ReadTimeout.__module__ = "httpcore"

    sandbox = _FakeE2BSandbox()
    sandbox.pty.create_error = ReadTimeout()
    state = E2BSandboxSessionState(
        session_id=uuid.uuid4(),
        manifest=Manifest(root="/workspace"),
        snapshot=NoopSnapshot(id="snapshot"),
        sandbox_id=sandbox.sandbox_id,
        workspace_root_ready=True,
    )
    session = E2BSandboxSession.from_state(state, sandbox=sandbox)

    with pytest.raises(ExecTimeoutError) as exc_info:
        await session.pty_exec_start("python3", shell=False, tty=True, timeout=2.0)

    assert exc_info.value.context["reason"] == "stream_read_timeout"
    assert exc_info.value.context["provider_error"] == "ReadTimeout"


@pytest.mark.asyncio
async def test_e2b_pty_start_maps_missing_sandbox_not_found_to_transport_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeNotFound(Exception):
        pass

    monkeypatch.setattr(
        e2b_module,
        "_e2b_non_retryable_error_types",
        lambda: (_FakeNotFound,),
    )
    monkeypatch.setattr(e2b_module, "_e2b_retryable_error_types", lambda: ())
    monkeypatch.setattr(e2b_module, "_e2b_timeout_error_types", lambda: ())

    sandbox = _FakeE2BSandbox()
    sandbox.pty.create_error = _FakeNotFound("The sandbox was not found: request failed")
    state = E2BSandboxSessionState(
        session_id=uuid.uuid4(),
        manifest=Manifest(root="/workspace"),
        snapshot=NoopSnapshot(id="snapshot"),
        sandbox_id=sandbox.sandbox_id,
        workspace_root_ready=True,
    )
    session = E2BSandboxSession.from_state(state, sandbox=sandbox)

    with pytest.raises(ExecTransportError) as exc_info:
        await session.pty_exec_start("python3", shell=False, tty=True, timeout=2.0)

    assert exc_info.value.context["provider_error"] == "The sandbox was not found: request failed"
    assert exc_info.value.context["reason"] == "_FakeNotFound"
    assert exc_info.value.retryable is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "wait_error", [RuntimeError("transport unavailable"), asyncio.CancelledError()]
)
async def test_e2b_indeterminate_wait_does_not_close_surviving_output(
    wait_error: BaseException,
) -> None:
    handle = _FakeE2BAsyncCommandHandle(wait_error=wait_error)
    sandbox = _FakeE2BSandbox()
    entry = _E2BPtyProcessEntry(handle=handle, tty=False, sandbox=sandbox)
    session = E2BSandboxSession.from_state(
        E2BSandboxSessionState(
            session_id=uuid.uuid4(),
            manifest=Manifest(root="/workspace"),
            snapshot=NoopSnapshot(id="snapshot"),
            sandbox_id="sandbox-id",
            workspace_root_ready=True,
        ),
        sandbox=sandbox,
    )
    session._pty_processes[1] = entry  # noqa: SLF001
    if isinstance(wait_error, asyncio.CancelledError):
        with pytest.raises(asyncio.CancelledError):
            await session._run_pty_waiter(entry)  # noqa: SLF001
    else:
        await session._run_pty_waiter(entry)  # noqa: SLF001
    assert not entry.output_closed.is_set()
    entry.output_chunks.append(b"\xc3")
    # Inspect the zero-length collection window without the public five-second clamp.
    output, _, closed = await session._collect_pty_output(  # noqa: SLF001
        entry=entry,
        yield_time_ms=0,
        max_output_tokens=None,
    )
    assert output == b""
    assert closed is False
    assert list(entry.output_chunks) == [b"\xc3"]
    entry.output_chunks.append(b"\xa9")
    handle.wait_error = None
    await session._run_pty_waiter(entry)  # noqa: SLF001
    final = await session.pty_write_stdin(session_id=1, chars="", yield_time_s=0)
    assert final.output == "é".encode()
    assert final.exit_code == 0
    assert final.process_id is None


@pytest.mark.asyncio
async def test_e2b_exit_visible_polling_allows_terminal_waiter_to_run() -> None:
    sandbox = _FakeE2BSandbox()
    handle = _FakeE2BAsyncCommandHandle(initial_exit_code=0)
    sandbox.commands.next_async_command_handle = handle
    session = E2BSandboxSession.from_state(
        E2BSandboxSessionState(
            session_id=uuid.uuid4(),
            manifest=Manifest(root="/workspace"),
            snapshot=NoopSnapshot(id="snapshot"),
            sandbox_id=sandbox.sandbox_id,
            workspace_root_ready=True,
        ),
        sandbox=sandbox,
    )
    try:
        update = await session.pty_exec_start("true", shell=False, tty=False, yield_time_s=0.25)
        # A sequential caller must not need to insert sleeps to schedule the waiter.
        for _ in range(3):
            if update.process_id is None:
                break
            update = await session.pty_write_stdin(
                session_id=update.process_id,
                chars="",
                yield_time_s=0.25,
            )
        assert update.process_id is None
        assert update.exit_code == 0
        assert handle.wait_calls == 1
    finally:
        await session.pty_terminate_all()
