"""An executor address and its private native binding."""

from __future__ import annotations

import ipaddress
import os
import re
from dataclasses import dataclass, field
from os import PathLike, fspath
from pathlib import PurePosixPath, PureWindowsPath
from urllib.parse import urlsplit

_BEARER = re.compile(r"[A-Za-z0-9._~+/-]+=*")


def _validate_url(url: str) -> None:
    invalid = "Expected a WebSocket URL without credentials or a fragment."
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port
    except ValueError:
        pass
    else:
        if (
            parts.scheme in ("ws", "wss")
            and host
            and re.fullmatch(r"[a-zA-Z0-9:.-]+", host)
            and not host.startswith(".")
            and parts.username is None
            and not parts.fragment
            and port != 0
            and "\\" not in url
            and not any(ord(c) <= 32 or ord(c) == 127 for c in url)
        ):
            if parts.scheme == "wss" or host == "localhost":
                return
            try:
                if ipaddress.ip_address(host).is_loopback:
                    return
            except ValueError:
                pass
            raise ValueError("Use wss:// outside loopback.")
    raise ValueError(invalid)


def validate_token(token: str) -> None:
    if not isinstance(token, str) or not _BEARER.fullmatch(token):
        raise ValueError("Expected a non-empty bearer token")


@dataclass(frozen=True, kw_only=True)
class Sandbox:
    """An executor address. Supply it each time you open or restore a conversation."""

    id: str
    url: str = field(repr=False)
    cwd: str | PathLike[str]
    token: str = field(repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not self.id.strip() or self.id == "local":
            raise ValueError("Sandbox requires a non-empty id other than Codex's reserved 'local'")
        if not isinstance(self.url, str):
            raise ValueError("Expected a WebSocket URL.")
        _validate_url(self.url)
        validate_token(self.token)
        self._cwd_path()

    def _cwd_path(self) -> str:
        # Interpret the executor's path without resolving it on the worker.
        path = fspath(self.cwd)
        cwd = PurePosixPath(path) if path.startswith("/") else PureWindowsPath(path)
        if "\x00" in path or not cwd.is_absolute():
            raise ValueError("Expected an absolute executor directory.")
        return path

    def _params(self) -> dict[str, str | list[int]]:
        # A file URI can fold link/.. before the executor follows the link.
        # Send the path spelling, just as the provider does for a remote cwd.
        original = self._cwd_path()
        cwd: str | list[int] = original
        if os.name == "posix" and original.startswith("/"):
            # A //server/share spelling can be native or foreign. Keep both until
            # the executor reports its convention. An unencodable form cannot bind.
            try:
                cwd = list(os.fsencode(original))
            except UnicodeEncodeError:
                cwd = []
            try:
                original.encode("utf-8")
            except UnicodeEncodeError:
                original = ""
        return {
            "id": self.id,
            "url": self.url,
            "cwd": cwd,
            "original_cwd": original,
            "token": self.token,
        }
