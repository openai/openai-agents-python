from functools import partial

import pytest

from agents import (
    Agent,
    InputGuardrail,
    OutputGuardrail,
    Runner,
    ToolGuardrailFunctionOutput,
    ToolInputGuardrail,
    ToolOutputGuardrail,
)
from agents.decorators import tool
from agents.guardrail import input_guardrail, output_guardrail
from agents.testing import ScriptedModel, assistant_message, function_call
from agents.tool_guardrails import tool_input_guardrail, tool_output_guardrail


class Check:
    def __call__(self, *args):
        return ToolGuardrailFunctionOutput.allow(output_info="checked")


@pytest.mark.parametrize(
    "constructor",
    [
        InputGuardrail,
        OutputGuardrail,
        ToolInputGuardrail,
        ToolOutputGuardrail,
        input_guardrail,
        output_guardrail,
        tool_input_guardrail,
        tool_output_guardrail,
    ],
)
@pytest.mark.parametrize(
    "callback,expected",
    [(Check(), "Check"), (partial(lambda *args: None, "PRIVATE_BOUND_VALUE"), "<lambda>")],
)
def test_default_name_and_explicit_override(constructor, callback, expected):
    assert constructor(callback).get_name() == expected
    assert constructor(callback, name="").get_name() == expected
    assert constructor(callback, name="explicit").get_name() == "explicit"


@pytest.mark.parametrize(
    "guardrail_class,decorator",
    [
        (InputGuardrail, input_guardrail),
        (OutputGuardrail, output_guardrail),
        (ToolInputGuardrail, tool_input_guardrail),
        (ToolOutputGuardrail, tool_output_guardrail),
    ],
)
def test_callable_metadata_and_decorator_snapshot(guardrail_class, decorator):
    callback = partial(Check())
    callback.__name__ = "assigned"  # type: ignore[attr-defined]
    direct = guardrail_class(callback)
    decorated = decorator()(callback)
    callback.__name__ = "changed"  # type: ignore[attr-defined]
    assert direct.get_name() == "changed"
    assert decorated.get_name() == "assigned"
    callback.__name__ = ""  # type: ignore[attr-defined]
    assert direct.get_name() == ""
    assert decorator(callback).get_name() == ""


@pytest.mark.asyncio
async def test_unnamed_tool_guardrails_serialize_successful_results():
    @tool
    def probe() -> str:
        return "tool result"

    probe.tool_input_guardrails = [ToolInputGuardrail(Check())]
    probe.tool_output_guardrails = [ToolOutputGuardrail(partial(Check(), "PRIVATE_BOUND_VALUE"))]
    agent = Agent(
        name="test",
        tools=[probe],
        model=ScriptedModel(
            [[function_call("probe", {}, call_id="call_probe")], [assistant_message("done")]]
        ),
    )
    result = await Runner.run(agent, "input")
    assert result.final_output == "done"
    state = result.to_state().to_json()
    assert state["tool_input_guardrail_results"][0]["guardrail"]["name"] == "Check"
    assert state["tool_output_guardrail_results"][0]["guardrail"]["name"] == "Check"
    assert result.tool_input_guardrail_results[0].output.output_info == "checked"
    assert result.tool_output_guardrail_results[0].output.output_info == "checked"
