"""Serve a trusted, process-local gateway for outbound-only executors.

Run ``python -m agents.models._codex_sandbox.gateway --credentials registrations.json``
behind a TLS terminator, or pass an SSLContext to ``serve_gateway``. The JSON file maps
each sandbox ID to the lowercase SHA-256 digest of its own random registration token.
Route /sandboxes/ID, /register and /attach for that ID to one gateway process. It sees
the executor bearer and all traffic. Do not log headers or frames at the TLS terminator.

Start ``python -m agents.models._codex_sandbox
--gateway wss://gateway.example/sandboxes/ID`` in the executor directory. Give the launcher
AGENTS_CODEX_GATEWAY_TOKEN and the digest of a different, random executor token in
AGENTS_CODEX_SANDBOX_TOKEN_SHA256. For a private CA, set SSL_CERT_FILE to an absolute
trusted bundle path on the launcher and install the CA in the worker's trust store.
Give workers the same URL and the original executor token through Sandbox. Workers may
come and go independently. Restart the launcher with a new digest to rotate that token.
After a gateway restart, wait for the launcher to print the URL again before opening.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import secrets
from collections.abc import Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from http import HTTPStatus
from pathlib import Path
from ssl import SSLContext

from websockets.asyncio.server import Server, ServerConnection, serve
from websockets.exceptions import ConnectionClosed
from websockets.http11 import Request, Response
from websockets.protocol import State

from . import _BEARER
from ._server import SHA256_HEX
from ._tunnel import (
    ATTACH_TIMEOUT,
    DIGEST_HEADER,
    MAX_TUNNELS,
    ROUTE,
    SOCKET_OPTIONS,
    bridge,
    digest,
    until_first,
)


def _header(request: Request, name: str) -> str:
    values = request.headers.get_all(name)
    return values[0] if len(values) == 1 and values[0].isascii() else ""


def _bearer(request: Request) -> str:
    kind, _, token = _header(request, "Authorization").partition(" ")
    return token if kind.lower() == "bearer" and _BEARER.fullmatch(token) else ""


@dataclass
class _Pending:
    engine: ServerConnection
    deadline: float
    attached: asyncio.Future[ServerConnection]


@dataclass
class _Registration:
    control: ServerConnection
    sandbox_digest: str = field(repr=False)
    pending: dict[str, _Pending] = field(default_factory=dict, repr=False)
    active: int = 0

    async def forward(self, engine: ServerConnection, token: str) -> None:
        # The ticket authorizes one attach on this registration, even across concurrent opens.
        ticket = secrets.token_urlsafe(32)
        attached: asyncio.Future[ServerConnection] = asyncio.get_running_loop().create_future()
        deadline = asyncio.get_running_loop().time() + ATTACH_TIMEOUT
        self.pending[ticket] = _Pending(engine, deadline, attached)

        async def open_tunnel() -> ServerConnection:
            await self.control.send(ticket)
            tunnel = await attached
            await tunnel.send(token)
            return tunnel

        try:
            tunnel = await asyncio.wait_for(open_tunnel(), ATTACH_TIMEOUT)
            await bridge(engine, tunnel)
        finally:
            self.pending.pop(ticket, None)
            if attached.done() and not attached.cancelled():
                await attached.result().close()


class _Gateway:
    def __init__(self, registration_digests: Mapping[str, str]) -> None:
        if not isinstance(registration_digests, Mapping):
            raise ValueError("Expected a mapping of sandbox IDs to registration digests.")
        self.credentials = dict(registration_digests)
        for name, hashed in self.credentials.items():
            path = ROUTE.fullmatch(f"/sandboxes/{name}")
            if (
                not isinstance(name, str)
                or not path
                or path[2]
                or name == "local"
                or not isinstance(hashed, str)
                or not SHA256_HEX.fullmatch(hashed)
            ):
                raise ValueError(
                    "Expected sandbox IDs mapped to lowercase registration SHA-256 digests"
                )
        if len(set(self.credentials.values())) != len(self.credentials):
            raise ValueError("Use a separate registration credential for each sandbox.")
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
            if registration is not None:
                return HTTPStatus.CONFLICT
            if (
                not SHA256_HEX.fullmatch(hashed)
                or hashed in self.credentials.values()
                or any(r.sandbox_digest == hashed for r in self.live.values())
            ):
                return HTTPStatus.BAD_REQUEST
        elif registration is None or registration.control.state is not State.OPEN:
            return HTTPStatus.UNAUTHORIZED
        elif role == "attach":
            pending = registration.pending.get(token)
            if (
                pending is None
                or pending.engine.state is not State.OPEN
                or asyncio.get_running_loop().time() >= pending.deadline
                or pending.attached.done()
            ):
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
                self.live[name].pending.pop(token).attached.set_result(connection)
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


def serve_gateway(
    registration_digests: Mapping[str, str],
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    ssl: SSLContext | None = None,
) -> AbstractAsyncContextManager[Server]:
    """Serve the trusted gateway, directly with TLS or behind a trusted TLS terminator.

    Route /sandboxes/ID and both subpaths to the same process. Its registrations and
    single-use tickets are in memory. The gateway sees executor credentials and traffic.
    """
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
