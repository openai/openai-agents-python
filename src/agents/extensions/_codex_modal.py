"""Provision a caller-owned Codex executor in a short-lived Modal VM."""

from __future__ import annotations

import asyncio
import inspect
import re
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from importlib import import_module
from typing import TYPE_CHECKING, Any

from ..logger import logger
from ..memory.session import await_session_mutation

if TYPE_CHECKING:
    from ..models._codex_sandbox import Sandbox

_PORT = 9000
_WORKSPACE = "/workspace"
_ENTRYPOINT = """\
import os, sys
import codex_cli_bin
path = str(codex_cli_bin.bundled_codex_path())
os.execv(path, [path, *sys.argv[1:]])
"""


def _codex_version() -> str:
    try:
        native = import_module("agents.models._codex_native")
    except ModuleNotFoundError as exc:
        if exc.name != "agents.models._codex_native":
            raise
        # A separate provisioner can run without the embedded provider wheel.
        return "0.172.0"
    return str(native.CODEX_VERSION)


def _warn_cleanup() -> None:
    # Neither a secondary service error nor a logging failure should hide the original error.
    with suppress(BaseException):
        logger.warning("Could not confirm that the Modal sandbox was fully released.")


async def _release(creation: asyncio.Future[Any], errors: list[BaseException]) -> None:
    # Cancellation can arrive before the service returns the handle for an allocated VM.
    try:
        remote = await creation
    except (Exception, asyncio.CancelledError):
        return
    try:
        await remote.terminate.aio(wait=True)
    except BaseException as exc:
        errors.append(exc)
    try:
        await remote.detach.aio()
    except BaseException as exc:
        errors.append(exc)


@asynccontextmanager
async def modal_sandbox(
    *, app_name: str = "agents-codex-sdk", timeout: int = 300
) -> AsyncIterator[Sandbox]:
    """Yield a fresh executor for the scope, using the caller's normal Modal configuration.

    The launcher needs a VM-capable Modal client (>=1.6,<2). The guest runs a standalone
    exec-server matching the installed Core, or the pinned CLI on a Python-only host.
    Use the sandbox ID with Modal's file APIs. Close clients using the peer before leaving
    the scope, which terminates the VM and detaches the handle.
    """
    if type(timeout) is not int or not 1 <= timeout <= 86400:
        raise ValueError("Modal VM lifetime must be between 1 and 86400 seconds.")
    try:
        modal = import_module("modal")
    except ModuleNotFoundError as exc:
        if exc.name != "modal":
            raise
        raise ImportError("Install modal>=1.6,<2 to provision a Codex VM.") from None
    try:
        inspect.signature(modal.Sandbox.create.aio).bind_partial(runtime="vm")
    except TypeError:
        raise RuntimeError(
            "This helper requires a VM-capable Modal client (modal>=1.6,<2)."
        ) from None
    probe = import_module("modal.sandbox").Probe
    from ..models._codex_sandbox import Sandbox
    from ..models._codex_sandbox._server import digest, server_args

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
            _ENTRYPOINT,
            *server_args(f"ws://0.0.0.0:{_PORT}", digest(token)),
            app=app,
            image=image,
            runtime="vm",
            encrypted_ports=[_PORT],
            readiness_probe=probe.with_tcp(_PORT),
            timeout=timeout,
        )
    )
    completed = False
    try:
        remote = await asyncio.shield(creation)
        await remote.wait_until_ready.aio(timeout=60)
        host, port = (await remote.tunnels.aio())[_PORT].tls_socket
        if (
            not re.fullmatch(r"[A-Za-z0-9.-]+", host)
            or type(port) is not int
            or not 1 <= port <= 65535
        ):
            raise RuntimeError("Invalid Modal TLS tunnel address.")
        yield Sandbox(id=remote.object_id, cwd=_WORKSPACE, url=f"wss://{host}:{port}", token=token)
        completed = True
    finally:
        errors: list[BaseException] = []
        cancelled: asyncio.CancelledError | None = None
        try:
            await await_session_mutation(_release(creation, errors))
        except asyncio.CancelledError as exc:
            cancelled = exc
        # The original scope error wins. Otherwise report cancellation or the first release error.
        if errors and (not completed or cancelled is not None or len(errors) > 1):
            _warn_cleanup()
        if completed:
            if cancelled is not None:
                raise cancelled
            if errors:
                raise errors[0]
