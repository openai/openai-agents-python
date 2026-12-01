"""Launch the installed CLI with a digest and an isolated child environment."""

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

DIGEST_ENV = "AGENTS_CODEX_SANDBOX_TOKEN_SHA256"
SHA256_HEX = re.compile("[a-f0-9]{64}")
_START_TIMEOUT = 15.0
_STOP_TIMEOUT = 5.0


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


def digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def server_args(listen: str, token_digest: str) -> list[str]:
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
async def serve(
    command: tuple[Path, ...], listen: str, digest: str, *, cwd: Path
) -> AsyncIterator[tuple[asyncio.subprocess.Process, str]]:
    if not SHA256_HEX.fullmatch(digest):
        raise ValueError(
            f"Set {DIGEST_ENV} to the lowercase SHA-256 digest of the capability token."
        )
    # The stock listener takes only an IP address and a port. TLS ends at the remote proxy.
    _listener_address(listen)
    home = tempfile.TemporaryDirectory(prefix="agents-executor-")
    creation: asyncio.Task[asyncio.subprocess.Process] | None = None

    close_job = None

    async def release() -> tuple[BaseException | None, bool]:
        failure: BaseException | None = None
        # The acquisition join has settled before release, even on caller cancellation.
        if creation is not None and not creation.cancelled() and creation.exception() is None:
            try:
                await _stop(creation.result(), close_job)
            except BaseException as exc:
                failure = exc
        try:
            home.cleanup()
        except BaseException as exc:
            if failure is not None:
                return failure, True
            failure = exc
        return failure, False

    completed = False
    try:
        codex_home = Path(home.name) / ".codex"
        await await_session_mutation(asyncio.to_thread(codex_home.mkdir, mode=0o700))
        env = {"HOME": home.name, "CODEX_HOME": str(codex_home), "PATH": os.defpath}
        if sys.platform == "win32":
            env["USERPROFILE"] = home.name
            if root := os.environ.get("SystemRoot"):
                env["SystemRoot"] = root
        else:
            env["SHELL"] = "/bin/bash"
        creationflags = 0
        if sys.platform == "win32" and os.name == "nt":
            from ._windows import CREATE_SUSPENDED, Job

            # Assign the wrapper before it can spawn a child outside our job.
            creationflags = CREATE_SUSPENDED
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
                creationflags=creationflags,
            )
        )
        process = await await_session_mutation(creation)
        if sys.platform == "win32" and os.name == "nt":
            job = Job()
            close_job = job.close
            job.start(process.pid)
        assert process.stdout is not None
        line = await asyncio.wait_for(process.stdout.readline(), _START_TIMEOUT)
        url = _announcement(line, listen)
        yield process, url
        completed = True
    finally:
        cleanup = asyncio.create_task(release())
        cancellation: asyncio.CancelledError | None = None
        try:
            await await_session_mutation(cleanup)
        except asyncio.CancelledError as exc:
            cancellation = exc
        failure, both_failed = cleanup.result()
        if both_failed or (failure is not None and (not completed or cancellation is not None)):
            try:
                logger.warning("Local sandbox cleanup also failed. Could not confirm full release.")
            except BaseException:
                # Logging must not replace the original scope outcome.
                pass
        if completed:
            if cancellation is not None:
                raise cancellation
            if failure is not None:
                raise failure
