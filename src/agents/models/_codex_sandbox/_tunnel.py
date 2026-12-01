"""Shared transport for one engine connection per outbound tunnel."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from collections.abc import Coroutine
from typing import Any

from websockets.asyncio.connection import Connection

ROUTE = re.compile(r"/sandboxes/([a-zA-Z0-9_-][a-zA-Z0-9_.-]*)(?:/(register|attach))?")
DIGEST_HEADER = "Sandbox-Token-SHA256"
MAX_TUNNELS = 64
ATTACH_TIMEOUT = 10
# websockets logs handshake headers and frame contents at DEBUG.
WIRE_LOGGER = logging.Logger(__name__, level=logging.WARNING)
SOCKET_OPTIONS: dict[str, Any] = {
    "logger": WIRE_LOGGER,
    "compression": None,
    "max_size": 64 * 1024 * 1024,  # Match the exec-server client's message limit.
    "max_queue": 4,
    "close_timeout": 2,
}


def digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def until_first(*jobs: Coroutine[Any, Any, Any]) -> None:
    """Run both sides of an exchange for as long as both are alive."""
    tasks = [asyncio.create_task(job) for job in jobs]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _copy(source: Connection, target: Connection) -> None:
    async for message in source:
        await target.send(message)


async def bridge(left: Connection, right: Connection) -> None:
    await until_first(_copy(left, right), _copy(right, left))
