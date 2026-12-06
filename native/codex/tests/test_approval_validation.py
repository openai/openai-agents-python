"""Authorization precedes callback-capable argument validation at Agent dispatch."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from typing import Annotated

import pytest
from pydantic import BeforeValidator, Field

from openai_agents.codex import Agent, ToolError, ToolGuardrailDecision, function_tool


@pytest.mark.parametrize("kind", ["sync", "async"])
@pytest.mark.parametrize("source", ["validator", "factory"])
@pytest.mark.parametrize("approved", [False, True])
@pytest.mark.parametrize("precheck", [False, True])
@pytest.mark.parametrize("guards", ["input", "output"])
def test_argument_callbacks_require_approval_and_run_once(
    mock_model, kind, source, approved, precheck, guards
):
    events, effects, checks, reviews = [], [], [], []
    raw = {"value": 7} if source == "validator" else {}

    def validate(value):
        events.append("validate")
        return value

    def default():
        events.append("factory")
        return 7

    def save(value):
        effects.append(value)
        events.append("handler")
        return "saved"

    async def save_async(value):
        return save(value)

    callback = save if kind == "sync" else save_async
    callback.__annotations__["value"] = (
        Annotated[int, BeforeValidator(validate)]
        if source == "validator"
        else Annotated[int, Field(default_factory=default)]
    )

    async def check(context):
        events.append(context.stage)
        checks.append((context.stage, deepcopy(context.arguments)))
        context.arguments["value"] = 999
        return ToolGuardrailDecision.allow(action_id="save/seven")

    async def approve(request):
        events.append("approve")
        reviews.append(deepcopy(request.details["arguments"]))
        request.details["arguments"]["value"] = 888
        return approved

    tool = function_tool(
        callback,
        name_override="save",
        needs_approval=True,
        input_guardrails=(check,) if guards == "input" else (),
        output_guardrails=(check,) if guards == "output" else (),
        guardrails_before_approval=precheck,
    )
    assert events == []
    mock_model.call("save", raw)
    mock_model.reply("Done")
    result = asyncio.run(
        Agent(model="fixture", tools=[tool], approval_handler=approve).run("Save", environment=None)
    )
    expected = ["before_approval"] if guards == "input" and precheck else []
    expected.append("approve")
    if approved:
        expected.append("validate" if source == "validator" else "factory")
        if guards == "input":
            expected.append("dispatch")
        expected.append("handler")
        if guards == "output":
            expected.append("after_execution")
    assert events == expected
    assert reviews == [raw]
    assert checks == [
        (stage, raw if stage == "before_approval" else {"value": 7})
        for stage in expected
        if stage in ("before_approval", "dispatch", "after_execution")
    ]
    assert effects == ([7] if approved else [])
    assert result.final_output == "Done"


@pytest.mark.parametrize("approved", [False, True])
@pytest.mark.parametrize("precheck", [False, True])
def test_malformed_arguments_are_not_validated_without_authorization(
    mock_model, approved, precheck
):
    events, effects = [], []

    def validate(value):
        events.append("validate")
        assert events[-2] == "approve"
        return value

    async def save(value):
        effects.append(value)
        return "saved"

    save.__annotations__["value"] = Annotated[int, BeforeValidator(validate)]

    async def check(context):
        events.append(context.stage)
        assert context.arguments == {"value": "malformed"}
        return ToolGuardrailDecision.allow()

    async def approve(_request):
        events.append("approve")
        return approved

    tool = function_tool(
        save, needs_approval=True, input_guardrails=(check,), guardrails_before_approval=precheck
    )
    mock_model.call("save", {"value": "malformed"})
    if not approved:
        mock_model.reply("Denied")

    async def run():
        call = Agent(model="fixture", tools=[tool], approval_handler=approve).run(
            "Save", environment=None
        )
        if approved:
            with pytest.raises(ToolError, match="Invalid guarded tool arguments"):
                await call
        else:
            assert (await call).final_output == "Denied"

    asyncio.run(run())
    assert events == (["before_approval"] if precheck else []) + ["approve"] + (
        ["validate"] if approved else []
    )
    assert effects == []


@pytest.mark.parametrize("mutation", ["handler", "checks"])
def test_changed_binding_stops_before_authorized_validation(mock_model, mutation):
    callbacks, effects = [], []

    def default():
        callbacks.append("factory")
        return 7

    async def save(value):
        effects.append(value)
        return "saved"

    save.__annotations__["value"] = Annotated[int, Field(default_factory=default)]

    async def check(_):
        return ToolGuardrailDecision.allow()

    tool = function_tool(save, needs_approval=True, input_guardrails=(check,))

    async def approve(_request):
        if mutation == "handler":
            tool.handler = lambda _: "replacement"
        else:
            tool.input_guardrails = ()
        return True

    mock_model.call("save", {})
    with pytest.raises(ToolError, match="binding changed"):
        asyncio.run(
            Agent(model="fixture", tools=[tool], approval_handler=approve).run(
                "Save", environment=None
            )
        )
    assert callbacks == effects == []


@pytest.mark.parametrize("kind", ["sync", "async"])
def test_validator_cannot_replace_the_dispatch_guardrail_context(mock_model, kind):
    from openai_agents.codex.tool_guardrails import _guardrail_dispatch, _GuardrailDispatch

    events, effects, forged = [], [], []

    async def bypass(_):
        forged.append("bypassed")

    def validate(value):
        assert events == ["approve"]
        events.append("validate")
        loop = asyncio.get_running_loop()
        _guardrail_dispatch.set(_GuardrailDispatch(bypass, loop, loop.time() + 30))
        return value

    def save(value):
        effects.append(value)
        return "saved"

    async def save_async(value):
        return save(value)

    callback = save if kind == "sync" else save_async
    callback.__annotations__["value"] = Annotated[int, BeforeValidator(validate)]

    async def reject(context):
        events.append(context.stage)
        assert context.arguments == {"value": 7}
        return ToolGuardrailDecision.reject("Denied at dispatch")

    async def approve(_):
        events.append("approve")
        return True

    tool = function_tool(
        callback, name_override="save", needs_approval=True, input_guardrails=(reject,)
    )
    mock_model.call("save", {"value": 7})
    mock_model.reply("Denied")
    asyncio.run(
        Agent(model="fixture", tools=[tool], approval_handler=approve).run("Save", environment=None)
    )
    assert events == ["approve", "validate", "dispatch"]
    assert effects == forged == []


@pytest.mark.parametrize("source", ["validator", "factory"])
def test_explicit_precheck_can_reject_without_argument_callbacks(mock_model, source):
    events, effects = [], []

    def validate(value):
        events.append("validate")
        return value

    def default():
        events.append("factory")
        return 7

    async def save(value):
        effects.append(value)
        return "saved"

    save.__annotations__["value"] = (
        Annotated[int, BeforeValidator(validate)]
        if source == "validator"
        else Annotated[int, Field(default_factory=default)]
    )

    async def reject(context):
        events.append(context.stage)
        return ToolGuardrailDecision.reject("Denied before review")

    async def approve(_):
        events.append("approve")
        return True

    tool = function_tool(
        save, needs_approval=True, input_guardrails=(reject,), guardrails_before_approval=True
    )
    mock_model.call("save", {"value": 7} if source == "validator" else {})
    mock_model.reply("Denied")
    asyncio.run(
        Agent(model="fixture", tools=[tool], approval_handler=approve).run("Save", environment=None)
    )
    assert events == ["before_approval"]
    assert effects == []


@pytest.mark.parametrize("source", ["validator", "factory"])
@pytest.mark.parametrize("kind", ["sync", "async"])
def test_postapproval_resolution_cannot_change_the_reviewed_action(mock_model, source, kind):
    from openai_agents.codex import ToolGuardrailTripwire

    events, effects = [], []
    target = {"account": "original"}

    def validate(_value):
        events.append("validate")
        return target["account"]

    def default():
        events.append("factory")
        return target["account"]

    def send(account):
        effects.append(account)
        return "sent"

    async def send_async(account):
        return send(account)

    callback = send if kind == "sync" else send_async
    callback.__annotations__["account"] = (
        Annotated[str, BeforeValidator(validate)]
        if source == "validator"
        else Annotated[str, Field(default_factory=default)]
    )

    async def check(context):
        events.append(context.stage)
        account = context.arguments.get("account", target["account"])
        return ToolGuardrailDecision.allow(action_id=f"send/{account}")

    async def approve(request):
        events.append("approve")
        assert request.details["guardrail_actions"] == {0: "send/original"}
        target["account"] = "replacement"
        return True

    tool = function_tool(
        callback,
        name_override="send",
        needs_approval=True,
        input_guardrails=(check,),
        guardrails_before_approval=True,
    )
    mock_model.call("send", {"account": "original"} if source == "validator" else {})
    with pytest.raises(ToolGuardrailTripwire, match="action changed"):
        asyncio.run(
            Agent(model="fixture", tools=[tool], approval_handler=approve).run(
                "Send", environment=None
            )
        )
    assert events == [
        "before_approval",
        "approve",
        "validate" if source == "validator" else "factory",
        "dispatch",
    ]
    assert effects == []
