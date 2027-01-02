from __future__ import annotations

import asyncio
import copy
import hashlib
import io
import os
import stat
import sys
import threading
import unicodedata
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Iterator
from contextlib import aclosing, asynccontextmanager, contextmanager, nullcontext, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path, PurePosixPath
from typing import Any, Generic, Literal, cast

from .._run_state_agent_identity import (
    _allocate_unique_agent_identity,
    _build_agent_identity_map,
    _declared_handoff_conflicts,
    _has_declared_targets,
    _iter_agent_graph,
)
from ..agent import Agent
from ..exceptions import (
    UserError,
    _AgentToolCheckpointError,
    _raise_data_redacted_error,
    _SandboxSnapshotConflictError,
)
from ..logger import log_tool_action_warning, logger
from ..run_config import RunConfig, SandboxArchiveLimits, SandboxConcurrencyLimits, SandboxRunConfig
from ..run_context import TContext
from ..run_internal.run_cancellation import (
    _in_run_scope,
    _owner_cancelled,
    _raise_if_stopped,
    _run_cleanup,
)
from ..run_state import RunState, _existing_child_state, _retirement_source
from ..tracing import custom_span, get_current_trace
from ..tracing.context import TraceCtxManager
from ._mount_security import (
    _manifest_has_configured_mount_authority,
    _replace_protected_mount_error,
    _validate_manifest_mount_provenance,
    redact_mount_error_data,
    redact_mount_validation_error_data_sync,
    sanitize_manifest_mount_authority,
    validate_manifest_mount_credential_boundaries,
)
from .capabilities import Capability
from .entries import BaseEntry, Dir, File, Mount, resolve_workspace_path
from .manifest import Manifest
from .sandbox_agent import SandboxAgent
from .session.base_sandbox_session import BaseSandboxSession
from .session.dependencies import Dependencies
from .session.manifest_application import _ephemeral_entries
from .session.sandbox_client import BaseSandboxClient
from .session.sandbox_session import SandboxSession
from .session.sandbox_session_state import SandboxSessionState
from .session.snapshot_lifecycle import _close_best_effort
from .snapshot import LocalSnapshot, NoopSnapshotSpec, RemoteSnapshot, SnapshotBase, SnapshotSpec
from .snapshot_defaults import resolve_default_local_snapshot_spec
from .types import User
from .util.blocking_io import run_blocking_workspace_io
from .util.tar_utils import UnsafeTarMemberError, _raise_if_windows_member_path
from .workspace_paths import linux_mount_path_identity


def _archive_name_key(name: str) -> str:
    return unicodedata.normalize("NFD", name).casefold()


def _archive_lookup_path(path: Path) -> Path:
    # A missing directory before '..' will exist by the time persist replaces the leaf.
    return path.parent.resolve() / path.name if ".." in path.parts else path


def _archive_candidate_keys(path: Path) -> Iterator[str | tuple[int, int]]:
    # New entries have only a name. Existing aliases such as Windows 8.3 names
    # can have different spellings, but share identity without following the leaf.
    yield _archive_name_key(path.name)
    try:
        entry = _archive_lookup_path(path).lstat()
    except (OSError, RuntimeError):
        return
    yield entry.st_dev, entry.st_ino


def _archive_read_entries(paths: Iterable[Path]) -> Iterator[Path]:
    # Replacing any component of a restore path can break the read. Visit parents of
    # link targets too, without resolving away an intermediate directory symlink.
    pending = list(paths)
    seen: set[tuple[str, ...]] = set()
    while pending:
        path = pending.pop()
        if path.parts in seen:
            continue
        seen.add(path.parts)
        yield path
        if path.parent != path:
            pending.append(path.parent)
        try:
            path = _archive_lookup_path(path)
            if path.is_symlink():
                pending.append(path.parent.resolve() / path.readlink())
        except (OSError, RuntimeError):
            # An inactive archive may be unavailable on this worker.
            continue


def _archive_entry(path: Path) -> os.stat_result | None:
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def _archive_parent_key(parent: Path) -> tuple[int, int, tuple[str, ...]]:
    # Two mount paths can share an existing ancestor even before persist creates its children.
    missing: list[str] = []
    while True:
        try:
            directory = parent.stat()
            return directory.st_dev, directory.st_ino, tuple(missing)
        except (FileNotFoundError, NotADirectoryError):
            # A retained path may sit below a non-directory on the current worker.
            if parent == parent.parent:
                raise
            missing.append(_archive_name_key(parent.name))
            parent = parent.parent


def _same_archive_entry(a: Path, b: Path) -> bool:
    # Persist creates missing parents and replaces the final entry without following it.
    if a.parts == b.parts:
        return True
    try:
        left, right = a.parent.resolve(), b.parent.resolve()
        if left.parts != right.parts and _archive_parent_key(left) != _archive_parent_key(right):
            return False
        if a.name == b.name:
            return True
        a, b = left / a.name, right / b.name
        # One missing spelling proves the names differ. Two missing spellings cannot
        # establish that without a probe write, so reject the ambiguous pair.
        entry, other = _archive_entry(a), _archive_entry(b)
        if entry is None or other is None:
            return entry is other
        if not os.path.samestat(entry, other):
            return False
    except (OSError, RuntimeError):
        return True

    if entry.st_nlink > 1:
        try:
            # Windows lists the long names. Expand short aliases only for regular files
            # so a symlink's target cannot be mistaken for the entry being replaced.
            if stat.S_ISREG(entry.st_mode):
                a, b = a.resolve(strict=True), b.resolve(strict=True)
                if a.name == b.name:
                    return True
            # Only distinct names listed together prove these are independent hard links.
            names = {_archive_name_key(a.name), _archive_name_key(b.name)}
            exact = len(names) == 1
            if exact:
                names = {a.name, b.name}
            with os.scandir(a.parent) as entries:
                for item in entries:
                    names.discard(item.name if exact else _archive_name_key(item.name))
                    if not names:
                        return False
        except (OSError, RuntimeError):
            # Treat the names as conflicting if lookup fails before we can prove they are distinct.
            pass
    return True


def _supports_trace_spans() -> bool:
    current_trace = get_current_trace()
    return current_trace is not None and current_trace.export() is not None


def _select_cleanup_error(previous: BaseException | None, error: BaseException) -> BaseException:
    """Keep the first failure of each priority while finishing all owned cleanup."""
    if previous is None:
        return error
    if isinstance(error, Exception):
        return previous
    if isinstance(previous, Exception):
        return error
    # A process exit or interrupt takes precedence even over a pending task cancellation.
    if isinstance(previous, asyncio.CancelledError) and not isinstance(
        error, asyncio.CancelledError
    ):
        return error
    return previous


def _same_workspace(left: str, right: str) -> bool:
    try:
        return Path(left).samefile(right)
    except FileNotFoundError:
        return Path(left).resolve() == Path(right).resolve()


def _shared_root(payload: dict[str, object]) -> str | None:
    if payload.get("type") == "unix_local" and payload.get("workspace_root_owned") is False:
        manifest = payload.get("manifest")
        if isinstance(manifest, dict) and isinstance(root := manifest.get("root"), str):
            return root
    return None


@dataclass
class _SharedWorkspace:
    """Coordinate one UnixLocal root and snapshot within a delegated run."""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    started: bool = False
    fork: SnapshotBase | None = None
    # Only declarations and names observed at startup have deletion protection.
    # A file created and removed between observations is indistinguishable from a new input.
    initialized_paths: set[Path] | None = None
    handoff_incomplete: bool = False

    async def add_handoff_files(
        self, archives: Iterable[_WorkspaceArchive], session: BaseSandboxSession, manifest: Manifest
    ) -> None:
        """Seed new inputs only when we know the history of this fresh shared root."""
        from .sandboxes.unix_local import UnixLocalSandboxSession

        assert isinstance(session, UnixLocalSandboxSession)
        initialized = self.initialized_paths
        runtime = list(_ephemeral_entries(manifest))
        # Only Dir reapplies its children as part of the selected entry.
        runtime_dirs = {path for path, entry in runtime if isinstance(entry, Dir)}
        # A temporary destination can alias a durable name on a case- or normalization-
        # insensitive volume even though the tar exclusion would use its exact spelling.
        excluded = session._workspace_archive_exclusions()
        temporary = {path for path, _ in runtime} | excluded
        temporary_paths = {Path(_archive_name_key(p.as_posix())) for p in temporary}
        temporary_names = {p.parts[0] for p in temporary_paths if p.parts}
        live = set(await run_blocking_workspace_io(os.listdir, manifest.root))
        reserved = {_archive_name_key(name) for name in live}
        reserved.update(_archive_name_key(p.parts[0]) for p in initialized or () if p.parts)
        additions: list[tuple[Path, File]] = []
        for path, entry in manifest.iter_entries():
            if (
                entry.ephemeral
                or isinstance(entry, Mount)
                or any(parent in runtime_dirs for parent in path.parents)
            ):
                continue
            if len(path.parts) != 1 or type(entry) is not File:
                if initialized is not None and path in initialized:
                    continue
                # LocalDir copies files that are not individually listed in the manifest.
                if type(entry) is File and len(path.parts) > 1:
                    nested = Path(_archive_name_key(path.as_posix()))
                    if any(session._workspace_relpaths_overlap(nested, p) for p in temporary_paths):
                        raise UserError("Persistent and ephemeral shared UnixLocal inputs overlap.")
                    if await run_blocking_workspace_io(session._has_handoff_file, path):
                        continue
                raise UserError(
                    "A shared UnixLocal handoff can only add File entries at the workspace root. "
                    "Declare other inputs on the routing agent or use a separate workspace."
                )
            key = _archive_name_key(path.name)
            if Path() in excluded or key in temporary_names:
                raise UserError("Persistent and ephemeral shared UnixLocal inputs overlap.")
            dest = resolve_workspace_path(manifest.root, path)
            if dest.is_symlink() or (dest.exists() and not dest.is_file()):
                raise UserError("A shared UnixLocal file input requires a regular file.")
            if path.name in live or (initialized is not None and path in initialized):
                # Keep live edits and preserve deletions of known inputs.
                continue
            # A live ancestor may have deleted files before delegation, and two absent
            # spellings can refer to one deleted file on case-insensitive volumes.
            if initialized is None or key in reserved:
                raise UserError(
                    "Cannot safely merge this persistent entry into a shared UnixLocal workspace. "
                    "Declare it on the routing agent or use a separate workspace."
                )
            # A literal backslash in a POSIX Path would make the saved tar unrestorable.
            try:
                _raise_if_windows_member_path(path.name)
            except UnsafeTarMemberError:
                raise UserError(
                    "A shared UnixLocal file name must be restorable from tar."
                ) from None
            additions.append((dest, entry))
            reserved.add(key)

        if not additions:
            return
        # Reserve local snapshot destinations and any parents that persist may need to create.
        paths = {a.snapshot._path() for a in archives if isinstance(a.snapshot, LocalSnapshot)}
        candidates = {_archive_name_key(dest.name): dest for dest, _ in additions}
        for archive_entry in _archive_read_entries(paths):
            candidate = candidates.get(_archive_name_key(archive_entry.name))
            if candidate is not None and _same_archive_entry(candidate, archive_entry):
                raise UserError("A shared UnixLocal file input conflicts with a snapshot path.")
        # UnixLocal archives the root itself without following symlinks.
        if await run_blocking_workspace_io(Path(manifest.root).is_symlink):
            raise UserError("A shared UnixLocal handoff cannot add files to a symlink root.")
        # Resolve every requested group before publishing any files in the caller's root.
        prepared = [
            (dest, entry, await session._handoff_group_id(entry)) for dest, entry in additions
        ]
        for dest, entry, gid in prepared:
            session._install_handoff_file(dest, entry, gid)
            # Only a published file can leave another manager with a partial handoff.
            self.handoff_incomplete = True


class _SandboxSessionResources:
    def __init__(
        self,
        *,
        session: BaseSandboxSession,
        client: BaseSandboxClient[Any] | None,
        owns_session: bool,
        named_snapshot: Literal["fresh", "checkpoint"] | None = None,
        resume_parents: tuple[_WorkspaceArchive, ...] = (),
        in_batch: bool = False,
    ) -> None:
        self._session = session
        self._client = client
        self._owns_session = owns_session
        self._named_snapshot = named_snapshot
        self._resume_parents = resume_parents
        self._in_batch = in_batch
        self.workspace: _SharedWorkspace | None = None
        self.parent_saves = False
        self._cleanup_lock = asyncio.Lock()
        self._cleaned = False
        self._started = False
        self.stop_completed = False

    @property
    def session(self) -> BaseSandboxSession:
        return self._session

    @property
    def state(self) -> SandboxSessionState:
        return self._session.state

    @property
    def can_persist(self) -> bool:
        # Scoped cleanup may release an acquired session that never finished starting.
        return self._started or (
            not self._in_batch and not self._resume_parents and not _in_run_scope()
        )

    @property
    def snapshot_for_save(self) -> SnapshotBase | None:
        session = self._session
        inner = session._inner if isinstance(session, SandboxSession) else session
        if not self._owns_session or not self.can_persist or inner._workspace_incomplete:
            return None
        return self.state.snapshot

    @property
    def protected_seed(self) -> SnapshotBase | None:
        session = self._session
        inner = session._inner if isinstance(session, SandboxSession) else session
        # A checkpoint owns its archive even when a provider reconnects without hydration.
        if self._named_snapshot == "checkpoint" or (
            self._named_snapshot == "fresh" and inner._started_from_snapshot
        ):
            return self.snapshot_for_save
        return None

    @property
    def shared_workspace(self) -> tuple[str, SnapshotBase] | None:
        if sys.platform != "win32" and self._owns_session and self.state.type == "unix_local":
            from .sandboxes.unix_local import UnixLocalSandboxSessionState

            state = self.state
            if (
                isinstance(state, UnixLocalSandboxSessionState)
                and not state.workspace_root_owned
                and isinstance(state.snapshot, (LocalSnapshot, RemoteSnapshot))
            ):
                return state.manifest.root, state.snapshot
        return None

    async def ensure_started(
        self,
        *,
        joining_live_workspace: bool = False,
        handoff: Callable[[BaseSandboxSession, Manifest], Awaitable[None]] | None = None,
    ) -> None:
        if self._started and await self._session.running():
            return
        if not self._owns_session:
            _raise_if_stopped()
            if await self._session.running():
                self._started = True
                return
        # Acquired sessions are already registered for cleanup at this point.
        _raise_if_stopped()
        session = self._session
        inner = session._inner if isinstance(session, SandboxSession) else session
        snapshot = self.state.snapshot
        if isinstance(snapshot, RemoteSnapshot) and any(
            isinstance(parent.snapshot, RemoteSnapshot) and snapshot.id == parent.snapshot.id
            for parent in self._resume_parents
        ):
            # Resolve the cached startup dependency before restore can clear a preserved root.
            await session.dependencies._prime_cached_binding(snapshot.client_dependency_key)
            _WorkspaceArchive.live(session).check_resume(self._resume_parents)
            _raise_if_stopped()
        if self.workspace is not None and self.workspace.started:
            inner._workspace_join = handoff if handoff is not None else "initialized"
        elif joining_live_workspace:
            inner._workspace_join = "live"
        tracked = None
        if self.workspace is not None and self.workspace.initialized_paths is not None:
            from .sandboxes.unix_local import UnixLocalSandboxSession

            assert isinstance(inner, UnixLocalSandboxSession)
            tracked = inner
            tracked._handoff_inputs = self.workspace.initialized_paths
        try:
            await session.start()
        finally:
            if tracked is not None:
                tracked._handoff_inputs = None
            inner._workspace_join = None
        self._started = True

    @redact_mount_error_data
    async def cleanup(
        self,
        *,
        save: bool = True,
        needs_existing_fork: bool = False,
        siblings: _SiblingWorkspace | None = None,
        batch: _SiblingArchives | None = None,
    ) -> None:
        if not self._owns_session:
            return
        async with self._cleanup_lock:
            if self._cleaned:
                return
            self._cleaned = True

            # Check startup before independent cleanup masks the scope during pre-stop hooks.
            can_snapshot = save and self.can_persist
            cleanup_error: BaseException | None = None

            async def persist() -> None:
                await self._session.run_pre_stop_hooks()
                if (
                    can_snapshot
                    and not self._session._pre_stop_hooks_failed
                    and not _owner_cancelled()
                ):
                    workspace = self.workspace
                    # Hooks can wait on a sibling. Serialize capture and publication only.
                    async with workspace.lock if workspace is not None else nullcontext():
                        if _owner_cancelled() or (
                            workspace is not None and workspace.handoff_incomplete
                        ):
                            return
                        if needs_existing_fork:
                            # A sibling can join, finish or assign a fork during the hooks.
                            if workspace is not None and workspace.fork is not None:
                                self.state.snapshot = self.state.snapshot.model_copy(
                                    update={"id": workspace.fork.id}
                                )
                            elif siblings is None:
                                return
                            elif siblings.needs_capture(self._session):
                                await siblings.stage(self._session)
                                return
                        session = self._session
                        inner = session._inner if isinstance(session, SandboxSession) else session
                        if batch is not None and self.snapshot_for_save is not None:
                            inner._snapshot_saved = partial(batch.saved, session, siblings)
                        try:
                            await session.stop()
                            self.stop_completed = True
                        finally:
                            inner._snapshot_saved = None

            async def attempt(close: Callable[[], Awaitable[object]]) -> None:
                nonlocal cleanup_error
                try:
                    await close()
                except BaseException as exc:
                    cleanup_error = _select_cleanup_error(cleanup_error, exc)

            async def release() -> None:
                await attempt(self._session.shutdown)
                client, session = self._client, self._session
                if client is not None and isinstance(session, SandboxSession):
                    await attempt(lambda: client.delete(session))
                await attempt(self._session._aclose_dependencies)

            await attempt(lambda: _run_cleanup("persisting", persist))
            await _run_cleanup("protected", release)
            if cleanup_error is not None:
                raise cleanup_error


@dataclass
class _SandboxConcurrencyGuard:
    lock: threading.Lock = field(default_factory=threading.Lock)
    active_runs: int = 0


@dataclass(frozen=True)
class _LiveSessionManifestUpdate:
    processed_manifest: Manifest | None
    entries_to_apply: list[tuple[Path, BaseEntry]]


async def _joins_workspace(
    root: str,
    snapshot: object,
    peer_root: str,
    peer_snapshot: SnapshotBase | dict[str, Any],
) -> bool:
    if peer_root != root:
        if await asyncio.to_thread(_same_workspace, peer_root, root):
            raise UserError("Use the original root path to join a shared UnixLocal workspace.")
        return False
    if isinstance(peer_snapshot, dict):
        peer_snapshot = SnapshotBase.parse(peer_snapshot)
    if peer_snapshot != snapshot:
        raise UserError("Cannot join a shared UnixLocal workspace with a different snapshot.")
    return True


@dataclass(frozen=True)
class _WorkspaceArchive:
    snapshot: SnapshotBase
    namespace: object | None
    store: object | None
    shared_root: str | None
    session: BaseSandboxSession | None
    caller_owned: bool = False

    @classmethod
    def capture(
        cls,
        snapshot: SnapshotBase,
        dependencies: Dependencies | None,
        shared_root: str | None,
        *,
        session: BaseSandboxSession | None = None,
    ) -> _WorkspaceArchive:
        namespace, store = (
            dependencies._binding_identity(snapshot.client_dependency_key)
            if isinstance(snapshot, RemoteSnapshot) and dependencies is not None
            else (None, None)
        )
        return cls(snapshot, namespace, store, shared_root, session)

    @classmethod
    def from_state(
        cls,
        state: SandboxSessionState,
        dependencies: Dependencies | None,
        *,
        session: BaseSandboxSession | None = None,
    ) -> _WorkspaceArchive:
        root = (
            state.manifest.root
            if state.type == "unix_local" and getattr(state, "workspace_root_owned", None) is False
            else None
        )
        return cls.capture(
            state.snapshot, dependencies, root, session=session if root is not None else None
        )

    @classmethod
    def live(cls, session: BaseSandboxSession) -> _WorkspaceArchive:
        return cls.from_state(session.state, session.dependencies, session=session)

    def check_resume(self, parents: tuple[_WorkspaceArchive, ...]) -> None:
        if any(self.conflicts(parent) or parent.conflicts(self) for parent in parents):
            raise _AgentToolCheckpointError(
                "Cannot resume independent nested workspaces from the same snapshot."
            )

    def aliases_seed(self, other: _WorkspaceArchive) -> bool:
        child, peer = self.snapshot, other.snapshot
        if not isinstance(child, LocalSnapshot) or not isinstance(peer, LocalSnapshot):
            return False
        a, b = child._path(), peer._path()
        try:
            if a.name == b.name and _same_workspace(str(a.parent), str(b.parent)):
                return False
            left, right = _local_seed_path(child), _local_seed_path(peer)
            return left.name == right.name and _same_workspace(str(left.parent), str(right.parent))
        except (OSError, RuntimeError):
            return False

    def same_source(self, other: _WorkspaceArchive) -> bool:
        child, peer = self.snapshot, other.snapshot
        if isinstance(child, LocalSnapshot) and isinstance(peer, LocalSnapshot):
            return (
                child.id == peer.id and _same_workspace(str(child.base_path), str(peer.base_path))
            ) or self.aliases_seed(other)
        return self._same_remote_entry(other)

    def shares_workspace(self, other: _WorkspaceArchive) -> bool:
        if self.shared_root is None or other.shared_root is None:
            return False
        try:
            return _same_workspace(self.shared_root, other.shared_root) and self.same_source(other)
        except (OSError, RuntimeError):
            # An inaccessible queued root cannot establish intentional sharing.
            return False

    def _same_remote_entry(self, other: _WorkspaceArchive) -> bool:
        child, peer = self.snapshot, other.snapshot
        return (
            isinstance(child, RemoteSnapshot)
            and isinstance(peer, RemoteSnapshot)
            and child.id == peer.id
            and (
                (self.store is not None and self.store is other.store)
                or (child == peer and self.namespace is other.namespace)
            )
        )

    def sibling_conflict(self, other: _WorkspaceArchive) -> bool:
        if self.shared_root is not None and self.aliases_seed(other):
            return True
        return not self.shares_workspace(other) and self.conflicts(other)

    def conflicts(self, parent: _WorkspaceArchive) -> bool:
        child, ancestor = self.snapshot, parent.snapshot
        if (
            self.shared_root is not None
            and self.shared_root == parent.shared_root
            and child == ancestor
        ):
            return False
        if self._same_remote_entry(parent):
            return True
        if isinstance(child, LocalSnapshot) and isinstance(ancestor, LocalSnapshot):
            path = child._path()
            keys = set(_archive_candidate_keys(path))
            return any(
                keys.intersection(_archive_candidate_keys(entry))
                and _same_archive_entry(path, entry)
                for entry in _archive_read_entries([ancestor._path()])
            )
        return False


@dataclass(frozen=True)
class _NestedWorkspaces:
    archives: tuple[_WorkspaceArchive, ...]
    shared: dict[tuple[str, SnapshotBase], _SharedWorkspace]
    peers: tuple[RunState[Any], ...]
    child: Agent[Any]
    reader: tuple[_SiblingArchives, int] | None


_active_manager: ContextVar[SandboxRuntimeSessionManager[Any] | None] = ContextVar(
    "_active_sandbox_manager", default=None
)
_nested_workspaces: ContextVar[_NestedWorkspaces | None] = ContextVar(
    "_nested_workspaces", default=None
)


def _sibling_snapshot_trace(disabled: bool) -> TraceCtxManager | nullcontext[None]:
    # Deferred callbacks can outlive the child trace but must still honor its opt-out.
    if not disabled:
        return nullcontext()
    return TraceCtxManager(
        workflow_name="Sandbox snapshot",
        trace_id=None,
        group_id=None,
        metadata=None,
        tracing=None,
        disabled=True,
    )


@dataclass
class _RetiredFork:
    snapshot: LocalSnapshot | RemoteSnapshot
    bindings: Dependencies
    receipt: dict[str, str]
    tracing_disabled: bool

    async def release(self) -> None:
        self.receipt.clear()
        with _sibling_snapshot_trace(self.tracing_disabled):
            async with aclosing(self.bindings.clone()) as dependencies:
                await self.snapshot._retire_sibling_snapshot(dependencies)


_retired_forks: ContextVar[list[_RetiredFork] | None] = ContextVar(
    "_retired_sibling_snapshots", default=None
)


def _resume_sibling_cleanup(state: RunState[Any], config: RunConfig) -> None:
    """Recover pending retirement when a failed session append already advanced the turn."""
    from ..run_internal.run_steps import NextStepRunAgain

    response = state._last_processed_response
    if response is None or not isinstance(state._current_step, NextStepRunAgain):
        return
    # This continuation skips the old function batch. Bind only its cleanup receipts,
    # without dispatching a tool or re-evaluating an approval or enablement callback.
    archives = _SiblingArchives()
    for run in response.functions:
        if run._sibling_fork.get("storage") != "retired":
            continue
        tool = run.function_tool
        resolve = tool._resolve_agent_tool_run_config
        if resolve is None or _retirement_source(state, tool) is None:
            continue
        child_config = resolve(config)
        try:
            archives.register(
                id(run),
                tool._agent_instance,
                child_config,
                nested_result=None,
                may_pause=False,
                receipt=run._sibling_fork,
            )
        except UserError:
            # The old storage binding is optional once the named save has succeeded.
            continue
    for peer in archives.retired:
        peer.queue_retirement()


@asynccontextmanager
async def _sibling_snapshot_cleanup(
    state: RunState[Any] | None,
    config: RunConfig,
    *,
    succeeded: Callable[[], bool] | None = None,
) -> AsyncIterator[None]:
    """Release disposable copies only after the outer runner accepts the result."""
    parent = _retired_forks.get() if _nested_workspaces.get() is not None else None
    retired: list[_RetiredFork] = []
    token = _retired_forks.set(retired)
    try:
        if state is not None:
            _resume_sibling_cleanup(state, config)
        yield
    finally:
        _retired_forks.reset(token)
    if not retired or (succeeded is not None and not succeeded()) or _owner_cancelled():
        return
    if config.tracing_disabled:
        for fork in retired:
            fork.tracing_disabled = True
    if parent is not None:
        parent.extend(retired)
        return
    for fork in retired:
        try:
            await fork.release()
        except Exception:
            # Provider errors may contain workspace details, including during dependency close.
            logger.warning("Failed to retire a temporary sandbox snapshot")


@contextmanager
def _agent_tool_archives(
    child: Agent[Any], reader: tuple[_SiblingArchives, int] | None
) -> Iterator[None]:
    manager = _active_manager.get()
    # Capture before delegation. The child may outlive its parent's cleanup.
    token = _nested_workspaces.set(
        _NestedWorkspaces(
            tuple(manager._archives()) if manager else (),
            manager._shared_workspaces if manager else {},
            manager._pending_peers() if manager else (),
            child,
            reader,
        )
        if manager is not None or reader is not None
        else None
    )
    try:
        yield
    finally:
        _nested_workspaces.reset(token)


def _local_seed_path(seed: LocalSnapshot) -> Path:
    # Reads follow links, but atomic saves replace only the named entry.
    path = seed._path().resolve()
    folded = path.with_name(_archive_name_key(path.name))
    if folded != path and folded.exists() and path.exists() and _same_archive_entry(path, folded):
        return folded
    return path


@dataclass
class _SiblingWorkspace:
    archive: _WorkspaceArchive
    readers: dict[int, _WorkspaceArchive]
    fork: str | None = None
    live: bool = True
    receipt: dict[str, str] | None = field(default=None, repr=False)
    gated: set[int] = field(default_factory=set)
    staged: tuple[SandboxSessionState, io.IOBase, Dependencies] | None = field(
        default=None, repr=False
    )
    batch: _SiblingArchives | None = field(default=None, repr=False)
    proof: uuid.UUID = field(default_factory=uuid.uuid4, repr=False)
    fallback: bool = False
    temporary_bindings: Dependencies | None = field(default=None, repr=False)
    tracing_disabled: bool = False

    def destination(self) -> str:
        # Knowing the public archive name must not reveal the proof needed to join it.
        seed = self.archive.snapshot
        binding = (
            self.proof.bytes
            + bytes([self.fallback])
            + seed.model_dump_json().encode()
            + b"\0"
            + os.fsencode(self.archive.shared_root or "")
        )
        # Bind the configured destination independently of symlink changes.
        # Separate disposable captures from legacy and durable child checkpoints.
        if self.temporary_bindings is not None:
            binding = b"temporary-sibling\0" + binding
        return hashlib.sha256(binding).hexdigest()[:32]

    def suppress_deferred_trace(self) -> None:
        # A shared capture can outlive the joining tool. Remember only its veto,
        # never a trace context or permission to enable tracing.
        self.tracing_disabled = True
        if self.receipt:
            self.receipt["suppress_cleanup_trace"] = "true"

    def queue_retirement(self) -> None:
        retired = _retired_forks.get()
        if (
            retired is not None
            and self.receipt
            and self.temporary_bindings is not None
            and isinstance(self.archive.snapshot, (LocalSnapshot, RemoteSnapshot))
        ):
            temporary = self.archive.snapshot.model_copy(update={"id": self.destination()})
            retired.append(
                _RetiredFork(
                    temporary, self.temporary_bindings, self.receipt, self.tracing_disabled
                )
            )

    def may_share_after_pause(self) -> bool:
        # A separate reader may require seed protection even if the deferred peer shares it.
        return any(
            call in self.gated
            and (self.batch is None or call in self.batch.shareable)
            and self.archive.shares_workspace(
                other
                if other.shared_root is not None
                else replace(other, shared_root=self.archive.shared_root)
            )
            for call, other in self.readers.items()
        )

    def discard(self) -> None:
        if self.staged is not None:
            with _sibling_snapshot_trace(self.tracing_disabled):
                _close_best_effort(self.staged[1])
            self.staged = None

    def needs_capture(self, session: BaseSandboxSession) -> bool:
        archive = _WorkspaceArchive.live(session)
        return not archive.shares_workspace(self.archive) or any(
            archive.sibling_conflict(other) for other in self.readers.values()
        )

    async def stage(self, session: BaseSandboxSession) -> None:
        current = _WorkspaceArchive.live(session)
        if not self.archive.shares_workspace(current) and (
            current.snapshot != self.archive.snapshot
            or current.shared_root != self.archive.shared_root
        ):
            return
        if self.fork is not None or self.batch is None or self.batch.closed:
            return
        # Let the provider settle running processes and validate the workspace before export.
        inner = session._inner if isinstance(session, SandboxSession) else session
        batch = self.batch

        def capture(archive: io.IOBase) -> None:
            # Transfer ownership before provider cleanup or instrumentation can fail.
            if batch.closed:
                _close_best_effort(archive)
                return
            self.discard()
            batch.retain(self)
            self.staged = (session.state, archive, session.dependencies)

        inner._snapshot_capture = capture
        try:
            await session.stop()
        finally:
            inner._snapshot_capture = None

    async def promote(self, bindings: Dependencies) -> None:
        # The original manifest may no longer be available. Protect provider diagnostics
        # even when a capability added the mount only during the first run.
        target = self.archive.snapshot
        source = target.model_copy(update={"id": self.fork})
        try:
            with _sibling_snapshot_trace(self.tracing_disabled):
                async with aclosing(bindings.clone()) as dependencies:
                    data = await source.restore(dependencies=dependencies)
                    try:
                        await target.persist(data, dependencies=dependencies)
                    finally:
                        _close_best_effort(data)
        except BaseException as error:
            safe_error = _replace_protected_mount_error(error)
        else:
            return
        _raise_data_redacted_error(safe_error)

    @redact_mount_error_data
    async def _publish(
        self,
        state: SandboxSessionState,
        data: io.IOBase,
        bindings: Dependencies,
        *,
        fork: bool,
        on_saved: Callable[[], None],
    ) -> None:
        self.temporary_bindings = bindings if fork else None
        destination = (
            state.snapshot.model_copy(update={"id": self.destination()}) if fork else state.snapshot
        )
        with _sibling_snapshot_trace(self.tracing_disabled):
            async with aclosing(bindings.clone()) as dependencies:
                await destination.persist(data, dependencies=dependencies)
                if destination != state.snapshot:
                    self.fork = destination.id
                    self.published(state.model_copy(update={"snapshot": destination}))
                on_saved()

    def published(self, state: SandboxSessionState, bindings: Dependencies | None = None) -> None:
        root = self.archive.shared_root
        if self.receipt is None or self.receipt or self.fork != state.snapshot.id:
            return
        seed = self.archive.snapshot
        if self.fork == self.destination():
            if self.fallback and self.batch is not None and bindings is not None:
                self.batch.fallbacks[self.fork] = (self, bindings)
            if self.temporary_bindings is not None:
                self.receipt["storage"] = "temporary"
            self.receipt.update(
                root=root or "",
                proof=self.proof.hex,
                purpose="fallback" if self.fallback else "shared",
                seed=uuid.uuid5(self.proof, seed.model_dump_json()).hex,
            )
            # Both durable and temporary copies can be promoted after another approval.
            if self.tracing_disabled:
                self.suppress_deferred_trace()


class _SiblingArchives:
    """Keep the seed readable until all independent callers have started."""

    def __init__(self) -> None:
        self.pending: dict[int, _WorkspaceArchive] = {}
        self.seeds: dict[int, _WorkspaceArchive] = {}
        self.shared: list[_SiblingWorkspace] = []
        self.gated: set[int] = set()
        self.tracing_disabled: set[int] = set()
        self.untraced_forks: set[str] = set()
        self.receipts: dict[int, dict[str, str]] = {}
        self.shareable: set[int] = set()
        self.writes: list[_WorkspaceArchive | _SiblingWorkspace] = []
        self.workspaces: list[tuple[_WorkspaceArchive, _SharedWorkspace]] = []
        self.fallbacks: dict[str, tuple[_SiblingWorkspace, Dependencies]] = {}
        self.retired: list[_SiblingWorkspace] = []
        self.closed = False

    def saved(self, session: BaseSandboxSession, peer: _SiblingWorkspace | None) -> None:
        # Record completion before shutdown or dependency cleanup can reorder writers.
        archive = _WorkspaceArchive.live(session)
        self.writes.append(archive)
        if peer is not None and (
            peer.fork == archive.snapshot.id or peer.archive.shares_workspace(archive)
        ):
            peer.discard()
            # A later joiner may be the first successful writer to the assigned fork.
            owner = peer.archive.session or session
            peer.published(session.state, owner.dependencies)

    def retain(self, workspace: _SiblingWorkspace) -> None:
        # Keep only the latest capture for a destination, plus any shared continuations.
        for earlier in self.writes:
            if (
                isinstance(earlier, _SiblingWorkspace)
                and not earlier.may_share_after_pause()
                and (
                    earlier.archive.conflicts(workspace.archive)
                    or earlier.archive.shares_workspace(workspace.archive)
                )
            ):
                earlier.discard()
        self.writes.append(workspace)

    def coordinate(self, archive: _WorkspaceArchive, default: _SharedWorkspace) -> _SharedWorkspace:
        # Reserve the effective root before the first reader suspends during startup.
        for index, (other, workspace) in enumerate(self.workspaces):
            if archive.shares_workspace(other):
                return workspace
            # A saved workspace has no live session yet. Its named or private
            # checkpoint must not be restored into two independently saved roots.
            if (other.session is None or workspace.fork is not None) and archive.same_source(other):
                raise UserError("Cannot resume a shared UnixLocal snapshot at a different root.")
            if (
                archive.shared_root is not None
                and other.shared_root is not None
                and _same_workspace(archive.shared_root, other.shared_root)
            ):
                # Only the current owner can move this root from its seed to its fork.
                if (
                    workspace is default
                    and workspace.fork is not None
                    and workspace.fork.id == archive.snapshot.id
                ):
                    self.workspaces[index] = (archive, workspace)
                    return workspace
                raise UserError(
                    "Cannot join a shared UnixLocal workspace with a different snapshot."
                )
        self.workspaces.append((archive, default))
        return default

    @staticmethod
    def _child_sessions(result: object) -> Iterator[dict[str, object]]:
        state = _existing_child_state(result)
        sandbox = (
            state._sandbox if state is not None else getattr(result, "_sandbox_resume_state", None)
        )
        if sandbox:
            entries = sandbox.get("sessions_by_agent")
            sessions = (
                entries.values() if isinstance(entries, dict) else (sandbox.get("session_state"),)
            )
            for entry in sessions:
                payload = SandboxRuntimeSessionManager._session_payload_from_entry(entry)
                if payload is not None:
                    yield payload

    async def settle(
        self, interrupted: dict[int, object], *, retained: Iterable[int], failed: Callable[[], bool]
    ) -> None:
        waiting = [archive for call, archive in self.pending.items() if call in self.gated]
        reserved = [*waiting, *(self.seeds[call] for call in interrupted)]
        # Client-only resumes can reserve a different seed. Keep the exact private ID
        # while a child still references it, even after an independent named save.
        paused = {
            snapshot["id"]
            for result in interrupted.values()
            for payload in self._child_sessions(result)
            if isinstance(snapshot := payload.get("snapshot"), dict)
            and isinstance(snapshot.get("id"), str)
        }

        def occupied(archive: _WorkspaceArchive, others: Iterable[_WorkspaceArchive]) -> bool:
            return any(
                archive.conflicts(other) or archive.shares_workspace(other) for other in others
            )

        def has_reader(archive: _WorkspaceArchive, readers: Iterable[_WorkspaceArchive]) -> bool:
            # A remaining reader can use the target of a symlink that the writer replaces.
            return any(
                archive.sibling_conflict(reader) or archive.shares_workspace(reader)
                for reader in readers
            )

        # Both staged captures and private forks compete for the same name. A join or
        # resume can write a fork again, so use stop order, never tool registration order.
        saved: list[_WorkspaceArchive] = []
        superseded_captures: set[int] = set()
        candidates: dict[int, tuple[_SiblingWorkspace, Dependencies]] = {}
        for write in reversed(self.writes):
            if isinstance(write, _SiblingWorkspace):
                # Only a successful replacement discards the preceding capture.
                if write.staged is not None and id(write) not in candidates:
                    # A capture competes only with direct saves that completed after it.
                    if occupied(write.archive, saved):
                        superseded_captures.add(id(write))
                    candidates[id(write)] = (write, write.staged[2])
            else:
                saved.append(write)
                if owner := self.fallbacks.get(write.snapshot.id):
                    candidates.setdefault(id(owner[0]), owner)

        def is_superseded(peer: _SiblingWorkspace) -> bool:
            if peer.staged is not None:
                return id(peer) in superseded_captures
            # Any direct save takes precedence over promotion of a deferred fork.
            return occupied(peer.archive, saved)

        # Only the previous winner competes without a new save. Other forks stay
        # available for their own readers until an independent save owns the name.
        peers = {id(peer): peer for peer in (*self.shared, *self.retired)}
        written = set(candidates)
        for peer, bindings in self.fallbacks.values():
            peers[id(peer)] = peer
            if peer.receipt and peer.receipt["purpose"] == "fallback":
                candidates.setdefault(id(peer), (peer, bindings))

        def retire(peer: _SiblingWorkspace) -> None:
            if peer.receipt:
                if peer.temporary_bindings is None:
                    peer.receipt.clear()
                else:
                    # Keep the cleanup obligation until the outer run succeeds.
                    peer.receipt["storage"] = "retired"

        def supersede(peer: _SiblingWorkspace) -> None:
            # Only a fresh joiner can still need the old binding.
            if peer.archive.shared_root is not None and has_reader(peer.archive, waiting):
                # A shared-only receipt already excludes promotion and uses a different ID.
                if peer.receipt and peer.fallback:
                    peer.receipt["purpose"] = "superseded"
            else:
                retire(peer)

        # Retry skips completed tools. Update the durable winner at each successful
        # write, even if a different destination later fails to publish.
        def confirm(writer: _SiblingWorkspace, *, named: bool) -> None:
            for other, _ in self.fallbacks.values():
                if not other.receipt or not occupied(other.archive, (writer.archive,)):
                    continue
                if named:
                    supersede(other)
                elif other is writer:
                    other.receipt["purpose"] = "fallback"
                else:
                    other.receipt["purpose"] = "standby"

        # Direct writes already completed in stop order. A direct named save
        # supersedes all deferred promotions for that name.
        for key, (peer, _) in reversed(candidates.items()):
            if peer.staged is None and key in written and not is_superseded(peer):
                confirm(peer, named=False)
        for peer, _ in self.fallbacks.values():
            if is_superseded(peer):
                supersede(peer)
        for peer in peers.values():
            if peer.tracing_disabled or peer.fork in self.untraced_forks:
                peer.suppress_deferred_trace()

        claimed: dict[int, _WorkspaceArchive] = {}
        promotions: list[tuple[_SiblingWorkspace, Dependencies]] = []

        def published(peer: _SiblingWorkspace, pending: bool, latest: bool) -> None:
            if latest:
                claimed[id(peer)] = peer.archive
                confirm(peer, named=not pending)
            elif peer.fallback and peer.receipt:
                peer.receipt["purpose"] = "standby"

        for key, (peer, bindings) in candidates.items():
            peers[key] = peer
            superseded = is_superseded(peer)
            latest = not superseded and not occupied(peer.archive, claimed.values())
            pending = peer.fork in paused or has_reader(peer.archive, reserved)
            # A retained output will be skipped on retry. Keep its completed save
            # on a private fork until the remaining readers have used the seed.
            if failed() and (
                key not in written
                or (
                    peer.staged is not None
                    and pending
                    and not any(self.receipts.get(call) is peer.receipt for call in retained)
                )
            ):
                continue
            if peer.staged is not None:
                if not latest and not (pending and peer.may_share_after_pause()):
                    continue
                peer.fallback = pending and not superseded
                try:
                    await peer._publish(
                        *peer.staged,
                        fork=pending,
                        on_saved=partial(published, peer, pending, latest),
                    )
                except Exception as error:
                    # Completed runs treat cleanup as best effort unless a continuation
                    # needs this workspace to resume safely.
                    if pending and peer.may_share_after_pause():
                        raise
                    log_tool_action_warning(
                        logger, "Failed to save completed sandbox workspace", error
                    )
                    continue
            elif latest:
                claimed[key] = peer.archive
                if not pending and not failed():
                    promotions.append((peer, bindings))

        # Flush captures first. Unlike a saved fork, an in-memory capture cannot
        # survive a failed promotion on a different destination.
        for peer, bindings in promotions:
            if failed():
                break
            manager = _active_manager.get()
            if manager is not None and any(
                peer.archive.conflicts(parent)
                or (not parent.caller_owned and peer.archive.shares_workspace(parent))
                for parent in manager._archives()
            ):
                raise UserError("Cannot replace a parent sandbox checkpoint.")
            await peer.promote(bindings)
            confirm(peer, named=True)

        # Retire idle and active receipts together. Only a shared workspace can
        # still need its original owner after an independent save took the name.
        for key, peer in peers.items():
            if not peer.receipt:
                continue
            superseded = is_superseded(peer) or peer.receipt["purpose"] == "superseded"
            # On retry only a successful replacement may displace a prior fallback.
            if failed() and not superseded and not occupied(peer.archive, claimed.values()):
                continue
            # A joiner can update a standby fork before its end hook fails.
            # Keep the new winner for promotion when the response is retried.
            if failed() and key in claimed and peer.staged is None and not superseded:
                continue
            if superseded:
                supersede(peer)
            elif peer.fork not in paused and not has_reader(peer.archive, reserved):
                retire(peer)
            if (
                peer.receipt.get("storage") == "retired"
                and peer.fork not in paused
                and not failed()
            ):
                peer.queue_retirement()

    def close(self) -> None:
        self.closed = True
        for write in self.writes:
            if isinstance(write, _SiblingWorkspace):
                write.discard()
        self.writes.clear()
        self.shared.clear()

    def register(
        self,
        call: int,
        agent: Agent[Any],
        run_config: RunConfig | None,
        *,
        nested_result: object | None,
        may_pause: bool,
        receipt: dict[str, str],
    ) -> None:
        config = run_config.sandbox if run_config is not None else None
        if (
            not isinstance(agent, SandboxAgent)
            or config is None
            or config.session is not None
            or (config.session_state is not None and nested_result is None)
        ):
            if receipt:
                raise UserError("Restore the original sandbox configuration for this checkpoint.")
            return
        # The parent settles the producer's archive after the child trace has ended.
        if run_config is not None and run_config.tracing_disabled:
            self.tracing_disabled.add(call)
        client = config.client
        if nested_result is not None and client is not None and client.backend_id == "unix_local":
            # Reserve paused roots before starting any new siblings.
            for payload in self._child_sessions(nested_result):
                if (root := _shared_root(payload)) is None:
                    continue
                # The issued destination already reserves its root. A nested
                # session ID must not replace that binding.
                if root == receipt.get("root"):
                    continue
                raw = payload.get("snapshot")
                if isinstance(raw, dict) and raw.get("type") in ("local", "remote"):
                    saved = _WorkspaceArchive.capture(
                        SnapshotBase.parse(raw), client._dependencies, root
                    )
                    if call in self.tracing_disabled:
                        self.untraced_forks.add(saved.snapshot.id)
                    self.coordinate(saved, _SharedWorkspace())
                    self.receipts[call] = receipt
                    self.seeds[call] = replace(saved, shared_root=None)
        # The configured seed still identifies the name reserved by a paused call.
        if not isinstance(config.snapshot, (LocalSnapshot, RemoteSnapshot)):
            if receipt:
                raise UserError("Restore the original sandbox configuration for this checkpoint.")
            return
        if isinstance(config.snapshot, LocalSnapshot):
            try:
                config.snapshot._path()
            except ValueError:
                if receipt:
                    raise UserError("Invalid sandbox checkpoint destination.") from None
                # Leave invalid IDs to the owning session rather than failing a sibling's save.
                return
        self.receipts[call] = receipt
        self.seeds[call] = _WorkspaceArchive.capture(
            config.snapshot, client._dependencies if client is not None else None, None
        )
        if receipt:
            if client is None or (receipt.get("root") and client.backend_id != "unix_local"):
                raise UserError("Restore the original sandbox client for this checkpoint.")
            if not all(isinstance(receipt.get(k), str) for k in ("proof", "root", "seed")):
                raise UserError("Invalid shared sandbox checkpoint.")
            try:
                proof = uuid.UUID(hex=receipt["proof"])
            except ValueError:
                raise UserError("Invalid shared sandbox checkpoint.") from None
            if uuid.uuid5(proof, config.snapshot.model_dump_json()).hex != receipt["seed"]:
                raise UserError("Shared sandbox checkpoint does not match its configured seed.")
            archive = replace(self.seeds[call], shared_root=receipt["root"] or None)
            if receipt.get("purpose") not in ("fallback", "standby", "shared", "superseded"):
                raise UserError("Invalid sandbox checkpoint purpose.")
            storage = receipt.get("storage")
            bindings = client._dependencies or Dependencies()
            peer = _SiblingWorkspace(
                archive,
                {},
                live=False,
                proof=proof,
                receipt=receipt,
                fallback=receipt["purpose"] != "shared",
                temporary_bindings=bindings if storage in ("temporary", "retired") else None,
                tracing_disabled=(
                    call in self.tracing_disabled or receipt.get("suppress_cleanup_trace") == "true"
                ),
            )
            peer.fork = peer.destination()
            if storage == "retired":
                self.retired.append(peer)
                return
            if receipt["purpose"] in ("fallback", "standby"):
                self.fallbacks[peer.fork] = (peer, bindings)
            if archive.shared_root is not None:
                fork = archive.snapshot.model_copy(update={"id": peer.fork})
                self.coordinate(replace(archive, snapshot=fork), _SharedWorkspace())
                self.shared.append(peer)
        if receipt or nested_result is not None:
            return
        manifest = config.manifest or agent.default_manifest
        root = None
        if client is not None and client.backend_id == "unix_local":
            dynamic = any(
                type(c).process_manifest is not Capability.process_manifest
                for c in agent.capabilities
            )
            if (
                not dynamic
                and manifest is not None
                and manifest.root != Manifest.model_fields["root"].default
            ):
                root = manifest.root
            if dynamic or root is not None:
                self.shareable.add(call)
        if may_pause:
            self.gated.add(call)
        self.pending[call] = replace(self.seeds[call], shared_root=root)

    def workspace(self, archive: _WorkspaceArchive) -> _SiblingWorkspace | None:
        return next((peer for peer in self.shared if archive.shares_workspace(peer.archive)), None)

    def started(self, call: int, resources: _SandboxSessionResources) -> _SiblingWorkspace:
        # Freeze remaining seed readers before another startup or save can complete.
        archive = self.pending.pop(call)
        peer = self.workspace(archive)
        if peer is not None:
            if call in self.tracing_disabled:
                peer.suppress_deferred_trace()
            if resources._started:
                # Earlier independent readers reserved this participant's seed at startup.
                peer.readers = self.pending.copy()
                peer.live = True
            return peer
        workspace = _SiblingWorkspace(
            replace(archive, session=resources.session),
            self.pending.copy(),
            receipt=self.receipts[call],
            tracing_disabled=call in self.tracing_disabled,
            gated=self.gated,
            batch=self,
        )
        if archive.shared_root is not None and resources._started:
            self.shared.append(workspace)
        return workspace


class SandboxRuntimeSessionManager(Generic[TContext]):
    def __init__(
        self,
        *,
        starting_agent: Agent[TContext],
        sandbox_config: SandboxRunConfig | None,
        run_state: RunState[TContext] | None,
    ) -> None:
        nested = _nested_workspaces.get()
        self._parents = nested.archives if nested is not None else ()
        self._refused_children: dict[int, tuple[dict[str, Any], Dependencies | None]] = {}
        self._peers = (
            tuple(peer for peer in nested.peers if peer is not run_state) if nested else ()
        )
        self._shared_workspaces = nested.shared if nested is not None else {}
        self._sandbox_config = sandbox_config
        self._run_state = run_state
        # All direct participants share startup coordination, even when resuming an older
        # checkpoint. Only fresh calls still need to reserve the named seed.
        reader = nested.reader if nested is not None and nested.child is starting_agent else None
        self._batch = reader[0] if reader else None
        self._sibling_reader = reader if reader and reader[1] in reader[0].pending else None
        self._sibling_workspace: _SiblingWorkspace | None = None
        resume_identity_root = starting_agent
        if (
            run_state is not None
            and run_state._starting_agent is not None
            and run_state._current_agent is not None
            and run_state._starting_agent is not run_state._current_agent
        ):
            resume_identity_root = run_state._starting_agent
        agents = (
            _build_agent_identity_map(resume_identity_root) if sandbox_config is not None else {}
        )
        if (
            sandbox_config is not None
            and sandbox_config.session is None
            and _has_declared_targets(agents)
        ):
            conflicts = _declared_handoff_conflicts(resume_identity_root, agents)
            # Agent tools run with their own workspace manager.
            if conflicts and any(
                isinstance(agent, SandboxAgent) and id(agent) in conflicts
                for agent in _iter_agent_graph(resume_identity_root, include_agent_tools=False)
            ):
                raise UserError(
                    "Cannot identify sandbox workspace owners with declared handoff targets. "
                    "Use unique names for newly reachable agents and preserve existing agent IDs."
                )
        self._stable_resume_keys_by_agent_id = {id(agent): key for key, agent in agents.items()}
        self._resources_by_agent: dict[int, _SandboxSessionResources] = {}
        self._current_agent_id: int | None = None
        self._acquired_agents: dict[int, SandboxAgent[TContext]] = {}
        self._resume_keys_by_agent_id: dict[int, str] = {}
        self._resume_source_key_by_agent_id: dict[int, str] = {}
        self._available_resumed_keys_by_name: dict[str, list[str]] | None = None
        self._claimed_resumed_keys: set[str] = set()

    @staticmethod
    def _resume_agent_base_key(agent: Agent[Any]) -> str:
        return agent.name

    @staticmethod
    def _serialize_session_entry(
        *,
        agent: Agent[Any],
        session_state: dict[str, object],
    ) -> dict[str, object]:
        return {
            "agent_name": agent.name,
            "session_state": session_state,
        }

    @property
    def enabled(self) -> bool:
        return self._sandbox_config is not None

    @property
    def current_session(self) -> BaseSandboxSession | None:
        if self._current_agent_id is None:
            return None
        resources = self._resources_by_agent.get(self._current_agent_id)
        if resources is None:
            return None
        return resources.session

    def acquire_agent(self, agent: SandboxAgent[TContext]) -> None:
        agent_id = id(agent)
        if agent_id in self._acquired_agents:
            return

        guard = getattr(agent, "_sandbox_concurrency_guard", None)
        if guard is None:
            guard = _SandboxConcurrencyGuard()
            agent._sandbox_concurrency_guard = guard
        with guard.lock:
            if guard.active_runs > 0:
                raise RuntimeError(
                    f"SandboxAgent {agent.name!r} cannot be reused concurrently across runs"
                )
            guard.active_runs += 1
        self._acquired_agents[agent_id] = agent
        self._ensure_resume_key(agent)

    @redact_mount_error_data
    async def ensure_session(
        self,
        *,
        agent: SandboxAgent[TContext],
        capabilities: list[Capability],
        is_resumed_state: bool,
    ) -> BaseSandboxSession:
        agent_id = id(agent)
        resources = self._resources_by_agent.get(agent_id)
        if resources is None:
            if _in_run_scope():
                self._current_agent_id = None
            resources = await self._create_resources(
                agent=agent,
                capabilities=capabilities,
                is_resumed_state=is_resumed_state,
            )
            self._resources_by_agent[agent_id] = resources
        # A registered session is always released. Only expose it to memory once eligible.
        self._current_agent_id = agent_id if resources.can_persist else None
        reader = self._sibling_reader
        peer = self._sibling_workspace
        if reader is not None or (peer is not None and not resources._started):
            # Capabilities can change the root. Only the created session knows the final path.
            archive = _WorkspaceArchive.live(resources.session)
            if reader is not None:
                batch, call = reader
                batch.pending[call] = archive
                peer = batch.workspace(archive)
            elif peer is not None and not archive.shares_workspace(peer.archive):
                # A handoff only inherits the destination if it joins the starting workspace.
                peer = None
            if peer is not None:
                child, owner = archive.snapshot, peer.archive.snapshot
                if (
                    isinstance(child, LocalSnapshot)
                    and isinstance(owner, LocalSnapshot)
                    and not _same_workspace(str(child.base_path), str(owner.base_path))
                ):
                    raise UserError("Shared sandbox snapshot aliases must use the same directory.")
                if peer.fork is not None:
                    resources.state.snapshot = archive.snapshot.model_copy(update={"id": peer.fork})
                    if not peer.live and not await resources.state.snapshot.restorable(
                        dependencies=resources.session.dependencies
                    ):
                        raise UserError("Shared sandbox checkpoint is unavailable.")
        shared = resources.shared_workspace
        handoff = shared is not None and any(
            other is not resources and other._started and other.shared_workspace == shared
            for other in self._resources_by_agent.values()
        )
        joining = handoff
        try:
            if shared is not None and not joining:
                for parent in self._parents:
                    if (
                        shared == (parent.shared_root, parent.snapshot)
                        and parent.session is not None
                        and await parent.session.running()
                    ):
                        joining = True
                        # A live join skips hydration even when only the child owns this save.
                        if not parent.caller_owned and _WorkspaceArchive.live(
                            resources.session
                        ).shares_workspace(parent):
                            resources.parent_saves = True
                            break
            if shared is not None and (self._parents or self._batch is not None):
                workspace = (
                    self._shared_workspaces.setdefault(shared, _SharedWorkspace())
                    if self._parents
                    else _SharedWorkspace()
                )
                if self._batch is not None:
                    workspace = self._batch.coordinate(
                        _WorkspaceArchive.live(resources.session), workspace
                    )
                resources.workspace = workspace
                # A custom root survives session deletion. Only the first participant restores it.
                async with workspace.lock:
                    if peer is not None and peer.live:
                        workspace.started = True
                    if workspace.handoff_incomplete:
                        raise UserError("A previous shared UnixLocal handoff failed to start.")
                    track_inputs = not resources._started and bool(agent.handoffs)
                    manifest = resources.state.manifest
                    if track_inputs and not workspace.started and not joining:
                        # Capture preexisting inputs before instrumented startup can delete them.
                        workspace.initialized_paths = set()
                        with suppress(FileNotFoundError):
                            names = await run_blocking_workspace_io(os.listdir, manifest.root)
                            workspace.initialized_paths.update(map(Path, names))
                    await resources.ensure_started(
                        joining_live_workspace=joining,
                        handoff=partial(workspace.add_handoff_files, self._archives())
                        if handoff
                        else None,
                    )
                    if track_inputs and workspace.initialized_paths is not None:
                        names = await run_blocking_workspace_io(os.listdir, manifest.root)
                        workspace.initialized_paths.update(map(Path, names))
                        workspace.initialized_paths.update(
                            path for path, _ in manifest.iter_entries()
                        )
                    workspace.started = True
                    workspace.handoff_incomplete = False
            else:
                await resources.ensure_started(joining_live_workspace=joining)
        finally:
            # A finish hook can fail after the workspace becomes eligible for saving.
            if reader is not None:
                self._sibling_workspace = reader[0].started(reader[1], resources)
                self._sibling_reader = None
        self._current_agent_id = agent_id
        return resources.session

    def serialize_resume_state(self) -> dict[str, object] | None:
        existing_payload = (
            copy.deepcopy(self._run_state._sandbox)
            if self._run_state is not None and isinstance(self._run_state._sandbox, dict)
            else None
        )
        if self._sandbox_config is None:
            return existing_payload
        if self._sandbox_config.session is not None:
            return None
        if self._current_agent_id is None:
            return existing_payload
        if self._sandbox_config.client is None:
            return existing_payload
        resources = self._resources_by_agent.get(self._current_agent_id)
        if resources is None:
            return existing_payload
        client = self._resolve_client()
        current_agent = self._acquired_agents.get(self._current_agent_id)
        if current_agent is None:
            return existing_payload

        sessions_by_agent = self._serialize_sessions_by_agent(client)
        return {
            "backend_id": client.backend_id,
            "current_agent_key": self._ensure_resume_key(current_agent),
            "current_agent_name": current_agent.name,
            "session_state": client.serialize_session_state(resources.state),
            "sessions_by_agent": sessions_by_agent,
        }

    @contextmanager
    def agent_tool_scope(self) -> Iterator[None]:
        active = _active_manager.set(self)
        parents = _nested_workspaces.set(None)
        try:
            yield
        finally:
            _nested_workspaces.reset(parents)
            _active_manager.reset(active)

    def _archives(self) -> Iterator[_WorkspaceArchive]:
        yield from self._parents
        config = self._sandbox_config
        if config is None:
            return
        if config.session is not None:
            yield replace(_WorkspaceArchive.live(config.session), caller_owned=True)
            return
        for resource in self._resources_by_agent.values():
            yield _WorkspaceArchive.live(resource.session)
        if config.client is None:
            return
        for entry in self._retained_session_entries(self._resources_by_agent).values():
            payload = self._session_payload_from_entry(entry)
            if payload is None:
                continue
            raw = payload.get("snapshot")
            if isinstance(raw, dict) and raw.get("type") in ("local", "remote"):
                yield _WorkspaceArchive.capture(
                    SnapshotBase.parse(raw), config.client._dependencies, _shared_root(payload)
                )

    def _pending_peers(self) -> tuple[RunState[Any], ...]:
        if self._run_state is None:
            return self._peers
        return (*self._peers, *self._run_state._child_checkpoints(active_only=True))

    def _nested_run_uses_seed(self) -> bool:
        pending = list(self._pending_peers())
        if not pending and not self._parents and not self._refused_children:
            return False
        seeds = [
            _WorkspaceArchive.live(resource.session)
            for resource in self._resources_by_agent.values()
            if resource.protected_seed is not None
        ]
        if not seeds:
            return False
        if any(
            seed.shared_root is not None
            and seed.shared_root == parent.shared_root
            and seed.snapshot == parent.snapshot
            for seed in seeds
            for parent in self._parents
        ):
            return True
        # A refused batch can also hold a newly paused result outside the state tree.
        sandboxes = self._refused_children.copy()
        while pending:
            child = pending.pop()
            pending.extend(child._child_checkpoints(active_only=True))
            if child._sandbox:
                sandboxes.setdefault(id(child._sandbox), (child._sandbox, None))
        for sandbox, bindings in sandboxes.values():
            for snapshot, root in _saved_snapshots(
                sandbox, types=("local", "remote"), defer_invalid=bool(self._refused_children)
            ):
                archive = _WorkspaceArchive.capture(snapshot, bindings, None)
                for seed in seeds:
                    # Child bindings may resolve to the same store under a different key.
                    if isinstance(snapshot, RemoteSnapshot) and isinstance(
                        seed.snapshot, RemoteSnapshot
                    ):
                        if snapshot.id != seed.snapshot.id:
                            continue
                        # A refused batch has not dispatched any child. Only a known distinct
                        # store can rule out a shared seed during the parent's failed cleanup.
                        if (
                            archive.store is None
                            or seed.store is None
                            or archive.store is seed.store
                        ):
                            return True
                        if seed.shared_root is not None and seed.shared_root == root:
                            return True
                    elif archive.conflicts(seed) or seed.conflicts(archive):
                        return True
        return False

    def _check_snapshot_destinations(self) -> None:
        snapshots = {
            agent_id: snapshot
            for agent_id, resources in self._resources_by_agent.items()
            if (snapshot := resources.snapshot_for_save) is not None
        }
        if not snapshots:
            return

        # A resumed session replaces its own entry. Untouched agents still need their archives.
        retained = self._retained_session_entries(snapshots)
        if not retained and len(snapshots) == 1:
            return

        # UnixLocal sessions with the same custom root archive one host workspace.
        # Deduplicate only the destination checks, keeping each agent's stop and resume state.
        shared: set[tuple[str, SnapshotBase]] = set()
        for agent_id in list(snapshots):
            workspace = self._resources_by_agent[agent_id].shared_workspace
            if workspace is not None:
                if workspace in shared:
                    del snapshots[agent_id]
                shared.add(workspace)

        local: dict[str | tuple[int, int], list[Path]] = {}
        remote: set[tuple[str, str]] = set()
        # Writers replace their leaf but still need every parent. Idle sessions read the leaf.
        reads = [s._path().parent for s in snapshots.values() if isinstance(s, LocalSnapshot)]

        def register_local(path: Path, *, writing: bool) -> bool:
            for key in _archive_candidate_keys(path):
                paths = local.setdefault(key, [])
                if writing and any(_same_archive_entry(path, other) for other in paths):
                    return True
                paths.append(path)
            return False

        def register(snapshot: SnapshotBase, *, writing: bool) -> None:
            if isinstance(snapshot, LocalSnapshot):
                path = snapshot._path()
                if not writing:
                    reads.append(path)
                    return
                conflict = register_local(path, writing=True)
            elif isinstance(snapshot, RemoteSnapshot):
                destination = snapshot.client_dependency_key, snapshot.id
                conflict = writing and destination in remote
                remote.add(destination)
            else:
                return
            if conflict:
                raise _SandboxSnapshotConflictError(
                    "Separate sandbox workspaces cannot save to the same snapshot. "
                    "Use LocalSnapshotSpec or RemoteSnapshotSpec for distinct snapshots, "
                    "or provide a shared live sandbox session."
                )

        writer_types = {
            s.type for s in snapshots.values() if isinstance(s, (LocalSnapshot, RemoteSnapshot))
        }
        for entry in retained.values():
            payload = self._session_payload_from_entry(entry)
            if payload is None:
                continue
            raw = payload.get("snapshot")
            if isinstance(raw, dict) and raw.get("type") in writer_types:
                snapshot = SnapshotBase.parse(raw)
                if (_shared_root(payload), snapshot) in shared:
                    continue
                register(snapshot, writing=False)

        for path in _archive_read_entries(reads):
            register_local(path, writing=False)
        for writer in snapshots.values():
            register(writer, writing=True)

    async def cleanup(
        self, *, failed: bool = False, recoverable: bool = False
    ) -> dict[str, object] | None:
        should_trace_cleanup = bool(self._resources_by_agent)
        span_cm = (
            custom_span(
                "sandbox.cleanup_sessions",
                data={"session_count": len(self._resources_by_agent)},
            )
            if should_trace_cleanup and _supports_trace_spans()
            else nullcontext(None)
        )
        with span_cm:
            cleanup_error: BaseException | None = None
            release_error: Exception | None = None
            try:
                # Validate the whole save before the first stop, but always release every session.
                protected: set[_SandboxSessionResources] = set()
                assigned: set[_SandboxSessionResources] = set()
                ancestor_conflicts: set[_SandboxSessionResources] = set()
                siblings = self._sibling_workspace
                incoming: dict[str, object] | None = None
                shared_forks: dict[tuple[str, SnapshotBase], _SandboxSessionResources] = {}
                try:
                    self._check_snapshot_destinations()
                    # Moving one nested participant alone could hide a collision or
                    # let a paused peer restore stale files over the shared workspace.
                    if (
                        failed
                        and recoverable
                        and self._run_state is not None
                        and self._run_state._sandbox is not None
                        and self._nested_run_uses_seed()
                    ):
                        incoming = copy.deepcopy(self._run_state._sandbox)
                        # The failed attempt may have advanced beyond these saved files.
                        self._run_state._terminal_unrecoverable = True
                        recoverable = False
                    if failed or self._parents or siblings is not None:
                        # Only sessions sharing one UnixLocal workspace can share a destination.
                        forks: dict[SnapshotBase, SnapshotBase] = {}
                        shared_seeds = {
                            r.shared_workspace
                            for r in self._resources_by_agent.values()
                            if failed
                            and r.protected_seed is not None
                            and r.shared_workspace is not None
                        }
                        for resources in self._resources_by_agent.values():
                            seed = resources.snapshot_for_save
                            if seed is None:
                                continue
                            conflict = False
                            if self._parents:
                                archive = _WorkspaceArchive.live(resources.session)
                                conflict = any(
                                    archive.conflicts(parent) for parent in self._parents
                                )
                            shared = None
                            sibling_conflict = False
                            if siblings is not None and not resources.parent_saves:
                                archive = _WorkspaceArchive.live(resources.session)
                                # A private workspace can own a fallback without admitting joiners.
                                if (
                                    resources.session is siblings.archive.session
                                    or archive.shares_workspace(siblings.archive)
                                ):
                                    shared = siblings
                                sibling_conflict = (
                                    shared is not None and shared.fork is not None
                                ) or any(
                                    archive.sibling_conflict(other)
                                    for other in siblings.readers.values()
                                )
                            if (
                                not conflict
                                and not sibling_conflict
                                and not (
                                    failed
                                    and (
                                        resources.protected_seed
                                        or resources.shared_workspace in shared_seeds
                                    )
                                )
                            ):
                                continue
                            if conflict:
                                ancestor_conflicts.add(resources)
                            protected.add(resources)
                            if not recoverable and (
                                failed or shared is None or shared.fork is None
                            ):
                                continue
                            if seed not in forks:
                                if shared is not None and shared.fork is None and not failed:
                                    # Reserve the parent archive for its owner.
                                    shared.fallback = not conflict
                                destination = (
                                    shared.fork or shared.destination()
                                    if shared is not None and not failed
                                    else str(uuid.uuid4())
                                )
                                fork = seed.model_copy(update={"id": destination})
                                workspace = resources.workspace
                                if conflict and workspace is not None:
                                    if workspace.fork is None:
                                        workspace.fork = fork
                                    fork = workspace.fork
                                if shared is not None and not failed:
                                    shared.fork = fork.id
                                    if workspace is not None and self._batch is not None:
                                        # Queued and already running peers share the destination.
                                        workspace.fork = fork
                                        self._batch.coordinate(
                                            replace(shared.archive, snapshot=fork), workspace
                                        )
                                forks[seed] = fork
                            assigned.add(resources)
                            if (key := resources.shared_workspace) is not None:
                                shared_forks[key] = resources
                            resources.state.snapshot = forks[seed]
                        if forks:
                            self._check_snapshot_destinations()
                except BaseException as exc:
                    # Defer cancellation and process exits to run cleanup for every session.
                    cleanup_error = exc
                # A rejected handoff must not seed a retry through this manager's router.
                # An enclosing manager can still handle the rejection and save its own work.
                incomplete_workspaces = {
                    id(r.workspace)
                    for r in self._resources_by_agent.values()
                    if r.workspace is not None and r.workspace.started and not r._started
                }
                save = cleanup_error is None
                for resources in list(self._resources_by_agent.values()):
                    try:
                        needs_existing_fork = resources in protected and resources not in assigned
                        # The running parent saves the shared edits after its children settle.
                        # A child save here would replace the seed or create a competing fork.
                        parent_saves = (
                            resources.parent_saves
                            and self._batch is not None
                            and not failed
                            and resources not in protected
                        )
                        await resources.cleanup(
                            save=save
                            and not parent_saves
                            and id(resources.workspace) not in incomplete_workspaces
                            and not (failed and needs_existing_fork),
                            needs_existing_fork=needs_existing_fork,
                            siblings=None if resources in ancestor_conflicts else siblings,
                            batch=self._batch,
                        )
                    except Exception as exc:
                        # Release errors cannot undo a successful stop or mask a later save failure.
                        if resources.stop_completed:
                            if release_error is None:
                                release_error = exc
                        elif cleanup_error is None:
                            cleanup_error = exc
                    except BaseException as exc:
                        # Defer control flow only until the remaining agents have been released.
                        cleanup_error = _select_cleanup_error(cleanup_error, exc)
                if cleanup_error is not None:
                    raise cleanup_error
                if release_error is not None:
                    log_tool_action_warning(
                        logger, "Failed to release sandbox resources after stop", release_error
                    )
                if protected - assigned:
                    return incoming
                if any(not resource.stop_completed for resource in protected):
                    raise UserError("The recovery workspace could not be saved.")
                if protected:
                    # Failed handoff preparation may hide the current session or leave an
                    # unfinished acquisition. Publish completed saves and retain idle entries.
                    self._resources_by_agent = {
                        key: resource
                        for key, resource in self._resources_by_agent.items()
                        if resource.stop_completed and (resource._started or resource in protected)
                    }
                    if self._current_agent_id not in self._resources_by_agent:
                        self._current_agent_id = next(reversed(self._resources_by_agent))
                saved = self.serialize_resume_state()
                # Idle participants still refer to the incoming archive in the copied entries.
                if (
                    shared_forks
                    and saved
                    and isinstance(entries := saved.get("sessions_by_agent"), dict)
                ):
                    for entry in entries.values():
                        payload = self._session_payload_from_entry(entry)
                        if payload is None or (root := _shared_root(payload)) is None:
                            continue
                        raw = payload.get("snapshot")
                        if isinstance(raw, dict) and raw.get("type") in ("local", "remote"):
                            peer = shared_forks.get((root, SnapshotBase.parse(raw)))
                            if peer is not None:
                                raw["id"] = peer.state.snapshot.id
                                payload["snapshot_fingerprint"] = peer.state.snapshot_fingerprint
                                payload["snapshot_fingerprint_version"] = (
                                    peer.state.snapshot_fingerprint_version
                                )
                return saved
            finally:
                self._resources_by_agent.clear()
                self._current_agent_id = None
                self._release_agents()

    async def _create_resources(
        self,
        *,
        agent: SandboxAgent[TContext],
        capabilities: list[Capability],
        is_resumed_state: bool,
    ) -> _SandboxSessionResources:
        sandbox_config = self._require_sandbox_config()
        concurrency_limits = self._resolve_concurrency_limits()
        archive_limits = self._resolve_archive_limits()
        if sandbox_config.session is not None:
            self._configure_session(
                sandbox_config.session,
                concurrency_limits=concurrency_limits,
                archive_limits=archive_limits,
            )
            manifest_update = await self._process_live_session_manifest(
                agent=agent,
                capabilities=capabilities,
                session=sandbox_config.session,
            )
            _raise_if_stopped()
            if manifest_update.entries_to_apply:
                await sandbox_config.session._apply_entry_batch(
                    manifest_update.entries_to_apply,
                    base_dir=sandbox_config.session._manifest_base_dir(),
                )
            if manifest_update.processed_manifest is not None:
                sandbox_config.session.state = sandbox_config.session.state.model_copy(
                    update={"manifest": manifest_update.processed_manifest}
                )
            return _SandboxSessionResources(
                session=sandbox_config.session,
                client=None,
                owns_session=False,
            )

        client = self._resolve_client()
        explicit_state = sandbox_config.session_state
        resume_from_run_state = False
        resumed_payload = self._resume_state_payload_for_agent(
            client=client,
            agent=agent,
            agent_id=id(agent),
        )
        if resumed_payload is not None:
            explicit_state = client.deserialize_session_state(resumed_payload)
            explicit_state = SandboxSessionState._mark_persisted_path_grants(
                explicit_state,
                payload=resumed_payload,
            )
            if self._parents:
                archive = _WorkspaceArchive.from_state(explicit_state, client._dependencies)
                archive.check_resume(self._parents)
            resume_from_run_state = True

        if explicit_state is not None:
            explicit_state = self._process_resumed_state_manifest(
                agent=agent,
                capabilities=capabilities,
                session_state=explicit_state,
                trusted_manifest=self._resolve_trusted_resume_manifest(agent=agent),
                provider_backend_id=client.backend_id,
            )
            span_cm = (
                custom_span(
                    "sandbox.resume_session",
                    data={"agent_name": agent.name, "backend_id": client.backend_id},
                )
                if _supports_trace_spans()
                else nullcontext(None)
            )
            # Built-in specs use the session ID. Named archives and recovery copies
            # keep their own ID even when the caller resumes without a snapshot config.
            named_snapshot = (
                resume_from_run_state
                and isinstance(explicit_state.snapshot, (LocalSnapshot, RemoteSnapshot))
                and explicit_state.snapshot.id != str(explicit_state.session_id)
            )
            with span_cm:
                resumed_session = await client.resume(explicit_state)
            self._configure_session(
                resumed_session,
                concurrency_limits=concurrency_limits,
                archive_limits=archive_limits,
            )
            return _SandboxSessionResources(
                session=resumed_session,
                resume_parents=self._parents if resume_from_run_state else (),
                named_snapshot="checkpoint" if named_snapshot else None,
                in_batch=self._batch is not None,
                client=client,
                owns_session=True,
            )

        effective_manifest = self._resolve_manifest(
            agent=agent,
            resume_from_run_state=resume_from_run_state,
        )
        run_as_user = self._agent_run_as_user(agent)
        if effective_manifest is not None or run_as_user is not None:
            effective_manifest = self._process_manifest(
                capabilities,
                effective_manifest if effective_manifest is not None else Manifest(),
                run_as_user=run_as_user,
            )

        snapshot = sandbox_config.snapshot
        named_snapshot = isinstance(snapshot, (LocalSnapshot, RemoteSnapshot))
        if named_snapshot and client.backend_id == "unix_local" and effective_manifest is not None:
            joined_checkpoint = False
            # A new participant must not restore a different archive over a resumed workspace.
            for parent in self._parents:
                if parent.shared_root is not None and isinstance(
                    parent.snapshot, (LocalSnapshot, RemoteSnapshot)
                ):
                    await _joins_workspace(
                        effective_manifest.root,
                        sandbox_config.snapshot,
                        parent.shared_root,
                        parent.snapshot,
                    )
            for entry in self._legacy_session_entries().values():
                payload = self._session_payload_from_entry(entry)
                if payload is None or (root := _shared_root(payload)) is None:
                    continue
                raw = payload.get("snapshot")
                if isinstance(raw, dict) and raw.get("type") in ("local", "remote"):
                    if root != effective_manifest.root:
                        await _joins_workspace(effective_manifest.root, snapshot, root, raw)
                        continue
                    saved = SnapshotBase.parse(raw)
                    if (
                        not joined_checkpoint
                        and isinstance(snapshot, (LocalSnapshot, RemoteSnapshot))
                        and saved != snapshot
                        and self._batch is not None
                        and (
                            peer := self._batch.workspace(
                                _WorkspaceArchive.capture(snapshot, client._dependencies, root)
                            )
                        )
                        is not None
                        and peer.fork == saved.id
                        and saved == snapshot.model_copy(update={"id": saved.id})
                        and any(
                            resource._started and resource.shared_workspace == (root, saved)
                            for resource in self._resources_by_agent.values()
                        )
                    ):
                        # Join only a destination already active in this resumed child.
                        snapshot = snapshot.model_copy(update={"id": saved.id})
                    if not await _joins_workspace(effective_manifest.root, snapshot, root, saved):
                        continue
                    # The session is new, but this workspace already belongs to the checkpoint.
                    joined_checkpoint = True

        options = sandbox_config.options
        if options is None and not client.supports_default_options:
            raise ValueError(
                "Sandbox execution requires `run_config.sandbox.options` when creating a session"
            )

        span_cm = (
            custom_span(
                "sandbox.create_session",
                data={"agent_name": agent.name, "backend_id": client.backend_id},
            )
            if _supports_trace_spans()
            else nullcontext(None)
        )
        with span_cm:
            session = await client.create(
                snapshot=self._resolve_snapshot_spec(snapshot),
                manifest=effective_manifest,
                options=options,
            )
        self._configure_session(
            session,
            concurrency_limits=concurrency_limits,
            archive_limits=archive_limits,
        )
        self._ensure_session_manifest_has_run_as_user(session=session, agent=agent)
        return _SandboxSessionResources(
            session=session,
            client=client,
            owns_session=True,
            named_snapshot="fresh" if named_snapshot else None,
            in_batch=self._batch is not None,
        )

    def _resolve_concurrency_limits(self) -> SandboxConcurrencyLimits:
        sandbox_config = self._require_sandbox_config()
        limits = sandbox_config.concurrency_limits
        limits.validate()
        return limits

    def _resolve_archive_limits(self) -> SandboxArchiveLimits | None:
        sandbox_config = self._require_sandbox_config()
        limits = sandbox_config.archive_limits
        if limits is not None:
            limits.validate()
        return limits

    def _configure_session(
        self,
        session: BaseSandboxSession,
        *,
        concurrency_limits: SandboxConcurrencyLimits,
        archive_limits: SandboxArchiveLimits | None,
    ) -> None:
        session._set_concurrency_limits(concurrency_limits)
        session._set_archive_limits(archive_limits)

    def _resume_state_payload_for_agent(
        self,
        *,
        client: BaseSandboxClient[Any],
        agent: SandboxAgent[TContext],
        agent_id: int,
    ) -> dict[str, object] | None:
        if self._run_state is None or self._run_state._sandbox is None:
            return None

        resumed = self._run_state._sandbox
        backend_id = resumed.get("backend_id")
        if backend_id != client.backend_id:
            raise ValueError(
                "RunState sandbox backend does not match the configured sandbox client"
            )

        sessions_by_agent = resumed.get("sessions_by_agent")
        if isinstance(sessions_by_agent, dict):
            resume_key = self._assign_resumed_agent_key(agent)
            if resume_key is not None:
                payload = self._session_payload_from_entry(sessions_by_agent.get(resume_key))
                if payload is not None:
                    self._remember_resume_source_key(agent_id, resume_key)
                    return payload

            payload = self._session_payload_from_entry(sessions_by_agent.get(str(agent_id)))
            if payload is not None:
                self._remember_resume_source_key(agent_id, str(agent_id))
                return payload

        current_agent_key = resumed.get("current_agent_key")
        current_agent_name = resumed.get("current_agent_name")
        current_agent_id = resumed.get("current_agent_id")
        payload = resumed.get("session_state")
        if payload is None:
            return None
        if not isinstance(payload, dict):
            raise ValueError("RunState sandbox payload is missing `session_state`")
        if isinstance(current_agent_key, str):
            resume_key = self._assign_resumed_agent_key(agent)
            if resume_key != current_agent_key:
                return None
            self._remember_resume_source_key(agent_id, current_agent_key)
            return payload
        if current_agent_name is None and self._run_state._current_agent is not None:
            current_agent_name = self._run_state._current_agent.name
        if isinstance(current_agent_name, str):
            if current_agent_name != self._resume_agent_base_key(agent):
                return None
            # A legacy checkpoint can still index this session by the original object's ID.
            source_key = current_agent_name
            if (
                current_agent_id is not None
                and isinstance(sessions_by_agent, dict)
                and sessions_by_agent.get(str(current_agent_id)) == payload
            ):
                source_key = str(current_agent_id)
            self._remember_resume_source_key(agent_id, source_key)
            return payload
        if current_agent_id is None or current_agent_id == agent_id:
            if current_agent_id is not None:
                self._remember_resume_source_key(agent_id, str(current_agent_id))
            return payload
        return None

    def _resolve_client(self) -> BaseSandboxClient[Any]:
        sandbox_config = self._require_sandbox_config()
        if sandbox_config.client is None:
            raise ValueError(
                "Sandbox execution requires `run_config.sandbox.client` "
                "unless a live session is provided"
            )
        return sandbox_config.client

    def _require_sandbox_config(self) -> SandboxRunConfig:
        if self._sandbox_config is None:
            raise ValueError("Sandbox runtime is disabled for this run")
        return self._sandbox_config

    @staticmethod
    def _resolve_snapshot_spec(
        snapshot: SnapshotSpec | SnapshotBase | None,
    ) -> SnapshotSpec | SnapshotBase:
        if snapshot is not None:
            return snapshot
        try:
            return resolve_default_local_snapshot_spec()
        except OSError:
            return NoopSnapshotSpec()

    def _resolve_manifest(
        self,
        *,
        agent: SandboxAgent[TContext],
        resume_from_run_state: bool,
    ) -> Manifest | None:
        sandbox_config = self._require_sandbox_config()
        if sandbox_config.session is not None:
            return cast(Manifest | None, getattr(sandbox_config.session.state, "manifest", None))
        if sandbox_config.session_state is not None:
            return cast(Manifest | None, getattr(sandbox_config.session_state, "manifest", None))
        if resume_from_run_state:
            return None
        if sandbox_config.manifest is not None:
            return sandbox_config.manifest
        return agent.default_manifest

    def _resolve_trusted_resume_manifest(
        self,
        *,
        agent: SandboxAgent[TContext],
    ) -> Manifest | None:
        sandbox_config = self._require_sandbox_config()
        return (
            sandbox_config.manifest
            if sandbox_config.manifest is not None
            else agent.default_manifest
        )

    @staticmethod
    def _process_manifest(
        capabilities: list[Capability],
        manifest: Manifest | None,
        *,
        run_as_user: User | None = None,
    ) -> Manifest | None:
        if manifest is None:
            return None
        _validate_manifest_mount_provenance(manifest)
        processed_manifest = SandboxRuntimeSessionManager._manifest_with_run_as_user(
            manifest.model_copy(deep=True),
            run_as_user,
        )
        mount_credential_exposure_policy = processed_manifest._mount_credential_exposure_policy
        for capability in capabilities:
            safe_error: BaseException | None = None
            try:
                processed_manifest = capability.process_manifest(processed_manifest)
                mount_credential_exposure_policy = (
                    processed_manifest._merge_mount_credential_exposure_policy(
                        mount_credential_exposure_policy
                    )
                )
            except BaseException as error:
                if not _manifest_has_configured_mount_authority(processed_manifest):
                    raise
                safe_error = _replace_protected_mount_error(error)

            if safe_error is not None:
                capabilities = []
                capability = cast(Any, None)
                manifest = None
                processed_manifest = cast(Any, None)
                mount_credential_exposure_policy = cast(Any, None)
                run_as_user = None
                _raise_data_redacted_error(safe_error)
        return processed_manifest

    @classmethod
    async def _process_live_session_manifest(
        cls,
        *,
        agent: SandboxAgent[TContext],
        capabilities: list[Capability],
        session: BaseSandboxSession,
    ) -> _LiveSessionManifestUpdate:
        current_manifest = session.state.manifest
        processed_manifest = cls._process_manifest(
            capabilities,
            current_manifest,
            run_as_user=cls._agent_run_as_user(agent),
        )
        if processed_manifest is None or processed_manifest == current_manifest:
            validate_manifest_mount_credential_boundaries(
                current_manifest,
                provider_backend_id=session.state.type,
            )
            running = await session.running()
            _raise_if_stopped()
            await session._validate_manifest_application(
                manifest=current_manifest,
                session_running=running,
            )
            return _LiveSessionManifestUpdate(processed_manifest=None, entries_to_apply=[])

        cls._validate_live_session_host_path_grants(
            current_manifest=current_manifest,
            processed_manifest=processed_manifest,
        )
        validate_manifest_mount_credential_boundaries(
            processed_manifest,
            provider_backend_id=session.state.type,
        )
        running = await session.running()
        _raise_if_stopped()
        await session._validate_manifest_application(
            manifest=processed_manifest,
            session_running=running,
        )

        entries_to_apply: list[tuple[Path, BaseEntry]] = []
        if running:
            cls._validate_running_live_session_manifest_update(
                current_manifest=current_manifest,
                processed_manifest=processed_manifest,
            )
            entries_to_apply = cls._diff_live_session_entries(
                current_entries=current_manifest.entries,
                processed_entries=processed_manifest.entries,
            )
            entries_to_apply = [
                (
                    resolve_workspace_path(Path(processed_manifest.root), rel_path),
                    artifact,
                )
                for rel_path, artifact in entries_to_apply
            ]

        return _LiveSessionManifestUpdate(
            processed_manifest=processed_manifest,
            entries_to_apply=entries_to_apply,
        )

    @staticmethod
    def _host_path_grant_topology(
        manifest: Manifest,
    ) -> tuple[tuple[str, bool, str | None], ...]:
        mounted_targets = {
            grant.path for grant in manifest.extra_path_grants if grant.host_path is not None
        }
        return tuple(
            (grant.path, grant.read_only, grant.host_path)
            for grant in manifest.extra_path_grants
            if grant.path in mounted_targets
        )

    @classmethod
    def _validate_live_session_host_path_grants(
        cls,
        *,
        current_manifest: Manifest,
        processed_manifest: Manifest,
    ) -> None:
        if cls._host_path_grant_topology(current_manifest) != cls._host_path_grant_topology(
            processed_manifest
        ):
            raise ValueError(
                "Injected sandbox sessions do not support capability changes to host-backed "
                "`manifest.extra_path_grants`; use a fresh session or a session_state resume flow."
            )

    @classmethod
    def _validate_running_live_session_manifest_update(
        cls,
        *,
        current_manifest: Manifest,
        processed_manifest: Manifest,
    ) -> None:
        if processed_manifest.root != current_manifest.root:
            raise ValueError(
                "Running injected sandbox sessions do not support capability changes to "
                "`manifest.root`; use a fresh session or a session_state resume flow."
            )
        if processed_manifest.environment != current_manifest.environment:
            raise ValueError(
                "Running injected sandbox sessions do not support capability changes to "
                "`manifest.environment`; use a fresh session or a session_state resume flow."
            )
        if (
            processed_manifest.users != current_manifest.users
            or processed_manifest.groups != current_manifest.groups
        ):
            raise ValueError(
                "Running injected sandbox sessions do not support capability changes to "
                "`manifest.users` or `manifest.groups`; use a fresh session or a "
                "session_state resume flow."
            )

    @classmethod
    def _diff_live_session_entries(
        cls,
        *,
        current_entries: dict[str | Path, BaseEntry],
        processed_entries: dict[str | Path, BaseEntry],
        parent_rel: Path = Path(),
    ) -> list[tuple[Path, BaseEntry]]:
        current_by_name = {
            Manifest._coerce_rel_path(name): entry for name, entry in current_entries.items()
        }
        processed_by_name = {
            Manifest._coerce_rel_path(name): entry for name, entry in processed_entries.items()
        }

        removed = sorted(current_by_name.keys() - processed_by_name.keys())
        if removed:
            removed_paths = ", ".join((parent_rel / rel).as_posix() for rel in removed)
            raise ValueError(
                "Running injected sandbox sessions do not support removing manifest entries: "
                f"{removed_paths}."
            )

        entries_to_apply: list[tuple[Path, BaseEntry]] = []
        for rel_name, processed_entry in processed_by_name.items():
            rel_path = parent_rel / rel_name
            current_entry = current_by_name.get(rel_name)
            if current_entry is None:
                cls._validate_running_live_session_entry_addition(
                    rel_path=rel_path,
                    entry=processed_entry,
                )
                entries_to_apply.append((rel_path, processed_entry.model_copy(deep=True)))
                continue

            delta_entry = cls._diff_live_session_entry(
                rel_path=rel_path,
                current_entry=current_entry,
                processed_entry=processed_entry,
            )
            if delta_entry is not None:
                entries_to_apply.append((rel_path, delta_entry))

        return entries_to_apply

    @classmethod
    def _diff_live_session_entry(
        cls,
        *,
        rel_path: Path,
        current_entry: BaseEntry,
        processed_entry: BaseEntry,
    ) -> BaseEntry | None:
        if current_entry == processed_entry:
            return None

        if type(current_entry) is not type(processed_entry) or (
            current_entry.is_dir != processed_entry.is_dir
        ):
            raise ValueError(
                "Running injected sandbox sessions do not support replacing manifest entry "
                f"types at {rel_path.as_posix()}; use a fresh session or a session_state "
                "resume flow."
            )

        if isinstance(current_entry, Mount):
            raise ValueError(
                "Running injected sandbox sessions do not support capability changes to mount "
                f"entries at {rel_path.as_posix()}; use a fresh session or a session_state "
                "resume flow."
            )

        if isinstance(current_entry, Dir) and isinstance(processed_entry, Dir):
            changed_children = dict(
                cls._diff_live_session_entries(
                    current_entries=current_entry.children,
                    processed_entries=processed_entry.children,
                    parent_rel=Path(),
                )
            )
            metadata_changed = current_entry.model_dump(
                exclude={"children"}
            ) != processed_entry.model_dump(exclude={"children"})
            if not metadata_changed and not changed_children:
                return None
            return processed_entry.model_copy(update={"children": changed_children}, deep=True)

        return processed_entry.model_copy(deep=True)

    @staticmethod
    def _validate_running_live_session_entry_addition(
        *,
        rel_path: Path,
        entry: BaseEntry,
    ) -> None:
        if SandboxRuntimeSessionManager._entry_contains_mount(entry):
            raise ValueError(
                "Running injected sandbox sessions do not support capability-added mount "
                f"entries at {rel_path.as_posix()}; use a fresh session or a session_state "
                "resume flow."
            )

    @staticmethod
    def _entry_contains_mount(entry: BaseEntry) -> bool:
        if isinstance(entry, Mount):
            return True
        if isinstance(entry, Dir):
            return any(
                SandboxRuntimeSessionManager._entry_contains_mount(child)
                for child in entry.children.values()
            )
        return False

    @staticmethod
    @redact_mount_validation_error_data_sync
    def _resume_mount_paths(
        original: Manifest, processed: Manifest, *, authority_redacted: bool
    ) -> frozenset[PurePosixPath]:
        # A reused backend may still have every original attachment, even before startup completes.
        # Check the full mount configuration before the client can reconnect.
        def by_target(manifest: Manifest) -> dict[PurePosixPath, list[Mount]]:
            targets: dict[PurePosixPath, list[Mount]] = {}
            for mount, path in manifest.mount_targets():
                targets.setdefault(linux_mount_path_identity(path), []).append(mount)
            return targets

        if authority_redacted:
            # Compare the same credential-free configuration used by the mandatory trusted rebind.
            original, _ = sanitize_manifest_mount_authority(original)
            processed, _ = sanitize_manifest_mount_authority(processed)
        else:
            _validate_manifest_mount_provenance(processed)
        previous = by_target(original)
        current = by_target(processed)
        if any(current.get(path) != mounts for path, mounts in previous.items()):
            raise ValueError(
                "Sandbox resume cannot remove or change an existing mount. "
                "Use a fresh session for a different mount configuration."
            )
        return frozenset(previous)

    @classmethod
    def _process_resumed_state_manifest(
        cls,
        *,
        agent: SandboxAgent[TContext],
        capabilities: list[Capability],
        session_state: SandboxSessionState,
        trusted_manifest: Manifest | None,
        provider_backend_id: str,
    ) -> SandboxSessionState:
        resume_manifest = session_state.manifest
        if session_state.path_grants_require_rebind and trusted_manifest is not None:
            resume_manifest = resume_manifest.model_copy(
                update={
                    "extra_path_grants": tuple(
                        grant.model_copy() for grant in trusted_manifest.extra_path_grants
                    )
                },
            )
        processed_manifest = cls._process_manifest(
            capabilities,
            resume_manifest,
            run_as_user=cls._agent_run_as_user(agent),
        )
        if processed_manifest is None:
            return session_state
        processed_state = session_state.model_copy(update={"manifest": processed_manifest})
        processed_state = processed_state.rebind_persisted_path_grants(processed_manifest)
        if capabilities:
            processed_state._resume_mount_paths = cls._resume_mount_paths(
                resume_manifest,
                processed_manifest,
                authority_redacted=processed_state.mount_authority_redacted,
            )
        if not processed_state.mount_authority_redacted:
            return processed_state
        processed_trusted_manifest = cls._process_manifest(
            capabilities,
            trusted_manifest,
            run_as_user=cls._agent_run_as_user(agent),
        )
        return processed_state.rebind_persisted_mount_authority(
            processed_trusted_manifest,
            provider_backend_id=provider_backend_id,
        )

    @staticmethod
    def _agent_run_as_user(agent: SandboxAgent[Any]) -> User | None:
        run_as = agent.run_as
        if run_as is None:
            return None
        if isinstance(run_as, User):
            return run_as
        return User(name=run_as)

    @staticmethod
    def _manifest_with_run_as_user(manifest: Manifest, user: User | None) -> Manifest:
        if user is None:
            return manifest
        if any(existing.name == user.name for existing in manifest.users):
            return manifest
        if any(existing.name == user.name for group in manifest.groups for existing in group.users):
            return manifest
        return manifest.model_copy(update={"users": [*manifest.users, user]}, deep=True)

    def _ensure_session_manifest_has_run_as_user(
        self,
        *,
        session: BaseSandboxSession,
        agent: SandboxAgent[TContext],
    ) -> None:
        manifest = session.state.manifest
        processed_manifest = self._manifest_with_run_as_user(
            manifest,
            self._agent_run_as_user(agent),
        )
        if processed_manifest != manifest:
            session.state = session.state.model_copy(update={"manifest": processed_manifest})

    def _release_agents(self) -> None:
        if not self._acquired_agents:
            return

        released = list(self._acquired_agents.values())
        self._acquired_agents.clear()
        self._resume_keys_by_agent_id.clear()
        self._resume_source_key_by_agent_id.clear()
        self._available_resumed_keys_by_name = None
        self._claimed_resumed_keys.clear()
        for agent in released:
            guard = getattr(agent, "_sandbox_concurrency_guard", None)
            if guard is None:
                continue
            with guard.lock:
                guard.active_runs = max(0, guard.active_runs - 1)

    def _ensure_resume_key(self, agent: SandboxAgent[TContext]) -> str:
        agent_id = id(agent)
        existing = self._resume_keys_by_agent_id.get(agent_id)
        if existing is not None:
            return existing

        stable_key = self._stable_resume_key_for_agent(agent)
        if stable_key is not None and stable_key not in self._used_resume_keys():
            self._resume_keys_by_agent_id[agent_id] = stable_key
            return stable_key

        resumed_key = self._assign_resumed_agent_key(agent)
        if resumed_key is not None:
            return resumed_key

        key = _allocate_unique_agent_identity(
            self._resume_agent_base_key(agent),
            self._used_resume_keys(),
        )
        self._resume_keys_by_agent_id[agent_id] = key
        return key

    def _stable_resume_key_for_agent(self, agent: Agent[Any]) -> str | None:
        return self._stable_resume_keys_by_agent_id.get(id(agent))

    def _assign_resumed_agent_key(self, agent: SandboxAgent[TContext]) -> str | None:
        agent_id = id(agent)
        existing = self._resume_keys_by_agent_id.get(agent_id)
        if existing is not None:
            return existing
        if self._run_state is None or self._run_state._sandbox is None:
            return None

        resumed = self._run_state._sandbox
        current_key = resumed.get("current_agent_key")
        stable_key = self._stable_resume_key_for_agent(agent)
        sessions_by_agent = resumed.get("sessions_by_agent")
        if (
            isinstance(stable_key, str)
            and stable_key not in self._claimed_resumed_keys
            and self._entry_matches_agent_name(sessions_by_agent, stable_key, agent.name)
        ):
            self._claimed_resumed_keys.add(stable_key)
            self._resume_keys_by_agent_id[agent_id] = stable_key
            return stable_key

        base = self._resume_agent_base_key(agent)
        if (
            isinstance(current_key, str)
            and current_key not in self._claimed_resumed_keys
            and self._run_state._current_agent is agent
            and self._entry_matches_agent_name(
                sessions_by_agent,
                current_key,
                base,
            )
        ):
            self._claimed_resumed_keys.add(current_key)
            self._resume_keys_by_agent_id[agent_id] = current_key
            return current_key

        available = self._resumed_keys_by_name().get(base, [])
        for key in available:
            if key in self._claimed_resumed_keys:
                continue
            if (
                isinstance(current_key, str)
                and key == current_key
                and self._run_state._current_agent is not agent
            ):
                continue
            self._claimed_resumed_keys.add(key)
            self._resume_keys_by_agent_id[agent_id] = key
            return key
        return None

    def _resumed_keys_by_name(self) -> dict[str, list[str]]:
        cached = self._available_resumed_keys_by_name
        if cached is not None:
            return cached

        grouped: dict[str, list[str]] = {}
        if self._run_state is not None and self._run_state._sandbox is not None:
            sessions_by_agent = self._run_state._sandbox.get("sessions_by_agent")
            if isinstance(sessions_by_agent, dict):
                for key, entry in sessions_by_agent.items():
                    if not isinstance(key, str):
                        continue
                    agent_name = self._agent_name_from_entry(key=key, entry=entry)
                    if agent_name is None:
                        continue
                    grouped.setdefault(agent_name, []).append(key)

        self._available_resumed_keys_by_name = grouped
        return grouped

    def _legacy_session_entries(self) -> dict[str, object]:
        if self._run_state is None or self._run_state._sandbox is None:
            return {}

        resumed = self._run_state._sandbox
        sessions_by_agent = resumed.get("sessions_by_agent")
        if isinstance(sessions_by_agent, dict):
            return {
                key: copy.deepcopy(entry)
                for key, entry in sessions_by_agent.items()
                if isinstance(key, str)
            }

        payload = resumed.get("session_state")
        if not isinstance(payload, dict):
            return {}

        current_key = resumed.get("current_agent_key")
        if isinstance(current_key, str):
            return {current_key: copy.deepcopy(payload)}

        current_agent_name = resumed.get("current_agent_name")
        if current_agent_name is None and self._run_state._current_agent is not None:
            current_agent_name = self._run_state._current_agent.name
        if isinstance(current_agent_name, str):
            return {current_agent_name: copy.deepcopy(payload)}

        current_agent_id = resumed.get("current_agent_id")
        if current_agent_id is not None:
            return {str(current_agent_id): copy.deepcopy(payload)}
        return {}

    def _retained_session_entries(self, agent_ids: Iterable[int]) -> dict[str, object]:
        retained = self._legacy_session_entries()
        consumed: list[dict[str, object]] = []
        for agent_id in agent_ids:
            source_key = self._resume_source_key_by_agent_id.get(agent_id)
            if source_key is not None:
                source = self._session_payload_from_entry(retained.pop(source_key, None))
                if source is not None:
                    consumed.append(source)
            if agent_id in self._resume_keys_by_agent_id:
                retained.pop(self._resume_keys_by_agent_id[agent_id], None)

        # Earlier resumes could leave a raw object-ID entry beside the named session.
        # Use the saved identities because provider resume can replace a live resource.
        for key, entry in list(retained.items()):
            if not key.isdecimal() or not isinstance(entry, dict) or "session_state" in entry:
                continue
            manifest = entry.get("manifest")
            if not isinstance(manifest, dict) or not isinstance(manifest.get("root"), str):
                continue
            if not entry.get("session_id") or not isinstance(entry.get("snapshot"), dict):
                continue
            for source in consumed:
                current = source.get("manifest")
                if (
                    isinstance(current, dict)
                    and current.get("root") == manifest.get("root")
                    and source.get("type") == entry.get("type")
                    and source.get("session_id") == entry["session_id"]
                    and source.get("snapshot") == entry.get("snapshot")
                ):
                    del retained[key]
                    break
        return retained

    def _serialize_sessions_by_agent(
        self,
        client: BaseSandboxClient[Any],
    ) -> dict[str, object]:
        sessions_by_agent = self._retained_session_entries(self._resources_by_agent)
        for agent_id, agent_resources in self._resources_by_agent.items():
            agent = self._acquired_agents.get(agent_id)
            if agent is None:
                continue
            resume_key = self._ensure_resume_key(agent)
            sessions_by_agent[resume_key] = self._serialize_session_entry(
                agent=agent,
                session_state=client.serialize_session_state(agent_resources.state),
            )
        return sessions_by_agent

    def _used_resume_keys(self) -> set[str]:
        used = set(self._legacy_session_entries())
        used.update(self._resume_keys_by_agent_id.values())
        return used

    def _remember_resume_source_key(self, agent_id: int, key: str) -> None:
        self._resume_source_key_by_agent_id[agent_id] = key

    @staticmethod
    def _entry_matches_agent_name(
        sessions_by_agent: object,
        key: str,
        agent_name: str,
    ) -> bool:
        if not isinstance(sessions_by_agent, dict):
            return False
        entry = sessions_by_agent.get(key)
        return (
            SandboxRuntimeSessionManager._agent_name_from_entry(key=key, entry=entry) == agent_name
        )

    @staticmethod
    def _agent_name_from_entry(*, key: str, entry: object) -> str | None:
        if isinstance(entry, dict):
            entry_name = entry.get("agent_name")
            session_state = entry.get("session_state")
            if isinstance(entry_name, str) and isinstance(session_state, dict):
                return entry_name
            return key
        return None

    @staticmethod
    def _session_payload_from_entry(entry: object) -> dict[str, object] | None:
        if entry is None:
            return None
        if not isinstance(entry, dict):
            raise ValueError("RunState sandbox payload has an invalid `sessions_by_agent` item")
        session_state = entry.get("session_state")
        if isinstance(session_state, dict):
            return session_state
        return entry


def _saved_snapshots(
    sandbox: dict[str, Any], *, types: tuple[str, ...], defer_invalid: bool
) -> Iterator[tuple[SnapshotBase, str | None]]:
    entries = sandbox.get("sessions_by_agent")
    sessions = list(entries.values()) if isinstance(entries, dict) else []
    sessions.append(sandbox.get("session_state"))
    for entry in sessions:
        try:
            payload = SandboxRuntimeSessionManager._session_payload_from_entry(entry)
            if payload is None:
                continue
            raw = payload.get("snapshot")
            if not isinstance(raw, dict) or raw.get("type") not in types:
                continue
            snapshot = SnapshotBase.parse(raw)
        except ValueError:
            # A refusal must leave invalid data to the client's redacted deserializer.
            if defer_invalid:
                continue
            raise
        yield snapshot, _shared_root(payload)


def _check_sibling_snapshot_sources(
    children: list[tuple[dict[str, Any], SandboxRunConfig]],
) -> None:
    """Compare saved remote archives using the bindings each child will resume with."""
    sources: dict[str, list[tuple[int, _WorkspaceArchive]]] = {}
    # Resume clones the template without carrying any factory's cached value.
    bindings = [
        (sandbox, config.client._dependencies.clone())
        for sandbox, config in children
        if config.session is None
        and config.client is not None
        and config.client._dependencies is not None
    ]
    for index, (sandbox, dependencies) in enumerate(bindings):
        for snapshot, root in _saved_snapshots(sandbox, types=("remote",), defer_invalid=True):
            archive = _WorkspaceArchive.capture(snapshot, dependencies, root)
            peers = sources.setdefault(snapshot.id, [])
            for owner, peer in peers:
                if owner == index or not archive.same_source(peer):
                    continue
                # Dependency keys may alias one store. Only the recorded roots can
                # establish sharing because paths may resolve differently on this worker.
                if root is not None and root == peer.shared_root:
                    continue
                manager = _active_manager.get()
                if manager is not None:
                    manager._refused_children = {id(data): (data, deps) for data, deps in bindings}
                raise _AgentToolCheckpointError(
                    "Cannot resume independent agent tools from the same remote snapshot. "
                    "Restore the original stores or start a new run with distinct snapshots."
                )
            peers.append((index, archive))
