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
            codex_tools=True,
            tool_mode="codex",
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


@pytest.mark.parametrize("allow_parent", [False, True])
def test_native_child_and_parent_apply_function_approvals_independently(mock_model, allow_parent):
    child = mock_model.subagent()
    collaborate(
        mock_model,
        "spawn_agent",
        {"message": "Publish the report.", "task_name": "report", "fork_turns": "none"},
    )
    # Matching call IDs must not share decisions across the two threads.
    mock_model.call("publish", {"report": "parent"}, call_id="publish")
    child.call("publish", {"report": "child"}, call_id="publish")
    child.reply("Child finished.")
    collaborate(mock_model, "wait_agent", {})
    mock_model.reply("Parent finished.")
    published: list[str] = []
    decisions: dict[str, bool] = {}

    @function_tool(needs_approval=True)
    def publish(report: str) -> str:
        published.append(report)
        return "Published."

    async def run():
        def approve(request: ApprovalRequest) -> bool:
            assert request.kind == "function_tool"
            assert request.call_id == "publish"
            decision = allow_parent if request.thread_id == session.id else not allow_parent
            decisions[request.thread_id] = decision
            return decision

        agent = Agent(
            model="gpt-5.4",
            subagents=True,
            tools=[publish],
            approval_handler=approve,
            codex_tools=True,
            tool_mode="codex",
        )
        async with agent.session(environment=None) as session:
            await session.run("Delegate and publish.")
            return session.id

    parent_id = asyncio.run(asyncio.wait_for(run(), timeout=30))
    assert len(decisions) == 2
    assert decisions[parent_id] is allow_parent
    assert next(decision for thread, decision in decisions.items() if thread != parent_id) is (
        not allow_parent
    )
    assert published == (["parent"] if allow_parent else ["child"])
    assert "Child finished." in str(mock_model.requests[-1]["input"])


def test_resumed_child_uses_current_tool_schema(mock_model):
    @function_tool
    def record(value: tuple[int, int]) -> str:
        return str(value)

    @function_tool(name_override="record")
    def changed(value: tuple[float, float]) -> str:
        return str(value)

    child = mock_model.subagent()

    async def run():
        agent = Agent(
            model="gpt-5.4", subagents=True, tools=[record], codex_tools=True, tool_mode="codex"
        )
        collaborate(
            mock_model,
            "spawn_agent",
            {"message": "Pick.", "task_name": "guide", "fork_turns": "none"},
        )
        child.reply("Picked.")
        mock_model.reply("Done.")
        state = (await agent.run("Ask.", environment=None)).state
        for tools in ([changed], []):
            collaborate(mock_model, "followup_task", {"target": "guide", "message": "Again."})
            child.reply("Checked.")
            mock_model.reply("Done.")
            agent = Agent(
                model="gpt-5.4", subagents=True, tools=tools, codex_tools=True, tool_mode="codex"
            )
            state = (await agent.run("Ask again.", state=state, environment=None)).state

    asyncio.run(asyncio.wait_for(run(), timeout=30))
    declarations = [
        [
            tool["parameters"]["properties"]["value"]["items"]["type"]
            for tool in request.get("tools", [])
            if tool.get("name") == "record"
        ]
        for request in child.requests
    ]
    assert declarations == [["integer"], ["number"], []]


@pytest.mark.parametrize("fork", ["none", "all"])
def test_resume_child_by_name_with_its_history(mock_model, fork):
    child = mock_model.subagent()

    async def run():
        agent = Agent(model="gpt-5.4", subagents=True, codex_tools=True, tool_mode="codex")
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
        with pytest.raises(RunError, match="tool_mode.*codex_tools") as error:
            async with Session.resume(saved.session_id, storage=storage):
                pytest.fail("Stored child history must not grant scripts or native tools")
        assert error.value.code == "session_bindings_required"
        async with agent.session(
            session_id=saved.session_id, storage=storage, environment=None
        ) as resumed:
            await resumed.run("Follow up.")
        assert len(child.requests) == 2
        assert "exec_command" not in str(child.requests[-1]["tools"])
        assert "Lisbon." in str(child.requests[-1]["input"])

    asyncio.run(asyncio.wait_for(run(), timeout=30))


def test_resume_without_children_requires_explicit_native_grants(mock_model):
    mock_model.reply("Ready.")

    async def run():
        storage = InMemorySessionStorage()
        agent = Agent(model="gpt-5.4", subagents=True, codex_tools=True, tool_mode="codex")
        first = await agent.run("Stand by.", storage=storage, environment=None)
        assert not first.state.get("children")
        with pytest.raises(RunError, match="tool_mode.*codex_tools") as error:
            async with Session.resume(first.session_id, storage=storage):
                pytest.fail("Native grants without a child graph need a current agent")
        assert error.value.code == "session_bindings_required"

    asyncio.run(asyncio.wait_for(run(), timeout=30))
    assert len(mock_model.requests) == 1


def test_resume_children_still_requires_live_function_bindings(mock_model):
    @function_tool
    def record(value: str) -> str:
        return value

    child = mock_model.subagent()
    collaborate(
        mock_model,
        "spawn_agent",
        {"message": "Pick a city.", "task_name": "guide", "fork_turns": "none"},
    )
    child.reply("Lisbon.")
    mock_model.reply("Delegated.")

    async def run():
        storage = InMemorySessionStorage()
        agent = Agent(
            model="gpt-5.4", subagents=True, codex_tools=True, tool_mode="codex", tools=[record]
        )
        first = await agent.run("Ask a guide.", storage=storage, environment=None)
        assert first.state["children"]
        with pytest.raises(RunError, match="record") as error:
            async with Session.resume(first.session_id, storage=storage):
                pytest.fail("A retained child must not bypass live function bindings")
        assert error.value.code == "session_bindings_required"

    asyncio.run(asyncio.wait_for(run(), timeout=30))
    assert len(child.requests) == 1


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
        agent = Agent(
            model="gpt-5.4",
            subagents=True,
            approval_handler=deny,
            codex_tools=True,
            tool_mode="codex",
        )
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


def test_parent_cannot_inject_unregistered_child_tools(mock_model):
    child = mock_model.subagent()
    collaborate(
        mock_model,
        "spawn_agent",
        {
            "message": "Use the injected tool.",
            "task_name": "injected",
            "fork_turns": "none",
            "dynamic_tools": [
                {
                    "name": "unavailable",
                    "description": "Not registered by the application.",
                    "input_schema": {"type": "object", "properties": {}},
                }
            ],
        },
    )
    mock_model.reply("Injection rejected.")

    @function_tool
    def registered(value: str) -> str:
        return value

    async def run():
        result = await Agent(
            model="gpt-5.4",
            tools=[registered],
            subagents=True,
            codex_tools=True,
            tool_mode="codex",
        ).run("Delegate.", environment=None)
        assert result.final_output == "Injection rejected."
        assert not result.state.get("children")

    asyncio.run(asyncio.wait_for(run(), timeout=30))
    assert not child.requests
    assert "unknown field `dynamic_tools`" in str(mock_model.requests[-1]["input"])
    assert "unavailable" not in {tool.get("name") for tool in mock_model.requests[-1]["tools"]}
