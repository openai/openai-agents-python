from __future__ import annotations

import ipaddress
import os
import re
from dataclasses import dataclass, field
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


@dataclass(frozen=True, kw_only=True)
class Sandbox:
    """A caller-owned executor. Supply the current address and credential on every open."""

    id: str
    url: str = field(repr=False)
    cwd: str | os.PathLike[str]
    token: str = field(repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not self.id.strip() or self.id == "local":
            raise ValueError("Expected a nonempty executor ID other than 'local'.")
        if not isinstance(self.url, str):
            raise ValueError("Expected a WebSocket URL.")
        _validate_url(self.url)
        if not isinstance(self.token, str) or not _BEARER.fullmatch(self.token):
            raise ValueError("Expected a nonempty bearer token.")
        path = os.fspath(self.cwd)
        # Validate the executor's path without resolving it on the worker.
        if "\x00" in path or not (
            PurePosixPath(path).is_absolute() or PureWindowsPath(path).is_absolute()
        ):
            raise ValueError("Expected an absolute executor directory.")
