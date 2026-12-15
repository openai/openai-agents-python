"""Durable workers can pause before function calls without granting approval."""

from __future__ import annotations

from typing import Any

import pytest
from openai.types.responses.response_output_item import LocalShellCall, LocalShellCallAction

from agents import (
    Agent,
    GuardrailFunctionOutput,
    LocalShellTool,
    ModelBehaviorError,
    RunConfig,
    Runner,
    RunResult,
    RunResultStreaming,
    RunState,
    ToolGuardrailFunctionOutput,
    UserError,
)
from agents.decorators import output_guardrail, tool, tool_input_guardrail, tool_output_guardrail
from agents.items import ToolCallOutputItem, TResponseOutputItem
from agents.run_config import ToolExecutionConfig
from agents.run_internal.tool_execution import _CheckpointBeforeTools
from agents.testing import ScriptedModel, assistant_message, function_call

from .model_test_helpers import get_exact_output_stream_step


async def _run(
    agent: Agent[Any],
    value: str | RunState[Any],
    streamed: bool,
    hooks: _CheckpointBeforeTools[Any] | None = None,
    *,
    config: RunConfig | None = None,
) -> RunResult | RunResultStreaming:
    config = config or RunConfig(tracing_disabled=True)
    hooks = hooks or _CheckpointBeforeTools()
    if not streamed:
        return await Runner.run(agent, value, hooks=hooks, run_config=config)
    result = Runner.run_streamed(agent, value, hooks=hooks, run_config=config)
    async for _ in result.stream_events():
        pass
    return result


@pytest.mark.parametrize("streamed", [False, True], ids=["run", "streamed"])
async def test_checkpoint_rejects_mixed_local_shell_before_either_call(streamed: bool) -> None:
    effects: list[str] = []

    @tool
    def lookup() -> str:
        effects.append("lookup")
        return "found"

    def record_shell(_request: Any) -> str:
        effects.append("shell")
        return "done"

    shell = LocalShellCall(
        id="lsh_test",
        action=LocalShellCallAction(command=["fixture"], env={}, type="exec"),
        call_id="local",
        status="completed",
        type="local_shell_call",
    )
    calls: list[TResponseOutputItem] = [function_call("lookup", {}, call_id="lookup"), shell]
    model = ScriptedModel([get_exact_output_stream_step(calls) if streamed else calls])
    agent = Agent(name="worker", model=model, tools=[lookup, LocalShellTool(executor=record_shell)])

    with pytest.raises(UserError, match="local shell"):
        await _run(agent, "look up", streamed)
    assert effects == []


@pytest.mark.parametrize("streamed", [False, True], ids=["run", "streamed"])
@pytest.mark.parametrize("reject", [False, True], ids=["allow", "reject"])
async def test_checkpoint_checks_tool_input_before_requesting_approval(
    streamed: bool, reject: bool
) -> None:
    events: list[str] = []

    @tool_input_guardrail
    def guard(_data: Any) -> ToolGuardrailFunctionOutput:
        events.append("check")
        if reject:
            return ToolGuardrailFunctionOutput.reject_content("not allowed")
        return ToolGuardrailFunctionOutput.allow()

    @tool(needs_approval=True, tool_input_guardrails=[guard])
    async def reserve() -> str:
        events.append("reserve")
        return "saved"

    model = ScriptedModel(
        [[function_call("reserve", {}, call_id="hold")], [assistant_message("done")]]
    )
    agent = Agent(name="worker", model=model, tools=[reserve])
    config = RunConfig(
        tracing_disabled=True,
        tool_execution=ToolExecutionConfig(pre_approval_tool_input_guardrails=True),
    )
    paused = await _run(agent, "reserve", streamed, config=config)
    assert not paused.interruptions and not events
    state = await RunState.from_string(agent, paused.to_state().to_string())
    result = await _run(agent, state, streamed, config=config)
    assert events == ["check"]
    assert len(result.tool_input_guardrail_results) == 1
    if reject:
        assert not result.interruptions
        assert any(
            isinstance(item, ToolCallOutputItem) and item.output == "not allowed"
            for item in result.new_items
        )
    else:
        assert [item.call_id for item in result.interruptions] == ["hold"]
        state = await RunState.from_string(agent, result.to_state().to_string())
        waiting = await _run(agent, state, streamed, config=config)
        assert [item.call_id for item in waiting.interruptions] == ["hold"]
        assert events == ["check"]
        state = await RunState.from_string(agent, waiting.to_state().to_string())
        state.approve(state.get_interruptions()[0])
        result = await _run(agent, state, streamed, config=config)
        assert events == ["check", "check", "reserve"]
    assert result.final_output == "done"
    model.assert_complete()


@pytest.mark.parametrize("streamed", [False, True], ids=["run", "streamed"])
async def test_checkpoint_leaves_protected_call_pending_while_sibling_runs(streamed: bool) -> None:
    effects: list[str] = []

    async def requires_approval(_context: Any, arguments: dict[str, object], _call_id: str) -> bool:
        return arguments["action"] == "reserve"

    @tool(needs_approval=requires_approval)
    async def order(action: str) -> str:
        effects.append(action)
        return action

    model = ScriptedModel(
        [
            [
                function_call("order", {"action": "reserve"}, call_id="protected"),
                function_call("order", {"action": "lookup"}, call_id="ordinary"),
            ],
            [assistant_message("done")],
        ]
    )
    agent = Agent(name="shop", model=model, tools=[order])
    hooks: _CheckpointBeforeTools[Any] = _CheckpointBeforeTools()
    staged = await _run(agent, "check stock and reserve", streamed, hooks)
    assert hooks.paused and staged.final_output is None
    assert staged.interruptions == []
    assert effects == []

    state = await RunState.from_string(agent, staged.to_state().to_string())
    pending = await _run(agent, state, streamed)
    assert effects == ["lookup"]
    assert [item.call_id for item in pending.interruptions] == ["protected"]
    assert len(model.calls) == 1

    state = await RunState.from_string(agent, pending.to_state().to_string())
    state.approve(state.get_interruptions()[0])
    result = await _run(agent, await RunState.from_string(agent, state.to_string()), streamed)
    assert result.final_output == "done"
    assert effects == ["lookup", "reserve"]
    model.assert_complete()


@pytest.mark.parametrize("streamed", [False, True], ids=["run", "streamed"])
async def test_later_checkpoint_recovers_guarded_output_after_worker_stops(streamed: bool) -> None:
    effects: list[str] = []

    @tool_input_guardrail
    def check_input(data):
        return ToolGuardrailFunctionOutput.allow(data.context.tool_call_id)

    @tool_output_guardrail
    def redact(data):
        return ToolGuardrailFunctionOutput.reject_content("redacted", data.context.tool_call_id)

    @output_guardrail
    def check_reply(context, agent, reply):
        return GuardrailFunctionOutput(output_info=reply, tripwire_triggered=False)

    @tool(tool_input_guardrails=[check_input], tool_output_guardrails=[redact])
    async def lookup(month: str) -> str:
        effects.append(month)
        return f"private bill for {month}"

    model = ScriptedModel(
        [
            [function_call("lookup", {"month": "April"}, call_id="first")],
            [function_call("lookup", {"month": "May"}, call_id="second")],
            [assistant_message("done")],
        ]
    )
    agent = Agent(name="billing", model=model, tools=[lookup], output_guardrails=[check_reply])
    first = await _run(agent, "compare bills", streamed)
    state = await RunState.from_string(agent, first.to_state().to_string())
    second = await _run(agent, state, streamed)
    assert effects == ["April"]
    assert second.interruptions == []

    # An earlier call to the same tool cannot stand in for this response.
    invalid = second.to_state().to_json()
    invalid["current_response_generated_item_ownership"]["start"] = 0
    with pytest.raises(UserError, match="current response boundary"):
        await _run(agent, await RunState.from_json(agent, invalid), streamed)
    assert effects == ["April"]
    assert len(model.calls) == 2

    state = await RunState.from_string(agent, second.to_state().to_string())
    saved = ""

    class SaveAndStop(_CheckpointBeforeTools[Any]):
        async def on_tool_end(self, context, agent, tool, result) -> None:
            nonlocal saved
            saved = state.to_string()
            raise RuntimeError("worker stopped")

    with pytest.raises(UserError, match="worker stopped"):
        await _run(agent, state, streamed, SaveAndStop())
    assert effects == ["April", "May"]
    assert "private bill" not in saved

    result = await _run(agent, await RunState.from_string(agent, saved), streamed)
    assert result.final_output == "done"
    assert effects == ["April", "May"]
    for checks in (result.tool_input_guardrail_results, result.tool_output_guardrail_results):
        assert [r.output.output_info for r in checks] == ["first", "second"]
    assert [r.output.output_info for r in result.output_guardrail_results] == ["done"]
    assert model.last_call and isinstance(model.last_call.input, list)
    assert [
        (item.get("call_id"), item.get("output"))
        for item in model.last_call.input
        if item.get("type") == "function_call_output"
    ] == [("first", "redacted"), ("second", "redacted")]
    model.assert_complete()


@pytest.mark.parametrize("blocked_by", ["input", "pre_approval", "approval", "missing"])
async def test_checkpoint_includes_synthetic_output_before_a_sibling_finishes(
    blocked_by: str,
) -> None:
    effects: list[str] = []
    checks = 0

    @tool_input_guardrail
    def reject(data):
        nonlocal checks
        checks += 1
        if checks > 1:
            return ToolGuardrailFunctionOutput.allow()
        return ToolGuardrailFunctionOutput.reject_content("blocked")

    @tool(needs_approval=blocked_by in ("approval", "pre_approval"), tool_input_guardrails=[reject])
    async def protected() -> str:
        pytest.fail("Rejected work must never start")

    @tool(needs_approval=blocked_by == "approval")
    async def lookup() -> str:
        effects.append("lookup")
        return "done"

    calls = [
        function_call("absent" if blocked_by == "missing" else "protected", {}, call_id="deny"),
        function_call("lookup", {}, call_id="ok"),
    ]
    model = ScriptedModel([calls, [assistant_message("done")]])
    formatted: list[str] = []

    def formatter(args):
        formatted.append(args.call_id)
        return "blocked"

    config = RunConfig(
        tracing_disabled=True,
        tool_not_found_behavior="return_error_to_model",
        tool_error_formatter=formatter,
        tool_execution=ToolExecutionConfig(
            max_function_tool_concurrency=1,
            pre_approval_tool_input_guardrails=blocked_by == "pre_approval",
        ),
    )
    agent = Agent(name="worker", tools=[protected, lookup], model=model)
    paused = await Runner.run(agent, "check", hooks=_CheckpointBeforeTools(), run_config=config)
    state = await RunState.from_string(agent, paused.to_state().to_string())
    saved = ""

    class SaveAndStop(_CheckpointBeforeTools[Any]):
        async def on_tool_end(self, context, agent, tool, result) -> None:
            nonlocal saved
            saved = state.to_string()
            raise RuntimeError("worker stopped")

    if blocked_by == "approval":
        # Wait for both decisions so the formatter runs before the successful sibling.
        waiting = await Runner.run(agent, state, hooks=_CheckpointBeforeTools(), run_config=config)
        state = await RunState.from_string(agent, waiting.to_state().to_string())
        for item in state.get_interruptions():
            (state.reject if item.call_id == "deny" else state.approve)(item)
        state = await RunState.from_string(agent, state.to_string())

    with pytest.raises(UserError, match="worker stopped"):
        await Runner.run(agent, state, hooks=SaveAndStop(), run_config=config)
    assert saved
    restored = await RunState.from_string(agent, saved)
    result = await Runner.run(agent, restored, hooks=_CheckpointBeforeTools(), run_config=config)
    assert result.final_output == "done"
    assert effects == ["lookup"]
    from_guard = blocked_by in ("input", "pre_approval")
    assert checks == (1 if from_guard else 0)
    assert formatted == ([] if from_guard else ["deny"])
    assert model.last_call is not None
    assert [
        (item["call_id"], item["output"])
        for item in model.last_call.input
        if item.get("type") == "function_call_output"
    ] == [("deny", "blocked"), ("ok", "done")]


@pytest.mark.parametrize("return_error", [True, False])
async def test_restore_reconciles_the_only_tool_when_it_becomes_unavailable(
    return_error: bool,
) -> None:
    enabled = True

    def available(_context, _agent):
        return enabled

    @tool(is_enabled=available)
    async def hold() -> str:
        pytest.fail("A disabled action must not run")

    model = ScriptedModel(
        [[function_call("hold", {}, call_id="hold")], [assistant_message("Unavailable.")]]
    )
    agent = Agent(name="worker", model=model, tools=[hold])
    config = RunConfig(
        tracing_disabled=True,
        tool_not_found_behavior="return_error_to_model" if return_error else "raise_error",
    )
    paused = await Runner.run(agent, "Hold", hooks=_CheckpointBeforeTools(), run_config=config)
    enabled = False
    state = await RunState.from_string(agent, paused.to_state().to_string())
    if return_error:
        result = await Runner.run(agent, state, hooks=_CheckpointBeforeTools(), run_config=config)
        assert result.final_output == "Unavailable."
        assert model.last_call and model.last_call.input[-1]["output"] == "Tool 'hold' not found."
    else:
        with pytest.raises(ModelBehaviorError, match="hold"):
            await Runner.run(agent, state, hooks=_CheckpointBeforeTools(), run_config=config)
        assert len(model.calls) == 1
