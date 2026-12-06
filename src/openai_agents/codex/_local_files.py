"""Read an explicitly selected file without following links."""

import os
import stat
from pathlib import Path


def _open_flag(name: str) -> int:
    flag = getattr(os, name, None)
    if not isinstance(flag, int):
        raise NotImplementedError(f"Safe file loading requires os.{name}")
    return flag


def _absolute(path: Path) -> Path:
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("File paths must be absolute without traversal")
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
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Sources require regular, single-link files")
        if info.st_size > remaining:
            raise ValueError("File byte budget exceeded")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            data = stream.read(remaining + 1)
        if len(data) > remaining:
            raise ValueError("File byte budget exceeded")
        return data
    finally:
        os.close(descriptor)
