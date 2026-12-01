"""Exercise the direct executor through real processes and a scripted loopback Responses peer."""

from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
from collections.abc import AsyncIterator, Coroutine, Iterator
from contextlib import aclosing, asynccontextmanager
from dataclasses import replace
from importlib.util import find_spec
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from agents import Agent, RunConfig, Runner, function_tool
from agents.memory.resumable_session import ResumableSession
from agents.models._codex_sandbox import Sandbox, _server, local_sandbox
from agents.models.codex import CodexProvider
from tests.memory.test_resumable_session import MemoryStore

from .test_codex_mutable_tool_hooks import (
    final_message,
    model_endpoint as model_endpoint,
    session_ids as session_ids,
)

pytestmark = pytest.mark.allow_call_model_methods
Json = dict[str, Any]


@pytest.fixture
def cli(monkeypatch: pytest.MonkeyPatch) -> Path:
    if os.name != "posix":
        pytest.skip("These process checks use POSIX facilities.")
    return _cli(monkeypatch)


def _cli(monkeypatch: pytest.MonkeyPatch) -> Path:
    try:
        path = _server.installed_cli()
    except FileNotFoundError:
        if os.environ.get("CODEX_PATH"):
            raise
        pytest.skip("Install the Codex CLI to exercise the real executor.")
    monkeypatch.setenv("CODEX_PATH", str(path))
    return path


class Peer:
    def __init__(self, requests: list[Json], replies: list[Json]) -> None:
        self.requests = requests
        self.replies = replies

    def call(self, name: str, **args: str) -> None:
        self.replies.append(
            {
                "type": "function_call",
                "name": name,
                "call_id": f"call_{len(self.replies)}",
                "arguments": json.dumps(args),
            }
        )

    def finish(self) -> None:
        self.replies.append(final_message())


@pytest.fixture
def peer(
    monkeypatch: pytest.MonkeyPatch,
    model_endpoint: tuple[int, list[Json], list[Json]],
) -> Iterator[Peer]:
    if find_spec("agents.models._codex_native") is None:
        pytest.skip("Install the SDK's embedded Codex extension to exercise this path.")
    port, requests, replies = model_endpoint
    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory)
        monkeypatch.setenv("CODEX_HOME", directory)
        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
        catalog = {
            "slug": "fixture",
            "display_name": "Fixture",
            "base_instructions": "Use the available tools.",
            "shell_type": "unified_exec",
            "apply_patch_tool_type": "freeform",
            "tool_mode": "direct",
            "supported_reasoning_levels": [],
            "visibility": "list",
            "supported_in_api": True,
            "support_verbosity": False,
            "experimental_supported_tools": [],
            "priority": 0,
            "truncation_policy": {"mode": "tokens", "limit": 10000},
        }
        (home / "catalog.json").write_text(json.dumps({"models": [catalog]}))
        (home / "config.toml").write_text(
            f'model = "fixture"\nmodel_catalog_json = {json.dumps(str(home / "catalog.json"))}\n'
            'model_provider = "fixture"\napproval_policy = "never"\n'
            "check_for_update_on_startup = false\n[features]\n"
            "plugins = false\ncode_mode = false\nhooks = false\n"
            f'[model_providers.fixture]\nname = "Fixture"\nbase_url = "http://127.0.0.1:{port}/v1"\n'
            'wire_api = "responses"\nrequires_openai_auth = true\nsupports_websockets = false\n'
            "request_max_retries = 0\nstream_max_retries = 0\n"
        )
        yield Peer(requests, replies)


@asynccontextmanager
async def provider_for(
    box: Sandbox | None, *, cwd: Path | None = None, config_overrides: tuple[str, ...] = ()
) -> AsyncIterator[CodexProvider]:
    # Only the test owns this temporary home. Core reads its existing URL-entry format.
    path = Path(os.environ["CODEX_HOME"]) / "environments.toml"
    if box is not None:
        config = (
            f"default = {json.dumps(box.id)}\ninclude_local = false\n[[environments]]\n"
            f"id = {json.dumps(box.id)}\nurl = {json.dumps(box.url)}\n"
            f"auth_bearer_token = {json.dumps(box.token)}\n"
        )
    else:
        config = "include_local = false\n"
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as file:
        file.write(config)
    try:
        provider = CodexProvider(
            cwd=box.cwd if box else cwd,
            api_key="synthetic-fixture-key",
            config_overrides=config_overrides,
        )
        try:
            yield provider
        finally:
            await provider.aclose()
    finally:
        path.unlink()


async def run(
    box: Sandbox | None,
    *,
    agent: Agent[Any] | None = None,
    session: ResumableSession | None = None,
    text: str = "Run the requested probe.",
    **options: Any,
) -> str:
    async with provider_for(box, **options) as provider:
        result = await asyncio.wait_for(
            Runner.run(
                agent or Agent(name="Test"),
                text,
                session=session,
                run_config=RunConfig(model_provider=provider, tracing_disabled=True),
            ),
            45,
        )
        return str(result.final_output)


@pytest.mark.parametrize(
    "url",
    ["ws://127.0.0.1:1234", "ws://[::1]:9", "ws://localhost:44", "wss://executor.example/path"],
)
def test_trusted_endpoint(url: str) -> None:
    box = Sandbox(id="box", url=url, cwd="/remote dir", token="synthetic-private-value")
    assert box.cwd == "/remote dir"
    assert box.token not in repr(box)
    assert box.url not in repr(box)
    assert replace(box, cwd=r"C:\remote").cwd == r"C:\remote"


@pytest.mark.parametrize(
    "url",
    [
        "ws://executor.example",
        "ws://127.0.0.1.example",
        "wss://trusted.example,other.example",
        "wss://*",
        "http://localhost",
        "wss://user:synthetic-private-value@host",
        "ws://[::1",
        "wss://host:bad",
        "ws://127.0.0.1:0",
        "wss://host/#fragment",
        "wss://host\n",
    ],
)
def test_invalid_endpoint_is_secret_free(url: str) -> None:
    with pytest.raises(ValueError) as err:
        Sandbox(id="box", url=url, cwd="/repo", token="synthetic-private-value")
    assert "synthetic-private-value" not in str(err.value)
    assert err.value.__context__ is None


@pytest.mark.asyncio
async def test_conversation_only_python_tool(peer: Peer, tmp_path: Path) -> None:
    @function_tool
    def destination() -> str:
        return "Lisbon"

    # Core selects tools from the catalog separately from the environment list.
    catalog_path = Path(os.environ["CODEX_HOME"]) / "catalog.json"
    catalog = json.loads(catalog_path.read_text())
    catalog["models"][0].update(shell_type="disabled", apply_patch_tool_type=None)
    catalog_path.write_text(json.dumps(catalog))
    peer.call("destination")
    peer.finish()
    assert await run(None, cwd=tmp_path, agent=Agent(name="Test", tools=[destination])) == "done"
    assert "exec_command" not in str(peer.requests[0]["tools"])
    assert "apply_patch" not in str(peer.requests[0]["tools"])
    assert "Lisbon" in str(peer.requests[1]["input"])


@pytest.mark.asyncio
async def test_bad_remote_never_samples_or_falls_back(
    cli: Path, peer: Peer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    marker = tmp_path / "sentinel"
    marker.write_text("worker")
    async with local_sandbox(tmp_path) as box:
        for invalid in (
            replace(box, token="wrong-private-token"),
            replace(box, token=hashlib.sha256(box.token.encode()).hexdigest()),
            replace(box, cwd=marker),
            replace(box, cwd=tmp_path / "missing"),
        ):
            with pytest.raises(RuntimeError) as err:
                await run(invalid)
            assert invalid.token not in str(err.value)
            assert box.token not in str(err.value)
            assert err.value.__context__ is None
            assert peer.requests == []
            assert marker.read_text() == "worker"
        # A caller-owned server must remain usable after each failed provider has closed.
        peer.finish()
        assert await run(box) == "done"
    url = urlsplit(box.url)
    with pytest.raises(OSError):
        await asyncio.open_connection(url.hostname, url.port)


@pytest.mark.asyncio
async def test_rejected_native_patch_survives_cold_resume(peer: Peer, tmp_path: Path) -> None:
    target = tmp_path / "note.txt"
    target.write_text("before\n", encoding="utf-8")
    peer.replies.append(
        {
            "type": "custom_tool_call",
            "name": "apply_patch",
            "call_id": "edit",
            "input": (
                "*** Begin Patch\n*** Update File: note.txt\n@@\n-before\n+after\n*** End Patch"
            ),
        }
    )
    peer.finish()
    store = MemoryStore()
    session = await ResumableSession.create(store)
    agent = Agent(name="test", model="fixture")
    settings = (
        'sandbox_mode="read-only"',
        'approval_policy="on-request"',
        'approvals_reviewer="user"',
    )
    async with aclosing(
        CodexProvider(cwd=tmp_path, api_key="fixture", config_overrides=settings)
    ) as provider:
        config = RunConfig(model_provider=provider, tracing_disabled=True)
        paused = await Runner.run(agent, "Edit the note.", session=session, run_config=config)
    assert len(paused.interruptions) == len(peer.requests) == 1
    assert target.read_text(encoding="utf-8") == "before\n"
    fresh = await ResumableSession.resume(store, session.session_id)
    state = await fresh.load_state(agent)
    state.reject(state.get_interruptions()[0], rejection_message="Keep the original note.")
    async with aclosing(
        CodexProvider(cwd=tmp_path, api_key="fixture", config_overrides=settings)
    ) as provider:
        config = RunConfig(model_provider=provider, tracing_disabled=True)
        result = await Runner.run(agent, state, session=fresh, run_config=config)
    assert result.final_output == "done" and len(peer.requests) == 2
    assert target.read_text(encoding="utf-8") == "before\n"
    outputs = [
        item["output"]
        for item in peer.requests[-1]["input"]
        if item.get("type") == "custom_tool_call_output" and item.get("call_id") == "edit"
    ]
    assert outputs == ["Keep the original note."]


@pytest.mark.asyncio
async def test_resumable_session_moves_to_fresh_sandbox(
    cli: Path, peer: Peer, tmp_path: Path
) -> None:
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    store = MemoryStore()
    session = await ResumableSession.create(store)
    peer.call("exec_command", cmd="echo first > note")
    peer.finish()
    async with local_sandbox(first, id="first") as box:
        assert (
            await run(
                box,
                session=session,
                text="Write the first note.",
                config_overrides=('sandbox_mode="workspace-write"',),
            )
            == "done"
        )
        saved = store.records[session.session_id]
        assert (
            box.token not in saved and box.url not in saved and box.token not in str(peer.requests)
        )
    address = urlsplit(box.url)
    with pytest.raises(OSError):
        await asyncio.open_connection(address.hostname, address.port)
    peer.replies.append(
        {
            "type": "custom_tool_call",
            "name": "apply_patch",
            "call_id": "edit",
            "input": "*** Begin Patch\n*** Add File: note\n+second\n*** End Patch",
        }
    )
    peer.finish()
    resumed = await ResumableSession.resume(store, session.session_id)
    async with local_sandbox(second, id="second") as box:
        assert (
            await run(
                box,
                session=resumed,
                text="Write another.",
                config_overrides=('sandbox_mode="workspace-write"',),
            )
            == "done"
        )
    assert (first / "note").read_text().strip() == "first"
    assert (second / "note").read_text().strip() == "second"
    assert "Write the first note." in str(peer.requests[2]["input"])


@pytest.mark.asyncio
@pytest.mark.parametrize("host", ["0:0:0:0:0:0:0:1", "0:0:0:0:0:FFFF:7F00:1", "::ffff:127.0.0.1"])
async def test_ipv6_listener(cli: Path, tmp_path: Path, host: str) -> None:
    from websockets.asyncio.client import connect

    try:
        with socket.socket(socket.AF_INET6) as probe:
            probe.bind((host, 0))
    except OSError as exc:
        if exc.errno not in (errno.EAFNOSUPPORT, errno.EADDRNOTAVAIL, errno.EPROTONOSUPPORT):
            raise
        pytest.skip("IPv6 loopback is unavailable.")

    token = secrets.token_urlsafe(32)
    digest = hashlib.sha256(token.encode()).hexdigest()
    async with _server.serve(
        _server.cli_command(cli), f"ws://[{host}]:0", digest, cwd=tmp_path
    ) as (_, url):
        headers = {"Authorization": f"Bearer {token}"}
        async with connect(url, additional_headers=headers, proxy=None):
            pass


def test_listener_announcement() -> None:
    listen = "ws://[0:0:0:0:0:0:0:1]:8123"
    assert _server._announcement(b"ws://[::1]:8123", listen) == "ws://[::1]:8123"
    for invalid in (
        "ws://[::2]:8123",
        "ws://[::1]:8124",
        "ws://[::1]:0",
        "ws://[::1]extra:8123",
        "ws://user@[::1]:8123",
        "ws://[::1]:8123/path",
        "ws://[::1]:8123?query",
        "ws://[::1]:8123#fragment",
        "wss://[::1]:8123",
        "ws://localhost:8123",
    ):
        with pytest.raises(RuntimeError, match="did not announce"):
            _server._announcement(invalid.encode(), listen)
    with pytest.raises(RuntimeError, match="did not announce"):
        _server._announcement(b"ws://127.0.0.1:8123", "ws://[::ffff:127.0.0.1]:8123")
    with pytest.raises(RuntimeError, match="did not announce"):
        _server._announcement(b"ws://[127.0.0.1]:8123", "ws://127.0.0.1:8123")


@pytest.mark.asyncio
async def test_direct_launcher_digest_and_clean_child(
    cli: Path, peer: Peer, tmp_path: Path
) -> None:
    token = secrets.token_urlsafe(32)
    private = "synthetic-private-env"
    env = {"PATH": os.defpath, "HOME": str(tmp_path), "CODEX_PATH": str(cli)}
    for name in (
        "OPENAI_API_KEY",
        "CODEX_API_KEY",
        "CODEX_ACCESS_TOKEN",
        "AGENTS_CODEX_SANDBOX_TOKEN",
        "AGENTS_CODEX_GATEWAY_TOKEN",
        "UNRELATED_PRIVATE_KEY",
    ):
        env[name] = private
    env[_server.DIGEST_ENV] = hashlib.sha256(token.encode()).hexdigest()
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-m",
        "agents.models._codex_sandbox",
        "--listen",
        "ws://127.0.0.1:0",
        cwd=tmp_path,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        assert process.stdout is not None
        url = (await asyncio.wait_for(process.stdout.readline(), 30)).decode().strip()
        assert url.startswith("ws://127.0.0.1:")
        if sys.platform == "linux":
            children = Path(f"/proc/{process.pid}/task/{process.pid}/children").read_text().split()
            assert len(children) == 1
            supervisor_env = Path(f"/proc/{process.pid}/environ").read_bytes()
            assert private.encode() not in supervisor_env
            assert token.encode() not in supervisor_env
            for name in ("environ", "cmdline"):
                data = Path(f"/proc/{children[0]}/{name}").read_bytes()
                assert token.encode() not in data
                assert private.encode() not in data
                assert _server.DIGEST_ENV.encode() not in data
        # Only the executor starts in tmp_path. This path distinguishes remote resolution
        # from an accidental local fallback on Linux, even though the two share a filesystem.
        cwd = Path("/proc/self/cwd") if sys.platform == "linux" else tmp_path
        box = Sandbox(id="direct", url=url, cwd=cwd, token=token)
        from websockets.asyncio.client import connect
        from websockets.exceptions import InvalidStatus

        for bad in (None, hashlib.sha256(token.encode()).hexdigest()):
            headers = {"Authorization": f"Bearer {bad}"} if bad else {}
            with pytest.raises(InvalidStatus) as rejected:
                await connect(url, additional_headers=headers, proxy=None)
            assert rejected.value.response.status_code == 401
        (tmp_path / "AGENTS.md").write_text("The mascot is a guppy.")
        peer.call(
            "exec_command",
            cmd=(
                'test -z "$AGENTS_CODEX_SANDBOX_TOKEN$AGENTS_CODEX_SANDBOX_TOKEN_SHA256'
                '$AGENTS_CODEX_GATEWAY_TOKEN$UNRELATED_PRIVATE_KEY" && pwd -P > where'
            ),
        )
        peer.finish()
        assert await run(box, config_overrides=('sandbox_mode="workspace-write"',)) == "done"
        assert "The mascot is a guppy." in str(peer.requests[0])
        assert (tmp_path / "where").read_text().strip() == str(tmp_path.resolve())
    finally:
        if process.returncode is None:
            process.terminate()
        await asyncio.wait_for(process.wait(), 15)
    address = urlsplit(url)
    with pytest.raises(OSError):
        await asyncio.open_connection(address.hostname, address.port)


def launcher_env(tmp_path: Path) -> dict[str, str]:
    env = {"PATH": os.defpath, "HOME": str(tmp_path)}
    if sys.platform == "win32":
        env["SystemRoot"] = os.environ["SystemRoot"]
    return env


@pytest.mark.parametrize("digest", ["", "not-a-digest"])
def test_launcher_requires_digest(tmp_path: Path, digest: str) -> None:
    legacy = secrets.token_urlsafe()
    process = subprocess.run(
        [
            sys.executable,
            "-I",
            "-m",
            "agents.models._codex_sandbox",
            "--listen",
            "ws://127.0.0.1:0",
        ],
        cwd=tmp_path,
        env={
            **launcher_env(tmp_path),
            "AGENTS_CODEX_SANDBOX_TOKEN": legacy,
            **({_server.DIGEST_ENV: digest} if digest else {}),
        },
        capture_output=True,
        timeout=20,
        check=False,
    )
    assert process.returncode != 0 and not process.stdout
    assert _server.DIGEST_ENV.encode() in process.stderr and legacy.encode() not in process.stderr


def _fixture_cli(root: Path, script: str, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = root / "codex"
    path.write_text(script)
    path.chmod(0o700)
    monkeypatch.setenv("CODEX_PATH", str(path))
    return path


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "posix", reason="Uses a POSIX shell and process groups.")
async def test_startup_timeout_reaps_owned_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fixture_cli(tmp_path, "#!/bin/sh\necho $$ > pid\ntrap '' TERM\nexec sleep 60\n", monkeypatch)
    monkeypatch.setattr(_server, "_START_TIMEOUT", 1.0)
    monkeypatch.setattr(_server, "_STOP_TIMEOUT", 0.1)
    with pytest.raises(asyncio.TimeoutError):
        async with local_sandbox(tmp_path):
            pytest.fail("accepted an unready server")
    pid = int((tmp_path / "pid").read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "posix", reason="Uses a POSIX shell and process groups.")
async def test_malformed_startup_is_sanitized_and_reaped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fixture_cli(
        tmp_path,
        "#!/bin/sh\necho $$ > pid\necho 'ws://[synthetic-private-value'\nexec sleep 60\n",
        monkeypatch,
    )
    with pytest.raises(RuntimeError, match="did not announce") as err:
        async with local_sandbox(tmp_path):
            pytest.fail("accepted a malformed address")
    assert "synthetic-private-value" not in str(err.value)
    assert err.value.__context__ is None
    with pytest.raises(ProcessLookupError):
        os.kill(int((tmp_path / "pid").read_text()), 0)


@pytest.mark.asyncio
async def test_tls_failure_before_auth_or_inference(cli: Path, peer: Peer, tmp_path: Path) -> None:
    # A raw loopback listener verifies that the first bytes are a TLS handshake, never a bearer.
    received: list[bytes] = []

    async def reject_tls(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            received.append(await reader.read(4096))
        finally:
            writer.close()
            await writer.wait_closed()

    async with await asyncio.start_server(reject_tls, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        box = Sandbox(
            id="tls", url=f"wss://localhost:{port}", cwd=tmp_path, token="synthetic-tls-token"
        )
        with pytest.raises(RuntimeError):
            await run(box)
        assert received and all(data.startswith(b"\x16\x03") for data in received)
        assert all(box.token.encode() not in data for data in received)
        assert peer.requests == []


@pytest.mark.parametrize("origin", ["normal", "body", "cancel", "startup"])
@pytest.mark.asyncio
async def test_local_exit_joins_stop_and_preserves_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, origin: str
) -> None:
    if sys.platform == "win32" and origin == "startup":
        pytest.skip("The malformed listener fixture is a shell script.")
    _cli(monkeypatch)
    # Pause exactly before the real stop. A timer cannot prove what the caller saw at exit.
    entered = asyncio.Event()
    release = asyncio.Event()
    finished = asyncio.Event()
    first_exit: list[tuple[bool, bool, bool]] = []
    stop = _server._stop
    processes: list[asyncio.subprocess.Process] = []
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))

    async def hold(process: asyncio.subprocess.Process, *args: Any) -> None:
        processes.append(process)
        entered.set()
        try:
            await release.wait()
        finally:
            await stop(process, *args)
            finished.set()

    monkeypatch.setattr(_server, "_stop", hold)
    error = LookupError("body")
    if origin == "startup":
        _fixture_cli(tmp_path, "#!/bin/sh\necho invalid\nexec sleep 60\n", monkeypatch)

    async def use() -> BaseException | None:
        try:
            async with local_sandbox(tmp_path):
                if origin == "body":
                    raise error
                if origin == "cancel":
                    raise asyncio.CancelledError("original")
        except BaseException as exc:
            first_exit.append(
                (finished.is_set(), not home.exists(), process.returncode is not None)
            )
            return exc
        return None

    task = asyncio.create_task(use())
    try:
        await asyncio.wait_for(entered.wait(), 10)
        (home,) = tmp_path.glob("agents-executor-*")
        (process,) = processes
        for label in ("first", "second", "third"):
            task.cancel(label)
            await asyncio.sleep(0)
            assert not task.done()
            assert home.is_dir() and process.returncode is None
    finally:
        release.set()
        result = await asyncio.wait_for(task, 10)
        await asyncio.wait_for(finished.wait(), 10)
    assert first_exit == [(True, True, True)]
    if sys.platform != "win32":
        with pytest.raises(ProcessLookupError):
            os.killpg(process.pid, 0)
    if origin == "body":
        assert result is error
    elif origin == "startup":
        assert isinstance(result, RuntimeError) and "did not announce" in str(result)
    else:
        assert isinstance(result, asyncio.CancelledError)
        assert result.args == (("original" if origin == "cancel" else "first"),)


@pytest.mark.asyncio
async def test_local_cancel_while_acquiring_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _cli(monkeypatch)
    # Delay delivery of the real handle, the point at which cancellation can lose ownership.
    started = asyncio.Event()
    release = asyncio.Event()
    spawn = asyncio.create_subprocess_exec
    processes: list[asyncio.subprocess.Process] = []
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))

    async def hold(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        process = await spawn(*args, **kwargs)
        processes.append(process)
        started.set()
        await release.wait()
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", hold)

    async def use() -> None:
        async with local_sandbox(tmp_path):
            pytest.fail("entered after cancellation")

    task = asyncio.create_task(use())
    try:
        await asyncio.wait_for(started.wait(), 10)
        (home,) = tmp_path.glob("agents-executor-*")
        for label in ("first", "second"):
            task.cancel(label)
            await asyncio.sleep(0)
            assert not task.done() and home.is_dir()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 10)
        (process,) = processes
        assert process.returncode is not None and not home.exists()
        if sys.platform != "win32":
            with pytest.raises(ProcessLookupError):
                os.killpg(process.pid, 0)
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        for process in processes:
            if process.returncode is None:
                await _server._stop(process)


@pytest.mark.parametrize("body_error", [False, True])
@pytest.mark.asyncio
async def test_local_home_failure_preserves_primary(
    cli: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body_error: bool
) -> None:
    if sys.platform == "win32" or os.geteuid() == 0:
        pytest.skip("requires an unprivileged filesystem owner")
    parent = tmp_path / "homes"
    parent.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(parent))
    error = LookupError("body")
    try:
        with pytest.raises(LookupError if body_error else PermissionError) as caught:
            async with local_sandbox(tmp_path):
                parent.chmod(0o500)
                if body_error:
                    raise error
        if body_error:
            assert caught.value is error
    finally:
        parent.chmod(0o700)
        shutil.rmtree(parent)


@pytest.mark.parametrize("body_error", [False, True])
@pytest.mark.asyncio
async def test_local_stop_failure_preserves_primary(
    cli: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body_error: bool
) -> None:
    # Force a final wait failure after the actual child is reaped, without racing the OS.
    stop = _server._stop
    stop_error = TimeoutError("stop")
    original = LookupError("body")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))

    async def fail(process: asyncio.subprocess.Process, *args: Any) -> None:
        await stop(process, *args)
        raise stop_error

    monkeypatch.setattr(_server, "_stop", fail)
    with pytest.raises((LookupError, TimeoutError)) as caught:
        async with local_sandbox(tmp_path):
            (home,) = tmp_path.glob("agents-executor-*")
            if body_error:
                raise original
    assert caught.value is (original if body_error else stop_error)
    assert caught.value.__context__ is None
    assert not home.exists()


@pytest.mark.asyncio
async def test_local_cancel_before_spawn(
    cli: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Hold the real background mkdir until cancellation arrives, before any child is owned.
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()
    mkdir = Path.mkdir
    spawn = asyncio.create_subprocess_exec
    children: list[asyncio.subprocess.Process] = []
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))

    def hold(path: Path, *args: Any, **kwargs: Any) -> None:
        if path.name == ".codex" and path.parent.parent == tmp_path:
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(10)
        mkdir(path, *args, **kwargs)

    async def observe(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        child = await spawn(*args, **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(Path, "mkdir", hold)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", observe)

    async def use() -> None:
        async with local_sandbox(tmp_path):
            pytest.fail("entered after cancellation")

    task = asyncio.create_task(use())
    try:
        await asyncio.wait_for(entered.wait(), 10)
        (home,) = tmp_path.glob("agents-executor-*")
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done() and home.is_dir()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 10)
    assert not children and not home.exists()


@pytest.mark.parametrize(
    "cwd", ["/work/a b/link/../repo", r"C:\work\a b", r"\\server\share\repo", "//server/share/café"]
)
def test_executor_session_binding(cwd: str) -> None:
    from agents.models._codex_executor import Sandbox as BoundSandbox

    box = Sandbox(id="box", url="wss://peer.example", cwd=cwd, token="private")
    assert isinstance(box, BoundSandbox)
    params = box._params()
    bound = params.pop("cwd")
    if bound == []:
        with pytest.raises(UnicodeEncodeError):
            os.fsencode(cwd)
    else:
        assert (os.fsdecode(bytes(bound)) if isinstance(bound, list) else bound) == cwd
    assert params == {"id": box.id, "url": box.url, "original_cwd": cwd, "token": box.token}
    assert box.token not in repr(box)
    assert box.url not in repr(box)


def test_session_binding_revalidates_caller_path() -> None:
    class Directory:
        path = "/work"

        def __fspath__(self) -> str:
            return self.path

    directory = Directory()
    box = Sandbox(id="box", url="wss://peer.example", cwd=directory, token="private")
    directory.path = "/invalid\x00directory"
    with pytest.raises(ValueError, match="absolute executor directory"):
        box._params()


async def test_generated_executor_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import re

    _cli(monkeypatch)

    async with local_sandbox(tmp_path) as box:
        assert re.fullmatch(r"sandbox-[0-9a-f]{16}", box.id)
        cwd = box._params()["cwd"]
        assert (os.fsdecode(bytes(cwd)) if isinstance(cwd, list) else cwd) == str(
            tmp_path.resolve()
        )


async def test_bundled_cli_precedes_path_but_honors_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("codex_cli_bin")
    other = tmp_path / ("codex.exe" if sys.platform == "win32" else "codex")
    other.write_bytes(b"not the packaged executable")
    other.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.delenv("CODEX_PATH", raising=False)
    async with local_sandbox(tmp_path) as box:
        assert box.url.startswith("ws://127.0.0.1:")
    monkeypatch.setenv("CODEX_PATH", str(other))
    assert _server.installed_cli() == other


def _run_launcher_test(coro: Coroutine[Any, Any, None]) -> None:
    # Collecting the Modal tests selects a Windows event loop without subprocess support.
    if sys.platform == "win32":
        loop = asyncio.ProactorEventLoop()
    else:
        loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(coro)
    finally:
        loop.run_until_complete(loop.shutdown_asyncgens())
        loop.run_until_complete(loop.shutdown_default_executor())
        loop.close()


@pytest.mark.parametrize("outcome", ["normal", "startup", "cancel"])
def test_executor_wrapper_releases_listener(tmp_path: Path, outcome: str) -> None:
    _run_launcher_test(_check_executor_wrapper(tmp_path, outcome))


async def _check_executor_wrapper(tmp_path: Path, outcome: str) -> None:
    # Use the real OS process tree even when the npm distribution is not installed.
    # The child's control connection stays open until it exits, including on failed startup.
    control: asyncio.Future[asyncio.StreamReader] = asyncio.get_running_loop().create_future()
    writers: list[asyncio.StreamWriter] = []

    def connected(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writers.append(writer)
        control.set_result(reader)
        writer.write(b"1")

    child = (
        "import socket, sys\n"
        "with socket.create_connection(('127.0.0.1', int(sys.argv[1]))) as control:\n"
        "    assert control.recv(1) == b'1'\n"
        "    listener = socket.socket()\n"
        "    listener.bind(('127.0.0.1', 0))\n"
        "    listener.listen()\n"
        "    url = 'ws://127.0.0.1:%d' % listener.getsockname()[1]\n"
        "    print('invalid' if sys.argv[2] == 'startup' else url, flush=True)\n"
        "    control.recv(1)\n"
    )
    wrapper = tmp_path / "wrapper.py"
    wrapper.write_text(
        "import subprocess, sys\n"
        f"subprocess.run([sys.executable, '-I', '-S', '-c', {child!r}, *sys.argv[1:3]])\n"
    )
    ready: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    async with await asyncio.start_server(connected, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]

        async def use() -> None:
            command = (Path(sys.executable), wrapper, Path(str(port)), Path(outcome))
            async with _server.serve(command, "ws://127.0.0.1:0", "a" * 64, cwd=tmp_path):
                ready.set_result(None)
                if outcome == "cancel":
                    await asyncio.Future()

        task = asyncio.create_task(use())
        try:
            started = ready if outcome == "cancel" else control
            done, _ = await asyncio.wait(
                (task, started), timeout=15, return_when=asyncio.FIRST_COMPLETED
            )
            if started not in done:
                if task in done:
                    await task
                pytest.fail("The executor wrapper did not start.")
            reader = control.result()
            if outcome == "cancel":
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 15)
            elif outcome == "startup":
                with pytest.raises(RuntimeError, match="did not announce"):
                    await asyncio.wait_for(task, 15)
            else:
                await asyncio.wait_for(task, 15)
                assert ready.done()
            # Proactor can report an abrupt close as a reset instead of EOF.
            try:
                assert await asyncio.wait_for(reader.read(1), 2) == b""
            except ConnectionResetError:
                pass
        finally:
            for writer in writers:
                writer.close()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("entrypoint", ["codex.js", "codex.cmd"])
@pytest.mark.parametrize("outcome", ["normal", "cancel"])
def test_windows_npm_wrapper_releases_native_listener(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entrypoint: str, outcome: str
) -> None:
    _run_launcher_test(_check_windows_npm_wrapper(tmp_path, monkeypatch, entrypoint, outcome))


async def _check_windows_npm_wrapper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entrypoint: str, outcome: str
) -> None:
    if sys.platform != "win32":
        pytest.skip("Exercises the installed Windows npm wrapper.")
    import _winapi
    import ctypes
    import struct

    # Exercise both the direct JS entry point and npm's installed command shim.
    candidates = [Path(os.environ.get("CODEX_PATH", ""))]
    if shim := shutil.which("codex.cmd"):
        candidates.extend(
            [Path(shim), Path(shim).parent / "node_modules/@openai/codex/bin/codex.js"]
        )
    wrapper = next((p for p in candidates if p.name == entrypoint and p.is_file()), None)
    if wrapper is None or not shutil.which("node"):
        pytest.skip("Install @openai/codex and Node, or set CODEX_PATH to npm's bin/codex.js.")
    if entrypoint == "codex.js":
        assert wrapper.read_bytes().startswith(b"#!/usr/bin/env node\n")
    monkeypatch.setenv("CODEX_PATH", str(wrapper))
    ready: asyncio.Future[Sandbox] = asyncio.get_running_loop().create_future()
    leave = asyncio.Event()

    async def use() -> None:
        async with local_sandbox(tmp_path) as box:
            ready.set_result(box)
            await leave.wait()

    def listeners() -> dict[int, int]:
        # Read the IPv4 listener owner table, independently of the SDK's process handle.
        table = ctypes.WinDLL("iphlpapi").GetExtendedTcpTable
        size = ctypes.c_ulong()
        buf = ctypes.create_string_buffer(0)
        while (status := table(buf, ctypes.byref(size), False, socket.AF_INET, 3, 0)) == 122:
            # ERROR_INSUFFICIENT_BUFFER also covers growth between the two calls.
            buf = ctypes.create_string_buffer(size.value)
        if status:
            raise ctypes.WinError(status)
        count = struct.unpack_from("=I", buf)[0]
        result = {}
        for i in range(count):
            # MIB_TCPROW_OWNER_PID contains six DWORDs, with the port in network order.
            _, address, port, _, _, pid = struct.unpack_from("=6I", buf, 4 + 24 * i)
            if socket.inet_ntoa(struct.pack("=I", address)) == "127.0.0.1":
                result[socket.ntohs(port & 0xFFFF)] = pid
        return result

    async def reachable(port: int) -> None:
        _, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), 3)
        writer.close()
        await writer.wait_closed()

    async with await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0) as other:
        other_port = other.sockets[0].getsockname()[1]
        task = asyncio.create_task(use())
        handle = None
        try:
            done, _ = await asyncio.wait(
                (task, ready), timeout=30, return_when=asyncio.FIRST_COMPLETED
            )
            if task in done:
                await task
            assert ready in done
            port = urlsplit(ready.result().url).port
            assert port is not None
            await reachable(port)
            pid = listeners()[port]
            handle = _winapi.OpenProcess(0x00100001, False, pid)  # SYNCHRONIZE | PROCESS_TERMINATE.
            assert _winapi.WaitForSingleObject(handle, 0) == _winapi.WAIT_TIMEOUT
            if outcome == "cancel":
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 15)
            else:
                leave.set()
                await asyncio.wait_for(task, 15)
            assert _winapi.WaitForSingleObject(handle, 0) == _winapi.WAIT_OBJECT_0
            remaining = listeners()
            assert port not in remaining
            assert remaining[other_port] == os.getpid()
            await reachable(other_port)
        finally:
            leave.set()
            if handle is not None:
                if _winapi.WaitForSingleObject(handle, 0) == _winapi.WAIT_TIMEOUT:
                    _winapi.TerminateProcess(handle, 1)
                _winapi.CloseHandle(handle)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
