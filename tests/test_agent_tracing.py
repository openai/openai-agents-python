from __future__ import annotations

import asyncio
from uuid import uuid4

import pytest
from inline_snapshot import snapshot
from openai.types.responses.response_usage import InputTokensDetails

from agents import Agent, RunConfig, Runner, RunState, custom_span, function_tool, trace
from agents.exceptions import UserError
from agents.lifecycle import AgentHooks
from agents.result import RunResult, RunResultStreaming
from agents.run_context import RunContextWrapper
from agents.sandbox.runtime import SandboxRuntime
from agents.testing import ModelCall, ModelStep, ScriptedModel, assistant_message, function_call
from agents.tool_context import ToolContext
from agents.tool_guardrails import ToolGuardrailFunctionOutput, tool_input_guardrail
from agents.tracing import Span, get_current_span, setup as tracing_setup
from agents.tracing.provider import DefaultTraceProvider
from agents.tracing.span_data import FunctionSpanData
from agents.usage import Usage

from .test_responses import get_function_tool_call, get_handoff_tool_call, get_text_message
from .testing_processor import (
    SpanProcessorForTests,
    assert_no_traces,
    fetch_events,
    fetch_normalized_spans,
    fetch_ordered_spans,
    fetch_traces,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
async def test_function_call_ids_reach_only_opted_in_processors(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, streamed: bool
) -> None:
    seen: dict[str, Span[FunctionSpanData]] = {}
    invoked = []
    second_started = asyncio.Event()

    class Processor(SpanProcessorForTests):
        def on_function_tool_call_id(self, span: Span[FunctionSpanData], call_id: str) -> None:
            seen[call_id] = span

    class FailingProcessor(SpanProcessorForTests):
        def on_function_tool_call_id(self, span: Span[FunctionSpanData], call_id: str) -> None:
            raise RuntimeError(call_id)

    ordinary = SpanProcessorForTests()
    provider = DefaultTraceProvider()
    provider.set_processors([FailingProcessor(), Processor(), ordinary])
    monkeypatch.setattr(tracing_setup, "GLOBAL_TRACE_PROVIDER", provider)

    @tool_input_guardrail
    def check(data):
        if data.context.tool_call_id == "private-blocked":
            return ToolGuardrailFunctionOutput.reject_content(message="blocked", output_info=None)
        return ToolGuardrailFunctionOutput(output_info=None)

    @function_tool(tool_input_guardrails=[check], failure_error_function=None)
    async def lookup(ctx: ToolContext) -> str:
        assert seen[ctx.tool_call_id] is get_current_span()
        invoked.append(ctx.tool_call_id)
        if ctx.tool_call_id == "private-first":
            await asyncio.wait_for(second_started.wait(), timeout=5)
        else:
            second_started.set()
        return "ok"

    ids = ("private-first", "private-second", "private-blocked")
    model = ScriptedModel(
        [[function_call("lookup", {}, call_id=i) for i in ids], [assistant_message("done")]]
    )
    agent = Agent(name="test", model=model, tools=[lookup])
    config = RunConfig(trace_include_sensitive_data=False)
    if streamed:
        result = Runner.run_streamed(agent, "go", run_config=config)
        async for _ in result.stream_events():
            pass
        assert result.final_output == "done"
    else:
        assert (await Runner.run(agent, "go", run_config=config)).final_output == "done"

    assert set(seen) == set(ids)
    assert sorted(invoked) == list(ids[:2])
    spans = [s for s in ordinary.get_ordered_spans() if s.span_data.type == "function"]
    assert len(spans) == len(set(seen.values())) == 3
    assert all(
        not hasattr(s.span_data, "call_id") and "private-" not in str(s.export()) for s in spans
    )
    assert "private-" not in caplog.text


@pytest.mark.asyncio
async def test_function_call_id_skips_a_new_processor_registered_during_span_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = []
    provider = DefaultTraceProvider()

    class Replacement(SpanProcessorForTests):
        def on_function_tool_call_id(self, span: Span[FunctionSpanData], call_id: str) -> None:
            seen.append(call_id)

    class Initial(SpanProcessorForTests):
        def on_span_start(self, span):
            if span.span_data.type == "function":
                provider.set_processors([Replacement()])

    provider.set_processors([Initial()])
    monkeypatch.setattr(tracing_setup, "GLOBAL_TRACE_PROVIDER", provider)

    @function_tool
    def lookup() -> str:
        return "ok"

    model = ScriptedModel(
        [
            [function_call("lookup", {}, call_id="first")],
            [function_call("lookup", {}, call_id="second")],
            [assistant_message("done")],
        ]
    )
    await Runner.run(Agent(name="test", model=model, tools=[lookup]), "go")
    assert seen == ["second"]


def _make_approval_agent(model: ScriptedModel) -> Agent[None]:
    @function_tool(name_override="approval_tool", needs_approval=True)
    def approval_tool() -> str:
        return "ok"

    return Agent(name="test_agent", model=model, tools=[approval_tool])


def _usage_metadata(requests: int, input_tokens: int, output_tokens: int) -> dict[str, int]:
    return {
        "requests": requests,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": input_tokens + output_tokens,
    }


@pytest.mark.asyncio
async def test_single_run_is_single_trace():
    agent = Agent(
        name="test_agent",
        model=ScriptedModel(
            steps=[[get_text_message("first_test")]],
        ),
    )

    await Runner.run(agent, input="first_test")

    assert fetch_normalized_spans() == snapshot(
        [
            {
                "workflow_name": "Agent workflow",
                "children": [
                    {
                        "type": "agent",
                        "data": {
                            "name": "test_agent",
                            "handoffs": [],
                            "tools": [],
                            "output_type": "str",
                        },
                    }
                ],
            }
        ]
    )


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("surface", ["function_tool", "handoff", "mixed"])
@pytest.mark.asyncio
async def test_agent_span_uses_resolved_tool_name_collision_view(
    surface: str,
    streamed: bool,
) -> None:
    model = ScriptedModel(steps=[[get_text_message("done")]])
    expected_tools: list[str]
    expected_handoffs: list[str]

    if surface == "function_tool":

        @function_tool(name_override="lookup")
        def first_lookup() -> str:
            return "first"

        @function_tool(name_override="lookup")
        def second_lookup() -> str:
            return "second"

        agent = Agent(name="test_agent", model=model, tools=[first_lookup, second_lookup])
        expected_tools = ["lookup"]
        expected_handoffs = []
    elif surface == "handoff":
        agent = Agent(
            name="test_agent",
            model=model,
            handoffs=[Agent(name="Billing Agent"), Agent(name="billing agent")],
        )
        expected_tools = []
        expected_handoffs = ["billing agent"]
    else:
        agent = Agent(
            name="test_agent",
            model=model,
            tools=[
                Agent(name="transfer to Billing Agent").as_tool(
                    tool_name=None,
                    tool_description="Billing tool",
                )
            ],
            handoffs=[Agent(name="Billing Agent")],
        )
        expected_tools = []
        expected_handoffs = ["Billing Agent"]

    if streamed:
        result = Runner.run_streamed(agent, input="test")
        async for _ in result.stream_events():
            pass
    else:
        await Runner.run(agent, input="test")

    agent_spans = [span for span in fetch_ordered_spans() if span.span_data.type == "agent"]
    assert len(agent_spans) == 1
    assert agent_spans[0].span_data.tools == expected_tools
    assert agent_spans[0].span_data.handoffs == expected_handoffs


@pytest.mark.asyncio
async def test_task_and_turn_spans_export_aggregate_usage():
    @function_tool
    def foo_tool() -> str:
        return "foo result"

    model = ScriptedModel(emit_traces=True)
    model.extend(
        [
            [get_function_tool_call("foo_tool", "{}", call_id="call-1")],
            [get_text_message("done")],
        ]
    )
    model.set_default_usage(
        Usage(
            requests=1,
            input_tokens=10,
            output_tokens=3,
            total_tokens=13,
            input_tokens_details=InputTokensDetails.model_validate(
                {"cache_write_tokens": 3, "cached_tokens": 2}
            ),
        )
    )
    agent = Agent(name="test_agent", model=model, tools=[foo_tool])

    await Runner.run(agent, input="first_test")

    spans = fetch_ordered_spans()
    task_spans = [span.export() for span in spans if span.span_data.type == "task"]
    turn_spans = [span.export() for span in spans if span.span_data.type == "turn"]
    agent_spans = [span for span in spans if span.span_data.type == "agent"]
    generation_spans = [span for span in spans if span.span_data.type == "generation"]

    assert len(task_spans) == 1
    assert task_spans[0]
    assert task_spans[0]["span_data"] == {
        "type": "custom",
        "name": "task",
        "data": {
            "sdk_span_type": "task",
            "name": "Agent workflow",
            "usage": {
                "requests": 2,
                "input_tokens": 20,
                "output_tokens": 6,
                "total_tokens": 26,
                "cached_input_tokens": 4,
                "cache_write_input_tokens": 6,
            },
        },
    }
    assert "metadata" not in task_spans[0]
    assert [span["span_data"]["data"]["usage"] for span in turn_spans if span] == [
        {
            "input_tokens": 10,
            "output_tokens": 3,
            "cached_input_tokens": 2,
            "cache_write_input_tokens": 3,
        },
        {
            "input_tokens": 10,
            "output_tokens": 3,
            "cached_input_tokens": 2,
            "cache_write_input_tokens": 3,
        },
    ]
    assert [span["span_data"] for span in turn_spans if span] == [
        {
            "type": "custom",
            "name": "turn",
            "data": {
                "sdk_span_type": "turn",
                "turn": 1,
                "agent_name": "test_agent",
                "usage": {
                    "input_tokens": 10,
                    "output_tokens": 3,
                    "cached_input_tokens": 2,
                    "cache_write_input_tokens": 3,
                },
            },
        },
        {
            "type": "custom",
            "name": "turn",
            "data": {
                "sdk_span_type": "turn",
                "turn": 2,
                "agent_name": "test_agent",
                "usage": {
                    "input_tokens": 10,
                    "output_tokens": 3,
                    "cached_input_tokens": 2,
                    "cache_write_input_tokens": 3,
                },
            },
        },
    ]
    assert task_spans[0]["span_data"]["data"]["usage"] == {
        "requests": 2,
        "input_tokens": 20,
        "output_tokens": 6,
        "total_tokens": 26,
        "cached_input_tokens": 4,
        "cache_write_input_tokens": 6,
    }

    assert len(agent_spans) == 1
    assert len(generation_spans) == 2
    assert task_spans[0]["parent_id"] is None
    assert agent_spans[0].parent_id == task_spans[0]["id"]
    assert turn_spans[0] and turn_spans[1]
    assert [span["parent_id"] for span in turn_spans if span] == [
        agent_spans[0].span_id,
        agent_spans[0].span_id,
    ]
    assert [span.parent_id for span in generation_spans] == [
        turn_spans[0]["id"],
        turn_spans[1]["id"],
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True], ids=["run", "run_streamed"])
@pytest.mark.parametrize("nested_streamed", [False, True], ids=["nested_run", "nested_streamed"])
@pytest.mark.parametrize("parallel", [False, True], ids=["sequential", "parallel"])
async def test_agent_tool_task_and_turn_usage(
    streamed: bool, nested_streamed: bool, parallel: bool
) -> None:
    first_started = asyncio.Event()
    second_finished = asyncio.Event()

    def usage(tokens: int) -> Usage:
        return Usage(requests=1, input_tokens=tokens, output_tokens=1, total_tokens=tokens + 1)

    async def first_response(_: ModelCall) -> ModelStep:
        first_started.set()
        if parallel:
            # Keep the first turn open until the second nested run has finished.
            await asyncio.wait_for(second_finished.wait(), timeout=5)
        return ModelStep(output=[get_text_message("first")], usage=usage(10))

    async def second_response(_: ModelCall) -> ModelStep:
        await asyncio.wait_for(first_started.wait(), timeout=5)
        return ModelStep(output=[get_text_message("second")], usage=usage(200))

    async def second_output(result: RunResult | RunResultStreaming) -> str:
        second_finished.set()
        return str(result.final_output)

    first = Agent(name="first", model=ScriptedModel([ModelStep.respond(first_response)]))
    second = Agent(name="second", model=ScriptedModel([ModelStep.respond(second_response)]))
    calls = [
        get_function_tool_call(name, '{"input":"go"}', call_id=f"call-{name}")
        for name in ("first", "second")
    ]
    tool_turns = [calls] if parallel else [[call] for call in calls]
    on_stream = (lambda _: None) if nested_streamed else None
    root = Agent(
        name="root",
        model=ScriptedModel([*tool_turns, [get_text_message("done")]], default_usage=usage(3)),
        tools=[
            first.as_tool("first", "first", on_stream=on_stream, failure_error_function=None),
            second.as_tool(
                "second",
                "second",
                on_stream=on_stream,
                custom_output_extractor=second_output,
                failure_error_function=None,
            ),
        ],
    )

    result = await _run_traced_agent(root, streamed)

    assert result.final_output == "done"
    total = result.context_wrapper.usage
    assert (total.requests, total.input_tokens) == ((4, 216) if parallel else (5, 219))
    assert [entry.input_tokens for entry in total.request_usage_entries] == (
        [3, 200, 10, 3] if parallel else [3, 10, 3, 200, 3]
    )

    tasks, turns = _task_and_turn_usage()
    assert tasks == {
        "first": (1, 10),
        "second": (1, 200),
        "root": (total.requests, total.input_tokens),
    }
    root_turns = [213, 3] if parallel else [13, 203, 3]
    assert turns == {
        ("first", 1): 10,
        ("second", 1): 200,
        **{("root", i): tokens for i, tokens in enumerate(root_turns, start=1)},
    }


async def _run_traced_agent(agent: Agent[None], streamed: bool) -> RunResult | RunResultStreaming:
    if not streamed:
        return await Runner.run(agent, "go")
    result = Runner.run_streamed(agent, "go")
    async for _ in result.stream_events():
        pass
    return result


def _task_and_turn_usage() -> tuple[dict[str, tuple[int, int]], dict[tuple[str, int], int]]:
    spans = fetch_ordered_spans()
    agents = {s.parent_id: s.span_data.name for s in spans if s.span_data.type == "agent"}
    tasks = {}
    turns = {}
    for span in spans:
        if span.span_data.type not in ("task", "turn"):
            continue
        exported = span.export()
        assert exported
        data = exported["span_data"]["data"]
        tokens = data["usage"]["input_tokens"]
        if span.span_data.type == "task":
            tasks[agents[span.span_id]] = (data["usage"]["requests"], tokens)
        else:
            turns[data["agent_name"], data["turn"]] = tokens

    return tasks, turns


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True], ids=["run", "run_streamed"])
async def test_task_and_turn_usage_includes_hook_updates(streamed: bool) -> None:
    class Hooks(AgentHooks[None]):
        async def on_llm_start(
            self, context: RunContextWrapper[None], agent: Agent[None], *args: object
        ) -> None:
            if agent.name == "root":
                if context.usage.requests == 0:
                    context.usage = Usage()
                context.usage.requests += 1
                context.usage.input_tokens += 5
                context.usage.total_tokens += 5
                # Providers and hooks can leave either detail object absent.
                context.usage.input_tokens_details = None  # type: ignore[assignment]
                context.usage.output_tokens_details = None  # type: ignore[assignment]
            else:
                # The executor adds usage outside the run's context before the child model runs.
                await asyncio.get_running_loop().run_in_executor(
                    None, context.usage.add, Usage(requests=1, input_tokens=23, total_tokens=23)
                )

    child = Agent(
        name="child",
        hooks=Hooks(),
        model=ScriptedModel(
            [[get_text_message("child")]],
            default_usage=Usage(requests=1, input_tokens=11, total_tokens=11),
        ),
    )
    root = Agent(
        name="root",
        hooks=Hooks(),
        model=ScriptedModel(
            [[get_function_tool_call("child", '{"input":"go"}')], [get_text_message("done")]],
            default_usage=Usage(requests=1, input_tokens=3, total_tokens=3),
        ),
        tools=[child.as_tool("child", "child", failure_error_function=None)],
    )
    result = await _run_traced_agent(root, streamed)
    total = result.context_wrapper.usage
    assert (total.requests, total.input_tokens, total.total_tokens) == (6, 50, 50)
    assert [entry.input_tokens for entry in total.request_usage_entries] == [3, 23, 11, 3]
    tasks, turns = _task_and_turn_usage()
    assert tasks == {"root": (6, 50), "child": (2, 34)}
    assert turns == {("root", 1): 42, ("child", 1): 34, ("root", 2): 8}


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True], ids=["run", "run_streamed"])
async def test_child_span_counts_temporary_usage_only_when_merged(streamed: bool) -> None:
    class Meter(AgentHooks[None]):
        async def on_llm_start(self, context: RunContextWrapper[None], *args: object) -> None:
            self.shared = context.usage
            context.usage = Usage()

        async def on_llm_end(self, context: RunContextWrapper[None], *args: object) -> None:
            measured = context.usage
            context.usage = self.shared
            context.usage.add(measured)

    child = Agent(
        name="child",
        hooks=Meter(),
        model=ScriptedModel(
            [[get_text_message("child")]],
            default_usage=Usage(requests=1, input_tokens=11, total_tokens=11),
        ),
    )
    root = Agent(
        name="root",
        model=ScriptedModel(
            [[get_function_tool_call("child", '{"input":"go"}')], [get_text_message("done")]],
            default_usage=Usage(requests=1, input_tokens=2, total_tokens=2),
        ),
        tools=[child.as_tool("child", "child", on_stream=(lambda _: None) if streamed else None)],
    )
    result = await _run_traced_agent(root, streamed)
    assert result.context_wrapper.usage.input_tokens == 15
    tasks, turns = _task_and_turn_usage()
    assert tasks == {"root": (3, 15), "child": (1, 11)}
    assert turns == {("root", 1): 13, ("child", 1): 11, ("root", 2): 2}


@pytest.mark.asyncio
async def test_task_and_turn_spans_can_be_disabled():
    @function_tool
    def foo_tool() -> str:
        return "foo result"

    model = ScriptedModel(emit_traces=True)
    model.extend(
        [
            [get_function_tool_call("foo_tool", "{}", call_id="call-1")],
            [get_text_message("done")],
        ]
    )
    agent = Agent(name="test_agent", model=model, tools=[foo_tool])

    result = await Runner.run(
        agent,
        input="first_test",
        run_config=RunConfig(tracing={"include_task_and_turn_spans": False}),
    )

    spans = fetch_ordered_spans()
    agent_spans = [span for span in spans if span.span_data.type == "agent"]
    generation_spans = [span for span in spans if span.span_data.type == "generation"]
    function_spans = [span for span in spans if span.span_data.type == "function"]

    assert result.final_output == "done"
    assert not [span for span in spans if span.span_data.type in {"task", "turn"}]
    assert len(agent_spans) == 1
    assert agent_spans[0].parent_id is None
    assert len(generation_spans) == 2
    assert len(function_spans) == 1
    assert [span.parent_id for span in generation_spans + function_spans] == [
        agent_spans[0].span_id,
        agent_spans[0].span_id,
        agent_spans[0].span_id,
    ]


@pytest.mark.asyncio
async def test_task_and_turn_spans_can_be_explicitly_enabled():
    agent = Agent(
        name="test_agent",
        model=ScriptedModel(
            emit_traces=True,
            steps=[[get_text_message("done")]],
        ),
    )

    await Runner.run(
        agent,
        input="first_test",
        run_config=RunConfig(tracing={"include_task_and_turn_spans": True}),
    )

    span_types = [span.span_data.type for span in fetch_ordered_spans()]
    assert span_types.count("task") == 1
    assert span_types.count("turn") == 1


@pytest.mark.asyncio
async def test_task_span_resets_current_span_if_run_setup_fails(monkeypatch: pytest.MonkeyPatch):
    agent = Agent(
        name="test_agent",
        model=ScriptedModel(
            emit_traces=True,
            steps=[[get_text_message("first_test")]],
        ),
    )

    def raise_setup_error(self: SandboxRuntime[None], agent: Agent[None]) -> None:
        raise RuntimeError("setup failed")

    monkeypatch.setattr(SandboxRuntime, "assert_agent_supported", raise_setup_error)

    with trace(workflow_name="test_workflow"):
        with pytest.raises(RuntimeError, match="setup failed"):
            await Runner.run(agent, input="first_test")

        with custom_span(name="after_setup_failure") as after_span:
            pass

    after_span_export = after_span.export()
    assert after_span_export
    assert after_span_export["parent_id"] is None

    task_spans = [span.export() for span in fetch_ordered_spans() if span.span_data.type == "task"]
    assert len(task_spans) == 1
    assert task_spans[0]
    assert task_spans[0]["parent_id"] is None


@pytest.mark.asyncio
async def test_multiple_runs_are_multiple_traces():
    model = ScriptedModel()
    model.extend(
        [
            [get_text_message("first_test")],
            [get_text_message("second_test")],
        ]
    )
    agent = Agent(
        name="test_agent_1",
        model=model,
    )

    await Runner.run(agent, input="first_test")
    await Runner.run(agent, input="second_test")

    assert fetch_normalized_spans() == snapshot(
        [
            {
                "workflow_name": "Agent workflow",
                "children": [
                    {
                        "type": "agent",
                        "data": {
                            "name": "test_agent_1",
                            "handoffs": [],
                            "tools": [],
                            "output_type": "str",
                        },
                    }
                ],
            },
            {
                "workflow_name": "Agent workflow",
                "children": [
                    {
                        "type": "agent",
                        "data": {
                            "name": "test_agent_1",
                            "handoffs": [],
                            "tools": [],
                            "output_type": "str",
                        },
                    }
                ],
            },
        ]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("include_task_and_turn_spans", [False, True])
@pytest.mark.parametrize("outcome", ["continue", "stop", "error", "handoff"])
async def test_approved_tool_executes_inside_resumed_agent_span(
    streamed: bool, include_task_and_turn_spans: bool, outcome: str
) -> None:
    calls = 0

    @function_tool(needs_approval=True, failure_error_function=None)
    def approved_tool() -> str:
        nonlocal calls
        calls += 1
        if outcome == "error":
            raise RuntimeError("synthetic tool failure")
        return "tool result"

    target = Agent(name="target", model=ScriptedModel(steps=[[get_text_message("done")]]))
    first_response = [get_function_tool_call("approved_tool", "{}")]
    if outcome == "handoff":
        first_response.append(get_handoff_tool_call(target))
    agent = Agent(
        name="approval agent",
        tools=[approved_tool],
        handoffs=[target] if outcome == "handoff" else [],
        model=ScriptedModel(
            steps=[
                first_response,
                [get_text_message("done")],
            ]
        ),
        tool_use_behavior="stop_on_first_tool" if outcome == "stop" else "run_llm_again",
    )
    config = RunConfig(tracing={"include_task_and_turn_spans": include_task_and_turn_spans})

    async def run(input: str | RunState[None]):
        # A direct tool-result resume must not consume another model turn.
        max_turns = 1 if outcome == "stop" else 2
        if streamed:
            result = Runner.run_streamed(agent, input, run_config=config, max_turns=max_turns)
            async for _ in result.stream_events():
                pass
            return result
        return await Runner.run(agent, input, run_config=config, max_turns=max_turns)

    first = await run("run the tool")
    assert calls == 0
    assert len(first.interruptions) == 1
    state = first.to_state()
    state.approve(first.interruptions[0])
    initial_span_ids = {span.span_id for span in fetch_ordered_spans()}

    if outcome == "error":
        with pytest.raises(UserError, match="synthetic tool failure"):
            await run(state)
    else:
        result = await run(state)
        assert result.final_output == ("tool result" if outcome == "stop" else "done")

    assert calls == 1
    spans = [span for span in fetch_ordered_spans() if span.span_id not in initial_span_ids]
    agent_spans = [span for span in spans if span.span_data.type == "agent"]
    function_spans = [span for span in spans if span.span_data.type == "function"]
    assert len(agent_spans) == (2 if outcome == "handoff" else 1)
    assert len(function_spans) == 1
    agent_span = agent_spans[0]
    assert function_spans[0].parent_id == agent_span.span_id
    assert agent_span.span_data.name == "approval agent"
    assert agent_span.span_data.tools == ["approved_tool"]
    assert agent_span.span_data.handoffs == (["target"] if outcome == "handoff" else [])
    if outcome == "handoff":
        assert agent_spans[1].span_data.name == "target"
        assert agent_spans[1].parent_id == agent_span.parent_id
        handoff_spans = [span for span in spans if span.span_data.type == "handoff"]
        assert len(handoff_spans) == 1
        assert handoff_spans[0].parent_id == agent_span.span_id
    if outcome == "error":
        assert agent_span.error is not None
        assert agent_span.error["message"] == "Error in agent run"
        assert function_spans[0].error is not None
        assert function_spans[0].error["message"] == "Error running tool"
    else:
        assert agent_span.error is None
    assert all(span.ended_at is not None for span in spans)
    assert fetch_events().count("span_start") == fetch_events().count("span_end")
    assert get_current_span() is None


@pytest.mark.asyncio
async def test_resumed_run_reuses_original_trace_without_duplicate_trace_start():
    model = ScriptedModel()
    model.extend(
        [
            [get_function_tool_call("approval_tool", "{}", call_id="call-1")],
            [get_text_message("done")],
        ]
    )
    agent = _make_approval_agent(model)

    first = await Runner.run(agent, input="first_test")
    assert first.interruptions

    state = first.to_state()
    state.approve(first.interruptions[0])

    resumed = await Runner.run(agent, state)

    assert resumed.final_output == "done"
    traces = fetch_traces()
    assert len(traces) == 1
    assert fetch_events().count("trace_start") == 1
    assert fetch_events().count("trace_end") == 1
    assert all(span.trace_id == traces[0].trace_id for span in fetch_ordered_spans())


@pytest.mark.asyncio
async def test_resumed_run_task_span_usage_is_run_local_delta():
    model = ScriptedModel()
    model.extend(
        [
            [get_function_tool_call("approval_tool", "{}", call_id="call-1")],
            [get_text_message("done")],
        ]
    )
    model.set_default_usage(Usage(requests=1, input_tokens=10, output_tokens=3, total_tokens=13))
    agent = _make_approval_agent(model)

    first = await Runner.run(agent, input="first_test")
    assert first.interruptions

    state = first.to_state()
    state.approve(first.interruptions[0])

    resumed = await Runner.run(agent, state)

    assert resumed.final_output == "done"
    task_spans = [span.export() for span in fetch_ordered_spans() if span.span_data.type == "task"]
    assert [span["span_data"]["data"]["usage"] for span in task_spans if span] == [
        {
            **_usage_metadata(requests=1, input_tokens=10, output_tokens=3),
            "cached_input_tokens": 0,
            "cache_write_input_tokens": 0,
        },
        {
            **_usage_metadata(requests=1, input_tokens=10, output_tokens=3),
            "cached_input_tokens": 0,
            "cache_write_input_tokens": 0,
        },
    ]


@pytest.mark.asyncio
async def test_resumed_run_from_serialized_state_reuses_original_trace():
    model = ScriptedModel()
    model.extend(
        [
            [get_function_tool_call("approval_tool", "{}", call_id="call-1")],
            [get_text_message("done")],
        ]
    )
    agent = _make_approval_agent(model)

    first = await Runner.run(agent, input="first_test")
    assert first.interruptions

    restored_state = await RunState.from_string(agent, first.to_state().to_string())
    restored_interruptions = restored_state.get_interruptions()
    assert len(restored_interruptions) == 1
    restored_state.approve(restored_interruptions[0])

    resumed = await Runner.run(agent, restored_state)

    assert resumed.final_output == "done"
    traces = fetch_traces()
    assert len(traces) == 1
    assert fetch_events().count("trace_start") == 1
    assert fetch_events().count("trace_end") == 1
    assert all(span.trace_id == traces[0].trace_id for span in fetch_ordered_spans())


@pytest.mark.asyncio
async def test_resumed_run_from_serialized_state_preserves_explicit_trace_key():
    model = ScriptedModel()
    model.extend(
        [
            [get_function_tool_call("approval_tool", "{}", call_id="call-1")],
            [get_text_message("done")],
        ]
    )
    agent = _make_approval_agent(model)

    first = await Runner.run(
        agent,
        input="first_test",
        run_config=RunConfig(tracing={"api_key": "trace-key"}),
    )
    assert first.interruptions

    restored_state = await RunState.from_string(agent, first.to_state().to_string())
    restored_interruptions = restored_state.get_interruptions()
    assert len(restored_interruptions) == 1
    restored_state.approve(restored_interruptions[0])

    resumed = await Runner.run(
        agent,
        restored_state,
        run_config=RunConfig(tracing={"api_key": "trace-key"}),
    )

    assert resumed.final_output == "done"
    traces = fetch_traces()
    assert len(traces) == 1
    assert traces[0].tracing_api_key == "trace-key"
    assert fetch_events().count("trace_start") == 1
    assert fetch_events().count("trace_end") == 1
    assert all(span.trace_id == traces[0].trace_id for span in fetch_ordered_spans())
    assert all(span.tracing_api_key == "trace-key" for span in fetch_ordered_spans())


@pytest.mark.asyncio
async def test_resumed_run_with_workflow_override_starts_new_trace() -> None:
    trace_id = f"trace_{uuid4().hex}"
    model = ScriptedModel()
    model.extend(
        [
            [get_function_tool_call("approval_tool", "{}", call_id="call-1")],
            [get_text_message("done")],
        ]
    )
    agent = _make_approval_agent(model)

    first = await Runner.run(
        agent,
        input="first_test",
        run_config=RunConfig(
            workflow_name="original_workflow",
            trace_id=trace_id,
            group_id="group-1",
        ),
    )
    assert first.interruptions

    state = first.to_state()
    state.approve(first.interruptions[0])

    resumed = await Runner.run(
        agent,
        state,
        run_config=RunConfig(workflow_name="override_workflow"),
    )

    assert resumed.final_output == "done"
    traces = fetch_traces()
    assert len(traces) == 2
    assert fetch_events().count("trace_start") == 2
    assert fetch_events().count("trace_end") == 2
    assert [trace.trace_id for trace in traces] == [trace_id, trace_id]
    assert [trace.name for trace in traces] == ["original_workflow", "override_workflow"]


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
async def test_span_created_without_a_trace_keeps_run_spans_unrecorded(streamed: bool) -> None:
    agent = Agent(name="test", model=ScriptedModel([[assistant_message("done")]], emit_traces=True))
    with custom_span("helper"):
        result = await _run_traced_agent(agent, streamed)

    assert result.final_output == "done"
    assert fetch_events() == ["trace_start", "trace_end"]


@pytest.mark.asyncio
async def test_wrapped_trace_is_single_trace():
    model = ScriptedModel()
    model.extend(
        [
            [get_text_message("first_test")],
            [get_text_message("second_test")],
            [get_text_message("third_test")],
        ]
    )
    with trace(workflow_name="test_workflow"):
        agent = Agent(
            name="test_agent_1",
            model=model,
        )

        await Runner.run(agent, input="first_test")
        await Runner.run(agent, input="second_test")
        await Runner.run(agent, input="third_test")

    assert fetch_normalized_spans() == snapshot(
        [
            {
                "workflow_name": "test_workflow",
                "children": [
                    {
                        "type": "agent",
                        "data": {
                            "name": "test_agent_1",
                            "handoffs": [],
                            "tools": [],
                            "output_type": "str",
                        },
                    },
                    {
                        "type": "agent",
                        "data": {
                            "name": "test_agent_1",
                            "handoffs": [],
                            "tools": [],
                            "output_type": "str",
                        },
                    },
                    {
                        "type": "agent",
                        "data": {
                            "name": "test_agent_1",
                            "handoffs": [],
                            "tools": [],
                            "output_type": "str",
                        },
                    },
                ],
            }
        ]
    )


@pytest.mark.asyncio
async def test_parent_disabled_trace_disabled_agent_trace():
    with trace(workflow_name="test_workflow", disabled=True):
        agent = Agent(
            name="test_agent",
            model=ScriptedModel(
                steps=[[get_text_message("first_test")]],
            ),
        )

        await Runner.run(agent, input="first_test")

    assert_no_traces()


@pytest.mark.asyncio
async def test_manual_disabling_works():
    agent = Agent(
        name="test_agent",
        model=ScriptedModel(
            steps=[[get_text_message("first_test")]],
        ),
    )

    await Runner.run(agent, input="first_test", run_config=RunConfig(tracing_disabled=True))

    assert_no_traces()


@pytest.mark.asyncio
async def test_trace_config_works():
    agent = Agent(
        name="test_agent",
        model=ScriptedModel(
            steps=[[get_text_message("first_test")]],
        ),
    )

    await Runner.run(
        agent,
        input="first_test",
        run_config=RunConfig(workflow_name="Foo bar", group_id="123", trace_id="trace_456"),
    )

    assert fetch_normalized_spans(keep_trace_id=True) == snapshot(
        [
            {
                "id": "trace_456",
                "workflow_name": "Foo bar",
                "group_id": "123",
                "children": [
                    {
                        "type": "agent",
                        "data": {
                            "name": "test_agent",
                            "handoffs": [],
                            "tools": [],
                            "output_type": "str",
                        },
                    }
                ],
            }
        ]
    )


@pytest.mark.asyncio
async def test_not_starting_streaming_creates_trace():
    agent = Agent(
        name="test_agent",
        model=ScriptedModel(
            steps=[[get_text_message("first_test")]],
        ),
    )

    result = Runner.run_streamed(agent, input="first_test")

    # Purposely don't await the stream
    while True:
        if result.is_complete:
            break
        await asyncio.sleep(0.1)

    assert fetch_normalized_spans() == snapshot(
        [
            {
                "workflow_name": "Agent workflow",
                "children": [
                    {
                        "type": "agent",
                        "data": {
                            "name": "test_agent",
                            "handoffs": [],
                            "tools": [],
                            "output_type": "str",
                        },
                    }
                ],
            }
        ]
    )

    # Await the stream to avoid warnings about it not being awaited
    async for _ in result.stream_events():
        pass


@pytest.mark.asyncio
async def test_streaming_single_run_is_single_trace():
    agent = Agent(
        name="test_agent",
        model=ScriptedModel(
            steps=[[get_text_message("first_test")]],
        ),
    )

    x = Runner.run_streamed(agent, input="first_test")
    async for _ in x.stream_events():
        pass

    assert fetch_normalized_spans() == snapshot(
        [
            {
                "workflow_name": "Agent workflow",
                "children": [
                    {
                        "type": "agent",
                        "data": {
                            "name": "test_agent",
                            "handoffs": [],
                            "tools": [],
                            "output_type": "str",
                        },
                    }
                ],
            }
        ]
    )


@pytest.mark.asyncio
async def test_multiple_streamed_runs_are_multiple_traces():
    model = ScriptedModel()
    model.extend(
        [
            [get_text_message("first_test")],
            [get_text_message("second_test")],
        ]
    )
    agent = Agent(
        name="test_agent_1",
        model=model,
    )

    x = Runner.run_streamed(agent, input="first_test")
    async for _ in x.stream_events():
        pass

    x = Runner.run_streamed(agent, input="second_test")
    async for _ in x.stream_events():
        pass

    assert fetch_normalized_spans() == snapshot(
        [
            {
                "workflow_name": "Agent workflow",
                "children": [
                    {
                        "type": "agent",
                        "data": {
                            "name": "test_agent_1",
                            "handoffs": [],
                            "tools": [],
                            "output_type": "str",
                        },
                    }
                ],
            },
            {
                "workflow_name": "Agent workflow",
                "children": [
                    {
                        "type": "agent",
                        "data": {
                            "name": "test_agent_1",
                            "handoffs": [],
                            "tools": [],
                            "output_type": "str",
                        },
                    }
                ],
            },
        ]
    )


@pytest.mark.asyncio
async def test_resumed_streaming_run_reuses_original_trace_without_duplicate_trace_start():
    model = ScriptedModel()
    model.extend(
        [
            [get_function_tool_call("approval_tool", "{}", call_id="call-1")],
            [get_text_message("done")],
        ]
    )
    agent = _make_approval_agent(model)

    first = Runner.run_streamed(agent, input="first_test")
    async for _ in first.stream_events():
        pass
    assert first.interruptions

    state = first.to_state()
    state.approve(first.interruptions[0])

    resumed = Runner.run_streamed(agent, state)
    async for _ in resumed.stream_events():
        pass

    assert resumed.final_output == "done"
    traces = fetch_traces()
    assert len(traces) == 1
    assert fetch_events().count("trace_start") == 1
    assert fetch_events().count("trace_end") == 1
    assert all(span.trace_id == traces[0].trace_id for span in fetch_ordered_spans())


@pytest.mark.asyncio
async def test_resumed_streaming_run_task_span_usage_is_run_local_delta():
    model = ScriptedModel()
    model.extend(
        [
            [get_function_tool_call("approval_tool", "{}", call_id="call-1")],
            [get_text_message("done")],
        ]
    )
    model.set_default_usage(Usage(requests=1, input_tokens=11, output_tokens=4, total_tokens=15))
    agent = _make_approval_agent(model)

    first = Runner.run_streamed(agent, input="first_test")
    async for _ in first.stream_events():
        pass
    assert first.interruptions

    state = first.to_state()
    state.approve(first.interruptions[0])

    resumed = Runner.run_streamed(agent, state)
    async for _ in resumed.stream_events():
        pass

    assert resumed.final_output == "done"
    task_spans = [span.export() for span in fetch_ordered_spans() if span.span_data.type == "task"]
    assert [span["span_data"]["data"]["usage"] for span in task_spans if span] == [
        {
            **_usage_metadata(requests=1, input_tokens=11, output_tokens=4),
            "cached_input_tokens": 0,
            "cache_write_input_tokens": 0,
        },
        {
            **_usage_metadata(requests=1, input_tokens=11, output_tokens=4),
            "cached_input_tokens": 0,
            "cache_write_input_tokens": 0,
        },
    ]


@pytest.mark.asyncio
async def test_wrapped_streaming_trace_is_single_trace():
    model = ScriptedModel()
    model.extend(
        [
            [get_text_message("first_test")],
            [get_text_message("second_test")],
            [get_text_message("third_test")],
        ]
    )
    with trace(workflow_name="test_workflow"):
        agent = Agent(
            name="test_agent_1",
            model=model,
        )

        x = Runner.run_streamed(agent, input="first_test")
        async for _ in x.stream_events():
            pass

        x = Runner.run_streamed(agent, input="second_test")
        async for _ in x.stream_events():
            pass

        x = Runner.run_streamed(agent, input="third_test")
        async for _ in x.stream_events():
            pass

    assert fetch_normalized_spans() == snapshot(
        [
            {
                "workflow_name": "test_workflow",
                "children": [
                    {
                        "type": "agent",
                        "data": {
                            "name": "test_agent_1",
                            "handoffs": [],
                            "tools": [],
                            "output_type": "str",
                        },
                    },
                    {
                        "type": "agent",
                        "data": {
                            "name": "test_agent_1",
                            "handoffs": [],
                            "tools": [],
                            "output_type": "str",
                        },
                    },
                    {
                        "type": "agent",
                        "data": {
                            "name": "test_agent_1",
                            "handoffs": [],
                            "tools": [],
                            "output_type": "str",
                        },
                    },
                ],
            }
        ]
    )


@pytest.mark.asyncio
async def test_wrapped_streaming_run_creates_root_task_span():
    agent = Agent(
        name="test_agent",
        model=ScriptedModel(
            emit_traces=True,
            steps=[[get_text_message("first_test")]],
        ),
    )

    with trace(workflow_name="test_workflow"):
        result = Runner.run_streamed(agent, input="first_test")
        async for _ in result.stream_events():
            pass

    spans = fetch_ordered_spans()
    task_spans = [span.export() for span in spans if span.span_data.type == "task"]
    agent_spans = [span for span in spans if span.span_data.type == "agent"]
    turn_spans = [span.export() for span in spans if span.span_data.type == "turn"]
    generation_spans = [span for span in spans if span.span_data.type == "generation"]

    assert len(task_spans) == 1
    assert task_spans[0]
    assert task_spans[0]["parent_id"] is None
    assert len(agent_spans) == 1
    assert agent_spans[0].parent_id == task_spans[0]["id"]
    assert len(turn_spans) == 1
    assert turn_spans[0]
    assert turn_spans[0]["parent_id"] == agent_spans[0].span_id
    assert len(generation_spans) == 1
    assert generation_spans[0].parent_id == turn_spans[0]["id"]


@pytest.mark.asyncio
async def test_wrapped_run_task_span_uses_run_workflow_name():
    def _make_agent() -> Agent[None]:
        return Agent(
            name="test_agent",
            model=ScriptedModel(steps=[[get_text_message("first_test")]]),
        )

    run_config = RunConfig(workflow_name="inner_workflow")

    with trace(workflow_name="outer_workflow"):
        await Runner.run(_make_agent(), input="first_test", run_config=run_config)
        result = Runner.run_streamed(_make_agent(), input="first_test", run_config=run_config)
        async for _ in result.stream_events():
            pass

    task_spans = [span.export() for span in fetch_ordered_spans() if span.span_data.type == "task"]
    # A task span names one Runner invocation, so both runs must use their own workflow name
    # rather than the enclosing trace's name.
    assert [span["span_data"]["data"]["name"] for span in task_spans if span] == [
        "inner_workflow",
        "inner_workflow",
    ]


@pytest.mark.asyncio
async def test_wrapped_streaming_run_can_disable_task_and_turn_spans():
    agent = Agent(
        name="test_agent",
        model=ScriptedModel(
            emit_traces=True,
            steps=[[get_text_message("done")]],
        ),
    )

    with trace(workflow_name="test_workflow"):
        result = Runner.run_streamed(
            agent,
            input="first_test",
            run_config=RunConfig(tracing={"include_task_and_turn_spans": False}),
        )
        async for _ in result.stream_events():
            pass

    spans = fetch_ordered_spans()
    agent_spans = [span for span in spans if span.span_data.type == "agent"]
    generation_spans = [span for span in spans if span.span_data.type == "generation"]

    assert result.final_output == "done"
    assert not [span for span in spans if span.span_data.type in {"task", "turn"}]
    assert len(agent_spans) == 1
    assert agent_spans[0].parent_id is None
    assert len(generation_spans) == 1
    assert generation_spans[0].parent_id == agent_spans[0].span_id


@pytest.mark.asyncio
async def test_wrapped_mixed_trace_is_single_trace():
    model = ScriptedModel()
    model.extend(
        [
            [get_text_message("first_test")],
            [get_text_message("second_test")],
            [get_text_message("third_test")],
        ]
    )
    with trace(workflow_name="test_workflow"):
        agent = Agent(
            name="test_agent_1",
            model=model,
        )

        x = Runner.run_streamed(agent, input="first_test")
        async for _ in x.stream_events():
            pass

        await Runner.run(agent, input="second_test")

        x = Runner.run_streamed(agent, input="third_test")
        async for _ in x.stream_events():
            pass

    assert fetch_normalized_spans() == snapshot(
        [
            {
                "workflow_name": "test_workflow",
                "children": [
                    {
                        "type": "agent",
                        "data": {
                            "name": "test_agent_1",
                            "handoffs": [],
                            "tools": [],
                            "output_type": "str",
                        },
                    },
                    {
                        "type": "agent",
                        "data": {
                            "name": "test_agent_1",
                            "handoffs": [],
                            "tools": [],
                            "output_type": "str",
                        },
                    },
                    {
                        "type": "agent",
                        "data": {
                            "name": "test_agent_1",
                            "handoffs": [],
                            "tools": [],
                            "output_type": "str",
                        },
                    },
                ],
            }
        ]
    )


@pytest.mark.asyncio
async def test_parent_disabled_trace_disables_streaming_agent_trace():
    model = ScriptedModel()
    model.extend(
        [
            [get_text_message("first_test")],
            [get_text_message("second_test")],
        ]
    )
    with trace(workflow_name="test_workflow", disabled=True):
        agent = Agent(
            name="test_agent",
            model=model,
        )

        x = Runner.run_streamed(agent, input="first_test")
        async for _ in x.stream_events():
            pass

    assert_no_traces()


@pytest.mark.asyncio
async def test_manual_streaming_disabling_works():
    model = ScriptedModel()
    model.extend(
        [
            [get_text_message("first_test")],
            [get_text_message("second_test")],
        ]
    )
    agent = Agent(
        name="test_agent",
        model=model,
    )

    x = Runner.run_streamed(agent, input="first_test", run_config=RunConfig(tracing_disabled=True))
    async for _ in x.stream_events():
        pass

    assert_no_traces()
