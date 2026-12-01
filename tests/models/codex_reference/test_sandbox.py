import asyncio
import hashlib
import os
import secrets
import subprocess
import sys
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path

import pytest
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

from agents.models._codex_sandbox import Sandbox, local_sandbox
from agents.models._codex_sandbox.gateway import serve_gateway
from agents.models._codex_session.agent import Agent
from agents.models._codex_session.engine import Engine
from agents.models._codex_session.errors import RunError
from agents.models._codex_session.result import ConversationState
from tests.fixtures.codex_session._model import DIRECT_MODEL


def sha(token):
    return hashlib.sha256(token.encode()).hexdigest()


def shell(model, command):
    model.call("exec_command", {"cmd": command})
    model.reply("Done.")


@asynccontextmanager
async def launch(mode, endpoint, token, registration=None, *, cwd=None):
    env = {**os.environ, "AGENTS_CODEX_SANDBOX_TOKEN_SHA256": sha(token)}
    if registration is not None:
        env["AGENTS_CODEX_GATEWAY_TOKEN"] = registration
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "agents.models._codex_sandbox",
        mode,
        endpoint,
        cwd=cwd,
        env=env,
        stdout=asyncio.subprocess.PIPE,
    )
    try:
        assert process.stdout is not None
        line = await asyncio.wait_for(process.stdout.readline(), 15)
        assert line, "launcher exited before announcing its URL"
        if sys.platform == "linux":
            for name in ("environ", "cmdline"):
                data = Path(f"/proc/{process.pid}/{name}").read_bytes()
                assert token.encode() not in data
                if registration is not None:
                    assert registration.encode() not in data
        yield line.decode().strip()
    finally:
        if process.returncode is None:
            process.terminate()
        await asyncio.wait_for(process.wait(), 10)


async def denied(url, token=None, **extra):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    with pytest.raises(InvalidStatus) as exc:
        async with connect(url, additional_headers={**headers, **extra}, proxy=None):
            pytest.fail("unauthorized upgrade succeeded")
    assert exc.value.response.status_code == 401


def test_conversation_only_environment_can_call_python_tools(mock_model):
    from agents.models._codex_session.tool import function_tool

    @function_tool
    def destination() -> str:
        return "Lisbon"

    mock_model.call("destination", {})
    mock_model.reply("Done.")
    agent = Agent(model=DIRECT_MODEL, tools=[destination])
    asyncio.run(agent.run("Look up the destination.", environment=None))
    tools = str(mock_model.requests[0]["tools"])
    assert "exec_command" not in tools
    assert "apply_patch" not in tools
    assert "Lisbon" in str(mock_model.requests[1]["input"])


def test_remote_sandbox_requires_tls():
    with pytest.raises(ValueError, match="wss://"):
        Sandbox(id="box", url="ws://executor.example.com", cwd="/repo", token="secret")


@pytest.mark.usefixtures("native_runtime", "cli")
def test_snapshot_moves_to_fresh_sandbox(mock_model, workspace, tmp_path):
    agent = Agent(model=DIRECT_MODEL)
    other = tmp_path / "second sandbox"
    other.mkdir()
    shell(mock_model, "echo first > note")
    shell(
        mock_model,
        "apply_patch <<'PATCH'\n*** Begin Patch\n*** Add File: note\n+second\n*** End Patch\nPATCH",
    )

    async def chat():
        async with Engine() as engine:
            async with local_sandbox(workspace) as first:
                initial = await engine.run(agent, "Write a note.", environment=first)
                saved = initial.state.to_json()
                assert first.token not in saved and first.url not in saved
                assert first.token not in repr(first)
                assert first.token not in str(mock_model.requests)
            with pytest.raises(OSError):
                await connect(first.url, proxy=None)
            async with local_sandbox(other) as second:
                result = await engine.run(
                    agent,
                    "Write another.",
                    sandbox=second,
                    state=ConversationState.from_json(saved),
                )
                assert result.state.thread_id == initial.state.thread_id

    asyncio.run(chat())
    assert (workspace / "note").read_text().strip() == "first"
    assert (other / "note").read_text().strip() == "second"
    assert "Write a note." in str(mock_model.requests[2])


@pytest.mark.parametrize("hashed", [None, "z" * 64])
def test_launcher_requires_digest_even_if_old_token_is_set(hashed):
    token = secrets.token_urlsafe(32)
    env = {**os.environ, "AGENTS_CODEX_SANDBOX_TOKEN": token}
    env.pop("AGENTS_CODEX_SANDBOX_TOKEN_SHA256", None)
    if hashed is not None:
        env["AGENTS_CODEX_SANDBOX_TOKEN_SHA256"] = hashed
    result = subprocess.run(
        [sys.executable, "-m", "agents.models._codex_sandbox", "--listen", "ws://127.0.0.1:0"],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode != 0
    assert "AGENTS_CODEX_SANDBOX_TOKEN_SHA256" in result.stderr
    assert token not in result.stderr


@pytest.mark.usefixtures("native_runtime", "cli")
def test_direct_authenticates_on_open_and_uses_sandbox_cwd(mock_model, workspace):
    token = secrets.token_urlsafe(32)
    agent = Agent(model=DIRECT_MODEL)
    shell(
        mock_model,
        'test -z "$AGENTS_CODEX_SANDBOX_TOKEN$AGENTS_CODEX_SANDBOX_TOKEN_SHA256" && pwd > where',
    )
    (workspace / "AGENTS.md").write_text("The mascot is a guppy.")

    async def chat():
        async with launch("--listen", "ws://127.0.0.1:0", token, cwd=workspace.parent) as url:
            # On Linux this path resolves relative to the process looking it up.
            # Only the executor starts in the directory containing this workspace.
            cwd = Path("/proc/self/cwd") / workspace.name if sys.platform == "linux" else workspace
            sandbox = Sandbox(id="box", url=url, cwd=cwd, token=token)
            await denied(url)
            for bad in (
                replace(sandbox, token=sha(token)),
                replace(sandbox, cwd=workspace / "missing"),
            ):
                with pytest.raises(RunError) as exc:
                    async with agent.session(sandbox=bad):
                        pytest.fail("invalid sandbox accepted")
                assert exc.value.code == "sandbox_unavailable"
                assert token not in str(exc.value)
            await agent.run("Find your cwd.", sandbox=sandbox)

    asyncio.run(chat())
    assert (workspace / "where").read_text().strip() == str(workspace.resolve())
    assert "The mascot is a guppy." in str(mock_model.requests[0])


@pytest.mark.usefixtures("native_runtime")
@pytest.mark.parametrize("name", ["link", b"link-\xff"])
async def test_sandbox_resolves_parent_on_each_open(
    mock_model, workspace, tmp_path, monkeypatch, name
):
    from tests.models.test_codex_sandbox import _cli

    if isinstance(name, bytes):
        if os.name != "posix":
            pytest.skip("Byte names require a POSIX filesystem.")
        name = os.fsdecode(name)
    _cli(monkeypatch)
    # The worker and executor have different working directories on Linux.
    base = Path("/proc/self/cwd") if sys.platform == "linux" else workspace
    requested = base / name / ".."
    link = workspace / name
    (workspace / "AGENTS.md").write_text("Lexical sibling")
    agent = Agent(model="fixture")
    state = None
    async with local_sandbox(workspace) as box:
        for turn in ("first", "second"):
            target = tmp_path / turn
            (target / "child").mkdir(parents=True)
            (target / "AGENTS.md").write_text(f"Physical sibling {turn}")
            link.unlink(missing_ok=True)
            try:
                link.symlink_to(target / "child", target_is_directory=True)
            except OSError as exc:
                if sys.platform == "win32" and getattr(exc, "winerror", None) == 1314:
                    pytest.skip("Creating symlinks requires additional privileges on Windows.")
                raise
            mock_model.reply("Done.")
            async with Engine() as engine:
                result = await engine.run(
                    agent, turn, environment=replace(box, cwd=requested), state=state
                )
            if state is not None:
                assert result.state.thread_id == state.thread_id
            state = ConversationState.from_json(result.state.to_json())
            lines = [
                line
                for item in mock_model.requests[-1]["input"]
                for part in item.get("content", [])
                for line in part.get("text", "").splitlines()
            ]
            assert f"Physical sibling {turn}" in lines
            assert "Lexical sibling" not in lines
            assert [line.strip() for line in lines if "<cwd>" in line][-1] == (
                f"<cwd>{target.resolve()}</cwd>"
            )
            roots = [line for line in lines if "writable root" in line][-1]
            assert f"`{target.resolve()}`" in roots
            assert f"`{workspace.resolve()}`" not in roots


@pytest.mark.usefixtures("native_runtime", "cli")
async def test_sandbox_rejects_parent_after_file(mock_model, workspace):
    child = workspace / "file"
    child.write_text("not a directory")
    async with local_sandbox(workspace) as box:
        with pytest.raises(RunError) as exc:
            async with Agent(model="fixture").session(environment=replace(box, cwd=child / "..")):
                pytest.fail("Executor accepted a file as a directory")
    assert exc.value.code == "sandbox_unavailable"
    assert not mock_model.requests


@pytest.mark.usefixtures("native_runtime", "cli")
def test_gateway_supports_independent_live_sessions(mock_model, workspace):
    token = secrets.token_urlsafe(32)
    registration = secrets.token_urlsafe(32)
    agent = Agent(model=DIRECT_MODEL)
    other = workspace / "other"
    other.mkdir()
    shell(mock_model, "echo outer > note")
    shell(mock_model, "echo inner > note")
    shell(mock_model, "echo again >> note")

    async def chat():
        async with serve_gateway({"box": sha(registration)}, port=0) as gateway:
            port = next(iter(gateway.sockets)).getsockname()[1]
            url = f"ws://127.0.0.1:{port}/sandboxes/box"
            async with launch("--gateway", url, token, registration) as ready:
                assert ready == url
                await denied(url, sha(token))
                await denied(url, registration)
                sandbox = Sandbox(id="box", url=url, cwd=workspace, token=token)
                async with agent.session(sandbox=sandbox) as outer:
                    async with agent.session(sandbox=replace(sandbox, cwd=other)) as inner:
                        await outer.run("Write here.")
                        await inner.run("Write there.")
                    await outer.run("Continue.")
            await denied(url, token)

    asyncio.run(chat())
    assert (workspace / "note").read_text().splitlines() == ["outer", "again"]
    assert (other / "note").read_text().splitlines() == ["inner"]


def test_gateway_binds_credentials_and_single_use_tickets_to_sandbox():
    def dial(url, token, **extra):
        return connect(
            url, additional_headers={"Authorization": f"Bearer {token}", **extra}, proxy=None
        )

    async def check():
        async with serve_gateway(
            {"a": sha("launcher-a"), "b": sha("launcher-b")}, port=0
        ) as gateway:
            port = next(iter(gateway.sockets)).getsockname()[1]
            a, b = (f"ws://127.0.0.1:{port}/sandboxes/{id}" for id in ("a", "b"))
            headers = {"Sandbox-Token-SHA256": sha("engine-a")}
            await denied(a + "/register", "engine-a", **headers)
            await denied(b + "/register", "launcher-a", **headers)
            async with (
                dial(a + "/register", "launcher-a", **headers) as launcher,
                dial(
                    b + "/register", "launcher-b", **{"Sandbox-Token-SHA256": sha("engine-b")}
                ) as other,
            ):
                assert await launcher.recv() == await other.recv() == "ready"
                await denied(a)
                await denied(b, "engine-a")
                async with dial(a, "engine-a") as engine:
                    ticket = await launcher.recv()
                    await denied(b + "/attach", ticket)
                    async with dial(a + "/attach", ticket) as tunnel:
                        assert await tunnel.recv() == "engine-a"
                        await denied(a + "/attach", ticket)
                        await engine.send(b"binary")
                        assert await tunnel.recv() == b"binary"
                        await launcher.close()
                        await asyncio.gather(engine.wait_closed(), tunnel.wait_closed())
            await denied(a, "engine-a")

    asyncio.run(asyncio.wait_for(check(), 15))
