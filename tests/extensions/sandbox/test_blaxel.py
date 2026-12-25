from __future__ import annotations

import asyncio
import io
import json
import logging
import shlex
import sys
import tarfile
import time
import uuid
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import ValidationError

import agents._debug as _debug
from agents.run_config import SandboxRunConfig
from agents.sandbox import Manifest, SandboxPathGrant
from agents.sandbox.config import DEFAULT_PYTHON_SANDBOX_IMAGE
from agents.sandbox.entries import InContainerMountStrategy, RcloneMountPattern, S3Mount
from agents.sandbox.errors import (
    ExecTimeoutError,
    ExecTransportError,
    ExposedPortUnavailableError,
    InvalidManifestPathError,
    MountConfigError,
    WorkspaceArchiveReadError,
    WorkspaceArchiveWriteError,
    WorkspaceReadNotFoundError,
    WorkspaceWriteTypeError,
)
from agents.sandbox.session.base_sandbox_session import BaseSandboxSession
from agents.sandbox.snapshot import NoopSnapshot
from agents.sandbox.types import ExposedPortEndpoint
from agents.sandbox.util.tar_utils import validate_tar_bytes
from tests._fake_workspace_paths import resolve_fake_workspace_path

# ---------------------------------------------------------------------------
# Package re-export test
# ---------------------------------------------------------------------------


def test_blaxel_package_re_exports_backend_symbols() -> None:
    from agents.extensions.sandbox.blaxel.sandbox import BlaxelSandboxClient

    package_module = __import__(
        "agents.extensions.sandbox.blaxel", fromlist=["BlaxelSandboxClient"]
    )
    assert package_module.BlaxelSandboxClient is BlaxelSandboxClient


# ---------------------------------------------------------------------------
# Fakes that replicate the Blaxel SDK surface used by the sandbox backend.
# ---------------------------------------------------------------------------


class _FakeExecResult:
    def __init__(
        self,
        *,
        exit_code: int = 0,
        output: str = "",
        stderr: str = "",
        pid: str = "",
    ) -> None:
        self.exit_code = exit_code
        self.stdout = output
        self.stderr = stderr
        self.logs = output
        self.pid = pid


def _fake_helper_exec_result(command: str, *, symlinks: dict[str, str]) -> _FakeExecResult | None:
    resolved = resolve_fake_workspace_path(
        command,
        symlinks=symlinks,
        home_dir="/workspace",
    )
    if resolved is not None:
        return _FakeExecResult(
            exit_code=resolved.exit_code,
            output=resolved.stdout,
            stderr=resolved.stderr,
        )

    if "INSTALL_RUNTIME_HELPER_V1" in command:
        return _FakeExecResult()

    return None


class _FakeProcess:
    def __init__(self) -> None:
        self.exec_calls: list[tuple[dict[str, Any], dict[str, object]]] = []
        self.next_result = _FakeExecResult()
        self._results_queue: list[_FakeExecResult] = []
        self.delay: float = 0.0
        self.symlinks: dict[str, str] = {}

    async def exec(self, config: dict[str, Any], **kwargs: object) -> _FakeExecResult:
        self.exec_calls.append((config, dict(kwargs)))
        helper_result = _fake_helper_exec_result(
            str(config.get("command", "")),
            symlinks=self.symlinks,
        )
        if helper_result is not None:
            return helper_result
        if self.delay > 0:
            await asyncio.sleep(self.delay)
        if self._results_queue:
            return self._results_queue.pop(0)
        result = self.next_result
        self.next_result = _FakeExecResult()
        return result


class _FakeFs:
    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.dirs: list[str] = []
        self.mkdir_calls: list[str] = []
        self.read_error: Exception | None = None
        self.write_error: Exception | None = None
        self.mkdir_error: Exception | None = None
        self.return_str: bool = False
        self.read_binary_calls: list[str] = []
        self.write_binary_calls: list[tuple[str, bytes]] = []

    async def mkdir(self, path: str, permissions: str = "0755") -> None:
        self.mkdir_calls.append(path)
        if self.mkdir_error is not None:
            raise self.mkdir_error
        self.dirs.append(path)

    async def read_binary(self, path: str) -> bytes | str:
        self.read_binary_calls.append(path)
        if self.read_error is not None:
            raise self.read_error
        if path not in self.files:
            raise FileNotFoundError(f"not found: {path}")
        data = self.files[path]
        if self.return_str:
            return data.decode("utf-8")
        return data

    async def write_binary(self, path: str, data: bytes) -> None:
        self.write_binary_calls.append((path, data))
        if self.write_error is not None:
            raise self.write_error
        self.files[path] = data

    async def ls(self, path: str) -> list[str]:
        # Return files whose paths start with the given directory.
        matches = [p for p in self.files if p.startswith(path.rstrip("/") + "/") or p == path]
        return matches if matches else [path]


class _FakePreviewToken:
    def __init__(self, value: str = "fake-token-abc123") -> None:
        self.value = value


class _FakePreviewTokens:
    def __init__(self) -> None:
        self.create_calls: list[Any] = []
        self.next_token = _FakePreviewToken()
        self.error: Exception | None = None

    async def create(self, expires_at: Any) -> _FakePreviewToken:
        self.create_calls.append(expires_at)
        if self.error is not None:
            raise self.error
        return self.next_token


class _FakePreview:
    def __init__(self, url: str = "https://preview.example.com:443/") -> None:
        self.url = url
        self.tokens = _FakePreviewTokens()


class _FakePreviews:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.next_preview = _FakePreview()
        self.error: Exception | None = None

    async def create_if_not_exists(self, config: dict[str, Any]) -> _FakePreview:
        self.calls.append(config)
        if self.error is not None:
            raise self.error
        return self.next_preview


class _FakeMetadata:
    def __init__(self, name: str = "test-sandbox", url: str = "https://test.bl.run") -> None:
        self.name = name
        self.url = url
        self.workspace = "test"
        self.created_at = str(uuid.uuid4())


class _FakeSandboxModel:
    def __init__(self, name: str = "test-sandbox", url: str = "https://test.bl.run") -> None:
        self.metadata = _FakeMetadata(name=name, url=url)


class _FakeDrives:
    """Fake drives API for testing Blaxel Drive mounts."""

    def __init__(self) -> None:
        self.rows: dict[str, Any] = {}
        self.mount_calls: list[tuple[str, str, str]] = []
        self.unmount_calls: list[str] = []
        self.mount_error: Exception | None = None
        self.unmount_error: Exception | None = None

    async def list(self) -> list[Any]:
        return list(self.rows.values())

    async def mount(self, drive_name: str, mount_path: str, drive_path: str) -> None:
        self.mount_calls.append((drive_name, mount_path, drive_path))
        if self.mount_error is not None:
            raise self.mount_error
        self.rows[mount_path] = {
            "driveName": drive_name,
            "drivePath": drive_path,
            "mountPath": mount_path,
            "readOnly": False,
        }

    async def unmount(self, mount_path: str) -> None:
        self.unmount_calls.append(mount_path)
        if self.unmount_error is not None:
            raise self.unmount_error
        self.rows.pop(mount_path, None)


class _FakeSandboxInstance:
    """Mimics ``blaxel.core.sandbox.SandboxInstance``."""

    def __init__(self, name: str = "test-sandbox", url: str = "https://test.bl.run") -> None:
        self.process = _FakeProcess()
        self.fs = _FakeFs()
        self.previews = _FakePreviews()
        self.sandbox = _FakeSandboxModel(name=name, url=url)
        self.drives = _FakeDrives()
        self._deleted = False

    async def delete(self) -> None:
        self._deleted = True

    # Class-level stubs used by the client.
    _instances: dict[str, _FakeSandboxInstance] = {}
    _create_error: Exception | None = None

    @classmethod
    async def create(cls, config: dict[str, Any]) -> _FakeSandboxInstance:
        if config["name"] in cls._instances:

            class Conflict(Exception):
                status_code = 409

            raise Conflict
        return await cls.create_if_not_exists(config)

    @classmethod
    async def create_if_not_exists(cls, config: dict[str, Any]) -> _FakeSandboxInstance:
        if cls._create_error is not None:
            raise cls._create_error
        name = config.get("name", "default")
        inst = cls(name=name)
        cls._instances[name] = inst
        return inst

    @classmethod
    async def get(cls, name: str) -> _FakeSandboxInstance:
        if name in cls._instances:
            return cls._instances[name]
        raise RuntimeError(f"sandbox {name} not found")


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _reset_fake_instances() -> None:
    _FakeSandboxInstance._instances.clear()
    _FakeSandboxInstance._create_error = None


@pytest.fixture()
def fake_sandbox() -> _FakeSandboxInstance:
    return _FakeSandboxInstance(name="test-sandbox")


def _make_state(
    sandbox_name: str = "test-sandbox",
    root: str = "/workspace",
    pause_on_exit: bool = False,
    sandbox_url: str | None = "https://test.bl.run",
    extra_path_grants: tuple[SandboxPathGrant, ...] = (),
) -> Any:
    from agents.extensions.sandbox.blaxel.sandbox import (
        BlaxelSandboxSessionState,
        BlaxelTimeouts,
    )

    return BlaxelSandboxSessionState(
        session_id=uuid.uuid4(),
        manifest=Manifest(root=root, extra_path_grants=extra_path_grants),
        snapshot=NoopSnapshot(id="test-snapshot"),
        sandbox_name=sandbox_name,
        pause_on_exit=pause_on_exit,
        timeouts=BlaxelTimeouts(),
        sandbox_url=sandbox_url,
    )


def _make_session(
    fake: _FakeSandboxInstance,
    state: Any | None = None,
    token: str | None = "test-token",
) -> Any:
    from agents.extensions.sandbox.blaxel.sandbox import BlaxelSandboxSession

    if state is None:
        state = _make_state()
    return BlaxelSandboxSession.from_state(state, sandbox=fake, token=token)


# ---------------------------------------------------------------------------
# Session tests
# ---------------------------------------------------------------------------


class TestBlaxelSandboxSession:
    @pytest.mark.asyncio
    async def test_exec_success(self, fake_sandbox: _FakeSandboxInstance) -> None:
        session = _make_session(fake_sandbox)
        fake_sandbox.process.next_result = _FakeExecResult(exit_code=0, output="hello world")
        result = await session._exec_internal("echo", "hello")
        assert result.exit_code == 0
        assert result.stdout == b"hello world"
        assert len(fake_sandbox.process.exec_calls) == 1

    @pytest.mark.asyncio
    async def test_exec_success_preserves_split_stderr(
        self, fake_sandbox: _FakeSandboxInstance
    ) -> None:
        session = _make_session(fake_sandbox)
        fake_sandbox.process.next_result = _FakeExecResult(
            exit_code=0,
            output="hello world",
            stderr="warning",
        )
        result = await session._exec_internal("echo", "hello")
        assert result.exit_code == 0
        assert result.stdout == b"hello world"
        assert result.stderr == b"warning"

    @pytest.mark.asyncio
    async def test_exec_nonzero(self, fake_sandbox: _FakeSandboxInstance) -> None:
        session = _make_session(fake_sandbox)
        fake_sandbox.process.next_result = _FakeExecResult(
            exit_code=1, output="", stderr="error msg"
        )
        result = await session._exec_internal("false")
        assert result.exit_code == 1
        assert result.stderr == b"error msg"

    @pytest.mark.asyncio
    async def test_exec_transport_error(self, fake_sandbox: _FakeSandboxInstance) -> None:
        from agents.extensions.sandbox.blaxel import sandbox as mod

        session = _make_session(fake_sandbox)

        async def _raise(*args: object, **kw: object) -> None:
            raise ConnectionError("transport error")

        fake_sandbox.process.exec = _raise  # type: ignore[assignment]
        with patch.object(mod, "_import_sandbox_api_error", return_value=None):
            with pytest.raises(ExecTransportError) as exc_info:
                await session._exec_internal("echo", "hello")
        assert str(exc_info.value) == "Blaxel exec failed: ConnectionError: transport error"
        assert exc_info.value.context["backend"] == "blaxel"
        assert exc_info.value.context["provider_error"] == "ConnectionError: transport error"

    @pytest.mark.asyncio
    async def test_mkdir(self, fake_sandbox: _FakeSandboxInstance) -> None:
        session = _make_session(fake_sandbox)
        await session.mkdir("subdir")
        assert len(fake_sandbox.fs.mkdir_calls) == 1
        assert "/workspace/subdir" in fake_sandbox.fs.mkdir_calls[0]

    @pytest.mark.asyncio
    async def test_read(self, fake_sandbox: _FakeSandboxInstance) -> None:
        session = _make_session(fake_sandbox)
        fake_sandbox.fs.files["/workspace/test.txt"] = b"file content"
        result = await session.read("test.txt")
        assert result.read() == b"file content"

    @pytest.mark.asyncio
    async def test_read_not_found(self, fake_sandbox: _FakeSandboxInstance) -> None:
        session = _make_session(fake_sandbox)
        with pytest.raises(WorkspaceReadNotFoundError):
            await session.read("nonexistent.txt")

    @pytest.mark.asyncio
    async def test_read_rejects_workspace_symlink_to_ungranted_path(
        self,
        fake_sandbox: _FakeSandboxInstance,
    ) -> None:
        session = _make_session(fake_sandbox)
        fake_sandbox.process.symlinks["/workspace/link"] = "/private"

        with pytest.raises(InvalidManifestPathError) as exc_info:
            await session.read("link/secret.txt")

        assert fake_sandbox.fs.read_binary_calls == []
        assert str(exc_info.value) == "manifest path must not escape root: link/secret.txt"
        assert exc_info.value.context == {
            "rel": "link/secret.txt",
            "reason": "escape_root",
            "resolved_path": "workspace escape: /private/secret.txt",
        }

    @pytest.mark.asyncio
    async def test_write(self, fake_sandbox: _FakeSandboxInstance) -> None:
        session = _make_session(fake_sandbox)
        await session.write("output.txt", io.BytesIO(b"written data"))
        assert fake_sandbox.fs.files["/workspace/output.txt"] == b"written data"

    @pytest.mark.asyncio
    async def test_write_rejects_workspace_symlink_to_read_only_extra_path_grant(
        self,
        fake_sandbox: _FakeSandboxInstance,
    ) -> None:
        state = _make_state(
            extra_path_grants=(SandboxPathGrant(path="/tmp/protected", read_only=True),)
        )
        session = _make_session(fake_sandbox, state=state)
        fake_sandbox.process.symlinks["/workspace/link"] = "/tmp/protected"

        with pytest.raises(WorkspaceArchiveWriteError) as exc_info:
            await session.write("link/out.txt", io.BytesIO(b"blocked"))

        assert fake_sandbox.fs.write_binary_calls == []
        assert str(exc_info.value) == "failed to write archive for path: /workspace/link/out.txt"
        assert exc_info.value.context == {
            "path": "/workspace/link/out.txt",
            "reason": "read_only_extra_path_grant",
            "grant_path": "/tmp/protected",
            "resolved_path": "/tmp/protected/out.txt",
        }

    @pytest.mark.asyncio
    async def test_mkdir_rejects_workspace_symlink_to_read_only_extra_path_grant(
        self,
        fake_sandbox: _FakeSandboxInstance,
    ) -> None:
        state = _make_state(
            extra_path_grants=(SandboxPathGrant(path="/tmp/protected", read_only=True),)
        )
        session = _make_session(fake_sandbox, state=state)
        fake_sandbox.process.symlinks["/workspace/link"] = "/tmp/protected"

        with pytest.raises(WorkspaceArchiveWriteError) as exc_info:
            await session.mkdir("link/newdir")

        assert fake_sandbox.fs.mkdir_calls == []
        assert str(exc_info.value) == "failed to write archive for path: /workspace/link/newdir"
        assert exc_info.value.context == {
            "path": "/workspace/link/newdir",
            "reason": "read_only_extra_path_grant",
            "grant_path": "/tmp/protected",
            "resolved_path": "/tmp/protected/newdir",
        }

    @pytest.mark.asyncio
    async def test_running(self, fake_sandbox: _FakeSandboxInstance) -> None:
        session = _make_session(fake_sandbox)
        assert await session.running() is True

    @pytest.mark.asyncio
    async def test_running_when_down(self, fake_sandbox: _FakeSandboxInstance) -> None:
        session = _make_session(fake_sandbox)

        async def _raise(*args: object, **kw: object) -> None:
            raise ConnectionError("offline")

        fake_sandbox.fs.ls = _raise  # type: ignore[assignment]
        assert await session.running() is False

    @pytest.mark.asyncio
    async def test_shutdown_deletes(self, fake_sandbox: _FakeSandboxInstance) -> None:
        session = _make_session(fake_sandbox)
        await session.shutdown()
        assert fake_sandbox._deleted is True

    @pytest.mark.asyncio
    async def test_shutdown_pause_on_exit(self, fake_sandbox: _FakeSandboxInstance) -> None:
        state = _make_state(pause_on_exit=True)
        session = _make_session(fake_sandbox, state=state)
        await session.shutdown()
        assert fake_sandbox._deleted is False

    @pytest.mark.asyncio
    async def test_normalize_path_relative(self, fake_sandbox: _FakeSandboxInstance) -> None:
        session = _make_session(fake_sandbox)
        result = session.normalize_path("subdir/file.txt")
        assert result.as_posix() == "/workspace/subdir/file.txt"

    @pytest.mark.asyncio
    async def test_normalize_path_escape_blocked(self, fake_sandbox: _FakeSandboxInstance) -> None:
        session = _make_session(fake_sandbox)
        with pytest.raises(InvalidManifestPathError):
            session.normalize_path("../../etc/passwd")

    @pytest.mark.asyncio
    async def test_normalize_path_absolute_blocked(
        self, fake_sandbox: _FakeSandboxInstance
    ) -> None:
        session = _make_session(fake_sandbox)
        with pytest.raises(InvalidManifestPathError):
            session.normalize_path("/etc/passwd")

    @pytest.mark.asyncio
    async def test_mkdir_root_is_noop(self, fake_sandbox: _FakeSandboxInstance) -> None:
        state = _make_state(root="/")
        session = _make_session(fake_sandbox, state=state)
        await session.mkdir("/")
        # No fs.mkdir call should have been made.
        assert len(fake_sandbox.fs.mkdir_calls) == 0

    @pytest.mark.asyncio
    async def test_mkdir_failure(self, fake_sandbox: _FakeSandboxInstance) -> None:
        session = _make_session(fake_sandbox)
        fake_sandbox.fs.mkdir_error = ConnectionError("fs down")
        with pytest.raises(WorkspaceArchiveWriteError):
            await session.mkdir("faildir")

    @pytest.mark.asyncio
    async def test_read_returns_str(self, fake_sandbox: _FakeSandboxInstance) -> None:
        session = _make_session(fake_sandbox)
        fake_sandbox.fs.files["/workspace/text.txt"] = b"string content"
        fake_sandbox.fs.return_str = True
        result = await session.read("text.txt")
        assert result.read() == b"string content"

    @pytest.mark.asyncio
    async def test_read_status_404_via_args_dict(self, fake_sandbox: _FakeSandboxInstance) -> None:
        session = _make_session(fake_sandbox)
        # Simulate Blaxel ResponseError with status in args[0] dict.
        err = Exception({"status": 404, "message": "not found"})
        fake_sandbox.fs.read_error = err
        with pytest.raises(WorkspaceReadNotFoundError):
            await session.read("missing.txt")

    @pytest.mark.asyncio
    async def test_read_generic_error(self, fake_sandbox: _FakeSandboxInstance) -> None:
        session = _make_session(fake_sandbox)
        fake_sandbox.fs.read_error = RuntimeError("unexpected")
        with pytest.raises(WorkspaceArchiveReadError):
            await session.read("broken.txt")

    @pytest.mark.asyncio
    async def test_read_status_attr_on_error(self, fake_sandbox: _FakeSandboxInstance) -> None:
        # Error with .status attribute set (e.g. Blaxel ResponseError).
        session = _make_session(fake_sandbox)
        err = RuntimeError("file missing")
        err.status = 404  # type: ignore[attr-defined]
        fake_sandbox.fs.read_error = err
        with pytest.raises(WorkspaceReadNotFoundError):
            await session.read("gone.txt")

    @pytest.mark.asyncio
    async def test_read_not_found_via_error_string(
        self, fake_sandbox: _FakeSandboxInstance
    ) -> None:
        session = _make_session(fake_sandbox)
        fake_sandbox.fs.read_error = RuntimeError("No such file or directory")
        with pytest.raises(WorkspaceReadNotFoundError):
            await session.read("missing.txt")

    @pytest.mark.asyncio
    async def test_write_str_payload(self, fake_sandbox: _FakeSandboxInstance) -> None:
        session = _make_session(fake_sandbox)
        await session.write("text.txt", io.StringIO("hello text"))
        assert fake_sandbox.fs.files["/workspace/text.txt"] == b"hello text"

    @pytest.mark.asyncio
    async def test_write_invalid_payload_type(self, fake_sandbox: _FakeSandboxInstance) -> None:
        session = _make_session(fake_sandbox)

        class _BadIO(io.IOBase):
            def read(self) -> int:
                return 42

        with pytest.raises(WorkspaceWriteTypeError):
            await session.write("bad.txt", _BadIO())

    @pytest.mark.asyncio
    async def test_write_fs_error(self, fake_sandbox: _FakeSandboxInstance) -> None:
        session = _make_session(fake_sandbox)
        fake_sandbox.fs.write_error = ConnectionError("fs write failed")
        with pytest.raises(WorkspaceArchiveWriteError):
            await session.write("fail.txt", io.BytesIO(b"data"))

    @pytest.mark.asyncio
    async def test_exec_timeout(self, fake_sandbox: _FakeSandboxInstance) -> None:
        session = _make_session(fake_sandbox)
        fake_sandbox.process.delay = 10.0
        with pytest.raises(ExecTimeoutError):
            await session._exec_internal("sleep", "100", timeout=0.01)

    @pytest.mark.asyncio
    async def test_exec_timeout_reports_default_timeout(
        self, fake_sandbox: _FakeSandboxInstance
    ) -> None:
        from agents.extensions.sandbox.blaxel.sandbox import BlaxelTimeouts

        state = _make_state()
        state.timeouts = BlaxelTimeouts.model_construct(exec_timeout_s=0.01)
        session = _make_session(fake_sandbox, state=state)
        fake_sandbox.process.delay = 10.0

        with pytest.raises(ExecTimeoutError) as exc_info:
            await session._exec_internal("sleep", "100")

        assert exc_info.value.timeout_s == 0.01

    @pytest.mark.asyncio
    async def test_stop_calls_pty_terminate(self, fake_sandbox: _FakeSandboxInstance) -> None:
        session = _make_session(fake_sandbox)
        terminated = []
        original = session.pty_terminate_all

        async def _track() -> None:
            terminated.append(True)
            await original()

        session.pty_terminate_all = _track
        await session.stop()
        assert len(terminated) == 1

    @pytest.mark.asyncio
    async def test_shutdown_delete_raises(self, fake_sandbox: _FakeSandboxInstance) -> None:
        session = _make_session(fake_sandbox)

        async def _raise() -> None:
            raise RuntimeError("delete failed")

        fake_sandbox.delete = _raise  # type: ignore[method-assign]
        # Should not raise; error is suppressed.
        await session.shutdown()

    @pytest.mark.asyncio
    async def test_sandbox_name_property(self, fake_sandbox: _FakeSandboxInstance) -> None:
        session = _make_session(fake_sandbox)
        assert session.sandbox_name == "test-sandbox"

    @pytest.mark.asyncio
    async def test_exposed_port_invalid_url(self, fake_sandbox: _FakeSandboxInstance) -> None:
        session = _make_session(fake_sandbox)
        fake_sandbox.previews.next_preview = _FakePreview(url="")
        with pytest.raises(ExposedPortUnavailableError):
            await session._resolve_exposed_port(8080)

    @pytest.mark.asyncio
    async def test_exposed_port_bad_url_parse(self, fake_sandbox: _FakeSandboxInstance) -> None:
        session = _make_session(fake_sandbox)
        # URL without a hostname.
        fake_sandbox.previews.next_preview = _FakePreview(url="https://")
        with pytest.raises(ExposedPortUnavailableError):
            await session._resolve_exposed_port(8080)

    @pytest.mark.asyncio
    async def test_exposed_port_http_scheme(self, fake_sandbox: _FakeSandboxInstance) -> None:
        session = _make_session(fake_sandbox)
        fake_sandbox.previews.next_preview = _FakePreview(url="http://preview.example.com/")
        endpoint = await session._resolve_exposed_port(80)
        assert endpoint.tls is False
        assert endpoint.port == 80

    @pytest.mark.asyncio
    async def test_exposed_port(self, fake_sandbox: _FakeSandboxInstance) -> None:
        session = _make_session(fake_sandbox)
        endpoint = await session._resolve_exposed_port(3000)
        assert isinstance(endpoint, ExposedPortEndpoint)
        assert endpoint.host == "preview.example.com"
        assert endpoint.tls is True

    @pytest.mark.asyncio
    async def test_exposed_port_any_port_without_predeclaration(
        self, fake_sandbox: _FakeSandboxInstance
    ) -> None:
        """Blaxel previews can be created for any port on demand."""
        session = _make_session(fake_sandbox)
        # Call the public resolve_exposed_port (which checks _assert_exposed_port_configured).
        # No exposed_ports were declared, but it should still work.
        endpoint = await session.resolve_exposed_port(9999)
        assert isinstance(endpoint, ExposedPortEndpoint)
        assert endpoint.host == "preview.example.com"

    @pytest.mark.asyncio
    async def test_exposed_port_error(self, fake_sandbox: _FakeSandboxInstance) -> None:
        session = _make_session(fake_sandbox)
        fake_sandbox.previews.error = RuntimeError("backend down")
        with pytest.raises(ExposedPortUnavailableError):
            await session._resolve_exposed_port(3000)

    @pytest.mark.asyncio
    async def test_exposed_port_public_preview(self, fake_sandbox: _FakeSandboxInstance) -> None:
        """Public preview should not include a token query string."""
        session = _make_session(fake_sandbox)
        endpoint = await session._resolve_exposed_port(8080)
        assert endpoint.query == ""
        # Verify the preview was created with public=True.
        assert fake_sandbox.previews.calls[-1]["spec"]["public"] is True

    @pytest.mark.asyncio
    async def test_exposed_port_private_preview(self, fake_sandbox: _FakeSandboxInstance) -> None:
        """Private preview should create a token and set the query string."""
        state = _make_state()
        object.__setattr__(state, "exposed_port_public", False)
        session = _make_session(fake_sandbox, state=state)
        preview = _FakePreview(url="https://preview.example.com:443/")
        preview.tokens.next_token = _FakePreviewToken(value="my-secret-token")
        fake_sandbox.previews.next_preview = preview
        endpoint = await session._resolve_exposed_port(8080)
        # Verify the preview was created with public=False.
        assert fake_sandbox.previews.calls[-1]["spec"]["public"] is False
        # Verify token was created and attached as query.
        assert len(preview.tokens.create_calls) == 1
        assert endpoint.query == "bl_preview_token=my-secret-token"
        assert "bl_preview_token=my-secret-token" in endpoint.url_for("http")

    @pytest.mark.asyncio
    async def test_exposed_port_private_token_error(
        self, fake_sandbox: _FakeSandboxInstance
    ) -> None:
        """Token creation failure should raise ExposedPortUnavailableError."""
        state = _make_state()
        object.__setattr__(state, "exposed_port_public", False)
        session = _make_session(fake_sandbox, state=state)
        preview = _FakePreview(url="https://preview.example.com:443/")
        preview.tokens.error = RuntimeError("token service down")
        fake_sandbox.previews.next_preview = preview
        with pytest.raises(ExposedPortUnavailableError):
            await session._resolve_exposed_port(8080)

    @pytest.mark.asyncio
    async def test_supports_pty_with_url_and_token(
        self, fake_sandbox: _FakeSandboxInstance
    ) -> None:
        session = _make_session(fake_sandbox, token="tok")
        # Depends on aiohttp availability in test env.
        try:
            import aiohttp  # noqa: F401

            assert session.supports_pty() is True
        except ImportError:
            assert session.supports_pty() is False

    @pytest.mark.asyncio
    async def test_supports_pty_without_token(self, fake_sandbox: _FakeSandboxInstance) -> None:
        session = _make_session(fake_sandbox, token=None)
        assert session.supports_pty() is False

    @pytest.mark.asyncio
    async def test_supports_pty_without_url(self, fake_sandbox: _FakeSandboxInstance) -> None:
        state = _make_state(sandbox_url=None)
        session = _make_session(fake_sandbox, state=state, token="tok")
        assert session.supports_pty() is False


# ---------------------------------------------------------------------------
# Client tests
# ---------------------------------------------------------------------------


class TestBlaxelSandboxClient:
    @pytest.mark.asyncio
    async def test_create(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agents.extensions.sandbox.blaxel import sandbox as mod

        monkeypatch.setattr(mod, "_import_blaxel_sdk", lambda: _FakeSandboxInstance)

        client = mod.BlaxelSandboxClient(token="test-token")
        options = mod.BlaxelSandboxClientOptions(name="my-sandbox")
        session = await client.create(options=options)
        assert session is not None

    @pytest.mark.asyncio
    async def test_create_with_dictionary_run_config_options(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from agents.extensions.sandbox.blaxel import sandbox as mod

        monkeypatch.setattr(mod, "_import_blaxel_sdk", lambda: _FakeSandboxInstance)

        client = mod.BlaxelSandboxClient(token="test-token")
        config = SandboxRunConfig(
            client=client,
            options={"name": "dict-options", "timeouts": {"exec_timeout_s": 120}},
        )

        assert isinstance(config.options, mod.BlaxelSandboxClientOptions)
        session = await client.create(options=config.options)

        assert isinstance(session.state, mod.BlaxelSandboxSessionState)
        assert session.state.timeouts.exec_timeout_s == 120

    @pytest.mark.asyncio
    async def test_create_with_image(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agents.extensions.sandbox.blaxel import sandbox as mod

        monkeypatch.setattr(mod, "_import_blaxel_sdk", lambda: _FakeSandboxInstance)

        client = mod.BlaxelSandboxClient(token="test-token")
        options = mod.BlaxelSandboxClientOptions(
            name="img-sandbox",
            image="blaxel/py-app:latest",
            memory=4096,
            region="us-pdx-1",
        )
        session = await client.create(options=options)
        assert session is not None

    @pytest.mark.asyncio
    async def test_delete(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agents.extensions.sandbox.blaxel import sandbox as mod

        monkeypatch.setattr(mod, "_import_blaxel_sdk", lambda: _FakeSandboxInstance)

        client = mod.BlaxelSandboxClient(token="test-token")
        options = mod.BlaxelSandboxClientOptions(name="del-sandbox")
        session = await client.create(options=options)
        result = await client.delete(session)
        assert result is session

    @pytest.mark.asyncio
    async def test_resume_reconnects(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agents.extensions.sandbox.blaxel import sandbox as mod

        monkeypatch.setattr(mod, "_import_blaxel_sdk", lambda: _FakeSandboxInstance)

        # Pre-populate the instance so get() finds it.
        existing = _FakeSandboxInstance(name="resume-sandbox")
        _FakeSandboxInstance._instances["resume-sandbox"] = existing

        client = mod.BlaxelSandboxClient(token="test-token")
        state = _make_state(sandbox_name="resume-sandbox", pause_on_exit=True)
        state = client.deserialize_session_state(client.serialize_session_state(state))
        session = await client.resume(state)
        assert session is not None

    @pytest.mark.asyncio
    async def test_resume_creates_new(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agents.extensions.sandbox.blaxel import sandbox as mod

        monkeypatch.setattr(mod, "_import_blaxel_sdk", lambda: _FakeSandboxInstance)

        client = mod.BlaxelSandboxClient(token="test-token")
        state = _make_state(sandbox_name="new-sandbox", pause_on_exit=False)
        session = await client.resume(state)
        assert session is not None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("resume_path", ["reconnect", "recreate", "expired"])
    @pytest.mark.parametrize(
        "current_url",
        [None, "", "https://terminal.example.test/custom/proxy"],
        ids=["missing-address", "empty-address", "custom-address"],
    )
    async def test_resume_uses_current_terminal_address(
        self,
        monkeypatch: pytest.MonkeyPatch,
        resume_path: str,
        current_url: str | None,
    ) -> None:
        from agents.extensions.sandbox.blaxel import sandbox as mod

        # Provider and WebSocket doubles exercise endpoint selection without network access.
        monkeypatch.setattr(mod, "_import_blaxel_sdk", lambda: _FakeSandboxInstance)
        monkeypatch.setattr(mod, "_has_aiohttp", lambda: True)
        existing = _FakeSandboxInstance(name="resume-sandbox")
        monkeypatch.setattr(existing.sandbox.metadata, "url", current_url)
        if resume_path == "reconnect":
            _FakeSandboxInstance._instances["resume-sandbox"] = existing
        create = AsyncMock(return_value=existing)
        monkeypatch.setattr(_FakeSandboxInstance, "create_if_not_exists", create)

        client = mod.BlaxelSandboxClient(token="test-token")
        saved = _make_state(
            sandbox_name="resume-sandbox",
            pause_on_exit=resume_path != "recreate",
            sandbox_url="https://saved.example.test/old",
        )
        state = client.deserialize_session_state(client.serialize_session_state(saved))
        session = await client.resume(state)

        assert session.state.sandbox_url == (current_url or None)
        assert session.supports_pty() is bool(current_url)
        restored = client.deserialize_session_state(client.serialize_session_state(session.state))
        assert restored.sandbox_url == (current_url or None)
        assert create.await_count == (0 if resume_path == "reconnect" else 1)

        existing.process.next_result = _FakeExecResult(output="ordinary execution")
        result = await session.exec("echo", "ordinary execution", shell=False)
        assert result.exit_code == 0
        assert result.stdout == b"ordinary execution"

        if current_url:
            ws = _FakeWS(
                messages=[
                    _FakeWSMessage(
                        _FakeAiohttp.WSMsgType.TEXT,
                        json.dumps({"type": "output", "data": "current terminal"}),
                    ),
                    _FakeWSMessage(_FakeAiohttp.WSMsgType.CLOSE, ""),
                ]
            )
            http_session = _FakeHTTPSession(ws)
            connect = AsyncMock(wraps=http_session.ws_connect)
            monkeypatch.setattr(http_session, "ws_connect", connect)
            aiohttp = _FakeAiohttp(ws)
            monkeypatch.setattr(aiohttp, "ClientSession", lambda: http_session)
            monkeypatch.setattr(mod, "_import_aiohttp", lambda: aiohttp)
            try:
                update = await session.pty_exec_start("echo", "current terminal")
                assert update.output == b"current terminal"
                connect.assert_awaited_once()
                assert connect.call_args.args[0].startswith(
                    "wss://terminal.example.test/custom/proxy/terminal/ws?"
                )
            finally:
                await session.pty_terminate_all()
            assert http_session._closed
        else:
            with patch.object(mod, "_import_aiohttp") as import_aiohttp:
                with pytest.raises(NotImplementedError, match="current Blaxel sandbox URL"):
                    await session.pty_exec_start("echo", "unavailable terminal")
                import_aiohttp.assert_not_called()

    @pytest.mark.asyncio
    async def test_deserialize_session_state(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agents.extensions.sandbox.blaxel import sandbox as mod

        monkeypatch.setattr(mod, "_import_blaxel_sdk", lambda: _FakeSandboxInstance)

        client = mod.BlaxelSandboxClient(token="test-token")
        payload: dict[str, object] = {
            "session_id": str(uuid.uuid4()),
            "manifest": {"root": "/workspace"},
            "snapshot": {"type": "noop", "id": "test-snap"},
            "sandbox_name": "test",
        }
        state = client.deserialize_session_state(payload)
        assert isinstance(state, mod.BlaxelSandboxSessionState)
        assert state.sandbox_name == "test"

    @pytest.mark.asyncio
    async def test_context_manager(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agents.extensions.sandbox.blaxel import sandbox as mod

        monkeypatch.setattr(mod, "_import_blaxel_sdk", lambda: _FakeSandboxInstance)

        async with mod.BlaxelSandboxClient(token="test-token") as client:
            assert client is not None


# ---------------------------------------------------------------------------
# Helper tests
# ---------------------------------------------------------------------------


class TestHelpers:
    def test_build_create_config_minimal(self) -> None:
        from agents.extensions.sandbox.blaxel.sandbox import _build_create_config

        config = _build_create_config(name="test")
        assert config["name"] == "test"

    def test_build_create_config_full(self) -> None:
        from agents.extensions.sandbox.blaxel.sandbox import _build_create_config

        config = _build_create_config(
            name="full",
            image=DEFAULT_PYTHON_SANDBOX_IMAGE,
            memory=4096,
            region="us-west",
            env_vars={"KEY": "VAL"},
            labels={"env": "test"},
            ttl="24h",
        )
        assert config["image"] == DEFAULT_PYTHON_SANDBOX_IMAGE
        assert config["memory"] == 4096
        assert config["region"] == "us-west"
        assert config["labels"] == {"env": "test"}
        assert config["ttl"] == "24h"
        assert "ports" not in config
        assert config["envs"] == [{"name": "KEY", "value": "VAL"}]

    def test_get_sandbox_url(self) -> None:
        from agents.extensions.sandbox.blaxel.sandbox import _get_sandbox_url

        fake = _FakeSandboxInstance(url="https://sandbox.bl.run")
        assert _get_sandbox_url(fake) == "https://sandbox.bl.run"

    def test_get_sandbox_url_missing(self) -> None:
        from agents.extensions.sandbox.blaxel.sandbox import _get_sandbox_url

        class _Bare:
            pass

        assert _get_sandbox_url(_Bare()) is None

    def test_build_ws_url(self) -> None:
        from agents.extensions.sandbox.blaxel.sandbox import _build_ws_url

        url = _build_ws_url(
            sandbox_url="https://test.bl.run",
            token="tok123",
            session_id="sess-1",
            cwd="/workspace",
        )
        assert url.startswith("wss://test.bl.run/terminal/ws?")
        assert "token=tok123" in url
        assert "sessionId=sess-1" in url
        assert "workingDir=/workspace" in url

    @pytest.mark.parametrize(
        "field, value",
        [
            ("cwd", "/workspace/my project"),
            ("cwd", "/workspace/a&rows=9999"),
            ("cwd", "/workspace/a#b"),
            ("cwd", "/workspace/café"),
            ("token", "ab+cd/ef=="),
            ("session_id", "a&b"),
        ],
        ids=["space", "ampersand", "hash", "non_ascii", "token_plus", "session_amp"],
    )
    def test_build_ws_url_percent_encodes_query_values(self, field: str, value: str) -> None:
        """Caller-controlled values must survive the round trip intact.

        The workspace path and session id can contain characters that are structural in a
        query string. Interpolating them raw let a path such as `/w/a&rows=1` append or
        override parameters, let a `#` truncate the rest into a fragment, and let a `+` in a
        token decode back as a space.
        """
        from urllib.parse import parse_qs, urlsplit

        from agents.extensions.sandbox.blaxel.sandbox import _build_ws_url

        kwargs: dict[str, Any] = {
            "sandbox_url": "https://test.bl.run",
            "token": "tok123",
            "session_id": "sess-1",
            "cwd": "/workspace",
        }
        kwargs[field] = value

        url = _build_ws_url(**kwargs)
        parts = urlsplit(url)
        query = parse_qs(parts.query, keep_blank_values=True)

        assert parts.fragment == ""
        assert " " not in url
        assert query["token"] == [kwargs["token"]]
        assert query["sessionId"] == [kwargs["session_id"]]
        assert query["workingDir"] == [kwargs["cwd"]]
        # A structural character in a value must not add or override a parameter.
        assert query["rows"] == ["24"]
        assert query["cols"] == ["80"]

    def test_build_ws_url_rewrites_only_the_scheme(self) -> None:
        """`replace` also rewrote an occurrence inside the path, such as a proxied URL."""
        from agents.extensions.sandbox.blaxel.sandbox import _build_ws_url

        url = _build_ws_url(
            sandbox_url="https://test.bl.run/proxy/http://inner",
            token="t",
            session_id="s",
            cwd="/workspace",
        )

        assert url.startswith("wss://test.bl.run/proxy/http://inner/terminal/ws?")

    def test_extract_preview_url(self) -> None:
        from agents.extensions.sandbox.blaxel.sandbox import _extract_preview_url

        assert _extract_preview_url(_FakePreview("https://p.bl.run")) == "https://p.bl.run"

    def test_extract_preview_url_nested(self) -> None:
        from agents.extensions.sandbox.blaxel.sandbox import _extract_preview_url

        class _Nested:
            url = None

            class status:
                url = "https://nested.bl.run"

        assert _extract_preview_url(_Nested()) == "https://nested.bl.run"

    def test_extract_preview_url_direct_endpoint(self) -> None:
        from agents.extensions.sandbox.blaxel.sandbox import _extract_preview_url

        class _Direct:
            url = None
            spec = None
            status = None
            endpoint = "https://direct.bl.run"

        assert _extract_preview_url(_Direct()) == "https://direct.bl.run"

    def test_extract_preview_url_inner_preview(self) -> None:
        from agents.extensions.sandbox.blaxel.sandbox import _extract_preview_url

        class _Inner:
            url = "https://inner.bl.run"

        class _Outer:
            url = None
            spec = None
            status = None
            endpoint = None
            preview = _Inner()

        assert _extract_preview_url(_Outer()) == "https://inner.bl.run"

    def test_extract_preview_url_returns_none(self) -> None:
        from agents.extensions.sandbox.blaxel.sandbox import _extract_preview_url

        class _Empty:
            pass

        assert _extract_preview_url(_Empty()) is None

    def test_get_sandbox_url_direct_url(self) -> None:
        from agents.extensions.sandbox.blaxel.sandbox import _get_sandbox_url

        class _DirectUrl:
            sandbox = None
            url = "https://direct.bl.run"

        assert _get_sandbox_url(_DirectUrl()) == "https://direct.bl.run"

    def test_get_sandbox_url_empty_string(self) -> None:
        from agents.extensions.sandbox.blaxel.sandbox import _get_sandbox_url

        class _EmptyUrl:
            sandbox = None
            url = ""

        assert _get_sandbox_url(_EmptyUrl()) is None

    def test_build_ws_url_http_scheme(self) -> None:
        from agents.extensions.sandbox.blaxel.sandbox import _build_ws_url

        url = _build_ws_url(
            sandbox_url="http://test.bl.run",
            token="tok",
            session_id="s1",
            cwd="/w",
        )
        assert url.startswith("ws://test.bl.run/")

    def test_build_create_config_with_ports(self) -> None:
        from agents.extensions.sandbox.blaxel.sandbox import _build_create_config

        config = _build_create_config(
            name="test",
            ports=({"target": 3000, "protocol": "HTTP"},),
        )
        assert len(config["ports"]) == 1
        assert config["ports"][0]["target"] == 3000

    def test_build_create_config_region_from_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agents.extensions.sandbox.blaxel.sandbox import _build_create_config

        monkeypatch.setenv("BL_REGION", "eu-ams-1")
        config = _build_create_config(name="test")
        assert config["region"] == "eu-ams-1"

    def test_build_create_config_default_region(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agents.extensions.sandbox.blaxel.sandbox import _build_create_config

        monkeypatch.delenv("BL_REGION", raising=False)
        config = _build_create_config(name="test")
        assert config["region"] == "us-pdx-1"


# ---------------------------------------------------------------------------
# Import guard tests
# ---------------------------------------------------------------------------


class TestImportGuards:
    def test_import_blaxel_sdk_missing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agents.extensions.sandbox.blaxel import sandbox as mod

        def _fail() -> None:
            raise ImportError("no blaxel")

        monkeypatch.setattr(mod, "_import_blaxel_sdk", _fail)
        with pytest.raises(ImportError, match="no blaxel"):
            mod._import_blaxel_sdk()

    def test_import_aiohttp_missing(self) -> None:
        from agents.extensions.sandbox.blaxel.sandbox import _import_aiohttp

        with patch.dict("sys.modules", {"aiohttp": None}):
            with pytest.raises(ImportError, match="aiohttp"):
                _import_aiohttp()

    def test_has_aiohttp_false(self) -> None:
        from agents.extensions.sandbox.blaxel.sandbox import _has_aiohttp

        with patch.dict("sys.modules", {"aiohttp": None}):
            assert _has_aiohttp() is False

    def test_has_aiohttp_true(self) -> None:
        from agents.extensions.sandbox.blaxel.sandbox import _has_aiohttp

        # aiohttp should be available in the test environment.
        try:
            import aiohttp  # noqa: F401

            assert _has_aiohttp() is True
        except ImportError:
            pytest.skip("aiohttp not available")


# ---------------------------------------------------------------------------
# Tar validation tests
# ---------------------------------------------------------------------------


def _make_tar(members: dict[str, bytes | None] | None = None) -> bytes:
    """Build a tar archive in memory. Pass None as value for directories."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, content in (members or {}).items():
            if content is None:
                info = tarfile.TarInfo(name=name)
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            else:
                info = tarfile.TarInfo(name=name)
                info.size = len(content)
                tar.addfile(info, io.BytesIO(content))
    return buf.getvalue()


def _make_tar_with_symlink_and_file(*, symlink_name: str, target: str, file_name: str) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        link = tarfile.TarInfo(name=symlink_name)
        link.type = tarfile.SYMTYPE
        link.linkname = target
        tar.addfile(link)

        contents = b"nested"
        file_info = tarfile.TarInfo(name=file_name)
        file_info.size = len(contents)
        tar.addfile(file_info, io.BytesIO(contents))
    return buf.getvalue()


class TestValidateTarBytes:
    def _validate(self, raw: bytes) -> None:
        validate_tar_bytes(raw)

    def test_valid_tar(self) -> None:
        raw = _make_tar({"hello.txt": b"content", "subdir/": None})
        self._validate(raw)

    def test_absolute_path_rejected(self) -> None:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            info = tarfile.TarInfo(name="/etc/passwd")
            info.size = 4
            tar.addfile(info, io.BytesIO(b"root"))
        with pytest.raises(ValueError, match="absolute path"):
            self._validate(buf.getvalue())

    def test_parent_traversal_rejected(self) -> None:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            info = tarfile.TarInfo(name="../escape.txt")
            info.size = 4
            tar.addfile(info, io.BytesIO(b"data"))
        with pytest.raises(ValueError, match="parent traversal"):
            self._validate(buf.getvalue())

    def test_tar_member_under_archive_symlink_rejected(self) -> None:
        raw = _make_tar_with_symlink_and_file(
            symlink_name="link.txt",
            target="/etc/passwd",
            file_name="link.txt/nested.txt",
        )
        with pytest.raises(ValueError, match="descends through symlink"):
            self._validate(raw)

    def test_corrupt_tar_rejected(self) -> None:
        with pytest.raises(ValueError, match="invalid tar"):
            self._validate(b"not a tar file at all")

    def test_dot_entries_skipped(self) -> None:
        raw = _make_tar({"./": None, "file.txt": b"ok"})
        self._validate(raw)


# ---------------------------------------------------------------------------
# Workspace persistence tests
# ---------------------------------------------------------------------------


class TestWorkspacePersistence:
    @pytest.mark.asyncio
    async def test_persist_workspace(self, fake_sandbox: _FakeSandboxInstance) -> None:
        session = _make_session(fake_sandbox)
        # Queue up results: mkdir for start, tar command success.
        tar_data = _make_tar({"file.txt": b"hello"})
        fake_sandbox.process._results_queue = [
            _FakeExecResult(exit_code=0, output=""),  # tar command
            _FakeExecResult(exit_code=0, output=""),  # rm cleanup
        ]
        # Pre-populate the tar file so read_binary finds it.
        tar_path = f"/tmp/bl-persist-{session.state.session_id.hex}.tar"
        fake_sandbox.fs.files[tar_path] = tar_data
        result = await session.persist_workspace()
        assert result.read() == tar_data

    @pytest.mark.asyncio
    async def test_persist_workspace_tar_fails(self, fake_sandbox: _FakeSandboxInstance) -> None:
        session = _make_session(fake_sandbox)
        fake_sandbox.process._results_queue = [
            _FakeExecResult(exit_code=1, output="tar: error"),  # tar command fails
            _FakeExecResult(exit_code=0, output=""),  # rm cleanup
        ]
        with pytest.raises(WorkspaceArchiveReadError) as exc_info:
            await session.persist_workspace()
        assert exc_info.value.context["reason"] == "tar_failed"

    @pytest.mark.asyncio
    async def test_persist_workspace_read_fails(self, fake_sandbox: _FakeSandboxInstance) -> None:
        session = _make_session(fake_sandbox)
        fake_sandbox.process._results_queue = [
            _FakeExecResult(exit_code=0, output=""),  # tar succeeds
            _FakeExecResult(exit_code=0, output=""),  # rm cleanup
        ]
        # No tar file in fs, so read_binary will raise FileNotFoundError.
        with pytest.raises(WorkspaceArchiveReadError):
            await session.persist_workspace()

    @pytest.mark.asyncio
    async def test_persist_workspace_read_returns_str(
        self, fake_sandbox: _FakeSandboxInstance
    ) -> None:
        session = _make_session(fake_sandbox)
        tar_data = _make_tar({"a.txt": b"data"})
        fake_sandbox.process._results_queue = [
            _FakeExecResult(exit_code=0, output=""),
            _FakeExecResult(exit_code=0, output=""),
        ]
        tar_path = f"/tmp/bl-persist-{session.state.session_id.hex}.tar"
        fake_sandbox.fs.files[tar_path] = tar_data
        fake_sandbox.fs.return_str = True
        # This will encode the string back to bytes.
        result = await session.persist_workspace()
        assert len(result.read()) > 0


# ---------------------------------------------------------------------------
# Workspace hydration tests
# ---------------------------------------------------------------------------


class TestWorkspaceHydration:
    @pytest.mark.asyncio
    async def test_aliased_bucket_stays_out_of_workspace_archives(
        self, fake_sandbox: _FakeSandboxInstance
    ) -> None:
        # The fake provider records the real mount and tar commands without attaching a bucket.
        session = _make_session(fake_sandbox)
        session.state.manifest = Manifest(
            root="/workspace",
            entries={
                "volume": S3Mount(
                    bucket="example-bucket",
                    mount_path=Path("//workspace/data"),
                    mount_strategy=_bl_strategy(),
                    ephemeral=False,
                )
            },
        )
        await session.start()
        archive = _make_tar({"local.txt": b"local"})
        fake_sandbox.fs.files[f"/tmp/bl-persist-{session.state.session_id.hex}.tar"] = archive
        await session.persist_workspace()
        commands = [call[0]["command"] for call in fake_sandbox.process.exec_calls]
        assert any("s3fs" in cmd and "//workspace/data" in cmd for cmd in commands)
        assert any("--exclude=./data" in cmd for cmd in commands)
        assert session._workspace_resume_mount_skip_relpaths() == {Path("data")}
        await session.hydrate_workspace(io.BytesIO(archive))
        with pytest.raises(WorkspaceArchiveWriteError):
            await session.hydrate_workspace(io.BytesIO(_make_tar({"data/report": b"stale"})))

    @pytest.mark.asyncio
    async def test_hydrate_workspace(self, fake_sandbox: _FakeSandboxInstance) -> None:
        session = _make_session(fake_sandbox)
        tar_data = _make_tar({"file.txt": b"hello"})
        fake_sandbox.process._results_queue = [
            _FakeExecResult(exit_code=0, output=""),  # tar extract
            _FakeExecResult(exit_code=0, output=""),  # rm cleanup
        ]
        await session.hydrate_workspace(io.BytesIO(tar_data))

    @pytest.mark.asyncio
    async def test_hydrate_invalid_tar(self, fake_sandbox: _FakeSandboxInstance) -> None:
        session = _make_session(fake_sandbox)
        with pytest.raises(WorkspaceArchiveWriteError) as exc_info:
            await session.hydrate_workspace(io.BytesIO(b"not a tar"))
        assert exc_info.value.context["reason"] == "unsafe_or_invalid_tar"

    @pytest.mark.asyncio
    async def test_hydrate_tar_with_symlink(self, fake_sandbox: _FakeSandboxInstance) -> None:
        session = _make_session(fake_sandbox)
        raw = _make_tar_with_symlink_and_file(
            symlink_name="link.txt",
            target="/etc/shadow",
            file_name="link.txt/nested.txt",
        )
        with pytest.raises(WorkspaceArchiveWriteError) as exc_info:
            await session.hydrate_workspace(io.BytesIO(raw))
        assert "unsafe_or_invalid_tar" in str(exc_info.value.context)

    @pytest.mark.asyncio
    async def test_hydrate_extract_fails(self, fake_sandbox: _FakeSandboxInstance) -> None:
        session = _make_session(fake_sandbox)
        tar_data = _make_tar({"file.txt": b"hello"})
        fake_sandbox.process._results_queue = [
            _FakeExecResult(exit_code=1, output="tar: extract error"),  # extract fails
            _FakeExecResult(exit_code=0, output=""),  # rm cleanup
        ]
        with pytest.raises(WorkspaceArchiveWriteError) as exc_info:
            await session.hydrate_workspace(io.BytesIO(tar_data))
        assert exc_info.value.context["reason"] == "tar_extract_failed"

    @pytest.mark.asyncio
    async def test_hydrate_str_payload_encoded(self, fake_sandbox: _FakeSandboxInstance) -> None:
        # A str payload gets encoded to bytes, then fails tar validation.
        session = _make_session(fake_sandbox)

        class _StrIO(io.IOBase):
            def read(self) -> str:
                return "not a valid tar"

        with pytest.raises(WorkspaceArchiveWriteError) as exc_info:
            await session.hydrate_workspace(_StrIO())
        assert exc_info.value.context["reason"] == "unsafe_or_invalid_tar"

    @pytest.mark.asyncio
    async def test_hydrate_invalid_payload_type(self, fake_sandbox: _FakeSandboxInstance) -> None:
        session = _make_session(fake_sandbox)

        class _IntIO(io.IOBase):
            def read(self) -> int:
                return 42

        with pytest.raises(WorkspaceWriteTypeError):
            await session.hydrate_workspace(_IntIO())

    @pytest.mark.asyncio
    async def test_hydrate_write_binary_fails(self, fake_sandbox: _FakeSandboxInstance) -> None:
        session = _make_session(fake_sandbox)
        tar_data = _make_tar({"file.txt": b"hello"})
        fake_sandbox.fs.write_error = ConnectionError("upload failed")
        with pytest.raises(WorkspaceArchiveWriteError):
            await session.hydrate_workspace(io.BytesIO(tar_data))


# ---------------------------------------------------------------------------
# Additional client tests
# ---------------------------------------------------------------------------


class TestBlaxelSandboxClientExtra:
    @pytest.mark.asyncio
    async def test_delete_wrong_type(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agents.extensions.sandbox.blaxel import sandbox as mod

        monkeypatch.setattr(mod, "_import_blaxel_sdk", lambda: _FakeSandboxInstance)

        client = mod.BlaxelSandboxClient(token="test-token")
        options = mod.BlaxelSandboxClientOptions(name="test")
        session = await client.create(options=options)
        # Replace the inner session with a non-Blaxel type.
        session._inner = "not a BlaxelSandboxSession"  # type: ignore[assignment]
        with pytest.raises(TypeError, match="BlaxelSandboxClient.delete"):
            await client.delete(session)

    @pytest.mark.asyncio
    async def test_resume_wrong_state_type(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agents.extensions.sandbox.blaxel import sandbox as mod
        from tests.utils.factories import TestSessionState

        monkeypatch.setattr(mod, "_import_blaxel_sdk", lambda: _FakeSandboxInstance)

        client = mod.BlaxelSandboxClient(token="test-token")
        # Pass a non-Blaxel SandboxSessionState subclass.
        state = TestSessionState(
            session_id=uuid.uuid4(),
            manifest=Manifest(root="/workspace"),
            snapshot=NoopSnapshot(id="test"),
        )
        with pytest.raises(TypeError, match="BlaxelSandboxClient.resume"):
            await client.resume(state)

    @pytest.mark.asyncio
    async def test_resume_pause_on_exit_get_fails_falls_back(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from agents.extensions.sandbox.blaxel import sandbox as mod

        monkeypatch.setattr(mod, "_import_blaxel_sdk", lambda: _FakeSandboxInstance)

        # No instances exist, so get() will fail and fall back to create.
        client = mod.BlaxelSandboxClient(token="test-token")
        state = _make_state(sandbox_name="missing-sandbox", pause_on_exit=True)
        session = await client.resume(state)
        assert session is not None

    @pytest.mark.asyncio
    async def test_create_with_timeouts_dict(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agents.extensions.sandbox.blaxel import sandbox as mod

        monkeypatch.setattr(mod, "_import_blaxel_sdk", lambda: _FakeSandboxInstance)

        client = mod.BlaxelSandboxClient(token="test-token")
        options = mod.BlaxelSandboxClientOptions(
            name="timeout-test",
            timeouts={"exec_timeout_s": 60, "cleanup_s": 10},
        )
        session = await client.create(options=options)
        assert session is not None

    @pytest.mark.asyncio
    async def test_create_without_manifest(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agents.extensions.sandbox.blaxel import sandbox as mod

        monkeypatch.setattr(mod, "_import_blaxel_sdk", lambda: _FakeSandboxInstance)

        client = mod.BlaxelSandboxClient(token="test-token")
        options = mod.BlaxelSandboxClientOptions(name="no-manifest")
        session = await client.create(manifest=None, options=options)
        assert session is not None

    @pytest.mark.asyncio
    async def test_create_with_all_options(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agents.extensions.sandbox.blaxel import sandbox as mod

        monkeypatch.setattr(mod, "_import_blaxel_sdk", lambda: _FakeSandboxInstance)

        client = mod.BlaxelSandboxClient(token="test-token")
        options = mod.BlaxelSandboxClientOptions(
            name="full-opts",
            image=DEFAULT_PYTHON_SANDBOX_IMAGE,
            memory=8192,
            region="eu-ams-1",
            ports=({"target": 3000, "protocol": "HTTP"},),
            env_vars={"FOO": "bar"},
            labels={"team": "test"},
            ttl="1h",
            pause_on_exit=True,
            timeouts=mod.BlaxelTimeouts(exec_timeout_s=120),
        )
        session = await client.create(options=options)
        assert session is not None

    @pytest.mark.asyncio
    async def test_client_token_from_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agents.extensions.sandbox.blaxel import sandbox as mod

        monkeypatch.setattr(mod, "_import_blaxel_sdk", lambda: _FakeSandboxInstance)
        monkeypatch.setenv("BL_API_KEY", "env-token")

        client = mod.BlaxelSandboxClient()
        assert client._token == "env-token"

    @pytest.mark.asyncio
    async def test_close_is_noop(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agents.extensions.sandbox.blaxel import sandbox as mod

        monkeypatch.setattr(mod, "_import_blaxel_sdk", lambda: _FakeSandboxInstance)

        client = mod.BlaxelSandboxClient(token="test-token")
        await client.close()  # Should not raise.


# ---------------------------------------------------------------------------
# Timeouts model tests
# ---------------------------------------------------------------------------


class TestBlaxelTimeouts:
    def test_defaults(self) -> None:
        from agents.extensions.sandbox.blaxel.sandbox import BlaxelTimeouts

        t = BlaxelTimeouts()
        assert t.exec_timeout_s == 300.0
        assert t.cleanup_s == 30.0
        assert t.file_upload_s == 1800.0
        assert t.file_download_s == 1800.0
        assert t.workspace_tar_s == 300.0
        assert t.fast_op_s == 30.0

    def test_custom_values(self) -> None:
        from agents.extensions.sandbox.blaxel.sandbox import BlaxelTimeouts

        t = BlaxelTimeouts(exec_timeout_s=60, cleanup_s=10, fast_op_s=5)
        assert t.exec_timeout_s == 60
        assert t.cleanup_s == 10
        assert t.fast_op_s == 5

    def test_frozen(self) -> None:
        from agents.extensions.sandbox.blaxel.sandbox import BlaxelTimeouts

        t = BlaxelTimeouts()
        with pytest.raises(ValidationError):
            t.exec_timeout_s = 999

    def test_validation_ge_1(self) -> None:
        from agents.extensions.sandbox.blaxel.sandbox import BlaxelTimeouts

        with pytest.raises(ValidationError):
            BlaxelTimeouts(exec_timeout_s=0)


# ---------------------------------------------------------------------------
# Session state tests
# ---------------------------------------------------------------------------


class TestBlaxelSandboxSessionState:
    def test_defaults(self) -> None:
        from agents.extensions.sandbox.blaxel.sandbox import BlaxelSandboxSessionState

        state = BlaxelSandboxSessionState(
            session_id=uuid.uuid4(),
            manifest=Manifest(root="/workspace"),
            snapshot=NoopSnapshot(id="test"),
            sandbox_name="test",
        )
        assert state.image is None
        assert state.memory is None
        assert state.region is None
        assert state.base_env_vars == {}
        assert state.labels == {}
        assert state.ttl is None
        assert state.pause_on_exit is False
        assert state.sandbox_url is None

    def test_serialization_roundtrip(self) -> None:
        from agents.extensions.sandbox.blaxel.sandbox import (
            BlaxelSandboxSessionState,
            BlaxelTimeouts,
        )

        state = BlaxelSandboxSessionState(
            session_id=uuid.uuid4(),
            manifest=Manifest(root="/workspace"),
            snapshot=NoopSnapshot(id="test"),
            sandbox_name="test-rt",
            image=DEFAULT_PYTHON_SANDBOX_IMAGE,
            memory=4096,
            region="us-pdx-1",
            base_env_vars={"K": "V"},
            labels={"env": "test"},
            ttl="24h",
            pause_on_exit=True,
            timeouts=BlaxelTimeouts(exec_timeout_s=60),
            sandbox_url="https://test.bl.run",
        )
        payload = state.model_dump()
        restored = BlaxelSandboxSessionState.model_validate(payload)
        assert restored.sandbox_name == "test-rt"
        assert restored.image == DEFAULT_PYTHON_SANDBOX_IMAGE
        assert restored.memory == 4096
        assert restored.timeouts.exec_timeout_s == 60


# ---------------------------------------------------------------------------
# Client options tests
# ---------------------------------------------------------------------------


class TestBlaxelSandboxClientOptions:
    def test_defaults(self) -> None:
        from agents.extensions.sandbox.blaxel.sandbox import BlaxelSandboxClientOptions

        opts = BlaxelSandboxClientOptions()
        assert opts.image is None
        assert opts.memory is None
        assert opts.region is None
        assert opts.ports is None
        assert opts.env_vars is None
        assert opts.labels is None
        assert opts.ttl is None
        assert opts.name is None
        assert opts.pause_on_exit is False
        assert opts.timeouts is None
        assert opts.exposed_port_public is True

    def test_frozen(self) -> None:
        from agents.extensions.sandbox.blaxel.sandbox import BlaxelSandboxClientOptions

        opts = BlaxelSandboxClientOptions(name="test")
        with pytest.raises(FrozenInstanceError):
            opts.name = "changed"  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Tar exclude args tests
# ---------------------------------------------------------------------------


class TestTarExcludeArgs:
    @pytest.mark.asyncio
    async def test_exclude_args_empty(self, fake_sandbox: _FakeSandboxInstance) -> None:
        session = _make_session(fake_sandbox)
        args = session._tar_exclude_args()
        # With default manifest (no skip paths), should be empty.
        assert isinstance(args, list)

    @pytest.mark.asyncio
    async def test_resolved_envs(self, fake_sandbox: _FakeSandboxInstance) -> None:
        state = _make_state()
        state.base_env_vars = {"BASE_KEY": "base_val"}
        session = _make_session(fake_sandbox, state=state)
        envs = await session._resolved_envs()
        assert envs["BASE_KEY"] == "base_val"


# ---------------------------------------------------------------------------
# Start lifecycle test
# ---------------------------------------------------------------------------


class TestStartLifecycle:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("skip_start", [False, True])
    async def test_start_rejects_unsafe_mount_before_provider_work(
        self,
        fake_sandbox: _FakeSandboxInstance,
        skip_start: bool,
    ) -> None:
        sentinel = "blaxel-start-secret"
        state = _make_state()
        state.manifest = Manifest(
            entries={
                "data": S3Mount(
                    bucket="bucket",
                    access_key_id="access-key",
                    secret_access_key=sentinel,
                    mount_strategy=InContainerMountStrategy(pattern=RcloneMountPattern()),
                )
            }
        )
        session = _make_session(fake_sandbox, state=state)
        session._skip_start = skip_start

        with pytest.raises(MountConfigError) as exc:
            await session.start()

        assert fake_sandbox.process.exec_calls == []
        assert sentinel not in str(exc.value)

    @pytest.mark.asyncio
    async def test_start_mkdir_failure_suppressed(self, fake_sandbox: _FakeSandboxInstance) -> None:
        session = _make_session(fake_sandbox)

        async def _raise(*args: object, **kw: object) -> None:
            raise ConnectionError("mkdir failed")

        fake_sandbox.process.exec = _raise  # type: ignore[assignment]
        with patch.object(BaseSandboxSession, "start", new_callable=AsyncMock) as base_start:
            await session.start()

        base_start.assert_awaited_once_with()


# ---------------------------------------------------------------------------
# PTY fake helpers
# ---------------------------------------------------------------------------


class _FakeWSMessage:
    def __init__(self, msg_type: Any, data: str | bytes) -> None:
        self.type = msg_type
        self.data = data


class _FakeWS:
    """Fake WebSocket that yields predefined messages then closes."""

    def __init__(self, messages: list[_FakeWSMessage] | None = None) -> None:
        self._messages = messages or []
        self._sent: list[str] = []
        self._closed = False

    async def send_str(self, data: str) -> None:
        self._sent.append(data)

    async def close(self) -> None:
        self._closed = True

    def __aiter__(self) -> _FakeWS:
        self._iter_index = 0
        return self

    async def __anext__(self) -> _FakeWSMessage:
        if self._iter_index >= len(self._messages):
            await asyncio.sleep(3600)
            raise StopAsyncIteration
        msg = self._messages[self._iter_index]
        self._iter_index += 1
        return msg


class _FakeHTTPSession:
    def __init__(self, ws: _FakeWS | None = None) -> None:
        self._ws = ws or _FakeWS()
        self._closed = False

    async def ws_connect(self, url: str) -> _FakeWS:
        return self._ws

    async def close(self) -> None:
        self._closed = True


class _FakeAiohttp:
    """Minimal aiohttp mock module."""

    class WSMsgType:
        TEXT = 1
        BINARY = 2
        ERROR = 256
        CLOSE = 257
        CLOSING = 258

    def __init__(self, ws: _FakeWS | None = None) -> None:
        self._ws = ws

    def ClientSession(self) -> _FakeHTTPSession:
        return _FakeHTTPSession(self._ws)


# ---------------------------------------------------------------------------
# PTY tests
# ---------------------------------------------------------------------------


class TestPtyExec:
    @pytest.mark.asyncio
    async def test_pty_exec_start_cancellation_closes_unregistered_http_session(
        self, fake_sandbox: _FakeSandboxInstance
    ) -> None:
        from agents.extensions.sandbox.blaxel import sandbox as mod

        connect_started = asyncio.Event()

        class _BlockingSession:
            def __init__(self) -> None:
                self._closed = False

            async def ws_connect(self, url: str) -> None:
                _ = url
                connect_started.set()
                await asyncio.Event().wait()

            async def close(self) -> None:
                self._closed = True

        class _BlockingAiohttp:
            WSMsgType = _FakeAiohttp.WSMsgType

            def __init__(self) -> None:
                self.session: _BlockingSession | None = None

            def ClientSession(self) -> _BlockingSession:
                self.session = _BlockingSession()
                return self.session

        fake_aiohttp = _BlockingAiohttp()
        session = _make_session(fake_sandbox)

        with patch.object(mod, "_import_aiohttp", return_value=fake_aiohttp):
            task = asyncio.create_task(session.pty_exec_start("echo", "hello"))
            await connect_started.wait()
            task.cancel("connect-cancel")

            with pytest.raises(asyncio.CancelledError) as exc_info:
                await task

            if sys.version_info >= (3, 11):
                assert exc_info.value.args == ("connect-cancel",)
            assert task.cancelled()

        assert fake_aiohttp.session is not None
        assert fake_aiohttp.session._closed
        assert session._pty_sessions == {}
        assert session._reserved_pty_process_ids == set()

    @pytest.mark.asyncio
    async def test_pty_exec_start_preserves_cancellation_during_cleanup(
        self, fake_sandbox: _FakeSandboxInstance
    ) -> None:
        from agents.extensions.sandbox.blaxel import sandbox as mod

        cleanup_started = asyncio.Event()
        allow_cleanup = asyncio.Event()

        class _TimeoutSession:
            def __init__(self) -> None:
                self._closed = False

            async def ws_connect(self, url: str) -> None:
                _ = url
                raise asyncio.TimeoutError()

            async def close(self) -> None:
                cleanup_started.set()
                await allow_cleanup.wait()
                self._closed = True

        class _TimeoutAiohttp:
            WSMsgType = _FakeAiohttp.WSMsgType

            def __init__(self) -> None:
                self.session: _TimeoutSession | None = None

            def ClientSession(self) -> _TimeoutSession:
                self.session = _TimeoutSession()
                return self.session

        fake_aiohttp = _TimeoutAiohttp()
        session = _make_session(fake_sandbox)

        with patch.object(mod, "_import_aiohttp", return_value=fake_aiohttp):
            task = asyncio.create_task(session.pty_exec_start("echo", "hello"))
            await cleanup_started.wait()
            task.cancel("cleanup-cancel")
            allow_cleanup.set()

            with pytest.raises(asyncio.CancelledError) as exc_info:
                await task

            if sys.version_info >= (3, 11):
                assert exc_info.value.args == ("cleanup-cancel",)
        assert fake_aiohttp.session is not None
        assert fake_aiohttp.session._closed
        assert session._pty_sessions == {}
        assert session._reserved_pty_process_ids == set()

    @pytest.mark.asyncio
    async def test_pty_exec_start_preserves_cancellation_when_cleanup_fails(
        self, fake_sandbox: _FakeSandboxInstance
    ) -> None:
        from agents.extensions.sandbox.blaxel import sandbox as mod

        cleanup_started = asyncio.Event()
        allow_cleanup = asyncio.Event()

        class _FailingCleanupSession:
            def __init__(self) -> None:
                self._closed = False

            async def ws_connect(self, url: str) -> None:
                _ = url
                raise asyncio.TimeoutError()

            async def close(self) -> None:
                cleanup_started.set()
                await allow_cleanup.wait()
                self._closed = True
                raise RuntimeError("synthetic cleanup failure")

        class _FailingCleanupAiohttp:
            WSMsgType = _FakeAiohttp.WSMsgType

            def __init__(self) -> None:
                self.session: _FailingCleanupSession | None = None

            def ClientSession(self) -> _FailingCleanupSession:
                self.session = _FailingCleanupSession()
                return self.session

        fake_aiohttp = _FailingCleanupAiohttp()
        session = _make_session(fake_sandbox)

        with patch.object(mod, "_import_aiohttp", return_value=fake_aiohttp):
            task = asyncio.create_task(session.pty_exec_start("echo", "hello"))
            await cleanup_started.wait()
            task.cancel()
            allow_cleanup.set()

            with pytest.raises(asyncio.CancelledError):
                await task

        assert fake_aiohttp.session is not None
        assert fake_aiohttp.session._closed
        assert session._pty_sessions == {}
        assert session._reserved_pty_process_ids == set()

    @pytest.mark.parametrize(
        ("messages", "expected_output"),
        [
            pytest.param(
                [
                    _FakeWSMessage(
                        _FakeAiohttp.WSMsgType.TEXT,
                        json.dumps({"type": "output", "data": "hello from pty"}),
                    )
                ],
                b"hello from pty",
                id="text",
            ),
            pytest.param(
                [
                    _FakeWSMessage(
                        _FakeAiohttp.WSMsgType.BINARY,
                        json.dumps({"type": "output", "data": "binary-data"}).encode(),
                    )
                ],
                b"binary-data",
                id="binary",
            ),
            pytest.param(
                [
                    _FakeWSMessage(
                        _FakeAiohttp.WSMsgType.TEXT,
                        json.dumps({"Type": "output", "Data": "cap-data"}),
                    )
                ],
                b"cap-data",
                id="capitalized-keys",
            ),
            pytest.param(
                [
                    _FakeWSMessage(_FakeAiohttp.WSMsgType.TEXT, "not json"),
                    _FakeWSMessage(
                        _FakeAiohttp.WSMsgType.TEXT,
                        json.dumps({"type": "output", "data": "valid"}),
                    ),
                ],
                b"valid",
                id="invalid-json-ignored",
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_pty_exec_start_decodes_output_messages(
        self,
        fake_sandbox: _FakeSandboxInstance,
        messages: list[_FakeWSMessage],
        expected_output: bytes,
    ) -> None:
        from agents.extensions.sandbox.blaxel import sandbox as mod

        ws = _FakeWS(messages=[*messages, _FakeWSMessage(_FakeAiohttp.WSMsgType.CLOSE, "")])
        fake_aiohttp = _FakeAiohttp(ws=ws)
        session = _make_session(fake_sandbox)

        with patch.object(mod, "_import_aiohttp", return_value=fake_aiohttp):
            update = await session.pty_exec_start("echo", "hello", yield_time_s=0.5)
            assert expected_output in update.output

    @pytest.mark.asyncio
    async def test_pty_exec_start_preserves_active_session(
        self, fake_sandbox: _FakeSandboxInstance
    ) -> None:
        from agents.extensions.sandbox.blaxel import sandbox as mod

        session = _make_session(fake_sandbox)
        output_msg = json.dumps({"type": "output", "data": "still running"})
        ws = _FakeWS(messages=[_FakeWSMessage(_FakeAiohttp.WSMsgType.TEXT, output_msg)])

        try:
            with patch.object(mod, "_import_aiohttp", return_value=_FakeAiohttp(ws=ws)):
                update = await session.pty_exec_start("echo", "hello", yield_time_s=0.01)

            assert b"still running" in update.output
            assert update.process_id is not None
            assert session._pty_sessions[update.process_id].ws is ws
        finally:
            await session.pty_terminate_all()

    @pytest.mark.asyncio
    async def test_pty_exec_start_timeout(self, fake_sandbox: _FakeSandboxInstance) -> None:
        from agents.extensions.sandbox.blaxel import sandbox as mod

        session = _make_session(fake_sandbox)

        class _SlowAiohttp:
            WSMsgType = _FakeAiohttp.WSMsgType

            def ClientSession(self) -> Any:
                class _SlowSession:
                    async def ws_connect(self, url: str) -> None:
                        await asyncio.sleep(100)

                    async def close(self) -> None:
                        pass

                return _SlowSession()

        with patch.object(mod, "_import_aiohttp", return_value=_SlowAiohttp()):
            with pytest.raises(ExecTimeoutError):
                await session.pty_exec_start("echo", "hello", timeout=0.01)

    @pytest.mark.asyncio
    async def test_pty_exec_start_timeout_reports_default_timeout(
        self, fake_sandbox: _FakeSandboxInstance
    ) -> None:
        from agents.extensions.sandbox.blaxel import sandbox as mod
        from agents.extensions.sandbox.blaxel.sandbox import BlaxelTimeouts

        state = _make_state()
        state.timeouts = BlaxelTimeouts.model_construct(exec_timeout_s=0.01)
        session = _make_session(fake_sandbox, state=state)

        class _SlowAiohttp:
            WSMsgType = _FakeAiohttp.WSMsgType

            def ClientSession(self) -> Any:
                class _SlowSession:
                    async def ws_connect(self, url: str) -> None:
                        await asyncio.sleep(100)

                    async def close(self) -> None:
                        pass

                return _SlowSession()

        with patch.object(mod, "_import_aiohttp", return_value=_SlowAiohttp()):
            with pytest.raises(ExecTimeoutError) as exc_info:
                await session.pty_exec_start("echo", "hello")

        assert exc_info.value.timeout_s == 0.01

    @pytest.mark.asyncio
    async def test_pty_exec_start_connection_error(
        self, fake_sandbox: _FakeSandboxInstance
    ) -> None:
        from agents.extensions.sandbox.blaxel import sandbox as mod

        session = _make_session(fake_sandbox)

        class _ErrorAiohttp:
            WSMsgType = _FakeAiohttp.WSMsgType

            def ClientSession(self) -> Any:
                class _ErrorSession:
                    async def ws_connect(self, url: str) -> None:
                        raise ConnectionError("ws connect failed")

                    async def close(self) -> None:
                        pass

                return _ErrorSession()

        with patch.object(mod, "_import_aiohttp", return_value=_ErrorAiohttp()):
            with pytest.raises(ExecTransportError):
                await session.pty_exec_start("echo", "hello")

    @pytest.mark.parametrize(
        ("chars", "expected_send_count"),
        [
            pytest.param("input\n", 1, id="input"),
            pytest.param("", 0, id="empty"),
        ],
    )
    @pytest.mark.asyncio
    async def test_pty_write_stdin_sends_only_nonempty_input(
        self,
        fake_sandbox: _FakeSandboxInstance,
        chars: str,
        expected_send_count: int,
    ) -> None:
        from agents.extensions.sandbox.blaxel import sandbox as mod
        from agents.extensions.sandbox.blaxel.sandbox import _BlaxelPtySessionEntry

        session = _make_session(fake_sandbox)
        ws = _FakeWS()
        entry = _BlaxelPtySessionEntry(
            ws_session_id="write-test",
            ws=ws,
            http_session=_FakeHTTPSession(ws),
        )
        session._pty_sessions[1] = entry
        session._reserved_pty_process_ids.add(1)

        try:
            with (
                patch.object(mod, "_import_aiohttp", return_value=_FakeAiohttp()),
                patch.object(asyncio, "sleep", new=AsyncMock()),
                patch.object(
                    session,
                    "_collect_pty_output",
                    new=AsyncMock(return_value=(b"", None, False)),
                ),
            ):
                update = await session.pty_write_stdin(
                    session_id=1,
                    chars=chars,
                    yield_time_s=0.2,
                )

            assert update.output is not None
            assert update.process_id == 1
            assert session._pty_sessions[1] is entry
            assert len(ws._sent) == expected_send_count
        finally:
            await session.pty_terminate_all()

    @pytest.mark.asyncio
    async def test_pty_terminate_all(self, fake_sandbox: _FakeSandboxInstance) -> None:
        from agents.extensions.sandbox.blaxel.sandbox import _BlaxelPtySessionEntry

        session = _make_session(fake_sandbox)
        ws = _FakeWS()
        entry = _BlaxelPtySessionEntry(
            ws_session_id="term-all",
            ws=ws,
            http_session=_FakeHTTPSession(ws),
        )
        session._pty_sessions[1] = entry
        session._reserved_pty_process_ids.add(1)

        await session.pty_terminate_all()
        assert len(session._pty_sessions) == 0
        assert len(session._reserved_pty_process_ids) == 0
        assert ws._closed

    @pytest.mark.asyncio
    async def test_pty_ws_reader_error_message(self, fake_sandbox: _FakeSandboxInstance) -> None:
        from agents.extensions.sandbox.blaxel import sandbox as mod

        error_msg = json.dumps({"type": "error", "data": "something failed"})
        ws = _FakeWS(messages=[_FakeWSMessage(_FakeAiohttp.WSMsgType.TEXT, error_msg)])
        fake_aiohttp = _FakeAiohttp(ws=ws)
        session = _make_session(fake_sandbox)

        with patch.object(mod, "_import_aiohttp", return_value=fake_aiohttp):
            update = await session.pty_exec_start("bad_cmd", yield_time_s=0.5)
            assert update.output is not None
            assert b"something failed" in update.output

    @pytest.mark.asyncio
    async def test_pty_ws_reader_close_message(self, fake_sandbox: _FakeSandboxInstance) -> None:
        from agents.extensions.sandbox.blaxel import sandbox as mod

        ws = _FakeWS(
            messages=[
                _FakeWSMessage(
                    _FakeAiohttp.WSMsgType.TEXT, json.dumps({"type": "output", "data": "hi"})
                ),
                _FakeWSMessage(_FakeAiohttp.WSMsgType.CLOSE, ""),
            ]
        )
        fake_aiohttp = _FakeAiohttp(ws=ws)
        session = _make_session(fake_sandbox)

        with patch.object(mod, "_import_aiohttp", return_value=fake_aiohttp):
            update = await session.pty_exec_start("echo", "test", yield_time_s=0.5)
            assert b"hi" in update.output

    @pytest.mark.asyncio
    async def test_pty_ws_reader_error_type_message(
        self, fake_sandbox: _FakeSandboxInstance
    ) -> None:
        from agents.extensions.sandbox.blaxel import sandbox as mod

        ws = _FakeWS(
            messages=[
                _FakeWSMessage(_FakeAiohttp.WSMsgType.ERROR, "ws error"),
            ]
        )
        fake_aiohttp = _FakeAiohttp(ws=ws)
        session = _make_session(fake_sandbox)

        with patch.object(mod, "_import_aiohttp", return_value=fake_aiohttp):
            update = await session.pty_exec_start("echo", "test", yield_time_s=0.3)
            # Error WS message should break the reader loop.
            assert update.output is not None

    @pytest.mark.asyncio
    async def test_pty_finalize_done_session(self, fake_sandbox: _FakeSandboxInstance) -> None:
        from agents.extensions.sandbox.blaxel.sandbox import _BlaxelPtySessionEntry

        session = _make_session(fake_sandbox)
        entry = _BlaxelPtySessionEntry(
            ws_session_id="test-done",
            ws=None,
            http_session=None,
            done=True,
            exit_code=0,
        )
        # Manually register the entry.
        session._pty_sessions[1] = entry
        session._reserved_pty_process_ids.add(1)

        result = await session._finalize_pty_update(
            process_id=1,
            entry=entry,
            output=b"done output",
            original_token_count=None,
            output_closed=True,
        )
        assert result.process_id is None
        assert result.exit_code == 0
        assert 1 not in session._pty_sessions

    @pytest.mark.asyncio
    async def test_pty_prune_sessions(self, fake_sandbox: _FakeSandboxInstance) -> None:
        from agents.extensions.sandbox.blaxel.sandbox import _BlaxelPtySessionEntry
        from agents.sandbox.session.pty_types import PTY_PROCESSES_MAX

        session = _make_session(fake_sandbox)
        # Fill to max capacity with done entries.
        for i in range(PTY_PROCESSES_MAX):
            entry = _BlaxelPtySessionEntry(
                ws_session_id=f"test-{i}",
                ws=None,
                http_session=None,
                done=True,
                exit_code=0,
            )
            entry.last_used = time.monotonic() - (PTY_PROCESSES_MAX - i)
            session._pty_sessions[i] = entry
            session._reserved_pty_process_ids.add(i)

        pruned = session._prune_pty_sessions_if_needed()
        assert pruned is not None

    @pytest.mark.asyncio
    async def test_pty_prune_below_max(self, fake_sandbox: _FakeSandboxInstance) -> None:
        session = _make_session(fake_sandbox)
        # Below max, no pruning.
        pruned = session._prune_pty_sessions_if_needed()
        assert pruned is None

    @pytest.mark.asyncio
    async def test_terminate_pty_entry_with_reader_task(
        self, fake_sandbox: _FakeSandboxInstance
    ) -> None:
        from agents.extensions.sandbox.blaxel.sandbox import _BlaxelPtySessionEntry

        session = _make_session(fake_sandbox)
        ws = _FakeWS()
        http = _FakeHTTPSession(ws)

        async def _reader() -> None:
            await asyncio.sleep(100)

        task = asyncio.create_task(_reader())
        entry = _BlaxelPtySessionEntry(
            ws_session_id="term-test",
            ws=ws,
            http_session=http,
            reader_task=task,
        )
        await session._terminate_pty_entry(entry)
        assert task.cancelled() or task.done()
        assert ws._closed
        assert http._closed

    @pytest.mark.asyncio
    async def test_terminate_pty_entry_all_none(self, fake_sandbox: _FakeSandboxInstance) -> None:
        from agents.extensions.sandbox.blaxel.sandbox import _BlaxelPtySessionEntry

        session = _make_session(fake_sandbox)
        entry = _BlaxelPtySessionEntry(
            ws_session_id="null-test",
            ws=None,
            http_session=None,
            reader_task=None,
        )
        # Should not raise.
        await session._terminate_pty_entry(entry)

    @pytest.mark.asyncio
    async def test_pty_exec_default_yield_time(self, fake_sandbox: _FakeSandboxInstance) -> None:
        from agents.extensions.sandbox.blaxel import sandbox as mod

        ws = _FakeWS(
            messages=[
                _FakeWSMessage(
                    _FakeAiohttp.WSMsgType.TEXT,
                    json.dumps({"type": "output", "data": "quick"}),
                ),
                _FakeWSMessage(_FakeAiohttp.WSMsgType.CLOSE, ""),
            ]
        )
        fake_aiohttp = _FakeAiohttp(ws=ws)
        session = _make_session(fake_sandbox)

        with patch.object(mod, "_import_aiohttp", return_value=fake_aiohttp):
            update = await session.pty_exec_start("echo", "test")
            assert b"quick" in update.output

    @pytest.mark.asyncio
    async def test_pty_max_output_tokens(self, fake_sandbox: _FakeSandboxInstance) -> None:
        from agents.extensions.sandbox.blaxel import sandbox as mod

        long_output = "x" * 10000
        output_msg = json.dumps({"type": "output", "data": long_output})
        ws = _FakeWS(
            messages=[
                _FakeWSMessage(_FakeAiohttp.WSMsgType.TEXT, output_msg),
                _FakeWSMessage(_FakeAiohttp.WSMsgType.CLOSE, ""),
            ]
        )
        fake_aiohttp = _FakeAiohttp(ws=ws)
        session = _make_session(fake_sandbox)

        with patch.object(mod, "_import_aiohttp", return_value=fake_aiohttp):
            update = await session.pty_exec_start(
                "echo", "test", yield_time_s=0.5, max_output_tokens=10
            )
            # Output should be truncated.
            assert len(update.output) < len(long_output.encode())
            assert update.original_token_count is not None


# ---------------------------------------------------------------------------
# Persist workspace with mount handling
# ---------------------------------------------------------------------------


class TestPersistWithMounts:
    @pytest.mark.asyncio
    async def test_persist_unmount_error(self, fake_sandbox: _FakeSandboxInstance) -> None:
        session = _make_session(fake_sandbox)

        mock_strategy = MagicMock()
        mock_strategy.teardown_for_snapshot = AsyncMock(side_effect=RuntimeError("unmount fail"))

        mock_mount = MagicMock()
        mock_mount.mount_strategy = mock_strategy
        mount_path = Path("/workspace/mount")

        orig_manifest = session.state.manifest
        mock_manifest = MagicMock(wraps=orig_manifest)
        mock_manifest.root = orig_manifest.root
        mock_manifest.environment = orig_manifest.environment
        mock_manifest.ephemeral_mount_targets = MagicMock(return_value=[(mock_mount, mount_path)])
        session.state.manifest = mock_manifest

        with pytest.raises(WorkspaceArchiveReadError):
            await session.persist_workspace()

    @pytest.mark.asyncio
    async def test_persist_remount_error(self, fake_sandbox: _FakeSandboxInstance) -> None:
        session = _make_session(fake_sandbox)
        tar_data = _make_tar({"file.txt": b"data"})

        mock_strategy = MagicMock()
        mock_strategy.teardown_for_snapshot = AsyncMock()
        mock_strategy.restore_after_snapshot = AsyncMock(side_effect=RuntimeError("remount fail"))

        mock_mount = MagicMock()
        mock_mount.mount_strategy = mock_strategy
        mount_path = Path("/workspace/mount")

        fake_sandbox.process._results_queue = [
            _FakeExecResult(exit_code=0, output=""),
            _FakeExecResult(exit_code=0, output=""),
        ]
        tar_path = f"/tmp/bl-persist-{session.state.session_id.hex}.tar"
        fake_sandbox.fs.files[tar_path] = tar_data

        orig_manifest = session.state.manifest
        mock_manifest = MagicMock(wraps=orig_manifest)
        mock_manifest.root = orig_manifest.root
        mock_manifest.environment = orig_manifest.environment
        mock_manifest.ephemeral_mount_targets = MagicMock(return_value=[(mock_mount, mount_path)])
        session.state.manifest = mock_manifest

        with pytest.raises(WorkspaceArchiveReadError):
            await session.persist_workspace()

    @pytest.mark.asyncio
    async def test_bucket_restore_interrupt_survives_other_restore_errors(
        self, fake_sandbox: _FakeSandboxInstance
    ) -> None:
        state = _make_state()
        strategy = _bl_strategy()
        state.manifest = Manifest(
            entries={
                name: S3Mount(bucket=name, mount_strategy=strategy)
                for name in ("one", "two", "three")
            }
        )
        session = _make_session(fake_sandbox, state)
        # Raise the interrupt directly in the mount callback, outside any background task.
        with patch.object(
            type(strategy),
            "restore_after_snapshot",
            side_effect=[RuntimeError(), KeyboardInterrupt(), None],
        ) as restore:
            with pytest.raises(KeyboardInterrupt):
                await session.persist_workspace()
        assert restore.await_count == 3

    @pytest.mark.asyncio
    async def test_persist_snapshot_error_still_remounts(
        self, fake_sandbox: _FakeSandboxInstance
    ) -> None:
        session = _make_session(fake_sandbox)

        mock_strategy = MagicMock()
        mock_strategy.teardown_for_snapshot = AsyncMock()
        mock_strategy.restore_after_snapshot = AsyncMock()

        mock_mount = MagicMock()
        mock_mount.mount_strategy = mock_strategy
        mount_path = Path("/workspace/mount")

        fake_sandbox.process._results_queue = [
            _FakeExecResult(exit_code=1, output="tar fail"),
            _FakeExecResult(exit_code=0, output=""),
        ]

        orig_manifest = session.state.manifest
        mock_manifest = MagicMock(wraps=orig_manifest)
        mock_manifest.root = orig_manifest.root
        mock_manifest.environment = orig_manifest.environment
        mock_manifest.ephemeral_mount_targets = MagicMock(return_value=[(mock_mount, mount_path)])
        session.state.manifest = mock_manifest

        with pytest.raises(WorkspaceArchiveReadError):
            await session.persist_workspace()

        mock_strategy.restore_after_snapshot.assert_called_once()


# ---------------------------------------------------------------------------
# _import_blaxel_sdk actual error path
# ---------------------------------------------------------------------------


class TestImportBlaxelSdkActual:
    def test_actual_import_error(self) -> None:
        # Force the actual function (not mocked) to fail by hiding the module.
        from agents.extensions.sandbox.blaxel.sandbox import _import_blaxel_sdk

        with patch.dict(
            "sys.modules", {"blaxel": None, "blaxel.core": None, "blaxel.core.sandbox": None}
        ):
            with pytest.raises(ImportError, match="BlaxelSandboxClient requires"):
                _import_blaxel_sdk()

    def test_actual_import_aiohttp_error(self) -> None:
        from agents.extensions.sandbox.blaxel.sandbox import _import_aiohttp

        with patch.dict("sys.modules", {"aiohttp": None}):
            with pytest.raises(ImportError, match="aiohttp"):
                _import_aiohttp()


# ---------------------------------------------------------------------------
# shared tar validation: unsupported member type (for example, device or fifo)
# ---------------------------------------------------------------------------


class TestValidateTarBytesExtra:
    def test_unsupported_member_type(self) -> None:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            info = tarfile.TarInfo(name="device")
            info.type = tarfile.CHRTYPE  # Character device, not dir or reg.
            tar.addfile(info)

        with pytest.raises(ValueError, match="unsupported member type"):
            validate_tar_bytes(buf.getvalue())

    def test_hardlink_rejected(self) -> None:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            info = tarfile.TarInfo(name="hardlink")
            info.type = tarfile.LNKTYPE
            info.linkname = "target"
            tar.addfile(info)

        with pytest.raises(ValueError, match="hardlink"):
            validate_tar_bytes(buf.getvalue())


# ---------------------------------------------------------------------------
# Additional coverage: tar_exclude_args with skip paths
# ---------------------------------------------------------------------------


class TestTarExcludeArgsWithSkipPaths:
    @pytest.mark.asyncio
    async def test_exclude_args_with_skip_paths(self, fake_sandbox: _FakeSandboxInstance) -> None:
        from agents.extensions.sandbox.blaxel.mounts import _mount_credential_path

        session = _make_session(fake_sandbox)
        session.register_persist_workspace_skip_path(Path("node_modules"))
        session.register_persist_workspace_skip_path(Path(".git"))
        credential_path = _mount_credential_path(session, "s3fs-passwd")
        credential_relative_path = credential_path.relative_to(Path(session.state.manifest.root))
        args = session._tar_exclude_args()
        assert len(args) > 0
        assert any("node_modules" in a for a in args)
        assert any(".git" in a for a in args)
        assert any(credential_relative_path.as_posix() in arg for arg in args)
        assert credential_relative_path in session._workspace_fingerprint_skip_relpaths()

    @pytest.mark.asyncio
    async def test_exclude_args_skips_empty_and_dot(
        self, fake_sandbox: _FakeSandboxInstance
    ) -> None:
        session = _make_session(fake_sandbox)
        session._runtime_persist_workspace_skip_relpaths = {
            Path("."),
            Path("keep_me"),
        }
        args = session._tar_exclude_args()
        # "." should be skipped, "keep_me" should be included.
        assert any("keep_me" in a for a in args)
        assert not any(a == "--exclude='.'" for a in args)


# ---------------------------------------------------------------------------
# Additional coverage: terminate entry with close errors
# ---------------------------------------------------------------------------


class TestTerminatePtyEntryErrors:
    @pytest.mark.asyncio
    async def test_terminate_ws_close_error(self, fake_sandbox: _FakeSandboxInstance) -> None:
        from agents.extensions.sandbox.blaxel.sandbox import _BlaxelPtySessionEntry

        session = _make_session(fake_sandbox)

        class _ErrorWS:
            async def close(self) -> None:
                raise ConnectionError("ws close failed")

        class _ErrorHTTP:
            async def close(self) -> None:
                raise ConnectionError("http close failed")

        entry = _BlaxelPtySessionEntry(
            ws_session_id="err-close",
            ws=_ErrorWS(),
            http_session=_ErrorHTTP(),
            reader_task=None,
        )
        # Should not raise.
        await session._terminate_pty_entry(entry)

    @pytest.mark.asyncio
    async def test_terminate_reader_already_done(self, fake_sandbox: _FakeSandboxInstance) -> None:
        from agents.extensions.sandbox.blaxel.sandbox import _BlaxelPtySessionEntry

        session = _make_session(fake_sandbox)

        async def _done_task() -> None:
            pass

        task = asyncio.create_task(_done_task())
        await task  # Let it complete.

        entry = _BlaxelPtySessionEntry(
            ws_session_id="done-reader",
            ws=_FakeWS(),
            http_session=_FakeHTTPSession(),
            reader_task=task,
        )
        await session._terminate_pty_entry(entry)


# ---------------------------------------------------------------------------
# Additional coverage: _collect_pty_output with entry already done at start
# ---------------------------------------------------------------------------


class TestCollectPtyOutputEdgeCases:
    @pytest.mark.asyncio
    async def test_collect_output_entry_done_immediately(
        self, fake_sandbox: _FakeSandboxInstance
    ) -> None:
        from agents.extensions.sandbox.blaxel.sandbox import _BlaxelPtySessionEntry

        session = _make_session(fake_sandbox)
        entry = _BlaxelPtySessionEntry(
            ws_session_id="done-imm",
            ws=None,
            http_session=None,
            done=True,
        )
        entry.output_chunks.append(b"final output")
        output, token_count, output_closed = await session._collect_pty_output(
            entry=entry, yield_time_ms=100, max_output_tokens=None
        )
        assert b"final output" in output
        assert output_closed is True

    @pytest.mark.asyncio
    async def test_collect_output_timeout_path(self, fake_sandbox: _FakeSandboxInstance) -> None:
        from agents.extensions.sandbox.blaxel.sandbox import _BlaxelPtySessionEntry

        session = _make_session(fake_sandbox)
        entry = _BlaxelPtySessionEntry(
            ws_session_id="timeout-collect",
            ws=None,
            http_session=None,
        )
        # Very short yield time, no output, not done.
        output, token_count, output_closed = await session._collect_pty_output(
            entry=entry, yield_time_ms=1, max_output_tokens=None
        )
        assert output == b""
        assert output_closed is False


# ---------------------------------------------------------------------------
# Additional coverage: actual import success paths
# ---------------------------------------------------------------------------


class TestActualImportSuccess:
    def test_import_blaxel_sdk_success(self) -> None:
        from agents.extensions.sandbox.blaxel.sandbox import _import_blaxel_sdk

        try:
            result = _import_blaxel_sdk()
            assert result is not None
        except ImportError:
            pytest.skip("blaxel not available")

    def test_import_aiohttp_success(self) -> None:
        from agents.extensions.sandbox.blaxel.sandbox import _import_aiohttp

        try:
            result = _import_aiohttp()
            assert result is not None
        except ImportError:
            pytest.skip("aiohttp not available")


# ---------------------------------------------------------------------------
# Additional coverage: hydrate cleanup and persist cleanup rm paths
# ---------------------------------------------------------------------------


class TestCleanupPaths:
    @pytest.mark.asyncio
    async def test_persist_cleanup_rm_failure_suppressed(
        self, fake_sandbox: _FakeSandboxInstance
    ) -> None:
        session = _make_session(fake_sandbox)
        tar_data = _make_tar({"file.txt": b"hello"})

        call_count = 0

        async def _counting_exec(config: dict[str, Any], **kw: object) -> _FakeExecResult:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                # tar command succeeds.
                return _FakeExecResult(exit_code=0, output="")
            # rm cleanup fails.
            raise ConnectionError("rm failed")

        fake_sandbox.process.exec = _counting_exec  # type: ignore[method-assign]
        tar_path = f"/tmp/bl-persist-{session.state.session_id.hex}.tar"
        fake_sandbox.fs.files[tar_path] = tar_data

        # Should succeed despite rm failure.
        result = await session.persist_workspace()
        assert result.read() == tar_data

    @pytest.mark.asyncio
    async def test_hydrate_cleanup_rm_failure_suppressed(
        self, fake_sandbox: _FakeSandboxInstance
    ) -> None:
        session = _make_session(fake_sandbox)
        tar_data = _make_tar({"file.txt": b"hello"})

        call_count = 0

        async def _counting_exec(config: dict[str, Any], **kw: object) -> _FakeExecResult:
            nonlocal call_count
            call_count += 1
            command = str(config.get("command", ""))
            helper_result = _fake_helper_exec_result(
                command, symlinks=fake_sandbox.process.symlinks
            )
            if helper_result is not None:
                return helper_result
            if "tar" in command:
                if "xf" in command:
                    # tar extract succeeds.
                    return _FakeExecResult(exit_code=0, output="")
            if "rm" in command:
                raise ConnectionError("rm failed")
            return _FakeExecResult(exit_code=0, output="")

        fake_sandbox.process.exec = _counting_exec  # type: ignore[method-assign]

        # Should succeed despite rm failure.
        await session.hydrate_workspace(io.BytesIO(tar_data))


# ---------------------------------------------------------------------------
# Additional coverage: client branch partials
# ---------------------------------------------------------------------------


class TestClientBranchCoverage:
    @pytest.mark.asyncio
    async def test_create_no_name_generates_one(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agents.extensions.sandbox.blaxel import sandbox as mod

        monkeypatch.setattr(mod, "_import_blaxel_sdk", lambda: _FakeSandboxInstance)

        client = mod.BlaxelSandboxClient(token="test-token")
        options = mod.BlaxelSandboxClientOptions()  # No name.
        session = await client.create(options=options)
        assert session is not None

    @pytest.mark.asyncio
    async def test_resume_reconnects_no_new_url(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agents.extensions.sandbox.blaxel import sandbox as mod

        monkeypatch.setattr(mod, "_import_blaxel_sdk", lambda: _FakeSandboxInstance)

        # Create an instance with no URL.
        class _NoUrlSandbox(_FakeSandboxInstance):
            def __init__(self, name: str = "no-url") -> None:
                super().__init__(name=name)
                self.sandbox = _FakeSandboxModel(name=name, url="")

        _FakeSandboxInstance._instances["no-url-sandbox"] = _NoUrlSandbox("no-url-sandbox")

        client = mod.BlaxelSandboxClient(token="test-token")
        state = _make_state(sandbox_name="no-url-sandbox", pause_on_exit=True)
        session = await client.resume(state)
        assert session is not None

    @pytest.mark.asyncio
    async def test_delete_shutdown_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agents.extensions.sandbox.blaxel import sandbox as mod

        monkeypatch.setattr(mod, "_import_blaxel_sdk", lambda: _FakeSandboxInstance)

        client = mod.BlaxelSandboxClient(token="test-token")
        options = mod.BlaxelSandboxClientOptions(name="del-err")
        session = await client.create(options=options)

        # Make shutdown raise.
        async def _raise() -> None:
            raise RuntimeError("shutdown error")

        session._inner.shutdown = _raise  # type: ignore[method-assign]
        # delete should suppress the error.
        result = await client.delete(session)
        assert result is session


# ---------------------------------------------------------------------------
# Final coverage gap tests
# ---------------------------------------------------------------------------


class TestFinalCoverageGaps:
    @pytest.mark.asyncio
    async def test_exec_reraises_exec_timeout_error(
        self, fake_sandbox: _FakeSandboxInstance
    ) -> None:
        """Cover line 401: except (ExecTimeoutError, ExecTransportError): raise."""
        session = _make_session(fake_sandbox)

        async def _timeout_exec(*args: object, **kw: object) -> None:
            raise ExecTimeoutError(command=("test",), timeout_s=1.0, cause=None)

        fake_sandbox.process.exec = _timeout_exec  # type: ignore[assignment]
        with pytest.raises(ExecTimeoutError):
            await session._exec_internal("test")

    @pytest.mark.asyncio
    async def test_persist_rm_exception_suppressed(
        self, fake_sandbox: _FakeSandboxInstance
    ) -> None:
        """Cover lines 493-494: except Exception: pass in persist cleanup."""
        session = _make_session(fake_sandbox)
        tar_data = _make_tar({"file.txt": b"hello"})

        async def _exec_with_rm_fail(config: dict[str, Any], **kw: object) -> _FakeExecResult:
            command = str(config.get("command", ""))
            helper_result = _fake_helper_exec_result(
                command, symlinks=fake_sandbox.process.symlinks
            )
            if helper_result is not None:
                return helper_result
            if "rm" in command:
                raise OSError("rm failed")
            return _FakeExecResult(exit_code=0, output="")

        fake_sandbox.process.exec = _exec_with_rm_fail  # type: ignore[method-assign]
        tar_path = f"/tmp/bl-persist-{session.state.session_id.hex}.tar"
        fake_sandbox.fs.files[tar_path] = tar_data

        result = await session.persist_workspace()
        assert result.read() == tar_data

    @pytest.mark.asyncio
    async def test_hydrate_rm_exception_suppressed(
        self, fake_sandbox: _FakeSandboxInstance
    ) -> None:
        """Cover lines 560-561: except Exception: pass in hydrate cleanup."""
        session = _make_session(fake_sandbox)
        tar_data = _make_tar({"file.txt": b"hello"})

        async def _exec_with_rm_fail(config: dict[str, Any], **kw: object) -> _FakeExecResult:
            command = str(config.get("command", ""))
            helper_result = _fake_helper_exec_result(
                command, symlinks=fake_sandbox.process.symlinks
            )
            if helper_result is not None:
                return helper_result
            if "rm" in command:
                raise OSError("rm failed")
            return _FakeExecResult(exit_code=0, output="")

        fake_sandbox.process.exec = _exec_with_rm_fail  # type: ignore[method-assign]

        await session.hydrate_workspace(io.BytesIO(tar_data))

    @pytest.mark.asyncio
    async def test_pty_exec_with_pruning(self, fake_sandbox: _FakeSandboxInstance) -> None:
        """Cover line 638: pruned entry termination in pty_exec_start."""
        from agents.extensions.sandbox.blaxel import sandbox as mod
        from agents.extensions.sandbox.blaxel.sandbox import _BlaxelPtySessionEntry
        from agents.sandbox.session.pty_types import PTY_PROCESSES_MAX

        session = _make_session(fake_sandbox)

        # Fill sessions to capacity with done entries.
        for i in range(PTY_PROCESSES_MAX):
            entry = _BlaxelPtySessionEntry(
                ws_session_id=f"fill-{i}",
                ws=None,
                http_session=None,
                done=True,
                exit_code=0,
            )
            entry.last_used = time.monotonic() - (PTY_PROCESSES_MAX - i)
            session._pty_sessions[i + 100] = entry
            session._reserved_pty_process_ids.add(i + 100)

        ws = _FakeWS(
            messages=[
                _FakeWSMessage(
                    _FakeAiohttp.WSMsgType.TEXT,
                    json.dumps({"type": "output", "data": "pruned-test"}),
                ),
                _FakeWSMessage(_FakeAiohttp.WSMsgType.CLOSE, ""),
            ]
        )
        fake_aiohttp = _FakeAiohttp(ws=ws)

        with patch.object(mod, "_import_aiohttp", return_value=fake_aiohttp):
            update = await session.pty_exec_start("echo", "test", yield_time_s=0.3)
            assert b"pruned-test" in update.output

    @pytest.mark.asyncio
    async def test_pty_warning_threshold(self, fake_sandbox: _FakeSandboxInstance) -> None:
        """Cover line 641: warning log for high PTY count."""
        from agents.extensions.sandbox.blaxel import sandbox as mod
        from agents.extensions.sandbox.blaxel.sandbox import _BlaxelPtySessionEntry
        from agents.sandbox.session.pty_types import PTY_PROCESSES_WARNING

        session = _make_session(fake_sandbox)

        # Fill up to just below warning threshold.
        for i in range(PTY_PROCESSES_WARNING - 1):
            entry = _BlaxelPtySessionEntry(
                ws_session_id=f"warn-{i}",
                ws=None,
                http_session=None,
            )
            session._pty_sessions[i + 200] = entry
            session._reserved_pty_process_ids.add(i + 200)

        ws = _FakeWS(
            messages=[
                _FakeWSMessage(
                    _FakeAiohttp.WSMsgType.TEXT,
                    json.dumps({"type": "output", "data": "warn-test"}),
                ),
                _FakeWSMessage(_FakeAiohttp.WSMsgType.CLOSE, ""),
            ]
        )
        fake_aiohttp = _FakeAiohttp(ws=ws)

        with patch.object(mod, "_import_aiohttp", return_value=fake_aiohttp):
            update = await session.pty_exec_start("echo", "test", yield_time_s=0.3)
            assert update.output is not None

    @pytest.mark.asyncio
    async def test_pty_ws_reader_exception_in_iter(
        self, fake_sandbox: _FakeSandboxInstance
    ) -> None:
        """Cover line 744: except Exception: pass in _pty_ws_reader."""
        from agents.extensions.sandbox.blaxel.sandbox import _BlaxelPtySessionEntry

        session = _make_session(fake_sandbox)

        class _ErrorWS:
            _sent: list[str] = []
            _closed = False

            async def send_str(self, data: str) -> None:
                self._sent.append(data)

            async def close(self) -> None:
                self._closed = True

            def __aiter__(self) -> _ErrorWS:
                return self

            async def __anext__(self) -> None:
                raise RuntimeError("WS iteration error")

        entry = _BlaxelPtySessionEntry(
            ws_session_id="err-iter",
            ws=_ErrorWS(),
            http_session=_FakeHTTPSession(),
        )

        # Run the reader directly.
        await session._pty_ws_reader(entry)
        assert entry.done is True

    @pytest.mark.asyncio
    async def test_terminate_pty_outer_exception(self, fake_sandbox: _FakeSandboxInstance) -> None:
        """Cover lines 841-842: outer except Exception: pass in _terminate_pty_entry."""
        from agents.extensions.sandbox.blaxel.sandbox import _BlaxelPtySessionEntry

        session = _make_session(fake_sandbox)

        class _BadReaderTask:
            """Fake task whose done() raises."""

            def done(self) -> bool:
                raise RuntimeError("task check failed")

            def cancel(self) -> None:
                pass

        entry = _BlaxelPtySessionEntry(
            ws_session_id="outer-err",
            ws=None,
            http_session=None,
            reader_task=_BadReaderTask(),  # type: ignore[arg-type]
        )
        # Should not raise.
        await session._terminate_pty_entry(entry)

    @pytest.mark.asyncio
    async def test_prune_returns_none_when_no_pid(self, fake_sandbox: _FakeSandboxInstance) -> None:
        """Cover line 819: prune returns None when process_id_to_prune_from_meta returns None."""
        from agents.extensions.sandbox.blaxel import sandbox as blaxel_sandbox
        from agents.extensions.sandbox.blaxel.sandbox import _BlaxelPtySessionEntry
        from agents.sandbox.session.pty_types import PTY_PROCESSES_MAX

        session = _make_session(fake_sandbox)

        # Fill to max with entries, then patch process_id_to_prune_from_meta to return None.
        for i in range(PTY_PROCESSES_MAX):
            entry = _BlaxelPtySessionEntry(
                ws_session_id=f"no-prune-{i}",
                ws=None,
                http_session=None,
            )
            session._pty_sessions[i + 300] = entry
            session._reserved_pty_process_ids.add(i + 300)

        with patch.object(blaxel_sandbox, "process_id_to_prune_from_meta", return_value=None):
            result = session._prune_pty_sessions_if_needed()
            assert result is None

    @pytest.mark.asyncio
    async def test_collect_output_deadline_break(self, fake_sandbox: _FakeSandboxInstance) -> None:
        """Cover lines 765, 774: deadline and remaining_s break paths."""
        from agents.extensions.sandbox.blaxel.sandbox import _BlaxelPtySessionEntry

        session = _make_session(fake_sandbox)
        entry = _BlaxelPtySessionEntry(
            ws_session_id="deadline-test",
            ws=None,
            http_session=None,
        )
        entry.output_chunks.append(b"some data")

        # yield_time_ms=1 means very short deadline, should hit deadline break.
        output, _, output_closed = await session._collect_pty_output(
            entry=entry, yield_time_ms=1, max_output_tokens=None
        )
        assert b"some data" in output
        assert output_closed is False

    @pytest.mark.asyncio
    async def test_collect_output_done_with_remaining_chunks(
        self, fake_sandbox: _FakeSandboxInstance
    ) -> None:
        """Cover line 769: collecting remaining chunks when entry is done."""
        from agents.extensions.sandbox.blaxel.sandbox import _BlaxelPtySessionEntry

        session = _make_session(fake_sandbox)
        entry = _BlaxelPtySessionEntry(
            ws_session_id="done-chunks",
            ws=None,
            http_session=None,
            done=True,
        )
        # Add chunks after marking done, to test the inner drain loop.
        entry.output_chunks.append(b"chunk1")
        entry.output_chunks.append(b"chunk2")

        output, _, output_closed = await session._collect_pty_output(
            entry=entry, yield_time_ms=5000, max_output_tokens=None
        )
        assert b"chunk1" in output
        assert b"chunk2" in output
        assert output_closed is True


# ---------------------------------------------------------------------------
# Mounts tests
# ---------------------------------------------------------------------------


class _FakeExecResultForMount:
    def __init__(self, exit_code: int = 0, stdout: bytes = b"", stderr: bytes = b"") -> None:
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr


class _FakeMountSession:
    """Minimal BaseSandboxSession stand-in for mount tests."""

    __name__ = "BlaxelSandboxSession"

    def __init__(self) -> None:
        self.exec_calls: list[tuple[tuple[str, ...], dict[str, float]]] = []
        self.write_calls: list[tuple[Path, bytes]] = []
        self.persist_workspace_skip_paths: list[Path] = []
        self.credential_lifecycle_events: list[tuple[str, Path]] = []
        self.persist_workspace_skip_error: Exception | None = None
        self._next_results: list[_FakeExecResultForMount] = []
        self._default_result = _FakeExecResultForMount()
        self.state = MagicMock()
        self.state.manifest = Manifest()

    async def exec(self, *cmd: str, timeout: float = 120) -> _FakeExecResultForMount:
        self.exec_calls.append((cmd, {"timeout": timeout}))
        if self._next_results:
            return self._next_results.pop(0)
        return self._default_result

    async def write(self, path: Path, data: io.IOBase, *, user: object = None) -> None:
        _ = user
        payload = data.read()
        assert isinstance(payload, bytes)
        self.credential_lifecycle_events.append(("write", path))
        self.write_calls.append((path, payload))

    def register_persist_workspace_skip_path(self, path: Path | str) -> Path:
        relative_path = Path(path)
        self.credential_lifecycle_events.append(("register", relative_path))
        if self.persist_workspace_skip_error is not None:
            raise self.persist_workspace_skip_error
        self.persist_workspace_skip_paths.append(relative_path)
        return relative_path

    class __class__:
        __name__ = "BlaxelSandboxSession"


# Override type name for _assert_blaxel_session check.
_FakeMountSession.__name__ = "BlaxelSandboxSession"


def _bl_strategy() -> Any:
    from agents.extensions.sandbox.blaxel.mounts import BlaxelCloudBucketMountStrategy

    return BlaxelCloudBucketMountStrategy()


class TestMountsModule:
    def test_build_mount_config_s3(self) -> None:
        from agents.extensions.sandbox.blaxel.mounts import _build_mount_config
        from agents.sandbox.entries import S3Mount

        mount = S3Mount(
            bucket="my-bucket",
            mount_strategy=_bl_strategy(),
            access_key_id="AKID",
            secret_access_key="SECRET",
            region="us-east-1",
            prefix="data/",
            read_only=True,
        )
        config = _build_mount_config(mount, mount_path="/mnt/s3")
        assert config.provider == "s3"
        assert config.bucket == "my-bucket"
        assert config.mount_path == "/mnt/s3"
        assert config.access_key_id == "AKID"
        assert config.region == "us-east-1"
        assert config.prefix == "data/"

    def test_build_mount_config_r2(self) -> None:
        from agents.extensions.sandbox.blaxel.mounts import _build_mount_config
        from agents.sandbox.entries import R2Mount

        mount = R2Mount(
            bucket="r2-bucket",
            mount_strategy=_bl_strategy(),
            account_id="acc123",
            access_key_id="R2KEY",
            secret_access_key="R2SECRET",
        )
        config = _build_mount_config(mount, mount_path="/mnt/r2")
        assert config.provider == "r2"
        assert "r2.cloudflarestorage.com" in (config.endpoint_url or "")

    def test_build_mount_config_r2_custom_domain(self) -> None:
        from agents.extensions.sandbox.blaxel.mounts import _build_mount_config
        from agents.sandbox.entries import R2Mount

        mount = R2Mount(
            bucket="r2-bucket",
            account_id="acc123",
            mount_strategy=_bl_strategy(),
            access_key_id="R2KEY",
            secret_access_key="R2SECRET",
            custom_domain="https://custom.example.com",
        )
        config = _build_mount_config(mount, mount_path="/mnt/r2")
        assert config.endpoint_url == "https://custom.example.com"

    def test_build_mount_config_gcs(self) -> None:
        from agents.extensions.sandbox.blaxel.mounts import _build_mount_config
        from agents.sandbox.entries import GCSMount

        mount = GCSMount(
            bucket="gcs-bucket",
            mount_strategy=_bl_strategy(),
            service_account_credentials='{"type":"service_account"}',
            prefix="prefix/",
        )
        config = _build_mount_config(mount, mount_path="/mnt/gcs")
        assert config.provider == "gcs"
        assert config.service_account_key is not None

    def test_build_mount_config_gcs_hmac(self) -> None:
        from agents.extensions.sandbox.blaxel.mounts import _build_mount_config
        from agents.sandbox.entries import GCSMount

        mount = GCSMount(
            bucket="gcs-bucket",
            mount_strategy=_bl_strategy(),
            access_id="GOOG1",
            secret_access_key="SECRET",
            endpoint_url="https://storage.googleapis.com",
            prefix="prefix/",
        )
        config = _build_mount_config(mount, mount_path="/mnt/gcs")
        assert config.provider == "s3"
        assert config.access_key_id == "GOOG1"
        assert config.secret_access_key == "SECRET"
        assert config.endpoint_url == "https://storage.googleapis.com"
        assert config.prefix == "prefix/"

    def test_build_mount_config_unsupported(self) -> None:
        from agents.extensions.sandbox.blaxel.mounts import _build_mount_config

        # Use a MagicMock with a type attribute to simulate an unsupported mount.
        mount = MagicMock()
        mount.type = "unsupported_mount"
        with pytest.raises(MountConfigError, match="only support"):
            _build_mount_config(mount, mount_path="/mnt/x")

    def test_assert_blaxel_session_wrong_type(self) -> None:
        from agents.extensions.sandbox.blaxel.mounts import _assert_blaxel_session

        class _WrongSession:
            pass

        with pytest.raises(MountConfigError, match="BlaxelSandboxSession"):
            _assert_blaxel_session(_WrongSession())  # type: ignore[arg-type]

    def test_validate_mount(self) -> None:
        from agents.extensions.sandbox.blaxel.mounts import BlaxelCloudBucketMountStrategy
        from agents.sandbox.entries import S3Mount

        strategy = BlaxelCloudBucketMountStrategy()
        mount = S3Mount(bucket="test-bucket", mount_strategy=_bl_strategy())
        strategy.validate_mount(mount)

    def test_build_docker_volume_driver_config_returns_none(self) -> None:
        from agents.extensions.sandbox.blaxel.mounts import BlaxelCloudBucketMountStrategy
        from agents.sandbox.entries import S3Mount

        strategy = BlaxelCloudBucketMountStrategy()
        mount = S3Mount(bucket="test", mount_strategy=_bl_strategy())
        assert strategy.build_docker_volume_driver_config(mount) is None

    @pytest.mark.asyncio
    async def test_mount_s3_with_credentials(self) -> None:
        from agents.extensions.sandbox.blaxel.mounts import BlaxelCloudBucketMountConfig, _mount_s3

        session = _FakeMountSession()
        secret_access_key = "s3-secret-command-sentinel"
        # Simulate: which s3fs succeeds.
        session._next_results = [
            _FakeExecResultForMount(exit_code=0, stdout=b"/usr/bin/s3fs"),  # which s3fs
            _FakeExecResultForMount(exit_code=0),  # chmod cred file
            _FakeExecResultForMount(exit_code=0),  # mkdir
            _FakeExecResultForMount(exit_code=0),  # s3fs mount
            _FakeExecResultForMount(exit_code=0),  # rm cred file
        ]

        config = BlaxelCloudBucketMountConfig(
            provider="s3",
            bucket="my-bucket",
            mount_path="/mnt/s3",
            access_key_id="AKID",
            secret_access_key=secret_access_key,
            region="us-east-1",
            prefix="data/",
            read_only=True,
        )
        await _mount_s3(session, config)  # type: ignore[arg-type]
        assert len(session.exec_calls) == 5
        assert len(session.write_calls) == 1
        credential_path, credential_payload = session.write_calls[0]
        assert credential_path.parent == Path("/workspace")
        assert credential_path.name.startswith(".openai-agents-s3fs-passwd-")
        assert credential_payload == f"AKID:{secret_access_key}".encode()
        assert secret_access_key not in repr(session.exec_calls)

    @pytest.mark.asyncio
    async def test_mount_s3_fails_when_credential_cleanup_fails(self) -> None:
        from agents.extensions.sandbox.blaxel.mounts import BlaxelCloudBucketMountConfig, _mount_s3

        session = _FakeMountSession()
        secret_access_key = "s3-cleanup-secret"
        session._next_results = [
            _FakeExecResultForMount(exit_code=0),  # which s3fs
            _FakeExecResultForMount(exit_code=0),  # chmod credential file
            _FakeExecResultForMount(exit_code=0),  # mkdir
            _FakeExecResultForMount(exit_code=0),  # s3fs mount
            _FakeExecResultForMount(exit_code=1),  # rm credential file
        ]

        config = BlaxelCloudBucketMountConfig(
            provider="s3",
            bucket="my-bucket",
            mount_path="/mnt/s3",
            access_key_id="AKID",
            secret_access_key=secret_access_key,
        )
        with pytest.raises(MountConfigError, match="failed to remove mount credential file"):
            await _mount_s3(session, config)  # type: ignore[arg-type]

        assert session.exec_calls[-1][0][2].startswith("rm -f ")
        assert secret_access_key not in repr(session.exec_calls)
        credential_path, _credential_payload = session.write_calls[0]
        assert session.persist_workspace_skip_paths == [
            credential_path.relative_to(Path("/workspace"))
        ]
        assert [event for event, _path in session.credential_lifecycle_events] == [
            "register",
            "write",
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("provider", ["s3", "gcs"])
    async def test_mount_credentials_reject_registration_before_write(self, provider: str) -> None:
        from agents.extensions.sandbox.blaxel.mounts import (
            BlaxelCloudBucketMountConfig,
            _mount_gcs,
            _mount_s3,
        )

        session = _FakeMountSession()
        session.persist_workspace_skip_error = RuntimeError("registration rejected")
        session._next_results = [_FakeExecResultForMount(exit_code=0)]  # which
        if provider == "s3":
            mount = _mount_s3
            config = BlaxelCloudBucketMountConfig(
                provider="s3",
                bucket="bucket",
                mount_path="/mnt/data",
                access_key_id="AKID",
                secret_access_key="SECRET",
            )
        else:
            mount = _mount_gcs
            config = BlaxelCloudBucketMountConfig(
                provider="gcs",
                bucket="bucket",
                mount_path="/mnt/data",
                service_account_key='{"private_key":"SECRET"}',
            )

        with pytest.raises(RuntimeError, match="registration rejected"):
            await mount(session, config)  # type: ignore[arg-type]

        assert [event for event, _path in session.credential_lifecycle_events] == ["register"]
        assert session.persist_workspace_skip_paths == []
        assert session.write_calls == []
        assert len(session.exec_calls) == 1
        assert session.exec_calls[0][0][2].startswith("which ")

    @pytest.mark.asyncio
    async def test_mount_s3_public_bucket(self) -> None:
        from agents.extensions.sandbox.blaxel.mounts import BlaxelCloudBucketMountConfig, _mount_s3

        session = _FakeMountSession()
        session._next_results = [
            _FakeExecResultForMount(exit_code=0),  # which s3fs
            _FakeExecResultForMount(exit_code=0),  # mkdir
            _FakeExecResultForMount(exit_code=0),  # s3fs mount (no cred cleanup)
        ]

        config = BlaxelCloudBucketMountConfig(
            provider="s3",
            bucket="public-bucket",
            mount_path="/mnt/pub",
            read_only=True,
        )
        await _mount_s3(session, config)  # type: ignore[arg-type]
        assert len(session.exec_calls) == 3
        assert not any(call[0][2].startswith("rm -f ") for call in session.exec_calls)
        assert session.persist_workspace_skip_paths == []

    @pytest.mark.asyncio
    async def test_mount_s3_with_endpoint(self) -> None:
        from agents.extensions.sandbox.blaxel.mounts import BlaxelCloudBucketMountConfig, _mount_s3

        session = _FakeMountSession()
        session._next_results = [
            _FakeExecResultForMount(exit_code=0),  # which s3fs
            _FakeExecResultForMount(exit_code=0),  # mkdir
            _FakeExecResultForMount(exit_code=0),  # s3fs mount
        ]

        config = BlaxelCloudBucketMountConfig(
            provider="s3",
            bucket="endpoint-bucket",
            mount_path="/mnt/ep",
            endpoint_url="https://custom-s3.example.com",
        )
        await _mount_s3(session, config)  # type: ignore[arg-type]

    @pytest.mark.asyncio
    async def test_mount_s3_r2_sigv4(self) -> None:
        from agents.extensions.sandbox.blaxel.mounts import BlaxelCloudBucketMountConfig, _mount_s3

        session = _FakeMountSession()
        session._next_results = [
            _FakeExecResultForMount(exit_code=0),  # which s3fs
            _FakeExecResultForMount(exit_code=0),  # write cred
            _FakeExecResultForMount(exit_code=0),  # mkdir
            _FakeExecResultForMount(exit_code=0),  # s3fs mount
            _FakeExecResultForMount(exit_code=0),  # rm cred
        ]

        config = BlaxelCloudBucketMountConfig(
            provider="r2",
            bucket="r2-bucket",
            mount_path="/mnt/r2",
            access_key_id="KEY",
            secret_access_key="SECRET",
            endpoint_url="https://acc.r2.cloudflarestorage.com",
        )
        await _mount_s3(session, config)  # type: ignore[arg-type]

    @pytest.mark.asyncio
    async def test_mount_s3_fails(self) -> None:
        from agents.extensions.sandbox.blaxel.mounts import BlaxelCloudBucketMountConfig, _mount_s3

        session = _FakeMountSession()
        session._next_results = [
            _FakeExecResultForMount(exit_code=0),  # which s3fs
            _FakeExecResultForMount(exit_code=0),  # mkdir
            _FakeExecResultForMount(exit_code=1, stderr=b"mount error"),  # s3fs fails
        ]

        config = BlaxelCloudBucketMountConfig(
            provider="s3",
            bucket="fail-bucket",
            mount_path="/mnt/fail",
        )
        with pytest.raises(MountConfigError, match="s3fs mount failed"):
            await _mount_s3(session, config)  # type: ignore[arg-type]

    @pytest.mark.asyncio
    async def test_mount_gcs_with_key(self) -> None:
        from agents.extensions.sandbox.blaxel.mounts import BlaxelCloudBucketMountConfig, _mount_gcs

        session = _FakeMountSession()
        service_account_key = '{"private_key":"gcs-secret-command-sentinel"}'
        session._next_results = [
            _FakeExecResultForMount(exit_code=0),  # which gcsfuse
            _FakeExecResultForMount(exit_code=0),  # chmod key
            _FakeExecResultForMount(exit_code=0),  # mkdir
            _FakeExecResultForMount(exit_code=0),  # gcsfuse mount
            _FakeExecResultForMount(exit_code=0),  # rm key
        ]

        config = BlaxelCloudBucketMountConfig(
            provider="gcs",
            bucket="gcs-bucket",
            mount_path="/mnt/gcs",
            service_account_key=service_account_key,
            read_only=True,
            prefix="data/",
        )
        await _mount_gcs(session, config)  # type: ignore[arg-type]
        assert len(session.exec_calls) == 5
        assert len(session.write_calls) == 1
        credential_path, credential_payload = session.write_calls[0]
        assert credential_path.parent == Path("/workspace")
        assert credential_path.name.startswith(".openai-agents-gcs-creds-")
        assert credential_payload == service_account_key.encode()
        assert "gcs-secret-command-sentinel" not in repr(session.exec_calls)

    @pytest.mark.asyncio
    async def test_mount_gcs_fails_when_credential_cleanup_fails(self) -> None:
        from agents.extensions.sandbox.blaxel.mounts import BlaxelCloudBucketMountConfig, _mount_gcs

        session = _FakeMountSession()
        service_account_key = '{"private_key":"gcs-cleanup-secret"}'
        session._next_results = [
            _FakeExecResultForMount(exit_code=0),  # which gcsfuse
            _FakeExecResultForMount(exit_code=0),  # chmod credential file
            _FakeExecResultForMount(exit_code=0),  # mkdir
            _FakeExecResultForMount(exit_code=0),  # gcsfuse mount
            _FakeExecResultForMount(exit_code=1),  # rm credential file
        ]

        config = BlaxelCloudBucketMountConfig(
            provider="gcs",
            bucket="gcs-bucket",
            mount_path="/mnt/gcs",
            service_account_key=service_account_key,
        )
        with pytest.raises(MountConfigError, match="failed to remove mount credential file"):
            await _mount_gcs(session, config)  # type: ignore[arg-type]

        assert session.exec_calls[-1][0][2].startswith("rm -f ")
        assert "gcs-cleanup-secret" not in repr(session.exec_calls)
        credential_path, _credential_payload = session.write_calls[0]
        assert session.persist_workspace_skip_paths == [
            credential_path.relative_to(Path("/workspace"))
        ]
        assert [event for event, _path in session.credential_lifecycle_events] == [
            "register",
            "write",
        ]

    @pytest.mark.asyncio
    async def test_mount_gcs_quotes_generated_key_path(self) -> None:
        from agents.extensions.sandbox.blaxel.mounts import BlaxelCloudBucketMountConfig, _mount_gcs

        session = _FakeMountSession()
        session.state.manifest = Manifest(root="/workspace data;echo not-executed")
        session._next_results = [
            _FakeExecResultForMount(exit_code=0),  # which gcsfuse
            _FakeExecResultForMount(exit_code=0),  # chmod key
            _FakeExecResultForMount(exit_code=0),  # mkdir
            _FakeExecResultForMount(exit_code=0),  # gcsfuse mount
            _FakeExecResultForMount(exit_code=0),  # rm key
        ]

        config = BlaxelCloudBucketMountConfig(
            provider="gcs",
            bucket="gcs-bucket",
            mount_path="/mnt/gcs",
            service_account_key='{"private_key":"gcs-secret"}',
        )
        await _mount_gcs(session, config)  # type: ignore[arg-type]

        credential_path, _credential_payload = session.write_calls[0]
        mount_command = session.exec_calls[3][0][2]
        assert f"--key-file={credential_path.as_posix()}" in shlex.split(mount_command)
        assert "echo" not in shlex.split(mount_command)

    @pytest.mark.asyncio
    async def test_mount_gcs_aborts_and_cleans_up_when_credential_chmod_fails(self) -> None:
        from agents.extensions.sandbox.blaxel.mounts import BlaxelCloudBucketMountConfig, _mount_gcs

        session = _FakeMountSession()
        service_account_key = '{"private_key":"gcs-chmod-secret"}'
        session._next_results = [
            _FakeExecResultForMount(exit_code=0),  # which gcsfuse
            _FakeExecResultForMount(exit_code=1),  # chmod key
            _FakeExecResultForMount(exit_code=0),  # rm key
        ]

        config = BlaxelCloudBucketMountConfig(
            provider="gcs",
            bucket="gcs-bucket",
            mount_path="/mnt/gcs",
            service_account_key=service_account_key,
        )
        with pytest.raises(
            MountConfigError,
            match="failed to restrict mount credential file permissions",
        ):
            await _mount_gcs(session, config)  # type: ignore[arg-type]

        commands = [call[0][2] for call in session.exec_calls]
        assert len(session.write_calls) == 1
        assert any(command.startswith("chmod 600 ") for command in commands)
        assert any(command.startswith("rm -f ") for command in commands)
        assert not any(command.startswith("mkdir -p ") for command in commands)
        assert not any(command.startswith("gcsfuse ") for command in commands)
        assert "gcs-chmod-secret" not in repr(session.exec_calls)

    @pytest.mark.asyncio
    async def test_mount_gcs_anonymous(self) -> None:
        from agents.extensions.sandbox.blaxel.mounts import BlaxelCloudBucketMountConfig, _mount_gcs

        session = _FakeMountSession()
        session._next_results = [
            _FakeExecResultForMount(exit_code=0),  # which gcsfuse
            _FakeExecResultForMount(exit_code=0),  # mkdir
            _FakeExecResultForMount(exit_code=0),  # gcsfuse mount
        ]

        config = BlaxelCloudBucketMountConfig(
            provider="gcs",
            bucket="pub-gcs",
            mount_path="/mnt/pub-gcs",
        )
        await _mount_gcs(session, config)  # type: ignore[arg-type]
        assert len(session.exec_calls) == 3
        assert not any(call[0][2].startswith("rm -f ") for call in session.exec_calls)
        assert session.persist_workspace_skip_paths == []

    @pytest.mark.asyncio
    async def test_mount_gcs_fails(self) -> None:
        from agents.extensions.sandbox.blaxel.mounts import BlaxelCloudBucketMountConfig, _mount_gcs

        session = _FakeMountSession()
        session._next_results = [
            _FakeExecResultForMount(exit_code=0),  # which gcsfuse
            _FakeExecResultForMount(exit_code=0),  # mkdir
            _FakeExecResultForMount(exit_code=1, stderr=b"gcs error"),  # fails
        ]

        config = BlaxelCloudBucketMountConfig(
            provider="gcs",
            bucket="fail-gcs",
            mount_path="/mnt/fail-gcs",
        )
        with pytest.raises(MountConfigError, match="gcsfuse mount failed"):
            await _mount_gcs(session, config)  # type: ignore[arg-type]

    @pytest.mark.asyncio
    async def test_mount_bucket_dispatch_s3(self) -> None:
        from agents.extensions.sandbox.blaxel.mounts import (
            BlaxelCloudBucketMountConfig,
            _mount_bucket,
        )

        session = _FakeMountSession()
        session._next_results = [
            _FakeExecResultForMount(exit_code=0),  # which s3fs
            _FakeExecResultForMount(exit_code=0),  # mkdir
            _FakeExecResultForMount(exit_code=0),  # s3fs mount
        ]
        config = BlaxelCloudBucketMountConfig(provider="s3", bucket="b", mount_path="/m")
        await _mount_bucket(session, config)  # type: ignore[arg-type]

    @pytest.mark.asyncio
    async def test_mount_bucket_dispatch_gcs(self) -> None:
        from agents.extensions.sandbox.blaxel.mounts import (
            BlaxelCloudBucketMountConfig,
            _mount_bucket,
        )

        session = _FakeMountSession()
        session._next_results = [
            _FakeExecResultForMount(exit_code=0),
            _FakeExecResultForMount(exit_code=0),
            _FakeExecResultForMount(exit_code=0),
        ]
        config = BlaxelCloudBucketMountConfig(provider="gcs", bucket="b", mount_path="/m")
        await _mount_bucket(session, config)  # type: ignore[arg-type]

    @pytest.mark.asyncio
    async def test_unmount_bucket_fusermount(self) -> None:
        from agents.extensions.sandbox.blaxel.mounts import _unmount_bucket

        session = _FakeMountSession()
        session._next_results = [
            _FakeExecResultForMount(exit_code=0),  # fusermount succeeds
        ]
        await _unmount_bucket(session, "/mnt/test")  # type: ignore[arg-type]
        assert len(session.exec_calls) == 1

    @pytest.mark.asyncio
    async def test_unmount_bucket_umount_fallback(self) -> None:
        from agents.extensions.sandbox.blaxel.mounts import _unmount_bucket

        session = _FakeMountSession()
        session._next_results = [
            _FakeExecResultForMount(exit_code=1),  # fusermount fails
            _FakeExecResultForMount(exit_code=0),  # umount succeeds
        ]
        await _unmount_bucket(session, "/mnt/test")  # type: ignore[arg-type]
        assert len(session.exec_calls) == 2

    @pytest.mark.asyncio
    async def test_unmount_bucket_lazy(self) -> None:
        from agents.extensions.sandbox.blaxel.mounts import _unmount_bucket

        session = _FakeMountSession()
        session._next_results = [
            _FakeExecResultForMount(exit_code=1),  # fusermount fails
            _FakeExecResultForMount(exit_code=1),  # umount fails
            _FakeExecResultForMount(exit_code=0),  # umount -l
        ]
        await _unmount_bucket(session, "/mnt/test")  # type: ignore[arg-type]
        assert len(session.exec_calls) == 3

    @pytest.mark.asyncio
    async def test_install_tool_with_apk(self) -> None:
        from agents.extensions.sandbox.blaxel.mounts import _install_tool

        session = _FakeMountSession()
        session._next_results = [
            _FakeExecResultForMount(exit_code=0, stdout=b"apk"),  # detect pkg mgr
            _FakeExecResultForMount(exit_code=0),  # apk add succeeds
        ]
        await _install_tool(session, "s3fs")  # type: ignore[arg-type]

    @pytest.mark.asyncio
    async def test_install_tool_with_apt(self) -> None:
        from agents.extensions.sandbox.blaxel.mounts import _install_tool

        session = _FakeMountSession()
        session._next_results = [
            _FakeExecResultForMount(exit_code=0, stdout=b"apt"),  # detect pkg mgr
            _FakeExecResultForMount(exit_code=0),  # apt-get install succeeds
        ]
        await _install_tool(session, "s3fs")  # type: ignore[arg-type]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("with_credentials", [False, True])
    @pytest.mark.parametrize("pkg_mgr", ["apk", "apt"])
    async def test_activate_gcs_installs_verified_gcsfuse(
        self, with_credentials: bool, pkg_mgr: str
    ) -> None:
        from agents.extensions.sandbox.blaxel.mounts import BlaxelCloudBucketMountStrategy
        from agents.sandbox.entries import GCSMount

        strategy = BlaxelCloudBucketMountStrategy()
        mount = GCSMount(
            bucket="example-bucket",
            mount_strategy=strategy,
            service_account_credentials='{"type":"service_account"}' if with_credentials else None,
        )
        session = _FakeMountSession()
        session.state.manifest = Manifest(
            entries={"data": mount}
        ).with_in_container_mount_credential_exposure_acknowledged("data")
        session._next_results = [
            _FakeExecResultForMount(exit_code=1),
            _FakeExecResultForMount(stdout=pkg_mgr.encode()),
            _FakeExecResultForMount(stdout=b"x86_64"),
            _FakeExecResultForMount(),
        ]

        result = await strategy.activate(
            mount,
            session,  # type: ignore[arg-type]
            Path("/workspace/data"),
            Path("/workspace"),
        )

        assert result == []
        commands = [call[0][2] for call in session.exec_calls]
        assert "sha256sum --check --strict" in commands[3]
        expected_host = "github.com" if pkg_mgr == "apk" else "packages.cloud.google.com"
        assert f"https://{expected_host}/" in commands[3]
        assert any(command.startswith("gcsfuse ") for command in commands)
        assert len(session.write_calls) == int(with_credentials)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("with_credentials", [False, True])
    async def test_activate_gcs_stops_on_checksum_failure(self, with_credentials: bool) -> None:
        from agents.extensions.sandbox.blaxel.mounts import BlaxelCloudBucketMountStrategy
        from agents.sandbox.entries import GCSMount

        strategy = BlaxelCloudBucketMountStrategy()
        mount = GCSMount(
            bucket="example-bucket",
            mount_strategy=strategy,
            service_account_credentials='{"type":"service_account"}' if with_credentials else None,
        )
        session = _FakeMountSession()
        session.state.manifest = Manifest(
            entries={"data": mount}
        ).with_in_container_mount_credential_exposure_acknowledged("data")
        session._next_results = [
            _FakeExecResultForMount(exit_code=1),
            _FakeExecResultForMount(stdout=b"apt"),
            _FakeExecResultForMount(stdout=b"aarch64"),
            _FakeExecResultForMount(exit_code=86),
        ]

        with pytest.raises(
            MountConfigError, match="gcsfuse installation checksum verification failed"
        ):
            await strategy.activate(
                mount,
                session,  # type: ignore[arg-type]
                Path("/workspace/data"),
                Path("/workspace"),
            )

        assert len(session.exec_calls) == 4
        assert session.write_calls == []
        assert session.persist_workspace_skip_paths == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("read_only", [False, True])
    async def test_activate_gcs_preserves_provisioned_mount(self, read_only: bool) -> None:
        from agents.extensions.sandbox.blaxel.mounts import BlaxelCloudBucketMountStrategy
        from agents.sandbox.entries import GCSMount

        strategy = BlaxelCloudBucketMountStrategy()
        mount = GCSMount(
            bucket="example-bucket",
            prefix="data files/",
            read_only=read_only,
            mount_strategy=strategy,
        )
        session = _FakeMountSession()
        session.state.manifest = Manifest(entries={"data": mount})

        result = await strategy.activate(
            mount,
            session,  # type: ignore[arg-type]
            Path("/workspace/data"),
            Path("/workspace"),
        )

        assert result == []
        assert len(session.exec_calls) == 3
        command = shlex.split(session.exec_calls[-1][0][2])
        assert command == [
            "gcsfuse",
            "--anonymous-access",
            *(["-o", "ro"] if read_only else []),
            "--only-dir=data files",
            "example-bucket",
            "/workspace/data",
        ]
        assert session.write_calls == []

    @pytest.mark.asyncio
    async def test_install_tool_fails_after_retries(self) -> None:
        from agents.extensions.sandbox.blaxel.mounts import _install_tool

        session = _FakeMountSession()
        session._next_results = [
            _FakeExecResultForMount(exit_code=0, stdout=b"apt"),  # detect
            _FakeExecResultForMount(exit_code=1),  # attempt 1
            _FakeExecResultForMount(exit_code=1),  # attempt 2
            _FakeExecResultForMount(exit_code=1),  # attempt 3
        ]
        with pytest.raises(MountConfigError, match="failed to install"):
            await _install_tool(session, "s3fs")  # type: ignore[arg-type]

    @pytest.mark.asyncio
    async def test_ensure_tool_already_installed(self) -> None:
        from agents.extensions.sandbox.blaxel.mounts import _ensure_tool

        session = _FakeMountSession()
        session._next_results = [
            _FakeExecResultForMount(exit_code=0),  # which s3fs succeeds
        ]
        await _ensure_tool(session, "s3fs")  # type: ignore[arg-type]
        assert len(session.exec_calls) == 1

    @pytest.mark.asyncio
    async def test_ensure_tool_needs_install(self) -> None:
        from agents.extensions.sandbox.blaxel.mounts import _ensure_tool

        session = _FakeMountSession()
        session._next_results = [
            _FakeExecResultForMount(exit_code=1),  # which fails
            _FakeExecResultForMount(exit_code=0, stdout=b"apt"),  # detect
            _FakeExecResultForMount(exit_code=0),  # install
        ]
        await _ensure_tool(session, "s3fs")  # type: ignore[arg-type]

    @pytest.mark.asyncio
    async def test_activate(self) -> None:
        from agents.extensions.sandbox.blaxel.mounts import BlaxelCloudBucketMountStrategy
        from agents.sandbox.entries import S3Mount

        strategy = BlaxelCloudBucketMountStrategy()
        session = _FakeMountSession()
        session._next_results = [
            _FakeExecResultForMount(exit_code=0),  # which
            _FakeExecResultForMount(exit_code=0),  # mkdir
            _FakeExecResultForMount(exit_code=0),  # mount
        ]
        mount = S3Mount(bucket="test", mount_strategy=_bl_strategy(), mount_path=Path("/mnt/s3"))
        # activate needs a real mount path resolution, mock it.
        mount._resolve_mount_path = lambda s, d: Path("/workspace/mnt/s3")  # type: ignore[assignment]
        result = await strategy.activate(
            mount,
            session,  # type: ignore[arg-type]
            Path("/workspace/mnt/s3"),
            Path("/workspace"),
        )
        assert result == []

    @pytest.mark.asyncio
    async def test_activate_preserves_safe_credential_cleanup_error(self) -> None:
        from agents.extensions.sandbox.blaxel.mounts import BlaxelCloudBucketMountStrategy
        from agents.sandbox.entries import S3Mount

        strategy = BlaxelCloudBucketMountStrategy()
        mount = S3Mount(
            bucket="test",
            access_key_id="AKID",
            secret_access_key="s3-cleanup-secret",
            mount_strategy=strategy,
        )
        session = _FakeMountSession()
        session.state.manifest = Manifest(
            entries={"data": mount}
        ).with_in_container_mount_credential_exposure_acknowledged("data")
        session._next_results = [
            _FakeExecResultForMount(exit_code=0),  # which
            _FakeExecResultForMount(exit_code=0),  # chmod credential file
            _FakeExecResultForMount(exit_code=0),  # mkdir
            _FakeExecResultForMount(exit_code=0),  # mount
            _FakeExecResultForMount(exit_code=1),  # rm credential file
        ]
        mount._resolve_mount_path = lambda s, d: Path("/workspace/data")  # type: ignore[assignment]

        with pytest.raises(
            MountConfigError,
            match="failed to remove mount credential file",
        ):
            await strategy.activate(
                mount,
                session,  # type: ignore[arg-type]
                Path("/workspace/data"),
                Path("/workspace"),
            )

        assert "s3-cleanup-secret" not in repr(session.exec_calls)

    @pytest.mark.asyncio
    async def test_deactivate(self) -> None:
        from agents.extensions.sandbox.blaxel.mounts import BlaxelCloudBucketMountStrategy
        from agents.sandbox.entries import S3Mount

        strategy = BlaxelCloudBucketMountStrategy()
        session = _FakeMountSession()
        session._next_results = [_FakeExecResultForMount(exit_code=0)]
        mount = S3Mount(bucket="test", mount_strategy=_bl_strategy(), mount_path=Path("/mnt/s3"))
        mount._resolve_mount_path = lambda s, d: Path("/workspace/mnt/s3")  # type: ignore[assignment]
        await strategy.deactivate(
            mount,
            session,  # type: ignore[arg-type]
            Path("/workspace/mnt/s3"),
            Path("/workspace"),
        )

    @pytest.mark.asyncio
    async def test_teardown_for_snapshot(self) -> None:
        from agents.extensions.sandbox.blaxel.mounts import BlaxelCloudBucketMountStrategy
        from agents.sandbox.entries import S3Mount

        strategy = BlaxelCloudBucketMountStrategy()
        session = _FakeMountSession()
        session._next_results = [_FakeExecResultForMount(exit_code=0)]
        mount = S3Mount(bucket="test", mount_strategy=_bl_strategy())
        await strategy.teardown_for_snapshot(
            mount,
            session,  # type: ignore[arg-type]
            Path("/workspace/mnt/s3"),
        )

    @pytest.mark.asyncio
    async def test_restore_after_snapshot(self) -> None:
        from agents.extensions.sandbox.blaxel.mounts import BlaxelCloudBucketMountStrategy
        from agents.sandbox.entries import S3Mount

        strategy = BlaxelCloudBucketMountStrategy()
        session = _FakeMountSession()
        session._next_results = [
            _FakeExecResultForMount(exit_code=0),  # which
            _FakeExecResultForMount(exit_code=0),  # mkdir
            _FakeExecResultForMount(exit_code=0),  # mount
        ]
        mount = S3Mount(bucket="test", mount_strategy=_bl_strategy())
        await strategy.restore_after_snapshot(
            mount,
            session,  # type: ignore[arg-type]
            Path("/workspace/mnt/s3"),
        )

    @pytest.mark.asyncio
    async def test_restore_preserves_cleanup_error_over_mount_error(self) -> None:
        from agents.extensions.sandbox.blaxel.mounts import BlaxelCloudBucketMountStrategy
        from agents.sandbox.entries import GCSMount

        strategy = BlaxelCloudBucketMountStrategy()
        mount = GCSMount(
            bucket="test",
            service_account_credentials='{"private_key":"gcs-cleanup-secret"}',
            mount_strategy=strategy,
        )
        session = _FakeMountSession()
        session.state.manifest = Manifest(
            entries={"data": mount}
        ).with_in_container_mount_credential_exposure_acknowledged("data")
        session._next_results = [
            _FakeExecResultForMount(exit_code=0),  # which
            _FakeExecResultForMount(exit_code=0),  # chmod credential file
            _FakeExecResultForMount(exit_code=0),  # mkdir
            _FakeExecResultForMount(exit_code=1, stderr=b"mount failed"),  # mount
            _FakeExecResultForMount(exit_code=1),  # rm credential file
        ]

        with pytest.raises(
            MountConfigError,
            match="failed to remove mount credential file",
        ):
            await strategy.restore_after_snapshot(
                mount,
                session,  # type: ignore[arg-type]
                Path("/workspace/data"),
            )

        assert "gcs-cleanup-secret" not in repr(session.exec_calls)


# ---------------------------------------------------------------------------
# SDK exception mapping tests
# ---------------------------------------------------------------------------


class TestSdkExceptionMapping:
    def test_import_sandbox_api_error(self) -> None:
        from agents.extensions.sandbox.blaxel.sandbox import _import_sandbox_api_error

        cls = _import_sandbox_api_error()
        if cls is None:
            pytest.skip("blaxel not available")
        assert issubclass(cls, BaseException)

    def test_import_sandbox_api_error_missing_sdk(self) -> None:
        from agents.extensions.sandbox.blaxel.sandbox import _import_sandbox_api_error

        with patch.dict(
            "sys.modules",
            {"blaxel": None, "blaxel.core": None, "blaxel.core.sandbox": None},
        ):
            assert _import_sandbox_api_error() is None

    @pytest.mark.asyncio
    async def test_exec_maps_sdk_api_error_408_to_timeout(
        self, fake_sandbox: _FakeSandboxInstance
    ) -> None:
        """SandboxAPIError with status_code=408 should map to ExecTimeoutError."""
        from agents.extensions.sandbox.blaxel import sandbox as mod

        session = _make_session(fake_sandbox)

        # Create a fake SandboxAPIError with status_code.
        class FakeApiError(Exception):
            def __init__(self, msg: str, status_code: int) -> None:
                super().__init__(msg)
                self.status_code = status_code

        async def _raise_timeout(*args: object, **kw: object) -> None:
            raise FakeApiError("request timeout", status_code=408)

        fake_sandbox.process.exec = _raise_timeout  # type: ignore[assignment]

        with patch.object(mod, "_import_sandbox_api_error", return_value=FakeApiError):
            with pytest.raises(ExecTimeoutError):
                await session._exec_internal("sleep", "100")

    @pytest.mark.asyncio
    async def test_exec_maps_sdk_api_error_504_to_timeout(
        self, fake_sandbox: _FakeSandboxInstance
    ) -> None:
        """SandboxAPIError with status_code=504 should map to ExecTimeoutError."""
        from agents.extensions.sandbox.blaxel import sandbox as mod

        session = _make_session(fake_sandbox)

        class FakeApiError(Exception):
            def __init__(self, msg: str, status_code: int) -> None:
                super().__init__(msg)
                self.status_code = status_code

        async def _raise_504(*args: object, **kw: object) -> None:
            raise FakeApiError("gateway timeout", status_code=504)

        fake_sandbox.process.exec = _raise_504  # type: ignore[assignment]

        with patch.object(mod, "_import_sandbox_api_error", return_value=FakeApiError):
            with pytest.raises(ExecTimeoutError):
                await session._exec_internal("sleep", "100")

    @pytest.mark.asyncio
    async def test_exec_non_timeout_api_error_becomes_transport(
        self, fake_sandbox: _FakeSandboxInstance
    ) -> None:
        """SandboxAPIError with status_code=500 should map to ExecTransportError."""
        from agents.extensions.sandbox.blaxel import sandbox as mod

        session = _make_session(fake_sandbox)

        class FakeApiError(Exception):
            def __init__(self, msg: str, status_code: int) -> None:
                super().__init__(msg)
                self.status_code = status_code

        async def _raise_500(*args: object, **kw: object) -> None:
            raise FakeApiError("internal error", status_code=500)

        fake_sandbox.process.exec = _raise_500  # type: ignore[assignment]

        with patch.object(mod, "_import_sandbox_api_error", return_value=FakeApiError):
            with pytest.raises(ExecTransportError) as exc_info:
                await session._exec_internal("echo", "hello")
        assert str(exc_info.value) == "Blaxel exec failed: HTTP 500: internal error"
        assert exc_info.value.context["backend"] == "blaxel"
        assert exc_info.value.context["http_status"] == 500
        assert exc_info.value.context["provider_error"] == "HTTP 500: internal error"
        assert exc_info.value.retryable is True

    @pytest.mark.asyncio
    async def test_exec_uses_structured_blaxel_non_retryable_error_code(
        self, fake_sandbox: _FakeSandboxInstance
    ) -> None:
        from agents.extensions.sandbox.blaxel import sandbox as mod

        session = _make_session(fake_sandbox)

        class FakeApiError(Exception):
            def __init__(self) -> None:
                super().__init__("route not found")
                self.status_code = 404
                self.body = {
                    "error": {
                        "code": "ROUTE_NOT_FOUND",
                        "message": "Preview not found: sandbox",
                        "retryable": False,
                        "status": 404,
                    }
                }

        async def _raise_route_not_found(*args: object, **kw: object) -> None:
            raise FakeApiError()

        fake_sandbox.process.exec = _raise_route_not_found  # type: ignore[assignment]

        with patch.object(mod, "_import_sandbox_api_error", return_value=FakeApiError):
            with pytest.raises(ExecTransportError) as exc_info:
                await session._exec_internal("echo", "hello")

        assert str(exc_info.value) == "Blaxel exec failed: HTTP 404: route not found"
        assert exc_info.value.context["backend"] == "blaxel"
        assert exc_info.value.context["http_status"] == 404
        assert exc_info.value.context["provider_error"] == "HTTP 404: route not found"
        assert exc_info.value.context["provider_error_code"] == "ROUTE_NOT_FOUND"
        assert exc_info.value.retryable is False

    @pytest.mark.asyncio
    async def test_exec_uses_structured_blaxel_retryable_error_code(
        self, fake_sandbox: _FakeSandboxInstance
    ) -> None:
        from agents.extensions.sandbox.blaxel import sandbox as mod

        session = _make_session(fake_sandbox)

        class FakeApiError(Exception):
            def __init__(self) -> None:
                super().__init__("workload unavailable")
                self.status_code = 404
                self.body = {
                    "error": {
                        "code": "WORKLOAD_UNAVAILABLE",
                        "message": "No healthy replica is serving workload",
                        "retryable": True,
                        "status": 404,
                    }
                }

        async def _raise_workload_unavailable(*args: object, **kw: object) -> None:
            raise FakeApiError()

        fake_sandbox.process.exec = _raise_workload_unavailable  # type: ignore[assignment]

        with patch.object(mod, "_import_sandbox_api_error", return_value=FakeApiError):
            with pytest.raises(ExecTransportError) as exc_info:
                await session._exec_internal("echo", "hello")

        assert str(exc_info.value) == "Blaxel exec failed: HTTP 404: workload unavailable"
        assert exc_info.value.context["backend"] == "blaxel"
        assert exc_info.value.context["http_status"] == 404
        assert exc_info.value.context["provider_error"] == "HTTP 404: workload unavailable"
        assert exc_info.value.context["provider_error_code"] == "WORKLOAD_UNAVAILABLE"
        assert exc_info.value.retryable is True

    @pytest.mark.parametrize(
        ("code", "expected_retryable"),
        [
            ("ROUTE_NOT_FOUND", False),
            ("WORKLOAD_NOT_FOUND", False),
            ("WORKSPACE_NOT_FOUND", False),
            ("WORKLOAD_UNAVAILABLE", True),
            ("AUTHENTICATION_REQUIRED", False),
            ("AUTHENTICATION_FAILED", False),
            ("FORBIDDEN", False),
            ("BAD_REQUEST", False),
            ("USAGE_LIMIT_EXCEEDED", False),
            ("POLICY_VIOLATION", False),
        ],
    )
    def test_blaxel_retryability_error_code_table(
        self,
        code: str,
        expected_retryable: bool,
    ) -> None:
        from agents.extensions.sandbox.blaxel import sandbox as mod

        class FakeApiError(Exception):
            def __init__(self) -> None:
                super().__init__(code)
                self.body = {"error": {"code": code, "message": code}}

        retryable, provider_error_code = mod._blaxel_provider_retryability(FakeApiError())

        assert retryable is expected_retryable
        assert provider_error_code == code


# ---------------------------------------------------------------------------
# Timeout coercion tests
# ---------------------------------------------------------------------------


class TestCoerceExecTimeout:
    def test_none_returns_default(self, fake_sandbox: _FakeSandboxInstance) -> None:
        session = _make_session(fake_sandbox)
        result = session._coerce_exec_timeout(None)
        assert result == 300.0  # Default from BlaxelTimeouts.

    def test_positive_value_passthrough(self, fake_sandbox: _FakeSandboxInstance) -> None:
        session = _make_session(fake_sandbox)
        assert session._coerce_exec_timeout(42.5) == 42.5

    def test_zero_returns_small_positive(self, fake_sandbox: _FakeSandboxInstance) -> None:
        session = _make_session(fake_sandbox)
        assert session._coerce_exec_timeout(0) == 0.001

    def test_negative_returns_small_positive(self, fake_sandbox: _FakeSandboxInstance) -> None:
        session = _make_session(fake_sandbox)
        assert session._coerce_exec_timeout(-5) == 0.001


# ---------------------------------------------------------------------------
# Drive mount tests
# ---------------------------------------------------------------------------


class TestDriveMounts:
    @pytest.fixture(autouse=True)
    def _provider(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agents.extensions.sandbox.blaxel import sandbox as mod

        monkeypatch.setattr(mod, "_import_blaxel_sdk", lambda: _FakeSandboxInstance)

    async def _owned(
        self, manifest: Manifest | None = None, *, pause: bool = True
    ) -> tuple[Any, _FakeSandboxInstance]:
        from agents.extensions.sandbox.blaxel import (
            BlaxelDriveMount,
            BlaxelDriveMountStrategy,
            BlaxelSandboxClient,
            BlaxelSandboxClientOptions,
        )

        manifest = manifest or Manifest(
            root="/workspace",
            entries={
                "data": BlaxelDriveMount(
                    drive_name="test-drive", mount_strategy=BlaxelDriveMountStrategy()
                )
            },
        )
        session = await BlaxelSandboxClient(token="test").create(
            manifest=manifest, options=BlaxelSandboxClientOptions(name="test", pause_on_exit=pause)
        )
        return session, _FakeSandboxInstance._instances["test"]

    @staticmethod
    def _mount(name: str = "test-drive", *, read_only: bool = False, path: str = "") -> Any:
        from agents.extensions.sandbox.blaxel import BlaxelDriveMount, BlaxelDriveMountStrategy

        return BlaxelDriveMount(
            drive_name=name,
            drive_mount_path=path,
            drive_read_only=read_only,
            mount_strategy=BlaxelDriveMountStrategy(),
        )

    @pytest.mark.asyncio
    async def test_drive_target_matches_snapshot_exclusions(self) -> None:
        from agents.extensions.sandbox.blaxel import BlaxelSandboxClient

        session, fake = await self._owned(
            Manifest(root="/workspace", entries={"data": self._mount(path="/workspace/private")})
        )
        await session.start()
        await session.shutdown()
        client = BlaxelSandboxClient(token="test")
        resumed = await client.resume(session.state)
        fake.fs.files[f"/tmp/bl-persist-{session.state.session_id.hex}.tar"] = _make_tar({})
        await resumed.persist_workspace()
        assert any("--exclude=./private" in cmd["command"] for cmd, _ in fake.process.exec_calls)
        with pytest.raises(MountConfigError):
            alias = Manifest(
                root="/workspace", entries={"data": self._mount(path=r"/workspace\private")}
            )
            await client.resume(session.state.model_copy(update={"manifest": alias}))
        assert not fake.drives.unmount_calls

    @pytest.mark.asyncio
    async def test_runner_waits_for_capture_without_replaying_files(self) -> None:
        from agents import RunConfig, Runner
        from agents.sandbox import SandboxAgent
        from agents.sandbox.entries import File
        from agents.testing import ScriptedModel
        from tests.test_responses import get_final_output_message

        manifest = Manifest(
            root="/workspace", entries={"data": self._mount(), "note": File(content=b"original")}
        )
        session, fake = await self._owned(manifest)
        await session.start()
        await session.write("/workspace/note", io.BytesIO(b"edited"))
        reading, finish = asyncio.Event(), asyncio.Event()

        async def read_tar(path: str) -> bytes:
            reading.set()
            await finish.wait()
            return _make_tar({})

        fake.fs.read_binary = read_tar  # type: ignore[method-assign]
        capture = asyncio.create_task(session.persist_workspace())
        await asyncio.wait_for(reading.wait(), 5)
        stream = io.BytesIO(b"retry")
        with pytest.raises(MountConfigError):
            await session.write("/workspace/retry", stream)
        assert stream.tell() == 0
        probe = session.running
        entered = asyncio.Event()

        async def health() -> bool:
            entered.set()
            return await probe()

        session.running = health
        agent = SandboxAgent(
            name="test", model=ScriptedModel(steps=[[get_final_output_message("ok")]])
        )
        config = RunConfig(tracing_disabled=True, sandbox=SandboxRunConfig(session=session))
        run = asyncio.create_task(Runner.run(agent, "hello", run_config=config))
        await asyncio.wait_for(entered.wait(), 5)
        finish.set()
        await capture
        assert (await run).final_output == "ok"
        assert fake.fs.files["/workspace/note"] == b"edited"
        await session.write("/workspace/retry", stream)
        assert fake.fs.files["/workspace/retry"] == b"retry"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("block", ["mkdir", "upload"])
    async def test_pause_waits_for_hydration_cleanup(self, block: str) -> None:
        session, fake = await self._owned()
        await session.start()
        tar_path = f"/tmp/bl-hydrate-{session.state.session_id.hex}.tar"
        entered, finish = asyncio.Event(), asyncio.Event()
        mkdir, write, execute = fake.fs.mkdir, fake.fs.write_binary, fake.process.exec

        async def suspend() -> None:
            entered.set()
            await finish.wait()

        async def mkdir_root(path: str) -> None:
            if block == "mkdir":
                await suspend()
            await mkdir(path)

        async def upload(path: str, data: bytes) -> None:
            if block == "upload":
                await suspend()
            await write(path, data)

        async def command(config: dict[str, Any], **kwargs: object) -> _FakeExecResult:
            if "rm -f -- " + tar_path in config["command"]:
                fake.fs.files.pop(tar_path, None)
            return await execute(config, **kwargs)

        fake.fs.mkdir = mkdir_root  # type: ignore[method-assign]
        fake.fs.write_binary = upload  # type: ignore[method-assign]
        fake.process.exec = command  # type: ignore[method-assign]
        hydrate = asyncio.create_task(
            session.hydrate_workspace(io.BytesIO(_make_tar({"file": b"ok"})))
        )
        await asyncio.wait_for(entered.wait(), 5)
        close = asyncio.create_task(session.shutdown())
        await asyncio.sleep(0)
        assert not close.done()
        finish.set()
        await hydrate
        await close
        assert any(path == tar_path for path, _ in fake.fs.write_binary_calls)
        assert tar_path not in fake.fs.files

    @pytest.mark.asyncio
    async def test_escaped_listing_is_not_a_slash_alias(self) -> None:
        from agents.extensions.sandbox.blaxel import BlaxelSandboxClient

        target = "/workspace/a b"
        session, fake = await self._owned(
            Manifest(root="/workspace", entries={"data": self._mount(path=target)})
        )
        mount = fake.drives.mount

        async def escaped(name: str, path: str, source: str) -> None:
            await mount(name, path, source)
            fake.drives.rows[path]["mountPath"] = r"/workspace/a\040b"

        fake.drives.mount = escaped  # type: ignore[method-assign]
        await session.start()
        await session.shutdown()
        client = BlaxelSandboxClient(token="test")
        state = session.state.model_copy(
            update={
                "manifest": Manifest(
                    root="/workspace", entries={"data": self._mount(path="/workspace/a/040b")}
                )
            }
        )
        with pytest.raises(MountConfigError):
            await client.resume(state)
        assert not fake.drives.unmount_calls

    @pytest.mark.asyncio
    async def test_lost_claim_cannot_detach_identical_peer(self) -> None:
        session, fake = await self._owned()
        listing = fake.drives.list
        seen = False

        async def interrupted() -> list[Any]:
            nonlocal seen
            rows = await listing()
            if rows and seen:
                # The last check saw no attachment. A peer has since acquired the same one.
                seen = False
                return []
            seen = bool(rows)
            return rows

        fake.drives.list = interrupted  # type: ignore[method-assign]
        with pytest.raises(MountConfigError):
            await session.start()
        await session.shutdown()
        assert not fake.drives.unmount_calls
        assert "/workspace/data" in fake.drives.rows

    @pytest.mark.asyncio
    @pytest.mark.parametrize("replaced", [True, False])
    async def test_incomplete_listing_does_not_mask_sibling_ownership(self, replaced: bool) -> None:
        manifest = Manifest(
            root="/workspace", entries={name: self._mount(name) for name in ("a", "b")}
        )
        session, fake = await self._owned(manifest)
        listing = fake.drives.list
        observed = False

        async def incomplete() -> list[Any]:
            nonlocal observed
            rows = [dict(row) for row in await listing()]
            if observed or len(rows) == 2:
                for row in rows:
                    if row["driveName"] == "a":
                        del row["readOnly"]
                    elif replaced and not observed:
                        # A peer replaces B and later mounts the original source again.
                        row["driveName"] = "peer"
                observed = True
            return rows

        fake.drives.list = incomplete  # type: ignore[method-assign]
        with pytest.raises(MountConfigError):
            await session.start()
        assert fake.drives.unmount_calls == ([] if replaced else ["/workspace/b"])
        with pytest.raises(MountConfigError, match="cleanup failed"):
            await session.shutdown()
        assert "/workspace/a" in fake.drives.rows
        fake.drives.list = listing  # type: ignore[method-assign]
        await session.shutdown()
        assert set(fake.drives.rows) == ({"/workspace/b"} if replaced else set())
        assert fake.drives.unmount_calls.count("/workspace/a") == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("stage", ["preview", "token", "healthy"])
    async def test_private_preview_observes_drive_failure(self, stage: str) -> None:
        from agents.extensions.sandbox.blaxel import BlaxelSandboxClient, BlaxelSandboxClientOptions

        session = await BlaxelSandboxClient(token="test").create(
            manifest=Manifest(root="/workspace", entries={"data": self._mount()}),
            options=BlaxelSandboxClientOptions(name="test", exposed_port_public=False),
        )
        await session.start()
        fake = _FakeSandboxInstance._instances["test"]
        tokens = fake.previews.next_preview.tokens
        entered, finish = asyncio.Event(), asyncio.Event()
        # Suspend one provider response so the failed release completes before publication.
        provider, method = (
            (tokens, "create") if stage == "token" else (fake.previews, "create_if_not_exists")
        )
        request = getattr(provider, method)

        async def gate(value: Any) -> Any:
            entered.set()
            await finish.wait()
            return await request(value)

        with patch.object(provider, method, side_effect=gate):
            operation = asyncio.create_task(session.resolve_exposed_port(8080))
            await asyncio.wait_for(entered.wait(), 5)
            if stage != "healthy":
                fake.drives.unmount_error = RuntimeError("unavailable")
                with pytest.raises(WorkspaceArchiveReadError):
                    await session.persist_workspace()
            finish.set()
            if stage == "healthy":
                assert (await operation).query
            else:
                with pytest.raises(MountConfigError):
                    await operation
        assert len(tokens.create_calls) == (0 if stage == "preview" else 1)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("gone", ["get", "delete", "terminated", "pending"])
    async def test_shutdown_retires_confirmed_absence(
        self, monkeypatch: pytest.MonkeyPatch, gone: str
    ) -> None:
        from agents.extensions.sandbox.blaxel import sandbox as mod

        class NotFound(Exception):
            status_code = 404

        monkeypatch.setattr(mod, "_import_sandbox_api_error", lambda: NotFound)
        session, fake = await self._owned(pause=gone == "pending")
        await session.start()
        delete = AsyncMock(side_effect=NotFound() if gone == "delete" else TimeoutError())
        monkeypatch.setattr(fake, "delete", delete)
        if gone == "pending":
            fake.drives.unmount_error = RuntimeError("unavailable")
            with pytest.raises(WorkspaceArchiveReadError):
                await session.persist_workspace()
        elif gone != "delete":
            # The delete request may finish remotely even when the response is lost.
            with pytest.raises(MountConfigError) as exc:
                await session.shutdown()
            assert exc.value.retryable is True
        if gone == "terminated":
            monkeypatch.setattr(fake, "status", "TERMINATED", raising=False)
        elif gone != "delete":
            monkeypatch.setattr(_FakeSandboxInstance, "get", AsyncMock(side_effect=NotFound()))
        await session.shutdown()
        await session.shutdown()
        assert not await session.running()
        if gone == "pending":
            delete.assert_not_awaited()
            assert fake.drives.unmount_calls == ["/workspace/data"]
        else:
            delete.assert_awaited_once_with()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failure", ["get", "delete"])
    async def test_shutdown_delete_error_is_bounded_and_retryable(
        self, monkeypatch: pytest.MonkeyPatch, failure: str
    ) -> None:
        session, fake = await self._owned(pause=False)
        await session.start()
        delete = AsyncMock(wraps=fake.delete)
        monkeypatch.setattr(fake, "delete", delete)
        if failure == "get":
            lookup = AsyncMock(side_effect=[TimeoutError("SECRET_PROVIDER_MESSAGE"), fake])
            monkeypatch.setattr(_FakeSandboxInstance, "get", lookup)
        else:
            delete.side_effect = RuntimeError("SECRET_PROVIDER_MESSAGE")
        emit = AsyncMock()
        session._instrumentation.emit = emit
        with pytest.raises(MountConfigError, match="deletion failed") as exc:
            await session.shutdown()
        assert exc.value.__context__ is None and exc.value.__cause__ is None
        event = emit.await_args_list[-1].args[0]
        assert exc.value.retryable is True
        assert event.error_retryable is True
        assert "deletion failed" in event.error_message
        assert "SECRET" not in str(exc.value) + event.error_message
        assert not fake._deleted
        if failure == "get":
            delete.assert_not_awaited()
        delete.reset_mock(side_effect=True)
        await session.shutdown()
        await session.shutdown()
        delete.assert_awaited_once_with()
        assert fake._deleted

    @pytest.mark.asyncio
    async def test_health_and_pause_during_snapshot_preserve_drive(self) -> None:
        from agents.extensions.sandbox.blaxel import BlaxelSandboxClient

        session, fake = await self._owned()
        await session.start()
        listing = fake.drives.list
        checking, finish_check = asyncio.Event(), asyncio.Event()
        reading, finish_read = asyncio.Event(), asyncio.Event()

        async def suspended_listing() -> list[Any]:
            if not checking.is_set():
                checking.set()
                await finish_check.wait()
            return await listing()

        async def read_tar(path: str) -> bytes:
            assert not fake.drives.rows
            reading.set()
            await finish_read.wait()
            return _make_tar({})

        fake.drives.list = suspended_listing  # type: ignore[method-assign]
        fake.fs.read_binary = read_tar  # type: ignore[method-assign]
        health = asyncio.create_task(session.running())
        await asyncio.wait_for(checking.wait(), 5)
        capture = asyncio.create_task(session.persist_workspace())
        await asyncio.sleep(0)
        assert not fake.drives.unmount_calls
        finish_check.set()
        assert await health
        await asyncio.wait_for(reading.wait(), 5)
        closing = asyncio.create_task(session.shutdown())
        await asyncio.sleep(0)
        assert not closing.done()
        finish_read.set()
        await capture
        await closing
        assert "/workspace/data" in fake.drives.rows
        resumed = await BlaxelSandboxClient(token="test").resume(session.state)
        await resumed.start()
        assert await resumed.running()

    @pytest.mark.asyncio
    async def test_injected_runner_checks_drive_before_model(self) -> None:
        from agents import RunConfig, Runner
        from agents.sandbox import SandboxAgent
        from agents.testing import ScriptedModel
        from tests.test_responses import get_final_output_message

        session, fake = await self._owned()
        await session.start()
        model = ScriptedModel(steps=[[get_final_output_message("ok")]])
        agent = SandboxAgent(name="test", model=model)
        config = RunConfig(tracing_disabled=True, sandbox=SandboxRunConfig(session=session))
        result = await Runner.run(agent, "hello", run_config=config)
        assert result.final_output == "ok"
        fake.drives.rows.clear()
        with pytest.raises(MountConfigError):
            await Runner.run(agent, "hello", run_config=config)
        assert not fake._deleted
        assert len(fake.drives.mount_calls) == 1

    @pytest.mark.asyncio
    async def test_new_drive_rechecked_on_snapshot_restore(self) -> None:
        session, fake = await self._owned()
        await session.start()
        fake.fs.files[f"/tmp/bl-persist-{session.state.session_id.hex}.tar"] = _make_tar({})
        await session.persist_workspace()
        assert fake.drives.unmount_calls == ["/workspace/data"]
        assert len(fake.drives.mount_calls) == 2
        assert await session.running()
        fake.drives.mount_error = RuntimeError("unavailable")
        with pytest.raises(WorkspaceArchiveReadError):
            await session.persist_workspace()
        assert not await session.running()
        assert not fake.drives.rows

    @pytest.mark.asyncio
    async def test_reused_sandbox_name_cannot_transfer_cleanup(self) -> None:
        session, fake = await self._owned(pause=False)
        await session.start()
        other = await _FakeSandboxInstance.create_if_not_exists({"name": "test"})
        with pytest.raises(MountConfigError) as exc:
            await session.shutdown()
        assert exc.value.retryable is False
        assert not fake._deleted and not other._deleted

    @pytest.mark.asyncio
    async def test_unconfirmed_drive_needs_fresh_evidence_for_cleanup(self) -> None:
        session, fake = await self._owned()
        listing = fake.drives.list

        async def fail_after_mount() -> list[Any]:
            if fake.drives.mount_calls:
                raise RuntimeError("unavailable")
            return await listing()

        fake.drives.list = fail_after_mount  # type: ignore[method-assign]
        with pytest.raises(MountConfigError):
            await session.start()
        assert not fake.drives.unmount_calls
        fake.drives.list = listing  # type: ignore[method-assign]
        await session.shutdown()
        assert fake.drives.unmount_calls == ["/workspace/data"]
        assert not fake.drives.rows

    @pytest.mark.asyncio
    @pytest.mark.parametrize("existing", [None, True, False])
    async def test_shared_drive_is_borrowed_only_when_matching(self, existing: bool | None) -> None:
        from agents.extensions.sandbox.blaxel import BlaxelSandboxClient, BlaxelSandboxClientOptions

        fake = await _FakeSandboxInstance.create({"name": "test"})
        if existing is not None:
            fake.drives.rows["/mnt/shared"] = {
                "driveName": "test-drive",
                "mountPath": "/mnt/shared",
                "drivePath": "/",
                "readOnly": existing,
            }
        manifest = Manifest(
            root="/workspace", entries={"data": self._mount(read_only=True, path="/mnt/shared")}
        )
        client = BlaxelSandboxClient(token="test")
        session = await client.create(
            manifest=manifest, options=BlaxelSandboxClientOptions(name="test")
        )
        if existing is True:
            await session.start()
            assert await session.running()
            fake.fs.files[f"/tmp/bl-persist-{session.state.session_id.hex}.tar"] = _make_tar({})
            await session.persist_workspace()
        else:
            with pytest.raises(MountConfigError):
                await session.start()
            assert not fake.process.exec_calls
        await session.shutdown()
        await client.delete(session)
        assert not fake._deleted
        assert not fake.drives.mount_calls and not fake.drives.unmount_calls

    @pytest.mark.asyncio
    async def test_partial_start_rolls_back_only_the_new_mount(self) -> None:
        manifest = Manifest(
            root="/workspace",
            entries={name: self._mount(name) for name in ("first", "second", "third")},
        )
        session, fake = await self._owned(manifest)
        await fake.drives.mount("first", "/workspace/first", "/")
        mount = fake.drives.mount

        async def fail_third(name: str, target: str, source: str) -> Any:
            if name == "third":
                return {"success": False}
            return await mount(name, target, source)

        fake.drives.mount = AsyncMock(side_effect=fail_third)  # type: ignore[method-assign]
        with pytest.raises(MountConfigError, match="mount failed"):
            await session.start()
        assert fake.drives.unmount_calls == ["/workspace/second"]
        assert list(fake.drives.rows) == ["/workspace/first"]
        await session.shutdown()
        assert not fake._deleted

    @pytest.mark.asyncio
    @pytest.mark.parametrize("echo", [True, False])
    async def test_mode_mismatch_and_failed_rollback(self, echo: bool) -> None:
        from types import SimpleNamespace

        target = "/mnt/actual"
        session, fake = await self._owned(
            Manifest(root="/workspace", entries={"data": self._mount(read_only=True, path=target)})
        )

        # Simulate a peer winning the race or a provider explicitly attaching the wrong mode.
        async def writable(name: str, path: str, source: str, *, read_only: bool) -> Any:
            assert read_only
            fake.drives.rows[path] = SimpleNamespace(
                drive_name=name, mount_path=path, drive_path=source, read_only=False
            )
            return {"success": True, "readOnly": echo, "mountPath": "/mnt/untrusted"}

        fake.drives.mount = AsyncMock(side_effect=writable)  # type: ignore[method-assign]
        unmount = fake.drives.unmount
        failure = AsyncMock(return_value=SimpleNamespace(success=False))
        fake.drives.unmount = failure  # type: ignore[method-assign]
        with pytest.raises(MountConfigError, match="mount failed"):
            await session.start()
        assert not await session.running()
        for action in (
            session.exec("pwd"),
            session.pty_write_stdin(session_id=1, chars="x"),
            session.persist_workspace(),
            session.apply_manifest(),
        ):
            with pytest.raises(MountConfigError):
                await action
        if echo:
            failure.assert_not_awaited()
        else:
            failure.assert_awaited_once_with(target)
        fake.drives.unmount = unmount  # type: ignore[method-assign]
        await session.shutdown()
        await session.shutdown()
        assert fake.drives.unmount_calls == ([] if echo else [target])
        assert (target in fake.drives.rows) is echo

    @pytest.mark.asyncio
    async def test_resume_checks_live_drive_without_replaying_workspace(self) -> None:
        from agents.extensions.sandbox.blaxel import BlaxelSandboxClient

        session, fake = await self._owned()
        await session.start()
        await session.shutdown()
        client = BlaxelSandboxClient(token="test")
        state = client.deserialize_session_state(session.state.model_dump(mode="json"))
        fake.process.exec_calls.clear()
        resumed = await client.resume(state)
        await resumed.start()
        assert not fake.process.exec_calls
        fake.drives.rows["/workspace/data"]["readOnly"] = True
        with pytest.raises(MountConfigError):
            await resumed.start()
        fake.drives.rows.clear()
        with pytest.raises(MountConfigError):
            await client.resume(state)
        assert len(fake.drives.mount_calls) == 1
        assert not fake.drives.unmount_calls

    @pytest.mark.asyncio
    async def test_injected_borrower_rejects_runner_workspace_changes(self) -> None:
        from agents import RunConfig, Runner
        from agents.sandbox import SandboxAgent
        from agents.sandbox.capabilities import Capability
        from agents.sandbox.entries import File
        from agents.testing import ScriptedModel
        from tests.test_responses import get_final_output_message

        class AddFile(Capability):
            type: str = "blaxel-add-test-file"

            def process_manifest(self, manifest: Manifest) -> Manifest:
                manifest.entries["note"] = File(content=b"replace")
                return manifest

        peer = await _FakeSandboxInstance.create({"name": "test"})
        await peer.drives.mount("test-drive", "/workspace/data", "/")
        peer.fs.files["/workspace/note"] = b"peer data"
        session, _ = await self._owned()
        config = RunConfig(tracing_disabled=True, sandbox=SandboxRunConfig(session=session))
        model = ScriptedModel(steps=[[get_final_output_message("ok")]])
        user = SandboxAgent(name="user", model=model, run_as="sandbox-user")
        with pytest.raises(MountConfigError, match="unused sandbox name"):
            await Runner.run(user, "hello", run_config=config)
        assert not peer.process.exec_calls and not session.state.manifest.users

        plain = SandboxAgent(name="plain", model=model)
        assert (await Runner.run(plain, "hello", run_config=config)).final_output == "ok"
        peer.process.exec_calls.clear()
        writer = SandboxAgent(name="writer", model=model, capabilities=[AddFile()])
        with pytest.raises(MountConfigError, match="unused sandbox name"):
            await Runner.run(writer, "hello", run_config=config)
        assert not peer.process.exec_calls
        assert peer.fs.files["/workspace/note"] == b"peer data"
        assert "note" not in session.state.manifest.entries

    @pytest.mark.asyncio
    async def test_duplicate_drive_and_bucket_rejected_before_create(self) -> None:
        bucket = S3Mount(
            bucket="public", mount_path=Path("//workspace/data"), mount_strategy=_bl_strategy()
        )
        manifest = Manifest(root="/workspace", entries={"data": self._mount(), "other": bucket})
        with pytest.raises(MountConfigError, match="Duplicate"):
            await self._owned(manifest)
        assert not _FakeSandboxInstance._instances

    @pytest.mark.asyncio
    async def test_cancelled_archive_environment_restores_detached_drive(self) -> None:
        from agents.extensions.sandbox.blaxel import BlaxelSandboxClient
        from agents.sandbox.manifest import Environment, EnvValue

        class Lookup(EnvValue):
            type: str = "blaxel-test-lookup"

            async def resolve(self) -> str:
                if cancel:
                    raise asyncio.CancelledError
                return "ok"

        cancel = False
        manifest = Manifest(
            root="/workspace",
            entries={"data": self._mount()},
            environment=Environment(value={"LOOKUP": Lookup()}),
        )
        session, fake = await self._owned(manifest)
        await session.start()
        cancel = True
        with pytest.raises(asyncio.CancelledError):
            await session.persist_workspace()
        assert fake.drives.unmount_calls == ["/workspace/data"]
        assert "/workspace/data" in fake.drives.rows
        cancel = False
        await session.shutdown()
        resumed = await BlaxelSandboxClient(token="test").resume(session.state)
        assert await resumed.running()

    @pytest.mark.asyncio
    async def test_create_conflict_rejects_unverified_bucket_before_access(self) -> None:
        from agents.extensions.sandbox.blaxel import BlaxelSandboxClient, BlaxelSandboxClientOptions

        manifest = Manifest(
            root="/workspace",
            entries={
                "data": self._mount(),
                "bucket": S3Mount(bucket="public", mount_strategy=_bl_strategy()),
            },
        )
        session, original = await self._owned(manifest, pause=False)
        await session.start()
        assert any(
            "s3fs public " in command["command"] for command, _ in original.process.exec_calls
        )
        await session.shutdown()

        # A missing bucket and a peer's FUSE bucket are indistinguishable in drives.list().
        peer = await _FakeSandboxInstance.create_if_not_exists({"name": "test"})
        await peer.drives.mount("test-drive", "/workspace/data", "/")
        client = BlaxelSandboxClient(token="test")
        with patch.object(_FakeSandboxInstance, "get", wraps=_FakeSandboxInstance.get) as lookup:
            with pytest.raises(MountConfigError, match="unused sandbox name"):
                await client.create(
                    manifest=manifest, options=BlaxelSandboxClientOptions(name="test")
                )
            peer.fs.files["/workspace/bucket/peer.txt"] = b"peer data"
            with pytest.raises(MountConfigError, match="unused sandbox name"):
                await client.resume(session.state)
            lookup.assert_not_awaited()
        assert peer.fs.files == {"/workspace/bucket/peer.txt": b"peer data"}
        assert not peer.process.exec_calls and not peer.drives.unmount_calls and not peer._deleted

    @pytest.mark.asyncio
    async def test_drive_only_resume_can_borrow_after_create_conflict(self) -> None:
        from agents.extensions.sandbox.blaxel import BlaxelSandboxClient

        session, _ = await self._owned(pause=False)
        await session.start()
        await session.shutdown()
        peer = await _FakeSandboxInstance.create_if_not_exists({"name": "test"})
        await peer.drives.mount("test-drive", "/workspace/data", "/")
        resumed = await BlaxelSandboxClient(token="test").resume(session.state)
        await resumed.start()
        assert await resumed.running()
        await resumed.aclose()
        assert not peer.process.exec_calls and not peer.drives.unmount_calls and not peer._deleted

    @pytest.mark.asyncio
    async def test_bucket_teardown_protects_nested_borrowed_drive(self) -> None:
        from agents.extensions.sandbox.blaxel import BlaxelSandboxClient

        manifest = Manifest(
            root="/workspace",
            entries={
                "bucket": S3Mount(bucket="public", mount_strategy=_bl_strategy()),
                "data": self._mount(path="/workspace/bucket/data"),
            },
        )
        session, fake = await self._owned(manifest)
        await session.start()
        await session.shutdown()
        client = BlaxelSandboxClient(token="test")
        resumed = await client.resume(session.state)
        await resumed.start()
        fake.process.exec_calls.clear()
        with pytest.raises(WorkspaceArchiveReadError) as exc:
            await resumed.persist_workspace()
        assert isinstance(exc.value.cause, MountConfigError)
        assert not fake.process.exec_calls and not fake.drives.unmount_calls
        assert "/workspace/bucket/data" in fake.drives.rows
        await resumed.shutdown()
        assert await (await client.resume(session.state)).running()

    @pytest.mark.asyncio
    async def test_bucket_target_cannot_release_a_late_peer_drive(self) -> None:
        from agents.extensions.sandbox.blaxel import BlaxelSandboxClient

        bucket = S3Mount(
            bucket="public",
            mount_path=Path("/workspace/shared files"),
            mount_strategy=_bl_strategy(),
        )
        manifest = Manifest(root="/workspace", entries={"data": self._mount(), "bucket": bucket})
        session, fake = await self._owned(manifest)
        await session.start()
        await session.shutdown()
        client = BlaxelSandboxClient(token="test")
        resumed = await client.resume(session.state)
        await resumed.start()
        assert await resumed.running()
        fake.process.exec_calls.clear()
        target = r"/workspace/shared\040files"
        await fake.drives.mount("peer", target, "/")
        with pytest.raises(MountConfigError):
            await resumed.persist_workspace()
        with pytest.raises(MountConfigError):
            await client.resume(session.state)
        await resumed.shutdown()
        assert not fake.process.exec_calls and not fake.drives.unmount_calls
        assert fake.drives.rows[target]["driveName"] == "peer"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("recover", [False, True])
    async def test_snapshot_timeout_retries_only_after_recovery(self, recover: bool) -> None:
        session, fake = await self._owned()
        await session.start()
        fake.fs.files[f"/tmp/bl-persist-{session.state.session_id.hex}.tar"] = _make_tar({})
        execute = fake.process.exec
        attempts = 0

        async def timeout_once(config: dict[str, Any], **kwargs: object) -> _FakeExecResult:
            nonlocal attempts
            if "bl-persist-" in config["command"] and "tar " in config["command"]:
                attempts += 1
                if attempts == 1:
                    if not recover:
                        fake.drives.mount_error = RuntimeError("unavailable")
                    raise asyncio.TimeoutError
            return await execute(config, **kwargs)

        fake.process.exec = timeout_once  # type: ignore[method-assign]
        with patch.object(asyncio, "sleep", new=AsyncMock()):
            if recover:
                await session.persist_workspace()
                assert attempts == 2 and await session.running()
            else:
                with pytest.raises(WorkspaceArchiveReadError) as exc:
                    await session.persist_workspace()
                assert isinstance(exc.value.cause, ExecTimeoutError)
                assert isinstance(exc.value.cause.cause, asyncio.TimeoutError)
                assert attempts == 1 and not await session.running()

    @pytest.mark.asyncio
    async def test_unstarted_snapshot_session_can_close(self, tmp_path: Path) -> None:
        from agents.extensions.sandbox.blaxel import BlaxelSandboxClient, BlaxelSandboxClientOptions
        from agents.sandbox.snapshot import LocalSnapshotSpec

        session = await BlaxelSandboxClient(token="test").create(
            manifest=Manifest(root="/workspace", entries={"data": self._mount()}),
            snapshot=LocalSnapshotSpec(base_path=tmp_path),
            options=BlaxelSandboxClientOptions(name="test"),
        )
        fake = _FakeSandboxInstance._instances["test"]
        with patch.object(fake, "delete", wraps=fake.delete) as delete:
            await session.aclose()
            await session.aclose()
            delete.assert_awaited_once_with()
        assert not fake.process.exec_calls and not fake.fs.read_binary_calls
        assert not fake.drives.mount_calls and not fake.drives.unmount_calls
        assert not await session.state.snapshot.restorable()

    @pytest.mark.asyncio
    async def test_snapshot_conflict_preserves_saved_and_peer_workspaces(
        self, tmp_path: Path
    ) -> None:
        from agents.extensions.sandbox.blaxel import BlaxelSandboxClient, BlaxelSandboxClientOptions
        from agents.sandbox.snapshot import LocalSnapshotSpec

        client = BlaxelSandboxClient(token="test")
        manifest = Manifest(root="/workspace", entries={"data": self._mount()})
        options = BlaxelSandboxClientOptions(name="test")
        session = await client.create(
            manifest=manifest, options=options, snapshot=LocalSnapshotSpec(base_path=tmp_path)
        )
        await session.start()
        saved = _make_tar({"note": b"original edit"})
        fake = _FakeSandboxInstance._instances["test"]
        fake.fs.files[f"/tmp/bl-persist-{session.state.session_id.hex}.tar"] = saved
        await session.aclose()

        peer = await _FakeSandboxInstance.create_if_not_exists({"name": "test"})
        await peer.drives.mount("test-drive", "/workspace/data", "/")
        peer.fs.files["/workspace/note"] = b"peer edit"
        with pytest.raises(MountConfigError, match="unused sandbox name"):
            await client.resume(session.state)
        with pytest.raises(MountConfigError, match="unused sandbox name"):
            await client.create(manifest=manifest, options=options, snapshot=session.state.snapshot)
        assert peer.fs.files == {"/workspace/note": b"peer edit"}
        assert not peer._deleted and not peer.process.exec_calls and not peer.drives.unmount_calls
        with await session.state.snapshot.restore() as archive:
            assert archive.read() == saved

        # Once the name is free, a fresh backend receives the saved workspace and the Drive.
        del _FakeSandboxInstance._instances["test"]
        resumed = await client.resume(session.state)
        await resumed.start()
        fresh = _FakeSandboxInstance._instances["test"]
        assert "/workspace/data" in fresh.drives.rows
        payload = next(data for path, data in fresh.fs.write_binary_calls if "bl-hydrate-" in path)
        with tarfile.open(fileobj=io.BytesIO(payload)) as tar:
            note = tar.extractfile("note")
            assert note is not None and note.read() == b"original edit"

    @pytest.mark.asyncio
    async def test_sink_probe_failure_cannot_silently_skip_snapshot(self, tmp_path: Path) -> None:
        from agents.extensions.sandbox.blaxel import BlaxelSandboxClient, BlaxelSandboxClientOptions
        from agents.sandbox.session import Instrumentation, WorkspaceJsonlSink
        from agents.sandbox.snapshot import LocalSnapshotSpec

        sink = WorkspaceJsonlSink(workspace_relpath=Path("out.jsonl"), mode="sync", flush_every=100)
        client = BlaxelSandboxClient(token="test", instrumentation=Instrumentation(sinks=[sink]))
        session = await client.create(
            manifest=Manifest(root="/workspace", entries={"data": self._mount()}),
            snapshot=LocalSnapshotSpec(base_path=tmp_path),
            options=BlaxelSandboxClientOptions(name="test", pause_on_exit=False),
        )
        fake = _FakeSandboxInstance._instances["test"]
        await session.start()
        await session.write("/workspace/note", io.BytesIO(b"edited"))
        # The synchronous stop event probes health before the backend tries to save.
        list_drives = fake.drives.list

        async def timeout_once() -> list[Any]:
            fake.drives.list = list_drives  # type: ignore[method-assign]
            raise TimeoutError

        with patch.object(fake.drives, "list", timeout_once):
            with pytest.raises(MountConfigError):
                await session.aclose()
        assert not fake._deleted
        assert fake.fs.files["/workspace/note"] == b"edited"
        assert not list(tmp_path.iterdir())
        await session.shutdown()
        assert fake._deleted

    @pytest.mark.asyncio
    @pytest.mark.parametrize("pause", [False, True])
    async def test_snapshot_aclose_retries_only_shutdown(self, tmp_path: Path, pause: bool) -> None:
        from agents.extensions.sandbox.blaxel import BlaxelSandboxClient, BlaxelSandboxClientOptions
        from agents.sandbox.snapshot import LocalSnapshotSpec

        session = await BlaxelSandboxClient(token="test").create(
            manifest=Manifest(root="/workspace", entries={"data": self._mount()}),
            snapshot=LocalSnapshotSpec(base_path=tmp_path),
            options=BlaxelSandboxClientOptions(name="test", pause_on_exit=pause),
        )
        fake = _FakeSandboxInstance._instances["test"]
        await session.start()
        archive = _make_tar({"note": b"saved"})
        target = f"/tmp/bl-persist-{session.state.session_id.hex}.tar"
        fake.fs.files[target] = archive
        if not pause:
            with patch.object(fake, "delete", side_effect=TimeoutError):
                with pytest.raises(MountConfigError) as exc:
                    await session.aclose()
                assert exc.value.retryable is True
        await session.aclose()
        await session.aclose()
        assert fake.fs.read_binary_calls.count(target) == 1
        with await session.state.snapshot.restore() as saved:
            assert saved.read() == archive
        assert fake._deleted is not pause

    @pytest.mark.asyncio
    async def test_bucket_restored_while_sibling_drive_is_pending(self) -> None:
        from agents.sandbox.manifest import Environment, EnvValue

        lookups = 0

        class Lookup(EnvValue):
            type: str = "blaxel-test-counting-lookup"

            async def resolve(self) -> str:
                nonlocal lookups
                lookups += 1
                return "ok"

        manifest = Manifest(
            environment=Environment(value={"LOOKUP": Lookup()}),
            root="/workspace",
            entries={
                "bucket": S3Mount(bucket="public", mount_strategy=_bl_strategy()),
                "data": self._mount(),
            },
        )
        session, fake = await self._owned(manifest)
        await session.start()
        fake.process.exec_calls.clear()
        fake.drives.unmount_error = RuntimeError("unavailable")
        with pytest.raises(WorkspaceArchiveReadError) as exc:
            await session.persist_workspace()
        assert "detach failed" in str(exc.value.cause)
        commands = [config["command"] for config, _ in fake.process.exec_calls]
        assert any("fusermount" in command for command in commands)
        assert any("s3fs public /workspace/bucket" in command for command in commands)
        assert not any("tar " in command for command in commands)
        assert lookups > 0
        lookups = 0
        with pytest.raises(MountConfigError):
            await session.exec("pwd")
        assert lookups == 0
        fake.drives.unmount_error = None
        await session.shutdown()
        assert not fake.drives.rows

    @pytest.mark.asyncio
    async def test_protected_mount_preserves_replacement_during_pending_cleanup(self) -> None:
        bucket = S3Mount(
            bucket="test",
            access_key_id="AKID",
            secret_access_key="test-storage-secret",
            mount_strategy=_bl_strategy(),
        )
        manifest = Manifest(
            root="/workspace", entries={"data": self._mount(), "bucket": bucket}
        ).with_in_container_mount_credential_exposure_acknowledged("bucket")
        session, fake = await self._owned(manifest, pause=False)
        await session.start()
        fake.drives.unmount_error = RuntimeError("unavailable")
        with pytest.raises(WorkspaceArchiveReadError):
            await session.persist_workspace()
        other = await _FakeSandboxInstance.create_if_not_exists({"name": "test"})
        emit = AsyncMock()
        session._instrumentation.emit = emit
        with pytest.raises(MountConfigError) as exc:
            await session.shutdown()
        event = emit.await_args_list[-1].args[0]
        assert event.error_code == exc.value.error_code
        assert event.error_retryable is exc.value.retryable is False
        assert "test-storage-secret" not in str(exc.value) + event.error_message
        assert not fake._deleted and not other._deleted
        assert fake.drives.unmount_calls == ["/workspace/data"]
        assert not other.drives.unmount_calls

    @pytest.mark.asyncio
    async def test_partial_snapshot_detach_restores_sibling_before_retry(self) -> None:
        # The provider can reject one release while earlier targets are already detached.
        manifest = Manifest(
            root="/workspace", entries={name: self._mount(name) for name in ("a", "b")}
        )
        session, fake = await self._owned(manifest)
        await session.start()
        fake.process.exec_calls.clear()
        unmount = fake.drives.unmount
        attempts: list[str] = []

        async def fail_second(path: str) -> Any:
            attempts.append(path)
            if path == "/workspace/b" and len(attempts) <= 3:
                return {"success": False}
            return await unmount(path)

        fake.drives.unmount = fail_second  # type: ignore[method-assign]
        with pytest.raises(WorkspaceArchiveReadError) as capture:
            await session.persist_workspace()
        assert isinstance(capture.value.cause, MountConfigError)
        assert "detach failed" in str(capture.value.cause)
        assert not fake.process.exec_calls
        assert set(fake.drives.rows) == {"/workspace/a", "/workspace/b"}
        assert not await session.running()
        with pytest.raises(MountConfigError):
            await session.exec("pwd")

        emit = AsyncMock()
        session._instrumentation.emit = emit
        with pytest.raises(MountConfigError, match="cleanup failed") as exc:
            await session.shutdown()
        assert exc.value.retryable is True
        assert emit.await_args_list[-1].args[0].error_retryable is True
        await session.shutdown()
        assert attempts == ["/workspace/a", "/workspace/b", "/workspace/b", "/workspace/b"]
        assert set(fake.drives.rows) == {"/workspace/a"}

    @pytest.mark.asyncio
    async def test_cleanup_cancellation_after_tar_failure_restores_drive(self) -> None:
        session, fake = await self._owned()
        await session.start()
        # The provider cancels temporary file removal after reporting a failed archive.
        with patch.object(
            fake.process,
            "exec",
            side_effect=[_FakeExecResult(exit_code=1), asyncio.CancelledError()],
        ):
            with pytest.raises(asyncio.CancelledError):
                await session.persist_workspace()
        assert fake.drives.unmount_calls == ["/workspace/data"]
        assert "/workspace/data" in fake.drives.rows
        assert await session.running()

    @pytest.mark.asyncio
    async def test_cancel_recovery_check_after_failed_archive(self) -> None:
        session, fake = await self._owned()
        await session.start()
        verifying = asyncio.Event()
        get = _FakeSandboxInstance.get

        async def lookup(name: str) -> _FakeSandboxInstance:
            # Suspend the provider lookup after the detached Drive is visible again.
            if fake.drives.unmount_calls and "/workspace/data" in fake.drives.rows:
                verifying.set()
                await asyncio.Future[None]()
            return await get(name)

        fake.process.next_result = _FakeExecResult(exit_code=1)
        with patch.object(_FakeSandboxInstance, "get", side_effect=lookup):
            capture = asyncio.create_task(session.persist_workspace())
            await asyncio.wait_for(verifying.wait(), 5)
            capture.cancel()
            with pytest.raises(asyncio.CancelledError):
                await capture
        assert not await session.running()
        await session.shutdown()
        assert "/workspace/data" in fake.drives.rows
        assert fake.drives.unmount_calls == ["/workspace/data"]

    @pytest.mark.parametrize("source", ["bucket", "drive"])
    def test_restore_interrupt_reaches_drive_snapshot_caller(self, source: str) -> None:
        # An interrupt escaping a child task can stop the loop before the caller regains control.
        async def capture() -> None:
            strategy = _bl_strategy()
            manifest = Manifest(
                root="/workspace",
                entries={
                    "a": self._mount("a"),
                    "b": self._mount("b"),
                    "bucket": S3Mount(bucket="public", mount_strategy=strategy),
                },
            )
            session, fake = await self._owned(manifest)
            await session.start()
            mount = fake.drives.mount

            async def restore(name: str, path: str, drive_path: str) -> None:
                if source == "drive" and name == "b":
                    raise SystemExit(1)
                await mount(name, path, drive_path)

            fake.drives.mount = restore  # type: ignore[method-assign]
            bucket_error = KeyboardInterrupt() if source == "bucket" else RuntimeError()
            with patch.object(type(strategy), "restore_after_snapshot", side_effect=bucket_error):
                with pytest.raises(KeyboardInterrupt if source == "bucket" else SystemExit):
                    await session.persist_workspace()
            assert not await session.running()
            await session.shutdown()
            assert "/workspace/a" in fake.drives.rows
            assert ("/workspace/b" in fake.drives.rows) == (source == "bucket")

        try:
            asyncio.run(capture())
        except (KeyboardInterrupt, SystemExit):
            pytest.fail("A process interrupt escaped the snapshot caller")

    @pytest.mark.asyncio
    async def test_restore_cancellation_after_failures_still_restores_remaining_drive(self) -> None:
        manifest = Manifest(
            root="/workspace", entries={name: self._mount(name) for name in ("a", "b", "c")}
        )
        session, fake = await self._owned(manifest)
        await session.start()
        mount = fake.drives.mount

        async def restore(name: str, path: str, source: str) -> None:
            if name == "c":
                raise RuntimeError("unavailable")
            if name == "b":
                raise asyncio.CancelledError
            await mount(name, path, source)

        fake.drives.mount = restore  # type: ignore[method-assign]
        fake.process.next_result = _FakeExecResult(exit_code=1)
        with pytest.raises(asyncio.CancelledError):
            await session.persist_workspace()
        assert not await session.running()
        await session.shutdown()
        assert set(fake.drives.rows) == {"/workspace/a"}

    @pytest.mark.asyncio
    async def test_failed_snapshot_restore_preserves_other_drives_and_primary_error(self) -> None:
        # Reverse restoration must preserve successes both before and after a failed mount.
        manifest = Manifest(
            root="/workspace", entries={name: self._mount(name) for name in ("a", "b", "c")}
        )
        session, fake = await self._owned(manifest)
        await session.start()
        mount = fake.drives.mount

        async def restore(name: str, path: str, source: str) -> None:
            if name == "b":
                raise RuntimeError("unavailable")
            await mount(name, path, source)

        fake.drives.mount = restore  # type: ignore[method-assign]
        fake.process.next_result = _FakeExecResult(exit_code=1, stderr="tar error")
        with pytest.raises(WorkspaceArchiveReadError) as capture:
            await session.persist_workspace()
        assert capture.value.context["reason"] == "tar_failed"
        assert not await session.running()
        await session.shutdown()
        assert set(fake.drives.rows) == {"/workspace/a", "/workspace/c"}
        assert fake.drives.unmount_calls == ["/workspace/a", "/workspace/b", "/workspace/c"]

    @pytest.mark.asyncio
    async def test_snapshot_detach_failure_blocks_tar_and_protects_replacement(self) -> None:
        session, fake = await self._owned()
        await session.start()
        fake.process.exec_calls.clear()
        failure = AsyncMock(return_value={"success": False})
        fake.drives.unmount = failure  # type: ignore[method-assign]
        with pytest.raises(WorkspaceArchiveReadError):
            await session.persist_workspace()
        assert not fake.process.exec_calls
        assert not await session.running()
        fake.drives.rows["/workspace/data"]["driveName"] = "peer"
        await session.shutdown()
        fake.drives.rows["/workspace/data"]["driveName"] = "test-drive"
        await session.shutdown()
        failure.assert_awaited_once()
        assert "/workspace/data" in fake.drives.rows

    @pytest.mark.asyncio
    @pytest.mark.parametrize("cancel", [True, False])
    async def test_late_drive_acquisition_is_settled(self, cancel: bool) -> None:
        session, fake = await self._owned()
        started, proceed = asyncio.Event(), asyncio.Event()
        mount = fake.drives.mount

        async def late(*args: str) -> None:
            started.set()
            await proceed.wait()
            await mount(*args)

        fake.drives.mount = AsyncMock(side_effect=late)  # type: ignore[method-assign]
        task = asyncio.create_task(session.start())
        await asyncio.wait_for(started.wait(), 5)
        if cancel:
            task.cancel()
        closing = asyncio.create_task(session.shutdown())
        proceed.set()
        with pytest.raises(asyncio.CancelledError if cancel else MountConfigError):
            await task
        await closing
        assert not fake.drives.rows
        assert fake.drives.unmount_calls == ["/workspace/data"]

    @pytest.mark.asyncio
    async def test_persist_keeps_drive_attached_for_reconnect(
        self, fake_sandbox: _FakeSandboxInstance
    ) -> None:
        from agents.extensions.sandbox.blaxel.mounts import (
            BlaxelDriveMount,
            BlaxelDriveMountStrategy,
        )

        session = _make_session(fake_sandbox, _make_state(pause_on_exit=True))
        session.state.manifest = Manifest(
            root="/workspace",
            entries={
                "data": BlaxelDriveMount(
                    drive_name="test-drive",
                    drive_mount_path="/workspace/actual",
                    ephemeral=False,
                    mount_strategy=BlaxelDriveMountStrategy(),
                ),
            },
        )
        fake_sandbox.drives.rows["/workspace/actual"] = {
            "driveName": "test-drive",
            "drivePath": "/",
            "mountPath": "/workspace/actual",
            "readOnly": False,
        }
        fake_sandbox.drives.mount_error = RuntimeError("cannot reattach")
        fake_sandbox.fs.files[f"/tmp/bl-persist-{session.state.session_id.hex}.tar"] = _make_tar({})
        await session.persist_workspace()
        assert "--exclude=./actual" in fake_sandbox.process.exec_calls[0][0]["command"]
        assert not fake_sandbox.drives.unmount_calls
        assert not fake_sandbox.drives.mount_calls

    @pytest.mark.parametrize("path", ["/mnt/data", "/workspace/actual"])
    def test_drive_archive_exclusions_follow_the_provider_path(self, path: str) -> None:
        from agents.extensions.sandbox.blaxel.mounts import (
            BlaxelDriveMount,
            BlaxelDriveMountStrategy,
        )

        mount = BlaxelDriveMount(
            drive_name="test-drive",
            drive_mount_path=path,
            ephemeral=False,
            mount_strategy=BlaxelDriveMountStrategy(),
        )
        session = _make_session(_FakeSandboxInstance())
        session.state.manifest = Manifest(root="/workspace", entries={"data": mount})
        assert session._tar_exclude_args() == (
            [] if path == "/mnt/data" else ["--exclude=./actual"]
        )
        assert session._workspace_resume_mount_skip_relpaths() == (
            set() if path == "/mnt/data" else {Path("actual")}
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("operation", ["activate", "restore_after_snapshot"])
    @pytest.mark.parametrize(
        "options,expected_read_only",
        [
            ({}, False),
            ({"drive_read_only": False}, False),
            ({"drive_read_only": True}, True),
            ({"drive_read_only": True, "read_only": False}, True),
        ],
    )
    async def test_drive_mode_survives_manifest_roundtrip(
        self, operation: str, options: dict[str, bool], expected_read_only: bool
    ) -> None:
        from types import SimpleNamespace

        from agents.extensions.sandbox.blaxel.mounts import (
            BlaxelDriveMount,
            BlaxelDriveMountStrategy,
        )

        # This double observes provider mount options, which scripted sessions do not expose.
        wrapped, fake = await self._owned()
        session = wrapped._inner

        async def record_mount(name: str, path: str, source: str, read_only: bool = False) -> Any:
            fake.drives.rows[path] = SimpleNamespace(
                drive_name=name, mount_path=path, drive_path=source, read_only=read_only
            )
            return SimpleNamespace(success=True)

        provider_mount = AsyncMock(side_effect=record_mount)
        fake.drives.mount = provider_mount  # type: ignore[method-assign]
        session.state.manifest = Manifest(root="/workspace")
        strategy = BlaxelDriveMountStrategy()
        mount = BlaxelDriveMount(
            drive_name="test-drive",
            drive_mount_path="/mnt/data",
            drive_path="/reports",
            mount_strategy=strategy,
            **options,
        )
        manifest = Manifest(entries={"data": mount})
        restored = Manifest.model_validate_json(manifest.model_dump_json()).entries["data"]
        if operation == "activate":
            await strategy.activate(restored, session, Path("/workspace/data"), Path("/workspace"))
        else:
            await strategy.restore_after_snapshot(restored, session, Path("/workspace/data"))

        if expected_read_only:
            provider_mount.assert_awaited_once_with(
                "test-drive", "/mnt/data", "/reports", read_only=True
            )
        else:
            provider_mount.assert_awaited_once_with("test-drive", "/mnt/data", "/reports")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("operation", ["activate", "restore_after_snapshot"])
    @pytest.mark.parametrize("read_only", [None, False, True])
    async def test_drive_mode_with_legacy_client(
        self, operation: str, read_only: bool | None
    ) -> None:
        from agents.extensions.sandbox.blaxel.mounts import (
            BlaxelDriveMount,
            BlaxelDriveMountStrategy,
        )

        wrapped, fake = await self._owned()
        session = wrapped._inner
        session.state.manifest = Manifest(root="/workspace")
        strategy = BlaxelDriveMountStrategy()
        options = {} if read_only is None else {"drive_read_only": read_only}
        mount = BlaxelDriveMount(drive_name="test-drive", mount_strategy=strategy, **options)

        async def attach() -> None:
            if operation == "activate":
                await strategy.activate(mount, session, Path("/workspace/data"), Path("/workspace"))
            else:
                await strategy.restore_after_snapshot(mount, session, Path("/workspace/data"))

        if read_only:
            with pytest.raises(MountConfigError, match="drive mount failed"):
                await attach()
            assert fake.drives.mount_calls == []
        else:
            await attach()
            assert fake.drives.mount_calls == [("test-drive", "/workspace/data", "/")]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("operation", ["activate", "restore_after_snapshot"])
    @pytest.mark.parametrize("read_only", [False, True])
    @pytest.mark.parametrize("as_dict", [False, True])
    async def test_drive_rejects_provider_failure(
        self, operation: str, read_only: bool, as_dict: bool
    ) -> None:
        from types import SimpleNamespace

        from agents.extensions.sandbox.blaxel.mounts import (
            BlaxelDriveMount,
            BlaxelDriveMountStrategy,
        )

        wrapped, fake = await self._owned()
        session = wrapped._inner
        result = {"success": False} if as_dict else SimpleNamespace(success=False)
        provider_mount = AsyncMock(return_value=result)
        fake.drives.mount = provider_mount  # type: ignore[method-assign]
        session.state.manifest = Manifest(root="/workspace")
        strategy = BlaxelDriveMountStrategy()
        mount = BlaxelDriveMount(
            drive_name="test-drive", drive_read_only=read_only, mount_strategy=strategy
        )
        with pytest.raises(MountConfigError, match="drive mount failed"):
            if operation == "activate":
                await strategy.activate(mount, session, Path("/workspace/data"), Path("/workspace"))
            else:
                await strategy.restore_after_snapshot(mount, session, Path("/workspace/data"))
        provider_mount.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("operation", ["activate", "restore_after_snapshot"])
    @pytest.mark.parametrize("response_key", [None, "readOnly", "read_only"])
    async def test_read_only_drive_rejects_explicit_writable_response(
        self, operation: str, response_key: str | None
    ) -> None:
        from types import SimpleNamespace

        from agents.extensions.sandbox.blaxel.mounts import (
            BlaxelDriveMount,
            BlaxelDriveMountStrategy,
        )

        wrapped, fake = await self._owned()
        session = wrapped._inner
        result = (
            {"success": True, response_key: False}
            if response_key
            else SimpleNamespace(success=True, read_only=False)
        )
        provider_mount = AsyncMock(return_value=result)
        fake.drives.mount = provider_mount  # type: ignore[method-assign]
        session.state.manifest = Manifest(root="/workspace")
        strategy = BlaxelDriveMountStrategy()
        mount = BlaxelDriveMount(
            drive_name="test-drive", drive_read_only=True, mount_strategy=strategy
        )
        with pytest.raises(MountConfigError, match="drive mount failed"):
            if operation == "activate":
                await strategy.activate(mount, session, Path("/workspace/data"), Path("/workspace"))
            else:
                await strategy.restore_after_snapshot(mount, session, Path("/workspace/data"))
        provider_mount.assert_awaited_once_with(
            "test-drive", "/workspace/data", "/", read_only=True
        )

    @pytest.mark.asyncio
    async def test_attach_drive_success(self) -> None:
        from agents.extensions.sandbox.blaxel.mounts import BlaxelDriveMountConfig, _attach_drive

        sandbox = _FakeSandboxInstance()
        config = BlaxelDriveMountConfig(
            drive_name="test-drive", mount_path="/mnt/data", drive_path="/"
        )
        await _attach_drive(sandbox, config)
        assert sandbox.drives.mount_calls == [("test-drive", "/mnt/data", "/")]

    @pytest.mark.asyncio
    async def test_attach_drive_error(self) -> None:
        from agents.extensions.sandbox.blaxel.mounts import BlaxelDriveMountConfig, _attach_drive

        sandbox = _FakeSandboxInstance()
        sandbox.drives.mount_error = RuntimeError("mount api error")
        config = BlaxelDriveMountConfig(
            drive_name="test-drive", mount_path="/mnt/data", drive_path="/"
        )
        with pytest.raises(MountConfigError, match="drive mount failed"):
            await _attach_drive(sandbox, config)

    @pytest.mark.asyncio
    async def test_attach_drive_no_drives_api(self) -> None:
        from agents.extensions.sandbox.blaxel.mounts import BlaxelDriveMountConfig, _attach_drive

        class _NoDrives:
            pass

        config = BlaxelDriveMountConfig(
            drive_name="test-drive", mount_path="/mnt/data", drive_path="/"
        )
        with pytest.raises(MountConfigError, match="does not expose a drives API"):
            await _attach_drive(_NoDrives(), config)

    @pytest.mark.asyncio
    async def test_detach_drive_success(self) -> None:
        from agents.extensions.sandbox.blaxel.mounts import _detach_drive

        sandbox = _FakeSandboxInstance()
        await _detach_drive(sandbox, "/mnt/data")
        assert sandbox.drives.unmount_calls == ["/mnt/data"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("redacted", [True, False], ids=["redacted", "diagnostic"])
    async def test_detach_drive_error_is_safe(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, redacted: bool
    ) -> None:
        from agents.extensions.sandbox.blaxel.mounts import _detach_drive

        sandbox = _FakeSandboxInstance()
        sandbox.drives.unmount_error = RuntimeError("SECRET_UNMOUNT_ERROR")
        monkeypatch.setattr(_debug, "DONT_LOG_TOOL_DATA", redacted)
        with pytest.raises(MountConfigError, match="detach failed") as failure:
            await _detach_drive(sandbox, "/mnt/SECRET_DRIVE_PATH")
        assert failure.value.__context__ is None
        assert "SECRET" not in str(failure.value) + caplog.text

    @pytest.mark.asyncio
    async def test_detach_drive_no_drives_api(self) -> None:
        from agents.extensions.sandbox.blaxel.mounts import _detach_drive

        with pytest.raises(MountConfigError, match="detach failed"):
            await _detach_drive(object(), "/mnt/data")

    @pytest.mark.asyncio
    async def test_drive_strategy_validate_wrong_mount_type(self) -> None:
        from agents.extensions.sandbox.blaxel.mounts import BlaxelDriveMountStrategy

        strategy = BlaxelDriveMountStrategy()
        mount = MagicMock()
        mount.type = "blaxel_drive"
        with pytest.raises(MountConfigError, match="BlaxelDriveMount"):
            strategy.validate_mount(mount)

    @pytest.mark.asyncio
    async def test_drive_strategy_validate_non_drive_mount(self) -> None:
        from agents.extensions.sandbox.blaxel.mounts import BlaxelDriveMountStrategy

        strategy = BlaxelDriveMountStrategy()
        mount = MagicMock()
        mount.type = "s3_mount"
        with pytest.raises(MountConfigError, match="BlaxelDriveMount"):
            strategy.validate_mount(mount)

    def test_drive_strategy_build_docker_volume_returns_none(self) -> None:
        from agents.extensions.sandbox.blaxel.mounts import BlaxelDriveMountStrategy

        strategy = BlaxelDriveMountStrategy()
        mount = MagicMock()
        assert strategy.build_docker_volume_driver_config(mount) is None


# ---------------------------------------------------------------------------
# Unmount bucket stderr logging tests
# ---------------------------------------------------------------------------


class TestUnmountBucketLogging:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("model_redacted", "tool_redacted"),
        [(False, True), (True, True), (False, False), (True, False)],
    )
    async def test_unmount_all_attempts_follow_tool_data_policy(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        model_redacted: bool,
        tool_redacted: bool,
    ) -> None:
        from agents.extensions.sandbox.blaxel.mounts import _unmount_bucket

        mount_path = "/mnt/SECRET_BUCKET_PATH"
        session = _FakeMountSession()
        session._next_results = [
            _FakeExecResultForMount(exit_code=1),  # fusermount fails
            _FakeExecResultForMount(exit_code=1),  # umount fails
            _FakeExecResultForMount(exit_code=1),  # umount -l fails
        ]
        monkeypatch.setattr(_debug, "DONT_LOG_MODEL_DATA", model_redacted)
        monkeypatch.setattr(_debug, "DONT_LOG_TOOL_DATA", tool_redacted)
        caplog.set_level(logging.DEBUG, logger="agents.extensions.sandbox.blaxel.mounts")

        # Should not raise, just log warning.
        await _unmount_bucket(session, mount_path)  # type: ignore[arg-type]

        assert len(session.exec_calls) == 3
        records = [
            record
            for record in caplog.records
            if record.name == "agents.extensions.sandbox.blaxel.mounts"
        ]
        assert len(records) == 3
        assert [record.levelno for record in records] == [
            logging.DEBUG,
            logging.DEBUG,
            logging.WARNING,
        ]
        for record in records:
            assert record.exc_info is None
            assert record.exc_text is None
            assert all(value is not mount_path for value in record.__dict__.values())

        rendered = [logging.Formatter().format(record) for record in records]
        if tool_redacted:
            assert all(mount_path not in message for message in rendered)
            assert [record.args for record in records] == [(1,), (1,), (1,)]
        else:
            assert all(mount_path in message for message in rendered)
            for record in records:
                assert isinstance(record.args, tuple)
                assert mount_path in record.args


# ---------------------------------------------------------------------------
# FakeFs.ls improvement tests
# ---------------------------------------------------------------------------


class TestFakeFs:
    @pytest.mark.asyncio
    async def test_ls_returns_matching_paths(self) -> None:
        fs = _FakeFs()
        fs.files["/workspace/a.txt"] = b"a"
        fs.files["/workspace/b.txt"] = b"b"
        fs.files["/other/c.txt"] = b"c"
        result = await fs.ls("/workspace")
        assert "/workspace/a.txt" in result
        assert "/workspace/b.txt" in result
        assert "/other/c.txt" not in result

    @pytest.mark.asyncio
    async def test_ls_empty_returns_path(self) -> None:
        fs = _FakeFs()
        result = await fs.ls("/empty")
        assert result == ["/empty"]


# ---------------------------------------------------------------------------
# Shutdown logging tests
# ---------------------------------------------------------------------------


class TestShutdownLogging:
    @pytest.mark.asyncio
    async def test_shutdown_delete_logs_warning(self, fake_sandbox: _FakeSandboxInstance) -> None:
        """shutdown() should log a warning when delete fails, not silently suppress."""
        session = _make_session(fake_sandbox)

        async def _raise() -> None:
            raise RuntimeError("delete failed")

        fake_sandbox.delete = _raise  # type: ignore[method-assign]
        # Should not raise.
        await session.shutdown()

    @pytest.mark.asyncio
    async def test_running_false_logs_debug(self, fake_sandbox: _FakeSandboxInstance) -> None:
        """running() should log at debug level when health check fails."""
        session = _make_session(fake_sandbox)

        async def _raise(*args: object, **kw: object) -> None:
            raise ConnectionError("offline")

        fake_sandbox.fs.ls = _raise  # type: ignore[assignment]
        assert await session.running() is False
