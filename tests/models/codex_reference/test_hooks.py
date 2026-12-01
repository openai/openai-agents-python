import asyncio

from agents.models._codex_session.agent import Agent
from agents.models._codex_session.hooks import Hook
from tests.fixtures.codex_session._model import DIRECT_MODEL


def test_hook_can_block_a_native_tool(mock_model, workspace):
    mock_model.call("exec_command", {"cmd": "touch blocked"})
    mock_model.reply("Skipped.")
    agent = Agent(
        model=DIRECT_MODEL,
        hooks=[
            Hook(event="PreToolUse", matcher="Bash", command="echo 'Read only today' >&2; exit 2"),
        ],
    )
    result = asyncio.run(agent.run("Try to write.", workspace=workspace))
    assert result.final_output == "Skipped."
    assert "Read only today" in str(mock_model.requests[-1]["input"])
    assert not (workspace / "blocked").exists()
