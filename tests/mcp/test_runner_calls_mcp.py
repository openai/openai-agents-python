import json
from typing import Any

import pytest
from pydantic import BaseModel

from agents import (
    Agent,
    FunctionTool,
    ModelBehaviorError,
    RunContextWrapper,
    RunHooks,
    Runner,
    Tool,
    ToolGuardrailFunctionOutput,
    ToolInputGuardrailData,
    ToolOutputGuardrailData,
    UserError,
    default_tool_error_function,
    handoff,
)
from agents.exceptions import AgentsException
from agents.mcp._compat import MCP_V2
from agents.testing import ScriptedModel
from agents.tool_guardrails import tool_input_guardrail, tool_output_guardrail

from ..test_responses import get_function_tool_call, get_text_message
from .helpers import FakeMCPServer
from .model_compat import CallToolResult, Tool as MCPTool


def _model_tool_outputs(model: ScriptedModel) -> list[Any]:
    values: list[Any] = []
    for item in model.calls[-1].input:
        item_type = item.get("type") if isinstance(item, dict) else getattr(item, "type", None)
        if item_type == "function_call_output":
            values.append(
                item.get("output") if isinstance(item, dict) else getattr(item, "output", None)
            )
    return values


@pytest.mark.asyncio
@pytest.mark.skipif(not MCP_V2, reason="MCP v1 structured results only support objects")
@pytest.mark.parametrize(("value", "expected"), [(0, "0"), (0.0, "0.0"), (False, "false")])
async def test_runner_preserves_falsy_mcp_numeric_and_boolean_results(
    value: int | float | bool, expected: str
):
    # FakeMCPServer normally returns content blocks without a structured result.
    class ScalarResultServer(FakeMCPServer):
        async def call_tool(
            self,
            tool_name: str,
            arguments: dict[str, Any] | None,
            meta: dict[str, Any] | None = None,
        ) -> CallToolResult:
            return CallToolResult(content=[], structuredContent=value)

    server = ScalarResultServer()
    server.add_tool("inventory", {})
    server.use_structured_content = True
    model = ScriptedModel([[get_function_tool_call("inventory", "{}")], [get_text_message("done")]])

    await Runner.run(Agent(name="test", model=model, mcp_servers=[server]), "Check inventory")

    assert _model_tool_outputs(model) == [expected]


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_runner_hooks_can_read_mcp_annotations(streaming: bool):
    hints = {
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": False,
    }
    server = FakeMCPServer(
        tools=[
            MCPTool(name="write_record", inputSchema={}, annotations=hints),
            MCPTool(name="unclassified", inputSchema={}),
        ]
    )
    observed: list[tuple[str, str, dict[str, Any] | None]] = []

    class Hooks(RunHooks):
        def record(self, event: str, tool: Tool) -> None:
            assert isinstance(tool, FunctionTool)
            annotations = tool.mcp_annotations
            observed.append(
                (
                    event,
                    tool.name,
                    annotations.model_dump(by_alias=True, exclude_none=True)
                    if annotations is not None
                    else None,
                )
            )

        async def on_tool_start(self, context, agent, tool):
            self.record("start", tool)

        async def on_tool_end(self, context, agent, tool, result):
            self.record("end", tool)

    model = ScriptedModel(
        [
            [get_function_tool_call("write_record", "{}")],
            [get_function_tool_call("unclassified", "{}", call_id="unclassified_call")],
            [get_text_message("done")],
        ]
    )
    agent = Agent(name="test", model=model, mcp_servers=[server])
    if streaming:
        result = Runner.run_streamed(agent, input="user_message", hooks=Hooks())
        async for _ in result.stream_events():
            pass
    else:
        result = await Runner.run(agent, input="user_message", hooks=Hooks())

    assert result.final_output == "done"
    assert server.tool_calls == ["write_record", "unclassified"]
    assert observed == [
        ("start", "write_record", hints),
        ("end", "write_record", hints),
        ("start", "unclassified", None),
        ("end", "unclassified", None),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_runner_calls_mcp_tool(streaming: bool):
    """Test that the runner calls an MCP tool when the model produces a tool call."""
    server = FakeMCPServer()
    server.add_tool("test_tool_1", {})
    server.add_tool("test_tool_2", {})
    server.add_tool("test_tool_3", {})
    model = ScriptedModel()
    agent = Agent(
        name="test",
        model=model,
        mcp_servers=[server],
    )

    model.extend(
        [
            # First turn: a message and tool call
            [get_text_message("a_message"), get_function_tool_call("test_tool_2", "")],
            # Second turn: text message
            [get_text_message("done")],
        ]
    )

    if streaming:
        result = Runner.run_streamed(agent, input="user_message")
        async for _ in result.stream_events():
            pass
    else:
        await Runner.run(agent, input="user_message")

    assert server.tool_calls == ["test_tool_2"]


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_mcp_input_guardrail_rejection_prevents_server_call(streaming: bool):
    seen_inputs: list[tuple[str, str]] = []

    @tool_input_guardrail
    def reject_input(data: ToolInputGuardrailData) -> ToolGuardrailFunctionOutput:
        seen_inputs.append((data.context.tool_name, data.context.tool_arguments))
        return ToolGuardrailFunctionOutput.reject_content("blocked MCP input")

    server = FakeMCPServer(tool_input_guardrails=[reject_input])
    server.add_tool("sensitive", {})
    model = ScriptedModel(
        [
            [get_function_tool_call("sensitive", '{"secret":"value"}')],
            [get_text_message("done")],
        ]
    )
    agent = Agent(name="test", model=model, mcp_servers=[server])

    if streaming:
        result = Runner.run_streamed(agent, input="user_message")
        async for _ in result.stream_events():
            pass
    else:
        result = await Runner.run(agent, input="user_message")

    assert result.final_output == "done"
    assert server.tool_calls == []
    assert seen_inputs == [("sensitive", '{"secret":"value"}')]
    assert len(result.tool_input_guardrail_results) == 1
    assert _model_tool_outputs(model) == ["blocked MCP input"]


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_mcp_output_guardrail_checks_converted_output_before_model_input(streaming: bool):
    seen_outputs: list[Any] = []

    @tool_output_guardrail
    def reject_output(data: ToolOutputGuardrailData) -> ToolGuardrailFunctionOutput:
        seen_outputs.append(data.output)
        return ToolGuardrailFunctionOutput.reject_content("blocked MCP output")

    server = FakeMCPServer(tool_output_guardrails=[reject_output])
    server.add_tool("lookup", {})
    model = ScriptedModel(
        [
            [get_function_tool_call("lookup", "{}")],
            [get_text_message("done")],
        ]
    )
    agent = Agent(name="test", model=model, mcp_servers=[server])

    if streaming:
        result = Runner.run_streamed(agent, input="user_message")
        async for _ in result.stream_events():
            pass
    else:
        result = await Runner.run(agent, input="user_message")

    assert result.final_output == "done"
    assert server.tool_calls == ["lookup"]
    assert seen_outputs == [{"type": "text", "text": server.tool_results[0]}]
    assert len(result.tool_output_guardrail_results) == 1
    assert _model_tool_outputs(model) == ["blocked MCP output"]
    assert server.tool_results[0] not in str(model.calls[-1].input)


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_runner_asserts_when_mcp_tool_not_found(streaming: bool):
    """Test that the runner asserts when an MCP tool is not found."""
    server = FakeMCPServer()
    server.add_tool("test_tool_1", {})
    server.add_tool("test_tool_2", {})
    server.add_tool("test_tool_3", {})
    model = ScriptedModel()
    agent = Agent(
        name="test",
        model=model,
        mcp_servers=[server],
    )

    model.extend(
        [
            # First turn: a message and tool call
            [get_text_message("a_message"), get_function_tool_call("test_tool_doesnt_exist", "")],
            # Second turn: text message
            [get_text_message("done")],
        ]
    )

    with pytest.raises(ModelBehaviorError):
        if streaming:
            result = Runner.run_streamed(agent, input="user_message")
            async for _ in result.stream_events():
                pass
        else:
            await Runner.run(agent, input="user_message")


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_runner_works_with_multiple_mcp_servers(streaming: bool):
    """Test that the runner works with multiple MCP servers."""
    server1 = FakeMCPServer()
    server1.add_tool("test_tool_1", {})

    server2 = FakeMCPServer()
    server2.add_tool("test_tool_2", {})
    server2.add_tool("test_tool_3", {})

    model = ScriptedModel()
    agent = Agent(
        name="test",
        model=model,
        mcp_servers=[server1, server2],
    )

    model.extend(
        [
            # First turn: a message and tool call
            [get_text_message("a_message"), get_function_tool_call("test_tool_2", "")],
            # Second turn: text message
            [get_text_message("done")],
        ]
    )

    if streaming:
        result = Runner.run_streamed(agent, input="user_message")
        async for _ in result.stream_events():
            pass
    else:
        await Runner.run(agent, input="user_message")

    assert server1.tool_calls == []
    assert server2.tool_calls == ["test_tool_2"]


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_runner_errors_when_mcp_tools_clash(streaming: bool):
    """Test that the runner errors when multiple servers have the same tool name."""
    server1 = FakeMCPServer()
    server1.add_tool("test_tool_1", {})
    server1.add_tool("test_tool_2", {})

    server2 = FakeMCPServer()
    server2.add_tool("test_tool_2", {})
    server2.add_tool("test_tool_3", {})

    model = ScriptedModel()
    agent = Agent(
        name="test",
        model=model,
        mcp_servers=[server1, server2],
    )

    model.extend(
        [
            # First turn: a message and tool call
            [get_text_message("a_message"), get_function_tool_call("test_tool_3", "")],
            # Second turn: text message
            [get_text_message("done")],
        ]
    )

    with pytest.raises(UserError):
        if streaming:
            result = Runner.run_streamed(agent, input="user_message")
            async for _ in result.stream_events():
                pass
        else:
            await Runner.run(agent, input="user_message")


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_runner_can_call_server_prefixed_mcp_tool_names(streaming: bool):
    server1 = FakeMCPServer(server_name="docs")
    server1.add_tool("search", {})

    server2 = FakeMCPServer(server_name="calendar")
    server2.add_tool("search", {})

    model = ScriptedModel()
    agent = Agent(
        name="test",
        model=model,
        mcp_servers=[server1, server2],
        mcp_config={"include_server_in_tool_names": True},
    )

    model.extend(
        [
            [get_text_message("a_message"), get_function_tool_call("mcp_calendar__search", "")],
            [get_text_message("done")],
        ]
    )

    if streaming:
        result = Runner.run_streamed(agent, input="user_message")
        async for _ in result.stream_events():
            pass
    else:
        await Runner.run(agent, input="user_message")

    assert server1.tool_calls == []
    assert server2.tool_calls == ["search"]


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_runner_prefixed_mcp_tool_names_do_not_collide_with_agent_tools(streaming: bool):
    server1 = FakeMCPServer(server_name="docs")
    server1.add_tool("search", {})

    server2 = FakeMCPServer(server_name="calendar")
    server2.add_tool("search", {})

    local_tool_calls: list[str] = []

    async def invoke_local_tool(context: Any, input_json: str) -> str:
        local_tool_calls.append(input_json)
        return "local"

    local_tool = FunctionTool(
        name="mcp_calendar__search",
        description="Local tool that intentionally collides with the natural MCP prefix.",
        params_json_schema={"type": "object", "properties": {}, "additionalProperties": False},
        on_invoke_tool=invoke_local_tool,
    )

    model = ScriptedModel()
    agent = Agent(
        name="test",
        model=model,
        tools=[local_tool],
        mcp_servers=[server1, server2],
        mcp_config={"include_server_in_tool_names": True},
    )

    mcp_tools = await agent.get_mcp_tools(RunContextWrapper(context=None))
    calendar_search_tool_name = next(
        tool.name
        for tool in mcp_tools
        if getattr(getattr(tool, "_tool_origin", None), "mcp_server_name", None) == "calendar"
    )
    assert calendar_search_tool_name != "mcp_calendar__search"
    assert calendar_search_tool_name.startswith("mcp_calendar__search_")

    model.extend(
        [
            [get_text_message("a_message"), get_function_tool_call(calendar_search_tool_name, "")],
            [get_text_message("done")],
        ]
    )

    if streaming:
        result = Runner.run_streamed(agent, input="user_message")
        async for _ in result.stream_events():
            pass
    else:
        await Runner.run(agent, input="user_message")

    assert local_tool_calls == []
    assert server1.tool_calls == []
    assert server2.tool_calls == ["search"]


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_runner_prefixed_mcp_tool_names_do_not_collide_with_handoffs(streaming: bool):
    server = FakeMCPServer(server_name="calendar")
    server.add_tool("search", {})

    target_model = ScriptedModel()
    target_agent = Agent(name="calendar_agent", model=target_model)
    target_model.extend([[get_text_message("handoff target")]])

    model = ScriptedModel()
    agent = Agent(
        name="test",
        model=model,
        handoffs=[handoff(target_agent, tool_name_override="mcp_calendar__search")],
        mcp_servers=[server],
        mcp_config={"include_server_in_tool_names": True},
    )

    mcp_tools = await agent.get_mcp_tools(RunContextWrapper(context=None))
    assert len(mcp_tools) == 1
    calendar_search_tool_name = mcp_tools[0].name
    assert calendar_search_tool_name != "mcp_calendar__search"
    assert calendar_search_tool_name.startswith("mcp_calendar__search_")

    model.extend(
        [
            [get_text_message("a_message"), get_function_tool_call(calendar_search_tool_name, "")],
            [get_text_message("done")],
        ]
    )

    if streaming:
        result = Runner.run_streamed(agent, input="user_message")
        async for _ in result.stream_events():
            pass
    else:
        await Runner.run(agent, input="user_message")

    assert server.tool_calls == ["search"]
    assert not target_model.calls


class Foo(BaseModel):
    bar: str
    baz: int


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_runner_calls_mcp_tool_with_args(streaming: bool):
    """Test that the runner calls an MCP tool when the model produces a tool call."""
    server = FakeMCPServer()
    await server.connect()
    server.add_tool("test_tool_1", {})
    server.add_tool("test_tool_2", Foo.model_json_schema())
    server.add_tool("test_tool_3", {})
    model = ScriptedModel()
    agent = Agent(
        name="test",
        model=model,
        mcp_servers=[server],
    )

    json_args = json.dumps(Foo(bar="baz", baz=1).model_dump())

    model.extend(
        [
            # First turn: a message and tool call
            [get_text_message("a_message"), get_function_tool_call("test_tool_2", json_args)],
            # Second turn: text message
            [get_text_message("done")],
        ]
    )

    if streaming:
        result = Runner.run_streamed(agent, input="user_message")
        async for _ in result.stream_events():
            pass
    else:
        await Runner.run(agent, input="user_message")

    assert server.tool_calls == ["test_tool_2"]
    assert server.tool_results == [f"result_test_tool_2_{json_args}"]

    await server.cleanup()


class CrashingFakeMCPServer(FakeMCPServer):
    async def call_tool(
        self,
        tool_name: str,
        arguments: dict[str, object] | None,
        meta: dict[str, object] | None = None,
    ):
        raise Exception("Crash!")


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_runner_emits_mcp_error_tool_call_output_item(streaming: bool):
    """Runner should emit tool_call_output_item with failure output when MCP tool raises."""
    server = CrashingFakeMCPServer()
    server.add_tool("crashing_tool", {})

    model = ScriptedModel()
    agent = Agent(
        name="test",
        model=model,
        mcp_servers=[server],
    )

    model.extend(
        [
            [get_text_message("a_message"), get_function_tool_call("crashing_tool", "{}")],
            [get_text_message("done")],
        ]
    )

    if streaming:
        streamed_result = Runner.run_streamed(agent, input="user_message")
        async for _ in streamed_result.stream_events():
            pass
        tool_output_items = [
            item for item in streamed_result.new_items if item.type == "tool_call_output_item"
        ]
        assert streamed_result.final_output == "done"
    else:
        non_streamed_result = await Runner.run(agent, input="user_message")
        tool_output_items = [
            item for item in non_streamed_result.new_items if item.type == "tool_call_output_item"
        ]
        assert non_streamed_result.final_output == "done"

    assert tool_output_items, "Expected tool_call_output_item for MCP failure"
    wrapped_error = AgentsException(
        "Error invoking MCP tool crashing_tool on server 'fake_mcp_server': Crash!"
    )
    expected_error_message = default_tool_error_function(
        RunContextWrapper(context=None),
        wrapped_error,
    )
    assert tool_output_items[0].output == expected_error_message
