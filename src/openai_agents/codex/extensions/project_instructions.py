"""Host-selected guidance, independent of workspace and tool access.

Importing this module reads no files. Select trusted sources explicitly with
``ProjectInstructions.load`` and inspect the text and source receipts before
passing the snapshot as ``Agent(project_instructions=...)``. Session setup
rechecks the selection and disables the native discovery pass. Active sessions
keep their reviewed text; closing a session does not erase model history.
"""

import hashlib
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from typing_extensions import deprecated as _deprecated

__all__ = [
    "InstructionSource",
    "ProjectInstructions",
    "load_project_instructions",
]


def _open_flag(name: str) -> int:
    flag = getattr(os, name, None)
    if not isinstance(flag, int):
        raise NotImplementedError(f"Safe instruction loading requires os.{name}")
    return flag


@dataclass(frozen=True)
class InstructionSource:
    """A unique loaded file, hashing the raw bytes before import expansion."""

    path: Path
    sha256: str
    size_bytes: int
    source: Literal["user", "project", "file", "import"]
    imported_from: Path | None = None


@dataclass(frozen=True)
class ProjectInstructions:
    """Project guidance and the files it came from. Use ``ProjectInstructions.load`` to read it.

    ``sha256`` hashes the exact selected UTF-8 text.
    Sources follow first-use order; each file contributes text only once.
    """

    instructions: str
    sources: tuple[InstructionSource, ...]
    root: Path
    cwd: Path
    user_file: Path | None
    filenames: tuple[str, ...]
    max_bytes: int
    allow_imports: bool
    import_files: tuple[Path, ...]
    root_markers: tuple[str, ...] | None = None
    files: tuple[Path, ...] = ()

    @staticmethod
    def load(
        *,
        trusted: bool,
        user_file: Path | None = None,
        files: tuple[Path, ...] = (),
        root: Path | None = None,
        cwd: Path | None = None,
        root_markers: tuple[str, ...] = (".git",),
        fallback_filenames: tuple[str, ...] = (),
        import_files: tuple[Path, ...] = (),
        max_bytes: int = 32_768,
    ) -> "ProjectInstructions":
        """Read guidance from files the application trusts.

        Set trusted=True only after deciding the sources are safe to read.
        Inspect the returned instructions and sources before passing the snapshot
        to an Agent. The SDK checks the files again when the session opens.

        Personal guidance requires user_file; no home/config lookup occurs. Order is
        personal file, explicit files, then ancestor-to-cwd project guidance. root is
        a search ceiling. The nearest marker starts the chain; without one, only cwd
        participates. Each directory contributes its first existing file in order:
        AGENTS.override.md, AGENTS.md, then fallback_filenames. Empty files shadow
        lower-priority names. With no root, only the explicit files are read.

        Imports require individual import_files grants; traversal and symlinks fail.
        max_bytes bounds raw bytes across unique sources, including import lines.
        Loading instructions grants no tools or workspace access.
        """
        if trusted is not True:
            raise PermissionError("Explicitly trust instruction sources before reading")
        filenames: tuple[str, ...] = ()
        if root is not None:
            filenames = ("AGENTS.override.md", "AGENTS.md", *fallback_filenames)
            cwd = root if cwd is None else cwd
        else:
            if cwd is not None or not (user_file or files):
                raise ValueError("Select explicit files or provide a project root")
            root = cwd = Path(user_file or files[0]).parent
        return _load(
            root=root,
            cwd=cwd,
            user_file=user_file,
            filenames=filenames,
            max_bytes=max_bytes,
            allow_imports=bool(import_files),
            import_files=import_files,
            root_markers=root_markers,
            files=files,
        )

    def _revalidate(self) -> str:
        """Fail if selected files or discovery precedence changed since review."""
        current = _load(
            root=self.root,
            cwd=self.cwd,
            user_file=self.user_file,
            filenames=self.filenames,
            max_bytes=self.max_bytes,
            allow_imports=self.allow_imports,
            import_files=self.import_files,
            root_markers=self.root_markers,
            files=self.files,
        )
        if self != current:
            raise ValueError("Review the changed project instructions before opening a session")
        return self.instructions

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.instructions.encode("utf-8")).hexdigest()


@_deprecated("Use ProjectInstructions.load and Agent.project_instructions.", category=None)
def load_project_instructions(
    *,
    root: Path,
    cwd: Path,
    user_file: Path | None = None,
    filenames: tuple[str, ...] = ("AGENTS.md",),
    max_bytes: int = 32_768,
    allow_imports: bool = False,
    import_files: tuple[Path, ...] = (),
) -> ProjectInstructions:
    """Deprecated. Prefer ProjectInstructions.load for precedence and trust checks.

    The legacy loader preserves its original all-filenames ordering. Pass the
    snapshot as Agent.project_instructions to prevent native duplicate discovery.

    This loader reads trusted user guidance, then each root-to-cwd directory's named files.

    Paths must be absolute, without ``..`` or symlink components; cwd must be
    under root. All configured filenames are loaded in order in each directory.
    Missing project files are skipped; an explicit user file must exist. No home,
    environment, Git-root, configuration or filesystem discovery is performed.

    With ``allow_imports=True``, a standalone line ``@relative/path`` is replaced
    by that UTF-8 file's text. Paths are relative to the containing file, without
    traversal, absolute paths, shell expansion or quoting. Each target must also
    be individually listed in the host's ``import_files`` grant, even inside the
    project root. Project text cannot grant access to host files. Imports are
    disabled by default, leaving such lines literal. Cycles and chains beyond
    64 files fail. Repeated files contribute only at their first occurrence.

    ``max_bytes`` bounds total raw bytes across unique files, including import
    directives. Oversized files fail rather than truncate. Only single-link
    regular files are accepted. Descriptor-relative, no-follow opens prevent
    symlink substitution; platforms without these primitives fail closed.
    OSError, UnicodeError or ValueError aborts without returning a partial result.
    The host must prevent concurrent edits when requiring a coherent snapshot
    across multiple files; hashes describe the bytes actually read.
    """
    return _load(
        root=root,
        cwd=cwd,
        user_file=user_file,
        filenames=filenames,
        max_bytes=max_bytes,
        allow_imports=allow_imports,
        import_files=import_files,
        root_markers=None,
        files=(),
    )


def _has_marker(path: Path, names: tuple[str, ...]) -> bool:
    descriptor = _directory(path)
    try:
        for name in names:
            try:
                info = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                raise ValueError("Project root markers must be regular files or directories")
            return True
        return False
    finally:
        os.close(descriptor)


def _load(
    *,
    root: Path,
    cwd: Path,
    user_file: Path | None,
    filenames: tuple[str, ...],
    max_bytes: int,
    allow_imports: bool,
    import_files: tuple[Path, ...],
    root_markers: tuple[str, ...] | None,
    files: tuple[Path, ...],
) -> ProjectInstructions:
    if os.open not in os.supports_dir_fd:
        raise NotImplementedError("Safe instruction loading requires no-follow directory opens")
    root = _absolute(root)
    cwd = _absolute(cwd)
    if not cwd.is_relative_to(root):
        raise ValueError("cwd must be under root")
    if max_bytes < 0:
        raise ValueError("max_bytes must be nonnegative")
    filenames = tuple(filenames)
    for name in (*filenames, *(root_markers or ())):
        if not name or name in (".", "..") or "/" in name or "\\" in name or "\0" in name:
            raise ValueError("Each instruction filename must be a basename")
    user_file = _absolute(user_file) if user_file is not None else None
    files = tuple(_absolute(path) for path in files)
    import_files = tuple(_absolute(path) for path in import_files)
    grants = set(import_files)
    sources: list[InstructionSource] = []
    present: set[Path] = set()
    loaded: set[tuple[int, int]] = set()
    active: set[tuple[int, int]] = set()
    remaining = max_bytes

    def load(
        path: Path,
        source: Literal["user", "project", "file", "import"],
        *,
        parent: Path | None = None,
        optional: bool = False,
    ) -> str | None:
        nonlocal remaining
        entry = _read(path, remaining, optional=optional, loaded=loaded)
        if entry is None:
            return None
        present.add(path)
        identity, data = entry
        if identity in active:
            raise ValueError("Instruction import cycle")
        if data is None:
            return None
        if len(active) >= 64:
            raise ValueError("Instruction import depth exceeds 64 files")
        remaining -= len(data)
        text = data.decode("utf-8")
        sources.append(
            InstructionSource(
                path=path,
                sha256=hashlib.sha256(data).hexdigest(),
                size_bytes=len(data),
                source=source,
                imported_from=parent,
            )
        )
        loaded.add(identity)
        if not allow_imports:
            return text
        active.add(identity)
        try:
            lines: list[str] = []
            for line in text.splitlines(keepends=True):
                directive = line.strip()
                if not directive.startswith("@"):
                    lines.append(line)
                    continue
                relative = Path(directive[1:])
                if (
                    not directive[1:]
                    or relative.is_absolute()
                    or ".." in relative.parts
                    or "\\" in directive
                    or directive[1:].startswith("~")
                ):
                    raise ValueError("Imports require a relative path without traversal")
                target = _absolute(path.parent / relative)
                if target not in grants:
                    raise ValueError("Instruction import requires an explicit file grant")
                included = load(target, "import", parent=path)
                if included is not None:
                    lines.append(included)
                    if line.endswith("\n") and not included.endswith("\n"):
                        lines.append("\n")
            return "".join(lines)
        finally:
            active.remove(identity)

    # Validate the directory even when no guidance files have been configured.
    descriptor = _directory(cwd)
    os.close(descriptor)
    parts: list[str] = []
    if user_file is not None:
        text = load(user_file, "user")
        if text is not None:
            parts.append(text)
    for path in files:
        text = load(path, "file")
        if text is not None:
            parts.append(text)
    directories = [root]
    for component in cwd.relative_to(root).parts:
        directories.append(directories[-1] / component)
    if root_markers is not None and filenames:
        start = next(
            (path for path in reversed(directories) if _has_marker(path, root_markers)), cwd
        )
        directories = directories[directories.index(start) :]
    for directory in directories:
        for name in filenames:
            path = directory / name
            text = load(path, "project", optional=True)
            if text is not None:
                parts.append(text)
            if root_markers is not None and path in present:
                break
    return ProjectInstructions(
        instructions="\n\n".join(parts),
        sources=tuple(sources),
        root=root,
        cwd=cwd,
        user_file=user_file,
        filenames=filenames,
        max_bytes=max_bytes,
        allow_imports=allow_imports,
        import_files=import_files,
        root_markers=root_markers,
        files=files,
    )


def _absolute(path: Path) -> Path:
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("Instruction paths must be absolute without traversal")
    return path


def _directory(path: Path) -> int:
    flags = os.O_RDONLY | _open_flag("O_DIRECTORY") | _open_flag("O_NOFOLLOW")
    descriptor = os.open(path.anchor, flags)
    try:
        for component in path.parts[1:]:
            child = os.open(component, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _read(
    path: Path, remaining: int, *, optional: bool, loaded: set[tuple[int, int]]
) -> tuple[tuple[int, int], bytes | None] | None:
    """Return no entry for a missing file and no new bytes for an alias."""
    directory = _directory(path.parent)
    try:
        try:
            descriptor = os.open(
                path.name,
                os.O_RDONLY | _open_flag("O_NOFOLLOW") | _open_flag("O_NONBLOCK"),
                dir_fd=directory,
            )
        except FileNotFoundError:
            if optional:
                return None
            raise
    finally:
        os.close(directory)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Instructions require regular, single-link files")
        identity = (info.st_dev, info.st_ino)
        if identity in loaded:
            return identity, None
        if info.st_size > remaining:
            raise ValueError("Instruction byte budget exceeded")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            data = stream.read(remaining + 1)
        if len(data) > remaining:
            raise ValueError("Instruction byte budget exceeded")
        return identity, data
    finally:
        os.close(descriptor)
