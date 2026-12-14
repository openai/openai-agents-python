import asyncio
import json
import os
import socket
import subprocess
import sys
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace
from pathlib import Path

import pytest
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

from openai_agents.codex import Agent, ConversationState, RunError, Sandbox, local_sandbox
from openai_agents.codex.sandbox._tunnel import until_first
from openai_agents.codex.testing import mock_responses


def test_sandbox_rejects_unknown_isolation():
    with pytest.raises(ValueError, match="isolation"):
        Sandbox(
            id="box",
            url="wss://executor.example.com",
            cwd="/workspace",
            token="test",
            isolation="unknown",
        )


@asynccontextmanager
async def record_launches(box, *, started=None, sandbox_denied=False):
    """Reject launches unless the isolated worker is collecting actual start replies."""
    launches = []

    async def relay(client):
        async with connect(
            box.url,
            additional_headers={"Authorization": client.request.headers["Authorization"]},
            proxy=None,
        ) as executor:
            starts = set()

            async def requests():
                async for raw in client:
                    request = json.loads(raw)
                    if request.get("method") == "process/start":
                        launches.append(request["params"])
                        if sandbox_denied:
                            # Report a sandbox denial through the executor protocol.
                            # No process runs, even if Core skips the retry prompt.
                            process = {"processId": request["params"]["processId"]}
                            await client.send(json.dumps({"id": request["id"], "result": process}))
                            await client.send(
                                json.dumps(
                                    {
                                        "method": "process/exited",
                                        "params": {
                                            **process,
                                            "seq": 1,
                                            "exitCode": 1,
                                            "sandboxDenied": True,
                                        },
                                    }
                                )
                            )
                            await client.send(
                                json.dumps(
                                    {"method": "process/closed", "params": {**process, "seq": 2}}
                                )
                            )
                            continue
                        if started is not None:
                            starts.add(request["id"])
                            await executor.send(raw)
                            continue
                        await client.send(
                            json.dumps(
                                {
                                    "id": request["id"],
                                    "error": {"code": -32000, "message": "Test launch rejected"},
                                }
                            )
                        )
                    else:
                        await executor.send(raw)

            async def responses():
                async for raw in executor:
                    if started is not None:
                        response = json.loads(raw)
                        if response.get("id") in starts and "result" in response:
                            starts.remove(response["id"])
                            started.append(response["result"])
                    await client.send(raw)

            try:
                await until_first(requests(), responses())
            except ConnectionClosed:
                pass

    async with serve(relay, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        yield replace(box, url=f"ws://127.0.0.1:{port}"), launches


@asynccontextmanager
async def external_session(agent, box, launches, model):
    before = (len(launches), len(model.requests))
    async with AsyncExitStack() as stack:
        try:
            session = await stack.enter_async_context(
                agent.session(environment=replace(box, isolation="external"))
            )
        except RunError as error:
            assert (len(launches), len(model.requests)) == before
            if (
                error.code == "sandbox_unavailable"
                and str(error) == "external sandbox isolation is disallowed by managed requirements"
            ):
                pytest.skip(str(error))
            raise
        yield session


def test_untrusted_command_needs_fresh_approval_to_retry_outside_sandbox(mock_model, workspace):
    approvals = []

    def review(request):
        approvals.append(request)
        return len(approvals) == 1

    async def run():
        agent = Agent(model="offline-test", approval_policy="untrusted", approval_handler=review)
        async with local_sandbox(workspace) as executor:
            async with record_launches(executor, sandbox_denied=True) as (box, launches):
                mock_model.call("exec_command", {"cmd": "touch marker"}, call_id="write")
                mock_model.reply("Done.")
                await agent.run("Create a marker.", environment=box)
                assert len(launches) == 1
                assert launches[0]["sandbox"]["permissions"]["type"] == "managed"

    asyncio.run(asyncio.wait_for(run(), timeout=30))
    assert [r.call_id for r in approvals] == ["write", "write"]
    assert approvals[0].details["approval_id"] != approvals[1].details["approval_id"]
    assert [r.details["sandbox_permissions"] for r in approvals] == [
        "use_default",
        "require_escalated",
    ]
    assert [r.details["effective_sandbox"] for r in approvals] == ["workspace-write", "none"]


def test_external_isolation_comes_from_the_live_binding(mock_model, workspace):
    # The relay preserves native policy decisions while rejecting every process launch.
    async def run():
        agent = Agent(model="offline-test")
        async with local_sandbox(workspace) as executor:
            async with record_launches(executor) as (box, launches):
                mock_model.call("exec_command", {"cmd": "echo recorded"}, call_id="default")
                mock_model.reply("Done.")
                await agent.run("Record the default launch.", environment=box)
                first = len(launches)
                assert first > 0
                assert all(item["sandbox"]["permissions"]["type"] == "managed" for item in launches)

                async with external_session(agent, box, launches, mock_model) as session:
                    mock_model.call("exec_command", {"cmd": "echo recorded"}, call_id="external")
                    mock_model.reply("Done.")
                    external = await session.run("Record an externally isolated launch.")
                second = len(launches)
                assert second > first
                assert all(
                    item["sandbox"] is None or item["sandbox"]["permissions"]["type"] == "external"
                    for item in launches[first:second]
                )

                saved = external.state.to_json()
                mock_model.call("exec_command", {"cmd": "echo recorded"}, call_id="restored")
                mock_model.reply("Done.")
                await agent.run(
                    "Record the restored default launch.",
                    environment=box,
                    state=ConversationState.from_json(saved),
                )
                assert len(launches) > second
                assert all(
                    item["sandbox"]["permissions"]["type"] == "managed"
                    for item in launches[second:]
                )

    asyncio.run(asyncio.wait_for(run(), timeout=30))


def test_external_isolation_keeps_untrusted_command_denial(mock_model, workspace):
    approvals = []

    def deny(request):
        approvals.append((request.kind, request.call_id, request.details["effective_sandbox"]))
        return False

    async def run():
        agent = Agent(model="offline-test", approval_policy="untrusted", approval_handler=deny)
        async with local_sandbox(workspace) as executor:
            async with record_launches(executor) as (box, launches):
                async with external_session(agent, box, launches, mock_model) as session:
                    mock_model.call("exec_command", {"cmd": "mkdir recorded"}, call_id="denied")
                    mock_model.reply("Done.")
                    await session.run("Request a denied command.")
                assert launches == []

    asyncio.run(asyncio.wait_for(run(), timeout=30))
    assert approvals == [("command", "denied", "external")]


async def run_external_command(workspace, model):
    started = []
    model.call("exec_command", {"cmd": 'printf "worker-%s" "$SDK_WORKER_VALUE"'})
    model.reply("Done.")
    os.environ["SDK_WORKER_VALUE"] = "42"
    async with local_sandbox(workspace) as executor:
        del os.environ["SDK_WORKER_VALUE"]
        async with record_launches(executor, started=started) as (box, launches):
            worker = replace(box, isolation="external", inherit_env="all")
            await Agent(model="offline-test").run("Run the command.", environment=worker)
    assert len(launches) == len(started) == 1
    assert started[0]["processId"] == launches[0]["processId"]
    assert started[0]["sandboxType"] == "none"
    output = str(model.requests[1]["input"])
    assert "worker-42" in output
    assert "Process exited with code 0" in output


@pytest.mark.skipif(
    sys.platform != "linux" or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted",
    reason="This test needs a disposable GitHub-hosted Linux worker.",
)
def test_external_command_runs_without_bubblewrap(workspace):
    # The disposable VM supplies the filesystem boundary. Isolate its network as well.
    subprocess.run(
        ["unshare", "--map-root-user", "--net", sys.executable, "-I", __file__, str(workspace)],
        check=True,
        timeout=60,
    )


if __name__ == "__main__":
    assert os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
    assert {name for _, name in socket.if_nameindex()} == {"lo"}
    subprocess.run(["ip", "link", "set", "lo", "up"], check=True)
    directory = Path(sys.argv[1])
    with mock_responses(directory.parent) as model:
        asyncio.run(asyncio.wait_for(run_external_command(directory, model), timeout=30))
