from __future__ import annotations

import asyncio
import traceback
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from openai_agents.codex import (
    Agent,
    ApprovalRequest,
    Hook,
    HookStarted,
    LocalEnvironment,
    RunError,
    ToolCallOutputItem,
    ToolError,
    ToolGuardrailFunctionOutput as Decision,
    function_tool,
)
from openai_agents.codex.testing import MockModel


def test_guardrail_can_veto_an_approved_call(mock_model: MockModel) -> None:
    limit = 10
    seen = []

    async def approve(request: ApprovalRequest) -> bool:
        nonlocal limit
        seen.append("approval")
        await asyncio.sleep(0)
        limit = 5
        request.details["arguments"]["count"] = 1
        return True

    def check(args: dict[str, Any]) -> Decision:
        seen.append("check")
        if args["count"] > limit:
            return Decision.reject_content("Use a smaller count.")
        return Decision.allow()

    @function_tool(input_guardrail=check, needs_approval=True)
    def publish(count: int) -> str:
        pytest.fail(f"Called with rejected count {count}")

    mock_model.call("publish", {"count": 10})
    mock_model.reply("Done.")
    agent = Agent(model="fixture", tools=[publish], approval_handler=approve)
    result = asyncio.run(agent.run("Publish.", environment=None))
    assert seen == ["approval", "check"]
    assert "Use a smaller count." in str(mock_model.requests[1])
    assert result.final_output == "Done."


def test_output_feedback_is_the_only_result_observed(mock_model: MockModel) -> None:
    seen = []

    async def allow(args: dict[str, Any]) -> Decision:
        seen.append(args["count"])
        args["count"] = 99
        return Decision.allow()

    async def check(text: str) -> Decision:
        seen.append(text)
        return Decision.reject_content("Withheld.")

    @function_tool(
        input_transform=lambda _: {"count": 2},
        input_guardrail=allow,
        output_transform=str.upper,
        output_guardrail=check,
    )
    def publish(count: int) -> str:
        seen.append(count)
        return "sensitive_value"

    mock_model.call("publish", {"count": 1})
    mock_model.reply("Done.")
    result = asyncio.run(Agent(model="fixture", tools=[publish]).run("Publish.", environment=None))
    assert seen == [2, 2, "SENSITIVE_VALUE"]
    assert [i.output for i in result.new_items if isinstance(i, ToolCallOutputItem)] == [
        "Withheld."
    ]
    assert "Withheld." in str(mock_model.requests[1])
    assert "sensitive_value" not in result.state.to_json().lower()


@pytest.mark.parametrize("phase", ["input", "output"])
def test_tripwire_stops_the_turn(mock_model: MockModel, phase: str) -> None:
    calls = []

    @function_tool(
        input_guardrail=lambda _: (
            Decision.raise_exception() if phase == "input" else Decision.allow()
        ),
        output_guardrail=lambda text: Decision.raise_exception(output_info=text),
    )
    def action() -> str:
        calls.append("called")
        return "private_value"

    mock_model.call("action", {}, call_id="guarded")
    agent = Agent(model="fixture", tools=[action])
    with pytest.raises(ToolError, match=phase + " guardrail") as exc:
        asyncio.run(agent.run("Act.", environment=None))
    assert (exc.value.tool_name, exc.value.call_id) == ("action", "guarded")
    assert calls == ([] if phase == "input" else ["called"])
    assert len(mock_model.requests) == 1
    for frame, _ in traceback.walk_tb(exc.value.__traceback__):
        if frame.f_globals.get("__name__", "").startswith("openai_agents.codex."):
            assert "private_value" not in repr(frame.f_locals)


def test_code_mode_observes_only_guardrail_feedback(mock_model: MockModel) -> None:
    @function_tool(output_guardrail=lambda _: Decision.reject_content("Unavailable"))
    def lookup() -> str:
        return "secret_token"

    mock_model.respond(
        {
            "type": "custom_tool_call",
            "name": "exec",
            "call_id": "outer",
            "input": "text(await tools.lookup({}))",
        }
    )
    mock_model.reply("Done.")
    agent = Agent(model="gpt-6-sol", tools=[lookup])
    result = asyncio.run(agent.run("Look up.", environment=None))
    assert "Unavailable" in str(mock_model.requests[1])
    assert "secret_token" not in str(result.new_items) + result.state.to_json()


def test_post_tool_use_runs_only_for_a_completed_call(
    mock_model: MockModel, workspace: Path
) -> None:
    @function_tool(
        input_guardrail=lambda args: (
            Decision.allow() if args["count"] == 1 else Decision.reject_content("Try one.")
        ),
        output_guardrail=lambda _: Decision.reject_content("Withheld."),
    )
    def lookup(count: int) -> str:
        return f"private_value {count}"

    mock_model.call("lookup", {"count": 2})
    mock_model.call("lookup", {"count": 1})
    mock_model.reply("Done.")
    agent = Agent(
        model="fixture",
        tools=[lookup],
        hooks=[Hook(event="PostToolUse", command="echo {}")],
    )

    async def run() -> None:
        environment = LocalEnvironment(workspace_directory=workspace)
        async with agent.stream("Look up.", environment=environment) as stream:
            events = [event async for event in stream]
            result = await stream.get_final_result()
        assert sum(isinstance(e, HookStarted) for e in events) == 1
        assert [
            (i.output, i.success) for i in result.new_items if isinstance(i, ToolCallOutputItem)
        ] == [
            ("Try one.", False),
            ("Withheld.", True),
        ]
        assert "private_value" not in str(events) + result.state.to_json()

    asyncio.run(run())


def test_invalid_guardrail_result_stops_dispatch(mock_model: MockModel) -> None:
    @function_tool(input_guardrail=lambda _: None)  # type: ignore[arg-type, return-value]
    def publish() -> str:
        pytest.fail("A missing decision must not authorize dispatch")

    mock_model.call("publish", {})
    with pytest.raises(ToolError, match="input guardrail"):
        asyncio.run(Agent(model="fixture", tools=[publish]).run("Publish.", environment=None))
    assert len(mock_model.requests) == 1


def test_resume_requires_both_guardrails(mock_model: MockModel) -> None:
    @function_tool(
        input_guardrail=lambda _: Decision.allow(), output_guardrail=lambda _: Decision.allow()
    )
    def echo() -> str:
        return "OK"

    mock_model.reply("Ready.")

    async def run() -> None:
        first = await Agent(model="fixture", tools=[echo]).run("Hi.", environment=None)
        for field in ("input_guardrail", "output_guardrail"):
            agent = Agent(model="fixture", tools=[replace(echo, **{field: None})])
            with pytest.raises(RunError, match=field):
                await agent.run("Go.", state=first.state, environment=None)
        assert len(mock_model.requests) == 1

    asyncio.run(run())
