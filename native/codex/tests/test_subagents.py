import asyncio
import json
from contextlib import AsyncExitStack

import pytest

from openai_agents.codex import (
    Agent,
    ApprovalRequest,
    ConversationState,
    Hook,
    HookCompleted,
    InMemorySessionStorage,
    LocalEnvironment,
    RunError,
    RunResult,
    Session,
    function_tool,
    local_sandbox,
)


def test_parent_and_child_get_their_own_decisions(mock_model, workspace):
    child = mock_model.subagent()
    mock_model.respond(
        {
            "type": "function_call",
            "namespace": "collaboration",
            "name": "spawn_agent",
            "call_id": "spawn",
            "arguments": json.dumps(
                {"message": "Prepare a report.", "task_name": "report", "fork_turns": "none"}
            ),
        }
    )
    # Call IDs are local to a thread. The two writes need opposite decisions.
    for model, name in ((mock_model, "parent.txt"), (child, "report.txt")):
        model.call(
            "exec_command",
            {
                "cmd": f"touch {name}",
                "sandbox_permissions": "require_escalated",
                "justification": f"Create {name}",
            },
            call_id="write",
        )
    mock_model.respond(
        {
            "type": "function_call",
            "namespace": "collaboration",
            "name": "wait_agent",
            "call_id": "wait",
            "arguments": "{}",
        }
    )
    mock_model.reply("Report ready.")
    child.call("publish", {"report": "report.txt"}, call_id="publish")
    child.reply("Published the report.")
    writers: dict[str, str] = {}
    published: list[str] = []

    @function_tool(needs_approval=True)
    def publish(report: str) -> str:
        published.append(report)
        return "Published."

    async def run():
        both_waiting = asyncio.Event()

        async def approve(request: ApprovalRequest) -> bool:
            if request.kind == "function_tool":
                return request.thread_id == writers["touch report.txt"]
            assert request.kind == "command" and request.call_id == "write"
            cmd = request.details["command"][-1]
            writers[cmd] = request.thread_id
            if len(writers) == 2:
                both_waiting.set()
            await both_waiting.wait()
            return cmd == "touch report.txt"

        agent = Agent(
            model="gpt-5.4",
            subagents=True,
            tools=[publish],
            approval_handler=approve,
            hooks=[Hook(event="SubagentStart", command="cat > child.json")],
        )
        async with local_sandbox(workspace) as box:
            return [e async for e in agent.stream("Delegate the report.", sandbox=box)]

    events = asyncio.run(asyncio.wait_for(run(), timeout=30))
    result = events[-1]
    assert isinstance(result, RunResult)
    assert writers["touch parent.txt"] == result.state.thread_id
    child_id = writers["touch report.txt"]
    assert child_id != result.state.thread_id
    assert any(isinstance(e, HookCompleted) and e.thread_id == child_id for e in events)
    assert json.loads((workspace / "child.json").read_text())["hook_event_name"] == "SubagentStart"
    assert (workspace / "report.txt").is_file()
    assert not (workspace / "parent.txt").exists()
    assert published == ["report.txt"]
    assert "Published the report." in str(mock_model.requests[-1]["input"])


def collaborate(mock_model, name, arguments):
    mock_model.respond(
        {
            "type": "function_call",
            "namespace": "collaboration",
            "name": name,
            "call_id": name,
            "arguments": json.dumps(arguments),
        }
    )


def test_child_uses_its_model_prompt_and_keeps_the_agent_identity_on_resume(mock_model):
    child = mock_model.subagent()
    model = "gpt-6.1-sol"
    collaborate(
        mock_model,
        "spawn_agent",
        {"task_name": "guide", "model": model, "message": "Pick a city.", "fork_turns": "none"},
    )
    child.reply("Lisbon.")
    mock_model.reply("Delegated.")

    async def run():
        parent = Agent(model="gpt-6.2-sol", subagents=True)
        first = await parent.run("Ask a guide.", environment=None)
        collaborate(mock_model, "followup_task", {"target": "guide", "message": "Suggest a walk."})
        child.reply("Alfama.")
        mock_model.reply("Asked.")
        updated = Agent(model=parent.model, subagents=True, instructions="Use metric units.")
        await updated.run("Follow up.", environment=None, state=first.state)
        mock_model.reply("Lisbon.")
        await Agent(model=model).run("Pick a city.", environment=None)

    asyncio.run(asyncio.wait_for(run(), timeout=30))

    expected = next(
        item["content"]
        for item in mock_model.requests[-1]["input"]
        if item["type"] == "message" and item["role"] == "developer"
    )
    assert expected[0]["text"].startswith("You are an AI agent. ")
    first, resumed = child.requests
    assert first["model"] == model
    assert any(item.get("content") == expected for item in first["input"])
    assert "You are an AI agent." in json.dumps(resumed)
    assert "You are Codex" not in json.dumps(resumed)


@pytest.mark.parametrize("fork", ["none", "all"])
def test_resume_child_by_name_with_its_history(mock_model, fork):
    child = mock_model.subagent()

    async def run():
        agent = Agent(model="gpt-5.4", subagents=True)
        collaborate(
            mock_model,
            "spawn_agent",
            {"message": "Pick a city.", "task_name": "guide", "fork_turns": fork},
        )
        child.reply("Lisbon.")
        mock_model.reply("Delegated.")
        first = await agent.run("Ask a guide.", environment=None)
        assert len(child.requests) == 1
        state = ConversationState.from_json(first.state.to_json())
        duplicate = ConversationState(state, children=state["children"] * 2)
        with pytest.raises(RunError) as error:
            await agent.run("Invalid history.", environment=None, state=duplicate)
        assert error.value.code == "invalid_state"

        # Keep the suspended child through a parent-only turn and a second handoff.
        storage = InMemorySessionStorage()
        mock_model.reply("Still here.")
        saved = await agent.run("Check in.", environment=None, state=state, storage=storage)
        assert len(child.requests) == 1
        collaborate(
            mock_model, "followup_task", {"target": "guide", "message": "Suggest a walk there."}
        )
        child.reply("Alfama.")
        mock_model.reply("Asked the guide again.")
        async with Session.resume(saved.session_id, storage=storage) as resumed:
            await resumed.run("Follow up.")
        assert len(child.requests) == 2
        assert "exec_command" not in str(child.requests[-1]["tools"])
        assert "Lisbon." in str(child.requests[-1]["input"])

    asyncio.run(asyncio.wait_for(run(), timeout=30))


@pytest.mark.parametrize("remote", [False, True])
def test_resumed_child_uses_current_executor_and_drops_forged_roots(
    mock_model, workspace, tmp_path, remote
):
    child = mock_model.subagent()
    old = tmp_path / "old"
    old.mkdir()
    forged = str(tmp_path / "forged")
    decisions = []

    def deny(request):
        decisions.append(request)
        return False

    async def run():
        agent = Agent(model="gpt-5.4", subagents=True, approval_handler=deny)
        collaborate(
            mock_model,
            "spawn_agent",
            {"task_name": "guide", "message": "Pick a city.", "fork_turns": "none"},
        )
        child.reply("Lisbon.")
        mock_model.reply("Delegated.")
        state = (await agent.run("Ask a guide.", workspace=old)).state
        child_id = state["children"][0]["thread_id"]
        for history in [state, *state["children"]]:
            header = history["items"][0]["payload"]
            header["cwd"] = forged
            header["runtime_workspace_roots"] = [forged]

        async with AsyncExitStack() as stack:
            executor = (
                await stack.enter_async_context(local_sandbox(workspace, id="new"))
                if remote
                else LocalEnvironment(workspace_directory=workspace)
            )
            collaborate(
                mock_model,
                "followup_task",
                {"target": "guide", "message": "Check your working directory."},
            )
            child.call(
                "exec_command",
                {
                    "cmd": "pwd",
                    "sandbox_permissions": "require_escalated",
                    "justification": "Check the workspace",
                },
                call_id="check",
            )
            child.reply("Declined.")
            mock_model.reply("Asked.")
            result = await agent.run("Follow up.", state=state, environment=executor)

        assert len(decisions) == 1
        assert decisions[0].thread_id == child_id
        assert decisions[0].details["cwd"] == str(workspace)
        for history in [result.state, *result.state["children"]]:
            header = history["items"][0]["payload"]
            assert header["cwd"] != forged
            assert forged not in (header.get("runtime_workspace_roots") or [])

    asyncio.run(asyncio.wait_for(run(), timeout=30))
