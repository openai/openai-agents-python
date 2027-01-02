"""Daytona Cloud v2 Linux sandboxes.

Install `openai-agents` and `daytona>=2.20,<3` together. The `openai-agents[daytona]`
extra selects SDK 0.x for the original DaytonaSandboxClient and custom API URLs.
Use separate environments for these two incompatible versions of the Daytona package.
"""

from __future__ import annotations

import asyncio
import base64
import uuid
from collections.abc import Awaitable
from contextlib import suppress
from functools import partial
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import urlsplit

from pydantic import ConfigDict, Field

from ....sandbox._mount_security import redact_mount_error_data
from ....sandbox.errors import (
    ExecTimeoutError,
    ExecTransportError,
    ExposedPortUnavailableError,
    WorkspaceArchiveReadError,
    WorkspaceReadNotFoundError,
)
from ....sandbox.manifest import Manifest
from ....sandbox.session import SandboxSession, SandboxSessionState
from ....sandbox.session.dependencies import Dependencies
from ....sandbox.session.manager import Instrumentation
from ....sandbox.session.pty_types import _settle_pty_cleanup
from ....sandbox.session.sandbox_client import BaseSandboxClient, BaseSandboxClientOptions
from ....sandbox.session.tar_workspace import retained_mount_authority_error
from ....sandbox.snapshot import NoopSnapshot, SnapshotBase, SnapshotSpec, resolve_snapshot
from ....sandbox.types import ExecResult, ExposedPortEndpoint
from ....sandbox.workspace_paths import sandbox_path_str
from .sandbox import (
    _LOCAL_SOURCE_ERROR,
    DEFAULT_DAYTONA_WORKSPACE_ROOT,
    DaytonaSandboxResources,
    DaytonaSandboxTimeouts,
    _daytona_provider_retryability,
    _daytona_timeout_error_types,
    _DaytonaPtySessionEntry,
    _DaytonaSession,
    _DaytonaSessionState,
)

_PTY_OUTPUT_LIMIT_BYTES = 1024 * 1024


class _OutputLimitExceeded(Exception):
    """The next frame would exceed the unread output budget."""


class DaytonaV2SandboxClientOptions(BaseSandboxClientOptions):
    """Settings for a Daytona Cloud Linux sandbox.

    Use `image` for a registry reference or `sandbox_snapshot_name` for a registered
    Daytona v2 image. Omit both for the platform default.
    Resources specify CPU cores and memory and disk in GiB. `auto_stop_interval` is in
    minutes and does not extend the wall-clock lifetime per start. Set `timeout_seconds`
    to allow time for the run and workspace persistence. The inherited lifetime can be
    as short as five minutes. Expiry can interrupt a run before its workspace is saved.
    Set `pause_on_exit` to keep the disk across stop and start. Processes do not survive.
    """

    model_config = ConfigDict(extra="forbid")
    type: Literal["daytona_v2"] = "daytona_v2"
    sandbox_snapshot_name: str | None = None
    image: str | None = None
    resources: DaytonaSandboxResources | None = None
    env_vars: dict[str, str] | None = None
    pause_on_exit: bool = False
    create_timeout: int = Field(default=60, gt=0)
    start_timeout: int = Field(default=60, gt=0)
    name: str | None = None
    auto_stop_interval: int = Field(default=0, ge=0)
    timeout_seconds: int | None = Field(default=None, gt=0)
    timeouts: DaytonaSandboxTimeouts = Field(default_factory=DaytonaSandboxTimeouts)
    exposed_ports: tuple[int, ...] = ()
    exposed_port_url_ttl_s: int = Field(default=3600, gt=0)


class DaytonaV2SandboxSessionState(_DaytonaSessionState):
    """Saved connection and creation settings for a v2 sandbox only."""

    type: Literal["daytona_v2"] = "daytona_v2"
    timeout_seconds: int | None = Field(default=None, gt=0)


async def _settle(operation: Awaitable[Any]) -> tuple[Any, asyncio.CancelledError | None]:
    # An accepted allocation can outlive the caller. Retain its handle for cleanup.
    task = asyncio.ensure_future(operation)
    cancelled = None
    try:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError as error:
                cancelled = error
        return task.result(), cancelled
    except Exception:
        if cancelled is not None:
            # Preserve recovery details in the exception context without printing them.
            raise cancelled from None
        raise


class DaytonaV2SandboxSession(_DaytonaSession):
    """Execution, file, terminal and snapshot operations for a v2 sandbox.

    The Linux image must provide the standard workspace utilities, including sh, tar,
    head and base64. The legacy DaytonaCloudBucketMountStrategy is v0-only.
    """

    state: DaytonaV2SandboxSessionState

    def __init__(self, *, state: DaytonaV2SandboxSessionState, sandbox: Any) -> None:
        super().__init__(state=state, sandbox=sandbox)
        self._shutdown_lock = asyncio.Lock()
        # Serialize acquisition and disposal with drains, leaving stream I/O independent.
        self._pty_lifecycle = asyncio.Lock()
        # Until first entry succeeds, rollback may undo only our own acquisition.
        self._ownership: Literal[
            "created", "attached", "started", "resumed", "active", "restored", "released"
        ] = "attached"

    async def _shutdown_backend(self) -> None:
        # Runner calls both shutdown and delete. Commit a release only after it succeeds.
        async with self._shutdown_lock:
            ownership = self._ownership
            if ownership in ("released", "restored"):
                return
            timeout = self.state.timeouts.cleanup_s
            if self._startup_failed and ownership != "active":
                if ownership == "attached":
                    return
                if ownership in ("started", "resumed"):
                    restore = self._sandbox.pause if ownership == "resumed" else self._sandbox.stop
                    await restore(timeout=timeout)
                    self._ownership = "restored"
                    return
                # Even a persistent sandbox must be deleted if its first entry failed.
                await self._sandbox.delete(timeout=timeout)
            elif self.state.pause_on_exit:
                await self._sandbox.stop(timeout=timeout)
            else:
                await self._sandbox.delete(timeout=timeout)
            self._ownership = "released"

    async def _ensure_ready(self) -> None:
        from daytona.v2 import RequestTimeoutError

        sandbox = self._sandbox
        timeout = self.state.start_timeout
        if self._ownership == "restored":
            # A previous retry may have timed out after Daytona accepted the request.
            await asyncio.wait_for(sandbox.refresh_data(), timeout)
        if sandbox.state in ("stopping", "pausing") and not sandbox.start_pending:
            # A lookup can lag behind shutdown. A failed pause returns to started.
            targets = (
                ("stopped", "paused", "started")
                if sandbox.state == "pausing"
                else ("stopped", "paused")
            )
            await sandbox.wait(until=targets, timeout=timeout)
        if sandbox.state not in ("stopped", "paused") or sandbox.start_pending:
            if sandbox.state != "started":
                await sandbox.wait(timeout=timeout)
            # A running or already pending sandbox was not started by this attempt.
            self._ownership = "attached"
            return
        paused = sandbox.state == "paused"
        start = sandbox.resume if paused else sandbox.start

        async def wake() -> None:
            try:
                await start(timeout=timeout, queue_timeout_seconds=timeout)
            except RequestTimeoutError:
                # This handle was idle before our request. Never cancel a pre-existing start.
                if sandbox.start_pending:
                    with suppress(Exception):
                        await sandbox.stop(timeout=self.state.timeouts.cleanup_s)
                raise

        _, cancelled = await _settle(wake())
        self._ownership = "resumed" if paused else "started"
        if cancelled is not None:
            await self._rollback_failed_start(retained=True)
            raise cancelled

    async def running(self) -> bool:
        try:
            await asyncio.wait_for(self._sandbox.refresh_data(), self.state.timeouts.keepalive_s)
            return bool(self._sandbox.state == "started")
        except Exception:
            return False

    async def _resolve_exposed_port(self, port: int) -> ExposedPortEndpoint:
        try:
            link = await self._sandbox.ports.signed_preview_link(
                port, expires_in_seconds=self.state.exposed_port_url_ttl_s
            )
            url = urlsplit(link.url)
            if url.scheme == "https" and url.hostname:
                return ExposedPortEndpoint(host=url.hostname, port=url.port or 443, tls=True)
        except Exception:
            # Raise below to keep signed URLs and provider details out of __context__.
            pass
        raise ExposedPortUnavailableError(
            port=port, exposed_ports=self.state.exposed_ports, reason="backend_unavailable"
        )

    async def _workspace_exec(
        self, command: str, *, timeout: int, env: dict[str, str] | None = None
    ) -> Any:
        result = await self._sandbox.exec(
            command, env=env, timeout=timeout, execution_timeout=timeout
        )
        if result.reason == "timed_out" or result.exit_code is None:
            raise TimeoutError("Daytona workspace command did not finish")
        return result

    async def _exec_internal(
        self, *command: str | Path, timeout: float | None = None
    ) -> ExecResult:
        budget = self._coerce_exec_timeout(timeout)
        env = await self._resolved_envs()
        try:
            result = await asyncio.wait_for(
                self._sandbox.exec(
                    argv=[str(c) for c in command],
                    cwd=sandbox_path_str(self.state.manifest.root),
                    env=env or None,
                    timeout=budget,
                    execution_timeout=budget,
                ),
                budget,
            )
        except asyncio.TimeoutError as error:
            raise ExecTimeoutError(command=command, timeout_s=timeout, cause=error) from error
        except Exception as error:
            if isinstance(error, _daytona_timeout_error_types()):
                raise ExecTimeoutError(command=command, timeout_s=timeout, cause=error) from error
            retryable, _ = _daytona_provider_retryability(error)
            raise ExecTransportError(command=command, retryable=retryable, cause=error) from error
        if result.reason == "timed_out":
            raise ExecTimeoutError(command=command, timeout_s=timeout)
        if result.exit_code is None:
            raise ExecTransportError(command=command, context={"reason": result.reason})
        return ExecResult(
            stdout=result.stdout.encode(), stderr=result.stderr.encode(), exit_code=result.exit_code
        )

    async def _create_folder(self, path: str) -> None:
        await self._sandbox.fs.mkdir(path)

    async def _download_file(self, path: str, timeout: int) -> bytes:
        return cast(bytes, await asyncio.wait_for(self._sandbox.fs.read_bytes(path), timeout))

    async def _upload_file(self, data: bytes, path: str, *, timeout: int) -> None:
        await asyncio.wait_for(self._sandbox.fs.write_bytes(path, data), timeout)

    async def _read_bounded(self, path: Path, *, max_bytes: int) -> bytes:
        # read_bytes rejects oversized files. Read just the requested prefix in the sandbox.
        source = await self._validate_path_access(path)
        result = await self.exec(
            "sh",
            "-c",
            'test -e "$1" || exit 44; test -f "$1" && test -r "$1" || exit 1; '
            "printf '!'; "
            '{ head -c "$2" < "$1" || echo failed >&2; } | base64',
            "read_prefix",
            sandbox_path_str(source),
            str(max_bytes),
            shell=False,
            timeout=self.state.timeouts.file_download_s,
        )
        if result.exit_code == 44:
            raise WorkspaceReadNotFoundError(path=path)
        if not result.ok() or result.stderr:
            raise OSError("Daytona prefix read failed")
        # Daytona evicts the oldest log frames. A surviving suffix can still be valid base64.
        if not result.stdout.startswith(b"!"):
            raise WorkspaceArchiveReadError(
                path=path, context={"reason": "bounded_read_wire_limit"}
            )
        return base64.b64decode(b"".join(result.stdout[1:].split()), validate=True)[:max_bytes]

    async def _launch_pty_process(
        self,
        entry: _DaytonaPtySessionEntry,
        cmd_str: str,
        cwd: str,
        envs: dict[str, str],
        exec_timeout: float,
    ) -> None:
        from daytona.v2 import TerminalSize

        if entry.tty:
            launch = self._sandbox.pty.attach(
                cmd_str,
                terminal=TerminalSize(cols=80, rows=24),
                cwd=cwd,
                env=envs or None,
                execution_timeout=exec_timeout,
            )
        else:
            launch = self._sandbox.process.start(
                cmd_str, cwd=cwd, env=envs or None, execution_timeout=exec_timeout
            )
        entry.pty_handle, cancelled = await _settle(launch)
        if cancelled is not None:
            raise cancelled
        entry.worker_task = asyncio.create_task(self._read_process(entry))

    async def _read_process(self, entry: _DaytonaPtySessionEntry) -> None:
        handle = entry.pty_handle
        pending = entry.pending_output

        def append(chunk: bytes) -> None:
            if len(chunk) > _PTY_OUTPUT_LIMIT_BYTES - len(pending):
                raise _OutputLimitExceeded
            pending.extend(chunk)

        try:
            if entry.tty:
                async for chunk in handle:
                    append(chunk)
                handle = handle.handle
            else:
                async for event in handle.stream_logs(encoding="base64"):
                    if event.type == "log":
                        data = event.frame.data
                        # Reject oversized frames before allocating a decoded copy.
                        remaining = _PTY_OUTPUT_LIMIT_BYTES - len(pending)
                        if len(data) > 4 * ((remaining + 2) // 3):
                            raise _OutputLimitExceeded
                        append(base64.b64decode(data))
            entry.exit_code = (await handle.wait()).exit_code
        except _OutputLimitExceeded:
            entry.failure = "output_limit_exceeded"
            pending.clear()
            # The caller may never poll again. Stop the process and retain only the failure.
            await self._close_pty_process(entry)
            entry.pty_handle = None
        except Exception:
            # A real exit can lack a code. Record failure without retaining provider data.
            entry.failure = "process_stream_failed"
        finally:
            entry.output_closed.set()

    async def _collect_pty_output(
        self,
        *,
        entry: _DaytonaPtySessionEntry,
        yield_time_ms: int,
        max_output_tokens: int | None,
    ) -> tuple[bytes, int | None, bool]:
        # Keep all unread bytes in the bounded buffer until the caller can take delivery.
        with suppress(asyncio.TimeoutError):
            await asyncio.wait_for(entry.output_closed.wait(), timeout=yield_time_ms / 1000)
        # Drain without waiting so the shared collector handles truncation and UTF-8 carry.
        entry.output_chunks.append(bytes(entry.pending_output))
        entry.pending_output.clear()
        result = await super()._collect_pty_output(
            entry=entry, yield_time_ms=0, max_output_tokens=max_output_tokens
        )
        if entry.output_chunks:
            entry.pending_output.extend(entry.output_chunks.popleft())
        return result

    async def _send_pty_input(self, entry: _DaytonaPtySessionEntry, chars: str) -> None:
        if entry.failure is not None:
            return
        try:
            await entry.pty_handle.write(chars)
        except Exception:
            # Finalization handles a reader failure that raced with this write.
            if entry.failure is None:
                raise

    async def pty_terminate_all(self) -> None:
        async with self._pty_lifecycle:
            await _settle_pty_cleanup(super().pty_terminate_all())

    async def _terminate_pty_entry(self, entry: _DaytonaPtySessionEntry) -> None:
        # Pruning and natural completion also detach entries before awaiting cleanup.
        await _settle_pty_cleanup(super()._terminate_pty_entry(entry))

    async def _close_pty_process(self, entry: _DaytonaPtySessionEntry) -> None:
        # An overflow, a poll and session shutdown can all observe the same process.
        if entry.close_task is None:
            entry.close_task = asyncio.create_task(self._delete_pty_process(entry))
        await _settle_pty_cleanup(entry.close_task)

    async def _delete_pty_process(self, entry: _DaytonaPtySessionEntry) -> None:
        handle = entry.pty_handle
        if handle is None:
            return
        if entry.tty:
            # Closing the connection leaves the remote process running.
            with suppress(Exception):
                await asyncio.wait_for(handle.close(), self.state.timeouts.cleanup_s)
            handle = handle.handle
        with suppress(Exception):
            await asyncio.wait_for(handle.delete(), self.state.timeouts.cleanup_s)


class _DaytonaV2SessionWrapper(SandboxSession):
    """Keep acquisition provisional through both instrumentation events."""

    _inner: DaytonaV2SandboxSession

    async def start(self) -> None:
        inner = self._inner
        if inner._ownership == "restored":
            await inner._ensure_ready()
        try:
            await super().start()
        except BaseException:
            if inner._ownership == "active":
                # A later health-check failure does not undo an earlier successful entry.
                inner._startup_failed = True
            else:
                await inner._rollback_failed_start(retained=inner._ownership != "created")
            raise
        inner._ownership = "active"
        inner._startup_failed = False


class DaytonaV2SandboxClient(BaseSandboxClient[DaytonaV2SandboxClientOptions]):
    """Daytona Cloud v2 client. Install `daytona>=2.20,<3` with the base Agents SDK.

    Use `SandboxRunConfig(client=client, options=DaytonaV2SandboxClientOptions())`.
    If the create response is lost, the client repeats the same request once with
    the same idempotency key. Even after cancellation this can allocate a sandbox
    if the first request never arrived. Cleanup deletes a recovered sandbox on cancellation.
    Use one client per event loop and close it with `async with` or `await client.close()`.
    Serialize runs that resume the same state. Each resumed session owns its sandbox.
    """

    backend_id = "daytona_v2"
    supports_default_options = True

    def __init__(
        self,
        *,
        api_key: str | None = None,
        instrumentation: Instrumentation | None = None,
        dependencies: Dependencies | None = None,
    ) -> None:
        try:
            from daytona import AsyncDaytona, DaytonaConfig
            from daytona.v2 import QueueTimeoutError
        except ImportError as error:
            raise ImportError(
                "DaytonaV2SandboxClient requires 'daytona>=2.20,<3'. Install it with "
                "the base openai-agents package without the legacy [daytona] extra."
            ) from error
        # QueueTimeoutError was introduced with the server-side capacity budgets.
        _ = QueueTimeoutError
        self._daytona: Any = AsyncDaytona(DaytonaConfig(api_key=api_key))
        self._instrumentation = (
            instrumentation if instrumentation is not None else Instrumentation()
        )
        self._dependencies = dependencies

    async def __aenter__(self) -> DaytonaV2SandboxClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    async def close(self) -> None:
        await self._daytona.close()

    def _wrap_v2_session(self, inner: DaytonaV2SandboxSession) -> SandboxSession:
        return _DaytonaV2SessionWrapper(
            inner, instrumentation=self._instrumentation, dependencies=self._resolve_dependencies()
        )

    @redact_mount_error_data
    async def create(
        self,
        *,
        snapshot: SnapshotSpec | SnapshotBase | None = None,
        manifest: Manifest | None = None,
        options: DaytonaV2SandboxClientOptions | None = None,
    ) -> SandboxSession:
        if options is None:
            options = DaytonaV2SandboxClientOptions()
        if not isinstance(options, DaytonaV2SandboxClientOptions):
            raise TypeError("DaytonaV2SandboxClient requires DaytonaV2SandboxClientOptions")
        if manifest is None:
            manifest = Manifest(root=DEFAULT_DAYTONA_WORKSPACE_ROOT)
        self._validate_manifest_for_create(manifest)
        session_id = uuid.uuid4()
        state = DaytonaV2SandboxSessionState(
            session_id=session_id,
            manifest=manifest,
            snapshot=resolve_snapshot(snapshot, str(session_id)),
            sandbox_id="",
            base_env_vars=dict(options.env_vars or {}),
            **options.model_dump(exclude={"env_vars"}),
        )
        return await self._create_session(state)

    async def _create_session(self, state: DaytonaV2SandboxSessionState) -> SandboxSession:
        from daytona.v2 import (
            Resources,
            SandboxCreateConnectionError,
            SandboxCreateRequestTimeoutError,
            SandboxTerminalStateError,
        )

        api = self._daytona.v2
        image = state.sandbox_snapshot_name
        if image is not None and state.image is not None:
            raise ValueError("Specify either image or sandbox_snapshot_name")
        if state.image is not None:
            image = (await api.images.pull(state.image, timeout=state.create_timeout)).id
        resources = None
        if state.resources is not None:
            r = state.resources
            resources = Resources(
                cpu=r.cpu,
                memory_mib=r.memory * 1024 if r.memory is not None else None,
                disk_mib=r.disk * 1024 if r.disk is not None else None,
            )
        policy: dict[str, int | str] = {}
        action = "stop" if state.pause_on_exit else "delete"
        if state.pause_on_exit or state.timeout_seconds is not None:
            # A persistent sandbox can otherwise auto-pause and reject stop() at shutdown.
            policy["on_timeout"] = action
        if state.timeout_seconds is not None:
            policy["timeout_seconds"] = state.timeout_seconds
        if state.auto_stop_interval:
            policy.update(idle_expiry_seconds=60 * state.auto_stop_interval, on_idle_timeout=action)

        # Bind the resolved image, settings and key once per logical allocation.
        request = partial(
            api.create,
            image,
            name=state.name,
            env=state.base_env_vars or None,
            resources=resources,
            persistent=state.pause_on_exit,
            lifecycle_policy=policy or None,
            idempotency_key=uuid.uuid4().hex,
            wait_seconds=0,
            create_timeout_seconds=state.create_timeout,
        )

        async def allocate() -> Any:
            try:
                try:
                    return await request()
                except (SandboxCreateConnectionError, SandboxCreateRequestTimeoutError):
                    # The first POST may have succeeded. Recover its handle even on cancellation.
                    return await request()
            except SandboxTerminalStateError as error:
                # The POST can report a failed allocation before returning a handle.
                if error.state == "error" and error.sandbox_id:
                    with suppress(Exception):
                        await api.delete(error.sandbox_id, timeout=state.timeouts.cleanup_s)
                raise

        # Acquire the handle before waiting so cancellation can delete a queued allocation.
        sandbox, cancelled = await _settle(allocate())
        try:
            if cancelled is not None:
                raise cancelled
            if sandbox.state != "started":
                await sandbox.wait(timeout=state.create_timeout)
            if sandbox.state != "started":
                raise TimeoutError("Daytona sandbox did not start")
            state.sandbox_id = sandbox.id
            state.workspace_root_ready = False
            state._mount_authority_rebound = False
            inner = DaytonaV2SandboxSession(state=state, sandbox=sandbox)
            inner._ownership = "created"
            return self._wrap_v2_session(inner)
        except BaseException:
            with suppress(Exception):
                await _settle(sandbox.delete(timeout=state.timeouts.cleanup_s))
            raise

    @redact_mount_error_data
    async def resume(self, state: SandboxSessionState) -> SandboxSession:
        from daytona.v2 import NotFoundError

        if not isinstance(state, DaytonaV2SandboxSessionState):
            raise TypeError("DaytonaV2SandboxClient requires v2 session state")
        state.assert_path_grants_rebound()
        if state._requires_local_read(only_ephemeral=True):
            raise ValueError(_LOCAL_SOURCE_ERROR)
        try:
            sandbox = await self._daytona.v2.get(state.sandbox_id)
        except NotFoundError:
            sandbox = None
        if sandbox is None or sandbox.state in ("destroying", "destroyed"):
            if isinstance(state.snapshot, NoopSnapshot) and state._requires_local_read():
                raise ValueError(_LOCAL_SOURCE_ERROR)
            return await self._create_session(state.model_copy())
        if error := retained_mount_authority_error(state):
            raise error
        inner = DaytonaV2SandboxSession(state=state.model_copy(), sandbox=sandbox)
        wrapped = self._wrap_v2_session(inner)
        await inner._ensure_ready()
        inner._set_start_state_preserved(True, system=True)
        return wrapped

    async def delete(self, session: SandboxSession) -> SandboxSession:
        if not isinstance(session._inner, DaytonaV2SandboxSession):
            raise TypeError("DaytonaV2SandboxClient requires a v2 session")
        await session._inner.shutdown()
        return session

    def deserialize_session_state(self, payload: dict[str, object]) -> SandboxSessionState:
        return self._deserialize_session_state_payload(payload, DaytonaV2SandboxSessionState)
