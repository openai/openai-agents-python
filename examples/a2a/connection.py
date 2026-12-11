"""Shared connection setup for the local warehouse examples."""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager

import httpx2
from a2a.client import A2ACardResolver

from agents.extensions.a2a import A2AClient

BASE_URL = "http://127.0.0.1:8765"


def connect_over_http() -> bool:
    parser = argparse.ArgumentParser()
    parser.add_argument("--http", action="store_true", help="Connect to the local server.")
    return parser.parse_args().http


@asynccontextmanager
async def warehouse(*, use_http: bool) -> AsyncIterator[A2AClient]:
    """Use the same card and RPC routes in memory or in a separate server process."""
    async with AsyncExitStack() as stack:
        transport = discovery_transport = None
        if not use_http:
            from examples.a2a.server import create_app

            app = create_app()
            await stack.enter_async_context(app.router.lifespan_context(app))
            transport = httpx2.ASGITransport(app=app)
            discovery_transport = httpx2.ASGITransport(app=app)

        # Fetch the public card separately from the client used for RPC calls.
        async with httpx2.AsyncClient(transport=discovery_transport, trust_env=False) as discovery:
            card = await A2ACardResolver(discovery, BASE_URL).get_agent_card()
        async with httpx2.AsyncClient(transport=transport, trust_env=False) as http:
            yield A2AClient(card=card, rpc_url=f"{BASE_URL}/rpc", http_client=http)
        if not use_http:
            # Give the in-process dispatcher time to finish after the final response.
            await asyncio.sleep(0.05)
