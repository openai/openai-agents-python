"""Test assistant filtering at the public runner boundaries, before client delivery."""

import asyncio
from collections.abc import AsyncIterator

import pytest
from openai.types.responses import (
    ResponseCompletedEvent,
    ResponseOutputItemDoneEvent,
    ResponseOutputMessage,
    ResponseOutputRefusal,
    ResponseOutputText,
)
from openai.types.responses.response_output_text import Logprob
from openai.types.responses.response_usage import OutputTokensDetails

from agents import (
    Agent,
    GuardrailFunctionOutput,
    InputGuardrail,
    InputGuardrailTripwireTriggered,
    ItemHelpers,
    ModelBehaviorError,
    ModelRefusalError,
    ModelResponse,
    ModelRetrySettings,
    ModelSettings,
    ModelTracing,
    RunConfig,
    RunContextWrapper,
    RunHooks,
    Runner,
    RunResultStreaming,
    RunState,
    Usage,
    UserError,
)
from agents.decorators import output_guardrail, tool
from agents.plugins import Plugin, PluginError
from agents.testing import ModelCall, ModelStep, ScriptedModel, assistant_message, function_call

from .model_test_helpers import get_response_obj
from .test_error_logging_redaction import _assert_secret_absent_from_agents_traceback
from .utils.simple_session import SimpleListSession

_PRIVATE = "ticket-PRIVATE42"
_SAFE = "case [hidden]"


def _mask(text: str) -> str:
    return text.replace(_PRIVATE, "[hidden]")


def _split_message() -> ResponseOutputMessage:
    return ResponseOutputMessage(
        id="msg_1",
        role="assistant",
        type="message",
        status="completed",
        content=[
            ResponseOutputText(type="output_text", text="case ticket-", annotations=[]),
            ResponseOutputText(
                type="output_text",
                text="PRIVATE42",
                annotations=[],
                logprobs=[
                    Logprob(token="PRIVATE42", bytes=list(b"PRIVATE42"), logprob=0, top_logprobs=[])
                ],
            ),
        ],
    )


def _assert_private_parts_absent(value: object) -> None:
    # Checking only the full string misses independently exposed content parts.
    snapshot = repr(value)
    assert "ticket-" not in snapshot
    assert "PRIVATE42" not in snapshot


async def _assert_no_output(result: RunResultStreaming) -> None:
    async for event in result.stream_events():
        assert event.type == "agent_updated_stream_event"


@pytest.mark.parametrize("streamed", [False, True])
async def test_filter_precedes_hooks_guardrails_events_and_persistence(streamed: bool) -> None:
    hook_text: list[str | None] = []
    checked: list[str] = []

    class Hooks(RunHooks[None]):
        async def on_llm_end(
            self, context: RunContextWrapper[None], agent: Agent[None], response: ModelResponse
        ) -> None:
            _assert_private_parts_absent(response.output)
            hook_text.append(ItemHelpers.extract_text(response.output[0]))

    @output_guardrail
    async def check(
        context: RunContextWrapper[None], agent: Agent[None], output: str
    ) -> GuardrailFunctionOutput:
        checked.append(output)
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    usage = Usage(
        requests=1,
        output_tokens=2,
        output_tokens_details=OutputTokensDetails.model_validate(
            {"reasoning_tokens": 1, "extra_copy": _PRIVATE}
        ),
    )
    model = ScriptedModel([ModelStep(output=[_split_message()], usage=usage)])
    agent = Agent(name="support", model=model, output_guardrails=[check])
    config = RunConfig(
        plugins=[Plugin("mask", "1", filter_assistant_text=_mask)],
        trace_include_sensitive_data=True,
    )
    session = SimpleListSession()
    if streamed:
        result = Runner.run_streamed(agent, "hi", hooks=Hooks(), run_config=config, session=session)
        raw = []
        messages = []
        async for event in result.stream_events():
            if event.type == "raw_response_event":
                _assert_private_parts_absent(event.data.model_dump())
                raw.append(event.data)
            elif event.type == "run_item_stream_event":
                _assert_private_parts_absent(event.item.raw_item)
                messages.append(ItemHelpers.extract_text(event.item.raw_item))
        assert [e.type for e in raw] == ["response.output_text.delta", "response.completed"]
        assert raw[0].delta == raw[1].response.output_text == _SAFE
        assert messages == [_SAFE]
    else:
        result = await Runner.run(agent, "hi", hooks=Hooks(), run_config=config, session=session)

    assert _PRIVATE in repr(usage)
    _assert_private_parts_absent(result.context_wrapper.usage)
    _assert_private_parts_absent(result.raw_responses)
    assert hook_text == checked == [_SAFE]
    assert result.final_output == _SAFE
    for channel in (
        result.raw_responses,
        result.to_input_list(),
        result.to_state().to_json(),
        await session.get_items(),
    ):
        _assert_private_parts_absent(channel)
        assert _SAFE in repr(channel)
    assert model.calls[0].tracing == ModelTracing.ENABLED_WITHOUT_DATA
    assert config.trace_include_sensitive_data is True


def test_sync_filter_order_and_opt_out_on_the_same_agent() -> None:
    model = ScriptedModel([[_split_message()], [_split_message()]])
    agent = Agent(name="support", model=model)
    config = RunConfig(
        plugins=[
            Plugin("mask", "1", filter_assistant_text=_mask),
            Plugin("uppercase", "1", filter_assistant_text=str.upper),
        ],
        trace_include_sensitive_data=True,
    )
    assert Runner.run_sync(agent, "hi", run_config=config).final_output == _SAFE.upper()
    plain = RunConfig(trace_include_sensitive_data=True)
    assert Runner.run_sync(agent, "hi", run_config=plain).final_output == f"case {_PRIVATE}"
    assert model.calls[1].tracing == ModelTracing.ENABLED


@pytest.mark.parametrize("streamed", [False, True])
async def test_refusal_filtered_separately_from_text_before_it_is_raised(streamed: bool) -> None:
    message = _split_message()
    message.content.extend(
        [
            ResponseOutputRefusal(type="refusal", refusal="declined ticket-"),
            ResponseOutputRefusal(type="refusal", refusal="PRIVATE42"),
        ]
    )
    seen: list[str] = []

    def mask(text: str) -> str:
        seen.append(text)
        return _mask(text)

    agent = Agent(name="support", model=ScriptedModel([[message]]))
    config = RunConfig(plugins=[Plugin("mask", "1", filter_assistant_text=mask)])
    with pytest.raises(ModelRefusalError) as error:
        if streamed:
            result = Runner.run_streamed(agent, "hi", run_config=config)
            raw = []
            async for event in result.stream_events():
                if event.type == "raw_response_event":
                    _assert_private_parts_absent(event.data.model_dump())
                    raw.append(event.data)
                elif event.type == "run_item_stream_event":
                    _assert_private_parts_absent(event.item.raw_item)
        else:
            await Runner.run(agent, "hi", run_config=config)
    assert sorted(seen) == [f"case {_PRIVATE}", f"declined {_PRIVATE}"]
    assert error.value.refusal == "declined [hidden]"
    _assert_private_parts_absent(error.value)
    _assert_private_parts_absent(error.value.run_data)
    if streamed:
        assert [e.type for e in raw] == [
            "response.output_text.delta",
            "response.refusal.delta",
            "response.completed",
        ]
        assert raw[0].delta == _SAFE
        assert raw[1].delta == error.value.refusal


def _item_done() -> ResponseOutputItemDoneEvent:
    return ResponseOutputItemDoneEvent(
        type="response.output_item.done", output_index=0, sequence_number=0, item=_split_message()
    )


async def test_item_done_fallback_is_filtered_before_client_text_transforms() -> None:
    async def deliver(chunks: AsyncIterator[str]) -> AsyncIterator[str]:
        async for chunk in chunks:
            yield f"UI: {chunk}"

    completed = ResponseCompletedEvent(
        type="response.completed", sequence_number=1, response=get_response_obj([])
    )
    model = ScriptedModel([ModelStep.stream([_item_done(), completed])])
    config = RunConfig(
        plugins=[
            Plugin("ui", "1", transform_text=deliver),
            Plugin("mask", "1", filter_assistant_text=_mask),
        ]
    )
    result = Runner.run_streamed(Agent(name="support", model=model), "hi", run_config=config)
    assert [chunk async for chunk in result.stream_text()] == [f"UI: {_SAFE}"]
    assert result.final_output == _SAFE


@pytest.mark.parametrize("streamed", [False, True])
async def test_filter_exception_publishes_no_partial_response_or_original_text(
    streamed: bool,
) -> None:
    def block(text: str) -> str:
        if _PRIVATE in text:
            raise ValueError(f"Cannot filter {text}")
        return text

    model = ScriptedModel([[assistant_message("draft"), _split_message()]])
    config = RunConfig(plugins=[Plugin("policy", "1", filter_assistant_text=block)])
    session = SimpleListSession()
    agent = Agent(name="support", model=model)
    with pytest.raises(PluginError, match="policy@1") as error:
        if streamed:
            result = Runner.run_streamed(agent, "hi", run_config=config, session=session)
            await _assert_no_output(result)
        else:
            await Runner.run(agent, "hi", run_config=config, session=session)
    if streamed:
        assert not result.raw_responses and not result.new_items
    assert error.value.__cause__ is error.value.__context__ is None
    _assert_private_parts_absent(error.value)
    _assert_private_parts_absent(error.value.run_data)
    _assert_secret_absent_from_agents_traceback(error.value, "PRIVATE42")
    assert all(item.get("role") != "assistant" for item in await session.get_items())


async def test_empty_filter_result_cannot_turn_a_refusal_into_an_answer() -> None:
    message = _split_message()
    message.content.append(ResponseOutputRefusal(type="refusal", refusal="declined"))
    agent = Agent(name="support", model=ScriptedModel([[message]]))
    plugin = Plugin("drop", "1", filter_assistant_text=lambda text: text.replace("declined", ""))
    with pytest.raises(PluginError, match="drop@1"):
        await Runner.run(agent, "hi", run_config=RunConfig(plugins=[plugin]))


@pytest.mark.parametrize("cancel", [False, True], ids=["missing-completion", "cancelled"])
async def test_unfinished_turn_discards_buffered_output(cancel: bool) -> None:
    pending = asyncio.Event()
    release = asyncio.Event()
    closed = asyncio.Event()

    async def provider(_: ModelCall) -> AsyncIterator[ResponseOutputItemDoneEvent]:
        try:
            yield _item_done()
            pending.set()
            if cancel:
                await release.wait()
        finally:
            closed.set()

    model = ScriptedModel([ModelStep.stream(provider)])
    config = RunConfig(plugins=[Plugin("mask", "1", filter_assistant_text=_mask)])
    result = Runner.run_streamed(Agent(name="support", model=model), "hi", run_config=config)
    try:
        if cancel:
            await asyncio.wait_for(pending.wait(), timeout=5)
            result.cancel()
            await asyncio.wait_for(_assert_no_output(result), timeout=5)
        else:
            with pytest.raises(ModelBehaviorError, match="response.completed"):
                await _assert_no_output(result)
        assert closed.is_set()
        assert not result.raw_responses and not result.new_items
    finally:
        release.set()


async def test_provider_failure_after_completion_does_not_publish_buffered_output() -> None:
    async def broken(_: ModelCall) -> AsyncIterator[ResponseCompletedEvent]:
        yield ResponseCompletedEvent(
            type="response.completed",
            sequence_number=0,
            response=get_response_obj([_split_message()]),
        )
        raise RuntimeError(f"Could not finish {_PRIVATE}")

    model = ScriptedModel([ModelStep.stream(broken)])
    agent = Agent(name="support", model=model)
    config = RunConfig(plugins=[Plugin("mask", "1", filter_assistant_text=_mask)])
    result = Runner.run_streamed(agent, "hi", run_config=config)
    with pytest.raises(ModelBehaviorError) as error:
        async for event in result.stream_events():
            assert event.type == "agent_updated_stream_event"
    assert result.failure_stage == "model"
    assert not result.raw_responses and not result.new_items
    _assert_private_parts_absent(error.value)
    assert error.value.__cause__ is error.value.__context__ is None
    _assert_secret_absent_from_agents_traceback(error.value, "PRIVATE42")


async def _reject(*args: object) -> GuardrailFunctionOutput:
    return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)


@pytest.mark.parametrize("veto", [False, True], ids=["immediate", "input-guardrail"])
async def test_stopped_stream_cannot_dispatch_a_late_filter(veto: bool) -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    calls: list[str] = []

    async def guard(*args: object) -> GuardrailFunctionOutput:
        await started.wait()
        return await _reject()

    async def provider(
        _: ModelCall,
    ) -> AsyncIterator[ResponseOutputItemDoneEvent | ResponseCompletedEvent]:
        yield _item_done()
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            pass  # A provider can absorb cancellation and still finish.
        yield ResponseCompletedEvent(
            type="response.completed", sequence_number=1, response=get_response_obj([])
        )

    def block(text: str) -> str:
        calls.append(text)
        raise ValueError

    agent = Agent(
        name="test",
        model=ScriptedModel([ModelStep.stream(provider)]),
        input_guardrails=[InputGuardrail(guardrail_function=guard)] if veto else [],
    )
    config = RunConfig(plugins=[Plugin("mask", "1", filter_assistant_text=block)])
    result = Runner.run_streamed(agent, "hi", run_config=config)
    reader = asyncio.create_task(_assert_no_output(result))

    async def wait_until_ready() -> None:
        await started.wait()
        while veto and not result.input_guardrail_results:
            await asyncio.sleep(0)

    try:
        await asyncio.wait_for(wait_until_ready(), 5)
        if veto:
            release.set()
            with pytest.raises(InputGuardrailTripwireTriggered) as error:
                await asyncio.wait_for(reader, 5)
            _assert_secret_absent_from_agents_traceback(error.value, "PRIVATE42")
            assert result.failure_stage == "input_guardrail"
        else:
            result.cancel()
            await asyncio.wait_for(reader, 5)
        assert calls == []
        assert result.final_output is None
    finally:
        release.set()


async def test_provider_tripwire_does_not_bypass_filtered_stream_boundary() -> None:
    inner = Agent(
        name="nested",
        model=ScriptedModel(),
        input_guardrails=[InputGuardrail(guardrail_function=_reject, run_in_parallel=False)],
    )

    async def provider(_: ModelCall) -> AsyncIterator[ResponseOutputItemDoneEvent]:
        yield _item_done()
        await Runner.run(inner, "nested")

    model = ScriptedModel([ModelStep.stream(provider)])
    config = RunConfig(plugins=[Plugin("mask", "1", filter_assistant_text=_mask)])
    result = Runner.run_streamed(Agent(name="test", model=model), "hi", run_config=config)
    with pytest.raises(ModelBehaviorError) as error:
        await _assert_no_output(result)
    assert result.failure_stage == "model"
    _assert_secret_absent_from_agents_traceback(error.value, "PRIVATE42")


async def test_retry_callback_error_does_not_become_a_model_failure() -> None:
    def policy(*args: object) -> bool:
        raise ValueError("policy failed")

    agent = Agent(
        name="test",
        model=ScriptedModel([ModelStep.raise_error(TimeoutError(_PRIVATE))]),
        model_settings=ModelSettings(retry=ModelRetrySettings(max_retries=1, policy=policy)),
    )
    config = RunConfig(plugins=[Plugin("mask", "1", filter_assistant_text=_mask)])
    result = Runner.run_streamed(agent, "hi", run_config=config)
    with pytest.raises(ValueError, match="retry policy") as error:
        await _assert_no_output(result)
    assert result.failure_stage is None
    assert error.value.__context__ is None


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("additional_input", [True, False])
async def test_filter_rejection_cannot_replay_accepted_input(
    streamed: bool, additional_input: bool
) -> None:
    @tool
    async def lookup() -> str:
        return "done"

    model = ScriptedModel(
        [
            [function_call("lookup", {}, call_id="call_1")],
            ModelStep(output=[assistant_message(_PRIVATE)], response_id="resp_2"),
        ]
    )
    agent = Agent(name="test", model=model, tools=[lookup])
    config = RunConfig(plugins=[Plugin("block", "1", filter_assistant_text=lambda text: "")])
    first = Runner.run_streamed(agent, "hi", conversation_id="conv_1", run_config=config)
    async for event in first.stream_events():
        if event.type == "run_item_stream_event" and event.name == "tool_output":
            first.cancel(mode="after_turn")
    state = first.to_state()
    if additional_input:
        state.add_input("new question")
    snapshots = [state]
    with pytest.raises(PluginError):
        if streamed:
            failed = Runner.run_streamed(agent, state, run_config=config)
            try:
                await _assert_no_output(failed)
            finally:
                snapshots.append(failed.to_state())
        else:
            await Runner.run(agent, state, run_config=config)
    assert ("new question" in repr(model.calls[-1].input)) == additional_input
    assert "function_call_output" in repr(model.calls[-1].input)
    for snapshot in snapshots:
        assert not snapshot.pending_input
        assert _PRIVATE not in snapshot.to_string()
        restored = await RunState.from_json(agent, snapshot.to_json())
        with pytest.raises(UserError, match="cannot be resumed"):
            await Runner.run(agent, restored, run_config=config)
    assert len(model.calls) == 2


@pytest.mark.parametrize("streamed", [False, True])
async def test_eager_retry_policy_cannot_observe_original_exception(streamed: bool) -> None:
    factory = getattr(asyncio, "eager_task_factory", None)
    if factory is None:
        pytest.skip("Requires Python 3.12+")
    observed: list[BaseException | None] = []

    def policy(*args: object) -> bool:
        try:
            raise LookupError("app error")
        except LookupError as error:
            observed.append(error.__context__)
        return False

    agent = Agent(
        name="test",
        model=ScriptedModel([TimeoutError(_PRIVATE)]),
        model_settings=ModelSettings(retry=ModelRetrySettings(max_retries=1, policy=policy)),
    )
    config = RunConfig(plugins=[Plugin("mask", "1", filter_assistant_text=_mask)])
    loop = asyncio.get_running_loop()
    previous = loop.get_task_factory()
    loop.set_task_factory(factory)
    try:
        with pytest.raises(ModelBehaviorError):
            if streamed:
                await _assert_no_output(Runner.run_streamed(agent, "hi", run_config=config))
            else:
                await Runner.run(agent, "hi", run_config=config)
    finally:
        loop.set_task_factory(previous)
    assert observed == [None]


async def test_retry_policy_cannot_run_after_guardrail_rejection() -> None:
    ready = asyncio.Event()
    policy_calls: list[bool] = []

    async def guard(*args: object) -> GuardrailFunctionOutput:
        await ready.wait()
        return await _reject()

    async def fail(call: ModelCall) -> ModelStep:
        ready.set()
        while not result.input_guardrail_results:
            await asyncio.sleep(0)
        raise TimeoutError("transient")

    def policy(*args: object) -> bool:
        policy_calls.append(True)
        raise RuntimeError("unreachable")

    model = ScriptedModel([ModelStep.respond(fail)])
    agent = Agent(
        name="test",
        model=model,
        input_guardrails=[InputGuardrail(guardrail_function=guard)],
        model_settings=ModelSettings(retry=ModelRetrySettings(max_retries=1, policy=policy)),
    )
    config = RunConfig(plugins=[Plugin("mask", "1", filter_assistant_text=_mask)])
    result = Runner.run_streamed(agent, "hi", run_config=config)
    with pytest.raises(InputGuardrailTripwireTriggered):
        await asyncio.wait_for(_assert_no_output(result), 5)
    assert result.failure_stage == "input_guardrail"
    assert not policy_calls
    assert len(model.calls) == 1
