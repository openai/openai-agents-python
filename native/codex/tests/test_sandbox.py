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
from typing_extensions import assert_type
from websockets.asyncio.client import connect
from websockets.asyncio.server import Server
from websockets.exceptions import InvalidStatus

from openai_agents.codex import (
    Agent,
    ConversationState,
    Engine,
    Hook,
    RunError,
    Sandbox,
    local_sandbox,
)
from openai_agents.codex.sandbox.gateway import serve_gateway


def test_gateway_supports_await_and_async_context() -> None:
    async def run() -> None:
        server = assert_type(await serve_gateway({}, port=0), Server)
        try:
            assert server.is_serving()
        finally:
            server.close()
            await server.wait_closed()
        assert not server.is_serving()

        async with serve_gateway({}, port=0) as managed:
            assert_type(managed, Server)
            assert managed.is_serving()
        assert not managed.is_serving()

    asyncio.run(run())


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
        "-I",
        "-m",
        "openai_agents.codex.sandbox",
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
                data = await asyncio.to_thread(Path(f"/proc/{process.pid}/{name}").read_bytes)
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


@pytest.mark.parametrize("entrypoint", ["explicit_none", "agent", "engine"])
def test_conversation_only_environment_can_call_python_tools(mock_model, entrypoint):
    from openai_agents.codex import function_tool

    @function_tool
    def destination() -> str:
        return "Lisbon"

    mock_model.call("destination", {})
    mock_model.reply("Done.")
    agent = Agent(model="gpt-5.4", tools=[destination])

    async def run():
        prompt = "Look up the destination."
        if entrypoint == "explicit_none":
            await agent.run(prompt, environment=None)
        elif entrypoint == "agent":
            await agent.run(prompt)
        else:
            async with Engine() as engine:
                await engine.run(agent, prompt)

    asyncio.run(run())
    tools = str(mock_model.requests[0]["tools"])
    assert "exec_command" not in tools
    assert "apply_patch" not in tools
    assert "Lisbon" in str(mock_model.requests[1]["input"])


def test_remote_sandbox_requires_tls():
    with pytest.raises(ValueError, match="wss://"):
        Sandbox(id="box", url="ws://executor.example.com", cwd="/repo", token="secret")


def test_sandbox_rejects_unknown_inherit_env():
    with pytest.raises(ValueError, match="inherit_env"):
        Sandbox(
            id="box", url="wss://executor.example.com", cwd="/repo", token="test", inherit_env="any"
        )


@pytest.mark.skipif(os.name == "nt", reason="Uses POSIX shell expansion.")
def test_inherit_env_uses_only_the_live_executor(mock_model, workspace, monkeypatch):
    monkeypatch.setenv("BUILD_CACHE", "executor-cache")
    monkeypatch.setenv("BUILD_TOKEN", "dummy-tool-token")
    # The launcher strips uppercase names. Exercise the policy on the executor too.
    monkeypatch.setenv("openai_api_key", "dummy-model-key")
    check = (
        'test -z "$OPENAI_API_KEY$openai_api_key$HOST_ONLY" && '
        'echo "${BUILD_CACHE:-unset}:${BUILD_TOKEN:+present}"'
    )
    shell(mock_model, check + " > opted_in")
    shell(mock_model, check + " > resumed")
    shell(mock_model, check + " > command")
    agent = Agent(model="offline-test")

    async def run():
        async with local_sandbox(workspace) as box:
            monkeypatch.setenv("BUILD_CACHE", "host-cache")
            monkeypatch.setenv("HOST_ONLY", "host-marker")
            enabled = replace(box, inherit_env="all")
            result = await agent.run("Check the executor.", environment=enabled)
            snapshot = result.state.to_json()
            assert "dummy-tool-token" not in snapshot and "executor-cache" not in snapshot
            await agent.run(
                "Check again.", environment=box, state=ConversationState.from_json(snapshot)
            )
            hook = Hook(event="PreToolUse", matcher="Bash", command=check + " > hook")
            await replace(agent, hooks=[hook]).run("Check with a hook.", environment=enabled)

    asyncio.run(run())
    for name in ("opted_in", "command", "hook"):
        assert (workspace / name).read_text().strip() == "executor-cache:present"
    assert (workspace / "resumed").read_text().strip() == "unset:"


def test_snapshot_moves_to_fresh_sandbox(mock_model, workspace, tmp_path):
    agent = Agent(model="gpt-5.4")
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
        [sys.executable, "-m", "openai_agents.codex.sandbox", "--listen", "ws://127.0.0.1:0"],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode != 0
    assert "AGENTS_CODEX_SANDBOX_TOKEN_SHA256" in result.stderr
    assert token not in result.stderr


def test_direct_authenticates_on_open_and_uses_sandbox_cwd(mock_model, workspace):
    token = secrets.token_urlsafe(32)
    agent = Agent(model="gpt-5.4")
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


@pytest.mark.skipif(os.name != "posix", reason="Only POSIX restarts the gateway launcher.")
def test_gateway_restart_uses_installed_sdk(tmp_path, monkeypatch):
    monkeypatch.delenv("PYTHONSAFEPATH", raising=False)
    (tmp_path / "openai_agents.py").touch()
    token = secrets.token_urlsafe(32)
    registration = secrets.token_urlsafe(32)

    async def register():
        async with serve_gateway({"box": sha(registration)}, port=0) as gateway:
            port = next(iter(gateway.sockets)).getsockname()[1]
            url = f"ws://127.0.0.1:{port}/sandboxes/box"
            async with launch("--gateway", url, token, registration, cwd=tmp_path) as ready:
                assert ready == url

    asyncio.run(register())


def test_gateway_supports_independent_live_sessions(mock_model, workspace):
    token = secrets.token_urlsafe(32)
    registration = secrets.token_urlsafe(32)
    agent = Agent(model="gpt-5.4")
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
