"""Sandbox side of the gateway, supervised alongside the loopback exec-server."""

import asyncio
import logging
import os
import random
import secrets
import signal
import sys
from urllib.parse import urlsplit

from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus, WebSocketException

from openai_agents.codex.sandbox import validate_token, validate_url
from openai_agents.codex.sandbox._server import digest, loopback_server
from openai_agents.codex.sandbox._tunnel import (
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
    validate_url(url)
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
        tasks: set[asyncio.Task[None]] = set()
        try:
            async with _dial(url + "/register", credential, sandbox_digest=hashed) as control:
                if await asyncio.wait_for(control.recv(), ATTACH_TIMEOUT) != "ready":
                    raise ValueError("Unexpected gateway handshake")
                delay = 1
                print(url, flush=True)
                async for ticket in control:
                    if not isinstance(ticket, str):
                        raise ValueError("Invalid gateway ticket")
                    validate_token(ticket)
                    if len(tasks) >= MAX_TUNNELS:
                        log.warning("Sandbox tunnel limit reached")
                        continue
                    task = asyncio.create_task(_attach(url, ticket, local, hashed))
                    tasks.add(task)
                    task.add_done_callback(tasks.discard)
        except InvalidStatus as error:
            status = error.response.status_code
            if status < 500 and status not in (408, 409, 429):
                raise ValueError(f"Gateway refused registration (HTTP {status})") from None
            log.warning("Gateway unavailable (HTTP %d)", status)
        except (OSError, WebSocketException, asyncio.TimeoutError) as error:
            log.warning("Gateway disconnected (%s)", type(error).__name__)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.sleep(random.uniform(delay / 2, delay))
        delay = min(delay * 2, 30)


async def _watch(process: asyncio.subprocess.Process) -> None:
    raise RuntimeError(f"exec-server exited (status {await process.wait()})")


async def _run(url: str, hashed: str, credential: str) -> None:
    stop = asyncio.Event()
    if os.name == "posix":
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
    async with loopback_server(hashed) as (process, local):
        await until_first(_watch(process), _register(url, credential, local, hashed), stop.wait())


def run(url: str, hashed: str, credential: str) -> None:
    asyncio.run(_run(url, hashed, credential))


if __name__ == "__main__":
    url, hashed, fd = sys.argv[1:]
    with os.fdopen(int(fd), "r", encoding="ascii") as pipe:
        credential = pipe.read()
    run(url, hashed, credential)
