"""Run the Codex exec server in a short-lived Modal sandbox."""

from __future__ import annotations

import asyncio
import inspect
import re
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from importlib import import_module

from ..logger import logger
from ..memory.session import await_session_mutation
from ..models._codex_sandbox import Sandbox
from ..models._codex_sandbox._server import digest, server_args

__all__ = ["modal_sandbox"]

_PORT = 9000
_WORKSPACE = "/workspace"
_LAUNCH_CODEX = """
import os
import sys
from codex_cli_bin import bundled_codex_path

path = str(bundled_codex_path())
os.execv(path, [path, *sys.argv[1:]])
"""


def _codex_version() -> str:
    try:
        native = import_module("agents.models._codex_native")
    except ModuleNotFoundError as error:
        if error.name != "agents.models._codex_native":
            raise
        # A Python-only provisioner uses the SDK's pinned Core version.
        return "0.172.0"
    return str(native.CODEX_VERSION)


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
    if type(timeout) is not int or not 1 <= timeout <= 86400:
        raise ValueError("Modal VM lifetime must be between 1 and 86400 seconds.")
    try:
        modal = import_module("modal")
    except ModuleNotFoundError as error:
        if error.name != "modal":
            raise
        raise ImportError("Install modal>=1.6,<2 to provision a Codex VM.") from None
    try:
        inspect.signature(modal.Sandbox.create.aio).bind_partial(runtime="vm")
    except TypeError:
        raise RuntimeError(
            "This helper requires a VM-capable Modal client (modal>=1.6,<2)."
        ) from None
    Probe = import_module("modal.sandbox").Probe

    image = (
        modal.Image.debian_slim(python_version="3.12")
        .apt_install("bubblewrap", "ripgrep")
        .pip_install(f"openai-codex-cli-bin=={_codex_version()}")
        .workdir(_WORKSPACE)
    )
    app = await modal.App.lookup.aio(app_name, create_if_missing=True)
    token = secrets.token_urlsafe(32)
    creation = asyncio.ensure_future(
        modal.Sandbox.create.aio(
            "python",
            "-I",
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
    )
    errors: list[BaseException] = []

    async def release() -> None:
        if creation.cancelled() or creation.exception() is not None:
            return
        remote = creation.result()
        try:
            await remote.terminate.aio(wait=True)
        except BaseException as error:
            errors.append(error)
        try:
            await remote.detach.aio()
        except BaseException as error:
            errors.append(error)

    completed = False
    try:
        remote = await await_session_mutation(creation)
        await remote.wait_until_ready.aio(timeout=60)
        tunnels = await remote.tunnels.aio()
        host, port = tunnels[_PORT].tls_socket
        if (
            not re.fullmatch(r"[A-Za-z0-9.-]+", host)
            or type(port) is not int
            or not 1 <= port <= 65535
        ):
            raise RuntimeError("Invalid Modal TLS tunnel address.")
        yield Sandbox(id=remote.object_id, url=f"wss://{host}:{port}", cwd=_WORKSPACE, token=token)
        completed = True
    finally:
        cancelled = None
        try:
            await await_session_mutation(release())
        except asyncio.CancelledError as error:
            cancelled = error
        if errors and (not completed or cancelled is not None or len(errors) > 1):
            with suppress(BaseException):
                logger.warning("Could not confirm that the Modal sandbox was fully released.")
        if completed:
            if cancelled is not None:
                raise cancelled
            if errors:
                raise errors[0]
