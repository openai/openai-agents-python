"""Real process death tests cover the gap between external effects and SQLite saves."""

import asyncio
import json
import os
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

import openai_agents
from openai_agents.codex import Agent, RunError, SQLiteSessionStorage, function_tool

# Workers must load the same SDK as the parent, including in an installed-wheel test.
_SDK_PATH = str(Path(openai_agents.__file__).resolve().parents[1])

_WORKER = r"""
import asyncio, os, sys
from pathlib import Path
from openai_agents.codex import Agent, RunHooks, SQLiteSessionStorage, function_tool
root, phase, mode = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
kind = sys.argv[4] if len(sys.argv) > 4 else "function"
@function_tool
def write(value: int) -> str:
    with (root / "effects").open("a") as file:
        file.write(str(value) + "\n")
        file.flush()
        os.fsync(file.fileno())
    if phase == "unknown":
        os._exit(71)
    return "receipt 42"
class Crash(RunHooks):
    async def on_tool_end(self, *_args):
        os._exit(72)
async def run_session(tools):
    storage = SQLiteSessionStorage(root / "sessions.db", checkpoint_during_turn=True)
    agent = Agent(model="test", tools=tools, tool_mode="direct", subagents=False)
    async with agent.session(storage=storage, hooks=Crash()) as session:
        (root / "session_id").write_text(session.id)
        if mode == "run":
            await session.run("Write 42 exactly once.")
        else:
            async with session.stream("Write 42 exactly once.") as events:
                await events.get_final_result()
async def main():
    if kind == "function":
        await run_session([write])
    else:
        from openai_agents.classic.mcp import MCPServerStdio
        from openai_agents.codex.extensions.mcp import mcp_tools
        async with MCPServerStdio(
            {"command": sys.executable, "args": [str(root / "server.py"), str(root)]},
            max_list_pages=2, max_retry_attempts=0,
        ) as server:
            def after_effect(payload):
                if phase == "unknown":
                    os._exit(71)
                return "receipt 42"
            tools = await mcp_tools(
                server, server_name="local", allowed_tools={"write"},
                max_output_chars=500, output_transform=after_effect,
            )
            await run_session(tools)
asyncio.run(main())
"""


@pytest.mark.parametrize("mode", ["run", "stream"])
@pytest.mark.parametrize("phase", ["unknown", "completed"])
@pytest.mark.parametrize("kind", ["function", "mcp"])
def test_process_death_preserves_effects_and_requires_reconciliation(
    mock_model, tmp_path, mode, phase, kind
):
    name = "write" if kind == "function" else "mcp_5_local_write"
    if kind == "mcp":
        from openai_agents.classic.mcp._compat import MCP_V2

        (tmp_path / "server.py").write_text(
            (
                "from mcp.server.mcpserver import MCPServer as FastMCP\n"
                if MCP_V2
                else "from mcp.server.fastmcp import FastMCP\n"
            )
            + "from pathlib import Path\nimport os, sys\nserver = FastMCP('receipts')\n"
            + "@server.tool()\ndef write(value: int) -> str:\n"
            + "    with (Path(sys.argv[1]) / 'effects').open('a') as file:\n"
            + "        file.write(str(value) + '\\n')\n"
            + "        file.flush()\n        os.fsync(file.fileno())\n"
            + "    return 'receipt 42'\nserver.run(transport='stdio')\n"
        )
    mock_model.call(name, {"value": 42}, call_id="write-42")
    mock_model.reply("Saved receipt recovered.")
    worker = tmp_path / "worker.py"
    worker.write_text(_WORKER)
    child = subprocess.run(
        [sys.executable, str(worker), str(tmp_path), phase, mode, kind],
        env={**os.environ, "PYTHONPATH": _SDK_PATH},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert child.returncode == (71 if phase == "unknown" else 72), child.stderr
    assert (tmp_path / "effects").read_text() == "42\n"
    session_id = (tmp_path / "session_id").read_text()
    # Omit the opt-in on restart: unresolved effects must still block all model work.
    storage = SQLiteSessionStorage(tmp_path / "sessions.db")

    @function_tool
    def write(value: int) -> str:
        raise AssertionError(f"A recorded call must never be replayed: {value}")

    from dataclasses import replace

    agent = Agent(
        model="test", tools=[replace(write, name=name)], tool_mode="direct", subagents=False
    )

    async def run():
        async with storage.lock(session_id) as record:
            checkpoint = record.state
            assert checkpoint is not None
            assert "Write 42 exactly once." in checkpoint.to_json()
            recovery = checkpoint["sdk_recovery"]
            assert recovery["calls"]["write-42"]["arguments"] == {"value": 42}
        if phase == "unknown":
            with pytest.raises(RunError) as blocked:
                await agent.run("Continue.", storage=storage, session_id=session_id)
            assert blocked.value.code == "tool_outcome_unknown"
            assert len(mock_model.requests) == 1
            with pytest.raises(RunError) as stale:
                await storage.resolve_tool(session_id, "old-turn", "write-42", output="receipt 42")
            assert stale.value.code == "tool_reconciliation_stale"
            await storage.resolve_tool(
                session_id, recovery["turn_id"], "write-42", output="receipt 42"
            )
            with pytest.raises(RunError):
                await storage.resolve_tool(
                    session_id, recovery["turn_id"], "write-42", output="receipt 42"
                )
        options = {"storage": storage, "session_id": session_id}
        if mode == "run":
            return await agent.run("Use the saved receipt.", **options)
        async with agent.stream("Use the saved receipt.", **options) as events:
            return await events.get_final_result()

    result = asyncio.run(run())
    assert result.final_output == "Saved receipt recovered."
    assert (tmp_path / "effects").read_text() == "42\n"
    assert "sdk_recovery" not in result.state
    inputs = mock_model.requests[-1]["input"]
    outputs = [item for item in inputs if item["type"] == "function_call_output"]
    assert len(outputs) == 1
    assert outputs[0]["call_id"] == "write-42"
    assert "receipt 42" in json.dumps(outputs[0])


@pytest.mark.parametrize("mode", ["run", "stream"])
def test_checkpoint_serializes_transformed_date_without_changing_the_call(
    mock_model, tmp_path, mode
):
    seen = []
    storage = SQLiteSessionStorage(tmp_path / "sessions.db", checkpoint_during_turn=True)
    mock_model.call("reserve", {"day": "2030-07-01"}, call_id="reserve")
    mock_model.reply("Reserved.")
    mock_model.reply("Continued.")

    async def run():
        @function_tool(
            input_transform=lambda args: {
                "day": date.fromisoformat(args["day"]) + timedelta(days=1)
            }
        )
        def reserve(day: date) -> str:
            checkpoint = session.snapshot()
            assert checkpoint is not None
            seen.append((day, checkpoint["sdk_recovery"]["calls"]["reserve"]["arguments"]))
            return "Saved reservation"

        agent = Agent(model="test", tool_mode="direct", subagents=False, tools=[reserve])
        async with agent.session(storage=storage) as session:
            session_id = session.id
            if mode == "run":
                await session.run("Reserve.")
            else:
                await session.stream("Reserve.").get_final_result()
        async with agent.session(storage=storage, session_id=session_id) as reopened:
            if mode == "run":
                return await reopened.run("Continue.")
            return await reopened.stream("Continue.").get_final_result()

    assert asyncio.run(run()).output_text == "Continued."
    assert seen == [(date(2030, 7, 2), {"day": "2030-07-02"})]
    outputs = [i for i in mock_model.requests[-1]["input"] if i["type"] == "function_call_output"]
    assert len(outputs) == 1 and outputs[0]["call_id"] == "reserve"
    assert "Saved reservation" in str(outputs[0]["output"])


@pytest.mark.parametrize("option", ["code_mode", "children", "executor", "handoff", "guardian"])
def test_checkpoint_modes_reject_before_provider_work(mock_model, tmp_path, option):
    agent = Agent(model="test", tool_mode="direct", subagents=False)
    options = {}
    if option == "code_mode":
        agent.tool_mode = None
    elif option == "children":
        agent.subagents = True
    elif option == "executor":
        options["workspace"] = tmp_path
    elif option == "handoff":
        agent.handoffs = [Agent(name="Next", model="test")]
    elif option == "guardian":
        agent.guardian = True
    storage = SQLiteSessionStorage(tmp_path / "sessions.db", checkpoint_during_turn=True)
    with pytest.raises(RunError) as err:
        asyncio.run(agent.run("Do work.", storage=storage, **options))
    assert err.value.code == "unsupported_checkpoint_mode"
    assert not mock_model.requests


@pytest.mark.parametrize("mode", ["run", "stream"])
def test_progress_omits_unchecked_answers_and_raw_tool_results(mock_model, tmp_path, mode):
    from openai_agents.codex import RunHooks, Session

    private_answer = "Unchecked assistant text."
    private_result = "Unfiltered tool value."
    mock_model.respond(
        {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": private_answer}],
        },
        {"type": "function_call", "name": "write", "call_id": "write", "arguments": "{}"},
    )
    inspected = []
    storage = SQLiteSessionStorage(tmp_path / "sessions.db", checkpoint_during_turn=True)

    @function_tool(output_transform=lambda _: "Checked receipt.")
    def write() -> str:
        return private_result

    class Stop(RunHooks):
        async def on_tool_end(self, _context, _agent, _call, output):
            # Read the real committed row while the session retains its ownership lock.
            import sqlite3

            with sqlite3.connect(tmp_path / "sessions.db") as db:
                saved = db.execute("SELECT snapshot FROM agents_codex_conversations").fetchone()[0]
            assert private_answer not in saved
            assert private_result not in saved
            assert output == "Checked receipt."
            inspected.append(saved)
            assert session is not None
            await session.interrupt()

    async def run():
        nonlocal session
        async with Agent(model="test", tools=[write], tool_mode="direct", subagents=False).session(
            storage=storage, hooks=Stop(), output_guardrail=lambda _: False
        ) as session:
            with pytest.raises(RunError) as stopped:
                if mode == "run":
                    await session.run("Write.")
                else:
                    async with session.stream("Write.") as events:
                        await events.get_final_result()
            assert stopped.value.code == "turn_aborted"

    session: Session | None = None
    asyncio.run(run())
    assert len(inspected) == 1


@pytest.mark.parametrize("boundary", ["dispatch", "result"])
def test_checkpoint_save_failure_never_retries_a_handler(
    mock_model, tmp_path, monkeypatch, boundary
):
    effects = []
    storage = SQLiteSessionStorage(tmp_path / "sessions.db", checkpoint_during_turn=True)
    save = storage._save

    def fail(key, state):
        recovery = state.get("sdk_recovery")
        calls = recovery["calls"] if recovery else {}
        if calls and (boundary == "dispatch" or "output" in calls.get("write", {})):
            raise OSError("Storage unavailable")
        save(key, state)

    monkeypatch.setattr(storage, "_save", fail)

    @function_tool
    def write() -> str:
        effects.append("write")
        return "Checked receipt."

    mock_model.call("write", {}, call_id="write")
    agent = Agent(model="test", tools=[write], tool_mode="direct", subagents=False)

    async def run():
        async with agent.session(storage=storage) as session:
            with pytest.raises(OSError):
                await session.run("Write.")
            return session.id

    session_id = asyncio.run(run())
    assert effects == (["write"] if boundary == "result" else [])
    if boundary == "result":
        with pytest.raises(RunError) as blocked:
            asyncio.run(agent.run("Continue.", storage=storage, session_id=session_id))
        assert blocked.value.code == "tool_outcome_unknown"
    assert len(mock_model.requests) == 1


def test_input_rejection_never_checkpoints_the_prompt(mock_model, tmp_path):
    import sqlite3

    path = tmp_path / "sessions.db"
    storage = SQLiteSessionStorage(path, checkpoint_during_turn=True)
    agent = Agent(model="test", tool_mode="direct", subagents=False)
    with pytest.raises(RunError) as rejected:
        asyncio.run(
            agent.run("Rejected private prompt.", storage=storage, input_guardrail=lambda _: False)
        )
    assert rejected.value.code == "input_rejected"
    with sqlite3.connect(path) as db:
        states = db.execute("SELECT snapshot FROM agents_codex_conversations").fetchall()
    assert all("Rejected private prompt." not in row[0] for row in states)
    assert not mock_model.requests


def test_checkpoint_storage_cannot_silently_bypass_a_storage_filter(tmp_path):
    from openai_agents.codex.extensions.store_filter import FilteredConversationStore

    async def redact(state):
        return state

    storage = SQLiteSessionStorage(tmp_path / "sessions.db", checkpoint_during_turn=True)
    with pytest.raises(ValueError, match="does not support checkpoints"):
        FilteredConversationStore(storage, transform=redact)


@pytest.mark.parametrize("boundary", ["dispatch", "result"])
def test_cancelled_durable_save_preserves_the_committed_outcome(
    mock_model, tmp_path, monkeypatch, boundary
):
    from threading import Event

    entered, release = Event(), Event()
    effects = []
    storage = SQLiteSessionStorage(tmp_path / "sessions.db", checkpoint_during_turn=True)
    save = storage._save

    def hold(key, state):
        save(key, state)
        recovery = state.get("sdk_recovery")
        calls = recovery["calls"] if recovery else {}
        if calls and (boundary == "dispatch" or "output" in calls["write"]):
            entered.set()
            assert release.wait(10)

    monkeypatch.setattr(storage, "_save", hold)

    @function_tool
    def write() -> str:
        effects.append("write")
        return "Receipt."

    mock_model.call("write", {}, call_id="write")
    if boundary == "result":
        mock_model.reply("Receipt preserved.")
    agent = Agent(model="test", tools=[write], tool_mode="direct", subagents=False)

    async def run():
        async with agent.session(storage=storage) as session:
            task = asyncio.create_task(session.run("Write."))
            try:
                assert await asyncio.to_thread(entered.wait, 10)
                task.cancel()
            finally:
                release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            return session.id

    session_id = asyncio.run(asyncio.wait_for(run(), 20))
    assert effects == (["write"] if boundary == "result" else [])
    reopened = SQLiteSessionStorage(tmp_path / "sessions.db")
    if boundary == "dispatch":
        with pytest.raises(RunError) as blocked:
            asyncio.run(agent.run("Continue.", storage=reopened, session_id=session_id))
        assert blocked.value.code == "tool_outcome_unknown"
        assert len(mock_model.requests) == 1
    else:
        result = asyncio.run(agent.run("Continue.", storage=reopened, session_id=session_id))
        assert result.final_output == "Receipt preserved."
        outputs = [
            r for r in mock_model.requests[-1]["input"] if r["type"] == "function_call_output"
        ]
        assert len(outputs) == 1 and "Receipt." in str(outputs[0]["output"])
        assert effects == ["write"]


@pytest.mark.parametrize("first", [1, 2])
def test_concurrent_completed_receipt_survives_sibling_process_death(mock_model, tmp_path, first):
    worker = tmp_path / "siblings.py"
    worker.write_text(r"""
import asyncio, os, sys
from pathlib import Path
from openai_agents.codex import Agent, RunHooks, SQLiteSessionStorage, function_tool
root, first = Path(sys.argv[1]), int(sys.argv[2])
async def run():
    both, saved = asyncio.Event(), asyncio.Event()
    entered = []
    @function_tool
    async def write(value: int) -> str:
        entered.append(value)
        if len(entered) == 2:
            both.set()
        await both.wait()
        if value != first:
            await saved.wait()
        with (root / 'effects').open('a') as file:
            file.write(str(value) + '\n')
            file.flush()
            os.fsync(file.fileno())
        if value != first:
            os._exit(75)
        return 'receipt ' + str(value)
    class Watch(RunHooks):
        async def on_tool_end(self, *_args):
            saved.set()
    storage = SQLiteSessionStorage(root / 'sessions.db', checkpoint_during_turn=True)
    agent = Agent(model='test', tools=[write], tool_mode='direct', subagents=False,
                  max_function_tool_concurrency=2)
    async with agent.session(storage=storage, hooks=Watch()) as session:
        (root / 'session_id').write_text(session.id)
        await session.run('Write both.')
asyncio.run(run())
""")
    mock_model.respond(
        *[
            {
                "type": "function_call",
                "name": "write",
                "call_id": str(value),
                "arguments": json.dumps({"value": value}),
            }
            for value in (1, 2)
        ]
    )
    mock_model.reply("Both receipts recovered.")
    child = subprocess.run(
        [sys.executable, str(worker), str(tmp_path), str(first)],
        env={**os.environ, "PYTHONPATH": _SDK_PATH},
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert child.returncode == 75, child.stderr
    assert (tmp_path / "effects").read_text().splitlines() == [str(first), str(3 - first)]
    storage = SQLiteSessionStorage(tmp_path / "sessions.db")
    session_id = (tmp_path / "session_id").read_text()

    @function_tool
    def write(value: int) -> str:
        raise AssertionError(f"Unexpected replay: {value}")

    async def resume():
        async with storage.lock(session_id) as record:
            assert record.state is not None
            recovery = record.state["sdk_recovery"]
            assert "output" in recovery["calls"][str(first)]
            assert "output" not in recovery["calls"][str(3 - first)]
        await storage.resolve_tool(
            session_id, recovery["turn_id"], str(3 - first), output=f"receipt {3 - first}"
        )
        return await Agent(model="test", tools=[write], tool_mode="direct", subagents=False).run(
            "Use both receipts.", storage=storage, session_id=session_id
        )

    result = asyncio.run(resume())
    assert result.final_output == "Both receipts recovered."
    outputs = [r for r in mock_model.requests[-1]["input"] if r["type"] == "function_call_output"]
    assert [row["call_id"] for row in outputs] == ["1", "2"]
    assert (tmp_path / "effects").read_text().splitlines() == [str(first), str(3 - first)]


def test_existing_settled_snapshot_can_enable_turn_checkpoints(mock_model, tmp_path):
    effects = []

    @function_tool
    def write() -> str:
        effects.append("write")
        return "New receipt."

    agent = Agent(model="test", tools=[write], tool_mode="direct", subagents=False)
    path = tmp_path / "sessions.db"
    mock_model.reply("Previously accepted answer.")
    mock_model.call("write", {}, call_id="new-write")
    mock_model.reply("New answer.")

    async def run():
        prior = await agent.run("Old prompt.", storage=SQLiteSessionStorage(path))
        assert "sdk_recovery" not in prior.state
        return await agent.run(
            "New prompt.",
            storage=SQLiteSessionStorage(path, checkpoint_during_turn=True),
            session_id=prior.session_id,
        )

    result = asyncio.run(run())
    assert result.final_output == "New answer."
    assert effects == ["write"]
    assert "Previously accepted answer." in result.state.to_json()
