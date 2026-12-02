"""Embed with serve_gateway(), or run with python -m openai_agents.codex.sandbox.gateway."""

import argparse
import asyncio
import json
import secrets
from collections.abc import Awaitable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from http import HTTPStatus
from pathlib import Path
from ssl import SSLContext
from typing import Protocol

from websockets.asyncio.server import Server, ServerConnection, serve
from websockets.exceptions import ConnectionClosed
from websockets.http11 import Request, Response

from openai_agents.codex.sandbox._server import SHA256_HEX, digest
from openai_agents.codex.sandbox._tunnel import (
    ATTACH_TIMEOUT,
    DIGEST_HEADER,
    MAX_TUNNELS,
    ROUTE,
    SOCKET_OPTIONS,
    bridge,
    until_first,
)


def _header(request: Request, name: str) -> str:
    values = request.headers.get_all(name)
    return values[0] if len(values) == 1 and values[0].isascii() else ""


def _bearer(request: Request) -> str:
    kind, _, token = _header(request, "Authorization").partition(" ")
    return token if kind.lower() == "bearer" else ""


@dataclass
class _Registration:
    control: ServerConnection
    sandbox_digest: str
    pending: dict[str, asyncio.Future[ServerConnection]] = field(default_factory=dict)
    active: int = 0

    async def forward(self, engine: ServerConnection, token: str) -> None:
        # The ticket authorizes one attach on this registration, even across concurrent opens.
        ticket = secrets.token_urlsafe(32)
        attached: asyncio.Future[ServerConnection] = asyncio.get_running_loop().create_future()
        self.pending[ticket] = attached
        try:
            await self.control.send(ticket)
            tunnel = await asyncio.wait_for(attached, ATTACH_TIMEOUT)
            await tunnel.send(token)
            await bridge(engine, tunnel)
        finally:
            self.pending.pop(ticket, None)
            if attached.done() and not attached.cancelled():
                await attached.result().close()


class _Gateway:
    def __init__(self, registration_digests: Mapping[str, str]) -> None:
        self.credentials = dict(registration_digests)
        for name, hashed in self.credentials.items():
            path = ROUTE.fullmatch(f"/sandboxes/{name}")
            if not path or path[2] or name == "local" or not SHA256_HEX.fullmatch(hashed):
                raise ValueError(
                    "Expected sandbox IDs mapped to lowercase registration SHA-256 digests"
                )
        self.live: dict[str, _Registration] = {}

    def authorize(self, request: Request) -> HTTPStatus | None:
        path = ROUTE.fullmatch(request.path)
        token = _bearer(request)
        if not path or not token:
            return HTTPStatus.UNAUTHORIZED
        name, role = path.groups()
        registration = self.live.get(name)
        if role == "register":
            expected = self.credentials.get(name)
            if not expected or not secrets.compare_digest(digest(token), expected):
                return HTTPStatus.UNAUTHORIZED
            hashed = _header(request, DIGEST_HEADER)
            if not SHA256_HEX.fullmatch(hashed) or secrets.compare_digest(hashed, expected):
                return HTTPStatus.BAD_REQUEST
            if registration is not None:
                return HTTPStatus.CONFLICT
        elif registration is None:
            return HTTPStatus.UNAUTHORIZED
        elif role == "attach":
            pending = registration.pending.get(token)
            if pending is None or pending.done():
                return HTTPStatus.UNAUTHORIZED
        elif not secrets.compare_digest(digest(token), registration.sandbox_digest):
            return HTTPStatus.UNAUTHORIZED
        elif registration.active >= MAX_TUNNELS:
            return HTTPStatus.SERVICE_UNAVAILABLE
        return None

    def check_upgrade(self, connection: ServerConnection, request: Request) -> Response | None:
        status = self.authorize(request)
        return connection.respond(status, status.phrase) if status else None

    async def handle(self, connection: ServerConnection) -> None:
        request = connection.request
        assert request is not None
        # A registration or ticket may have changed during the upgrade. Claim synchronously.
        if self.authorize(request):
            await connection.close(1008)
            return
        path = ROUTE.fullmatch(request.path)
        assert path is not None
        name, role = path.groups()
        token = _bearer(request)
        try:
            if role == "register":
                self.live[name] = _Registration(connection, _header(request, DIGEST_HEADER))
                try:
                    await connection.send("ready")
                    # The launcher only receives on the control connection.
                    await connection.recv()
                    await connection.close(1008)
                finally:
                    del self.live[name]
            elif role == "attach":
                self.live[name].pending.pop(token).set_result(connection)
                await connection.wait_closed()
            else:
                registration = self.live[name]
                registration.active += 1
                try:
                    await until_first(
                        registration.forward(connection, token),
                        connection.wait_closed(),
                        registration.control.wait_closed(),
                    )
                finally:
                    registration.active -= 1
        except (ConnectionClosed, asyncio.TimeoutError):
            await connection.close(1011)


class _GatewayServer(Awaitable[Server], AbstractAsyncContextManager[Server], Protocol):
    pass


def serve_gateway(
    registration_digests: Mapping[str, str],
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    ssl: SSLContext | None = None,
) -> _GatewayServer:
    """Serve authenticated WebSocket routes in the current event loop as an async context."""
    gateway = _Gateway(registration_digests)
    return serve(
        gateway.handle,
        host,
        port,
        ssl=ssl,
        origins=[None],
        process_request=gateway.check_upgrade,
        **SOCKET_OPTIONS,
    )


async def _run(args: argparse.Namespace) -> None:
    credentials = json.loads(args.credentials.read_text())
    async with serve_gateway(credentials, host=args.host, port=args.port) as server:
        await server.serve_forever()


def main() -> None:
    parser = argparse.ArgumentParser(description="Serve the sandbox gateway behind TLS.")
    parser.add_argument(
        "--credentials",
        type=Path,
        required=True,
        help="JSON mapping sandbox IDs to registration digests",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    asyncio.run(_run(parser.parse_args()))


if __name__ == "__main__":
    main()
