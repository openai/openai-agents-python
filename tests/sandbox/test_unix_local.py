from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from collections.abc import Awaitable
from pathlib import Path, PurePath
from types import SimpleNamespace
from typing import Any, Literal, cast

import pytest

from agents import RunConfig, Runner
from agents.editor import ApplyPatchOperation
from agents.sandbox import (
    LocalSnapshotSpec,
    SandboxAgent,
    SandboxConcurrencyLimits,
    SandboxPathGrant,
    SandboxRunConfig,
)
from agents.sandbox.apply_patch import WorkspaceEditor
from agents.sandbox.capabilities import Shell
from agents.sandbox.entries import File, LocalDir
from agents.sandbox.errors import (
    ApplyPatchDiffError,
    ExecNonZeroError,
    ExecTimeoutError,
    ExecTransportError,
    LocalDirReadError,
    PtySessionNotFoundError,
    WorkspaceArchiveWriteError,
)
from agents.sandbox.manifest import Environment, Manifest
from agents.sandbox.sandboxes import _unix_local_files, unix_local as unix_local_module
from agents.sandbox.sandboxes.unix_local import (
    UnixLocalSandboxClient,
    UnixLocalSandboxSession,
    UnixLocalSandboxSessionState,
    _UnixPtyProcessEntry,
)
from agents.sandbox.session import BaseSandboxSession, CallbackSink, Instrumentation
from agents.sandbox.session.runtime_helpers import WORKSPACE_FINGERPRINT_HELPER, RuntimeHelperScript
from agents.sandbox.snapshot import (
    LocalSnapshot,
    NoopSnapshot,
    NoopSnapshotSpec,
    SnapshotBase,
    SnapshotSpec,
)
from agents.sandbox.types import ExecResult, Permissions, User
from agents.testing import ScriptedModel, assistant_message, function_call
from tests.sandbox._filesystem_test_session import FilesystemTestSandboxSession


class _RecordingUnixLocalSession(UnixLocalSandboxSession):
    def __init__(self, root: Path) -> None:
        super().__init__(
            state=UnixLocalSandboxSessionState(
                manifest=Manifest(root=str(root)),
                snapshot=NoopSnapshot(id="noop"),
            )
        )
        self.exec_commands: list[tuple[str, ...]] = []

    async def _exec_internal(
        self,
        *command: str | Path,
        timeout: float | None = None,
    ) -> ExecResult:
        _ = timeout
        self.exec_commands.append(tuple(str(part) for part in command))
        return ExecResult(stdout=b"", stderr=b"", exit_code=0)


@pytest.mark.asyncio
async def test_unix_local_start_cancellation_waits_for_workspace_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    client = UnixLocalSandboxClient(inherit_host_environment=False)
    session = await client.create(manifest=Manifest(root=str(workspace)))
    started = threading.Event()
    release = threading.Event()
    mkdir = Path.mkdir

    def slow_mkdir(path: Path, *args: object, **kwargs: object) -> None:
        if path == workspace:
            started.set()
            assert release.wait(timeout=5)
        mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", slow_mkdir)
    task = asyncio.create_task(session.start())
    try:
        while not started.is_set():
            if task.done():
                await task
                pytest.fail("start did not create the workspace")
            await asyncio.sleep(0.005)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        assert not workspace.exists()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert workspace.is_dir()
        assert not await session.running()
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        await session.shutdown()


@pytest.mark.requires_native_macos_sandbox
def test_unix_local_non_interactive_commands_leave_host_stdin_unread(tmp_path: Path) -> None:
    # Give the host a real pipe without replacing the test runner's stdin.
    host = """
import asyncio
import sys

from agents.sandbox import Manifest
from agents.sandbox.sandboxes.unix_local import UnixLocalSandboxClient


async def main():
    client = UnixLocalSandboxClient(inherit_host_environment=False)
    async with await client.create(manifest=Manifest(root=sys.argv[1])) as session:
        result = await session.exec("cat", shell=False)
        assert result.exit_code == 0 and result.stdout == b"", result

        update = await session.pty_exec_start("cat", shell=False, tty=False)
        assert update.exit_code == 0 and update.output == b"", update

        sys.stdout.buffer.write(sys.stdin.buffer.read())


asyncio.run(main())
"""
    payload = b"input for the host\n"
    result = subprocess.run(
        [sys.executable, "-c", host, str(tmp_path / "workspace")],
        input=payload,
        capture_output=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == payload


@pytest.mark.requires_native_macos_sandbox
@pytest.mark.asyncio
async def test_local_dir_stages_executable_helpers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    scripts = tmp_path / "skills/report/scripts"
    scripts.mkdir(parents=True)
    helper = scripts / "run.sh"
    helper.write_bytes(b"#!/bin/sh\necho report-ok\n")
    helper.chmod(0o755)
    private = scripts / "private"
    private.write_bytes(b"#!/bin/sh\n")
    private.chmod(0o700)
    notes = scripts / "notes"
    notes.touch(mode=0o644)

    root = tmp_path / "workspace"
    manifest = Manifest(root=str(root), entries={".agents": LocalDir(src=Path("skills"))})
    client = UnixLocalSandboxClient(inherit_host_environment=False)
    async with await client.create(manifest=manifest) as session:
        result = await session.exec("./.agents/report/scripts/run.sh")
        assert result.exit_code == 0
        assert result.stdout == b"report-ok\n"
        copied = root / ".agents/report/scripts"
        ordinary = stat.S_IMODE((copied / "notes").stat().st_mode)
        assert ordinary & 0o111 == 0
        assert stat.S_IMODE((copied / "run.sh").stat().st_mode) == ordinary | 0o111
        assert stat.S_IMODE((copied / "private").stat().st_mode) == ordinary | 0o100


@pytest.mark.asyncio
@pytest.mark.parametrize("exclude_first", [False, True])
async def test_unix_local_snapshot_round_trips_hardlinks(
    tmp_path: Path, exclude_first: bool
) -> None:
    workspace = tmp_path / "workspace"
    client = UnixLocalSandboxClient(inherit_host_environment=False)
    session = await client.create(
        manifest=Manifest(root=str(workspace)),
        snapshot=LocalSnapshotSpec(base_path=tmp_path / "snapshots"),
    )
    await session.start()
    first = workspace / "a.py"
    second = workspace / "b.py"
    first.write_bytes(b"VALUE = 1\n")
    first.chmod(0o755)
    os.link(first, second)
    (workspace / "link.py").symlink_to("b.py")
    (workspace / "copy.py").write_bytes(b"independent\n")
    if exclude_first:
        session.register_persist_workspace_skip_path("a.py")
    await session.stop()
    archive = await session.state.snapshot.restore()
    try:
        with tarfile.open(fileobj=archive) as tar:
            members = {member.name: member for member in tar.getmembers()}
        assert members["./b.py"].isreg()
        assert members["./link.py"].issym()
        if exclude_first:
            assert "./a.py" not in members
        else:
            assert members["./a.py"].isreg()
    finally:
        archive.close()

    # Prove that resume actually restores the snapshot, not the surviving workspace.
    second.write_bytes(b"changed after snapshot\n")
    (workspace / "stale.txt").write_bytes(b"remove on resume")
    resumed = await client.resume(session.state)
    try:
        await resumed.start()
        assert second.read_bytes() == b"VALUE = 1\n"
        assert second.stat().st_mode & 0o777 == 0o755
        assert (workspace / "copy.py").read_bytes() == b"independent\n"
        assert (workspace / "link.py").is_symlink()
        assert (workspace / "link.py").read_bytes() == b"VALUE = 1\n"
        assert not (workspace / "stale.txt").exists()
        if exclude_first:
            assert not first.exists()
        else:
            assert first.read_bytes() == b"VALUE = 1\n"
            assert first.stat().st_ino != second.stat().st_ino
    finally:
        await resumed.shutdown()
        await session.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("target_kind", ["directory", "file", "missing"])
async def test_unix_local_snapshot_resume_removes_stale_link_without_following_target(
    tmp_path: Path, target_kind: str
) -> None:
    workspace = tmp_path / "workspace"
    external = tmp_path / "external"
    external.mkdir()
    sentinel = external / "keep.txt"
    sentinel.write_bytes(b"external data")
    target = external if target_kind == "directory" else external / target_kind
    if target_kind == "file":
        target.write_bytes(b"external file")
    client = UnixLocalSandboxClient(inherit_host_environment=False)
    session = await client.create(
        manifest=Manifest(
            root=str(workspace), extra_path_grants=(SandboxPathGrant(path=str(external)),)
        ),
        snapshot=LocalSnapshotSpec(base_path=tmp_path / "snapshots"),
    )
    await session.start()
    (workspace / "original.txt").write_bytes(b"snapshot content")
    await session.stop()
    (workspace / "original.txt").write_bytes(b"changed after snapshot")
    stale_link = workspace / "stale-link"
    stale_link.symlink_to(target, target_is_directory=target_kind == "directory")
    resumed = await client.resume(session.state)
    try:
        await resumed.start()
        assert (workspace / "original.txt").read_bytes() == b"snapshot content"
        assert sentinel.read_bytes() == b"external data"
        if target_kind == "file":
            assert target.read_bytes() == b"external file"
        elif target_kind == "missing":
            assert not target.exists()
        assert not stale_link.is_symlink()
        assert not stale_link.exists()
    finally:
        await resumed.shutdown()
        await session.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_kind", ["hardlink", "external_symlink", "invalid_tar"])
async def test_unix_local_resume_rejects_invalid_snapshot_before_clearing_workspace(
    tmp_path: Path, invalid_kind: str
) -> None:
    workspace = tmp_path / "workspace"
    client = UnixLocalSandboxClient(inherit_host_environment=False)
    session = await client.create(
        manifest=Manifest(root=str(workspace)),
        snapshot=LocalSnapshotSpec(base_path=tmp_path / "snapshots"),
    )
    await session.start()
    (workspace / "keep.txt").write_bytes(b"live workspace")
    archive = io.BytesIO()
    if invalid_kind == "invalid_tar":
        archive.write(b"not a tar archive")
    else:
        with tarfile.open(fileobj=archive, mode="w") as tar:
            member = tarfile.TarInfo("link")
            member.type = tarfile.LNKTYPE if invalid_kind == "hardlink" else tarfile.SYMTYPE
            member.linkname = "keep.txt" if invalid_kind == "hardlink" else "../outside"
            tar.addfile(member)
    archive.seek(0)
    await session.state.snapshot.persist(archive)
    archive.close()

    resumed = await client.resume(session.state)
    try:
        with pytest.raises(WorkspaceArchiveWriteError):
            await resumed.start()
        assert (workspace / "keep.txt").read_bytes() == b"live workspace"
        assert sorted(path.name for path in workspace.iterdir()) == ["keep.txt"]
        assert not await resumed.running()
    finally:
        await resumed.shutdown()
        await session.shutdown()


@pytest.mark.asyncio
async def test_unix_local_resume_cancellation_waits_for_archive_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    client = UnixLocalSandboxClient(inherit_host_environment=False)
    session = await client.create(
        manifest=Manifest(root=str(workspace)),
        snapshot=LocalSnapshotSpec(base_path=tmp_path / "snapshots"),
    )
    await session.start()
    (workspace / "keep.txt").write_bytes(b"live workspace")
    await session.stop()
    archive = await session.state.snapshot.restore()
    started = threading.Event()
    release = threading.Event()
    events: list[str] = []
    validate = unix_local_module.validate_tarfile

    async def restore(self: LocalSnapshot, **kwargs: object) -> io.IOBase:
        return archive

    def slow_validate(tar: tarfile.TarFile, **kwargs: object) -> None:
        started.set()
        assert release.wait(timeout=5)
        validate(tar, allow_external_symlink_targets=False)
        events.append("validated")

    monkeypatch.setattr(LocalSnapshot, "restore", restore)
    monkeypatch.setattr(unix_local_module, "validate_tarfile", slow_validate)
    resumed = await client.resume(session.state)
    task = asyncio.create_task(resumed.start())
    try:
        while not started.is_set():
            if task.done():
                await task
                pytest.fail("resume did not validate the archive")
            await asyncio.sleep(0.005)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        assert not archive.closed
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert events == ["validated"]
        assert archive.closed
        assert (workspace / "keep.txt").read_bytes() == b"live workspace"
    finally:
        release.set()
        await resumed.shutdown()
        await session.shutdown()


@pytest.mark.asyncio
async def test_unix_local_inherits_host_environment_by_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(unix_local_module.sys, "platform", "linux")
    monkeypatch.setenv("OPENAI_API_KEY", "host-secret")
    monkeypatch.setenv("LC_MESSAGES", "C")
    monkeypatch.setenv("LC_PRIVATE_TOKEN", "locale-secret")
    workspace = tmp_path / "workspace"
    manifest = Manifest(
        root=str(workspace),
        environment=Environment(
            value={
                "HOME": "/manifest-home",
                "LC_CTYPE": "POSIX",
                "MANIFEST_ONLY": "configured",
            }
        ),
    )

    async with await UnixLocalSandboxClient().create(
        manifest=manifest, snapshot=None, options=None
    ) as session:
        result = await session.exec(
            "sh",
            "-c",
            "printf '%s|%s|%s|%s|%s|%s|%s' "
            '"${OPENAI_API_KEY-unset}" "$MANIFEST_ONLY" "$HOME" '
            '"${PATH:+set}" "$LC_MESSAGES" "$LC_CTYPE" '
            '"${LC_PRIVATE_TOKEN-unset}"',
            shell=False,
        )

    assert result.exit_code == 0
    assert result.stdout.decode() == (
        f"host-secret|configured|{workspace}|set|C|POSIX|locale-secret"
    )


@pytest.mark.asyncio
async def test_unix_local_uses_default_allowlist_when_inheritance_is_disabled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(unix_local_module.sys, "platform", "linux")
    monkeypatch.setenv("HOST_ONLY_VALUE", "host-value")
    monkeypatch.setenv("LC_MESSAGES", "C")
    monkeypatch.setenv("LC_PRIVATE_TOKEN", "locale-secret")
    manifest = Manifest(root=str(tmp_path / "workspace"))
    isolated_client = UnixLocalSandboxClient(inherit_host_environment=False)

    async with await isolated_client.create(
        manifest=manifest, snapshot=None, options=None
    ) as session:
        created = await session.exec(
            "sh",
            "-c",
            "printf '%s|%s|%s' "
            '"${HOST_ONLY_VALUE-unset}" "$LC_MESSAGES" '
            '"${LC_PRIVATE_TOKEN-unset}"',
            shell=False,
        )
        state = session.state

    payload = isolated_client.serialize_session_state(state)
    assert "inherit_host_environment" not in payload
    assert "host_environment_allowlist" not in payload
    assert created.stdout == b"unset|C|unset"

    async with await isolated_client.resume(state) as resumed:
        isolated_after_resume = await resumed.exec(
            "sh", "-c", 'printf "%s" "${HOST_ONLY_VALUE-unset}"', shell=False
        )
    assert isolated_after_resume.stdout == b"unset"

    async with await UnixLocalSandboxClient().resume(state) as resumed_with_default:
        inherited_after_resume = await resumed_with_default.exec(
            "sh", "-c", 'printf "%s" "${HOST_ONLY_VALUE-unset}"', shell=False
        )
    assert inherited_after_resume.stdout == b"host-value"


@pytest.mark.asyncio
async def test_unix_local_uses_custom_host_environment_allowlist(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(unix_local_module.sys, "platform", "linux")
    monkeypatch.setenv("CUSTOM_ALLOWED", "allowed-value")
    monkeypatch.setenv("HOST_ONLY_VALUE", "host-value")
    manifest = Manifest(root=str(tmp_path / "workspace"))
    client = UnixLocalSandboxClient(
        inherit_host_environment=False,
        host_environment_allowlist={"PATH", "CUSTOM_ALLOWED"},
    )

    async with await client.create(manifest=manifest, snapshot=None, options=None) as session:
        result = await session.exec(
            "sh",
            "-c",
            'printf \'%s|%s\' "$CUSTOM_ALLOWED" "${HOST_ONLY_VALUE-unset}"',
            shell=False,
        )
        state = session.state

    assert result.stdout == b"allowed-value|unset"

    async with await client.resume(state) as resumed:
        resumed_result = await resumed.exec(
            "sh",
            "-c",
            'printf \'%s|%s\' "$CUSTOM_ALLOWED" "${HOST_ONLY_VALUE-unset}"',
            shell=False,
        )

    assert resumed_result.stdout == b"allowed-value|unset"


async def _wait_for_exec_file(path: Path) -> str:
    for _ in range(500):
        if path.exists() and (text := path.read_text()):
            return text
        await asyncio.sleep(0.01)
    pytest.fail(f"Command did not publish {path.name}")


async def _cancelled_exec(command: Awaitable[ExecResult]) -> asyncio.CancelledError:
    # Python 3.10 loses the message when a cancelled Task is awaited across a task boundary.
    with pytest.raises(asyncio.CancelledError) as cancelled:
        await command
    return cancelled.value


async def _wait_for_exec_exit(pid: int, *, orphan: bool = False) -> None:
    for _ in range(500):
        try:
            os.kill(pid, 0)
            # A container's PID 1 may never reap an adopted grandchild.
            if orphan and sys.platform == "linux":
                with contextlib.suppress(FileNotFoundError):
                    if Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z":
                        return
        except ProcessLookupError:
            return
        await asyncio.sleep(0.01)
    pytest.fail(f"Process {pid} did not exit")


@pytest.mark.asyncio
@pytest.mark.requires_native_macos_sandbox
@pytest.mark.parametrize("during_start", [False, True], ids=["running", "connecting-pipes"])
async def test_unix_local_exec_cancellation_stops_only_its_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, during_start: bool
) -> None:
    # Only a real shell can demonstrate group termination and reaping across pipe setup.
    workspace = tmp_path / "workspace"
    client = UnixLocalSandboxClient()
    async with await client.create(manifest=Manifest(root=str(workspace))) as session:
        survivor = asyncio.create_task(
            session.exec(
                "echo ready > ready; while [ ! -f release ]; do sleep 0.02; done; echo done",
                timeout=10,
            )
        )
        release = asyncio.Event()
        task = None
        child = None
        try:
            await _wait_for_exec_file(workspace / "ready")
            loop = asyncio.get_running_loop()
            connected = asyncio.Event()
            if during_start:
                # Pause the real asyncio transport before it hands the Process to the caller.
                connect = loop.connect_read_pipe

                async def pause_pipe(*args: Any, **kwargs: Any) -> Any:
                    connected.set()
                    await release.wait()
                    return await connect(*args, **kwargs)

                monkeypatch.setattr(loop, "connect_read_pipe", pause_pipe)
            else:
                communicate = asyncio.subprocess.Process.communicate

                async def observe_running(proc: asyncio.subprocess.Process) -> tuple[bytes, bytes]:
                    connected.set()
                    return await communicate(proc)

                monkeypatch.setattr(asyncio.subprocess.Process, "communicate", observe_running)

            task = asyncio.create_task(
                _cancelled_exec(session.exec("sleep 30 & echo $$ $! > pids; wait", timeout=20))
            )
            await asyncio.wait_for(connected.wait(), timeout=5)
            parent, child = map(int, (await _wait_for_exec_file(workspace / "pids")).split())
            assert os.getpgid(child) == parent
            task.cancel("first")
            await asyncio.sleep(0)
            task.cancel("second")
            release.set()
            assert (await asyncio.wait({task}, timeout=3))[0]
            assert (await task).args == ("first",)
            with pytest.raises(ProcessLookupError):
                os.kill(parent, 0)
            await _wait_for_exec_exit(child, orphan=True)
            child = None
            (workspace / "release").touch()
            assert (await survivor).stdout == b"done\n"
        finally:
            release.set()
            (workspace / "release").touch()
            if child is not None:
                with contextlib.suppress(ProcessLookupError):
                    if os.getpgid(child) == parent:
                        os.kill(child, signal.SIGKILL)
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            await asyncio.gather(survivor, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.requires_native_macos_sandbox
@pytest.mark.parametrize("exit_first", [False, True], ids=["live", "exited"])
async def test_unix_local_exec_cancellation_with_detached_pipe_holder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exit_first: bool
) -> None:
    # A real detached job holds both pipes open even when the direct child exits.
    workspace = tmp_path / "workspace"
    client = UnixLocalSandboxClient()
    async with await client.create(manifest=Manifest(root=str(workspace))) as session:
        command = """
import os, subprocess, time
child = subprocess.Popen(["sleep", "30"], start_new_session=True)
with open("pids", "w") as f:
    print(os.getpid(), child.pid, file=f)
"""
        if not exit_first:
            command += "time.sleep(30)"
        task = asyncio.create_task(
            _cancelled_exec(session.exec(sys.executable, "-I", "-S", "-c", command, shell=False))
        )
        detached = None
        try:
            parent, detached = map(int, (await _wait_for_exec_file(workspace / "pids")).split())
            assert os.getpgid(detached) == detached
            if exit_first:
                await _wait_for_exec_exit(parent)

            signals = []
            killpg = os.killpg

            def observe_signal(pgid: int, sig: int) -> None:
                signals.append(pgid)
                if not exit_first and pgid == parent:
                    killpg(pgid, sig)
                    asyncio.get_running_loop().call_soon(task.cancel, "second")
                    raise OSError("cleanup failed after signaling")

            monkeypatch.setattr(os, "killpg", observe_signal)
            task.cancel("first")
            assert (await asyncio.wait({task}, timeout=3))[0]
            assert (await task).args == ("first",)
            assert signals == ([] if exit_first else [parent])
            with pytest.raises(ProcessLookupError):
                os.kill(parent, 0)
            os.kill(detached, 0)
        finally:
            if detached is not None:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(detached, signal.SIGKILL)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.requires_native_macos_sandbox
@pytest.mark.parametrize("cancel_after_timeout", [False, True])
async def test_unix_local_exec_timeout_still_stops_child_after_shell_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel_after_timeout: bool
) -> None:
    workspace = tmp_path / "workspace"
    async with await UnixLocalSandboxClient().create(
        manifest=Manifest(root=str(workspace))
    ) as session:
        # A background job holds stdout open after the shell exits. The command timeout
        # still applies to this group even though cancellation requires a live leader.
        command = "sleep 30 & echo $$ $! > pids; exit 0"
        if cancel_after_timeout:
            # Queue cancellation as soon as the real timeout has won, before the
            # event loop can forward that outcome across a task boundary.
            wait_for = asyncio.wait_for

            async def cancel_on_expiry(*args: Any, **kwargs: Any) -> Any:
                try:
                    return await wait_for(*args, **kwargs)
                except asyncio.TimeoutError:
                    asyncio.get_running_loop().call_soon(task.cancel, "late")
                    raise

            monkeypatch.setattr(asyncio, "wait_for", cancel_on_expiry)
        task = asyncio.create_task(session.exec(command, timeout=0.5))
        try:
            with pytest.raises((ExecTimeoutError, asyncio.CancelledError)) as error:
                await task
            if not cancel_after_timeout:
                assert isinstance(error.value, ExecTimeoutError)
                assert error.value.timeout_s == 0.5
            parent, child = map(int, (workspace / "pids").read_text().split())
            with pytest.raises(ProcessLookupError):
                os.kill(parent, 0)
            await _wait_for_exec_exit(child, orphan=True)
        finally:
            if (workspace / "pids").exists():
                parent, child = map(int, (workspace / "pids").read_text().split())
                with contextlib.suppress(ProcessLookupError):
                    if os.getpgid(child) == parent:
                        os.kill(child, signal.SIGKILL)


@pytest.mark.asyncio
@pytest.mark.requires_native_macos_sandbox
@pytest.mark.parametrize(
    "shell",
    [
        pytest.param(True, id="default-shell"),
        pytest.param(
            ["bash", "-c"],
            id="custom-bash",
            marks=pytest.mark.skipif(shutil.which("bash") is None, reason="bash is unavailable"),
        ),
        pytest.param(
            [shutil.which("bash") or "/bin/bash", "-lc"],
            id="absolute-login-shell",
            marks=pytest.mark.skipif(shutil.which("bash") is None, reason="bash is unavailable"),
        ),
    ],
)
async def test_unix_local_exec_preserves_absolute_command_in_shell_source(
    tmp_path: Path,
    shell: bool | list[str],
) -> None:
    workspace = tmp_path / "workspace"
    client = UnixLocalSandboxClient(inherit_host_environment=False)
    async with await client.create(manifest=Manifest(root=str(workspace))) as session:
        script = workspace / "pwd"
        script.write_text('#!/bin/sh\nprintf "fixture:%s\\n" "$*"\n', encoding="utf-8")
        script.chmod(0o755)

        result = await session.exec(f"{shlex.quote(str(script))} -P", shell=shell, timeout=5)

    assert result.exit_code == 0
    assert result.stdout == b"fixture:-P\n"
    # macOS confinement can block bash's login profile even when the command succeeds.
    if (
        sys.platform == "darwin"
        and isinstance(shell, list)
        and Path(shell[0]).name == "bash"
        and shell[1] == "-lc"
    ):
        assert result.stderr in (
            b"",
            f"{shell[0]}: /etc/profile: Operation not permitted\n".encode(),
        )
    else:
        assert result.stderr == b""


@pytest.mark.asyncio
@pytest.mark.requires_native_macos_sandbox
async def test_unix_local_exec_rebases_path_argument_after_non_shell_c(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    client = UnixLocalSandboxClient(inherit_host_environment=False)
    async with await client.create(manifest=Manifest(root=str(workspace))) as session:
        note = workspace / "note.txt"
        note.write_bytes(b"fixture-data\n")

        result = await session.exec("wc", "-c", str(note), shell=False, timeout=5)

    assert result.exit_code == 0
    assert result.stdout.split() == [b"13", b"note.txt"]
    assert result.stderr == b""


@pytest.mark.asyncio
@pytest.mark.requires_native_macos_sandbox
async def test_unix_local_exec_preserves_shell_positional_arguments_with_quoted_root(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace's files"
    client = UnixLocalSandboxClient(inherit_host_environment=False)
    async with await client.create(manifest=Manifest(root=str(workspace))) as session:
        script = workspace / "run.sh"
        script.write_text(
            '#!/bin/sh\nprintf "fixture:%s|%s|%s\\n" "$1" "$2" "$3"\ncat "$2"\n',
            encoding="utf-8",
        )
        script.chmod(0o755)
        note = workspace / "note.txt"
        note.write_text("fixture-data\n", encoding="utf-8")

        result = await session.exec(
            "sh",
            "-c",
            f'{shlex.quote(str(script))} "$0" "$1" "$2"',
            "fixture-shell",
            str(note),
            "literal's value",
            shell=False,
            timeout=5,
        )

    assert result.exit_code == 0
    assert result.stdout == b"fixture:fixture-shell|note.txt|literal's value\nfixture-data\n"
    assert result.stderr == b""


@pytest.mark.asyncio
@pytest.mark.requires_native_macos_sandbox
async def test_unix_local_shell_tool_preserves_absolute_command_in_shell_source(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    client = UnixLocalSandboxClient(inherit_host_environment=False)
    async with await client.create(manifest=Manifest(root=str(workspace))) as session:
        script = workspace / "pwd"
        script.write_text('#!/bin/sh\nprintf "fixture:%s\\n" "$*"\n', encoding="utf-8")
        script.chmod(0o755)
        model = ScriptedModel(
            [
                [
                    function_call(
                        "exec_command",
                        {"cmd": f"{shlex.quote(str(script))} -P"},
                        call_id="call_1",
                    )
                ],
                [assistant_message("done")],
            ]
        )
        agent = SandboxAgent(name="worker", model=model, capabilities=[Shell()])

        result = await Runner.run(
            agent,
            "run fixture",
            run_config=RunConfig(tracing_disabled=True, sandbox=SandboxRunConfig(session=session)),
        )

    outputs = [
        item["output"]
        for item in result.to_input_list()
        if isinstance(item, dict) and item.get("type") == "function_call_output"
    ]
    assert len(outputs) == 1
    assert isinstance(outputs[0], str)
    assert "Process exited with code 0\nOutput:\nfixture:-P\n" in outputs[0]


def test_unix_local_rejects_invalid_host_environment_allowlist_configuration() -> None:
    with pytest.raises(
        ValueError,
        match="host_environment_allowlist requires inherit_host_environment=False",
    ):
        UnixLocalSandboxClient(host_environment_allowlist={"PATH"})

    with pytest.raises(
        TypeError,
        match="host_environment_allowlist must be a collection of variable names",
    ):
        UnixLocalSandboxClient(
            inherit_host_environment=False,
            host_environment_allowlist="PATH",
        )


@pytest.fixture
def local_dir_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    source = tmp_path / "source"
    source.mkdir()
    (source / "note").write_bytes(b"private")

    if sys.platform == "darwin" and os.getenv("OPENAI_AGENTS_TEST_IN_CODEX_SANDBOX") == "1":
        # Nested sandbox-exec is unavailable under Codex. Apply the real metadata locally.
        async def apply_mode(
            self: UnixLocalSandboxSession, *command: str, timeout: float | None = None
        ) -> ExecResult:
            assert command[0] == "chmod"
            Path(command[2]).chmod(int(command[1], 8))
            return ExecResult(stdout=b"", stderr=b"", exit_code=0)

        monkeypatch.setattr(UnixLocalSandboxSession, "_exec_internal", apply_mode)
    return source


@pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses directory write permissions")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode,deny",
    [(0o555, False), (0o444, False), (0o755, False), (0o555, True)],
    ids=["read-only", "no-search", "writable", "chmod-failed"],
)
async def test_runner_removes_populated_local_dir_after_failed_start(
    tmp_path: Path, local_dir_source: Path, mode: int, deny: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    if deny:
        (local_dir_source / "nested").mkdir()
        (local_dir_source / "nested/private").write_bytes(b"removable")

        def refuse_chmod(fd: int, mode: int) -> None:
            raise PermissionError("cannot restore access")

        monkeypatch.setattr(os, "fchmod", refuse_chmod)

    config = SandboxRunConfig(
        client=UnixLocalSandboxClient(inherit_host_environment=False),
        snapshot=NoopSnapshotSpec(),
        concurrency_limits=SandboxConcurrencyLimits(manifest_entries=1),
        manifest=Manifest(
            entries={
                # A staged sibling receives its own chmod after the write and before sealing.
                "data/locked/extra": File(
                    content=b"extra", permissions=Permissions.from_mode(0o600)
                ),
                # On case-insensitive volumes LocalDir overwrites this same file as note.
                "data/locked/Note": File(content=b"old"),
                "data/locked": LocalDir(
                    src=Path("source"), permissions=Permissions.from_mode(mode)
                ),
                "later": LocalDir(src=Path("missing")),
            }
        ),
    )
    agent = SandboxAgent(name="worker", model=ScriptedModel([]))
    with pytest.raises(LocalDirReadError) as caught:
        await Runner.run(agent, "go", run_config=RunConfig(sandbox=config, tracing_disabled=True))
    assert caught.value.context["reason"] == "path_not_found"
    assert Path(str(caught.value.context["src"])).name == "missing"
    assert (local_dir_source / "note").read_bytes() == b"private"
    if deny:
        (locked,) = tmp_path.glob("sandbox-local-*/data/locked")
        assert stat.S_IMODE(locked.stat().st_mode) == mode
        locked.chmod(0o755)
        assert (locked / "note").read_bytes() == b"private"
        assert list((locked / "nested").iterdir()) == []
    else:
        assert list(tmp_path.iterdir()) == [local_dir_source]


@pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses directory read permissions")
@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["repaired", "replaced", "partial"])
async def test_failed_start_retries_delete_after_permission_repair(
    tmp_path: Path, local_dir_source: Path, change: str
) -> None:
    client = UnixLocalSandboxClient(inherit_host_environment=False)
    manifest = _failing_local_dir_manifest(0)
    if change == "partial":
        manifest.entries = {
            "other": LocalDir(src=Path("source"), permissions=Permissions.from_mode(0)),
            **manifest.entries,
        }
    session = await client.create(manifest=manifest)
    root = Path(session.state.manifest.root)
    locked = root / "locked"
    with pytest.raises(LocalDirReadError):
        await session.start()
    await session.shutdown()
    await client.delete(session)
    assert stat.S_IMODE(locked.stat().st_mode) == 0
    locked.chmod(0o755)
    assert (locked / "note").read_bytes() == b"private"
    if change == "replaced":
        locked.rename(tmp_path / "original")
        locked.mkdir()
        (locked / "note").write_bytes(b"replacement")
    await client.delete(session)
    if change == "replaced":
        assert (locked / "note").read_bytes() == b"replacement"
        return
    if change == "partial":
        assert not locked.exists()
        (root / "other").chmod(0o755)
        await client.delete(session)
    assert not root.exists()


@pytest.mark.asyncio
async def test_failed_start_preserves_same_inode_bind_mount(
    local_dir_source: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = UnixLocalSandboxClient(inherit_host_environment=False)
    session = await client.create(manifest=_failing_local_dir_manifest())
    locked = Path(session.state.manifest.root) / "locked"
    with pytest.raises(LocalDirReadError):
        await session.start()
    await session.shutdown()
    mounted = locked.stat()

    # Simulate the kernel's mount IDs without requiring a privileged bind mount.
    def mount_id(fd: int) -> bytes:
        return b"external" if os.path.samestat(os.fstat(fd), mounted) else b"workspace"

    monkeypatch.setattr(_unix_local_files, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(
        _unix_local_files._WorkspaceRollback, "_linux_mount_id", staticmethod(mount_id)
    )
    try:
        await client.delete(session)
        assert stat.S_IMODE(locked.stat().st_mode) == 0o555
        assert (locked / "note").read_bytes() == b"private"
    finally:
        if locked.is_dir():
            locked.chmod(0o755)


@pytest.mark.asyncio
async def test_failed_start_preserves_recreated_directory(
    local_dir_source: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Keep track of real directory handles because inode reuse after rmdir is filesystem-specific.
    opened: set[int] = set()
    original_open = os.open

    def capture_open(*args: Any, **kwargs: Any) -> int:
        fd = original_open(*args, **kwargs)
        opened.add(fd)
        return fd

    monkeypatch.setattr(os, "open", capture_open)
    (local_dir_source / "nested").mkdir()
    (local_dir_source / "note").rename(local_dir_source / "nested/note")
    client = UnixLocalSandboxClient(inherit_host_environment=False)
    session = await client.create(manifest=_failing_local_dir_manifest())
    locked = Path(session.state.manifest.root) / "locked"
    with pytest.raises(LocalDirReadError):
        await session.start()
    await session.shutdown()
    nested = locked / "nested"
    original = nested.stat()
    locked.chmod(0o755)
    (nested / "note").unlink()
    nested.rmdir()
    nested.mkdir()
    locked.chmod(0o555)

    def retained() -> bool:
        for fd in opened:
            with contextlib.suppress(OSError):
                if os.path.samestat(original, os.fstat(fd)):
                    return True
        return False

    try:
        # A mount can block the first deletion attempt until the caller detaches it.
        with monkeypatch.context() as mounts:
            mounts.setattr(UnixLocalSandboxSession, "_has_attached_workspace_mount", lambda _: True)
            await client.delete(session)
        assert retained()
        await client.delete(session)
        assert not retained()
        assert nested.is_dir()
        assert stat.S_IMODE(locked.stat().st_mode) == 0o555
    finally:
        if locked.is_dir():
            locked.chmod(0o755)


@pytest.mark.asyncio
async def test_failed_start_declines_extra_access_without_a_retained_directory(
    local_dir_source: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Leave room for the root and locked, but not the nested directory.
    monkeypatch.setattr(_unix_local_files._WorkspaceRollback, "_MAX_PINS", 2)
    (local_dir_source / "nested").mkdir()
    (local_dir_source / "note").rename(local_dir_source / "nested/note")
    client = UnixLocalSandboxClient(inherit_host_environment=False)
    session = await client.create(manifest=_failing_local_dir_manifest(0o444))
    locked = Path(session.state.manifest.root) / "locked"
    with pytest.raises(LocalDirReadError):
        await session.start()
    await session.shutdown()
    await client.delete(session)
    try:
        assert stat.S_IMODE(locked.stat().st_mode) == 0o444
    finally:
        locked.chmod(0o755)
    assert (locked / "nested/note").read_bytes() == b"private"


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["root", "directory", "alias", "symlink", "file"])
async def test_failed_start_preserves_replacements(
    tmp_path: Path, local_dir_source: Path, change: str
) -> None:
    # The direct lifecycle lets us replace an entry between failed start and delete.
    if change == "alias" and not (local_dir_source / "Note").exists():
        pytest.skip("volume is case-sensitive")
    client = UnixLocalSandboxClient(inherit_host_environment=False)
    session = await client.create(manifest=_failing_local_dir_manifest())
    root = Path(session.state.manifest.root)
    target = root if change == "root" else root / "locked"
    original = tmp_path / "original"
    with pytest.raises(LocalDirReadError):
        await session.start()
    await session.shutdown()
    locked = root / "locked"
    assert stat.S_IMODE(locked.stat().st_mode) == 0o555
    assert (locked / "note").read_bytes() == b"private"
    # Moving a directory to another parent may require write access to update its parent link.
    locked.chmod(0o755)
    if change == "file":
        (locked / "note").rename(original)
        (locked / "note").write_bytes(b"replacement")
        locked.chmod(0o555)
    elif change == "symlink":
        target.rename(original)
        target.symlink_to(local_dir_source, target_is_directory=True)
    else:
        target.rename(original)
        if change == "alias":
            target = root / "Locked"
            shutil.copytree(local_dir_source, root / "ordinary")
        target.mkdir()
        (target / "note").write_bytes(b"replacement")
        target.chmod(0o755 if change == "alias" else 0o555)
    try:
        await client.delete(session)
        if change == "symlink":
            assert target.is_symlink()
            assert (local_dir_source / "note").read_bytes() == b"private"
        else:
            assert stat.S_IMODE(target.stat().st_mode) == (0o755 if change == "alias" else 0o555)
            assert (target / "note").read_bytes() == b"replacement"
            assert not (root / "ordinary").exists()
    finally:
        if not target.is_symlink() and target.is_dir():
            target.chmod(0o755)


def _failing_local_dir_manifest(mode: int = 0o555) -> Manifest:
    return Manifest(
        entries={
            "locked": LocalDir(src=Path("source"), permissions=Permissions.from_mode(mode)),
            # Overlapping destinations serialize the two entries without a runner.
            "locked/later": LocalDir(src=Path("missing")),
        }
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "repo, mode",
    [("repo", None), ("repo", 0o555), ("locked/repo", 0o555), ("locked/repo", 0o444)],
    ids=["unreached", "sibling", "searchable-parent", "unsearchable-parent"],
)
async def test_failed_start_removes_writable_subtrees_copied_outside_mkdir(
    local_dir_source: Path, repo: str, mode: int | None
) -> None:
    client = UnixLocalSandboxClient(inherit_host_environment=False)
    if mode is None:
        manifest = Manifest(
            entries={
                "missing": LocalDir(src=Path("missing"), permissions=Permissions.from_mode(0o555))
            }
        )
    else:
        manifest = _failing_local_dir_manifest(mode)
    session = await client.create(manifest=manifest)
    root = Path(session.state.manifest.root)
    # Reproduce GitRepo's recursive copy boundary without requiring network or git.
    await session.mkdir(repo, parents=True)
    if mode is None:
        # An in-place copy can update a previous File entry without replacing its inode.
        await session.write(Path(repo) / "note", io.BytesIO(b"earlier"))
        note = root / repo / "note"
        before = note.stat()
        shutil.copyfile(local_dir_source / "note", note)
        os.utime(note, (1, 1))
        assert os.path.samestat(before, note.stat())
    copied = shutil.copytree(local_dir_source, root / repo / "nested")
    with pytest.raises(LocalDirReadError) as caught:
        await session.start()
    assert caught.value.context["reason"] == "path_not_found"
    await session.shutdown()
    await client.delete(session)
    if mode == 0o444:
        # Gaining search access must not authorize deletion of unrecorded descendants.
        locked = root / "locked"
        try:
            assert stat.S_IMODE(locked.stat().st_mode) == mode
        finally:
            locked.chmod(0o755)
        assert (copied / "note").read_bytes() == b"private"
    else:
        assert not root.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [0o555, 0o444])
async def test_failed_start_reuses_copied_child_without_authorizing_its_removal(
    local_dir_source: Path, mode: int
) -> None:
    client = UnixLocalSandboxClient(inherit_host_environment=False)
    session = await client.create(manifest=_failing_local_dir_manifest(mode))
    locked = Path(session.state.manifest.root) / "locked"
    await session.mkdir("locked", parents=True)
    # An earlier recursive copy creates the directory that LocalDir will reuse.
    copied = shutil.copytree(local_dir_source, locked / "nested")
    # The host can preserve the original spelling when LocalDir overwrites this file.
    original = "Note" if (local_dir_source / "Note").exists() else "note"
    (locked / original).write_bytes(b"old")
    (local_dir_source / "nested").mkdir()
    (local_dir_source / "nested/private").write_bytes(b"private")
    with pytest.raises(LocalDirReadError):
        await session.start()
    await session.shutdown()
    await client.delete(session)
    try:
        assert stat.S_IMODE(locked.stat().st_mode) == mode
    finally:
        locked.chmod(0o755)
    assert not (locked / original).exists()
    assert {path.name for path in copied.iterdir()} == (
        set() if mode == 0o555 else {"note", "private"}
    )


@pytest.mark.asyncio
async def test_failed_start_unlinks_without_changing_external_targets(
    local_dir_source: Path,
) -> None:
    client = UnixLocalSandboxClient(inherit_host_environment=False)
    session = await client.create(manifest=_failing_local_dir_manifest())
    root = Path(session.state.manifest.root)
    with pytest.raises(LocalDirReadError):
        await session.start()
    await session.shutdown()
    (root / "alias").symlink_to(local_dir_source, target_is_directory=True)
    note = local_dir_source / "note"
    (root / "hardlink").hardlink_to(note)
    note.chmod(0o444)
    await client.delete(session)
    assert not root.exists()
    assert note.read_bytes() == b"private"
    assert stat.S_IMODE(note.stat().st_mode) == 0o444


@pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses directory write permissions")
@pytest.mark.asyncio
@pytest.mark.parametrize("resume", [False, True], ids=["caller-root", "resumed-temp-root"])
async def test_failed_start_never_repairs_caller_or_resumed_directories(
    tmp_path: Path, local_dir_source: Path, resume: bool
) -> None:
    client = UnixLocalSandboxClient(inherit_host_environment=False)
    manifest = _failing_local_dir_manifest()
    if not resume:
        manifest.root = str(tmp_path / "caller")
    session = await client.create(manifest=manifest)
    if resume:
        session = await client.resume(session.state)
    locked = Path(session.state.manifest.root) / "locked"
    try:
        with pytest.raises(LocalDirReadError):
            await session.start()
        await session.shutdown()
        await client.delete(session)
        assert stat.S_IMODE(locked.stat().st_mode) == 0o555
        assert (locked / "note").read_bytes() == b"private"
    finally:
        if locked.is_dir():
            locked.chmod(0o755)


@pytest.mark.asyncio
@pytest.mark.parametrize("custom_root", [False, True])
async def test_failed_snapshot_removes_only_the_generated_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, custom_root: bool
) -> None:
    error = RuntimeError("snapshot unavailable")

    class FailingSnapshot(SnapshotSpec):
        type: Literal["failing"] = "failing"

        def build(self, snapshot_id: str) -> SnapshotBase:
            raise error

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    caller_root = tmp_path / "sandbox-local-mine"
    caller_root.mkdir()
    manifest = Manifest(root=str(caller_root)) if custom_root else Manifest()

    with pytest.raises(RuntimeError) as caught:
        await UnixLocalSandboxClient().create(manifest=manifest, snapshot=FailingSnapshot())

    assert caught.value is error
    assert list(tmp_path.iterdir()) == [caller_root]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["none", "write_file", "replace_root"])
async def test_cancelled_workspace_setup_preserves_files_and_replacements(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    root: Path | None = None
    error = asyncio.CancelledError("cancelled during setup")

    class FailingSink(CallbackSink):
        def bind(self, session: BaseSandboxSession) -> None:
            nonlocal root
            root = Path(session.state.manifest.root)
            if change == "write_file":
                (root / "log").write_text("keep")
            elif change == "replace_root":
                root.rename(tmp_path / "original")
                root.mkdir()
            raise error

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    client = UnixLocalSandboxClient(
        instrumentation=Instrumentation(sinks=[FailingSink(lambda event, session: None)])
    )
    with pytest.raises(asyncio.CancelledError) as caught:
        await client.create()

    assert caught.value is error
    assert root is not None
    if change == "write_file":
        assert (root / "log").read_text() == "keep"
    elif change == "replace_root":
        assert root.is_dir()
        assert (tmp_path / "original").is_dir()
    else:
        assert not root.exists()


@pytest.mark.asyncio
async def test_unix_local_rejects_host_path_before_creating_workspace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _unexpected_mkdtemp(*args: object, **kwargs: object) -> str:
        raise AssertionError(f"unexpected mkdtemp call: {args!r} {kwargs!r}")

    monkeypatch.setattr(
        "agents.sandbox.sandboxes.unix_local.tempfile.mkdtemp",
        _unexpected_mkdtemp,
    )
    client = UnixLocalSandboxClient()

    with pytest.raises(
        ValueError,
        match="UnixLocalSandboxClient does not support sandbox path grant host_path",
    ):
        await client.create(
            manifest=Manifest(
                extra_path_grants=(
                    SandboxPathGrant(
                        path="/mnt/shared-data",
                        host_path=str(tmp_path),
                    ),
                )
            ),
            snapshot=None,
            options=None,
        )


@pytest.mark.review_optional
class TestUnixLocalPty:
    @pytest.mark.requires_native_macos_sandbox
    @pytest.mark.parametrize("completed", [False, True], ids=["shutdown", "poll"])
    def test_pipe_cleanup_does_not_wait_for_another_sessions_tty(
        self, tmp_path: Path, completed: bool, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from concurrent.futures import ThreadPoolExecutor

        async def exercise() -> None:
            # A private loop isolates the one-worker pool from the rest of the test suite.
            loop = asyncio.get_running_loop()
            loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
            client = UnixLocalSandboxClient()
            workspace = tmp_path / "pipe"
            terminal = tmp_path / "tty"
            async with (
                await client.create(manifest=Manifest(root=str(workspace))) as pipe,
                await client.create(manifest=Manifest(root=str(terminal))) as tty,
            ):
                # Resume the pipe launch with the other session still waiting for terminal input.
                prepared = asyncio.Event()
                release_launch = asyncio.Event()
                to_thread = asyncio.to_thread

                async def hold_resolution(fn: Any, *args: Any, **kwargs: Any) -> Any:
                    result = await to_thread(fn, *args, **kwargs)
                    if getattr(fn, "__self__", None) == workspace and fn.__name__ == "resolve":
                        prepared.set()
                        await release_launch.wait()
                    return result

                with monkeypatch.context() as patch:
                    patch.setattr(asyncio, "to_thread", hold_resolution)
                    launch = asyncio.create_task(
                        pipe.pty_exec_start(
                            "while [ ! -f release ]; do sleep 0.02; done; echo finished",
                            yield_time_s=0,
                        )
                    )
                    try:
                        await asyncio.wait_for(prepared.wait(), timeout=5)
                        prompt = await tty.pty_exec_start(
                            "echo ready > ready; read line; echo received-$line",
                            tty=True,
                            yield_time_s=0,
                        )
                        assert prompt.process_id is not None
                        await _wait_for_exec_file(terminal / "ready")
                        release_launch.set()
                        done, _ = await asyncio.wait({launch}, timeout=3)
                        assert launch in done
                        started = await launch
                    finally:
                        release_launch.set()
                        if not launch.done():
                            await tty.pty_terminate_all()
                        await asyncio.gather(launch, return_exceptions=True)

                assert started.process_id is not None
                entry = cast(UnixLocalSandboxSession, pipe._inner)._pty_processes[
                    started.process_id
                ]
                if completed:
                    (workspace / "release").touch()
                    await asyncio.wait_for(entry.output_closed.wait(), timeout=5)
                    work: asyncio.Task[Any] = asyncio.create_task(
                        pipe.pty_write_stdin(session_id=started.process_id, chars="")
                    )
                else:
                    work = asyncio.create_task(pipe.shutdown())
                try:
                    done, _ = await asyncio.wait({work}, timeout=3)
                    assert work in done
                    result = await work
                    if completed:
                        assert result.exit_code == 0
                        assert result.output == b"finished\n"
                    else:
                        assert entry.process.returncode == -signal.SIGKILL
                    response = await tty.pty_write_stdin(session_id=prompt.process_id, chars="ok\n")
                    assert b"received-ok" in response.output
                finally:
                    await tty.pty_terminate_all()
                    await asyncio.gather(work, return_exceptions=True)

        asyncio.run(exercise())

    @pytest.mark.asyncio
    @pytest.mark.parametrize("operation", ["stop", "shutdown"])
    async def test_pty_start_rejected_until_cleanup_finishes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
    ) -> None:
        client = UnixLocalSandboxClient()
        async with await client.create(manifest=Manifest(root=str(tmp_path))) as session:
            inner = cast(UnixLocalSandboxSession, session._inner)

            # Exercise the interval after the process table drains but before cleanup returns.
            async def try_start() -> None:
                with pytest.raises(ExecTransportError, match="interrupted by cleanup"):
                    await session.pty_exec_start("echo", "late", shell=False)

            async def unexpected_preparation() -> None:
                pytest.fail("Cleanup must reject new commands before resolving the environment.")

            with monkeypatch.context() as patch:
                patch.setattr(inner, "_resolved_exec_context", unexpected_preparation)
                if operation == "stop":
                    patch.setattr(inner, "_persist_snapshot", try_start)
                    await session.stop()
                else:
                    patch.setattr(inner, "_shutdown_backend", try_start)
                    await session.shutdown()

    @pytest.mark.asyncio
    async def test_stop_during_pty_preparation_prevents_spawn(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = UnixLocalSandboxClient()
        async with await client.create(manifest=Manifest(root=str(tmp_path))) as session:
            inner = cast(UnixLocalSandboxSession, session._inner)
            resolve = inner._resolved_exec_context

            # Complete a stop inside the preparation window before any subprocess exists.
            async def resolve_across_stop() -> tuple[dict[str, str], str]:
                context = await resolve()
                await session.stop()
                return context

            async def unexpected_spawn(*args: Any, **kwargs: Any) -> None:
                pytest.fail("A stopped launch must not start a child.")

            monkeypatch.setattr(inner, "_resolved_exec_context", resolve_across_stop)
            monkeypatch.setattr(inner, "_spawn_pty", unexpected_spawn)
            with pytest.raises(ExecTransportError, match="interrupted by cleanup"):
                await session.pty_exec_start("echo", "stale", shell=False)

    @pytest.mark.asyncio
    @pytest.mark.requires_native_macos_sandbox
    @pytest.mark.parametrize(
        "operation,tty",
        [
            ("stop", False),
            ("stop", True),
            ("shutdown", False),
            ("shutdown", True),
            ("cancel_stop_then_shutdown", False),
        ],
    )
    async def test_cleanup_during_pty_launch(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tty: bool, operation: str
    ) -> None:
        client = UnixLocalSandboxClient()
        manifest = Manifest(root=str(tmp_path / "workspace"))
        async with await client.create(manifest=manifest) as session:
            inner = cast(UnixLocalSandboxSession, session._inner)
            spawn = inner._spawn_pty
            terminate = inner.pty_terminate_all
            launched: asyncio.Future[_UnixPtyProcessEntry] = (
                asyncio.get_running_loop().create_future()
            )
            release = asyncio.Event()
            draining = asyncio.Event()
            drained = asyncio.Event()

            # Hold the real child at the point before the session can register it.
            async def delayed_spawn(*args: Any, **kwargs: Any) -> _UnixPtyProcessEntry:
                child = await spawn(*args, **kwargs)
                launched.set_result(child)
                await release.wait()
                return child

            async def observe_cleanup() -> None:
                draining.set()
                await terminate()
                drained.set()

            with monkeypatch.context() as patch:
                patch.setattr(inner, "_spawn_pty", delayed_spawn)
                patch.setattr(inner, "pty_terminate_all", observe_cleanup)
                start = asyncio.create_task(
                    session.pty_exec_start("sleep", "30", shell=False, tty=tty, yield_time_s=0)
                )
                cleanup = None
                try:
                    child = (await asyncio.wait_for(launched, timeout=5)).process
                    assert child.returncode is None
                    cleanup = asyncio.create_task(
                        session.shutdown() if operation == "shutdown" else session.stop()
                    )
                    await asyncio.wait_for(draining.wait(), timeout=5)
                    if operation == "cancel_stop_then_shutdown":
                        cleanup.cancel()
                        with pytest.raises(asyncio.CancelledError):
                            await cleanup
                        draining.clear()
                        cleanup = asyncio.create_task(session.shutdown())
                        await asyncio.wait_for(draining.wait(), timeout=5)
                    assert not drained.is_set()
                    with pytest.raises(ExecTransportError, match="interrupted by cleanup"):
                        await session.pty_exec_start("echo", "late", shell=False, tty=tty)
                    release.set()
                    await asyncio.wait_for(cleanup, timeout=5)
                    with pytest.raises(ExecTransportError) as error:
                        await asyncio.wait_for(start, timeout=5)
                    assert not error.value.context.get("retry_safe")
                    assert child.returncode == -signal.SIGKILL
                finally:
                    release.set()
                    await asyncio.gather(start, return_exceptions=True)
                    if cleanup is not None:
                        await asyncio.gather(cleanup, return_exceptions=True)

            if operation == "stop":
                update = await session.pty_exec_start("echo", "again", shell=False)
                assert update.exit_code == 0
                assert update.output == b"again\n"

    @pytest.mark.asyncio
    @pytest.mark.requires_native_macos_sandbox
    @pytest.mark.parametrize("write", [False, True], ids=["start", "write"])
    async def test_output_deadline_does_not_publish_detached_pty(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, write: bool
    ) -> None:
        async with await UnixLocalSandboxClient().create(
            manifest=Manifest(root=str(tmp_path / "workspace"))
        ) as session:
            inner = cast(UnixLocalSandboxSession, session._inner)
            collect = inner._collect_pty_output
            terminate = inner._terminate_pty_entry
            collecting = asyncio.Event()
            detached = asyncio.Event()
            release = asyncio.Event()

            # Let the real output deadline expire after removal but before the child is killed.
            async def collect_after_detach(**kwargs: Any) -> tuple[bytes, int | None, bool]:
                collecting.set()
                await detached.wait()
                return await collect(**kwargs)

            async def hold_termination(entry: _UnixPtyProcessEntry) -> None:
                detached.set()
                await release.wait()
                await terminate(entry)

            if write:
                started = await session.pty_exec_start("cat", shell=False, tty=True, yield_time_s=0)
                assert started.process_id is not None
                operation = session.pty_write_stdin(
                    session_id=started.process_id, chars="x", yield_time_s=0
                )
            else:
                operation = session.pty_exec_start("cat", shell=False, tty=True, yield_time_s=0)

            monkeypatch.setattr(inner, "_collect_pty_output", collect_after_detach)
            monkeypatch.setattr(inner, "_terminate_pty_entry", hold_termination)
            update = asyncio.create_task(operation)
            cleanup = None
            try:
                await asyncio.wait_for(collecting.wait(), timeout=5)
                cleanup = asyncio.create_task(session.stop())
                if write:
                    with pytest.raises(PtySessionNotFoundError):
                        await asyncio.wait_for(update, timeout=5)
                else:
                    with pytest.raises(ExecTransportError) as error:
                        await asyncio.wait_for(update, timeout=5)
                    assert not error.value.context.get("retry_safe")
            finally:
                release.set()
                detached.set()
                await asyncio.gather(update, return_exceptions=True)
                if cleanup is not None:
                    await asyncio.wait_for(cleanup, timeout=5)

    @pytest.mark.asyncio
    @pytest.mark.requires_native_macos_sandbox
    async def test_late_write_preserves_reused_pty_id(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async with await UnixLocalSandboxClient().create(
            manifest=Manifest(root=str(tmp_path / "workspace"))
        ) as session:
            inner = cast(UnixLocalSandboxSession, session._inner)
            old = await session.pty_exec_start("cat", shell=False, tty=True, yield_time_s=0)
            session_id = old.process_id
            assert session_id is not None
            collecting = asyncio.Event()
            release = asyncio.Event()
            collect = inner._collect_pty_output

            # Hold the old write across stop, then force a legal reuse of its released ID.
            async def delayed_collect(**kwargs: Any) -> tuple[bytes, int | None, bool]:
                collecting.set()
                await release.wait()
                return await collect(**kwargs)

            write = asyncio.create_task(session.pty_write_stdin(session_id=session_id, chars="a"))
            try:
                with monkeypatch.context() as patch:
                    patch.setattr(inner, "_collect_pty_output", delayed_collect)
                    await asyncio.wait_for(collecting.wait(), timeout=5)
                await session.stop()
                monkeypatch.setattr(
                    unix_local_module, "allocate_pty_process_id", lambda used: session_id
                )
                new = await session.pty_exec_start(
                    "sh",
                    "-c",
                    'read line; echo "received:$line"',
                    shell=False,
                    tty=True,
                    yield_time_s=0,
                )
                assert new.process_id == session_id
            finally:
                release.set()
                await asyncio.wait_for(write, timeout=5)

            result = await session.pty_write_stdin(
                session_id=session_id, chars="ok\n", yield_time_s=2
            )
            assert result.exit_code == 0
            assert b"received:ok" in result.output

    @pytest.mark.asyncio
    @pytest.mark.requires_native_macos_sandbox
    @pytest.mark.skipif(not hasattr(os, "waitid"), reason="Requires non-reaping exit observation.")
    @pytest.mark.parametrize(
        "tty,detached",
        [(False, False), (False, True), (True, False)],
        ids=["pipe", "detached", "terminal"],
    )
    async def test_interrupted_pty_launch_after_leader_exit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tty: bool, detached: bool
    ) -> None:
        workspace = tmp_path / "workspace"
        async with await UnixLocalSandboxClient().create(
            manifest=Manifest(root=str(workspace))
        ) as session:
            inner = cast(UnixLocalSandboxSession, session._inner)
            spawn = inner._spawn_pty
            pid_path = workspace / "pids"
            command = ("sh", "-c", "sleep 30 & echo $$ $! > pids; exit 0")
            if tty:
                # A child that ignores SIGHUP survives terminal closure without group cleanup.
                command = (
                    "sh",
                    "-c",
                    "trap '' HUP; sleep 30 </dev/null >/dev/null 2>&1 & echo $$ $! > pids; exit 0",
                )
            elif detached:
                command = (
                    sys.executable,
                    "-I",
                    "-S",
                    "-c",
                    "import os, subprocess\n"
                    "child = subprocess.Popen(['sleep', '30'], start_new_session=True)\n"
                    "with open('pids', 'w') as f: print(os.getpid(), child.pid, file=f)",
                )

            # Observe a real exited leader without freeing its PID before cleanup takes ownership.
            launched: asyncio.Future[_UnixPtyProcessEntry] = (
                asyncio.get_running_loop().create_future()
            )
            release = asyncio.Event()
            terminate = inner.pty_terminate_all

            async def delayed_spawn(*args: Any, **kwargs: Any) -> _UnixPtyProcessEntry:
                entry = await spawn(*args, **kwargs)
                launched.set_result(entry)
                await release.wait()
                return entry

            async def drain() -> None:
                asyncio.get_running_loop().call_soon(release.set)
                await terminate()

            monkeypatch.setattr(inner, "_spawn_pty", delayed_spawn)
            monkeypatch.setattr(inner, "pty_terminate_all", drain)
            start = asyncio.create_task(session.pty_exec_start(*command, shell=False, tty=tty))
            try:
                leader = (await asyncio.wait_for(launched, timeout=5)).process
                parent, child = map(int, (await _wait_for_exec_file(pid_path)).split())
                assert leader.pid == parent
                assert os.getpgid(child) == (child if detached else parent)
                for _ in range(500):
                    if os.waitid(os.P_PID, parent, os.WEXITED | os.WNOHANG | os.WNOWAIT):
                        break
                    await asyncio.sleep(0.01)
                else:
                    pytest.fail("The leader did not exit.")
                await asyncio.wait_for(session.shutdown(), timeout=5)
                with pytest.raises(ExecTransportError):
                    await start
                assert leader.returncode == 0
                if detached:
                    assert os.getpgid(child) == child
                else:
                    await _wait_for_exec_exit(child, orphan=True)
            finally:
                release.set()
                await asyncio.gather(start, return_exceptions=True)
                if pid_path.exists():
                    parent, child = map(int, pid_path.read_text().split())
                    with contextlib.suppress(ProcessLookupError):
                        if os.getpgid(child) == (child if detached else parent):
                            os.kill(child, signal.SIGKILL)

    @pytest.mark.asyncio
    @pytest.mark.requires_native_macos_sandbox
    @pytest.mark.skipif(not hasattr(os, "waitid"), reason="Requires non-reaping exit observation.")
    async def test_detached_watcher_cannot_reap_exiting_group_leader(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async with await UnixLocalSandboxClient().create(
            manifest=Manifest(root=str(tmp_path))
        ) as session:
            inner = cast(UnixLocalSandboxSession, session._inner)
            polling = asyncio.Event()
            wait = inner._wait_pty_exit
            terminate = inner._terminate_pty_entry

            async def observe_poll(process: subprocess.Popen[bytes]) -> None:
                polling.set()
                await wait(process)

            # Hold disposal after removal until the shell exits and the watcher settles.
            async def delayed_termination(entry: _UnixPtyProcessEntry) -> None:
                try:
                    (tmp_path / "release").touch()
                    assert entry.wait_task is not None
                    await asyncio.wait_for(
                        asyncio.gather(entry.wait_task, return_exceptions=True), 5
                    )
                    for _ in range(500):
                        if entry.process.returncode is not None or os.waitid(
                            os.P_PID, entry.process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT
                        ):
                            break
                        await asyncio.sleep(0.01)
                    else:
                        pytest.fail("The detached shell did not exit.")
                    assert entry.process.returncode is None
                finally:
                    await terminate(entry)

            monkeypatch.setattr(inner, "_wait_pty_exit", observe_poll)
            command = (
                "exec >/dev/null 2>&1; sleep 30 & echo $$ $! > pids; "
                "while [ ! -f release ]; do sleep 0.02; done"
            )
            pid_path = tmp_path / "pids"
            try:
                started = await session.pty_exec_start(
                    "sh", "-c", command, shell=False, yield_time_s=0
                )
                assert started.process_id is not None
                parent, child = map(int, (await _wait_for_exec_file(pid_path)).split())
                assert os.getpgid(child) == parent
                await asyncio.wait_for(polling.wait(), timeout=5)
                monkeypatch.setattr(inner, "_terminate_pty_entry", delayed_termination)
                await session.stop()
                await _wait_for_exec_exit(child, orphan=True)
            finally:
                if pid_path.exists():
                    parent, child = map(int, pid_path.read_text().split())
                    with contextlib.suppress(ProcessLookupError):
                        if os.getpgid(child) == parent:
                            os.kill(child, signal.SIGKILL)

    @pytest.mark.asyncio
    @pytest.mark.requires_native_macos_sandbox
    @pytest.mark.parametrize(
        "evict,exited",
        [
            pytest.param(False, False, id="drain"),
            pytest.param(True, False, id="eviction"),
            pytest.param(
                True,
                True,
                id="eviction-exited-leader",
                marks=pytest.mark.skipif(not hasattr(os, "waitid"), reason="Needs waitid."),
            ),
        ],
    )
    async def test_shutdown_waits_for_detached_pty(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, evict: bool, exited: bool
    ) -> None:
        from agents.sandbox.session import pty_types

        async with await UnixLocalSandboxClient().create(
            manifest=Manifest(root=str(tmp_path))
        ) as session:
            inner = cast(UnixLocalSandboxSession, session._inner)
            first = await session.pty_exec_start("sleep", "30", shell=False, yield_time_s=0)
            assert first.process_id is not None
            victim = inner._pty_processes[first.process_id]
            terminate = inner._terminate_pty_entry
            detached = asyncio.Event()
            release = asyncio.Event()
            second_drain = asyncio.Event()
            drain = inner.pty_terminate_all

            # Hold the removed child before signaling it, while another cleanup takes its snapshot.
            async def hold_victim(entry: _UnixPtyProcessEntry) -> None:
                if entry is victim:
                    detached.set()
                    await release.wait()
                await terminate(entry)

            drained = asyncio.Event()
            settle = unix_local_module._settle_pty_cleanup

            async def observe_entries(work: Awaitable[None]) -> None:
                await settle(work)
                # In the eviction case, let shutdown finish closing the replacement first.
                if asyncio.current_task() is shutdown:
                    second_drain.set()

            async def observe_drain() -> None:
                if not evict:
                    second_drain.set()
                await drain()
                drained.set()

            monkeypatch.setattr(inner, "_terminate_pty_entry", hold_victim)
            pid_path = tmp_path / "pids"
            if evict:
                # Select a real eviction without starting 64 commands.
                monkeypatch.setattr(unix_local_module, "PTY_PROCESSES_MAX", 1)
                monkeypatch.setattr(pty_types, "PTY_PROCESSES_PROTECTED_RECENT", 0)
                command = ("sleep", "30")
                if exited:
                    command = ("sh", "-c", "sleep 30 >/dev/null 2>&1 & echo $$ $! > pids; exit 0")
                owner: asyncio.Task[Any] = asyncio.create_task(
                    session.pty_exec_start(*command, shell=False, yield_time_s=0)
                )
            else:
                owner = asyncio.create_task(session.pty_terminate_all())
            shutdown = None
            try:
                await asyncio.wait_for(detached.wait(), timeout=5)
                if exited:
                    # Let both pipes reach EOF while the victim still holds up registration.
                    parent, child = map(int, (await _wait_for_exec_file(pid_path)).split())
                    (replacement,) = inner._pty_processes.values()
                    assert replacement.process.pid == parent
                    assert os.getpgid(child) == parent
                    await asyncio.wait_for(asyncio.gather(*replacement.pump_tasks), timeout=5)
                    for _ in range(500):
                        if replacement.process.returncode is not None or os.waitid(
                            os.P_PID, parent, os.WEXITED | os.WNOHANG | os.WNOWAIT
                        ):
                            break
                        await asyncio.sleep(0.01)
                    else:
                        pytest.fail("The replacement leader did not exit.")
                    assert replacement.process.returncode is None
                monkeypatch.setattr(inner, "pty_terminate_all", observe_drain)
                if evict:
                    monkeypatch.setattr(unix_local_module, "_settle_pty_cleanup", observe_entries)
                shutdown = asyncio.create_task(session.shutdown())
                await asyncio.wait_for(second_drain.wait(), timeout=5)
                assert not drained.is_set()
                assert victim.process.returncode is None
                release.set()
                await asyncio.wait_for(shutdown, timeout=5)
                assert victim.process.returncode == -signal.SIGKILL
                if exited:
                    assert replacement.process.returncode == 0
                    await _wait_for_exec_exit(child, orphan=True)
                if evict:
                    with pytest.raises(ExecTransportError):
                        await owner
                else:
                    await owner
            finally:
                release.set()
                await asyncio.gather(owner, return_exceptions=True)
                if shutdown is not None:
                    await asyncio.gather(shutdown, return_exceptions=True)
                if exited and pid_path.exists():
                    parent, child = map(int, pid_path.read_text().split())
                    with contextlib.suppress(ProcessLookupError):
                        if os.getpgid(child) == parent:
                            os.kill(child, signal.SIGKILL)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("action", ["drain", "cancel", "terminate", "exit"])
    async def test_tty_write_backpressure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str
    ) -> None:
        import tty

        # Hold the child end of a real PTY so we control when it reads or exits.
        peer: int | None = None

        def hold_terminal(*args: Any, stdin: int, **kwargs: Any) -> SimpleNamespace:
            nonlocal peer
            tty.setraw(stdin)
            peer = os.dup(stdin)
            os.set_blocking(peer, False)
            return SimpleNamespace(returncode=0, poll=lambda: 0)

        loop = asyncio.get_running_loop()
        blocked = asyncio.Event()
        add_writer = loop.add_writer

        def observe_backpressure(fd: int, callback: Any, *args: Any) -> None:
            add_writer(fd, callback, *args)
            blocked.set()

        session = _RecordingUnixLocalSession(tmp_path)
        writes = []
        try:
            with monkeypatch.context() as patch:
                patch.setattr(subprocess, "Popen", hold_terminal)
                started = await session.pty_exec_start("cat", shell=False, tty=True, yield_time_s=0)
            assert peer is not None
            session_id = started.process_id
            assert session_id is not None
            entry = session._pty_processes[session_id]
            fd = entry.primary_fd
            # Fail before a blocking write can hang the test loop itself.
            assert fd is not None and not os.get_blocking(fd)
            monkeypatch.setattr(loop, "add_writer", observe_backpressure)
            text = "pasted é\n" * 16384
            first = asyncio.create_task(session.pty_write_stdin(session_id=session_id, chars=text))
            writes.append(first)
            await asyncio.wait_for(blocked.wait(), timeout=5)
            assert not first.done()
            if action == "terminate":
                await asyncio.wait_for(session.pty_terminate_all(), timeout=5)
                with pytest.raises(PtySessionNotFoundError):
                    await asyncio.wait_for(first, timeout=5)
                return
            if action == "exit":
                os.close(peer)
                peer = None
                result = await asyncio.wait_for(first, timeout=5)
                assert result.exit_code == 0
                assert result.process_id is None
                return

            second = asyncio.create_task(
                session.pty_write_stdin(session_id=session_id, chars="end")
            )
            writes.append(second)
            await asyncio.sleep(0)
            if action == "cancel":
                first.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await first
            written = os.write(peer, b"response")
            assert written == 8
            await asyncio.wait_for(entry.output_notify.wait(), timeout=5)
            received = bytearray()

            async def drain(fd: int) -> None:
                ready = asyncio.Event()
                loop.add_reader(fd, ready.set)
                try:
                    while not received.endswith(b"end"):
                        await ready.wait()
                        ready.clear()
                        with contextlib.suppress(BlockingIOError):
                            received.extend(os.read(fd, 16384))
                finally:
                    loop.remove_reader(fd)

            await asyncio.wait_for(drain(peer), timeout=5)
            response = await asyncio.wait_for(second, timeout=5)
            if action == "cancel":
                assert 0 < len(received) - 3 < len(text.encode())
                assert text.encode().startswith(received[:-3])
                assert response.output == b"response"
            else:
                original = await asyncio.wait_for(first, timeout=5)
                assert received == text.encode() + b"end"
                assert original.output + response.output == b"response"
        finally:
            for task in writes:
                task.cancel()
            if peer is not None:
                os.close(peer)
            await asyncio.gather(*writes, return_exceptions=True)
            await session.pty_terminate_all()
            await session._after_stop()

    @pytest.mark.asyncio
    async def test_tty_start_cancellation_closes_open_file_descriptors(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(unix_local_module.sys, "platform", "linux")
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        session = _RecordingUnixLocalSession(workspace)
        close_calls: list[int] = []

        def openpty() -> tuple[int, int]:
            return 101, 102

        def create_subprocess(*args: object, **kwargs: object) -> None:
            _ = (args, kwargs)
            raise asyncio.CancelledError()

        monkeypatch.setattr(unix_local_module.os, "openpty", openpty)
        monkeypatch.setattr(unix_local_module.os, "set_blocking", lambda fd, blocking: None)
        monkeypatch.setattr(unix_local_module.os, "close", close_calls.append)
        monkeypatch.setattr(unix_local_module.subprocess, "Popen", create_subprocess)

        with pytest.raises(asyncio.CancelledError):
            await session.pty_exec_start("echo", "hello", shell=False, tty=True)

        assert close_calls == [101, 102]

    @pytest.mark.asyncio
    async def test_tty_fd_close_is_owned_without_blocking_termination(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        session = _RecordingUnixLocalSession(tmp_path)
        close_started = asyncio.Event()
        release_close = asyncio.Event()

        async def blocked_to_thread(*args: object, **kwargs: object) -> None:
            _ = (args, kwargs)
            close_started.set()
            await release_close.wait()

        monkeypatch.setattr(asyncio, "to_thread", blocked_to_thread)
        process = cast(
            subprocess.Popen[bytes],
            SimpleNamespace(returncode=0, stdout=None, stderr=None),
        )
        entry = _UnixPtyProcessEntry(process=process, tty=True, primary_fd=123)

        await asyncio.wait_for(session._terminate_pty_entry(entry), timeout=0.5)
        await close_started.wait()

        assert len(session._fd_close_tasks) == 1
        await asyncio.wait_for(session._after_stop(), timeout=0.5)
        assert len(session._fd_close_tasks) == 1

        release_close.set()
        await asyncio.gather(*session._fd_close_tasks)
        await asyncio.sleep(0)

        assert session._fd_close_tasks == set()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("prefix", "tail", "first_output", "final_output"),
        [
            (b"before close", b" terminal", b"before close", b" terminal"),
            (b"\xc3", b"\xa9", b"", "é".encode()),
        ],
    )
    async def test_pty_exit_waits_for_output_close_before_terminal_cleanup(
        self,
        tmp_path: Path,
        prefix: bytes,
        tail: bytes,
        first_output: bytes,
        final_output: bytes,
    ) -> None:
        session = _RecordingUnixLocalSession(tmp_path)
        process = cast(
            subprocess.Popen[bytes],
            SimpleNamespace(returncode=0, stdout=None, stderr=None),
        )
        entry = _UnixPtyProcessEntry(process=process, tty=False)
        process_id = 1234
        session._pty_processes[process_id] = entry
        session._reserved_pty_process_ids.add(process_id)

        entry.output_chunks.append(prefix)
        output, token_count, output_closed = await session._collect_pty_output(
            entry=entry,
            yield_time_ms=0,
            max_output_tokens=None,
        )
        # The producer can close and queue a terminal tail after collection returns but
        # before finalization observes the entry. Removal must follow the collector's
        # settled result, not a later read of the mutable close event.
        entry.output_chunks.append(tail)
        entry.output_closed.set()
        still_live = await session._finalize_pty_update(
            process_id=process_id,
            entry=entry,
            output=output,
            original_token_count=token_count,
            output_closed=output_closed,
        )

        assert still_live.process_id == process_id
        assert still_live.exit_code is None
        assert still_live.output == first_output
        assert process_id in session._pty_processes

        terminal_output, terminal_token_count, terminal_closed = await session._collect_pty_output(
            entry=entry,
            yield_time_ms=0,
            max_output_tokens=None,
        )
        terminal = await session._finalize_pty_update(
            process_id=process_id,
            entry=entry,
            output=terminal_output,
            original_token_count=terminal_token_count,
            output_closed=terminal_closed,
        )

        assert terminal.process_id is None
        assert terminal.exit_code == 0
        assert terminal.output == final_output
        assert process_id not in session._pty_processes
        assert process_id not in session._reserved_pty_process_ids

    @pytest.mark.asyncio
    @pytest.mark.requires_native_macos_sandbox
    async def test_pty_exec_write_poll_and_unknown_session_errors(self, tmp_path: Path) -> None:
        client = UnixLocalSandboxClient()
        manifest = Manifest(root=str(tmp_path / "workspace"))

        async with await client.create(manifest=manifest, snapshot=None, options=None) as session:
            started = await session.pty_exec_start(
                "sh",
                "-c",
                "IFS= read -r line; printf '%s\\n' \"$line\"",
                shell=False,
                tty=True,
                yield_time_s=0.05,
            )

            assert started.process_id is not None
            assert started.exit_code is None

            written = await session.pty_write_stdin(
                session_id=started.process_id,
                chars="hello from pty\n",
                yield_time_s=0.25,
            )
            assert written.process_id is None
            assert written.exit_code == 0
            assert "hello from pty" in written.output.decode("utf-8", errors="replace")

            with pytest.raises(PtySessionNotFoundError):
                await session.pty_write_stdin(session_id=started.process_id, chars="")

            with pytest.raises(PtySessionNotFoundError):
                await session.pty_write_stdin(session_id=999_999, chars="")

    @pytest.mark.asyncio
    @pytest.mark.requires_native_macos_sandbox
    async def test_pty_ctrl_c_interrupts_long_running_process(self, tmp_path: Path) -> None:
        client = UnixLocalSandboxClient()
        manifest = Manifest(root=str(tmp_path / "workspace"))

        async with await client.create(manifest=manifest, snapshot=None, options=None) as session:
            started = await session.pty_exec_start(
                "sleep",
                "30",
                shell=False,
                tty=True,
                yield_time_s=0.05,
            )

            assert started.process_id is not None
            assert started.exit_code is None

            first_interrupt = await session.pty_write_stdin(
                session_id=started.process_id,
                chars="\x03",
                yield_time_s=0.25,
            )
            if first_interrupt.process_id is None:
                interrupted = first_interrupt
            else:
                interrupted = await session.pty_write_stdin(
                    session_id=started.process_id,
                    chars="",
                    yield_time_s=5.5,
                )

            assert interrupted.process_id is None
            assert interrupted.exit_code is not None

            with pytest.raises(PtySessionNotFoundError):
                await session.pty_write_stdin(session_id=started.process_id, chars="")

    @pytest.mark.parametrize(
        ("signum", "chars"),
        [
            pytest.param(signal.SIGINT, "\x03", id="sigint"),
            pytest.param(signal.SIGQUIT, "\x1c", id="sigquit"),
        ],
    )
    @pytest.mark.asyncio
    @pytest.mark.requires_native_macos_sandbox
    async def test_pty_terminal_signals_interrupt_even_if_parent_ignores_signal(
        self, tmp_path: Path, signum: signal.Signals, chars: str
    ) -> None:
        client = UnixLocalSandboxClient()
        manifest = Manifest(root=str(tmp_path / "workspace"))
        previous_handler = signal.getsignal(signum)

        signal.signal(signum, signal.SIG_IGN)
        try:
            async with await client.create(
                manifest=manifest, snapshot=None, options=None
            ) as session:
                started = await session.pty_exec_start(
                    "sleep",
                    "30",
                    shell=False,
                    tty=True,
                    yield_time_s=0.05,
                )
                assert started.process_id is not None

                interrupted = await session.pty_write_stdin(
                    session_id=started.process_id,
                    chars=chars,
                    yield_time_s=5.5,
                )

                assert interrupted.process_id is None
                assert interrupted.exit_code == -signum
        finally:
            signal.signal(signum, previous_handler)

    @pytest.mark.asyncio
    @pytest.mark.requires_native_macos_sandbox
    async def test_non_tty_pty_session_rejects_stdin_and_can_still_be_polled(
        self, tmp_path: Path
    ) -> None:
        client = UnixLocalSandboxClient()
        manifest = Manifest(root=str(tmp_path / "workspace"))

        async with await client.create(manifest=manifest, snapshot=None, options=None) as session:
            started = await session.pty_exec_start(
                "sh",
                "-c",
                "printf 'stdout\\n'; printf 'stderr\\n' >&2; sleep 1",
                shell=False,
                tty=False,
                yield_time_s=0.05,
            )

            assert started.process_id is not None
            assert started.exit_code is None

            with pytest.raises(RuntimeError, match="stdin is not available for this process"):
                await session.pty_write_stdin(session_id=started.process_id, chars="hello")

            finished = await session.pty_write_stdin(
                session_id=started.process_id,
                chars="",
                yield_time_s=5.5,
            )
            text = (started.output + finished.output).decode("utf-8", errors="replace")
            assert finished.process_id is None
            assert finished.exit_code == 0
            assert sorted(text.splitlines()) == ["stderr", "stdout"]

            with pytest.raises(PtySessionNotFoundError):
                await session.pty_write_stdin(session_id=started.process_id, chars="")

    @pytest.mark.asyncio
    @pytest.mark.requires_native_macos_sandbox
    async def test_stop_terminates_active_pty_sessions(self, tmp_path: Path) -> None:
        client = UnixLocalSandboxClient()
        manifest = Manifest(root=str(tmp_path / "workspace"))

        async with await client.create(manifest=manifest, snapshot=None, options=None) as session:
            started = await session.pty_exec_start(
                "sh",
                "-c",
                "printf 'ready\\n'; sleep 30",
                shell=False,
                tty=True,
                yield_time_s=0.25,
            )

            assert started.process_id is not None
            assert started.exit_code is None
            output = started.output
            if b"ready" not in output:
                polled = await session.pty_write_stdin(
                    session_id=started.process_id, chars="", yield_time_s=0.25
                )
                assert polled.process_id == started.process_id
                assert polled.exit_code is None
                output += polled.output
            assert "ready" in output.decode("utf-8", errors="replace")

            inner = cast(UnixLocalSandboxSession, session._inner)
            process = inner._pty_processes[started.process_id].process
            await session.stop()
            assert process.returncode is not None

            with pytest.raises(PtySessionNotFoundError):
                await session.pty_write_stdin(session_id=started.process_id, chars="")


class TestUnixLocalUserScopedFilesystem:
    @pytest.mark.asyncio
    async def test_mkdir_as_user_checks_permissions_then_uses_local_fs(
        self,
        tmp_path: Path,
    ) -> None:
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        session = _RecordingUnixLocalSession(workspace)

        await session.mkdir("nested", user=User(name="sandbox-user"))

        assert (workspace / "nested").is_dir()
        assert len(session.exec_commands) == 1
        assert session.exec_commands[0][:4] == ("sudo", "-u", "sandbox-user", "--")
        assert session.exec_commands[0][4:6] == ("sh", "-c")
        assert session.exec_commands[0][-2:] == (str(workspace / "nested"), "0")
        assert not any(part.startswith("mkdir ") for part in session.exec_commands[0])

    @pytest.mark.asyncio
    async def test_rm_as_user_checks_permissions_then_uses_local_fs(
        self,
        tmp_path: Path,
    ) -> None:
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        target = workspace / "stale.txt"
        target.write_text("stale", encoding="utf-8")
        session = _RecordingUnixLocalSession(workspace)

        await session.rm("stale.txt", user=User(name="sandbox-user"))

        assert not target.exists()
        assert len(session.exec_commands) == 1
        assert session.exec_commands[0][:4] == ("sudo", "-u", "sandbox-user", "--")
        assert session.exec_commands[0][4:6] == ("sh", "-c")
        assert session.exec_commands[0][-2:] == (str(target), "0")
        assert not any(part.startswith("rm ") for part in session.exec_commands[0])

    @pytest.mark.asyncio
    async def test_delete_file_keeps_the_parent_selected_before_the_read(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        first = tmp_path / "first"
        second = tmp_path / "second"
        first.mkdir()
        second.mkdir()
        (first / "item").write_bytes(b"delete")
        (second / "item").write_bytes(b"keep")
        current = tmp_path / "current"
        current.symlink_to(first, target_is_directory=True)
        session = _RecordingUnixLocalSession(tmp_path)
        check_read = session._check_read_with_exec

        # Switch the alias after the selected user's read check, before removal.
        async def switch_parent(path: Path | str, *, user: str | User | None = None) -> Path:
            checked = await check_read(path, user=user)
            current.unlink()
            current.symlink_to(second, target_is_directory=True)
            return checked

        monkeypatch.setattr(session, "_check_read_with_exec", switch_parent)
        editor = WorkspaceEditor(session, user="example-user")
        await editor.apply_patch(ApplyPatchOperation(type="delete_file", path="current/item"))

        assert current.resolve() == second.resolve()
        assert not (first / "item").exists()
        assert (second / "item").read_bytes() == b"keep"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("swap", ["symlink", "directory", "worker"])
    async def test_delete_file_rejects_replaced_parent(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, swap: str
    ) -> None:
        from tests.sandbox.test_unix_local_user_file_io import _worker

        first = tmp_path / "first"
        second = tmp_path / "second"
        saved = tmp_path / "saved"
        first.mkdir()
        second.mkdir()
        readable = tmp_path / "readable"
        readable.write_bytes(b"keep")
        if swap == "directory":
            # Identical leaf inodes must not hide a change of parent.
            (first / "link").hardlink_to(readable)
            (second / "link").hardlink_to(readable)
        else:
            (first / "link").symlink_to("../readable")
            (second / "link").write_bytes(b"unrelated")
        session = _RecordingUnixLocalSession(tmp_path)
        check_read = session._check_read_with_exec

        # Change the directory itself during the read or at the user worker boundary.
        async def switch_parent(path: Path | str, *, user: str | User | None = None) -> Path:
            checked = await check_read(path, user=user)
            if swap != "worker":
                first.rename(saved)
                if swap == "symlink":
                    first.symlink_to(second, target_is_directory=True)
                else:
                    second.rename(first)
            return checked

        def dispatch(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            if swap == "worker":
                first.rename(saved)
                second.rename(first)
            return _worker(command, **kwargs)

        monkeypatch.setattr(session, "_check_read_with_exec", switch_parent)
        monkeypatch.setattr(shutil, "which", lambda _: "/usr/bin/sudo")
        monkeypatch.setattr(subprocess, "run", dispatch)
        editor = WorkspaceEditor(session, user="example-user")
        with pytest.raises(WorkspaceArchiveWriteError) as caught:
            await editor.apply_patch(ApplyPatchOperation(type="delete_file", path="first/link"))

        assert caught.value.context == {"path": "first/link"}
        assert caught.value.__context__ is None
        assert caught.value.__cause__ is None
        if swap == "directory":
            assert (saved / "link").samefile(readable)
            assert (first / "link").samefile(readable)
        else:
            assert (saved / "link").is_symlink()
            assert (first / "link").read_bytes() == b"unrelated"
        assert readable.read_bytes() == b"keep"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("target_kind", ["file", "missing", "non_directory_parent", "editor"])
    async def test_rm_as_user_unlinks_workspace_link(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target_kind: str
    ) -> None:
        from tests.sandbox.test_unix_local_user_file_io import _worker

        # Run the user worker against real files without requiring sudo.
        monkeypatch.setattr(shutil, "which", lambda _: "/usr/bin/sudo")
        monkeypatch.setattr(subprocess, "run", _worker)
        target = tmp_path / "target"
        if target_kind != "missing":
            target.write_bytes(b"keep")
        link = tmp_path / "link"
        link.symlink_to(target / "child" if target_kind == "non_directory_parent" else target)
        session = _RecordingUnixLocalSession(tmp_path)

        if target_kind == "editor":
            await WorkspaceEditor(session, user="example-user").apply_patch(
                ApplyPatchOperation(type="delete_file", path="link")
            )
        else:
            await session.rm("link", user="example-user")

        assert not link.is_symlink()
        if target_kind == "editor":
            assert session.exec_commands[-1][-2:] == (str(target), "0")
        elif target_kind != "file":
            assert not session.exec_commands
        else:
            assert session.exec_commands[0][-2:] == (str(target), "0")
        if target_kind != "missing":
            assert target.read_bytes() == b"keep"

    @pytest.mark.asyncio
    async def test_rm_as_user_rejects_a_different_checked_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        entry = tmp_path / "entry"
        entry.write_bytes(b"original")
        target = tmp_path / "other" / "target"
        target.parent.mkdir()
        target.write_bytes(b"keep")
        session = _RecordingUnixLocalSession(tmp_path)
        normalize = session._normalize_entry_path

        # Replace the entry between its initial validation and the user permission check.
        def replace_entry(path: Path | str, *, for_write: bool = False) -> Path:
            normalized = normalize(path, for_write=for_write)
            entry.rename(tmp_path / "original")
            entry.symlink_to(target)
            return normalized

        monkeypatch.setattr(session, "_normalize_entry_path", replace_entry)
        with pytest.raises(WorkspaceArchiveWriteError):
            await session.rm("entry", user="example-user")
        assert entry.is_symlink()
        assert target.read_bytes() == b"keep"

    @pytest.mark.asyncio
    async def test_rm_as_user_preserves_link_on_unlink_denial(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        target = tmp_path / "target"
        target.write_bytes(b"keep")
        link = tmp_path / "link"
        link.symlink_to(target)
        session = _RecordingUnixLocalSession(tmp_path)

        # The target probe succeeds, but the selected user cannot remove the link.
        def denied(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            return subprocess.CompletedProcess(command, 1, b"", b"permission denied")

        monkeypatch.setattr(shutil, "which", lambda _: "/usr/bin/sudo")
        monkeypatch.setattr(subprocess, "run", denied)
        with pytest.raises(WorkspaceArchiveWriteError):
            await session.rm("link", recursive=True, user="example-user")
        assert link.is_symlink()
        assert target.read_bytes() == b"keep"


class TestUnixLocalPersistWorkspaceRestorable:
    """Persist eligible local links and omit special files without relaxing hydration."""

    @staticmethod
    def _workspace(tmp_path: Path) -> Path:
        workspace = tmp_path / "workspace"
        (workspace / "sub").mkdir(parents=True)
        (workspace / "a.txt").write_text("shared", encoding="utf-8")
        os.mkfifo(workspace / "dev.fifo")
        (workspace / "abs_inside").symlink_to(workspace / "a.txt")
        (workspace / "sub" / "abs_up").symlink_to(workspace / "a.txt")
        (workspace / "rel").symlink_to("a.txt")
        (workspace / "double_slash").symlink_to("/" + str(workspace / "a.txt"))
        (workspace / "double_sep").symlink_to(str(workspace) + "//a.txt")
        (workspace / "outside").symlink_to(tmp_path / "elsewhere.txt")
        return workspace

    @pytest.mark.asyncio
    async def test_persist_emits_restorable_members(self, tmp_path: Path) -> None:
        workspace = self._workspace(tmp_path)
        session = _RecordingUnixLocalSession(workspace)

        blob = await session.persist_workspace()

        with tarfile.open(fileobj=cast(io.BytesIO, blob), mode="r:*") as tar:
            members = {member.name.removeprefix("./"): member for member in tar.getmembers()}
            assert "dev.fifo" not in members
            assert members["abs_inside"].linkname == "a.txt"
            assert members["sub/abs_up"].linkname == "../a.txt"
            assert members["rel"].linkname == "a.txt"
            assert members["double_slash"].linkname == "a.txt"
            assert members["double_sep"].linkname == "a.txt"
            assert members["outside"].linkname == str(tmp_path / "elsewhere.txt")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("target_name", ["", "nested"])
    async def test_directory_rebase_does_not_enable_relative_link_escape(
        self, tmp_path: Path, target_name: str
    ) -> None:
        workspace = tmp_path / "workspace"
        (workspace / "nested").mkdir(parents=True)
        target = workspace / target_name
        (workspace / "alias").symlink_to(target)
        (workspace / "escape").symlink_to("alias/../outside.txt")

        blob = await _RecordingUnixLocalSession(workspace).persist_workspace()

        restored = tmp_path / "restored"
        with pytest.raises(WorkspaceArchiveWriteError):
            await _RecordingUnixLocalSession(restored).hydrate_workspace(blob)
        assert not (restored / "alias").is_symlink()
        assert not (restored / "escape").is_symlink()
        blob.seek(0)
        with tarfile.open(fileobj=cast(io.BytesIO, blob), mode="r:*") as archive:
            members = {member.name.removeprefix("./"): member for member in archive.getmembers()}
            assert members["alias"].linkname == str(target)
            assert members["escape"].linkname == "alias/../outside.txt"

    @pytest.mark.asyncio
    async def test_rebased_symlink_keeps_parent_steps_after_symlink_components(
        self,
        tmp_path: Path,
    ) -> None:
        """`<root>/current/../config` with `current -> releases/v1` names `releases/config`;
        collapsing the `..` lexically would silently retarget the restored link."""
        workspace = tmp_path / "workspace"
        (workspace / "releases" / "v1").mkdir(parents=True)
        (workspace / "releases" / "config").write_text("right", encoding="utf-8")
        (workspace / "config").write_text("wrong", encoding="utf-8")
        (workspace / "current").symlink_to("releases/v1")
        (workspace / "abs_config").symlink_to(workspace / "current" / ".." / "config")
        (workspace / "releases" / "v1" / "abs_up").symlink_to(
            workspace / "current" / ".." / "config"
        )
        assert (workspace / "abs_config").read_text(encoding="utf-8") == "right"

        blob = await _RecordingUnixLocalSession(workspace).persist_workspace()
        restored_root = tmp_path / "restored"
        await _RecordingUnixLocalSession(restored_root).hydrate_workspace(blob)

        assert os.readlink(restored_root / "abs_config") == "current/../config"
        assert (
            os.readlink(restored_root / "releases" / "v1" / "abs_up") == "../../current/../config"
        )
        assert (restored_root / "abs_config").read_text(encoding="utf-8") == "right"
        assert (restored_root / "releases" / "v1" / "abs_up").read_text(encoding="utf-8") == "right"

    @pytest.mark.asyncio
    async def test_rebased_symlink_that_escapes_through_a_link_stays_absolute(
        self,
        tmp_path: Path,
    ) -> None:
        """`a/link -> ..` resolves to the workspace root, so `<root>/a/link/../tmp` names
        `/tmp`; the relative `a/link/../tmp` would pass hydrate's lexical check and escape,
        so the target is left absolute for hydrate to refuse as before. A hop through an
        absolute link (`outside`) or a loop proves nothing either, even when the live tree
        happens to lead back inside."""
        workspace = tmp_path / "workspace"
        (workspace / "a").mkdir(parents=True)
        (workspace / "a" / "link").symlink_to("..")
        (workspace / "victim").symlink_to(workspace / "a" / "link" / ".." / "tmp")
        (workspace / "outside").symlink_to(tmp_path)
        (workspace / "via_outside").symlink_to(workspace / "outside" / "workspace" / "a")
        (workspace / "loop").symlink_to("loop")
        (workspace / "via_loop").symlink_to(workspace / "loop" / ".." / ".." / "etc")
        (workspace / "b").symlink_to("a/link")
        (workspace / "a" / "data").write_text("inside", encoding="utf-8")
        (workspace / "a" / "fine").symlink_to(workspace / "b" / "a" / "data")

        blob = await _RecordingUnixLocalSession(workspace).persist_workspace()

        with tarfile.open(fileobj=cast(io.BytesIO, blob), mode="r:*") as tar:
            members = {member.name.removeprefix("./"): member for member in tar.getmembers()}
            assert members["victim"].linkname == str(workspace / "a" / "link" / ".." / "tmp")
            assert members["via_outside"].linkname == str(workspace / "outside" / "workspace" / "a")
            assert members["via_loop"].linkname == str(workspace / "loop" / ".." / ".." / "etc")
            # `b -> a/link -> ..` lands on the root, so `b/a/data` names the archived file.
            assert members["a/fine"].linkname == "../b/a/data"

    @pytest.mark.asyncio
    async def test_rebased_symlink_through_components_the_snapshot_does_not_create_stays_absolute(
        self,
        tmp_path: Path,
    ) -> None:
        """Hydration extracts into an existing root, so a component the snapshot does not
        create may already be a symlink there. Only components the snapshot establishes
        (present, not skipped, directories on the way) count towards the proof."""
        workspace = tmp_path / "workspace"
        (workspace / "skipped").mkdir(parents=True)
        (workspace / "secret").write_text("s", encoding="utf-8")
        (workspace / "notes.txt").write_text("n", encoding="utf-8")
        (workspace / "via_missing").symlink_to(workspace / "alias" / ".." / "secret")
        (workspace / "dangling").symlink_to(workspace / "missing.txt")
        (workspace / "via_file").symlink_to(workspace / "notes.txt" / ".." / "secret")
        (workspace / "via_skipped").symlink_to(workspace / "skipped" / ".." / "secret")
        (workspace / "fine").symlink_to(workspace / "secret")

        session = _RecordingUnixLocalSession(workspace)
        session._runtime_persist_workspace_skip_relpaths = {Path("skipped")}
        blob = await session.persist_workspace()

        with tarfile.open(fileobj=cast(io.BytesIO, blob), mode="r:*") as tar:
            members = {member.name.removeprefix("./"): member for member in tar.getmembers()}
            assert "skipped" not in members
            assert members["via_missing"].linkname == str(workspace / "alias" / ".." / "secret")
            assert members["dangling"].linkname == str(workspace / "missing.txt")
            assert members["via_file"].linkname == str(workspace / "notes.txt" / ".." / "secret")
            assert members["via_skipped"].linkname == str(workspace / "skipped" / ".." / "secret")
            assert members["fine"].linkname == "secret"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mutation_order", ["before_absolute_link", "after_absolute_link"])
    async def test_rebase_uses_archived_topology_when_workspace_changes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mutation_order: str
    ) -> None:
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        (workspace / "m-trigger").write_text("capture boundary", encoding="utf-8")
        if mutation_order == "before_absolute_link":
            (workspace / "dir").mkdir()
            (workspace / "outside").write_text("inside", encoding="utf-8")
            changed_path = workspace / "a-hop"
            changed_path.symlink_to(".")
            absolute_link = workspace / "z-link"
            original_target = str(workspace / "a-hop" / ".." / "outside")
            replacement_target = "dir"
        else:
            (workspace / "q").mkdir()
            (workspace / "q" / "hop").symlink_to("..")
            changed_path = workspace / "z-target"
            changed_path.write_text("inside", encoding="utf-8")
            absolute_link = workspace / "a-link"
            original_target = str(changed_path)
            replacement_target = "q/hop/../outside"
        absolute_link.symlink_to(original_target)

        original_addfile = tarfile.TarFile.addfile
        mutated = False

        def addfile_with_workspace_mutation(
            archive: tarfile.TarFile,
            member: tarfile.TarInfo,
            fileobj: io.BufferedReader | None = None,
        ) -> None:
            nonlocal mutated
            original_addfile(archive, member, fileobj)
            # Change the live tree at a deterministic boundary in archive capture.
            if member.name == "./m-trigger" and not mutated:
                changed_path.unlink()
                changed_path.symlink_to(replacement_target)
                mutated = True

        monkeypatch.setattr(tarfile.TarFile, "addfile", addfile_with_workspace_mutation)
        blob = await _RecordingUnixLocalSession(workspace).persist_workspace()
        assert mutated
        with tarfile.open(fileobj=cast(io.BytesIO, blob), mode="r:*") as archive:
            assert archive.getmember(f"./{absolute_link.name}").linkname == original_target

        restored_root = tmp_path / "restored"
        restored_root.mkdir()
        sentinel = restored_root / "keep.txt"
        sentinel.write_text("unchanged", encoding="utf-8")
        blob.seek(0)
        with pytest.raises(WorkspaceArchiveWriteError):
            await _RecordingUnixLocalSession(restored_root).hydrate_workspace(blob)
        assert sentinel.read_text(encoding="utf-8") == "unchanged"
        assert list(restored_root.iterdir()) == [sentinel]

    @pytest.mark.asyncio
    async def test_persisted_workspace_hydrates_into_a_new_root(self, tmp_path: Path) -> None:
        workspace = self._workspace(tmp_path)
        (workspace / "outside").unlink()  # Hydrate rejects external targets by design.
        blob = await _RecordingUnixLocalSession(workspace).persist_workspace()

        restored_root = tmp_path / "restored"
        restored = _RecordingUnixLocalSession(restored_root)
        await restored.hydrate_workspace(blob)

        assert not (restored_root / "dev.fifo").exists()
        assert os.readlink(restored_root / "abs_inside") == "a.txt"
        assert (restored_root / "abs_inside").read_text(encoding="utf-8") == "shared"
        assert (restored_root / "sub" / "abs_up").read_text(encoding="utf-8") == "shared"


@pytest.mark.asyncio
@pytest.mark.parametrize("parent_alias", [False, True])
@pytest.mark.parametrize("directory_mode", [0o700, 0o300])
async def test_hydrate_workspace_preserves_configured_root_alias(
    tmp_path: Path, parent_alias: bool, directory_mode: int
) -> None:
    physical_parent = tmp_path / "physical"
    physical_parent.mkdir()
    workspace = physical_parent / "workspace"
    workspace.mkdir()
    logical_parent = physical_parent
    if parent_alias:
        logical_parent = tmp_path / "parent-alias"
        logical_parent.symlink_to(physical_parent, target_is_directory=True)
    configured_root = logical_parent / "root-alias"
    configured_root.symlink_to("workspace", target_is_directory=True)
    physical_parent.chmod(directory_mode)
    workspace.chmod(directory_mode)
    session = await UnixLocalSandboxClient(inherit_host_environment=False).create(
        manifest=Manifest(root=str(configured_root))
    )
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        member = tarfile.TarInfo("nested/data.txt")
        member.size = len(b"contents")
        tar.addfile(member, io.BytesIO(b"contents"))
    buf.seek(0)
    try:
        await session.hydrate_workspace(buf)
        assert (workspace / "nested/data.txt").read_bytes() == b"contents"
        assert configured_root.is_symlink()
        assert configured_root.resolve() == workspace
    finally:
        physical_parent.chmod(0o700)
        workspace.chmod(0o700)
        await session.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("parent_alias", [False, True])
async def test_hydrate_workspace_preserves_write_only_directory_access(
    tmp_path: Path, parent_alias: bool
) -> None:
    host_parent = tmp_path / "host"
    host_parent.mkdir()
    if parent_alias:
        alias = tmp_path / "alias"
        alias.symlink_to(host_parent, target_is_directory=True)
        host_parent = alias
    workspace = host_parent / "workspace"
    parent = workspace / "nested"
    parent.mkdir(parents=True)
    workspace.chmod(0o300)
    parent.chmod(0o300)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        member = tarfile.TarInfo("nested/data.txt")
        member.size = len(b"contents")
        tar.addfile(member, io.BytesIO(b"contents"))
    buf.seek(0)
    try:
        await _RecordingUnixLocalSession(workspace).hydrate_workspace(buf)
    finally:
        workspace.chmod(0o700)
        parent.chmod(0o700)

    assert (parent / "data.txt").read_bytes() == b"contents"


@pytest.mark.asyncio
async def test_hydrate_workspace_retains_opened_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A benign directory rename inside the workspace isolates parent identity from
    # its pathname, without traversing a link or accessing anything outside the fixture.
    workspace = tmp_path / "workspace"
    parent = workspace / "nested"
    parent.mkdir(parents=True)
    retained = workspace / "retained"
    original_open = os.open
    renamed = False

    def rename_before_leaf_open(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        nonlocal renamed
        if os.fsdecode(path).endswith("data.txt") and flags & os.O_CREAT:
            assert not renamed
            parent.rename(retained)
            parent.mkdir()
            renamed = True
        return original_open(path, flags, mode, dir_fd=dir_fd)

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        member = tarfile.TarInfo("nested/data.txt")
        member.size = len(b"contents")
        tar.addfile(member, io.BytesIO(b"contents"))
    buf.seek(0)
    monkeypatch.setattr(os, "open", rename_before_leaf_open)

    await _RecordingUnixLocalSession(workspace).hydrate_workspace(buf)

    assert renamed
    assert (retained / "data.txt").read_bytes() == b"contents"
    assert list(parent.iterdir()) == []


@pytest.mark.asyncio
async def test_hydrate_workspace_cancellation_waits_for_the_extracting_worker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancelled hydrate must not leave a worker writing into the workspace.

    `restore_snapshot_into_workspace_on_resume` closes the archive stream in a `finally` as
    soon as its await returns, so if cancellation propagated while the extractor was still
    running it would read a closed stream and write into a workspace resume then clears.
    """
    workspace = tmp_path / "workspace"
    session = _RecordingUnixLocalSession(workspace)

    started = threading.Event()
    events: list[str] = []

    def _slow_extract(tar: object, **kwargs: object) -> None:
        _ = tar, kwargs
        events.append("extract-start")
        started.set()
        time.sleep(0.2)
        events.append("extract-end")

    monkeypatch.setattr(unix_local_module, "safe_extract_tarfile", _slow_extract)

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w"):
        pass
    buf.seek(0)

    task = asyncio.create_task(session.hydrate_workspace(buf))
    while not started.is_set():
        await asyncio.sleep(0.005)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    # The worker finished before the caller observed cancellation, so the archive stream and
    # the workspace root are only released once nothing is still writing to them.
    assert events == ["extract-start", "extract-end"]
    assert not buf.closed


class TestUnixLocalApplyPatchRename:
    """apply_patch renames against a real filesystem, not a model of one.

    Every other test of this behaviour drives a session double. A double can only be wrong in
    the same direction as the code it was written beside. The default macOS volume folds case,
    so on the macOS runner these exercise the case that loses the file.
    """

    @pytest.mark.asyncio
    @pytest.mark.requires_native_macos_sandbox
    async def test_case_only_move_to_keeps_the_file(self, tmp_path: Path) -> None:
        workspace = tmp_path / "workspace"
        client = UnixLocalSandboxClient()
        manifest = Manifest(root=str(workspace))

        async with await client.create(manifest=manifest, snapshot=None, options=None) as session:
            await session.write(Path("notes.txt"), io.BytesIO(b"alpha\nbeta\n"))

            source = workspace / "notes.txt"
            destination = workspace / "Notes.txt"
            if not await session.same_file(source, destination):
                pytest.skip("this volume does not fold case, so it cannot exercise the bug")

            await session.apply_patch(
                ApplyPatchOperation(
                    type="update_file",
                    path="notes.txt",
                    diff="@@\n alpha\n-beta\n+gamma\n",
                    move_to="Notes.txt",
                )
            )

            names = sorted(entry.name for entry in workspace.iterdir())
            assert names == ["Notes.txt"]
            assert destination.read_bytes() == b"alpha\ngamma\n"

    @pytest.mark.asyncio
    @pytest.mark.requires_native_macos_sandbox
    async def test_move_to_an_existing_directory_keeps_the_source(self, tmp_path: Path) -> None:
        """A directory destination is refused, and the source is where it was.

        The destination write must fail before the editor removes the source.
        """
        workspace = tmp_path / "workspace"
        client = UnixLocalSandboxClient()
        manifest = Manifest(root=str(workspace))

        async with await client.create(manifest=manifest, snapshot=None, options=None) as session:
            await session.write(Path("notes.txt"), io.BytesIO(b"alpha\nbeta\n"))
            await session.mkdir(Path("docs"))

            with pytest.raises(WorkspaceArchiveWriteError):
                await session.apply_patch(
                    ApplyPatchOperation(
                        type="update_file",
                        path="notes.txt",
                        diff="@@\n alpha\n-beta\n+gamma\n",
                        move_to="docs",
                    )
                )

            assert (workspace / "notes.txt").read_bytes() == b"alpha\nbeta\n"
            assert sorted(entry.name for entry in (workspace / "docs").iterdir()) == []

    @pytest.mark.asyncio
    @pytest.mark.requires_native_macos_sandbox
    async def test_same_file_answers_for_real_paths(self, tmp_path: Path) -> None:
        workspace = tmp_path / "workspace"
        client = UnixLocalSandboxClient()
        manifest = Manifest(root=str(workspace))

        async with await client.create(manifest=manifest, snapshot=None, options=None) as session:
            await session.write(Path("one.txt"), io.BytesIO(b"one\n"))
            await session.write(Path("two.txt"), io.BytesIO(b"two\n"))

            assert await session.same_file(workspace / "one.txt", workspace / "one.txt") is True
            assert await session.same_file(workspace / "one.txt", workspace / "two.txt") is False


def _exclusive_write_session(root: Path) -> UnixLocalSandboxSession:
    return UnixLocalSandboxSession(
        state=UnixLocalSandboxSessionState(
            manifest=Manifest(root=str(root)),
            snapshot=NoopSnapshot(id="noop"),
        )
    )


@pytest.mark.asyncio
async def test_apply_patch_create_through_the_session_rejects_a_dangling_symlink(
    tmp_path: Path,
) -> None:
    """Drive the real caller path.

    WorkspaceEditor normalizes the destination before dispatching, and this backend
    resolves leaf symlinks, so a create aimed at a dangling link used to land on the
    link's absent target and report success.
    """
    session = _exclusive_write_session(tmp_path)
    (tmp_path / "link.txt").symlink_to(tmp_path / "missing.txt")

    with pytest.raises(ApplyPatchDiffError):
        await session.apply_patch(
            ApplyPatchOperation(type="create_file", path="link.txt", diff="+clobbered\n")
        )

    assert not (tmp_path / "missing.txt").exists()
    assert (tmp_path / "link.txt").is_symlink()


@pytest.mark.asyncio
async def test_apply_patch_create_through_the_session_rejects_a_directory(
    tmp_path: Path,
) -> None:
    session = _exclusive_write_session(tmp_path)
    (tmp_path / "adir").mkdir()

    with pytest.raises(ApplyPatchDiffError):
        await session.apply_patch(
            ApplyPatchOperation(type="create_file", path="adir", diff="+clobbered\n")
        )

    assert list((tmp_path / "adir").iterdir()) == []


@pytest.mark.asyncio
async def test_apply_patch_create_through_the_session_keeps_existing_content(
    tmp_path: Path,
) -> None:
    session = _exclusive_write_session(tmp_path)
    (tmp_path / "notes.txt").write_bytes(b"important\n")

    with pytest.raises(ApplyPatchDiffError):
        await session.apply_patch(
            ApplyPatchOperation(type="create_file", path="notes.txt", diff="+clobbered\n")
        )

    assert (tmp_path / "notes.txt").read_bytes() == b"important\n"


@pytest.mark.asyncio
async def test_apply_patch_create_through_the_session_writes_a_new_nested_file(
    tmp_path: Path,
) -> None:
    session = _exclusive_write_session(tmp_path)

    await session.apply_patch(
        ApplyPatchOperation(type="create_file", path="nested/dir/new.txt", diff="+hello\n")
    )

    assert (tmp_path / "nested" / "dir" / "new.txt").read_text() == "hello"
    assert not any(p.name.startswith(".") for p in (tmp_path / "nested" / "dir").iterdir())


@pytest.mark.asyncio
async def test_apply_patch_create_through_the_session_reports_a_file_parent_as_a_write_error(
    tmp_path: Path,
) -> None:
    """A parent that is a regular file is not a collision on the requested name.

    Reporting it as one would tell the model to use update_file for a target that does
    not exist and cannot be updated.
    """
    session = _exclusive_write_session(tmp_path)
    (tmp_path / "parent").write_bytes(b"i am a file\n")

    with pytest.raises(WorkspaceArchiveWriteError):
        await session.apply_patch(
            ApplyPatchOperation(type="create_file", path="parent/child.txt", diff="+hi\n")
        )


@pytest.mark.asyncio
async def test_apply_patch_create_accepts_a_destination_at_the_component_limit(
    tmp_path: Path,
) -> None:
    """A filename accepted by ordinary writes must still support Add File."""
    session = _exclusive_write_session(tmp_path)
    long_name = "a" * 250 + ".txt"
    # Confirm the platform really does accept this name, so the test fails for the
    # right reason rather than because the limit is lower here.
    probe = tmp_path / long_name
    probe.write_text("probe")
    probe.unlink()

    await session.apply_patch(
        ApplyPatchOperation(type="create_file", path=long_name, diff="+hello\n")
    )

    assert (tmp_path / long_name).read_text() == "hello"


@pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses directory write permissions")
@pytest.mark.asyncio
async def test_apply_patch_create_reports_collision_inside_a_read_only_parent(
    tmp_path: Path,
) -> None:
    """A visible collision reports the supported update alternative."""
    session = _exclusive_write_session(tmp_path)
    parent = tmp_path / "locked"
    parent.mkdir()
    target = parent / "notes.txt"
    target.write_bytes(b"important\n")
    parent.chmod(0o555)
    try:
        with pytest.raises(ApplyPatchDiffError):
            await session.apply_patch(
                ApplyPatchOperation(
                    type="create_file", path="locked/notes.txt", diff="+clobbered\n"
                )
            )
        assert target.read_bytes() == b"important\n"
    finally:
        parent.chmod(0o755)


@pytest.mark.asyncio
async def test_apply_patch_create_supports_a_symlinked_parent(tmp_path: Path) -> None:
    """A supported internal symlink parent must still work.

    The ordinary write path resolves these safe aliases, so the exclusive create has to
    resolve the parent too and keep only the leaf name unresolved. Passing the whole path
    through unresolved made the file ops open the parent with O_NOFOLLOW and fail.
    """
    session = _exclusive_write_session(tmp_path)
    (tmp_path / "real").mkdir()
    (tmp_path / "internal").symlink_to(tmp_path / "real", target_is_directory=True)

    await session.apply_patch(
        ApplyPatchOperation(type="create_file", path="internal/new.txt", diff="+hello\n")
    )

    assert (tmp_path / "real" / "new.txt").read_text() == "hello"

    # The leaf is still unresolved, so a dangling link at the target name is rejected.
    (tmp_path / "real" / "dangling.txt").symlink_to(tmp_path / "real" / "missing.txt")
    with pytest.raises(ApplyPatchDiffError):
        await session.apply_patch(
            ApplyPatchOperation(type="create_file", path="internal/dangling.txt", diff="+x\n")
        )
    assert not (tmp_path / "real" / "missing.txt").exists()


@pytest.mark.asyncio
async def test_base_default_create_allows_a_missing_parent(tmp_path: Path) -> None:
    """Provider defaults retain the released mkdir/write behavior for nested creates."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    session = FilesystemTestSandboxSession(
        state=UnixLocalSandboxSessionState(
            manifest=Manifest(root=str(workspace)),
            snapshot=NoopSnapshot(id="noop"),
        )
    )

    await session.apply_patch(
        ApplyPatchOperation(type="create_file", path="newdir/file.txt", diff="+hello\n")
    )

    assert (workspace / "newdir" / "file.txt").read_text() == "hello"


@pytest.mark.asyncio
async def test_base_default_create_preserves_provider_write_semantics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = FilesystemTestSandboxSession(
        state=UnixLocalSandboxSessionState(
            manifest=Manifest(root=str(tmp_path)), snapshot=NoopSnapshot(id="noop")
        )
    )
    target = tmp_path / "existing.txt"
    target.write_bytes(b"previous")

    async def no_new_probe(*args: object, **kwargs: object) -> ExecResult:
        raise AssertionError("Creation must not add an exec requirement to providers")

    monkeypatch.setattr(session, "_exec_internal", no_new_probe)
    await session.apply_patch(
        ApplyPatchOperation(type="create_file", path="existing.txt", diff="+replacement\n")
    )
    assert target.read_bytes() == b"replacement"


@pytest.mark.asyncio
async def test_client_delete_keeps_workspace_removal_off_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The event loop must keep running while `delete()` removes the workspace root.

    The removal walks the whole workspace tree, so running it inline starves every other
    task on the loop for its full duration. `rm(recursive=True)`, `persist_workspace`, and
    `hydrate_workspace` already hand that work to `run_blocking_workspace_io`.

    The handshake below measures the removal itself rather than the whole `delete()` call,
    so an `await` elsewhere in the method, such as the ephemeral unmount loop, cannot
    satisfy it.
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "payload.txt").write_text("payload", encoding="utf-8")

    client = UnixLocalSandboxClient()
    session = await client.resume(
        UnixLocalSandboxSessionState(
            manifest=Manifest(root=str(workspace)),
            snapshot=NoopSnapshot(id="noop"),
            workspace_root_owned=True,
        )
    )

    real_rmtree = shutil.rmtree
    removal_started = threading.Event()
    loop_advanced = threading.Event()
    loop_advanced_during_removal: list[bool] = []

    def _slow_rmtree(path: object, *args: object, **kwargs: object) -> None:
        removal_started.set()
        # The observer can only answer while the removal is in flight if the loop is
        # still free. An inline removal holds the loop here until this call returns.
        loop_advanced_during_removal.append(loop_advanced.wait(timeout=5.0))
        real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(unix_local_module.shutil, "rmtree", _slow_rmtree)

    async def _observe_loop() -> None:
        while not removal_started.is_set():
            await asyncio.sleep(0)
        loop_advanced.set()

    observer = asyncio.create_task(_observe_loop())
    try:
        returned = await client.delete(session)
    finally:
        observer.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await observer

    assert removal_started.is_set()
    assert loop_advanced_during_removal == [True]
    # The removal still targets the manifest root, and `delete()` still hands the same
    # session back to the caller.
    assert not workspace.exists()
    assert returned is session


class _FingerprintSession(UnixLocalSandboxSession):
    def __init__(self, workspace: Path, cache: Path) -> None:
        super().__init__(
            state=UnixLocalSandboxSessionState(
                manifest=Manifest(
                    root=str(workspace),
                    extra_path_grants=(SandboxPathGrant(path=str(cache.parent)),),
                ),
                snapshot=NoopSnapshot(id="noop"),
            )
        )
        self.cache = cache

    def _snapshot_fingerprint_cache_path(self) -> Path:
        return self.cache

    async def _ensure_runtime_helper_installed(self, helper: RuntimeHelperScript) -> PurePath:
        raise AssertionError("UnixLocal fingerprinting must not install shared helpers")


@pytest.mark.asyncio
@pytest.mark.requires_native_macos_sandbox
async def test_unix_fingerprint_uses_packaged_source_and_preserves_cache_and_skips(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace with spaces"
    workspace.mkdir()
    cache = tmp_path / "cache" / "fingerprint.json"
    cache.parent.mkdir()
    durable = workspace / "notes.txt"
    durable.write_text("saved content")
    skipped = workspace / "scratch.txt"
    skipped.write_text("temporary one")
    session = _FingerprintSession(workspace, cache)
    session.register_persist_workspace_skip_path("scratch.txt")

    first = await session._compute_and_cache_snapshot_fingerprint(version="test-version")
    assert first["version"] == "test-version"
    assert json.loads(cache.read_text()) == first
    assert await session._read_cached_snapshot_fingerprint() == first
    skipped.write_text("temporary two")
    assert await session._compute_and_cache_snapshot_fingerprint(version="test-version") == first
    durable.write_text("changed saved content")
    assert await session._compute_and_cache_snapshot_fingerprint(version="test-version") != first
    assert await session._compute_and_cache_snapshot_fingerprint(version="another-version") != first


@pytest.mark.asyncio
async def test_unix_fingerprint_failure_keeps_internal_diagnostic_label(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = _FingerprintSession(tmp_path, tmp_path / "fingerprint.json")

    async def fail(*command: str | Path, timeout: float | None = None) -> ExecResult:
        return ExecResult(stdout=b"", stderr=b"synthetic failure", exit_code=1)

    monkeypatch.setattr(session, "_exec_internal", fail)
    with pytest.raises(ExecNonZeroError) as raised:
        await session._compute_and_cache_snapshot_fingerprint()
    assert raised.value.command[0] == "compute_workspace_fingerprint"
    assert WORKSPACE_FINGERPRINT_HELPER.content not in str(raised.value)
    assert WORKSPACE_FINGERPRINT_HELPER.content not in repr(raised.value.context)


@pytest.mark.asyncio
async def test_default_fingerprint_helper_keeps_remote_installation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = _FingerprintSession(tmp_path, tmp_path / "fingerprint.json")
    requested: list[RuntimeHelperScript] = []

    async def install(helper: RuntimeHelperScript) -> PurePath:
        requested.append(helper)
        return helper.install_path

    monkeypatch.setattr(session, "_ensure_runtime_helper_installed", install)
    command = await BaseSandboxSession._workspace_fingerprint_helper_command(session)
    assert requested == [WORKSPACE_FINGERPRINT_HELPER]
    assert command == [str(WORKSPACE_FINGERPRINT_HELPER.install_path)]
