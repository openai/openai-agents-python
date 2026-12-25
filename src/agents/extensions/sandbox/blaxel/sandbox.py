"""
Blaxel sandbox (https://blaxel.ai) implementation.

This module provides a Blaxel-backed sandbox client/session implementation backed by
``blaxel.core.sandbox.SandboxInstance``.

The ``blaxel`` dependency is optional, so package-level exports should guard imports of this
module. Within this module, Blaxel SDK imports are lazy so users without the extra can still
import the package.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import math
import os
import shlex
import time
import uuid
from collections import deque
from collections.abc import AsyncIterator, Awaitable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import quote, urlencode, urlsplit

from pydantic import BaseModel, Field

from ....logger import log_tool_action_debug, log_tool_action_warning
from ....sandbox._mount_security import redact_mount_error_data
from ....sandbox.entries import Mount
from ....sandbox.errors import (
    ExecTimeoutError,
    ExecTransportError,
    ExposedPortUnavailableError,
    MountConfigError,
    WorkspaceArchiveReadError,
    WorkspaceArchiveWriteError,
    WorkspaceReadNotFoundError,
    WorkspaceWriteTypeError,
)
from ....sandbox.manifest import Manifest
from ....sandbox.materialization import MaterializationResult
from ....sandbox.session import SandboxSession, SandboxSessionState
from ....sandbox.session.base_sandbox_session import BaseSandboxSession
from ....sandbox.session.bounded_read import collect_bounded
from ....sandbox.session.dependencies import Dependencies
from ....sandbox.session.manager import Instrumentation
from ....sandbox.session.mount_lifecycle import _settle_mount_transition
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
from ....sandbox.session.sandbox_client import BaseSandboxClient
from ....sandbox.session.tar_workspace import (
    tar_mounts_to_detach,
    validate_workspace_tar_for_extraction,
    workspace_tar_exclude_args,
)
from ....sandbox.snapshot import NoopSnapshot, SnapshotBase, SnapshotSpec, resolve_snapshot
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
from ....sandbox.workspace_paths import (
    coerce_posix_path,
    linux_mount_path_identity,
    posix_path_as_path,
    sandbox_path_str,
)
from .mounts import (
    BlaxelDriveMount,
    BlaxelDriveMountConfig,
    _attach_drive,
    _detach_drive,
    _drive_config,
    _DriveRows,
    _list_drives,
    _listed_drive,
    _reject_drive_at,
)

_drive_operation: ContextVar[object | None] = ContextVar("blaxel_drive_operation", default=None)
_mount_restore: ContextVar[object | None] = ContextVar("blaxel_mount_restore", default=None)

DEFAULT_BLAXEL_WORKSPACE_ROOT = "/workspace"
logger = logging.getLogger(__name__)


# Blaxel documents structured API error codes and retryability at:
# https://docs.blaxel.ai/troubleshooting/error-codes
_BLAXEL_ERROR_CODE_RETRYABLE: dict[str, bool] = {
    "ROUTE_NOT_FOUND": False,  # 404
    "WORKLOAD_NOT_FOUND": False,  # 404
    "WORKSPACE_NOT_FOUND": False,  # 404
    "WORKLOAD_UNAVAILABLE": True,  # 404
    "AUTHENTICATION_REQUIRED": False,  # 401
    "AUTHENTICATION_FAILED": False,  # 401
    "FORBIDDEN": False,  # 403
    "BAD_REQUEST": False,  # 400
    "USAGE_LIMIT_EXCEEDED": False,  # 402
    "POLICY_VIOLATION": False,  # varies
}


def _coerce_mapping(value: object) -> dict[str, object] | None:
    if isinstance(value, dict):
        return {str(key): item for key, item in value.items()}
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except json.JSONDecodeError:
            return None
        if isinstance(decoded, dict):
            return {str(key): item for key, item in decoded.items()}
    return None


def _blaxel_error_payload(error: BaseException) -> dict[str, object] | None:
    for candidate in iter_exception_chain(error):
        for attr in ("body", "payload"):
            payload = _coerce_mapping(getattr(candidate, attr, None))
            if payload is not None:
                return payload

        response = getattr(candidate, "response", None)
        response_json = getattr(response, "json", None)
        if callable(response_json):
            try:
                payload = _coerce_mapping(response_json())
            except Exception:
                payload = None
            if payload is not None:
                return payload

        response_text = getattr(response, "text", None)
        payload = _coerce_mapping(response_text)
        if payload is not None:
            return payload

    return None


def _blaxel_structured_error(error: BaseException) -> dict[str, object] | None:
    payload = _blaxel_error_payload(error)
    if payload is None:
        return None
    nested = payload.get("error")
    if isinstance(nested, dict):
        return {str(key): value for key, value in nested.items()}
    return payload


def _blaxel_provider_retryability(error: BaseException) -> tuple[bool | None, str | None]:
    structured_error = _blaxel_structured_error(error)
    if structured_error is not None:
        retryable = structured_error.get("retryable")
        if isinstance(retryable, bool):
            code = structured_error.get("code")
            return retryable, str(code) if isinstance(code, str) and code else None

        code = structured_error.get("code")
        if isinstance(code, str):
            return _BLAXEL_ERROR_CODE_RETRYABLE.get(code), code

    return None, None


def _blaxel_provider_error_detail(error: BaseException) -> str | None:
    message = str(error)
    status = getattr(error, "status_code", None) or getattr(error, "status", None)
    if isinstance(status, int):
        if message:
            return f"HTTP {status}: {message}"
        return f"HTTP {status}"
    if message:
        return f"{type(error).__name__}: {message}"
    return type(error).__name__


def _blaxel_exec_transport_error(
    *,
    command: tuple[str | Path, ...],
    cause: BaseException,
) -> ExecTransportError:
    detail = _blaxel_provider_error_detail(cause)
    context: dict[str, object] = {"backend": "blaxel"}
    retryable, provider_error_code = _blaxel_provider_retryability(cause)
    if provider_error_code is not None:
        context["provider_error_code"] = provider_error_code
    if detail:
        context["provider_error"] = detail
    status = getattr(cause, "status_code", None) or getattr(cause, "status", None)
    if isinstance(status, int):
        context["http_status"] = status
        if retryable is None and status in TRANSIENT_HTTP_STATUS_CODES:
            retryable = True
    message = "Blaxel exec failed"
    if detail:
        message = f"{message}: {detail}"
    return ExecTransportError(
        command=command,
        context=context,
        cause=cause,
        message=message,
        retryable=retryable,
    )


def _import_blaxel_sdk() -> Any:
    """Lazily import SandboxInstance from the Blaxel SDK, raising a clear error if missing."""
    try:
        from blaxel.core.sandbox import SandboxInstance

        return SandboxInstance
    except ImportError as e:
        raise ImportError(
            "BlaxelSandboxClient requires the optional `blaxel` dependency.\n"
            "Install the Blaxel extra before using this sandbox backend."
        ) from e


def _import_aiohttp() -> Any:
    """Lazily import aiohttp for WebSocket PTY support."""
    try:
        import aiohttp

        return aiohttp
    except ImportError as e:
        raise ImportError(
            "PTY support for BlaxelSandboxSession requires the `aiohttp` package.\n"
            "Install it with: pip install aiohttp"
        ) from e


def _has_aiohttp() -> bool:
    """Check whether aiohttp is available without raising."""
    try:
        import aiohttp  # noqa: F401

        return True
    except ImportError:
        return False


def _import_sandbox_api_error() -> type[BaseException] | None:
    """Best-effort import of ``SandboxAPIError`` from the Blaxel SDK.

    Returns the exception class or ``None`` if the SDK is not installed.
    ``SandboxAPIError`` carries a ``status_code`` attribute that lets us
    classify errors (e.g. 404 for not-found, 408/504 for timeouts).
    """
    try:
        from blaxel.core.sandbox import SandboxAPIError

        return cast(type[BaseException], SandboxAPIError)
    except Exception:
        return None


class BlaxelTimeouts(BaseModel):
    """Timeout configuration for Blaxel sandbox operations."""

    model_config = {"frozen": True}

    exec_timeout_s: float = Field(default=300.0, ge=1)
    cleanup_s: float = Field(default=30.0, ge=1)
    file_upload_s: float = Field(default=1800.0, ge=1)
    file_download_s: float = Field(default=1800.0, ge=1)
    workspace_tar_s: float = Field(default=300.0, ge=1)
    fast_op_s: float = Field(default=30.0, ge=1)


@dataclass(frozen=True)
class BlaxelSandboxClientOptions:
    """Client options for the Blaxel sandbox."""

    image: str | None = None
    memory: int | None = None
    region: str | None = None
    ports: tuple[dict[str, Any], ...] | None = None
    env_vars: dict[str, str] | None = None
    labels: dict[str, str] | None = None
    ttl: str | None = None
    name: str | None = None
    pause_on_exit: bool = False
    timeouts: BlaxelTimeouts | dict[str, object] | None = None
    exposed_port_public: bool = True
    exposed_port_url_ttl_s: int = 3600


class BlaxelSandboxSessionState(SandboxSessionState):
    """Serializable state for a Blaxel-backed session."""

    type: Literal["blaxel"] = "blaxel"
    sandbox_name: str
    image: str | None = None
    memory: int | None = None
    region: str | None = None
    base_env_vars: dict[str, str] = Field(default_factory=dict)
    labels: dict[str, str] = Field(default_factory=dict)
    ttl: str | None = None
    pause_on_exit: bool = False
    timeouts: BlaxelTimeouts = Field(default_factory=BlaxelTimeouts)
    sandbox_url: str | None = None
    exposed_port_public: bool = True
    exposed_port_url_ttl_s: int = 3600


# ---------------------------------------------------------------------------
# PTY session entry
# ---------------------------------------------------------------------------


@dataclass
class _BlaxelPtySessionEntry:
    ws_session_id: str
    ws: Any  # aiohttp.ClientWebSocketResponse
    http_session: Any  # aiohttp.ClientSession
    tty: bool = True
    output_chunks: deque[bytes] = field(default_factory=deque)
    output_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    output_notify: asyncio.Event = field(default_factory=asyncio.Event)
    last_used: float = field(default_factory=time.monotonic)
    done: bool = False
    exit_code: int | None = None
    reader_task: asyncio.Task[None] | None = None


# ---------------------------------------------------------------------------
# Sandbox session
# ---------------------------------------------------------------------------


def _drive_targets(manifest: Manifest) -> list[BlaxelDriveMountConfig]:
    targets = [
        _drive_config(mount, manifest._mount_target(mount, path))
        for path, mount in manifest.iter_entries()
        if isinstance(mount, BlaxelDriveMount)
    ]
    paths = {target.mount_path for target in targets}
    if len(paths) != len(targets) or (
        paths
        and any(
            linux_mount_path_identity(path).as_posix() in paths
            for entry, path in manifest.mount_targets()
            if not isinstance(entry, BlaxelDriveMount)
        )
    ):
        raise MountConfigError(message="Duplicate Blaxel Drive target.")
    return targets


def _sandbox_not_found(error: Exception) -> bool:
    if getattr(error, "status_code", None) != 404:
        return False
    error_type = _import_sandbox_api_error()
    return error_type is not None and isinstance(error, error_type)


def _supersedes_snapshot_error(error: BaseException, previous: BaseException | None) -> bool:
    # Interrupts take precedence over cancellation, which takes precedence over ordinary failures.
    if isinstance(error, Exception):
        return False
    return (
        previous is None
        or isinstance(previous, Exception)
        or (
            isinstance(previous, asyncio.CancelledError)
            and not isinstance(error, asyncio.CancelledError)
        )
    )


def _shutdown_error(message: str) -> MountConfigError:
    error = MountConfigError(message=message)
    error.retryable = True
    return error


def _instance_identity(sandbox: Any) -> tuple[str, str, str] | None:
    metadata = getattr(sandbox, "metadata", None)
    if metadata is None:
        metadata = getattr(getattr(sandbox, "sandbox", None), "metadata", None)
    name = getattr(metadata, "name", None)
    created = getattr(metadata, "created_at", None)
    workspace = getattr(metadata, "workspace", None)
    if (
        isinstance(name, str)
        and name
        and isinstance(created, str)
        and created
        and isinstance(workspace, str)
        and workspace
    ):
        return workspace, name, created
    return None


def _validate_borrowed_manifest(manifest: Manifest, snapshot: SnapshotBase) -> None:
    # A Drive listing cannot verify other mounts, provisioned accounts or workspace files.
    if (
        not isinstance(snapshot, NoopSnapshot)
        or not manifest.entries
        or manifest.users
        or manifest.groups
        or any(not isinstance(entry, BlaxelDriveMount) for _, entry in manifest.iter_entries())
    ):
        raise MountConfigError(
            message="Blaxel Drives with other workspace setup require an unused sandbox name."
        )


async def _create_with_drives(
    api: Any, config: dict[str, Any], manifest: Manifest, snapshot: SnapshotBase
) -> tuple[Any, bool]:
    # Only an exclusive create proves that this handle can acquire new mounts.
    try:
        return await api.create(config), True
    except Exception as error:
        if getattr(error, "status_code", None) != 409 and getattr(error, "code", None) not in (
            409,
            "SANDBOX_ALREADY_EXISTS",
        ):
            raise
    _validate_borrowed_manifest(manifest, snapshot)
    return await api.get(config["name"]), False


class BlaxelSandboxSession(BaseSandboxSession):
    """Blaxel-backed sandbox session implementation."""

    state: BlaxelSandboxSessionState
    _sandbox: Any  # SandboxInstance
    _token: str | None
    _pty_lock: asyncio.Lock
    _pty_sessions: dict[int, _BlaxelPtySessionEntry]
    _reserved_pty_process_ids: set[int]

    def __init__(
        self,
        *,
        state: BlaxelSandboxSessionState,
        sandbox: Any,
        token: str | None = None,
    ) -> None:
        self.state = state
        self._sandbox = sandbox
        self._token = token
        self._pty_lock = asyncio.Lock()
        self._pty_sessions = {}
        self._reserved_pty_process_ids = set()
        # Only the live creator holds authority. Never restore it from a name or serialized state.
        self._drive_identity: tuple[str, str, str] | None = None
        self._drive_session = bool(_drive_targets(state.manifest))
        self._borrowed_on_conflict = False
        self._drive_lock = asyncio.Lock()
        self._drive_transition = asyncio.Lock()
        self._drive_scope: object | None = None
        self._acquired: dict[str, BlaxelDriveMountConfig] = {}
        self._pending: dict[str, BlaxelDriveMountConfig] = {}
        self._drive_failed = False
        self._closing = False
        self._deleted = False
        self._drives_ready = not self._drive_session

    @classmethod
    def from_state(
        cls,
        state: BlaxelSandboxSessionState,
        *,
        sandbox: Any,
        token: str | None = None,
    ) -> BlaxelSandboxSession:
        return cls(state=state, sandbox=sandbox, token=token)

    @property
    def sandbox_name(self) -> str:
        return self.state.sandbox_name

    # -- exposed ports -------------------------------------------------------

    def _assert_exposed_port_configured(self, port: int) -> None:
        # Blaxel previews can be created for any port on demand; no pre-declaration needed.
        pass

    async def _resolve_exposed_port(self, port: int) -> ExposedPortEndpoint:
        self._check_drive_access()
        is_public = self.state.exposed_port_public
        try:
            preview = await self._sandbox.previews.create_if_not_exists(
                {
                    "metadata": {"name": f"port-{port}"},
                    "spec": {"port": port, "public": is_public},
                }
            )
        except Exception as e:
            raise ExposedPortUnavailableError(
                port=port,
                exposed_ports=self.state.exposed_ports,
                reason="backend_unavailable",
                context={"backend": "blaxel", "detail": "preview_creation_failed"},
                cause=e,
            ) from e

        self._check_drive_access()
        url = _extract_preview_url(preview)
        if not isinstance(url, str) or not url:
            raise ExposedPortUnavailableError(
                port=port,
                exposed_ports=self.state.exposed_ports,
                reason="backend_unavailable",
                context={"backend": "blaxel", "detail": "invalid_preview_url", "url": url},
            )

        # For private previews, create a time-limited token.
        query = ""
        if not is_public:
            try:
                expires_at = datetime.now(timezone.utc) + timedelta(
                    seconds=self.state.exposed_port_url_ttl_s,
                )
                token = await preview.tokens.create(expires_at)
                token_value = getattr(token, "value", None) or getattr(token, "token", None)
                if isinstance(token_value, str) and token_value:
                    query = f"bl_preview_token={token_value}"
            except Exception as e:
                raise ExposedPortUnavailableError(
                    port=port,
                    exposed_ports=self.state.exposed_ports,
                    reason="backend_unavailable",
                    context={"backend": "blaxel", "detail": "preview_token_creation_failed"},
                    cause=e,
                ) from e

            self._check_drive_access()

        try:
            split = urlsplit(url)
            host = split.hostname
            if host is None:
                raise ValueError("missing hostname")
            port_value = split.port or (443 if split.scheme == "https" else 80)
            return ExposedPortEndpoint(
                host=host,
                port=port_value,
                tls=split.scheme == "https",
                query=query,
            )
        except Exception as e:
            raise ExposedPortUnavailableError(
                port=port,
                exposed_ports=self.state.exposed_ports,
                reason="backend_unavailable",
                context={"backend": "blaxel", "detail": "url_parse_failed", "url": url},
                cause=e,
            ) from e

    # -- lifecycle -----------------------------------------------------------

    def _check_drive_access(self) -> None:
        if not self._drive_session:
            return
        scope = self._drive_scope
        restoring = (
            scope is not None and scope is _mount_restore.get() and self._drive_identity is not None
        )
        if (
            (scope is None and (self._closing or not self._drives_ready))
            or (scope is not None and scope is not _drive_operation.get())
            or ((self._drive_failed or self._pending) and not restoring)
        ):
            raise MountConfigError(message="Blaxel Drive session is unavailable.")

    def _retire_instance(self, *, deleted: bool) -> None:
        self._acquired.clear()
        self._pending.clear()
        self._drive_identity = None
        self._drive_failed = True
        self._deleted = deleted

    async def _verify_instance(self) -> None:
        if self._drive_identity is None:
            return
        try:
            current = await _import_blaxel_sdk().get(self._drive_identity[1])
        except Exception as error:
            if _sandbox_not_found(error):
                self._retire_instance(deleted=True)
            current = None
        if current is None:
            raise MountConfigError(message="Cannot verify the original Blaxel sandbox.")
        if _instance_identity(current) != self._drive_identity:
            self._retire_instance(deleted=False)
            raise MountConfigError(message="The original Blaxel sandbox has been replaced.")
        # The provider retains a deleted record before get starts returning 404.
        if getattr(current, "status", None) == "TERMINATED":
            self._retire_instance(deleted=True)
            raise MountConfigError(message="The original Blaxel sandbox has terminated.")

    async def _observe_drives(self, *, cleanup: bool = False) -> _DriveRows:
        # Every listing can invalidate earlier acquisitions, including other targets in the
        # same batch. Never recover a lost claim from a later identical-looking mount.
        rows = await _list_drives(self._sandbox)
        lost = uncertain = False
        for claims in (self._acquired, self._pending):
            for path, expected in list(claims.items()):
                status = _listed_drive(rows, expected)
                if status == "unknown":
                    uncertain = True
                elif status != "match":
                    del claims[path]
                    lost = True
        if lost:
            self._drive_failed = True
        if None in rows or (not cleanup and (lost or uncertain)):
            raise MountConfigError(message="Blaxel drive mount failed verification.")
        return rows

    async def _verify_drives(self, *, allow_missing: bool = False) -> None:
        await self._verify_instance()
        rows = await self._observe_drives()
        for mount, path in self.state.manifest.mount_targets():
            if not isinstance(mount, BlaxelDriveMount):
                _reject_drive_at(rows, path)
                continue
            config = _drive_config(mount, path)
            current = _listed_drive(rows, config)
            if current == "missing" and allow_missing and self._drive_identity:
                continue
            if current != "match":
                raise MountConfigError(message="Missing or incompatible Blaxel Drive mount.")

    async def _release_drive(
        self, config: BlaxelDriveMountConfig, *, cleanup: bool = False
    ) -> None:
        path = config.mount_path
        if self._acquired.get(path) is not config and self._pending.get(path) is not config:
            return
        self._pending[path] = config
        self._acquired.pop(path, None)
        await self._verify_instance()
        rows = await self._observe_drives(cleanup=cleanup)
        if path not in self._pending:
            return
        if _listed_drive(rows, config) != "match":
            raise MountConfigError(message="Cannot verify Blaxel Drive before detach.")
        await _detach_drive(self._sandbox, path)
        self._pending.pop(path)

    async def _cleanup_drives(
        self, targets: list[BlaxelDriveMountConfig], *, shutdown: bool = False
    ) -> None:
        for config in reversed(targets):
            try:
                await self._release_drive(config, cleanup=True)
            except Exception:
                # Rollback preserves the primary error. Shutdown reports a proven replacement.
                self._drive_failed = True
                if shutdown and self._drive_identity is None and not self._deleted:
                    raise

    @asynccontextmanager
    async def _drive_update(self, *, snapshot: bool = False) -> AsyncIterator[None]:
        if not self._drive_session and not _drive_targets(self.state.manifest):
            yield
            return
        self._drive_session = True
        if self._drive_scope is not None and self._drive_scope is _drive_operation.get():
            yield
            return
        async with self._drive_lock:
            if self._closing:
                raise MountConfigError(message="Blaxel Drive session is closing.")
            self._drive_scope = object()
            token = _drive_operation.set(self._drive_scope)
            before = self._acquired.copy()
            try:
                self._check_drive_access()
                await self._verify_drives(allow_missing=not snapshot)
                self._check_drive_access()
                yield
                await self._verify_drives()
                self._check_drive_access()
                if self._closing and not snapshot:
                    raise MountConfigError(message="Blaxel Drive session closed during setup.")
                self._drives_ready = True
            except BaseException as primary:
                if snapshot and not self._pending and not self._drive_failed:
                    try:
                        await self._verify_drives()
                    except BaseException as error:
                        self._drive_failed = True
                        if _supersedes_snapshot_error(error, primary):
                            raise
                    else:
                        # A failed tar operation with fully restored mounts remains retryable.
                        raise
                self._drive_failed = True
                if not snapshot:
                    acquired = [
                        value
                        for path, value in self._acquired.items()
                        if before.get(path) is not value
                    ]
                    await _settle_mount_transition(self, self._cleanup_drives(acquired))
                raise
            finally:
                _drive_operation.reset(token)
                self._drive_scope = None

    async def _run_drive_transition(self, operation: Awaitable[None]) -> None:
        # asyncio rethrows these exceptions directly to the loop if they escape a child task.
        interrupt: KeyboardInterrupt | SystemExit | None = None

        async def run() -> None:
            nonlocal interrupt
            try:
                await operation
            except (KeyboardInterrupt, SystemExit) as error:
                interrupt = error

        error, cancelled = await _settle_mount_transition(self, run())
        if interrupt is not None:
            raise interrupt
        if cancelled and (error is None or isinstance(error, Exception)):
            raise asyncio.CancelledError
        if error is not None:
            raise error

    async def _activate_drive(self, config: BlaxelDriveMountConfig) -> None:
        async with self._drive_transition:
            self._check_drive_access()
            await self._ensure_drive(config, restoring=False)
            self._check_drive_access()

    async def _ensure_drive(self, config: BlaxelDriveMountConfig, *, restoring: bool) -> None:
        # Only the snapshot's own detached targets can be restored while another release is pending.
        path = config.mount_path
        current = _listed_drive(await self._observe_drives(cleanup=restoring), config)
        if current == "match":
            return
        if (
            current != "missing"
            or not self._drive_identity
            or path in self._acquired
            or path in self._pending
        ):
            raise MountConfigError(message="Missing or incompatible Blaxel Drive mount.")
        await self._verify_instance()

        async def attach() -> None:
            writable = await _attach_drive(self._sandbox, config)
            expected = replace(config, read_only=False) if writable else config
            # A failed listing leaves an unconfirmed acquisition. Recheck before cleanup.
            self._acquired[path] = expected
            try:
                rows = await self._observe_drives(cleanup=restoring)
                if writable or _listed_drive(rows, expected) != "match":
                    raise MountConfigError(message="Blaxel drive mount failed verification.")
            except BaseException:
                if restoring:
                    # Successful sibling restorations must survive this failure.
                    await self._cleanup_drives([expected])
                raise

        await self._run_drive_transition(attach())

    async def _deactivate_drive(self, config: BlaxelDriveMountConfig) -> None:
        async with self._drive_transition:
            self._check_drive_access()
            if self._acquired.get(config.mount_path) == config:
                if self._drive_scope is None or self._drive_scope is not _drive_operation.get():
                    raise MountConfigError(message="Drive teardown requires a snapshot operation.")
                await self._release_drive(self._acquired[config.mount_path])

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
        # Runner can add accounts or entries to an injected session before starting it.
        effective = manifest or self.state.manifest
        if self._borrowed_on_conflict:
            _validate_borrowed_manifest(effective, self.state.snapshot)
        _drive_targets(effective)

    @redact_mount_error_data
    async def start(self) -> None:
        await self._validate_manifest_application()
        async with self._drive_update():
            await self._start_blaxel()

    async def _start_blaxel(self) -> None:
        # When resuming a paused sandbox, _skip_start is set by the client to
        # avoid reapplying the full manifest over files that may have changed
        # while the sandbox was paused.
        if getattr(self, "_skip_start", False):
            return

        # Ensure workspace root exists before BaseSandboxSession.start() materializes
        # the manifest.  Blaxel base images run as root and do not ship a pre-created
        # workspace directory.
        root = sandbox_path_str(self.state.manifest.root)
        try:
            await self._sandbox.process.exec(
                {
                    "command": f"mkdir -p {shlex.quote(root)}",
                    "working_dir": "/",
                    "wait_for_completion": True,
                    "timeout": 10000,
                }
            )
        except Exception as e:
            log_tool_action_debug(
                logger, "Workspace root mkdir failed; retrying during materialization", e
            )
        await super().start()

    @redact_mount_error_data
    async def apply_manifest(self, *, only_ephemeral: bool = False) -> MaterializationResult:
        async with self._drive_update():
            return await super().apply_manifest(only_ephemeral=only_ephemeral)

    async def stop(self) -> None:
        if not self._drives_ready or self._closing:
            # Allow aclose to reach shutdown before start and on subsequent cleanup attempts.
            self._workspace_incomplete = True
        await super().stop()

    @redact_mount_error_data
    async def shutdown(self) -> None:
        if self._drive_session or _drive_targets(self.state.manifest):
            self._closing = True
            async with self._drive_lock:
                await self.pty_terminate_all()
                if self._deleted:
                    return
                await self._cleanup_drives(list(self._pending.values()), shutdown=True)
                if self._drive_identity and not self.state.pause_on_exit:
                    try:
                        await self._verify_instance()
                        await self._sandbox.delete()
                    except Exception as error:
                        if self._deleted:
                            return
                        if self._drive_identity is None:
                            raise
                        deleted = _sandbox_not_found(error)
                    else:
                        deleted = True
                    if not deleted:
                        raise _shutdown_error("Blaxel sandbox deletion failed. Retry shutdown.")
                    self._retire_instance(deleted=True)
                    return
                if self._pending:
                    raise _shutdown_error("Blaxel Drive cleanup failed. Retry shutdown.")
            return
        await self.pty_terminate_all()
        try:
            if not self.state.pause_on_exit:
                await self._sandbox.delete()
            # When pause_on_exit is True the sandbox is kept alive.  Blaxel
            # automatically resumes it on the next connection.
        except Exception as e:
            log_tool_action_warning(logger, "Sandbox delete failed during shutdown", e)

    async def _validate_path_access(self, path: Path | str, *, for_write: bool = False) -> Path:
        self._check_drive_access()
        return await self._validate_remote_path_access(path, for_write=for_write)

    # -- file operations -----------------------------------------------------

    async def mkdir(
        self,
        path: Path | str,
        *,
        parents: bool = False,
        user: str | User | None = None,
    ) -> None:
        if user is not None:
            path = await self._check_mkdir_with_exec(path, parents=parents, user=user)
        else:
            path = await self._validate_path_access(path, for_write=True)
        if path == Path("/"):
            return
        try:
            self._check_drive_access()
            await self._sandbox.fs.mkdir(sandbox_path_str(path))
        except Exception as e:
            raise WorkspaceArchiveWriteError(
                path=path,
                context={"reason": "mkdir_failed"},
                cause=e,
            ) from e

    async def _read_bounded(self, path: Path, *, max_bytes: int) -> bytes:
        workspace_path = await self._validate_path_access(path)
        self._check_drive_access()
        filesystem = self._sandbox.fs
        client = filesystem.get_client()
        path_arg = filesystem.format_path(sandbox_path_str(workspace_path))
        async with client.stream(
            "GET",
            f"{filesystem.url}/filesystem/{path_arg}",
            headers={"Accept": "application/octet-stream"},
        ) as response:
            if response.status_code == 404:
                raise WorkspaceReadNotFoundError(path=path)
            if response.status_code != 200:
                raise WorkspaceArchiveReadError(
                    path=path,
                    retryable=True if response.status_code in TRANSIENT_HTTP_STATUS_CODES else None,
                )
            return await collect_bounded(response.aiter_bytes(chunk_size=65536), max_bytes)

    async def read(self, path: Path | str, *, user: str | User | None = None) -> io.IOBase:
        error_path = posix_path_as_path(coerce_posix_path(path))
        if user is not None:
            workspace_path = await self._check_read_with_exec(path, user=user)
        else:
            workspace_path = await self._validate_path_access(path)

        try:
            self._check_drive_access()
            data: Any = await self._sandbox.fs.read_binary(sandbox_path_str(workspace_path))
            if isinstance(data, str):
                data = data.encode("utf-8")
            return io.BytesIO(bytes(data))
        except Exception as e:
            # Blaxel SDK raises ResponseError with status 404 for missing files.
            status = getattr(e, "status", None)
            if status is None and hasattr(e, "args") and e.args:
                first_arg = e.args[0]
                if isinstance(first_arg, dict):
                    status = first_arg.get("status")
            error_str = str(e).lower()
            if status == 404 or "not found" in error_str or "no such file" in error_str:
                raise WorkspaceReadNotFoundError(path=error_path, cause=e) from e
            raise WorkspaceArchiveReadError(path=error_path, cause=e) from e

    async def write(
        self,
        path: Path | str,
        data: io.IOBase,
        *,
        user: str | User | None = None,
    ) -> None:
        error_path = posix_path_as_path(coerce_posix_path(path))
        if user is not None:
            await self._check_write_with_exec(path, user=user)

        self._check_drive_access()
        payload = data.read()
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        if not isinstance(payload, bytes | bytearray):
            raise WorkspaceWriteTypeError(path=error_path, actual_type=type(payload).__name__)

        workspace_path = await self._validate_path_access(path, for_write=True)
        try:
            self._check_drive_access()
            await self._sandbox.fs.write_binary(sandbox_path_str(workspace_path), bytes(payload))
        except Exception as e:
            raise WorkspaceArchiveWriteError(path=workspace_path, cause=e) from e

    # -- exec ----------------------------------------------------------------

    async def _resolved_envs(self) -> dict[str, str]:
        manifest_envs = await self.state.manifest.environment.resolve()
        return {**self.state.base_env_vars, **manifest_envs}

    def _coerce_exec_timeout(self, timeout_s: float | None) -> float:
        """Resolve the effective exec timeout in seconds."""
        if timeout_s is None:
            return float(self.state.timeouts.exec_timeout_s)
        if timeout_s <= 0:
            return 0.001
        return float(timeout_s)

    async def _exec_internal(
        self,
        *command: str | Path,
        timeout: float | None = None,
    ) -> ExecResult:
        self._check_drive_access()
        cmd_str = shlex.join(str(c) for c in command)
        cwd = self.state.manifest.root
        exec_timeout = self._coerce_exec_timeout(timeout)
        timeout_ms = int(max(1, math.ceil(exec_timeout)) * 1000)

        # Resolve manifest + base env vars and prepend them so the executed
        # process sees them.
        envs = await self._resolved_envs()
        if envs:
            env_prefix = " ".join(f"{shlex.quote(k)}={shlex.quote(v)}" for k, v in envs.items())
            cmd_str = f"env {env_prefix} {cmd_str}"

        self._check_drive_access()
        try:
            result = await asyncio.wait_for(
                self._sandbox.process.exec(
                    {
                        "command": cmd_str,
                        "working_dir": cwd,
                        "wait_for_completion": True,
                        "timeout": timeout_ms,
                    }
                ),
                timeout=exec_timeout,
            )

            exit_code = int(getattr(result, "exit_code", 0) or 0)
            # Blaxel ProcessResponse uses .stdout / .stderr / .logs attributes. Prefer
            # split streams when available, and only fall back to logs/output for older SDKs.
            has_split_streams = hasattr(result, "stdout") or hasattr(result, "stderr")
            stdout = str(getattr(result, "stdout", "") or "")
            stderr = str(getattr(result, "stderr", "") or "")
            fallback = str(getattr(result, "logs", "") or getattr(result, "output", "") or "")
            stdout_bytes = stdout.encode("utf-8", errors="replace")
            stderr_bytes = stderr.encode("utf-8", errors="replace")

            if has_split_streams:
                return ExecResult(stdout=stdout_bytes, stderr=stderr_bytes, exit_code=exit_code)

            fallback_bytes = fallback.encode("utf-8", errors="replace")
            if exit_code == 0:
                return ExecResult(stdout=fallback_bytes, stderr=b"", exit_code=exit_code)
            return ExecResult(stdout=b"", stderr=fallback_bytes, exit_code=exit_code)
        except asyncio.TimeoutError as e:
            raise ExecTimeoutError(command=command, timeout_s=exec_timeout, cause=e) from e
        except (ExecTimeoutError, ExecTransportError):
            raise
        except Exception as e:
            api_error_cls = _import_sandbox_api_error()
            if api_error_cls is not None and isinstance(e, api_error_cls):
                status = getattr(e, "status_code", None)
                if status in (408, 504):
                    raise ExecTimeoutError(command=command, timeout_s=exec_timeout, cause=e) from e
            raise _blaxel_exec_transport_error(command=command, cause=e) from e

    # -- running check -------------------------------------------------------

    async def running(self) -> bool:
        if not self._drive_session and _drive_targets(self.state.manifest):
            return False
        if self._drive_session:
            # A health probe must never publish the temporary absence during a snapshot.
            if self._drive_scope is not None and self._drive_scope is _drive_operation.get():
                return False
            async with self._drive_lock:
                if not self._drives_ready or self._closing or self._drive_failed:
                    return False
                try:
                    await self._verify_drives()
                except MountConfigError:
                    self._drive_failed = True
                    raise
                return await self._backend_running()
        return await self._backend_running()

    async def _backend_running(self) -> bool:
        try:
            await asyncio.wait_for(self._sandbox.fs.ls("/"), timeout=10.0)
            return not self._closing and not self._drive_failed and self._drive_scope is None
        except Exception as e:
            log_tool_action_debug(logger, "Sandbox health check failed", e)
            return False

    # -- workspace persistence -----------------------------------------------

    def _tar_exclude_args(self) -> list[str]:
        return workspace_tar_exclude_args(self)

    @retry_async(
        retry_if=lambda exc, self: (
            not (self._drive_failed or self._closing)
            and (
                exception_chain_contains_type(exc, (asyncio.TimeoutError,))
                or exception_chain_has_status_code(exc, TRANSIENT_HTTP_STATUS_CODES)
            )
        )
    )
    async def persist_workspace(self) -> io.IOBase:
        self._check_drive_access()
        async with self._drive_update(snapshot=True):
            if not self._drive_session:
                return await self._persist_blaxel_workspace()

            # Let the detach, archive and restore sequence settle before releasing the lock.
            result: list[io.IOBase] = []

            async def capture() -> None:
                result.append(await self._persist_blaxel_workspace())

            await self._run_drive_transition(capture())
            return result[0]

    async def _persist_blaxel_workspace(self) -> io.IOBase:
        root = self._workspace_root_path()
        tar_path = f"/tmp/bl-persist-{self.state.session_id.hex}.tar"
        excludes = " ".join(self._tar_exclude_args())
        tar_cmd = (
            f"tar {excludes} -C {shlex.quote(root.as_posix())} -cf {shlex.quote(tar_path)} ."
        ).strip()

        unmounted_mounts: list[tuple[Mount, Path] | BlaxelDriveMountConfig] = []
        primary: Exception | None = None
        interruption: BaseException | None = None
        raw: bytes | None = None
        archive_started = False
        try:
            for mount_entry, mount_path in tar_mounts_to_detach(self.state.manifest):
                config = None
                if isinstance(mount_entry, BlaxelDriveMount):
                    config = _drive_config(mount_entry, mount_path)
                    if self._acquired.get(config.mount_path) != config:
                        # Borrowed drives stay attached and are excluded by the tar path policy.
                        continue
                if self._drive_session and config is None:
                    # A lazy bucket unmount can also detach a borrowed Drive below it.
                    await self._verify_instance()
                    _reject_drive_at(await self._observe_drives(), mount_path, subtree=True)
                await mount_entry.mount_strategy.teardown_for_snapshot(
                    mount_entry, self, mount_path
                )
                unmounted_mounts.append(config or (mount_entry, mount_path))

            archive_started = True
            result = await self._exec_internal(
                "sh", "-c", tar_cmd, timeout=self.state.timeouts.workspace_tar_s
            )
            if result.exit_code != 0:
                raise WorkspaceArchiveReadError(
                    path=root,
                    context={
                        "reason": "tar_failed",
                        "output": result.stderr.decode("utf-8", errors="replace"),
                    },
                    retryable=False,
                )
            raw_data: Any = await self._sandbox.fs.read_binary(tar_path)
            if isinstance(raw_data, str):
                raw_data = raw_data.encode("utf-8")
            raw = bytes(raw_data)
        except Exception as error:
            primary = error
        except BaseException as error:
            # Defer cancellation and interrupts until all mounts have had a restore attempt.
            interruption = error
        if archive_started:
            try:
                await self._exec_internal(
                    "rm", "-f", "--", tar_path, timeout=self.state.timeouts.cleanup_s
                )
            except Exception as error:
                log_tool_action_debug(logger, "Persist cleanup failed (non-fatal)", error)
            except BaseException as error:
                if _supersedes_snapshot_error(error, interruption):
                    interruption = error

        remount_error: Exception | None = None
        for detached in reversed(unmounted_mounts):
            try:
                if isinstance(detached, BlaxelDriveMountConfig):
                    await self._ensure_drive(detached, restoring=True)
                    continue
                mount_entry, mount_path = detached
                # A bucket restore needs command access even if a sibling release failed.
                # Only grant it inside this snapshot after checking the original instance.
                if self._drive_session:
                    await self._verify_instance()
                    _reject_drive_at(
                        await self._observe_drives(cleanup=True), mount_path, subtree=True
                    )
                token = _mount_restore.set(self._drive_scope)
                try:
                    await mount_entry.mount_strategy.restore_after_snapshot(
                        mount_entry, self, mount_path
                    )
                finally:
                    _mount_restore.reset(token)
            except BaseException as error:
                if self._drive_session:
                    self._drive_failed = True
                if isinstance(error, Exception):
                    if remount_error is None:
                        remount_error = error
                elif _supersedes_snapshot_error(error, interruption):
                    interruption = error

        if interruption is not None:
            raise interruption
        if remount_error is not None and (primary is None or not self._drive_session):
            primary = remount_error
        if primary is not None:
            if isinstance(primary, WorkspaceArchiveReadError):
                raise primary
            raise WorkspaceArchiveReadError(path=root, cause=primary)

        assert raw is not None
        return io.BytesIO(raw)

    async def hydrate_workspace(self, data: io.IOBase) -> None:
        self._check_drive_access()
        async with self._drive_update(snapshot=True):
            if not self._drive_session:
                return await self._hydrate_blaxel_workspace(data)
            error, cancelled = await _settle_mount_transition(
                self, self._hydrate_blaxel_workspace(data)
            )
            if cancelled:
                raise asyncio.CancelledError
            if error:
                raise error

    async def _hydrate_blaxel_workspace(self, data: io.IOBase) -> None:
        root = self._workspace_root_path()
        tar_path = f"/tmp/bl-hydrate-{self.state.session_id.hex}.tar"
        payload = data.read()
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        if not isinstance(payload, bytes | bytearray):
            raise WorkspaceWriteTypeError(path=Path(tar_path), actual_type=type(payload).__name__)

        try:
            if not validate_workspace_tar_for_extraction(
                bytes(payload),
                protected=self._mount_relpaths_within_workspace(),
            ):
                return
        except UnsafeTarMemberError as e:
            raise WorkspaceArchiveWriteError(
                path=root,
                context={
                    "reason": "unsafe_or_invalid_tar",
                    "member": e.member,
                    "detail": str(e),
                },
                cause=e,
            ) from e

        try:
            payload = prepare_tar_bytes_for_hydration(bytes(payload))
            await self.mkdir(root, parents=True)
            await self._sandbox.fs.write_binary(tar_path, bytes(payload))
            result = await self._exec_internal(
                "sh",
                "-c",
                f"tar -C {shlex.quote(root.as_posix())} -xf {shlex.quote(tar_path)}",
                timeout=self.state.timeouts.workspace_tar_s,
            )
            if result.exit_code != 0:
                raise WorkspaceArchiveWriteError(
                    path=root,
                    context={
                        "reason": "tar_extract_failed",
                        "output": result.stderr.decode("utf-8", errors="replace"),
                    },
                )
        except WorkspaceArchiveWriteError:
            raise
        except Exception as e:
            raise WorkspaceArchiveWriteError(path=root, cause=e) from e
        finally:
            try:
                await self._exec_internal(
                    "rm", "-f", "--", tar_path, timeout=self.state.timeouts.cleanup_s
                )
            except Exception as e:
                log_tool_action_debug(logger, "Hydrate cleanup failed (non-fatal)", e)

    # -- PTY -----------------------------------------------------------------

    def supports_pty(self) -> bool:
        return self.state.sandbox_url is not None and self._token is not None and _has_aiohttp()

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
        self._check_drive_access()
        sandbox_url = self.state.sandbox_url
        if not sandbox_url:
            raise NotImplementedError("PTY execution requires a current Blaxel sandbox URL")
        aiohttp = _import_aiohttp()
        sanitized = self._prepare_exec_command(*command, shell=shell, user=user)
        cmd_str = shlex.join(str(part) for part in sanitized)
        cwd = self.state.manifest.root
        exec_timeout = timeout if timeout is not None else self.state.timeouts.exec_timeout_s

        ws_session_id = f"pty-{uuid.uuid4().hex[:12]}"
        ws_url = _build_ws_url(
            sandbox_url=sandbox_url,
            token=self._token or "",
            session_id=ws_session_id,
            cwd=cwd,
        )

        entry = _BlaxelPtySessionEntry(
            ws_session_id=ws_session_id,
            ws=None,
            http_session=None,
            tty=True,
        )

        registered = False
        pruned: _BlaxelPtySessionEntry | None = None
        process_count = 0

        try:
            http_session = aiohttp.ClientSession()
            entry.http_session = http_session
            ws = await asyncio.wait_for(
                http_session.ws_connect(ws_url),
                timeout=exec_timeout,
            )
            entry.ws = ws

            self._check_drive_access()
            # Start background reader.
            entry.reader_task = asyncio.create_task(self._pty_ws_reader(entry))

            # Send command.
            await asyncio.wait_for(
                ws.send_str(json.dumps({"type": "input", "data": cmd_str + "\n"})),
                timeout=self.state.timeouts.fast_op_s,
            )

            async with self._pty_lock:
                self._check_drive_access()
                process_id = allocate_pty_process_id(self._reserved_pty_process_ids)
                self._reserved_pty_process_ids.add(process_id)
                pruned = self._prune_pty_sessions_if_needed()
                self._pty_sessions[process_id] = entry
                process_count = len(self._pty_sessions)
                registered = True
        except asyncio.TimeoutError as e:
            if not registered:
                await _settle_pty_cleanup(self._terminate_pty_entry(entry))
            raise ExecTimeoutError(command=command, timeout_s=exec_timeout, cause=e) from e
        except asyncio.CancelledError as cancellation:
            if not registered:
                await _settle_pty_cleanup(
                    self._terminate_pty_entry(entry),
                    initial_cancellation=cancellation,
                )
            raise
        except Exception as e:
            if not registered:
                await _settle_pty_cleanup(self._terminate_pty_entry(entry))
            raise _blaxel_exec_transport_error(command=command, cause=e) from e

        if pruned is not None:
            await self._terminate_pty_entry(pruned)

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
        self._check_drive_access()
        async with self._pty_lock:
            entry = self._resolve_pty_session_entry(
                pty_processes=self._pty_sessions,
                session_id=session_id,
            )

        self._check_drive_access()
        if chars and entry.ws is not None:
            await asyncio.wait_for(
                entry.ws.send_str(json.dumps({"type": "input", "data": chars})),
                timeout=self.state.timeouts.fast_op_s,
            )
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
            entries = list(self._pty_sessions.values())
            self._pty_sessions.clear()
            self._reserved_pty_process_ids.clear()
        for entry in entries:
            await self._terminate_pty_entry(entry)

    # -- PTY internals -------------------------------------------------------

    async def _pty_ws_reader(self, entry: _BlaxelPtySessionEntry) -> None:
        """Background task that reads WebSocket messages into *entry.output_chunks*."""
        try:
            aiohttp = _import_aiohttp()
            async for msg in entry.ws:
                if msg.type in (aiohttp.WSMsgType.TEXT, aiohttp.WSMsgType.BINARY):
                    try:
                        raw_text = (
                            msg.data
                            if isinstance(msg.data, str)
                            else msg.data.decode("utf-8", errors="replace")
                        )
                        data = json.loads(raw_text)
                        msg_type = data.get("type", "") or data.get("Type", "")
                        if msg_type == "output":
                            raw = (data.get("data", "") or data.get("Data", "")).encode(
                                "utf-8", errors="replace"
                            )
                            async with entry.output_lock:
                                entry.output_chunks.append(raw)
                            entry.output_notify.set()
                        elif msg_type == "error":
                            raw = (data.get("data", "") or data.get("Data", "")).encode(
                                "utf-8", errors="replace"
                            )
                            async with entry.output_lock:
                                entry.output_chunks.append(raw)
                            entry.done = True
                            entry.output_notify.set()
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        logger.debug("PTY ws reader: ignoring malformed message")
                elif msg.type in (
                    aiohttp.WSMsgType.ERROR,
                    aiohttp.WSMsgType.CLOSE,
                    aiohttp.WSMsgType.CLOSING,
                ):
                    break
        except Exception as e:
            log_tool_action_debug(logger, "PTY WebSocket reader terminated with an error", e)
        finally:
            entry.done = True
            entry.output_notify.set()

    async def _collect_pty_output(
        self,
        *,
        entry: _BlaxelPtySessionEntry,
        yield_time_ms: int,
        max_output_tokens: int | None,
    ) -> tuple[bytes, int | None, bool]:
        return await collect_pty_output(
            output_chunks=entry.output_chunks,
            output_lock=entry.output_lock,
            output_notify=entry.output_notify,
            is_done=lambda: entry.done,
            yield_time_ms=yield_time_ms,
            max_output_tokens=max_output_tokens,
        )

    async def _finalize_pty_update(
        self,
        *,
        process_id: int,
        entry: _BlaxelPtySessionEntry,
        output: bytes,
        original_token_count: int | None,
        output_closed: bool,
    ) -> PtyExecUpdate:
        exit_code = entry.exit_code if output_closed else None
        live_process_id: int | None = process_id

        if output_closed:
            async with self._pty_lock:
                removed = self._pty_sessions.pop(process_id, None)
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

    def _prune_pty_sessions_if_needed(self) -> _BlaxelPtySessionEntry | None:
        if len(self._pty_sessions) < PTY_PROCESSES_MAX:
            return None
        meta: list[tuple[int, float, bool]] = [
            (pid, e.last_used, e.done) for pid, e in self._pty_sessions.items()
        ]
        pid = process_id_to_prune_from_meta(meta)
        if pid is None:
            return None
        self._reserved_pty_process_ids.discard(pid)
        return self._pty_sessions.pop(pid, None)

    async def _terminate_pty_entry(self, entry: _BlaxelPtySessionEntry) -> None:
        try:
            if entry.reader_task is not None and not entry.reader_task.done():
                entry.reader_task.cancel()
                try:
                    await entry.reader_task
                except (asyncio.CancelledError, Exception):
                    pass
            if entry.ws is not None:
                try:
                    await entry.ws.close()
                except Exception as e:
                    log_tool_action_debug(logger, "PTY WebSocket close failed (non-fatal)", e)
            if entry.http_session is not None:
                try:
                    await entry.http_session.close()
                except Exception as e:
                    log_tool_action_debug(logger, "PTY HTTP session close failed (non-fatal)", e)
        except Exception as e:
            log_tool_action_debug(logger, "PTY entry termination failed (non-fatal)", e)


# ---------------------------------------------------------------------------
# Sandbox client
# ---------------------------------------------------------------------------


class BlaxelSandboxClient(BaseSandboxClient["BlaxelSandboxClientOptions"]):
    """Blaxel sandbox client managing sandbox lifecycle via the Blaxel SDK."""

    backend_id = "blaxel"
    _instrumentation: Instrumentation
    _token: str | None

    def __init__(
        self,
        *,
        token: str | None = None,
        instrumentation: Instrumentation | None = None,
        dependencies: Dependencies | None = None,
    ) -> None:
        # Validate that the Blaxel SDK is importable.
        _import_blaxel_sdk()
        self._instrumentation = (
            instrumentation if instrumentation is not None else Instrumentation()
        )
        self._dependencies = dependencies
        self._token = token or os.environ.get("BL_API_KEY")

    @redact_mount_error_data
    async def create(
        self,
        *,
        snapshot: SnapshotSpec | SnapshotBase | None = None,
        manifest: Manifest | None = None,
        options: BlaxelSandboxClientOptions,
    ) -> SandboxSession:
        if manifest is None:
            manifest = Manifest(root=DEFAULT_BLAXEL_WORKSPACE_ROOT)
        self._validate_manifest_for_create(manifest)

        timeouts_in = options.timeouts
        if isinstance(timeouts_in, BlaxelTimeouts):
            timeouts = timeouts_in
        elif timeouts_in is None:
            timeouts = BlaxelTimeouts()
        else:
            timeouts = BlaxelTimeouts.model_validate(timeouts_in)

        session_id = uuid.uuid4()
        sandbox_name = options.name or f"agents-{session_id.hex[:12]}"

        SandboxInstance = _import_blaxel_sdk()
        create_config = _build_create_config(
            name=sandbox_name,
            image=options.image,
            memory=options.memory,
            region=options.region,
            ports=options.ports,
            env_vars=options.env_vars,
            labels=options.labels,
            ttl=options.ttl,
            manifest=manifest,
        )
        snapshot_instance = resolve_snapshot(snapshot, str(session_id))
        owned = False
        if _drive_targets(manifest):
            blaxel_sandbox, owned = await _create_with_drives(
                SandboxInstance, create_config, manifest, snapshot_instance
            )
        else:
            blaxel_sandbox = await SandboxInstance.create_if_not_exists(create_config)

        sandbox_url = _get_sandbox_url(blaxel_sandbox)
        state = BlaxelSandboxSessionState(
            session_id=session_id,
            manifest=manifest,
            snapshot=snapshot_instance,
            sandbox_name=sandbox_name,
            image=options.image,
            memory=options.memory,
            region=options.region,
            base_env_vars=dict(options.env_vars or {}),
            labels=dict(options.labels or {}),
            ttl=options.ttl,
            pause_on_exit=options.pause_on_exit,
            timeouts=timeouts,
            sandbox_url=sandbox_url,
            exposed_port_public=options.exposed_port_public,
            exposed_port_url_ttl_s=options.exposed_port_url_ttl_s,
        )
        inner = BlaxelSandboxSession.from_state(state, sandbox=blaxel_sandbox, token=self._token)
        if owned:
            inner._drive_identity = _instance_identity(blaxel_sandbox)
        elif inner._drive_session:
            inner._borrowed_on_conflict = True
        return self._wrap_session(inner, instrumentation=self._instrumentation)

    async def close(self) -> None:
        """No persistent HTTP client to close; provided for API symmetry."""

    async def __aenter__(self) -> BlaxelSandboxClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    async def delete(self, session: SandboxSession) -> SandboxSession:
        inner = session._inner
        if not isinstance(inner, BlaxelSandboxSession):
            raise TypeError("BlaxelSandboxClient.delete expects a BlaxelSandboxSession")
        if inner._drive_session:
            await inner.shutdown()
            return session
        try:
            await inner.shutdown()
        except Exception as e:
            log_tool_action_warning(logger, "Shutdown failed during delete (non-fatal)", e)
        return session

    @redact_mount_error_data
    async def resume(
        self,
        state: SandboxSessionState,
    ) -> SandboxSession:
        """Resume a sandbox from persisted state.

        When ``pause_on_exit`` is set, Blaxel automatically resumes the paused
        sandbox on connection -- this method simply reconnects by sandbox name
        via ``SandboxInstance.get()``.  If the sandbox is no longer available
        (e.g. it expired), a fresh one is created with the same configuration.
        """
        if not isinstance(state, BlaxelSandboxSessionState):
            raise TypeError("BlaxelSandboxClient.resume expects a BlaxelSandboxSessionState")
        state.assert_path_grants_rebound()
        SandboxInstance = _import_blaxel_sdk()
        blaxel_sandbox = None
        reconnected = False
        borrowed_on_conflict = False
        owned = False

        if state.pause_on_exit:
            try:
                blaxel_sandbox = await SandboxInstance.get(state.sandbox_name)
                reconnected = True
            except Exception as e:
                log_tool_action_debug(logger, "Sandbox lookup failed; recreating", e)

        if not reconnected or blaxel_sandbox is None:
            create_config = _build_create_config(
                name=state.sandbox_name,
                image=state.image,
                memory=state.memory,
                region=state.region,
                env_vars=state.base_env_vars or None,
                labels=state.labels or None,
                ttl=state.ttl,
            )
            if _drive_targets(state.manifest):
                blaxel_sandbox, owned = await _create_with_drives(
                    SandboxInstance, create_config, state.manifest, state.snapshot
                )
                borrowed_on_conflict = not owned
            else:
                blaxel_sandbox = await SandboxInstance.create_if_not_exists(create_config)

        # A saved endpoint is not authoritative for the current provider instance.
        state.sandbox_url = _get_sandbox_url(blaxel_sandbox)

        inner = BlaxelSandboxSession.from_state(state, sandbox=blaxel_sandbox, token=self._token)
        inner._borrowed_on_conflict = borrowed_on_conflict
        if inner._drive_session and (reconnected or borrowed_on_conflict):
            await inner._verify_drives()
            inner._drives_ready = True
        if reconnected or borrowed_on_conflict:
            inner._skip_start = True  # type: ignore[attr-defined]
        if owned:
            inner._drive_identity = _instance_identity(blaxel_sandbox)
        return self._wrap_session(inner, instrumentation=self._instrumentation)

    def deserialize_session_state(self, payload: dict[str, object]) -> SandboxSessionState:
        return self._deserialize_session_state_payload(payload, BlaxelSandboxSessionState)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _build_create_config(
    *,
    name: str,
    image: str | None = None,
    memory: int | None = None,
    region: str | None = None,
    ports: tuple[dict[str, Any], ...] | None = None,
    env_vars: dict[str, str] | None = None,
    labels: dict[str, str] | None = None,
    ttl: str | None = None,
    manifest: Manifest | None = None,
) -> dict[str, Any]:
    """Build the dict config accepted by ``SandboxInstance.create_if_not_exists``."""
    config: dict[str, Any] = {"name": name}

    if image:
        config["image"] = image
    if memory is not None:
        config["memory"] = memory
    resolved_region = region or os.environ.get("BL_REGION") or "us-pdx-1"
    config["region"] = resolved_region
    if labels:
        config["labels"] = labels
    if ttl:
        config["ttl"] = ttl

    # Pass base env vars for sandbox creation.  The session will re-resolve
    # manifest environment variables at exec time.
    all_envs: dict[str, str] = {}
    if env_vars:
        all_envs.update(env_vars)
    if all_envs:
        config["envs"] = [{"name": k, "value": v} for k, v in all_envs.items()]

    if ports:
        config["ports"] = list(ports)

    return config


def _get_sandbox_url(sandbox_instance: Any) -> str | None:
    """Best-effort extract the sandbox URL from a SandboxInstance."""
    # Try sandbox_instance.sandbox.metadata.url (standard path).
    sandbox_model = getattr(sandbox_instance, "sandbox", None)
    if sandbox_model is not None:
        metadata = getattr(sandbox_model, "metadata", None)
        if metadata is not None:
            url = getattr(metadata, "url", None)
            if isinstance(url, str) and url:
                return url
    # Try direct .url attribute.
    url = getattr(sandbox_instance, "url", None)
    if isinstance(url, str) and url:
        return url
    return None


def _extract_preview_url(preview: Any) -> str | None:
    """Extract URL string from a preview object, trying several attribute paths.

    Blaxel SDK returns a ``SandboxPreview`` whose URL lives at ``preview.spec.url``.
    """
    # Try spec.url first (Blaxel SDK path).
    for nested in ("spec", "status"):
        obj = getattr(preview, nested, None)
        if obj is not None:
            val = getattr(obj, "url", None)
            if isinstance(val, str) and val:
                return val
    # Try direct attributes.
    for attr in ("url", "endpoint"):
        val = getattr(preview, attr, None)
        if isinstance(val, str) and val:
            return val
    # Try the nested .preview.spec.url path.
    inner = getattr(preview, "preview", None)
    if inner is not None:
        return _extract_preview_url(inner)
    return None


def _build_ws_url(
    *,
    sandbox_url: str,
    token: str,
    session_id: str,
    cwd: str,
    cols: int = 80,
    rows: int = 24,
) -> str:
    """Build the WebSocket URL for a Blaxel terminal session."""
    base = sandbox_url.rstrip("/")
    # Rewrite only the scheme. `replace` would also rewrite an occurrence inside the path,
    # such as a proxied URL.
    if base.startswith("https://"):
        ws_base = f"wss://{base.removeprefix('https://')}"
    elif base.startswith("http://"):
        ws_base = f"ws://{base.removeprefix('http://')}"
    else:
        ws_base = base
    # Percent-encode the values. The workspace path and session id are caller-controlled and
    # may contain characters that are structural in a query string, so interpolating them
    # raw lets a path such as `/w/a&rows=1` add or override parameters, and lets a `#`
    # silently truncate the rest into a fragment. A `+` in a token would also decode back as
    # a space.
    # `/` stays literal because it is legal in a query value and keeps paths readable.
    query = urlencode(
        {
            "token": token,
            "cols": cols,
            "rows": rows,
            "sessionId": session_id,
            "workingDir": cwd,
        },
        quote_via=quote,
        safe="/",
    )
    return f"{ws_base}/terminal/ws?{query}"


__all__ = [
    "DEFAULT_BLAXEL_WORKSPACE_ROOT",
    "BlaxelSandboxClient",
    "BlaxelSandboxClientOptions",
    "BlaxelSandboxSession",
    "BlaxelSandboxSessionState",
    "BlaxelTimeouts",
]
