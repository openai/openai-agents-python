from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
from typing import Any, cast

import pytest
from openai.types.responses import ResponseOutputMessage, ResponseOutputText, ResponseTextDeltaEvent
from openai.types.responses.response_function_tool_call import ResponseFunctionToolCall
from openai.types.responses.response_output_item import McpApprovalRequest
from pydantic import BaseModel, Field

import agents._debug as _debug
from agents import (
    Agent,
    AgentBase,
    AgentHookContext,
    AgentHooks,
    AgentToolInvocation,
    AgentToolStreamEvent,
    FunctionTool,
    MessageOutputItem,
    ModelBehaviorError,
    ModelResponse,
    RunConfig,
    RunContextWrapper,
    RunHooks,
    Runner,
    RunResult,
    RunResultStreaming,
    RunState,
    Session,
    SessionSettings,
    Tool,
    ToolApprovalItem,
    ToolCallOutputItem,
    TResponseInputItem,
    Usage,
    UserError,
    function_tool,
    tool_namespace,
)
from agents._run_state_agent_identity import _build_agent_map
from agents._tool_identity import resolve_tool_name_collisions
from agents.agent_tool_input import StructuredToolInputBuilderOptions
from agents.agent_tool_state import (
    get_agent_tool_state_scope,
    record_agent_tool_resume_state,
    record_agent_tool_run_result,
    set_agent_tool_state_scope,
)
from agents.run_context import _ApprovalRecord
from agents.run_state import CURRENT_SCHEMA_VERSION
from agents.stream_events import AgentUpdatedStreamEvent, RawResponsesStreamEvent
from agents.testing import ModelStep, ScriptedModel
from agents.tool_context import ToolContext
from tests.mcp.helpers import FakeMCPServer
from tests.mcp.model_compat import create_mcp_error
from tests.test_responses import get_function_tool_call, get_text_message
from tests.utils.hitl import make_function_tool_call, make_state_with_interruptions


class BoolCtx(BaseModel):
    enable_tools: bool


class _CaptureDelegationContext(RunHooks[Any]):
    def __init__(self, delegate: FunctionTool):
        self.delegate = delegate
        self.context: ToolContext[Any] | None = None

    async def on_tool_start(
        self, context: RunContextWrapper[Any], agent: Agent, tool: Tool
    ) -> None:
        if tool is self.delegate:
            assert isinstance(context, ToolContext)
            self.context = context


@pytest.mark.parametrize("approve", [True, False], ids=["approve", "reject"])
@pytest.mark.parametrize("via_middle", [False, True], ids=["direct", "through_middle"])
@pytest.mark.parametrize("redact", [False, True], ids=["full-call", "redacted-call"])
@pytest.mark.asyncio
async def test_agent_as_tool_tool_context_decision_survives_parent_checkpoint(
    redact: bool,
    approve: bool,
    via_middle: bool,
) -> None:
    reservations: list[str] = []

    @function_tool(needs_approval=True)
    def reserve_room(room: str) -> str:
        reservations.append(room)
        return f"Reserved {room}"

    worker = Agent(
        name="Worker",
        model=ScriptedModel(
            [[get_function_tool_call("reserve_room", '{"room":"Cedar"}', "inner")]]
        ),
        tools=[reserve_room],
        tool_use_behavior="stop_on_first_tool",
    )
    delegate = worker.as_tool("reservations", "Reserve meeting rooms")
    if via_middle:

        @function_tool
        def finish() -> str:
            return "Finished"

        # Call IDs belong to a run. The middle agent can reuse the worker's ID.
        middle = Agent(
            name="Middle",
            model=ScriptedModel(
                [
                    [get_function_tool_call("reservations", '{"input":"Reserve Cedar"}', "middle")],
                    [get_function_tool_call("finish", "{}", "inner")],
                ]
            ),
            tools=[delegate, finish],
            tool_use_behavior={"stop_at_tool_names": ["finish"]},
        )
        delegate = middle.as_tool("reservations", "Delegate reservations")
    if redact:
        invoke = delegate.on_invoke_tool

        async def forward(ctx: ToolContext[Any], arguments: str) -> object:
            ctx.tool_call = None
            return await invoke(ctx, arguments)

        delegate.on_invoke_tool = forward
    coordinator = Agent(
        name="Coordinator",
        model=ScriptedModel(
            [[get_function_tool_call("reservations", '{"input":"Reserve Cedar"}', "outer")]]
        ),
        tools=[delegate],
        tool_use_behavior="stop_on_first_tool",
    )
    hooks = _CaptureDelegationContext(delegate)
    paused = await Runner.run(coordinator, "Reserve Cedar", hooks=hooks)
    (approval,) = paused.interruptions
    context = hooks.context
    assert context is not None
    assert approval.tool_name == "reserve_room"
    if approve:
        context.approve_tool(approval)
    else:
        context.reject_tool(approval, rejection_message="Reservation denied")

    resumed = await Runner.run(coordinator, paused.to_state())
    assert resumed.interruptions == []
    assert reservations == (["Cedar"] if approve else [])
    expected_worker_output = "Reserved Cedar" if approve else "Reservation denied"
    assert resumed.final_output == ("Finished" if via_middle else expected_worker_output)


def _sibling_approval_agents(executed: list[str]) -> tuple[Agent[Any], FunctionTool]:
    @function_tool(needs_approval=True)
    def confirm(ctx: ToolContext) -> str:
        assert ctx.agent is not None
        executed.append(ctx.agent.name)
        return "Confirmed"

    workers = [
        Agent(
            name=name,
            model=ScriptedModel([[get_function_tool_call("confirm", "{}", "shared")]]),
            tools=[confirm],
            tool_use_behavior="stop_on_first_tool",
        ).as_tool(name, "Confirm")
        for name in ("alice", "bob")
    ]
    group = Agent(
        name="Group",
        model=ScriptedModel(
            [
                [
                    get_function_tool_call(worker.name, '{"input":"go"}', worker.name)
                    for worker in workers
                ]
            ]
        ),
        tools=workers,
        tool_use_behavior="stop_on_first_tool",
    )
    delegate = group.as_tool("group", "Ask both workers")
    parent = Agent(
        name="Parent",
        model=ScriptedModel([[get_function_tool_call("group", '{"input":"go"}', "parent")]]),
        tools=[delegate],
        tool_use_behavior="stop_on_first_tool",
    )
    return parent, delegate


@pytest.mark.asyncio
async def test_tool_context_distinguishes_sibling_agent_approvals_after_first_decision() -> None:
    executed: list[str] = []
    parent, delegate = _sibling_approval_agents(executed)
    hooks = _CaptureDelegationContext(delegate)
    paused = await Runner.run(parent, "go", hooks=hooks)
    items = {item.agent.name: item for item in paused.interruptions}
    assert set(items) == {"alice", "bob"}
    assert hooks.context is not None
    hooks.context.approve_tool(items["alice"])
    hooks.context.reject_tool(items["bob"])
    resumed = await Runner.run(parent, paused.to_state())
    assert resumed.interruptions == []
    assert executed == ["alice"]


@pytest.mark.asyncio
async def test_nested_approval_default_requires_a_compatible_schema_on_restore() -> None:
    executed: list[str] = []
    parent, _ = _sibling_approval_agents(executed)
    paused = await Runner.run(parent, "go")
    state = paused.to_state()
    items = {item.agent.name: item for item in state.get_interruptions()}
    state.approve(items["alice"])
    state.reject(items["bob"], always_reject=True)

    saved = json.loads(state.to_string())
    group = saved["last_processed_response"]["functions"][0]["agent_run_state"]
    alice, bob = [
        entry["agent_run_state"] for entry in group["last_processed_response"]["functions"]
    ]
    for node in (saved, group, alice, bob):
        assert node["$schemaVersion"] == CURRENT_SCHEMA_VERSION

    bob["$schemaVersion"] = "1.25"
    with pytest.raises(UserError, match="approval default requires schema 1.26 or later"):
        await RunState.from_json(parent, saved)
    assert executed == []
    bob["$schemaVersion"] = CURRENT_SCHEMA_VERSION
    restored = await RunState.from_json(parent, saved)
    resumed = await Runner.run(parent, restored)
    assert resumed.interruptions == []
    assert executed == ["alice"]


@pytest.mark.asyncio
async def test_agent_as_tool_rejects_colliding_derived_names():
    refund = Agent(name="Refund")
    normalized_refund = Agent(name="refund")
    orchestrator = Agent(
        name="orchestrator",
        tools=[
            refund.as_tool(tool_name=None, tool_description="First refund agent"),
            normalized_refund.as_tool(tool_name=None, tool_description="Second refund agent"),
        ],
    )

    tools = await orchestrator.get_all_tools(RunContextWrapper(None))
    with pytest.raises(UserError) as exc_info:
        resolve_tool_name_collisions(tools, collision_policy="error")

    assert str(exc_info.value) == (
        "Ambiguous agent tool configuration: agents 'Refund' and 'refund' both derive the tool "
        "name `refund`. Pass an explicit `tool_name=` to one of them."
    )


@pytest.mark.asyncio
async def test_agent_as_tool_derived_name_collision_allows_explicit_override():
    refund = Agent(name="Refund")
    normalized_refund = Agent(name="refund")
    orchestrator = Agent(
        name="orchestrator",
        tools=[
            refund.as_tool(tool_name=None, tool_description="First refund agent"),
            normalized_refund.as_tool(
                tool_name="normalized_refund",
                tool_description="Second refund agent",
            ),
        ],
    )

    tools = await orchestrator.get_all_tools(RunContextWrapper(None))

    assert [tool.name for tool in tools] == ["refund", "normalized_refund"]


@pytest.mark.asyncio
async def test_agent_as_tool_rejects_distinct_agents_with_the_same_name():
    orchestrator = Agent(
        name="orchestrator",
        tools=[
            Agent(name="Refund").as_tool(
                tool_name=None,
                tool_description="First refund agent",
            ),
            Agent(name="Refund").as_tool(
                tool_name=None,
                tool_description="Second refund agent",
            ),
        ],
    )

    tools = await orchestrator.get_all_tools(RunContextWrapper(None))
    with pytest.raises(UserError, match="the tool name `refund` is used by multiple tools"):
        resolve_tool_name_collisions(tools, collision_policy="error")


@pytest.mark.asyncio
async def test_agent_as_tool_warns_and_keeps_last_distinct_agent_with_the_same_name(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    monkeypatch.setattr(_debug, "DONT_LOG_TOOL_DATA", False)
    first_tool = Agent(name="Refund").as_tool(
        tool_name=None,
        tool_description="First refund agent",
    )
    second_tool = Agent(name="Refund").as_tool(
        tool_name=None,
        tool_description="Second refund agent",
    )
    orchestrator = Agent(name="orchestrator", tools=[first_tool, second_tool])
    tools = await orchestrator.get_all_tools(RunContextWrapper(None))

    with caplog.at_level("WARNING", logger="openai.agents"):
        resolved_tools, _ = resolve_tool_name_collisions(tools, collision_policy="warn")

    assert resolved_tools == [second_tool]
    assert caplog.messages == [
        "Ambiguous function tool configuration: the tool name `refund` is used by multiple "
        "tools. Assign a unique routed name to every colliding function tool with "
        "`name_override=`, `tool_name=`, or a namespace."
    ]


@pytest.mark.asyncio
async def test_agent_as_tool_ignores_disabled_derived_name_collision():
    refund = Agent(name="Refund")
    normalized_refund = Agent(name="refund")
    orchestrator = Agent(
        name="orchestrator",
        tools=[
            refund.as_tool(tool_name=None, tool_description="First refund agent"),
            normalized_refund.as_tool(
                tool_name=None,
                tool_description="Second refund agent",
                is_enabled=False,
            ),
        ],
    )

    tools = await orchestrator.get_all_tools(RunContextWrapper(None))

    assert [tool.name for tool in tools] == ["refund"]


@pytest.mark.asyncio
async def test_agent_as_tool_default_identity_tracks_the_current_tool_name():
    refund = Agent(name="Refund")
    derived_tool = refund.as_tool(tool_name=None, tool_description="Refund agent")
    copied_tool = dataclasses.replace(derived_tool)
    renamed_tool = dataclasses.replace(derived_tool, name="renamed_refund")
    normalized_refund = Agent(name="refund")
    colliding_tool = normalized_refund.as_tool(
        tool_name=None,
        tool_description="Normalized refund agent",
    )

    copied_orchestrator = Agent(name="copied", tools=[copied_tool, colliding_tool])
    copied_tools = await copied_orchestrator.get_all_tools(RunContextWrapper(None))
    with pytest.raises(UserError, match="Ambiguous agent tool configuration"):
        resolve_tool_name_collisions(copied_tools, collision_policy="error")

    renamed_orchestrator = Agent(name="renamed", tools=[renamed_tool, colliding_tool])
    tools = await renamed_orchestrator.get_all_tools(RunContextWrapper(None))
    resolve_tool_name_collisions(tools, collision_policy="error")
    assert [tool.name for tool in tools] == ["renamed_refund", "refund"]


@pytest.mark.asyncio
async def test_agent_as_tool_derived_names_are_disambiguated_by_namespace():
    refund = Agent(name="Refund").as_tool(tool_name=None, tool_description="Sales refunds")
    normalized_refund = Agent(name="refund").as_tool(
        tool_name=None,
        tool_description="Support refunds",
    )
    sales_refund = tool_namespace(name="sales", description="Sales", tools=[refund])[0]
    support_refund = tool_namespace(
        name="support",
        description="Support",
        tools=[normalized_refund],
    )[0]
    orchestrator = Agent(name="orchestrator", tools=[sales_refund, support_refund])

    tools = await orchestrator.get_all_tools(RunContextWrapper(None))

    assert all(isinstance(tool, FunctionTool) for tool in tools)
    assert [cast(FunctionTool, tool).qualified_name for tool in tools] == [
        "sales.refund",
        "support.refund",
    ]


@pytest.mark.asyncio
async def test_agent_as_tool_is_enabled_bool():
    """Test that agent.as_tool() respects static boolean is_enabled parameter."""
    # Create a simple agent
    agent = Agent(
        name="test_agent",
        instructions="You are a test agent that says hello.",
    )

    # Create tool with is_enabled=False
    disabled_tool = agent.as_tool(
        tool_name="disabled_agent_tool",
        tool_description="A disabled agent tool",
        is_enabled=False,
    )

    # Create tool with is_enabled=True (default)
    enabled_tool = agent.as_tool(
        tool_name="enabled_agent_tool",
        tool_description="An enabled agent tool",
        is_enabled=True,
    )

    # Create another tool with default is_enabled (should be True)
    default_tool = agent.as_tool(
        tool_name="default_agent_tool",
        tool_description="A default agent tool",
    )

    # Create test agent that uses these tools
    orchestrator = Agent(
        name="orchestrator",
        instructions="You orchestrate other agents.",
        tools=[disabled_tool, enabled_tool, default_tool],
    )

    # Test with any context
    context = RunContextWrapper(BoolCtx(enable_tools=True))

    # Get all tools - should filter out the disabled one
    tools = await orchestrator.get_all_tools(context)
    tool_names = [tool.name for tool in tools]

    assert "enabled_agent_tool" in tool_names
    assert "default_agent_tool" in tool_names
    assert "disabled_agent_tool" not in tool_names


@pytest.mark.asyncio
async def test_agent_as_tool_is_enabled_callable():
    """Test that agent.as_tool() respects callable is_enabled parameter."""
    # Create a simple agent
    agent = Agent(
        name="test_agent",
        instructions="You are a test agent that says hello.",
    )

    # Create tool with callable is_enabled
    async def cond_enabled(ctx: RunContextWrapper[BoolCtx], agent: AgentBase) -> bool:
        return ctx.context.enable_tools

    conditional_tool = agent.as_tool(
        tool_name="conditional_agent_tool",
        tool_description="A conditionally enabled agent tool",
        is_enabled=cond_enabled,
    )

    # Create tool with lambda is_enabled
    lambda_tool = agent.as_tool(
        tool_name="lambda_agent_tool",
        tool_description="A lambda enabled agent tool",
        is_enabled=lambda ctx, agent: ctx.context.enable_tools,
    )

    # Create test agent that uses these tools
    orchestrator = Agent(
        name="orchestrator",
        instructions="You orchestrate other agents.",
        tools=[conditional_tool, lambda_tool],
    )

    # Test with enable_tools=False
    context_disabled = RunContextWrapper(BoolCtx(enable_tools=False))
    tools_disabled = await orchestrator.get_all_tools(context_disabled)
    assert len(tools_disabled) == 0

    # Test with enable_tools=True
    context_enabled = RunContextWrapper(BoolCtx(enable_tools=True))
    tools_enabled = await orchestrator.get_all_tools(context_enabled)
    tool_names = [tool.name for tool in tools_enabled]

    assert len(tools_enabled) == 2
    assert "conditional_agent_tool" in tool_names
    assert "lambda_agent_tool" in tool_names


@pytest.mark.asyncio
async def test_agent_as_tool_is_enabled_mixed():
    """Test agent.as_tool() with mixed enabled/disabled tools."""
    # Create a simple agent
    agent = Agent(
        name="test_agent",
        instructions="You are a test agent that says hello.",
    )

    # Create various tools with different is_enabled configurations
    always_enabled = agent.as_tool(
        tool_name="always_enabled",
        tool_description="Always enabled tool",
        is_enabled=True,
    )

    always_disabled = agent.as_tool(
        tool_name="always_disabled",
        tool_description="Always disabled tool",
        is_enabled=False,
    )

    conditionally_enabled = agent.as_tool(
        tool_name="conditionally_enabled",
        tool_description="Conditionally enabled tool",
        is_enabled=lambda ctx, agent: ctx.context.enable_tools,
    )

    default_enabled = agent.as_tool(
        tool_name="default_enabled",
        tool_description="Default enabled tool",
    )

    # Create test agent that uses these tools
    orchestrator = Agent(
        name="orchestrator",
        instructions="You orchestrate other agents.",
        tools=[always_enabled, always_disabled, conditionally_enabled, default_enabled],
    )

    # Test with enable_tools=False
    context_disabled = RunContextWrapper(BoolCtx(enable_tools=False))
    tools_disabled = await orchestrator.get_all_tools(context_disabled)
    tool_names_disabled = [tool.name for tool in tools_disabled]

    assert len(tools_disabled) == 2
    assert "always_enabled" in tool_names_disabled
    assert "default_enabled" in tool_names_disabled
    assert "always_disabled" not in tool_names_disabled
    assert "conditionally_enabled" not in tool_names_disabled

    # Test with enable_tools=True
    context_enabled = RunContextWrapper(BoolCtx(enable_tools=True))
    tools_enabled = await orchestrator.get_all_tools(context_enabled)
    tool_names_enabled = [tool.name for tool in tools_enabled]

    assert len(tools_enabled) == 3
    assert "always_enabled" in tool_names_enabled
    assert "default_enabled" in tool_names_enabled
    assert "conditionally_enabled" in tool_names_enabled
    assert "always_disabled" not in tool_names_enabled


@pytest.mark.asyncio
async def test_agent_as_tool_is_enabled_preserves_other_params():
    """Test that is_enabled parameter doesn't interfere with other agent.as_tool() parameters."""
    # Create a simple agent
    agent = Agent(
        name="test_agent",
        instructions="You are a test agent that returns a greeting.",
    )

    # Custom output extractor
    async def custom_extractor(result):
        return f"CUSTOM: {result.new_items[-1].text if result.new_items else 'No output'}"

    # Create tool with all parameters including is_enabled
    tool = agent.as_tool(
        tool_name="custom_tool_name",
        tool_description="A custom tool with all parameters",
        custom_output_extractor=custom_extractor,
        is_enabled=True,
    )

    # Verify the tool was created with correct properties
    assert tool.name == "custom_tool_name"
    assert isinstance(tool, FunctionTool)
    assert tool.description == "A custom tool with all parameters"
    assert tool.is_enabled is True

    # Verify tool is included when enabled
    orchestrator = Agent(
        name="orchestrator",
        instructions="You orchestrate other agents.",
        tools=[tool],
    )

    context = RunContextWrapper(BoolCtx(enable_tools=True))
    tools = await orchestrator.get_all_tools(context)
    assert len(tools) == 1
    assert tools[0].name == "custom_tool_name"


@pytest.mark.asyncio
async def test_agent_as_tool_returns_final_output(monkeypatch: pytest.MonkeyPatch) -> None:
    """Agent tool should return final_output when no custom extractor is provided."""

    agent = Agent(name="storyteller")

    result = type(
        "DummyResult",
        (),
        {"final_output": "Hello world"},
    )()

    async def fake_run(
        cls,
        starting_agent,
        input,
        *,
        context,
        max_turns,
        hooks,
        run_config,
        previous_response_id,
        conversation_id,
        session,
    ):
        assert starting_agent is agent
        assert input == "hello"
        return result

    monkeypatch.setattr(Runner, "run", classmethod(fake_run))

    tool = agent.as_tool(
        tool_name="story_tool",
        tool_description="Tell a short story",
        is_enabled=True,
    )

    assert isinstance(tool, FunctionTool)
    tool_context = ToolContext(
        context=None,
        tool_name="story_tool",
        tool_call_id="call_1",
        tool_arguments='{"input": "hello"}',
    )
    output = await tool.on_invoke_tool(tool_context, '{"input": "hello"}')

    assert output == "Hello world"


@pytest.mark.asyncio
async def test_agent_as_tool_custom_output_extractor(monkeypatch: pytest.MonkeyPatch) -> None:
    """Custom output extractors should receive the RunResult from Runner.run."""

    agent = Agent(name="summarizer")

    message = ResponseOutputMessage(
        id="msg_2",
        role="assistant",
        status="completed",
        type="message",
        content=[
            ResponseOutputText(
                annotations=[],
                text="Original text",
                type="output_text",
                logprobs=[],
            )
        ],
    )

    class DummySession(Session):
        session_id = "sess_123"
        session_settings = SessionSettings()

        async def get_items(self, limit: int | None = None) -> list[TResponseInputItem]:
            return []

        async def add_items(self, items: list[TResponseInputItem]) -> None:
            return None

        async def pop_item(self) -> TResponseInputItem | None:
            return None

        async def clear_session(self) -> None:
            return None

    dummy_session = DummySession()

    class DummyResult:
        def __init__(self, items: list[MessageOutputItem]) -> None:
            self.new_items = items

    run_result = DummyResult([MessageOutputItem(agent=agent, raw_item=message)])

    async def fake_run(
        cls,
        starting_agent,
        input,
        *,
        context,
        max_turns,
        hooks,
        run_config,
        previous_response_id,
        conversation_id,
        session,
    ):
        assert starting_agent is agent
        assert input == "summarize this"
        assert isinstance(context, ToolContext)
        assert context.tool_call_id == "call_2"
        assert context.tool_name == "summary_tool"
        assert max_turns == 7
        assert hooks is hooks_obj
        assert run_config is run_config_obj
        assert previous_response_id == "resp_1"
        assert conversation_id == "conv_1"
        assert session is dummy_session
        return run_result

    monkeypatch.setattr(Runner, "run", classmethod(fake_run))

    async def extractor(result) -> str:
        assert result is run_result
        return "custom output"

    hooks_obj = RunHooks[Any]()
    run_config_obj = RunConfig(model="gpt-4.1-mini")

    tool = agent.as_tool(
        tool_name="summary_tool",
        tool_description="Summarize input",
        custom_output_extractor=extractor,
        is_enabled=True,
        run_config=run_config_obj,
        max_turns=7,
        hooks=hooks_obj,
        previous_response_id="resp_1",
        conversation_id="conv_1",
        session=dummy_session,
    )

    assert isinstance(tool, FunctionTool)
    tool_context = ToolContext(
        context=None,
        tool_name="summary_tool",
        tool_call_id="call_2",
        tool_arguments='{"input": "summarize this"}',
    )
    output = await tool.on_invoke_tool(tool_context, '{"input": "summarize this"}')

    assert output == "custom output"


@pytest.mark.asyncio
async def test_agent_as_tool_honors_falsey_custom_output_extractor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = Agent(name="summarizer")

    class DummyResult:
        final_output = "default output"
        new_items: list[Any] = []
        interruptions: list[Any] = []

    run_result = DummyResult()

    async def fake_run(cls, *args, **kwargs):
        return run_result

    monkeypatch.setattr(Runner, "run", classmethod(fake_run))

    class FalseyExtractor:
        def __init__(self) -> None:
            self.call_count = 0

        def __bool__(self) -> bool:
            return False

        async def __call__(self, result: Any) -> str:
            assert result is run_result
            self.call_count += 1
            return "custom output"

    extractor = FalseyExtractor()
    tool = agent.as_tool(
        tool_name="summary_tool",
        tool_description="Summarize input",
        custom_output_extractor=extractor,
    )
    tool_context = ToolContext(
        context=None,
        tool_name="summary_tool",
        tool_call_id="call_2",
        tool_arguments='{"input": "summarize this"}',
    )

    output = await tool.on_invoke_tool(tool_context, '{"input": "summarize this"}')

    assert output == "custom output"
    assert extractor.call_count == 1


@pytest.mark.asyncio
async def test_agent_as_tool_fallback_uses_current_run_items_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = Agent(name="summarizer")

    message = ResponseOutputMessage(
        id="msg_current",
        role="assistant",
        status="completed",
        type="message",
        content=[
            ResponseOutputText(
                annotations=[],
                text="Current run summary",
                type="output_text",
                logprobs=[],
            )
        ],
    )

    class DummyResult:
        def __init__(self) -> None:
            self.final_output = ""
            self._plugin_checked_final_output = False
            self.output_guardrail_results: list[Any] = []
            self.new_items = [
                ToolCallOutputItem(
                    agent=agent,
                    raw_item={
                        "call_id": "call_current",
                        "output": "Current tool output",
                        "type": "function_call_output",
                    },
                    output="Current tool output",
                ),
                MessageOutputItem(agent=agent, raw_item=message),
            ]

        def to_input_list(self) -> list[dict[str, Any]]:
            return [
                {
                    "call_id": "call_old",
                    "output": "Old output from prior history",
                    "type": "function_call_output",
                }
            ]

    run_result = DummyResult()

    async def fake_run(
        cls,
        starting_agent,
        input,
        *,
        context,
        max_turns,
        hooks,
        run_config,
        previous_response_id,
        conversation_id,
        session,
    ):
        del (
            cls,
            starting_agent,
            input,
            context,
            max_turns,
            hooks,
            run_config,
            previous_response_id,
            conversation_id,
            session,
        )
        return run_result

    monkeypatch.setattr(Runner, "run", classmethod(fake_run))

    tool = agent.as_tool(
        tool_name="summary_tool",
        tool_description="Summarize current run output",
    )
    tool_context = ToolContext(
        context=None,
        tool_name="summary_tool",
        tool_call_id="call_1",
        tool_arguments='{"input": "hello"}',
    )

    output = await tool.on_invoke_tool(tool_context, '{"input": "hello"}')

    assert output == "Current run summary"


@pytest.mark.asyncio
async def test_agent_as_tool_fallback_returns_most_recent_current_run_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = Agent(name="summarizer")

    older_message = ResponseOutputMessage(
        id="msg_older",
        role="assistant",
        status="completed",
        type="message",
        content=[
            ResponseOutputText(
                annotations=[],
                text="Older message output",
                type="output_text",
                logprobs=[],
            )
        ],
    )

    class DummyResult:
        def __init__(self) -> None:
            self.final_output = ""
            self._plugin_checked_final_output = False
            self.output_guardrail_results: list[Any] = []
            self.new_items = [
                MessageOutputItem(agent=agent, raw_item=older_message),
                ToolCallOutputItem(
                    agent=agent,
                    raw_item={
                        "call_id": "call_current",
                        "output": "Newest tool output",
                        "type": "function_call_output",
                    },
                    output="Newest tool output",
                ),
            ]

    run_result = DummyResult()

    async def fake_run(
        cls,
        starting_agent,
        input,
        *,
        context,
        max_turns,
        hooks,
        run_config,
        previous_response_id,
        conversation_id,
        session,
    ):
        del (
            cls,
            starting_agent,
            input,
            context,
            max_turns,
            hooks,
            run_config,
            previous_response_id,
            conversation_id,
            session,
        )
        return run_result

    monkeypatch.setattr(Runner, "run", classmethod(fake_run))

    tool = agent.as_tool(
        tool_name="summary_tool",
        tool_description="Summarize current run output",
    )
    tool_context = ToolContext(
        context=None,
        tool_name="summary_tool",
        tool_call_id="call_1",
        tool_arguments='{"input": "hello"}',
    )

    output = await tool.on_invoke_tool(tool_context, '{"input": "hello"}')

    assert output == "Newest tool output"


@pytest.mark.asyncio
async def test_agent_as_tool_extractor_can_access_agent_tool_invocation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = Agent(name="nested_agent")
    run_result = RunResult(
        input="hello",
        new_items=[],
        raw_responses=[],
        final_output="done",
        input_guardrail_results=[],
        output_guardrail_results=[],
        tool_input_guardrail_results=[],
        tool_output_guardrail_results=[],
        context_wrapper=ToolContext(
            context=None,
            tool_name="nested_tool",
            tool_call_id="call_abc_123",
            tool_arguments='{"input": "hello"}',
        ),
        _last_agent=agent,
    )

    async def fake_run(
        cls,
        starting_agent,
        input,
        *,
        context,
        max_turns,
        hooks,
        run_config,
        previous_response_id,
        conversation_id,
        session,
    ):
        del cls, starting_agent, input, context, max_turns, hooks, run_config
        del previous_response_id, conversation_id, session
        return run_result

    monkeypatch.setattr(Runner, "run", classmethod(fake_run))

    received_tool_call_id: str | None = None

    async def extractor(result: RunResult | RunResultStreaming) -> str:
        nonlocal received_tool_call_id
        invocation = result.agent_tool_invocation
        assert invocation is not None
        received_tool_call_id = invocation.tool_call_id
        assert invocation.tool_name == "nested_tool"
        assert invocation.tool_arguments == '{"input": "hello"}'
        return "extracted"

    tool = agent.as_tool(
        tool_name="nested_tool",
        tool_description="A nested agent tool",
        custom_output_extractor=extractor,
    )

    parent_tool_context = ToolContext(
        context=None,
        tool_name="nested_tool",
        tool_call_id="call_abc_123",
        tool_arguments='{"input": "hello"}',
    )
    output = await tool.on_invoke_tool(parent_tool_context, '{"input": "hello"}')

    assert output == "extracted"
    assert received_tool_call_id == "call_abc_123"


@pytest.mark.parametrize("streamed", [False, True], ids=["non_streamed", "streamed"])
@pytest.mark.parametrize("approve", [True, False], ids=["approve", "reject"])
@pytest.mark.asyncio
async def test_agent_tool_extractor_keeps_invocation_after_json_resume(
    streamed: bool, approve: bool
) -> None:
    calls: list[str] = []
    invocations: list[AgentToolInvocation | None] = []

    @function_tool(needs_approval=True)
    def reserve(room: str) -> str:
        calls.append(room)
        return "Reserved"

    async def extract(result: RunResult | RunResultStreaming) -> str:
        invocations.append(result.agent_tool_invocation)
        return result.final_output

    worker = Agent(
        name="Worker",
        model=ScriptedModel([[get_function_tool_call("reserve", '{"room":"Cedar"}', "inner")]]),
        tools=[reserve],
        tool_use_behavior="stop_on_first_tool",
    )
    delegate = worker.as_tool(
        "reservations",
        "Reserve a meeting room",
        custom_output_extractor=extract,
        on_stream=(lambda _event: None) if streamed else None,
    )
    arguments = '{"input": "Reserve Cedar"}'
    parent = Agent(
        name="Parent",
        model=ScriptedModel([[get_function_tool_call("reservations", arguments, "outer")]]),
        tools=[delegate],
        tool_use_behavior="stop_on_first_tool",
    )
    paused = await Runner.run(parent, "Book a room")
    assert not calls and not invocations
    state = await RunState.from_json(parent, paused.to_state().to_json())
    (approval,) = state.get_interruptions()
    if approve:
        state.approve(approval)
    else:
        state.reject(approval, rejection_message="Denied")

    if streamed:
        result = Runner.run_streamed(parent, state)
        async for _event in result.stream_events():
            pass
    else:
        result = await Runner.run(parent, state)
    assert result.agent_tool_invocation is None
    assert result.final_output == ("Reserved" if approve else "Denied")
    assert calls == (["Cedar"] if approve else [])
    assert invocations == [AgentToolInvocation("reservations", "outer", arguments)]


@pytest.mark.parametrize("reopen", [False, True], ids=["in_memory", "reopened"])
@pytest.mark.parametrize(
    ("delivery", "error"), [("extractor", UserError), ("subscriber", asyncio.CancelledError)]
)
@pytest.mark.asyncio
async def test_printer_failure_cannot_repeat_a_completed_refund(
    reopen: bool, delivery: str, error: type[BaseException]
) -> None:
    payments: list[int] = []
    printed: list[str] = []

    @function_tool(needs_approval=True)
    def verify_address() -> str:
        return "Verified"

    @function_tool
    def refund(amount: int) -> str:
        payments.append(amount)
        return f"Refund #{len(payments)} for ${amount}"

    async def print_receipt(result: RunResult | RunResultStreaming) -> str:
        printed.append(result.final_output)
        raise ConnectionError("Lost printer connection")

    # Hold the subscriber until the cashier has finished the sale and is releasing its model.
    finished = asyncio.Event()

    class CashRegister(ScriptedModel):
        async def _cleanup_on_run_end(self, owner: object) -> None:
            finished.set()

    async def print_event(payload: AgentToolStreamEvent) -> None:
        event = payload["event"]
        if event.type == "run_item_stream_event" and isinstance(event.item, ToolCallOutputItem):
            receipt = event.item.output
            if isinstance(receipt, str) and receipt.startswith("Refund #"):
                await finished.wait()
                printed.append(receipt)
                raise asyncio.CancelledError

    model = CashRegister(
        [
            [get_function_tool_call("verify_address", "{}", "address")],
            [get_function_tool_call("refund", '{"amount":40}', "payment")],
            [get_function_tool_call("refund", '{"amount":40}', "second-payment")],
        ]
    )
    cashier = Agent(
        name="Cashier",
        model=model,
        tools=[verify_address, refund],
        tool_use_behavior={"stop_at_tool_names": ["refund"]},
    )
    till = cashier.as_tool(
        "till",
        "Refund an order.",
        custom_output_extractor=print_receipt if delivery == "extractor" else None,
        on_stream=print_event if delivery == "subscriber" else None,
        failure_error_function=None,
    )
    call = get_function_tool_call("till", '{"input":"Refund Cedar"}', "order")
    desk = Agent(
        name="Desk",
        model=ScriptedModel([[call]]),
        tools=[till],
        tool_use_behavior="stop_on_first_tool",
    )

    pending = await Runner.run(desk, "Refund Cedar")
    order = pending.to_state()
    order.approve(pending.interruptions[0])
    finished.clear()
    with pytest.raises(error):
        await asyncio.wait_for(Runner.run(desk, order), 5)
    assert payments == [40]
    assert printed == ["Refund #1 for $40"]

    if reopen:
        order = await RunState.from_string(desk, order.to_string())
    with pytest.raises(ModelBehaviorError, match="already executed") as retry:
        await Runner.run(desk, order)
    advice = str(retry.value)
    assert "new run can repeat the action" in advice
    assert "Check the affected system's records" in advice
    assert payments == [40]
    assert printed == ["Refund #1 for $40"]


@pytest.mark.asyncio
async def test_agent_as_tool_inherits_parent_run_config_when_not_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = Agent(name="inherits_config_agent")
    parent_run_config = RunConfig(model="gpt-4.1-mini")

    class DummyResult:
        def __init__(self) -> None:
            self.final_output = "ok"

    async def fake_run(
        cls,
        starting_agent,
        input,
        *,
        context,
        max_turns,
        hooks,
        run_config,
        previous_response_id,
        conversation_id,
        session,
    ):
        assert starting_agent is agent
        assert input == "hello"
        assert isinstance(context, ToolContext)
        assert run_config is parent_run_config
        assert context.run_config is parent_run_config
        return DummyResult()

    monkeypatch.setattr(Runner, "run", classmethod(fake_run))

    tool = agent.as_tool(
        tool_name="inherits_config_tool",
        tool_description="inherit config",
    )
    tool_context = ToolContext(
        context=None,
        tool_name="inherits_config_tool",
        tool_call_id="call_inherit",
        tool_arguments='{"input":"hello"}',
        run_config=parent_run_config,
    )

    output = await tool.on_invoke_tool(tool_context, '{"input":"hello"}')

    assert output == "ok"


@pytest.mark.asyncio
async def test_agent_as_tool_explicit_run_config_overrides_parent_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = Agent(name="override_config_agent")
    parent_run_config = RunConfig(model="gpt-4.1-mini")
    explicit_run_config = RunConfig(model="gpt-4.1")

    class DummyResult:
        def __init__(self) -> None:
            self.final_output = "ok"

    async def fake_run(
        cls,
        starting_agent,
        input,
        *,
        context,
        max_turns,
        hooks,
        run_config,
        previous_response_id,
        conversation_id,
        session,
    ):
        assert starting_agent is agent
        assert input == "hello"
        assert isinstance(context, ToolContext)
        assert run_config is explicit_run_config
        assert context.run_config is explicit_run_config
        return DummyResult()

    monkeypatch.setattr(Runner, "run", classmethod(fake_run))

    tool = agent.as_tool(
        tool_name="override_config_tool",
        tool_description="override config",
        run_config=explicit_run_config,
    )
    tool_context = ToolContext(
        context=None,
        tool_name="override_config_tool",
        tool_call_id="call_override",
        tool_arguments='{"input":"hello"}',
        run_config=parent_run_config,
    )

    output = await tool.on_invoke_tool(tool_context, '{"input":"hello"}')

    assert output == "ok"


@pytest.mark.asyncio
async def test_agent_as_tool_inherits_trace_include_sensitive_data_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = Agent(name="trace_config_agent")
    parent_run_config = RunConfig(trace_include_sensitive_data=False)

    class DummyResult:
        def __init__(self) -> None:
            self.final_output = "ok"

    async def fake_run(
        cls,
        starting_agent,
        input,
        *,
        context,
        max_turns,
        hooks,
        run_config,
        previous_response_id,
        conversation_id,
        session,
    ):
        assert starting_agent is agent
        assert input == "hello"
        assert isinstance(context, ToolContext)
        assert run_config is parent_run_config
        assert run_config.trace_include_sensitive_data is False
        return DummyResult()

    monkeypatch.setattr(Runner, "run", classmethod(fake_run))

    tool = agent.as_tool(
        tool_name="trace_config_tool",
        tool_description="inherits trace config",
    )
    tool_context = ToolContext(
        context=None,
        tool_name="trace_config_tool",
        tool_call_id="call_trace",
        tool_arguments='{"input":"hello"}',
        run_config=parent_run_config,
    )

    output = await tool.on_invoke_tool(tool_context, '{"input":"hello"}')

    assert output == "ok"


@pytest.mark.asyncio
async def test_agent_as_tool_structured_input_sets_tool_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Structured agent tools should capture input data and pass JSON to the nested run."""

    class TranslationInput(BaseModel):
        text: str
        source: str
        target: str

    agent = Agent(name="translator")
    tool = agent.as_tool(
        tool_name="translate",
        tool_description="Translate text",
        parameters=TranslationInput,
    )

    captured: dict[str, Any] = {}

    class DummyResult:
        def __init__(self) -> None:
            self.final_output = "ok"

    async def fake_run(
        cls,
        starting_agent,
        input,
        *,
        context,
        max_turns,
        hooks,
        run_config,
        previous_response_id,
        conversation_id,
        session,
    ):
        captured["input"] = input
        captured["context"] = context
        return DummyResult()

    monkeypatch.setattr(Runner, "run", classmethod(fake_run))

    run_context = RunContextWrapper({"locale": "en-US"})
    args = {"text": "hola", "source": "es", "target": "en"}
    tool_context = ToolContext(
        context=run_context.context,
        usage=run_context.usage,
        tool_name="translate",
        tool_call_id="call_structured",
        tool_arguments=json.dumps(args),
    )

    await tool.on_invoke_tool(tool_context, json.dumps(args))

    called_input = captured["input"]
    assert isinstance(called_input, str)
    assert json.loads(called_input) == args

    nested_context = captured["context"]
    assert isinstance(nested_context, ToolContext)
    assert nested_context.context is run_context.context
    assert nested_context.usage is run_context.usage
    assert nested_context.tool_input == args
    assert run_context.tool_input is None


@pytest.mark.parametrize("streamed", [False, True], ids=["non_streamed", "streamed"])
@pytest.mark.asyncio
async def test_agent_as_tool_lifecycle_hooks_receive_structured_input(streamed: bool) -> None:
    class Purchase(BaseModel):
        quantity: int
        unit_price: int

    starts: list[tuple[str, Any]] = []
    ends: list[tuple[str, Any, Any]] = []

    class PurchaseHooks(AgentHooks[Any]):
        async def on_start(self, context: AgentHookContext[Any], agent: Agent) -> None:
            starts.append((agent.name, context.tool_input))

        async def on_end(self, context: AgentHookContext[Any], agent: Agent, output: Any) -> None:
            ends.append((agent.name, context.tool_input, output))

    hooks = PurchaseHooks()
    calculator = Agent(
        name="Calculator", model=ScriptedModel([[get_text_message("50")]]), hooks=hooks
    )
    purchase = {"quantity": 2, "unit_price": 25}
    buyer = Agent(
        name="Buyer",
        model=ScriptedModel([[get_function_tool_call("calculate", json.dumps(purchase))]]),
        hooks=hooks,
        tools=[
            calculator.as_tool(
                "calculate",
                "Calculate the total",
                parameters=Purchase,
                on_stream=(lambda _event: None) if streamed else None,
            )
        ],
        tool_use_behavior="stop_on_first_tool",
    )

    await Runner.run(buyer, "Calculate the purchase total.")

    assert starts == [("Buyer", None), ("Calculator", purchase)]
    assert ends == [("Calculator", purchase, "50"), ("Buyer", None, "50")]


@pytest.mark.asyncio
async def test_agent_as_tool_clears_stale_tool_input_for_plain_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-structured agent tools should not inherit stale tool input."""

    agent = Agent(name="plain_agent")
    tool = agent.as_tool(
        tool_name="plain_tool",
        tool_description="Plain tool",
    )

    run_context = RunContextWrapper({"locale": "en-US"})
    run_context.tool_input = {"text": "bonjour"}

    tool_context = ToolContext(
        context=run_context.context,
        usage=run_context.usage,
        tool_name="plain_tool",
        tool_call_id="call_plain",
        tool_arguments='{"input": "hello"}',
    )
    tool_context.tool_input = run_context.tool_input

    class DummyResult:
        def __init__(self) -> None:
            self.final_output = "ok"

    async def fake_run(
        cls,
        starting_agent,
        input,
        *,
        context,
        max_turns,
        hooks,
        run_config,
        previous_response_id,
        conversation_id,
        session,
    ):
        assert isinstance(context, ToolContext)
        assert context.tool_input is None
        return DummyResult()

    monkeypatch.setattr(Runner, "run", classmethod(fake_run))

    await tool.on_invoke_tool(tool_context, '{"input": "hello"}')

    assert run_context.tool_input == {"text": "bonjour"}


@pytest.mark.asyncio
async def test_agent_as_tool_includes_schema_summary_with_descriptions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Schema descriptions should be summarized for structured inputs."""

    class TranslationInput(BaseModel):
        text: str = Field(description="Text to translate")
        target: str = Field(description="Target language")

    agent = Agent(name="summary_agent")
    tool = agent.as_tool(
        tool_name="summarize_schema",
        tool_description="Summary tool",
        parameters=TranslationInput,
    )

    captured: dict[str, Any] = {}

    class DummyResult:
        def __init__(self) -> None:
            self.final_output = "ok"

    async def fake_run(
        cls,
        starting_agent,
        input,
        *,
        context,
        max_turns,
        hooks,
        run_config,
        previous_response_id,
        conversation_id,
        session,
    ):
        captured["input"] = input
        return DummyResult()

    monkeypatch.setattr(Runner, "run", classmethod(fake_run))

    args = {"text": "hola", "target": "en"}
    tool_context = ToolContext(
        context=None,
        tool_name="summarize_schema",
        tool_call_id="call_summary",
        tool_arguments=json.dumps(args),
    )

    await tool.on_invoke_tool(tool_context, json.dumps(args))

    called_input = captured["input"]
    assert isinstance(called_input, str)
    assert "Input Schema Summary:" in called_input
    assert "text (string, required)" in called_input
    assert "Text to translate" in called_input
    assert "target (string, required)" in called_input
    assert "Target language" in called_input
    assert '"text": "hola"' in called_input
    assert '"target": "en"' in called_input


@pytest.mark.asyncio
async def test_agent_as_tool_supports_custom_input_builder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Custom input builders should supply nested input items."""

    class TranslationInput(BaseModel):
        text: str

    agent = Agent(name="builder_agent")
    builder_calls: list[StructuredToolInputBuilderOptions] = []
    custom_items = [{"role": "user", "content": "custom input"}]

    async def builder(options: StructuredToolInputBuilderOptions):
        builder_calls.append(options)
        return custom_items

    tool = agent.as_tool(
        tool_name="builder_tool",
        tool_description="Builder tool",
        parameters=TranslationInput,
        input_builder=builder,
    )

    class DummyResult:
        def __init__(self) -> None:
            self.final_output = "ok"

    async def fake_run(
        cls,
        starting_agent,
        input,
        *,
        context,
        max_turns,
        hooks,
        run_config,
        previous_response_id,
        conversation_id,
        session,
    ):
        assert input == custom_items
        return DummyResult()

    monkeypatch.setattr(Runner, "run", classmethod(fake_run))

    args = {"text": "hola"}
    tool_context = ToolContext(
        context=None,
        tool_name="builder_tool",
        tool_call_id="call_builder",
        tool_arguments=json.dumps(args),
    )

    await tool.on_invoke_tool(tool_context, json.dumps(args))

    assert builder_calls
    assert builder_calls[0]["params"] == args
    assert builder_calls[0]["summary"] is None
    assert builder_calls[0]["json_schema"] is None


@pytest.mark.asyncio
async def test_agent_as_tool_supports_falsey_callable_input_builder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class TranslationInput(BaseModel):
        text: str

    custom_items = [{"role": "user", "content": "custom input"}]

    class FalseyInputBuilder:
        def __bool__(self) -> bool:
            return False

        def __call__(self, _options: StructuredToolInputBuilderOptions):
            return custom_items

    agent = Agent(name="builder_agent")
    tool = agent.as_tool(
        tool_name="builder_tool",
        tool_description="Builder tool",
        parameters=TranslationInput,
        input_builder=FalseyInputBuilder(),
    )
    captured: dict[str, Any] = {}

    class DummyResult:
        def __init__(self) -> None:
            self.final_output = "ok"

    async def fake_run(
        cls,
        starting_agent,
        input,
        *,
        context,
        max_turns,
        hooks,
        run_config,
        previous_response_id,
        conversation_id,
        session,
    ):
        captured["input"] = input
        return DummyResult()

    monkeypatch.setattr(Runner, "run", classmethod(fake_run))

    args = {"text": "hola"}
    tool_context = ToolContext(
        context=None,
        tool_name="builder_tool",
        tool_call_id="call_builder",
        tool_arguments=json.dumps(args),
    )

    await tool.on_invoke_tool(tool_context, json.dumps(args))

    assert captured["input"] == custom_items


@pytest.mark.asyncio
async def test_agent_as_tool_rejects_invalid_builder_output() -> None:
    """Invalid builder output should surface as a tool error."""

    agent = Agent(name="invalid_builder_agent")

    def builder(_options):
        return 123

    tool = agent.as_tool(
        tool_name="invalid_builder_tool",
        tool_description="Invalid builder tool",
        input_builder=builder,
    )

    tool_context = ToolContext(
        context=None,
        tool_name="invalid_builder_tool",
        tool_call_id="call_invalid_builder",
        tool_arguments='{"input": "hi"}',
    )
    result = await tool.on_invoke_tool(tool_context, '{"input": "hi"}')

    assert result == "An error occurred while running the tool."


@pytest.mark.asyncio
async def test_agent_as_tool_includes_json_schema_when_requested(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """include_input_schema should embed the full JSON schema."""

    class TranslationInput(BaseModel):
        text: str = Field(description="Text to translate")
        target: str = Field(description="Target language")

    agent = Agent(name="schema_agent")
    tool = agent.as_tool(
        tool_name="schema_tool",
        tool_description="Schema tool",
        parameters=TranslationInput,
        include_input_schema=True,
    )

    captured: dict[str, Any] = {}

    class DummyResult:
        def __init__(self) -> None:
            self.final_output = "ok"

    async def fake_run(
        cls,
        starting_agent,
        input,
        *,
        context,
        max_turns,
        hooks,
        run_config,
        previous_response_id,
        conversation_id,
        session,
    ):
        captured["input"] = input
        return DummyResult()

    monkeypatch.setattr(Runner, "run", classmethod(fake_run))

    args = {"text": "hola", "target": "en"}
    tool_context = ToolContext(
        context=None,
        tool_name="schema_tool",
        tool_call_id="call_schema",
        tool_arguments=json.dumps(args),
    )

    await tool.on_invoke_tool(tool_context, json.dumps(args))

    called_input = captured["input"]
    assert isinstance(called_input, str)
    assert "Input JSON Schema:" in called_input
    assert '"properties"' in called_input
    assert '"text"' in called_input
    assert '"target"' in called_input


@pytest.mark.asyncio
async def test_agent_as_tool_ignores_input_schema_without_parameters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """include_input_schema should be ignored when no parameters are provided."""

    agent = Agent(name="default_schema_agent")
    tool = agent.as_tool(
        tool_name="default_schema_tool",
        tool_description="Default schema tool",
        include_input_schema=True,
    )

    captured: dict[str, Any] = {}

    class DummyResult:
        def __init__(self) -> None:
            self.final_output = "ok"

    async def fake_run(
        cls,
        starting_agent,
        input,
        *,
        context,
        max_turns,
        hooks,
        run_config,
        previous_response_id,
        conversation_id,
        session,
    ):
        captured["input"] = input
        return DummyResult()

    monkeypatch.setattr(Runner, "run", classmethod(fake_run))

    tool_context = ToolContext(
        context=None,
        tool_name="default_schema_tool",
        tool_call_id="call_default_schema",
        tool_arguments='{"input": "hello"}',
    )

    await tool.on_invoke_tool(tool_context, '{"input": "hello"}')

    assert captured["input"] == "hello"
    assert "properties" in tool.params_json_schema


@pytest.mark.asyncio
async def test_agent_as_tool_rejected_nested_approval_resumes_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rejected nested approvals should resume the pending run with rejection applied."""

    agent = Agent(name="outer")
    tool_call = make_function_tool_call(
        "outer_tool",
        call_id="outer-1",
        arguments='{"input": "hello"}',
    )
    tool_context = ToolContext(
        context=None,
        tool_name="outer_tool",
        tool_call_id="outer-1",
        tool_arguments=tool_call.arguments,
        tool_call=tool_call,
    )

    inner_call = make_function_tool_call("inner_tool", call_id="inner-1")
    approval_item = ToolApprovalItem(agent=agent, raw_item=inner_call)

    class DummyPendingResult:
        def __init__(self) -> None:
            self.interruptions = [approval_item]
            self.final_output = None

        def to_state(self) -> RunState:
            return resume_state

    class DummyResumedResult:
        def __init__(self) -> None:
            self.interruptions: list[ToolApprovalItem] = []
            self.final_output = "rejected"

    resume_state = make_state_with_interruptions(agent, [approval_item])
    pending_result = DummyPendingResult()
    record_agent_tool_run_result(tool_call, cast(Any, pending_result))
    tool_context.reject_tool(approval_item)

    resumed_result = DummyResumedResult()
    run_inputs: list[Any] = []

    async def run_resume(cls, /, starting_agent, input, **kwargs) -> DummyResumedResult:
        run_inputs.append(input)
        assert input is resume_state
        assert input._context is not None
        assert input._context.is_tool_approved("inner_tool", "inner-1") is False
        return resumed_result

    monkeypatch.setattr(Runner, "run", classmethod(run_resume))

    async def extractor(result: Any) -> str:
        assert result is resumed_result
        return "from_resume"

    tool = agent.as_tool(
        tool_name="outer_tool",
        tool_description="Outer agent tool",
        custom_output_extractor=extractor,
        is_enabled=True,
    )

    output = await tool.on_invoke_tool(tool_context, tool_call.arguments)

    assert output == "from_resume"
    assert run_inputs == [resume_state]


@pytest.mark.asyncio
async def test_agent_as_tool_cached_resume_rebinds_usage_to_outer_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cached nested resume must bill its post-resume turns on the outer run's usage.

    _copy_for_run_state now deep-copies usage so top-level checkpoints stay isolated.
    That also detaches the nested Agent.as_tool() resume checkpoint, so the cached
    resume path has to rebind usage onto the current outer ToolContext or the nested
    model turns go missing from the outer RunResult.
    """

    agent = Agent(name="outer")
    tool_call = make_function_tool_call(
        "outer_tool",
        call_id="outer-1",
        arguments='{"input": "hello"}',
    )
    tool_context = ToolContext(
        context=None,
        tool_name="outer_tool",
        tool_call_id="outer-1",
        tool_arguments=tool_call.arguments,
        tool_call=tool_call,
    )
    tool_context.usage.requests = 3

    class DummyState:
        def __init__(self, nested_context: ToolContext) -> None:
            self._context = nested_context
            self._agent_tool_continuation: str | None = None

    detached_context = ToolContext(
        context=None,
        tool_name=tool_call.name,
        tool_call_id=tool_call.call_id,
        tool_arguments=tool_call.arguments,
        tool_call=tool_call,
    )
    resume_state = DummyState(detached_context)
    assert resume_state._context.usage is not tool_context.usage

    # Store it as an in-flight resume checkpoint so the cached resume branch fires.
    record_agent_tool_resume_state(tool_call, cast(Any, resume_state))

    class DummyResumedResult:
        def __init__(self) -> None:
            self.interruptions: list[Any] = []
            self.final_output = "done"

    resumed_result = DummyResumedResult()
    seen_usage: list[Any] = []

    async def run_resume(cls, /, starting_agent, input, **kwargs) -> DummyResumedResult:
        assert input is resume_state
        # The rebind must land before the nested run so its turns accrue on the outer usage.
        seen_usage.append(input._context.usage)
        return resumed_result

    monkeypatch.setattr(Runner, "run", classmethod(run_resume))

    async def extractor(result: Any) -> str:
        assert result is resumed_result
        return "from_resume"

    tool = agent.as_tool(
        tool_name="outer_tool",
        tool_description="Outer agent tool",
        custom_output_extractor=extractor,
        is_enabled=True,
    )

    output = await tool.on_invoke_tool(tool_context, tool_call.arguments)

    assert output == "from_resume"
    assert seen_usage == [tool_context.usage]
    assert resume_state._context.usage is tool_context.usage


@pytest.mark.asyncio
async def test_agent_as_tool_wrapped_hosted_mcp_exact_decision_resumes_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = Agent(name="outer")
    tool_call = make_function_tool_call(
        "outer_tool",
        call_id="outer-1",
        arguments='{"input": "hello"}',
    )
    tool_context = ToolContext(
        context=None,
        tool_name="outer_tool",
        tool_call_id="outer-1",
        tool_arguments=tool_call.arguments,
        tool_call=tool_call,
    )
    approval_item = ToolApprovalItem(
        agent=agent,
        raw_item={
            "type": "hosted_tool_call",
            "provider_data": {
                "type": "mcp_approval_request",
                "id": "inner-1",
                "name": "lookup_account",
                "server_label": "accounts",
                "arguments": "{}",
            },
        },
        tool_name="lookup_account",
    )

    class DummyPendingResult:
        def __init__(self) -> None:
            self.interruptions = [approval_item]
            self.final_output = None

        def to_state(self) -> RunState:
            return resume_state

    class DummyResumedResult:
        def __init__(self) -> None:
            self.interruptions: list[ToolApprovalItem] = []
            self.final_output = "rejected"

    resume_state = make_state_with_interruptions(agent, [approval_item])
    pending_result = DummyPendingResult()
    record_agent_tool_run_result(tool_call, cast(Any, pending_result))
    tool_context.reject_tool(approval_item, rejection_message="exact denial")

    resumed_result = DummyResumedResult()

    async def run_resume(cls, /, starting_agent, input, **kwargs) -> DummyResumedResult:
        assert input is resume_state
        assert input._context is not None
        assert input._context.is_tool_approved("lookup_account", "inner-1") is False
        assert input._context.get_rejection_message("lookup_account", "inner-1") == "exact denial"
        return resumed_result

    monkeypatch.setattr(Runner, "run", classmethod(run_resume))
    tool = agent.as_tool(
        tool_name="outer_tool",
        tool_description="Outer agent tool",
        is_enabled=True,
    )

    output = await tool.on_invoke_tool(tool_context, tool_call.arguments)

    assert output == "rejected"


@pytest.mark.asyncio
async def test_agent_as_tool_namespaced_nested_always_approve_stays_permanent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Permanent namespaced approvals should carry into nested resumed runs."""

    agent = Agent(name="outer")
    tool_call = make_function_tool_call(
        "outer_tool",
        call_id="outer-1",
        arguments='{"input": "hello"}',
    )
    tool_context = ToolContext(
        context=None,
        tool_name="outer_tool",
        tool_call_id="outer-1",
        tool_arguments=tool_call.arguments,
        tool_call=tool_call,
    )

    inner_call = cast(
        Any,
        {
            "type": "function_call",
            "name": "lookup_account",
            "namespace": "billing",
            "call_id": "inner-1",
            "arguments": "{}",
        },
    )
    approval_item = ToolApprovalItem(agent=agent, raw_item=inner_call)

    class DummyPendingResult:
        def __init__(self) -> None:
            self.interruptions = [approval_item]
            self.final_output = None

        def to_state(self) -> RunState:
            return resume_state

    class DummyResumedResult:
        def __init__(self) -> None:
            self.interruptions: list[ToolApprovalItem] = []
            self.final_output = "approved"

    resume_state = make_state_with_interruptions(agent, [approval_item])
    pending_result = DummyPendingResult()
    record_agent_tool_run_result(tool_call, cast(Any, pending_result))
    tool_context.approve_tool(approval_item, always_approve=True)

    resumed_result = DummyResumedResult()
    run_inputs: list[Any] = []

    async def run_resume(cls, /, starting_agent, input, **kwargs) -> DummyResumedResult:
        run_inputs.append(input)
        assert input is resume_state
        assert input._context is not None
        assert input._context.is_tool_approved("billing.lookup_account", "inner-1") is True
        assert input._context.is_tool_approved("billing.lookup_account", "inner-2") is True
        return resumed_result

    monkeypatch.setattr(Runner, "run", classmethod(run_resume))

    tool = agent.as_tool(
        tool_name="outer_tool",
        tool_description="Outer agent tool",
        is_enabled=True,
    )

    output = await tool.on_invoke_tool(tool_context, tool_call.arguments)

    assert output == "approved"
    assert run_inputs == [resume_state]


@pytest.mark.parametrize("clone_approval_item", [False, True], ids=["exact", "clone"])
@pytest.mark.parametrize("approve", [True, False], ids=["approve", "reject"])
def test_agent_as_tool_tool_context_ambiguous_approval_identity_fails_closed(
    approve: bool,
    clone_approval_item: bool,
) -> None:
    """A direct ToolContext decision must not guess between current and nested scopes."""
    agent = Agent(name="Agent")
    outer_call = make_function_tool_call("nested_agent_tool", call_id="outer-nested")
    current_call = make_function_tool_call("sensitive", call_id="shared")
    current_approval = ToolApprovalItem(agent=agent, raw_item=current_call)
    nested_approval = (
        ToolApprovalItem(agent=agent, raw_item=current_call.model_copy(deep=True))
        if clone_approval_item
        else current_approval
    )
    tool_context = ToolContext(
        context=None,
        tool_name=outer_call.name,
        tool_call_id=outer_call.call_id,
        tool_arguments=outer_call.arguments,
        tool_call=outer_call,
    )
    tool_context._tool_invocation_status(current_call)  # noqa: SLF001

    class DummyPendingResult:
        interruptions = [nested_approval]

        def to_state(self) -> RunState:
            return resume_state

    resume_state = make_state_with_interruptions(agent, [nested_approval])
    record_agent_tool_run_result(
        outer_call,
        cast(Any, DummyPendingResult()),
        scope_id=get_agent_tool_state_scope(tool_context),
    )

    with pytest.raises(UserError, match="current run and a nested agent-tool run"):
        if approve:
            tool_context.approve_tool(current_approval)
        else:
            tool_context.reject_tool(current_approval)

    assert (
        tool_context.get_approval_status(
            "sensitive",
            "shared",
            existing_pending=current_approval,
        )
        is None
    )
    assert resume_state._context is not None
    assert (
        resume_state._context.get_approval_status(
            "sensitive",
            "shared",
            existing_pending=nested_approval,
        )
        is None
    )


@pytest.mark.parametrize("streamed", [False, True], ids=["non_streamed", "streamed"])
@pytest.mark.asyncio
async def test_agent_as_tool_resume_survives_cancellation_after_nested_output_commit(
    streamed: bool,
) -> None:
    tool_attempts: list[str] = []
    nested_model_waiting = asyncio.Event()
    keep_nested_model_waiting = asyncio.Event()

    class BlockingSecondModel(ScriptedModel):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.response_calls = 0

        async def get_response(self, *args: Any, **kwargs: Any) -> ModelResponse:
            self.response_calls += 1
            if self.response_calls == 2:
                nested_model_waiting.set()
                await keep_nested_model_waiting.wait()
            return await super().get_response(*args, **kwargs)

    @function_tool(needs_approval=True, failure_error_function=None)
    async def sensitive() -> str:
        tool_attempts.append("ran")
        return "inner value"

    inner_model = BlockingSecondModel(
        steps=[[get_function_tool_call("sensitive", "{}", call_id="inner_call")]]
    )
    inner_model.enqueue([get_text_message("inner done")])
    inner_agent = Agent(name="inner", model=inner_model, tools=[sensitive])
    nested_tool = inner_agent.as_tool(
        tool_name="delegate",
        tool_description="Delegate",
    )
    outer_model = ScriptedModel(
        steps=[
            [
                get_function_tool_call(
                    "delegate",
                    '{"input":"hi"}',
                    call_id="outer_call",
                )
            ]
        ]
    )
    outer_model.enqueue([get_text_message("outer done")])
    outer_agent = Agent(name="outer", model=outer_model, tools=[nested_tool])

    async def run_outer(input_value: Any) -> RunResult | RunResultStreaming:
        if not streamed:
            return await Runner.run(outer_agent, input_value)
        result = Runner.run_streamed(outer_agent, input_value)
        async for _event in result.stream_events():
            pass
        return result

    interrupted = await run_outer("go")
    state = interrupted.to_state()
    state.approve(interrupted.interruptions[0])

    resume_task = asyncio.create_task(run_outer(state))
    await nested_model_waiting.wait()
    assert tool_attempts == ["ran"]
    assert inner_model.response_calls == 2

    resume_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await resume_task

    result = await run_outer(state)

    assert result.final_output == "outer done"
    assert tool_attempts == ["ran"]
    assert inner_model.response_calls == 3


@pytest.mark.parametrize(
    ("approve", "sticky", "legacy_sticky", "expected_followup"),
    [
        (True, True, False, True),
        (False, True, False, False),
        (True, False, True, None),
        (False, False, True, None),
    ],
)
@pytest.mark.asyncio
async def test_agent_as_tool_hosted_mcp_nested_sticky_decision_stays_scoped(
    monkeypatch: pytest.MonkeyPatch,
    approve: bool,
    sticky: bool,
    legacy_sticky: bool,
    expected_followup: bool | None,
) -> None:
    agent = Agent(name="outer")
    tool_call = make_function_tool_call(
        "outer_tool",
        call_id="outer-1",
        arguments='{"input": "hello"}',
    )
    tool_context = ToolContext(
        context=None,
        tool_name="outer_tool",
        tool_call_id="outer-1",
        tool_arguments=tool_call.arguments,
        tool_call=tool_call,
    )
    approval_item = ToolApprovalItem(
        agent=agent,
        raw_item=McpApprovalRequest(
            id="inner-1",
            type="mcp_approval_request",
            server_label="server-a",
            arguments="{}",
            name="lookup_account",
        ),
    )

    class DummyPendingResult:
        def __init__(self) -> None:
            self.interruptions = [approval_item]
            self.final_output = None

        def to_state(self) -> RunState:
            return resume_state

    class DummyResumedResult:
        def __init__(self) -> None:
            self.interruptions: list[ToolApprovalItem] = []
            self.final_output = "resumed"

    resume_state = make_state_with_interruptions(agent, [approval_item])
    pending_result = DummyPendingResult()
    record_agent_tool_run_result(tool_call, cast(Any, pending_result))
    if legacy_sticky:
        tool_context._rebuild_approvals(  # noqa: SLF001
            {
                "lookup_account": {
                    "approved": approve,
                    "rejected": [] if approve else True,
                    "sticky_rejection_message": None if approve else "legacy denial",
                }
            }
        )
        tool_context._allow_legacy_approval_binding_reconstruction = True
    if approve:
        tool_context.approve_tool(approval_item, always_approve=sticky)
    else:
        tool_context.reject_tool(
            approval_item,
            always_reject=sticky,
            rejection_message="server-a denied",
        )

    resumed_result = DummyResumedResult()

    async def run_resume(cls, /, starting_agent, input, **kwargs) -> DummyResumedResult:
        assert input is resume_state
        assert input._context is not None
        assert (
            input._context.get_approval_status(
                "lookup_account",
                "inner-1",
                existing_pending=approval_item,
            )
            is approve
        )
        original_message = None if approve else "server-a denied"
        assert (
            input._context.get_rejection_message(
                "lookup_account",
                "inner-1",
                existing_pending=approval_item,
            )
            == original_message
        )
        followup = ToolApprovalItem(
            agent=agent,
            raw_item=McpApprovalRequest(
                id="inner-2",
                type="mcp_approval_request",
                server_label="server-a",
                arguments="{}",
                name="lookup_account",
            ),
        )
        assert (
            input._context.get_approval_status(
                "lookup_account",
                "inner-2",
                existing_pending=followup,
            )
            is expected_followup
        )
        expected_message = "server-a denied" if expected_followup is False else None
        assert (
            input._context.get_rejection_message(
                "lookup_account",
                "inner-2",
                existing_pending=followup,
            )
            == expected_message
        )
        return resumed_result

    monkeypatch.setattr(Runner, "run", classmethod(run_resume))
    tool = agent.as_tool(
        tool_name="outer_tool",
        tool_description="Outer agent tool",
        is_enabled=True,
    )

    output = await tool.on_invoke_tool(tool_context, tool_call.arguments)

    assert output == "resumed"


@pytest.mark.asyncio
async def test_agent_as_tool_deferred_legacy_nested_approval_requires_fresh_decision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Legacy deferred grants require a fresh owner-bound decision before nested resume."""

    agent = Agent(name="outer")
    tool_call = make_function_tool_call(
        "outer_tool",
        call_id="outer-1",
        arguments='{"input": "hello"}',
    )
    tool_context = ToolContext(
        context=None,
        tool_name="outer_tool",
        tool_call_id="outer-1",
        tool_arguments=tool_call.arguments,
        tool_call=tool_call,
    )

    inner_call = cast(
        Any,
        {
            "type": "function_call",
            "name": "get_weather",
            "namespace": "get_weather",
            "call_id": "inner-1",
            "arguments": "{}",
        },
    )
    approval_item = ToolApprovalItem(
        agent=agent,
        raw_item=inner_call,
        tool_lookup_key=("deferred_top_level", "get_weather"),
    )

    class DummyPendingResult:
        def __init__(self) -> None:
            self.interruptions = [approval_item]
            self.final_output = None

        def to_state(self) -> RunState:
            return resume_state

    class DummyResumedResult:
        def __init__(self) -> None:
            self.interruptions: list[ToolApprovalItem] = []
            self.final_output = "approved"

    tool_context._approvals["get_weather.get_weather"] = _ApprovalRecord(
        default_decision=True,
    )
    tool_context._allow_legacy_approval_binding_reconstruction = True
    resume_state = make_state_with_interruptions(agent, [approval_item])
    pending_result = DummyPendingResult()
    record_agent_tool_run_result(tool_call, cast(Any, pending_result))

    resumed_result = DummyResumedResult()
    run_inputs: list[Any] = []

    async def run_resume(cls, /, starting_agent, input, **kwargs) -> DummyResumedResult:
        run_inputs.append(input)
        assert input is resume_state
        assert input._context is not None
        followup_item = ToolApprovalItem(
            agent=agent,
            raw_item={
                "type": "function_call",
                "name": "get_weather",
                "namespace": "get_weather",
                "call_id": "inner-2",
                "arguments": "{}",
            },
            tool_lookup_key=("deferred_top_level", "get_weather"),
        )
        assert (
            input._context.get_approval_status(
                "get_weather",
                "inner-1",
                tool_namespace="get_weather",
                existing_pending=approval_item,
            )
            is True
        )
        assert (
            input._context.get_approval_status(
                "get_weather",
                "inner-2",
                tool_namespace="get_weather",
                existing_pending=followup_item,
            )
            is True
        )
        return resumed_result

    monkeypatch.setattr(Runner, "run", classmethod(run_resume))

    tool = agent.as_tool(
        tool_name="outer_tool",
        tool_description="Outer agent tool",
        is_enabled=True,
    )

    output = await tool.on_invoke_tool(tool_context, tool_call.arguments)

    assert output is None
    assert run_inputs == []
    tool_context.approve_tool(approval_item, always_approve=True)
    output = await tool.on_invoke_tool(tool_context, tool_call.arguments)
    assert output == "approved"
    assert run_inputs == [resume_state]


@pytest.mark.asyncio
async def test_agent_as_tool_preserves_scope_for_nested_tool_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nested ToolContext instances should inherit the parent tool-state scope."""

    class DummyResult:
        def __init__(self) -> None:
            self.final_output = "ok"
            self.interruptions: list[ToolApprovalItem] = []

    scope_id = "resume-scope"
    agent = Agent(name="scope-agent")
    tool = agent.as_tool(tool_name="scope_tool", tool_description="Scope tool")

    async def fake_run(cls, /, starting_agent, input, **kwargs) -> DummyResult:
        del cls, starting_agent, input
        nested_context = kwargs.get("context")
        assert isinstance(nested_context, ToolContext)
        assert get_agent_tool_state_scope(nested_context) == scope_id
        return DummyResult()

    monkeypatch.setattr(Runner, "run", classmethod(fake_run))

    tool_context = ToolContext(
        context=None,
        tool_name="scope_tool",
        tool_call_id="scope-call",
        tool_arguments='{"input":"hello"}',
    )
    set_agent_tool_state_scope(tool_context, scope_id)

    output = await tool.on_invoke_tool(tool_context, '{"input":"hello"}')
    assert output == "ok"


@pytest.mark.asyncio
async def test_agent_as_tool_preserves_namespace_for_nested_tool_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nested ToolContext instances should preserve the parent tool namespace."""

    class DummyResult:
        def __init__(self) -> None:
            self.final_output = "ok"
            self.interruptions: list[ToolApprovalItem] = []

    agent = Agent(name="namespace-agent")
    tool = tool_namespace(
        name="billing",
        description="Billing tools",
        tools=[agent.as_tool(tool_name="lookup_account", tool_description="Lookup account")],
    )[0]

    async def fake_run(cls, /, starting_agent, input, **kwargs) -> DummyResult:
        del cls, starting_agent, input
        nested_context = kwargs.get("context")
        assert isinstance(nested_context, ToolContext)
        assert nested_context.tool_namespace == "billing"
        assert nested_context.qualified_tool_name == "billing.lookup_account"
        return DummyResult()

    monkeypatch.setattr(Runner, "run", classmethod(fake_run))

    tool_call = make_function_tool_call(
        "lookup_account",
        call_id="lookup-call",
        arguments='{"input":"hello"}',
        namespace="billing",
    )
    tool_context = ToolContext(
        context=None,
        tool_name="lookup_account",
        tool_call_id="lookup-call",
        tool_arguments=tool_call.arguments,
        tool_call=tool_call,
        tool_namespace="billing",
    )

    output = await tool.on_invoke_tool(tool_context, tool_call.arguments)
    assert output == "ok"


@pytest.mark.asyncio
async def test_agent_as_tool_preserves_scope_for_nested_run_context_wrapper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nested RunContextWrapper instances should inherit the parent tool-state scope."""

    class Params(BaseModel):
        text: str

    class DummyResult:
        def __init__(self) -> None:
            self.final_output = "ok"
            self.interruptions: list[ToolApprovalItem] = []

    scope_id = "resume-scope-wrapper"
    agent = Agent(name="scope-agent-wrapper")
    tool = agent.as_tool(
        tool_name="scope_tool_wrapper",
        tool_description="Scope tool wrapper",
        parameters=Params,
    )

    async def fake_run(cls, /, starting_agent, input, **kwargs) -> DummyResult:
        del cls, starting_agent, input
        nested_context = kwargs.get("context")
        assert isinstance(nested_context, RunContextWrapper)
        assert get_agent_tool_state_scope(nested_context) == scope_id
        return DummyResult()

    monkeypatch.setattr(Runner, "run", classmethod(fake_run))

    parent_context = RunContextWrapper(context={"key": "value"})
    set_agent_tool_state_scope(parent_context, scope_id)

    output = await tool.on_invoke_tool(cast(Any, parent_context), '{"text":"hello"}')
    assert output == "ok"


@pytest.mark.asyncio
async def test_agent_as_tool_streams_events_with_on_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = Agent(name="streamer")
    stream_events = [
        RawResponsesStreamEvent(data=cast(Any, {"type": "response_started"})),
        RawResponsesStreamEvent(data=cast(Any, {"type": "output_text_delta", "delta": "hi"})),
    ]

    class DummyStreamingResult:
        def __init__(self) -> None:
            self.final_output = "streamed output"
            self.current_agent = agent

        async def stream_events(self):
            for ev in stream_events:
                yield ev

    run_calls: list[dict[str, Any]] = []

    def fake_run_streamed(
        cls,
        starting_agent,
        input,
        *,
        context,
        max_turns,
        hooks,
        run_config,
        previous_response_id,
        auto_previous_response_id=False,
        conversation_id,
        session,
    ):
        run_calls.append(
            {
                "starting_agent": starting_agent,
                "input": input,
                "context": context,
                "max_turns": max_turns,
                "hooks": hooks,
                "run_config": run_config,
                "previous_response_id": previous_response_id,
                "conversation_id": conversation_id,
                "session": session,
            }
        )
        return DummyStreamingResult()

    async def unexpected_run(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("Runner.run should not be called when on_stream is provided.")

    monkeypatch.setattr(Runner, "run_streamed", classmethod(fake_run_streamed))
    monkeypatch.setattr(Runner, "run", classmethod(unexpected_run))

    received_events: list[AgentToolStreamEvent] = []

    async def on_stream(payload: AgentToolStreamEvent) -> None:
        received_events.append(payload)

    tool_call = ResponseFunctionToolCall(
        id="call_123",
        arguments='{"input": "run streaming"}',
        call_id="call-123",
        name="stream_tool",
        type="function_call",
    )

    tool = agent.as_tool(
        tool_name="stream_tool",
        tool_description="Streams events",
        on_stream=on_stream,
    )

    tool_context = ToolContext(
        context=None,
        tool_name="stream_tool",
        tool_call_id=tool_call.call_id,
        tool_arguments=tool_call.arguments,
        tool_call=tool_call,
    )
    output = await tool.on_invoke_tool(tool_context, '{"input": "run streaming"}')

    assert output == "streamed output"
    assert len(received_events) == len(stream_events)
    assert received_events[0]["agent"] is agent
    assert received_events[0]["tool_call"] is tool_call
    assert received_events[0]["event"] == stream_events[0]
    assert run_calls[0]["input"] == "run streaming"


@pytest.mark.asyncio
async def test_agent_as_tool_streaming_updates_agent_on_handoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first_agent = Agent(name="primary")
    handed_off_agent = Agent(name="delegate")

    events = [
        AgentUpdatedStreamEvent(new_agent=first_agent),
        RawResponsesStreamEvent(data=cast(Any, {"type": "response_started"})),
        AgentUpdatedStreamEvent(new_agent=handed_off_agent),
        RawResponsesStreamEvent(data=cast(Any, {"type": "output_text_delta", "delta": "hello"})),
    ]

    class DummyStreamingResult:
        def __init__(self) -> None:
            self.final_output = "delegated output"
            self.current_agent = first_agent

        async def stream_events(self):
            for ev in events:
                yield ev

    def fake_run_streamed(
        cls,
        starting_agent,
        input,
        *,
        context,
        max_turns,
        hooks,
        run_config,
        previous_response_id,
        auto_previous_response_id=False,
        conversation_id,
        session,
    ):
        return DummyStreamingResult()

    monkeypatch.setattr(Runner, "run_streamed", classmethod(fake_run_streamed))
    monkeypatch.setattr(
        Runner,
        "run",
        classmethod(lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("no run"))),
    )

    seen_agents: list[Agent[Any]] = []

    async def on_stream(payload: AgentToolStreamEvent) -> None:
        seen_agents.append(payload["agent"])

    tool = first_agent.as_tool(
        tool_name="delegate_tool",
        tool_description="Streams handoff events",
        on_stream=on_stream,
    )

    tool_call = ResponseFunctionToolCall(
        id="call_delegate",
        arguments='{"input": "handoff"}',
        call_id="call-delegate",
        name="delegate_tool",
        type="function_call",
    )
    tool_context = ToolContext(
        context=None,
        tool_name="delegate_tool",
        tool_call_id=tool_call.call_id,
        tool_arguments=tool_call.arguments,
        tool_call=tool_call,
    )

    output = await tool.on_invoke_tool(tool_context, '{"input": "handoff"}')

    assert output == "delegated output"
    assert seen_agents == [first_agent, first_agent, handed_off_agent, handed_off_agent]


@pytest.mark.asyncio
async def test_agent_as_tool_streaming_works_with_custom_extractor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = Agent(name="streamer")
    stream_events = [RawResponsesStreamEvent(data=cast(Any, {"type": "response_started"}))]
    streamed_instance = RunResultStreaming(
        input="stream please",
        new_items=[],
        raw_responses=[],
        final_output="raw output",
        input_guardrail_results=[],
        output_guardrail_results=[],
        tool_input_guardrail_results=[],
        tool_output_guardrail_results=[],
        context_wrapper=ToolContext(
            context=None,
            tool_name="stream_tool",
            tool_call_id="call-abc",
            tool_arguments='{"input": "stream please"}',
        ),
        current_agent=agent,
        current_turn=0,
        max_turns=1,
        _current_agent_output_schema=None,
        trace=None,
    )
    streamed_instance._event_queue.put_nowait(stream_events[0])
    streamed_instance.is_complete = True

    def fake_run_streamed(
        cls,
        starting_agent,
        input,
        *,
        context,
        max_turns,
        hooks,
        run_config,
        previous_response_id,
        auto_previous_response_id=False,
        conversation_id,
        session,
    ):
        return streamed_instance

    async def unexpected_run(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("Runner.run should not be called when on_stream is provided.")

    monkeypatch.setattr(Runner, "run_streamed", classmethod(fake_run_streamed))
    monkeypatch.setattr(Runner, "run", classmethod(unexpected_run))

    received: list[Any] = []

    async def extractor(result) -> str:
        received.append(result)
        return "custom value"

    callbacks: list[Any] = []

    async def on_stream(payload: AgentToolStreamEvent) -> None:
        callbacks.append(payload["event"])

    tool_call = ResponseFunctionToolCall(
        id="call_abc",
        arguments='{"input": "stream please"}',
        call_id="call-abc",
        name="stream_tool",
        type="function_call",
    )

    tool = agent.as_tool(
        tool_name="stream_tool",
        tool_description="Streams events",
        custom_output_extractor=extractor,
        on_stream=on_stream,
    )

    tool_context = ToolContext(
        context=None,
        tool_name="stream_tool",
        tool_call_id=tool_call.call_id,
        tool_arguments=tool_call.arguments,
        tool_call=tool_call,
    )
    output = await tool.on_invoke_tool(tool_context, '{"input": "stream please"}')

    assert output == "custom value"
    assert received == [streamed_instance]
    assert callbacks == stream_events


@pytest.mark.asyncio
async def test_agent_as_tool_streaming_settles_multi_segment_text_output() -> None:
    agent = Agent(
        name="streamer",
        model=ScriptedModel(
            steps=[
                [
                    ResponseOutputMessage(
                        id="msg_multi_segment",
                        role="assistant",
                        status="completed",
                        type="message",
                        content=[
                            ResponseOutputText(
                                annotations=[],
                                text="first ",
                                type="output_text",
                                logprobs=[],
                            ),
                            ResponseOutputText(
                                annotations=[],
                                text="second",
                                type="output_text",
                                logprobs=[],
                            ),
                        ],
                    )
                ]
            ]
        ),
    )

    async def on_stream(payload: AgentToolStreamEvent) -> None:
        del payload

    tool_call = ResponseFunctionToolCall(
        id="call_settle_text",
        arguments='{"input": "go"}',
        call_id="call-settle-text",
        name="stream_tool",
        type="function_call",
    )

    tool = agent.as_tool(
        tool_name="stream_tool",
        tool_description="Streams events",
        on_stream=on_stream,
    )

    tool_context = ToolContext(
        context=None,
        tool_name="stream_tool",
        tool_call_id=tool_call.call_id,
        tool_arguments=tool_call.arguments,
        tool_call=tool_call,
    )

    output = await tool.on_invoke_tool(tool_context, '{"input": "go"}')

    assert output == "first second"


@pytest.mark.asyncio
async def test_agent_as_tool_streaming_settles_multi_segment_structured_output() -> None:
    class StructuredOutput(BaseModel):
        answer: str

    agent = Agent(
        name="streamer",
        model=ScriptedModel(
            steps=[
                [
                    ResponseOutputMessage(
                        id="msg_multi_segment_structured",
                        role="assistant",
                        status="completed",
                        type="message",
                        content=[
                            ResponseOutputText(
                                annotations=[],
                                text='{"answer":"str',
                                type="output_text",
                                logprobs=[],
                            ),
                            ResponseOutputText(
                                annotations=[],
                                text='uctured"}',
                                type="output_text",
                                logprobs=[],
                            ),
                        ],
                    )
                ]
            ]
        ),
        output_type=StructuredOutput,
    )

    async def on_stream(payload: AgentToolStreamEvent) -> None:
        del payload

    tool_call = ResponseFunctionToolCall(
        id="call_settle_structured",
        arguments='{"input": "go"}',
        call_id="call-settle-structured",
        name="stream_tool",
        type="function_call",
    )

    tool = agent.as_tool(
        tool_name="stream_tool",
        tool_description="Streams events",
        on_stream=on_stream,
    )

    tool_context = ToolContext(
        context=None,
        tool_name="stream_tool",
        tool_call_id=tool_call.call_id,
        tool_arguments=tool_call.arguments,
        tool_call=tool_call,
    )

    output = await tool.on_invoke_tool(tool_context, '{"input": "go"}')

    assert output == StructuredOutput(answer="structured")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("server", "tool_name"),
    [
        pytest.param(
            "cancelled",
            "cancel_tool",
            id="mcp-cancellation",
        ),
        pytest.param(
            "error",
            "error_tool",
            id="mcp-error",
        ),
    ],
)
async def test_agent_as_tool_streaming_settles_final_text_after_nested_mcp_failure(
    server: str,
    tool_name: str,
) -> None:
    class CancelledNestedMCPServer(FakeMCPServer):
        async def call_tool(
            self,
            tool_name: str,
            arguments: dict[str, Any] | None,
            meta: dict[str, Any] | None = None,
        ):
            self.tool_calls.append(tool_name)
            del arguments, meta
            raise asyncio.CancelledError("synthetic nested mcp cancellation")

    class ErrorNestedMCPServer(FakeMCPServer):
        async def call_tool(
            self,
            tool_name: str,
            arguments: dict[str, Any] | None,
            meta: dict[str, Any] | None = None,
        ):
            self.tool_calls.append(tool_name)
            del arguments, meta
            raise create_mcp_error(-32000, "synthetic upstream 422")

    nested_server: FakeMCPServer
    if server == "cancelled":
        nested_server = CancelledNestedMCPServer()
    else:
        nested_server = ErrorNestedMCPServer()
    nested_server.add_tool(tool_name, {})

    agent = Agent(
        name="streamer",
        model=ScriptedModel(),
        mcp_servers=[nested_server],
    )
    cast(ScriptedModel, agent.model).extend(
        [
            [get_function_tool_call(tool_name, "{}")],
            [
                ResponseOutputMessage(
                    id=f"msg_after_{server}_failure",
                    role="assistant",
                    status="completed",
                    type="message",
                    content=[
                        ResponseOutputText(
                            annotations=[],
                            text="first ",
                            type="output_text",
                            logprobs=[],
                        ),
                        ResponseOutputText(
                            annotations=[],
                            text="second",
                            type="output_text",
                            logprobs=[],
                        ),
                    ],
                )
            ],
        ]
    )

    async def on_stream(payload: AgentToolStreamEvent) -> None:
        del payload

    tool_call = ResponseFunctionToolCall(
        id=f"call_nested_{server}",
        arguments='{"input": "go"}',
        call_id=f"call-nested-{server}",
        name="stream_tool",
        type="function_call",
    )

    tool = agent.as_tool(
        tool_name="stream_tool",
        tool_description="Streams events",
        on_stream=on_stream,
    )

    tool_context = ToolContext(
        context=None,
        tool_name="stream_tool",
        tool_call_id=tool_call.call_id,
        tool_arguments=tool_call.arguments,
        tool_call=tool_call,
    )

    output = await tool.on_invoke_tool(tool_context, '{"input": "go"}')

    assert nested_server.tool_calls == [tool_name]
    assert output == "first second"


@pytest.mark.asyncio
async def test_agent_as_tool_streaming_reraises_parent_cancellation_without_waiting_for_handler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = Agent(name="streamer")
    stream_event = RawResponsesStreamEvent(data=cast(Any, {"type": "response_started"}))
    handler_started = asyncio.Event()
    release_handler = asyncio.Event()

    class DummyStreamingResult:
        def __init__(self) -> None:
            self.final_output = ""
            self.current_agent = agent
            self.new_items: list[Any] = []
            self.raw_responses = [
                ModelResponse(
                    output=[get_text_message("Recovered nested summary")],
                    usage=Usage(),
                    response_id="resp_nested",
                )
            ]
            self.run_loop_task = asyncio.create_task(asyncio.sleep(0))

        def cancel(self) -> None:
            self.run_loop_task.cancel()

        async def stream_events(self):
            yield stream_event
            await asyncio.sleep(60)

    streaming_result = DummyStreamingResult()
    await streaming_result.run_loop_task

    def fake_run_streamed(
        cls,
        starting_agent,
        input,
        *,
        context,
        max_turns,
        hooks,
        run_config,
        previous_response_id,
        auto_previous_response_id=False,
        conversation_id,
        session,
    ):
        return streaming_result

    async def unexpected_run(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("Runner.run should not be called when on_stream is provided.")

    monkeypatch.setattr(Runner, "run_streamed", classmethod(fake_run_streamed))
    monkeypatch.setattr(Runner, "run", classmethod(unexpected_run))

    async def on_stream(payload: AgentToolStreamEvent) -> None:
        assert payload["event"] is stream_event
        handler_started.set()
        await release_handler.wait()

    tool_call = ResponseFunctionToolCall(
        id="call_cancelled",
        arguments='{"input": "recover"}',
        call_id="call-cancelled",
        name="stream_tool",
        type="function_call",
    )

    tool = agent.as_tool(
        tool_name="stream_tool",
        tool_description="Streams events",
        on_stream=on_stream,
    )

    tool_context = ToolContext(
        context=None,
        tool_name="stream_tool",
        tool_call_id=tool_call.call_id,
        tool_arguments=tool_call.arguments,
        tool_call=tool_call,
    )

    async def _invoke_tool() -> Any:
        return await tool.on_invoke_tool(tool_context, '{"input": "recover"}')

    invoke_task: asyncio.Task[Any] = asyncio.create_task(_invoke_tool())
    await asyncio.wait_for(handler_started.wait(), timeout=1.0)
    invoke_task.cancel()

    try:
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(invoke_task, timeout=1.0)
    finally:
        release_handler.set()
        with contextlib.suppress(asyncio.CancelledError):
            await invoke_task


@pytest.mark.asyncio
async def test_agent_as_tool_streaming_extractor_can_access_agent_tool_invocation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = Agent(name="streaming_tool_context_agent")
    stream_event = RawResponsesStreamEvent(data=cast(Any, {"type": "response_started"}))
    streamed_instance = RunResultStreaming(
        input="go",
        new_items=[],
        raw_responses=[],
        final_output="raw output",
        input_guardrail_results=[],
        output_guardrail_results=[],
        tool_input_guardrail_results=[],
        tool_output_guardrail_results=[],
        context_wrapper=ToolContext(
            context=None,
            tool_name="stream_tool",
            tool_call_id="call-stream-123",
            tool_arguments='{"input": "go"}',
        ),
        current_agent=agent,
        current_turn=0,
        max_turns=1,
        _current_agent_output_schema=None,
        trace=None,
    )
    streamed_instance._event_queue.put_nowait(stream_event)
    streamed_instance.is_complete = True

    def fake_run_streamed(
        cls,
        /,
        starting_agent,
        input,
        **kwargs,
    ) -> RunResultStreaming:
        del cls, starting_agent, input, kwargs
        return streamed_instance

    async def unexpected_run(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("Runner.run should not be called when on_stream is provided.")

    monkeypatch.setattr(Runner, "run_streamed", classmethod(fake_run_streamed))
    monkeypatch.setattr(Runner, "run", classmethod(unexpected_run))

    received_call_id: str | None = None

    async def extractor(result: RunResult | RunResultStreaming) -> str:
        nonlocal received_call_id
        invocation = result.agent_tool_invocation
        assert invocation is not None
        received_call_id = invocation.tool_call_id
        assert invocation.tool_name == "stream_tool"
        assert invocation.tool_arguments == '{"input": "go"}'
        return "custom value"

    async def on_stream(payload: AgentToolStreamEvent) -> None:
        del payload

    tool = agent.as_tool(
        tool_name="stream_tool",
        tool_description="Streams events",
        custom_output_extractor=extractor,
        on_stream=on_stream,
    )

    tool_context = ToolContext(
        context=None,
        tool_name="stream_tool",
        tool_call_id="call-stream-123",
        tool_arguments='{"input": "go"}',
    )
    output = await tool.on_invoke_tool(tool_context, '{"input": "go"}')

    assert output == "custom value"
    assert received_call_id == "call-stream-123"


@pytest.mark.asyncio
async def test_agent_as_tool_streaming_accepts_sync_handler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = Agent(name="sync_handler_agent")

    class DummyStreamingResult:
        def __init__(self) -> None:
            self.final_output = "ok"
            self.current_agent = agent

        async def stream_events(self):
            yield RawResponsesStreamEvent(data=cast(Any, {"type": "response_started"}))

    monkeypatch.setattr(
        Runner, "run_streamed", classmethod(lambda *args, **kwargs: DummyStreamingResult())
    )
    monkeypatch.setattr(
        Runner,
        "run",
        classmethod(lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("no run"))),
    )

    calls: list[str] = []

    def sync_handler(event: AgentToolStreamEvent) -> None:
        calls.append(event["event"].type)

    tool_call = ResponseFunctionToolCall(
        id="call_sync",
        arguments='{"input": "go"}',
        call_id="call-sync",
        name="sync_tool",
        type="function_call",
    )

    tool = agent.as_tool(
        tool_name="sync_tool",
        tool_description="Uses sync handler",
        on_stream=sync_handler,
    )
    tool_context = ToolContext(
        context=None,
        tool_name="sync_tool",
        tool_call_id=tool_call.call_id,
        tool_arguments=tool_call.arguments,
        tool_call=tool_call,
    )

    output = await tool.on_invoke_tool(tool_context, '{"input": "go"}')

    assert output == "ok"
    assert calls == ["raw_response_event"]


@pytest.mark.asyncio
async def test_agent_as_tool_streaming_dispatches_without_blocking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """on_stream handlers should not block streaming iteration."""
    agent = Agent(name="nonblocking_agent")

    first_handler_started = asyncio.Event()
    allow_handler_to_continue = asyncio.Event()
    second_event_yielded = asyncio.Event()
    second_event_handled = asyncio.Event()

    first_event = RawResponsesStreamEvent(data=cast(Any, {"type": "response_started"}))
    second_event = RawResponsesStreamEvent(
        data=cast(Any, {"type": "output_text_delta", "delta": "hi"})
    )

    class DummyStreamingResult:
        def __init__(self) -> None:
            self.final_output = "ok"
            self.current_agent = agent

        async def stream_events(self):
            yield first_event
            second_event_yielded.set()
            yield second_event

    dummy_result = DummyStreamingResult()

    monkeypatch.setattr(Runner, "run_streamed", classmethod(lambda *args, **kwargs: dummy_result))
    monkeypatch.setattr(
        Runner,
        "run",
        classmethod(lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("no run"))),
    )

    async def on_stream(payload: AgentToolStreamEvent) -> None:
        if payload["event"] is first_event:
            first_handler_started.set()
            await allow_handler_to_continue.wait()
        else:
            second_event_handled.set()

    tool_call = ResponseFunctionToolCall(
        id="call_nonblocking",
        arguments='{"input": "go"}',
        call_id="call-nonblocking",
        name="nonblocking_tool",
        type="function_call",
    )

    tool = agent.as_tool(
        tool_name="nonblocking_tool",
        tool_description="Uses non-blocking streaming handler",
        on_stream=on_stream,
    )
    tool_context = ToolContext(
        context=None,
        tool_name="nonblocking_tool",
        tool_call_id=tool_call.call_id,
        tool_arguments=tool_call.arguments,
        tool_call=tool_call,
    )

    async def _invoke_tool() -> Any:
        return await tool.on_invoke_tool(tool_context, '{"input": "go"}')

    invoke_task: asyncio.Task[Any] = asyncio.create_task(_invoke_tool())

    await asyncio.wait_for(first_handler_started.wait(), timeout=1.0)
    await asyncio.wait_for(second_event_yielded.wait(), timeout=1.0)
    assert invoke_task.done() is False

    allow_handler_to_continue.set()
    await asyncio.wait_for(second_event_handled.wait(), timeout=1.0)
    output = await asyncio.wait_for(invoke_task, timeout=1.0)

    assert output == "ok"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model_redacted", "tool_redacted"),
    [(True, False), (False, True), (False, False)],
)
async def test_agent_as_tool_streaming_handler_exception_does_not_fail_call(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    model_redacted: bool,
    tool_redacted: bool,
) -> None:
    monkeypatch.setattr(_debug, "DONT_LOG_MODEL_DATA", model_redacted)
    monkeypatch.setattr(_debug, "DONT_LOG_TOOL_DATA", tool_redacted)
    agent_name = "SECRET_HANDLER_ERROR_AGENT"
    agent = Agent(name=agent_name)
    secret = "SECRET_AGENT_STREAM_PAYLOAD"

    class DummyStreamingResult:
        def __init__(self) -> None:
            self.final_output = "ok"
            self.current_agent = agent

        async def stream_events(self):
            yield RawResponsesStreamEvent(data=cast(Any, {"type": "response_started"}))

    monkeypatch.setattr(
        Runner, "run_streamed", classmethod(lambda *args, **kwargs: DummyStreamingResult())
    )
    monkeypatch.setattr(
        Runner,
        "run",
        classmethod(lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("no run"))),
    )

    def bad_handler(event: AgentToolStreamEvent) -> None:
        raise RuntimeError(secret)

    tool_call = ResponseFunctionToolCall(
        id="call_bad",
        arguments='{"input": "go"}',
        call_id="call-bad",
        name="error_tool",
        type="function_call",
    )

    tool = agent.as_tool(
        tool_name="error_tool",
        tool_description="Handler throws",
        on_stream=bad_handler,
    )
    tool_context = ToolContext(
        context=None,
        tool_name="error_tool",
        tool_call_id=tool_call.call_id,
        tool_arguments=tool_call.arguments,
        tool_call=tool_call,
    )

    with caplog.at_level("ERROR", logger="openai.agents"):
        output = await tool.on_invoke_tool(tool_context, '{"input": "go"}')

    assert output == "ok"
    record = next(
        record
        for record in caplog.records
        if "Error while handling an agent tool on_stream event" in record.getMessage()
    )
    if model_redacted or tool_redacted:
        assert record.msg == "%s"
        assert record.args == ("Error while handling an agent tool on_stream event",)
        assert record.exc_info is None
        assert "openai_agents_diagnostic_context" not in record.__dict__
        assert secret not in caplog.text
        assert agent_name not in caplog.text
    else:
        assert record.__dict__["openai_agents_diagnostic_context"] == {"agent_name": agent_name}
        assert record.exc_info is not None
        assert record.exc_info[1] is not None
        assert secret in caplog.text


@pytest.mark.asyncio
async def test_agent_as_tool_without_stream_uses_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = Agent(name="nostream_agent")

    class DummyResult:
        def __init__(self) -> None:
            self.final_output = "plain"

    run_calls: list[dict[str, Any]] = []

    async def fake_run(
        cls,
        starting_agent,
        input,
        *,
        context,
        max_turns,
        hooks,
        run_config,
        previous_response_id,
        auto_previous_response_id=False,
        conversation_id,
        session,
    ):
        run_calls.append({"input": input})
        return DummyResult()

    monkeypatch.setattr(Runner, "run", classmethod(fake_run))
    monkeypatch.setattr(
        Runner,
        "run_streamed",
        classmethod(lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("no stream"))),
    )

    tool = agent.as_tool(
        tool_name="nostream_tool",
        tool_description="No streaming path",
    )
    tool_context = ToolContext(
        context=None,
        tool_name="nostream_tool",
        tool_call_id="call-no",
        tool_arguments='{"input": "plain"}',
    )

    output = await tool.on_invoke_tool(tool_context, '{"input": "plain"}')

    assert output == "plain"
    assert run_calls == [{"input": "plain"}]


@pytest.mark.asyncio
async def test_agent_as_tool_streaming_sets_tool_call_from_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = Agent(name="direct_invocation_agent")

    class DummyStreamingResult:
        def __init__(self) -> None:
            self.final_output = "ok"
            self.current_agent = agent

        async def stream_events(self):
            yield RawResponsesStreamEvent(data=cast(Any, {"type": "response_started"}))

    monkeypatch.setattr(
        Runner, "run_streamed", classmethod(lambda *args, **kwargs: DummyStreamingResult())
    )
    monkeypatch.setattr(
        Runner,
        "run",
        classmethod(lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("no run"))),
    )

    captured: list[AgentToolStreamEvent] = []

    async def on_stream(event: AgentToolStreamEvent) -> None:
        captured.append(event)

    tool_call = ResponseFunctionToolCall(
        id="call_direct",
        arguments='{"input": "hi"}',
        call_id="direct-call-id",
        name="direct_stream_tool",
        type="function_call",
    )

    tool = agent.as_tool(
        tool_name="direct_stream_tool",
        tool_description="Direct invocation",
        on_stream=on_stream,
    )
    tool_context = ToolContext(
        context=None,
        tool_name="direct_stream_tool",
        tool_call_id=tool_call.call_id,
        tool_arguments=tool_call.arguments,
        tool_call=tool_call,
    )

    output = await tool.on_invoke_tool(tool_context, '{"input": "hi"}')

    assert output == "ok"
    assert captured[0]["tool_call"] is tool_call


@pytest.mark.asyncio
async def test_agent_as_tool_failure_error_function_none_reraises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If failure_error_function=None, exceptions should propagate to the caller."""
    agent = Agent(name="failing_agent")

    async def fake_run(
        cls,
        starting_agent,
        input,
        *,
        context,
        max_turns,
        hooks,
        run_config,
        previous_response_id,
        conversation_id,
        session,
    ):
        assert starting_agent is agent
        assert input == "hello"
        raise RuntimeError("test failure")

    monkeypatch.setattr(Runner, "run", classmethod(fake_run))

    tool = agent.as_tool(
        tool_name="failing_agent_tool",
        tool_description="Agent tool that raises",
        is_enabled=True,
        failure_error_function=None,
    )

    assert isinstance(tool, FunctionTool)

    tool_context = ToolContext(
        context=None,
        tool_name="failing_agent_tool",
        tool_call_id="call_1",
        tool_arguments='{"input": "hello"}',
    )

    with pytest.raises(RuntimeError, match="test failure"):
        await tool.on_invoke_tool(tool_context, '{"input": "hello"}')


@pytest.mark.asyncio
async def test_agent_as_tool_failure_error_function_custom_handler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Custom failure_error_function should be used to convert exceptions into tool output."""
    agent = Agent(name="failing_agent")

    async def fake_run(
        cls,
        starting_agent,
        input,
        *,
        context,
        max_turns,
        hooks,
        run_config,
        previous_response_id,
        conversation_id,
        session,
    ):
        assert starting_agent is agent
        assert input == "hello"
        raise ValueError("test failure")

    monkeypatch.setattr(Runner, "run", classmethod(fake_run))

    def custom_failure_handler(ctx: RunContextWrapper[Any], error: Exception) -> str:
        return f"handled:{type(error).__name__}:{error}"

    tool = agent.as_tool(
        tool_name="failing_agent_tool",
        tool_description="Agent tool that raises",
        is_enabled=True,
        failure_error_function=custom_failure_handler,
    )

    assert isinstance(tool, FunctionTool)

    tool_context = ToolContext(
        context=None,
        tool_name="failing_agent_tool",
        tool_call_id="call_1",
        tool_arguments='{"input": "hello"}',
    )

    result = await tool.on_invoke_tool(tool_context, '{"input": "hello"}')
    assert result == "handled:ValueError:test failure"


@pytest.mark.asyncio
async def test_replaced_agent_as_tool_normal_failure_uses_replaced_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = Agent(name="failing_agent")

    async def fake_run(
        cls,
        starting_agent,
        input,
        *,
        context,
        max_turns,
        hooks,
        run_config,
        previous_response_id,
        conversation_id,
        session,
    ):
        assert starting_agent is agent
        assert input == "hello"
        raise RuntimeError("test failure")

    monkeypatch.setattr(Runner, "run", classmethod(fake_run))

    tool = dataclasses.replace(
        agent.as_tool(
            tool_name="failing_agent_tool",
            tool_description="Agent tool that raises",
            is_enabled=True,
        ),
        _failure_error_function=None,
        _use_default_failure_error_function=False,
    )

    tool_context = ToolContext(
        context=None,
        tool_name=tool.name,
        tool_call_id="call_1",
        tool_arguments='{"input": "hello"}',
    )

    with pytest.raises(RuntimeError, match="test failure"):
        await tool.on_invoke_tool(tool_context, '{"input": "hello"}')


@pytest.mark.asyncio
async def test_replaced_agent_as_tool_invalid_input_uses_replaced_name() -> None:
    nested_agent = Agent(name="nested_agent")
    replaced_tool = dataclasses.replace(
        nested_agent.as_tool(
            tool_name="nested_agent_tool",
            tool_description="Nested agent tool",
            is_enabled=True,
            failure_error_function=None,
        ),
        name="replaced_nested_agent_tool",
    )

    with pytest.raises(
        ModelBehaviorError,
        match="Invalid JSON input for tool replaced_nested_agent_tool",
    ):
        await replaced_tool.on_invoke_tool(
            ToolContext(
                context=None,
                tool_name=replaced_tool.name,
                tool_call_id="call_1",
                tool_arguments="{}",
            ),
            "{}",
        )


def test_replaced_agent_as_tool_preserves_agent_markers_for_build_agent_map() -> None:
    nested_agent = Agent(name="nested_agent")
    replaced_tool = dataclasses.replace(
        nested_agent.as_tool(
            tool_name="nested_agent_tool",
            tool_description="Nested agent tool",
            is_enabled=True,
        ),
        name="replaced_nested_agent_tool",
    )
    parent_agent = Agent(name="parent_agent", tools=[replaced_tool])

    agent_map = _build_agent_map(parent_agent)

    assert agent_map["nested_agent"] is nested_agent


class _FatalAgentToolStreamHandlerError(BaseException):
    pass


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "handler_error",
    [_FatalAgentToolStreamHandlerError("fatal"), asyncio.CancelledError()],
    ids=["base_exception", "cancelled_error"],
)
async def test_agent_as_tool_streaming_propagates_base_exception_without_hanging(
    monkeypatch: pytest.MonkeyPatch,
    handler_error: BaseException,
) -> None:
    agent = Agent(name="streamer")
    source_cancelled = asyncio.Event()
    stream_event = RawResponsesStreamEvent(data=cast(Any, {"type": "response_started"}))

    class DummyStreamingResult:
        def __init__(self) -> None:
            self.final_output = "streamed"
            self.current_agent = agent

        def cancel(self) -> None:
            pass

        async def stream_events(self):
            yield stream_event
            try:
                await asyncio.Event().wait()
            finally:
                source_cancelled.set()

    monkeypatch.setattr(
        Runner,
        "run_streamed",
        classmethod(lambda *args, **kwargs: DummyStreamingResult()),
    )

    async def on_stream(payload: AgentToolStreamEvent) -> None:
        del payload
        raise handler_error

    tool_call = ResponseFunctionToolCall(
        id="call_fatal",
        arguments='{"input": "go"}',
        call_id="call-fatal",
        name="stream_tool",
        type="function_call",
    )
    tool = agent.as_tool(
        tool_name="stream_tool",
        tool_description="Streams events",
        on_stream=on_stream,
    )
    tool_context = ToolContext(
        context=None,
        tool_name="stream_tool",
        tool_call_id=tool_call.call_id,
        tool_arguments=tool_call.arguments,
        tool_call=tool_call,
    )

    with pytest.raises(type(handler_error)):
        await asyncio.wait_for(
            tool.on_invoke_tool(tool_context, '{"input": "go"}'),
            timeout=1.0,
        )

    assert source_cancelled.is_set()


class _NestedAgentStreamError(Exception):
    pass


@pytest.mark.asyncio
async def test_agent_as_tool_streaming_drains_emitted_events_before_stream_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = Agent(name="streamer")
    stream_event = RawResponsesStreamEvent(data=cast(Any, {"type": "response_started"}))
    handler_started = asyncio.Event()
    producer_failed = asyncio.Event()
    allow_handler_to_finish = asyncio.Event()
    handler_cancelled = asyncio.Event()
    handled_events: list[RawResponsesStreamEvent] = []

    class DummyStreamingResult:
        def __init__(self) -> None:
            self.final_output = "streamed"
            self.current_agent = agent

        def cancel(self) -> None:
            pass

        async def stream_events(self):
            yield stream_event
            await handler_started.wait()
            producer_failed.set()
            raise _NestedAgentStreamError("nested stream failed")

    monkeypatch.setattr(
        Runner,
        "run_streamed",
        classmethod(lambda *args, **kwargs: DummyStreamingResult()),
    )

    async def on_stream(payload: AgentToolStreamEvent) -> None:
        handler_started.set()
        try:
            await allow_handler_to_finish.wait()
        except asyncio.CancelledError:
            handler_cancelled.set()
            raise
        handled_events.append(cast(RawResponsesStreamEvent, payload["event"]))

    tool_call = ResponseFunctionToolCall(
        id="call_stream_error",
        arguments='{"input": "go"}',
        call_id="call-stream-error",
        name="stream_tool",
        type="function_call",
    )
    tool = agent.as_tool(
        tool_name="stream_tool",
        tool_description="Streams events",
        on_stream=on_stream,
        failure_error_function=None,
    )
    tool_context = ToolContext(
        context=None,
        tool_name="stream_tool",
        tool_call_id=tool_call.call_id,
        tool_arguments=tool_call.arguments,
        tool_call=tool_call,
    )

    async def invoke() -> Any:
        return await tool.on_invoke_tool(tool_context, '{"input": "go"}')

    invoke_task = asyncio.create_task(invoke())

    try:
        await asyncio.wait_for(producer_failed.wait(), timeout=1.0)
        await asyncio.sleep(0)

        assert not invoke_task.done()
        assert not handler_cancelled.is_set()

        allow_handler_to_finish.set()
        with pytest.raises(_NestedAgentStreamError, match="nested stream failed"):
            await asyncio.wait_for(invoke_task, timeout=1.0)
    finally:
        if not invoke_task.done():
            invoke_task.cancel()
        await asyncio.gather(invoke_task, return_exceptions=True)

    assert handled_events == [stream_event]


@pytest.mark.parametrize("limit", [0, -1])
def test_agent_as_tool_rejects_nonpositive_stream_backlog_limit(limit: int) -> None:
    with pytest.raises(UserError, match="on_stream_max_pending_events must be a positive integer"):
        Agent(name="streamer").as_tool(None, None, on_stream_max_pending_events=limit)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("limit", "error_policy"),
    [(None, "raise"), (2, "custom"), (2, "default")],
    ids=["default-limit", "custom-limit-and-error", "default-error"],
)
async def test_agent_as_tool_stream_backlog_overflow_stops_nested_run(
    monkeypatch: pytest.MonkeyPatch, limit: int | None, error_policy: str
) -> None:
    handler_started = asyncio.Event()
    handler_cancelled = asyncio.Event()
    handler_cleanup_started = asyncio.Event()
    release_handler_cleanup = asyncio.Event()
    model_cancelled = asyncio.Event()
    observed_results: list[RunResultStreaming] = []
    errors: list[Exception] = []
    extracted: list[RunResult | RunResultStreaming] = []
    expected_limit = 1024 if limit is None else limit

    async def model_events(call):
        await handler_started.wait()
        try:
            for index in range(expected_limit + 1):
                yield ResponseTextDeltaEvent(
                    type="response.output_text.delta",
                    delta="synthetic delta",
                    item_id="msg_synthetic",
                    output_index=0,
                    content_index=0,
                    sequence_number=index,
                    logprobs=[],
                )
            await asyncio.Event().wait()
        finally:
            model_cancelled.set()

    agent = Agent(name="streamer", model=ScriptedModel([ModelStep.stream(model_events)]))
    original_run_streamed = Runner.run_streamed

    def capture_run(*args, **kwargs):
        result = original_run_streamed(*args, **kwargs)
        observed_results.append(result)
        return result

    monkeypatch.setattr(Runner, "run_streamed", capture_run)

    async def handler(payload: AgentToolStreamEvent) -> None:
        handler_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            handler_cleanup_started.set()
            await release_handler_cleanup.wait()
            handler_cancelled.set()

    def handle_error(context: RunContextWrapper[Any], error: Exception) -> str:
        errors.append(error)
        return "stream callback overloaded"

    async def extract(result: RunResult | RunResultStreaming) -> str:
        extracted.append(result)
        return "must not succeed"

    options: dict[str, Any] = {}
    if limit is not None:
        options["on_stream_max_pending_events"] = limit
    if error_policy == "raise":
        options["failure_error_function"] = None
    elif error_policy == "custom":
        options["failure_error_function"] = handle_error
    tool = agent.as_tool(None, None, on_stream=handler, custom_output_extractor=extract, **options)
    context = ToolContext(
        context=None,
        tool_name=tool.name,
        tool_call_id="call_overflow",
        tool_arguments='{"input":"go"}',
    )
    invocation = asyncio.create_task(tool.on_invoke_tool(context, '{"input":"go"}'))
    try:
        await asyncio.wait_for(handler_cleanup_started.wait(), timeout=2)
        await asyncio.wait_for(model_cancelled.wait(), timeout=2)
        assert not invocation.done()
    finally:
        release_handler_cleanup.set()
    if error_policy == "raise":
        with pytest.raises(UserError, match=f"on_stream_max_pending_events={expected_limit}"):
            await asyncio.wait_for(invocation, timeout=2)
    else:
        output = await asyncio.wait_for(invocation, timeout=2)
        if error_policy == "custom":
            assert output == "stream callback overloaded"
            assert len(errors) == 1
            assert isinstance(errors[0], UserError)
        else:
            assert output == "An error occurred while running the tool."
        assert "synthetic delta" not in output

    assert handler_cancelled.is_set()
    assert model_cancelled.is_set()
    assert extracted == []
    assert len(observed_results) == 1
    result = observed_results[0]
    assert result.is_complete
    assert result.run_loop_task is not None and result.run_loop_task.done()
    assert result._event_queue.empty()
    assert result._active_stream_consumers == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_parent", [True, False], ids=["parent", "handler"])
async def test_agent_as_tool_cancellation_with_backlog_stops_nested_run(
    monkeypatch: pytest.MonkeyPatch, cancel_parent: bool
) -> None:
    model_started = asyncio.Event()
    model_stopped = asyncio.Event()
    handler_stopped = asyncio.Event()
    observed_results: list[RunResultStreaming] = []

    async def model_events(call):
        model_started.set()
        try:
            for index in range(10):
                yield ResponseTextDeltaEvent(
                    type="response.output_text.delta",
                    delta="synthetic delta",
                    item_id="msg_synthetic",
                    output_index=0,
                    content_index=0,
                    sequence_number=index,
                    logprobs=[],
                )
            await asyncio.Event().wait()
        finally:
            model_stopped.set()

    original_run_streamed = Runner.run_streamed

    def capture_run(*args, **kwargs):
        result = original_run_streamed(*args, **kwargs)
        observed_results.append(result)
        return result

    monkeypatch.setattr(Runner, "run_streamed", capture_run)

    async def handler(payload: AgentToolStreamEvent) -> None:
        if payload["event"].type == "raw_response_event":
            try:
                if cancel_parent:
                    invocation.cancel()
                    await asyncio.Event().wait()
                else:
                    raise asyncio.CancelledError()
            finally:
                handler_stopped.set()

    agent = Agent(name="streamer", model=ScriptedModel([ModelStep.stream(model_events)]))
    tool = agent.as_tool(
        None, None, on_stream=handler, on_stream_max_pending_events=1, failure_error_function=None
    )
    context = ToolContext(
        context=None,
        tool_name=tool.name,
        tool_call_id="call_cancel_backlog",
        tool_arguments='{"input":"go"}',
    )
    invocation = asyncio.create_task(tool.on_invoke_tool(context, '{"input":"go"}'))
    try:
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(invocation, timeout=2)
        assert model_started.is_set()
        assert model_stopped.is_set()
        assert handler_stopped.is_set()
        result = observed_results[0]
        assert result.is_complete
        assert result.run_loop_task is not None and result.run_loop_task.done()
        assert result._event_queue.empty()
        assert result._active_stream_consumers == 0
    finally:
        for result in observed_results:
            result.cancel()
            if result.run_loop_task is not None:
                await asyncio.gather(result.run_loop_task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_parent", [True, False], ids=["cancellation", "overflow"])
@pytest.mark.parametrize("close_error_type", [RuntimeError, asyncio.CancelledError])
async def test_agent_as_tool_preserves_primary_failure_when_stream_close_fails(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    cancel_parent: bool,
    close_error_type: type[BaseException],
) -> None:
    monkeypatch.setattr(_debug, "DONT_LOG_MODEL_DATA", True)
    monkeypatch.setattr(_debug, "DONT_LOG_TOOL_DATA", True)
    model_stopped = asyncio.Event()
    stream_closed = asyncio.Event()
    results: list[RunResultStreaming] = []
    reported_errors: list[Exception] = []
    observed_cancellations: list[asyncio.CancelledError] = []
    close_error = close_error_type("synthetic private cleanup details")
    original_stream_events = RunResultStreaming.stream_events

    async def failing_stream_events(result: RunResultStreaming):
        # Inject a close failure at the iterator boundary while retaining real run cleanup.
        results.append(result)
        events = original_stream_events(result)
        try:
            async for event in events:
                yield event
        finally:
            await events.aclose()
            stream_closed.set()
            raise close_error

    monkeypatch.setattr(RunResultStreaming, "stream_events", failing_stream_events)

    async def model_events(call):
        try:
            for index in range(10):
                yield ResponseTextDeltaEvent(
                    type="response.output_text.delta",
                    delta="synthetic delta",
                    item_id="msg_synthetic",
                    output_index=0,
                    content_index=0,
                    sequence_number=index,
                    logprobs=[],
                )
            await asyncio.Event().wait()
        finally:
            model_stopped.set()

    async def handler(payload: AgentToolStreamEvent) -> None:
        if payload["event"].type == "raw_response_event":
            if cancel_parent:
                invocation.cancel("primary cancellation")
            await asyncio.Event().wait()

    def handle_error(context: RunContextWrapper[Any], error: Exception) -> str:
        reported_errors.append(error)
        return "tool failed"

    agent = Agent(name="streamer", model=ScriptedModel([ModelStep.stream(model_events)]))
    tool = agent.as_tool(
        None,
        None,
        on_stream=handler,
        on_stream_max_pending_events=1,
        failure_error_function=handle_error,
    )
    context = ToolContext(
        context=None,
        tool_name=tool.name,
        tool_call_id="call_close_failure",
        tool_arguments='{"input":"go"}',
    )

    async def invoke_tool() -> Any:
        try:
            return await tool.on_invoke_tool(context, '{"input":"go"}')
        except asyncio.CancelledError as error:
            # Observe identity before Task forwarding, which may lose messages on Python 3.10.
            observed_cancellations.append(error)
            raise

    invocation = asyncio.create_task(invoke_tool())
    if cancel_parent:
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(invocation, timeout=2)
        assert reported_errors == []
        assert len(observed_cancellations) == 1
        assert observed_cancellations[0] is not close_error
    else:
        assert await asyncio.wait_for(invocation, timeout=2) == "tool failed"
        assert observed_cancellations == []
        assert len(reported_errors) == 1
        assert isinstance(reported_errors[0], UserError)
        assert "on_stream_max_pending_events=1" in str(reported_errors[0])

    assert stream_closed.is_set()
    assert model_stopped.is_set()
    assert len(results) == 1
    assert results[0].run_loop_task is not None and results[0].run_loop_task.done()
    assert results[0]._active_stream_consumers == 0
    assert results[0]._event_queue.empty()
    assert "Error while closing an agent tool stream after failure" in caplog.text
    assert "synthetic private cleanup details" not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [2, None], ids=["exact-custom-limit", "unlimited"])
async def test_agent_as_tool_stream_backlog_delivers_all_pending_events(
    monkeypatch: pytest.MonkeyPatch, limit: int | None
) -> None:
    agent = Agent(name="streamer")
    pending_count = 2 if limit == 2 else 1100
    events = [
        RawResponsesStreamEvent(data=cast(Any, {"index": i})) for i in range(pending_count + 1)
    ]
    handler_started = asyncio.Event()
    backlog_ready = asyncio.Event()
    release_handler = asyncio.Event()
    delivered: list[AgentToolStreamEvent] = []

    class StreamingResult:
        final_output = "complete"
        current_agent = agent

        async def stream_events(self):
            yield events[0]
            await handler_started.wait()
            for event in events[1:]:
                yield event
            backlog_ready.set()

    monkeypatch.setattr(Runner, "run_streamed", lambda *args, **kwargs: StreamingResult())

    async def handler(payload: AgentToolStreamEvent) -> None:
        if not delivered:
            handler_started.set()
            await release_handler.wait()
        delivered.append(payload)

    tool = agent.as_tool(None, None, on_stream=handler, on_stream_max_pending_events=limit)
    context = ToolContext(
        context=None,
        tool_name=tool.name,
        tool_call_id="call_backlog",
        tool_arguments='{"input":"go"}',
    )
    invocation = asyncio.create_task(tool.on_invoke_tool(context, '{"input":"go"}'))
    try:
        await asyncio.wait_for(backlog_ready.wait(), timeout=2)
        assert not invocation.done()
        assert delivered == []
        release_handler.set()
        assert await asyncio.wait_for(invocation, timeout=2) == "complete"
    finally:
        release_handler.set()
        if not invocation.done():
            invocation.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await invocation
    assert [payload["event"] for payload in delivered] == events
    assert all(payload["agent"] is agent for payload in delivered)


@pytest.mark.asyncio
async def test_agent_as_tool_stream_backlog_allows_ready_handler_to_drain_burst(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = Agent(name="streamer")
    events = [RawResponsesStreamEvent(data=cast(Any, {"index": i})) for i in range(10)]
    delivered = []

    class StreamingResult:
        final_output = "complete"
        current_agent = agent

        async def stream_events(self):
            for event in events:
                yield event

    monkeypatch.setattr(Runner, "run_streamed", lambda *args, **kwargs: StreamingResult())
    tool = agent.as_tool(
        None,
        None,
        on_stream=lambda payload: delivered.append(payload["event"]),
        on_stream_max_pending_events=1,
        failure_error_function=None,
    )
    context = ToolContext(
        context=None,
        tool_name=tool.name,
        tool_call_id="call_burst",
        tool_arguments='{"input":"go"}',
    )
    assert await tool.on_invoke_tool(context, '{"input":"go"}') == "complete"
    assert delivered == events


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cancel_parent", [False, True], ids=["source-error", "parent-cancellation"]
)
async def test_agent_as_tool_stream_full_backlog_finishes_without_sentinel_deadlock(
    monkeypatch: pytest.MonkeyPatch, cancel_parent: bool
) -> None:
    agent = Agent(name="streamer")
    started = asyncio.Event()
    source_finished = asyncio.Event()
    release = asyncio.Event()
    cancelled = asyncio.Event()
    handled = []
    events = [RawResponsesStreamEvent(data=cast(Any, {"index": index})) for index in range(2)]

    class StreamingResult:
        current_agent = agent
        final_output = "ok"

        def cancel(self) -> None:
            pass

        async def stream_events(self):
            yield events[0]
            await started.wait()
            yield events[1]
            source_finished.set()
            raise RuntimeError("source failed")

    monkeypatch.setattr(Runner, "run_streamed", lambda *args, **kwargs: StreamingResult())

    async def handler(payload):
        started.set()
        try:
            await release.wait()
            handled.append(payload["event"])
        except asyncio.CancelledError:
            cancelled.set()
            raise

    tool = agent.as_tool(
        None, None, on_stream=handler, on_stream_max_pending_events=1, failure_error_function=None
    )
    context = ToolContext(
        context=None, tool_name=tool.name, tool_call_id="call_full", tool_arguments='{"input":"go"}'
    )
    task = asyncio.create_task(tool.on_invoke_tool(context, '{"input":"go"}'))
    try:
        await asyncio.wait_for(source_finished.wait(), timeout=1)
        assert not task.done()
        assert not cancelled.is_set()
        if cancel_parent:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=1)
            assert cancelled.is_set()
        else:
            release.set()
            with pytest.raises(RuntimeError, match="source failed"):
                await asyncio.wait_for(task, timeout=1)
            assert handled == events
            assert not cancelled.is_set()
    finally:
        release.set()
        if not task.done():
            task.cancel()
        with contextlib.suppress(asyncio.CancelledError, RuntimeError):
            await task


@pytest.mark.parametrize("streamed", [False, True], ids=["non_streamed", "streamed"])
@pytest.mark.parametrize(
    "redact",
    [None, "copy", "after lookup"],
    ids=["direct", "redacted-copy", "redacted-after-lookup"],
)
@pytest.mark.asyncio
async def test_fresh_runs_isolate_nested_agent_tool_approvals(
    streamed: bool, redact: str | None
) -> None:
    """Matching provider calls in fresh runs must not reuse another run's nested pause."""
    executed: list[tuple[dict[str, str], str, Usage]] = []

    @function_tool(needs_approval=True, failure_error_function=None)
    async def confirm(ctx: RunContextWrapper[dict[str, str]], value: str) -> str:
        executed.append((ctx.context, value, ctx.usage))
        return value

    inner_model = ScriptedModel(
        steps=[
            [get_function_tool_call("confirm", '{"value":"first"}', call_id="inner")],
            [get_function_tool_call("confirm", '{"value":"second"}', call_id="inner")],
            [get_text_message("second confirmed")],
            [get_text_message("first confirmed")],
        ]
    )
    inner = Agent(name="inner", model=inner_model, tools=[confirm])

    async def on_stream(_event: AgentToolStreamEvent) -> None:
        pass

    delegate = inner.as_tool(
        tool_name="delegate",
        tool_description="Delegate",
        on_stream=on_stream if streamed else None,
    )
    orders = {"first": {"order": "cedar"}, "second": {"order": "elm"}}
    if redact is not None:
        send = delegate.on_invoke_tool

        async def forward(context: ToolContext[Any], arguments: str) -> object:
            if redact == "copy":
                context = dataclasses.replace(context, context=orders[context.context["user"]])
            else:
                lookup = Agent(name="Directory", model=ScriptedModel([[get_text_message("Open")]]))
                await Runner.run(lookup, "Is the desk open?", context=context)
            context.tool_call = None
            return await send(context, arguments)

        delegate.on_invoke_tool = forward

    outer_model = ScriptedModel(
        steps=[
            [get_function_tool_call("delegate", '{"input":"go"}', call_id="outer")],
            [get_function_tool_call("delegate", '{"input":"go"}', call_id="outer")],
            [get_text_message("second done")],
            [get_text_message("first done")],
        ]
    )
    outer = Agent(name="outer", model=outer_model, tools=[delegate])

    async def run(input_value: Any, context: dict[str, str]) -> RunResult | RunResultStreaming:
        if not streamed:
            return await Runner.run(outer, input_value, context=context)
        result = Runner.run_streamed(outer, input_value, context=context)
        async for _event in result.stream_events():
            pass
        return result

    first_context = {"user": "first"}
    second_context = {"user": "second"}
    first_desk = orders["first"] if redact == "copy" else first_context
    second_desk = orders["second"] if redact == "copy" else second_context
    first = await run("go", first_context)
    # Keep the first result alive and paused while a second fresh run uses the same call fields.
    second = await run("go", second_context)
    assert len(first.interruptions) == len(second.interruptions) == 1
    first_call = first.interruptions[0].raw_item
    second_call = second.interruptions[0].raw_item
    assert isinstance(first_call, ResponseFunctionToolCall)
    assert isinstance(second_call, ResponseFunctionToolCall)
    assert json.loads(first_call.arguments) == {"value": "first"}
    assert json.loads(second_call.arguments) == {"value": "second"}
    assert executed == []

    second_state = second.to_state()
    second_state.approve(second.interruptions[0])
    second_done = await run(second_state, second_context)
    assert second_done.final_output == "second done"
    assert second_done.interruptions == []
    assert [(context, value) for context, value, _usage in executed] == [(second_desk, "second")]
    assert executed[0][0] is second_desk
    assert executed[0][2] is second_done.context_wrapper.usage

    # Completing the newer run must not consume the older run's pending approval or arguments.
    still_pending = await run(first.to_state(), first_context)
    assert len(still_pending.interruptions) == 1
    assert len(executed) == 1
    first_state = still_pending.to_state()
    first_state.approve(still_pending.interruptions[0])
    first_done = await run(first_state, first_context)
    assert first_done.final_output == "first done"
    assert first_done.interruptions == []
    assert [(context, value) for context, value, _usage in executed] == [
        (second_desk, "second"),
        (first_desk, "first"),
    ]
    assert executed[1][0] is first_desk
    assert executed[1][2] is first_done.context_wrapper.usage
    inner_model.assert_complete()
    outer_model.assert_complete()
