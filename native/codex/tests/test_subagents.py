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
    ModelInput,
    ResponseCompleted,
    RunError,
    RunResult,
    Session,
    TokenUsage,
    function_tool,
    local_sandbox,
)
from openai_agents.codex.testing import MockModel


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


def collaborate(mock_model, name, arguments, *, call_id=None):
    mock_model.respond(
        {
            "type": "function_call",
            "namespace": "collaboration",
            "name": name,
            "call_id": call_id or name,
            "arguments": json.dumps(arguments),
        }
    )


def reply_with_usage(model: MockModel, response_id: str, tokens: int | None) -> None:
    # Script the provider counts so we can distinguish each child turn and omit usage.
    usage = (
        None
        if tokens is None
        else {
            "input_tokens": 3,
            "input_tokens_details": {"cached_tokens": 1, "cache_write_tokens": 1},
            "output_tokens": tokens - 3,
            "output_tokens_details": {"reasoning_tokens": 1},
            "total_tokens": tokens,
        }
    )
    model.events(
        {"type": "response.created", "response": {"id": response_id}},
        {
            "type": "response.output_item.done",
            "output_index": 0,
            "item": {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "Lisbon."}],
            },
        },
        {"type": "response.completed", "response": {"id": response_id, "usage": usage}},
    )


@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
def test_usage_includes_only_new_child_responses_after_resume(mock_model: MockModel, stream: bool):
    child = mock_model.subagent()
    agent = Agent(model="test", subagents=True)

    async def turn(state: ConversationState | None = None) -> RunResult:
        if not stream:
            return await agent.run("Ask the guide.", state=state)
        events = [event async for event in agent.stream("Ask the guide.", state=state)]
        result = events[-1]
        assert isinstance(result, RunResult)
        assert [
            e.response for e in events if isinstance(e, ResponseCompleted)
        ] == result.usage.responses
        return result

    async def run() -> None:
        collaborate(mock_model, "spawn_agent", {"task_name": "guide", "message": "Pick a city."})
        reply_with_usage(child, "child-1", 7)
        mock_model.reply("Delegated.")
        first = await turn()
        assert first.usage.turn_with_subagents == TokenUsage(
            input_tokens=5,
            cached_input_tokens=1,
            cache_write_input_tokens=1,
            output_tokens=6,
            reasoning_output_tokens=1,
            total_tokens=11,
        )

        collaborate(mock_model, "followup_task", {"target": "guide", "message": "Suggest a walk."})
        reply_with_usage(child, "child-2", 5)
        mock_model.reply("Asked again.")
        second = await turn(ConversationState.from_json(first.state.to_json()))
        assert second.state["children"][0]["thread_id"] == first.state["children"][0]["thread_id"]
        total = second.usage.turn_with_subagents
        assert total is not None and total.total_tokens == 9
        assert second.usage.thread is not None and second.usage.thread.total_tokens == 8
        for result in (first, second):
            assert result.usage.turn is not None and result.usage.turn.total_tokens == 4
            assert len(result.usage.responses) == 2

    asyncio.run(asyncio.wait_for(run(), timeout=30))


def test_missing_child_usage_keeps_parent_count(mock_model: MockModel):
    collaborate(mock_model, "spawn_agent", {"task_name": "guide", "message": "Pick a city."})
    reply_with_usage(mock_model.subagent(), "child", None)
    mock_model.reply("Done.")

    async def run() -> None:
        async with Agent(model="test", subagents=True).session() as session:
            first = await session.run("Ask the guide.")
            assert first.usage.turn is not None and first.usage.turn.total_tokens == 4
            assert first.usage.turn_with_subagents is None

            mock_model.reply("Ready.")
            second = await session.run("Check in.")
            assert second.usage.turn is not None and second.usage.turn.total_tokens == 2
            assert second.usage.turn_with_subagents == second.usage.turn

    asyncio.run(asyncio.wait_for(run(), timeout=30))


def test_usage_includes_children_that_unload_while_the_stream_is_paused(mock_model: MockModel):
    child = mock_model.subagent()
    count = 8
    for i in range(count):
        collaborate(
            mock_model,
            "spawn_agent",
            {"task_name": f"guide{i}", "message": "Pick a city.", "fork_turns": "none"},
            call_id=f"spawn_{i}",
        )
        child.reply("Lisbon.")
    mock_model.reply("Done.")

    async def run() -> None:
        last_request = asyncio.Event()

        async def watch(request: ModelInput) -> ModelInput:
            if any(item.get("call_id") == f"spawn_{count - 1}" for item in request.input):
                last_request.set()
            return request

        agent = Agent(model="test", subagents=True)
        async with agent.stream("Ask the guides.", model_input_filter=watch) as stream:
            await anext(stream)
            # Let the parent spawn more children than Codex keeps loaded before reading again.
            await last_request.wait()
            result = await stream.get_final_result()
        assert len(child.requests) == count
        total = result.usage.turn_with_subagents
        assert total is not None and total.total_tokens == 2 * len(mock_model.requests)

    asyncio.run(asyncio.wait_for(run(), timeout=30))


def test_resumed_child_uses_current_tool_schema(mock_model):
    @function_tool
    def record(value: tuple[int, int]) -> str:
        return str(value)

    @function_tool(name_override="record")
    def changed(value: tuple[float, float]) -> str:
        return str(value)

    child = mock_model.subagent()

    async def run():
        agent = Agent(model="gpt-5.4", subagents=True, tools=[record])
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
            agent = Agent(model="gpt-5.4", subagents=True, tools=tools)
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

        # Older snapshots recorded the login identity on both session headers.
        for history in [state, *state["children"]]:
            header = history["items"][0]["payload"]
            header["creator_account_id"] = "old-account"
            header["creator_user_id"] = "old-user"
        # Imported history can include more than one metadata entry.
        state["items"].insert(1, state["items"][0])

        # Keep the suspended child through a parent-only turn and a second handoff.
        storage = InMemorySessionStorage()
        mock_model.reply("Still here.")
        saved = await agent.run("Check in.", environment=None, state=state, storage=storage)
        assert len(child.requests) == 1
        snapshot = saved.state.to_json()
        assert "old-account" not in snapshot
        assert "old-user" not in snapshot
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
