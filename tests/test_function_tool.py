import asyncio
import contextlib
import copy
import dataclasses
import json
import logging
import time
from collections.abc import Callable
from types import MethodType
from typing import Annotated, Any, cast

import pytest
from jsonschema import Draft202012Validator
from pydantic import BaseModel, Field
from typing_extensions import TypedDict

import agents._debug as _debug
import agents.tool as tool_module
from agents import (
    Agent,
    AgentBase,
    FunctionTool,
    HostedMCPTool,
    ModelBehaviorError,
    RunContextWrapper,
    Runner,
    ToolGuardrailFunctionOutput,
    ToolInputGuardrailData,
    ToolOutputGuardrailData,
    ToolSearchTool,
    ToolTimeoutError,
    UserError,
    function_tool,
    tool_input_guardrail,
    tool_namespace,
    tool_output_guardrail,
)
from agents.testing import ScriptedModel, assistant_message, function_call
from agents.tool import default_tool_error_function
from agents.tool_context import ToolContext


def argless_function() -> str:
    return "ok"


def _nested_object_schema(depth: int) -> dict[str, Any]:
    root: dict[str, Any] = {"type": "object", "properties": {}}
    current = root
    for _ in range(depth):
        child: dict[str, Any] = {"type": "object", "properties": {}}
        current["properties"]["child"] = child
        current = child
    return root


def _chained_ref_schema(depth: int) -> dict[str, Any]:
    definitions: dict[str, Any] = {f"L{i}": {"$ref": f"#/$defs/L{i + 1}"} for i in range(depth)}
    definitions[f"L{depth}"] = {"type": "string"}
    return {
        "$defs": definitions,
        "type": "object",
        "properties": {"value": {"$ref": "#/$defs/L0", "description": "value"}},
    }


def test_tool_namespace_copies_tools_with_metadata() -> None:
    tool = function_tool(argless_function)

    namespaced_tools = tool_namespace(
        name="crm",
        description="CRM tools",
        tools=[tool],
    )

    assert len(namespaced_tools) == 1
    assert namespaced_tools[0] is not tool
    assert namespaced_tools[0]._tool_namespace == "crm"
    assert namespaced_tools[0]._tool_namespace_description == "CRM tools"
    assert namespaced_tools[0].qualified_name == "crm.argless_function"
    assert tool._tool_namespace is None
    assert tool.qualified_name == "argless_function"


def test_tool_namespace_requires_keyword_arguments() -> None:
    tool = function_tool(argless_function)

    with pytest.raises(TypeError):
        tool_namespace("crm", "CRM tools", [tool])  # type: ignore[misc]


def test_tool_namespace_requires_non_empty_description() -> None:
    tool = function_tool(argless_function)

    with pytest.raises(UserError, match="non-empty description"):
        tool_namespace(
            name="crm",
            description=None,
            tools=[tool],
        )

    with pytest.raises(UserError, match="non-empty description"):
        tool_namespace(
            name="crm",
            description="   ",
            tools=[tool],
        )


def test_tool_namespace_rejects_reserved_same_name_shape() -> None:
    tool = function_tool(argless_function, name_override="lookup_account")

    with pytest.raises(UserError, match="synthetic namespace `lookup_account.lookup_account`"):
        tool_namespace(
            name="lookup_account",
            description="Same-name namespace",
            tools=[tool],
        )


@pytest.mark.asyncio
async def test_argless_function():
    tool = function_tool(argless_function)
    assert tool.name == "argless_function"

    result = await tool.on_invoke_tool(
        ToolContext(context=None, tool_name=tool.name, tool_call_id="1", tool_arguments=""), ""
    )
    assert result == "ok"


def argless_with_context(ctx: ToolContext[str]) -> str:
    return "ok"


@pytest.mark.asyncio
async def test_argless_with_context():
    tool = function_tool(argless_with_context)
    assert tool.name == "argless_with_context"

    result = await tool.on_invoke_tool(
        ToolContext(None, tool_name=tool.name, tool_call_id="1", tool_arguments=""), ""
    )
    assert result == "ok"

    # Extra JSON should not raise an error
    result = await tool.on_invoke_tool(
        ToolContext(None, tool_name=tool.name, tool_call_id="1", tool_arguments='{"a": 1}'),
        '{"a": 1}',
    )
    assert result == "ok"


def simple_function(a: int, b: int = 5):
    return a + b


@pytest.mark.asyncio
async def test_simple_function():
    tool = function_tool(simple_function, failure_error_function=None)
    assert tool.name == "simple_function"

    result = await tool.on_invoke_tool(
        ToolContext(None, tool_name=tool.name, tool_call_id="1", tool_arguments='{"a": 1}'),
        '{"a": 1}',
    )
    assert result == 6

    result = await tool.on_invoke_tool(
        ToolContext(None, tool_name=tool.name, tool_call_id="1", tool_arguments='{"a": 1, "b": 2}'),
        '{"a": 1, "b": 2}',
    )
    assert result == 3

    # Missing required argument should raise an error
    with pytest.raises(ModelBehaviorError):
        await tool.on_invoke_tool(
            ToolContext(None, tool_name=tool.name, tool_call_id="1", tool_arguments=""), ""
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("keyword_values", [False, True], ids=["args", "kwargs"])
async def test_variadic_field_constraints_validate_before_invocation(keyword_values: bool) -> None:
    calls: list[int] = []

    def positional(*scores: Annotated[int, Field(..., ge=0, le=10)]) -> int:
        calls.append(sum(scores))
        return sum(scores)

    def keywords(**scores: Annotated[int, Field(..., ge=0, le=10)]) -> int:
        calls.append(sum(scores.values()))
        return sum(scores.values())

    tool = function_tool(
        keywords if keyword_values else positional,
        strict_mode=not keyword_values,
        failure_error_function=None,
    )

    async def invoke(payload: dict[str, Any]) -> Any:
        arguments = json.dumps(payload)
        context = ToolContext(
            context=None, tool_name=tool.name, tool_call_id="1", tool_arguments=arguments
        )
        return await tool.on_invoke_tool(context, arguments)

    for invalid in (-1, 11):
        values = {"first": invalid} if keyword_values else [invalid]
        with pytest.raises(ModelBehaviorError):
            await invoke({"scores": values})
        assert calls == []

    assert await invoke({"scores": {"a": 0, "b": 10} if keyword_values else [0, 10]}) == 10
    assert await invoke({}) == 0
    assert await invoke({"scores": {} if keyword_values else []}) == 0
    assert calls == [10, 0, 0]


@pytest.mark.asyncio
async def test_sync_function_runs_via_to_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {"to_thread": 0, "func": 0}

    def sync_func() -> str:
        calls["func"] += 1
        return "ok"

    async def fake_to_thread(
        func: Callable[..., Any],
        /,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        calls["to_thread"] += 1
        return func(*args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", fake_to_thread)

    tool = function_tool(sync_func)
    result = await tool.on_invoke_tool(
        ToolContext(None, tool_name=tool.name, tool_call_id="1", tool_arguments=""), ""
    )
    assert result == "ok"
    assert calls["to_thread"] == 1
    assert calls["func"] == 1


@pytest.mark.asyncio
async def test_sync_function_does_not_block_event_loop() -> None:
    def sync_func() -> str:
        time.sleep(0.2)
        return "ok"

    tool = function_tool(sync_func)

    async def run_tool() -> Any:
        return await tool.on_invoke_tool(
            ToolContext(None, tool_name=tool.name, tool_call_id="1", tool_arguments=""), ""
        )

    tool_task: asyncio.Task[Any] = asyncio.create_task(run_tool())
    background_task: asyncio.Task[None] = asyncio.create_task(asyncio.sleep(0.01))

    done, pending = await asyncio.wait(
        {tool_task, background_task},
        return_when=asyncio.FIRST_COMPLETED,
    )

    try:
        assert background_task in done
        assert tool_task in pending
        assert await tool_task == "ok"
    finally:
        if not background_task.done():
            background_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await background_task
        if not tool_task.done():
            tool_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await tool_task


class Foo(BaseModel):
    a: int
    b: int = 5


class Bar(TypedDict):
    x: str
    y: int


def complex_args_function(foo: Foo, bar: Bar, baz: str = "hello"):
    return f"{foo.a + foo.b} {bar['x']}{bar['y']} {baz}"


@tool_input_guardrail
def reject_args_guardrail(data: ToolInputGuardrailData) -> ToolGuardrailFunctionOutput:
    """Reject tool calls for test purposes."""
    return ToolGuardrailFunctionOutput.reject_content(
        message="blocked",
        output_info={"tool": data.context.tool_name},
    )


@tool_output_guardrail
def allow_output_guardrail(data: ToolOutputGuardrailData) -> ToolGuardrailFunctionOutput:
    """Allow tool outputs for test purposes."""
    return ToolGuardrailFunctionOutput.allow(output_info={"echo": data.output})


@pytest.mark.asyncio
async def test_complex_args_function():
    tool = function_tool(complex_args_function, failure_error_function=None)
    assert tool.name == "complex_args_function"

    valid_json = json.dumps(
        {
            "foo": Foo(a=1).model_dump(),
            "bar": Bar(x="hello", y=10),
        }
    )
    result = await tool.on_invoke_tool(
        ToolContext(None, tool_name=tool.name, tool_call_id="1", tool_arguments=valid_json),
        valid_json,
    )
    assert result == "6 hello10 hello"

    valid_json = json.dumps(
        {
            "foo": Foo(a=1, b=2).model_dump(),
            "bar": Bar(x="hello", y=10),
        }
    )
    result = await tool.on_invoke_tool(
        ToolContext(None, tool_name=tool.name, tool_call_id="1", tool_arguments=valid_json),
        valid_json,
    )
    assert result == "3 hello10 hello"

    valid_json = json.dumps(
        {
            "foo": Foo(a=1, b=2).model_dump(),
            "bar": Bar(x="hello", y=10),
            "baz": "world",
        }
    )
    result = await tool.on_invoke_tool(
        ToolContext(None, tool_name=tool.name, tool_call_id="1", tool_arguments=valid_json),
        valid_json,
    )
    assert result == "3 hello10 world"

    # Missing required argument should raise an error
    with pytest.raises(ModelBehaviorError):
        await tool.on_invoke_tool(
            ToolContext(
                None, tool_name=tool.name, tool_call_id="1", tool_arguments='{"foo": {"a": 1}}'
            ),
            '{"foo": {"a": 1}}',
        )


def test_function_config_overrides():
    tool = function_tool(simple_function, name_override="custom_name")
    assert tool.name == "custom_name"

    tool = function_tool(simple_function, description_override="custom description")
    assert tool.description == "custom description"

    tool = function_tool(
        simple_function,
        name_override="custom_name",
        description_override="custom description",
    )
    assert tool.name == "custom_name"
    assert tool.description == "custom description"


def test_func_schema_is_strict():
    tool = function_tool(simple_function)
    assert tool.strict_json_schema, "Should be strict by default"
    assert (
        "additionalProperties" in tool.params_json_schema
        and not tool.params_json_schema["additionalProperties"]
    )

    tool = function_tool(complex_args_function)
    assert tool.strict_json_schema, "Should be strict by default"
    assert (
        "additionalProperties" in tool.params_json_schema
        and not tool.params_json_schema["additionalProperties"]
    )


def test_manual_function_tool_normalizes_typeless_object_schemas():
    async def run_function(ctx: ToolContext[Any], args: str) -> str:
        return args

    tool = FunctionTool(
        name="test",
        description="Processes nested data",
        params_json_schema={
            "properties": {
                "config": {"properties": {"key": {"type": "string"}}},
                "optional": {
                    "type": ["object", "null"],
                    "properties": {"value": {"type": "integer"}},
                },
            }
        },
        on_invoke_tool=run_function,
    )

    assert tool.strict_json_schema is True
    assert tool.params_json_schema == {
        "type": "object",
        "properties": {
            "config": {
                "type": "object",
                "properties": {"key": {"type": "string"}},
                "additionalProperties": False,
                "required": ["key"],
            },
            "optional": {
                "type": ["object", "null"],
                "properties": {"value": {"type": "integer"}},
                "additionalProperties": False,
                "required": ["value"],
            },
        },
        "additionalProperties": False,
        "required": ["config", "optional"],
    }


@pytest.mark.parametrize(
    ("definition_name", "ref"),
    [
        ("Value", "#/$defs/Value"),
        ("A B", "#/$defs/A%20B"),
        ("café", "#/$defs/caf%C3%A9"),
        ("A%20B", "#/$defs/A%2520B"),
        ("a/b", "#/$defs/a%7E1b"),
        ("a~1b", "#/$defs/a%7E01b"),
        ("A+B", "#/$defs/A+B"),
        ("A+B", "#/$defs/A%2BB"),
        ("Value", "#/%24defs%2FValue"),
    ],
)
def test_function_tool_uri_fragment_preserves_schema_meaning(definition_name, ref):
    async def run_function(ctx: ToolContext[Any], args: str) -> str:
        return args

    schema = {
        "type": "object",
        "properties": {"value": {"$ref": ref, "description": "value"}},
        "$defs": {definition_name: {"type": "string"}},
    }
    validator = Draft202012Validator(schema)
    assert validator.is_valid({"value": "text"})
    assert not validator.is_valid({"value": 1})

    tool = FunctionTool(
        name="test", description="test", params_json_schema=schema, on_invoke_tool=run_function
    )

    assert tool.params_json_schema["properties"]["value"] == {
        "type": "string",
        "description": "value",
    }
    strict_validator = Draft202012Validator(tool.params_json_schema)
    assert strict_validator.is_valid({"value": "text"})
    assert not strict_validator.is_valid({"value": 1})


def test_function_tool_uri_fragment_does_not_select_literal_percent_name():
    async def run_function(ctx: ToolContext[Any], args: str) -> str:
        return args

    tool = FunctionTool(
        name="test",
        description="test",
        params_json_schema={
            "type": "object",
            "properties": {"value": {"$ref": "#/$defs/A%20B", "description": "value"}},
            "$defs": {"A B": {"type": "string"}, "A%20B": {"type": "integer"}},
        },
        on_invoke_tool=run_function,
    )

    validator = Draft202012Validator(tool.params_json_schema)
    assert validator.is_valid({"value": "text"})
    assert not validator.is_valid({"value": 1})


def test_function_tool_uri_fragment_rejects_invalid_utf8():
    async def run_function(ctx: ToolContext[Any], args: str) -> str:
        return args

    with pytest.raises(UnicodeDecodeError):
        FunctionTool(
            name="test",
            description="test",
            params_json_schema={
                "type": "object",
                "properties": {"value": {"$ref": "#/$defs/%FF", "description": "value"}},
                "$defs": {"\ufffd": {"type": "string"}},
            },
            on_invoke_tool=run_function,
        )


def test_function_tool_uri_fragment_rejects_nested_resource():
    async def run_function(ctx: ToolContext[Any], args: str) -> str:
        return args

    with pytest.raises(UserError, match=r"nested `\$id` resource"):
        FunctionTool(
            name="test",
            description="test",
            params_json_schema={
                "type": "object",
                "properties": {"value": {"$ref": "#/$defs/A%20B", "description": "value"}},
                "$defs": {"A B": {"$id": "https://example.test/nested", "type": "string"}},
            },
            on_invoke_tool=run_function,
        )


def test_manual_function_tool_rejects_root_union():
    async def run_function(ctx: ToolContext[Any], args: str) -> str:
        return args

    with pytest.raises(UserError, match="root of a strict JSON schema"):
        FunctionTool(
            name="test",
            description="Processes nullable data",
            params_json_schema={
                "anyOf": [
                    {"properties": {"value": {"type": "string"}}},
                    {"type": "null"},
                ]
            },
            on_invoke_tool=run_function,
        )


def test_manual_function_tool_rejects_nested_typeless_open_map():
    async def run_function(ctx: ToolContext[Any], args: str) -> str:
        return args

    with pytest.raises(UserError, match="additionalProperties"):
        FunctionTool(
            name="test",
            description="Processes metadata",
            params_json_schema={
                "type": "object",
                "properties": {
                    "metadata": {"additionalProperties": {"type": "string"}},
                },
            },
            on_invoke_tool=run_function,
        )


@pytest.mark.asyncio
async def test_manual_function_tool_creation_works():
    def do_some_work(data: str) -> str:
        return f"{data}_done"

    class FunctionArgs(BaseModel):
        data: str

    async def run_function(ctx: RunContextWrapper[Any], args: str) -> str:
        parsed = FunctionArgs.model_validate_json(args)
        return do_some_work(data=parsed.data)

    tool = FunctionTool(
        name="test",
        description="Processes extracted user data",
        params_json_schema=FunctionArgs.model_json_schema(),
        on_invoke_tool=run_function,
    )

    assert tool.name == "test"
    assert tool.description == "Processes extracted user data"
    for key, value in FunctionArgs.model_json_schema().items():
        assert tool.params_json_schema[key] == value
    assert tool.strict_json_schema

    result = await tool.on_invoke_tool(
        ToolContext(
            None, tool_name=tool.name, tool_call_id="1", tool_arguments='{"data": "hello"}'
        ),
        '{"data": "hello"}',
    )
    assert result == "hello_done"

    tool_not_strict = FunctionTool(
        name="test",
        description="Processes extracted user data",
        params_json_schema=FunctionArgs.model_json_schema(),
        on_invoke_tool=run_function,
        strict_json_schema=False,
    )

    assert not tool_not_strict.strict_json_schema
    assert "additionalProperties" not in tool_not_strict.params_json_schema

    result = await tool_not_strict.on_invoke_tool(
        ToolContext(
            None,
            tool_name=tool_not_strict.name,
            tool_call_id="1",
            tool_arguments='{"data": "hello", "bar": "baz"}',
        ),
        '{"data": "hello", "bar": "baz"}',
    )
    assert result == "hello_done"


@pytest.mark.asyncio
async def test_function_tool_default_error_works():
    def my_func(a: int, b: int = 5):
        raise ValueError("test")

    tool = function_tool(my_func)
    ctx = ToolContext(None, tool_name=tool.name, tool_call_id="1", tool_arguments="")

    result = await tool.on_invoke_tool(ctx, "")
    assert result == "An error occurred while running the tool."

    result = await tool.on_invoke_tool(ctx, "{}")
    assert result == "An error occurred while running the tool."

    result = await tool.on_invoke_tool(ctx, '{"a": 1}')
    assert result == default_tool_error_function(ctx, ValueError("test"))

    result = await tool.on_invoke_tool(ctx, '{"a": 1, "b": 2}')
    assert result == default_tool_error_function(ctx, ValueError("test"))


@pytest.mark.asyncio
async def test_sync_custom_error_function_works():
    def my_func(a: int, b: int = 5):
        raise ValueError("test")

    def custom_sync_error_function(ctx: RunContextWrapper[Any], error: Exception) -> str:
        return f"error_{error.__class__.__name__}"

    tool = function_tool(my_func, failure_error_function=custom_sync_error_function)
    ctx = ToolContext(None, tool_name=tool.name, tool_call_id="1", tool_arguments="")

    result = await tool.on_invoke_tool(ctx, "")
    assert result == "error_ModelBehaviorError"

    result = await tool.on_invoke_tool(ctx, "{}")
    assert result == "error_ModelBehaviorError"

    result = await tool.on_invoke_tool(ctx, '{"a": 1}')
    assert result == "error_ValueError"

    result = await tool.on_invoke_tool(ctx, '{"a": 1, "b": 2}')
    assert result == "error_ValueError"


@pytest.mark.asyncio
async def test_async_custom_error_function_works():
    async def my_func(a: int, b: int = 5):
        raise ValueError("test")

    def custom_sync_error_function(ctx: RunContextWrapper[Any], error: Exception) -> str:
        return f"error_{error.__class__.__name__}"

    tool = function_tool(my_func, failure_error_function=custom_sync_error_function)
    ctx = ToolContext(None, tool_name=tool.name, tool_call_id="1", tool_arguments="")

    result = await tool.on_invoke_tool(ctx, "")
    assert result == "error_ModelBehaviorError"

    result = await tool.on_invoke_tool(ctx, "{}")
    assert result == "error_ModelBehaviorError"

    result = await tool.on_invoke_tool(ctx, '{"a": 1}')
    assert result == "error_ValueError"

    result = await tool.on_invoke_tool(ctx, '{"a": 1, "b": 2}')
    assert result == "error_ValueError"


class BoolCtx(BaseModel):
    enable_tools: bool


@pytest.mark.asyncio
async def test_is_enabled_bool_and_callable():
    @function_tool(is_enabled=False)
    def disabled_tool():
        return "nope"

    async def cond_enabled(ctx: RunContextWrapper[BoolCtx], agent: AgentBase) -> bool:
        return ctx.context.enable_tools

    @function_tool(is_enabled=cond_enabled)
    def another_tool():
        return "hi"

    async def third_tool_on_invoke_tool(ctx: RunContextWrapper[Any], args: str) -> str:
        return "third"

    third_tool = FunctionTool(
        name="third_tool",
        description="third tool",
        on_invoke_tool=third_tool_on_invoke_tool,
        is_enabled=lambda ctx, agent: ctx.context.enable_tools,
        params_json_schema={},
    )

    agent = Agent(name="t", tools=[disabled_tool, another_tool, third_tool])
    context_1 = RunContextWrapper(BoolCtx(enable_tools=False))
    context_2 = RunContextWrapper(BoolCtx(enable_tools=True))

    tools_with_ctx = await agent.get_all_tools(context_1)
    assert tools_with_ctx == []

    tools_with_ctx = await agent.get_all_tools(context_2)
    assert len(tools_with_ctx) == 2
    assert tools_with_ctx[0].name == "another_tool"
    assert tools_with_ctx[1].name == "third_tool"


@pytest.mark.asyncio
async def test_get_all_tools_cancels_sibling_enablement_checks_on_error() -> None:
    slow_started = asyncio.Event()
    slow_cancelled = asyncio.Event()
    slow_finished = asyncio.Event()

    async def slow_enabled(_ctx: RunContextWrapper[Any], _agent: AgentBase) -> bool:
        slow_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            slow_cancelled.set()
            raise
        finally:
            slow_finished.set()
        return True

    async def failing_enabled(_ctx: RunContextWrapper[Any], _agent: AgentBase) -> bool:
        await slow_started.wait()
        raise RuntimeError("enablement failed")

    @function_tool(is_enabled=slow_enabled)
    def slow_tool() -> str:
        return "slow"

    @function_tool(is_enabled=failing_enabled)
    def failing_tool() -> str:
        return "failing"

    agent = Agent(name="t", tools=[slow_tool, failing_tool])

    with pytest.raises(RuntimeError, match="enablement failed"):
        await agent.get_all_tools(RunContextWrapper(None))

    assert slow_cancelled.is_set()
    assert slow_finished.is_set()


@pytest.mark.asyncio
async def test_get_all_tools_preserves_explicit_tool_search_when_deferred_tools_are_disabled():
    async def deferred_enabled(ctx: RunContextWrapper[BoolCtx], agent: AgentBase) -> bool:
        return ctx.context.enable_tools

    @function_tool(defer_loading=True, is_enabled=deferred_enabled)
    def deferred_lookup() -> str:
        return "loaded"

    agent = Agent(name="t", tools=[deferred_lookup, ToolSearchTool()])

    tools_with_disabled_context = await agent.get_all_tools(
        RunContextWrapper(BoolCtx(enable_tools=False))
    )
    assert len(tools_with_disabled_context) == 1
    assert isinstance(tools_with_disabled_context[0], ToolSearchTool)

    tools_with_enabled_context = await agent.get_all_tools(
        RunContextWrapper(BoolCtx(enable_tools=True))
    )
    assert tools_with_enabled_context[0] is deferred_lookup
    assert isinstance(tools_with_enabled_context[1], ToolSearchTool)


@pytest.mark.asyncio
async def test_get_all_tools_keeps_tool_search_for_namespace_only_tools():
    namespaced_lookup = tool_namespace(
        name="crm",
        description="CRM tools",
        tools=[function_tool(lambda account_id: account_id, name_override="lookup_account")],
    )[0]

    agent = Agent(name="t", tools=[namespaced_lookup, ToolSearchTool()])

    tools = await agent.get_all_tools(RunContextWrapper(BoolCtx(enable_tools=False)))

    assert tools[0] is namespaced_lookup
    assert isinstance(tools[1], ToolSearchTool)


@pytest.mark.asyncio
async def test_get_all_tools_keeps_tool_search_for_deferred_hosted_mcp() -> None:
    hosted_mcp = HostedMCPTool(
        tool_config=cast(
            Any,
            {
                "type": "mcp",
                "server_label": "crm_server",
                "server_url": "https://example.com/mcp",
                "defer_loading": True,
            },
        )
    )
    agent = Agent(name="t", tools=[hosted_mcp, ToolSearchTool()])

    tools = await agent.get_all_tools(RunContextWrapper(BoolCtx(enable_tools=False)))

    assert tools[0] is hosted_mcp
    assert isinstance(tools[1], ToolSearchTool)


@pytest.mark.asyncio
async def test_async_failure_error_function_is_awaited() -> None:
    async def failure_handler(ctx: RunContextWrapper[Any], exc: Exception) -> str:
        return f"handled:{exc}"

    @function_tool(failure_error_function=lambda ctx, exc: failure_handler(ctx, exc))
    def boom() -> None:
        """Always raises to trigger the failure handler."""
        raise RuntimeError("kapow")

    ctx = ToolContext(None, tool_name=boom.name, tool_call_id="boom", tool_arguments="{}")
    result = await boom.on_invoke_tool(ctx, "{}")
    assert result.startswith("handled:")


@pytest.mark.asyncio
async def test_failure_error_function_normalizes_cancelled_error_to_exception() -> None:
    seen_error: Exception | None = None

    def failure_handler(_ctx: RunContextWrapper[Any], error: Exception) -> str:
        nonlocal seen_error
        assert isinstance(error, Exception)
        assert not isinstance(error, asyncio.CancelledError)
        seen_error = error
        return f"handled:{error}"

    tool = function_tool(lambda: "ok", failure_error_function=failure_handler)

    result = await tool_module.maybe_invoke_function_tool_failure_error_function(
        function_tool=tool,
        context=RunContextWrapper(None),
        error=asyncio.CancelledError(),
    )

    assert result == "handled:Tool execution cancelled."
    assert seen_error is not None
    assert str(seen_error) == "Tool execution cancelled."


@pytest.mark.asyncio
async def test_default_failure_error_function_is_resolved_at_invoke_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(a: int) -> None:
        raise ValueError(f"boom:{a}")

    tool = function_tool(boom)

    def patched_default(_ctx: RunContextWrapper[Any], error: Exception) -> str:
        return f"patched:{error}"

    monkeypatch.setattr(tool_module, "default_tool_error_function", patched_default)

    ctx = ToolContext(None, tool_name=tool.name, tool_call_id="1", tool_arguments='{"a": 7}')
    result = await tool.on_invoke_tool(ctx, '{"a": 7}')
    assert result == "patched:boom:7"


@pytest.mark.asyncio
async def test_manual_function_tool_uses_default_failure_error_function() -> None:
    async def on_invoke_tool(_ctx: ToolContext[Any], _args: str) -> str:
        raise asyncio.CancelledError("manual-tool-cancelled")

    manual_tool = FunctionTool(
        name="manual_cancel_tool",
        description="manual cancel",
        params_json_schema={},
        on_invoke_tool=on_invoke_tool,
    )

    result = await tool_module.maybe_invoke_function_tool_failure_error_function(
        function_tool=manual_tool,
        context=RunContextWrapper(None),
        error=asyncio.CancelledError("manual-tool-cancelled"),
    )

    expected = "An error occurred while running the tool."
    assert result == expected
    assert (
        tool_module.resolve_function_tool_failure_error_function(manual_tool)
        is default_tool_error_function
    )


@pytest.mark.asyncio
async def test_failure_error_function_survives_dataclasses_replace() -> None:
    def failure_handler(_ctx: RunContextWrapper[Any], error: Exception) -> str:
        return f"handled:{error}"

    tool = function_tool(lambda: "ok", failure_error_function=failure_handler)
    copied_tool = dataclasses.replace(tool, name="copied_tool")

    result = await tool_module.maybe_invoke_function_tool_failure_error_function(
        function_tool=copied_tool,
        context=RunContextWrapper(None),
        error=asyncio.CancelledError(),
    )

    assert result == "handled:Tool execution cancelled."
    assert tool_module.resolve_function_tool_failure_error_function(copied_tool) is failure_handler


@pytest.mark.asyncio
async def test_replaced_function_tool_normal_failure_uses_replaced_policy() -> None:
    def boom() -> None:
        raise RuntimeError("kapow")

    replaced_tool = dataclasses.replace(
        function_tool(boom),
        name="replaced_tool",
        _failure_error_function=None,
        _use_default_failure_error_function=False,
    )

    with pytest.raises(RuntimeError, match="kapow"):
        await replaced_tool.on_invoke_tool(
            ToolContext(None, tool_name=replaced_tool.name, tool_call_id="1", tool_arguments=""),
            "",
        )


@pytest.mark.asyncio
async def test_shallow_copied_function_tool_normal_failure_uses_copied_policy() -> None:
    def boom() -> None:
        raise RuntimeError("kapow")

    original_tool = function_tool(boom)
    custom_state = {"cache": ["alpha"]}
    cast(Any, original_tool).custom_state = custom_state

    copied_tool = copy.copy(original_tool)
    copied_tool.name = "copied_tool"
    copied_tool._failure_error_function = None
    copied_tool._use_default_failure_error_function = False

    with pytest.raises(RuntimeError, match="kapow"):
        await copied_tool.on_invoke_tool(
            ToolContext(None, tool_name=copied_tool.name, tool_call_id="1", tool_arguments=""),
            "",
        )

    assert cast(Any, copied_tool).custom_state is custom_state


@dataclasses.dataclass(init=False)
class _CustomConstructorFunctionTool(FunctionTool):
    """FunctionTool subclass with its own constructor, like the sandbox shell tools."""

    session: Any = dataclasses.field(init=False, repr=False, compare=False)

    def __init__(self, *, session: Any) -> None:
        self.session = session
        super().__init__(
            name="custom_constructor_tool",
            description="Tool with a custom constructor.",
            params_json_schema={
                "type": "object",
                "properties": {},
                "required": [],
                "additionalProperties": False,
            },
            on_invoke_tool=self._invoke,
        )

    async def _invoke(self, _ctx: ToolContext[Any], raw_input: str) -> str:
        # Reads instance state so a copy that is still bound to the original is visible.
        return f"{self.session}:{raw_input}"


@dataclasses.dataclass
class _PostInitStateFunctionTool(FunctionTool):
    """FunctionTool subclass whose lifecycle hook owns additional shallow state."""

    post_init_calls: int = dataclasses.field(default=0, init=False)
    derived_state: list[str] = dataclasses.field(default_factory=list, init=False)

    def __post_init__(self) -> None:
        super().__post_init__()
        self.post_init_calls += 1
        self.derived_state.append(f"initialized-{self.post_init_calls}")


def _tool_context(tool: FunctionTool) -> ToolContext[Any]:
    return ToolContext(None, tool_name=tool.name, tool_call_id="1", tool_arguments="{}")


@pytest.mark.asyncio
async def test_shallow_copy_supports_function_tool_subclass_constructors() -> None:
    session = object()
    original_tool = _CustomConstructorFunctionTool(session=session)

    copied_tool = copy.copy(original_tool)

    assert isinstance(copied_tool, _CustomConstructorFunctionTool)
    assert copied_tool is not original_tool
    assert copied_tool.session is session
    assert copied_tool.name == original_tool.name
    assert await copied_tool.on_invoke_tool(_tool_context(copied_tool), "{}") == f"{session}:{{}}"


@pytest.mark.asyncio
async def test_shallow_copied_subclass_invoker_uses_the_copied_instance_state() -> None:
    original_tool = _CustomConstructorFunctionTool(session="original-session")

    copied_tool = copy.copy(original_tool)
    copied_tool.session = "copied-session"

    # The subclass passes its own bound method as the invoker, so the copy must be
    # rebound; otherwise it keeps reading the original instance's session.
    assert await copied_tool.on_invoke_tool(_tool_context(copied_tool), "{}") == (
        "copied-session:{}"
    )
    assert await original_tool.on_invoke_tool(_tool_context(original_tool), "{}") == (
        "original-session:{}"
    )


@pytest.mark.asyncio
async def test_shallow_copy_preserves_callable_with_bound_method_metadata() -> None:
    async def invoke(_ctx: ToolContext[Any], raw_input: str) -> str:
        return raw_input

    async def metadata_target(_tool: FunctionTool, _ctx: ToolContext[Any], _raw_input: str) -> str:
        return "metadata-target"

    class CallableProxy:
        def __init__(self, owner: FunctionTool) -> None:
            self.__self__ = owner
            self.__func__ = metadata_target

        async def __call__(self, _ctx: ToolContext[Any], _raw_input: str) -> str:
            return "proxy-call"

    original_tool = FunctionTool(
        name="callable_proxy_tool",
        description="Tool with bound-method-like callable metadata.",
        params_json_schema={},
        on_invoke_tool=invoke,
    )
    proxy = CallableProxy(original_tool)
    original_tool.on_invoke_tool = proxy

    copied_tool = copy.copy(original_tool)

    assert copied_tool.on_invoke_tool is proxy
    assert await copied_tool.on_invoke_tool(_tool_context(copied_tool), "{}") == "proxy-call"


def test_shallow_copy_does_not_rerun_subclass_post_init() -> None:
    async def invoke(_ctx: ToolContext[Any], raw_input: str) -> str:
        return raw_input

    original_tool = _PostInitStateFunctionTool(
        name="post_init_tool",
        description="Tool with subclass post-init state.",
        params_json_schema={},
        on_invoke_tool=invoke,
    )
    original_tool.derived_state.append("mutated")

    copied_tool = copy.copy(original_tool)

    assert copied_tool.post_init_calls == 1
    assert copied_tool.derived_state is original_tool.derived_state
    assert copied_tool.derived_state == ["initialized-1", "mutated"]


def test_tool_namespace_supports_function_tool_subclass_constructors() -> None:
    original_tool = _CustomConstructorFunctionTool(session=object())

    namespaced_tool = tool_namespace(
        name="workspace",
        description="Workspace tools.",
        tools=[original_tool],
    )[0]

    assert isinstance(namespaced_tool, _CustomConstructorFunctionTool)
    assert namespaced_tool.qualified_name == "workspace.custom_constructor_tool"
    assert original_tool.qualified_name == "custom_constructor_tool"


class _NamespacePolicyTool(FunctionTool):
    def __init__(self) -> None:
        self.calls: list[str] = []
        super().__init__(
            name="delete_item",
            description="Delete an item.",
            params_json_schema={"type": "object", "properties": {}},
            on_invoke_tool=self._invoke,
            needs_approval=self._requires_review,
            is_enabled=self._enabled,
        )

    async def _invoke(self, ctx: ToolContext[Any], raw_input: str) -> str:
        self.calls.append(self.qualified_name)
        return "deleted"

    async def _requires_review(
        self, ctx: RunContextWrapper[Any], params: dict[str, Any], call_id: str
    ) -> bool:
        return self.qualified_name == "production.delete_item"

    def _enabled(self, ctx: RunContextWrapper[Any], agent: AgentBase[Any]) -> bool:
        return self.qualified_name != "readonly.delete_item"


@pytest.mark.asyncio
async def test_tool_namespace_uses_copied_tool_for_approval() -> None:
    original = _NamespacePolicyTool()
    tool = tool_namespace(name="production", description="Production", tools=[original])[0]
    call = function_call("delete_item", {}, call_id="delete", namespace="production")
    model = ScriptedModel([[call], [assistant_message("done")]])
    agent = Agent(name="test", tools=[tool, ToolSearchTool()], model=model)

    result = await Runner.run(agent, "Delete an item")

    assert original.calls == []
    assert len(result.interruptions) == 1
    assert result.interruptions[0].tool_namespace == "production"


@pytest.mark.asyncio
async def test_tool_namespace_uses_copied_tool_for_enablement() -> None:
    original = _NamespacePolicyTool()
    tool = tool_namespace(name="readonly", description="Read only", tools=[original])[0]
    agent = Agent(name="test", tools=[original, tool])

    assert await agent.get_all_tools(RunContextWrapper(None)) == [original]


def test_tool_namespace_preserves_external_policy_methods() -> None:
    owner = _NamespacePolicyTool()
    original = function_tool(argless_function)
    original.needs_approval = owner._requires_review
    original.is_enabled = owner._enabled

    tool = tool_namespace(name="production", description="Production", tools=[original])[0]

    assert tool.needs_approval is original.needs_approval
    assert tool.is_enabled is original.is_enabled


@pytest.mark.asyncio
async def test_tool_namespace_preserves_wrapped_approval_policy() -> None:
    original = _NamespacePolicyTool()

    class ReviewRequired:
        # Transparent decorators can forward all three attributes from a bound method.
        __class__ = property(lambda self: MethodType)
        __self__ = original
        __func__ = staticmethod(_NamespacePolicyTool._requires_review)

        async def __call__(
            self, ctx: RunContextWrapper[Any], params: dict[str, Any], call_id: str
        ) -> bool:
            return True

    original.needs_approval = ReviewRequired()
    tool = tool_namespace(name="staging", description="Staging", tools=[original])[0]

    assert callable(tool.needs_approval)
    assert await tool.needs_approval(RunContextWrapper(None), {}, "delete")


@pytest.mark.asyncio
@pytest.mark.parametrize("copy_style", ["replace", "shallow_copy"])
async def test_copied_function_tool_invalid_input_uses_current_name(copy_style: str) -> None:
    def echo(value: str) -> str:
        return value

    original_tool = function_tool(
        echo,
        name_override="original_tool",
        failure_error_function=None,
    )
    if copy_style == "replace":
        copied_tool = dataclasses.replace(original_tool, name="copied_tool")
    else:
        copied_tool = copy.copy(original_tool)
        copied_tool.name = "copied_tool"

    with pytest.raises(ModelBehaviorError, match="Invalid JSON input for tool copied_tool"):
        await copied_tool.on_invoke_tool(
            ToolContext(
                None,
                tool_name=copied_tool.name,
                tool_call_id="1",
                tool_arguments="{}",
            ),
            "{}",
        )


def test_function_tool_does_not_mutate_params_json_schema() -> None:
    async def noop(ctx: ToolContext[Any], input: str) -> str:
        return ""

    schema = {"type": "object", "properties": {"x": {"type": "string"}}}
    schema_snapshot = copy.deepcopy(schema)

    tool = FunctionTool(
        name="t",
        description="d",
        params_json_schema=schema,
        on_invoke_tool=noop,
        strict_json_schema=True,
    )

    assert schema == schema_snapshot
    assert tool.params_json_schema is not schema
    assert tool.params_json_schema["additionalProperties"] is False
    assert tool.params_json_schema["required"] == ["x"]


@pytest.mark.parametrize(
    ("parent", "use_ref"),
    [
        ({"type": "object", "properties": {}}, True),
        ({"type": "object"}, True),
        ({}, True),
        ({"type": "object", "properties": {}}, False),
    ],
)
def test_function_tool_rejects_single_all_of_that_broadens_closed_parent(
    parent: dict[str, Any], use_ref: bool
) -> None:
    async def noop(ctx: ToolContext[Any], input: str) -> str:
        return ""

    entry = {"type": "object", "properties": {"value": {"type": "string"}}}
    schema = {
        **parent,
        "additionalProperties": False,
        "$defs": {"Entry": entry},
        "allOf": [{"$ref": "#/$defs/Entry"} if use_ref else copy.deepcopy(entry)],
    }
    original = copy.deepcopy(schema)
    validator = Draft202012Validator(original)
    assert validator.is_valid({})
    assert not validator.is_valid({"value": "example"})

    with pytest.raises(UserError, match="singleton `allOf`.*properties"):
        FunctionTool(name="t", description="d", params_json_schema=schema, on_invoke_tool=noop)

    assert schema == original
    non_strict_tool = FunctionTool(
        name="t",
        description="d",
        params_json_schema=schema,
        on_invoke_tool=noop,
        strict_json_schema=False,
    )
    assert non_strict_tool.params_json_schema == original
    assert not Draft202012Validator(non_strict_tool.params_json_schema).is_valid(
        {"value": "example"}
    )


@pytest.mark.parametrize("parent", [{"type": "object"}, {"type": "object", "properties": {}}])
def test_function_tool_single_all_of_wrapper_remains_strict(parent: dict[str, Any]) -> None:
    async def noop(ctx: ToolContext[Any], input: str) -> str:
        return ""

    schema = {
        **parent,
        "description": "wrapper",
        "allOf": [{"type": "object", "properties": {"value": {"type": "string"}}}],
    }
    original = copy.deepcopy(schema)
    tool = FunctionTool(name="t", description="d", params_json_schema=schema, on_invoke_tool=noop)

    assert schema == original
    assert tool.params_json_schema["description"] == "wrapper"
    assert tool.params_json_schema["required"] == ["value"]
    validator = Draft202012Validator(tool.params_json_schema)
    assert validator.is_valid({"value": "example"})
    assert not validator.is_valid({})
    assert not validator.is_valid({"value": "example", "extra": True})


def test_function_tool_nested_single_all_of_ref_wrapper_remains_strict() -> None:
    async def noop(ctx: ToolContext[Any], input: str) -> str:
        return ""

    schema = {
        "type": "object",
        "components": {
            "schemas": {
                "Inner": {"type": "object", "properties": {"value": {"type": "string"}}},
                "Outer": {"type": "object", "allOf": [{"$ref": "#/components/schemas/Inner"}]},
            }
        },
        "allOf": [{"$ref": "#/components/schemas/Outer"}],
    }
    original = copy.deepcopy(schema)
    tool = FunctionTool(name="t", description="d", params_json_schema=schema, on_invoke_tool=noop)

    assert schema == original
    assert tool.params_json_schema["required"] == ["value"]
    assert "allOf" not in tool.params_json_schema
    validator = Draft202012Validator(tool.params_json_schema)
    assert validator.is_valid({"value": "example"})
    assert not validator.is_valid({"value": "example", "extra": True})


def test_function_tool_single_all_of_closed_empty_object_remains_strict() -> None:
    async def noop(ctx: ToolContext[Any], input: str) -> str:
        return ""

    schema = {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
        "allOf": [{"type": "object", "properties": {}}],
    }
    tool = FunctionTool(name="t", description="d", params_json_schema=schema, on_invoke_tool=noop)

    validator = Draft202012Validator(tool.params_json_schema)
    assert validator.is_valid({})
    assert not validator.is_valid({"value": "example"})


def test_function_tool_rejects_deep_schema_before_copying() -> None:
    async def noop(ctx: ToolContext[Any], input: str) -> str:
        return ""

    schema = _nested_object_schema(1_000)

    with pytest.raises(UserError, match="too deeply nested"):
        FunctionTool(
            name="strict_tool",
            description="Uses a strict schema",
            params_json_schema=schema,
            on_invoke_tool=noop,
        )

    non_strict_tool = FunctionTool(
        name="non_strict_tool",
        description="Uses the original schema",
        params_json_schema=schema,
        on_invoke_tool=noop,
        strict_json_schema=False,
    )
    assert non_strict_tool.params_json_schema is schema


def test_function_tool_rejects_deeply_chained_refs_before_conversion() -> None:
    async def noop(ctx: ToolContext[Any], input: str) -> str:
        return ""

    with pytest.raises(UserError, match="too deeply nested"):
        FunctionTool(
            name="strict_tool",
            description="Uses a strict schema",
            params_json_schema=_chained_ref_schema(1_000),
            on_invoke_tool=noop,
        )


def test_function_tool_rejects_deep_output_schema_before_copying() -> None:
    async def noop(ctx: ToolContext[Any], input: str) -> str:
        return ""

    with pytest.raises(UserError, match="too deeply nested"):
        FunctionTool(
            name="output_tool",
            description="Uses a structured output schema",
            params_json_schema={"type": "object", "properties": {}},
            on_invoke_tool=noop,
            output_json_schema=_nested_object_schema(1_000),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("input_json", ["[]", '"value"', "123", "null", "true"])
async def test_function_tool_rejects_non_object_json_input(input_json: str) -> None:
    def echo(value: str) -> str:
        return value

    tool = function_tool(
        echo,
        name_override="echo_tool",
        failure_error_function=None,
    )

    with pytest.raises(
        ModelBehaviorError,
        match="Invalid JSON input for tool echo_tool: expected a JSON object",
    ):
        await tool.on_invoke_tool(
            ToolContext(
                None,
                tool_name="echo_tool",
                tool_call_id="1",
                tool_arguments=input_json,
            ),
            input_json,
        )


@pytest.mark.asyncio
async def test_function_tool_bad_json_redacts_payload_when_dont_log_tool_data(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="openai.agents")
    monkeypatch.setattr(_debug, "DONT_LOG_TOOL_DATA", True)

    def echo(value: str) -> str:
        return value

    tool = function_tool(echo, name_override="echo_tool", failure_error_function=None)
    bad_json = '{"secret":"SECRET_TOKEN_123"'

    with pytest.raises(ModelBehaviorError) as exc_info:
        await tool.on_invoke_tool(
            ToolContext(
                None,
                tool_name="echo_tool",
                tool_call_id="1",
                tool_arguments=bad_json,
            ),
            bad_json,
        )

    assert str(exc_info.value) == "Invalid JSON input for tool echo_tool"
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None
    assert "SECRET_TOKEN_123" not in str(exc_info.value)
    assert "SECRET_TOKEN_123" not in caplog.text


@pytest.mark.asyncio
async def test_function_tool_bad_json_includes_payload_when_tool_logging_enabled(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="openai.agents")
    monkeypatch.setattr(_debug, "DONT_LOG_TOOL_DATA", False)

    def echo(value: str) -> str:
        return value

    tool = function_tool(echo, name_override="echo_tool", failure_error_function=None)
    bad_json = '{"secret":"SECRET_TOKEN_123"'

    with pytest.raises(ModelBehaviorError) as exc_info:
        await tool.on_invoke_tool(
            ToolContext(
                None,
                tool_name="echo_tool",
                tool_call_id="1",
                tool_arguments=bad_json,
            ),
            bad_json,
        )

    assert str(exc_info.value) == f"Invalid JSON input for tool echo_tool: {bad_json}"
    assert isinstance(exc_info.value.__cause__, json.JSONDecodeError)
    assert exc_info.value.__cause__.doc == bad_json
    assert "SECRET_TOKEN_123" in str(exc_info.value)
    assert "SECRET_TOKEN_123" in caplog.text


@pytest.mark.asyncio
async def test_function_tool_argument_logging_excludes_live_context(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    context_secret = "CONTEXT_SECRET_SENTINEL"
    model_argument = "MODEL_ARGUMENT_SENTINEL"

    class SensitiveContext:
        def __repr__(self) -> str:
            return context_secret

    def echo(ctx: ToolContext[Any], value: str) -> str:
        assert isinstance(ctx.context, SensitiveContext)
        return value

    monkeypatch.setattr(_debug, "DONT_LOG_TOOL_DATA", False)
    tool = function_tool(echo)
    live_context = ToolContext(
        SensitiveContext(),
        tool_name=tool.name,
        tool_call_id="sensitive-context",
        tool_arguments=json.dumps({"value": model_argument}),
    )

    with caplog.at_level(logging.DEBUG, logger="openai.agents"):
        assert (
            await tool.on_invoke_tool(
                live_context,
                json.dumps({"value": model_argument}),
            )
            == model_argument
        )

    records = [
        record for record in caplog.records if record.msg == "Tool call args: %s, kwargs: %s"
    ]
    assert len(records) == 1
    record = records[0]
    assert model_argument in logging.Formatter().format(record)
    assert context_secret not in repr(record.__dict__)
    assert isinstance(record.args, tuple)
    logged_args, logged_kwargs = record.args
    assert isinstance(logged_args, list)
    assert isinstance(logged_kwargs, dict)
    assert live_context not in logged_args
    assert live_context not in logged_kwargs.values()


@pytest.mark.asyncio
async def test_default_failure_error_function_survives_deepcopy() -> None:
    def boom() -> None:
        raise RuntimeError("kapow")

    tool = function_tool(boom)
    copied_tool = copy.deepcopy(tool)

    result = await tool_module.maybe_invoke_function_tool_failure_error_function(
        function_tool=copied_tool,
        context=RunContextWrapper(None),
        error=asyncio.CancelledError(),
    )

    expected = "An error occurred while running the tool."
    assert result == expected
    assert (
        tool_module.resolve_function_tool_failure_error_function(copied_tool)
        is default_tool_error_function
    )


def test_function_tool_accepts_guardrail_arguments():
    tool = function_tool(
        simple_function,
        tool_input_guardrails=[reject_args_guardrail],
        tool_output_guardrails=[allow_output_guardrail],
    )

    assert tool.tool_input_guardrails == [reject_args_guardrail]
    assert tool.tool_output_guardrails == [allow_output_guardrail]


def test_function_tool_decorator_accepts_guardrail_arguments():
    @function_tool(
        tool_input_guardrails=[reject_args_guardrail],
        tool_output_guardrails=[allow_output_guardrail],
    )
    def guarded(a: int) -> int:
        return a

    assert guarded.tool_input_guardrails == [reject_args_guardrail]
    assert guarded.tool_output_guardrails == [allow_output_guardrail]


@pytest.mark.asyncio
async def test_invoke_function_tool_timeout_returns_default_message() -> None:
    @function_tool(timeout=0.01)
    async def slow_tool() -> str:
        await asyncio.sleep(0.2)
        return "slow"

    ctx = ToolContext(None, tool_name=slow_tool.name, tool_call_id="slow", tool_arguments="{}")
    result = await tool_module.invoke_function_tool(
        function_tool=slow_tool,
        context=ctx,
        arguments="{}",
    )

    assert isinstance(result, str)
    assert "timed out" in result.lower()
    assert "0.01" in result


@pytest.mark.asyncio
async def test_invoke_function_tool_timeout_uses_custom_error_function() -> None:
    def custom_timeout_error(_ctx: RunContextWrapper[Any], error: Exception) -> str:
        assert isinstance(error, ToolTimeoutError)
        return f"custom_timeout:{error.tool_name}:{error.timeout_seconds:g}"

    @function_tool(timeout=0.01, timeout_error_function=custom_timeout_error)
    async def slow_tool() -> str:
        await asyncio.sleep(0.2)
        return "slow"

    ctx = ToolContext(None, tool_name=slow_tool.name, tool_call_id="slow", tool_arguments="{}")
    result = await tool_module.invoke_function_tool(
        function_tool=slow_tool,
        context=ctx,
        arguments="{}",
    )

    assert result == "custom_timeout:slow_tool:0.01"


@pytest.mark.asyncio
async def test_invoke_function_tool_timeout_can_raise_exception() -> None:
    @function_tool(timeout=0.01, timeout_behavior="raise_exception")
    async def slow_tool() -> str:
        await asyncio.sleep(0.2)
        return "slow"

    ctx = ToolContext(None, tool_name=slow_tool.name, tool_call_id="slow", tool_arguments="{}")
    with pytest.raises(ToolTimeoutError, match="timed out"):
        await tool_module.invoke_function_tool(
            function_tool=slow_tool,
            context=ctx,
            arguments="{}",
        )


@pytest.mark.asyncio
async def test_invoke_function_tool_does_not_rewrite_tool_raised_timeout_error() -> None:
    @function_tool(timeout=1.0, failure_error_function=None)
    async def timeout_tool() -> str:
        raise TimeoutError("tool_internal_timeout")

    ctx = ToolContext(
        None, tool_name=timeout_tool.name, tool_call_id="timeout", tool_arguments="{}"
    )
    with pytest.raises(TimeoutError, match="tool_internal_timeout"):
        await tool_module.invoke_function_tool(
            function_tool=timeout_tool,
            context=ctx,
            arguments="{}",
        )


@pytest.mark.asyncio
async def test_invoke_function_tool_does_not_rewrite_manual_tool_raised_timeout_error() -> None:
    async def on_invoke_tool(_ctx: ToolContext[Any], _args: str) -> str:
        raise TimeoutError("manual_tool_internal_timeout")

    manual_tool = FunctionTool(
        name="manual_timeout_tool",
        description="manual timeout",
        params_json_schema={},
        on_invoke_tool=on_invoke_tool,
        timeout_seconds=1.0,
    )

    ctx = ToolContext(None, tool_name=manual_tool.name, tool_call_id="timeout", tool_arguments="{}")
    with pytest.raises(TimeoutError, match="manual_tool_internal_timeout"):
        await tool_module.invoke_function_tool(
            function_tool=manual_tool,
            context=ctx,
            arguments="{}",
        )


async def _noop_on_invoke_tool(_ctx: ToolContext[Any], _args: str) -> str:
    return "ok"


def test_function_tool_timeout_seconds_must_be_positive_number() -> None:
    with pytest.raises(ValueError, match="greater than 0"):
        FunctionTool(
            name="bad_timeout",
            description="bad",
            params_json_schema={},
            on_invoke_tool=_noop_on_invoke_tool,
            timeout_seconds=0.0,
        )

    with pytest.raises(TypeError, match="positive number"):
        FunctionTool(
            name="bad_timeout_type",
            description="bad",
            params_json_schema={},
            on_invoke_tool=_noop_on_invoke_tool,
            timeout_seconds=cast(Any, "1"),
        )

    with pytest.raises(ValueError, match="finite number"):
        FunctionTool(
            name="bad_timeout_inf",
            description="bad",
            params_json_schema={},
            on_invoke_tool=_noop_on_invoke_tool,
            timeout_seconds=float("inf"),
        )

    with pytest.raises(ValueError, match="finite number"):
        FunctionTool(
            name="bad_timeout_nan",
            description="bad",
            params_json_schema={},
            on_invoke_tool=_noop_on_invoke_tool,
            timeout_seconds=float("nan"),
        )


def test_function_tool_timeout_not_supported_for_sync_handlers() -> None:
    def sync_tool() -> str:
        return "ok"

    with pytest.raises(ValueError, match="only supported for async @function_tool handlers"):
        function_tool(sync_tool, timeout=1.0)

    with pytest.raises(ValueError, match="only supported for async @function_tool handlers"):

        @function_tool(timeout=1.0)
        def sync_tool_decorator_style() -> str:
            return "ok"


def test_function_tool_timeout_behavior_must_be_supported() -> None:
    with pytest.raises(ValueError, match="timeout_behavior must be one of"):
        FunctionTool(
            name="bad_timeout_behavior",
            description="bad",
            params_json_schema={},
            on_invoke_tool=_noop_on_invoke_tool,
            timeout_behavior=cast(Any, "unsupported"),
        )


def test_function_tool_timeout_error_function_must_be_callable() -> None:
    with pytest.raises(TypeError, match="timeout_error_function must be callable"):
        FunctionTool(
            name="bad_timeout_error_function",
            description="bad",
            params_json_schema={},
            on_invoke_tool=_noop_on_invoke_tool,
            timeout_error_function=cast(Any, "not-callable"),
        )


def kwargs_collision_function(x: int, *rest: int, **kw: Any) -> str:
    return f"x={x} rest={rest} kw={kw}"


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [{"a": 1, "b": "x"}, {"kwargs": {"a": 1}, "b": "x"}])
async def test_kwargs_tool_rejects_flat_arguments_before_invocation(payload):
    calls = []

    def collect(**kwargs):
        calls.append(kwargs)
        return kwargs

    tool = function_tool(collect, strict_mode=False, failure_error_function=None)
    arguments = json.dumps(payload)
    context = ToolContext(None, tool_name=tool.name, tool_call_id="1", tool_arguments=arguments)

    with pytest.raises(ModelBehaviorError, match="Invalid JSON input for tool collect"):
        await tool.on_invoke_tool(context, arguments)

    assert calls == []
    assert tool.params_json_schema["additionalProperties"] is False
    assert tool.params_json_schema["properties"]["kwargs"]["additionalProperties"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload, expected", [({"kwargs": {"a": 1, "b": "x"}}, {"a": 1, "b": "x"}), ({}, {})]
)
async def test_kwargs_tool_preserves_nested_arguments_and_empty_default(payload, expected):
    def collect(**kwargs):
        return kwargs

    tool = function_tool(collect, strict_mode=False, failure_error_function=None)
    arguments = json.dumps(payload)
    context = ToolContext(None, tool_name=tool.name, tool_call_id="1", tool_arguments=arguments)

    assert await tool.on_invoke_tool(context, arguments) == expected


@pytest.mark.asyncio
async def test_kwargs_tool_preserves_named_arguments_and_typed_nested_values():
    calls = []

    async def collect(label: str, **options: int):
        calls.append((label, options))
        return options

    tool = function_tool(collect, strict_mode=False, failure_error_function=None)
    arguments = '{"label": "sample", "options": {"a": 1}}'
    context = ToolContext(None, tool_name=tool.name, tool_call_id="1", tool_arguments=arguments)
    assert await tool.on_invoke_tool(context, arguments) == {"a": 1}
    assert calls == [("sample", {"a": 1})]

    for arguments in (
        '{"label": "sample", "a": 1}',
        '{"label": "sample", "options": {"a": "invalid"}}',
    ):
        context = ToolContext(None, tool_name=tool.name, tool_call_id="2", tool_arguments=arguments)
        with pytest.raises(ModelBehaviorError):
            await tool.on_invoke_tool(context, arguments)
    assert calls == [("sample", {"a": 1})]


def test_kwargs_tool_strict_error_explains_non_strict_nested_input():
    def collect(**options: Any):
        return options

    with pytest.raises(UserError, match=r"\*\*options.*strict_mode=False.*nested.*options"):
        function_tool(collect)


@pytest.mark.asyncio
async def test_kwargs_key_colliding_with_param_is_reported_as_model_behavior_error():
    """The collision reaches the model as feedback, not as an unhandled TypeError.

    ``kw={"x": 99}`` used to splat into the call as ``f(1, 2, 3, x=99)``, which raised
    ``TypeError: got multiple values for argument 'x'`` from inside the tool call.
    """
    tool = function_tool(kwargs_collision_function, strict_mode=False, failure_error_function=None)
    arguments = '{"x": 1, "rest": [2, 3], "kw": {"x": 99}}'

    with pytest.raises(ModelBehaviorError) as exc_info:
        await tool.on_invoke_tool(
            ToolContext(None, tool_name=tool.name, tool_call_id="1", tool_arguments=arguments),
            arguments,
        )

    assert "'x'" in str(exc_info.value)
