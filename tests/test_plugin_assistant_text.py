from __future__ import annotations

import asyncio
import json
import sys
import traceback
from collections.abc import AsyncIterator
from contextlib import closing
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx2
import pytest
from openai import AsyncOpenAI
from openai.types.responses import (
    Response,
    ResponseCompletedEvent,
    ResponseFailedEvent,
    ResponseOutputItemDoneEvent,
    ResponseOutputMessage,
    ResponseOutputRefusal,
    ResponseOutputText,
)

from agents import (
    Agent,
    ModelBehaviorError,
    ModelRefusalError,
    ModelResponse,
    ModelRetryAdvice,
    ModelRetryAdviceRequest,
    ModelRetrySettings,
    ModelSettings,
    OpenAIResponsesCompactionSession,
    OpenAIResponsesModel,
    RetryDecision,
    RetryPolicyContext,
    RunConfig,
    RunContextWrapper,
    RunHooks,
    Runner,
    RunState,
    SQLiteSession,
    Usage,
    UserError,
    handoff,
    retry_policies,
)
from agents.decorators import tool
from agents.items import TResponseStreamEvent
from agents.plugins import Plugin, install_plugins
from agents.testing import ModelStep, ScriptedModel, assistant_message, function_call

SECRET = "private-code"


def _response_locals(error: BaseException) -> list[str]:
    provider_types = (
        Response,
        ResponseCompletedEvent,
        ResponseFailedEvent,
        ModelBehaviorError,
        ResponseOutputItemDoneEvent,
        ResponseOutputMessage,
        ModelResponse,
        list,
    )
    return [
        str(value)
        for frame, _ in traceback.walk_tb(error.__traceback__)
        if frame.f_globals.get("__name__", "").startswith("agents.")
        for value in frame.f_locals.values()
        if isinstance(value, provider_types)
    ]


def mask(text: str) -> str:
    return text.replace(SECRET, "[hidden]")


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("refusal", [False, True])
async def test_assistant_policy_precedes_hooks_events_and_storage(
    streamed: bool, refusal: bool
) -> None:
    parts = ["Please keep private-", "code secure."]
    message = ResponseOutputMessage(
        id="answer",
        role="assistant",
        status="completed",
        type="message",
        content=[
            ResponseOutputRefusal(type="refusal", refusal=value)
            if refusal
            else ResponseOutputText(type="output_text", text=value, annotations=[])
            for value in parts
        ],
    )
    model = ScriptedModel([[message]])
    expected = "Please keep [hidden] secure."
    agent = install_plugins(Agent(name="desk"), Plugin("mask", "1", filter_assistant_text=mask))
    received: list[str] = []

    class Observe(RunHooks[Any]):
        async def on_llm_end(
            self, context: RunContextWrapper[Any], agent: Agent[Any], response: ModelResponse
        ) -> None:
            received.append(str(response.output))

    class CheckWrites(SQLiteSession):
        async def add_items(self, items: list[Any]) -> None:
            received.append(str(items))
            await super().add_items(items)

    config = RunConfig(model=model, trace_include_sensitive_data=True)
    with closing(CheckWrites("privacy")) as session:
        try:
            if streamed:
                stream = Runner.run_streamed(
                    agent, "go", hooks=Observe(), session=session, run_config=config
                )
                async for event in stream.stream_events():
                    if event.type == "raw_response_event":
                        received.append(event.data.model_dump_json())
                    elif event.type == "run_item_stream_event":
                        received.append(str(event.item.raw_item))
                result = stream
            else:
                result = await Runner.run(
                    agent, "go", hooks=Observe(), session=session, run_config=config
                )
        except ModelRefusalError as error:
            assert refusal and error.refusal == expected
            received.append(str(error.run_data))
            received.extend(_response_locals(error))
        else:
            assert not refusal and result.final_output == expected
            received.extend(
                [
                    str(result.raw_responses),
                    str(result.to_input_list()),
                    result.to_state().to_string(),
                ]
            )
            assert expected in json.dumps(await session.get_items())
        assert not model.calls[0].tracing.include_data()
        assert any(expected in data for data in received)
        assert all("private-" not in data and "code secure" not in data for data in received)


@pytest.mark.parametrize("streamed", [False, True])
async def test_starting_assistant_filter_stays_active_across_handoff(streamed: bool) -> None:
    destination = Agent(
        name="child", model=ScriptedModel([[assistant_message(f"Ticket {SECRET}")]])
    )
    parent = Agent(
        name="parent",
        model=ScriptedModel([[function_call("send", {}, call_id="c")]]),
        handoffs=[handoff(destination, tool_name_override="send")],
    )
    agent = install_plugins(parent, Plugin("mask", "1", filter_assistant_text=mask))
    if streamed:
        result = Runner.run_streamed(agent, "go")
        assert [chunk async for chunk in result.stream_text()] == ["Ticket [hidden]"]
    else:
        result = await Runner.run(agent, "go")
    assert result.final_output == "Ticket [hidden]"
    assert SECRET not in str(result.raw_responses)


@pytest.mark.parametrize("streamed", [False, True])
async def test_failing_assistant_filter_does_not_publish_source_or_exception(
    streamed: bool,
) -> None:
    def fail(text: str) -> str:
        raise ValueError(text)

    previous = ModelBehaviorError("failed")
    previous._terminal_usage = Usage(requests=1, total_tokens=3)
    model = ScriptedModel(
        [
            previous,
            ModelStep(output=[assistant_message(SECRET)], usage=Usage(requests=1, total_tokens=5)),
        ]
    )
    settings = ModelSettings(
        retry=ModelRetrySettings(max_retries=1, policy=lambda _: RetryDecision(retry=True, delay=0))
    )
    agent = install_plugins(
        Agent(name="desk", model=model, model_settings=settings),
        Plugin("bad", "1", filter_assistant_text=fail),
    )
    usage: list[Usage] = []

    class CaptureUsage(RunHooks[Any]):
        async def on_llm_start(
            self, context: RunContextWrapper[Any], *args: Any, **kwargs: Any
        ) -> None:
            usage.append(context.usage)

    with closing(SQLiteSession("failure")) as session:
        with pytest.raises(UserError, match="Assistant text filter") as exc:
            if streamed:
                result = Runner.run_streamed(agent, "go", session=session, hooks=CaptureUsage())
                async for event in result.stream_events():
                    assert event.type != "raw_response_event"
            else:
                await Runner.run(agent, "go", session=session, hooks=CaptureUsage())
        assert SECRET not in str(exc.value)
        assert exc.value.__context__ is None
        assert SECRET not in str(await session.get_items())
        assert (usage[0].requests, usage[0].total_tokens) == (2, 8)
        assert [item.total_tokens for item in usage[0].request_usage_entries] == [3, 5]


async def test_protected_completion_falls_back_to_item_done_without_forwarding_metadata() -> None:
    item = assistant_message(f"Contact {SECRET}")
    assert isinstance(item, ResponseOutputMessage)
    item.content[0] = ResponseOutputText.model_validate(
        {
            "type": "output_text",
            "text": f"Contact {SECRET}",
            "annotations": [],
            "logprobs": [
                {"token": SECRET, "bytes": list(SECRET.encode()), "logprob": -1, "top_logprobs": []}
            ],
            "extra_text": SECRET,
        }
    )
    response = Response(
        id="resp",
        object="response",
        created_at=1,
        model="fixture",
        output=[],
        tools=[],
        tool_choice="auto",
        parallel_tool_calls=False,
        metadata={"private_copy": SECRET},
    )
    step = ModelStep(
        stream_events=[
            ResponseOutputItemDoneEvent(
                type="response.output_item.done", item=item, output_index=0, sequence_number=1
            ),
            ResponseCompletedEvent(type="response.completed", sequence_number=2, response=response),
        ]
    )
    agent = install_plugins(
        Agent(name="desk", model=ScriptedModel([step])),
        Plugin("mask", "1", filter_assistant_text=mask),
    )
    run = Runner.run_streamed(agent, "go")
    events = [
        event.data.model_dump_json()
        async for event in run.stream_events()
        if event.type == "raw_response_event"
    ]
    assert SECRET not in "".join(events)
    assert [json.loads(event)["type"] for event in events] == [
        "response.output_text.delta",
        "response.completed",
    ]
    assert run.final_output == "Contact [hidden]"
    assert SECRET not in str(run.raw_responses)


async def test_protected_tool_and_answer_without_response_ids() -> None:
    @tool
    def lookup() -> str:
        return "found"

    model = ScriptedModel(
        [
            ModelStep(output=[function_call("lookup", {}, call_id="c")], response_id=None),
            ModelStep(output=[assistant_message(f"Found {SECRET}")], response_id=None),
        ]
    )
    agent = install_plugins(
        Agent(name="desk", model=model, tools=[lookup]),
        Plugin("mask", "1", filter_assistant_text=mask),
    )
    run = Runner.run_streamed(agent, "go", auto_previous_response_id=True)
    ids = [
        e.data.response.id
        async for e in run.stream_events()
        if e.type == "raw_response_event" and isinstance(e.data, ResponseCompletedEvent)
    ]
    assert ids == [None, None]
    assert model.calls[1].previous_response_id is None
    assert run.final_output == "Found [hidden]"


@pytest.mark.parametrize("streamed", [False, True])
async def test_protected_usage_keeps_only_counters(streamed: bool) -> None:
    usage = Usage(requests=1, input_tokens=3, output_tokens=2, total_tokens=5)
    usage.output_tokens_details.reasoning_tokens = 1
    usage.output_tokens_details.output_text = SECRET
    usage.input_tokens_details.extra = SECRET
    aggregate = Usage()
    aggregate.add(usage)
    aggregate.output_tokens_details.answer = SECRET
    model = ScriptedModel(
        [ModelStep(output=[assistant_message(f"Value {SECRET}")], usage=aggregate)]
    )
    agent = install_plugins(
        Agent(name="desk", model=model), Plugin("mask", "1", filter_assistant_text=mask)
    )
    if streamed:
        run = Runner.run_streamed(agent, "go")
        async for event in run.stream_events():
            if event.type == "raw_response_event":
                assert SECRET not in event.data.model_dump_json()
        result = run
    else:
        result = await Runner.run(agent, "go")
    assert result.final_output == "Value [hidden]"
    assert SECRET not in result.to_state().to_string()
    assert SECRET not in str(result.raw_responses)
    counters = result.context_wrapper.usage
    assert counters.total_tokens == 5
    assert counters.request_usage_entries[0].output_tokens_details.reasoning_tokens == 1
    assert SECRET not in str(counters)


async def test_protected_unfinished_stream_does_not_expose_item_in_error() -> None:
    step = ModelStep(
        stream_events=[
            ResponseOutputItemDoneEvent(
                type="response.output_item.done",
                item=assistant_message(SECRET),
                output_index=0,
                sequence_number=1,
            )
        ]
    )
    agent = install_plugins(
        Agent(name="desk", model=ScriptedModel([step])),
        Plugin("mask", "1", filter_assistant_text=mask),
    )
    result = Runner.run_streamed(agent, "go")
    with pytest.raises(ModelBehaviorError, match="final response") as failure:
        async for event in result.stream_events():
            assert event.type != "raw_response_event"
    assert SECRET not in str(_response_locals(failure.value))


@pytest.mark.allow_call_model_methods
@pytest.mark.filterwarnings("ignore:Pydantic serializer warnings:UserWarning")
@pytest.mark.parametrize(
    ("streamed", "kind"),
    [
        (stream, kind)
        for stream in (False, True)
        for kind in ("text", "refusal", "failed", "invalid", "conversion", "strict")
    ]
    + [(True, "adapter"), (True, "tool_config")]
    + [(True, key) for key in ("status", "model", "created_at", "parallel_tool_calls")],
)
async def test_protected_wire_response_with_malformed_usage(streamed: bool, kind: str) -> None:
    # Compatible endpoints can send unvalidated nested values in otherwise useful responses.
    item = assistant_message(f"Ask support about {SECRET}").model_dump()
    if kind == "refusal":
        item["content"] = [{"type": "refusal", "refusal": f"Ask support about {SECRET}"}]
    if kind == "invalid":
        item["content"][0]["text"] = [SECRET]
    status = "failed" if kind in ("failed", "adapter") else "completed"
    data: dict[str, Any] = {
        "id": "resp",
        "object": "response",
        "created_at": 1,
        "model": "fixture",
        "status": status,
        "output": [item],
        "tools": [],
        "parallel_tool_calls": False,
        "tool_choice": "auto",
        "usage": {
            "input_tokens": 3,
            "output_tokens": 2,
            "total_tokens": 5,
            "input_tokens_details": {"cached_tokens": 1},
            "output_tokens_details": {"reasoning_tokens": "invalid", "extra": SECRET},
        },
    }

    if kind in ("conversion", "strict"):
        data["usage"]["output_tokens"] = SECRET
    if kind in ("status", "model", "created_at", "parallel_tool_calls"):
        data[kind] = {"output_text": SECRET}
    if kind == "tool_config":
        data["tools"] = [{"type": "function", "name": "read", "extra": SECRET}]
        data["tool_choice"] = {"type": "function", "name": "read", "extra": SECRET}

    policy_calls: list[str] = []

    def policy(context: RetryPolicyContext) -> bool:
        policy_calls.append(str(context))
        assert sys.exc_info()[1] is None
        assert context.error.__traceback__ is None
        assert context.error.__context__ is context.error.__cause__ is None
        assert SECRET not in str(context)
        return False

    def handle(request: httpx2.Request) -> httpx2.Response:
        if not streamed:
            return httpx2.Response(200, json=data)
        event = {"type": f"response.{status}", "sequence_number": 0, "response": data}
        return httpx2.Response(
            200,
            text=f"data: {json.dumps(event)}\n\n",
            headers={"content-type": "text/event-stream"},
        )

    class RaisedFailure(OpenAIResponsesModel):
        async def stream_response(
            self, *args: Any, **kwargs: Any
        ) -> AsyncIterator[TResponseStreamEvent]:
            # Some adapters raise the error without first yielding a failed event.
            async for part in super().stream_response(*args, **kwargs):
                if not isinstance(part, ResponseFailedEvent):
                    yield part

    model_class = RaisedFailure if kind == "adapter" else OpenAIResponsesModel
    async with AsyncOpenAI(
        api_key="synthetic",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handle)),
        _strict_response_validation=kind == "strict",
        max_retries=0,
    ) as client:
        agent = install_plugins(
            Agent(
                name="desk",
                model=model_class("fixture", client),
                model_settings=ModelSettings(
                    retry=ModelRetrySettings(max_retries=1, policy=policy)
                ),
            ),
            Plugin("mask", "1", filter_assistant_text=mask),
        )
        try:
            if streamed:
                run = Runner.run_streamed(agent, "go")
                async for event in run.stream_events():
                    if event.type == "raw_response_event":
                        assert SECRET not in event.data.model_dump_json()
                result = run
            else:
                result = await Runner.run(agent, "go")
        except (ModelBehaviorError, ModelRefusalError) as error:
            if isinstance(error, ModelRefusalError):
                assert kind == "refusal" and error.refusal == "Ask support about [hidden]"
            else:
                assert kind in (
                    "failed",
                    "invalid",
                    "adapter",
                    "conversion",
                    "strict",
                    "status",
                    "model",
                    "created_at",
                    "parallel_tool_calls",
                )
                if kind in ("conversion", "adapter") or (not streamed and kind == "failed"):
                    assert len(policy_calls) == 1
                if streamed:
                    assert run.failure_stage == "model"
                    if status == "failed":
                        assert run.context_wrapper.usage.total_tokens == 5
            assert SECRET not in str(error) + str(vars(error)) + str(_response_locals(error))
            assert error.__context__ is error.__cause__ is None
        else:
            assert kind in ("text", "tool_config")
            assert result.final_output == "Ask support about [hidden]"
            usage = result.context_wrapper.usage
            assert usage.total_tokens == 5 and usage.input_tokens_details.cached_tokens == 1
            assert usage.output_tokens_details.reasoning_tokens == 0
            assert SECRET not in result.to_state().to_string()


@pytest.mark.skipif(sys.version_info < (3, 12), reason="Requires eager task support")
@pytest.mark.parametrize("streamed", [False, True])
async def test_eager_retry_policy_never_inherits_model_exception(streamed: bool) -> None:
    seen: list[BaseException | None] = []

    def policy(context: RetryPolicyContext) -> bool:
        seen.append(sys.exc_info()[1])
        return False

    model = ScriptedModel([ModelBehaviorError(SECRET)])
    settings = ModelSettings(retry=ModelRetrySettings(max_retries=1, policy=policy))
    agent = install_plugins(
        Agent(name="desk", model=model, model_settings=settings),
        Plugin("mask", "1", filter_assistant_text=mask),
    )
    loop = asyncio.get_running_loop()
    previous = loop.get_task_factory()
    try:
        if sys.version_info >= (3, 12):
            loop.set_task_factory(asyncio.eager_task_factory)
        with pytest.raises(ModelBehaviorError):
            if streamed:
                async for _ in Runner.run_streamed(agent, "go").stream_events():
                    pass
            else:
                await Runner.run(agent, "go")
    finally:
        loop.set_task_factory(previous)
    assert seen == [None]


@pytest.mark.parametrize("recover", [False, True])
async def test_retry_cancellation_hides_failure_and_prevents_another_attempt(recover: bool) -> None:
    ready = asyncio.Event()
    settled = asyncio.Event()

    async def policy(context: RetryPolicyContext) -> RetryDecision:
        ready.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            if not recover:
                raise
        finally:
            settled.set()
        return RetryDecision(retry=True, delay=0)

    model = ScriptedModel([ModelBehaviorError(SECRET), [assistant_message("late")]])
    settings = ModelSettings(retry=ModelRetrySettings(max_retries=1, policy=policy))
    agent = install_plugins(
        Agent(name="desk", model=model, model_settings=settings),
        Plugin("mask", "1", filter_assistant_text=mask),
    )
    task = asyncio.create_task(Runner.run(agent, "go"))
    await asyncio.wait_for(ready.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError) as exc:
        await task
    # Python 3.10 wraps a cancelled task in additional CancelledError instances.
    error: BaseException | None = exc.value
    while error is not None:
        assert isinstance(error, asyncio.CancelledError)
        assert error.__cause__ is None
        assert SECRET not in str(error) + str(_response_locals(error))
        error = error.__context__
    assert settled.is_set() and len(model.calls) == 1


@pytest.mark.parametrize("turns", range(6))
async def test_cancel_during_timed_retry_never_starts_a_late_request(turns: int) -> None:
    loop = asyncio.get_running_loop()
    events: list[str] = []

    def cancel_after(remaining: int) -> None:
        if remaining:
            loop.call_soon(cancel_after, remaining - 1)
        elif task.cancel():
            events.append("stop")

    def policy(context: RetryPolicyContext) -> RetryDecision:
        # Sweep the scheduling boundaries between policy return and provider entry.
        cancel_after(turns)
        return RetryDecision(retry=True, delay=0)

    def retry(call: Any) -> list[Any]:
        events.append("request")
        return [assistant_message("late")]

    model = ScriptedModel([ModelBehaviorError(SECRET), ModelStep.respond(retry)])
    settings = ModelSettings(timeout=5, retry=ModelRetrySettings(max_retries=1, policy=policy))
    agent = install_plugins(
        Agent(name="desk", model=model, model_settings=settings),
        Plugin("mask", "1", filter_assistant_text=mask),
    )
    task = asyncio.create_task(Runner.run(agent, "go"))
    with pytest.raises(asyncio.CancelledError):
        await task
    assert events in (["stop"], ["request", "stop"])


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("tool_turn", ["none", "tool", "approve"])
async def test_protected_history_cannot_be_replaced_by_server_compaction(
    streamed: bool, tool_turn: str
) -> None:
    @tool(needs_approval=tool_turn == "approve")
    async def lookup() -> str:
        return "ok"

    raw = assistant_message(f"Ticket {SECRET}")
    client = MagicMock()
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[raw]))
    model = ScriptedModel()
    if tool_turn != "none":
        model.enqueue([function_call("lookup", {}, call_id="one")])
    model.enqueue(ModelStep(output=[raw], response_id="original"))
    model.enqueue([assistant_message("done")])
    agent = install_plugins(
        Agent(name="desk", model=model, tools=[lookup]),
        Plugin("mask", "1", filter_assistant_text=mask),
    )
    with closing(SQLiteSession("privacy")) as db:
        session = OpenAIResponsesCompactionSession(
            "privacy", db, client=client, should_trigger_compaction=lambda _: True
        )
        prompt: str | RunState[Any] = "read"
        if tool_turn == "approve":
            paused = await Runner.run(agent, prompt, session=session)
            state = await RunState.from_string(agent, paused.to_state().to_string())
            state.approve(state.get_interruptions()[0])
            prompt = state
        if streamed:
            run = Runner.run_streamed(agent, prompt, session=session)
            async for _ in run.stream_events():
                pass
            assert run.final_output == "Ticket [hidden]"
        else:
            result = await Runner.run(agent, prompt, session=session)
            assert result.final_output == "Ticket [hidden]"
        history = json.dumps(await db.get_items())
        assert SECRET not in history and "Ticket [hidden]" in history
        await Runner.run(agent, "again", session=session)
        replay = str(model.calls[-1].input)
        assert SECRET not in replay and "Ticket [hidden]" in replay
        client.responses.compact.assert_not_awaited()


@pytest.mark.parametrize("streamed", [False, True])
async def test_protected_retry_preserves_adapter_diagnostics(streamed: bool) -> None:
    error = ModelBehaviorError("provider failure")
    usage = Usage(requests=1, total_tokens=9)
    details: Any = usage.output_tokens_details
    details.diagnostic = SECRET
    error._terminal_usage = usage

    class Adapter(ScriptedModel):
        def get_retry_advice(self, request: ModelRetryAdviceRequest) -> ModelRetryAdvice:
            assert request.error is error
            retry = error._terminal_usage is usage
            return ModelRetryAdvice(suggested=retry, retry_after=0)

    model = Adapter([error, [assistant_message("ok")]])
    settings = ModelSettings(
        retry=ModelRetrySettings(max_retries=1, policy=retry_policies.provider_suggested())
    )
    agent = install_plugins(
        Agent(name="desk", model=model, model_settings=settings),
        Plugin("mask", "1", filter_assistant_text=mask),
    )
    if streamed:
        run = Runner.run_streamed(agent, "go")
        async for _ in run.stream_events():
            pass
        result = run
    else:
        result = await Runner.run(agent, "go")
    assert result.final_output == "ok" and len(model.calls) == 2
    assert error._terminal_usage is usage and details.diagnostic == SECRET
    assert result.context_wrapper.usage.total_tokens >= 9
    assert SECRET not in str(result.context_wrapper.usage)
    assert SECRET not in result.to_state().to_string()
