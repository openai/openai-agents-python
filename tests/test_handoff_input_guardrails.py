from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from agents import (
    Agent,
    GuardrailFunctionOutput,
    HandoffInputData,
    InputGuardrailTripwireTriggered,
    ModelSettings,
    RunConfig,
    RunContextWrapper,
    Runner,
    RunState,
    TResponseInputItem,
    UserError,
    handoff,
)
from agents.decorators import input_guardrail, tool
from agents.run_config import CallModelData, ModelInputData
from agents.testing import ScriptedModel
from tests.test_responses import get_function_tool_call, get_handoff_tool_call, get_text_message


async def _run(
    agent: Agent[Any],
    value: str | list[TResponseInputItem] | RunState[Any],
    streamed: bool,
    **kwargs: Any,
) -> Any:
    if not streamed:
        return await Runner.run(agent, value, **kwargs)
    result = Runner.run_streamed(agent, value, **kwargs)
    async for _ in result.stream_events():
        pass
    return result


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("enabled", [False, True])
async def test_handoff_checks_only_destination_once(streamed: bool, enabled: bool) -> None:
    checked: list[str] = []

    @input_guardrail
    async def check(
        ctx: RunContextWrapper[Any], agent: Agent[Any], value: Any
    ) -> GuardrailFunctionOutput:
        checked.append(agent.name)
        return GuardrailFunctionOutput(output_info=agent.name, tripwire_triggered=False)

    @tool
    def lookup() -> str:
        return "found"

    dest = Agent(
        name="Dest",
        input_guardrails=[check],
        tools=[lookup],
        model=ScriptedModel(
            [[get_function_tool_call("lookup", "{}", call_id="lookup")], [get_text_message("done")]]
        ),
    )
    source = Agent(
        name="Source", handoffs=[dest], model=ScriptedModel([[get_handoff_tool_call(dest)]])
    )
    config: dict[str, Any] = {"input_guardrails": [check], "tracing_disabled": True}
    if enabled:
        config["run_handoff_input_guardrails"] = True
    result = await _run(source, "route", streamed, run_config=config)
    expected = ["Source", "Dest"] if enabled else ["Source"]
    assert result.final_output == "done"
    assert checked == expected
    assert [r.output.output_info for r in result.input_guardrail_results] == expected


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("failure", ["trip", "error"])
async def test_guarded_approval_handoff_fails_closed(streamed: bool, failure: str) -> None:
    checked: list[Any] = []
    side_effects: list[str] = []

    @input_guardrail
    async def check(
        ctx: RunContextWrapper[Any], agent: Agent[Any], value: Any
    ) -> GuardrailFunctionOutput:
        checked.append(value)
        if failure == "error":
            raise RuntimeError("check failed")
        return GuardrailFunctionOutput(output_info="blocked", tripwire_triggered=True)

    @tool(needs_approval=True)
    def read_ticket() -> str:
        return "ticket result"

    @tool
    def send() -> str:
        side_effects.append("sent")
        return "sent"

    model = ScriptedModel([[get_function_tool_call("send", "{}")], [get_text_message("done")]])
    dest = Agent(name="Dest", input_guardrails=[check], model=model, tools=[send])
    source = Agent(
        name="Source",
        handoffs=[dest],
        tools=[read_ticket],
        model=ScriptedModel(
            [
                [
                    get_function_tool_call("read_ticket", "{}", call_id="read"),
                    get_handoff_tool_call(dest),
                ]
            ]
        ),
    )
    config = RunConfig(run_handoff_input_guardrails=True, tracing_disabled=True)
    paused = await _run(source, "route", streamed, run_config=config)
    assert checked == []
    state = paused.to_state()
    state.approve(paused.interruptions[0])
    state = await RunState.from_json(source, json.loads(json.dumps(state.to_json())))
    with pytest.raises(
        InputGuardrailTripwireTriggered if failure == "trip" else RuntimeError
    ) as exc:
        await _run(source, state, streamed, run_config=config)
    if failure == "trip":
        assert isinstance(exc.value, InputGuardrailTripwireTriggered)
        assert exc.value.guardrail_result.output.output_info == "blocked"
    else:
        assert str(exc.value) == "check failed"
    assert len(checked) == 1
    assert [i.get("output") for i in checked[0] if i.get("type") == "function_call_output"] == [
        "ticket result",
        '{"assistant": "Dest"}',
    ]
    restored = await RunState.from_json(source, json.loads(json.dumps(state.to_json())))
    with pytest.raises(UserError):
        await _run(source, restored, streamed, run_config=config)
    assert not model.calls
    assert not side_effects


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("nested", [False, True])
async def test_guard_sees_final_filtered_destination_input(streamed: bool, nested: bool) -> None:
    checked: list[Any] = []
    filtered_agents: list[str] = []
    edited = asyncio.Event()

    @input_guardrail
    def redact(
        ctx: RunContextWrapper[Any], agent: Agent[Any], value: Any
    ) -> GuardrailFunctionOutput:
        value[-1]["content"][0]["text"] = "redacted"
        edited.set()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    @input_guardrail
    async def check(
        ctx: RunContextWrapper[Any], agent: Agent[Any], value: Any
    ) -> GuardrailFunctionOutput:
        await edited.wait()
        checked.append(value)
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    def filter_history(data: HandoffInputData) -> HandoffInputData:
        return data.clone(input_history="replacement", pre_handoff_items=(), input_items=())

    def filter_model(data: CallModelData[Any]) -> ModelInputData:
        filtered_agents.append(data.agent.name)
        if data.agent.name == "Dest":
            data.model_data.input.append(
                {
                    "type": "message",
                    "role": "assistant",
                    "id": "msg_filtered",
                    "status": "completed",
                    "content": (
                        {"type": "output_text", "text": text, "annotations": []}
                        for text in ["added at dispatch"]
                    ),
                }
            )
        return data.model_data

    model = ScriptedModel([[get_text_message("done")]])
    dest = Agent(name="Dest", input_guardrails=[redact, check], model=model)
    route = handoff(
        dest, input_filter=None if nested else filter_history, nest_handoff_history=nested
    )
    source = Agent(
        name="Source", handoffs=[route], model=ScriptedModel([[get_handoff_tool_call(dest)]])
    )
    config = RunConfig(
        run_handoff_input_guardrails=True,
        tracing_disabled=True,
        call_model_input_filter=filter_model,
    )
    await _run(source, "original", streamed, run_config=config)
    assert filtered_agents == ["Source", "Dest"]
    assert checked == [model.calls[0].input]
    expected = {
        "type": "message",
        "role": "assistant",
        "id": "msg_filtered",
        "status": "completed",
        "content": [{"type": "output_text", "text": "added at dispatch", "annotations": []}],
    }
    assert checked[0][-1] == expected
    if nested:
        assert "original" in str(checked[0])
    else:
        assert checked[0] == [
            {"role": "user", "content": "replacement"},
            expected,
        ]


@pytest.mark.parametrize("streamed", [False, True])
async def test_server_handoff_checks_earlier_tool_result_and_preserves_delta(
    streamed: bool,
) -> None:
    checked: list[Any] = []

    @input_guardrail
    async def check(
        ctx: RunContextWrapper[Any], agent: Agent[Any], value: Any
    ) -> GuardrailFunctionOutput:
        checked.append(value)
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    @tool
    def read_ticket() -> str:
        return "earlier result"

    model = ScriptedModel([[get_text_message("done")]])
    dest = Agent(name="Dest", input_guardrails=[check], model=model)
    call = get_handoff_tool_call(dest).model_copy(update={"id": "handoff-id"})
    source_model = ScriptedModel(
        [[get_function_tool_call("read_ticket", "{}", call_id="read")], [call]]
    )
    source = Agent(name="Source", handoffs=[dest], tools=[read_ticket], model=source_model)
    config = RunConfig(run_handoff_input_guardrails=True, tracing_disabled=True)
    await _run(source, "route", streamed, run_config=config, auto_previous_response_id=True)
    assert len(checked) == 1
    assert checked[0][0] == {"role": "user", "content": "route"}
    assert [i.get("type") for i in checked[0][1:]] == [
        "function_call",
        "function_call_output",
        "function_call",
        "function_call_output",
    ]
    assert checked[0][2]["output"] == "earlier result"
    assert source_model.calls[0].previous_response_id is None
    assert source_model.calls[1].previous_response_id == "resp-789"
    assert model.calls[0].previous_response_id == "resp-789"
    assert source_model.calls[1].input == [checked[0][2]]
    assert model.calls[0].input == [checked[0][-1]]


@pytest.mark.parametrize("streamed", [False, True])
async def test_server_filter_rejected_before_work_including_resume(streamed: bool) -> None:
    calls: list[str] = []

    def filter_model(data: CallModelData[Any]) -> ModelInputData:
        calls.append(data.agent.name)
        return data.model_data

    @tool(needs_approval=True)
    def lookup() -> str:
        calls.append("tool")
        return "result"

    model = ScriptedModel([[get_function_tool_call("lookup", "{}")]])
    agent = Agent(name="Source", model=model, tools=[lookup])
    config = RunConfig(
        run_handoff_input_guardrails=True,
        call_model_input_filter=filter_model,
        tracing_disabled=True,
    )
    with pytest.raises(UserError, match="call_model_input_filter"):
        await _run(agent, "route", streamed, conversation_id="conv", run_config=config)
    assert not model.calls
    assert not calls
    paused = await _run(
        agent,
        "route",
        streamed,
        conversation_id="conv",
        run_config=RunConfig(call_model_input_filter=filter_model, tracing_disabled=True),
    )
    assert calls == ["Source"]
    state = paused.to_state()
    state.approve(paused.interruptions[0])
    with pytest.raises(UserError, match="call_model_input_filter"):
        await _run(agent, state, streamed, run_config=config)
    assert calls == ["Source"]


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize(
    "server",
    [
        {"previous_response_id": "inherited"},
        {"conversation_id": "conv"},
        {"auto_previous_response_id": True, "previous_response_id": "inherited"},
        {"auto_previous_response_id": True},
        {},
    ],
)
async def test_guarded_transfer_refuses_unknown_history_after_approval(
    streamed: bool, server: dict[str, Any]
) -> None:
    effects: list[str] = []

    @input_guardrail
    async def allow(
        ctx: RunContextWrapper[Any], agent: Agent[Any], value: Any
    ) -> GuardrailFunctionOutput:
        effects.append("checked")
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    @tool(needs_approval=True)
    def approve_route() -> str:
        return "approved"

    @tool
    def deliver() -> str:
        effects.append("delivered")
        return "done"

    model = ScriptedModel([[get_function_tool_call("deliver", "{}")], [get_text_message("done")]])
    dest = Agent(name="Dest", input_guardrails=[allow], model=model, tools=[deliver])
    source = Agent(
        name="Source",
        handoffs=[dest],
        tools=[approve_route],
        model=ScriptedModel(
            [
                [
                    get_function_tool_call("approve_route", "{}", call_id="approve"),
                    get_handoff_tool_call(dest).model_copy(update={"id": "handoff-id"}),
                ]
            ]
        ),
    )
    config = RunConfig(run_handoff_input_guardrails=True, tracing_disabled=True)
    paused = await _run(source, "route", streamed, run_config=config, **server)
    state = paused.to_state()
    state.approve(paused.interruptions[0])
    restored = await RunState.from_json(source, json.loads(json.dumps(state.to_json())))
    # The final case supplies a new server continuation only when resuming a local run.
    override = {} if server else {"previous_response_id": "inherited"}
    with pytest.raises(UserError, match="full input history"):
        await _run(source, restored, streamed, run_config=config, **override)
    with pytest.raises(UserError):
        await _run(source, restored, streamed, run_config=config)
    saved = await RunState.from_json(source, json.loads(json.dumps(restored.to_json())))
    with pytest.raises(UserError):
        await _run(source, saved, streamed, run_config=config)
    assert not model.calls
    assert not effects


async def test_stream_checkpoint_during_check_cannot_bypass_it() -> None:
    entered = asyncio.Event()
    release = asyncio.Event()

    before_handoff: list[RunState[Any]] = []

    def capture_source(ctx: RunContextWrapper[Any]) -> None:
        before_handoff.append(stream.to_state())

    @input_guardrail
    async def check(
        ctx: RunContextWrapper[Any], agent: Agent[Any], value: Any
    ) -> GuardrailFunctionOutput:
        entered.set()
        await release.wait()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    model = ScriptedModel([[get_text_message("done")]])
    dest = Agent(name="Dest", input_guardrails=[check], model=model)
    source = Agent(
        name="Source",
        handoffs=[handoff(dest, on_handoff=capture_source)],
        model=ScriptedModel([[get_handoff_tool_call(dest)]]),
    )
    config = RunConfig(run_handoff_input_guardrails=True, tracing_disabled=True)
    stream = Runner.run_streamed(source, "route", run_config=config)
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        assert not model.calls
        snapshot = await RunState.from_json(
            source, json.loads(json.dumps(stream.to_state().to_json()))
        )
        with pytest.raises(UserError, match="cannot be resumed"):
            await Runner.run(source, snapshot, run_config=config)
    finally:
        release.set()
        async for _ in stream.stream_events():
            pass
    assert stream.final_output == "done"
    assert len(model.calls) == 1
    assert len(stream.input_guardrail_results) == 1
    assert before_handoff[0].to_json()["input_guardrail_results"] == []


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize(
    "server",
    [
        {"conversation_id": "conv"},
        {"previous_response_id": "prior"},
        {"previous_response_id": "prior", "auto_previous_response_id": True},
    ],
)
async def test_inherited_history_refused_at_guarded_handoff_only(
    streamed: bool, server: dict[str, Any]
) -> None:
    @input_guardrail
    async def allow(
        ctx: RunContextWrapper[Any], agent: Agent[Any], value: Any
    ) -> GuardrailFunctionOutput:
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    model = ScriptedModel([[get_text_message("done")]])
    dest = Agent(name="Dest", input_guardrails=[allow], model=model)
    # The unguarded intermediate agent can continue the chain, but cannot make its origin local.
    middle_model = ScriptedModel(
        [[get_handoff_tool_call(dest).model_copy(update={"id": "second", "call_id": "second"})]]
    )
    middle = Agent(name="Middle", handoffs=[dest], model=middle_model)
    source = Agent(
        name="Source",
        handoffs=[middle],
        model=ScriptedModel([[get_handoff_tool_call(middle).model_copy(update={"id": "first"})]]),
    )
    config = RunConfig(run_handoff_input_guardrails=True, tracing_disabled=True)
    with pytest.raises(UserError, match="full input history"):
        await _run(source, "route", streamed, run_config=config, **server)
    assert len(middle_model.calls) == 1
    assert not model.calls
    direct = Agent(
        name="Source", handoffs=[dest], model=ScriptedModel([[get_handoff_tool_call(dest)]])
    )
    assert (await _run(direct, "route", streamed, **server)).final_output == "done"


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize(
    "on_source,settings",
    [
        (False, ModelSettings(extra_args={"previous_response_id": "prior"})),
        (False, ModelSettings(extra_body={"conversation": {"id": "conv"}})),
        (False, ModelSettings(extra_args={"extra_body": {"previous_response_id": "prior"}})),
        (False, ModelSettings(extra_body={"input": "replacement"})),
        (
            False,
            ModelSettings(extra_body={"messages": [{"role": "user", "content": "replacement"}]}),
        ),
        (True, ModelSettings(extra_body={"previous_response_id": "prior"})),
        (True, ModelSettings(extra_args={"extra_body": {"conversation": "conv"}})),
    ],
)
async def test_request_override_cannot_attach_unchecked_history(
    streamed: bool, on_source: bool, settings: ModelSettings
) -> None:
    @input_guardrail
    async def allow(
        ctx: RunContextWrapper[Any], agent: Agent[Any], value: Any
    ) -> GuardrailFunctionOutput:
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    model = ScriptedModel([[get_text_message("done")]])
    dest = Agent(name="Dest", input_guardrails=[allow], model=model)
    source = Agent(
        name="Source", handoffs=[dest], model=ScriptedModel([[get_handoff_tool_call(dest)]])
    )
    if on_source:
        source.model_settings = settings
    config = RunConfig(
        run_handoff_input_guardrails=True,
        tracing_disabled=True,
        model_settings=None if on_source else settings,
    )
    with pytest.raises(UserError, match="full input history"):
        await _run(
            source, "route", streamed, run_config=config, auto_previous_response_id=on_source
        )
    assert not model.calls


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("variant", ["insert", "remove", "chain", "conflict", "identical"])
async def test_guard_checks_only_materialized_history(streamed: bool, variant: str) -> None:
    seen: list[Any] = []

    @input_guardrail
    async def allow(
        ctx: RunContextWrapper[Any], agent: Agent[Any], value: Any
    ) -> GuardrailFunctionOutput:
        seen.append(value)
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    def change(data: CallModelData[Any]) -> ModelInputData:
        if data.agent.name == "Dest":
            data.model_data.input = (
                [{"id": "server-item"}]
                if variant == "insert"
                else [{"role": "user", "content": "local"}]
            )
        return data.model_data

    model = ScriptedModel([[get_text_message("done")]])
    dest = Agent(name="Dest", input_guardrails=[allow], model=model)
    source = Agent(
        name="Source", handoffs=[dest], model=ScriptedModel([[get_handoff_tool_call(dest)]])
    )
    local = variant in ("insert", "remove")
    config = RunConfig(
        run_handoff_input_guardrails=True,
        tracing_disabled=True,
        call_model_input_filter=change if local else None,
        model_settings=ModelSettings(extra_body={"metadata": {"safe": "true"}}),
    )
    items: list[TResponseInputItem] = [{"type": "item_reference", "id": "server-item"}]
    if variant in ("conflict", "identical"):
        items = [
            {"type": "function_call", "call_id": "old", "name": "read", "arguments": "{}"},
            {
                "type": "function_call_output",
                "call_id": "old",
                "output": "stale" if variant == "conflict" else "latest",
            },
            {"type": "function_call_output", "call_id": "old", "output": "latest"},
        ]
    run = _run(source, items, streamed, run_config=config, auto_previous_response_id=not local)
    if variant in ("remove", "identical"):
        assert (await run).final_output == "done"
        assert len(seen) == 1
        if variant == "remove":
            assert seen[0] == model.calls[0].input == [{"role": "user", "content": "local"}]
    else:
        with pytest.raises(UserError, match="full input history"):
            await run
        assert not model.calls
        assert not seen


@pytest.mark.parametrize("cancellation", ["caller", "dependency", "hybrid"])
async def test_stream_distinguishes_cancelled_guard_from_caller_cancellation(
    cancellation: str,
) -> None:
    class HybridCancellation(asyncio.CancelledError, Exception):
        pass

    entered = asyncio.Event()
    dependency: asyncio.Future[GuardrailFunctionOutput] = asyncio.get_running_loop().create_future()

    @input_guardrail
    async def check(
        ctx: RunContextWrapper[Any], agent: Agent[Any], value: Any
    ) -> GuardrailFunctionOutput:
        entered.set()
        return await dependency

    model = ScriptedModel()
    dest = Agent(name="Dest", input_guardrails=[check], model=model)
    source = Agent(
        name="Source", handoffs=[dest], model=ScriptedModel([[get_handoff_tool_call(dest)]])
    )
    config = RunConfig(run_handoff_input_guardrails=True, tracing_disabled=True)
    stream = Runner.run_streamed(source, "route", run_config=config)
    await asyncio.wait_for(entered.wait(), timeout=5)
    if cancellation == "caller":
        stream.cancel()
        async for _ in stream.stream_events():
            pass
    else:
        if cancellation == "hybrid":
            dependency.set_exception(HybridCancellation())
        else:
            dependency.cancel()
        with pytest.raises(asyncio.CancelledError):
            async for _ in stream.stream_events():
                pass
    assert not model.calls
    with pytest.raises(UserError, match="cannot be resumed"):
        await Runner.run(source, stream.to_state(), run_config=config)


@pytest.mark.parametrize("streamed", [False, True])
async def test_no_handoff_keeps_normal_server_request(streamed: bool) -> None:
    model = ScriptedModel([[get_text_message("done")]])
    source = Agent(name="Source", model=model)
    config = RunConfig(run_handoff_input_guardrails=True, tracing_disabled=True)
    items: list[TResponseInputItem] = [
        {"type": "function_call", "call_id": "old", "name": "read", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "old", "output": "stale"},
        {"type": "function_call_output", "call_id": "old", "output": "latest"},
    ]
    result = await _run(source, items, streamed, conversation_id="conv", run_config=config)
    assert result.final_output == "done"
    assert [
        i["output"] for i in model.calls[0].input if i.get("type") == "function_call_output"
    ] == ["latest"]


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("restored", [False, True])
async def test_approval_resume_requires_original_opt_in(streamed: bool, restored: bool) -> None:
    events: list[str] = []

    @tool(needs_approval=True)
    def confirm() -> str:
        events.append("approved tool")
        return "approved"

    @input_guardrail
    async def check(
        ctx: RunContextWrapper[Any], agent: Agent[Any], value: Any
    ) -> GuardrailFunctionOutput:
        events.append("guard")
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    model = ScriptedModel([[get_text_message("done")]])
    dest = Agent(name="Dest", model=model, input_guardrails=[check])
    source = Agent(
        name="Source",
        tools=[confirm],
        handoffs=[dest],
        model=ScriptedModel(
            [
                [
                    get_function_tool_call("confirm", "{}", call_id="confirm"),
                    get_handoff_tool_call(dest),
                ]
            ]
        ),
    )
    config = RunConfig(run_handoff_input_guardrails=True, tracing_disabled=True)
    paused = await _run(source, "route", streamed, run_config=config)
    state = paused.to_state()
    state.approve(paused.interruptions[0])
    if restored:
        state = await RunState.from_string(source, state.to_string())
    snapshot = state.to_json()
    assert snapshot["requires_handoff_input_guardrails"] is True
    for kwargs in ({}, {"run_config": RunConfig(tracing_disabled=True)}):
        with pytest.raises(UserError, match="run_handoff_input_guardrails"):
            await _run(source, state, streamed, **kwargs)
        assert events == []
        assert not model.calls
        assert state.to_json() == snapshot
    result = await _run(
        source,
        state,
        streamed,
        run_config={"run_handoff_input_guardrails": True, "tracing_disabled": True},
    )
    assert result.final_output == "done"
    assert events == ["approved tool", "guard"]
    assert len(model.calls) == 1


@pytest.mark.parametrize("streamed", [False, True])
async def test_enabling_on_legacy_resume_protects_next_pause(streamed: bool) -> None:
    calls: list[str] = []

    @tool(needs_approval=True)
    def confirm(value: str) -> str:
        calls.append(value)
        return value

    agent = Agent(
        name="Source",
        tools=[confirm],
        model=ScriptedModel(
            [
                [get_function_tool_call("confirm", '{"value":"one"}', call_id="first")],
                [get_function_tool_call("confirm", '{"value":"two"}', call_id="second")],
                [get_text_message("done")],
            ]
        ),
    )
    paused = await _run(agent, "route", streamed)
    state = paused.to_state()
    state.approve(paused.interruptions[0])
    payload = state.to_json()
    assert "requires_handoff_input_guardrails" not in payload
    state = await RunState.from_json(agent, {**payload, "$schemaVersion": "1.22"})
    config = RunConfig(run_handoff_input_guardrails=True, tracing_disabled=True)
    again = await _run(agent, state, streamed, run_config=config)
    state = again.to_state()
    state.approve(again.interruptions[0])
    state = await RunState.from_json(agent, state.to_json())
    with pytest.raises(UserError, match="run_handoff_input_guardrails"):
        await _run(agent, state, streamed)
    assert calls == ["one"]
    result = await _run(agent, state, streamed, run_config=config)
    assert result.final_output == "done"
    assert calls == ["one", "two"]


async def test_protected_marker_requires_its_schema_before_restore() -> None:
    agent = Agent(name="Source", model=ScriptedModel([[get_text_message("done")]]))
    result = await Runner.run(
        agent,
        "route",
        run_config=RunConfig(run_handoff_input_guardrails=True, tracing_disabled=True),
    )
    assert result.final_output == "done"
    payload = result.to_state().to_json()
    assert payload["$schemaVersion"] == "1.26"
    assert payload["requires_handoff_input_guardrails"] is True
    legacy = await RunState.from_json(agent, {**payload, "$schemaVersion": "1.25"})
    assert legacy.to_json()["$schemaVersion"] == "1.26"
    for change in (
        {"$schemaVersion": "1.22"},
        {"requires_handoff_input_guardrails": 1},
        {"requires_handoff_input_guardrails": False},
    ):
        with pytest.raises(UserError, match="handoff input guardrail marker"):
            await RunState.from_json(agent, {**payload, **change})
