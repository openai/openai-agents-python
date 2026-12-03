"""Explicit, host-authorized instruction snapshots for ``Agent.instructions``.

Importing this module reads no files. Call ``load_project_instructions`` only after
trusting the project guidance, then pass the returned ``instructions`` to an Agent.
Use the snapshot with ``Agent.run(..., environment=None)``. Native workspace
sessions independently discover project guidance and can duplicate these files;
Python exposes no switch to disable that discovery. This utility cannot enforce
its grants or byte budget on native discovery. Do not combine the snapshot with
a native workspace when requiring bounded sources without duplication.

This does not sandbox instructions or restrict tools: trusted text can influence
model behavior. Never grant an untrusted project or a directory containing secrets.
The loader neither reads user configuration nor changes a running session.
"""

import hashlib
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from typing_extensions import deprecated as _deprecated

__all__ = ["InstructionSource", "ProjectInstructions", "load_project_instructions"]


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
    source: Literal["user", "project", "import"]
    imported_from: Path | None = None


@dataclass(frozen=True)
class ProjectInstructions:
    """Snapshot and loader settings, not an attestation of native runtime settings.

    ``sha256`` hashes the exact UTF-8 string to pass to ``Agent.instructions``.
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

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.instructions.encode("utf-8")).hexdigest()


@_deprecated("Use workspace AGENTS.md or pass trusted text to Agent.instructions.", category=None)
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
    """Deprecated. Let Codex discover `AGENTS.md` in an existing workspace.

    With `environment=None`, pass trusted text to `Agent(instructions=...)`.
    Applications that load files must enforce their own source and size limits.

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
    if os.open not in os.supports_dir_fd:
        raise NotImplementedError("Safe instruction loading requires no-follow directory opens")
    root = _absolute(root)
    cwd = _absolute(cwd)
    if not cwd.is_relative_to(root):
        raise ValueError("cwd must be under root")
    if max_bytes < 0:
        raise ValueError("max_bytes must be nonnegative")
    filenames = tuple(filenames)
    for name in filenames:
        if not name or name in (".", "..") or "/" in name or "\\" in name or "\0" in name:
            raise ValueError("Each instruction filename must be a basename")
    user_file = _absolute(user_file) if user_file is not None else None
    import_files = tuple(_absolute(path) for path in import_files)
    grants = set(import_files)
    sources: list[InstructionSource] = []
    loaded: set[Path] = set()
    active: set[Path] = set()
    remaining = max_bytes

    def load(
        path: Path,
        source: Literal["user", "project", "import"],
        *,
        parent: Path | None = None,
        optional: bool = False,
    ) -> str | None:
        nonlocal remaining
        if path in active:
            raise ValueError("Instruction import cycle")
        if path in loaded:
            return None
        if len(active) >= 64:
            raise ValueError("Instruction import depth exceeds 64 files")
        data = _read(path, remaining, optional=optional)
        if data is None:
            return None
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
        loaded.add(path)
        if not allow_imports:
            return text
        active.add(path)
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
            active.remove(path)

    # Validate the directory even when no guidance files have been configured.
    descriptor = _directory(cwd)
    os.close(descriptor)
    parts: list[str] = []
    if user_file is not None:
        text = load(user_file, "user")
        if text is not None:
            parts.append(text)
    directories = [root]
    for component in cwd.relative_to(root).parts:
        directories.append(directories[-1] / component)
    for directory in directories:
        for name in filenames:
            text = load(directory / name, "project", optional=True)
            if text is not None:
                parts.append(text)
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


def _read(path: Path, remaining: int, *, optional: bool) -> bytes | None:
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
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Instructions require regular, single-link files")
        if info.st_size > remaining:
            raise ValueError("Instruction byte budget exceeded")
        data = stream.read(remaining + 1)
        if len(data) > remaining:
            raise ValueError("Instruction byte budget exceeded")
        return data
