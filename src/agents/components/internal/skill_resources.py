"""Snapshot application-approved package files without acquiring execution rights."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from ...exceptions import UserError
from .archive import MAX_BYTES, MAX_FILES, path_parts

if TYPE_CHECKING:
    from ...experimental.components import ScriptRuntime


@dataclass(frozen=True, kw_only=True)
class SkillPolicy:
    """Trusted factory settings. An omitted permission inherits the agent setting."""

    allow_resources: bool | None = None
    allow_scripts: bool | None = None
    script_runtime: ScriptRuntime | None = None
    local: Literal["skill", "plugin"] | None = None

    def __post_init__(self) -> None:
        for flag in (self.allow_resources, self.allow_scripts):
            if flag is not None and not isinstance(flag, bool):
                raise TypeError("Skill permissions must be boolean.")
        if self.script_runtime is not None:
            from ...experimental.components import ScriptRuntime

            if not isinstance(self.script_runtime, ScriptRuntime):
                raise TypeError("script_runtime must be a ScriptRuntime.")
            if self.allow_scripts is not True:
                raise UserError("script_runtime requires allow_scripts=True.")

    @property
    def include_files(self) -> bool:
        return self.allow_resources is not False or self.allow_scripts is True


ROOTS = ("references", "assets", "scripts")
Files = tuple[tuple[str, bytes], ...]


def fingerprint(*values: object) -> str:
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def snapshot(files: Mapping[str, bytes], *, prefix: str = "") -> Files:
    result: list[tuple[str, bytes]] = []
    remaining = MAX_BYTES
    for name, data in files.items():
        if not name.startswith(prefix) or name.endswith("/"):
            continue
        path = name[len(prefix) :]
        if not path.startswith(tuple(root + "/" for root in ROOTS)):
            continue
        path_parts(path)
        if not isinstance(data, bytes) or len(data) > remaining or len(result) >= MAX_FILES:
            raise UserError("Invalid or oversized skill resources.")
        remaining -= len(data)
        result.append((path, data))
    return tuple(sorted(result))


def local_files(directory: Path) -> Files:
    """Walk only the three approved folders of a trusted, stable directory."""
    files: dict[str, bytes] = {}
    remaining = MAX_BYTES
    visited = 0
    root = directory.resolve(strict=True)

    def visit(path: Path) -> None:
        nonlocal remaining, visited
        visited += 1
        relative = path.relative_to(root).as_posix()
        path_parts(relative)
        mode = path.lstat().st_mode
        if visited > MAX_FILES or path.resolve(strict=True) != path:
            raise UserError("Invalid skill resource tree.")
        if stat.S_ISDIR(mode):
            for child in path.iterdir():
                visit(child)
            return
        if not stat.S_ISREG(mode) or path.parent == root:
            raise UserError("Expected regular files in skill resource folders.")
        with open(
            path, "rb", opener=lambda p, f: os.open(p, f | getattr(os, "O_NOFOLLOW", 0))
        ) as stream:
            data = stream.read(remaining + 1)
        remaining -= len(data)
        if remaining < 0:
            raise UserError("Skill resources exceed 16 MiB.")
        files[relative] = data

    for folder in ROOTS:
        path = root / folder
        if path.is_symlink() or path.exists():
            visit(path)
    return snapshot(files)


def text(path: str, data: bytes) -> str | None:
    # Only publish recognized text formats. An ASCII-only binary asset is still private.
    if Path(path).suffix.lower() not in {
        ".txt",
        ".md",
        ".csv",
        ".tsv",
        ".json",
        ".yaml",
        ".yml",
        ".toml",
        ".xml",
        ".html",
        ".sql",
        ".py",
        ".sh",
        ".js",
        ".cjs",
        ".mjs",
        ".ts",
        ".css",
        ".jinja",
        ".jinja2",
        ".tmpl",
    }:
        return None
    try:
        value = data.decode()
    except UnicodeDecodeError:
        return None
    return None if "\x00" in value else value


def page(files: Files, path: str, offset: int) -> str:
    if offset < 0:
        return "Invalid offset."
    if not path:
        names = [name for name, data in files if text(name, data) is not None]
        end = offset + 8
        return json.dumps(
            {"paths": names[offset:end], "next_offset": end if end < len(names) else None}
        )
    data = dict(files).get(path)
    value = text(path, data) if data is not None else None
    if value is None:
        return "Resource unavailable."
    end = offset + 4096
    return json.dumps(
        {"text": value[offset:end], "next_offset": end if end < len(value) else None},
        ensure_ascii=False,
    )
