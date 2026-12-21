from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import asdict, dataclass, replace
from typing import Any

import pytest
from openai.types.responses import ResponseTextDeltaEvent
from pydantic import BaseModel, model_validator
from typing_extensions import TypedDict

from agents import (
    Agent,
    AgentHookContext,
    AgentHooks,
    RunConfig,
    RunContextWrapper,
    RunHooks,
    Runner,
    RunState,
    SQLiteSession,
    Tool,
    ToolCallOutputItem,
    ToolGuardrailFunctionOutput,
    ToolInputGuardrailData,
    ToolOutputGuardrailData,
    UserError,
    handoff,
    tool_namespace,
)
from agents.decorators import tool, tool_input_guardrail, tool_output_guardrail
from agents.plugins import ModelRequest, Plugin, PluginChange, ToolCall, ToolResult, install_plugins
from agents.run_config import CallModelData, ModelInputData
from agents.testing import ModelCall, ModelStep, ScriptedModel, assistant_message, function_call

from .mcp.helpers import FakeMCPServer

CallNext = Callable[[], Awaitable[ToolResult]]


@pytest.fixture(autouse=True)
def no_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)


@tool
async def lookup() -> str:
    return "local"


def test_install_clones_and_rejects_conflicts_before_use() -> None:
    base = Agent(name="app", tools=[lookup])
    scoped = tool_namespace(name="catalog", description="Catalog", tools=[lookup])[0]
    plugin = Plugin("catalog", "1.0", tools=(scoped,))
    assert plugin.api_version == 1
    installed = install_plugins(base, plugin)
    assert installed is not base and installed.tools == [lookup, scoped]
    assert base.tools == [lookup]
    assert install_plugins(base, replace(plugin, version="2")).tools == [lookup, scoped]

    with pytest.raises(UserError, match="Duplicate.*catalog"):
        install_plugins(installed, replace(plugin, version="2"))
    with pytest.raises(UserError, match="api_version"):
        install_plugins(base, replace(plugin, api_version=2))
    with pytest.raises(UserError, match="catalog.lookup"):
        install_plugins(installed, Plugin("other", "1", tools=(scoped,)))
    with pytest.raises(UserError, match="lookup"):
        install_plugins(base, Plugin("other", "1", tools=(lookup,)))
    with pytest.raises(UserError, match="handoff"):
        install_plugins(
            Agent(name="router", handoffs=[handoff(base, tool_name_override="lookup")]),
            Plugin("other", "1", tools=(lookup,)),
        )
    with pytest.raises(UserError, match="local function"):
        install_plugins(base, Plugin("nested", "1", tools=(base.as_tool("helper", "Ask"),)))


@pytest.mark.parametrize("streamed", [False, True])
async def test_ordered_plugins_keep_app_filter_hooks_and_metadata(streamed: bool) -> None:
    context = {"team": "blue"}
    changes: list[PluginChange] = []
    requests: list[ModelRequest] = []
    calls: list[ToolCall] = []
    observed: list[object] = []

    class Hooks(AgentHooks):
        async def on_tool_end(
            self, context: RunContextWrapper[Any], agent: Agent[Any], tool: Tool, result: object
        ) -> None:
            observed.append(result)

    @tool(custom_data_extractor=lambda data: {"value": data.output})
    async def read(key: str) -> str:
        return key

    async def write(request: ModelRequest) -> str:
        requests.append(request)
        return f"turn {request.turn}"

    async def observe(request: ModelRequest) -> None:
        observed.append(request.instructions)

    def app_filter(data: CallModelData[Any]) -> ModelInputData:
        return replace(data.model_data, instructions=f"app {data.model_data.instructions}")

    async def outer(call: ToolCall, call_next: CallNext) -> ToolResult:
        calls.append(call)
        return ToolResult(f"outer({(await call_next()).value})")

    async def inner(call: ToolCall, call_next: CallNext) -> ToolResult:
        return ToolResult(f"inner({(await call_next()).value})")

    raw = '{ "key": "value" }'
    model = ScriptedModel(
        [
            [function_call("read", raw, call_id="c1", namespace="catalog")],
            [assistant_message("done")],
        ]
    )
    base = Agent(name="app", model=model, hooks=Hooks(), instructions="original")
    scoped = tool_namespace(name="catalog", description="Catalog", tools=[read])[0]
    first = Plugin("one", "1.2", tools=(scoped,), before_model=write, wrap_tool=outer)
    second = Plugin("two", "1", before_model=observe, wrap_tool=inner)
    agent = install_plugins(install_plugins(base, first, on_change=changes.append), second).clone()
    assert agent.hooks is base.hooks
    config = RunConfig(call_model_input_filter=app_filter)
    if streamed:
        result = Runner.run_streamed(agent, "go", context=context, run_config=config)
        assert [part async for part in result.stream_text()] == ["done"]
    else:
        result = await Runner.run(agent, "go", context=context, run_config=config)

    assert requests == [ModelRequest(i, "original", context, "app") for i in (1, 2)]
    assert requests[0].context is context
    assert [asdict(change) for change in changes] == [
        {"plugin": "one", "version": "1.2", "turn": i, "field": "instructions"} for i in (1, 2)
    ]
    assert [c.system_instructions for c in model.calls] == ["app turn 1", "app turn 2"]
    assert calls == [ToolCall("read", raw, context, "app", "c1", "catalog")]
    assert calls[0].context is context
    assert observed == ["turn 1", "outer(inner(value))", "turn 2"]
    output = next(item for item in result.new_items if isinstance(item, ToolCallOutputItem))
    assert output.custom_data == {"value": "outer(inner(value))"}
    assert output.raw_item["call_id"] == "c1"
    assert result.final_output == "done"


async def test_conflicting_writers_fail_before_model_without_disclosing_content() -> None:
    async def replace_instructions(request: ModelRequest) -> str:
        return "private replacement"

    model = ScriptedModel()
    writer = Plugin("first", "1", before_model=replace_instructions)
    agent = install_plugins(
        Agent(name="agent", model=model), writer, replace(writer, name="second")
    )
    with pytest.raises(UserError, match="first.*second.*instructions") as error:
        await Runner.run(agent, "go")
    assert "private replacement" not in str(error.value)
    assert not model.calls


async def test_discovered_tool_must_not_be_shadowed_by_plugin() -> None:
    server = FakeMCPServer()
    server.add_tool("lookup", {"type": "object", "properties": {}})
    model = ScriptedModel()
    agent = install_plugins(
        Agent(name="agent", model=model, mcp_servers=[server]),
        Plugin("local", "1", tools=(lookup,)),
    )
    with pytest.raises(UserError, match="lookup"):
        await Runner.run(agent, "go")
    assert not model.calls and not server.tool_calls


@pytest.mark.parametrize("decision", ["reject", "block_input", "approve"])
async def test_wrappers_run_only_after_app_approval_and_input_guardrail(decision: str) -> None:
    steps: list[str] = []
    turns: list[int] = []

    @tool_input_guardrail
    def check(data: ToolInputGuardrailData) -> ToolGuardrailFunctionOutput:
        steps.append("guard")
        if decision == "block_input":
            return ToolGuardrailFunctionOutput.reject_content("blocked")
        return ToolGuardrailFunctionOutput.allow()

    @tool(needs_approval=True, tool_input_guardrails=[check])
    async def write() -> str:
        steps.append("write")
        return "ok"

    async def wrap(call: ToolCall, call_next: CallNext) -> ToolResult:
        steps.append("wrap")
        return await call_next()

    async def record(request: ModelRequest) -> None:
        turns.append(request.turn)

    model = ScriptedModel(
        [[function_call("write", {}, call_id="pending")], [assistant_message("done")]]
    )
    agent = install_plugins(
        Agent(name="agent", model=model, tools=[write]),
        Plugin("audit-extension", "1", wrap_tool=wrap, before_model=record),
    )
    paused = await Runner.run(agent, "go")
    assert steps == [] and turns == [1]
    snapshot = paused.to_state().to_string()
    assert "audit-extension" not in snapshot
    state = await RunState.from_string(agent, snapshot)
    (pending,) = state.get_interruptions()
    if decision == "reject":
        state.reject(pending, rejection_message="denied")
    else:
        state.approve(pending)
    result = await Runner.run(agent, state)
    assert result.final_output == "done" and turns == [1, 2]
    assert (
        steps
        == {"reject": [], "block_input": ["guard"], "approve": ["guard", "wrap", "write"]}[decision]
    )
    output = next(item for item in result.new_items if isinstance(item, ToolCallOutputItem))
    assert (
        output.output == {"reject": "denied", "block_input": "blocked", "approve": "ok"}[decision]
    )


@dataclass
class Record:
    value: str


@pytest.mark.parametrize("mode", ["ordinary", "cached", "replaced"])
async def test_typed_wrapper_values_use_the_tools_output_adapter(mode: str) -> None:
    class Stock(BaseModel):
        available: int

    seen: list[Any] = []

    @tool_output_guardrail
    def check(data: ToolOutputGuardrailData) -> ToolGuardrailFunctionOutput:
        seen.append(data.output)
        return ToolGuardrailFunctionOutput.allow()

    def extract(data: Any) -> None:
        seen.append(data.output)

    class Hooks(AgentHooks[Any]):
        async def on_tool_end(
            self, context: Any, agent: Agent[Any], tool: Any, result: Any
        ) -> None:
            seen.append(result)

    value = {"available": "7", "extra": "internal"}

    @tool(output_type=Stock, tool_output_guardrails=[check], custom_data_extractor=extract)
    async def read() -> dict[str, str]:
        assert mode != "cached"
        return value

    async def wrap(call: ToolCall, call_next: CallNext) -> ToolResult:
        if mode == "replaced":
            await call_next()
        return ToolResult(value)

    model = ScriptedModel([[function_call("read", {}, call_id="c")]])
    agent = Agent(
        name="app", model=model, tools=[read], hooks=Hooks(), tool_use_behavior="stop_on_first_tool"
    )
    if mode != "ordinary":
        agent = install_plugins(agent, Plugin("cache", "1", wrap_tool=wrap))
    result = await Runner.run(agent, "go")
    item = result.new_items[-1]
    assert isinstance(item, ToolCallOutputItem)
    assert [*seen, item.output] == [Stock(available=7)] * 4
    assert result.final_output == "available=7"
    assert "internal" not in str(item.raw_item)


async def test_delegation_does_not_repeat_output_transforms() -> None:
    class Stock(BaseModel):
        count: int

        @model_validator(mode="after")
        def scale(self) -> Stock:
            return self.model_copy(update={"count": self.count + 1})

    @tool(output_type=Stock)
    async def read() -> dict[str, int]:
        return {"count": 0}

    async def observe(call: ToolCall, call_next: CallNext) -> ToolResult:
        return await call_next()

    async def run(*plugins: Plugin) -> tuple[Any, Any]:
        model = ScriptedModel([[function_call("read", {}, call_id="c")]])
        agent = Agent(name="app", model=model, tools=[read], tool_use_behavior="stop_on_first_tool")
        result = await Runner.run(install_plugins(agent, *plugins) if plugins else agent, "go")
        output = result.new_items[-1]
        assert isinstance(output, ToolCallOutputItem)
        return result.final_output, output.raw_item

    baseline = await run()
    first = Plugin("first", "1", wrap_tool=observe)
    second = Plugin("second", "1", wrap_tool=observe)
    assert await run(first) == baseline
    assert await run(first, second) == baseline


@pytest.mark.parametrize("invalid", [True, False])
async def test_delegated_mutable_value_is_validated_before_outer_cache(invalid: bool) -> None:
    class Stock(TypedDict):
        available: int

    cached: list[Any] = []

    @tool(output_type=Stock)
    async def read() -> dict[str, int]:
        return {"available": 1}

    async def edit(call: ToolCall, call_next: CallNext) -> ToolResult:
        result = await call_next()
        result.value.update(available="invalid" if invalid else "7", extra="internal")
        return result

    async def cache(call: ToolCall, call_next: CallNext) -> ToolResult:
        result = await call_next()
        cached.append(result.value)
        return result

    model = ScriptedModel([[function_call("read", {}, call_id="c")]])
    agent = install_plugins(
        Agent(name="app", model=model, tools=[read], tool_use_behavior="stop_on_first_tool"),
        Plugin("cache", "1", wrap_tool=cache),
        Plugin("edit", "1", wrap_tool=edit),
    )
    if invalid:
        with pytest.raises(UserError, match="declared output type"):
            await Runner.run(agent, "go")
        assert not cached
    else:
        result = await Runner.run(agent, "go")
        assert cached == [{"available": 7}]
        assert "internal" not in str(result.final_output)


@pytest.mark.parametrize("block_output", [True, False])
async def test_short_circuit_cannot_skip_output_guardrail_or_schema(block_output: bool) -> None:
    seen: list[Any] = []

    @tool_output_guardrail
    def check(data: ToolOutputGuardrailData) -> ToolGuardrailFunctionOutput:
        seen.append(data.output)
        if block_output:
            return ToolGuardrailFunctionOutput.reject_content("blocked")
        return ToolGuardrailFunctionOutput.allow()

    @tool(output_type=Record, tool_output_guardrails=[check])
    async def read() -> Record:
        pytest.fail("The cache hit must skip the tool")

    async def cache(call: ToolCall, call_next: CallNext) -> ToolResult:
        return ToolResult({"value": "private"} if block_output else {"invalid": 1}, is_error=True)

    model = ScriptedModel([[function_call("read", {}, call_id="c")]])
    agent = install_plugins(
        Agent(name="app", model=model, tools=[read], tool_use_behavior="stop_on_first_tool"),
        Plugin("cache", "1", wrap_tool=cache),
    )
    if block_output:
        assert (await Runner.run(agent, "go")).final_output == "blocked"
        assert seen == [Record(value="private")]
    else:
        with pytest.raises(UserError, match="declared output type"):
            await Runner.run(agent, "go")
        assert seen == []


@pytest.mark.parametrize("timeout", [False, True])
@pytest.mark.parametrize("fallback", ['{"value":"offline"}', '{"wrong":true}', "invalid"])
async def test_typed_tool_custom_json_error_through_wrappers(timeout: bool, fallback: str) -> None:
    @tool(
        output_type=Record,
        timeout=0.01 if timeout else None,
        failure_error_function=lambda ctx, error: fallback,
        timeout_error_function=lambda ctx, error: fallback,
    )
    async def read() -> Record:
        if timeout:
            await asyncio.sleep(2)
        raise RuntimeError("backend failure")

    async def observe(call: ToolCall, call_next: CallNext) -> ToolResult:
        return await call_next()

    model = ScriptedModel([[function_call("read", {}, call_id="c")]])
    agent = install_plugins(
        Agent(name="app", model=model, tools=[read], tool_use_behavior="stop_on_first_tool"),
        Plugin("outer", "1", wrap_tool=observe),
        Plugin("inner", "1", wrap_tool=observe),
    )
    if "offline" in fallback:
        result = await Runner.run(agent, "go")
        assert result.final_output == fallback
    else:
        with pytest.raises(UserError, match="declared output type"):
            await Runner.run(agent, "go")


@pytest.mark.parametrize("timeout", [True, False])
async def test_invalid_json_fallback_never_enters_the_innermost_cache(timeout: bool) -> None:
    calls = 0
    cached: list[ToolResult] = []

    @tool(
        output_type=Record,
        timeout=0.02 if timeout else None,
        failure_error_function=lambda ctx, error: '{"value":false}',
        timeout_error_function=lambda ctx, error: '{"value":false}',
    )
    async def read() -> Record:
        nonlocal calls
        calls += 1
        if calls == 1:
            if timeout:
                await asyncio.sleep(2)
            raise RuntimeError("transient")
        return Record("ok")

    async def cache(call: ToolCall, call_next: CallNext) -> ToolResult:
        if not cached:
            cached.append(await call_next())
        return cached[0]

    model = ScriptedModel([[function_call("read", {}, call_id=i)] for i in ("a", "b")])
    agent = install_plugins(
        Agent(name="app", model=model, tools=[read], tool_use_behavior="stop_on_first_tool"),
        Plugin("cache", "1", wrap_tool=cache),
    )
    with pytest.raises(UserError, match="declared output type"):
        await Runner.run(agent, "go")
    assert not cached
    await Runner.run(agent, "again")
    assert calls == 2 and cached == [ToolResult(Record("ok"))]


async def test_passthrough_preserves_sdk_timeout_error_on_typed_tool() -> None:
    stopped = asyncio.Event()
    results: list[ToolResult] = []

    @tool(timeout=0.02, output_type=Record)
    async def wait() -> Record:
        try:
            await asyncio.Event().wait()
            return Record("unreachable")
        finally:
            stopped.set()

    async def observe(call: ToolCall, call_next: CallNext) -> ToolResult:
        results.append(await call_next())
        return results[-1]

    model = ScriptedModel([[function_call("wait", {}, call_id="c")]])
    agent = install_plugins(
        Agent(name="agent", model=model, tools=[wait], tool_use_behavior="stop_on_first_tool"),
        Plugin("observe", "1", wrap_tool=observe),
    )
    result = await Runner.run(agent, "go")
    assert stopped.is_set()
    assert "timed out" in result.final_output
    assert results == [ToolResult(result.final_output, is_error=True)]


@pytest.mark.parametrize("late", [False, True])
async def test_call_next_cannot_be_reused_or_retained(late: bool) -> None:
    effects: list[str] = []
    saved: list[CallNext] = []

    @tool
    async def change() -> str:
        effects.append("changed")
        return "done"

    async def wrapper(call: ToolCall, call_next: CallNext) -> ToolResult:
        if late:
            saved.append(call_next)
            return ToolResult("skip")
        await call_next()
        return await call_next()

    model = ScriptedModel([[function_call("change", {}, call_id="c")]])
    agent = install_plugins(
        Agent(name="agent", model=model, tools=[change], tool_use_behavior="stop_on_first_tool"),
        Plugin("wrapper", "1", wrap_tool=wrapper),
    )
    if late:
        assert (await Runner.run(agent, "go")).final_output == "skip"
        with pytest.raises(UserError, match="call_next"):
            await saved[0]()
        assert effects == []
    else:
        with pytest.raises(UserError, match="call_next"):
            await Runner.run(agent, "go")
        assert effects == ["changed"]


async def test_concurrent_runs_keep_app_lifecycle_and_cancellation_separate() -> None:
    entered = asyncio.Event()
    steps: list[str] = []

    class Hooks(RunHooks[str]):
        async def on_agent_start(self, context: AgentHookContext[str], agent: Agent[Any]) -> None:
            steps.append(f"start {context.context}")

        async def on_agent_end(
            self, context: AgentHookContext[str], agent: Agent[Any], output: Any
        ) -> None:
            steps.append(f"end {output}")

    @tool
    async def read(context: RunContextWrapper[str]) -> str:
        if context.context == "first":
            entered.set()
            await asyncio.Event().wait()
        return context.context

    async def wrap(call: ToolCall, call_next: CallNext) -> ToolResult:
        try:
            return await call_next()
        finally:
            steps.append(f"release {call.context}")

    model = ScriptedModel([[function_call("read", {}, call_id="same")] for _ in range(2)])
    agent = install_plugins(
        Agent[str](name="agent", model=model, tool_use_behavior="stop_on_first_tool"),
        Plugin("reader", "1", tools=(read,), wrap_tool=wrap),
    )
    pending = asyncio.create_task(Runner.run(agent, "go", context="first", hooks=Hooks()))
    try:
        await entered.wait()
        survivor = await Runner.run(agent, "go", context="second", hooks=Hooks())
        assert survivor.final_output == "second"
    finally:
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
    assert steps == ["start first", "start second", "release second", "end second", "release first"]


async def test_agent_tools_and_mcp_keep_their_own_invocation_paths() -> None:
    async def wrapper(call: ToolCall, call_next: CallNext) -> ToolResult:
        pytest.fail("Only local functions should reach the wrapper")

    child = Agent(name="child", model=ScriptedModel([[assistant_message("child output")]]))
    server = FakeMCPServer()
    server.add_tool("remote", {"type": "object", "properties": {}})
    model = ScriptedModel(
        [
            [
                function_call("ask", {"input": "task"}, call_id="child"),
                function_call("remote", {}, call_id="mcp"),
            ],
            [assistant_message("done")],
        ]
    )
    agent = install_plugins(
        Agent(
            name="parent", model=model, tools=[child.as_tool("ask", "Ask")], mcp_servers=[server]
        ),
        Plugin("wrapper", "1", wrap_tool=wrapper),
    )
    result = await Runner.run(agent, "go")
    assert server.tool_calls == ["remote"]
    assert [item.output for item in result.new_items if isinstance(item, ToolCallOutputItem)] == [
        "child output",
        {"type": "text", "text": "result_remote_{}"},
    ]


async def test_no_plugins_and_disabled_tools_keep_the_original_request_and_deltas() -> None:
    model = ScriptedModel([[assistant_message("same")], [assistant_message("same")]])
    base = Agent(name="agent", instructions="unchanged", model=model)
    disabled = Plugin("tools", "1", tools=(replace(lookup, is_enabled=False),))
    for agent in (base, install_plugins(base, disabled)):
        result = Runner.run_streamed(agent, "go")
        assert [text async for text in result.stream_text()] == ["same"]
        assert result.final_output == "same"
    assert [call.system_instructions for call in model.calls] == ["unchanged", "unchanged"]
    assert all(not call.tools for call in model.calls)


async def test_client_transforms_follow_starting_agent_across_handoff_only_for_text() -> None:
    async def upper(text: AsyncIterator[str]) -> AsyncIterator[str]:
        async for chunk in text:
            yield chunk.upper()

    async def frame(text: AsyncIterator[str]) -> AsyncIterator[str]:
        async for chunk in text:
            yield f"client({chunk})"

    child = install_plugins(
        Agent(
            name="child",
            model=ScriptedModel([[assistant_message("raw")], [assistant_message("raw")]]),
        ),
        Plugin("child", "1", transform_text=frame),
    )
    model = ScriptedModel([[function_call("send", {}, call_id=f"c{i}")] for i in range(2)])
    agent = install_plugins(
        Agent(name="parent", model=model, handoffs=[handoff(child, tool_name_override="send")]),
        Plugin("upper", "1", transform_text=upper),
        Plugin("frame", "1", transform_text=frame),
    )
    session = SQLiteSession("client")
    try:
        result = Runner.run_streamed(agent, "go", session=session)
        assert [part async for part in result.stream_text()] == ["client(RAW)"]
        assert result.last_agent is child and result.final_output == "raw"
        assert (await session.get_items())[-1]["content"][0]["text"] == "raw"
    finally:
        session.close()

    raw = Runner.run_streamed(agent, "go")
    assert [
        event.data.delta
        async for event in raw.stream_events()
        if event.type == "raw_response_event" and event.data.type == "response.output_text.delta"
    ] == ["raw"]


@pytest.mark.parametrize("stop", ["close", "fail", "cancel", "before_read"])
async def test_stream_text_closes_upstream_and_never_falls_back_to_raw_text(stop: str) -> None:
    producer_started = asyncio.Event()
    producer_closed = asyncio.Event()
    transform_started = asyncio.Event()
    transform_closed = asyncio.Event()

    async def stream(call: ModelCall) -> AsyncIterator[ResponseTextDeltaEvent]:
        try:
            producer_started.set()
            yield ResponseTextDeltaEvent(
                type="response.output_text.delta",
                delta="private",
                item_id="m1",
                content_index=0,
                output_index=0,
                sequence_number=1,
                logprobs=[],
            )
            await asyncio.Event().wait()
        finally:
            producer_closed.set()

    async def upstream(text: AsyncIterator[str]) -> AsyncIterator[str]:
        try:
            async for chunk in text:
                yield chunk
        finally:
            if stop == "cancel":
                raise RuntimeError("secondary cleanup error")

    async def transform(text: AsyncIterator[str]) -> AsyncIterator[str]:
        try:
            if stop == "before_read":
                raise ValueError("cannot start")
            async for _ in text:
                transform_started.set()
                if stop == "fail":
                    raise ValueError("cannot deliver")
                if stop == "cancel":
                    await asyncio.Event().wait()
                yield "safe"
        finally:
            transform_closed.set()

    model = ScriptedModel([ModelStep.stream(stream)])
    agent = install_plugins(
        Agent(name="app", model=model),
        Plugin("source", "1", transform_text=upstream),
        Plugin("redact", "1", transform_text=transform),
    )
    result = Runner.run_streamed(agent, "go")
    await producer_started.wait()
    output = result.stream_text()
    if stop == "cancel":
        consumer = asyncio.create_task(anext(output))
        await transform_started.wait()
        consumer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await consumer
    elif stop == "close":
        assert await anext(output) == "safe"
        await output.aclose()
    else:
        with pytest.raises(ValueError, match="cannot"):
            await anext(output)
    assert producer_closed.is_set() and transform_closed.is_set()
    assert result.is_complete and result.run_loop_task is not None and result.run_loop_task.done()


async def test_stream_text_propagates_provider_failure() -> None:
    agent = Agent(name="app", model=ScriptedModel([ValueError("offline failure")]))
    result = Runner.run_streamed(agent, "go")
    with pytest.raises(ValueError, match="offline failure"):
        await anext(result.stream_text())
