import asyncio
import json
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace

import pytest
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

from openai_agents.codex import Agent, ConversationState, RunError, Sandbox, local_sandbox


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
async def record_launches(box):
    """Observe native launch specifications without executing any requested process."""
    launches = []

    async def relay(client):
        async with connect(
            box.url, additional_headers={"Authorization": f"Bearer {box.token}"}, proxy=None
        ) as executor:

            async def requests():
                async for raw in client:
                    request = json.loads(raw)
                    if request.get("method") == "process/start":
                        launches.append(request["params"])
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
                    await client.send(raw)

            tasks = [asyncio.create_task(requests()), asyncio.create_task(responses())]
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            except ConnectionClosed:
                pass
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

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
        approvals.append((request.kind, request.call_id))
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
    assert approvals == [("command", "denied")]
