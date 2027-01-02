import sys

if sys.platform == "win32":  # pragma: no cover
    raise ImportError(
        "UnixLocalSandbox is not supported on Windows. "
        "Use DockerSandboxClient or another sandbox backend."
    )

import asyncio
import copy
import errno
import fcntl
import grp
import inspect
import io
import json
import logging
import os
import shlex
import shutil
import signal
import subprocess
import tarfile
import tempfile
import termios
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable, Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path, PurePosixPath
from stat import S_IMODE, S_ISREG
from typing import IO, Literal, cast

from pydantic import PrivateAttr

from ...exceptions import UserError
from ...logger import log_tool_action_warning
from .._mount_security import redact_mount_error_data
from ..entries import File, LocalDir, Mount
from ..entries.mounts.patterns import generated_mount_paths
from ..errors import (
    ExecNonZeroError,
    ExecTimeoutError,
    ExecTransportError,
    PtySessionNotFoundError,
    WorkspaceArchiveReadError,
    WorkspaceArchiveWriteError,
    WorkspaceReadNotFoundError,
    WorkspaceRootNotFoundError,
    WorkspaceStartError,
    WorkspaceStopError,
)
from ..files import EntryKind, FileEntry
from ..manifest import Manifest
from ..session import SandboxSession, SandboxSessionState, manifest_ops
from ..session.base_sandbox_session import BaseSandboxSession
from ..session.dependencies import Dependencies
from ..session.manager import Instrumentation
from ..session.pty_output import collect_pty_output
from ..session.pty_types import (
    PTY_PROCESSES_MAX,
    PTY_PROCESSES_WARNING,
    PtyExecUpdate,
    _settle_pty_cleanup,
    allocate_pty_process_id,
    clamp_pty_yield_time_ms,
    process_id_to_prune_from_meta,
    resolve_pty_write_yield_time_ms,
)
from ..session.runtime_helpers import WORKSPACE_FINGERPRINT_HELPER
from ..session.sandbox_client import BaseSandboxClient, BaseSandboxClientOptions
from ..session.workspace_payloads import coerce_write_payload
from ..snapshot import SnapshotBase, SnapshotSpec, resolve_snapshot
from ..types import ExecResult, ExposedPortEndpoint, Permissions, User
from ..util.blocking_io import run_blocking_workspace_io
from ..util.tar_utils import (
    UnsafeTarMemberError,
    safe_extract_tarfile,
    should_skip_tar_member,
    validate_tarfile,
)
from ..workspace_paths import _raise_if_filesystem_root
from . import _unix_local_file_ops
from ._unix_local_files import _UnixLocalFiles, _WorkspaceRollback

# Capture installed SDK code at import, before a session can run workspace processes.
_USER_FILE_WORKER_SOURCE = inspect.getsource(_unix_local_file_ops)
_DEFAULT_WORKSPACE_PREFIX = "sandbox-local-"
_DEFAULT_MANIFEST_ROOT = cast(str, Manifest.model_fields["root"].default)
_EXEC_CANCEL_GRACE_SECONDS = 1.0
_PTY_READ_CHUNK_BYTES = 16_384
_PTY_CHILD_SIGNAL_DEFAULTS = (signal.SIGINT, signal.SIGQUIT)
_PTY_FD_CLOSE_GRACE_SECONDS = 0.1
_HOST_ENVIRONMENT_ALLOWLIST = frozenset(
    {
        "PATH",
        "LANG",
        "LC_ALL",
        "LC_COLLATE",
        "LC_CTYPE",
        "LC_MESSAGES",
        "LC_MONETARY",
        "LC_NUMERIC",
        "LC_TIME",
        "TZ",
        "TERM",
        "TMPDIR",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "NODE_EXTRA_CA_CERTS",
        "UV_PYTHON",
        "NO_COLOR",
        "FORCE_COLOR",
        "CI",
    }
)

logger = logging.getLogger(__name__)

_INCOMPLETE_CREATE_MESSAGE = (
    "File creation failed after claiming the destination. The file may contain incomplete "
    "contents. Inspect the destination before using update_file or removing it to retry; "
    "retrying Add File without inspection is unsafe."
)


def _stop_cancelled_exec(
    launch: asyncio.Future[asyncio.subprocess.Process],
) -> asyncio.subprocess.Process | None:
    try:
        proc = launch.result()
    except (Exception, asyncio.CancelledError):
        return None

    # A detached process can hold the pipes open long after the leader was reaped.
    # Check the child without consuming its exit status, even if asyncio's notification is late.
    with suppress(OSError):
        if proc.returncode is None and os.getpgid(proc.pid) == proc.pid:
            if (
                not hasattr(os, "waitid")
                or os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is None
            ):
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except PermissionError:
                    proc.kill()

    # Process.wait() can depend on both pipe readers reaching EOF. Process has no
    # public API for closing just those readers without signaling the process again.
    transport: asyncio.SubprocessTransport | None = getattr(proc, "_transport", None)
    if transport is None:
        return proc
    for fd in (1, 2):
        with suppress(Exception):
            pipe = transport.get_pipe_transport(fd)
            if pipe is not None:
                pipe.close()
    return proc


async def _cancel_exec(launch: asyncio.Task[asyncio.subprocess.Process]) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _EXEC_CANCEL_GRACE_SECONDS

    async def wait_until_deadline(
        task: asyncio.Task[int] | asyncio.Task[asyncio.subprocess.Process],
    ) -> None:
        # asyncio.wait leaves the owned operation intact on repeated cancellation.
        while not task.done() and loop.time() < deadline:
            with suppress(asyncio.CancelledError):
                await asyncio.wait({task}, timeout=deadline - loop.time())

    await wait_until_deadline(launch)
    if not launch.done():
        launch.add_done_callback(_stop_cancelled_exec)
        return

    proc = _stop_cancelled_exec(launch)
    if proc is not None and proc.returncode is None:
        waiter = asyncio.create_task(proc.wait())
        try:
            await wait_until_deadline(waiter)
            if waiter.done():
                waiter.result()
        finally:
            waiter.cancel()


def _mount_path_diagnostic_extra(mount_path: Path) -> dict[str, object]:
    return {"mount_path": str(mount_path)}


def _close_fd_quietly(fd: int) -> None:
    with suppress(OSError):
        os.close(fd)


# Symlink hops followed while proving that a rebased target stays under the root. Linux
# gives up after 40 (ELOOP); a workspace that needs more is not worth restoring.
_MAX_SYMLINK_HOPS = 40


def _symlink_target_stays_under(
    members: Mapping[str, tarfile.TarInfo], *, link_name: str, target: str
) -> bool:
    """Whether a rebased, link-relative target provably resolves under the workspace root.

    The rebase keeps the components after the root verbatim, so ``a/link/../tmp`` is only
    inside the workspace if ``a/link`` resolves inside it: with ``a/link -> ..`` it names
    ``/tmp`` once restored, while the strict extractor's lexical check accepts the relative
    form. The walk applies ``..`` to a link's target the way the kernel does and only
    follows the archive's own relative links, which restore verbatim; a hop through a
    link whose target is absolute proves nothing about the restored tree (on the live tree
    it may happen to lead back inside), so it fails the proof, as do leaving the root and
    exceeding the hop budget.

    Every other component must be established by the snapshot itself: it has to exist in
    the archive and be a directory unless it is the last one, which must be a regular
    file. Directory and root targets stay absolute because another relative link can
    traverse them before a parent step. ``hydrate_workspace`` extracts
    into an existing root, so a component the snapshot does not create may already be a
    symlink in the destination and send the restored link elsewhere; only snapshot-owned
    components are protected by the extractor's destination checks. A target that cannot
    be proven contained keeps its absolute form, which hydrate refuses as it always has.
    """

    pending = list(reversed((*PurePosixPath(link_name).parent.parts, *PurePosixPath(target).parts)))
    resolved: list[str] = []
    hops = 0
    while pending:
        part = pending.pop()
        if part in ("", "."):
            continue
        if part == "..":
            if not resolved:
                return False
            resolved.pop()
            continue
        rel_name = "/".join([*resolved, part])
        candidate = members.get(rel_name)
        if candidate is None:
            return False
        if candidate.issym():
            hops += 1
            link_target = candidate.linkname
            if hops > _MAX_SYMLINK_HOPS or link_target.startswith("/"):
                return False
            pending.extend(reversed(PurePosixPath(link_target).parts))
            continue
        if pending:
            if not candidate.isdir():
                return False
        elif not (candidate.isdir() or candidate.isreg()):
            return False
        resolved.append(part)
    return bool(resolved) and members["/".join(resolved)].isreg()


def _rebase_symlink_target(linkname: str, *, link_name: str, roots: tuple[Path, ...]) -> str:
    """Rewrite an absolute symlink target under the workspace root as a link-relative one.

    Only the root prefix is replaced; the remaining components are kept verbatim (no
    normalization), because ``..`` after a symlink component is resolved by the kernel
    against the link target, so ``<root>/current/../config`` with ``current -> releases/v1``
    names ``releases/config`` and must stay ``current/../config``. Absolute targets outside
    the workspace are returned unchanged. A leading ``//`` is collapsed to ``/`` (Linux
    treats them alike).
    """

    target = "/" + linkname.lstrip("/")
    for candidate_root in roots:
        prefix = candidate_root.as_posix().rstrip("/")
        if target == prefix:
            rest = ""
        elif target.startswith(prefix + "/"):
            # Consume the whole separator run at the boundary (`<root>//a.txt`), keeping
            # every later component, including `..`, untouched.
            rest = target[len(prefix) :].lstrip("/")
        else:
            continue
        # The link's own directory inside the archive holds no symlink components (the
        # archive validator rejects members beneath a symlink), so climbing it is exact.
        climb = "/".join([".."] * len(PurePosixPath(link_name).parent.parts))
        if rest and climb:
            return f"{climb}/{rest}"
        return rest or climb or "."
    return linkname


def _restore_pty_child_signal_defaults() -> None:
    for signum in _PTY_CHILD_SIGNAL_DEFAULTS:
        signal.signal(signum, signal.SIG_DFL)


class UnixLocalSandboxSessionState(SandboxSessionState):
    type: Literal["unix_local"] = "unix_local"
    workspace_root_owned: bool = False
    # Only a successful live start can establish attachment identity on this host.
    _live_mounts: dict[Path, tuple[Mount, os.stat_result]] = PrivateAttr(default_factory=dict)


class UnixLocalSandboxClientOptions(BaseSandboxClientOptions):
    type: Literal["unix_local"] = "unix_local"
    exposed_ports: tuple[int, ...] = ()

    def __init__(
        self,
        exposed_ports: tuple[int, ...] = (),
        *,
        type: Literal["unix_local"] = "unix_local",
    ) -> None:
        super().__init__(
            type=type,
            exposed_ports=exposed_ports,
        )


@dataclass
class _UnixPtyProcessEntry:
    process: subprocess.Popen[bytes]
    tty: bool
    primary_fd: int | None = None
    write_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    write_ready: asyncio.Event = field(default_factory=asyncio.Event)
    last_used: float = field(default_factory=time.monotonic)
    output_chunks: deque[bytes] = field(default_factory=deque)
    output_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    output_notify: asyncio.Event = field(default_factory=asyncio.Event)
    output_closed: asyncio.Event = field(default_factory=asyncio.Event)
    pump_tasks: list[asyncio.Task[None]] = field(default_factory=list)
    wait_task: asyncio.Task[None] | None = None


class UnixLocalSandboxSession(BaseSandboxSession):
    """
    Unix-only session implementation that runs commands on the host and uses the host filesystem
    as the workspace (rooted at `self.state.manifest.root`).

    On Linux, commands run without OS-level confinement added by this backend. On macOS,
    commands use sandbox-exec filesystem restrictions, which do not provide network isolation.
    Workspace paths and SDK file API guards do not confine arbitrary Linux shell commands.
    Use this backend for trusted local execution or within externally provided isolation.

    User-scoped listing, writing, renaming, comparison and symlink removal require sudo access
    to a system python3 and its standard library. These operations run a trusted file worker
    in Python isolated mode, independently of the application's interpreter or virtual environment.
    """

    state: UnixLocalSandboxSessionState
    _running: bool
    _handoff_inputs: set[Path] | None = None
    _pty_lock: asyncio.Lock
    _pty_processes: dict[int, _UnixPtyProcessEntry]
    _reserved_pty_process_ids: set[int]
    _fd_close_tasks: set[asyncio.Task[None]]
    _host_environment_allowlist: frozenset[str] | None

    def __init__(self, *, state: UnixLocalSandboxSessionState) -> None:
        self.state = state
        self._running = False
        self._pty_lock = asyncio.Lock()
        self._pty_drain_lock = asyncio.Lock()
        self._pty_cleanup_depth = 0
        self._pty_generation = 0
        self._pty_starts: set[asyncio.Future[None]] = set()
        self._pty_processes = {}
        self._reserved_pty_process_ids = set()
        self._fd_close_tasks = set()
        self._host_environment_allowlist = None
        self._files = _UnixLocalFiles(state.manifest)

    @classmethod
    def from_state(cls, state: UnixLocalSandboxSessionState) -> "UnixLocalSandboxSession":
        return cls(state=state)

    async def _validate_manifest_application(
        self,
        *,
        only_ephemeral: bool = False,
        manifest: Manifest | None = None,
        session_running: bool | None = None,
    ) -> None:
        _ = (only_ephemeral, session_running)
        from .._mount_security import validate_manifest_mount_credential_boundaries

        validate_manifest_mount_credential_boundaries(
            manifest or self.state.manifest,
            provider_backend_id="unix_local",
        )

    async def _prepare_backend_workspace(self) -> None:
        workspace = Path(self.state.manifest.root)
        try:
            await run_blocking_workspace_io(partial(workspace.mkdir, parents=True, exist_ok=True))
        except OSError as e:
            raise WorkspaceStartError(path=workspace, cause=e) from e

    async def _after_start(self) -> None:
        if self._handoff_inputs is not None and not self._started_from_snapshot:
            # Record materialized names before a start-finish callback can remove them.
            names = await run_blocking_workspace_io(os.listdir, self.state.manifest.root)
            self._handoff_inputs.update(map(Path, names))
        self._files.discard_rollback()
        # Mark the session live only after restore/apply completes. A resumed UnixLocal session may
        # recreate an empty workspace after cleanup deleted the previous root, so reporting
        # "running" too early can incorrectly skip snapshot restoration based on a stale
        # fingerprint cache file.
        self._running = True

    async def _after_start_failed(self) -> None:
        self._running = False

    def _wrap_stop_error(self, error: Exception) -> Exception:
        return WorkspaceStopError(path=Path(self.state.manifest.root), cause=error)

    def _verified_mount_target(self, mount: Mount, path: Path) -> Path:
        # The manifest normalizes parent segments. A helper follows symlinks before evaluating them.
        target = path.resolve()
        if mount._resolve_mount_path(self, path).resolve() != target:
            raise WorkspaceStartError(path=path, context={"reason": "ambiguous_mount_target"})
        return target

    def _attached_mounts(self) -> dict[Path, tuple[Mount, os.stat_result]]:
        return {
            path: (mount, path.stat())
            for mount, path in self.state.manifest.mount_targets()
            if self._verified_mount_target(mount, path).is_mount()
        }

    async def _after_mount_applied(self, mount: Mount, dest: Path) -> None:
        await run_blocking_workspace_io(self._record_live_mount, mount, dest)

    def _record_live_mount(self, mount: Mount, dest: Path) -> None:
        target = mount._resolve_mount_path(self, dest).resolve()
        if target.is_mount():
            # Runner copies the manifest. Keep an independent snapshot of the acquired mount.
            self.state._live_mounts[target] = (mount.model_copy(deep=True), target.stat())

    def _persist_workspace_skip_relpaths(self) -> set[Path]:
        skip = super()._persist_workspace_skip_relpaths()
        # Retained helpers do not register their config again on a new session instance.
        for mount, _ in self.state._live_mounts.values():
            pattern = getattr(mount.mount_strategy, "pattern", None)
            skip.update(generated_mount_paths(pattern, self.state.session_id.hex))
        return skip

    def _recorded_attachment_paths(self) -> set[Path]:
        return {path for path in self.state._live_mounts if path.is_mount()}

    def _has_attached_workspace_mount(self) -> bool:
        root = self._workspace_root_path().resolve()
        return any(
            self._workspace_relpaths_overlap(root, target)
            for target in self._recorded_attachment_paths()
        )

    def _known_attachment(self, mount: Mount, path: Path, stat: os.stat_result) -> bool:
        previous = self.state._live_mounts.get(path.resolve())
        return previous is not None and previous[0] == mount and os.path.samestat(previous[1], stat)

    def _should_unmount_for_delete(self, mount: Mount, path: Path) -> bool:
        root = Path(self.state.manifest.root)
        resolved_root = root.resolve()
        target = self._verified_mount_target(mount, path)
        if root.is_symlink() or target in resolved_root.parents:
            raise OSError("Workspace root is not safe to remove")
        if not path.is_relative_to(root):
            if target.is_relative_to(resolved_root):
                raise OSError("Ambiguous workspace mount path")
            if not mount.ephemeral or not target.is_mount():
                return False
            if self.normalize_path(path, for_write=True).resolve() != target:
                raise OSError("Granted mount path is redirected")
        # Resolve the root separately so a host alias of the temporary directory is harmless.
        elif target != resolved_root / path.relative_to(root):
            raise OSError("Workspace mount path is redirected")
        elif not target.is_mount():
            return mount.ephemeral
        if not self._known_attachment(mount, path, target.stat()):
            raise OSError("Workspace mount ownership is unknown")
        return True

    def _retained_mounts(self) -> list[tuple[Mount, Path]]:
        retained: list[tuple[Mount, Path]] = []
        for path, (mount, stat) in self._attached_mounts().items():
            if not self._known_attachment(mount, path, stat):
                raise WorkspaceStartError(path=path, context={"reason": "unknown_existing_mount"})
            retained.append((mount, path))
        # Reapplying a changed manifest must not discard evidence of an older live attachment.
        for missing in self._recorded_attachment_paths() - {path.resolve() for _, path in retained}:
            raise WorkspaceStartError(path=missing, context={"reason": "unknown_existing_mount"})
        return retained

    def _mount_relpaths_within_workspace(self) -> set[Path]:
        paths = super()._mount_relpaths_within_workspace()
        # Absolute mount overrides may spell a stable workspace alias differently.
        root = self._workspace_root_path().resolve()
        targets = self._recorded_attachment_paths()
        for mount, path in self.state.manifest.mount_targets():
            # Also protect the original helper destination if a parent was redirected after start.
            targets.add(path.resolve())
            targets.add(mount._resolve_mount_path(self, path).resolve())
        for target in targets:
            if root.is_relative_to(target):
                paths.add(Path("."))
            elif target.is_relative_to(root):
                paths.add(target.relative_to(root))
        return paths

    async def _manifest_for_application(self) -> Manifest:
        _assert_unix_local_host_path_grants_unsupported(self.state.manifest)
        if self.state.manifest.users or self.state.manifest.groups:
            raise ValueError(
                "UnixLocalSandboxSession does not support manifest users or groups because "
                "provisioning would run on the host machine"
            )
        retained = await run_blocking_workspace_io(self._retained_mounts)
        if retained:
            return manifest_ops.without_retained_mounts(self.state.manifest, retained)
        return self.state.manifest

    async def provision_manifest_accounts(self) -> None:
        if self.state.manifest.users or self.state.manifest.groups:
            raise ValueError(
                "UnixLocalSandboxSession does not support manifest users or groups because "
                "provisioning would run on the host machine"
            )

    @contextmanager
    def _pty_cleanup(self) -> Iterator[None]:
        # Stop and shutdown nest pty_terminate_all. Reopen only after all cleanups finish.
        self._pty_cleanup_depth += 1
        try:
            yield
        finally:
            self._pty_cleanup_depth -= 1

    async def stop(self) -> None:
        with self._pty_cleanup():
            await super().stop()

    async def shutdown(self) -> None:
        with self._pty_cleanup():
            await super().shutdown()

    async def _after_shutdown(self) -> None:
        await self._wait_for_fd_close_tasks()
        # Best-effort: mark session not running. We intentionally do not delete the workspace
        # directory here; cleanup is handled by the Client.delete().
        self._running = False

    async def _after_stop(self) -> None:
        await self._wait_for_fd_close_tasks()

    async def _resolve_exposed_port(self, port: int) -> ExposedPortEndpoint:
        return ExposedPortEndpoint(host="127.0.0.1", port=port, tls=False)

    def supports_pty(self) -> bool:
        return True

    def _prepare_exec_command(
        self,
        *command: str | Path,
        shell: bool | list[str],
        user: str | User | None,
    ) -> list[str]:
        if shell is True:
            shell = ["sh", "-c"]
        return super()._prepare_exec_command(*command, shell=shell, user=user)

    async def _workspace_fingerprint_helper_command(self) -> list[str]:
        # Execute installed SDK source without a shared on-disk helper.
        return [
            "/bin/sh",
            "-c",
            WORKSPACE_FINGERPRINT_HELPER.content,
            "compute_workspace_fingerprint",
        ]

    async def _exec_internal(
        self, *command: str | Path, timeout: float | None = None
    ) -> ExecResult:
        env, cwd = await self._resolved_exec_context()
        workspace_root = await asyncio.to_thread(Path(cwd).resolve)
        command_parts = self._workspace_relative_command_parts(command, workspace_root)
        process_cwd, command_parts = self._shell_workspace_process_context(
            command_parts=command_parts,
            workspace_root=workspace_root,
            cwd=cwd,
        )
        exec_command = self._confined_exec_command(
            command_parts=command_parts,
            workspace_root=workspace_root,
            env=env,
        )

        # Cancellation during pipe setup must not let asyncio kill just the leader.
        launch = asyncio.create_task(
            asyncio.create_subprocess_exec(
                *exec_command,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=process_cwd,
                env=env,
                start_new_session=True,
            )
        )
        timed_out = False
        try:
            proc = await asyncio.shield(launch)

            async def communicate() -> tuple[bytes, bytes]:
                nonlocal timed_out
                try:
                    return await asyncio.wait_for(proc.communicate(), timeout=timeout)
                except asyncio.TimeoutError as e:
                    # Finish timeout handling before a later cancellation can intervene.
                    timed_out = True
                    with suppress(Exception):
                        os.killpg(proc.pid, signal.SIGKILL)
                    raise ExecTimeoutError(command=command, timeout_s=timeout, cause=e) from e

            # Keep repeated cancellation out of wait_for's own cancellation handling.
            output = asyncio.create_task(communicate())
            try:
                stdout, stderr = await asyncio.shield(output)
            finally:
                output.cancel()
        except asyncio.CancelledError:
            if not timed_out:
                with suppress(Exception, asyncio.CancelledError):
                    await _cancel_exec(launch)
            raise
        except ExecTimeoutError:
            raise
        except Exception as e:
            raise ExecTransportError(command=command, cause=e) from e

        return ExecResult(
            stdout=stdout or b"", stderr=stderr or b"", exit_code=proc.returncode or 0
        )

    async def pty_exec_start(
        self,
        *command: str | Path,
        timeout: float | None = None,
        shell: bool | list[str] = True,
        user: str | User | None = None,
        tty: bool = False,
        yield_time_s: float | None = None,
        max_output_tokens: int | None = None,
    ) -> PtyExecUpdate:
        _ = timeout
        if self._pty_cleanup_depth:
            raise ExecTransportError(command=command, message="PTY startup interrupted by cleanup.")
        generation = self._pty_generation
        env, cwd = await self._resolved_exec_context()
        workspace_root = await asyncio.to_thread(Path(cwd).resolve)
        sanitized_command = self._prepare_exec_command(*command, shell=shell, user=user)
        command_parts = self._workspace_relative_command_parts(sanitized_command, workspace_root)
        process_cwd, command_parts = self._shell_workspace_process_context(
            command_parts=command_parts,
            workspace_root=workspace_root,
            cwd=cwd,
        )
        exec_command = self._confined_exec_command(
            command_parts=command_parts,
            workspace_root=workspace_root,
            env=env,
        )

        if generation != self._pty_generation:
            raise ExecTransportError(command=command, message="PTY startup interrupted by cleanup.")

        # Include disposal of any evicted child, but never wait for the first output.
        registered: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._pty_starts.add(registered)
        try:
            entry = await self._spawn_pty(exec_command, process_cwd, env, tty)
            async with self._pty_lock:
                if generation == self._pty_generation:
                    process_id = allocate_pty_process_id(self._reserved_pty_process_ids)
                    self._reserved_pty_process_ids.add(process_id)
                    pruned_entry = self._prune_pty_processes_if_needed()
                    self._pty_processes[process_id] = entry
                    process_count = len(self._pty_processes)
                    entry.wait_task = asyncio.create_task(
                        self._watch_process_exit(entry, process_id, registered)
                    )
                else:
                    process_id = None

            if process_id is None:
                await self._terminate_pty_entry(entry)
                raise ExecTransportError(
                    command=command, message="PTY startup interrupted by cleanup."
                )
            if pruned_entry is not None:
                await self._terminate_pty_entry(pruned_entry)
                if generation != self._pty_generation:
                    raise ExecTransportError(
                        command=command, message="PTY startup interrupted by cleanup."
                    )
        finally:
            self._pty_starts.discard(registered)
            registered.set_result(None)

        if process_count >= PTY_PROCESSES_WARNING:
            logger.warning(
                "PTY process count reached warning threshold: %s active sessions",
                process_count,
            )

        yield_time_ms = 10_000 if yield_time_s is None else int(yield_time_s * 1000)
        output, original_token_count, output_closed = await self._collect_pty_output(
            entry=entry,
            yield_time_ms=clamp_pty_yield_time_ms(yield_time_ms),
            max_output_tokens=max_output_tokens,
        )
        return await self._finalize_pty_update(
            process_id=process_id,
            entry=entry,
            output=output,
            original_token_count=original_token_count,
            output_closed=output_closed,
            command=command,
        )

    async def _spawn_pty(
        self, exec_command: list[str], process_cwd: str, env: dict[str, str], tty: bool
    ) -> _UnixPtyProcessEntry:
        # An asyncio child watcher can reap a fast shell before registration, freeing its
        # PID for reuse. Keep the session leader waitable until we decide who owns the group.
        # Spawn directly as the Unix asyncio transport does.
        if tty:
            primary_fd, secondary_fd = os.openpty()

            def _preexec() -> None:
                os.setsid()
                fcntl.ioctl(secondary_fd, termios.TIOCSCTTY, 0)
                # PTY children should use default terminal signal behavior even if the parent
                # process temporarily ignores signals under the test runner.
                _restore_pty_child_signal_defaults()

            try:
                os.set_blocking(primary_fd, False)
                process = subprocess.Popen(  # noqa: ASYNC220
                    exec_command,
                    stdin=secondary_fd,
                    stdout=secondary_fd,
                    stderr=secondary_fd,
                    cwd=process_cwd,
                    env=env,
                    preexec_fn=_preexec,
                )
            except BaseException:
                with suppress(OSError):
                    os.close(primary_fd)
                with suppress(OSError):
                    os.close(secondary_fd)
                raise
            else:
                with suppress(OSError):
                    os.close(secondary_fd)
                entry = _UnixPtyProcessEntry(process=process, tty=True, primary_fd=primary_fd)
        else:
            child = subprocess.Popen(  # noqa: ASYNC220
                exec_command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=process_cwd,
                env=env,
                start_new_session=True,
            )
            entry = _UnixPtyProcessEntry(process=child, tty=False)

        return entry

    async def pty_write_stdin(
        self,
        *,
        session_id: int,
        chars: str,
        yield_time_s: float | None = None,
        max_output_tokens: int | None = None,
    ) -> PtyExecUpdate:
        async with self._pty_lock:
            entry = self._resolve_pty_session_entry(
                pty_processes=self._pty_processes,
                session_id=session_id,
            )

        if chars:
            if not entry.tty or entry.primary_fd is None:
                raise RuntimeError("stdin is not available for this process")
            await self._write_pty_input(session_id, entry, entry.primary_fd, chars)
            await asyncio.sleep(0.1)

        yield_time_ms = 250 if yield_time_s is None else int(yield_time_s * 1000)
        output, original_token_count, output_closed = await self._collect_pty_output(
            entry=entry,
            yield_time_ms=resolve_pty_write_yield_time_ms(
                yield_time_ms=yield_time_ms, input_empty=chars == ""
            ),
            max_output_tokens=max_output_tokens,
        )
        entry.last_used = time.monotonic()
        return await self._finalize_pty_update(
            process_id=session_id,
            entry=entry,
            output=output,
            original_token_count=original_token_count,
            output_closed=output_closed,
        )

    async def _write_pty_input(
        self, session_id: int, entry: _UnixPtyProcessEntry, fd: int, chars: str
    ) -> None:
        # Serialize whole pastes, but leave polling and cleanup free to make progress.
        async with entry.write_lock:
            loop = asyncio.get_running_loop()
            pending = memoryview(chars.encode("utf-8"))
            while pending:
                if self._pty_processes.get(session_id) is not entry:
                    raise PtySessionNotFoundError(session_id=session_id)
                if entry.output_closed.is_set():
                    return
                try:
                    written = os.write(fd, pending)
                except BlockingIOError:
                    entry.write_ready.clear()
                    loop.add_writer(fd, entry.write_ready.set)
                    try:
                        await entry.write_ready.wait()
                    finally:
                        loop.remove_writer(fd)
                except OSError as e:
                    if e.errno in {errno.EIO, errno.EBADF, errno.EPIPE, errno.ECONNRESET}:
                        return
                    raise
                else:
                    pending = pending[written:]
                    if pending:
                        await asyncio.sleep(0)

    async def pty_terminate_all(self) -> None:
        with self._pty_cleanup():
            # Another drain must not observe an empty table while detached entries are still live.
            async with self._pty_drain_lock:
                await self._drain_pty_processes()

    async def _drain_pty_processes(self) -> None:
        async with self._pty_lock:
            # Keep launches visible to a later shutdown even if this cleanup is cancelled.
            self._pty_generation += 1
            starts = self._pty_starts.copy()
            entries = [self._detach_pty_entry(pid) for pid in list(self._pty_processes)]

        async def close_entries() -> None:
            results = await asyncio.gather(
                *(self._terminate_pty_entry(entry) for entry in entries), return_exceptions=True
            )
            for result in results:
                if isinstance(result, BaseException):
                    raise result

        if entries:
            # Cancellation must not abandon the rest of the detached table.
            await _settle_pty_cleanup(close_entries())
        if starts:
            await asyncio.wait(starts)

    async def _resolved_exec_context(self) -> tuple[dict[str, str], str]:
        if self._host_environment_allowlist is None:
            env = dict(os.environ)
        else:
            env = {
                name: value
                for name, value in os.environ.items()
                if name in self._host_environment_allowlist
            }
        env.update(await self.state.manifest.environment.resolve())

        workspace = Path(self.state.manifest.root)
        if not await asyncio.to_thread(workspace.exists):
            raise WorkspaceRootNotFoundError(path=workspace)

        env["HOME"] = str(workspace)
        return env, str(workspace)

    async def _pump_process_stream(
        self, entry: _UnixPtyProcessEntry, stream: IO[bytes] | None = None
    ) -> None:
        loop = asyncio.get_running_loop()
        if stream is None:
            fd = entry.primary_fd
            if fd is None:
                return
        else:
            fd = stream.fileno()
            os.set_blocking(fd, False)
        ready = asyncio.Event()
        loop.add_reader(fd, ready.set)
        try:
            while True:
                await ready.wait()
                ready.clear()
                try:
                    chunk = os.read(fd, _PTY_READ_CHUNK_BYTES)
                except BlockingIOError:
                    continue
                except OSError as e:
                    if entry.tty and e.errno in {errno.EIO, errno.EBADF}:
                        break
                    raise
                if not chunk:
                    break
                async with entry.output_lock:
                    entry.output_chunks.append(chunk)
                entry.output_notify.set()
        finally:
            loop.remove_reader(fd)
            if stream is not None:
                stream.close()

    async def _watch_process_exit(
        self, entry: _UnixPtyProcessEntry, process_id: int, registered: asyncio.Future[None]
    ) -> None:
        process = entry.process
        if entry.tty:
            await self._pump_process_stream(entry)
        else:
            entry.pump_tasks = [
                asyncio.create_task(self._pump_process_stream(entry, stream))
                for stream in (process.stdout, process.stderr)
                if stream is not None
            ]
            await asyncio.gather(*entry.pump_tasks)
        # EOF can precede eviction cleanup. Leave the leader waitable for cleanup
        # if it detached this entry before registration settled.
        await asyncio.shield(registered)
        if self._pty_processes.get(process_id) is not entry:
            return
        await self._wait_pty_exit(process)
        entry.output_closed.set()
        entry.output_notify.set()
        entry.write_ready.set()

    async def _collect_pty_output(
        self,
        *,
        entry: _UnixPtyProcessEntry,
        yield_time_ms: int,
        max_output_tokens: int | None,
    ) -> tuple[bytes, int | None, bool]:
        return await collect_pty_output(
            output_chunks=entry.output_chunks,
            output_lock=entry.output_lock,
            output_notify=entry.output_notify,
            is_done=entry.output_closed.is_set,
            yield_time_ms=yield_time_ms,
            max_output_tokens=max_output_tokens,
        )

    async def _finalize_pty_update(
        self,
        *,
        process_id: int,
        entry: _UnixPtyProcessEntry,
        output: bytes,
        original_token_count: int | None,
        output_closed: bool,
        command: Sequence[str | Path] | None = None,
    ) -> PtyExecUpdate:
        exit_code = entry.process.returncode if output_closed else None
        async with self._pty_lock:
            # Cleanup can detach an entry and reuse its ID while output collection is pending.
            owned = self._pty_processes.get(process_id) is entry
            if not owned and exit_code is None:
                if command is None:
                    raise PtySessionNotFoundError(session_id=process_id)
                raise ExecTransportError(
                    command=command, message="PTY startup interrupted by cleanup."
                )
            if owned and exit_code is not None:
                self._detach_pty_entry(process_id)

        if owned and exit_code is not None:
            await self._terminate_pty_entry(entry)

        return PtyExecUpdate(
            process_id=process_id if exit_code is None else None,
            output=output,
            exit_code=exit_code,
            original_token_count=original_token_count,
        )

    def _prune_pty_processes_if_needed(self) -> _UnixPtyProcessEntry | None:
        if len(self._pty_processes) < PTY_PROCESSES_MAX:
            return None

        meta = [
            (process_id, entry.last_used, entry.output_closed.is_set())
            for process_id, entry in self._pty_processes.items()
        ]
        process_id = process_id_to_prune_from_meta(meta)
        if process_id is None:
            return None

        return self._detach_pty_entry(process_id)

    def _detach_pty_entry(self, process_id: int) -> _UnixPtyProcessEntry:
        entry = self._pty_processes.pop(process_id)
        self._reserved_pty_process_ids.discard(process_id)
        entry.write_ready.set()
        # Stop polling before yielding to disposal. Only cleanup may reap a detached leader.
        if entry.wait_task is not None:
            entry.wait_task.cancel()
        return entry

    @staticmethod
    async def _wait_pty_exit(process: subprocess.Popen[bytes]) -> None:
        # Keep process cleanup independent of the default executor.
        while process.poll() is None:  # noqa: ASYNC110 - Popen has no exit event.
            await asyncio.sleep(0.05)

    @staticmethod
    def _signal_pty_group(process: subprocess.Popen[bytes]) -> None:
        # Verify that the leader is still our child without consuming its exit status.
        # Even an exited, unreaped leader pins this process group until wait().
        with suppress(ChildProcessError, ProcessLookupError):
            exited = False
            if hasattr(os, "waitid"):
                exited = (
                    os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
                    is not None
                )
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except PermissionError:
                # Darwin reports EPERM for a group containing only a zombie leader.
                if sys.platform != "darwin" or not exited:
                    raise

    async def _terminate_pty_entry(self, entry: _UnixPtyProcessEntry) -> None:
        process = entry.process
        primary_fd = entry.primary_fd
        entry.primary_fd = None

        async def close_entry() -> None:
            if entry.wait_task is not None:
                await asyncio.gather(entry.wait_task, return_exceptions=True)
            if primary_fd is not None:
                # Let any pending writer unregister before the descriptor can be reused.
                async with entry.write_lock:
                    self._schedule_fd_close(primary_fd)
            else:
                for stream in (process.stdout, process.stderr):
                    if stream is not None:
                        stream.close()
            if process.returncode is None:
                self._signal_pty_group(process)
                await self._wait_pty_exit(process)
            entry.output_closed.set()
            entry.output_notify.set()

        await _settle_pty_cleanup(close_entry())

    def _schedule_fd_close(self, fd: int) -> None:
        task = asyncio.create_task(asyncio.to_thread(_close_fd_quietly, fd))
        self._fd_close_tasks.add(task)
        task.add_done_callback(self._fd_close_tasks.discard)

    async def _wait_for_fd_close_tasks(self) -> None:
        tasks = tuple(self._fd_close_tasks)
        if tasks:
            await asyncio.wait(tasks, timeout=_PTY_FD_CLOSE_GRACE_SECONDS)

    def _confined_exec_command(
        self,
        *,
        command_parts: list[str],
        workspace_root: Path,
        env: Mapping[str, str],
    ) -> list[str]:
        if sys.platform != "darwin":
            return command_parts

        sandbox_exec = shutil.which("sandbox-exec")
        if not sandbox_exec:
            raise ExecTransportError(
                command=command_parts,
                context={
                    "reason": "unix_local_confinement_unavailable",
                    "platform": sys.platform,
                    "workspace_root": str(workspace_root),
                },
            )

        profile = self._darwin_exec_profile(
            workspace_root,
            extra_read_paths=self._darwin_additional_read_paths(
                command_parts=command_parts,
                env=env,
            ),
            extra_path_grants=self._darwin_extra_path_grant_roots(),
        )
        return [sandbox_exec, "-p", profile, *command_parts]

    @staticmethod
    def _workspace_relative_command_parts(
        command: Sequence[str | Path],
        workspace_root: Path,
    ) -> list[str]:
        command_parts = [str(part) for part in command]
        has_shell_source = (
            len(command_parts) >= 3
            and Path(command_parts[0]).name in {"sh", "bash"}
            and command_parts[1] in {"-c", "-lc"}
        )
        rewritten = [command_parts[0]]
        for index, part in enumerate(command_parts[1:], start=1):
            # Preserve the shell command-string operand as opaque source.
            if has_shell_source and index == 2:
                rewritten.append(part)
                continue
            path_part = Path(part)
            if not path_part.is_absolute():
                rewritten.append(part)
                continue
            try:
                relative = path_part.relative_to(workspace_root)
            except ValueError:
                rewritten.append(part)
                continue
            rewritten.append("." if not relative.parts else relative.as_posix())
        return rewritten

    @staticmethod
    def _darwin_allowable_read_roots(
        path: Path,
        *,
        host_home: Path,
        allow_virtual_environment_root: bool = False,
    ) -> list[Path]:
        candidates: set[Path] = set()
        normalized = path.expanduser()
        try:
            resolved = normalized.resolve(strict=False)
        except OSError:
            resolved = normalized

        if normalized.is_dir():
            candidates.add(normalized)
        else:
            candidates.add(normalized.parent)

        if resolved.is_dir():
            candidates.add(resolved)
        else:
            candidates.add(resolved.parent)

        if allow_virtual_environment_root:
            for candidate in (normalized, resolved):
                if candidate.name != "bin":
                    continue
                virtual_env_root = candidate.parent
                if (virtual_env_root / "pyvenv.cfg").is_file():
                    candidates.add(virtual_env_root)

        resolved_text = resolved.as_posix()
        if resolved_text == "/opt/homebrew" or resolved_text.startswith("/opt/homebrew/"):
            candidates.add(Path("/opt/homebrew"))
        if resolved_text == "/usr/local" or resolved_text.startswith("/usr/local/"):
            candidates.add(Path("/usr/local"))
        if resolved_text == "/Library/Frameworks" or resolved_text.startswith(
            "/Library/Frameworks/"
        ):
            candidates.add(Path("/Library/Frameworks"))

        try:
            relative_to_home = resolved.relative_to(host_home)
        except ValueError:
            relative_to_home = None
        if relative_to_home is not None and relative_to_home.parts:
            first_segment = relative_to_home.parts[0]
            if first_segment.startswith("."):
                candidates.add(host_home / first_segment)
            elif len(relative_to_home.parts) >= 2 and relative_to_home.parts[:2] == (
                "Library",
                "Python",
            ):
                candidates.add(host_home / "Library" / "Python")

        return sorted(
            candidates, key=lambda candidate: (len(candidate.parts), candidate.as_posix())
        )

    def _darwin_additional_read_paths(
        self,
        *,
        command_parts: list[str],
        env: Mapping[str, str],
    ) -> list[Path]:
        host_home = Path.home().resolve()
        allowed: list[Path] = []
        seen: set[str] = set()

        def _append(
            path: str | Path | None,
            *,
            allow_virtual_environment_root: bool = False,
        ) -> None:
            if path is None:
                return
            candidate = Path(path).expanduser()
            if not candidate.is_absolute():
                return
            for root in self._darwin_allowable_read_roots(
                candidate,
                host_home=host_home,
                allow_virtual_environment_root=allow_virtual_environment_root,
            ):
                key = root.as_posix()
                if key in seen:
                    continue
                seen.add(key)
                allowed.append(root)

        child_path_entries = env.get("PATH", "").split(os.pathsep)
        for path_entry in child_path_entries:
            if path_entry:
                _append(path_entry)

        executable = shutil.which(command_parts[0], path=env.get("PATH"))
        _append(executable)

        # The client must permit PATH inheritance before retained host entries can widen a bin
        # grant to its virtual environment root. Matching manifest values cannot grant authority.
        if self._host_environment_allowlist is None or "PATH" in self._host_environment_allowlist:
            for path_entry in os.environ.get("PATH", "").split(os.pathsep):
                if path_entry and path_entry in child_path_entries:
                    _append(path_entry, allow_virtual_environment_root=True)
        return allowed

    def _darwin_extra_path_grant_roots(self) -> list[tuple[Path, bool]]:
        roots: list[tuple[Path, bool]] = []
        seen: set[tuple[str, bool]] = set()

        def _append(path: Path, *, read_only: bool) -> None:
            _raise_if_filesystem_root(path, resolved=True)
            key = (path.as_posix(), read_only)
            if key in seen:
                return
            seen.add(key)
            roots.append((path, read_only))

        for grant in self.state.manifest.extra_path_grants:
            grant_path = Path(grant.path).expanduser()
            try:
                resolved = grant_path.resolve(strict=False)
            except OSError:
                _append(grant_path, read_only=grant.read_only)
                continue
            _raise_if_filesystem_root(resolved, resolved=True)
            _append(grant_path, read_only=grant.read_only)
            if resolved != grant_path:
                _append(resolved, read_only=grant.read_only)

        return roots

    def _darwin_exec_profile(
        self,
        workspace_root: Path,
        *,
        extra_read_paths: Sequence[Path] = (),
        extra_path_grants: Sequence[tuple[Path, bool]] = (),
    ) -> str:
        def _literal(path: Path | str) -> str:
            escaped = str(path).replace("\\", "\\\\").replace('"', '\\"')
            return f'"{escaped}"'

        denied_paths = [
            Path("/Users"),
            Path("/Volumes"),
            Path("/Applications"),
            Path("/Library"),
            Path("/opt"),
            Path("/etc"),
            Path("/private/etc"),
            Path("/tmp"),
            Path("/private/tmp"),
            Path("/private"),
            Path("/var"),
            Path("/usr"),
        ]
        allow_rules = [
            f"(allow file-read-data file-read-metadata (subpath {_literal(workspace_root)}))",
            f"(allow file-write* (subpath {_literal(workspace_root)}))",
            *[
                f"(allow file-read-data file-read-metadata (subpath {_literal(path)}))"
                for path in extra_read_paths
            ],
            *[
                f"(allow file-read-data file-read-metadata (subpath {_literal(path)}))"
                for path, _read_only in extra_path_grants
            ],
            *[
                f"(allow file-write* (subpath {_literal(path)}))"
                for path, read_only in extra_path_grants
                if not read_only
            ],
            *[
                f"(deny file-write* (subpath {_literal(path)}))"
                for path, read_only in extra_path_grants
                if read_only
            ],
            '(allow file-read-data file-read-metadata (subpath "/usr/bin"))',
            '(allow file-read-data file-read-metadata (subpath "/usr/lib"))',
            '(allow file-read-data file-read-metadata (subpath "/bin"))',
            '(allow file-read-data file-read-metadata (subpath "/System"))',
            '(allow file-read-data file-read-metadata (literal "/private/var/select/sh"))',
            '(allow file-write* (literal "/dev/null"))',
        ]
        deny_rules = "\n".join(
            f"(deny file-read-data (subpath {_literal(path)}))\n"
            f"(deny file-write* (subpath {_literal(path)}))"
            for path in denied_paths
        )
        return "\n".join(
            [
                "(version 1)",
                "(allow default)",
                # Launch Services can start applications outside this process's sandbox.
                "(deny lsopen)",
                deny_rules,
                *allow_rules,
            ]
        )

    @staticmethod
    def _shell_workspace_process_context(
        *,
        command_parts: list[str],
        workspace_root: Path,
        cwd: str,
    ) -> tuple[str, list[str]]:
        if len(command_parts) < 3 or command_parts[0] != "sh" or command_parts[1] != "-c":
            return cwd, command_parts

        workspace_cd = f"cd {shlex.quote(str(workspace_root))} || exit; {command_parts[2]}"
        rewritten = [*command_parts]
        rewritten[2] = workspace_cd
        return "/", rewritten

    def normalize_path(self, path: Path | str, *, for_write: bool = False) -> Path:
        self._files.configure(self.state.manifest)
        policy = self._workspace_path_policy()
        return policy.normalize_path(path, for_write=for_write, resolve_symlinks=True)

    async def ls(
        self,
        path: Path | str,
        *,
        user: str | User | None = None,
    ) -> list[FileEntry]:
        normalized = self.normalize_path(path)
        if user is not None:
            command = ("ls", "-la", "--", str(normalized))
            try:
                result = await self._run_file_operation_as_user("ls", normalized, user=user)
            except OSError as e:
                raise ExecNonZeroError(
                    ExecResult(stdout=b"", stderr=str(e).encode("utf-8"), exit_code=1),
                    command=command,
                    cause=e,
                ) from e
            if result.returncode:
                raise ExecNonZeroError(
                    ExecResult(
                        stdout=result.stdout, stderr=result.stderr, exit_code=result.returncode
                    ),
                    command=command,
                )
            return [
                FileEntry(
                    path=entry["path"],
                    permissions=Permissions.from_mode(entry["mode"]).model_copy(
                        update={"directory": entry["kind"] == "directory"}
                    ),
                    owner=entry["owner"],
                    group=entry["group"],
                    size=entry["size"],
                    kind=EntryKind(entry["kind"]),
                )
                for entry in json.loads(result.stdout)
            ]

        command = ("ls", "-la", "--", str(normalized))
        try:
            with (
                self._files.directory(normalized) as directory_fd,
                os.scandir(directory_fd) as entries,
            ):
                listed: list[FileEntry] = []
                for entry in entries:
                    stat_result = entry.stat(follow_symlinks=False)
                    if entry.is_symlink():
                        kind = EntryKind.SYMLINK
                    elif entry.is_dir(follow_symlinks=False):
                        kind = EntryKind.DIRECTORY
                    elif entry.is_file(follow_symlinks=False):
                        kind = EntryKind.FILE
                    else:
                        kind = EntryKind.OTHER
                    listed.append(
                        FileEntry(
                            path=str(normalized / entry.name),
                            permissions=Permissions.from_mode(stat_result.st_mode),
                            owner=str(stat_result.st_uid),
                            group=str(stat_result.st_gid),
                            size=stat_result.st_size,
                            kind=kind,
                        )
                    )
                return listed
        except OSError as e:
            raise ExecNonZeroError(
                ExecResult(stdout=b"", stderr=str(e).encode("utf-8"), exit_code=1),
                command=command,
                cause=e,
            ) from e

    async def mkdir(
        self,
        path: Path | str,
        *,
        parents: bool = False,
        user: str | User | None = None,
    ) -> None:
        if user is not None:
            normalized = await self._check_mkdir_with_exec(path, parents=parents, user=user)
        else:
            normalized = self.normalize_path(path, for_write=True)
        try:
            self._files.mkdir(normalized, parents=parents)
        except OSError as e:
            raise WorkspaceArchiveWriteError(path=normalized, cause=e) from e

    async def rm(
        self,
        path: Path | str,
        *,
        recursive: bool = False,
        user: str | User | None = None,
    ) -> None:
        """Remove a file or directory, unlinking workspace symlinks without deleting their targets.

        Both the entry and its target must pass the existing path checks. Symlink entries
        outside the workspace are rejected, even in writable extra path grants.
        """
        # Keep the target checks, but pass the named entry to descriptor-relative removal.
        target = self.normalize_path(path, for_write=True)
        normalized = self._normalize_entry_path(Path(path), for_write=True)
        await self._rm_entry(normalized, target, recursive=recursive, user=user)

    async def _delete_file(
        self,
        path: Path,
        *,
        user: str | User | None,
        check_read: Callable[[Path], Awaitable[None]],
    ) -> None:
        entry = self._normalize_entry_path(path)
        try:
            # Keep the parent open through both awaits so its inode cannot be reused.
            with self._files.parent(entry) as (parent_fd, name):
                expected = self._files.entry_identity(parent_fd, name)
                await check_read(self.normalize_path(entry))
                target = self.normalize_path(entry, for_write=True)
                await self._rm_entry(entry, target, recursive=False, user=user, expected=expected)
        except FileNotFoundError as exc:
            raise WorkspaceReadNotFoundError(path=path, cause=exc) from exc
        except OSError as exc:
            raise WorkspaceArchiveReadError(path=path, cause=exc) from exc

    async def _rm_entry(
        self,
        normalized: Path,
        target: Path,
        *,
        recursive: bool,
        user: str | User | None,
        expected: tuple[int, int, int, int] | None = None,
    ) -> None:
        self._files.authorize(target, for_write=True)
        try:
            is_link = self._files.is_workspace_symlink(normalized)
            dangling = (
                user is not None and is_link and not self._files.symlink_target_exists(target)
            )
        except OSError as e:
            raise WorkspaceArchiveWriteError(path=normalized, cause=e) from e
        if not is_link and normalized != target:
            raise WorkspaceArchiveWriteError(
                path=normalized, context={"reason": "removal_path_changed"}
            )
        if user is not None:
            if not dangling:
                checked = await self._check_rm_with_exec(target, recursive=recursive, user=user)
                if checked != target:
                    raise WorkspaceArchiveWriteError(
                        path=normalized, context={"reason": "removal_path_changed"}
                    )
            if is_link:
                try:
                    result = await self._run_file_operation_as_user(
                        "unlink",
                        normalized,
                        user=user,
                        payload=json.dumps((recursive, expected)).encode(),
                    )
                except OSError as e:
                    raise WorkspaceArchiveWriteError(path=normalized, cause=e) from e
                if result.returncode:
                    raise WorkspaceArchiveWriteError(
                        path=normalized,
                        context={"operation": "unlink", "exit_code": result.returncode},
                    )
                return
        try:
            # A confirmed link must never turn into a recursive removal if its name is reused.
            if is_link or expected is not None:
                remove = partial(self._files.unlink, normalized, expected)
            else:
                remove = partial(self._files.rm, normalized, recursive=recursive)
            if recursive:
                await run_blocking_workspace_io(remove)
            else:
                remove()
        except FileNotFoundError as e:
            if recursive:
                return
            if expected is not None:
                raise WorkspaceArchiveWriteError(path=normalized, cause=e) from e
            raise ExecNonZeroError(
                ExecResult(stdout=b"", stderr=str(e).encode("utf-8"), exit_code=1),
                command=("rm", "-rf" if recursive else "--", str(normalized)),
                cause=e,
            ) from e
        except OSError as e:
            raise WorkspaceArchiveWriteError(path=normalized, cause=e) from e

    async def _remove_workspace_entry_on_resume(self, path: Path) -> None:
        # Snapshot cleanup owns the entry, not the target of a stale symlink.
        target = self.normalize_path(path.parent, for_write=True) / path.name
        try:
            await run_blocking_workspace_io(partial(self._files.rm, target, recursive=True))
        except FileNotFoundError:
            return
        except OSError as e:
            raise WorkspaceArchiveWriteError(path=target, cause=e) from e

    async def _read_bounded(self, path: Path, *, max_bytes: int) -> bytes:
        return self._files.read_bounded(self.normalize_path(path), max_bytes)

    async def read(self, path: Path, *, user: str | User | None = None) -> io.IOBase:
        if user is not None:
            await self._check_read_with_exec(path, user=user)

        workspace_path = self.normalize_path(path)
        try:
            return self._files.read(workspace_path)
        except FileNotFoundError as e:
            raise WorkspaceReadNotFoundError(path=path, cause=e) from e
        except OSError as e:
            raise WorkspaceArchiveReadError(path=path, cause=e) from e

    async def write(
        self,
        path: Path,
        data: io.IOBase,
        *,
        user: str | User | None = None,
    ) -> None:
        await self._write_with_execute_bits(path, data, execute_bits=0, user=user)

    async def _write_with_execute_bits(
        self,
        path: Path,
        data: io.IOBase,
        *,
        execute_bits: int,
        checksum: str | None = None,
        user: str | User | None = None,
    ) -> None:
        payload = coerce_write_payload(path=path, data=data)

        workspace_path = self.normalize_path(path, for_write=True)
        if user is not None:
            await self._write_stream_with_exec(
                workspace_path, payload.stream, user=user, execute_bits=execute_bits
            )
            return

        try:
            self._files.write(workspace_path, payload.stream, execute_bits=execute_bits)
        except OSError as e:
            raise WorkspaceArchiveWriteError(path=workspace_path, cause=e) from e

    async def mv(
        self,
        source: Path | str,
        destination: Path | str,
        *,
        user: str | User | None = None,
    ) -> None:
        # A rename of the entry, descriptor-relative like every other file operation here,
        # so the paths validated above are the ones acted on. `os.rename` never puts the
        # source inside an existing directory the way `mv` does; it fails instead.
        normalized_source = self._normalize_entry_path(source, for_write=True)
        normalized_destination = self._normalize_entry_path(destination, for_write=True)
        command = ("mv", "-f", "--", str(normalized_source), str(normalized_destination))
        if user is not None:
            try:
                result = await self._run_file_operation_as_user(
                    "rename", normalized_source, normalized_destination, user=user
                )
            except OSError as e:
                raise ExecNonZeroError(
                    ExecResult(stdout=b"", stderr=str(e).encode("utf-8"), exit_code=1),
                    command=command,
                    cause=e,
                ) from e
            if result.returncode:
                raise ExecNonZeroError(
                    ExecResult(
                        stdout=result.stdout, stderr=result.stderr, exit_code=result.returncode
                    ),
                    command=command,
                )
            return
        try:
            self._files.rename(normalized_source, normalized_destination)
        except OSError as e:
            raise ExecNonZeroError(
                ExecResult(stdout=b"", stderr=str(e).encode("utf-8"), exit_code=1),
                command=command,
                cause=e,
            ) from e

    async def same_file(
        self,
        left: Path | str,
        right: Path | str,
        *,
        follow_symlinks: bool = True,
        user: str | User | None = None,
    ) -> bool:
        normalize = self.normalize_path if follow_symlinks else self._normalize_entry_path
        normalized_left = normalize(left)
        normalized_right = normalize(right)
        command = ("test", str(normalized_left), "-ef", str(normalized_right))
        if user is not None:
            try:
                result = await self._run_file_operation_as_user(
                    "same_file",
                    normalized_left,
                    normalized_right,
                    user=user,
                    payload=b"1" if follow_symlinks else b"0",
                )
            except OSError as e:
                raise ExecNonZeroError(
                    ExecResult(stdout=b"", stderr=str(e).encode("utf-8"), exit_code=1),
                    command=command,
                    cause=e,
                ) from e
            if result.returncode:
                raise ExecNonZeroError(
                    ExecResult(
                        stdout=result.stdout, stderr=result.stderr, exit_code=result.returncode
                    ),
                    command=command,
                )
            return bool(json.loads(result.stdout))
        try:
            return self._files.same_file(
                normalized_left, normalized_right, follow_symlinks=follow_symlinks
            )
        except OSError as e:
            raise ExecNonZeroError(
                ExecResult(stdout=b"", stderr=str(e).encode("utf-8"), exit_code=1),
                command=command,
                cause=e,
            ) from e

    def _normalize_entry_path(self, path: Path | str, *, for_write: bool = False) -> Path:
        # Resolve and authorize the parent without following the leaf that the operation owns.
        self._files.configure(self.state.manifest)
        lexical = Path(path)
        if not lexical.is_absolute():
            lexical = self._workspace_path_policy().absolute_workspace_path(path)
        resolved = lexical.parent.resolve(strict=False) / lexical.name
        return self._files.authorize(resolved, for_write=for_write)

    def _has_handoff_file(self, relative: Path) -> bool:
        """Check an existing workspace file without following links below the root."""
        target = self.normalize_path(self._workspace_root_path()) / relative
        try:
            with self._files.parent(target) as (parent, name):
                return S_ISREG(os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode)
        except (FileNotFoundError, NotADirectoryError):
            return False

    @staticmethod
    async def _handoff_group_id(entry: File) -> int | None:
        if entry.group is None:
            return None
        try:
            group = await run_blocking_workspace_io(grp.getgrnam, entry.group.name)
        except KeyError:
            raise UserError("Unknown group for a shared UnixLocal file input.") from None
        return group.gr_gid

    def _install_handoff_file(self, dest: Path, entry: File, gid: int | None) -> None:
        """Publish a complete input without replacing a live file, even on a later retry."""
        target = self.normalize_path(dest.parent, for_write=True) / dest.name
        with self._files.parent(target, for_write=True) as (parent, name):
            staging = f".handoff-{uuid.uuid4().hex}"
            fd = os.open(staging, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=parent)
            with os.fdopen(fd, "wb") as stream:
                original = os.fstat(fd)
                try:
                    stream.write(entry.content)
                    stream.flush()
                    # Keep metadata changes bound to the file we opened until publication.
                    if gid is not None:
                        os.fchown(fd, -1, gid)
                    os.fchmod(fd, S_IMODE(entry.permissions.to_mode()))
                    if not os.path.samestat(
                        original, os.stat(staging, dir_fd=parent, follow_symlinks=False)
                    ):
                        raise WorkspaceStartError(path=dest)
                    # A hard link claims the final name exclusively after metadata succeeds.
                    os.link(
                        staging, name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False
                    )
                finally:
                    with suppress(FileNotFoundError):
                        if os.path.samestat(
                            original, os.stat(staging, dir_fd=parent, follow_symlinks=False)
                        ):
                            os.unlink(staging, dir_fd=parent)

    async def _write_new_file(
        self,
        path: Path,
        data: io.IOBase,
        *,
        user: str | User | None = None,
        owner_only: bool = False,
    ) -> None:
        payload = coerce_write_payload(path=path, data=data)
        # Resolve the parent the way the ordinary write path does, so a supported internal
        # symlink such as "internal -> real" still works, then keep the leaf name
        # unresolved so the file ops open it with O_NOFOLLOW and a symlink at the target
        # name is rejected rather than followed.
        requested = Path(path)
        target = self.normalize_path(requested.parent, for_write=True) / requested.name
        if user is not None:
            await self._write_new_stream_with_exec(
                target, payload.stream, user=user, owner_only=owner_only
            )
            return

        try:
            self._files.write_new(target, payload.stream, owner_only=owner_only)
        except _unix_local_file_ops._IncompleteCreateError as e:
            raise WorkspaceArchiveWriteError(
                path=target,
                cause=e,
                retryable=False,
                message=_INCOMPLETE_CREATE_MESSAGE,
            ) from e
        except FileExistsError:
            raise
        except OSError as e:
            raise WorkspaceArchiveWriteError(path=target, cause=e) from e

    async def _write_new_stream_with_exec(
        self,
        path: Path,
        stream: io.IOBase,
        *,
        user: str | User,
        owner_only: bool = False,
    ) -> None:
        payload = stream.read()
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        elif not isinstance(payload, bytes):
            payload = bytes(payload)
        try:
            result = await self._run_file_operation_as_user(
                "write_new_private" if owner_only else "write_new", path, user=user, payload=payload
            )
        except OSError as e:
            raise WorkspaceArchiveWriteError(path=path, cause=e) from e
        if result.returncode == _unix_local_file_ops._EXISTING_TARGET_EXIT_CODE:
            raise FileExistsError(str(path))
        if result.returncode == _unix_local_file_ops._INCOMPLETE_CREATE_EXIT_CODE:
            raise WorkspaceArchiveWriteError(
                path=path,
                retryable=False,
                message=_INCOMPLETE_CREATE_MESSAGE,
            )
        if result.returncode:
            raise WorkspaceArchiveWriteError(
                path=path,
                context={
                    "stderr": result.stderr.decode("utf-8", errors="replace"),
                    "operation": "write_new",
                },
            )

    async def _write_stream_with_exec(
        self,
        path: Path,
        stream: io.IOBase,
        *,
        user: str | User,
        execute_bits: int,
    ) -> None:
        payload = stream.read()
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        elif not isinstance(payload, bytes):
            payload = bytes(payload)
        try:
            result = await self._run_file_operation_as_user(
                "write", path, user=user, payload=payload, execute_bits=execute_bits
            )
        except OSError as e:
            raise WorkspaceArchiveWriteError(path=path, cause=e) from e
        if result.returncode:
            raise WorkspaceArchiveWriteError(
                path=path,
                context={
                    "stderr": result.stderr.decode("utf-8", errors="replace"),
                    "operation": "write",
                },
            )

    async def _run_file_operation_as_user(
        self,
        operation: Literal[
            "ls", "write", "write_new", "write_new_private", "rename", "same_file", "unlink"
        ],
        path: Path,
        *more_paths: Path,
        user: str | User,
        payload: bytes = b"",
        execute_bits: int = 0,
    ) -> subprocess.CompletedProcess[bytes]:
        # Authorization is synchronous and captured for this operation before dispatch.
        for_write = operation in ("write", "write_new", "write_new_private", "rename", "unlink")
        paths = [self._files.authorize(each, for_write=for_write) for each in (path, *more_paths)]
        command = self._prepare_exec_command(
            "python3",
            "-I",
            "-S",
            "-c",
            _USER_FILE_WORKER_SOURCE,
            operation,
            *([str(execute_bits)] if operation == "write" else []),
            *(str(each) for each in paths),
            shell=False,
            user=user,
        )
        # Resolve sudo from trusted host configuration, never the workspace's command environment.
        executable = shutil.which(command[0])
        if executable is None:
            raise FileNotFoundError(f"UnixLocal user dispatcher is unavailable: {command[0]}")
        command[0] = executable

        # This trusted worker enforces the file boundary itself, like direct host file I/O.
        # It does not execute workspace commands or load workspace Python modules.
        def run_worker() -> subprocess.CompletedProcess[bytes]:
            return subprocess.run(
                command,
                input=payload,
                capture_output=True,
                cwd="/",
                env={"PATH": os.defpath},
                start_new_session=True,
                check=False,
            )

        return await run_blocking_workspace_io(run_worker)

    async def running(self) -> bool:
        return self._running

    def _workspace_archive_exclusions(self) -> set[Path]:
        return self._persist_workspace_skip_relpaths() | self._mount_relpaths_within_workspace()

    async def persist_workspace(self) -> io.IOBase:
        root = Path(self.state.manifest.root)
        if not await asyncio.to_thread(root.exists):
            raise WorkspaceArchiveReadError(
                path=root, context={"reason": "workspace_root_not_found"}
            )

        skip = self._workspace_archive_exclusions()
        buf = io.BytesIO()

        def _archive_workspace() -> None:
            roots = (root, root.resolve(strict=False))
            symlinks: list[tarfile.TarInfo] = []
            with tarfile.open(fileobj=buf, mode="w") as tar:

                def filter_member(member: tarfile.TarInfo) -> tarfile.TarInfo | None:
                    # tarfile records inodes before filtering. Clear even excluded entries so
                    # every retained hardlink has its own payload. Unlike dereference=True,
                    # this preserves symlinks instead of reading their targets on the host.
                    getattr(tar, "inodes").clear()  # noqa: B009 - Not exposed by typeshed.
                    if should_skip_tar_member(member.name, skip_rel_paths=skip, root_name=None):
                        return None
                    if member.isfifo() or member.ischr() or member.isblk():
                        return None
                    if member.issym():
                        symlinks.append(member)
                        return None
                    return member

                tar.add(root, arcname=".", filter=filter_member)
                # Defer symlink headers until capture is complete. The live tree can change
                # during tar.add, so only the captured topology can prove containment.
                members = {
                    PurePosixPath(member.name).as_posix(): member
                    for member in [*tar.getmembers(), *symlinks]
                }
                for member in symlinks:
                    # Keep the proof graph unchanged: a hop through an originally absolute
                    # target must stay unprovable regardless of symlink emission order.
                    archived_member = copy.copy(member)
                    if member.linkname.startswith("/"):
                        rebased = _rebase_symlink_target(
                            member.linkname, link_name=member.name, roots=roots
                        )
                        if rebased != member.linkname and _symlink_target_stays_under(
                            members, link_name=member.name, target=rebased
                        ):
                            archived_member.linkname = rebased
                    tar.addfile(archived_member)

        try:
            await run_blocking_workspace_io(_archive_workspace)
        except (tarfile.TarError, OSError) as e:
            raise WorkspaceArchiveReadError(path=root, cause=e) from e

        buf.seek(0)
        return buf

    async def _restore_snapshot_into_workspace_on_resume(self) -> None:
        # Snapshot contents are outside initial manifest materialization.
        self._files.discard_rollback()
        root = Path(self.state.manifest.root)
        archive = await self.state.snapshot.restore(dependencies=self.dependencies)

        def validate_archive() -> None:
            try:
                with tarfile.open(fileobj=archive, mode="r:*") as tar:
                    self._retained_mounts()
                    validate_tarfile(
                        tar,
                        reject_rel_paths=self._mount_relpaths_within_workspace(),
                        allow_external_symlink_targets=False,
                    )
                archive.seek(0)
            except UnsafeTarMemberError as e:
                raise WorkspaceArchiveWriteError(
                    path=root, context={"reason": e.reason, "member": e.member}, cause=e
                ) from e
            except (tarfile.TarError, OSError) as e:
                raise WorkspaceArchiveWriteError(path=root, cause=e) from e

        try:
            # Older snapshots may contain unsupported members. Reject them before discarding
            # the live files; keep hydrate_workspace's own validation for direct callers too.
            await run_blocking_workspace_io(validate_archive)
            await self._clear_workspace_root_on_resume()
            await self.hydrate_workspace(archive)
        finally:
            with suppress(Exception):
                archive.close()

    async def hydrate_workspace(self, data: io.IOBase) -> None:
        root = Path(self.state.manifest.root)

        def _extract_workspace() -> None:
            self._retained_mounts()
            # Resolve the application-selected root once, including stable root aliases,
            # then bind its canonical directory without following replacement links.
            authorized_root = root.resolve(strict=False)
            files = _unix_local_file_ops._FileOps()
            files.mkdir(authorized_root, parents=True)
            with files.parent(authorized_root) as (parent_fd, name):
                root_fd = os.open(name, _unix_local_file_ops._TRAVERSE_FLAGS, dir_fd=parent_fd)
            try:
                with tarfile.open(fileobj=data, mode="r:*") as tar:
                    safe_extract_tarfile(
                        tar,
                        root=root,
                        root_fd=root_fd,
                        reject_rel_paths=self._mount_relpaths_within_workspace(),
                        allow_external_symlink_targets=False,
                    )
            finally:
                os.close(root_fd)

        try:
            await run_blocking_workspace_io(_extract_workspace)
        except UnsafeTarMemberError as e:
            raise WorkspaceArchiveWriteError(
                path=root, context={"reason": e.reason, "member": e.member}, cause=e
            ) from e
        except (tarfile.TarError, OSError) as e:
            raise WorkspaceArchiveWriteError(path=root, cause=e) from e


class UnixLocalSandboxClient(BaseSandboxClient[UnixLocalSandboxClientOptions | None]):
    """Create local host sessions for trusted development or externally isolated execution.

    Linux sessions add no OS-level command confinement. macOS sessions apply filesystem
    restrictions through sandbox-exec, but do not provide network isolation. Separate
    workspaces and host environment filtering do not establish an OS isolation boundary.
    For untrusted commands, including commands influenced by untrusted inputs, use an
    appropriately configured Docker or hosted backend, or provide external isolation.
    """

    backend_id = "unix_local"
    supports_default_options = True
    _instrumentation: Instrumentation

    def __init__(
        self,
        *,
        instrumentation: Instrumentation | None = None,
        dependencies: Dependencies | None = None,
        inherit_host_environment: bool = True,
        host_environment_allowlist: Collection[str] | None = None,
    ) -> None:
        if inherit_host_environment and host_environment_allowlist is not None:
            raise ValueError("host_environment_allowlist requires inherit_host_environment=False")
        if isinstance(host_environment_allowlist, str):
            raise TypeError("host_environment_allowlist must be a collection of variable names")

        self._instrumentation = (
            instrumentation if instrumentation is not None else Instrumentation()
        )
        self._dependencies = dependencies
        if inherit_host_environment:
            self._host_environment_allowlist = None
        else:
            self._host_environment_allowlist = frozenset(
                _HOST_ENVIRONMENT_ALLOWLIST
                if host_environment_allowlist is None
                else host_environment_allowlist
            )

    @redact_mount_error_data
    async def create(
        self,
        *,
        snapshot: SnapshotSpec | SnapshotBase | None = None,
        manifest: Manifest | None = None,
        options: UnixLocalSandboxClientOptions | None = None,
    ) -> SandboxSession:
        resolved_options = options if options is not None else UnixLocalSandboxClientOptions()
        manifest = manifest if manifest is not None else Manifest()
        _assert_unix_local_host_path_grants_unsupported(manifest)
        self._validate_manifest_for_create(manifest)
        # For local execution, runner-created sessions should always get a dedicated temp root
        # unless the caller explicitly chose a custom host path.
        workspace_dir = None
        workspace_stat = None
        rollback = None
        try:
            if manifest.root == _DEFAULT_MANIFEST_ROOT:
                workspace_dir = tempfile.mkdtemp(prefix=_DEFAULT_WORKSPACE_PREFIX)
                with suppress(OSError):
                    workspace_stat = os.lstat(workspace_dir)
                if workspace_stat is not None and any(
                    isinstance(entry, LocalDir) and not (entry.permissions.owner & 0o2)
                    for _, entry in manifest.iter_entries()
                ):
                    rollback = _WorkspaceRollback(Path(workspace_dir), workspace_stat)
                manifest = manifest.model_copy(update={"root": workspace_dir}, deep=True)

            session_id = uuid.uuid4()
            snapshot_id = str(session_id)
            snapshot_instance = resolve_snapshot(snapshot, snapshot_id)
            state = UnixLocalSandboxSessionState(
                session_id=session_id,
                manifest=manifest,
                snapshot=snapshot_instance,
                workspace_root_owned=workspace_dir is not None,
                exposed_ports=resolved_options.exposed_ports,
            )
            inner = UnixLocalSandboxSession.from_state(state)
            inner._files.rollback = rollback
            # Only the client controls host environment inheritance, even on resume.
            inner._host_environment_allowlist = self._host_environment_allowlist
            return self._wrap_session(inner, instrumentation=self._instrumentation)
        except BaseException:
            if rollback is not None:
                rollback.close()
            # An application callback can replace or populate the workspace during setup.
            if workspace_dir is not None and workspace_stat is not None:
                with suppress(OSError):
                    current = os.lstat(workspace_dir)
                    if (
                        os.path.samestat(workspace_stat, current)
                        and workspace_stat.st_ctime_ns == current.st_ctime_ns
                    ):
                        os.rmdir(workspace_dir)
            raise

    async def delete(self, session: SandboxSession) -> SandboxSession:
        """Best-effort cleanup of the on-disk workspace directory."""
        inner = session._inner
        if not isinstance(inner, UnixLocalSandboxSession):
            raise TypeError("UnixLocalSandboxClient.delete expects a UnixLocalSandboxSession")
        if not inner.state.workspace_root_owned:
            return session
        # A changed manifest is not evidence that the original filesystem was detached.
        if inner.state._live_mounts:
            try:
                await run_blocking_workspace_io(inner._retained_mounts)
            except (WorkspaceStartError, OSError):
                return session
        unmount_failed = False
        for mount_entry, mount_path in inner.state.manifest.mount_targets():
            try:
                if not await run_blocking_workspace_io(
                    partial(inner._should_unmount_for_delete, mount_entry, mount_path)
                ):
                    continue
                await mount_entry.unmount(inner, mount_path, Path("/"))
                # Some helpers tolerate nonzero exits for already detached mounts.
                if await run_blocking_workspace_io(
                    lambda path=mount_path: path.resolve().is_mount()
                ):
                    raise OSError("Workspace mount is still attached")
            except Exception as exc:
                unmount_failed = True
                log_tool_action_warning(
                    logger,
                    "Failed to unmount UnixLocal workspace mount before deleting root",
                    exc,
                    diagnostic_extra=partial(_mount_path_diagnostic_extra, mount_path),
                )
        if unmount_failed or await run_blocking_workspace_io(inner._has_attached_workspace_mount):
            return session
        # A blocked unmount can be retried. Release handles after the actual removal attempt.
        rollback = inner._files.rollback
        try:
            root = Path(inner.state.manifest.root)
            if rollback is not None and inner._workspace_incomplete:
                if root == rollback.root:
                    await run_blocking_workspace_io(rollback.remove)
            else:
                await run_blocking_workspace_io(shutil.rmtree, root)
        except FileNotFoundError:
            pass
        except Exception:
            pass
        finally:
            if rollback is not None:
                rollback.close()
        return session

    @redact_mount_error_data
    async def resume(
        self,
        state: SandboxSessionState,
    ) -> SandboxSession:
        if not isinstance(state, UnixLocalSandboxSessionState):
            raise TypeError("UnixLocalSandboxClient.resume expects a UnixLocalSandboxSessionState")
        state.assert_path_grants_rebound()
        _assert_unix_local_host_path_grants_unsupported(state.manifest)
        inner = UnixLocalSandboxSession.from_state(state)
        inner._host_environment_allowlist = self._host_environment_allowlist
        return self._wrap_session(inner, instrumentation=self._instrumentation)

    def deserialize_session_state(self, payload: dict[str, object]) -> SandboxSessionState:
        return self._deserialize_session_state_payload(payload, UnixLocalSandboxSessionState)


def _assert_unix_local_host_path_grants_unsupported(manifest: Manifest) -> None:
    grant = next(
        (grant for grant in manifest.extra_path_grants if grant.host_path is not None),
        None,
    )
    if grant is None:
        return
    raise ValueError(
        "UnixLocalSandboxClient does not support sandbox path grant host_path "
        f"for {grant.path!r}; omit host_path when both paths are the same or use "
        "DockerSandboxClient"
    )
