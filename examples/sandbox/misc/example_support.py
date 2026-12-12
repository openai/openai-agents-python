from __future__ import annotations

import os
import stat
import sys
from collections.abc import Mapping
from pathlib import Path

from agents.sandbox import Manifest
from agents.sandbox.entries import File


def write_export_file(
    output_dir: Path, relative_path: Path, payload: bytes | str, written: set[tuple[int, int]]
) -> Path:
    """Write to a trusted output directory without replacing another file from this export."""
    if relative_path.anchor or not relative_path.parts or ".." in relative_path.parts:
        raise ValueError("Invalid relative path for export")
    if os.name == "nt":
        # A POSIX filename can select a Windows data stream or alias another file.
        for part in relative_path.parts:
            if sys.version_info >= (3, 13):
                reserved = os.path.isreserved(part)
            else:
                reserved = ":" in part or part.endswith((" ", ".")) or Path(part).is_reserved()
            if reserved:
                raise ValueError("Cannot export a reserved Windows filename")

    target = output_dir / relative_path
    # Windows path equality ignores case even when the volume distinguishes two directories.
    root_parts = output_dir.resolve(strict=True).parts
    if target.resolve().parts[: len(root_parts)] != root_parts:
        raise ValueError("Cannot export outside the output directory")
    try:
        existing = target.stat()
    except FileNotFoundError:
        target.parent.mkdir(parents=True, exist_ok=True)
    else:
        if not stat.S_ISREG(existing.st_mode) or existing.st_nlink > 1:
            raise ValueError("Cannot export over a special file or a hard link")
        # Case aliases, short names and symlinks can reach the same local file.
        if (existing.st_dev, existing.st_ino) in written:
            raise ValueError("Cannot export two paths to the same file")

    if isinstance(payload, str):
        target.write_text(payload, encoding="utf-8")
    else:
        target.write_bytes(bytes(payload))
    saved = target.stat()
    written.add((saved.st_dev, saved.st_ino))
    return target


def text_manifest(files: Mapping[str, str]) -> Manifest:
    """Build a manifest from in-memory UTF-8 text files."""

    return Manifest(
        entries={path: File(content=contents.encode("utf-8")) for path, contents in files.items()}
    )


def tool_call_name(raw_item: object) -> str:
    """Return a readable name for a raw tool call item."""

    if isinstance(raw_item, dict):
        name = raw_item.get("name")
        item_type = raw_item.get("type")
    else:
        name = getattr(raw_item, "name", None)
        item_type = getattr(raw_item, "type", None)

    if isinstance(name, str) and name:
        return name
    if item_type == "shell_call":
        return "shell"
    if isinstance(item_type, str):
        return item_type
    return ""
