"""Save a workspace with its temporary mounts detached.

Restore detached mounts in reverse order after an archive error. These providers
propagate cancellation immediately and leave the resource alive on remount failure.
The session mount lifecycle has different cancellation and shutdown guarantees.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from pathlib import Path
from typing import Literal, TypeVar, cast

from ...sandbox.entries import Mount
from ...sandbox.errors import WorkspaceArchiveReadError
from ...sandbox.session.base_sandbox_session import BaseSandboxSession
from ...sandbox.session.mount_lifecycle import workspace_archive_error_summary

_ResultT = TypeVar("_ResultT")


async def with_checkpoint_mounts_removed(
    session: BaseSandboxSession,
    operation: Callable[[], Awaitable[_ResultT]],
    *,
    mount_targets: Iterable[tuple[Mount, Path]],
    error_path: Path,
    error_detail: Literal["archive", "native_snapshot", "first_only"] = "archive",
) -> _ResultT:
    """Save without temporary mounts. A failed remount takes precedence over a failed save.

    Archive providers include prior errors. Native snapshots only report the
    failed operation's message, and Blaxel reports only the first remount error.
    """
    detached: list[tuple[Mount, Path]] = []
    unmount_error: WorkspaceArchiveReadError | None = None
    for mount, path in mount_targets:
        try:
            await mount.mount_strategy.teardown_for_snapshot(mount, session, path)
        except Exception as exc:
            unmount_error = WorkspaceArchiveReadError(path=error_path, cause=exc)
            break
        detached.append((mount, path))

    result: _ResultT | None = None
    snapshot_error: WorkspaceArchiveReadError | None = None
    if unmount_error is None:
        try:
            result = await operation()
        except WorkspaceArchiveReadError as exc:
            snapshot_error = exc

    remount_error: WorkspaceArchiveReadError | None = None
    for mount, path in reversed(detached):
        try:
            await mount.mount_strategy.restore_after_snapshot(mount, session, path)
        except Exception as exc:
            if remount_error is None:
                remount_error = WorkspaceArchiveReadError(path=error_path, cause=exc)
                if unmount_error is not None and error_detail == "archive":
                    remount_error.context["earlier_unmount_error"] = (
                        workspace_archive_error_summary(unmount_error)
                    )
            elif error_detail != "first_only":
                additional = remount_error.context.setdefault("additional_remount_errors", [])
                assert isinstance(additional, list)
                error = WorkspaceArchiveReadError(path=error_path, cause=exc)
                additional.append(workspace_archive_error_summary(error))

    if remount_error is not None:
        if snapshot_error is not None and error_detail != "first_only":
            remount_error.context["snapshot_error_before_remount_corruption"] = (
                {"message": snapshot_error.message}
                if error_detail == "native_snapshot"
                else workspace_archive_error_summary(snapshot_error)
            )
        raise remount_error
    if unmount_error is not None:
        raise unmount_error
    if snapshot_error is not None:
        raise snapshot_error
    return cast(_ResultT, result)
