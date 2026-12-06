import asyncio

import pytest

from openai_agents.codex import Agent, CommandExecutionItem, Hook, HookCompleted, ItemCompleted


@pytest.mark.parametrize("tool_mode", ["direct", "codex"])
def test_hook_can_block_a_native_tool(mock_model, workspace, tool_mode):
    if tool_mode == "codex":
        mock_model.respond(
            {
                "type": "custom_tool_call",
                "name": "exec",
                "call_id": "script-command",
                "input": 'text(await tools.exec_command({cmd: "touch blocked"}))',
            }
        )
    else:
        mock_model.call("exec_command", {"cmd": "touch blocked"})
    mock_model.reply("Skipped.")
    agent = Agent(
        model="gpt-6-sol" if tool_mode == "codex" else "gpt-5.4",
        codex_tools=True,
        tool_mode=tool_mode,
        hooks=[
            Hook(event="PreToolUse", matcher="Bash", command="echo 'Read only today' >&2; exit 2"),
        ],
    )
    result = asyncio.run(agent.run("Try to write.", workspace=workspace))
    assert result.final_output == "Skipped."
    assert "Read only today" in str(mock_model.requests[-1]["input"])
    assert not (workspace / "blocked").exists()


@pytest.mark.parametrize("tool_mode", ["direct", "codex"])
def test_hook_does_not_grant_an_unavailable_native_tool(mock_model, workspace, tool_mode):
    if tool_mode == "codex":
        mock_model.respond(
            {
                "type": "custom_tool_call",
                "name": "exec",
                "call_id": "script-command",
                "input": 'text(await tools.exec_command({cmd: "touch unavailable"}))',
            }
        )
    else:
        mock_model.call("exec_command", {"cmd": "touch unavailable"})
    mock_model.reply("Unavailable.")
    agent = Agent(
        model="gpt-6-sol" if tool_mode == "codex" else "gpt-5.4",
        tool_mode=tool_mode,
        hooks=[Hook(event="PreToolUse", matcher="Bash", command="touch hook-ran")],
    )

    async def run():
        return [event async for event in agent.stream("Try to write.", workspace=workspace)]

    events = asyncio.run(run())
    assert events[-1].final_output == "Unavailable."
    assert len(mock_model.requests) == 2
    assert not any(isinstance(event, HookCompleted) for event in events)
    assert not any(
        isinstance(event, ItemCompleted) and isinstance(event.item, CommandExecutionItem)
        for event in events
    )
    assert not (workspace / "hook-ran").exists()
    assert not (workspace / "unavailable").exists()
