import asyncio
import json

import pytest

from agents.models._codex_sandbox import local_sandbox
from agents.models._codex_session.agent import Agent
from agents.models._codex_session.approvals import ApprovalRequest
from agents.models._codex_session.events import HookCompleted
from agents.models._codex_session.hooks import Hook
from agents.models._codex_session.result import RunResult
from agents.models._codex_session.tool import function_tool
from tests.fixtures.codex_session._model import DIRECT_MODEL


@pytest.mark.usefixtures("native_runtime", "cli")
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
            model=DIRECT_MODEL,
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
