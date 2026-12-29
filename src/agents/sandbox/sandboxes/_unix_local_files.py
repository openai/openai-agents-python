"""Descriptor-relative host I/O for the UnixLocal workspace boundary."""

from __future__ import annotations

import io
import os
import stat
import sys
import threading
import weakref

if sys.platform == "win32":  # pragma: no cover
    raise ImportError("UnixLocal file operations are not supported on Windows.")

from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

from ..manifest import Manifest
from ..workspace_paths import WorkspacePathPolicy
from ._unix_local_file_ops import _DIRECTORY_FLAGS, _FileOps


class _WorkspaceRollback:
    """Live directory identities for a fresh workspace that may be sealed during startup."""

    # Leave descriptor capacity for the manifest workers even on a large copy.
    _MAX_PINS = 64

    def __init__(self, root: Path, identity: os.stat_result) -> None:
        self.root = root
        self.identity = identity
        self.staged: dict[int, dict[str, tuple[int, int | None]]] = {}
        self._pins: dict[int, int] = {}
        self._retry_mtimes: dict[int, int] = {}
        self._lock = threading.Lock()
        self.close = weakref.finalize(self, self._release, self._pins)
        self.pin(root, identity)

    @staticmethod
    def _release(pins: dict[int, int]) -> None:
        while pins:
            with suppress(OSError):
                os.close(pins.popitem()[1])

    def pin(self, name: str | Path, expected: os.stat_result, parent_fd: int | None = None) -> None:
        # An open directory prevents inode reuse between materialization and rollback.
        with self._lock, suppress(OSError):
            if len(self._pins) >= self._MAX_PINS or not self.close.alive:
                return
            fd = os.open(name, _DIRECTORY_FLAGS, dir_fd=parent_fd)
            try:
                if sys.platform == "linux" and parent_fd is not None:
                    root_fd = self._pins.get(self.identity.st_ino)
                    if root_fd is None or self._linux_mount_id(fd) != self._linux_mount_id(root_fd):
                        return
                if os.path.samestat(expected, os.fstat(fd)) and expected.st_ino not in self._pins:
                    self._pins[expected.st_ino] = fd
                    return
            finally:
                if self._pins.get(expected.st_ino) != fd:
                    os.close(fd)

    def remove(self) -> None:
        with self._lock:
            if (
                self.identity.st_ino not in self._pins
                and self.identity.st_ino not in self._retry_mtimes
            ):
                return
            try:
                # Allow host aliases of the temporary base, never a symlink at the workspace itself.
                root = self.root.parent.resolve() / self.root.name
                with _FileOps().parent(root) as (parent_fd, name):
                    self._remove_directory(parent_fd, name, self.identity)
            except OSError:
                # A caller can repair permissions without changing directory contents. Remember
                # surviving directories through their original handles, even those now mode 000.
                for inode, fd in self._pins.items():
                    with suppress(OSError):
                        directory = os.fstat(fd)
                        if directory.st_nlink:
                            self._retry_mtimes[inode] = directory.st_mtime_ns
                raise
            finally:
                self.close()

    @staticmethod
    def _linux_mount_id(fd: int) -> bytes:
        # A bind mount can share a device with its parent. Check the opened directory.
        with open(f"/proc/self/fdinfo/{fd}", "rb") as info:
            for line in info:
                if line.startswith(b"mnt_id:"):
                    return line
        raise OSError("Cannot determine workspace mount")

    @staticmethod
    def _children(
        fd: int, staged: dict[str, tuple[int, int | None]], *, recorded_only: bool
    ) -> Iterator[tuple[str, os.stat_result, bool]]:
        # Resolve SDK names first. A listing can report a different spelling of a replacement.
        replaced: set[int] = set()
        for name, (inode, written) in staged.items():
            with suppress(FileNotFoundError):
                child = os.stat(name, dir_fd=fd, follow_symlinks=False)
                matches_type = stat.S_ISDIR if written is None else stat.S_ISREG
                if child.st_ino == inode and matches_type(child.st_mode):
                    yield name, child, True
                else:
                    replaced.add(child.st_ino)

        # Preserve ordinary cleanup of recursive copies only where search was already allowed.
        if not recorded_only:
            for name in os.listdir(fd):
                if name not in staged:
                    with suppress(FileNotFoundError):
                        child = os.stat(name, dir_fd=fd, follow_symlinks=False)
                        if child.st_ino not in replaced:
                            yield name, child, False

    def _remove_directory(
        self,
        parent_fd: int,
        name: str,
        expected: os.stat_result,
        *,
        owned: bool = True,
        search_added: bool = False,
        remove_self: bool = True,
    ) -> None:
        fd = os.open(name, _DIRECTORY_FLAGS, dir_fd=parent_fd)
        restore_mode = None
        try:
            directory = os.fstat(fd)
            if directory.st_dev != self.identity.st_dev or not os.path.samestat(
                directory, expected
            ):
                return
            if sys.platform == "linux" and self._linux_mount_id(fd) != self._linux_mount_id(
                parent_fd
            ):
                return

            retry = not self._pins
            if retry and self._retry_mtimes.get(directory.st_ino) != directory.st_mtime_ns:
                return
            staged = self.staged.get(directory.st_ino, {})
            mode = stat.S_IMODE(directory.st_mode)
            access = stat.S_IWUSR | stat.S_IXUSR
            needs_access = owned and directory.st_ino in self._pins and mode & access != access
            if needs_access and staged:
                # If repair fails, originally searchable directories still allow ordinary traversal.
                with suppress(OSError):
                    os.fchmod(fd, mode | access)
                    restore_mode = mode

            # Write permission affects this directory's entries. Search affects all descendants.
            search_added = search_added or (needs_access and not mode & stat.S_IXUSR)
            for child_name, child, recorded in self._children(
                fd, staged, recorded_only=search_added or retry
            ):
                if child.st_dev != directory.st_dev:
                    continue
                can_remove = not needs_access or (restore_mode is not None and recorded)
                with suppress(OSError):
                    if stat.S_ISDIR(child.st_mode):
                        if child.st_ino not in self._pins:
                            if search_added:
                                continue
                            can_remove = not needs_access
                        self._remove_directory(
                            fd,
                            child_name,
                            child,
                            owned=recorded,
                            search_added=search_added,
                            remove_self=can_remove,
                        )
                    elif can_remove:
                        # After releasing the handles, only remove unchanged staged files.
                        if needs_access or search_added or retry:
                            if staged[child_name][1] != child.st_mtime_ns:
                                continue
                        os.unlink(child_name, dir_fd=fd)
            if remove_self and os.path.samestat(
                directory, os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            ):
                try:
                    os.rmdir(name, dir_fd=parent_fd)
                except OSError:
                    if retry:
                        # A partial retry can itself change the directory's mtime.
                        self._retry_mtimes[directory.st_ino] = os.fstat(fd).st_mtime_ns
                    raise
                self._retry_mtimes.pop(directory.st_ino, None)
                restore_mode = None
        finally:
            if restore_mode is not None:
                with suppress(OSError):
                    os.fchmod(fd, restore_mode)
            os.close(fd)


class _UnixLocalFiles(_FileOps):
    def __init__(self, manifest: Manifest) -> None:
        self._roots: dict[str, Path] = {}
        self.rollback: _WorkspaceRollback | None = None
        self.configure(manifest)

    def discard_rollback(self) -> None:
        if self.rollback is not None:
            self.rollback.close()
            self.rollback = None

    def _record_directory(self, parent_fd: int, name: str) -> None:
        if self.rollback is None:
            return
        with suppress(OSError):
            parent = os.fstat(parent_fd)
            if parent.st_dev == self.rollback.identity.st_dev:
                entry = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                self.rollback.pin(name, entry, parent_fd)
                self.rollback.staged.setdefault(parent.st_ino, {})[name] = (entry.st_ino, None)

    def _record_write(self, path: Path, stream: io.BufferedWriter) -> None:
        if self.rollback is None:
            return
        stream.flush()
        with suppress(OSError):
            entry = os.fstat(stream.fileno())
            if entry.st_dev == self.rollback.identity.st_dev:
                # Pair the inode with mtime because the SDK's own chmod changes ctime.
                with self.parent(path) as (parent_fd, name):
                    parent = os.fstat(parent_fd)
                    self.rollback.staged.setdefault(parent.st_ino, {})[name] = (
                        entry.st_ino,
                        entry.st_mtime_ns,
                    )

    def configure(self, manifest: Manifest) -> None:
        # Trusted configuration can change grants, but unchanged aliases must stay pinned even
        # when an occupant replaces their filesystem entries between operations.
        paths = (manifest.root, *(grant.path for grant in manifest.extra_path_grants))
        self._roots = {
            path: self._roots[path] if path in self._roots else Path(path).resolve()
            for path in paths
        }
        self._policy = WorkspacePathPolicy(
            root=self._roots[manifest.root],
            extra_path_grants=tuple(
                grant.model_copy(update={"path": str(self._roots[grant.path])})
                for grant in manifest.extra_path_grants
            ),
        )

    def authorize(self, path: Path, *, for_write: bool = False) -> Path:
        # Reauthorize resolved paths against captured roots without following new symlinks.
        return self._policy.normalize_path(path, for_write=for_write)

    def is_workspace_symlink(self, path: Path) -> bool:
        # Non-strict resolution can return the original path for a symlink cycle.
        try:
            with self.parent(path, for_write=True) as (parent_fd, name):
                entry = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            return False
        if not stat.S_ISLNK(entry.st_mode):
            return False
        self._policy.absolute_workspace_path(path)
        return True

    @staticmethod
    def symlink_target_exists(target: Path) -> bool:
        # Only a dangling link can skip the selected user's target permission check.
        try:
            target.stat()
        except (FileNotFoundError, NotADirectoryError):
            return False
        return True

    def rm(self, path: Path, *, recursive: bool) -> None:
        if recursive:
            self._policy.validate_recursive_remove(path)
        super().rm(path, recursive=recursive)

    @contextmanager
    def parent(
        self, path: Path, *, for_write: bool = False, create_parents: bool = False
    ) -> Iterator[tuple[int, str]]:
        path = self.authorize(path, for_write=for_write)
        with super().parent(path, for_write=for_write, create_parents=create_parents) as parent:
            yield parent
