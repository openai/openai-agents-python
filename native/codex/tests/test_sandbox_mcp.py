from __future__ import annotations

import asyncio
import json
import os
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

from openai_agents.codex import Agent, local_sandbox
from openai_agents.codex.extensions.mcp import (
    SandboxMCPStartupError,
    mcp_tools,
    sandbox_stdio_server,
)
from openai_agents.codex.sandbox._tunnel import until_first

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
if sys.argv[1] == "large_stderr":
    sys.stderr.buffer.write(b"x" * 20000 + b"\xfffinal-diagnostic\n")
    sys.stderr.buffer.flush()
    sys.exit(24)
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
        if sys.argv[1] == "late_reply":
            import subprocess
            result = {"content": [{"type": "text", "text": "late reply"}]}
            response = json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result})
            child = subprocess.Popen([
                sys.executable, "-I", "-c",
                "import socket,sys; "
                "gate=socket.create_connection(('127.0.0.1', int(sys.argv[1])), timeout=5); "
                "assert gate.recv(1) == b'x'; print(sys.argv[2], flush=True)",
                os.environ["REPLY_GATE_PORT"], response,
            ], stdin=subprocess.DEVNULL)
            Path("child_pid").write_text(str(child.pid))
            sys.exit(0)
        if sys.argv[1] == "malformed":
            print("invalid protocol data", flush=True)
            continue
        result = {"content": [{"type": "text", "text": "worker result"}]}
        if sys.argv[1] == "structured":
            result.update(structuredContent={"count": 3}, isError=True,
                          _meta={"private": "hidden-transport-data"})
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
"""


def server_for(box, argument="two words", *, startup_stderr=False):
    return sandbox_stdio_server(
        box,
        command=sys.executable,
        args=["-I", "peer.py", argument],
        env={"EXPLICIT": "on worker"},
        max_list_pages=2,
        startup_stderr=startup_stderr,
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
    (workspace / "peer.py").write_text(_PEER)

    async def run():
        async with local_sandbox(workspace) as box:
            for bad, reason in (
                (replace(box, token="wrong-token"), "executor connection failed"),
                (
                    replace(box, cwd=workspace / "private-missing-cwd"),
                    "working directory unavailable",
                ),
                (replace(box, cwd=workspace / "peer.py"), "working directory unavailable"),
            ):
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
                with pytest.raises(RuntimeError, match=reason) as exc:
                    async with server:
                        pytest.fail("unexpected connection")
                assert bad.token not in str(exc.value)
                assert str(workspace) not in str(exc.value)
                assert "private-missing-cwd" not in str(exc.value)
                assert exc.value.__context__ is None
                assert exc.value.__cause__ is None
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
            assert isinstance(exc.value, SandboxMCPStartupError)
            assert exc.value.stderr_tail == b""
            assert "private-startup-detail" not in str(exc.value)
            assert box.token not in str(exc.value)
            assert box.url not in str(exc.value)
            assert exc.value.__context__ is None
            assert exc.value.__cause__ is None
            if (workspace / "pid").exists():
                await wait_for_exit(int((workspace / "pid").read_text()))

    asyncio.run(run())


@pytest.mark.parametrize("startup_stderr", [False, True])
def test_cancelled_sandbox_stdio_handshake_stops_process(workspace, startup_stderr):
    (workspace / "peer.py").write_text(_PEER)

    async def run():
        async with local_sandbox(workspace) as box:
            server = server_for(box, "stall", startup_stderr=startup_stderr)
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


def test_sandbox_stdio_delivers_reply_after_launcher_exit(workspace):
    (workspace / "peer.py").write_text(_PEER)

    async def run():
        gate = asyncio.get_running_loop().create_future()

        def accept_gate(_reader, writer):
            gate.set_result(writer)

        async with local_sandbox(workspace) as box:

            async def relay(client):
                async with connect(
                    box.url,
                    additional_headers={"Authorization": client.request.headers["Authorization"]},
                    proxy=None,
                ) as executor:

                    async def requests():
                        async for raw in client:
                            await executor.send(raw)

                    async def responses():
                        async for raw in executor:
                            await client.send(raw)
                            if json.loads(raw).get("method") == "process/exited":
                                # The executor has sent Exited before the descendant can reply.
                                writer = await gate
                                writer.write(b"x")
                                await writer.drain()
                                writer.close()
                                await writer.wait_closed()

                    try:
                        await until_first(requests(), responses())
                    except ConnectionClosed:
                        pass

            async with (
                await asyncio.start_server(accept_gate, "127.0.0.1", 0) as gate_server,
                serve(relay, "127.0.0.1", 0) as proxy,
            ):
                port = proxy.sockets[0].getsockname()[1]
                async with sandbox_stdio_server(
                    replace(box, url=f"ws://127.0.0.1:{port}"),
                    command=sys.executable,
                    args=["-I", "peer.py", "late_reply"],
                    env={"REPLY_GATE_PORT": str(gate_server.sockets[0].getsockname()[1])},
                    max_list_pages=1,
                    client_session_timeout_seconds=5,
                ) as server:
                    await server.list_tools()
                    result = await server.call_tool("lookup", {})
                    assert result.content[0].text == "late reply"
                assert len((workspace / "calls").read_text().splitlines()) == 1
                await wait_for_exit(int((workspace / "pid").read_text()))
                await wait_for_exit(int((workspace / "child_pid").read_text()))

    asyncio.run(asyncio.wait_for(run(), 15))


@pytest.mark.parametrize(
    "argument", ["early_exit", "bad_initialize", "reject_initialize", "stall", "large_stderr"]
)
def test_sandbox_stdio_opt_in_startup_stderr(workspace, caplog, capsys, argument):
    (workspace / "peer.py").write_text(_PEER)

    async def run():
        async with local_sandbox(workspace) as box:
            server = sandbox_stdio_server(
                box,
                command=sys.executable,
                args=["-I", "peer.py", argument],
                max_list_pages=1,
                startup_stderr=True,
                client_session_timeout_seconds=0.2 if argument == "stall" else 5,
            )
            with pytest.raises(SandboxMCPStartupError) as exc:
                async with server:
                    pytest.fail("unexpected connection")
            if argument == "large_stderr":
                assert exc.value.stderr_tail == (b"x" * 20000 + b"\xfffinal-diagnostic\n")[-8192:]
            elif argument == "early_exit":
                assert exc.value.stderr_tail == b"diagnostic only\nprivate-startup-detail\n"
            else:
                assert exc.value.stderr_tail == b"diagnostic only\n"
            assert "private-startup-detail" not in str(exc.value)
            assert exc.value.__context__ is None
            assert exc.value.__cause__ is None
            assert "private-startup-detail" not in caplog.text
            captured = capsys.readouterr()
            assert "private-startup-detail" not in captured.out + captured.err
            await wait_for_exit(int((workspace / "pid").read_text()))

    asyncio.run(run())


def test_sandbox_stdio_does_not_reuse_diagnostics_on_reconnect(workspace):
    peer = workspace / "peer.py"
    peer.write_text(_PEER)

    async def run():
        async with local_sandbox(workspace) as box:
            with pytest.raises(TypeError, match="startup_stderr"):
                server_for(box, startup_stderr="false")  # type: ignore[arg-type]
            server = server_for(box, "malformed", startup_stderr=True)
            async with server:
                with pytest.raises(Exception) as exc:
                    await asyncio.wait_for(server.call_tool("lookup", {}), 2)
                assert not isinstance(exc.value, (asyncio.TimeoutError, SandboxMCPStartupError))
            peer.write_text("raise SystemExit(25)")
            with pytest.raises(SandboxMCPStartupError) as failure:
                async with server:
                    pytest.fail("unexpected connection")
            assert failure.value.stderr_tail == b""

    asyncio.run(run())
