"""Supervise the exec-server and its optional outbound gateway registration."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import random
import secrets
import signal
import sys
from pathlib import Path
from urllib.parse import urlsplit

from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus, WebSocketException

from . import _BEARER, _validate_url
from ._server import DIGEST_ENV, digest, serve
from ._tunnel import (
    ATTACH_TIMEOUT,
    DIGEST_HEADER,
    MAX_TUNNELS,
    ROUTE,
    SOCKET_OPTIONS,
    bridge,
    until_first,
)

log = logging.getLogger(__name__)


def validate_gateway(url: str) -> None:
    _validate_url(url)
    path = ROUTE.fullmatch(urlsplit(url).path)
    if not path or path[2] or path[1] == "local" or "?" in url or "#" in url:
        raise ValueError("Expected a gateway URL ending in /sandboxes/ID")


class _Connect(connect):
    def process_redirect(self, exc: Exception) -> Exception:
        # Pin each bearer to the exact destination.
        return exc


def _dial(url: str, token: str, *, sandbox_digest: str | None = None) -> connect:
    headers = {"Authorization": f"Bearer {token}"}
    options = SOCKET_OPTIONS.copy()
    if sandbox_digest is not None:
        headers[DIGEST_HEADER] = sandbox_digest
        options["max_size"] = 128
    return _Connect(url, proxy=None, additional_headers=headers, **options)


async def _attach(url: str, ticket: str, local: str, hashed: str) -> None:
    try:
        async with _dial(url + "/attach", ticket) as tunnel:
            token = await asyncio.wait_for(tunnel.recv(), ATTACH_TIMEOUT)
            if not isinstance(token, str) or not secrets.compare_digest(digest(token), hashed):
                await tunnel.close(1008)
                return
            async with _dial(local, token) as executor:
                await bridge(tunnel, executor)
    except (OSError, WebSocketException, asyncio.TimeoutError) as error:
        log.warning("Sandbox tunnel closed (%s)", type(error).__name__)


async def _register(url: str, credential: str, local: str, hashed: str) -> None:
    delay = 1
    while True:
        refusal = None
        tasks: set[asyncio.Task[None]] = set()
        try:
            async with _dial(url + "/register", credential, sandbox_digest=hashed) as control:
                if await asyncio.wait_for(control.recv(), ATTACH_TIMEOUT) != "ready":
                    raise ValueError("Unexpected gateway handshake")
                delay = 1
                print(url, flush=True)
                async for ticket in control:
                    if not isinstance(ticket, str) or not _BEARER.fullmatch(ticket):
                        raise ValueError("Invalid gateway ticket")
                    if len(tasks) >= MAX_TUNNELS:
                        log.warning("Sandbox tunnel limit reached")
                        continue
                    task = asyncio.create_task(_attach(url, ticket, local, hashed))
                    tasks.add(task)
                    task.add_done_callback(tasks.discard)
        except InvalidStatus as error:
            status = error.response.status_code
            if status >= 500 or status in (408, 409, 429):
                log.warning("Gateway unavailable (HTTP %d)", status)
            else:
                # Raise outside the exception handler so the response is not retained.
                refusal = status
        except (OSError, WebSocketException, asyncio.TimeoutError) as error:
            log.warning("Gateway disconnected (%s)", type(error).__name__)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        if refusal is not None:
            raise ValueError(f"Gateway refused registration (HTTP {refusal})")
        await asyncio.sleep(random.uniform(delay / 2, delay))
        delay = min(delay * 2, 30)


async def _watch(process: asyncio.subprocess.Process) -> None:
    raise RuntimeError(f"exec-server exited (status {await process.wait()})")


async def _run(command: tuple[Path, ...], url: str, hashed: str, credential: str | None) -> None:
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    assert task is not None
    if sys.platform != "win32":
        loop.add_signal_handler(signal.SIGTERM, task.cancel)
    try:
        listen = url if credential is None else "ws://127.0.0.1:0"
        async with serve(command, listen, hashed, cwd=Path.cwd()) as (process, local):
            if credential is None:
                print(local, flush=True)
                if await process.wait():
                    raise RuntimeError("The executor exited unexpectedly.")
            else:
                await until_first(_watch(process), _register(url, credential, local, hashed))
    finally:
        if sys.platform != "win32":
            loop.remove_signal_handler(signal.SIGTERM)


def run(command: tuple[Path, ...], url: str, hashed: str, credential: str | None) -> None:
    try:
        asyncio.run(_run(command, url, hashed, credential))
    except (asyncio.CancelledError, KeyboardInterrupt):
        return


def main() -> None:
    # Only the short-lived bootstrap passes this anonymous pipe across exec.
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    parser.add_argument("--gateway-fd", type=int)
    parser.add_argument("command", nargs="+", type=Path)
    args = parser.parse_args()
    try:
        credential = None
        hashed = os.environ.get(DIGEST_ENV, "")
        if args.gateway_fd is not None:
            with os.fdopen(args.gateway_fd, "r", encoding="ascii") as source:
                credential = source.read()
            validate_gateway(args.url)
            if not _BEARER.fullmatch(credential) or secrets.compare_digest(
                digest(credential), hashed
            ):
                raise ValueError("Use distinct gateway and executor credentials.")
        run(tuple(args.command), args.url, hashed, credential)
    except (ValueError, OSError, RuntimeError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
