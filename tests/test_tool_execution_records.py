from __future__ import annotations

import asyncio
import copy
import pickle
from dataclasses import asdict, field, fields, make_dataclass, replace
from typing import Any
from unittest.mock import Mock

import pytest

import agents
from agents import (
    Agent,
    ApplyPatchTool,
    GuardrailFunctionOutput,
    InputGuardrailTripwireTriggered,
    ModelBehaviorError,
    RunConfig,
    RunContextWrapper,
    RunErrorDetails,
    RunHooks,
    Runner,
    RunResult,
    RunResultStreaming,
    RunState,
    ShellTool,
    ToolExecutionConfig,
    ToolExecutionRecord,
    ToolGuardrailFunctionOutput,
    ToolInputGuardrailData,
    ToolInputGuardrailTripwireTriggered,
    ToolOutputGuardrailData,
    UserError,
    function_tool,
    get_tool_executions,
    handoff,
    input_guardrail,
    tool_input_guardrail,
    tool_output_guardrail,
)
from agents.extensions.handoff_filters import remove_all_tools
from agents.testing import ModelStep, ScriptedModel
from agents.tool_context import ToolContext

from .test_apply_patch_tool import RecordingEditor
from .test_responses import get_function_tool_call, get_text_message
from .utils.hitl import make_apply_patch_dict, make_shell_call


def _model(*calls: Any) -> ScriptedModel:
    return ScriptedModel(steps=[list(calls), [get_text_message("done")]])


async def _run(
    agent: Agent[Any], streamed: bool, input: str | RunState[Any] = "go", **kwargs: Any
) -> RunResult | RunResultStreaming:
    if not streamed:
        return await Runner.run(agent, input, **kwargs)
    stream = Runner.run_streamed(agent, input, **kwargs)
    async for _ in stream.stream_events():
        pass
    return stream


async def _failed_stream(
    agent: Agent[Any],
    error: type[Exception],
    match: str | None = None,
    *,
    input: str | RunState[Any] = "go",
    **kwargs: Any,
) -> RunResultStreaming:
    stream = Runner.run_streamed(agent, input, **kwargs)
    with pytest.raises(error, match=match):
        async for _ in stream.stream_events():
            pass
    return stream


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
async def test_records_distinguish_identical_outputs_without_storing_payloads(streamed: bool):
    @function_tool(failure_error_function=lambda ctx, error: "same output")
    def lookup(value: int) -> str:
        if value < 0:
            raise ValueError("private error")
        return "same output"

    model = _model(
        get_function_tool_call("lookup", '{"value":1}', call_id="a"),
        get_function_tool_call("lookup", '{"value":-1}', call_id="b"),
        get_function_tool_call("lookup", '{"value":"private argument"}', call_id="c"),
    )
    result = await _run(Agent(name="a", model=model, tools=[lookup]), streamed)
    assert [item.output for item in result.new_items if item.type == "tool_call_output_item"] == [
        "same output"
    ] * 3
    assert get_tool_executions(result) == (
        ToolExecutionRecord("a", "lookup", "succeeded"),
        ToolExecutionRecord("b", "lookup", "failed"),
        ToolExecutionRecord("c", "lookup", "failed"),
    )
    assert asdict(get_tool_executions(result)[1]) == {
        "call_id": "b",
        "tool_name": "lookup",
        "status": "failed",
        "rejection_reason": None,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
async def test_unknown_tool_on_result_and_error(streamed: bool):
    def missing() -> Agent[Any]:
        return Agent(name="a", model=_model(get_function_tool_call("missing", "{}", call_id="m")))

    expected = (ToolExecutionRecord("m", "missing", "rejected", "unknown_tool"),)
    with pytest.raises(ModelBehaviorError) as error:
        await _run(missing(), streamed)
    assert error.value.run_data is not None
    assert not hasattr(error.value.run_data, "tool_executions")
    result = await _run(
        missing(), streamed, run_config=RunConfig(tool_not_found_behavior="return_error_to_model")
    )
    assert get_tool_executions(result) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("policy", ["copy", "redact", "discard"])
async def test_tool_failure_respects_application_error_details(streamed: bool, policy: str):
    class LimitedError(agents.AgentsException):
        def __setattr__(self, name: str, value: Any) -> None:
            if name == "run_data" and value is not None:
                if policy == "copy":
                    value = RunErrorDetails(**vars(value))
                elif policy == "redact":
                    value = replace(value, input="", new_items=[], raw_responses=[])
                else:
                    value = None
            super().__setattr__(name, value)

    failure = LimitedError("service unavailable")
    writes = []

    @function_tool(failure_error_function=None)
    async def save() -> str:
        writes.append("saved")
        raise failure

    model = _model(get_function_tool_call("save", "{}", call_id="private-id"))
    with pytest.raises(LimitedError) as error:
        await _run(Agent(name="a", model=model, tools=[save]), streamed)

    assert error.value is failure
    assert writes == ["saved"]
    if policy == "discard":
        assert failure.run_data is None
    else:
        assert failure.run_data is not None
        assert failure.run_data.input == ("" if policy == "redact" else "go")
        assert not hasattr(failure.run_data, "tool_executions")


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
async def test_tool_status_keeps_fallback_without_inspecting_exception(streamed: bool):
    reads = []

    class RestrictedError(Exception):
        def __getattribute__(self, name: str) -> Any:
            if name == "__class__":
                reads.append(name)
                if len(reads) == 1:
                    raise RuntimeError("unexpected class access")
            return super().__getattribute__(name)

    @function_tool(failure_error_function=lambda ctx, exc: "unavailable")
    async def lookup() -> str:
        raise RestrictedError

    model = _model(get_function_tool_call("lookup", "{}", call_id="a"))
    result = await _run(
        Agent(name="a", model=model, tools=[lookup]),
        streamed,
        run_config=RunConfig(trace_include_sensitive_data=False),
    )
    assert reads == []
    assert result.final_output == "done"
    assert [item.output for item in result.new_items if item.type == "tool_call_output_item"] == [
        "unavailable"
    ]
    assert get_tool_executions(result) == (ToolExecutionRecord("a", "lookup", "failed"),)


@pytest.mark.asyncio
async def test_tool_status_reports_the_wrapper_result():
    @function_tool(failure_error_function=lambda ctx, exc: "unavailable")
    async def lookup(value: int) -> str:
        pytest.fail("The inner tool should reject the invalid argument.")

    invoke = lookup.on_invoke_tool

    async def wrapper(context: ToolContext[Any], arguments: str) -> Any:
        return await invoke(context, arguments)

    lookup.on_invoke_tool = wrapper
    model = _model(get_function_tool_call("lookup", "{}", call_id="a"))
    result = await Runner.run(Agent(name="a", model=model, tools=[lookup]), "go")
    assert [item.output for item in result.new_items if item.type == "tool_call_output_item"] == [
        "unavailable"
    ]
    assert get_tool_executions(result) == (ToolExecutionRecord("a", "lookup", "succeeded"),)


@pytest.mark.asyncio
async def test_worker_exception_omits_observations():
    agent = Agent(
        name="a", model=_model(get_function_tool_call("missing", "{}", call_id="private-id"))
    )
    with pytest.raises(ModelBehaviorError) as error:
        await Runner.run(agent, "go", run_config=RunConfig(tracing_disabled=True))
    details = error.value.run_data
    assert details is not None
    assert set(vars(details)) == {field.name for field in fields(RunErrorDetails)}

    # A worker can send an exception to an older SDK that doesn't know the new types.
    payload = pickle.dumps(error.value)
    assert b"_ToolExecutions" not in payload
    assert b"ToolExecutionRecord" not in payload
    assert b"private-id" not in payload
    restored = pickle.loads(payload)
    assert str(restored) == str(error.value)
    assert not hasattr(restored.run_data, "tool_executions")


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
async def test_app_can_define_its_own_tool_executions_field(streamed: bool):
    agent = Agent(name="a", model=ScriptedModel(steps=[[get_text_message("done")]]))
    result = await _run(agent, streamed)
    app_result = make_dataclass(
        "AppResult",
        [("tool_executions", list[str], field(default_factory=list))],
        bases=(type(result),),
        kw_only=True,
    )
    custom = app_result(**{f.name: getattr(result, f.name) for f in fields(result) if f.init})
    custom.tool_executions.append("app record")
    assert get_tool_executions(custom) == ()
    assert custom.tool_executions == ["app record"]


@pytest.mark.asyncio
async def test_result_copies_keep_observations():
    agent = Agent(name="a", model=_model(get_function_tool_call("missing", "{}", call_id="m")))
    result = await Runner.run(
        agent, "go", run_config=RunConfig(tool_not_found_behavior="return_error_to_model")
    )
    expected = (ToolExecutionRecord("m", "missing", "rejected", "unknown_tool"),)
    assert get_tool_executions(copy.copy(result)) == expected
    assert get_tool_executions(copy.deepcopy(result)) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("restore", [False, True])
async def test_resume_missing_tool_accounts_for_siblings(restore: bool):
    offline = False

    def enabled(ctx: Any, agent: Agent[Any]) -> bool:
        if offline:
            raise UserError("discovery failed")
        return True

    @function_tool(needs_approval=True, is_enabled=enabled)
    def send() -> str:
        pytest.fail("The missing tool stops the batch before dispatch.")

    @function_tool(needs_approval=True)
    def removed() -> str:
        pytest.fail("The removed tool should not run.")

    model = _model(
        get_function_tool_call("send", "{}", call_id="approved"),
        get_function_tool_call("removed", "{}", call_id="missing"),
        get_function_tool_call("send", "{}", call_id="denied"),
        get_function_tool_call("send", "{}", call_id="waiting"),
    )
    agent = Agent(name="a", tools=[send, removed], model=model)
    paused = await Runner.run(agent, "go")
    state = paused.to_state()
    if restore:
        state = await RunState.from_json(agent, state.to_json())
    for item in state.get_interruptions():
        if item.call_id == "denied":
            state.reject(item)
        elif item.call_id != "waiting":
            state.approve(item)
    agent.tools = [send]
    failed = await _failed_stream(agent, ModelBehaviorError, "Tool removed not found", input=state)
    assert set(get_tool_executions(failed)) == {
        ToolExecutionRecord("approved", "send", "cancelled"),
        ToolExecutionRecord("missing", "removed", "rejected", "unknown_tool"),
        ToolExecutionRecord("denied", "send", "rejected", "approval"),
        ToolExecutionRecord("waiting", "send", "awaiting_approval"),
    }
    assert all(record.status == "awaiting_approval" for record in get_tool_executions(paused))

    # Discovery fails before the next attempt can refresh the tool list.
    earlier = get_tool_executions(failed)
    offline = True
    interrupted = await _failed_stream(agent, UserError, "discovery failed", input=state)
    assert get_tool_executions(interrupted) == earlier

    # The next completed discovery should reflect the new tools and decisions.
    offline = False
    agent.tools = [removed]
    decisions = {item.call_id: item for item in state.get_interruptions()}
    state.reject(decisions["approved"])
    state.approve(decisions["denied"])
    retry = await _failed_stream(agent, ModelBehaviorError, "Tool send not found", input=state)
    assert set(get_tool_executions(retry)) == {
        ToolExecutionRecord("approved", "send", "rejected", "approval"),
        ToolExecutionRecord("missing", "removed", "cancelled"),
        ToolExecutionRecord("denied", "send", "rejected", "unknown_tool"),
        ToolExecutionRecord("waiting", "send", "awaiting_approval"),
    }
    assert get_tool_executions(failed) == earlier


@pytest.mark.asyncio
@pytest.mark.parametrize("restore", [False, True])
@pytest.mark.parametrize("removed", ["delegate", "other"])
@pytest.mark.parametrize("decision", [None, True, False])
async def test_missing_tool_during_child_approval(
    restore: bool, removed: str, decision: bool | None
):
    @function_tool(needs_approval=True)
    def confirm() -> str:
        pytest.fail("Planning failed before the child could resume.")

    @function_tool(needs_approval=True)
    def other() -> str:
        pytest.fail("Planning failed before dispatch.")

    child = Agent(
        name="child",
        tools=[confirm],
        model=_model(get_function_tool_call("confirm", "{}", "shared")),
    )
    delegate = child.as_tool(tool_name="delegate", tool_description="Ask the child")
    parent = Agent(
        name="parent",
        tools=[delegate, other],
        model=_model(
            get_function_tool_call("delegate", '{"input":"go"}', "shared"),
            get_function_tool_call("other", "{}", "sibling"),
        ),
    )
    first = await Runner.run(parent, "go")
    state = first.to_state()
    if restore:
        state = await RunState.from_json(parent, state.to_json())
    for item in state.get_interruptions():
        if item.call_id == "sibling" or decision is True:
            state.approve(item)
        elif decision is False:
            state.reject(item)
    parent.tools = []
    initial = await _failed_stream(
        parent, ModelBehaviorError, "Tool delegate not found", input=state
    )
    assert set(get_tool_executions(initial)) == {
        ToolExecutionRecord("shared", "delegate", "rejected", "unknown_tool"),
        ToolExecutionRecord("sibling", "other", "rejected", "unknown_tool"),
    }
    parent.tools = [other] if removed == "delegate" else [delegate]
    failed = await _failed_stream(
        parent, ModelBehaviorError, f"Tool {removed} not found", input=state
    )
    records = get_tool_executions(failed)
    assert len(records) == 2
    if removed == "delegate":
        assert set(records) == {
            ToolExecutionRecord("shared", "delegate", "rejected", "unknown_tool"),
            ToolExecutionRecord("sibling", "other", "cancelled"),
        }
    else:
        assert set(records) == {
            ToolExecutionRecord(
                "shared", "delegate", "awaiting_approval" if decision is None else "cancelled"
            ),
            ToolExecutionRecord("sibling", "other", "rejected", "unknown_tool"),
        }
    assert all(record.status == "awaiting_approval" for record in get_tool_executions(first))


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["discovery", "binding", "binding_after_restore"])
async def test_resume_decisions_survive_early_planning_error(failure: str):
    discovery_fails = False
    available = True

    def enabled(ctx: Any, agent: Agent[Any]) -> bool:
        if discovery_fails:
            raise UserError("discovery failed")
        return available

    @function_tool(needs_approval=True, is_enabled=enabled)
    def send() -> str:
        pytest.fail("The rejected function must not run.")

    original = Mock(return_value="ok")
    replacement = Mock(return_value="ok")
    shell = ShellTool(executor=original, needs_approval=True)
    model = _model(get_function_tool_call("send", "{}", "function"), make_shell_call("shell"))
    agent = Agent(name="a", tools=[send, shell], model=model)
    paused = await Runner.run(agent, "go")
    state = paused.to_state()
    if failure == "binding_after_restore":
        # The approval survives even if the function is unavailable during restore.
        available = False
        state = await RunState.from_json(agent, state.to_json())
        available = True
    approvals = {item.call_id: item for item in state.get_interruptions()}
    state.reject(approvals["function"])
    state.approve(approvals["shell"])

    if failure == "discovery":
        discovery_fails = True
        message = "discovery failed"
    else:
        shell.executor = replacement
        message = "Restore the original tool configuration"

    failed = await _failed_stream(agent, UserError, message, input=state)
    original.assert_not_called()
    replacement.assert_not_called()
    assert len(model.calls) == 1
    assert get_tool_executions(paused) == (
        ToolExecutionRecord("function", "send", "awaiting_approval"),
    )
    rejected = (ToolExecutionRecord("function", "send", "rejected", "approval"),)
    assert get_tool_executions(failed) == rejected

    discovery_fails = False
    shell.executor = original
    resumed = await Runner.run(agent, state)
    assert resumed.final_output == "done"
    assert get_tool_executions(resumed) == rejected
    original.assert_called_once()
    replacement.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("rename", [False, True])
async def test_resume_keeps_original_role_on_planning_error(rename: bool):
    effects: list[str] = []

    @function_tool(needs_approval=True)
    def route(order: int) -> str:
        effects.append(f"route {order}")
        return "ok"

    @function_tool
    def transfer() -> str:
        pytest.fail("A pending handoff must never run as a function.")

    target = Agent(name="target", model=ScriptedModel(steps=[[get_text_message("done")]]))
    original = handoff(
        target, tool_name_override="transfer", on_handoff=lambda _: effects.append("handoff")
    )
    model = _model(
        get_function_tool_call("route", '{"order":1}', "yes"),
        get_function_tool_call("route", '{"order":2}', "no"),
        get_function_tool_call("transfer", "{}", "handoff"),
    )
    agent = Agent(name="a", tools=[route], handoffs=[original], model=model)
    paused = await Runner.run(agent, "go")
    state = paused.to_state()
    if rename:
        state = await RunState.from_json(agent, state.to_json())
        route.name = "archived_route"
    approvals = {item.call_id: item for item in state.get_interruptions()}
    state.approve(approvals["yes"])
    state.reject(approvals["no"])

    agent.tools = [transfer]
    agent.handoffs = [handoff(target, tool_name_override="route")]
    failed = await _failed_stream(agent, ModelBehaviorError, "different invocation", input=state)
    assert effects == []
    assert len(model.calls) == 1
    rejected = ToolExecutionRecord("no", "route", "rejected", "approval")
    assert set(get_tool_executions(failed)) == {
        ToolExecutionRecord("yes", "route", "cancelled"),
        rejected,
    }

    route.name = "route"
    agent.tools = [route]
    agent.handoffs = [original]
    retry = await Runner.run(agent, state)
    assert effects == ["route 1", "handoff"]
    assert set(get_tool_executions(retry)) == {
        ToolExecutionRecord("yes", "route", "succeeded"),
        rejected,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("restore", [False, True])
async def test_failed_resume_preserves_filtered_outcome(restore: bool):
    effects: list[str] = []
    offline = False

    @function_tool(needs_approval=True)
    def read() -> str:
        effects.append("read")
        return "ok"

    def enabled(ctx: Any, agent: Agent[Any]) -> bool:
        if offline:
            raise UserError("offline")
        return True

    @function_tool(needs_approval=True, is_enabled=enabled)
    def send() -> str:
        pytest.fail("The rejected function must not run.")

    # The second agent receives an exact replay after the filter removed the output.
    target = Agent(
        name="target",
        tools=[read, send],
        model=_model(
            get_function_tool_call("read", "{}", "r"), get_function_tool_call("send", "{}", "s")
        ),
    )
    agent = Agent(
        name="a",
        tools=[read],
        handoffs=[handoff(target, tool_name_override="route", input_filter=remove_all_tools)],
        model=ScriptedModel(
            steps=[
                [get_function_tool_call("read", "{}", "r")],
                [get_function_tool_call("route", "{}", "h")],
            ]
        ),
    )
    first = (await Runner.run(agent, "go")).to_state()
    first.approve(first.get_interruptions()[0])
    state = (await Runner.run(agent, first)).to_state()
    if restore:
        state = await RunState.from_json(agent, state.to_json())
    (request,) = state.get_interruptions()
    assert request.call_id == "s"
    state.reject(request)
    offline = True
    failed = await _failed_stream(agent, UserError, "offline", input=state)
    expected = {ToolExecutionRecord("s", "send", "rejected", "approval")}
    if not restore:
        expected.add(ToolExecutionRecord("r", "read", "succeeded"))
    assert set(get_tool_executions(failed)) == expected
    offline = False
    retry = await Runner.run(agent, state)
    assert set(get_tool_executions(retry)) == expected
    assert effects == ["read"]


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", [None, True, False])
async def test_rebound_child_approval_survives_native_binding_error(decision: bool | None):
    @function_tool(needs_approval=True)
    def confirm() -> str:
        pytest.fail("Planning failed before the child could resume.")

    child = Agent(
        name="child", tools=[confirm], model=_model(get_function_tool_call("confirm", "{}", "ask"))
    )
    delegate = child.as_tool(tool_name="delegate", tool_description="Ask the child")
    original = Mock(return_value="ok")
    replacement = Mock(return_value="ok")
    shell = ShellTool(executor=original, needs_approval=True)
    editor = RecordingEditor()
    patch = ApplyPatchTool(editor=editor, needs_approval=True)
    parent = Agent(
        name="parent",
        tools=[delegate, shell, patch],
        model=_model(
            get_function_tool_call("delegate", '{"input":"go"}', "child"),
            make_shell_call("shell"),
            make_apply_patch_dict("patch"),
        ),
    )

    async def formatter(args: Any) -> str:
        shell.executor = replacement
        return str(args.default_message)

    config = RunConfig(tool_error_formatter=formatter)
    first = await Runner.run(parent, "go", run_config=config)
    state = first.to_state()
    approvals = {item.call_id: item for item in state.get_interruptions()}
    assert set(approvals) == {"ask", "shell", "patch"}
    state.approve(approvals["shell"])
    state.reject(approvals["patch"])
    if decision is not None:
        (state.approve if decision else state.reject)(approvals["ask"])
    failed = await _failed_stream(
        parent, UserError, "Restore the original tool configuration", input=state, run_config=config
    )
    original.assert_not_called()
    replacement.assert_not_called()
    assert editor.operations == []
    assert get_tool_executions(failed) == (
        ToolExecutionRecord(
            "child", "delegate", "awaiting_approval" if decision is None else "cancelled"
        ),
    )


async def _cancel_while_formatting_rejection(
    agent: Agent[Any], input: str | RunState[Any], **kwargs: Any
) -> RunResultStreaming:
    formatting = asyncio.Event()

    async def format_error(args: Any) -> str:
        formatting.set()
        await asyncio.Event().wait()
        return "blocked"

    stream = Runner.run_streamed(
        agent, input, run_config=RunConfig(tool_error_formatter=format_error), **kwargs
    )
    try:
        await asyncio.wait_for(formatting.wait(), timeout=5)
    finally:
        stream.cancel()
        async for _ in stream.stream_events():
            pass
    return stream


@pytest.mark.asyncio
async def test_cancelled_while_formatting_standing_denial():
    @function_tool(needs_approval=True)
    def send() -> str:
        pytest.fail("The user denied the call.")

    model = ScriptedModel(
        steps=[
            [get_function_tool_call("send", "{}", "first")],
            [get_function_tool_call("send", "{}", "next")],
        ]
    )
    agent = Agent(name="a", model=model, tools=[send])
    first = await Runner.run(agent, "go")
    first.context_wrapper.reject_tool(first.interruptions[0], always_reject=True)
    stream = await _cancel_while_formatting_rejection(agent, "again", context=first.context_wrapper)
    assert get_tool_executions(stream) == (
        ToolExecutionRecord("next", "send", "rejected", "approval"),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["formatter", "sibling", "sibling_first", "per_call", "deferred"])
async def test_resume_keeps_denial_if_planning_stops(stop: str):
    deferred = stop == "deferred"
    per_call = stop == "per_call" or deferred
    namespace = "send" if deferred else None

    class Offline(RunHooks):
        async def on_llm_end(self, context: Any, agent: Any, response: Any) -> None:
            if per_call:
                context.reject_tool(
                    agents.ToolApprovalItem(agent=agent, raw_item=response.output[-1])
                )
            raise UserError("offline")

    @function_tool(needs_approval=True, defer_loading=deferred)
    async def send() -> str:
        pytest.fail("The user denied the call.")

    def unavailable(*args: Any) -> bool:
        raise UserError("policy offline")

    @function_tool(needs_approval=unavailable)
    async def confirm() -> str:
        pytest.fail("The policy failed before dispatch.")

    calls = [
        get_function_tool_call("send", "{}", "again", namespace=namespace),
        get_function_tool_call("confirm", "{}", "sibling"),
    ]
    if stop == "sibling_first" or per_call:
        calls.reverse()
    model = ScriptedModel(
        steps=[[get_function_tool_call("send", "{}", "first", namespace=namespace)], calls]
    )
    agent = Agent(name="a", tools=[send, confirm], model=model)
    if deferred:
        agent.tools.append(agents.ToolSearchTool())
    first = await Runner.run(agent, "go", auto_previous_response_id=True)
    state = first.to_state()
    state.reject(first.interruptions[0], always_reject=not per_call)
    state.add_input("again")
    # Check the accepted response on its first attempt and when planning it again.
    initial = await _failed_stream(agent, UserError, "offline", input=state, hooks=Offline())
    expected = {
        ToolExecutionRecord("first", "send", "rejected", "approval"),
        ToolExecutionRecord("again", "send", "rejected", "approval"),
        ToolExecutionRecord("sibling", "confirm", "cancelled"),
    }
    assert set(get_tool_executions(initial)) == expected

    if stop == "formatter":
        stream = await _cancel_while_formatting_rejection(agent, state)
    else:
        stream = await _failed_stream(agent, UserError, "policy offline", input=state)
    assert set(get_tool_executions(stream)) == expected


@pytest.mark.asyncio
async def test_resume_failed_availability_preserves_denial_before_dispatch():
    effects: list[str] = []
    offline = False

    class Decide(RunHooks):
        async def on_llm_end(self, context: Any, agent: Any, response: Any) -> None:
            nonlocal offline
            context.reject_tool(agents.ToolApprovalItem(agent=agent, raw_item=response.output[0]))
            offline = True

    def enabled(ctx: Any, agent: Agent[Any]) -> bool:
        if offline:
            raise UserError("availability failed")
        return True

    @function_tool(needs_approval=True)
    def send() -> str:
        pytest.fail("The denied function must not run.")

    @function_tool(is_enabled=enabled)
    def confirm() -> str:
        effects.append("confirm")
        return "ok"

    model = ScriptedModel(
        steps=[
            [get_function_tool_call("send", "{}", "first")],
            [
                get_function_tool_call("send", "{}", "again"),
                get_function_tool_call("confirm", "{}", "sibling"),
                get_function_tool_call("absent", "{}", "missing"),
            ],
            [get_text_message("done")],
        ]
    )
    agent = Agent(name="a", tools=[send, confirm], model=model)
    config = RunConfig(tool_not_found_behavior="return_error_to_model")
    paused = await Runner.run(agent, "go", auto_previous_response_id=True, run_config=config)
    state = paused.to_state()
    state.reject(paused.interruptions[0])
    state.add_input("again")
    failed = await _failed_stream(
        agent, UserError, "availability failed", input=state, hooks=Decide(), run_config=config
    )
    assert effects == []
    denied = ToolExecutionRecord("again", "send", "rejected", "approval")
    missing = ToolExecutionRecord("missing", "absent", "rejected", "unknown_tool")
    expected = {
        missing,
        ToolExecutionRecord("first", "send", "rejected", "approval"),
        denied,
        ToolExecutionRecord("sibling", "confirm", "cancelled"),
    }
    assert set(get_tool_executions(failed)) == expected
    retry_error = await _failed_stream(
        agent, UserError, "availability failed", input=state, run_config=config
    )
    assert set(get_tool_executions(retry_error)) == expected
    offline = False
    retry = await Runner.run(agent, state, run_config=config)
    assert retry.final_output == "done"
    assert {denied, missing} <= set(get_tool_executions(retry))
    assert effects == ["confirm"]


@pytest.mark.asyncio
async def test_refused_retry_preserves_failed_tool_outcome():
    effects: list[str] = []

    @function_tool(needs_approval=True, failure_error_function=None)
    def send() -> str:
        effects.append("send")
        raise UserError("offline")

    agent = Agent(name="a", tools=[send], model=_model(get_function_tool_call("send", "{}", "s")))
    paused = await Runner.run(agent, "go")
    state = paused.to_state()
    state.approve(paused.interruptions[0])
    failed = await _failed_stream(agent, UserError, "offline", input=state)
    expected = (ToolExecutionRecord("s", "send", "failed"),)
    assert get_tool_executions(failed) == expected
    refused = await _failed_stream(agent, ModelBehaviorError, "already executed", input=state)
    assert get_tool_executions(refused) == expected
    assert effects == ["send"]


@pytest.mark.asyncio
async def test_resume_cancelled_while_formatting_rejection():
    @function_tool(needs_approval=True)
    def send() -> str:
        pytest.fail("Cancelled before dispatch.")

    agent = Agent(
        name="a",
        model=_model(
            get_function_tool_call("send", "{}", call_id="approved"),
            get_function_tool_call("send", "{}", call_id="denied"),
        ),
        tools=[send],
    )
    state = (await Runner.run(agent, "go")).to_state()
    approved, denied = state.get_interruptions()
    state.approve(approved)
    state.reject(denied)
    stream = await _cancel_while_formatting_rejection(agent, state)
    assert get_tool_executions(stream) == (
        ToolExecutionRecord("approved", "send", "cancelled"),
        ToolExecutionRecord("denied", "send", "rejected", "approval"),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("approve", [False, True])
async def test_child_and_parent_keep_separate_records_for_same_id(streamed: bool, approve: bool):
    calls: list[str] = []
    child_records: list[tuple[ToolExecutionRecord, ...]] = []

    @function_tool(needs_approval=True)
    def confirm() -> str:
        calls.append("confirmed")
        return "ok"

    async def extract(result: RunResult | RunResultStreaming) -> str:
        child_records.append(get_tool_executions(result))
        return result.final_output

    async def consume(event: Any) -> None:
        pass

    child = Agent(
        name="child",
        tools=[confirm],
        model=_model(get_function_tool_call("confirm", "{}", call_id="shared")),
    )
    delegate = child.as_tool(
        tool_name="delegate",
        tool_description="Ask the child",
        custom_output_extractor=extract,
        on_stream=consume if streamed else None,
    )
    parent = Agent(
        name="parent",
        tools=[delegate],
        model=_model(get_function_tool_call("delegate", '{"input":"go"}', call_id="shared")),
    )
    first = await _run(parent, streamed)
    waiting = (ToolExecutionRecord("shared", "delegate", "awaiting_approval"),)
    assert get_tool_executions(first) == waiting
    assert not calls and not child_records
    state = first.to_state()
    (state.approve if approve else state.reject)(first.interruptions[0])
    result = await _run(parent, streamed, state)
    assert get_tool_executions(result) == (ToolExecutionRecord("shared", "delegate", "succeeded"),)
    assert get_tool_executions(first) == waiting
    assert calls == (["confirmed"] if approve else [])
    assert child_records == [
        (ToolExecutionRecord("shared", "confirm", "succeeded"),)
        if approve
        else (ToolExecutionRecord("shared", "confirm", "rejected", "approval"),)
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("restore", [False, True])
async def test_resume_replaces_wait_without_persisting_diagnostics(restore: bool):
    @function_tool
    def ready() -> str:
        return "ok"

    @function_tool(needs_approval=True)
    def send() -> str:
        pytest.fail("A rejected tool should not run.")

    model = _model(
        get_function_tool_call("ready", "{}", call_id="a"),
        get_function_tool_call("send", "{}", call_id="b"),
    )
    agent = Agent(name="a", tools=[ready, send], model=model)
    result = await Runner.run(agent, "go")
    completed = ToolExecutionRecord("a", "ready", "succeeded")
    waiting = ToolExecutionRecord("b", "send", "awaiting_approval")
    assert get_tool_executions(result) == (completed, waiting)
    state = result.to_state()
    assert "tool_executions" not in state.to_string()
    if restore:
        state = await RunState.from_json(agent, state.to_json())
    else:
        # The caller can cancel before the background task starts.
        cancelled = Runner.run_streamed(agent, state)
        cancelled.cancel()
        async for _ in cancelled.stream_events():
            pass
        assert get_tool_executions(cancelled) == get_tool_executions(result)
    state.reject(state.get_interruptions()[0])
    resumed = await _run(agent, True, state)
    rejected = ToolExecutionRecord("b", "send", "rejected", "approval")
    assert get_tool_executions(resumed) == ((rejected,) if restore else (completed, rejected))
    assert get_tool_executions(result) == (completed, waiting)


@pytest.mark.asyncio
@pytest.mark.parametrize("tripwire", [False, True])
@pytest.mark.parametrize("pre_approval", [False, True])
async def test_input_guardrail_rejection(tripwire: bool, pre_approval: bool):
    @tool_input_guardrail
    def block(data: ToolInputGuardrailData) -> ToolGuardrailFunctionOutput:
        if tripwire:
            return ToolGuardrailFunctionOutput.raise_exception()
        return ToolGuardrailFunctionOutput.reject_content("blocked")

    @function_tool(needs_approval=pre_approval, tool_input_guardrails=[block])
    def send() -> str:
        pytest.fail("The guardrail should block the tool.")

    model = _model(get_function_tool_call("send", "{}", call_id="a"))
    agent = Agent(name="a", model=model, tools=[send])
    config = RunConfig(
        tool_execution=ToolExecutionConfig(pre_approval_tool_input_guardrails=pre_approval)
    )
    expected = (ToolExecutionRecord("a", "send", "rejected", "input_guardrail"),)
    if tripwire:
        stream = await _failed_stream(agent, ToolInputGuardrailTripwireTriggered, run_config=config)
        assert get_tool_executions(stream) == expected
    else:
        result = await Runner.run(agent, "go", run_config=config)
        assert get_tool_executions(result) == expected


@pytest.mark.asyncio
async def test_hook_failure_before_dispatch_keeps_validated_calls():
    class Stop(RunHooks):
        async def on_llm_end(self, context, agent, response):
            raise UserError("stopped")

    @function_tool
    async def lookup() -> str:
        pytest.fail("The hook stopped the run.")

    model = _model(
        get_function_tool_call("lookup", "{}", "a"),
        get_function_tool_call("missing", "{}", "b"),
    )
    config = RunConfig(tool_not_found_behavior="return_error_to_model")
    failed = await _failed_stream(
        Agent(name="a", model=model, tools=[lookup]),
        UserError,
        "stopped",
        hooks=Stop(),
        run_config=config,
    )
    assert get_tool_executions(failed) == (
        ToolExecutionRecord("a", "lookup", "cancelled"),
        ToolExecutionRecord("b", "missing", "rejected", "unknown_tool"),
    )


@pytest.mark.asyncio
async def test_stream_records_call_abandoned_by_invalid_checkpoint():
    @function_tool
    async def lookup() -> str:
        pytest.fail("A checkpoint cannot dispatch a pending call.")

    call = get_function_tool_call("lookup", "{}", "a")
    model = ScriptedModel([ModelStep(output=[call], checkpoint_reason="yield")])
    stream = await _failed_stream(
        Agent(name="a", model=model, tools=[lookup]), ModelBehaviorError, "pending actions"
    )
    assert get_tool_executions(stream) == (ToolExecutionRecord("a", "lookup", "cancelled"),)


@pytest.mark.asyncio
async def test_stream_cancel_after_tool_event_before_dispatch():
    release = asyncio.Event()

    class Hold(RunHooks):
        async def on_llm_end(self, context, agent, response):
            await release.wait()

    @function_tool
    async def lookup() -> str:
        pytest.fail("The stream stopped before dispatch.")

    model = _model(get_function_tool_call("lookup", "{}", "a"))
    stream = Runner.run_streamed(Agent(name="a", model=model, tools=[lookup]), "go", hooks=Hold())
    try:
        async for event in stream.stream_events():
            if event.type == "run_item_stream_event" and event.name == "tool_called":
                stream.cancel()
    finally:
        release.set()
    assert get_tool_executions(stream) == (ToolExecutionRecord("a", "lookup", "cancelled"),)


@pytest.mark.asyncio
async def test_stream_error_observes_parallel_guardrail_cleanup():
    started = asyncio.Event()

    @function_tool
    async def slow() -> str:
        started.set()
        await asyncio.wait_for(asyncio.Event().wait(), timeout=5)
        return "unexpected"

    @input_guardrail
    async def broken(context, agent, input):
        await asyncio.wait_for(started.wait(), timeout=5)
        raise UserError("check unavailable")

    agent = Agent(
        name="a",
        model=_model(get_function_tool_call("slow", "{}", "a")),
        tools=[slow],
        input_guardrails=[broken],
    )
    stream = Runner.run_streamed(agent, "go")
    with pytest.raises(UserError, match="check unavailable"):
        async for _ in stream.stream_events():
            pass
    assert get_tool_executions(stream) == (ToolExecutionRecord("a", "slow", "cancelled"),)


@pytest.mark.asyncio
async def test_input_rejection_between_validation_and_function_dispatch():
    checked = asyncio.Event()

    @function_tool
    async def lookup() -> str:
        pytest.fail("A blocked tool should not run.")

    @input_guardrail
    async def reject(context, agent, input):
        await asyncio.wait_for(checked.wait(), timeout=5)
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    class Hooks(RunHooks):
        async def on_llm_end(self, context, agent, response):
            asyncio.get_running_loop().call_soon(checked.set)

    agent = Agent(
        name="a",
        model=_model(get_function_tool_call("lookup", "{}", "a")),
        tools=[lookup],
        input_guardrails=[reject],
    )
    stream = Runner.run_streamed(agent, "go", hooks=Hooks())
    with pytest.raises(InputGuardrailTripwireTriggered):
        async for _ in stream.stream_events():
            pass
    assert get_tool_executions(stream) == (ToolExecutionRecord("a", "lookup", "cancelled"),)


@pytest.mark.asyncio
async def test_stream_cancel_records_interrupted_and_queued_calls():
    started = asyncio.Event()
    release = asyncio.Event()

    @function_tool
    async def slow() -> str:
        started.set()
        await release.wait()
        return "late"

    model = _model(
        get_function_tool_call("slow", "{}", call_id="a"),
        get_function_tool_call("slow", "{}", call_id="b"),
    )
    stream = Runner.run_streamed(
        Agent(name="a", model=model, tools=[slow]),
        "go",
        run_config=RunConfig(tool_execution=ToolExecutionConfig(max_function_tool_concurrency=1)),
    )

    async def consume() -> None:
        async for _ in stream.stream_events():
            pass

    consumer = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        before = get_tool_executions(stream)
        stream.cancel()
        await asyncio.wait_for(consumer, timeout=5)
        assert get_tool_executions(stream) == (
            ToolExecutionRecord("a", "slow", "cancelled"),
            ToolExecutionRecord("b", "slow", "cancelled"),
        )
        assert before == ()
    finally:
        release.set()
        await consumer


@pytest.mark.asyncio
async def test_cancelling_stream_reader_can_precede_tool_outcome():
    started = asyncio.Event()
    release = asyncio.Event()

    @function_tool
    async def slow() -> str:
        started.set()
        await release.wait()
        return "late"

    model = _model(get_function_tool_call("slow", "{}", call_id="a"))
    stream = Runner.run_streamed(Agent(name="a", model=model, tools=[slow]), "go")
    on_cancel = None

    async def consume() -> None:
        nonlocal on_cancel
        try:
            async for _ in stream.stream_events():
                pass
        except asyncio.CancelledError:
            on_cancel = get_tool_executions(stream)
            raise

    reader = asyncio.create_task(consume())
    assert stream.run_loop_task is not None
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        reader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(reader, timeout=5)

        # The reader need not wait for the batch to publish its outcome.
        expected = (ToolExecutionRecord("a", "slow", "cancelled"),)
        assert on_cancel in ((), expected)
        await asyncio.wait_for(
            asyncio.gather(stream.run_loop_task, return_exceptions=True), timeout=5
        )
        assert get_tool_executions(stream) == expected
    finally:
        release.set()
        stream.cancel()
        await asyncio.gather(reader, stream.run_loop_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_shared_context_does_not_share_records():
    wrapper = RunContextWrapper(context=None)
    first_started = asyncio.Event()
    second_done = asyncio.Event()

    @function_tool
    async def wait() -> str:
        first_started.set()
        await second_done.wait()
        return "ok"

    @function_tool
    def finish() -> str:
        return "ok"

    one = Agent(name="one", model=_model(get_function_tool_call("wait", "{}", "1")), tools=[wait])
    two = Agent(
        name="two", model=_model(get_function_tool_call("finish", "{}", "2")), tools=[finish]
    )
    first = asyncio.create_task(Runner.run(one, "go", context=wrapper))
    try:
        await asyncio.wait_for(first_started.wait(), timeout=5)
        second = await _run(two, True, context=wrapper)
    finally:
        second_done.set()
        result = await first
    assert get_tool_executions(result) == (ToolExecutionRecord("1", "wait", "succeeded"),)
    assert get_tool_executions(second) == (ToolExecutionRecord("2", "finish", "succeeded"),)
    fresh = await Runner.run(
        Agent(name="three", model=ScriptedModel(steps=[[get_text_message("done")]])),
        "go",
        context=wrapper,
    )
    assert get_tool_executions(fresh) == ()


@pytest.mark.asyncio
async def test_call_identity_precedes_app_callbacks():
    @function_tool
    async def lookup(ctx: ToolContext[None]) -> str:
        assert ctx.tool_call is not None
        ctx.tool_call.name = "changed"
        return "ok"

    agent = Agent(
        name="a", model=_model(get_function_tool_call("lookup", "{}", "1")), tools=[lookup]
    )
    result = await Runner.run(agent, "go")
    assert get_tool_executions(result) == (ToolExecutionRecord("1", "lookup", "succeeded"),)


@pytest.mark.asyncio
async def test_handled_failure_in_an_inner_helper_does_not_mark_outer_call_failed():
    @function_tool(failure_error_function=lambda ctx, error: "fallback")
    async def helper() -> str:
        raise ValueError("missing")

    @function_tool
    async def lookup(ctx: ToolContext[None]) -> str:
        return await helper.on_invoke_tool(ctx, "{}")

    agent = Agent(
        name="a", model=_model(get_function_tool_call("lookup", "{}", "1")), tools=[lookup]
    )
    result = await Runner.run(agent, "go")
    assert get_tool_executions(result) == (ToolExecutionRecord("1", "lookup", "succeeded"),)


@pytest.mark.asyncio
async def test_handled_timeout_and_cancelled_tool():
    @function_tool(timeout=0.01, timeout_error_function=lambda ctx, error: "handled")
    async def slow() -> str:
        await asyncio.Event().wait()
        return "unexpected"

    @function_tool(failure_error_function=lambda ctx, error: "handled")
    async def cancelled() -> str:
        raise asyncio.CancelledError

    model = _model(
        get_function_tool_call("slow", "{}", "a"),
        get_function_tool_call("cancelled", "{}", "b"),
    )
    result = await Runner.run(Agent(name="a", model=model, tools=[slow, cancelled]), "go")
    assert get_tool_executions(result) == (
        ToolExecutionRecord("a", "slow", "failed"),
        ToolExecutionRecord("b", "cancelled", "cancelled"),
    )


@pytest.mark.asyncio
async def test_output_guardrail_rejects_after_tool_ran():
    ran = []

    @tool_output_guardrail
    def block(data: ToolOutputGuardrailData) -> ToolGuardrailFunctionOutput:
        return ToolGuardrailFunctionOutput.reject_content("blocked")

    @function_tool(tool_output_guardrails=[block])
    def send() -> str:
        ran.append(True)
        return "sent"

    agent = Agent(name="a", model=_model(get_function_tool_call("send", "{}", "s")), tools=[send])
    result = await Runner.run(agent, "go")
    assert ran == [True]
    assert get_tool_executions(result) == (
        ToolExecutionRecord("s", "send", "rejected", "output_guardrail"),
    )


@pytest.mark.asyncio
async def test_invalid_reuse_cannot_replace_an_earlier_outcome():
    @function_tool
    def ready() -> str:
        return "ok"

    model = ScriptedModel(
        steps=[
            [get_function_tool_call("ready", "{}", "1")],
            [get_function_tool_call("missing", "{}", "1")],
        ]
    )
    failed = await _failed_stream(
        Agent(name="a", model=model, tools=[ready]), ModelBehaviorError, "reused a tool call ID"
    )
    assert get_tool_executions(failed) == (ToolExecutionRecord("1", "ready", "succeeded"),)


@pytest.mark.asyncio
async def test_disabled_after_discovery_is_rejected_before_dispatch():
    checks = iter((True, False))

    @function_tool(is_enabled=lambda ctx, agent: next(checks))
    def disabled() -> str:
        pytest.fail("The disabled tool must never run")

    model = _model(get_function_tool_call("disabled", "{}", "1"))
    failed = await _failed_stream(
        Agent(name="a", model=model, tools=[disabled]), ModelBehaviorError, "currently disabled"
    )
    assert get_tool_executions(failed) == (
        ToolExecutionRecord("1", "disabled", "rejected", "disabled"),
    )


@pytest.mark.asyncio
async def test_unknown_tool_aborts_the_batch_before_any_function_runs():
    @function_tool
    def ready() -> str:
        pytest.fail("The whole batch must stop before invocation")

    model = _model(
        get_function_tool_call("ready", "{}", "1"),
        get_function_tool_call("missing", "{}", "2"),
        get_function_tool_call("ready", "{}", "3"),
        get_function_tool_call("other", "{}", "4"),
    )
    failed = await _failed_stream(
        Agent(name="a", model=model, tools=[ready]), ModelBehaviorError, "Tool missing not found"
    )
    assert get_tool_executions(failed) == (
        ToolExecutionRecord("1", "ready", "cancelled"),
        ToolExecutionRecord("2", "missing", "rejected", "unknown_tool"),
        ToolExecutionRecord("3", "ready", "cancelled"),
        ToolExecutionRecord("4", "other", "rejected", "unknown_tool"),
    )


@pytest.mark.asyncio
async def test_failed_sibling_does_not_hide_unknown_tool():
    @function_tool(failure_error_function=None)
    def fail() -> str:
        raise ValueError("bad input")

    model = _model(
        get_function_tool_call("missing", "{}", "m"),
        get_function_tool_call("fail", "{}", "a"),
    )
    agent = Agent(name="a", model=model, tools=[fail])
    failed = await _failed_stream(
        agent,
        UserError,
        "bad input",
        run_config=RunConfig(tool_not_found_behavior="return_error_to_model"),
    )
    assert get_tool_executions(failed) == (
        ToolExecutionRecord("m", "missing", "rejected", "unknown_tool"),
        ToolExecutionRecord("a", "fail", "failed"),
    )


def test_public_record_keeps_existing_dataclass_shapes():
    assert "ToolExecutionRecord" in agents.__all__
    assert "get_tool_executions" in agents.__all__
    for cls in (RunResult, RunResultStreaming, RunErrorDetails, RunState, RunContextWrapper):
        assert all("tool_executions" not in field.name for field in fields(cls))
    with pytest.raises(AttributeError):
        ToolExecutionRecord("a", "tool", "succeeded").status = "failed"
