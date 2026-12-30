"""
E2B sandbox (https://e2b.dev) implementation.

Create an E2B account and export `E2B_API_KEY` to configure E2B locally.

This module provides an E2B-backed sandbox client/session implementation backed by
the E2B SDK sandbox classes.

Note: The `e2b` and `e2b-code-interpreter` dependencies are intended to be optional
(installed via extras), so package-level exports should guard imports of this module.
Within this module, E2B SDK imports are lazy so users without the extra can still
import the package.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import inspect
import io
import json
import logging
import shlex
import sys
import time
import uuid
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Concatenate, Literal, NoReturn, ParamSpec, TypeVar, cast
from urllib.parse import urlsplit
from weakref import WeakSet, WeakValueDictionary

from pydantic import BaseModel, Field

from ....logger import log_model_and_tool_action_warning, log_tool_action_warning
from ....sandbox._mount_security import redact_mount_error_data
from ....sandbox.entries import Mount
from ....sandbox.errors import (
    ExecNonZeroError,
    ExecTimeoutError,
    ExecTransportError,
    ExposedPortUnavailableError,
    PtySessionNotFoundError,
    WorkspaceArchiveReadError,
    WorkspaceArchiveWriteError,
    WorkspaceReadNotFoundError,
    WorkspaceStartError,
    WorkspaceWriteTypeError,
)
from ....sandbox.manifest import Manifest
from ....sandbox.session import SandboxSession, SandboxSessionState, snapshot_lifecycle
from ....sandbox.session.base_sandbox_session import (
    BaseSandboxSession,
    _executable_command,
    _wait_for_executable_write,
)
from ....sandbox.session.bounded_read import collect_bounded
from ....sandbox.session.dependencies import Dependencies
from ....sandbox.session.manager import Instrumentation, _inline_operations
from ....sandbox.session.pty_output import collect_pty_output
from ....sandbox.session.pty_types import (
    PTY_PROCESSES_MAX,
    PTY_PROCESSES_WARNING,
    PtyExecUpdate,
    _settle_pty_cleanup,
    allocate_pty_process_id,
    clamp_pty_yield_time_ms,
    process_id_to_prune_from_meta,
    resolve_pty_write_yield_time_ms,
)
from ....sandbox.session.sandbox_client import BaseSandboxClient, BaseSandboxClientOptions
from ....sandbox.session.tar_workspace import (
    reapply_after_tar_resume,
    retained_mount_authority_error,
    tar_mounts_to_detach,
    validate_workspace_tar_for_extraction,
    workspace_tar_exclude_args,
)
from ....sandbox.session.workspace_payloads import frame_stdin_command
from ....sandbox.snapshot import SnapshotBase, SnapshotSpec, resolve_snapshot
from ....sandbox.types import ExecResult, ExposedPortEndpoint, User
from ....sandbox.util.retry import (
    TRANSIENT_HTTP_STATUS_CODES,
    exception_chain_contains_type,
    exception_chain_has_status_code,
    iter_exception_chain,
    retry_async,
)
from ....sandbox.util.tar_utils import (
    UnsafeTarMemberError,
    prepare_tar_bytes_for_hydration,
)
from ....sandbox.workspace_paths import posix_path_for_error, sandbox_path_str

_IOParams = ParamSpec("_IOParams")
_IOResult = TypeVar("_IOResult")

WorkspacePersistenceMode = Literal["tar", "snapshot"]
E2BTimeoutAction = Literal["kill", "pause"]

_WORKSPACE_PERSISTENCE_TAR: WorkspacePersistenceMode = "tar"
_WORKSPACE_PERSISTENCE_SNAPSHOT: WorkspacePersistenceMode = "snapshot"

# Magic prefix for native E2B snapshot payloads that cannot be represented as tar bytes.
_E2B_SANDBOX_SNAPSHOT_MAGIC = b"E2B_SANDBOX_SNAPSHOT_V1\n"
logger = logging.getLogger(__name__)


# E2B documents SDK exception classes at:
# https://e2b.dev/docs/sdk-reference/python-sdk/v1.0.0/exceptions
def _e2b_provider_retryability(error: BaseException) -> tuple[bool | None, str | None]:
    non_retryable_types = _e2b_non_retryable_error_types()
    retryable_types = _e2b_retryable_error_types()

    for candidate in iter_exception_chain(error):
        if non_retryable_types and isinstance(candidate, non_retryable_types):
            return False, type(candidate).__name__

        if retryable_types and isinstance(candidate, retryable_types):
            return True, type(candidate).__name__

        status = getattr(candidate, "status_code", None) or getattr(candidate, "status", None)
        if isinstance(status, int) and status in TRANSIENT_HTTP_STATUS_CODES:
            return True, "transient_http_status"

    if exception_chain_contains_type(error, _retryable_persist_workspace_error_types()):
        return True, "provider_timeout"
    return None, None


def _raise_e2b_exec_error(
    exc: BaseException,
    *,
    command: Sequence[str | Path],
    timeout: float | None,
    timeout_error_types: tuple[type[BaseException], ...],
) -> NoReturn:
    """Classify an E2B exception and raise the appropriate ExecFailureError."""
    # Build context from the exception chain.
    ctx: dict[str, object] = {}
    msg = str(exc).strip()
    ctx["provider_error"] = msg if msg else type(exc).__name__
    for attr in ("stdout", "stderr"):
        val = next(
            (
                str(v).strip()
                for c in iter_exception_chain(exc)
                if (v := getattr(c, attr, None)) and str(v).strip()
            ),
            None,
        )
        if val:
            ctx[attr] = val

    chain = list(iter_exception_chain(exc))

    retryable, reason = _e2b_provider_retryability(exc)
    if reason is not None:
        ctx.setdefault("reason", reason)

    # Terminal provider errors are transport failures, not command timeouts.
    if retryable is False:
        raise ExecTransportError(
            command=command,
            context=ctx,
            cause=exc,
            retryable=False,
        ) from exc

    # E2B timeout or httpcore read timeout.
    is_timeout = exception_chain_contains_type(exc, timeout_error_types)
    if not is_timeout and any(
        type(c).__name__ == "ReadTimeout" and type(c).__module__.startswith("httpcore")
        for c in chain
    ):
        ctx.setdefault("reason", "stream_read_timeout")
        is_timeout = True

    if is_timeout:
        raise ExecTimeoutError(
            command=command,
            timeout_s=timeout,
            context=ctx,
            cause=exc,
        ) from exc

    raise ExecTransportError(command=command, context=ctx, cause=exc, retryable=retryable) from exc


def _encode_e2b_snapshot_ref(*, snapshot_id: str) -> bytes:
    body = json.dumps({"snapshot_id": snapshot_id}, separators=(",", ":"), sort_keys=True).encode(
        "utf-8"
    )
    return _E2B_SANDBOX_SNAPSHOT_MAGIC + body


def _decode_e2b_snapshot_ref(raw: bytes) -> str | None:
    if not raw.startswith(_E2B_SANDBOX_SNAPSHOT_MAGIC):
        return None
    body = raw[len(_E2B_SANDBOX_SNAPSHOT_MAGIC) :]
    try:
        obj = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    snapshot_id = obj.get("snapshot_id") if isinstance(obj, dict) else None
    return snapshot_id if isinstance(snapshot_id, str) and snapshot_id else None


class _E2BFilesAPI:
    async def write(
        self,
        path: str,
        data: bytes,
        request_timeout: float | None = None,
    ) -> object:
        raise NotImplementedError

    async def remove(self, path: str, request_timeout: float | None = None) -> object:
        raise NotImplementedError

    async def make_dir(self, path: str, request_timeout: float | None = None) -> object:
        raise NotImplementedError

    async def read(self, path: str, format: str = "bytes") -> object:
        raise NotImplementedError


class _E2BCommandsAPI:
    async def run(
        self,
        command: str,
        background: bool | None = None,
        envs: dict[str, str] | None = None,
        user: str | User | None = None,
        cwd: str | None = None,
        on_stdout: object | None = None,
        on_stderr: object | None = None,
        stdin: bool | None = None,
        timeout: float | None = None,
        request_timeout: float | None = None,
    ) -> object:
        raise NotImplementedError


class _E2BPtyAPI:
    async def create(
        self,
        *,
        size: object,
        cwd: str | None = None,
        envs: dict[str, str] | None = None,
        timeout: float | None = None,
        on_data: object | None = None,
    ) -> object:
        raise NotImplementedError

    async def send_stdin(
        self,
        pid: object,
        data: bytes,
        request_timeout: float | None = None,
    ) -> object:
        raise NotImplementedError


class _E2BSandboxAPI:
    sandbox_id: object
    files: _E2BFilesAPI
    commands: _E2BCommandsAPI
    pty: _E2BPtyAPI
    connection_config: object

    async def pause(self) -> object:
        raise NotImplementedError

    async def kill(self) -> object:
        raise NotImplementedError

    async def is_running(self, request_timeout: float | None = None) -> object:
        raise NotImplementedError

    def get_host(self, port: int) -> str:
        raise NotImplementedError

    async def create_snapshot(self, **opts: object) -> object:
        raise NotImplementedError


class _E2BSandboxFactoryAPI:
    async def create(
        self,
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
    ) -> object:
        raise NotImplementedError

    async def get_info(self, *, sandbox_id: str, request_timeout: float) -> object:
        raise NotImplementedError

    async def _cls_connect(
        self,
        *,
        sandbox_id: str,
        timeout: int | None = None,
    ) -> object:
        raise NotImplementedError

    async def _cls_connect_sandbox(
        self,
        *,
        sandbox_id: str,
        timeout: int | None = None,
    ) -> object:
        raise NotImplementedError


# NOTE: We avoid importing `e2b_code_interpreter` or `e2b` at module import time so that users
# without the optional dependency can still import the sandbox package (they just can't use the
# E2B sandbox).


class E2BSandboxType(str, Enum):
    """Supported E2B sandbox interfaces."""

    CODE_INTERPRETER = "e2b_code_interpreter"
    E2B = "e2b"


def _coerce_sandbox_type(value: E2BSandboxType | str | None) -> E2BSandboxType:
    if value is None:
        raise ValueError(
            "E2BSandboxClientOptions.sandbox_type is required. "
            "Use one of: e2b_code_interpreter, e2b."
        )
    if isinstance(value, E2BSandboxType):
        return value
    try:
        return E2BSandboxType(value)
    except ValueError as e:
        raise ValueError(
            "Invalid E2BSandboxClientOptions.sandbox_type. Use one of: e2b_code_interpreter, e2b."
        ) from e


def _import_sandbox_class(sandbox_type: E2BSandboxType) -> _E2BSandboxFactoryAPI:
    if sandbox_type is E2BSandboxType.CODE_INTERPRETER:
        module_name = "e2b_code_interpreter"
        missing_msg = (
            "E2BSandboxClient requires the optional `e2b-code-interpreter` dependency.\n"
            "Install the E2B extra before using this sandbox backend."
        )
    else:
        module_name = "e2b"
        missing_msg = (
            "E2BSandboxClient requires the optional `e2b` dependency.\n"
            "Install the E2B extra before using this sandbox backend."
        )

    try:
        module = __import__(module_name, fromlist=["AsyncSandbox"])
        Sandbox = module.AsyncSandbox
    except Exception as e:  # pragma: no cover - exercised via unit tests with fakes
        if module_name == "e2b":
            try:
                module = __import__("e2b.sandbox", fromlist=["AsyncSandbox"])
                Sandbox = module.AsyncSandbox
            except Exception:
                raise ImportError(missing_msg) from e
        else:
            raise ImportError(missing_msg) from e

    return cast(_E2BSandboxFactoryAPI, Sandbox)


def _as_sandbox_api(sandbox: object) -> _E2BSandboxAPI:
    return cast(_E2BSandboxAPI, sandbox)


def _sandbox_id(sandbox: object) -> object:
    return _as_sandbox_api(sandbox).sandbox_id


async def _sandbox_write_file(
    sandbox: object,
    path: str,
    data: bytes,
    *,
    request_timeout: float | None = None,
) -> object:
    return await _as_sandbox_api(sandbox).files.write(
        path,
        data,
        request_timeout=request_timeout,
    )


async def _sandbox_remove_file(
    sandbox: object,
    path: str,
    *,
    request_timeout: float | None = None,
) -> object:
    return await _as_sandbox_api(sandbox).files.remove(path, request_timeout=request_timeout)


async def _sandbox_make_dir(
    sandbox: object,
    path: str,
    *,
    request_timeout: float | None = None,
) -> object:
    return await _as_sandbox_api(sandbox).files.make_dir(path, request_timeout=request_timeout)


async def _sandbox_read_file(sandbox: object, path: str, *, format: str = "bytes") -> object:
    return await _as_sandbox_api(sandbox).files.read(path, format=format)


async def _sandbox_read_bounded(sandbox: object, path: str, *, max_bytes: int) -> bytes:
    # Close the response before request cleanup can suspend or propagate cancellation.
    stream = await _sandbox_read_file(sandbox, path, format="stream")
    async with cast(Any, stream) as chunks:
        return await collect_bounded(chunks, max_bytes)


async def _sandbox_run_command(
    sandbox: object,
    command: str,
    *,
    timeout: float | None = None,
    cwd: str | None = None,
    envs: dict[str, str] | None = None,
    user: str | None = None,
) -> object:
    return await _as_sandbox_api(sandbox).commands.run(
        command,
        timeout=timeout,
        cwd=cwd,
        envs=envs,
        user=user,
    )


async def _sandbox_pause(sandbox: object) -> object:
    return await _as_sandbox_api(sandbox).pause()


async def _sandbox_kill(sandbox: object) -> object:
    return await _as_sandbox_api(sandbox).kill()


async def _sandbox_is_running(sandbox: object, *, request_timeout: float | None = None) -> object:
    return await _as_sandbox_api(sandbox).is_running(request_timeout=request_timeout)


def _sandbox_get_host(sandbox: object, port: int) -> str:
    return _as_sandbox_api(sandbox).get_host(port)


async def _sandbox_create_snapshot(sandbox: object) -> object:
    return await _as_sandbox_api(sandbox).create_snapshot()


async def _sandbox_create(
    sandbox_class: _E2BSandboxFactoryAPI,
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
) -> object:
    create_callable = cast(Callable[..., Awaitable[object]], sandbox_class.create)
    try:
        create_params: Mapping[str, inspect.Parameter] | None = inspect.signature(
            sandbox_class.create
        ).parameters
    except (TypeError, ValueError):
        create_params = None
    accepts_var_kwargs = bool(
        create_params
        and any(param.kind == inspect.Parameter.VAR_KEYWORD for param in create_params.values())
    )
    create_kwargs: dict[str, object] = {
        "template": template,
        "timeout": timeout,
        "metadata": metadata,
        "envs": envs,
        "secure": secure,
        "allow_internet_access": allow_internet_access,
        "network": network,
    }
    if mcp is not None:
        create_kwargs["mcp"] = mcp

    if lifecycle is not None and (
        accepts_var_kwargs or (create_params is not None and "lifecycle" in create_params)
    ):
        create_kwargs["lifecycle"] = lifecycle

    if create_params is not None and not accepts_var_kwargs:
        create_kwargs = {key: value for key, value in create_kwargs.items() if key in create_params}

    return await create_callable(**create_kwargs)


def _e2b_lifecycle(
    on_timeout: E2BTimeoutAction,
    *,
    auto_resume: bool,
) -> dict[str, object]:
    lifecycle: dict[str, object] = {"on_timeout": on_timeout}
    if on_timeout == "pause":
        lifecycle["auto_resume"] = auto_resume
    return lifecycle


async def _sandbox_connect(
    sandbox_class: _E2BSandboxFactoryAPI,
    *,
    sandbox_id: str,
    timeout: int | None = None,
) -> object:
    # In the Python SDK, `Sandbox._cls_connect(...)` returns the low-level API model, while the
    # public classmethod variant `Sandbox.connect(...)` / private `_cls_connect_sandbox(...)`
    # returns the full sandbox wrapper with `.files`, `.commands`, etc.
    connect = getattr(sandbox_class, "connect", None)
    if callable(connect):
        try:
            return await connect(sandbox_id=sandbox_id, timeout=timeout)
        except TypeError:
            pass

    connect_sandbox = getattr(sandbox_class, "_cls_connect_sandbox", None)
    if callable(connect_sandbox):
        return await connect_sandbox(sandbox_id=sandbox_id, timeout=timeout)

    return await sandbox_class._cls_connect(sandbox_id=sandbox_id, timeout=timeout)


def _e2b_exception_types(*names: str) -> tuple[type[BaseException], ...]:
    """Best-effort import of E2B exception classes by name."""
    try:
        from e2b import exceptions as e2b_exceptions
    except Exception:  # pragma: no cover - handled by fallbacks
        return ()

    exceptions: list[type[BaseException]] = []
    for name in names:
        value = getattr(e2b_exceptions, name, None)
        if isinstance(value, type) and issubclass(value, BaseException):
            exceptions.append(value)
    return tuple(exceptions)


def _e2b_retryable_error_types() -> tuple[type[BaseException], ...]:
    return _e2b_exception_types(
        "RateLimitException",
        "TimeoutException",
    )


def _e2b_timeout_error_types() -> tuple[type[BaseException], ...]:
    return _e2b_exception_types("TimeoutException")


def _e2b_non_retryable_error_types() -> tuple[type[BaseException], ...]:
    return _e2b_exception_types(
        "AuthenticationException",
        "FileNotFoundException",
        "GitAuthException",
        "GitUpstreamException",
        "InvalidArgumentException",
        "NotEnoughSpaceException",
        "NotFoundException",
        "SandboxNotFoundException",
        "TemplateException",
    )


def _e2b_not_found_error_types() -> tuple[type[BaseException], ...]:
    return _e2b_exception_types("NotFoundException")


def _import_command_exit_exception() -> type[BaseException] | None:
    try:
        from e2b.sandbox.commands.command_handle import (
            CommandExitException,
        )
    except Exception:  # pragma: no cover - handled by fallbacks
        return None
    return cast(type[BaseException], CommandExitException)


def _retryable_persist_workspace_error_types() -> tuple[type[BaseException], ...]:
    return _e2b_timeout_error_types()


class E2BSandboxTimeouts(BaseModel):
    """Timeout configuration for E2B operations."""

    # E2B commands default to a 60s timeout when `timeout=None`. Sandbox semantics
    # for `timeout=None` are "no timeout", so we pass a large sentinel value instead.
    exec_timeout_unbounded_s: float = Field(default=24 * 60 * 60, ge=1)  # 24 hours

    # Keepalive / is_running should be quick; if it does not return promptly,
    # the sandbox is unhealthy.
    keepalive_s: float = Field(default=5, ge=1)

    # best-effort cleanup (e.g., removing temp tar files) should not block shutdown for long.
    cleanup_s: float = Field(default=30, ge=1)

    # fast, small ops like `mkdir -p` / `cat` / metadata-ish operations.
    fast_op_s: float = Field(default=10, ge=1)

    # uploading tar contents can take longer than fast ops.
    file_upload_s: float = Field(default=30, ge=1)

    # snapshot tar ops can be heavier on large workspaces.
    snapshot_tar_s: float = Field(default=60, ge=1)


class E2BSandboxClientOptions(BaseSandboxClientOptions):
    """Client options for the E2B sandbox."""

    type: Literal["e2b"] = "e2b"
    sandbox_type: E2BSandboxType | str
    template: str | None = None
    timeout: int | None = None
    metadata: dict[str, str] | None = None
    envs: dict[str, str] | None = None
    secure: bool = True
    allow_internet_access: bool = True
    timeouts: E2BSandboxTimeouts | dict[str, object] | None = None
    pause_on_exit: bool = False
    exposed_ports: tuple[int, ...] = ()
    workspace_persistence: WorkspacePersistenceMode = _WORKSPACE_PERSISTENCE_TAR
    on_timeout: E2BTimeoutAction = "pause"
    auto_resume: bool = True
    mcp: dict[str, dict[str, str]] | None = None

    def __init__(
        self,
        sandbox_type: E2BSandboxType | str,
        template: str | None = None,
        timeout: int | None = None,
        metadata: dict[str, str] | None = None,
        envs: dict[str, str] | None = None,
        secure: bool = True,
        allow_internet_access: bool = True,
        timeouts: E2BSandboxTimeouts | dict[str, object] | None = None,
        pause_on_exit: bool = False,
        exposed_ports: tuple[int, ...] = (),
        workspace_persistence: WorkspacePersistenceMode = _WORKSPACE_PERSISTENCE_TAR,
        on_timeout: E2BTimeoutAction = "pause",
        auto_resume: bool = True,
        mcp: dict[str, dict[str, str]] | None = None,
        *,
        type: Literal["e2b"] = "e2b",
    ) -> None:
        super().__init__(
            type=type,
            sandbox_type=sandbox_type,
            template=template,
            timeout=timeout,
            metadata=metadata,
            envs=envs,
            secure=secure,
            allow_internet_access=allow_internet_access,
            timeouts=timeouts,
            pause_on_exit=pause_on_exit,
            exposed_ports=exposed_ports,
            workspace_persistence=workspace_persistence,
            on_timeout=on_timeout,
            auto_resume=auto_resume,
            mcp=mcp,
        )


class E2BSandboxSessionState(SandboxSessionState):
    type: Literal["e2b"] = "e2b"
    sandbox_id: str
    sandbox_type: E2BSandboxType = Field(default=E2BSandboxType.E2B)
    template: str | None = None
    sandbox_timeout: int | None = None
    metadata: dict[str, str] | None = None
    base_envs: dict[str, str] = Field(default_factory=dict)
    secure: bool = True
    allow_internet_access: bool = True
    timeouts: E2BSandboxTimeouts = Field(default_factory=E2BSandboxTimeouts)
    pause_on_exit: bool = False
    workspace_persistence: WorkspacePersistenceMode = _WORKSPACE_PERSISTENCE_TAR
    on_timeout: E2BTimeoutAction = "pause"
    auto_resume: bool = True
    mcp: dict[str, dict[str, str]] | None = None


@dataclass
class _E2BPtyProcessEntry:
    handle: object
    tty: bool
    sandbox: object = field(repr=False)
    output_chunks: deque[bytes] = field(default_factory=deque)
    output_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    output_notify: asyncio.Event = field(default_factory=asyncio.Event)
    output_closed: asyncio.Event = field(default_factory=asyncio.Event)
    last_used: float = field(default_factory=time.monotonic)
    exit_code: int | None = None
    wait_task: asyncio.Task[None] | None = None


@dataclass(frozen=True)
class _E2BPtySize:
    rows: int
    cols: int


@dataclass(frozen=True)
class _CleanupTarget:
    owner: _E2BCloseLock
    requested_start: int
    restore_generation: int


_CleanupPhase = Literal["stop", "stop_finish", "shutdown"]
# Detached sinks inherit the source of a close, but cannot borrow its lock.
_cleanup_source: ContextVar[_E2BCloseLock | None] = ContextVar("e2b_cleanup_source", default=None)


class _E2BCloseLock(asyncio.Lock):
    """Serialize cleanup while allowing inline callbacks to share the current close."""

    owner: asyncio.Task[object] | None = None
    requested_start = 0
    restore_generation = 0

    def __init__(self, lifecycle_lock: asyncio.Lock, session_id: uuid.UUID) -> None:
        super().__init__()
        self._lifecycle_lock = lifecycle_lock
        self.restore_lock = asyncio.Lock()
        self.session_id = session_id
        self._reservations: dict[asyncio.Lock, object] = {}
        self._cleanup_steps: dict[object, _CleanupPhase] = {}

    def check_reentry(self, lock: asyncio.Lock | None = None) -> None:
        # Cleanup takes the lifecycle lock before the export lock. A callback holding
        # either reservation must never wait for cleanup or reverse this order.
        for held, identity in self._reservations.items():
            if (lock is None or held is lock) and identity in _inline_operations.get():
                raise RuntimeError(
                    "Cannot reenter the E2B session lifecycle from a start callback."
                )

    @asynccontextmanager
    async def reserve(self, lock: asyncio.Lock) -> AsyncIterator[None]:
        # A callback can outlive its operation, so give each reservation a fresh identity.
        async with lock:
            identity = object()
            self._reservations[lock] = identity
            token = _inline_operations.set((*_inline_operations.get(), identity))
            try:
                yield
            finally:
                _inline_operations.reset(token)
                del self._reservations[lock]

    def in_cleanup(self, operation: _CleanupPhase | None = None) -> bool:
        # An inline checkpoint can run inside a shutdown notification.
        return any(
            identity in _inline_operations.get() and (operation is None or operation == step)
            for identity, step in self._cleanup_steps.items()
        )

    def _inherited_close(self) -> bool:
        # Separate closes can target the same start and restore generation.
        return self.owner is not None and any(
            identity is self._owner_target for identity in _inline_operations.get()
        )

    def check_recursive_close(self, operation: Literal["aclose", "delete"]) -> None:
        if self.owns_close() or self._inherited_close():
            raise RuntimeError(f"Cannot make a recursive {operation}() call during E2B cleanup.")

    def check_shutdown(self) -> None:
        # Waiting here can deadlock the callback, and releasing now would skip persistence.
        if self.in_cleanup("stop"):
            raise RuntimeError(
                "Cannot shut down during E2B cleanup from a pre-stop hook or stop start callback."
            )

    def owns_close(self, *, shutdown: bool = False) -> bool:
        return self.owner is asyncio.current_task() or (shutdown and self.in_cleanup())

    async def target(self, *, shutdown: bool = False) -> _CleanupTarget:
        self.check_reentry()
        # Stop and shutdown inside aclose belong to the original close request.
        if self.owns_close(shutdown=shutdown):
            return self._owner_target
        requested_start = self.requested_start
        # Queue behind earlier direct restores only. Later replacements must remain free
        # to supersede this target during PTY cleanup or a pending provider pause.
        async with self.restore_lock:
            return _CleanupTarget(self, requested_start, self.restore_generation)

    async def acquire(self, target: _CleanupTarget | None = None) -> Literal[True]:
        if self._inherited_close():
            raise RuntimeError("Cannot wait for E2B cleanup from its own callback.")
        if target is None:
            target = await self.target()
        await super().acquire()
        try:
            # Let an earlier shutdown finish pausing before any pre-stop hook can wake it.
            async with self._lifecycle_lock:
                self.owner = asyncio.current_task()
                self._owner_target = target
                # Include pre-stop hooks and dependency cleanup without granting shutdown access.
                self._owner_token = _inline_operations.set((*_inline_operations.get(), target))
                self._source_token = _cleanup_source.set(self)
        except BaseException:
            super().release()
            raise
        return True

    @asynccontextmanager
    async def join(self, target: _CleanupTarget) -> AsyncIterator[None]:
        # Joining another close must not queue behind restores requested after this cleanup.
        await self.acquire(target)
        try:
            yield
        finally:
            self.release()

    def release(self) -> None:
        _cleanup_source.reset(self._source_token)
        del self._source_token
        _inline_operations.reset(self._owner_token)
        del self._owner_token
        self.owner = None
        super().release()

    @asynccontextmanager
    async def cleanup_scope(self, operation: Literal["stop", "shutdown"]) -> AsyncIterator[object]:
        async with self if not self.owns_close() else nullcontext():
            identity = object()
            self._cleanup_steps[identity] = operation
            token = _inline_operations.set((*_inline_operations.get(), identity))
            try:
                yield identity
            finally:
                _inline_operations.reset(token)
                del self._cleanup_steps[identity]

    def finish_stop(self, identity: object) -> None:
        self._cleanup_steps[identity] = "stop_finish"


class _E2BReleaseState(asyncio.Lock):
    """Keep release ownership and in-flight requests together across same-client reconnects."""

    def __init__(self) -> None:
        super().__init__()
        self.owner: E2BSandboxSession
        # Process IDs stay local to each handle, but all signals reach the same sandbox.
        self.pty_lifecycle_lock = asyncio.Lock()
        self.sessions: WeakSet[E2BSandboxSession] = WeakSet()
        self.pending_io: dict[
            asyncio.Future[_CleanupTarget | None], asyncio.Task[object] | None
        ] = {}

    def current_target(self) -> _CleanupTarget:
        lock = self.owner._close_lock
        return _CleanupTarget(lock, self.owner._entered_start, lock.restore_generation)

    def expire_workspace_requests(self, expired: set[asyncio.Task[None]]) -> None:
        for done, task in list(self.pending_io.items()):
            if task in expired:
                # The owner at expiry can differ from both the issuer and the closing wrapper.
                self.pending_io.pop(done)
                done.set_result(self.current_target())

    def invalidate_completed_pause(self) -> None:
        # An admitted request can wake the current owner even if a new request would be denied.
        owner = self.owner
        if owner._release_state is self and owner._release_action == "pause":
            owner._release_action = None


class E2BSandboxSession(BaseSandboxSession):
    """E2B-backed sandbox session implementation."""

    state: E2BSandboxSessionState
    _sandbox: _E2BSandboxAPI
    _workspace_root_ready: bool
    _skip_next_workspace_root_mkdir: bool
    _pty_lock: asyncio.Lock
    _pty_processes: dict[int, _E2BPtyProcessEntry]
    _reserved_pty_process_ids: set[int]

    def __init__(
        self,
        *,
        state: E2BSandboxSessionState,
        sandbox: object,
    ) -> None:
        self.state = state
        self._sandbox = _as_sandbox_api(sandbox)
        self._instrumentation: Instrumentation | None = None
        self._release_states: WeakValueDictionary[str, _E2BReleaseState] = WeakValueDictionary()
        self._release_state = _E2BReleaseState()
        self._release_state.owner = self
        self._lifecycle_lock = asyncio.Lock()
        self._close_lock = _E2BCloseLock(self._lifecycle_lock, state.session_id)
        self._aclose_lock = self._close_lock
        self._export_lock = asyncio.Lock()
        self._startup_task: asyncio.Task[object] | None = None
        self._entered_start = 0
        self._release_action: Literal["pause", "deleted_pause", "kill"] | None = None
        self._workspace_root_ready = state.workspace_root_ready
        self._skip_next_workspace_root_mkdir = False
        self._pty_lock = asyncio.Lock()
        self._pty_processes = {}
        self._reserved_pty_process_ids = set()

    @classmethod
    def from_state(
        cls,
        state: E2BSandboxSessionState,
        *,
        sandbox: object,
    ) -> E2BSandboxSession:
        return cls(state=state, sandbox=sandbox)

    @property
    def sandbox_id(self) -> str:
        return self.state.sandbox_id

    async def _resolve_exposed_port(self, port: int) -> ExposedPortEndpoint:
        try:
            host = _sandbox_get_host(self._sandbox, port)
        except Exception as e:
            raise ExposedPortUnavailableError(
                port=port,
                exposed_ports=self.state.exposed_ports,
                reason="backend_unavailable",
                context={"backend": "e2b", "detail": "get_host_failed"},
                cause=e,
            ) from e

        endpoint = _e2b_endpoint_from_host(host)
        if endpoint is None:
            raise ExposedPortUnavailableError(
                port=port,
                exposed_ports=self.state.exposed_ports,
                reason="backend_unavailable",
                context={"backend": "e2b", "detail": "invalid_host", "host": host},
            )
        return endpoint

    async def _validate_path_access(self, path: Path | str, *, for_write: bool = False) -> Path:
        return await self._validate_remote_path_access(path, for_write=for_write)

    def _current_runtime_helper_cache_key(self) -> object | None:
        return self.state.sandbox_id

    def _can_auto_resume(self) -> bool:
        return self.state.auto_resume and self.state.on_timeout == "pause"

    def _bind_release_owner(self) -> None:
        self._release_state.sessions.discard(self)
        self._release_state = self._release_states.setdefault(self.sandbox_id, _E2BReleaseState())
        self._release_state.sessions.add(self)
        self._release_state.owner = self

    def _in_sink_delivery(self) -> bool:
        return self._instrumentation is not None and self._instrumentation._in_sink_delivery()

    def _invalidate_pause(self) -> None:
        # A callback or application request can still hold the previous handle after reconnect.
        self._invalidate_local_pause()
        owner = self._release_state.owner
        if owner is not self and owner._release_state is self._release_state:
            owner._invalidate_local_pause()

    def _from_sibling_cleanup(self) -> bool:
        # Resume preserves the session ID. Independent sessions can share the same sinks.
        source = _cleanup_source.get()
        return (
            source is not None
            and source is not self._close_lock
            and source.session_id == self.state.session_id
        )

    def _invalidate_local_pause(self) -> None:
        if self._release_action in ("pause", "deleted_pause") and self._can_auto_resume():
            if self._in_sink_delivery() and self._release_action == "deleted_pause":
                raise RuntimeError("Cannot access a deleted E2B sandbox from an event sink.")
            # A retired handle cannot undo a successor's pause through hooks, sinks or dependencies.
            if self._from_sibling_cleanup():
                raise RuntimeError("Cannot wake another E2B session during cleanup.")
            self._release_action = None

    async def _workspace_io(
        self,
        operation: Callable[Concatenate[object, _IOParams], Awaitable[_IOResult]],
        /,
        *args: _IOParams.args,
        **kwargs: _IOParams.kwargs,
    ) -> _IOResult:
        # A request can wake the workspace even if a pause began after it was sent.
        sandbox = self._sandbox
        self._invalidate_pause()
        if not self.state.pause_on_exit or not self._can_auto_resume():
            return await operation(sandbox, *args, **kwargs)

        # Wait for the request itself, independently of the caller or observer's lifetime.
        done: asyncio.Future[_CleanupTarget | None] = asyncio.get_running_loop().create_future()
        state = self._release_state
        state.pending_io[done] = asyncio.current_task()
        try:
            result = await operation(sandbox, *args, **kwargs)
            if done.done():
                # A timed-out delivery must not continue even if the provider ignored cancellation.
                raise asyncio.CancelledError
            return result
        finally:
            target = done.result() if done.done() else None
            owner = state.owner
            # A successor can close while the old hook or sink still has a request in flight.
            if (
                owner._release_state is state
                and owner._release_action == "pause"
                and owner._from_sibling_cleanup()
            ):
                target = state.current_target()
            try:
                if target is not None:
                    # An earlier flush can cancel this delivery again while reconnect is pending.
                    await _settle_pty_cleanup(self._settle_late_request(state, target))
                else:
                    state.invalidate_completed_pause()
            finally:
                if not done.done():
                    state.pending_io.pop(done)
                    done.set_result(None)

    async def _settle_late_request(self, state: _E2BReleaseState, target: _CleanupTarget) -> None:
        while True:
            owner = state.owner
            async with owner._lifecycle_lock, state:
                if owner is not state.owner:
                    continue
                if owner._release_state is not state:
                    return
                # A successor can authorize its own cleanup by completing an explicit deletion.
                deleted = owner._release_action == "deleted_pause"
                if deleted or (owner._owns_target(target) and owner._release_action == "pause"):
                    await owner._release_sandbox(owner._sandbox, deleting=deleted)
                else:
                    # Let the successor's own delete retry a pause invalidated by this request.
                    state.invalidate_completed_pause()
                return

    async def _resolved_envs(self) -> dict[str, str]:
        manifest_envs = await self.state.manifest.environment.resolve()
        # Manifest envs take precedence over base envs supplied via client options.
        return {**self.state.base_envs, **manifest_envs}

    def _coerce_exec_timeout(self, timeout_s: float | None) -> float:
        if timeout_s is None:
            return float(self.state.timeouts.exec_timeout_unbounded_s)
        if timeout_s <= 0:
            # Sandbox timeout cannot be <= 0; use 1s and rely on caller semantics.
            return 1.0
        return float(timeout_s)

    async def _ensure_dir(self, path: Path, *, reason: str) -> None:
        """Create a directory using the E2B Files API."""
        if path.as_posix() == "/":
            return
        try:
            await self._workspace_io(
                _sandbox_make_dir,
                sandbox_path_str(path),
                request_timeout=self.state.timeouts.fast_op_s,
            )
        except Exception as e:  # pragma: no cover - exercised via unit tests with fakes
            raise WorkspaceArchiveWriteError(path=path, context={"reason": reason}, cause=e) from e

    async def _ensure_workspace_root(self) -> None:
        """Ensure the workspace root exists before materialization starts."""
        await self._ensure_dir(self._workspace_root_path(), reason="root_make_failed")

    async def _prepare_workspace_root_for_exec(self) -> None:
        """Create the workspace root through the command API before using it as `cwd`."""
        root = self._workspace_root_path().as_posix()
        envs = await self._resolved_envs()
        result = await self._workspace_io(
            _sandbox_run_command,
            f"mkdir -p -- {shlex.quote(root)}",
            timeout=self.state.timeouts.fast_op_s,
            cwd="/",
            envs=envs,
        )
        exit_code = int(getattr(result, "exit_code", 0) or 0)
        if exit_code != 0:
            raise WorkspaceStartError(
                path=self._workspace_root_path(),
                context={
                    "reason": "workspace_root_nonzero_exit",
                    "exit_code": exit_code,
                    "stderr": str(getattr(result, "stderr", "") or ""),
                },
            )
        self._workspace_root_ready = True

    async def _workspace_root_exists(self) -> bool:
        result = await self._exec_internal(
            "test",
            "-d",
            sandbox_path_str(self._workspace_root_path()),
            timeout=self.state.timeouts.fast_op_s,
        )
        return result.ok()

    def _mark_workspace_root_ready_from_probe(self) -> None:
        super()._mark_workspace_root_ready_from_probe()
        self._workspace_root_ready = True

    @asynccontextmanager
    async def _start_request(self) -> AsyncIterator[int]:
        self._close_lock.check_reentry()
        # Preserve request order, but only supersede cleanup when startup actually enters.
        self._close_lock.requested_start += 1
        request = self._close_lock.requested_start
        async with self._close_lock.reserve(self._lifecycle_lock):
            yield request

    async def start(self) -> None:
        async with self._start_request() as request:
            await self._start_locked(request)

    async def _start_locked(self, request: int) -> None:
        self._entered_start = request
        # Workspace setup can auto-resume a paused handle, even if startup later fails.
        self._release_action = None
        self._startup_task = asyncio.current_task()
        try:
            await super().start()
        finally:
            self._startup_task = None

    async def _prepare_backend_workspace(self) -> None:
        try:
            preserved = self._workspace_state_preserved_on_start()
            if not preserved and not await self._workspace_root_exists():
                # The Files API can create roots that the sandbox command user cannot create.
                await self._ensure_workspace_root()
            if not preserved or not self._workspace_root_ready:
                await self._prepare_workspace_root_for_exec()
                # The manifest applier always creates its root first. The command above has
                # already done that, so let that one startup-only mkdir avoid the Files API.
                self._skip_next_workspace_root_mkdir = True
        except WorkspaceStartError:
            raise
        except Exception as e:
            raise WorkspaceStartError(path=self._workspace_root_path(), cause=e) from e

    async def _after_start(self) -> None:
        # Native E2B snapshot hydration can replace the sandbox and sandbox id; reinstall runtime
        # helpers only when the helper cache now points at a different backend.
        if self._runtime_helper_cache_key != self._current_runtime_helper_cache_key():
            await self._ensure_runtime_helpers()

    async def _after_start_failed(self) -> None:
        self._skip_next_workspace_root_mkdir = False

    def _owns_target(self, target: _CleanupTarget) -> bool:
        # Reconnected sessions have independent start and restore counters.
        # Follow earlier startup work through native restoration, even if setup then fails.
        return (
            self._close_lock is target.owner
            and self._entered_start <= target.requested_start
            and self._close_lock.restore_generation == target.restore_generation
        )

    async def aclose(self) -> None:
        self._close_lock.check_recursive_close("aclose")
        await super().aclose()

    async def run_pre_stop_hooks(self) -> None:
        async with self._close_lock.cleanup_scope("stop"):
            await super().run_pre_stop_hooks()

    async def stop(self) -> None:
        # Repeating snapshot commands after a successful pause can wake the sandbox again.
        target = await self._close_lock.target()
        async with self._lifecycle_lock:
            # Each handle must still stop its own PTYs after a reconnect.
            if self._can_stop(target):
                self._stop_target = target
                await super().stop()

    def _can_stop(self, target: _CleanupTarget) -> bool:
        return self._owns_target(target) and self._release_action is None

    async def _persist_snapshot(self) -> None:
        # A restore or reconnect can transfer the workspace while stop waits for PTY termination.
        if self._release_state.owner is self and self._can_stop(self._stop_target):
            await super()._persist_snapshot()

    async def shutdown(self) -> None:
        self._close_lock.check_shutdown()
        await self._shutdown(deleting=False)

    def _pending_workspace_writes(self) -> list[asyncio.Task[None]]:
        if (
            self._instrumentation is None
            or not self.state.pause_on_exit
            or not self._can_auto_resume()
        ):
            return []
        return self._instrumentation._pending_workspace_writes(
            self.state.session_id, active_requests=set(self._release_state.pending_io.values())
        )

    def _cancel_workspace_writes(self, writes: list[asyncio.Task[None]]) -> None:
        if self._instrumentation is None:
            return
        self._instrumentation._cancel_workspace_writes(writes)
        # A reconnect or replacement can share a session ID with the original delivery.
        # Remove expired requests from the deletion barrier of the sandbox they contacted.
        expired = set(writes)
        for state in self._release_states.values():
            state.expire_workspace_requests(expired)

    @redact_mount_error_data
    async def _shutdown(self, *, deleting: bool) -> None:
        close_lock = self._close_lock
        target = await close_lock.target(shutdown=not deleting)
        deadline: float | None = None
        while True:
            owns_close = close_lock.owns_close(shutdown=not deleting)
            active_close = close_lock if close_lock.locked() and not owns_close else None
            async with (
                active_close.join(target) if active_close else nullcontext(),
                self._lifecycle_lock,
                self._export_lock,
                self._release_state.pty_lifecycle_lock,
            ):
                if not self._owns_target(target):
                    return
                if self._release_action is None:
                    await self._drain_pty_processes(releasing=True)
                # A reconnect can replace the owner or allow new workspace requests to start.
                async with self._release_scope(target) as current:
                    if not current:
                        return
                    pending: list[asyncio.Task[None] | asyncio.Future[_CleanupTarget | None]] = []
                    timeout: float | None = None
                    writes = self._pending_workspace_writes()
                    if writes:
                        now = asyncio.get_running_loop().time()
                        if deadline is None:
                            deadline = now + self.state.timeouts.cleanup_s
                        if now < deadline:
                            pending.extend(writes)
                            timeout = deadline - now
                        else:
                            self._cancel_workspace_writes(writes)
                    if deleting and not pending:
                        pending.extend(self._release_state.pending_io)
                    if not pending:
                        if self._release_action is not None:
                            if deleting and self._release_action == "pause":
                                self._release_action = "deleted_pause"
                            return
                        released = await self._release_sandbox(self._sandbox, deleting=deleting)
                        # Application traffic can wake the sandbox before the pause response.
                        # Recheck pending requests only after a successful, invalidated release.
                        if deleting and released and self._release_action is None:
                            continue
                        return
            # Wait outside the locks without propagating cancellation to the sink.
            await asyncio.wait(pending, timeout=timeout)

    @asynccontextmanager
    async def _release_scope(self, target: _CleanupTarget) -> AsyncIterator[bool]:
        # Keep ownership checks and the release decision together across reconnects and retries.
        state = self._release_state
        async with state:
            yield self._owns_target(target) and state.owner is self

    async def _release_sandbox(self, sandbox: _E2BSandboxAPI, *, deleting: bool) -> bool:
        sandbox_id = self.state.sandbox_id
        pause_on_exit = self.state.pause_on_exit
        # A provider exception during cleanup can chain an active model failure.
        warn = (
            log_model_and_tool_action_warning
            if sys.exc_info()[0] is not None
            else log_tool_action_warning
        )

        def diagnostic_extra() -> dict[str, object]:
            return {
                "sandbox_id": sandbox_id,
                "pause_on_exit": pause_on_exit,
            }

        if pause_on_exit:
            # The lifecycle lock excludes other releases. Let I/O invalidate this pause even
            # if the provider has suspended the sandbox but has not yet replied.
            self._release_action = "deleted_pause" if deleting else "pause"
            paused = False
            try:
                await _sandbox_pause(sandbox)
                paused = True
                return True
            except Exception as e:
                warn(
                    logger,
                    "Failed to pause E2B sandbox on shutdown; falling back to kill.",
                    e,
                    diagnostic_extra=diagnostic_extra,
                )
            finally:
                # An interrupted pause must remain retryable without triggering fallback kill.
                if not paused:
                    self._release_action = None

        try:
            await _sandbox_kill(sandbox)
        except Exception as e:
            warn(
                logger,
                "Failed to kill E2B sandbox after pause fallback failure."
                if pause_on_exit
                else "Failed to kill E2B sandbox on shutdown.",
                e,
                diagnostic_extra=diagnostic_extra,
            )
            return False
        # A late provider response cannot settle a deletion of a replacement sandbox.
        if sandbox is self._sandbox:
            self._release_action = "kill"
        return True

    async def _exec_internal(
        self,
        *command: str | Path,
        timeout: float | None = None,
    ) -> ExecResult:
        command_list = [str(c) for c in command]
        envs = await self._resolved_envs()
        cwd = self.state.manifest.root if self._workspace_root_ready else None
        user: str | None = None
        if command_list and command_list[0] == "sudo" and len(command_list) >= 4:
            # Handle the `sudo -u <user> -- ...` prefix introduced by SandboxSession.exec.
            if command_list[1] == "-u" and command_list[3] == "--":
                user = command_list[2]
                command_list = command_list[4:]

        cmd_str = shlex.join(command_list)
        exec_timeout = self._coerce_exec_timeout(timeout)

        timeout_error_types = _e2b_timeout_error_types()
        command_exit_exc = _import_command_exit_exception()

        try:
            result = await self._workspace_io(
                _sandbox_run_command,
                cmd_str,
                timeout=exec_timeout,
                cwd=cwd,
                envs=envs,
                user=user,
            )
            return ExecResult(
                stdout=str(getattr(result, "stdout", "") or "").encode("utf-8", errors="replace"),
                stderr=str(getattr(result, "stderr", "") or "").encode("utf-8", errors="replace"),
                exit_code=int(getattr(result, "exit_code", 0) or 0),
            )
        except Exception as e:  # pragma: no cover - exercised via unit tests with fakes
            if command_exit_exc is not None and isinstance(e, command_exit_exc):
                exit_code = int(getattr(e, "exit_code", 1) or 1)
                stdout = str(getattr(e, "stdout", "") or "")
                stderr = str(getattr(e, "stderr", "") or "")
                return ExecResult(
                    stdout=stdout.encode("utf-8", errors="replace"),
                    stderr=stderr.encode("utf-8", errors="replace"),
                    exit_code=exit_code,
                )

            _raise_e2b_exec_error(
                e,
                command=command,
                timeout=timeout,
                timeout_error_types=timeout_error_types,
            )

    def supports_pty(self) -> bool:
        return True

    @asynccontextmanager
    async def _pty_scope(self) -> AsyncIterator[None]:
        # A native restore can change the provider while this operation waits for a drain.
        while True:
            state = self._release_state
            async with state.pty_lifecycle_lock:
                if self._release_state is state:
                    yield
                    return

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
        # Manifest entries can launch processes while start holds the lifecycle lock.
        # Wait for registration before shutdown, but collect output independently.
        async with self._pty_scope():
            process_id, entry = await self._start_pty_process(
                *command, timeout=timeout, shell=shell, user=user, tty=tty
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

    async def _start_pty_process(
        self,
        *command: str | Path,
        timeout: float | None,
        shell: bool | list[str],
        user: str | User | None,
        tty: bool,
    ) -> tuple[int, _E2BPtyProcessEntry]:
        sandbox = self._sandbox

        def check_provider() -> None:
            if self._sandbox is not sandbox:
                raise ExecTransportError(
                    command=command, message="Sandbox replaced during PTY launch."
                )

        sanitized_command = self._prepare_exec_command(*command, shell=shell, user=user)
        command_text = shlex.join(str(part) for part in sanitized_command)
        envs = await self._resolved_envs()
        cwd = self.state.manifest.root if self._workspace_root_ready else None
        exec_timeout = self._coerce_exec_timeout(timeout)
        timeout_error_types = _e2b_timeout_error_types()

        entry = _E2BPtyProcessEntry(handle=None, tty=tty, sandbox=sandbox)

        async def _append_output(payload: bytes | bytearray | str | object) -> None:
            if isinstance(payload, bytes):
                chunk = payload
            elif isinstance(payload, bytearray):
                chunk = bytes(payload)
            elif isinstance(payload, str):
                chunk = payload.encode("utf-8", errors="replace")
            else:
                chunk = str(payload).encode("utf-8", errors="replace")

            async with entry.output_lock:
                entry.output_chunks.append(chunk)
            entry.output_notify.set()

        registered = False
        pruned_entry: _E2BPtyProcessEntry | None = None
        process_id = 0
        process_count = 0
        try:
            # PTY registration already excludes shutdown until the handle is published.
            check_provider()
            self._invalidate_pause()
            if tty:
                handle = await sandbox.pty.create(
                    size=_E2BPtySize(rows=24, cols=80),
                    cwd=cwd,
                    envs=envs,
                    timeout=exec_timeout,
                    on_data=_append_output,
                )
                entry.handle = handle
                check_provider()
                await sandbox.pty.send_stdin(
                    cast(Any, handle).pid,
                    f"{command_text}\n".encode(),
                    request_timeout=self.state.timeouts.fast_op_s,
                )
            else:
                handle = await sandbox.commands.run(
                    command_text,
                    background=True,
                    cwd=cwd,
                    envs=envs,
                    timeout=exec_timeout,
                    stdin=False,
                    on_stdout=_append_output,
                    on_stderr=_append_output,
                )
                entry.handle = handle
            entry.wait_task = asyncio.create_task(self._run_pty_waiter(entry))
            async with self._pty_lock:
                check_provider()
                process_id = allocate_pty_process_id(self._reserved_pty_process_ids)
                self._reserved_pty_process_ids.add(process_id)
                pruned_entry = self._prune_pty_processes_if_needed()
                self._pty_processes[process_id] = entry
                process_count = len(self._pty_processes)
                registered = True
        except asyncio.CancelledError as cancellation:
            if not registered and entry.handle is not None:
                await _settle_pty_cleanup(
                    self._terminate_pty_entry(entry), initial_cancellation=cancellation
                )
            raise
        except Exception as e:
            if not registered and entry.handle is not None:
                await _settle_pty_cleanup(self._terminate_pty_entry(entry))
            if isinstance(e, ExecTransportError):
                raise
            _raise_e2b_exec_error(
                e,
                command=command,
                timeout=timeout,
                timeout_error_types=timeout_error_types,
            )

        if pruned_entry is not None:
            await _settle_pty_cleanup(self._terminate_pty_entry(pruned_entry))

        if process_count >= PTY_PROCESSES_WARNING:
            logger.warning(
                "PTY process count reached warning threshold: %s active sessions",
                process_count,
            )

        return process_id, entry

    async def pty_write_stdin(
        self,
        *,
        session_id: int,
        chars: str,
        yield_time_s: float | None = None,
        max_output_tokens: int | None = None,
    ) -> PtyExecUpdate:
        # Protect the handle through input delivery, without delaying cleanup for output.
        async with self._pty_scope():
            async with self._pty_lock:
                entry = self._resolve_pty_session_entry(
                    pty_processes=self._pty_processes,
                    session_id=session_id,
                )

            if chars:
                if not entry.tty:
                    raise RuntimeError("stdin is not available for this process")
                sandbox = self._sandbox
                if entry.sandbox is not sandbox:
                    raise PtySessionNotFoundError(session_id=session_id)
                await sandbox.pty.send_stdin(
                    cast(Any, entry.handle).pid,
                    chars.encode("utf-8"),
                    request_timeout=self.state.timeouts.fast_op_s,
                )
        if chars:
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
        # Keep shutdown behind a detached batch until all its waiters have settled.
        async with self._pty_scope():
            await self._drain_pty_processes()

    async def _drain_pty_processes(self, *, releasing: bool = False) -> None:
        # Drain older handles before pausing so a later close cannot wake the sandbox.
        state = self._release_state
        sessions = [self]
        if releasing and state.owner is self:
            sessions.extend(other for other in state.sessions if other is not self)
        entries: list[_E2BPtyProcessEntry] = []
        for session in sessions:
            async with session._pty_lock:
                entries.extend(session._pty_processes.values())
                session._pty_processes.clear()
                session._reserved_pty_process_ids.clear()

        async def terminate_entries() -> None:
            for entry in entries:
                await self._terminate_pty_entry(entry)

        if entries:
            # Finish the detached batch before propagating cancellation to the caller.
            await _settle_pty_cleanup(terminate_entries())

    async def _read_for_availability(
        self, path: Path, *, user: str | User | None = None
    ) -> io.IOBase:
        # Keep explicit-user checks and customized ordinary reads on their original route.
        if user is not None or self.read != E2BSandboxSession.read.__get__(self):
            return await super()._read_for_availability(path, user=user)
        return io.BytesIO(await self.read_bounded(path, max_bytes=1))

    async def _read_bounded(self, path: Path, *, max_bytes: int) -> bytes:
        workspace_path = await self._validate_path_access(path)
        try:
            return await self._workspace_io(
                _sandbox_read_bounded, sandbox_path_str(workspace_path), max_bytes=max_bytes
            )
        except _e2b_not_found_error_types():
            raise WorkspaceReadNotFoundError(path=path) from None
        except Exception as error:
            retryable, _ = _e2b_provider_retryability(error)
            raise WorkspaceArchiveReadError(path=path, retryable=retryable) from None

    async def read(self, path: Path, *, user: str | User | None = None) -> io.IOBase:
        if user is not None:
            await self._check_read_with_exec(path, user=user)

        workspace_path = await self._validate_path_access(path)

        not_found_error_types = _e2b_not_found_error_types()

        try:
            content = await self._workspace_io(
                _sandbox_read_file, sandbox_path_str(workspace_path), format="bytes"
            )
            if isinstance(content, bytes | bytearray):
                data = bytes(content)
            elif isinstance(content, str):
                data = content.encode("utf-8", errors="replace")
            else:
                data = str(content).encode("utf-8", errors="replace")
            return io.BytesIO(data)
        except Exception as e:  # pragma: no cover - exercised via unit tests with fakes
            if not_found_error_types and isinstance(e, not_found_error_types):
                raise WorkspaceReadNotFoundError(path=path, cause=e) from e
            raise WorkspaceArchiveReadError(path=path, cause=e) from e

    async def _write_with_execute_bits(
        self,
        path: Path,
        data: io.IOBase,
        *,
        execute_bits: int,
        checksum: str,
        user: str | User | None = None,
    ) -> None:
        path = await self._validate_path_access(path, for_write=True)
        # Older E2B templates can receive stdin but cannot explicitly close it.
        payload = data.read()
        command = shlex.join(
            frame_stdin_command(_executable_command(path, execute_bits), len(payload))
        )
        timeout = self.state.timeouts.file_upload_s

        async def install(sandbox: object) -> int:
            handle = cast(
                Any,
                await _as_sandbox_api(sandbox).commands.run(
                    command,
                    user=user.name if isinstance(user, User) else user,
                    background=True,
                    stdin=True,
                    timeout=timeout,
                ),
            )
            try:
                chunk_size = 64 * 1024
                for start in range(0, len(payload), chunk_size):
                    await handle.send_stdin(payload[start : start + chunk_size])
                try:
                    result = await handle.wait()
                except Exception as exc:
                    command_exit = _import_command_exit_exception()
                    if command_exit is not None and isinstance(exc, command_exit):
                        return int(getattr(exc, "exit_code", 1) or 1)
                    raise
                return int(result.exit_code)
            except BaseException:
                if handle.exit_code is None:
                    with suppress(Exception):
                        await handle.kill()
                raise

        await _wait_for_executable_write(
            path, asyncio.wait_for(self._workspace_io(install), timeout=timeout)
        )

    async def write(
        self,
        path: Path,
        data: io.IOBase,
        *,
        user: str | User | None = None,
    ) -> None:
        if user is not None:
            await self._check_write_with_exec(path, user=user)

        payload = data.read()
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        if not isinstance(payload, bytes | bytearray):
            raise WorkspaceWriteTypeError(path=path, actual_type=type(payload).__name__)

        workspace_path = await self._validate_path_access(path, for_write=True)

        try:
            await self._workspace_io(
                _sandbox_write_file,
                sandbox_path_str(workspace_path),
                bytes(payload),
                request_timeout=self.state.timeouts.file_upload_s,
            )
        except Exception as e:  # pragma: no cover - exercised via unit tests with fakes
            raise WorkspaceArchiveWriteError(path=workspace_path, cause=e) from e

    async def running(self) -> bool:
        if not self._workspace_root_ready:
            return False
        try:
            return bool(
                await self._workspace_io(
                    _sandbox_is_running,
                    request_timeout=self.state.timeouts.keepalive_s,
                )
            )
        except Exception:
            return False

    async def mkdir(
        self,
        path: Path | str,
        *,
        parents: bool = False,
        user: str | User | None = None,
    ) -> None:
        workspace_root = self._workspace_root_path()
        if user is None and self.normalize_path(path, for_write=True) == workspace_root:
            if self._skip_next_workspace_root_mkdir:
                self._skip_next_workspace_root_mkdir = False
                return
            # Keep the public root mkdir usable when the remote root disappeared. Remote path
            # validation cannot run then because its helper command uses the workspace as `cwd`.
            await self._ensure_dir(workspace_root, reason="mkdir_failed")
            return

        if user is not None:
            path = await self._check_mkdir_with_exec(path, parents=parents, user=user)
        else:
            path = await self._validate_path_access(path, for_write=True)

        if user is None and not parents:
            parent = sandbox_path_str(path.parent)
            test = await self.exec("test", "-d", parent, shell=False)
            if not test.ok():
                raise ExecNonZeroError(test, command=("test", "-d", parent))
        await self._ensure_dir(path, reason="mkdir_failed")

    async def _collect_pty_output(
        self,
        *,
        entry: _E2BPtyProcessEntry,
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

    async def _run_pty_waiter(self, entry: _E2BPtyProcessEntry) -> None:
        try:
            result = await cast(Any, entry.handle).wait()
            entry.exit_code = int(result.exit_code)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            # E2B raises CommandExitException, which carries the exit code, when a
            # command exits nonzero.
            value = getattr(e, "exit_code", None)
            if value is not None:
                try:
                    entry.exit_code = int(value)
                except (TypeError, ValueError):
                    pass
        if entry.exit_code is not None:
            # E2B delivers output through async callbacks that append under this lock.
            # Wait behind callbacks already appending terminal bytes before publishing
            # the close signal that authorizes collector settlement and PTY removal.
            async with entry.output_lock:
                pass
            entry.output_closed.set()
            entry.output_notify.set()

    async def _finalize_pty_update(
        self,
        *,
        process_id: int,
        entry: _E2BPtyProcessEntry,
        output: bytes,
        original_token_count: int | None,
        output_closed: bool,
    ) -> PtyExecUpdate:
        exit_code = self._entry_exit_code(entry) if output_closed else None
        # Output collection can outlive a restore, cleanup, or reuse of the same ID.
        async with self._pty_lock:
            registered = self._pty_processes.get(process_id) is entry
            live = registered and entry.sandbox is self._sandbox and exit_code is None
            if registered and exit_code is not None:
                del self._pty_processes[process_id]
                self._reserved_pty_process_ids.discard(process_id)

        if registered and exit_code is not None:
            await self._terminate_pty_entry(entry)

        return PtyExecUpdate(
            process_id=process_id if live else None,
            output=output,
            exit_code=exit_code,
            original_token_count=original_token_count,
        )

    def _prune_pty_processes_if_needed(self) -> _E2BPtyProcessEntry | None:
        if len(self._pty_processes) < PTY_PROCESSES_MAX:
            return None

        meta: list[tuple[int, float, bool]] = [
            (process_id, entry.last_used, entry.output_closed.is_set())
            for process_id, entry in self._pty_processes.items()
        ]
        process_id = process_id_to_prune_from_meta(meta)
        if process_id is None:
            return None

        self._reserved_pty_process_ids.discard(process_id)
        return self._pty_processes.pop(process_id, None)

    def _entry_exit_code(self, entry: _E2BPtyProcessEntry) -> int | None:
        value = getattr(entry.handle, "exit_code", None)
        if value is None:
            value = entry.exit_code
        if value is None:
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    async def _terminate_pty_entry(self, entry: _E2BPtyProcessEntry) -> None:
        # An exit code can arrive before the provider finishes streaming output.
        wait_task = entry.wait_task

        kill = getattr(entry.handle, "kill", None)
        if self._entry_exit_code(entry) is None and callable(kill):
            try:
                await kill()
            except Exception:
                pass

        if wait_task is not None:
            if not wait_task.done():
                wait_task.cancel()
            await asyncio.gather(wait_task, return_exceptions=True)

        # E2B starts its own stream reader before the first stdin write or SDK waiter.
        disconnect = getattr(entry.handle, "disconnect", None)
        if callable(disconnect):
            # A stream cleanup error must not mask the original failure or expose provider data.
            with suppress(Exception):
                await disconnect()

    async def _restore_snapshot_into_workspace_on_resume(self) -> None:
        if self._mount_relpaths_within_workspace():
            # Validate older archives before clearing any live workspace contents.
            async with snapshot_lifecycle.workspace_archive_on_resume(
                self, clear_workspace=False
            ) as archive:
                await self._hydrate_workspace(archive, clear_before_extract=True)
            return
        await super()._restore_snapshot_into_workspace_on_resume()

    async def _reapply_ephemeral_manifest_on_resume(self) -> None:
        await reapply_after_tar_resume(self)

    def _tar_exclude_args(self) -> list[str]:
        return workspace_tar_exclude_args(self)

    @retry_async(
        retry_if=lambda exc, self, tar_cmd: (
            exception_chain_contains_type(exc, _retryable_persist_workspace_error_types())
            or exception_chain_has_status_code(exc, TRANSIENT_HTTP_STATUS_CODES)
        )
    )
    async def _run_persist_workspace_command(self, tar_cmd: str) -> str:
        error_root = posix_path_for_error(self._workspace_root_path())
        try:
            envs = await self._resolved_envs()
            result = await self._workspace_io(
                _sandbox_run_command,
                tar_cmd,
                timeout=self.state.timeouts.snapshot_tar_s,
                cwd="/",
                envs=envs,
            )
            exit_code = int(getattr(result, "exit_code", 0) or 0)
            if exit_code != 0:
                raise WorkspaceArchiveReadError(
                    path=error_root,
                    context={
                        "reason": "snapshot_nonzero_exit",
                        "exit_code": exit_code,
                        "stderr": str(getattr(result, "stderr", "") or ""),
                    },
                    retryable=False,
                )
            return str(getattr(result, "stdout", "") or "")
        except WorkspaceArchiveReadError:
            raise
        except Exception as e:  # pragma: no cover - exercised via unit tests with fakes
            retryable, reason = _e2b_provider_retryability(e)
            context: dict[str, object] = {"backend": "e2b"}
            if reason is not None:
                context["reason"] = reason
            raise WorkspaceArchiveReadError(
                path=error_root,
                context=context,
                cause=e,
                retryable=retryable,
            ) from e

    @asynccontextmanager
    async def _export_request(self) -> AsyncIterator[None]:
        # A startup callback may export the workspace in the normal lock order.
        self._close_lock.check_reentry(self._export_lock)
        async with self._close_lock.reserve(self._export_lock):
            yield

    async def persist_workspace(self) -> io.IOBase:
        async with self._export_request():
            return await self._persist_workspace_locked()

    async def _persist_workspace_locked(self) -> io.IOBase:
        if self.state.workspace_persistence == _WORKSPACE_PERSISTENCE_SNAPSHOT:
            return await self._persist_workspace_via_snapshot()
        return await self._persist_workspace_via_tar()

    async def _persist_workspace_via_snapshot(self) -> io.IOBase:
        """
        Persist with E2B's native sandbox snapshot API.

        Fall back to tar when there are plain non-mount skip paths, because native snapshots
        capture the whole sandbox and the E2B API does not provide path-level excludes.
        """

        root = self._workspace_root_path()
        error_root = posix_path_for_error(root)
        if not hasattr(self._sandbox, "create_snapshot"):
            return await self._persist_workspace_via_tar()
        if self._native_snapshot_requires_tar_fallback():
            return await self._persist_workspace_via_tar()

        skip = self._persist_workspace_skip_relpaths()
        mount_targets = self.state.manifest.ephemeral_mount_targets()
        # Native snapshots cannot exclude paths without detaching the volumes.
        if any(not mount.ephemeral for mount, _ in mount_targets):
            return await self._persist_workspace_via_tar()
        mount_skip_rel_paths: set[Path] = set()
        for _mount_entry, mount_path in mount_targets:
            try:
                mount_skip_rel_paths.add(mount_path.relative_to(root))
            except ValueError:
                continue
        if skip - mount_skip_rel_paths:
            return await self._persist_workspace_via_tar()

        unmounted_mounts: list[tuple[Mount, Path]] = []
        unmount_error: WorkspaceArchiveReadError | None = None
        for mount_entry, mount_path in mount_targets:
            try:
                await mount_entry.mount_strategy.teardown_for_snapshot(
                    mount_entry, self, mount_path
                )
            except Exception as e:
                unmount_error = WorkspaceArchiveReadError(path=error_root, cause=e)
                break
            unmounted_mounts.append((mount_entry, mount_path))

        snapshot_error: WorkspaceArchiveReadError | None = None
        snapshot_id: str | None = None
        if unmount_error is None:
            try:
                snap = await asyncio.wait_for(
                    _sandbox_create_snapshot(self._sandbox),
                    timeout=self.state.timeouts.snapshot_tar_s,
                )
                snapshot_id = getattr(snap, "snapshot_id", None)
                if not isinstance(snapshot_id, str) or not snapshot_id:
                    raise WorkspaceArchiveReadError(
                        path=error_root,
                        context={
                            "reason": "native_snapshot_unexpected_return",
                            "type": type(snap).__name__,
                        },
                    )
            except WorkspaceArchiveReadError as e:
                snapshot_error = e
            except Exception as e:
                snapshot_error = WorkspaceArchiveReadError(
                    path=error_root, context={"reason": "native_snapshot_failed"}, cause=e
                )

        remount_error: WorkspaceArchiveReadError | None = None
        for mount_entry, mount_path in reversed(unmounted_mounts):
            try:
                await mount_entry.mount_strategy.restore_after_snapshot(
                    mount_entry, self, mount_path
                )
            except Exception as e:
                current_error = WorkspaceArchiveReadError(path=error_root, cause=e)
                if remount_error is None:
                    remount_error = current_error
                else:
                    additional_remount_errors = remount_error.context.setdefault(
                        "additional_remount_errors", []
                    )
                    assert isinstance(additional_remount_errors, list)
                    additional_remount_errors.append(
                        {
                            "message": current_error.message,
                            "cause_type": type(e).__name__,
                            "cause": str(e),
                        }
                    )

        if remount_error is not None:
            if snapshot_error is not None:
                remount_error.context["snapshot_error_before_remount_corruption"] = {
                    "message": snapshot_error.message
                }
            raise remount_error
        if unmount_error is not None:
            raise unmount_error
        if snapshot_error is not None:
            raise snapshot_error

        assert snapshot_id is not None
        return io.BytesIO(_encode_e2b_snapshot_ref(snapshot_id=snapshot_id))

    async def _persist_workspace_via_tar(self) -> io.IOBase:
        def _error_context_summary(error: WorkspaceArchiveReadError) -> dict[str, str]:
            summary = {"message": error.message}
            if error.cause is not None:
                summary["cause_type"] = type(error.cause).__name__
                summary["cause"] = str(error.cause)
            return summary

        root = self._workspace_root_path()
        error_root = posix_path_for_error(root)
        excludes = " ".join(self._tar_exclude_args())
        tar_cmd = f"tar {excludes} -C {shlex.quote(root.as_posix())} -cf - . | base64 -w0"
        unmounted_mounts: list[tuple[Mount, Path]] = []
        unmount_error: WorkspaceArchiveReadError | None = None
        for mount_entry, mount_path in tar_mounts_to_detach(self.state.manifest):
            try:
                await mount_entry.mount_strategy.teardown_for_snapshot(
                    mount_entry, self, mount_path
                )
            except Exception as e:
                unmount_error = WorkspaceArchiveReadError(path=error_root, cause=e)
                break
            unmounted_mounts.append((mount_entry, mount_path))

        snapshot_error: WorkspaceArchiveReadError | None = None
        raw: bytes | None = None
        if unmount_error is None:
            try:
                encoded = await self._run_persist_workspace_command(tar_cmd)
                try:
                    raw = base64.b64decode(encoded.encode("utf-8"), validate=True)
                except (binascii.Error, ValueError) as e:
                    raise WorkspaceArchiveReadError(
                        path=error_root,
                        context={"reason": "snapshot_invalid_base64"},
                        cause=e,
                    ) from e
            except WorkspaceArchiveReadError as e:
                snapshot_error = e

        remount_error: WorkspaceArchiveReadError | None = None
        for mount_entry, mount_path in reversed(unmounted_mounts):
            try:
                await mount_entry.mount_strategy.restore_after_snapshot(
                    mount_entry, self, mount_path
                )
            except Exception as e:
                current_error = WorkspaceArchiveReadError(path=error_root, cause=e)
                if remount_error is None:
                    remount_error = current_error
                    if unmount_error is not None:
                        remount_error.context["earlier_unmount_error"] = _error_context_summary(
                            unmount_error
                        )
                else:
                    additional_remount_errors = remount_error.context.setdefault(
                        "additional_remount_errors", []
                    )
                    assert isinstance(additional_remount_errors, list)
                    additional_remount_errors.append(_error_context_summary(current_error))

        if remount_error is not None:
            if snapshot_error is not None:
                remount_error.context["snapshot_error_before_remount_corruption"] = (
                    _error_context_summary(snapshot_error)
                )
            raise remount_error
        if unmount_error is not None:
            raise unmount_error
        if snapshot_error is not None:
            raise snapshot_error

        assert raw is not None
        return io.BytesIO(raw)

    @asynccontextmanager
    async def _restore_request(self) -> AsyncIterator[None]:
        lock = self._close_lock
        # Restore callbacks can export, so an export callback must not wait for a restore.
        lock.check_reentry(lock.restore_lock)
        lock.check_reentry(self._export_lock)
        async with lock.reserve(lock.restore_lock):
            yield

    async def hydrate_workspace(self, data: io.IOBase) -> None:
        if asyncio.current_task() is self._startup_task:
            # Startup already owns its target through the lifecycle reservation.
            await self._hydrate_workspace(data, clear_before_extract=False)
            return
        async with self._restore_request():
            await self._hydrate_workspace(data, clear_before_extract=False)

    async def _hydrate_workspace(self, data: io.IOBase, *, clear_before_extract: bool) -> None:
        root = self._workspace_root_path()
        error_root = posix_path_for_error(root)
        tar_path = f"/tmp/sandbox-hydrate-{self.state.session_id.hex}.tar"

        raw = data.read()
        if isinstance(raw, str):
            raw = raw.encode("utf-8")
        if not isinstance(raw, bytes | bytearray):
            raise WorkspaceWriteTypeError(path=Path(tar_path), actual_type=type(raw).__name__)

        snapshot_id = _decode_e2b_snapshot_ref(bytes(raw))
        if snapshot_id is not None:
            try:
                try:
                    await _sandbox_kill(self._sandbox)
                except Exception:
                    pass

                sandbox_type = _coerce_sandbox_type(self.state.sandbox_type)
                SandboxClass = _import_sandbox_class(sandbox_type)
                base_envs = dict(self.state.base_envs)
                manifest_envs = await self.state.manifest.environment.resolve()
                envs = {**base_envs, **manifest_envs} or None
                network_config = _e2b_network_config(self.state.exposed_ports)

                sandbox = await _sandbox_create(
                    SandboxClass,
                    template=snapshot_id,
                    timeout=self.state.sandbox_timeout,
                    metadata=self.state.metadata,
                    envs=envs,
                    secure=self.state.secure,
                    allow_internet_access=self.state.allow_internet_access,
                    network=network_config,
                    lifecycle=_e2b_lifecycle(
                        self.state.on_timeout, auto_resume=self.state.auto_resume
                    ),
                    mcp=self.state.mcp,
                )
                self._sandbox = _as_sandbox_api(sandbox)
                self._release_action = None
                if asyncio.current_task() is not self._startup_task:
                    self._close_lock.restore_generation += 1
                self.state.sandbox_id = str(_sandbox_id(sandbox))
                self._bind_release_owner()
                # The image has a usable root, but a reconnect must rebuild its live helpers.
                if self.state.manifest.mount_targets():
                    self.state.workspace_root_ready = False
                self._set_start_state_preserved(
                    False, system=self._system_state_preserved_on_start()
                )
                self._workspace_root_ready = True
                return
            except Exception as e:
                raise WorkspaceArchiveWriteError(
                    path=error_root,
                    context={
                        "reason": "native_snapshot_restore_failed",
                        "snapshot_id": snapshot_id,
                    },
                    cause=e,
                ) from e

        try:
            if not validate_workspace_tar_for_extraction(
                bytes(raw),
                protected=self._mount_relpaths_within_workspace(),
            ):
                return
        except UnsafeTarMemberError as e:
            raise WorkspaceArchiveWriteError(
                path=error_root,
                context={
                    "reason": "unsafe_or_invalid_tar",
                    "member": e.member,
                    "detail": str(e),
                },
                cause=e,
            ) from e

        try:
            raw = prepare_tar_bytes_for_hydration(bytes(raw))
            if clear_before_extract:
                await self._clear_workspace_root_on_resume()
            await self._ensure_workspace_root()
            envs = await self._resolved_envs()
            await self._workspace_io(
                _sandbox_write_file,
                tar_path,
                bytes(raw),
                request_timeout=self.state.timeouts.file_upload_s,
            )
            result = await self._workspace_io(
                _sandbox_run_command,
                f"tar -C {shlex.quote(root.as_posix())} -xf {shlex.quote(tar_path)}",
                timeout=self.state.timeouts.snapshot_tar_s,
                cwd="/",
                envs=envs,
            )
            exit_code = int(getattr(result, "exit_code", 0) or 0)
            if exit_code != 0:
                raise WorkspaceArchiveWriteError(
                    path=error_root,
                    context={
                        "reason": "hydrate_nonzero_exit",
                        "exit_code": exit_code,
                        "stderr": str(getattr(result, "stderr", "") or ""),
                    },
                )
            self._workspace_root_ready = True
        except WorkspaceArchiveWriteError:
            raise
        except Exception as e:  # pragma: no cover - exercised via unit tests with fakes
            raise WorkspaceArchiveWriteError(path=error_root, cause=e) from e
        finally:
            try:
                envs = await self._resolved_envs()
                await self._workspace_io(
                    _sandbox_run_command,
                    f"rm -f -- {shlex.quote(tar_path)}",
                    timeout=self.state.timeouts.cleanup_s,
                    cwd="/",
                    envs=envs,
                )
            except Exception:
                pass


class _E2BSandboxSessionWrapper(SandboxSession):
    async def start(self) -> None:
        # Register before an inline sink can suspend the public start operation.
        inner = cast(E2BSandboxSession, self._inner)
        async with AsyncExitStack() as pending:
            request = await pending.enter_async_context(inner._start_request())
            # Match SandboxSession.start() if the start event fails before backend setup.
            inner._workspace_incomplete = True

            async def run() -> None:
                # Release before finish callbacks so a failed start can trigger shutdown.
                async with pending.pop_all():
                    await inner._start_locked(request)

            await self._annotate(op="start", start_data=None, run=run)

    async def persist_workspace(self) -> io.IOBase:
        inner = cast(E2BSandboxSession, self._inner)
        async with AsyncExitStack() as pending:
            await pending.enter_async_context(inner._export_request())

            async def run() -> io.IOBase:
                async with pending.pop_all():
                    return await self._export_workspace(inner._persist_workspace_locked)

            return await self._annotate_workspace_export(run)

    async def hydrate_workspace(self, data: io.IOBase) -> None:
        inner = cast(E2BSandboxSession, self._inner)
        async with AsyncExitStack() as pending:
            await pending.enter_async_context(inner._restore_request())

            async def run() -> None:
                async with pending.pop_all():
                    await self._import_workspace(
                        lambda: inner._hydrate_workspace(data, clear_before_extract=False)
                    )

            await self._annotate_workspace_hydration(data, run)

    @redact_mount_error_data
    async def aclose(self) -> None:
        # Keep the provider and dependency cleanup together, but let delete retry an
        # interrupted pause even if a background observer is still waiting for finish.
        inner = cast(E2BSandboxSession, self._inner)
        lock = inner._close_lock
        lock.check_recursive_close("aclose")
        await lock.acquire()
        try:
            await BaseSandboxSession._aclose_impl(self)
        finally:
            lock.release()
            # Recheck logs queued during the wait before flush takes its own snapshot.
            loop = asyncio.get_running_loop()
            deadline = loop.time() + inner.state.timeouts.cleanup_s
            while writes := inner._pending_workspace_writes():
                remaining = deadline - loop.time()
                if remaining <= 0:
                    inner._cancel_workspace_writes(writes)
                    break
                await asyncio.wait(writes, timeout=remaining)
            await self._instrumentation.flush()

    async def run_pre_stop_hooks(self) -> None:
        # The runner can invoke hooks separately from aclose().
        lock = cast(E2BSandboxSession, self._inner)._close_lock
        async with lock.cleanup_scope("stop"):
            await super().run_pre_stop_hooks()

    async def stop(self) -> None:
        lock = cast(E2BSandboxSession, self._inner)._close_lock
        async with lock.cleanup_scope("stop") as step:
            await self._annotate(op="stop", start_data=None, run=lambda: self._stop_inner(step))

    @redact_mount_error_data
    async def _stop_inner(self, step: object) -> None:
        inner = cast(E2BSandboxSession, self._inner)
        try:
            await inner.stop()
        finally:
            # Both successful and failed stops emit finish events after persistence returns.
            inner._close_lock.finish_stop(step)

    async def shutdown(self) -> None:
        inner = cast(E2BSandboxSession, self._inner)
        lock = inner._close_lock
        lock.check_shutdown()
        if lock.in_cleanup("shutdown") or (
            not lock.owns_close() and lock.owns_close(shutdown=True)
        ):
            # Capture the lending close's target before a nested notification can outlive it.
            await inner.shutdown()
            return
        async with lock.cleanup_scope("shutdown"):
            await super().shutdown()
            # Settle shutdown-finish logging before aclose can propagate an earlier hook failure.
            if inner._pending_workspace_writes():
                await inner.shutdown()


class E2BSandboxClient(BaseSandboxClient[E2BSandboxClientOptions]):
    backend_id = "e2b"
    _instrumentation: Instrumentation

    def __init__(
        self,
        *,
        instrumentation: Instrumentation | None = None,
        dependencies: Dependencies | None = None,
    ) -> None:
        self._instrumentation = (
            instrumentation if instrumentation is not None else Instrumentation()
        )
        self._dependencies = dependencies
        # A sandbox ID can be reused by another handle while its previous requests unwind.
        self._release_states: WeakValueDictionary[str, _E2BReleaseState] = WeakValueDictionary()

    def _wrap_e2b_session(self, inner: E2BSandboxSession) -> SandboxSession:
        inner._instrumentation = self._instrumentation
        inner._release_states = self._release_states
        session = _E2BSandboxSessionWrapper(
            inner, instrumentation=self._instrumentation, dependencies=self._resolve_dependencies()
        )
        # Transfer release authority only after the wrapper has bound all sinks.
        inner._bind_release_owner()
        return session

    @redact_mount_error_data
    async def create(
        self,
        *,
        snapshot: SnapshotSpec | SnapshotBase | None = None,
        manifest: Manifest | None = None,
        options: E2BSandboxClientOptions,
    ) -> SandboxSession:
        if options is None:
            raise ValueError("E2BSandboxClient.create requires options")
        manifest = manifest if manifest is not None else Manifest()
        self._validate_manifest_for_create(manifest)

        sandbox_type = _coerce_sandbox_type(options.sandbox_type)

        timeouts_in = options.timeouts
        if isinstance(timeouts_in, E2BSandboxTimeouts):
            timeouts = timeouts_in
        elif timeouts_in is None:
            timeouts = E2BSandboxTimeouts()
        else:
            timeouts = E2BSandboxTimeouts.model_validate(timeouts_in)

        base_envs = dict(options.envs or {})
        manifest_envs = await manifest.environment.resolve()
        envs = {**base_envs, **manifest_envs} or None
        network_config = _e2b_network_config(options.exposed_ports)

        workspace_persistence = options.workspace_persistence
        if workspace_persistence not in (
            _WORKSPACE_PERSISTENCE_TAR,
            _WORKSPACE_PERSISTENCE_SNAPSHOT,
        ):
            raise ValueError(
                "E2BSandboxClient.create requires workspace_persistence to be one of "
                f"{_WORKSPACE_PERSISTENCE_TAR!r} or {_WORKSPACE_PERSISTENCE_SNAPSHOT!r}"
            )

        SandboxClass = _import_sandbox_class(sandbox_type)
        sandbox = await _sandbox_create(
            SandboxClass,
            template=options.template,
            timeout=options.timeout,
            metadata=options.metadata,
            envs=envs,
            secure=options.secure,
            allow_internet_access=options.allow_internet_access,
            network=network_config,
            lifecycle=_e2b_lifecycle(options.on_timeout, auto_resume=options.auto_resume),
            mcp=options.mcp,
        )

        session_id = uuid.uuid4()
        snapshot_instance = resolve_snapshot(snapshot, str(session_id))
        state = E2BSandboxSessionState(
            session_id=session_id,
            manifest=manifest,
            snapshot=snapshot_instance,
            sandbox_id=str(_sandbox_id(sandbox)),
            sandbox_type=sandbox_type,
            template=options.template,
            sandbox_timeout=options.timeout,
            metadata=options.metadata,
            base_envs=base_envs,
            secure=options.secure,
            allow_internet_access=options.allow_internet_access,
            timeouts=timeouts,
            pause_on_exit=options.pause_on_exit,
            workspace_persistence=workspace_persistence,
            on_timeout=options.on_timeout,
            auto_resume=options.auto_resume,
            mcp=options.mcp,
            exposed_ports=options.exposed_ports,
        )
        inner = E2BSandboxSession.from_state(state, sandbox=sandbox)
        return self._wrap_e2b_session(inner)

    async def delete(self, session: SandboxSession) -> SandboxSession:
        inner = session._inner
        if not isinstance(inner, E2BSandboxSession):
            raise TypeError("E2BSandboxClient.delete expects an E2BSandboxSession")
        inner._close_lock.check_recursive_close("delete")
        await inner._shutdown(deleting=True)
        return session

    @redact_mount_error_data
    async def resume(
        self,
        state: SandboxSessionState,
    ) -> SandboxSession:
        if not isinstance(state, E2BSandboxSessionState):
            raise TypeError("E2BSandboxClient.resume expects an E2BSandboxSessionState")
        state.assert_path_grants_rebound()
        # A concurrent fallback or native restore can change the caller's sandbox ID.
        # Keep each handle's provider identity local while sharing the configured snapshot.
        state = state.model_copy()

        sandbox_type = _coerce_sandbox_type(state.sandbox_type)
        SandboxClass = _import_sandbox_class(sandbox_type)

        base_envs = dict(state.base_envs)
        manifest_envs = await state.manifest.environment.resolve()
        envs = {**base_envs, **manifest_envs} or None
        network_config = _e2b_network_config(state.exposed_ports)
        preserves_timeout_paused_state = state.on_timeout == "pause"

        sandbox: object
        sandbox_id = state.sandbox_id
        mount_error = retained_mount_authority_error(state)
        if mount_error is not None:
            # Connecting would wake a paused sandbox with its old credentials.
            try:
                await SandboxClass.get_info(
                    sandbox_id=sandbox_id, request_timeout=state.timeouts.keepalive_s
                )
            except _e2b_exception_types("SandboxNotFoundException"):
                pass
            else:
                raise mount_error
        else:
            reconnect = self._release_states.setdefault(sandbox_id, _E2BReleaseState())
            async with reconnect:
                try:
                    sandbox = await _sandbox_connect(
                        SandboxClass,
                        sandbox_id=sandbox_id,
                        timeout=state.sandbox_timeout,
                    )
                    if not state.pause_on_exit and not preserves_timeout_paused_state:
                        is_running = await _sandbox_is_running(
                            sandbox, request_timeout=state.timeouts.keepalive_s
                        )
                        if not is_running:
                            raise RuntimeError("sandbox_not_running")
                except Exception:
                    # Create the replacement outside the lock so the previous owner can clean up.
                    pass
                else:
                    previous: E2BSandboxSession | None = getattr(reconnect, "owner", None)
                    try:
                        inner = E2BSandboxSession.from_state(state, sandbox=sandbox)
                        # Track sink I/O through this handle even if a later bind fails.
                        if previous is not None:
                            inner._release_state = reconnect
                        inner._set_start_state_preserved(True, system=True)
                        return self._wrap_e2b_session(inner)
                    finally:
                        # If binding fails, the previous owner must undo the wake caused by connect.
                        if (
                            previous is not None
                            and reconnect.owner is previous
                            and previous._release_state is reconnect
                        ):
                            previous._release_action = None

        sandbox = await _sandbox_create(
            SandboxClass,
            template=state.template,
            timeout=state.sandbox_timeout,
            metadata=state.metadata,
            envs=envs,
            secure=state.secure,
            allow_internet_access=state.allow_internet_access,
            network=network_config,
            lifecycle=_e2b_lifecycle(state.on_timeout, auto_resume=state.auto_resume),
            mcp=state.mcp,
        )
        if state.mount_authority_rebound:
            # Only the original backend can retain a helper with the previous credentials.
            state._mount_authority_rebound = False
        state.sandbox_id = str(_sandbox_id(sandbox))
        state.workspace_root_ready = False
        inner = E2BSandboxSession.from_state(state, sandbox=sandbox)
        inner._set_start_state_preserved(False, system=False)
        return self._wrap_e2b_session(inner)

    def deserialize_session_state(self, payload: dict[str, object]) -> SandboxSessionState:
        return self._deserialize_session_state_payload(payload, E2BSandboxSessionState)


__all__ = [
    "E2BSandboxClient",
    "E2BSandboxClientOptions",
    "E2BSandboxSession",
    "E2BSandboxSessionState",
    "E2BSandboxTimeouts",
    "E2BSandboxType",
]


def _e2b_network_config(exposed_ports: tuple[int, ...]) -> dict[str, object] | None:
    if not exposed_ports:
        return None
    return {"allow_public_traffic": True}


def _e2b_endpoint_from_host(host: str) -> ExposedPortEndpoint | None:
    if not host:
        return None

    split = urlsplit(f"//{host}")
    hostname = split.hostname
    if hostname is None:
        return None

    explicit_port = split.port
    if explicit_port is not None:
        return ExposedPortEndpoint(host=hostname, port=explicit_port, tls=False)

    return ExposedPortEndpoint(host=hostname, port=443, tls=True)
