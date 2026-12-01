"""Own an authenticated exec-server for the lifetime of its caller's scope."""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import os
import re
import shutil
import signal
import sys
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from importlib import import_module
from pathlib import Path
from urllib.parse import urlsplit

from ...logger import logger
from ...memory.session import await_session_mutation

SANDBOX_TOKEN_SHA256 = "AGENTS_CODEX_SANDBOX_TOKEN_SHA256"
GATEWAY_TOKEN = "AGENTS_CODEX_GATEWAY_TOKEN"
SHA256_HEX = re.compile("[a-f0-9]{64}")


DIGEST_ENV = SANDBOX_TOKEN_SHA256
_START_TIMEOUT = 15.0
_STOP_TIMEOUT = 5.0


def digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def installed_cli() -> Path:
    # Resolve before stripping the launch environment. The executor never inherits it.
    from ...extensions.experimental.codex.exec import find_codex_path

    if override := os.environ.get("CODEX_PATH"):
        path = Path(override)
    else:
        try:
            package = import_module("codex_cli_bin")
        except ModuleNotFoundError as exc:
            if exc.name != "codex_cli_bin":
                raise
            path = Path(find_codex_path())
        else:
            path = Path(package.bundled_codex_path())
    path = path.absolute()
    if not path.is_file() or not os.access(path, os.X_OK):
        raise FileNotFoundError("Install a Codex CLI with exec-server support or set CODEX_PATH.")
    return path


def cli_command(executable: Path | None = None) -> tuple[Path, ...]:
    if executable is None:
        executable = installed_cli()
    # The npm wrapper delegates platform and package selection to Node. Resolve its
    # interpreter while the caller's PATH is available, without passing that PATH on.
    shebang = b"#!/usr/bin/env node\n"
    try:
        with executable.open("rb") as source:
            uses_node = source.read(len(shebang)) == shebang
    except PermissionError:
        # A native executable may be executable but not readable.
        uses_node = False
    if uses_node and (node := shutil.which("node")):
        return Path(node).absolute(), executable
    return (executable,)


def server_args(listen: str, token_digest: str) -> list[str]:
    if not listen.startswith("ws://"):
        raise ValueError("exec-server requires a ws://IP:PORT listener")
    return [
        "exec-server",
        "--listen",
        listen,
        "--ws-auth",
        "capability-token",
        "--ws-token-sha256",
        token_digest,
    ]


async def _stop(
    process: asyncio.subprocess.Process, close_job: Callable[[], Awaitable[None]] | None = None
) -> None:
    if sys.platform == "win32":
        try:
            if close_job is not None:
                await asyncio.wait_for(close_job(), _STOP_TIMEOUT)
        finally:
            # Acquisition can be cancelled before the suspended process joins the job.
            with suppress(ProcessLookupError):
                if process.returncode is None:
                    process.kill()
            await asyncio.wait_for(process.wait(), _STOP_TIMEOUT)
        return
    # A helper can outlive the group leader and retain its pipes.
    with suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGTERM)
    with suppress(asyncio.TimeoutError):
        await asyncio.wait_for(process.wait(), _STOP_TIMEOUT)
    with suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)
    await asyncio.wait_for(process.wait(), _STOP_TIMEOUT)


def _listener_address(url: str) -> tuple[ipaddress.IPv4Address | ipaddress.IPv6Address, int]:
    if re.fullmatch(r"ws://(?:[0-9.]+|\[[0-9A-Fa-f:.]+\]):[0-9]+", url):
        try:
            parts = urlsplit(url)
            address = (
                ipaddress.IPv6Address if parts.netloc.startswith("[") else ipaddress.IPv4Address
            )
            return address(parts.hostname or ""), parts.port or 0
        except ValueError:
            pass
    raise ValueError("Expected a ws://IP:PORT listener.")


def _announcement(line: bytes, listen: str) -> str:
    try:
        url = line.decode("ascii").strip()
        host, port = _listener_address(url)
        expected_host, expected_port = _listener_address(listen)
        if host == expected_host and port and expected_port in (0, port):
            return url
    except ValueError:
        pass
    raise RuntimeError("The executor did not announce the requested listener.")


@asynccontextmanager
async def loopback_server(
    token_digest: str, *, cwd: Path | None = None
) -> AsyncIterator[tuple[asyncio.subprocess.Process, str]]:
    command = await asyncio.to_thread(cli_command)
    async with serve(command, "ws://127.0.0.1:0", token_digest, cwd=cwd) as server:
        yield server


@asynccontextmanager
async def serve(
    command: tuple[Path, ...], listen: str, digest: str, *, cwd: Path | None
) -> AsyncIterator[tuple[asyncio.subprocess.Process, str]]:
    if not SHA256_HEX.fullmatch(digest):
        raise ValueError("Expected a lowercase SHA-256 digest.")
    _listener_address(listen)
    home = tempfile.TemporaryDirectory(prefix="agents-executor-")
    creation: asyncio.Task[asyncio.subprocess.Process] | None = None
    close_job: Callable[[], Awaitable[None]] | None = None
    errors: list[BaseException] = []

    async def release() -> None:
        # Acquisition has settled even if the caller was cancelled while waiting for it.
        if creation is not None and not creation.cancelled() and creation.exception() is None:
            try:
                await _stop(creation.result(), close_job)
            except BaseException as error:
                errors.append(error)
        try:
            await asyncio.to_thread(home.cleanup)
        except BaseException as error:
            errors.append(error)

    completed = False
    try:
        codex_home = Path(home.name) / ".codex"
        await await_session_mutation(asyncio.to_thread(codex_home.mkdir, mode=0o700))
        env = {"HOME": home.name, "CODEX_HOME": str(codex_home), "PATH": os.defpath}
        flags = 0
        if sys.platform == "win32":
            env["USERPROFILE"] = home.name
            if root := os.environ.get("SystemRoot"):
                env["SystemRoot"] = root
            if os.name == "nt":
                from ._windows import CREATE_SUSPENDED

                flags = CREATE_SUSPENDED
        else:
            env["SHELL"] = "/bin/bash"
        creation = asyncio.create_task(
            asyncio.create_subprocess_exec(
                *command,
                *server_args(listen, digest),
                cwd=cwd,
                env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                start_new_session=sys.platform != "win32",
                creationflags=flags,
            )
        )
        process = await await_session_mutation(creation)
        if sys.platform == "win32" and os.name == "nt":
            from ._windows import Job

            job = Job()
            close_job = job.close
            job.start(process.pid)
        assert process.stdout is not None
        line = await asyncio.wait_for(process.stdout.readline(), _START_TIMEOUT)
        yield process, _announcement(line, listen)
        completed = True
    finally:
        cancelled = None
        try:
            await await_session_mutation(release())
        except asyncio.CancelledError as error:
            cancelled = error
        if errors and (not completed or cancelled is not None or len(errors) > 1):
            with suppress(BaseException):
                logger.warning("Local sandbox cleanup also failed. Could not confirm full release.")
        if completed:
            if cancelled is not None:
                raise cancelled
            if errors:
                raise errors[0]
