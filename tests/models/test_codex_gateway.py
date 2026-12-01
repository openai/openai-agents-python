"""Exercise the outbound gateway over real WebSockets and the private Runner path."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import socket
import subprocess
import sys
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

import pytest
from websockets.asyncio.client import ClientConnection, connect
from websockets.asyncio.server import Server, ServerConnection, serve
from websockets.exceptions import InvalidStatus
from websockets.http11 import Request, Response

from agents import Agent, RunConfig, Runner
from agents.models._codex_sandbox import Sandbox, _launcher, gateway
from agents.models._codex_sandbox._server import DIGEST_ENV
from agents.models._codex_sandbox._tunnel import DIGEST_HEADER, digest
from tests.models.test_codex_sandbox import (
    Peer,
    cli as cli,
    launcher_env,
    peer as peer,
    provider_for,
    run,
)

from .test_codex_mutable_tool_hooks import (
    model_endpoint as model_endpoint,
    session_ids as session_ids,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.allow_call_model_methods]


def address(server: Server, name: str = "box") -> str:
    return f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/sandboxes/{name}"


def dial(url: str, token: str, **headers: str) -> connect:
    return connect(
        url,
        proxy=None,
        additional_headers={"Authorization": f"Bearer {token}", **headers},
        close_timeout=1,
    )


def register(url: str, registration: str, token: str) -> connect:
    return dial(url + "/register", registration, **{DIGEST_HEADER: digest(token)})


async def denied(client: connect, status: int = 401) -> None:
    with pytest.raises(InvalidStatus) as error:
        async with client:
            pytest.fail("gateway accepted an unauthorized connection")
    assert error.value.response.status_code == status


async def receive(control: ClientConnection) -> str:
    value = await asyncio.wait_for(control.recv(), 5)
    assert isinstance(value, str)
    return value


async def test_scoped_credentials_tickets_frames_and_control_loss() -> None:
    async with gateway.serve_gateway(
        {"a": digest("reg-a"), "b": digest("reg-b")}, port=0
    ) as server:
        a, b = address(server, "a"), address(server, "b")
        await denied(register(b, "reg-a", "engine-a"))
        await denied(register(a, "reg-a", "reg-a"), 400)
        await denied(register(a, "reg-a", "reg-b"), 400)
        async with register(a, "reg-a", "engine-a") as first:
            assert await receive(first) == "ready"
            await denied(register(a, "reg-a", "engine-a"), 409)
            await denied(register(b, "reg-b", "engine-a"), 400)
            async with register(b, "reg-b", "engine-b") as other:
                assert await receive(other) == "ready"
                await denied(dial(a, "reg-a"))
                await denied(dial(b, "engine-a"))
                await denied(dial(a, digest("engine-a")))
                await denied(dial(a, "engine-a", Origin="https://example.invalid"), 403)
                await denied(dial(a + "?token=test", "engine-a"))
                async with dial(a, "engine-a") as client:
                    ticket = await receive(first)
                    await denied(dial(b + "/attach", ticket))
                    async with dial(a + "/attach", ticket) as tunnel:
                        assert await receive(tunnel) == "engine-a"
                        await denied(dial(a + "/attach", ticket))
                        for frame in (b"\x00\xffbinary", "hello"):
                            await client.send(frame)
                            assert await asyncio.wait_for(tunnel.recv(), 3) == frame
                            await tunnel.send(frame)
                            assert await asyncio.wait_for(client.recv(), 3) == frame
                        first.transport.abort()
                        await asyncio.wait_for(
                            asyncio.gather(client.wait_closed(), tunnel.wait_closed()), 5
                        )
                await denied(dial(a, "engine-a"))
                # A disconnect on A cannot invalidate or redirect B.
                async with dial(b, "engine-b"):
                    assert await receive(other)
                async with register(a, "reg-a", "new-engine") as replacement:
                    assert await receive(replacement) == "ready"
                    await denied(dial(a + "/attach", ticket))
                    await denied(dial(a, "engine-a"))


async def test_ticket_expires_on_timeout_client_loss_and_registration_loss(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gateway, "ATTACH_TIMEOUT", 0.25)
    async with gateway.serve_gateway({"box": digest("registration")}, port=0) as server:
        url = address(server)
        async with register(url, "registration", "engine") as control:
            assert await receive(control) == "ready"
            async with dial(url, "engine") as client:
                expired = await receive(control)
                await asyncio.wait_for(client.wait_closed(), 3)
                await denied(dial(url + "/attach", expired))
            async with dial(url, "engine") as client:
                abandoned = await receive(control)
                await client.close()
            await denied(dial(url + "/attach", abandoned))
            async with dial(url, "engine") as client:
                orphan = await receive(control)
                await control.close()
                await asyncio.wait_for(client.wait_closed(), 3)
        async with register(url, "registration", "engine") as new:
            assert await receive(new) == "ready"
            await denied(dial(url + "/attach", orphan))


async def test_limit_is_per_registration_and_releases_slots() -> None:
    async with gateway.serve_gateway(
        {"a": digest("reg-a"), "b": digest("reg-b")}, port=0
    ) as server:
        a, b = address(server, "a"), address(server, "b")
        async with (
            register(a, "reg-a", "engine-a") as control,
            register(b, "reg-b", "engine-b") as other,
        ):
            assert await receive(control) == await receive(other) == "ready"
            async with AsyncExitStack() as stack:
                for _ in range(64):
                    await stack.enter_async_context(dial(a, "engine-a"))
                    assert await receive(control)
                await denied(dial(a, "engine-a"), 503)
                async with dial(b, "engine-b"):
                    assert await receive(other)
            async with dial(a, "engine-a"):
                assert await receive(control)


@pytest.mark.parametrize(
    "url",
    [
        "ws://remote.invalid/sandboxes/box",
        "wss://user:x@host/sandboxes/a",
        "wss://host/sandboxes/local",
        "wss://host/sandboxes/a/register",
        "wss://host/sandboxes/a?x",
        "wss://host/sandboxes/a#x",
        "wss://host/sandboxes/a%2Fb",
    ],
)
async def test_invalid_gateway_address(url: str) -> None:
    with pytest.raises(ValueError):
        _launcher.validate_gateway(url)


async def test_redirect_and_proxy_are_never_used(monkeypatch: pytest.MonkeyPatch) -> None:
    hits = []

    async def trap(connection: ServerConnection) -> None:
        hits.append("unexpected connection")

    async with serve(trap, "127.0.0.1", 0) as target:
        location = address(target)

        def redirect(conn: ServerConnection, request: Request) -> Response:
            response = conn.respond(307, "redirect")
            response.headers["Location"] = location
            hits.append("original")
            return response

        async with serve(trap, "127.0.0.1", 0, process_request=redirect) as source:
            monkeypatch.setenv("NO_PROXY", "")
            monkeypatch.setenv("WS_PROXY", "http://127.0.0.1:1")
            with pytest.raises(ValueError, match="307") as error:
                await _launcher._register(
                    address(source), "private-registration", location, digest("engine")
                )
            assert error.value.__context__ is None
            assert "private-registration" not in str(error.value)
        assert hits == ["original"]


@asynccontextmanager
async def launch(
    cli: Path,
    cwd: Path,
    url: str,
    registration: str,
    token: str,
    *,
    mode: str = "--gateway",
    token_digest: str | None = None,
    path: str = os.defpath,
    entrypoint: tuple[str, str] = ("-m", "agents.models._codex_sandbox"),
) -> AsyncIterator[asyncio.subprocess.Process]:
    env = {
        "PATH": path,
        "CODEX_PATH": str(cli),
        "HOME": str(cwd),
        DIGEST_ENV: digest(token) if token_digest is None else token_digest,
        "AGENTS_CODEX_GATEWAY_TOKEN": registration,
        "OPENAI_API_KEY": "private-model-marker",
    }
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        *entrypoint,
        mode,
        url,
        cwd=cwd,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        yield child
    finally:
        if child.returncode is None:
            child.terminate()
        try:
            await asyncio.wait_for(child.wait(), 15)
        except asyncio.TimeoutError:
            child.kill()
            await child.wait()
            raise
        assert child.stderr is not None
        stderr = await child.stderr.read()
        for secret in (registration, token, "private-model-marker"):
            assert secret.encode() not in stderr


async def ready(child: asyncio.subprocess.Process, url: str) -> None:
    assert child.stdout is not None
    assert (await asyncio.wait_for(child.stdout.readline(), 35)).decode().strip() == url


@pytest.mark.skipif(os.name != "posix", reason="The launcher requires POSIX process groups.")
@pytest.mark.parametrize("mode", ["--listen", "--gateway", "local"])
async def test_private_node_on_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    from agents.models._codex_sandbox import local_sandbox

    # Stand in for Node with a known interpreter so the test needs no npm installation.
    private_bin = tmp_path / "private bin"
    private_bin.mkdir()
    (private_bin / "node").symlink_to(sys.executable)
    wrapper = tmp_path / "codex.js"
    wrapper.write_text(
        "#!/usr/bin/env node\n"
        "import os, sys, time\n"
        "assert sys.argv[1] == 'exec-server'\n"
        "assert os.environ['PATH'] == os.defpath\n"
        "assert 'OPENAI_API_KEY' not in os.environ\n"
        "assert 'AGENTS_CODEX_GATEWAY_TOKEN' not in os.environ\n"
        "print('ws://127.0.0.1:12345', flush=True)\n"
        "time.sleep(60)\n"
    )
    wrapper.chmod(0o700)
    cli = private_bin / "codex"
    cli.symlink_to(wrapper)
    if mode == "local":
        monkeypatch.delenv("CODEX_PATH", raising=False)
        monkeypatch.setitem(sys.modules, "codex_cli_bin", None)
        monkeypatch.setenv("PATH", str(private_bin))
        async with local_sandbox(tmp_path) as box:
            assert box.url == "ws://127.0.0.1:12345"
        return

    registration = "private-registration"
    async with AsyncExitStack() as stack:
        url = "ws://127.0.0.1:0"
        expected = "ws://127.0.0.1:12345"
        if mode == "--gateway":
            server = await stack.enter_async_context(
                gateway.serve_gateway({"box": digest(registration)}, port=0)
            )
            url = expected = address(server)
        child = await stack.enter_async_context(
            launch(
                cli,
                tmp_path,
                url,
                registration,
                "private-executor",
                mode=mode,
                path=str(private_bin),
            )
        )
        await ready(child, expected)


@pytest.mark.parametrize("mode", ["--listen", "--gateway"])
async def test_launcher_accepts_hex_digest_case(
    cli: Path, peer: Peer, tmp_path: Path, mode: str
) -> None:
    token, registration = "case-Sensitive-executor", "case-Sensitive-registration"
    hashed = digest(token)
    async with AsyncExitStack() as stack:
        if mode == "--gateway":
            server = await stack.enter_async_context(
                gateway.serve_gateway({"box": digest(registration)}, port=0)
            )
            url = address(server)
            hashed = hashed[:32].upper() + hashed[32:]
        else:
            url = "ws://127.0.0.1:0"
            hashed = hashed.upper()
        child = await stack.enter_async_context(
            launch(cli, tmp_path, url, registration, token, mode=mode, token_digest=hashed)
        )
        assert child.stdout is not None
        announced = (await asyncio.wait_for(child.stdout.readline(), 35)).decode().strip()
        assert announced
        await denied(dial(announced, hashed))
        peer.finish()
        assert await run(Sandbox(id="box", url=announced, cwd=tmp_path, token=token)) == "done"


async def test_public_runner_after_gateway_restart_and_worker_close(
    cli: Path, peer: Peer, tmp_path: Path
) -> None:
    registration, token = secrets.token_urlsafe(), secrets.token_urlsafe()
    credentials = {"box": digest(registration)}
    (tmp_path / "AGENTS.md").write_text("Project marker before reconnect.")
    async with AsyncExitStack() as stack:
        async with gateway.serve_gateway(credentials, port=0) as first:
            url = address(first)
            port = first.sockets[0].getsockname()[1]
            child = await stack.enter_async_context(launch(cli, tmp_path, url, registration, token))
            await ready(child, url)
            box = Sandbox(id="box", url=url, cwd=tmp_path, token=token)
            if sys.platform == "linux":
                children = Path(f"/proc/{child.pid}/task/{child.pid}/children").read_text().split()
                assert len(children) == 1
                executor = int(children[0])
                for pid in (child.pid, executor):
                    for name in ("environ", "cmdline"):
                        data = Path(f"/proc/{pid}/{name}").read_bytes()
                        for secret in (registration, token, "private-model-marker"):
                            assert secret.encode() not in data
            peer.finish()
            assert await run(box) == "done"
            assert "Project marker before reconnect." in str(peer.requests[-1]["input"])
        # No gateway, but the original launcher and executor are still owned by this scope.
        assert child.returncode is None
        with pytest.raises(RuntimeError):
            await run(box)
        assert len(peer.requests) == 1
        async with gateway.serve_gateway(credentials, port=port) as second:
            await ready(child, url)
            assert address(second) == url
            (tmp_path / "AGENTS.md").write_text("Project marker after reconnect.")
            peer.finish()
            assert await run(box) == "done"
            assert "Project marker after reconnect." in str(peer.requests[-1]["input"])
            assert all(secret not in str(peer.requests) for secret in (registration, token))
    if sys.platform == "linux":
        with pytest.raises(ProcessLookupError):
            os.kill(executor, 0)


@pytest.mark.parametrize("first_frame", [None, "wrong-token", b"binary-token"])
async def test_launcher_requires_timely_matching_bearer_before_local_dial(
    first_frame: str | bytes | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_launcher, "ATTACH_TIMEOUT", 0.15)
    local_dials: list[str] = []
    closed = asyncio.Event()

    async def fake_executor(connection: ServerConnection) -> None:
        local_dials.append("connected")

    async def fake_gateway(connection: ServerConnection) -> None:
        if first_frame is not None:
            await connection.send(first_frame)
        await connection.wait_closed()
        closed.set()

    async with (
        serve(fake_executor, "127.0.0.1", 0) as local,
        serve(fake_gateway, "127.0.0.1", 0) as remote,
    ):
        await asyncio.wait_for(
            _launcher._attach(address(remote), "ticket", address(local), digest("right-token")), 4
        )
        await asyncio.wait_for(closed.wait(), 3)
        assert not local_dials


async def test_standalone_gateway_cli(tmp_path: Path) -> None:
    credentials = tmp_path / "registrations.json"
    credentials.write_text(json.dumps({"box": digest("standalone-registration")}))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    process = subprocess.Popen(
        [
            sys.executable,
            "-I",
            "-m",
            "agents.models._codex_sandbox.gateway",
            "--credentials",
            str(credentials),
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        cwd=tmp_path,
        env=launcher_env(tmp_path),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    url = f"ws://127.0.0.1:{port}/sandboxes/box"
    try:

        async def connect_when_ready() -> ClientConnection:
            while True:
                try:
                    return await register(url, "standalone-registration", "standalone-executor")
                except ConnectionRefusedError:
                    await asyncio.sleep(0.05)

        control = await asyncio.wait_for(connect_when_ready(), 20)
        try:
            assert await receive(control) == "ready"
            async with dial(url, "standalone-executor"):
                assert await receive(control)
        finally:
            await control.close()
    finally:

        def stop() -> None:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
                raise

        await asyncio.to_thread(stop)


async def test_refused_registration_reaps_server_and_hides_credentials(
    cli: Path, tmp_path: Path
) -> None:
    async with gateway.serve_gateway({"box": digest("expected-registration")}, port=0) as server:
        url = address(server)
        # An unauthorized control upgrade is a permanent error, never an endless reconnect.
        async with launch(
            cli, tmp_path, url, "wrong-private-registration", "private-executor"
        ) as child:
            assert await asyncio.wait_for(child.wait(), 25) != 0
        await denied(dial(url, "private-executor"))
        async with launch(cli, tmp_path, url, "same-private-token", "same-private-token") as child:
            assert await asyncio.wait_for(child.wait(), 15) != 0


async def test_independent_live_sessions_keep_their_executor_roots(
    cli: Path, peer: Peer, tmp_path: Path
) -> None:
    reg, token = secrets.token_urlsafe(), secrets.token_urlsafe()
    outer, inner = (tmp_path / "outer").resolve(), (tmp_path / "inner").resolve()
    outer.mkdir()
    inner.mkdir()
    async with gateway.serve_gateway({"box": digest(reg)}, port=0) as server:
        url = address(server)
        async with launch(cli, tmp_path, url, reg, token) as child:
            await ready(child, url)

            box = Sandbox(id="box", url=url, cwd=outer, token=token)
            agent = Agent(name="Test")

            async def write(config: RunConfig, word: str) -> None:
                peer.call("exec_command", cmd=f"echo {word} >> note")
                peer.finish()
                result = await Runner.run(agent, "write here", run_config=config)
                assert result.final_output == "done"

            # Both providers read the same endpoint. Each selects its own executor cwd.
            from agents.models.codex import CodexProvider

            overrides = ('sandbox_mode="workspace-write"',)
            async with provider_for(box, config_overrides=overrides) as first:
                config = RunConfig(model_provider=first, tracing_disabled=True)
                await write(config, "outer")
                second = CodexProvider(
                    cwd=inner, api_key="synthetic-fixture-key", config_overrides=overrides
                )
                try:
                    await write(RunConfig(model_provider=second, tracing_disabled=True), "inner")
                finally:
                    await second.aclose()
                await write(config, "again")
    assert (outer / "note").read_text().splitlines() == ["outer", "again"]
    assert (inner / "note").read_text().splitlines() == ["inner"]


@pytest.mark.skipif(sys.platform != "linux", reason="Inspect the owned exec-server through procfs.")
async def test_executor_exit_withdraws_registration(cli: Path, tmp_path: Path) -> None:
    import signal

    reg, token = secrets.token_urlsafe(), secrets.token_urlsafe()
    async with gateway.serve_gateway({"box": digest(reg)}, port=0) as server:
        url = address(server)
        async with launch(cli, tmp_path, url, reg, token) as child:
            await ready(child, url)
            children = Path(f"/proc/{child.pid}/task/{child.pid}/children").read_text().split()
            assert len(children) == 1
            os.kill(int(children[0]), signal.SIGTERM)
            assert await asyncio.wait_for(child.wait(), 15) != 0
            await denied(dial(url, token))


@pytest.mark.skipif(
    sys.platform != "linux", reason="Inspect the helper and its stdout through procfs."
)
@pytest.mark.parametrize("mode", ["--listen", "--gateway"])
async def test_launcher_observes_exit_while_helper_holds_stdout(
    cli: Path, tmp_path: Path, mode: str
) -> None:
    import shlex
    import signal

    # The real executor replaces the wrapper. Its helper keeps the announcement pipe open.
    wrapper = tmp_path / "with-helper"
    wrapper.write_text(
        f'#!/bin/sh\nsleep 120 &\necho "$$ $!" > executor.pids\nexec {shlex.quote(str(cli))} "$@"\n'
    )
    wrapper.chmod(0o700)
    reg, token = secrets.token_urlsafe(), secrets.token_urlsafe()
    async with gateway.serve_gateway({"box": digest(reg)}, port=0) as server:
        url = address(server) if mode == "--gateway" else "ws://127.0.0.1:0"
        async with launch(wrapper, tmp_path, url, reg, token, mode=mode) as child:
            assert child.stdout is not None
            announced = (await asyncio.wait_for(child.stdout.readline(), 35)).decode().strip()
            async with dial(announced, token) as ws:
                await ws.send(
                    json.dumps(
                        {
                            "id": 1,
                            "method": "initialize",
                            "params": {"clientName": "test", "resumeSessionId": None},
                        }
                    )
                )
                reply = json.loads(await asyncio.wait_for(ws.recv(), 10))
                assert reply["id"] == 1 and "result" in reply
                executor_pid, helper_pid = map(
                    int, (tmp_path / "executor.pids").read_text().split()
                )
                helper = Path(f"/proc/{helper_pid}")
                assert (helper / "fd/1").readlink() == Path(f"/proc/{executor_pid}/fd/1").readlink()
                os.kill(executor_pid, signal.SIGTERM)
                await asyncio.wait_for(ws.wait_closed(), 15)
            status = await asyncio.wait_for(child.wait(), 15)
            # A stopped orphan may remain a zombie until the system reaps it.
            for _ in range(100):
                try:
                    state = (helper / "stat").read_text().rsplit(")", 1)[1].split()[0]
                except (FileNotFoundError, ProcessLookupError):
                    break
                if state == "Z":
                    break
                await asyncio.sleep(0.02)
            else:
                pytest.fail("The stdout-holding helper survived launcher exit.")
            if mode == "--gateway":
                assert status != 0
                await denied(dial(url, token))
            else:
                assert status == 0
                with pytest.raises(OSError):
                    await dial(announced, token)


@pytest.mark.skipif(
    os.name != "posix", reason="Uses SIGINT to stop the simulated Windows launcher."
)
@pytest.mark.parametrize("mode", ["--listen", "--gateway"])
async def test_portable_launcher_without_posix_groups(cli: Path, tmp_path: Path, mode: str) -> None:
    import signal

    # Select the portable branches only in the launcher. The real executable,
    # event loop, filesystem and both network endpoints still run on the host.
    program = """
import types
from agents.models._codex_sandbox import __main__, _launcher, _server
__main__.sys = _launcher.sys = _server.sys = types.SimpleNamespace(platform="win32")
__main__.main()
"""
    token, registration = secrets.token_urlsafe(), secrets.token_urlsafe()
    async with AsyncExitStack() as stack:
        url = "ws://127.0.0.1:0"
        if mode == "--gateway":
            server = await stack.enter_async_context(
                gateway.serve_gateway({"box": digest(registration)}, port=0)
            )
            url = address(server)
        async with launch(
            cli, tmp_path, url, registration, token, mode=mode, entrypoint=("-c", program)
        ) as child:
            assert child.stdout is not None
            announced = (await asyncio.wait_for(child.stdout.readline(), 30)).decode().strip()
            assert announced.startswith("ws://127.0.0.1:")
            if mode == "--gateway":
                assert announced == url
            async with dial(announced, token) as ws:
                await ws.send(
                    json.dumps(
                        {
                            "id": 1,
                            "method": "initialize",
                            "params": {"clientName": "test", "resumeSessionId": None},
                        }
                    )
                )
                reply = json.loads(await asyncio.wait_for(ws.recv(), 10))
                assert reply["id"] == 1 and "result" in reply
            child.send_signal(signal.SIGINT)
            await asyncio.wait_for(child.wait(), 15)
        assert child.returncode == 0
        if mode == "--listen":
            with pytest.raises(OSError):
                await dial(announced, token)
