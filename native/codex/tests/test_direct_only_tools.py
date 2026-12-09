"""Per-function restrictions use the native router, including resumed threads."""

import asyncio
import json
import os
from dataclasses import replace
from pathlib import Path

import pytest

from openai_agents.codex import (
    Agent,
    ApprovalRequest,
    ConversationState,
    RunError,
    SQLiteSessionStorage,
    ToolGuardrailFunctionOutput as Decision,
    function_tool,
)
from openai_agents.codex.testing import MockModel

from .test_function_tool import greeting_agent as greeting_agent


def definitions(request: dict) -> list[dict]:
    return [
        *request.get("tools", []),
        *(
            tool
            for item in request["input"]
            if item["type"] == "additional_tools"
            for tool in item["tools"]
        ),
    ]


def direct_call(model: MockModel, name: str, arguments: dict) -> None:
    model.respond(
        {
            "type": "function_call",
            "namespace": "direct_tools",
            "name": name,
            "arguments": json.dumps(arguments),
            "call_id": "direct-call",
        }
    )


def cell(model: MockModel, source: str) -> None:
    model.respond({"type": "custom_tool_call", "name": "exec", "call_id": "cell", "input": source})


def test_direct_only_tool_runs_outside_cells_and_preserves_policies(
    mock_model: MockModel, greeting_agent: Agent
) -> None:
    seen = []

    async def approve(request: ApprovalRequest) -> bool:
        seen.append(("approve", request.details["tool"], request.details["namespace"]))
        return True

    def check(arguments: dict) -> Decision:
        seen.append(("check", arguments["question"]))
        return Decision.allow()

    @function_tool(direct_only=True, needs_approval=True, input_guardrail=check)
    def ask_user(question: str) -> str:
        seen.append(("ask", question))
        return "blue"

    @function_tool
    def lookup() -> str:
        seen.append(("lookup",))
        return "catalog"

    direct_call(mock_model, "ask_user", {"question": "Which color?"})
    cell(mock_model, "text(await tools.lookup({}))")
    mock_model.reply("Selected blue.")
    agent = Agent(
        model=greeting_agent.model,
        tools=[ask_user, lookup],
        subagents=False,
        approval_handler=approve,
    )
    result = asyncio.run(agent.run("Choose a color."))
    assert result.output_text == "Selected blue."
    assert seen == [
        ("approve", "ask_user", "direct_tools"),
        ("check", "Which color?"),
        ("ask", "Which color?"),
        ("lookup",),
    ]
    namespace = next(
        tool for tool in definitions(mock_model.requests[0]) if tool.get("name") == "direct_tools"
    )
    assert [tool["name"] for tool in namespace["tools"]] == ["ask_user"]
    assert "blue" in json.dumps(mock_model.requests[1]["input"])
    assert "catalog" in json.dumps(mock_model.requests[2]["input"])


def test_cells_cannot_discover_or_execute_a_direct_only_tool(
    mock_model: MockModel, greeting_agent: Agent
) -> None:
    calls = []

    @function_tool(direct_only=True)
    def ask_user() -> str:
        calls.append("called")
        return "answer"

    cell(
        mock_model,
        "text(ALL_TOOLS.map(t => t.name)); text(typeof tools.ask_user); "
        "text(typeof tools.direct_tools__ask_user); await tools.direct_tools__ask_user({});",
    )
    mock_model.reply("Cannot call that from a cell.")
    asyncio.run(Agent(model=greeting_agent.model, tools=[ask_user], subagents=False).run("Ask."))
    assert calls == []
    outputs = [
        item
        for item in mock_model.requests[1]["input"]
        if item["type"] == "custom_tool_call_output"
    ]
    assert outputs
    assert "undefined" in json.dumps(outputs)
    assert "is not a function" in json.dumps(outputs)


def test_resumed_session_keeps_restriction_and_requires_matching_binding(
    mock_model: MockModel, greeting_agent: Agent, tmp_path: Path
) -> None:
    calls = []

    @function_tool(direct_only=True)
    def ask_user() -> str:
        calls.append("called")
        return "answer"

    storage = SQLiteSessionStorage(tmp_path / "sessions.db")
    agent = Agent(model=greeting_agent.model, tools=[ask_user], subagents=False)
    mock_model.reply("Ready.")
    cell(mock_model, "await tools.direct_tools__ask_user({})")
    direct_call(mock_model, "ask_user", {})
    mock_model.reply("Done.")

    async def run() -> None:
        first = await agent.run("Start.", storage=storage)
        with pytest.raises(RunError, match="ask_user.direct_only"):
            async with replace(agent, tools=[replace(ask_user, direct_only=False)]).session(
                storage=storage, session_id=first.session_id
            ):
                pass
        reopened = SQLiteSessionStorage(tmp_path / "sessions.db")
        async with agent.session(session_id=first.session_id, storage=reopened) as resumed:
            await resumed.run("Ask.")

    asyncio.run(run())
    assert calls == ["called"]


def test_serialized_turn_preserves_direct_only_without_other_policies(
    mock_model: MockModel,
    greeting_agent: Agent,
) -> None:
    @function_tool(direct_only=True)
    def ask_user() -> str:
        return "answer"

    agent = Agent(model=greeting_agent.model, tools=[ask_user], subagents=False)
    mock_model.reply("Ready.")

    async def run() -> None:
        first = await agent.run("Start.")
        state = ConversationState.from_json(first.state.to_json())
        unrestricted = replace(agent, tools=[replace(ask_user, direct_only=False)])
        with pytest.raises(RunError, match="ask_user.direct_only"):
            async with unrestricted.session(state=state):
                pass
        assert len(mock_model.requests) == 1
        direct_call(mock_model, "ask_user", {})
        mock_model.reply("Done.")
        result = await agent.run("Continue.", state=state)
        assert result.output_text == "Done."

    asyncio.run(run())
    assert any(
        item.get("type") == "function_call_output" and item["output"] == "answer"
        for item in mock_model.requests[-1]["input"]
    )


def test_global_direct_mode_keeps_plain_function_calls(
    mock_model: MockModel, greeting_agent: Agent
) -> None:
    calls = []

    @function_tool(direct_only=True)
    def ask_user() -> str:
        calls.append("called")
        return "answer"

    mock_model.call("ask_user", {})
    mock_model.reply("Done.")
    asyncio.run(
        Agent(
            model=greeting_agent.model, tools=[ask_user], tool_mode="direct", subagents=False
        ).run("Ask.")
    )
    assert calls == ["called"]
    assert "direct_tools" not in json.dumps(definitions(mock_model.requests[0]))


def test_direct_only_cannot_also_defer_loading() -> None:
    with pytest.raises(ValueError, match="direct_only.*defer_loading"):
        function_tool(lambda: "answer", direct_only=True, defer_loading=True)


@pytest.mark.parametrize("approved", [False, True])
def test_direct_only_policies_can_veto_calls(
    mock_model: MockModel, greeting_agent: Agent, approved: bool
) -> None:
    seen = []

    @function_tool(
        direct_only=True,
        needs_approval=True,
        input_guardrail=lambda _: seen.append("check") or Decision.reject_content("Blocked."),
    )
    def ask_user() -> str:
        pytest.fail("A denied or rejected tool must not execute.")

    direct_call(mock_model, "ask_user", {})
    mock_model.reply("Done.")
    asyncio.run(
        Agent(
            model=greeting_agent.model,
            tools=[ask_user],
            subagents=False,
            approval_handler=lambda _: approved,
        ).run("Ask.")
    )
    assert seen == (["check"] if approved else [])
    if approved:
        assert "Blocked." in json.dumps(mock_model.requests[1]["input"])


def test_user_config_cannot_reenable_cell_calls(
    mock_model: MockModel, greeting_agent: Agent
) -> None:
    # load_config imports selected settings, not arbitrary feature flags. The
    # user's local Codex preference must not widen this tool's permissions.
    (Path(os.environ["CODEX_HOME"]) / "config.toml").write_text(
        "[features]\ncode_mode_only_strict_3p_tools = true\n"
    )

    @function_tool(direct_only=True)
    def ask_user() -> str:
        pytest.fail("The cell must not reach a direct-only handler.")

    cell(mock_model, "await tools.direct_tools__ask_user({})")
    mock_model.reply("Done.")
    asyncio.run(
        Agent(model=greeting_agent.model, tools=[ask_user], load_config=True, subagents=False).run(
            "Ask."
        )
    )
    assert "is not a function" in json.dumps(mock_model.requests[1]["input"])


def test_handoff_uses_target_direct_only_policy(
    mock_model: MockModel, greeting_agent: Agent
) -> None:
    seen = []

    @function_tool(direct_only=True)
    def ask_user() -> str:
        seen.append("target")
        return "answer"

    target = Agent(model=greeting_agent.model, name="Specialist", tools=[ask_user], subagents=False)
    sender = Agent(model=greeting_agent.model, handoffs=[target], subagents=False)
    cell(mock_model, "await tools.transfer_to_specialist({})")
    cell(mock_model, "await tools.direct_tools__ask_user({})")
    direct_call(mock_model, "ask_user", {})
    mock_model.reply("Done.")
    asyncio.run(sender.run("Ask a specialist."))
    assert seen == ["target"]


def test_direct_only_names_cannot_shadow_handoffs(
    mock_model: MockModel, greeting_agent: Agent
) -> None:
    @function_tool(direct_only=True)
    def transfer_to_specialist() -> str:
        pytest.fail("An ambiguous handoff must fail before dispatch.")

    agent = Agent(
        model=greeting_agent.model,
        tools=[transfer_to_specialist],
        handoffs=[Agent(model=greeting_agent.model, name="Specialist")],
    )
    with pytest.raises(ValueError, match="Duplicate.*handoff"):
        asyncio.run(agent.run("Ask."))
    assert not mock_model.requests
