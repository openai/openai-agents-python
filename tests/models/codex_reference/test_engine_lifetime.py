"""Exercise the embedded engine's ownership of startup, configuration and scratch."""

import asyncio
import os
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch

import pytest

from agents.models._codex_sandbox import Sandbox
from agents.models._codex_session import engine
from agents.models._codex_session.agent import Agent
from agents.models._codex_session.engine import Engine
from agents.models._codex_session.store import InMemorySessionStorage
from agents.models._codex_session.testing import mock_responses
from agents.models._codex_session.tool import function_tool


@asynccontextmanager
async def local_engine():
    # Windows checks TMP and TEMP before TMPDIR when choosing the native scratch root.
    root = os.environ["TMPDIR"]
    with patch.dict(os.environ, TMP=root, TEMP=root):
        async with Engine() as runtime:
            yield runtime


@pytest.mark.asyncio
async def test_cancel_open_during_executor_handshake(mock_model):
    # A real socket holds the upgrade until cancellation closes the native connection.
    connected = asyncio.Event()
    disconnected = asyncio.Event()
    peers = set()

    async def hold(reader, writer):
        peers.add(writer)
        try:
            await reader.readuntil(b"\r\n\r\n")
            connected.set()
            await reader.read()
        finally:
            writer.close()
            peers.discard(writer)
            disconnected.set()

    server = await asyncio.start_server(hold, "127.0.0.1", 0)
    scratch = Path(os.environ["TMPDIR"])
    before = set(scratch.iterdir())
    async with server, local_engine() as runtime:
        port = server.sockets[0].getsockname()[1]
        sandbox = Sandbox(id="held", url=f"ws://127.0.0.1:{port}", cwd="/work", token="fixture")
        task = asyncio.create_task(runtime.run(Agent(model="fixture"), "wait", sandbox=sandbox))
        try:
            await asyncio.wait_for(connected.wait(), 10)
            assert set(scratch.iterdir()) - before
            task.cancel()
            assert task in (await asyncio.wait([task], timeout=10))[0]
            with pytest.raises(asyncio.CancelledError):
                await task
            await asyncio.wait_for(disconnected.wait(), 10)
            assert set(scratch.iterdir()) == before
            assert not mock_model.requests
        finally:
            for peer in peers:
                peer.close()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_cancel_after_native_open_before_python_adopts_reply(mock_model, monkeypatch):
    # Hold only delivery of a real open reply. The native thread already exists.
    opened = asyncio.Event()
    receive = engine._receive

    async def hold_open(transport):
        reply = await receive(transport)
        if "thread_id" in (reply.get("result") or {}):
            opened.set()
            await asyncio.Future()
        return reply

    scratch = Path(os.environ["TMPDIR"])
    before = set(scratch.iterdir())
    store = InMemorySessionStorage()
    agent = Agent(model="fixture")
    async with local_engine() as runtime:
        with monkeypatch.context() as scoped:
            scoped.setattr(engine, "_receive", hold_open)
            task = asyncio.create_task(
                runtime.run(agent, "cancel", store=store, conversation_id="key")
            )
            try:
                await asyncio.wait_for(opened.wait(), 10)
                assert set(scratch.iterdir()) - before
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 10)
                assert set(scratch.iterdir()) == before
                assert not mock_model.requests
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    async with store.lock("key") as saved:
        assert saved.state is None
    mock_model.reply("reopened")
    async with local_engine() as fresh:
        result = await fresh.run(agent, "retry", store=store, conversation_id="key")
        assert result.final_output == "reopened"
    assert len(mock_model.requests) == 1


@pytest.mark.asyncio
async def test_engines_keep_their_own_scratch_and_model_endpoint(tmp_path, native_runtime):
    # Start each real engine under its own environment, then open both after the second is active.
    entered = [asyncio.Event(), asyncio.Event()]
    release = [asyncio.Event(), asyncio.Event()]

    @function_tool
    async def hold(index: int) -> str:
        entered[index].set()
        await release[index].wait()
        return "released"

    agent = Agent(model="fixture", tools=[hold])
    with mock_responses(tmp_path / "first") as first:
        first.call("hold", {"index": 0})
        first.reply("first")
        first_root = Path(os.environ["TMPDIR"])
        async with local_engine() as one:
            with mock_responses(tmp_path / "second") as second:
                second.call("hold", {"index": 1})
                second.reply("second")
                second_root = Path(os.environ["TMPDIR"])
                async with local_engine() as two:
                    tasks = [
                        asyncio.create_task(runtime.run(agent, "hold", environment=None))
                        for runtime in (one, two)
                    ]
                    try:
                        await asyncio.wait_for(asyncio.gather(*(e.wait() for e in entered)), 15)
                        assert any(first_root.iterdir()) and any(second_root.iterdir())
                        release[0].set()
                        assert (await asyncio.wait_for(tasks[0], 10)).final_output == "first"
                        assert not any(first_root.iterdir())
                        assert any(second_root.iterdir())
                        release[1].set()
                        assert (await asyncio.wait_for(tasks[1], 10)).final_output == "second"
                        assert not any(second_root.iterdir())
                    finally:
                        for event in release:
                            event.set()
                        for task in tasks:
                            task.cancel()
                        await asyncio.gather(*tasks, return_exceptions=True)
                assert len(first.requests) == len(second.requests) == 2
