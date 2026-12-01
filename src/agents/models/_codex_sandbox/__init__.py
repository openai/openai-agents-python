"""Private executor launch and connection details.

Pass the executor cwd to CodexProvider. Configure its URL and raw bearer in
the selected entry of Core's environments.toml. Use a dedicated, short-lived
CODEX_HOME with a private file for temporary credentials. The launcher never
changes a worker's environment or writes its connection settings.
"""

from __future__ import annotations

import asyncio
import os
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from .._codex_executor import _BEARER as _BEARER, Sandbox, _validate_url as _validate_url
from ._server import cli_command, digest, serve

__all__ = ["Sandbox", "local_sandbox"]


@asynccontextmanager
async def local_sandbox(
    cwd: str | os.PathLike[str] = ".",
    *,
    id: str | None = None,
) -> AsyncIterator[Sandbox]:
    """Supervise the installed exec-server on a private loopback port for this scope."""
    command = await asyncio.to_thread(cli_command)
    directory = await asyncio.to_thread(Path(cwd).resolve, strict=True)
    if not await asyncio.to_thread(directory.is_dir):
        raise ValueError("Expected an executor directory.")
    token = secrets.token_urlsafe(32)
    async with serve(command, "ws://127.0.0.1:0", digest(token), cwd=directory) as (_, url):
        yield Sandbox(
            id=id if id is not None else f"sandbox-{secrets.token_hex(8)}",
            url=url,
            cwd=str(directory),
            token=token,
        )
