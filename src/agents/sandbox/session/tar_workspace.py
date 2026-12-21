from __future__ import annotations

import shlex
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING

from .._mount_security import _mark_mount_validation_error
from ..errors import MountConfigError, WorkspaceStartError
from ..util.tar_utils import validate_tar_bytes
from ..workspace_paths import linux_mount_path_identity, sandbox_path_str
from . import manifest_ops

if TYPE_CHECKING:
    from ..entries import Mount
    from ..manifest import Manifest
    from .base_sandbox_session import BaseSandboxSession
    from .sandbox_session_state import SandboxSessionState

__all__ = [
    "literal_tar_flags",
    "reapply_after_tar_resume",
    "shell_tar_exclude_args",
    "tar_mounts_to_detach",
    "retained_mount_authority_error",
    "validate_workspace_tar_for_extraction",
    "workspace_tar_exclude_args",
]


def tar_mounts_to_detach(manifest: Manifest) -> list[tuple[Mount, Path]]:
    # Tar excludes every resolved mount. Keep previously attached volumes live across
    # capture so a cancelled snapshot cannot leave a paused backend missing a drive.
    return [(mount, path) for mount, path in manifest.ephemeral_mount_targets() if mount.ephemeral]


def _was_mount_target(state: SandboxSessionState, path: Path) -> bool:
    # Capabilities may have added targets since the saved backend was last active.
    previous = state._resume_mount_paths
    return previous is None or linux_mount_path_identity(path) in previous


def retained_mount_authority_error(state: SandboxSessionState) -> MountConfigError | None:
    # A credential-free snapshot cannot prove which credentials a live helper still uses.
    if not state.mount_authority_rebound:
        return None
    for mount, path in state.manifest.mount_targets():
        if mount.ephemeral or not _was_mount_target(state, path):
            continue
        error = MountConfigError(
            message=(
                "Cannot reuse an existing persistent mount after rebinding credentials. "
                "Start a fresh session with the current trusted configuration."
            )
        )
        _mark_mount_validation_error(error)
        return error
    return None


async def reapply_after_tar_resume(
    session: BaseSandboxSession, *, restored: Iterable[tuple[Mount, Path]] = ()
) -> None:
    retained = list(restored)
    if session._can_reuse_preserved_workspace_on_resume():
        restored_paths = {linux_mount_path_identity(path) for _, path in retained}
        for mount, path in session.state.manifest.mount_targets():
            identity = linux_mount_path_identity(path)
            if mount.ephemeral or identity in restored_paths:
                continue
            if session.state.workspace_root_ready:
                if _was_mount_target(session.state, path):
                    retained.append((mount, path))
            elif getattr(mount.mount_strategy, "pattern", None) is not None:
                # A successful directory probe can also follow an interrupted first start.
                # Only exit code 32 confirms that an existing directory is not a mount.
                result = await session.exec(
                    "sh",
                    "-c",
                    'if [ -d "$1" ]; then mountpoint -q -- "$1"; [ "$?" -eq 32 ]; fi',
                    "sh",
                    sandbox_path_str(path),
                    shell=False,
                    timeout=10.0,
                )
                if not result.ok():
                    raise WorkspaceStartError(
                        path=path, context={"reason": "unknown_existing_mount"}
                    )
    await manifest_ops.reapply_except_retained_mounts(session, retained)


def validate_workspace_tar_for_extraction(data: bytes, *, protected: set[Path]) -> bool:
    """Validate every member and return whether the destination permits extraction."""
    validate_tar_bytes(data, reject_rel_paths=protected, allow_external_symlink_targets=False)
    # Even a directory header for "." can change a mounted root's permissions and timestamps.
    return Path(".") not in protected


def workspace_tar_exclude_args(session: BaseSandboxSession) -> list[str]:
    protected = session._mount_relpaths_within_workspace()
    if Path(".") in protected:
        return ["--exclude=."]
    return shell_tar_exclude_args(session._persist_workspace_skip_relpaths() | protected)


def literal_tar_flags(paths: Iterable[Path]) -> list[str]:
    # Shell quoting alone does not prevent tar from interpreting a path as a glob.
    if any(char in path.as_posix() for path in paths for char in "*?[\\"):
        return ["--no-wildcards"]
    return []


def shell_tar_exclude_args(skip_relpaths: Iterable[Path]) -> list[str]:
    paths = sorted(skip_relpaths, key=lambda p: p.as_posix())
    excludes = literal_tar_flags(paths)
    for rel in paths:
        rel_posix = rel.as_posix().lstrip("/")
        if not rel_posix or rel_posix in {".", "/"}:
            continue
        # Archives are rooted at "."; bare patterns also match unrelated nested paths.
        excludes.append(f"--exclude={shlex.quote(f'./{rel_posix}')}")
    return excludes
