"""Shared payload and command lifetimes; providers retain transport and policy."""

from __future__ import annotations

import io
from pathlib import Path

from ..errors import WorkspaceArchiveWriteError, WorkspaceWriteTypeError
from ..util.tar_utils import UnsafeTarMemberError, validate_tar_bytes


def workspace_payload(data: io.IOBase, *, path: Path) -> bytes | bytearray:
    payload = data.read()
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    if not isinstance(payload, bytes | bytearray):
        raise WorkspaceWriteTypeError(path=path, actual_type=type(payload).__name__)
    return payload


def validate_workspace_tar(payload: bytes, *, path: Path) -> None:
    try:
        validate_tar_bytes(payload, allow_external_symlink_targets=False)
    except UnsafeTarMemberError as error:
        raise WorkspaceArchiveWriteError(
            path=path,
            context={
                "reason": "unsafe_or_invalid_tar",
                "member": error.member,
                "detail": str(error),
            },
            cause=error,
        ) from error
