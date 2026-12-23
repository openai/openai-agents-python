import asyncio
import errno
import hashlib
import io
import logging
import os
import re
import selectors
import socket
import ssl
import sys
import tarfile
import tempfile
import threading
import time
import uuid
from collections import deque
from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from typing import Any, Final, Literal, cast

import docker.errors  # type: ignore[import-untyped]
import docker.utils.socket as docker_socket  # type: ignore[import-untyped]
from docker import DockerClient as DockerSDKClient
from docker.api.container import DEFAULT_DATA_CHUNK_SIZE  # type: ignore[import-untyped]
from docker.models.containers import Container  # type: ignore[import-untyped]
from docker.types import DriverConfig, Mount as DockerSDKMount  # type: ignore[import-untyped]
from docker.utils import parse_repository_tag
from pydantic import Field, model_validator
from typing_extensions import Self

from .._mount_security import (
    _manifest_has_configured_mount_authority,
    _mark_mount_validation_error,
    redact_mount_error_data,
)
from ..entries import (
    Mount,
    resolve_workspace_path,
)
from ..entries.mounts import InContainerMountStrategy
from ..errors import (
    ExecNonZeroError,
    ExecTimeoutError,
    ExecTransportError,
    ExposedPortUnavailableError,
    MountConfigError,
    WorkspaceArchiveReadError,
    WorkspaceArchiveWriteError,
    WorkspaceReadNotFoundError,
)
from ..files import FileEntry
from ..manifest import Manifest
from ..session import SandboxSession, SandboxSessionState, snapshot_lifecycle
from ..session.base_sandbox_session import BaseSandboxSession
from ..session.dependencies import Dependencies
from ..session.manager import Instrumentation
from ..session.pty_output import collect_pty_output
from ..session.pty_types import (
    PTY_PROCESSES_MAX,
    PTY_PROCESSES_WARNING,
    PtyExecUpdate,
    allocate_pty_process_id,
    clamp_pty_yield_time_ms,
    process_id_to_prune_from_meta,
    resolve_pty_write_yield_time_ms,
)
from ..session.sandbox_client import BaseSandboxClient, BaseSandboxClientOptions
from ..session.workspace_payloads import coerce_write_payload, is_seekable_decoding_payload
from ..snapshot import SnapshotBase, SnapshotSpec, resolve_snapshot
from ..types import ExecResult, ExposedPortEndpoint, User
from ..util.blocking_io import run_blocking_workspace_io
from ..util.iterator_io import IteratorIO
from ..util.retry import (
    TRANSIENT_HTTP_STATUS_CODES,
    exception_chain_has_status_code,
    retry_async,
)
from ..util.tar_utils import (
    UnsafeTarMemberError,
    prepare_tar_for_hydration,
    strip_tar_member_prefix,
    validate_tarfile,
)
from ..workspace_paths import (
    coerce_posix_path,
    linux_mount_path_identity,
    posix_path_as_path,
    posix_path_for_error,
    sandbox_path_grant_host_path,
    sandbox_path_str,
)
from ._docker_directory_listing import LIST_DIRECTORY_SCRIPT, parse_directory_listing
from .docker_removal import DockerRemovalService

_DOCKER_EXECUTOR: Final = ThreadPoolExecutor(
    max_workers=8,
    thread_name_prefix="agents-docker-sandbox",
)

logger = logging.getLogger(__name__)


# Non-seekable payloads are spooled to measure their length; keep small ones in
# RAM and spill larger ones to a temp file so a big upload can't OOM the process.
_STREAM_SPOOL_MAX_SIZE = 16 * 1024 * 1024
_DEFERRED_CLEANUP_TIMEOUT_S = 30.0


def _measure_decoded_stream(stream: io.IOBase) -> tuple[int, io.IOBase, io.IOBase | None]:
    # Read through EOF so decoder errors surface before starting the upload.
    start = stream.tell()
    # Even a seekable gzip reader can wrap a pipe. Keep small uploads in memory.
    with io.BytesIO() as buffer:
        while buffer.tell() <= _STREAM_SPOOL_MAX_SIZE:
            chunk = stream.read(min(1024 * 1024, _STREAM_SPOOL_MAX_SIZE + 1 - buffer.tell()))
            if not chunk:
                buffered = io.BytesIO(buffer.getvalue())
                return buffer.tell(), buffered, buffered
            buffer.write(chunk)
        length = buffer.tell()

    while chunk := stream.read(1024 * 1024):
        length += len(chunk)
    if stream.seek(start) != start:
        raise io.UnsupportedOperation("Could not rewind decoded upload")
    return length, stream, None


def _measure_stream(stream: io.IOBase) -> tuple[int, io.IOBase, io.IOBase | None]:
    """Return ``(length, readable_stream, spool_to_close)`` for a length-framed write.

    Seekable decoders are validated in bounded reads and replayed from memory or
    the original stream. Other seekable streams are measured in place and rewound.
    Non-seekable streams (e.g. an HTTP response body or pipe) are copied
    into a ``SpooledTemporaryFile`` — kept in memory up to
    ``_STREAM_SPOOL_MAX_SIZE``, spilled to disk beyond it — so the byte length can
    be determined without buffering the whole payload in RAM; the spool is returned
    so the caller can close it.

    Callers run this on the executor thread, never the event loop.
    """
    if is_seekable_decoding_payload(stream):
        return _measure_decoded_stream(stream)

    try:
        start = stream.tell()
        stream.seek(0, io.SEEK_END)
        end = stream.tell()
        stream.seek(start)
        # Clamp to 0: a stream positioned past its end has no readable bytes, and
        # a negative count would become `head -c -N` ("all but the last N bytes"),
        # which reads to EOF and re-hangs over a TLS stdin.
        return max(0, end - start), stream, None
    except (AttributeError, OSError, ValueError):
        spool: Any = tempfile.SpooledTemporaryFile(max_size=_STREAM_SPOOL_MAX_SIZE)
        try:
            length = 0
            while True:
                chunk = stream.read(1024 * 1024)
                if not chunk:
                    break
                if isinstance(chunk, str):
                    chunk = chunk.encode("utf-8")
                length += len(chunk)
                spool.write(chunk)
            spool.seek(0)
            return length, spool, spool
        except BaseException:
            # The caller only closes the spool once it is returned; on any error
            # here it never receives it, so close it now to avoid a leaked temp
            # file / buffer.
            spool.close()
            raise


# POSIX sh that pipes exactly ``<n>`` bytes into the real command (``"$@"``).
# ``head -c`` bounds the read so completion never depends on a stdin half-close
# (unreliable over a TLS DOCKER_HOST). A bare ``head -c "$n" | "$@"`` pipeline
# reports only the *consumer's* status, so if ``head`` can't produce the bytes —
# missing entirely, or a POSIX-only ``head`` that rejects ``-c`` (POSIX specifies
# only ``-n``) — the consumer (``cat``/``tar``) would see an empty pipe, exit 0,
# and the write would "succeed" after creating/truncating an empty file. Preflight
# ``head -c`` on known input and bail out (exit 98) unless it yields the expected
# byte, so such writes surface as errors instead of silent data loss. The check
# needs no writable path (avoiding a predictable /tmp status file that untrusted
# container code could pre-seed as a symlink for the root exec to follow) and no
# ``pipefail`` (not POSIX; dash lacks it).
_LENGTH_FRAMED_STDIN_SCRIPT = (
    'n=$1; shift; [ "$(printf ab | head -c 1 2>/dev/null)" = a ] || exit 98; head -c "$n" | "$@"'
)


_PREPARE_USER_PTY_PID_SCRIPT = (
    'pid_path="$1"\n'
    'pid_user="$2"\n'
    'pid_parent="$(dirname "$pid_path")"\n'
    'mkdir -p "$pid_parent" && '
    'chmod 0711 "$pid_parent" && '
    ': > "$pid_path" && '
    'chown "$pid_user" "$pid_path" && '
    'chmod 0600 "$pid_path"\n'
)


def _validate_docker_network_configuration(
    *,
    network_mode: Literal["none"] | None,
    exposed_ports: tuple[int, ...],
) -> None:
    if network_mode == "none" and exposed_ports:
        raise ValueError("exposed_ports cannot be used when network_mode='none'")


class DockerSandboxSessionState(SandboxSessionState):
    type: Literal["docker"] = "docker"
    image: str
    container_id: str
    network_mode: Literal["none"] | None = None
    labels: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_network_configuration(self) -> Self:
        _validate_docker_network_configuration(
            network_mode=self.network_mode,
            exposed_ports=self.exposed_ports,
        )
        return self

    def _sanitize_persisted_provider_identity(
        self,
        data: dict[str, Any],
        *,
        mount_authority_redacted: bool,
    ) -> None:
        if mount_authority_redacted:
            data["container_id"] = ""
            data["session_id"] = uuid.uuid5(
                uuid.NAMESPACE_URL,
                f"openai-agents:mount-authority-redacted:{self.session_id}",
            )
            data["workspace_root_ready"] = False


class DockerSandboxClientOptions(BaseSandboxClientOptions):
    type: Literal["docker"] = "docker"
    image: str
    exposed_ports: tuple[int, ...] = ()
    network_mode: Literal["none"] | None = None
    labels: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_network_configuration(self) -> Self:
        _validate_docker_network_configuration(
            network_mode=self.network_mode,
            exposed_ports=self.exposed_ports,
        )
        return self

    def __init__(
        self,
        image: str,
        exposed_ports: tuple[int, ...] = (),
        *,
        type: Literal["docker"] = "docker",
        network_mode: Literal["none"] | None = None,
        labels: dict[str, str] | None = None,
    ) -> None:
        super().__init__(
            type=type,
            image=image,
            exposed_ports=exposed_ports,
            network_mode=network_mode,
            labels={} if labels is None else labels,
        )


@dataclass
class _DockerPtyProcessEntry:
    exec_id: str
    sock: object
    raw_sock: object
    pid_path: Path
    tty: bool
    last_used: float = field(default_factory=time.monotonic)
    output_chunks: deque[bytes] = field(default_factory=deque)
    output_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    output_notify: asyncio.Event = field(default_factory=asyncio.Event)
    output_closed: asyncio.Event = field(default_factory=asyncio.Event)
    reader_thread: threading.Thread | None = None
    wait_task: asyncio.Task[None] | None = None
    exit_code: int | None = None


@dataclass
class _DockerExecSocket:
    sock: object
    raw_sock: object
    response: object | None = None

    def close(self) -> None:
        try:
            cast(Any, self.sock).close()
        finally:
            if self.response is not None:
                try:
                    cast(Any, self.response).close()
                except Exception:
                    pass


# Docker attaches stdin to this exec alone. Echo the challenge before waiting for
# authorization so a writable socket cannot be mistaken for a ready supervisor.
# Only signal our own group, and only if this shell is its leader. Never use a PID
# supplied by the workload, a path in the container, or a host-namespace PID.
_TIMED_EXEC_SCRIPT = r"""
# Save inherited control names in shell-local positional parameters. Imported
# variables would otherwise retain their export attribute on assignment.
set -- "${_agents_token+x}" "${_agents_token-}" "${action+x}" "${action-}" "$@"
unset _agents_token action
IFS= read -r _agents_token || exit 125
[ -n "$_agents_token" ] || exit 125
printf '\000%s\000' "$_agents_token" >&2
IFS= read -r action && [ "$action" = start ] || exit 125
# Give only the watcher a copy of the control stream. Keep the workload in the
# foreground so it inherits normal signal dispositions.
exec 3<&0
(
    IFS= read -r action || exit 125
    [ "$action" = done ] && exit 0
    if [ "$action" = stop ] && read -r pid comm state parent group rest < /proc/self/stat &&
       [ "$group" = "$$" ]; then
        kill -KILL 0
    fi
    exit 125
) <&3 &
exec 3<&-
# Forward the command's stderr without the supervisor's signal diagnostics.
exec 4>&2
{
    (
        unset _agents_token action
        if [ "$1" = x ]; then export _agents_token="$2"; fi
        if [ "$3" = x ]; then export action="$4"; fi
        shift 4
        exec "$@" </dev/null 2>&4 4>&-
    )
    status=$?
} 2>/dev/null
exec 4>&-
printf '\000%s\000' "$_agents_token" >&2
wait "$!" || exit 125
exit "$status"
"""


# Give the worker a bounded interval to drain the attach stream after requesting a stop.
_EXEC_STOP_GRACE_S = 0.5


def _wait_for_windows_pipe(handle: int, timeout: float) -> int:
    """Wait for readable bytes on a synchronous pipe owned by this worker."""
    if sys.platform == "win32":
        import _winapi

        end = time.monotonic() + timeout
        try:
            while not (available := _winapi.PeekNamedPipe(handle)[0]):
                remaining = end - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                time.sleep(min(remaining, 0.01))
            return int(available)
        except BrokenPipeError:
            return 0
    raise RuntimeError("Windows pipe handles require Windows")


def _read_ssh_pipe(pipe: io.BufferedReader, size: int, timeout: float) -> bytes:
    """Wait on the SSH subprocess pipe itself, since socket timeouts do not apply to it."""
    fd = pipe.fileno()
    if sys.platform == "win32":
        import msvcrt

        # Even on EOF the HTTP upgrade may already have buffered native output.
        _wait_for_windows_pipe(msvcrt.get_osfhandle(fd), timeout)
    else:
        with selectors.DefaultSelector() as selector:
            selector.register(fd, selectors.EVENT_READ)
            if not selector.select(timeout):
                raise TimeoutError
    # Drain any buffered bytes first and never block waiting for a full frame.
    return pipe.read1(size)


def _read_timed_exec(raw: Any, deadline: float, *, supervise_shell: bool) -> tuple[bytes, bytes]:
    """Drive one Docker attach stream entirely on its owning worker."""

    # Docker's shell-out SSH adapter wraps a buffered subprocess pipe.
    pipe = getattr(getattr(raw, "proc", None), "stdout", None)

    def receive(size: int, timeout: float) -> bytes:
        if pipe is not None:
            return _read_ssh_pipe(pipe, size, timeout)
        raw.settimeout(timeout)
        if isinstance(raw, docker_socket.NpipeSocket):
            # These docker-py versions use synchronous ReadFile even after settimeout.
            # Only read bytes already available to this pipe's sole reader.
            if docker.__version__ in ("6.1.0", "6.1.1"):
                available = _wait_for_windows_pipe(int(raw._handle), timeout)
                if not available:
                    return b""
                size = min(size, available)
            data = bytearray(size)
            try:
                return bytes(data[: raw.recv_into(data)])
            except Exception as error:
                if getattr(error, "winerror", None) == 109:
                    return b""
                raise
        return cast(bytes, raw.recv(size))

    marker = None
    if supervise_shell:
        token = uuid.uuid4().hex.encode()
        marker = b"\0" + token + b"\0"
        budget = deadline - time.monotonic()
        if budget <= 0:
            with suppress(Exception):
                raw.settimeout(_EXEC_STOP_GRACE_S)
                raw.sendall(b"\n")
            raise asyncio.TimeoutError
        raw.settimeout(budget)
        raw.sendall(token + b"\n")

    stdout, stderr = bytearray(), bytearray()
    remaining = 0
    header = bytearray()
    output = stdout
    phase = "starting"
    try:
        while True:
            # Read Docker's eight-byte multiplex headers directly. Polling the file
            # descriptor between header and payload can strand decrypted TLS data
            # while the shell waits for our completion acknowledgement.
            budget = deadline - time.monotonic()
            if budget <= 0:
                raise TimeoutError
            size = min(remaining, 65536) if remaining else 8 - len(header)
            chunk = receive(size, budget)
            if not chunk:
                if header or remaining:
                    raise EOFError("Truncated Docker exec frame")
                break
            if not remaining:
                header.extend(chunk)
                if len(header) == 8:
                    if header[0] not in (docker_socket.STDOUT, docker_socket.STDERR):
                        raise ValueError("Unexpected Docker exec stream")
                    output = stdout if header[0] == docker_socket.STDOUT else stderr
                    remaining = int.from_bytes(header[4:], "big")
                    header.clear()
                continue
            remaining -= len(chunk)
            output.extend(chunk)
            if marker is not None and output is stderr and phase != "finished":
                start = max(0, len(stderr) - len(chunk) - len(marker) + 1)
                index = stderr.find(marker, start)
                if index >= 0:
                    del stderr[index : index + len(marker)]
                    if phase == "starting":
                        budget = deadline - time.monotonic()
                        if budget <= 0:
                            raise TimeoutError
                        raw.settimeout(budget)
                        raw.sendall(b"start\n")
                        phase = "running"
                    else:
                        raw.sendall(b"done\n")
                        phase = "finished"
    except TimeoutError:
        if supervise_shell and phase != "finished":
            with suppress(Exception):
                raw.settimeout(_EXEC_STOP_GRACE_S)
                raw.sendall(b"stop\n")
                # A detached process may still hold an output pipe.
                while (budget := deadline + _EXEC_STOP_GRACE_S - time.monotonic()) > 0:
                    if not receive(65536, budget):
                        break
        raise
    return bytes(stdout), bytes(stderr)


class DockerSandboxSession(BaseSandboxSession):
    _docker_client: DockerSDKClient
    _container: Container
    _workspace_root_ready: bool
    _resume_workspace_probe_pending: bool
    _pty_lock: asyncio.Lock
    _pty_processes: dict[int, _DockerPtyProcessEntry]
    _reserved_pty_process_ids: set[int]
    _cleanup_tasks: set[asyncio.Task[None]]

    state: DockerSandboxSessionState
    _created_volume_names: tuple[str, ...] | None = None
    _ARCHIVE_STAGING_DIR: Path = posix_path_as_path(
        coerce_posix_path("/tmp/sandbox-docker-archive")
    )

    def __init__(
        self,
        *,
        docker_client: DockerSDKClient,
        container: Container,
        state: DockerSandboxSessionState,
        removal_service: DockerRemovalService | None = None,
    ) -> None:
        self._docker_client = docker_client
        self._container = container
        self.state = state
        self._workspace_root_ready = state.workspace_root_ready
        self._resume_workspace_probe_pending = False
        self._pty_lock = asyncio.Lock()
        self._pty_processes = {}
        self._reserved_pty_process_ids = set()
        self._cleanup_tasks = set()
        self._removal_service = removal_service
        self._removal_lock = asyncio.Lock()

    @classmethod
    def from_state(
        cls,
        state: DockerSandboxSessionState,
        *,
        container: Container,
        docker_client: DockerSDKClient,
        removal_service: DockerRemovalService | None = None,
    ) -> "DockerSandboxSession":
        return cls(
            docker_client=docker_client,
            container=container,
            state=state,
            removal_service=removal_service,
        )

    async def rm(
        self, path: Path | str, *, recursive: bool = False, user: str | User | None = None
    ) -> None:
        """Use live host-side authority for recursive removal when configured."""
        service = self._removal_service
        if not recursive or service is None:
            await super().rm(path, recursive=recursive, user=user)
            return
        async with self._removal_lock:
            await run_blocking_workspace_io(
                lambda: service.remove(
                    self._container, self.state.manifest, path, self._coerce_exec_user(user)
                )
            )

    async def stop(self) -> None:
        async with self._removal_lock:
            await super().stop()

    async def shutdown(self) -> None:
        async with self._removal_lock:
            await super().shutdown()

    def supports_docker_volume_mounts(self) -> bool:
        """Docker attaches volume-driver mounts when creating the container."""

        return True

    def supports_pty(self) -> bool:
        return True

    @property
    def container_id(self) -> str:
        return self.state.container_id

    async def _resolve_exposed_port(self, port: int) -> ExposedPortEndpoint:
        try:
            self._container.reload()
        except docker.errors.APIError as e:
            raise ExposedPortUnavailableError(
                port=port,
                exposed_ports=self.state.exposed_ports,
                reason="backend_unavailable",
                context={"backend": "docker", "detail": "container_reload_failed"},
                cause=e,
            ) from e

        attrs = getattr(self._container, "attrs", {}) or {}
        ports = attrs.get("NetworkSettings", {}).get("Ports", {})
        port_key = _docker_port_key(port)
        bindings = ports.get(port_key)
        if not isinstance(bindings, list) or not bindings:
            raise ExposedPortUnavailableError(
                port=port,
                exposed_ports=self.state.exposed_ports,
                reason="backend_unavailable",
                context={"backend": "docker", "detail": "port_not_published", "port_key": port_key},
            )

        binding = bindings[0]
        if not isinstance(binding, dict):
            raise ExposedPortUnavailableError(
                port=port,
                exposed_ports=self.state.exposed_ports,
                reason="backend_unavailable",
                context={
                    "backend": "docker",
                    "detail": "invalid_port_binding",
                    "port_key": port_key,
                },
            )

        host_ip = binding.get("HostIp")
        host_port = binding.get("HostPort")
        if not isinstance(host_ip, str) or not host_ip:
            host_ip = "127.0.0.1"
        if not isinstance(host_port, str) or not host_port.isdigit():
            raise ExposedPortUnavailableError(
                port=port,
                exposed_ports=self.state.exposed_ports,
                reason="backend_unavailable",
                context={"backend": "docker", "detail": "invalid_host_port", "port_key": port_key},
            )

        return ExposedPortEndpoint(host=host_ip, port=int(host_port), tls=False)

    def _archive_stage_path(self, *, name_hint: str) -> Path:
        # Unique name avoids clashes across concurrent reads/writes.
        return self._ARCHIVE_STAGING_DIR / f"{uuid.uuid4().hex}_{name_hint}"

    def _current_runtime_helper_cache_key(self) -> object | None:
        return self.state.container_id

    async def _validate_path_access(self, path: Path | str, *, for_write: bool = False) -> Path:
        return await self._validate_remote_path_access(path, for_write=for_write)

    async def ls(
        self,
        path: Path | str,
        *,
        user: str | User | None = None,
    ) -> list[FileEntry]:
        path = await self._validate_path_access(path)
        path_arg = sandbox_path_str(path)
        cmd = ("sh", "-c", LIST_DIRECTORY_SCRIPT, "sh", path_arg)
        result = await self.exec(*cmd, shell=False, user=user)
        if not result.ok():
            raise ExecNonZeroError(result, command=cmd)
        entries = parse_directory_listing(result.stdout, base=path_arg)
        # Callers join individual names to an export or staging directory.
        # Windows can split a POSIX name or discard the destination drive.
        # Reject the whole listing before callers can act on any entry.
        if os.name == "nt":
            for entry in entries:
                if "\\" in entry.path:
                    raise ValueError("Docker file names with a backslash cannot be used on Windows")
                if ":" in entry.path and any(
                    PureWindowsPath(part).drive for part in entry.path.split("/")
                ):
                    raise ValueError(
                        "Docker file names with a drive prefix cannot be used on Windows"
                    )
        return entries

    @staticmethod
    def _path_has_nested_skip(path: Path, *, skip_rel_paths: set[Path]) -> bool:
        return any(path in skip_path.parents for skip_path in skip_rel_paths)

    async def _copy_workspace_tree_pruned(
        self,
        *,
        src_dir: Path,
        dst_dir: Path,
        rel_dir: Path,
        skip_rel_paths: set[Path],
    ) -> None:
        for entry in await self.ls(src_dir):
            src_child = Path(entry.path)
            rel_child = rel_dir / src_child.name
            if rel_child in skip_rel_paths:
                continue

            dst_child = dst_dir / src_child.name
            if entry.is_dir() and self._path_has_nested_skip(
                rel_child,
                skip_rel_paths=skip_rel_paths,
            ):
                await self._exec_checked(
                    "mkdir",
                    "-p",
                    sandbox_path_str(dst_child),
                    error_cls=WorkspaceArchiveReadError,
                    error_path=src_child,
                )
                await self._copy_workspace_tree_pruned(
                    src_dir=src_child,
                    dst_dir=dst_child,
                    rel_dir=rel_child,
                    skip_rel_paths=skip_rel_paths,
                )
                continue

            await self._exec_checked(
                "cp",
                "-R",
                "--",
                sandbox_path_str(src_child),
                sandbox_path_str(dst_child),
                error_cls=WorkspaceArchiveReadError,
                error_path=src_child,
            )

    async def _stage_workspace_copy(
        self,
        *,
        skip_rel_paths: set[Path],
    ) -> tuple[Path, Path]:
        root = self._workspace_root_path()
        root_name = root.name or "workspace"
        staging_parent = self._archive_stage_path(name_hint="workspace")
        staging_workspace = staging_parent / root_name

        await self._exec_checked(
            "mkdir",
            "-p",
            sandbox_path_str(staging_parent),
            error_cls=WorkspaceArchiveReadError,
            error_path=root,
        )
        if skip_rel_paths:
            await self._exec_checked(
                "mkdir",
                "-p",
                sandbox_path_str(staging_workspace),
                error_cls=WorkspaceArchiveReadError,
                error_path=root,
            )
            if Path(".") not in skip_rel_paths:
                await self._copy_workspace_tree_pruned(
                    src_dir=root,
                    dst_dir=staging_workspace,
                    rel_dir=Path(),
                    skip_rel_paths=skip_rel_paths,
                )
        else:
            await self._exec_checked(
                "cp",
                "-R",
                "--",
                root.as_posix(),
                sandbox_path_str(staging_workspace),
                error_cls=WorkspaceArchiveReadError,
                error_path=root,
            )
        return staging_parent, staging_workspace

    async def _rm_best_effort(self, path: Path) -> None:
        try:
            await self.exec("rm", "-rf", "--", sandbox_path_str(path), shell=False)
        except Exception:
            pass

    async def _exec_checked(
        self,
        *cmd: str | Path,
        error_cls: type[WorkspaceArchiveReadError] | type[WorkspaceArchiveWriteError],
        error_path: Path,
    ) -> ExecResult:
        res = await self.exec(*cmd, shell=False)
        if not res.ok():
            raise error_cls(
                path=error_path,
                context={
                    "command": [str(c) for c in cmd],
                    "stdout": res.stdout.decode("utf-8", errors="replace"),
                    "stderr": res.stderr.decode("utf-8", errors="replace"),
                },
            )
        return res

    async def _validate_manifest_application(
        self,
        *,
        only_ephemeral: bool = False,
        manifest: Manifest | None = None,
        session_running: bool | None = None,
    ) -> None:
        await super()._validate_manifest_application(
            only_ephemeral=only_ephemeral, manifest=manifest, session_running=session_running
        )
        service = self._removal_service
        if service is not None:
            selected_manifest = manifest if manifest is not None else self.state.manifest
            await run_blocking_workspace_io(
                lambda: service.assert_bound(self._container, selected_manifest)
            )

    async def _ensure_backend_started(self) -> None:
        service = self._removal_service
        if service is not None:
            await run_blocking_workspace_io(
                lambda: service.assert_bound(self._container, self.state.manifest)
            )
        self._container.reload()
        if not await self.running():
            self._container.start()

    async def _after_start(self) -> None:
        self._workspace_root_ready = True
        self._resume_workspace_probe_pending = False

    async def _after_stop(self) -> None:
        await self._wait_for_cleanup_tasks()

    async def _before_shutdown(self) -> None:
        await super()._before_shutdown()
        await self._wait_for_cleanup_tasks()

    def _mark_workspace_root_ready_from_probe(self) -> None:
        super()._mark_workspace_root_ready_from_probe()
        self._workspace_root_ready = True

    async def _exec_run(
        self,
        *,
        cmd: list[str],
        workdir: str | None,
        user: str | None,
        timeout: float | None,
        command_for_errors: tuple[str | Path, ...],
        kill_on_timeout: bool,
    ) -> ExecResult:
        deadline = time.monotonic() + timeout if timeout is not None else None

        def run() -> tuple[int | None, tuple[bytes | None, bytes | None]]:
            if deadline is None:
                result = self._container.exec_run(
                    cmd=cmd, demux=True, workdir=workdir, user=user or ""
                )
                return result.exit_code, cast(tuple[bytes | None, bytes | None], result.output)

            client = self._container.client
            assert client is not None
            api = client.api
            # Keep native argv and stdin semantics. An attached stream lets the
            # worker stop reading at the deadline even if the command lives on.
            if time.monotonic() >= deadline:
                raise asyncio.TimeoutError
            exec_id = api.exec_create(
                self._container.id,
                ["sh", "-c", _TIMED_EXEC_SCRIPT, "sh", *cmd] if kill_on_timeout else cmd,
                stdin=kill_on_timeout,
                workdir=workdir,
                user=user or "",
            )["Id"]
            if time.monotonic() >= deadline:
                raise asyncio.TimeoutError
            stream = self._start_exec_socket(api=api, exec_id=exec_id)
            try:
                output = _read_timed_exec(
                    stream.raw_sock, deadline, supervise_shell=kill_on_timeout
                )
            finally:
                with suppress(Exception):
                    stream.close()
            if time.monotonic() >= deadline:
                raise asyncio.TimeoutError
            return api.exec_inspect(exec_id)["ExitCode"], output

        future = asyncio.get_running_loop().run_in_executor(_DOCKER_EXECUTOR, run)
        try:
            limit = (
                timeout + _EXEC_STOP_GRACE_S if timeout is not None and kill_on_timeout else timeout
            )
            exit_code, (stdout, stderr) = await asyncio.wait_for(future, timeout=limit)
            if deadline is not None and time.monotonic() >= deadline:
                raise asyncio.TimeoutError
        except Exception as e:
            # The grace interval only allows the worker to finish cleanup. Late
            # startup and inspection failures still count as timeouts.
            if not isinstance(e, (TimeoutError, asyncio.TimeoutError)) and (
                deadline is None or time.monotonic() < deadline
            ):
                raise ExecTransportError(command=command_for_errors, cause=e) from e
            # Docker reports only the exec process's exit. Descendants can leave its group.
            raise ExecTimeoutError(
                command=command_for_errors,
                timeout_s=timeout,
                context={"termination_confirmed": False},
                cause=e,
            ) from e

        stdout_bytes = stdout or b""
        stderr_bytes = stderr or b""
        if exit_code is None:
            raise ExecTransportError(
                command=command_for_errors,
                context={
                    "reason": "missing_exit_code",
                    "stdout": stdout_bytes.decode("utf-8", errors="replace"),
                    "stderr": stderr_bytes.decode("utf-8", errors="replace"),
                    "workdir": workdir,
                    "retry_safe": True,
                },
            )
        return ExecResult(
            stdout=stdout_bytes,
            stderr=stderr_bytes,
            exit_code=exit_code,
        )

    async def _recover_workspace_root_ready(self, *, timeout: float | None) -> None:
        if self._workspace_root_ready or not self._resume_workspace_probe_pending:
            return

        root = self.state.manifest.root
        probe_command = ("test", "-d", root)
        try:
            result = await self._exec_run(
                cmd=[str(c) for c in probe_command],
                workdir=None,
                user=None,
                timeout=timeout,
                command_for_errors=probe_command,
                kill_on_timeout=False,
            )
        except (ExecTimeoutError, ExecTransportError):
            return
        finally:
            self._resume_workspace_probe_pending = False

        if result.ok():
            # Docker also recovers the command working directory outside of start().
            self._mark_workspace_root_ready_from_probe()
            self.state.workspace_root_ready = True

    @staticmethod
    def _coerce_exec_user(user: str | User | None) -> str | None:
        if isinstance(user, User):
            return user.name
        return user

    @redact_mount_error_data
    async def exec(
        self,
        *command: str | Path,
        timeout: float | None = None,
        shell: bool | list[str] = True,
        user: str | User | None = None,
    ) -> ExecResult:
        """Run a command, attempting group termination on timeout with the default shell.

        Descendants that leave the process group can keep modifying the workspace.
        Direct commands and custom shells retain Docker's native launch semantics and
        may also continue after a timeout. Docker cannot verify that all descendants
        stopped, so ``ExecTimeoutError.context["termination_confirmed"]`` is false
        even if the supervisor exited. Protected mounts can redact the entire context.
        """
        sanitized_command = self._prepare_exec_command(*command, shell=shell, user=None)
        return await self._exec_internal_for_user(
            *sanitized_command,
            timeout=timeout,
            user=self._coerce_exec_user(user),
            kill_on_timeout=shell is True,
        )

    async def _exec_internal(
        self, *command: str | Path, timeout: float | None = None
    ) -> ExecResult:
        return await self._exec_internal_for_user(*command, timeout=timeout, user=None)

    async def _exec_internal_for_user(
        self,
        *command: str | Path,
        timeout: float | None = None,
        user: str | None = None,
        kill_on_timeout: bool = False,
    ) -> ExecResult:
        # `docker-py` is synchronous and can block indefinitely (e.g. hung
        # process, daemon issues). Run in a worker thread so we can enforce a
        # timeout without requiring `timeout(1)` in the container image.
        # Use a shared bounded executor so repeated timeouts do not leak one
        # new thread per command.
        cmd: list[str] = [str(c) for c in command]
        # Docker's JSON transport replaces surrogate code points with U+FFFD.
        # Reject them before an exec can read or write a different filename.
        for argument in cmd:
            try:
                argument.encode("utf-8")
            except UnicodeEncodeError:
                raise ValueError(
                    "Docker exec cannot address non-UTF-8 filenames or surrogate command arguments"
                ) from None
        await self._recover_workspace_root_ready(timeout=timeout)
        # The workspace root is created during `apply_manifest()`, so the first
        # bootstrap commands must not force Docker to chdir there yet.
        workdir = self.state.manifest.root if self._workspace_root_ready else None
        return await self._exec_run(
            cmd=cmd,
            workdir=workdir,
            user=user,
            timeout=timeout,
            command_for_errors=command,
            kill_on_timeout=kill_on_timeout,
        )

    async def _stream_into_exec(
        self,
        *,
        cmd: list[str],
        stream: io.IOBase,
        error_path: Path,
        user: str | User | None = None,
    ) -> None:
        # Piping through head -c gives tar and cat EOF after the framed byte count.
        # Docker cannot reliably deliver stdin EOF through a half-close over TLS.
        def _write() -> int | None:
            container_client = self._container.client
            assert container_client is not None
            api = container_client.api

            # Measure and validate the payload on this executor thread, off the event loop.
            payload_length, read_stream, spool = _measure_stream(stream)
            try:
                framed_cmd = [
                    "sh",
                    "-c",
                    _LENGTH_FRAMED_STDIN_SCRIPT,
                    "sh",
                    str(payload_length),
                    *cmd,
                ]
                resp = api.exec_create(
                    self._container.id,
                    framed_cmd,
                    stdin=True,
                    stdout=True,
                    stderr=True,
                    workdir=None,
                    user=self._coerce_exec_user(user) or "",
                )
                exec_socket = self._start_exec_socket(api=api, exec_id=cast(str, resp["Id"]))
                sock = exec_socket.sock
                raw_sock = exec_socket.raw_sock
                try:
                    # Send exactly ``payload_length`` bytes — the count the exec
                    # was framed with (``head -c "$n"``). Reading to EOF instead
                    # would desync if the stream changed after _measure_stream:
                    # extra bytes would pile up behind a ``head`` that already
                    # stopped, and a short read would leave ``head`` blocked on a
                    # TLS stdin that never EOFs (the original hang). If the stream
                    # ends early we fail loudly rather than truncate silently.
                    remaining = payload_length
                    while remaining > 0:
                        chunk = read_stream.read(min(1024 * 1024, remaining))
                        if not chunk:
                            raise WorkspaceArchiveWriteError(
                                path=error_path,
                                context={
                                    "reason": "stream_shorter_than_measured",
                                    "expected": str(payload_length),
                                    "sent": str(payload_length - remaining),
                                },
                            )
                        if isinstance(chunk, str):
                            chunk = chunk.encode("utf-8")
                        elif not isinstance(chunk, bytes):
                            chunk = bytes(chunk)
                        if len(chunk) > remaining:
                            # Only reachable for multibyte text streams (never the
                            # byte streams these writes use); cap to the framed count.
                            chunk = chunk[:remaining]
                        if hasattr(raw_sock, "sendall"):
                            raw_sock.sendall(chunk)
                        else:
                            cast(Any, sock).write(chunk)
                        remaining -= len(chunk)

                    try:
                        # Named-pipe shutdown closes both directions. SSLSocket.shutdown()
                        # discards TLS state, so recv() would miss the peer's close_notify.
                        if hasattr(raw_sock, "shutdown"):
                            if not isinstance(raw_sock, (docker_socket.NpipeSocket, ssl.SSLSocket)):
                                raw_sock.shutdown(socket.SHUT_WR)
                        else:
                            cast(Any, sock).flush()
                    except Exception:
                        pass

                    try:
                        if hasattr(raw_sock, "recv"):
                            while raw_sock.recv(1024 * 1024):
                                pass
                        else:
                            while cast(Any, sock).read(1024 * 1024):
                                pass
                    except Exception:
                        pass
                finally:
                    exec_socket.close()

                return cast(int | None, api.exec_inspect(resp["Id"]).get("ExitCode"))
            finally:
                if spool is not None:
                    spool.close()

        loop = asyncio.get_running_loop()
        try:
            exit_code = await loop.run_in_executor(_DOCKER_EXECUTOR, _write)
        except Exception as e:
            raise WorkspaceArchiveWriteError(path=error_path, cause=e) from e

        if exit_code != 0:
            raise WorkspaceArchiveWriteError(
                path=error_path,
                context={
                    "command": cmd,
                    "exit_code": str(exit_code),
                },
            )

    async def _write_stream_via_exec(
        self,
        *,
        staging_path: Path,
        stream: io.IOBase,
        user: str | User | None = None,
    ) -> None:
        await self._stream_into_exec(
            cmd=["sh", "-lc", 'cat > "$1"', "sh", sandbox_path_str(staging_path)],
            stream=stream,
            error_path=staging_path,
            user=user,
        )

    async def _prepare_user_pty_pid_path(self, *, path: Path, user: str | None) -> None:
        if user is None:
            return
        await self._exec_checked(
            "sh",
            "-lc",
            _PREPARE_USER_PTY_PID_SCRIPT,
            "sh",
            sandbox_path_str(path),
            user,
            error_cls=WorkspaceArchiveWriteError,
            error_path=path,
        )

    async def _read_bounded(self, path: Path, *, max_bytes: int) -> bytes:
        return await self._read_limited(path, max_bytes=max_bytes)

    async def _read_for_image(
        self, path: Path, *, max_bytes: int, user: str | User | None = None
    ) -> io.IOBase:
        if self.read != DockerSandboxSession.read.__get__(self):
            return await super()._read_for_image(path, max_bytes=max_bytes, user=user)
        return io.BytesIO(
            await self._read_limited(path, max_bytes=max_bytes, user=user, image=True)
        )

    async def _read_limited(
        self, path: Path, *, max_bytes: int, user: str | User | None = None, image: bool = False
    ) -> bytes:
        workspace_path = await self._validate_path_access(path)
        if image:
            # Read-only containers can lack head -c. Docker already uses tail at startup.
            # A suffix is safe only here: it contains the entire accepted file, or enough
            # bytes to reject it before decoding. Never retry a failed file read.
            script = (
                '[ -f "$1" ] || exit 1; '
                'if [ "$(printf ab | head -c 1 2>/dev/null)" = a ]; then '
                'head -c "$2" < "$1"; else tail -c "$2" < "$1"; fi'
            )
        else:
            script = '[ -e "$1" ] || exit 44; [ -f "$1" ] || exit 45; head -c "$2" < "$1"'
        command = (
            "/bin/sh",
            "-c",
            "PATH=/usr/bin:/bin; export PATH; " + script,
            "sh",
            sandbox_path_str(workspace_path),
            str(max_bytes),
        )
        result = await self.exec(
            *command,
            shell=False,
            timeout=None if image else 30.0,
            **({"user": user} if user is not None else {}),
        )
        if not image:
            if result.exit_code == 44:
                raise WorkspaceReadNotFoundError(path=path)
            if not result.ok():
                raise WorkspaceArchiveReadError(path=path)
        elif not result.ok():
            await self._raise_read_error_from_exec(
                path=path,
                workspace_path=workspace_path,
                command=command,
                result=result,
                user=user,
            )
        return result.stdout

    async def read(self, path: Path, *, user: str | User | None = None) -> io.IOBase:
        workspace_path = await self._validate_path_access(path)

        # Read from inside the container instead of `get_archive()`: with Docker
        # volume-driver-backed mounts attached, daemon archive operations can re-run volume mount
        # setup and some plugins reject the duplicate `Mount` call for the same container id.
        workspace_path_arg = sandbox_path_str(workspace_path)
        res = await self.exec("cat", "--", workspace_path_arg, shell=False, user=user)
        if not res.ok():
            await self._raise_read_error_from_exec(
                path=path,
                workspace_path=workspace_path,
                command=("cat", "--", workspace_path_arg),
                result=res,
                user=user,
            )
        return io.BytesIO(res.stdout)

    async def write(
        self,
        path: Path,
        data: io.IOBase,
        *,
        user: str | User | None = None,
    ) -> None:
        payload = coerce_write_payload(path=path, data=data)

        path = await self._validate_path_access(path, for_write=True)

        if user is not None:
            await self._stream_into_exec(
                cmd=[
                    "sh",
                    "-lc",
                    'mkdir -p "$(dirname "$1")" && cat > "$1"',
                    "sh",
                    sandbox_path_str(path),
                ],
                stream=payload.stream,
                error_path=path,
                user=user,
            )
            return

        parent = path.parent
        await self.mkdir(parent, parents=True)

        # Stream into a temporary file from inside the container, then copy into place.
        # Avoid `put_archive()`: with Docker volume-driver-backed mounts attached, the daemon can
        # re-run volume mount setup during archive operations and some plugins reject the
        # duplicate `Mount` call for the same container id.
        staging_path = self._archive_stage_path(name_hint=path.name)

        await self._exec_checked(
            "mkdir",
            "-p",
            sandbox_path_str(self._ARCHIVE_STAGING_DIR),
            error_cls=WorkspaceArchiveWriteError,
            error_path=self._ARCHIVE_STAGING_DIR,
        )

        await self._write_stream_via_exec(
            staging_path=staging_path,
            stream=payload.stream,
        )

        # Copy into place using a process inside the container, which can see mounts.
        staging_path_arg = sandbox_path_str(staging_path)
        path_arg = sandbox_path_str(path)
        cp_res = await self.exec("cp", "--", staging_path_arg, path_arg, shell=False)
        if not cp_res.ok():
            raise WorkspaceArchiveWriteError(
                path=parent,
                context={
                    "command": ["cp", "--", staging_path_arg, path_arg],
                    "stdout": cp_res.stdout.decode("utf-8", errors="replace"),
                    "stderr": cp_res.stderr.decode("utf-8", errors="replace"),
                },
            )

        # Best-effort cleanup. Ignore failures (e.g. concurrent cleanup).
        await self._rm_best_effort(staging_path)

    async def running(self) -> bool:
        # docker-py caches container attributes; refresh to avoid stale status,
        # especially right after start/stop.
        try:
            self._container.reload()
        except docker.errors.APIError:
            # Best-effort: if we can't reload, fall back to last known status.
            pass
        return cast(str, self._container.status) == "running"

    async def _shutdown_backend(self) -> None:
        # Best-effort: stop the container if it exists.
        try:
            self._container.reload()
        except Exception:
            pass
        try:
            if await self.running():
                self._container.stop()
        except Exception:
            # If the container is already gone/stopped, ignore.
            pass

    @staticmethod
    def _start_exec_socket(*, api: Any, exec_id: str, tty: bool = False) -> _DockerExecSocket:
        if not all(
            callable(getattr(api, attr, None))
            for attr in ("_post_json", "_url", "_get_raw_response_socket")
        ):
            sock = api.exec_start(exec_id, socket=True, tty=tty)
            return _DockerExecSocket(sock=sock, raw_sock=getattr(sock, "_sock", sock))

        response = api._post_json(
            api._url("/exec/{0}/start", exec_id),
            headers={"Connection": "Upgrade", "Upgrade": "tcp"},
            data={"Tty": tty, "Detach": False},
            stream=True,
        )
        sock = api._get_raw_response_socket(response)
        raw_sock = getattr(sock, "_sock", sock)
        return _DockerExecSocket(sock=sock, raw_sock=raw_sock, response=response)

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
        docker_user = self._coerce_exec_user(user)
        sanitized_command = self._prepare_exec_command(*command, shell=shell, user=None)
        cmd = [str(c) for c in sanitized_command]
        await self._recover_workspace_root_ready(timeout=timeout)
        workdir = self.state.manifest.root if self._workspace_root_ready else None

        loop = asyncio.get_running_loop()
        container_client = self._container.client
        assert container_client is not None
        api = container_client.api

        entry: _DockerPtyProcessEntry | None = None
        pty_pid_path: Path | None = None
        registered = False
        pruned_entry: _DockerPtyProcessEntry | None = None
        process_id = 0
        process_count = 0

        try:
            pty_pid_path = self._archive_stage_path(name_hint="pty.pid")
            await self._prepare_user_pty_pid_path(path=pty_pid_path, user=docker_user)
            wrapped_cmd = [
                "sh",
                "-lc",
                'mkdir -p "$1" && printf "%s" "$$" > "$2" && shift 2 && exec "$@"',
                "sh",
                sandbox_path_str(pty_pid_path.parent),
                sandbox_path_str(pty_pid_path),
                *cmd,
            ]
            resp = await asyncio.wait_for(
                loop.run_in_executor(
                    _DOCKER_EXECUTOR,
                    lambda: api.exec_create(
                        self._container.id,
                        wrapped_cmd,
                        stdin=True,
                        stdout=True,
                        stderr=True,
                        tty=tty,
                        workdir=workdir,
                        user=docker_user or "",
                    ),
                ),
                timeout=timeout,
            )
            exec_id = cast(str, resp["Id"])
            exec_socket = await asyncio.wait_for(
                loop.run_in_executor(
                    _DOCKER_EXECUTOR,
                    lambda: self._start_exec_socket(api=api, exec_id=exec_id, tty=tty),
                ),
                timeout=timeout,
            )
            raw_sock = exec_socket.raw_sock
            if not tty:
                try:
                    cast(Any, raw_sock).shutdown(socket.SHUT_WR)
                except Exception:
                    pass
            entry = _DockerPtyProcessEntry(
                exec_id=exec_id,
                sock=exec_socket,
                raw_sock=raw_sock,
                pid_path=pty_pid_path,
                tty=tty,
            )
            entry.reader_thread = threading.Thread(
                target=self._pump_pty_socket,
                args=(entry, loop),
                daemon=True,
                name=f"agents-docker-pty-{exec_id[:12]}",
            )
            entry.reader_thread.start()
            entry.wait_task = asyncio.create_task(self._watch_pty_exit(entry))

            async with self._pty_lock:
                process_id = allocate_pty_process_id(self._reserved_pty_process_ids)
                self._reserved_pty_process_ids.add(process_id)
                pruned_entry = self._prune_pty_processes_if_needed()
                self._pty_processes[process_id] = entry
                process_count = len(self._pty_processes)
                registered = True
        except asyncio.TimeoutError as e:
            if entry is not None and not registered:
                await self._terminate_pty_entry(entry)
            elif pty_pid_path is not None:
                await self._kill_pty_pid_path(pty_pid_path)
            raise ExecTimeoutError(command=command, timeout_s=timeout, cause=e) from e
        except Exception as e:
            if entry is not None and not registered:
                await self._terminate_pty_entry(entry)
            raise ExecTransportError(
                command=command,
                context={"retry_safe": True},
                cause=e,
            ) from e
        except BaseException:
            if entry is not None and not registered:
                await self._terminate_pty_entry(entry)
            raise

        if pruned_entry is not None:
            await self._terminate_pty_entry(pruned_entry)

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
        )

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
            if not entry.tty:
                raise RuntimeError("stdin is not available for this process")
            loop = asyncio.get_running_loop()
            payload = chars.encode("utf-8")
            try:
                await loop.run_in_executor(
                    _DOCKER_EXECUTOR,
                    lambda: cast(Any, entry.raw_sock).sendall(payload),
                )
            except (BrokenPipeError, OSError) as e:
                if not isinstance(e, BrokenPipeError) and e.errno not in {
                    errno.EPIPE,
                    errno.EBADF,
                    errno.ECONNRESET,
                }:
                    raise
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

    async def pty_terminate_all(self) -> None:
        async with self._pty_lock:
            entries = list(self._pty_processes.values())
            self._pty_processes.clear()
            self._reserved_pty_process_ids.clear()

        for entry in entries:
            await self._terminate_pty_entry(entry)

    def _pump_pty_socket(
        self, entry: _DockerPtyProcessEntry, loop: asyncio.AbstractEventLoop
    ) -> None:
        try:
            for stream_id, chunk in docker_socket.frames_iter(entry.raw_sock, tty=entry.tty):
                _ = stream_id
                future = asyncio.run_coroutine_threadsafe(
                    self._append_pty_output_chunks(entry, [bytes(chunk)]),
                    loop,
                )
                future.result()
        except Exception:
            pass
        finally:
            future = asyncio.run_coroutine_threadsafe(
                self._mark_pty_output_closed(entry),
                loop,
            )
            try:
                future.result()
            except Exception:
                pass

    async def _append_pty_output_chunks(
        self, entry: _DockerPtyProcessEntry, chunks: list[bytes]
    ) -> None:
        async with entry.output_lock:
            entry.output_chunks.extend(chunks)
        entry.output_notify.set()

    async def _mark_pty_output_closed(self, entry: _DockerPtyProcessEntry) -> None:
        entry.output_closed.set()
        entry.output_notify.set()

    async def _watch_pty_exit(self, entry: _DockerPtyProcessEntry) -> None:
        loop = asyncio.get_running_loop()
        container_client = self._container.client
        if container_client is None:
            entry.output_notify.set()
            return
        api = container_client.api

        while True:
            try:
                inspect_result = await loop.run_in_executor(
                    _DOCKER_EXECUTOR,
                    lambda: api.exec_inspect(entry.exec_id),
                )
            except Exception:
                break

            if not inspect_result.get("Running", False):
                exit_code = inspect_result.get("ExitCode")
                if exit_code is not None:
                    entry.exit_code = int(exit_code)
                break

            await asyncio.sleep(0.05)

        entry.output_notify.set()

    async def _refresh_pty_exit_code(self, entry: _DockerPtyProcessEntry) -> None:
        if entry.exit_code is not None:
            return

        loop = asyncio.get_running_loop()
        container_client = self._container.client
        if container_client is None:
            return
        api = container_client.api

        try:
            inspect_result = await loop.run_in_executor(
                _DOCKER_EXECUTOR,
                lambda: api.exec_inspect(entry.exec_id),
            )
        except Exception:
            return

        if inspect_result.get("Running", False):
            return

        exit_code = inspect_result.get("ExitCode")
        if exit_code is not None:
            entry.exit_code = int(exit_code)

    async def _collect_pty_output(
        self,
        *,
        entry: _DockerPtyProcessEntry,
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
        entry: _DockerPtyProcessEntry,
        output: bytes,
        original_token_count: int | None,
        output_closed: bool,
    ) -> PtyExecUpdate:
        if output_closed and entry.exit_code is None:
            await self._refresh_pty_exit_code(entry)

        exit_code = entry.exit_code if output_closed else None
        live_process_id: int | None = process_id

        if exit_code is not None:
            async with self._pty_lock:
                removed = self._pty_processes.pop(process_id, None)
                self._reserved_pty_process_ids.discard(process_id)
            if removed is not None:
                await self._terminate_pty_entry(removed)
            live_process_id = None

        return PtyExecUpdate(
            process_id=live_process_id,
            output=output,
            exit_code=exit_code,
            original_token_count=original_token_count,
        )

    def _prune_pty_processes_if_needed(self) -> _DockerPtyProcessEntry | None:
        if len(self._pty_processes) < PTY_PROCESSES_MAX:
            return None

        meta = [
            (process_id, entry.last_used, entry.output_closed.is_set())
            for process_id, entry in self._pty_processes.items()
        ]
        process_id = process_id_to_prune_from_meta(meta)
        if process_id is None:
            return None

        self._reserved_pty_process_ids.discard(process_id)
        return self._pty_processes.pop(process_id, None)

    async def _terminate_pty_entry(self, entry: _DockerPtyProcessEntry) -> None:
        if entry.wait_task is not None:
            entry.wait_task.cancel()

        await self._refresh_pty_exit_code(entry)

        if entry.exit_code is None:
            await self._kill_pty_pid_path(entry.pid_path)
        else:
            await self._rm_best_effort(entry.pid_path)

        try:
            cast(Any, entry.sock).close()
        except Exception:
            pass

        if entry.reader_thread is not None:
            await asyncio.to_thread(entry.reader_thread.join, 1.0)

        await asyncio.gather(
            *(task for task in (entry.wait_task,) if task is not None),
            return_exceptions=True,
        )

    async def _kill_pty_pid_path(self, pid_path: Path) -> None:
        loop = asyncio.get_running_loop()
        try:
            await loop.run_in_executor(
                _DOCKER_EXECUTOR,
                lambda: self._container.exec_run(
                    cmd=[
                        "sh",
                        "-lc",
                        (
                            'if [ -f "$1" ]; then '
                            'pid="$(cat "$1" 2>/dev/null || true)"; '
                            'if [ -n "$pid" ]; then '
                            'kill -KILL "$pid" >/dev/null 2>&1 || true; '
                            "fi; "
                            "fi"
                        ),
                        "sh",
                        sandbox_path_str(pid_path),
                    ],
                    demux=True,
                ),
            )
        except Exception:
            pass

        await self._rm_best_effort(pid_path)

    async def exists(self) -> bool:
        try:
            self._docker_client.containers.get(self.state.container_id)
            return True
        except docker.errors.NotFound:
            return False

    @redact_mount_error_data
    @retry_async(
        retry_if=lambda exc, self: exception_chain_has_status_code(exc, TRANSIENT_HTTP_STATUS_CODES)
    )
    async def persist_workspace(self) -> io.IOBase:
        skip = self._persist_workspace_skip_relpaths()
        skip.update(self._mount_relpaths_within_workspace())
        root = self._workspace_root_path()
        error_root = posix_path_for_error(root)
        try:
            staging_parent, staging_workspace = await self._stage_workspace_copy(
                skip_rel_paths=skip
            )
            root_prefixed_archive = self._workspace_archive_stream(
                staging_workspace,
                cleanup_path=staging_parent,
            )
            return strip_tar_member_prefix(
                root_prefixed_archive,
                prefix=staging_workspace.name,
                relativize_symlinks_under=root,
            )
        except docker.errors.NotFound as e:
            raise WorkspaceArchiveReadError(path=error_root, cause=e, retryable=False) from e
        except docker.errors.APIError as e:
            status_code = getattr(e, "status_code", None)
            retryable = (
                True
                if isinstance(status_code, int) and status_code in TRANSIENT_HTTP_STATUS_CODES
                else None
            )
            raise WorkspaceArchiveReadError(
                path=error_root,
                cause=e,
                retryable=retryable,
            ) from e

    async def _restore_snapshot_into_workspace_on_resume(self) -> None:
        async with snapshot_lifecycle.workspace_archive_on_resume(
            self, clear_workspace=False
        ) as archive:
            await self._hydrate_workspace(archive, clear_before_extract=True)

    async def hydrate_workspace(self, data: io.IOBase) -> None:
        await self._hydrate_workspace(data, clear_before_extract=False)

    @redact_mount_error_data
    async def _hydrate_workspace(self, data: io.IOBase, *, clear_before_extract: bool) -> None:
        root = self._workspace_root_path()
        error_root = posix_path_for_error(root)
        with tempfile.TemporaryFile() as archive:
            while True:
                chunk = data.read(io.DEFAULT_BUFFER_SIZE)
                if chunk in ("", b""):
                    break
                if isinstance(chunk, str):
                    chunk = chunk.encode("utf-8")
                if not isinstance(chunk, bytes | bytearray):
                    raise WorkspaceArchiveWriteError(
                        path=error_root,
                        context={"reason": "non_bytes_tar_payload"},
                    )
                archive.write(chunk)

            try:
                archive.seek(0)
                protected = self._mount_relpaths_within_workspace()
                with tarfile.open(fileobj=archive, mode="r:*") as tar:
                    validate_tarfile(
                        tar,
                        reject_rel_paths=protected,
                        allow_external_symlink_targets=False,
                    )
                if Path(".") in protected:
                    # Even an empty staging archive can change the mounted root's metadata.
                    return
                prepared = prepare_tar_for_hydration(cast(io.IOBase, archive))
            except UnsafeTarMemberError as e:
                raise WorkspaceArchiveWriteError(
                    path=error_root,
                    context={"reason": e.reason, "member": e.member},
                    cause=e,
                ) from e
            except (tarfile.TarError, OSError) as e:
                raise WorkspaceArchiveWriteError(path=error_root, cause=e) from e

            with prepared:
                # Reject legacy archives containing mounted files before deleting live siblings.
                if clear_before_extract:
                    await self._clear_workspace_root_on_resume()
                await self._exec_checked(
                    "mkdir",
                    "-p",
                    root.as_posix(),
                    error_cls=WorkspaceArchiveWriteError,
                    error_path=error_root,
                )
                await self._stream_into_exec(
                    cmd=["tar", "-x", "-C", root.as_posix()],
                    stream=prepared,
                    error_path=error_root,
                )

    def _schedule_rm_best_effort(self, path: Path) -> None:
        loop = asyncio.get_running_loop()
        task = loop.create_task(self._rm_best_effort(path))
        self._cleanup_tasks.add(task)
        task.add_done_callback(self._cleanup_tasks.discard)

    async def _wait_for_cleanup_tasks(self) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _DEFERRED_CLEANUP_TIMEOUT_S
        while cleanup_tasks := tuple(self._cleanup_tasks):
            remaining_s = deadline - loop.time()
            if remaining_s <= 0:
                break
            done, pending = await asyncio.wait(cleanup_tasks, timeout=remaining_s)
            self._cleanup_tasks.difference_update(done)
            if pending:
                break

        for task in tuple(self._cleanup_tasks):
            task.cancel()

    def _workspace_archive_stream(
        self,
        path: Path,
        *,
        cleanup_path: Path | None = None,
    ) -> io.IOBase:
        on_close = (
            (lambda: self._schedule_rm_best_effort(cleanup_path))
            if cleanup_path is not None
            else None
        )
        container_client = getattr(self._container, "client", None)
        api = getattr(container_client, "api", None)
        if api is None:
            bits, _ = self._container.get_archive(sandbox_path_str(path))
            return IteratorIO(it=cast(Iterator[bytes], bits), on_close=on_close)

        url = api._url("/containers/{0}/archive", self._container.id)
        response = api._get(
            url,
            params={"path": sandbox_path_str(path)},
            stream=True,
            headers={"Accept-Encoding": "identity"},
        )
        api._raise_for_status(response)
        return IteratorIO(it=self._iter_archive_chunks(api, response), on_close=on_close)

    @staticmethod
    def _iter_archive_chunks(api: Any, response: Any) -> Iterator[bytes]:
        try:
            yield from api._stream_raw_result(
                response,
                chunk_size=DEFAULT_DATA_CHUNK_SIZE,
                decode=False,
            )
        finally:
            try:
                response.close()
            except Exception:
                pass


class DockerSandboxClient(BaseSandboxClient[DockerSandboxClientOptions]):
    backend_id = "docker"
    docker_client: DockerSDKClient
    _instrumentation: Instrumentation

    def __init__(
        self,
        docker_client: DockerSDKClient,
        *,
        instrumentation: Instrumentation | None = None,
        dependencies: Dependencies | None = None,
        removal_service: DockerRemovalService | None = None,
    ) -> None:
        super().__init__()
        self.docker_client = docker_client
        self._instrumentation = (
            instrumentation if instrumentation is not None else Instrumentation()
        )
        self._dependencies = dependencies
        if removal_service is not None and removal_service.docker_client is not docker_client:
            raise ValueError("Use the Docker client's live removal service connection")
        self._removal_service = removal_service

    @redact_mount_error_data
    async def create(
        self,
        *,
        snapshot: SnapshotSpec | SnapshotBase | None = None,
        manifest: Manifest | None = None,
        options: DockerSandboxClientOptions,
    ) -> SandboxSession:
        image = options.image
        session_id = uuid.uuid4()
        manifest = manifest if manifest is not None else Manifest()
        self._validate_manifest_for_create(manifest)
        _validate_docker_manifest(manifest)
        volume_names = _docker_volume_names_for_manifest(manifest, session_id=session_id)
        container: Container | None = None
        try:
            container = await self._create_container(
                image,
                manifest=manifest,
                exposed_ports=options.exposed_ports,
                network_mode=options.network_mode,
                session_id=session_id,
                labels=options.labels,
            )
            container.start()
            container_id = container.id
            assert container_id is not None
            service = self._removal_service
            if service is not None:
                await run_blocking_workspace_io(
                    lambda: service._bind_new(container, manifest, bootstrap_workspace=True)
                )
            snapshot_id = str(session_id)
            snapshot_instance = resolve_snapshot(snapshot, snapshot_id)
            state = DockerSandboxSessionState(
                session_id=session_id,
                manifest=manifest,
                image=image,
                snapshot=snapshot_instance,
                container_id=container_id,
                exposed_ports=options.exposed_ports,
                network_mode=options.network_mode,
                labels=options.labels,
            )
            inner = DockerSandboxSession(
                docker_client=self.docker_client,
                container=container,
                state=state,
                removal_service=self._removal_service,
            )
            inner._created_volume_names = tuple(volume_names)
            return self._wrap_session(inner, instrumentation=self._instrumentation)
        except BaseException:
            self._cleanup_failed_create_resources(
                container=container,
                volume_names=volume_names,
            )
            cleanup_service = self._removal_service
            if cleanup_service is not None and container is not None:
                with suppress(Exception, asyncio.CancelledError):
                    await run_blocking_workspace_io(lambda: cleanup_service.release(container.id))
            raise

    def _cleanup_failed_create_resources(
        self,
        *,
        container: Container | None,
        volume_names: Iterable[str],
    ) -> None:
        """Best-effort cleanup when Docker resource acquisition does not return a session."""

        if container is not None:
            try:
                container.remove(force=True)
            except Exception:
                pass
        for volume_name in volume_names:
            try:
                self.docker_client.volumes.get(volume_name).remove()
            except Exception:
                pass

    @redact_mount_error_data
    async def delete(self, session: SandboxSession) -> SandboxSession:
        inner = session._inner
        if not isinstance(inner, DockerSandboxSession):
            raise TypeError("DockerSandboxClient.delete expects a DockerSandboxSession")
        container_id = inner._container.id
        volume_names = inner._created_volume_names
        if volume_names is None:
            volume_names = tuple(
                _docker_volume_names_for_manifest(
                    inner.state.manifest, session_id=inner.state.session_id
                )
            )
        cleanup_error: BaseException | None = None
        try:
            await inner.shutdown()
        except (Exception, asyncio.CancelledError) as exc:
            cleanup_error = exc

        container_removed = False
        try:
            container = self.docker_client.containers.get(container_id)
        except docker.errors.NotFound:
            container = None
            container_removed = True
        except (Exception, asyncio.CancelledError) as exc:
            container = None
            if cleanup_error is None:
                cleanup_error = exc
        else:
            try:
                container.remove()
            except docker.errors.NotFound:
                container_removed = True
            except (Exception, asyncio.CancelledError) as exc:
                if cleanup_error is None:
                    cleanup_error = exc
            else:
                container_removed = True

        service = self._removal_service
        if container_removed and service is not None:
            try:
                await run_blocking_workspace_io(lambda: service.release(container_id))
            except (Exception, asyncio.CancelledError) as exc:
                if cleanup_error is None:
                    cleanup_error = exc

        for volume_name in volume_names:
            try:
                volume = self.docker_client.volumes.get(volume_name)
            except docker.errors.NotFound:
                continue
            except (Exception, asyncio.CancelledError) as exc:
                if cleanup_error is None:
                    cleanup_error = exc
                continue
            try:
                volume.remove()
            except docker.errors.NotFound:
                continue
            except (Exception, asyncio.CancelledError) as exc:
                if cleanup_error is None:
                    cleanup_error = exc
        if cleanup_error is not None:
            raise cleanup_error from None
        return session

    @redact_mount_error_data
    async def resume(
        self,
        state: SandboxSessionState,
    ) -> SandboxSession:
        if not isinstance(state, DockerSandboxSessionState):
            raise TypeError("DockerSandboxClient.resume expects a DockerSandboxSessionState")
        state.assert_path_grants_rebound()
        _validate_docker_manifest(state.manifest)
        configured_authority = _manifest_has_configured_mount_authority(state.manifest)
        requires_fresh_resource = state.mount_authority_rebound or configured_authority
        container = None if requires_fresh_resource else self.get_container(state.container_id)
        reused_existing_container = container is not None
        if container is not None:
            host_config = container.attrs.get("HostConfig")
            if (
                not isinstance(host_config, dict)
                or host_config.get("Privileged")
                or host_config.get("CapAdd")
            ):
                raise ValueError(
                    "Existing Docker sandbox must have an inspectable host configuration "
                    "without privileged mode or added capabilities; create a fresh sandbox session"
                )
            existing_service = self._removal_service
            if existing_service is not None:
                await run_blocking_workspace_io(
                    lambda: existing_service.assert_bound(container, state.manifest)
                )
            _assert_existing_container_path_grants_match(container, state.manifest)
            _assert_existing_container_network_configuration_matches(
                container,
                state.network_mode,
            )
            _assert_existing_container_labels_match(container, state.labels)
        owns_replacement = container is None
        replacement_session_id = (
            uuid.uuid4()
            if owns_replacement and (requires_fresh_resource or configured_authority)
            else state.session_id
        )
        replacement_volume_names = (
            _docker_volume_names_for_manifest(
                state.manifest,
                session_id=replacement_session_id,
            )
            if owns_replacement
            else ()
        )
        replacement_volumes_prepared = False
        original_container_id = state.container_id
        original_session_id = state.session_id
        original_workspace_root_ready = state.workspace_root_ready
        try:
            if container is None:
                replacement_volumes_prepared = True
                state.session_id = replacement_session_id
                container = await self._create_container(
                    state.image,
                    manifest=state.manifest,
                    exposed_ports=state.exposed_ports,
                    network_mode=state.network_mode,
                    session_id=replacement_session_id,
                    labels=state.labels,
                )
                container_id = container.id
                assert container_id is not None
                state.container_id = container_id
                state.workspace_root_ready = False
                service = self._removal_service
                if service is not None:
                    container.start()
                    await run_blocking_workspace_io(
                        lambda: service._bind_new(
                            container, state.manifest, bootstrap_workspace=True
                        )
                    )

            inner = DockerSandboxSession(
                container=container,
                docker_client=self.docker_client,
                state=state,
                removal_service=self._removal_service,
            )
            if owns_replacement:
                inner._created_volume_names = tuple(replacement_volume_names)
            inner._resume_workspace_probe_pending = True
            inner._set_start_state_preserved(reused_existing_container)
            return self._wrap_session(inner, instrumentation=self._instrumentation)
        except BaseException:
            if owns_replacement:
                state.container_id = original_container_id
                state.session_id = original_session_id
                state.workspace_root_ready = original_workspace_root_ready
                self._cleanup_failed_create_resources(
                    container=container,
                    volume_names=(replacement_volume_names if replacement_volumes_prepared else ()),
                )
                cleanup_service = self._removal_service
                if cleanup_service is not None and container is not None:
                    with suppress(Exception, asyncio.CancelledError):
                        await run_blocking_workspace_io(
                            lambda: cleanup_service.release(container.id)
                        )
            raise

    def deserialize_session_state(self, payload: dict[str, object]) -> SandboxSessionState:
        return self._deserialize_session_state_payload(payload, DockerSandboxSessionState)

    async def _create_container(
        self,
        image: str,
        *,
        manifest: Manifest | None = None,
        exposed_ports: tuple[int, ...] = (),
        network_mode: Literal["none"] | None = None,
        session_id: uuid.UUID | None = None,
        labels: dict[str, str] | None = None,
    ) -> Container:
        if manifest is not None:
            _validate_docker_manifest(manifest)
        # create image if it does not exist
        if not self.image_exists(image):
            repo, tag = parse_repository_tag(image)
            self.docker_client.images.pull(repo, tag=tag or None, all_tags=False)

        assert self.image_exists(image)
        environment: dict[str, str] | None = None
        if manifest is not None:
            environment = await manifest.environment.resolve()
        create_kwargs: dict[str, object] = {
            # Reap orphaned children after a timed exec kills its process group.
            "init": True,
            "entrypoint": ["tail"],
            "image": image,
            "detach": True,
            "command": ["-f", "/dev/null"],
            "environment": environment,
        }
        if network_mode is not None:
            create_kwargs["network_mode"] = network_mode
        if labels:
            create_kwargs["labels"] = labels
        if manifest is not None:
            docker_mounts = _build_docker_volume_mounts(manifest, session_id=session_id)
            if docker_mounts:
                create_kwargs["mounts"] = docker_mounts
        if exposed_ports:
            create_kwargs["ports"] = {
                _docker_port_key(port): ("127.0.0.1", None) for port in exposed_ports
            }
        return self.docker_client.containers.create(**create_kwargs)

    def image_exists(self, image: str) -> bool:
        try:
            self.docker_client.images.get(image)
            return True
        except docker.errors.ImageNotFound:
            return False

    def get_container(self, container_id: str) -> Container | None:
        try:
            return self.docker_client.containers.get(container_id)
        except docker.errors.NotFound:
            return None


def _docker_port_key(port: int) -> str:
    return f"{port}/tcp"


def _build_docker_volume_mounts(
    manifest: Manifest,
    *,
    session_id: uuid.UUID | None,
) -> list[DockerSDKMount]:
    mounts: list[DockerSDKMount] = []

    for grant in manifest.extra_path_grants:
        if grant.host_path is None:
            continue
        mounts.append(
            DockerSDKMount(
                target=grant.path,
                source=str(sandbox_path_grant_host_path(grant)),
                type="bind",
                read_only=grant.read_only,
            )
        )

    for artifact, mount_path in _docker_volume_mounts_for_manifest(manifest):
        driver_config = artifact.mount_strategy.build_docker_volume_driver_config(artifact)
        assert driver_config is not None
        driver_name, driver_options, read_only = driver_config
        mounts.append(
            DockerSDKMount(
                target=mount_path.as_posix(),
                source=_docker_volume_name(session_id=session_id, mount_path=mount_path),
                type="volume",
                read_only=read_only,
                driver_config=DriverConfig(name=driver_name, options=driver_options),
            )
        )

    return mounts


def _validate_docker_manifest(manifest: Manifest) -> None:
    if any(
        isinstance(entry, Mount) and isinstance(entry.mount_strategy, InContainerMountStrategy)
        for _, entry in manifest.iter_entries()
    ):
        error = MountConfigError(
            message="Docker does not support in-container storage mounts. Use "
            "DockerVolumeMountStrategy with a compatible volume driver or mount the storage "
            "on the Docker host and expose it through a trusted host_path grant."
        )
        _mark_mount_validation_error(error)
        raise error
    root = linux_mount_path_identity(manifest.root)
    seen_targets: set[str] = set()
    explicit_targets: set[str] = set()
    volume_targets = {
        linux_mount_path_identity(mount_path).as_posix()
        for _artifact, mount_path in _docker_volume_mounts_for_manifest(manifest)
    }
    for grant in manifest.extra_path_grants:
        target = linux_mount_path_identity(grant.path)
        target_str = target.as_posix()
        if target_str in seen_targets and (
            grant.host_path is not None or target_str in explicit_targets
        ):
            raise ValueError(f"duplicate Docker sandbox path grant target: {grant.path}")
        seen_targets.add(target_str)
        if grant.host_path is None:
            continue
        explicit_targets.add(target_str)
        sandbox_path_grant_host_path(grant)
        if target == root or root in target.parents or target in root.parents:
            raise ValueError(
                "Docker sandbox path grant host_path target must be outside "
                f"the workspace root: {grant.path}"
            )
        if target_str in volume_targets:
            raise ValueError(
                f"Docker sandbox path grant target conflicts with a manifest mount: {grant.path}"
            )


def _assert_existing_container_network_configuration_matches(
    container: Container,
    network_mode: Literal["none"] | None,
) -> None:
    if network_mode is None:
        return

    container.reload()
    attrs = getattr(container, "attrs", {}) or {}
    host_config = attrs.get("HostConfig")
    network_settings = attrs.get("NetworkSettings")
    actual_network_mode = host_config.get("NetworkMode") if isinstance(host_config, dict) else None
    networks = network_settings.get("Networks") if isinstance(network_settings, dict) else None
    attached_networks = set(networks) if isinstance(networks, dict) else None

    if actual_network_mode != "none" or attached_networks is None or attached_networks - {"none"}:
        raise ValueError(
            "Existing Docker sandbox network configuration does not match persisted "
            "network_mode='none'; create a fresh sandbox session"
        )


def _assert_existing_container_labels_match(
    container: Container,
    labels: dict[str, str],
) -> None:
    if not labels:
        return

    container.reload()
    attrs = getattr(container, "attrs", {}) or {}
    config = attrs.get("Config")
    actual_labels = config.get("Labels") if isinstance(config, dict) else None
    actual_labels = actual_labels if isinstance(actual_labels, dict) else {}
    if any(actual_labels.get(key) != value for key, value in labels.items()):
        raise ValueError(
            "Existing Docker sandbox labels do not match persisted labels; "
            "create a fresh sandbox session"
        )


def _assert_existing_container_path_grants_match(
    container: Container,
    manifest: Manifest,
) -> None:
    container.reload()
    raw_mounts = container.attrs.get("Mounts")
    mounts = raw_mounts if isinstance(raw_mounts, list) else []
    expected_grants = {
        grant.path: grant for grant in manifest.extra_path_grants if grant.host_path is not None
    }
    actual_bind_mounts: dict[str, list[dict[object, object]]] = {}
    for mount in mounts:
        if not isinstance(mount, dict) or mount.get("Type") != "bind":
            continue
        destination = mount.get("Destination")
        if not isinstance(destination, str):
            raise ValueError(
                "Existing Docker sandbox has a bind mount without a valid destination; "
                "create a fresh sandbox session"
            )
        actual_bind_mounts.setdefault(destination, []).append(mount)

    unexpected_targets = sorted(set(actual_bind_mounts) - set(expected_grants))
    if unexpected_targets:
        raise ValueError(
            "Existing Docker sandbox has bind mounts that are not present in the current "
            f"trusted manifest: {', '.join(unexpected_targets)}; create a fresh sandbox session"
        )

    for grant in expected_grants.values():
        target_mounts = actual_bind_mounts.get(grant.path, [])
        if len(target_mounts) != 1:
            raise ValueError(
                "Existing Docker sandbox path grant mount does not match the current trusted "
                f"manifest for {grant.path!r}; create a fresh sandbox session"
            )
        expected_source = os.path.normcase(
            os.path.normpath(str(sandbox_path_grant_host_path(grant)))
        )
        mount = target_mounts[0]
        raw_source = mount.get("Source")
        source = (
            os.path.normcase(os.path.normpath(raw_source)) if isinstance(raw_source, str) else None
        )
        read_only = mount.get("RW") is False
        if source != expected_source or read_only != grant.read_only:
            raise ValueError(
                "Existing Docker sandbox path grant mount does not match the current trusted "
                f"manifest for {grant.path!r}; create a fresh sandbox session"
            )


def _docker_volume_names_for_manifest(
    manifest: Manifest,
    *,
    session_id: uuid.UUID | None,
) -> list[str]:
    return [
        _docker_volume_name(session_id=session_id, mount_path=mount_path)
        for _artifact, mount_path in _docker_volume_mounts_for_manifest(manifest)
    ]


def _docker_volume_mounts_for_manifest(manifest: Manifest) -> list[tuple[Mount, Path]]:
    mounts: list[tuple[Mount, Path]] = []
    root = posix_path_as_path(coerce_posix_path(manifest.root))
    for rel_path, artifact in manifest.iter_entries():
        if not isinstance(artifact, Mount):
            continue
        if artifact.mount_strategy.build_docker_volume_driver_config(artifact) is None:
            continue

        dest = resolve_workspace_path(root, rel_path)
        mount_path = artifact._resolve_mount_path_for_root(root, dest)
        normalized_mount_path = manifest._normalize_in_workspace_path(root, mount_path)
        if normalized_mount_path is not None:
            mount_path = normalized_mount_path

        mounts.append((artifact, mount_path))
    return mounts


def _docker_volume_name(*, session_id: uuid.UUID | None, mount_path: Path) -> str:
    session_prefix = f"{session_id.hex}_" if session_id is not None else ""
    # Keep the readable path suffix, but include a path hash so distinct mount
    # targets like `/workspace/a_b` and `/workspace/a/b` cannot alias after
    # slash replacement.
    mount_path_posix = mount_path.as_posix()
    path_hash = hashlib.sha256(mount_path_posix.encode("utf-8")).hexdigest()[:12]
    sanitized = re.sub(r"[^A-Za-z0-9_.-]", "_", mount_path_posix.strip("/")) or "workspace"
    return f"sandbox_{session_prefix}{path_hash}_{sanitized}"
