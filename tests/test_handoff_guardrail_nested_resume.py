from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from agents import (
    Agent,
    FunctionTool,
    GuardrailFunctionOutput,
    RunConfig,
    RunContextWrapper,
    Runner,
    RunState,
    UserError,
    agent_tool_state,
)
from agents.agent_tool_input import StructuredToolInputBuilderOptions
from agents.decorators import input_guardrail, tool
from agents.testing import ModelCall, ModelStep, ScriptedModel

from .test_handoff_input_guardrails import _run
from .test_responses import get_function_tool_call, get_handoff_tool_call, get_text_message


@pytest.mark.parametrize(
    "streamed,round_trip,shadow",
    [
        pytest.param(False, False, None, id="live-run"),
        pytest.param(True, True, None, id="json-streamed"),
        pytest.param(False, False, "static", id="disabled-duplicate"),
        pytest.param(True, True, "callable", id="conditionally-disabled-duplicate"),
    ],
)
async def test_nested_resume_checks_current_child_config_before_effects(
    streamed: bool, round_trip: bool, shadow: str | None
) -> None:
    calls: list[str] = []

    @tool(needs_approval=True)
    def read_ticket() -> str:
        calls.append("read")
        return "ticket"

    @tool(needs_approval=True)
    def log_request() -> str:
        calls.append("log")
        return "logged"

    @input_guardrail
    async def check(
        ctx: RunContextWrapper[Any], agent: Agent[Any], value: Any
    ) -> GuardrailFunctionOutput:
        calls.append("guard")
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    def build_input(options: StructuredToolInputBuilderOptions) -> str:
        calls.append("build")
        return "route"

    def format_error(ctx: RunContextWrapper[Any], error: Exception) -> str:
        calls.append("format")
        return "error"

    def is_disabled(_ctx: RunContextWrapper[Any], _agent: Any) -> bool:
        calls.append("is_enabled")
        return False

    dest_model = ScriptedModel([[get_text_message("inner done")]])
    dest = Agent(name="Dest", input_guardrails=[check], model=dest_model)
    inner_model = ScriptedModel(
        [[get_function_tool_call("read_ticket", "{}", call_id="read"), get_handoff_tool_call(dest)]]
    )
    inner = Agent(name="Inner", tools=[read_ticket], handoffs=[dest], model=inner_model)
    enabled = RunConfig(run_handoff_input_guardrails=True, tracing_disabled=True)
    disabled = RunConfig(tracing_disabled=True)

    def nested_tool(config: RunConfig | None) -> FunctionTool:
        return inner.as_tool(
            tool_name="route",
            tool_description="Route a ticket.",
            run_config=config,
            input_builder=build_input,
            failure_error_function=format_error,
            on_stream=(lambda _: None) if streamed else None,
        )

    outer_model = ScriptedModel(
        [
            [
                get_function_tool_call("log_request", "{}", call_id="log"),
                get_function_tool_call("route", '{"input":"route"}', call_id="route"),
            ],
            [get_text_message("outer done")],
        ]
    )
    outer = Agent(name="Outer", tools=[log_request, nested_tool(enabled)], model=outer_model)
    outer_config = disabled if round_trip else enabled
    paused = await _run(outer, "start", streamed, run_config=outer_config)
    state = paused.to_state()
    assert calls == ["build"]

    if round_trip:
        saved = json.loads(json.dumps(state.to_json()))
        mislabeled = json.loads(json.dumps(saved))
        child = next(
            entry["agent_run_state"]
            for entry in mislabeled["last_processed_response"]["functions"]
            if "agent_run_state" in entry
        )
        child["$schemaVersion"] = "1.22"
        with pytest.raises(UserError, match="handoff input guardrail marker"):
            await RunState.from_json(outer, mislabeled)
        # Best-effort restoration must not discard an unbound protected child.
        outer.tools = [log_request]
        with pytest.raises(UserError, match="protected nested agent tool"):
            await RunState.from_json(outer, saved)
        outer.tools = [log_request, nested_tool(None)]
        state = await RunState.from_json(outer, saved)
    else:
        outer.tools = [log_request, nested_tool(disabled)]
    if shadow:
        ignored = nested_tool(enabled)
        ignored.is_enabled = False if shadow == "static" else is_disabled
        outer.tools.append(ignored)
    for interruption in state.get_interruptions():
        state.approve(interruption)
    with pytest.raises(UserError, match="run_handoff_input_guardrails"):
        await _run(outer, state, streamed, run_config=outer_config)
    assert calls == (["build", "is_enabled"] if shadow == "callable" else ["build"])
    assert len(outer_model.calls) == len(inner_model.calls) == 1
    assert not dest_model.calls

    outer.tools = [log_request, nested_tool(enabled if round_trip else None)]
    if shadow:
        ignored = nested_tool(disabled)
        ignored.is_enabled = False if shadow == "static" else is_disabled
        outer.tools.append(ignored)
    resumed = await _run(outer, state, streamed, run_config=outer_config)
    assert resumed.final_output == "outer done"
    assert calls.count("log") == calls.count("read") == calls.count("guard") == 1
    assert "format" not in calls
    assert len(dest_model.calls) == 1


@pytest.mark.parametrize("streamed", [False, True], ids=["run", "streamed"])
async def test_cancelled_child_resume_checks_config_after_approved_output(streamed: bool) -> None:
    calls: list[str] = []
    waiting = asyncio.Event()

    @tool(needs_approval=True)
    def read_ticket() -> str:
        calls.append("read")
        return "ticket"

    async def block_after_output(_call: ModelCall) -> ModelStep:
        waiting.set()
        await asyncio.Event().wait()
        return ModelStep()

    def build_input(_options: StructuredToolInputBuilderOptions) -> str:
        calls.append("build")
        return "route"

    def format_error(_ctx: RunContextWrapper[Any], _error: Exception) -> str:
        calls.append("format")
        return "error"

    inner_model = ScriptedModel(
        [
            [get_function_tool_call("read_ticket", "{}", call_id="read")],
            ModelStep.respond(block_after_output),
            [get_text_message("inner done")],
        ]
    )
    inner = Agent(name="Inner", tools=[read_ticket], model=inner_model)
    config = RunConfig(run_handoff_input_guardrails=True, tracing_disabled=True)
    nested = inner.as_tool(
        "route",
        "Route a ticket.",
        run_config=config,
        input_builder=build_input,
        failure_error_function=format_error,
    )

    @tool(needs_approval=True)
    def log_request() -> str:
        calls.append("log")
        return "logged"

    # The first child can be copied. Refusing to copy the second must leave both retryable.
    sibling = Agent(
        name="Sibling",
        tools=[log_request],
        model=ScriptedModel(
            [
                [get_function_tool_call("log_request", "{}", call_id="log")],
                [get_text_message("logged")],
            ]
        ),
    )
    sibling = Agent(
        name="Middle",
        tools=[sibling.as_tool("log", "Log")],
        model=ScriptedModel(
            [
                [get_function_tool_call("log", '{"input":"log"}', call_id="inner_log")],
                [get_text_message("logged")],
            ]
        ),
    )
    outer_model = ScriptedModel(
        [
            [
                get_function_tool_call("sibling", '{"input":"log"}', call_id="sibling"),
                get_function_tool_call("route", '{"input":"route"}', call_id="route"),
            ],
            [get_text_message("outer done")],
        ]
    )
    outer = Agent(
        name="Outer", tools=[sibling.as_tool("sibling", "Log"), nested], model=outer_model
    )
    paused = await _run(outer, "start", streamed)
    state = paused.to_state()
    approvals = {item.tool_name: item for item in state.get_interruptions()}
    state.approve(approvals["read_ticket"])
    if streamed:
        stream = Runner.run_streamed(outer, state)
        try:
            await asyncio.wait_for(waiting.wait(), timeout=5)
        finally:
            stream.cancel()
            async for _ in stream.stream_events():
                pass
        cached = set(agent_tool_state._agent_tool_run_results_by_obj)
        with pytest.raises(UserError, match="interrupted nested resume"):
            stream.to_state()
        # No unreachable grandchild checkpoints should remain after a refused copy.
        assert set(agent_tool_state._agent_tool_run_results_by_obj) <= cached
    else:
        task = asyncio.create_task(Runner.run(outer, state))
        try:
            await asyncio.wait_for(waiting.wait(), timeout=5)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    before = calls.copy()
    assert before.count("read") == 1
    with pytest.raises(UserError, match="interrupted nested resume"):
        state.to_json()
    config.run_handoff_input_guardrails = False
    with pytest.raises(UserError, match="run_handoff_input_guardrails"):
        await _run(outer, state, streamed)
    assert calls == before
    assert len(inner_model.calls) == 2
    assert len(outer_model.calls) == 1

    config.run_handoff_input_guardrails = True
    state.approve(approvals["log_request"])
    result = await _run(outer, state, streamed)
    assert result.final_output == "outer done"
    assert calls.count("read") == calls.count("log") == 1
    assert "format" not in calls
    assert len(inner_model.calls) == 3


@pytest.mark.parametrize(
    "protected,versions",
    [
        pytest.param("leaf", None, id="live"),
        pytest.param(None, ("1.22", "1.22", "1.22"), id="plain"),
        pytest.param("outer", ("1.26", "1.22", "1.22"), id="protected-outer"),
        pytest.param("leaf", ("1.26", "1.26", "1.26"), id="protected-leaf"),
    ],
)
async def test_nested_config_error_reaches_caller_across_agent_tools(
    protected: str | None, versions: tuple[str, str, str] | None
) -> None:
    events: list[str] = []

    @tool(needs_approval=True)
    def read() -> str:
        events.append("read")
        return "ok"

    def format_error(ctx: RunContextWrapper[Any], error: Exception) -> str:
        events.append("format")
        return "error"

    def model(name: str) -> ScriptedModel:
        return ScriptedModel(
            [
                [get_function_tool_call(name, '{"input":"go"}', call_id=name)],
                [get_text_message("done")],
            ]
        )

    outer_config = RunConfig(run_handoff_input_guardrails=True) if protected == "outer" else None
    leaf = Agent(
        name="Leaf",
        tools=[read],
        model=ScriptedModel(
            [
                [get_function_tool_call("read", "{}", call_id="read")],
                [get_text_message("done")],
            ]
        ),
    )
    leaf_tool = leaf.as_tool(
        "leaf", "Read", run_config=RunConfig(run_handoff_input_guardrails=protected == "leaf")
    )
    middle = Agent(
        name="Middle",
        tools=[leaf_tool],
        model=model("leaf"),
    )
    outer = Agent(
        name="Outer",
        tools=[
            middle.as_tool(
                "middle", "Delegate", run_config=RunConfig(), failure_error_function=format_error
            )
        ],
        model=model("middle"),
    )
    paused = await Runner.run(outer, "go", run_config=outer_config)
    state = paused.to_state()
    if versions is not None:
        saved = json.loads(state.to_string())
        middle_state = saved["last_processed_response"]["functions"][0]["agent_run_state"]
        leaf_state = middle_state["last_processed_response"]["functions"][0]["agent_run_state"]
        nodes = (saved, middle_state, leaf_state)
        assert tuple(node["$schemaVersion"] for node in nodes) == versions
        for name, node in zip(("outer", "middle", "leaf"), nodes, strict=True):
            if name == protected:
                assert node["requires_handoff_input_guardrails"] is True
            else:
                assert "requires_handoff_input_guardrails" not in node
        state = await RunState.from_json(outer, saved)
    state.approve(state.get_interruptions()[0])
    if protected == "leaf":
        middle.tools = [leaf.as_tool("leaf", "Read")]
    if protected:
        with pytest.raises(UserError, match="run_handoff_input_guardrails"):
            await Runner.run(outer, state)
        assert events == []

    middle.tools = [leaf_tool]
    resumed = await Runner.run(outer, state, run_config=outer_config)
    assert resumed.final_output == "done"
    assert events == ["read"]
