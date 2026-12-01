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
from agents.models._codex_session.errors import RunError
from agents.models._codex_session.hooks import Hook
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


def test_engine_notification_workers_at_interpreter_exit(native_runtime, tmp_path):
    import subprocess
    import sys

    result = tmp_path / "workers"
    subprocess.run(
        [
            sys.executable,
            "-c",
            "from tests.models.codex_reference.test_engine_lifetime import _observe_shutdown; "
            "_observe_shutdown()",
            str(result),
        ],
        cwd=Path(__file__).resolve().parents[3],
        check=True,
        timeout=30,
    )
    assert result.read_text() == ""


def _observe_shutdown():
    import atexit
    import sys
    import threading

    # Python joins its executors before running application exit handlers. Observe
    # both deliveries without delaying a worker or joining it on the caller's behalf.
    result = Path(sys.argv[1])
    # Python cannot confirm termination of threads created outside threading.
    senders: set[tuple[str, threading.Thread]] = set()

    @atexit.register
    def record():
        result.write_text(",".join(sorted(phase for phase, thread in senders if thread.is_alive())))

    async def run():
        loop = asyncio.get_running_loop()
        owner = threading.get_ident()
        notify = loop.call_soon_threadsafe
        phase = "handshake"

        def observe(callback, *args, **kwargs):
            if phase and threading.get_ident() != owner:
                senders.add((phase, threading.current_thread()))
            return notify(callback, *args, **kwargs)

        with patch.object(loop, "call_soon_threadsafe", observe):
            async with Engine():
                phase = "close"
            phase = ""

    asyncio.run(run())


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


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "posix", reason="The end hook uses a POSIX shell.")
async def test_cancel_during_session_end_keeps_store_locked(mock_model, workspace):
    store = InMemorySessionStorage()
    options = {"store": store, "conversation_id": "key", "workspace": workspace}
    plain = Agent(model="fixture")
    mock_model.reply("saved")
    saved = await plain.run("first", **options)
    entered = workspace / "entered"
    release = workspace / "release"
    finished = workspace / "finished"
    hook = Hook(
        event="SessionEnd",
        command="touch entered; while [ ! -f release ]; do sleep 0.02; done; touch finished",
        timeout=15,
    )
    mock_model.reply("discarded")
    task = asyncio.create_task(Agent(model="fixture", hooks=[hook]).run("second", **options))

    async def wait_for_hook():
        while not entered.exists():
            await asyncio.sleep(0.01)

    try:
        await asyncio.wait_for(wait_for_hook(), 10)
        for reason in ("first cancellation", "second cancellation"):
            task.cancel(reason)
            await asyncio.sleep(0)
            with pytest.raises(RunError) as busy:
                async with store.lock("key"):
                    pytest.fail("A second owner entered before the end hook finished")
            assert busy.value.code == "conversation_busy"
            assert not task.done()
    finally:
        release.touch()
        assert task in (await asyncio.wait({task}, timeout=10))[0]
    with pytest.raises(asyncio.CancelledError, match="first cancellation"):
        await task
    assert finished.exists()
    async with store.lock("key") as record:
        assert record.state == saved.state
    mock_model.reply("replacement")
    result = await plain.run("retry", **options)
    assert result.final_output == "replacement"
    assert result.state.thread_id == saved.state.thread_id


@pytest.mark.asyncio
async def test_second_cancel_during_callback_cleanup_still_closes_engine(mock_model):
    started = asyncio.Event()
    cleaning = asyncio.Event()
    release = asyncio.Event()

    @function_tool
    async def hold() -> str:
        started.set()
        try:
            await asyncio.Future()
        finally:
            cleaning.set()
            await release.wait()
        return "unused"

    store = InMemorySessionStorage()
    scratch = Path(os.environ["TMPDIR"])
    before = set(scratch.iterdir())
    mock_model.call("hold", {})
    async with local_engine() as runtime:
        task = asyncio.create_task(
            runtime.run(
                Agent(model="fixture", tools=[hold]),
                "wait",
                store=store,
                conversation_id="key",
                environment=None,
            )
        )
        try:
            await asyncio.wait_for(started.wait(), 10)
            task.cancel()
            await asyncio.wait_for(cleaning.wait(), 10)
            assert set(scratch.iterdir()) - before
            task.cancel()
            await asyncio.sleep(0)
            release.set()
            assert task in (await asyncio.wait({task}, timeout=10))[0]
            with pytest.raises(asyncio.CancelledError):
                await task
            # The caller still owns the Engine context. Cancellation itself must join Core.
            assert set(scratch.iterdir()) == before
            async with store.lock("key") as record:
                assert record.state is None
        finally:
            release.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
