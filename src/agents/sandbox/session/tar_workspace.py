from __future__ import annotations

import shlex
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING

from . import manifest_ops

if TYPE_CHECKING:
    from ..entries import Mount
    from ..manifest import Manifest
    from .base_sandbox_session import BaseSandboxSession

__all__ = [
    "literal_tar_flags",
    "reapply_after_tar_resume",
    "shell_tar_exclude_args",
    "tar_mounts_to_detach",
    "workspace_tar_exclude_args",
]


def tar_mounts_to_detach(manifest: Manifest) -> list[tuple[Mount, Path]]:
    # Tar excludes every resolved mount. Keep previously attached volumes live across
    # capture so a cancelled snapshot cannot leave a paused backend missing a drive.
    return [(mount, path) for mount, path in manifest.ephemeral_mount_targets() if mount.ephemeral]


async def reapply_after_tar_resume(session: BaseSandboxSession) -> None:
    # These backends preserve the attached volumes when reusing a live workspace.
    retained = []
    if session._can_reuse_preserved_workspace_on_resume():
        retained = [
            (mount, path)
            for mount, path in session.state.manifest.mount_targets()
            if not mount.ephemeral
        ]
    await manifest_ops.reapply_except_retained_mounts(session, retained)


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
