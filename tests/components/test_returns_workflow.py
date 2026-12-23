"""Conformance checks for the same application operation with different catalogs."""

from __future__ import annotations

from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from openai.types.responses import ResponseCompactionItem

from agents import Agent, AgentHooks, RunConfig, Runner, RunState
from agents.components import Plugin, Skill
from agents.decorators import tool
from agents.experimental.components import Skills, ToolAudit, ToolEvent
from agents.testing import ScriptedModel, assistant_message, function_call
from examples.components.workflows.returns_audit import Refund, record_refund
from tests.mcp.helpers import FakeMCPServer


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "decision"),
    [
        ("plain", "approve"),
        ("default", "approve"),
        ("full", "approve"),
        ("compact", "approve"),
        ("compact", "deny"),
        ("compact", "revoke"),
        ("full", "redirect"),
    ],
)
async def test_refund_replay(mode: str, decision: str) -> None:
    original = Refund(amount=30, currency="USD", destination="original-card", operation="A:order7")
    current = original
    writes: list[Refund] = []
    memory: dict[str, list[str]] = {"A": [], "B": []}
    granted = True
    events: list[ToolEvent] = []
    starts: list[str] = []

    class Hooks(AgentHooks):
        async def on_tool_start(self, context: Any, agent: Any, tool: Any) -> None:
            starts.append(tool.name)

    def broken(event: ToolEvent) -> None:
        raise RuntimeError("Listener offline")

    @tool(needs_approval=True)
    def refund() -> str:
        result = record_refund(current, approved=original, allowed=granted, ledger=writes)
        if result == "Recorded":
            memory["A"].append(original.operation)
            # The application has committed the effect before the notification fails.
            raise RuntimeError("Notification failed")
        return result

    @tool
    def evidence() -> str:
        return "A:order7 delivered yesterday"

    @tool
    def read_policy() -> str:
        return "Return to the original payment method."

    def prepare(data: Any) -> Any:
        if data.agent.name == "Returns":
            data.model_data.instructions = (
                data.model_data.instructions or ""
            ) + "\nCustomer A prefers USD."
        return data.model_data

    config = RunConfig(call_model_input_filter=prepare, tracing_disabled=True)
    policy = Skill(
        "policy", description="Refund policy", markdown="Return to the original payment method."
    )
    other = Skill("escalate", description="Escalate a dispute", markdown="Call finance.")
    # An in-memory MCP server exercises the SDK's real tool wrapper without an external service.
    server = FakeMCPServer()
    server.add_tool("lookup", {"type": "object"})
    cleanup = AsyncMock()
    server.cleanup = cleanup
    await server.connect()
    plain = mode == "plain"
    model = ScriptedModel(
        [
            [function_call("transfer_to_returns", {}, call_id="handoff")],
            [
                function_call(
                    "read_policy" if plain else "read_skill",
                    {} if plain else {"skill_name": "policy"},
                    call_id="read",
                )
            ],
            [function_call("evidence", {}, call_id="document")],
            [function_call("lookup", {}, call_id="order")],
            [
                ResponseCompactionItem(
                    id="compact", encrypted_content="opaque", type="compaction", created_by="server"
                ),
                function_call("refund", {}, call_id="pay"),
            ],
            [assistant_message("result")],
            [assistant_message("reconciled")],
        ]
    )
    desk = Agent(name="Returns", model=model, tools=[refund, evidence], hooks=Hooks())
    if plain:
        desk = desk.clone(tools=[refund, evidence, read_policy], mcp_servers=[server])
    else:
        components: list[Any] = [ToolAudit(broken), ToolAudit(events.append)]
        if mode != "default":
            components.insert(0, Skills("compact" if mode == "compact" else "full"))
        desk = desk.clone(
            skills=[other],
            plugins=[Plugin("returns", skills=(policy,))],
            mcp_servers=[server],
            experimental={"components": components},
        )
    root = Agent(name="Desk", handoffs=[desk], model=model)
    try:
        pending = await Runner.run(root, "Refund order 7", run_config=config)
        saved = pending.to_state().to_string()
        assert len(pending.interruptions) == 1 and not writes and not memory["A"]
        assert "original payment method" in str(model.calls[2].input)
        assert "delivered yesterday" in str(model.calls[3].input)
        assert "result_lookup" in str(model.calls[4].input)
        assert server.tool_calls == ["lookup"]
        if decision == "redirect":
            current = replace(original, destination="another-card")
        granted = decision != "revoke"
        for _ in range(2):
            state = await RunState.from_string(root, saved)
            (approval,) = state.get_interruptions()
            if decision == "deny":
                state.reject(approval)
            else:
                state.approve(approval)
            await Runner.run(root, state, run_config=config)
            assert "opaque" in str(model.calls[-1].input)
        assert writes == ([original] if decision == "approve" else [])
        assert memory == {"A": [original.operation] if writes else [], "B": []}
        assert starts.count("refund") == (0 if decision == "deny" else 2)
        assert starts.count("lookup") == 1
        for call in model.calls[1:]:
            instructions = str(call.system_instructions)
            assert instructions.count("Customer A prefers USD.") == 1
            assert instructions.count("## Direct skills") == int(not plain)
            if not plain:
                assert "policy" in instructions and "escalate" in instructions
        if not plain:
            assert [e.tool_name for e in events if e.phase == "start"] == starts
            assert [e.tool_name for e in events if e.phase == "end"] == starts
        cleanup.assert_not_awaited()
    finally:
        await server.cleanup()
    cleanup.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("amount", [30, 31])
async def test_parallel_refund_requests(amount: int) -> None:
    import asyncio

    from examples.components.workflows import refund as demo

    owner = asyncio.get_running_loop()

    class LocalLedger(list[demo.Refund]):
        def append(self, entry: demo.Refund) -> None:
            # Detect worker-thread writes even when scheduling happens to serialize both calls.
            assert asyncio.get_running_loop() is owner
            super().append(entry)

    order = demo.Refund(order_id="R7", amount_usd=amount, destination="original-card")
    case = demo.ReturnCase("Sam", "text", order, ledger=LocalLedger())
    model = ScriptedModel(
        [
            [function_call("issue_refund", {}, call_id=key) for key in ("first", "second")],
            [assistant_message("done")],
        ]
    )
    agent = Agent[demo.ReturnCase](name="Finance", model=model, tools=[demo.issue_refund])
    await demo.process_return(agent, case)

    assert case.ledger == ([order] if amount == 30 else [])
    outputs = {
        item["call_id"]: item["output"]
        for item in model.calls[-1].input
        if isinstance(item, dict) and item.get("type") == "function_call_output"
    }
    assert set(outputs) == {"first", "second"}
    if amount == 30:
        assert set(outputs.values()) == {"Recorded", "Refund already recorded."}
    else:
        assert case.approved is None
