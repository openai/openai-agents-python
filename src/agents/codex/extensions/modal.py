"""Run the Codex exec server in a short-lived Modal sandbox."""

import inspect
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any, cast

from agents.codex.engine import codex_version
from agents.codex.sandbox import Sandbox
from agents.codex.sandbox._server import digest, server_args

__all__ = ["modal_sandbox"]

_PORT = 9000
_WORKSPACE = "/workspace"
_LAUNCH_CODEX = """
import os
import sys
from codex_cli_bin import bundled_codex_path

os.execv(bundled_codex_path(), ["codex", *sys.argv[1:]])
"""


@asynccontextmanager
async def modal_sandbox(
    *, app_name: str = "agents-codex-sdk", timeout: int = 300
) -> AsyncIterator[Sandbox]:
    """Start a direct executor in /workspace and wait for termination on exit.

    Install modal>=1.6,<2 and configure MODAL_TOKEN_ID and MODAL_TOKEN_SECRET
    or a Modal profile. The app is reused across runs. Each call gets a fresh
    VM with a lifetime capped at timeout seconds. Use modal.Sandbox.from_id
    with the yielded ID to transfer files while the executor is running.
    """
    try:
        import modal
        from modal.sandbox import Probe
    except ImportError as error:
        raise ImportError("modal_sandbox requires modal>=1.6,<2. Install modal>=1.6,<2.") from error
    if "runtime" not in inspect.signature(modal.Sandbox.create).parameters:
        raise ImportError(
            "modal_sandbox requires modal>=1.6,<2 for VM sandboxes. Install modal>=1.6,<2."
        )

    app = await modal.App.lookup.aio(app_name, create_if_missing=True)
    image = (
        modal.Image.debian_slim(python_version="3.12")
        .apt_install("bubblewrap", "ripgrep")
        .pip_install(f"openai-codex-cli-bin=={codex_version()}")
        .workdir(_WORKSPACE)
    )
    token = secrets.token_urlsafe(32)
    # Modal 1.6 adds the VM runtime argument; the SDK extra pins an older release.
    create = cast(Callable[..., Awaitable[Any]], modal.Sandbox.create.aio)
    remote = await create(
        "python",
        "-c",
        _LAUNCH_CODEX,
        *server_args(f"ws://0.0.0.0:{_PORT}", digest(token)),
        app=app,
        image=image,
        # Codex uses Bubblewrap, which needs Linux user namespaces.
        runtime="vm",
        encrypted_ports=[_PORT],
        readiness_probe=Probe.with_tcp(_PORT),
        timeout=timeout,
    )
    try:
        await remote.wait_until_ready.aio(timeout=60)
        tunnels = await remote.tunnels.aio()
        host, port = tunnels[_PORT].tls_socket
        yield Sandbox(id=remote.object_id, url=f"wss://{host}:{port}", cwd=_WORKSPACE, token=token)
    finally:
        try:
            await remote.terminate.aio(wait=True)
        finally:
            await remote.detach.aio()
