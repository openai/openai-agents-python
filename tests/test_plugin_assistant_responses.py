"""Exercise assistant filtering at model, retry, usage and persistence boundaries."""

import json
from contextlib import closing, nullcontext
from dataclasses import dataclass
from typing import Any

import httpx2
import pytest
from openai import AsyncOpenAI
from openai.types.responses.response_usage import InputTokensDetails, OutputTokensDetails

from agents import (
    Agent,
    ModelBehaviorError,
    ModelResponse,
    ModelRetrySettings,
    ModelSettings,
    OpenAIChatCompletionsModel,
    OpenAIResponsesModel,
    RetryDecision,
    RetryPolicyContext,
    RunConfig,
    RunContextWrapper,
    RunHooks,
    Runner,
    RunResult,
    RunResultStreaming,
    SQLiteSession,
    Usage,
)
from agents.decorators import tool
from agents.memory import OpenAIResponsesCompactionSession
from agents.plugins import Plugin
from agents.testing import ModelCall, ModelStep, ScriptedModel, assistant_message, function_call
from agents.usage import RequestUsage
from tests.model_test_helpers import get_response_obj
from tests.test_error_logging_redaction import _agents_traceback_frame_locals
from tests.testing_processor import fetch_ordered_spans

pytestmark = pytest.mark.allow_call_model_methods
_PRIVATE = "SYNTHETIC-99"
_MASK = Plugin("mask", "1", filter_assistant_text=lambda text: text.replace(_PRIVATE, "SAFE"))


def _response() -> dict[str, Any]:
    message = assistant_message(_PRIVATE, item_id="msg_1")
    payload = get_response_obj([message], response_id="resp_1").model_dump(exclude_none=True)
    payload["status"] = "completed"
    return payload


def _client(
    payload: dict[str, Any],
    compactions: list[dict[str, Any]] | None = None,
    *,
    sent: list[dict[str, Any]] | None = None,
) -> AsyncOpenAI:
    # Use the real adapter to exercise HTTP parsing, span capture and compaction requests.
    def send(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        if sent is not None:
            sent.append(body)
        if "error" in payload:
            return httpx2.Response(
                503, json=payload, headers={"retry-after": "1", "x-should-retry": "true"}
            )
        if request.url.path.endswith("/compact"):
            assert compactions is not None
            compactions.append(body)
            # The provider retains the original message on its stored response chain.
            kept = payload["output"] if body.get("previous_response_id") else body["input"]
            item = {"id": "cmp_item", "type": "compaction", "encrypted_content": "synthetic"}
            return httpx2.Response(
                200,
                json={
                    "id": "cmp_1",
                    "object": "response.compaction",
                    "created_at": 2,
                    "output": [item, *kept],
                },
            )
        if body.get("stream"):
            event = {"type": "response.completed", "sequence_number": 0, "response": payload}
            return httpx2.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=f"event: response.completed\ndata: {json.dumps(event)}\n\n",
            )
        return httpx2.Response(200, json=payload)

    return AsyncOpenAI(
        api_key="synthetic",
        max_retries=0,
        base_url="https://example.invalid/v1",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(send)),
    )


async def _run(agent: Agent[Any], streamed: bool, **kwargs: Any) -> RunResult | RunResultStreaming:
    if not streamed:
        return await Runner.run(agent, "hi", **kwargs)
    result = Runner.run_streamed(agent, "hi", **kwargs)
    async for _ in result.stream_events():
        pass
    return result


@pytest.mark.parametrize("streamed", [False, True])
async def test_auto_compaction_cannot_restore_the_provider_message(streamed: bool) -> None:
    compactions: list[dict[str, Any]] = []
    async with _client(_response(), compactions) as client:
        agent = Agent(
            name="test",
            model=OpenAIResponsesModel("unit", client),
            model_settings=ModelSettings(store=True),
        )
        config = RunConfig(plugins=[_MASK])
        with closing(SQLiteSession("test")) as db:
            session = OpenAIResponsesCompactionSession(
                "test", db, client=client, should_trigger_compaction=lambda ctx: True
            )
            result = await _run(agent, streamed, session=session, run_config=config)
            saved = await db.get_items()
    assert result.final_output == "SAFE"
    assert _PRIVATE not in repr((saved, compactions))
    assert "SAFE" in repr(saved)
    assert all(not body.get("previous_response_id") for body in compactions)


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("preserve", [None, True], ids=["default", "preserve-raw-usage"])
async def test_filtered_usage_keeps_counts_without_nested_provider_copies(
    streamed: bool, preserve: bool | None
) -> None:
    payload = _response()
    retention = {"ttl_12h_tokens": 6, "ttl_30m_tokens": 3}
    payload["usage"] = {
        "input_tokens": 20,
        "output_tokens": 5,
        "total_tokens": 25,
        "input_tokens_details": {
            "cached_tokens": 3,
            "cache_write_tokens": 9,
            "cache_write_tokens_details": {**retention, "other_copy": _PRIVATE},
        },
        "output_tokens_details": {"reasoning_tokens": 2, "other_copy": _PRIVATE},
    }
    config = RunConfig(plugins=[_MASK], trace_include_sensitive_data=True)
    channels: dict[str, Any] = {}
    async with _client(payload) as client:
        agent = Agent(
            name="test",
            model=OpenAIResponsesModel("unit", client),
            model_settings=ModelSettings(preserve_raw_usage=preserve),
        )
        if streamed:
            result = Runner.run_streamed(agent, "hi", run_config=config)
            completed = [
                e.data.response
                async for e in result.stream_events()
                if e.type == "raw_response_event" and e.data.type == "response.completed"
            ]
            assert len(completed) == 1
            assert completed[0].usage is not None and completed[0].usage.total_tokens == 25
            channels["completion"] = completed[0].model_dump()
        else:
            result = await Runner.run(agent, "hi", run_config=config)

    assert result.final_output == "SAFE"
    usage = result.context_wrapper.usage
    assert usage.requests == 1
    assert (usage.input_tokens, usage.output_tokens, usage.total_tokens) == (20, 5, 25)
    assert usage.input_tokens_details.cached_tokens == 3
    assert usage.output_tokens_details.reasoning_tokens == 2
    assert [entry.total_tokens for entry in usage.request_usage_entries] == [25]
    spans = [s.export() for s in fetch_ordered_spans() if s.span_data.type == "response"]
    assert spans
    channels.update(
        spans=spans,
        usage=usage,
        response=result.raw_responses[0],
        raw_usage=result.raw_responses[0].raw_usage,
        state=result.to_state().to_json(),
    )
    assert [name for name, data in channels.items() if _PRIVATE in repr(data)] == []
    if "cache_write_tokens_details" in InputTokensDetails.model_fields:
        for counts in (result.raw_responses[0].usage, usage.request_usage_entries[0]):
            details = counts.input_tokens_details.model_dump()
            assert details["cache_write_tokens"] == 9
            assert details["cache_write_tokens_details"] == retention
        saved = channels["state"]["context"]["usage"]["request_usage_entries"][0]
        assert saved["input_tokens_details"]["cache_write_tokens_details"] == retention


async def test_incomplete_response_hides_partial_text_from_retry_and_caller() -> None:
    payload = _response()
    payload["status"] = payload["output"][0]["status"] = "incomplete"
    payload["incomplete_details"] = {"reason": "max_output_tokens"}
    exposed: list[bool] = []

    def policy(ctx: RetryPolicyContext) -> bool:
        # Snapshot immediately, before the runner can detach the traceback on rethrow.
        exposed.append(_PRIVATE in repr(_agents_traceback_frame_locals(ctx.error)))
        return False

    async with _client(payload) as client:
        agent = Agent(
            name="test",
            model=OpenAIResponsesModel("unit", client),
            model_settings=ModelSettings(retry=ModelRetrySettings(max_retries=1, policy=policy)),
        )
        with pytest.raises(ModelBehaviorError) as error:
            await Runner.run(agent, "hi", run_config=RunConfig(plugins=[_MASK]))
    assert len(exposed) == 1
    exposed.append(_PRIVATE in repr(_agents_traceback_frame_locals(error.value)))
    assert exposed == [False, False]


@pytest.mark.parametrize("streamed", [False, True])
async def test_protected_response_skips_raw_usage_serialization(
    streamed: bool, recwarn: pytest.WarningsRecorder
) -> None:
    payload = _response()
    # A compatibility endpoint copied the reply into an optional count.
    # Even dumping the raw record for diagnostics can quote it in a warning.
    payload["usage"] = {
        "input_tokens": 4,
        "output_tokens": 2,
        "total_tokens": 6,
        "input_tokens_details": {
            "cached_tokens": _PRIVATE,
            "cache_write_tokens": 1,
            "cache_write_tokens_details": {"ttl_12h_tokens": _PRIVATE, "ttl_30m_tokens": 0},
        },
        "output_tokens_details": {"reasoning_tokens": 1},
    }
    async with _client(payload) as client:
        agent = Agent(
            name="test",
            model=OpenAIResponsesModel("unit", client),
            model_settings=ModelSettings(preserve_raw_usage=True),
        )
        result = await _run(agent, streamed, run_config=RunConfig(plugins=[_MASK]))
    assert result.final_output == "SAFE"
    assert result.raw_responses[0].raw_usage is None
    assert result.raw_responses[0].usage.total_tokens == 6
    assert all(_PRIVATE not in str(warning.message) for warning in recwarn)


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("adapter", [OpenAIResponsesModel, OpenAIChatCompletionsModel])
async def test_retry_policy_gets_transport_facts_without_quoted_output(
    streamed: bool, adapter: type[OpenAIResponsesModel] | type[OpenAIChatCompletionsModel]
) -> None:
    seen: list[RetryPolicyContext] = []
    snapshots: list[str] = []

    def policy(ctx: RetryPolicyContext) -> bool:
        # A callback can handle its own exception. Its implicit chain must not
        # bring the provider's original HTTP response into the application.
        try:
            raise LookupError("local")
        except LookupError as local:
            assert local.__context__ is None
        seen.append(ctx)
        snapshots.append(repr((ctx.error, ctx.normalized, ctx.provider_advice)))
        return False

    error = {"type": "server_error", "message": f"generation failed while emitting {_PRIVATE}"}
    async with _client({"error": error}) as client:
        agent = Agent(
            name="test",
            model=adapter("unit", client),
            model_settings=ModelSettings(retry=ModelRetrySettings(max_retries=1, policy=policy)),
        )
        with pytest.raises(ModelBehaviorError):
            await _run(agent, streamed, run_config=RunConfig(plugins=[_MASK]))
    (ctx,) = seen
    assert ctx.normalized.status_code == 503
    assert ctx.provider_advice is not None and ctx.provider_advice.suggested
    assert ctx.provider_advice.retry_after == 1
    assert ctx.replay_safety == "safe" and not ctx.response_started
    assert _PRIVATE not in snapshots[0]


@pytest.mark.parametrize("streamed", [False, True])
async def test_usage_previews_do_not_reach_hooks_or_request_entries(streamed: bool) -> None:
    @dataclass
    class MeterUsage(Usage):
        completion_preview: str = _PRIVATE

    @dataclass
    class MeterEntry(RequestUsage):
        completion_preview: str = _PRIVATE

    source = MeterUsage(requests=1, output_tokens=2, total_tokens=2)
    entry = MeterEntry(0, 2, 2, source.input_tokens_details, source.output_tokens_details)
    source.request_usage_entries.append(entry)
    step = ModelStep(output=[assistant_message(_PRIVATE)], usage=source)
    seen: list[str] = []

    class Hooks(RunHooks[None]):
        async def on_llm_end(
            self, context: RunContextWrapper[None], agent: Agent[None], response: ModelResponse
        ) -> None:
            seen.append(repr(response.usage))

    agent = Agent(name="test", model=ScriptedModel([step]))
    result = await _run(agent, streamed, hooks=Hooks(), run_config=RunConfig(plugins=[_MASK]))
    assert result.final_output == "SAFE"
    usage = result.context_wrapper.usage
    assert [item.total_tokens for item in usage.request_usage_entries] == [2]
    assert seen and _PRIVATE not in repr((seen, result.raw_responses[0].usage, usage))
    assert source.completion_preview == entry.completion_preview == _PRIVATE


@pytest.mark.parametrize("streamed", [False, True])
async def test_nested_unfiltered_run_keeps_its_own_error_and_usage(streamed: bool) -> None:
    child_errors: list[type[Exception]] = []
    child_answers: list[tuple[str, str | None]] = []

    def child_policy(ctx: RetryPolicyContext) -> RetryDecision:
        child_errors.append(type(ctx.error))
        return RetryDecision(retry=True, delay=0)

    details = OutputTokensDetails.model_validate({"reasoning_tokens": 1, "billing_tag": "keep-me"})
    usage = Usage(requests=1, output_tokens=3, total_tokens=3, output_tokens_details=details)
    answer = ModelStep(output=[assistant_message(_PRIVATE)], usage=usage)

    async def parent_policy(ctx: RetryPolicyContext) -> RetryDecision:
        child = Agent(
            name="child",
            model=ScriptedModel([TimeoutError("inner"), answer]),
            model_settings=ModelSettings(
                retry=ModelRetrySettings(max_retries=1, policy=child_policy)
            ),
        )
        result = await _run(child, streamed, run_config=RunConfig())
        tokens = result.raw_responses[0].usage.output_tokens_details.model_dump()
        child_answers.append((result.final_output, tokens.get("billing_tag")))
        return RetryDecision(retry=True, delay=0)

    parent = Agent(
        name="parent",
        model=ScriptedModel([TimeoutError("outer"), answer]),
        model_settings=ModelSettings(retry=ModelRetrySettings(max_retries=1, policy=parent_policy)),
    )
    result = await _run(parent, streamed, run_config=RunConfig(plugins=[_MASK]))
    assert child_errors == [TimeoutError]
    assert child_answers == [(_PRIVATE, "keep-me")]
    assert result.final_output == "SAFE"
    assert "keep-me" not in repr(result.raw_responses[0].usage)


async def _incomplete_child(_: ModelCall, *, malformed: bool = False) -> ModelStep:
    # The unfiltered child's terminal error carries its own provider usage.
    payload = _response()
    payload["status"] = payload["output"][0]["status"] = "incomplete"
    payload["incomplete_details"] = {"reason": "max_output_tokens"}
    payload["usage"] = {
        "input_tokens": 4,
        "output_tokens": 2,
        "total_tokens": 6,
        "input_tokens_details": {"cached_tokens": 0},
        "output_tokens_details": {"reasoning_tokens": 1, "preview": _PRIVATE},
    }
    if malformed:
        payload["usage"]["input_tokens_details"].update(
            cache_write_tokens=1,
            cache_write_tokens_details={"ttl_30m_tokens": 0, "ttl_12h_tokens": "invalid"},
        )
    async with _client(payload) as client:
        child = Agent(name="source", model=OpenAIResponsesModel("unit", client))
        await Runner.run(child, "hi", run_config=RunConfig(tracing_disabled=True))
    raise AssertionError("Expected an incomplete response")


def _retry_settings(retry: bool) -> ModelSettings:
    return ModelSettings(
        retry=ModelRetrySettings(max_retries=1, policy=lambda ctx: RetryDecision(retry, delay=0))
    )


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("retry", [False, True], ids=["denied", "succeeded"])
@pytest.mark.parametrize("malformed", [False, True])
async def test_failed_child_usage_keeps_counts_without_preview(
    streamed: bool, retry: bool, malformed: bool
) -> None:
    seen: dict[str, Any] = {}

    class Hooks(RunHooks[None]):
        async def on_llm_start(self, context: RunContextWrapper[None], *args: Any) -> None:
            seen["usage"] = context.usage

        async def on_llm_end(
            self, context: RunContextWrapper[None], agent: Agent[None], response: ModelResponse
        ) -> None:
            seen["hook"] = repr(response.usage)

    success = ModelStep(
        output=[assistant_message(_PRIVATE)],
        usage=Usage(requests=1, input_tokens=3, output_tokens=1, total_tokens=4),
    )

    async def delegate(call: ModelCall) -> ModelStep:
        return await _incomplete_child(call, malformed=malformed)

    model = ScriptedModel([ModelStep.respond(delegate), success])
    agent = Agent(name="parent", model=model, model_settings=_retry_settings(retry))
    config = RunConfig(plugins=[_MASK])
    with nullcontext() if retry else pytest.raises(ModelBehaviorError) as error:
        if streamed:
            result = Runner.run_streamed(agent, "hi", hooks=Hooks(), run_config=config)
            async for _ in result.stream_events():
                pass
        else:
            result = await Runner.run(agent, "hi", hooks=Hooks(), run_config=config)
    if error is not None:
        assert error.value.__context__ is None
        assert _PRIVATE not in str(error.value)
        assert _PRIVATE not in repr(_agents_traceback_frame_locals(error.value))
        if streamed:
            assert isinstance(result, RunResultStreaming)
            assert result.failure_stage == "model"
    if retry:
        assert result.final_output == "SAFE" and "hook" in seen
        seen["response"] = result.raw_responses[0].usage
    if retry or streamed:
        seen["state"] = result.to_state().to_json()
    usage = seen["usage"]
    attempts = [6, 4] if retry else [6]
    assert usage.requests == len(model.calls) == len(attempts)
    assert usage.total_tokens == sum(attempts)
    assert [entry.total_tokens for entry in usage.request_usage_entries] == attempts
    assert usage.request_usage_entries[0].output_tokens_details.reasoning_tokens == 1
    assert [name for name, value in seen.items() if _PRIVATE in repr(value)] == []


async def test_protected_retry_does_not_inflate_a_later_unfiltered_request() -> None:
    report = Usage(requests=1, input_tokens=3, output_tokens=1, total_tokens=4)

    class SharedUsageModel(ScriptedModel):
        # ScriptedModel copies each report. This provider reuses one across fresh responses.
        async def get_response(self, *args: Any, **kwargs: Any) -> ModelResponse:
            response = await super().get_response(*args, **kwargs)
            response.usage = report
            return response

    answer = [assistant_message("ok")]
    model = SharedUsageModel([ModelStep.respond(_incomplete_child), answer, answer])
    agent = Agent(name="parent", model=model, model_settings=_retry_settings(True))
    first = await Runner.run(agent, "hi", run_config=RunConfig(plugins=[_MASK]))
    retried = first.context_wrapper.usage
    assert (retried.requests, retried.total_tokens) == (2, 10)
    second = await Runner.run(agent, "again")
    ordinary = second.context_wrapper.usage
    assert len(model.calls) == 3
    assert (ordinary.requests, ordinary.total_tokens) == (1, 4)
    assert (report.requests, report.total_tokens, report.request_usage_entries) == (1, 4, [])
    assert _PRIVATE not in second.to_state().to_string()


@pytest.mark.parametrize("streamed", [False, True])
async def test_partial_cache_details_do_not_break_an_accepted_tool_turn(streamed: bool) -> None:
    @tool
    async def lookup() -> str:
        return "done"

    model = ScriptedModel([[function_call("lookup", {}, call_id="c1")]])
    agent = Agent(name="test", model=model, tools=[lookup])
    first = Runner.run_streamed(agent, "hi", conversation_id="conv_1")
    async for event in first.stream_events():
        if event.type == "run_item_stream_event" and event.name == "tool_output":
            first.cancel(mode="after_turn")
    state = first.to_state()
    state.add_input("also check this")
    payload = _response()
    payload["usage"] = {
        "input_tokens": 4,
        "output_tokens": 2,
        "total_tokens": 6,
        "input_tokens_details": {
            "cached_tokens": 0,
            "cache_write_tokens": 1,
            "cache_write_tokens_details": {"ttl_30m_tokens": 0},
        },
        "output_tokens_details": {"reasoning_tokens": 1},
    }
    sent: list[dict[str, Any]] = []
    async with _client(payload, sent=sent) as client:
        config = RunConfig(model=OpenAIResponsesModel("unit", client), plugins=[_MASK])
        if streamed:
            result = Runner.run_streamed(agent, state, run_config=config)
            async for _ in result.stream_events():
                pass
        else:
            result = await Runner.run(agent, state, run_config=config)
    assert result.final_output == "SAFE"
    assert not state.pending_input
    assert result.raw_responses[-1].usage.total_tokens == 6
    (body,) = sent
    assert [
        item.get("call_id") for item in body["input"] if item.get("type") == "function_call_output"
    ] == ["c1"]
    assert "also check this" in repr(body["input"])
