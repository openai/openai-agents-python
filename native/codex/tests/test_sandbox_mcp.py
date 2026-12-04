from __future__ import annotations

import asyncio
import json
import os
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from openai_agents.codex import Agent, local_sandbox
from openai_agents.codex.extensions.mcp import mcp_tools, sandbox_stdio_server

# A real executor launches this peer to preserve wire, cancellation, and process boundaries.
_PEER = r"""
import json, os, sys, time
from pathlib import Path

Path("starting").write_text(str(os.getpid()))
Path("starting").replace("pid")
print("diagnostic only", file=sys.stderr, flush=True)
if sys.argv[1] == "early_exit":
    print("private-startup-detail", file=sys.stderr, flush=True)
    sys.exit(23)
if sys.argv[1] == "malformed_startup":
    print("private-startup-detail", flush=True)
for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    if request["method"] == "server/discover":
        print(json.dumps({"jsonrpc": "2.0", "id": request["id"],
                          "error": {"code": -32601, "message": "Method not found"}}), flush=True)
        continue
    if request["method"] == "initialize":
        if sys.argv[1] == "stall":
            time.sleep(60)
        result = {"protocolVersion": request["params"]["protocolVersion"],
                  "serverInfo": {"name": "test", "version": "1"}, "capabilities": {"tools": {}}}
        if sys.argv[1] == "bad_initialize":
            result = {"private-startup-detail": "private-startup-detail"}
        if sys.argv[1] == "reject_initialize":
            error = {"code": -32603, "message": "private-startup-detail"}
            print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "error": error}), flush=True)
            continue
    elif request["method"] == "tools/list":
        result = {"tools": [{"name": name, "inputSchema": {"type": "object"}}
                            for name in ("lookup", "hidden")]}
    else:
        value = [request["params"]["name"], sys.argv[1], os.getenv("EXPLICIT"),
                 os.getenv("HOST_ONLY"), os.getcwd()]
        with open("calls", "a") as calls:
            print(json.dumps(value), file=calls)
        if sys.argv[1] == "malformed":
            print("invalid protocol data", flush=True)
            continue
        result = {"content": [{"type": "text", "text": "worker result"}]}
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
"""


def server_for(box, argument="two words"):
    return sandbox_stdio_server(
        box,
        command=sys.executable,
        args=["-I", "peer.py", argument],
        env={"EXPLICIT": "on worker"},
        max_list_pages=2,
    )


async def discover(server):
    return await mcp_tools(
        server,
        server_name="worker",
        allowed_tools={"lookup"},
        max_output_chars=4096,
        needs_approval=True,
    )


async def wait_for_exit(pid: int) -> None:
    if os.name == "posix":
        for _ in range(100):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            await asyncio.sleep(0.05)
        pytest.fail("MCP server still running after cleanup")


def test_sandbox_stdio_uses_executor_and_existing_tool_policy(mock_model, workspace, monkeypatch):
    (workspace / "peer.py").write_text(_PEER)
    monkeypatch.setenv("HOST_ONLY", "private")

    async def run():
        async with local_sandbox(workspace.parent, id="worker") as box:
            # Only the executor starts in the parent of this directory.
            cwd = Path("/proc/self/cwd") / workspace.name if sys.platform == "linux" else workspace
            box = replace(box, cwd=cwd)
            server = server_for(box)
            async with server:
                pid = int((workspace / "pid").read_text())
                tools = await discover(server)
                assert len(tools) == 1
                tool = tools[0]
                assert tool.needs_approval
                for _ in range(2):
                    mock_model.call(tool.name, {})
                mock_model.reply("Done.")
                choices = iter([False, True])
                agent = Agent(
                    model="fixture", tools=tools, approval_handler=lambda _: next(choices)
                )
                result = await agent.run("Look up.", environment=box)
                assert json.loads((workspace / "calls").read_text()) == [
                    "lookup",
                    "two words",
                    "on worker",
                    None,
                    str(workspace.resolve()),
                ]
                assert "worker result" in str(mock_model.requests[-1]["input"])
                assert box.token not in result.state.to_json()
            await wait_for_exit(pid)
            async with server:
                with pytest.raises(RuntimeError, match="discovery"):
                    await tool.handler({})
                assert len(await discover(server)) == 1

    asyncio.run(run())


def test_sandbox_stdio_refuses_invalid_credentials_and_cwd(workspace):
    async def run():
        async with local_sandbox(workspace) as box:
            for bad in (replace(box, token="wrong-token"), replace(box, cwd=workspace / "missing")):
                marker = workspace / "launched"
                server = sandbox_stdio_server(
                    bad,
                    command=sys.executable,
                    args=[
                        "-c",
                        "import pathlib,sys;pathlib.Path(sys.argv[1]).touch()",
                        str(marker),
                    ],
                    max_list_pages=1,
                )
                with pytest.raises(RuntimeError, match="executor connection failed") as exc:
                    async with server:
                        pytest.fail("unexpected connection")
                assert bad.token not in str(exc.value)
                assert not marker.exists()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("argument", "reason"),
    [
        ("missing_command", "process launch failed"),
        ("early_exit", "process exited with code 23"),
        ("malformed_startup", "malformed MCP protocol message"),
        ("bad_initialize", "invalid MCP initialization response"),
        ("reject_initialize", "MCP initialization rejected by server"),
        ("stall", "MCP initialization timed out"),
    ],
)
def test_sandbox_stdio_reports_safe_startup_reasons(workspace, argument, reason):
    (workspace / "peer.py").write_text(_PEER)

    async def run():
        async with local_sandbox(workspace) as box:
            command = "private-startup-detail" if argument == "missing_command" else sys.executable
            server = sandbox_stdio_server(
                box,
                command=command,
                args=["-I", "peer.py", argument],
                env={"PRIVATE": "private-startup-detail"},
                client_session_timeout_seconds=0.2 if argument == "stall" else 5,
                max_list_pages=1,
            )
            with pytest.raises(RuntimeError, match=reason) as exc:
                async with server:
                    pytest.fail("unexpected connection")
            assert server.session is None
            assert "private-startup-detail" not in str(exc.value)
            assert box.token not in str(exc.value)
            assert box.url not in str(exc.value)
            assert exc.value.__context__ is None
            assert exc.value.__cause__ is None
            if (workspace / "pid").exists():
                await wait_for_exit(int((workspace / "pid").read_text()))

    asyncio.run(run())


def test_cancelled_sandbox_stdio_handshake_stops_process(workspace):
    (workspace / "peer.py").write_text(_PEER)

    async def run():
        async with local_sandbox(workspace) as box:
            server = server_for(box, "stall")
            task = asyncio.create_task(server.connect())
            try:
                for _ in range(100):
                    if (workspace / "pid").exists():
                        break
                    await asyncio.sleep(0.05)
                pid = int((workspace / "pid").read_text())
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            assert server.session is None
            await wait_for_exit(pid)

    asyncio.run(run())


def test_bad_sandbox_output_closes_both_directions(workspace):
    (workspace / "peer.py").write_text(_PEER)

    async def run():
        async with local_sandbox(workspace) as box:
            async with server_for(box, "malformed") as server:
                for _ in range(2):
                    with pytest.raises(Exception) as exc:
                        await asyncio.wait_for(server.call_tool("lookup", {}), 2)
                    assert not isinstance(exc.value, asyncio.TimeoutError)
                    assert "invalid protocol data" not in str(exc.value)
                assert len((workspace / "calls").read_text().splitlines()) == 1

    asyncio.run(run())
