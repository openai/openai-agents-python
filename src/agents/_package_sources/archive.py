"""Validate a bounded package in memory. No entry is extracted to the filesystem."""

from __future__ import annotations

import hashlib
import io
import os
import stat
import unicodedata
import zipfile
from collections.abc import AsyncIterator
from pathlib import Path

from ..exceptions import UserError

MAX_BYTES = 16 * 1024 * 1024
MAX_FILES = 1024


def path_parts(path: str) -> tuple[str, ...]:
    parts = tuple(path.split("/"))
    if (
        len(path) > 1024
        or len(parts) > 64
        or "\\" in path
        or ":" in path
        or any(ord(c) < 32 for c in path)
        or any(not part or part.endswith((" ", ".")) for part in parts)
    ):
        raise UserError("Invalid relative package path.")
    return parts


def read_zip(
    data: str | Path | bytes, *, marker: str, subpath: str | None, expected_sha256: str | None
) -> dict[str, bytes]:
    if isinstance(data, (str, Path)):
        path = Path(data)
        if not stat.S_ISREG(path.lstat().st_mode):
            raise UserError("Expected a regular file for the ZIP bundle.")
        with open(
            path, "rb", opener=lambda p, f: os.open(p, f | getattr(os, "O_NOFOLLOW", 0))
        ) as stream:
            data = stream.read(MAX_BYTES + 1)
    if not isinstance(data, bytes) or len(data) > MAX_BYTES:
        raise UserError("Expected a ZIP bundle of at most 16 MiB.")
    if expected_sha256 is not None and hashlib.sha256(data).hexdigest() != expected_sha256:
        raise UserError("ZIP digest mismatch.")
    root = path_parts(subpath) if subpath is not None else ()
    try:
        files = _entries(data)
    except Exception:
        files = {}
    # A single enclosing folder is common in exported skill bundles.
    if not root and (marker,) not in files and len({p[0] for p in files}) == 1:
        root = (next(iter(files))[0],)
    if (*root, marker) not in files:
        raise UserError(f"Invalid ZIP package or missing root {marker}.")
    return {"/".join(p[len(root) :]): body for p, body in files.items() if p[: len(root)] == root}


def _entries(data: bytes) -> dict[tuple[str, ...], bytes]:
    files = {}
    seen: set[tuple[str, ...]] = set()
    paths: dict[tuple[str, ...], tuple[str, ...]] = {}
    remaining = MAX_BYTES
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        if len(archive.filelist) > MAX_FILES:
            raise ValueError
        for item in archive.infolist():
            directory = item.is_dir()
            if (
                item.orig_filename != item.filename
                or item.flag_bits & 1
                or item.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                or stat.S_IFMT(item.external_attr >> 16)
                not in (0, stat.S_IFDIR if directory else stat.S_IFREG)
                or item.file_size > remaining
                or (directory and item.file_size)
            ):
                raise ValueError
            parts = path_parts(item.filename.removesuffix("/"))
            key = tuple(unicodedata.normalize("NFC", x).casefold() for x in parts)
            if key in seen or (not directory and key in paths):
                raise ValueError
            seen.add(key)
            for i in range(1, len(parts) + 1):
                prefix = parts[:i]
                if paths.setdefault(key[:i], prefix) != prefix or prefix in files:
                    raise ValueError
            if directory:
                # Keep a trailing slash so empty skill directories are visible to discovery.
                files[(*parts, "")] = b""
            else:
                with archive.open(item) as stream:
                    body = stream.read(remaining + 1)
                if len(body) != item.file_size or len(body) > remaining:
                    raise ValueError
                remaining -= len(body)
                files[parts] = body
    return files


async def read_bounded(chunks: AsyncIterator[bytes]) -> bytes:
    buf = bytearray()
    async for chunk in chunks:
        if len(buf) + len(chunk) > MAX_BYTES:
            raise ValueError
        buf.extend(chunk)
    return bytes(buf)
