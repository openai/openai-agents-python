from __future__ import annotations

import asyncio
import dataclasses
import inspect
from typing import Any

import httpx
import pytest
from openai import APIConnectionError

from agents import (
    Agent,
    GuardrailFunctionOutput,
    InputGuardrailTripwireTriggered,
    ModelBehaviorError,
    ModelRetrySettings,
    ModelSettings,
    ModelTimeoutError,
    OutputGuardrailTripwireTriggered,
    RunConfig,
    RunHooks,
    Runner,
    SQLiteSession,
    UserError,
    input_guardrail,
    output_guardrail,
    retry_policies,
)
from agents.decorators import tool
from agents.result import RunResultStreaming
from agents.testing import ModelCall, ModelStep, ScriptedModel

from .test_responses import get_function_tool_call, get_text_message


async def consume(result: RunResultStreaming) -> None:
    async for _ in result.stream_events():
        pass


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["model", "blocking_input", "parallel_input", "output_guardrail"])
@pytest.mark.parametrize("error_type", [TimeoutError, ValueError])
async def test_stream_failure_stage_preserves_plain_error(stage: str, error_type: type[Exception]):
    error = error_type("synthetic callback failure")
    cause = RuntimeError("synthetic cause")
    error.__cause__ = cause

    @input_guardrail(run_in_parallel=stage == "parallel_input")
    async def check_input(*args: Any) -> GuardrailFunctionOutput:
        raise error

    @output_guardrail
    async def check_output(*args: Any) -> GuardrailFunctionOutput:
        raise error

    model = ScriptedModel(
        [ModelStep(error=error) if stage == "model" else ModelStep(output=[get_text_message("ok")])]
    )
    agent = Agent(
        name="test",
        model=model,
        input_guardrails=[check_input] if stage.endswith("input") else [],
        output_guardrails=[check_output] if stage == "output_guardrail" else [],
    )
    result = Runner.run_streamed(agent, "test", run_config=RunConfig(tracing_disabled=True))
    assert result.failure_stage is None
    with pytest.raises(error_type) as caught:
        await consume(result)
    assert caught.value is error
    assert caught.value.__cause__ is cause
    assert str(caught.value) == "synthetic callback failure"
    assert result.failure_stage == ("input_guardrail" if stage.endswith("input") else stage)
    if stage == "blocking_input":
        assert len(model.calls) == 0
    elif stage != "parallel_input":
        assert len(model.calls) == 1
    assert result._run_loop_failure is None


@pytest.mark.asyncio
@pytest.mark.parametrize("output", [False, True])
@pytest.mark.parametrize("parallel", [False, True])
async def test_stream_failure_stage_keeps_existing_tripwire_types(output: bool, parallel: bool):
    @input_guardrail(run_in_parallel=parallel)
    async def check_input(*args: Any) -> GuardrailFunctionOutput:
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    @output_guardrail
    async def check_output(*args: Any) -> GuardrailFunctionOutput:
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    result = Runner.run_streamed(
        Agent(
            name="test",
            model=ScriptedModel([ModelStep(output=[get_text_message("ok")])]),
            input_guardrails=[] if output else [check_input],
            output_guardrails=[check_output] if output else [],
        ),
        "test",
        run_config=RunConfig(tracing_disabled=True),
    )
    expected = OutputGuardrailTripwireTriggered if output else InputGuardrailTripwireTriggered
    with pytest.raises(expected):
        await consume(result)
    assert result.failure_stage == ("output_guardrail" if output else "input_guardrail")


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["model", "guardrail"])
@pytest.mark.parametrize("shared_error", [False, True])
async def test_stream_failure_stage_follows_competing_exception_selection(
    first: str, shared_error: bool
):
    model_started = asyncio.Event()
    model_finished = asyncio.Event()
    guardrail_started = asyncio.Event()
    guardrail_error = TimeoutError("guardrail")
    model_error = guardrail_error if shared_error else TimeoutError("model")

    # The responder controls cancellation and completion order at the model boundary.
    async def respond(call: ModelCall) -> Any:
        model_started.set()
        try:
            await guardrail_started.wait()
            if first == "guardrail":
                await asyncio.Event().wait()
            raise model_error
        except asyncio.CancelledError:
            raise model_error from None
        finally:
            model_finished.set()

    @input_guardrail
    async def check_input(*args: Any) -> GuardrailFunctionOutput:
        await model_started.wait()
        guardrail_started.set()
        if first == "model":
            await model_finished.wait()
        raise guardrail_error

    result = Runner.run_streamed(
        Agent(
            name="test",
            model=ScriptedModel([ModelStep.respond(respond)]),
            input_guardrails=[check_input],
        ),
        "test",
        run_config=RunConfig(tracing_disabled=True),
    )
    with pytest.raises(TimeoutError) as caught:
        await asyncio.wait_for(consume(result), 2)
    assert caught.value is guardrail_error
    assert result.failure_stage == "input_guardrail"
    assert model_finished.is_set()
    assert result.run_loop_task is not None and result.run_loop_task.done()
    assert result._input_guardrails_task is not None and result._input_guardrails_task.done()


@pytest.mark.asyncio
async def test_stream_failure_stage_does_not_keep_recovered_retry():
    error = APIConnectionError(
        message="synthetic", request=httpx.Request("POST", "https://example.com")
    )
    model = ScriptedModel([error, [get_text_message("ok")]])
    result = Runner.run_streamed(
        Agent(
            name="test",
            model=model,
            model_settings=ModelSettings(
                retry=ModelRetrySettings(
                    max_retries=1,
                    policy=retry_policies.network_error(),
                    backoff={"initial_delay": 0, "jitter": False},
                ),
            ),
        ),
        "test",
        run_config=RunConfig(tracing_disabled=True),
    )
    await consume(result)
    assert result.final_output == "ok"
    assert len(model.calls) == 2
    assert result.failure_stage is None


@pytest.mark.asyncio
async def test_stream_failure_stage_is_local_when_runs_share_an_exception():
    error = TimeoutError("shared")

    @input_guardrail(run_in_parallel=False)
    async def check_input(*args: Any) -> GuardrailFunctionOutput:
        raise error

    results = [
        Runner.run_streamed(
            Agent(name="model", model=ScriptedModel([ModelStep(error=error)])),
            "test",
            run_config=RunConfig(tracing_disabled=True),
        ),
        Runner.run_streamed(
            Agent(name="guardrail", model=ScriptedModel(), input_guardrails=[check_input]),
            "test",
            run_config=RunConfig(tracing_disabled=True),
        ),
    ]
    caught = await asyncio.gather(*(consume(result) for result in results), return_exceptions=True)
    assert caught == [error, error]
    assert [result.failure_stage for result in results] == ["model", "input_guardrail"]
    assert not hasattr(error, "failure_stage")


@pytest.mark.asyncio
async def test_nested_model_failure_belongs_to_outer_guardrail():
    error = TimeoutError("validator model")

    @input_guardrail(run_in_parallel=False)
    async def check_input(*args: Any) -> GuardrailFunctionOutput:
        await Runner.run(
            Agent(name="validator", model=ScriptedModel([ModelStep(error=error)])),
            "test",
            run_config=RunConfig(tracing_disabled=True),
        )
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    result = Runner.run_streamed(
        Agent(name="test", model=ScriptedModel(), input_guardrails=[check_input]),
        "test",
        run_config=RunConfig(tracing_disabled=True),
    )
    with pytest.raises(TimeoutError) as caught:
        await consume(result)
    assert caught.value is error
    assert result.failure_stage == "input_guardrail"


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["hook", "session"])
async def test_stream_failure_stage_leaves_other_failures_unknown(operation: str):
    error = TimeoutError("synthetic infrastructure")

    class Hooks(RunHooks):
        async def on_llm_start(self, *args: Any) -> None:
            raise error

    class Session(SQLiteSession):
        async def add_items(self, items: Any) -> None:
            raise error

    session = Session("failure-stage") if operation == "session" else None
    try:
        result = Runner.run_streamed(
            Agent(name="test", model=ScriptedModel([ModelStep(output=[get_text_message("ok")])])),
            "test",
            hooks=Hooks() if operation == "hook" else None,
            session=session,
            run_config=RunConfig(tracing_disabled=True),
        )
        with pytest.raises(TimeoutError) as caught:
            await consume(result)
        assert caught.value is error
        assert result.failure_stage is None
    finally:
        if session is not None:
            session.close()


@pytest.mark.asyncio
async def test_stream_failure_stage_is_none_after_immediate_cancel():
    started = asyncio.Event()
    settled = asyncio.Event()

    # The responder holds a live model call so cancellation exercises cleanup.
    async def respond(call: ModelCall) -> Any:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            settled.set()

    result = Runner.run_streamed(
        Agent(name="test", model=ScriptedModel([ModelStep.respond(respond)])),
        "test",
        run_config=RunConfig(tracing_disabled=True),
    )
    consumer = asyncio.create_task(consume(result))
    await asyncio.wait_for(started.wait(), 2)
    result.cancel()
    await asyncio.wait_for(consumer, 2)
    assert settled.is_set()
    assert result.failure_stage is None


@pytest.mark.asyncio
async def test_failure_stage_is_read_only_and_preserves_dataclass_shape():
    result = Runner.run_streamed(
        Agent(name="test", model=ScriptedModel([ModelStep(output=[get_text_message("ok")])])),
        "test",
        run_config=RunConfig(tracing_disabled=True),
    )
    await consume(result)
    assert result.failure_stage is None
    with pytest.raises(AttributeError):
        setattr(result, "failure_stage", "model")  # noqa: B010
    assert "failure_stage" not in inspect.signature(RunResultStreaming).parameters
    assert all("failure_stage" not in field.name for field in dataclasses.fields(result))
    assert "failure_stage" not in RunResultStreaming.__match_args__
    assert "failure_stage" not in result.to_state().to_json()


@pytest.mark.asyncio
async def test_session_error_replacing_output_guardrail_error_stays_unknown():
    guardrail_error = TimeoutError("guardrail")
    persistence_error = ValueError("save failed")

    @output_guardrail
    async def check_output(*args: Any) -> GuardrailFunctionOutput:
        raise guardrail_error

    class Session(SQLiteSession):
        async def add_items(self, items: Any) -> None:
            if any(item.get("role") == "assistant" for item in items):
                raise persistence_error
            await super().add_items(items)

    session = Session("failure-stage")
    try:
        result = Runner.run_streamed(
            Agent(
                name="test",
                model=ScriptedModel([ModelStep(output=[get_text_message("ok")])]),
                output_guardrails=[check_output],
            ),
            "test",
            session=session,
            run_config=RunConfig(tracing_disabled=True),
        )
        with pytest.raises(ValueError) as caught:
            await consume(result)
        assert caught.value is persistence_error
        assert result.failure_stage is None
        assert result._run_loop_failure is None
    finally:
        session.close()


@pytest.mark.asyncio
async def test_model_retry_policy_failure_stays_unknown():
    error = ValueError("policy failed")

    def policy(*args: Any) -> Any:
        raise error

    result = Runner.run_streamed(
        Agent(
            name="test",
            model=ScriptedModel([ModelStep(error=TimeoutError("model"))]),
            model_settings=ModelSettings(retry=ModelRetrySettings(max_retries=1, policy=policy)),
        ),
        "test",
        run_config=RunConfig(tracing_disabled=True),
    )
    with pytest.raises(ValueError) as caught:
        await consume(result)
    assert caught.value is error
    assert result.failure_stage is None


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["model", "hook"])
async def test_stream_failure_stage_uses_operation_for_a_reused_tripwire(operation: str):
    @input_guardrail(run_in_parallel=False)
    async def check_input(*args: Any) -> GuardrailFunctionOutput:
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    previous = Runner.run_streamed(
        Agent(name="guarded", model=ScriptedModel(), input_guardrails=[check_input]),
        "test",
        run_config=RunConfig(tracing_disabled=True),
    )
    with pytest.raises(InputGuardrailTripwireTriggered) as caught:
        await consume(previous)
    error = caught.value

    class Hooks(RunHooks):
        async def on_llm_end(self, *args: Any) -> None:
            raise error

    result = Runner.run_streamed(
        Agent(
            name="test",
            model=ScriptedModel(
                [
                    ModelStep(error=error)
                    if operation == "model"
                    else ModelStep(output=[get_text_message("ok")])
                ]
            ),
        ),
        "test",
        hooks=Hooks() if operation == "hook" else None,
        run_config=RunConfig(tracing_disabled=True),
    )
    with pytest.raises(InputGuardrailTripwireTriggered) as reused:
        await consume(result)
    assert reused.value is error
    assert result.failure_stage == ("model" if operation == "model" else None)


@pytest.mark.asyncio
@pytest.mark.parametrize("repeat", [False, True])
async def test_stream_cleanup_error_does_not_report_previous_model_failure(
    monkeypatch: pytest.MonkeyPatch,
    repeat: bool,
):
    model_error = TimeoutError("model")
    cleanup_error = ValueError("provider cleanup")

    # ScriptedModel cannot make the runner-owned provider's cleanup fail.
    async def cleanup(self: RunResultStreaming) -> None:
        raise cleanup_error

    result = Runner.run_streamed(
        Agent(name="test", model=ScriptedModel([ModelStep(error=model_error)])),
        "test",
        run_config=RunConfig(tracing_disabled=True),
    )
    if repeat:
        with pytest.raises(TimeoutError):
            await consume(result)
        assert result.failure_stage == "model"
    monkeypatch.setattr(RunResultStreaming, "_await_model_provider_cleanup", cleanup)
    with pytest.raises(ValueError) as caught:
        await consume(result)
    assert caught.value is cleanup_error
    assert result.run_loop_exception is model_error
    assert result.failure_stage is None


@pytest.mark.asyncio
async def test_sdk_model_deadline_keeps_its_exception_and_stage():
    settled = asyncio.Event()

    # A pending responder exercises the SDK deadline and provider cancellation.
    async def respond(call: ModelCall) -> Any:
        try:
            await asyncio.Event().wait()
        finally:
            settled.set()

    result = Runner.run_streamed(
        Agent(
            name="test",
            model=ScriptedModel([ModelStep.respond(respond)]),
            model_settings=ModelSettings(timeout=0.01),
        ),
        "test",
        run_config=RunConfig(tracing_disabled=True),
    )
    with pytest.raises(ModelTimeoutError) as caught:
        await consume(result)
    assert result.run_loop_exception is caught.value
    assert result.failure_stage == "model"
    assert settled.is_set()


@pytest.mark.asyncio
async def test_stream_tool_error_stays_unknown():
    error = ValueError("tool")

    @tool(failure_error_function=None)
    def fail() -> str:
        raise error

    result = Runner.run_streamed(
        Agent(
            name="test",
            model=ScriptedModel([ModelStep(output=[get_function_tool_call("fail", "{}")])]),
            tools=[fail],
        ),
        "test",
        run_config=RunConfig(tracing_disabled=True),
    )
    with pytest.raises(UserError) as caught:
        await consume(result)
    assert caught.value.__cause__ is error
    assert result.failure_stage is None


@pytest.mark.asyncio
async def test_premature_model_stream_end_has_model_failure_stage():
    model = ScriptedModel([ModelStep.stream([])])
    result = Runner.run_streamed(
        Agent(name="test", model=model),
        "test",
        run_config=RunConfig(tracing_disabled=True),
    )
    with pytest.raises(
        ModelBehaviorError, match="Model did not produce a final response"
    ) as caught:
        await consume(result)
    assert result.run_loop_exception is caught.value
    assert result.failure_stage == "model"
    assert result.final_output is None
    assert result.raw_responses == []
    assert len(model.calls) == 1
