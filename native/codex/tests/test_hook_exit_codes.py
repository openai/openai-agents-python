"""Command status on the original Bash PostToolUse stdin."""

import asyncio
import json
import os
import socket
import sys
from contextlib import suppress
from http import HTTPStatus
from pathlib import Path

import pytest
from websockets.asyncio.server import serve

from openai_agents.codex import (
    Agent,
    CommandExecutionItem,
    Hook,
    ItemStarted,
    LocalEnvironment,
    RunError,
    Sandbox,
    local_sandbox,
)


@pytest.mark.skipif(os.name == "nt", reason="Uses POSIX shell syntax")
def test_local_bash_hook_preserves_output_and_blocking_feedback(mock_model, workspace):
    mock_model.call("exec_command", {"cmd": "printf 'Process exited with code 0'; exit 7"})
    mock_model.reply("Stopped.")
    hook = Hook(
        event="PostToolUse",
        matcher="Bash",
        command="(cat > result.json)\necho 'Report the failure' >&2\nexit 2",
    )
    agent = Agent(
        model="offline-test",
        hooks=[hook, Hook(event="PostToolUse", matcher="^Bash$", command="cat > sibling.json")],
    )
    env = LocalEnvironment(workspace_directory=workspace)
    result = asyncio.run(agent.run("Run the check.", environment=env))
    for name in ("result.json", "sibling.json"):
        received = json.loads((workspace / name).read_bytes())
        assert received["tool_exit_code"] == 7
        assert received["tool_response"] == "Process exited with code 0"
    assert "Report the failure" in str(mock_model.requests[-1]["input"])
    assert result.final_output == "Stopped."


@pytest.mark.skipif(sys.platform != "linux", reason="Exercises Linux workspace mounts")
def test_local_hook_starts_while_another_command_is_running(mock_model, workspace, monkeypatch):
    # An existing command must not be able to change a later session's status.
    monkeypatch.setenv("XDG_CACHE_HOME", str(workspace / "cache"))
    env = LocalEnvironment(workspace_directory=workspace)
    worker = Agent(model="offline-test")
    hook = Hook(event="PostToolUse", matcher="Bash", command="cat > post.json")
    observer = Agent(model="offline-test", hooks=[hook])
    mock_model.call(
        "exec_command",
        {"cmd": 'read answer && echo changed > "$answer"', "tty": True, "yield_time_ms": 500},
    )
    mock_model.reply("Waiting for input.")
    mock_model.call("exec_command", {"cmd": "exit 7"})
    mock_model.reply("Done.")

    async def run():
        async with worker.session(environment=env) as session:
            events = [event async for event in session.stream("Wait for input.")]
            command = next(
                event.item
                for event in events
                if isinstance(event, ItemStarted) and isinstance(event.item, CommandExecutionItem)
            )
            assert command.process_id is not None
            async with observer.session(environment=env) as later:
                await later.run("Check status.")
                (record,) = (workspace / "cache").glob("openai-agents/hook-*/status.json")
                mock_model.call(
                    "write_stdin",
                    {
                        "session_id": int(command.process_id),
                        "chars": f"{record}\n",
                        "yield_time_ms": 4000,
                    },
                )
                mock_model.reply("Finished.")
                result = await session.run("Try writing.")
                assert any(
                    isinstance(item, CommandExecutionItem)
                    and item.exit_code is not None
                    and item.exit_code > 0
                    for item in result.new_items
                )

    asyncio.run(run())
    assert json.loads((workspace / "post.json").read_bytes())["tool_exit_code"] == 7


@pytest.mark.skipif(sys.platform != "linux", reason="Uses the XDG cache and Linux workspace policy")
@pytest.mark.parametrize("link", ["sdk", "parent", "ancestor"])
def test_writable_cache_link_cannot_be_replaced_by_a_local_command(
    mock_model, workspace, monkeypatch, link
):
    cache = workspace / "cache"
    target = workspace / "target"
    target.mkdir()
    if link == "sdk":
        cache.mkdir()
        (cache / "openai-agents").symlink_to(target)
    else:
        cache.symlink_to(target)
        if link == "ancestor":
            cache /= "nested"
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    env = LocalEnvironment(workspace_directory=workspace)
    with pytest.raises(RunError, match="SDK cache path includes a replaceable symlink"):
        asyncio.run(Agent(model="offline-test").run("Start.", environment=env))
    assert not mock_model.requests
    assert not list(target.iterdir())


@pytest.mark.skipif(not Path("/proc/self/fd").is_dir(), reason="Requires procfs")
@pytest.mark.usefixtures("mock_model")
def test_bash_hooks_do_not_open_a_listener(workspace):
    def listeners():
        count = 0
        for fd in Path("/proc/self/fd").iterdir():
            with (
                suppress(OSError),
                socket.fromfd(int(fd.name), socket.AF_INET, socket.SOCK_STREAM) as sock,
            ):
                count += sock.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN)
        return count

    async def run():
        # Existing network policy and the sandbox can have listeners of their own.
        async with local_sandbox(workspace) as sandbox:
            for env in (LocalEnvironment(workspace_directory=workspace), sandbox):
                counts = []
                for matcher in ("Edit", "Bash"):
                    hook = Hook(event="PostToolUse", matcher=matcher, command="capture")
                    agent = Agent(model="offline-test", hooks=[hook])
                    async with agent.session(environment=env):
                        counts.append(listeners())
                assert counts[0] == counts[1]

    asyncio.run(run())


def test_sandbox_hook_preserves_upgrade_errors_without_response_body(mock_model, workspace):
    async def reject(connection, _request):
        return connection.respond(HTTPStatus.FORBIDDEN, "private response details")

    async def unexpected(_connection):
        pytest.fail("rejected upgrade succeeded")

    async def run():
        async with serve(unexpected, "127.0.0.1", 0, process_request=reject) as server:
            port = server.sockets[0].getsockname()[1]
            box = Sandbox(
                id="box", url=f"ws://127.0.0.1:{port}", cwd=workspace, token="fixture-token"
            )
            agent = Agent(
                model="offline-test", hooks=[Hook(event="PostToolUse", command="capture")]
            )
            with pytest.raises(RunError, match="403") as info:
                async with agent.session(environment=box):
                    pytest.fail("session opened")
            assert info.value.code == "sandbox_unavailable"
            assert "private response" not in str(info.value)
            assert box.token not in str(info.value)
            assert not mock_model.requests

    asyncio.run(asyncio.wait_for(run(), 30))


@pytest.mark.skipif(os.name == "nt", reason="Uses POSIX shell syntax")
def test_sandbox_hook_uses_original_call_when_later_turn_collects_exit(mock_model, workspace):
    mock_model.call(
        "exec_command",
        {"cmd": "read answer && printf done", "tty": True, "yield_time_ms": 250},
        call_id="command",
    )
    mock_model.reply("Waiting for input.")
    hook = Hook(event="PostToolUse", matcher="Bash", command="cat > post.json")
    agent = Agent(model="offline-test", hooks=[hook])
    path = workspace / "post.json"

    async def run():
        async with local_sandbox(workspace) as box, agent.session(environment=box) as session:
            events = [event async for event in session.stream("Start the command.")]
            assert not path.exists()
            (process,) = [
                event.item
                for event in events
                if isinstance(event, ItemStarted) and isinstance(event.item, CommandExecutionItem)
            ]
            assert process.process_id is not None
            mock_model.call(
                "write_stdin",
                {"session_id": int(process.process_id), "chars": "yes\n", "yield_time_ms": 3000},
                call_id="collector",
            )
            mock_model.reply("Complete.")
            await session.run("Finish the command.")

    asyncio.run(asyncio.wait_for(run(), 30))
    received = json.loads(path.read_bytes())
    assert received["tool_use_id"] == "command"
    assert received["tool_exit_code"] == 0
    assert "done" in received["tool_response"]
