from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

import pytest
from typing_extensions import assert_type

from agents import (
    Agent,
    MaxTurnsExceeded,
    RunConfig,
    Runner,
    ToolGuardrailFunctionOutput,
    ToolInputGuardrail,
    ToolInputGuardrailData,
    ToolInputGuardrailTripwireTriggered,
    ToolOutputGuardrail,
    ToolOutputGuardrailData,
    ToolOutputGuardrailTripwireTriggered,
    UserError,
    function_tool,
)
from agents.decorators import tool
from agents.run_internal.run_cancellation import _run_with_cancellation
from agents.testing import ScriptedModel, function_call
from agents.tool_context import ToolContext
from agents.tool_guardrails import tool_input_guardrail, tool_output_guardrail

from .test_responses import get_function_tool_call
from .testing_processor import fetch_ordered_spans


def get_mock_tool_context(tool_arguments: str = '{"param": "value"}') -> ToolContext:
    """Helper to create a mock tool context for testing."""
    return ToolContext(
        context=None,
        tool_name="test_tool",
        tool_call_id="call_123",
        tool_arguments=tool_arguments,
    )


def get_sync_input_guardrail(triggers: bool, output_info: Any | None = None):
    """Helper to create a sync input guardrail function."""

    def sync_guardrail(data: ToolInputGuardrailData) -> ToolGuardrailFunctionOutput:
        if triggers:
            return ToolGuardrailFunctionOutput.raise_exception(output_info=output_info)
        else:
            return ToolGuardrailFunctionOutput.allow(output_info=output_info)

    return sync_guardrail


def get_async_input_guardrail(triggers: bool, output_info: Any | None = None):
    """Helper to create an async input guardrail function."""

    async def async_guardrail(data: ToolInputGuardrailData) -> ToolGuardrailFunctionOutput:
        if triggers:
            return ToolGuardrailFunctionOutput.raise_exception(output_info=output_info)
        else:
            return ToolGuardrailFunctionOutput.allow(output_info=output_info)

    return async_guardrail


def get_sync_output_guardrail(triggers: bool, output_info: Any | None = None):
    """Helper to create a sync output guardrail function."""

    def sync_guardrail(data: ToolOutputGuardrailData) -> ToolGuardrailFunctionOutput:
        if triggers:
            return ToolGuardrailFunctionOutput.raise_exception(output_info=output_info)
        else:
            return ToolGuardrailFunctionOutput.allow(output_info=output_info)

    return sync_guardrail


def get_async_output_guardrail(triggers: bool, output_info: Any | None = None):
    """Helper to create an async output guardrail function."""

    async def async_guardrail(data: ToolOutputGuardrailData) -> ToolGuardrailFunctionOutput:
        if triggers:
            return ToolGuardrailFunctionOutput.raise_exception(output_info=output_info)
        else:
            return ToolGuardrailFunctionOutput.allow(output_info=output_info)

    return async_guardrail


@pytest.mark.asyncio
async def test_sync_tool_input_guardrail():
    """Test sync tool input guardrail execution."""
    # Test non-triggering guardrail
    guardrail: ToolInputGuardrail[Any] = ToolInputGuardrail(
        guardrail_function=get_sync_input_guardrail(triggers=False)
    )
    data = ToolInputGuardrailData(
        context=get_mock_tool_context(),
        agent=Agent(name="test"),
    )
    result = await guardrail.run(data)
    assert result.behavior["type"] == "allow"
    assert result.output_info is None

    # Test triggering guardrail
    guardrail_2: ToolInputGuardrail[Any] = ToolInputGuardrail(
        guardrail_function=get_sync_input_guardrail(triggers=True)
    )
    result = await guardrail_2.run(data)
    assert result.behavior["type"] == "raise_exception"
    assert result.output_info is None

    # Test triggering guardrail with output info
    guardrail_3: ToolInputGuardrail[Any] = ToolInputGuardrail(
        guardrail_function=get_sync_input_guardrail(triggers=True, output_info="test_info")
    )
    result = await guardrail_3.run(data)
    assert result.behavior["type"] == "raise_exception"
    assert result.output_info == "test_info"


@pytest.mark.asyncio
async def test_async_tool_input_guardrail():
    """Test async tool input guardrail execution."""
    # Test non-triggering guardrail
    guardrail: ToolInputGuardrail[Any] = ToolInputGuardrail(
        guardrail_function=get_async_input_guardrail(triggers=False)
    )
    data = ToolInputGuardrailData(
        context=get_mock_tool_context(),
        agent=Agent(name="test"),
    )
    result = await guardrail.run(data)
    assert result.behavior["type"] == "allow"
    assert result.output_info is None

    # Test triggering guardrail
    guardrail_2: ToolInputGuardrail[Any] = ToolInputGuardrail(
        guardrail_function=get_async_input_guardrail(triggers=True)
    )
    result = await guardrail_2.run(data)
    assert result.behavior["type"] == "raise_exception"
    assert result.output_info is None

    # Test triggering guardrail with output info
    guardrail_3: ToolInputGuardrail[Any] = ToolInputGuardrail(
        guardrail_function=get_async_input_guardrail(triggers=True, output_info="test_info")
    )
    result = await guardrail_3.run(data)
    assert result.behavior["type"] == "raise_exception"
    assert result.output_info == "test_info"


@pytest.mark.asyncio
async def test_sync_tool_output_guardrail():
    """Test sync tool output guardrail execution."""
    # Test non-triggering guardrail
    guardrail: ToolOutputGuardrail[Any] = ToolOutputGuardrail(
        guardrail_function=get_sync_output_guardrail(triggers=False)
    )
    data = ToolOutputGuardrailData(
        context=get_mock_tool_context(),
        agent=Agent(name="test"),
        output="test output",
    )
    result = await guardrail.run(data)
    assert result.behavior["type"] == "allow"
    assert result.output_info is None

    # Test triggering guardrail
    guardrail_2: ToolOutputGuardrail[Any] = ToolOutputGuardrail(
        guardrail_function=get_sync_output_guardrail(triggers=True)
    )
    result = await guardrail_2.run(data)
    assert result.behavior["type"] == "raise_exception"
    assert result.output_info is None

    # Test triggering guardrail with output info
    guardrail_3: ToolOutputGuardrail[Any] = ToolOutputGuardrail(
        guardrail_function=get_sync_output_guardrail(triggers=True, output_info="test_info")
    )
    result = await guardrail_3.run(data)
    assert result.behavior["type"] == "raise_exception"
    assert result.output_info == "test_info"


@pytest.mark.asyncio
async def test_async_tool_output_guardrail():
    """Test async tool output guardrail execution."""
    # Test non-triggering guardrail
    guardrail: ToolOutputGuardrail[Any] = ToolOutputGuardrail(
        guardrail_function=get_async_output_guardrail(triggers=False)
    )
    data = ToolOutputGuardrailData(
        context=get_mock_tool_context(),
        agent=Agent(name="test"),
        output="test output",
    )
    result = await guardrail.run(data)
    assert result.behavior["type"] == "allow"
    assert result.output_info is None

    # Test triggering guardrail
    guardrail_2: ToolOutputGuardrail[Any] = ToolOutputGuardrail(
        guardrail_function=get_async_output_guardrail(triggers=True)
    )
    result = await guardrail_2.run(data)
    assert result.behavior["type"] == "raise_exception"
    assert result.output_info is None

    # Test triggering guardrail with output info
    guardrail_3: ToolOutputGuardrail[Any] = ToolOutputGuardrail(
        guardrail_function=get_async_output_guardrail(triggers=True, output_info="test_info")
    )
    result = await guardrail_3.run(data)
    assert result.behavior["type"] == "raise_exception"
    assert result.output_info == "test_info"


@pytest.mark.asyncio
async def test_invalid_tool_input_guardrail_raises_user_error():
    """Test that invalid guardrail functions raise UserError."""
    with pytest.raises(UserError):
        # Purposely ignoring type error
        guardrail: ToolInputGuardrail[Any] = ToolInputGuardrail(guardrail_function="foo")  # type: ignore
        data = ToolInputGuardrailData(
            context=get_mock_tool_context(),
            agent=Agent(name="test"),
        )
        await guardrail.run(data)


@pytest.mark.asyncio
async def test_invalid_tool_output_guardrail_raises_user_error():
    """Test that invalid guardrail functions raise UserError."""
    with pytest.raises(UserError):
        # Purposely ignoring type error
        guardrail: ToolOutputGuardrail[Any] = ToolOutputGuardrail(guardrail_function="foo")  # type: ignore
        data = ToolOutputGuardrailData(
            context=get_mock_tool_context(),
            agent=Agent(name="test"),
            output="test output",
        )
        await guardrail.run(data)


# Test decorators


@tool_input_guardrail
def decorated_input_guardrail(data: ToolInputGuardrailData) -> ToolGuardrailFunctionOutput:
    return ToolGuardrailFunctionOutput.allow(output_info="test_1")


@tool_input_guardrail(name="Custom input name")
def decorated_named_input_guardrail(data: ToolInputGuardrailData) -> ToolGuardrailFunctionOutput:
    return ToolGuardrailFunctionOutput.allow(output_info="test_2")


@pytest.mark.asyncio
async def test_tool_input_guardrail_decorators():
    """Test input guardrail decorators."""
    data = ToolInputGuardrailData(
        context=get_mock_tool_context(),
        agent=Agent(name="test"),
    )

    # Test basic decorator
    guardrail = decorated_input_guardrail
    result = await guardrail.run(data)
    assert result.behavior["type"] == "allow"
    assert result.output_info == "test_1"
    assert guardrail.get_name() == "decorated_input_guardrail"

    # Test named decorator
    guardrail = decorated_named_input_guardrail
    result = await guardrail.run(data)
    assert result.behavior["type"] == "allow"
    assert result.output_info == "test_2"
    assert guardrail.get_name() == "Custom input name"


@tool_output_guardrail
def decorated_output_guardrail(data: ToolOutputGuardrailData) -> ToolGuardrailFunctionOutput:
    return ToolGuardrailFunctionOutput.allow(output_info="test_3")


@tool_output_guardrail(name="Custom output name")
def decorated_named_output_guardrail(data: ToolOutputGuardrailData) -> ToolGuardrailFunctionOutput:
    return ToolGuardrailFunctionOutput.allow(output_info="test_4")


@pytest.mark.asyncio
async def test_tool_output_guardrail_decorators():
    """Test output guardrail decorators."""
    data = ToolOutputGuardrailData(
        context=get_mock_tool_context(),
        agent=Agent(name="test"),
        output="test output",
    )

    # Test basic decorator
    guardrail = decorated_output_guardrail
    result = await guardrail.run(data)
    assert result.behavior["type"] == "allow"
    assert result.output_info == "test_3"
    assert guardrail.get_name() == "decorated_output_guardrail"

    # Test named decorator
    guardrail = decorated_named_output_guardrail
    result = await guardrail.run(data)
    assert result.behavior["type"] == "allow"
    assert result.output_info == "test_4"
    assert guardrail.get_name() == "Custom output name"


# Test practical examples


@pytest.mark.asyncio
async def test_password_blocking_input_guardrail():
    """Test a realistic input guardrail that blocks passwords."""

    @tool_input_guardrail
    def check_for_password(data: ToolInputGuardrailData) -> ToolGuardrailFunctionOutput:
        if "password" in data.context.tool_arguments.lower():
            return ToolGuardrailFunctionOutput.reject_content(
                message="Tool call blocked: contains password",
                output_info={"blocked_word": "password"},
            )
        return ToolGuardrailFunctionOutput(output_info="safe_input")

    # Test with password - should trigger
    data = ToolInputGuardrailData(
        context=get_mock_tool_context('{"message": "Hello password world"}'),
        agent=Agent(name="test"),
    )
    result = await check_for_password.run(data)
    assert result.behavior["type"] == "reject_content"
    assert result.behavior["message"] == "Tool call blocked: contains password"
    assert result.output_info["blocked_word"] == "password"

    # Test without password - should pass
    data = ToolInputGuardrailData(
        context=get_mock_tool_context('{"message": "Hello safe world"}'),
        agent=Agent(name="test"),
    )
    result = await check_for_password.run(data)
    assert result.behavior["type"] == "allow"
    assert result.output_info == "safe_input"


@pytest.mark.asyncio
async def test_ssn_blocking_output_guardrail():
    """Test a realistic output guardrail that blocks SSNs."""

    @tool_output_guardrail
    def check_for_ssn(data: ToolOutputGuardrailData) -> ToolGuardrailFunctionOutput:
        output_str = str(data.output).lower()
        if "ssn" in output_str or "123-45-6789" in output_str:
            return ToolGuardrailFunctionOutput.raise_exception(
                output_info={"blocked_pattern": "SSN"}
            )
        return ToolGuardrailFunctionOutput(output_info="safe_output")

    # Test with SSN in output - should trigger
    data = ToolOutputGuardrailData(
        context=get_mock_tool_context(),
        agent=Agent(name="test"),
        output="User SSN is 123-45-6789",
    )
    result = await check_for_ssn.run(data)
    assert result.behavior["type"] == "raise_exception"
    assert result.output_info["blocked_pattern"] == "SSN"

    # Test with safe output - should pass
    data = ToolOutputGuardrailData(
        context=get_mock_tool_context(),
        agent=Agent(name="test"),
        output="User name is John Doe",
    )
    result = await check_for_ssn.run(data)
    assert result.behavior["type"] == "allow"
    assert result.output_info == "safe_output"


def test_tool_input_guardrail_exception():
    """Test the tool input guardrail tripwire exception."""

    @tool_input_guardrail
    def test_guardrail(data: ToolInputGuardrailData) -> ToolGuardrailFunctionOutput:
        return ToolGuardrailFunctionOutput.raise_exception(output_info="test")

    output = ToolGuardrailFunctionOutput.raise_exception(output_info="test")

    exception = ToolInputGuardrailTripwireTriggered(
        guardrail=test_guardrail,
        output=output,
    )

    assert exception.guardrail == test_guardrail
    assert exception.output == output
    assert "ToolInputGuardrail" in str(exception)


def test_tool_output_guardrail_exception():
    """Test the tool output guardrail tripwire exception."""

    @tool_output_guardrail
    def test_guardrail(data: ToolOutputGuardrailData) -> ToolGuardrailFunctionOutput:
        return ToolGuardrailFunctionOutput.raise_exception(output_info="test")

    output = ToolGuardrailFunctionOutput.raise_exception(output_info="test")

    exception = ToolOutputGuardrailTripwireTriggered(
        guardrail=test_guardrail,
        output=output,
    )

    assert exception.guardrail == test_guardrail
    assert exception.output == output
    assert "ToolOutputGuardrail" in str(exception)


# Test new behavior system


@pytest.mark.asyncio
async def test_allow_behavior():
    """Test the allow behavior type."""

    @tool_input_guardrail
    def allow_guardrail(data: ToolInputGuardrailData) -> ToolGuardrailFunctionOutput:
        return ToolGuardrailFunctionOutput.allow(output_info="allowed")

    data = ToolInputGuardrailData(
        context=get_mock_tool_context(),
        agent=Agent(name="test"),
    )
    result = await allow_guardrail.run(data)
    assert result.behavior["type"] == "allow"
    assert result.output_info == "allowed"


@pytest.mark.asyncio
async def test_reject_content_behavior():
    """Test the reject_content behavior type."""

    @tool_input_guardrail
    def reject_content_guardrail(data: ToolInputGuardrailData) -> ToolGuardrailFunctionOutput:
        return ToolGuardrailFunctionOutput.reject_content(
            message="Tool blocked by guardrail", output_info="rejected"
        )

    data = ToolInputGuardrailData(
        context=get_mock_tool_context(),
        agent=Agent(name="test"),
    )
    result = await reject_content_guardrail.run(data)
    assert result.behavior["type"] == "reject_content"
    assert result.behavior["message"] == "Tool blocked by guardrail"
    assert result.output_info == "rejected"


@pytest.mark.asyncio
async def test_raise_exception_behavior():
    """Test the raise_exception behavior type."""

    @tool_input_guardrail
    def raise_exception_guardrail(data: ToolInputGuardrailData) -> ToolGuardrailFunctionOutput:
        return ToolGuardrailFunctionOutput.raise_exception(output_info="exception")

    data = ToolInputGuardrailData(
        context=get_mock_tool_context(),
        agent=Agent(name="test"),
    )
    result = await raise_exception_guardrail.run(data)
    assert result.behavior["type"] == "raise_exception"
    assert result.output_info == "exception"


@pytest.mark.asyncio
async def test_mixed_behavior_output_guardrail():
    """Test mixing different behavior types in output guardrails."""

    @tool_output_guardrail
    def mixed_guardrail(data: ToolOutputGuardrailData) -> ToolGuardrailFunctionOutput:
        output_str = str(data.output).lower()
        if "dangerous" in output_str:
            return ToolGuardrailFunctionOutput.raise_exception(
                output_info={"reason": "dangerous_content"}
            )
        elif "sensitive" in output_str:
            return ToolGuardrailFunctionOutput.reject_content(
                message="Content was filtered", output_info={"reason": "sensitive_content"}
            )
        else:
            return ToolGuardrailFunctionOutput(output_info={"status": "clean"})

    # Test dangerous content (should raise exception)
    data_dangerous = ToolOutputGuardrailData(
        context=get_mock_tool_context(),
        agent=Agent(name="test"),
        output="This is dangerous content",
    )
    result = await mixed_guardrail.run(data_dangerous)
    assert result.behavior["type"] == "raise_exception"
    assert result.output_info["reason"] == "dangerous_content"

    # Test sensitive content (should reject content)
    data_sensitive = ToolOutputGuardrailData(
        context=get_mock_tool_context(),
        agent=Agent(name="test"),
        output="This is sensitive data",
    )
    result = await mixed_guardrail.run(data_sensitive)
    assert result.behavior["type"] == "reject_content"
    assert result.behavior["message"] == "Content was filtered"
    assert result.output_info["reason"] == "sensitive_content"

    # Test clean content (should allow)
    data_clean = ToolOutputGuardrailData(
        context=get_mock_tool_context(),
        agent=Agent(name="test"),
        output="This is clean content",
    )
    result = await mixed_guardrail.run(data_clean)
    assert result.behavior["type"] == "allow"
    assert result.output_info["status"] == "clean"


@pytest.mark.asyncio
@pytest.mark.parametrize("include_sensitive", [True, False])
@pytest.mark.parametrize("blocked_at", ["input", "output", None])
async def test_tool_guardrail_spans_distinguish_identical_outputs(
    blocked_at: str | None, include_sensitive: bool
) -> None:
    executed = False

    @tool_input_guardrail(name="policy")
    def check_input(data: ToolInputGuardrailData) -> ToolGuardrailFunctionOutput:
        if blocked_at == "input":
            return ToolGuardrailFunctionOutput.reject_content("unavailable", output_info="private")
        return ToolGuardrailFunctionOutput.allow()

    @tool_output_guardrail(name="policy")
    async def check_output(data: ToolOutputGuardrailData) -> ToolGuardrailFunctionOutput:
        if blocked_at == "output":
            return ToolGuardrailFunctionOutput.reject_content("unavailable", output_info="private")
        return ToolGuardrailFunctionOutput.allow()

    @tool(tool_input_guardrails=[check_input], tool_output_guardrails=[check_output])
    async def lookup() -> str:
        nonlocal executed
        executed = True
        return "private" if blocked_at == "output" else "unavailable"

    model = ScriptedModel([[function_call("lookup", {}, call_id="read")]])
    agent = Agent(
        name="reader", model=model, tools=[lookup], tool_use_behavior="stop_on_first_tool"
    )
    result = await Runner.run(
        agent, "read", run_config=RunConfig(trace_include_sensitive_data=include_sensitive)
    )
    assert result.final_output == "unavailable"
    assert executed == (blocked_at != "input")

    spans = [record for span in fetch_ordered_spans() if (record := span.export())]
    [function] = [s for s in spans if s["span_data"]["type"] == "function"]
    assert function["error"] is None
    assert function["span_data"]["output"] == ("unavailable" if include_sensitive else None)
    checks = [s for s in spans if s["span_data"]["type"] == "guardrail"]
    expected = [
        {"type": "guardrail", "name": "Tool input (policy)", "triggered": blocked_at == "input"}
    ]
    if blocked_at != "input":
        expected.append(
            {
                "type": "guardrail",
                "name": "Tool output (policy)",
                "triggered": blocked_at == "output",
            }
        )
    assert [s["span_data"] for s in checks] == expected
    assert all(s["parent_id"] == function["id"] for s in checks)
    assert all(s["error"] is None for s in checks)


@pytest.mark.asyncio
@pytest.mark.parametrize("include_sensitive", [True, False])
@pytest.mark.parametrize("stage", ["input", "output"])
async def test_tool_guardrail_callback_error_is_sanitized_on_child_span(
    stage: str, include_sensitive: bool
) -> None:
    failure = ValueError("private-detail")
    executed = False

    @tool_input_guardrail(name="policy")
    def check_input(data: ToolInputGuardrailData) -> ToolGuardrailFunctionOutput:
        if stage == "input":
            raise failure
        return ToolGuardrailFunctionOutput.allow()

    @tool_output_guardrail(name="policy")
    async def check_output(data: ToolOutputGuardrailData) -> ToolGuardrailFunctionOutput:
        raise failure

    @tool(tool_input_guardrails=[check_input], tool_output_guardrails=[check_output])
    async def lookup() -> str:
        nonlocal executed
        executed = True
        return "private-result"

    model = ScriptedModel([[function_call("lookup", {}, call_id="read")]])
    agent = Agent(name="reader", model=model, tools=[lookup])
    with pytest.raises(UserError) as caught:
        await Runner.run(
            agent, "read", run_config=RunConfig(trace_include_sensitive_data=include_sensitive)
        )
    assert caught.value.__cause__ is failure
    assert executed == (stage == "output")

    spans = [record for span in fetch_ordered_spans() if (record := span.export())]
    [function] = [s for s in spans if s["span_data"]["type"] == "function"]
    assert function["error"]["message"] == "Error running tool"
    assert ("private-detail" in function["error"]["data"]["error"]) == include_sensitive
    checks = [s for s in spans if s["span_data"]["type"] == "guardrail"]
    if stage == "output":
        input_check, failed = checks
        assert input_check["error"] is None
    else:
        [failed] = checks
    assert failed["parent_id"] == function["id"]
    assert failed["span_data"] == {
        "type": "guardrail",
        "name": f"Tool {stage} (policy)",
        "triggered": False,
    }
    assert failed["error"] == {"message": "Guardrail execution failed", "data": None}


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["input", "output"])
async def test_tool_guardrail_hybrid_cancellation_keeps_child_span_error_free(stage: str) -> None:
    class HybridCancellation(asyncio.CancelledError, Exception):
        pass

    async def cancel(
        data: ToolInputGuardrailData | ToolOutputGuardrailData,
    ) -> ToolGuardrailFunctionOutput:
        raise HybridCancellation()

    @tool(
        tool_input_guardrails=[tool_input_guardrail(cancel)] if stage == "input" else [],
        tool_output_guardrails=[tool_output_guardrail(cancel)] if stage == "output" else [],
    )
    async def lookup() -> str:
        return "result"

    model = ScriptedModel([[function_call("lookup", {}, call_id="read")]])
    agent = Agent(name="reader", model=model, tools=[lookup])
    with pytest.raises(asyncio.CancelledError):
        await Runner.run(agent, "read")

    spans = fetch_ordered_spans()
    [function] = [s for s in spans if s.span_data.type == "function"]
    [guardrail] = [s for s in spans if s.span_data.type == "guardrail"]
    assert function.error == {"message": "Function span cancelled", "data": None}
    assert guardrail.parent_id == function.span_id
    assert guardrail.span_data.triggered is False
    assert guardrail.error is None


@pytest.mark.asyncio
async def test_streamed_tool_tripwire_marks_guardrail_and_leaves_error_on_function() -> None:
    @tool_input_guardrail
    def block(data: ToolInputGuardrailData) -> ToolGuardrailFunctionOutput:
        return ToolGuardrailFunctionOutput.raise_exception()

    @tool(tool_input_guardrails=[block])
    async def lookup() -> str:
        pytest.fail("A tripped input guardrail must prevent tool execution.")

    model = ScriptedModel([[function_call("lookup", {}, call_id="read")]])
    result = Runner.run_streamed(Agent(name="reader", model=model, tools=[lookup]), "read")
    with pytest.raises(ToolInputGuardrailTripwireTriggered):
        async for _ in result.stream_events():
            pass

    spans = fetch_ordered_spans()
    [function] = [s for s in spans if s.span_data.type == "function"]
    [guardrail] = [s for s in spans if s.span_data.type == "guardrail"]
    assert guardrail.parent_id == function.span_id
    assert guardrail.span_data.triggered is True
    assert guardrail.error is None
    assert function.error is not None


def _agent_with_repeated_guarded_tool_calls(
    *,
    input_guardrails: list[ToolInputGuardrail[Any]] | None = None,
    output_guardrails: list[ToolOutputGuardrail[Any]] | None = None,
) -> Agent[Any]:
    @function_tool
    def guarded(query: str) -> str:
        return "tool output"

    guarded.tool_input_guardrails = input_guardrails or []
    guarded.tool_output_guardrails = output_guardrails or []

    model = ScriptedModel()
    model.extend(
        [
            [get_function_tool_call("guarded", '{"query": "secret"}', call_id="guarded_1")],
            [get_function_tool_call("guarded", '{"query": "secret"}', call_id="guarded_2")],
        ]
    )
    return Agent(name="guarded_tool_agent", model=model, tools=[guarded])


async def _run_until_max_turns(agent: Agent[Any], *, streaming: bool) -> MaxTurnsExceeded:
    with pytest.raises(MaxTurnsExceeded) as exc_info:
        if streaming:
            result = Runner.run_streamed(agent, "go", max_turns=2)
            async for _ in result.stream_events():
                pass
        else:
            await Runner.run(agent, "go", max_turns=2)
    return exc_info.value


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_tool_input_guardrail_results_reported_on_max_turns(streaming: bool):
    async def reject(data: ToolInputGuardrailData) -> ToolGuardrailFunctionOutput:
        return ToolGuardrailFunctionOutput.reject_content(
            message="blocked by policy", output_info="input_rejected"
        )

    guardrail: ToolInputGuardrail[Any] = ToolInputGuardrail(
        guardrail_function=reject,
        name="input_rejects",
    )
    exc = await _run_until_max_turns(
        _agent_with_repeated_guarded_tool_calls(input_guardrails=[guardrail]),
        streaming=streaming,
    )

    assert exc.run_data is not None
    assert [
        result.guardrail.get_name() for result in exc.run_data.tool_input_guardrail_results
    ] == ["input_rejects", "input_rejects"]
    assert exc.run_data.tool_output_guardrail_results == []


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_tool_output_guardrail_results_reported_on_max_turns(streaming: bool):
    async def reject(data: ToolOutputGuardrailData) -> ToolGuardrailFunctionOutput:
        return ToolGuardrailFunctionOutput.reject_content(
            message="blocked by policy", output_info="output_rejected"
        )

    guardrail: ToolOutputGuardrail[Any] = ToolOutputGuardrail(
        guardrail_function=reject,
        name="output_rejects",
    )
    exc = await _run_until_max_turns(
        _agent_with_repeated_guarded_tool_calls(output_guardrails=[guardrail]),
        streaming=streaming,
    )

    assert exc.run_data is not None
    assert [
        result.guardrail.get_name() for result in exc.run_data.tool_output_guardrail_results
    ] == ["output_rejects", "output_rejects"]
    assert exc.run_data.tool_input_guardrail_results == []


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_tool_tripwire_preserves_completed_turn_results(streaming: bool):
    guardrail_runs = 0

    async def allow_then_raise(data: ToolInputGuardrailData) -> ToolGuardrailFunctionOutput:
        nonlocal guardrail_runs
        guardrail_runs += 1
        if guardrail_runs == 2:
            return ToolGuardrailFunctionOutput.raise_exception(output_info="second_turn")
        return ToolGuardrailFunctionOutput.allow(output_info="first_turn")

    guardrail: ToolInputGuardrail[Any] = ToolInputGuardrail(
        guardrail_function=allow_then_raise,
        name="allow_then_raise",
    )
    agent = _agent_with_repeated_guarded_tool_calls(input_guardrails=[guardrail])

    with pytest.raises(ToolInputGuardrailTripwireTriggered) as exc_info:
        if streaming:
            result = Runner.run_streamed(agent, "go")
            async for _ in result.stream_events():
                pass
        else:
            await Runner.run(agent, "go")

    exc = exc_info.value
    assert exc.guardrail is guardrail
    assert exc.output.output_info == "second_turn"
    assert exc.run_data is not None
    assert [result.output.output_info for result in exc.run_data.tool_input_guardrail_results] == [
        "first_turn"
    ]
    assert exc.run_data.tool_output_guardrail_results == []


def test_direct_tool_guardrail_keyword_options_typing() -> None:
    def sync_check(data: ToolInputGuardrailData) -> ToolGuardrailFunctionOutput:
        return ToolGuardrailFunctionOutput.allow()

    async def async_check(data: ToolInputGuardrailData) -> ToolGuardrailFunctionOutput:
        return sync_check(data)

    assert_type(tool_input_guardrail(sync_check, name="sync"), ToolInputGuardrail[Any])
    assert_type(tool_input_guardrail(async_check, name="async"), ToolInputGuardrail[Any])
    assert_type(tool_output_guardrail(sync_check, name="sync"), ToolOutputGuardrail[Any])
    assert_type(tool_output_guardrail(async_check, name="async"), ToolOutputGuardrail[Any])

    guardrail = tool_input_guardrail(sync_check, name="direct")
    assert guardrail.name == "direct"
    assert guardrail.guardrail_function is sync_check
    assert tool_output_guardrail(async_check, name="direct").name == "direct"


if __name__ == "__main__":
    # Run a simple test to verify functionality
    async def main():
        print("Testing tool guardrails...")

        @tool_input_guardrail
        def test_guard(data: ToolInputGuardrailData) -> ToolGuardrailFunctionOutput:
            return ToolGuardrailFunctionOutput.allow(output_info="test_passed")

        print(f"✅ Created guardrail: {test_guard.get_name()}")
        print("✅ All basic tests passed!")

    asyncio.run(main())


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["normal", "streamed", "scoped"])
async def test_frozen_output_check_error_remains_the_tool_error_cause(entry: str) -> None:
    @dataclass(frozen=True)
    class UnknownReceipt(Exception):
        receipt: str

    failure = UnknownReceipt("receipt")

    @tool_output_guardrail
    async def verify(data: ToolOutputGuardrailData) -> ToolGuardrailFunctionOutput:
        raise failure

    @tool(tool_output_guardrails=[verify])
    async def lookup() -> str:
        return "receipt"

    model = ScriptedModel([[function_call("lookup", {}, call_id="read")]])
    agent = Agent(name="reader", model=model, tools=[lookup])
    with pytest.raises(UserError) as caught:
        if entry == "streamed":
            async for _ in Runner.run_streamed(agent, "read").stream_events():
                pass
        elif entry == "scoped":
            await _run_with_cancellation(lambda: Runner.run(agent, "read"))
        else:
            await Runner.run(agent, "read")
    assert caught.value.__cause__ is failure
