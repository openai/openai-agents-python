"""Addresses for Codex executors and a local development sandbox."""

import asyncio
import ipaddress
import re
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from os import PathLike, fspath
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Literal
from urllib.parse import urlsplit

from openai_agents.codex.sandbox._server import PRIVATE_ENV, digest, loopback_server

__all__ = ["Sandbox", "local_sandbox"]


def validate_url(url: str) -> None:
    parts = urlsplit(url)
    host = parts.hostname
    if (
        parts.scheme not in ("ws", "wss")
        or not host
        or parts.username is not None
        or parts.fragment
        or parts.port == 0
        or "\\" in url
        or any(ord(c) <= 32 for c in url)
    ):
        raise ValueError("Expected an absolute WebSocket URL without user info or fragment")
    if parts.scheme == "ws" and host != "localhost":
        try:
            if ipaddress.ip_address(host).is_loopback:
                return
        except ValueError:
            pass
        raise ValueError("Use wss:// outside loopback")


def validate_token(token: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token):
        raise ValueError("Expected a non-empty bearer token")


def _cwd_uri(cwd: str | PathLike[str]) -> str:
    path = fspath(cwd)
    if "\x00" in path:
        raise ValueError("Invalid sandbox cwd")
    # Interpret the executor's path without consulting the harness filesystem.
    if path.startswith("/"):
        return PurePosixPath(path).as_uri()
    return PureWindowsPath(path).as_uri()


@dataclass(frozen=True, kw_only=True)
class Sandbox:
    """An executor address. Supply it each time you open or restore a conversation.

    Native commands and command hooks inherit core executor variables by default.
    With `inherit_env="all"`, they can read the executor's other variables,
    including tool credentials, except for reserved SDK and runtime variables.
    Use this only with an executor environment prepared for model-run commands.
    Stdio MCP servers have their own environment settings.

    Set `isolation="external"` only when the executor already restricts filesystem
    and network access for every command. This delegates isolation to that executor
    and can reduce approval prompts under `on-request`. Use `untrusted` for review
    of untrusted commands. Managed restrictions still apply. Never select external
    isolation for a development server running directly on your host.
    """

    id: str
    url: str
    cwd: str | PathLike[str]
    token: str = field(repr=False)
    inherit_env: Literal["core", "all"] = "core"
    isolation: Literal["workspace-write", "external"] = "workspace-write"

    def __post_init__(self) -> None:
        if not self.id.strip() or self.id == "local":
            raise ValueError("Sandbox requires a non-empty id other than Codex's reserved 'local'")
        validate_url(self.url)
        validate_token(self.token)
        _cwd_uri(self.cwd)
        if self.inherit_env not in ("core", "all"):
            raise ValueError("inherit_env must be 'core' or 'all'")
        if self.isolation not in ("workspace-write", "external"):
            raise ValueError("isolation must be 'workspace-write' or 'external'")

    def _params(self) -> dict[str, str | tuple[str, ...] | bool]:
        params: dict[str, str | tuple[str, ...] | bool] = {
            "id": self.id,
            "url": self.url,
            "cwd": _cwd_uri(self.cwd),
            "token": self.token,
        }
        if self.inherit_env == "all":
            params["inherit_env_except"] = PRIVATE_ENV
        if self.isolation == "external":
            params["external_sandbox"] = True
        return params


@asynccontextmanager
async def local_sandbox(
    cwd: str | PathLike[str] = ".", *, id: str | None = None
) -> AsyncIterator[Sandbox]:
    """Run a private exec-server on a kernel-assigned loopback port for this block."""
    directory = await asyncio.to_thread(Path(cwd).resolve, strict=True)
    token = secrets.token_urlsafe(32)
    async with loopback_server(digest(token), cwd=directory) as (_, url):
        yield Sandbox(
            id=id if id is not None else f"sandbox-{secrets.token_hex(8)}",
            url=url,
            cwd=str(directory),
            token=token,
        )
