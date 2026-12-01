"""Addresses for Codex executors and a local development sandbox."""

import asyncio
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from os import PathLike
from pathlib import Path

from .._codex_executor import Sandbox
from ._server import digest, loopback_server

__all__ = ["Sandbox", "local_sandbox"]


@asynccontextmanager
async def local_sandbox(
    cwd: str | PathLike[str] = ".", *, id: str | None = None
) -> AsyncIterator[Sandbox]:
    """Run a private exec-server on a kernel-assigned loopback port for this block."""
    directory = await asyncio.to_thread(Path(cwd).resolve, strict=True)
    if not await asyncio.to_thread(directory.is_dir):
        raise ValueError("Expected an executor directory.")
    token = secrets.token_urlsafe(32)
    async with loopback_server(digest(token), cwd=directory) as (_, url):
        yield Sandbox(
            id=id if id is not None else f"sandbox-{secrets.token_hex(8)}",
            url=url,
            cwd=str(directory),
            token=token,
        )
