import asyncio
import multiprocessing
import os
import shutil
import subprocess
from concurrent.futures import ProcessPoolExecutor
from contextlib import aclosing
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from agents.models._codex_session.agent import Agent
from agents.models._codex_session.engine import Engine
from agents.models._codex_session.errors import RunError
from agents.models._codex_session.events import ItemCompleted
from agents.models._codex_session.result import ConversationState, RunResult
from agents.models._codex_session.tool import function_tool
from tests.fixtures.codex_session._model import DIRECT_MODEL

pytest.importorskip("psycopg", exc_type=ImportError)
from agents.models._codex_session.postgres import PostgresConversationStore


@pytest.fixture(scope="module")
def postgres():
    """Start a private database reachable only through a temporary Unix socket."""
    pg_config = shutil.which("pg_config")
    if not pg_config or os.name != "posix" or os.geteuid() == 0:
        pytest.skip("Local Postgres tests need pg_config and a non-root Unix user")
    bindir = Path(subprocess.check_output([pg_config, "--bindir"], text=True).strip())
    if not (bindir / "initdb").is_file():
        pytest.skip("Install the Postgres server to run the store tests")

    with TemporaryDirectory(dir="/tmp") as root:
        data = Path(root) / "data"
        subprocess.run(
            [
                bindir / "initdb",
                "-D",
                data,
                "-A",
                "trust",
                "-U",
                "sdk",
                "--no-locale",
                "-E",
                "UTF8",
            ],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        ctl = [bindir / "pg_ctl", "-D", data, "-w"]
        options = f"-c listen_addresses='' -k {root}"
        subprocess.run([*ctl, "start", "-l", Path(root) / "log", "-o", options], check=True)
        try:
            yield f"host={root} dbname=postgres user=sdk"
        finally:
            subprocess.run([*ctl, "stop", "-m", "immediate"], check=True)


def test_lock_covers_creation_and_failed_updates(postgres):
    first = PostgresConversationStore(postgres)
    second = PostgresConversationStore(postgres)
    saved = ConversationState(version=1, thread_id="thread", items=["hello\x00world"])

    async def exercise():
        await asyncio.gather(first.initialize(), second.initialize())
        async with first.lock("order") as current:
            assert current.state is None
            current.state = saved
            with pytest.raises(RunError) as busy:
                async with second.lock("order"):
                    pytest.fail("Second worker acquired a new ID during its first turn")
            assert busy.value.code == "conversation_busy"
            async with second.lock("another order") as independent:
                assert independent.state is None

        async def failed_update():
            async with second.lock("order") as current:
                assert current.state is not None and current.state == saved
                current.state["items"].append("discard me")
                raise RuntimeError("failed turn")

        with pytest.raises(RuntimeError, match="failed turn"):
            await failed_update()

        async with first.lock("order") as current:
            assert current.state == saved

    asyncio.run(asyncio.wait_for(exercise(), timeout=10))


def _worker_turn(postgres, workspace, key, text):
    async def run():
        store = PostgresConversationStore(postgres)
        async with Engine() as engine:
            try:
                result = await engine.run(
                    Agent(model=DIRECT_MODEL),
                    text,
                    workspace=workspace,
                    store=store,
                    conversation_id=key,
                )
            except RunError as error:
                if error.code == "conversation_busy":
                    return error.code
                raise
            return result.state.thread_id

    return asyncio.run(run())


def test_workers_share_a_conversation_one_turn_at_a_time(postgres, mock_model, workspace):
    mock_model.reply("Café Luna.")
    mock_model.reply("Separate answer.")
    mock_model.reply("Thursday.")
    mock_model.reply("Booked.")

    async def chat(pool):
        async def other_worker(key, text):
            return await asyncio.get_running_loop().run_in_executor(
                pool, _worker_turn, postgres, workspace, key, text
            )

        agent = Agent(model=DIRECT_MODEL)
        store = PostgresConversationStore(postgres)
        await store.initialize()
        stream = agent.stream(
            "Pick a café.", store=store, conversation_id="booking", workspace=workspace
        )
        async with aclosing(stream):
            async for event in stream:
                if isinstance(event, ItemCompleted):
                    break
            assert await other_worker("booking", "Competing turn") == "conversation_busy"
            independent = await other_worker("separate", "A separate question.")
            async for event in stream:
                if isinstance(event, RunResult):
                    thread = event.state.thread_id
                    assert thread != independent
                    # The other worker can take over while we're paused at the final yield.
                    assert await other_worker("booking", "Pick a day.") == thread
                    break
            else:
                pytest.fail("Stream ended without a result")
        last = await agent.run(
            "Book it.", workspace=workspace, store=store, conversation_id="booking"
        )
        assert last.state.thread_id == thread

    with ProcessPoolExecutor(
        max_workers=1, mp_context=multiprocessing.get_context("spawn")
    ) as pool:
        asyncio.run(asyncio.wait_for(chat(pool), timeout=30))
    inputs = [str(r["input"]) for r in mock_model.requests]
    assert len(inputs) == 4
    assert "Competing turn" not in str(inputs)
    assert "Café Luna." not in inputs[1]
    assert "Café Luna." in inputs[2]
    assert "Café Luna." in inputs[3] and "Thursday." in inputs[3]
    assert "Separate answer." not in inputs[3]


def test_cancelled_turn_releases_key_at_previous_snapshot(postgres, mock_model, workspace):
    mock_model.reply("Saved.")
    mock_model.call("wait", {})
    mock_model.reply("Resumed.")

    async def chat():
        started = asyncio.Event()

        @function_tool
        async def wait() -> str:
            started.set()
            await asyncio.Future()
            return "Done"

        agent = Agent(model=DIRECT_MODEL, tools=[wait])
        store = PostgresConversationStore(postgres)
        await store.initialize()

        async def turn(text):
            return await agent.run(text, workspace=workspace, store=store, conversation_id="cancel")

        first = await turn("Keep this.")
        task = asyncio.create_task(turn("Discard this."))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        last = await turn("Continue.")
        assert last.state.thread_id == first.state.thread_id

    asyncio.run(asyncio.wait_for(chat(), timeout=20))
    history = str(mock_model.requests[-1]["input"])
    assert "Keep this." in history and "Saved." in history
    assert "Discard this." not in history
