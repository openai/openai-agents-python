"""Assistant text must have one consistent representation at every delivery boundary."""

from __future__ import annotations

import asyncio
import json
import logging
import traceback
from dataclasses import dataclass
from typing import Any

import httpx2
import pytest
from openai import APIError, AsyncOpenAI, BadRequestError
from openai.types.responses import (
    ResponseCompletedEvent,
    ResponseError,
    ResponseErrorEvent,
    ResponseFailedEvent,
    ResponseIncompleteEvent,
    ResponseInProgressEvent,
    ResponseOutputItemAddedEvent,
    ResponseOutputItemDoneEvent,
    ResponseOutputMessage,
    ResponseOutputRefusal,
    ResponseOutputText,
    ResponseReasoningItem,
    ResponseTextDeltaEvent,
)
from openai.types.responses.response_reasoning_item import Content, Summary

from agents import (
    Agent,
    AssistantTextPart,
    GuardrailFunctionOutput,
    InputGuardrailTripwireTriggered,
    ModelBehaviorError,
    ModelRefusalError,
    ModelResponse,
    ModelSettings,
    ModelTimeoutError,
    ModelTracing,
    OpenAIChatCompletionsModel,
    OpenAIResponsesModel,
    Plugin,
    PluginError,
    ResponseSpanData,
    RunConfig,
    RunContextWrapper,
    RunHooks,
    Runner,
    input_guardrail,
    tool_namespace,
)
from agents.decorators import tool
from agents.retry import ModelRetrySettings, RetryDecision, RetryPolicyContext
from agents.testing import ModelStep, ScriptedModel, assistant_message, function_call
from agents.usage import RequestUsage, Usage

from .model_test_helpers import get_response_obj
from .test_error_logging_redaction import _assert_secret_absent_from_agents_traceback
from .testing_processor import fetch_ordered_spans
from .utils.run_cancellation import assert_still_waiting
from .utils.simple_session import SimpleListSession

SECRET = "TICKET-42"
SAFE = "Ticket [hidden]."


def protect(ctx, kind, parts):
    return tuple(part.replace(SECRET, "[hidden]") for part in parts)


def private(**kwargs) -> Plugin[Any]:
    return Plugin(name="app.privacy", version="1", filter_assistant_text=protect, **kwargs)


def message(*, refusal: bool = False) -> ResponseOutputMessage:
    data = f"Ticket {SECRET}."
    # A provider can echo the original text in extension fields and token metadata.
    part = (
        ResponseOutputRefusal(type="refusal", refusal=data)
        if refusal
        else ResponseOutputText(type="output_text", text=data, annotations=[])
    )
    return ResponseOutputMessage(
        id="msg",
        type="message",
        role="assistant",
        status="completed",
        content=[part.model_copy(update={"original": data})],
    ).model_copy(update={"original": data})


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("refusal", [False, True])
async def test_filter_runs_before_app_session_trace_and_replay(
    streamed: bool, refusal: bool
) -> None:
    seen = []

    class Hooks(RunHooks):
        async def on_llm_end(self, context, agent, response):
            seen.append(response.to_input_items())

    def handler(data):
        seen.append(data.run_data.raw_responses[0].to_input_items())
        assert data.error.refusal == SAFE
        return data.error.refusal

    def observe(ctx, event):
        seen.append(event.model_dump())

    model = ScriptedModel([[message(refusal=refusal)]])
    session = SimpleListSession()
    agent = Agent(name="a", model=model, plugins=[private(on_model_event=observe)])
    kwargs: dict[str, Any] = {
        "hooks": Hooks(),
        "session": session,
        "error_handlers": {"model_refusal": handler},
        "run_config": RunConfig(trace_include_sensitive_data=True),
    }
    if streamed:
        stream = Runner.run_streamed(agent, "go", **kwargs)
        events = []
        async for event in stream.stream_events():
            if event.type == "raw_response_event":
                events.append(event.data.model_dump())
            elif event.type == "run_item_stream_event":
                seen.append(event.item.to_input_item())
        assert [frame["type"] for frame in events] == [
            "response.refusal.delta" if refusal else "response.output_text.delta",
            "response.completed",
        ]
        assert events[0]["delta"] == SAFE
        seen.extend(events)
        result = stream
    else:
        result = await Runner.run(agent, "go", **kwargs)
    assert result.final_output == SAFE
    assert SAFE in str(result.raw_responses[0].to_input_items())
    assert SAFE in str(session.saved_items)
    assert not model.calls[0].tracing.include_data()
    assert seen and SAFE in str(seen)
    seen.extend([result.to_input_list(), result.to_state().to_json(), session.saved_items])
    assert SECRET not in json.dumps(seen, default=str)


@pytest.mark.parametrize("streamed", [False, True])
async def test_ordered_filter_composes_with_per_kind_filters(streamed: bool) -> None:
    seen = []
    events = []

    def before(ctx, kind, parts):
        return tuple(value.replace(SECRET, "reference") for value in parts)

    def ordered(ctx, parts):
        seen.append(parts)
        return tuple(f"filtered {part.text}" for part in parts)

    def after(ctx, kind, parts):
        return tuple(value.upper() for value in parts)

    first = message()
    first.content.append(ResponseOutputRefusal(type="refusal", refusal=f"Denied {SECRET}."))
    last = message().model_copy(update={"id": "second"})
    model = ScriptedModel([[first, last]])
    session = SimpleListSession()
    agent = Agent(
        name="a",
        model=model,
        plugins=[
            Plugin(name="ordered", version="1", filter_assistant_parts=ordered),
            Plugin(name="after", version="1", filter_assistant_text=after),
        ],
    )
    config = RunConfig(
        plugins=[Plugin(name="before", version="1", filter_assistant_text=before)],
        on_plugin_event=events.append,
    )
    kwargs: dict[str, Any] = {"session": session, "run_config": config}
    if streamed:
        stream = Runner.run_streamed(agent, "go", **kwargs)
        chunks = [
            event.data.delta
            async for event in stream.stream_events()
            if event.type == "raw_response_event"
            and event.data.type in ("response.output_text.delta", "response.refusal.delta")
        ]
        assert chunks == [
            "FILTERED TICKET REFERENCE.",
            "FILTERED DENIED REFERENCE.",
            "FILTERED TICKET REFERENCE.",
        ]
        result = stream
    else:
        result = await Runner.run(agent, "go", **kwargs)

    assert seen == [
        (
            AssistantTextPart("output_text", "Ticket reference."),
            AssistantTextPart("refusal", "Denied reference."),
            AssistantTextPart("output_text", "Ticket reference."),
        )
    ]
    assert result.final_output == "FILTERED TICKET REFERENCE."
    assert "FILTERED DENIED REFERENCE." in str(session.saved_items)
    assert SECRET not in str(session.saved_items)
    assert not model.calls[0].tracing.include_data()
    assert [event.fields for event in events if event.hook == "filter_assistant_parts"] == [
        ("output_text", "refusal")
    ]
    assert "reference" not in repr(seen) and "reference" not in repr(events)


@pytest.mark.parametrize("streamed", [False, True])
async def test_refusal_stays_a_refusal(streamed: bool) -> None:
    agent = Agent(name="a", model=ScriptedModel([[message(refusal=True)]]))
    config = RunConfig(plugins=[private()])
    with pytest.raises(ModelRefusalError) as caught:
        if streamed:
            result = Runner.run_streamed(agent, "go", run_config=config)
            async for event in result.stream_events():
                assert SECRET not in str(event)
        else:
            await Runner.run(agent, "go", run_config=config)
    assert caught.value.refusal == SAFE
    assert SECRET not in str(caught.value.run_data)
    _assert_secret_absent_from_agents_traceback(caught.value, SECRET)


@pytest.mark.parametrize(
    "terminal",
    [
        "completed",
        "fallback",
        "failed",
        "late_failure",
        "cancelled",
        "veto",
        "missing",
        "wrong_tag",
    ],
)
async def test_no_copy_leaks_from_stream_frames(terminal: str) -> None:
    seen = []

    async def frames(call):
        for i, chunk in enumerate(["Ticket TIC", "KET-", "42."]):
            yield ResponseTextDeltaEvent(
                type="response.output_text.delta",
                sequence_number=i,
                item_id="msg",
                output_index=0,
                content_index=0,
                delta=chunk,
                logprobs=[],
            )
        item_event = ResponseOutputItemDoneEvent(
            type="response.output_item.done",
            sequence_number=3,
            output_index=0,
            item=message(),
        )
        if terminal == "wrong_tag":
            item_event = item_event.model_copy(update={"type": "response.output_item.added"})
        yield item_event
        if terminal == "missing":
            return
        response = get_response_obj(
            [] if terminal in ("fallback", "veto", "wrong_tag") else [message()],
            usage=Usage(total_tokens=17),
        ).model_copy(update={"original": SECRET})
        if terminal == "failed":
            yield ResponseFailedEvent(type="response.failed", sequence_number=4, response=response)
        else:
            yield ResponseCompletedEvent(
                type="response.completed", sequence_number=4, response=response
            )
            if terminal == "late_failure":
                raise ModelBehaviorError("late failure " + SECRET)
            if terminal == "cancelled":
                raise asyncio.CancelledError

    def observer(ctx, event):
        if terminal == "veto":
            raise ValueError("blocked")
        seen.append(event.model_dump_json())

    agent = Agent(
        name="a",
        model=ScriptedModel([ModelStep.stream(frames)]),
        plugins=[private(on_model_event=observer)],
    )
    result = Runner.run_streamed(agent, "go")
    if terminal in ("completed", "fallback"):
        chunks = [part async for part in result.stream_text()]
        assert chunks == [SAFE] and result.final_output == SAFE
        assert len(seen) == 2 and all(SECRET not in frame and SAFE in frame for frame in seen)
    else:
        expected = {"veto": PluginError, "cancelled": asyncio.CancelledError}.get(
            terminal, ModelBehaviorError
        )
        with pytest.raises(expected) as caught:
            async for event in result.stream_events():
                assert event.type == "agent_updated_stream_event"
        assert not seen and not result.raw_responses
        assert result.failure_stage == (None if terminal in ("cancelled", "veto") else "model")
        assert SECRET not in str(caught.value)
        _assert_secret_absent_from_agents_traceback(
            caught.value, SECRET, require_agents_frames=terminal != "cancelled"
        )
    assert result.context_wrapper.usage.total_tokens == (
        0 if terminal in ("missing", "wrong_tag") else 17
    )


@pytest.mark.parametrize("origin", ["provider", "local", "recovered"])
@pytest.mark.parametrize("refusal", [False, True])
@pytest.mark.parametrize("shape", ["typed", "mapping", "part"])
async def test_filter_checks_output_after_a_second_authors_wrapper(
    origin: str, refusal: bool, shape: str
) -> None:
    actions: list[str] = []
    seen: list[Any] = []

    @tool
    def write() -> str:
        actions.append("write")
        return "receipt"

    class Hooks(RunHooks):
        async def on_llm_end(self, context, agent, response):
            seen.append(response.to_input_items())

    output = [message(refusal=refusal), function_call("write", {}, call_id="c")]

    async def wrap(ctx, request, call_next):
        if origin == "provider":
            reply = await call_next()
        else:
            if origin == "recovered":
                with pytest.raises(LookupError):
                    await call_next()
            reply = ModelResponse(output, Usage(), None)
        # A wrapper can change the list after ModelResponse validated it.
        items: list[Any] = reply.output
        if shape == "mapping":
            items[0] = items[0].model_dump()
        elif shape == "part":
            items[0] = items[0].content[0]
        return reply

    model = ScriptedModel(
        [ModelStep.raise_error(LookupError())]
        if origin == "recovered"
        else [ModelStep(output=output, usage=Usage(requests=1, total_tokens=7))]
    )
    agent = Agent(
        name="a",
        model=model,
        tools=[write],
        tool_use_behavior="stop_on_first_tool",
        plugins=[Plugin(name="example.wrapper", version="1", wrap_model=wrap)],
    )
    session = SimpleListSession()
    context = RunContextWrapper(None)
    run = Runner.run(
        agent,
        "go",
        context=context,
        hooks=Hooks(),
        session=session,
        run_config=RunConfig(plugins=[private()], trace_include_sensitive_data=True),
        error_handlers={"model_refusal": lambda data: data.error.refusal},
    )
    if shape == "typed":
        result = await run
        assert seen and SAFE in str(seen)
        assert SECRET not in str([seen, result.raw_responses, result.to_state().to_json()])
    else:
        with pytest.raises(ModelBehaviorError) as caught:
            await run
        assert caught.value.__cause__ is caught.value.__context__ is None
        _assert_secret_absent_from_agents_traceback(caught.value, SECRET)
        assert not seen and not actions
    assert SECRET not in str(session.saved_items)
    assert SECRET not in str([span.export() for span in fetch_ordered_spans()])
    assert context.usage.total_tokens == (7 if origin == "provider" else 0)


@pytest.mark.parametrize("shape", ["typed", "text", "refusal", "summary"])
async def test_filter_checks_reasoning_classes_after_wrapping(shape: str) -> None:
    actions: list[str] = []
    seen: list[Any] = []

    @tool
    def write() -> str:
        actions.append("write")
        return "receipt"

    class Hooks(RunHooks):
        async def on_llm_end(self, context, agent, response):
            seen.append(response.output)

    async def wrap(ctx, request, call_next):
        reply = await call_next()
        reasoning = ResponseReasoningItem(
            id="r",
            type="reasoning",
            encrypted_content="encrypted",
            content=[Content(type="reasoning_text", text="ordinary")],
            summary=[Summary(type="summary_text", text="summary")],
        )
        if shape != "typed":
            part = reply.output[0].content[0]
            target, tag = (
                ("summary", "summary_text") if shape == "summary" else ("content", "reasoning_text")
            )
            reasoning = reasoning.model_copy(
                update={target: [part.model_copy(update={"type": tag})]}
            )
        reply.output[0] = reasoning
        return reply

    model = ScriptedModel(
        [[message(refusal=shape == "refusal"), function_call("write", {}, call_id="c")]]
    )
    session = SimpleListSession()
    ctx = RunContextWrapper(None)
    agent = Agent(
        name="a",
        model=model,
        tools=[write],
        plugins=[private(wrap_model=wrap)],
        tool_use_behavior="stop_on_first_tool",
    )
    run = Runner.run(agent, "go", hooks=Hooks(), context=ctx, session=session)
    if shape == "typed":
        result = await run
        assert actions == ["write"] and result.final_output == "receipt"
        assert "encrypted" in str(seen) and "ordinary" in str(seen)
    else:
        with pytest.raises(ModelBehaviorError) as caught:
            await run
        _assert_secret_absent_from_agents_traceback(caught.value, SECRET)
        assert not actions and not seen
    assert SECRET not in str(session.saved_items)
    assert SECRET not in str([s.export() for s in fetch_ordered_spans()])


@pytest.mark.parametrize(
    ("hook", "streamed"),
    [
        ("filter_assistant_text", False),
        ("filter_assistant_text", True),
        ("filter_assistant_parts", False),
        ("filter_assistant_parts", True),
        ("wrap_model", False),
        ("before_model", False),
    ],
)
async def test_plugin_failure_diagnostics_exclude_original_exception(
    hook: str, streamed: bool, caplog: pytest.LogCaptureFixture
) -> None:
    logger = logging.getLogger("test.plugin_observer")

    def record(event):
        if event.action == "failed":
            # Logging integrations can capture the active exception without
            # explicitly reading it from the event.
            logger.exception("Plugin failed in %s", event.hook)

    async def wrap(ctx, request, call_next):
        response = await call_next()
        int(response.output[0].content[0].text)
        return response

    def by_kind(ctx, kind, parts):
        int(parts[0])
        return parts

    def ordered(ctx, parts):
        int(parts[0].text)
        return tuple(p.text for p in parts)

    callbacks: dict[str, Any] = {
        "wrap_model": wrap,
        "filter_assistant_text": by_kind,
        "filter_assistant_parts": ordered,
        "before_model": lambda ctx, request: int(ctx.context),
    }
    hooks = {hook: callbacks[hook]}
    if hook == "wrap_model":
        hooks["filter_assistant_text"] = protect
    model = ScriptedModel([[message()]])
    agent = Agent(name="test", model=model, plugins=[Plugin(name="parser", version="1", **hooks)])
    config = RunConfig(on_plugin_event=record)
    with pytest.raises(PluginError, match=hook):
        if streamed:
            stream = Runner.run_streamed(agent, "go", context=SECRET, run_config=config)
            async for event in stream.stream_events():
                assert event.type == "agent_updated_stream_event"
        else:
            await Runner.run(agent, "go", context=SECRET, run_config=config)

    assert f"Plugin failed in {hook}" in caplog.text
    assert SECRET not in caplog.text


@pytest.mark.parametrize("ordered", [False, True])
@pytest.mark.parametrize("bad", ["error", "empty", "arity", "type"])
async def test_filter_failure_closes_delivery_without_revealing_a_value(
    bad: str, ordered: bool
) -> None:
    def broken(ctx, kind, parts):
        if bad == "error":
            raise ValueError(parts[0])
        if bad == "empty":
            return ("",)
        return () if bad == "arity" else (object(),)

    session = SimpleListSession()
    if ordered:
        plugin = Plugin(
            name="app.broken",
            version="2",
            filter_assistant_parts=lambda ctx, parts: broken(ctx, None, (parts[0].text,)),
        )
    else:
        plugin = Plugin(name="app.broken", version="2", filter_assistant_text=broken)
    model = ScriptedModel([[message(refusal=True)]])
    result = Runner.run_streamed(
        Agent(name="a", plugins=[plugin], model=model), "go", session=session
    )
    hook = "filter_assistant_parts" if ordered else "filter_assistant_text"
    with pytest.raises(PluginError, match=f"app.broken.*{hook}") as exc:
        async for event in result.stream_events():
            assert event.type == "agent_updated_stream_event"
    assert exc.value.__cause__ is None and exc.value.__context__ is None
    assert SECRET not in str(exc.value)
    assert SECRET not in str(session.saved_items)
    assert not result.raw_responses
    assert result.failure_stage is None


@pytest.mark.parametrize("streamed", [True, False])
async def test_filtered_response_keeps_tools_usage_and_followup_history(streamed: bool) -> None:
    called = []

    @tool
    def clock() -> str:
        called.append("clock")
        return "noon"

    def edit(ctx, kind, parts):
        return tuple(part.replace("[hidden]", "[private]") for part in parts)

    model = ScriptedModel(
        [
            [message(), function_call("clock", {}, call_id="one")],
            [assistant_message("It is noon.")],
        ]
    )
    agent = Agent(
        name="a",
        model=model,
        tools=[clock],
        plugins=[Plugin(name="label", version="1", filter_assistant_text=edit)],
    )
    config = RunConfig(plugins=[private()])
    if streamed:
        result = Runner.run_streamed(agent, "go", run_config=config)
        assert (
            "".join([chunk async for chunk in result.stream_text()])
            == "Ticket [private].It is noon."
        )
    else:
        result = await Runner.run(agent, "go", run_config=config)
    assert result.final_output == "It is noon."
    assert called == ["clock"] and result.context_wrapper.usage.requests == 2
    assert "Ticket [private]." in str(model.calls[1].input)
    assert SECRET not in str(model.calls[1].input)


@pytest.mark.parametrize("failure", ["error", "failed", "incomplete"])
async def test_failure_frames_cannot_echo_protected_output(failure: str) -> None:
    response = get_response_obj([message()], usage=Usage(total_tokens=11))
    response.error = ResponseError(code="server_error", message=SECRET)
    frame = {
        "error": ResponseErrorEvent(type="error", message=SECRET, sequence_number=0),
        "failed": ResponseFailedEvent(type="response.failed", response=response, sequence_number=0),
        "incomplete": ResponseIncompleteEvent(
            type="response.incomplete", response=response, sequence_number=0
        ),
    }[failure]
    model = ScriptedModel([ModelStep.stream([frame])])
    agent = Agent(name="a", model=model, plugins=[private()])
    result = Runner.run_streamed(agent, "go")
    with pytest.raises(ModelBehaviorError, match=failure) as caught:
        async for event in result.stream_events():
            assert event.type == "agent_updated_stream_event"
    assert SECRET not in str(caught.value)
    assert result.context_wrapper.usage.total_tokens == (0 if failure == "error" else 11)


async def test_filter_protects_saved_approval_and_resume() -> None:
    @tool(needs_approval=True)
    async def write(key: str) -> str:
        return key

    model = ScriptedModel(
        [
            [message(), function_call("write", {"key": "safe"}, call_id="c")],
            [message()],
        ]
    )
    agent = Agent(name="a", model=model, tools=[write])
    config = RunConfig(plugins=[private()])
    result = Runner.run_streamed(agent, "go", run_config=config)
    assert "".join([part async for part in result.stream_text()]) == SAFE
    state = result.to_state()
    assert SECRET not in json.dumps(state.to_json())
    (question,) = state.get_interruptions()
    assert json.loads(question.arguments or "{}") == {"key": "safe"}
    state.approve(question)
    resumed = await Runner.run(agent, state, run_config=config)
    assert resumed.final_output == SAFE and SECRET not in str(model.calls[1].input)


@pytest.mark.parametrize("ordered", [False, True])
async def test_assistant_filter_rejects_server_managed_history_before_call(ordered: bool) -> None:
    model = ScriptedModel([[message()]])
    policy = (
        Plugin(name="ordered", version="1", filter_assistant_parts=lambda ctx, parts: ())
        if ordered
        else private()
    )
    agent = Agent(name="a", model=model, plugins=[policy])
    with pytest.raises(PluginError, match="client-managed"):
        await Runner.run(agent, "go", previous_response_id="resp_old")
    assert not model.calls


@pytest.mark.parametrize("hook", ["filter", "stream", "wrap", "guarded"])
@pytest.mark.parametrize("source", ["agent", "config", "nested", "none"])
async def test_filtered_history_checks_resolved_settings(hook: str, source: str) -> None:
    calls: list[str] = []

    async def wrap(ctx, request, call_next):
        calls.append("wrap")
        return await call_next()

    plugin = (
        private()
        if hook in {"filter", "stream"}
        else Plugin(
            name="app.hook",
            version="1",
            wrap_model=wrap if hook == "wrap" else None,
            before_model=(lambda ctx, req: None) if hook == "guarded" else None,
        )
    )
    settings = ModelSettings(store=True)
    config = RunConfig(run_handoff_input_guardrails=hook == "guarded")
    if source == "agent":
        settings.extra_args = {"conversation": "conv_remote"}
    elif source == "config":
        config.model_settings = ModelSettings(extra_body={"previous_response_id": "resp_remote"})
    elif source == "nested":
        config.model_settings = ModelSettings(
            extra_args={"extra_body": {"conversation": {"id": "conv_remote"}}}
        )
    else:
        settings.extra_body = {"previous_response_id": None}
    model = ScriptedModel([[assistant_message("ok")]])
    agent = Agent(name="a", model=model, model_settings=settings, plugins=[plugin])

    async def run() -> Any:
        if hook == "stream":
            stream = Runner.run_streamed(agent, "go", run_config=config)
            async for _ in stream.stream_events():
                pass
            return stream.final_output
        return (await Runner.run(agent, "go", run_config=config)).final_output

    if source == "none":
        assert await run() == "ok"
        assert len(model.calls) == 1
    else:
        with pytest.raises(PluginError, match="client-managed"):
            await run()
        assert not calls and not model.calls


@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize(
    "output", [[], None, False, {}, 0, "", "second_completion", "replacement", "late_item"]
)
@pytest.mark.parametrize("reported", [True, False])
async def test_filtered_responses_fallback_needs_empty_list(output: Any, reported: bool) -> None:
    actions: list[str] = []
    observed: list[object] = []

    @tool
    def write() -> str:
        actions.append("write")
        return "receipt"

    def respond(request):
        reply = get_response_obj(
            [message(), function_call("write", {}, call_id="c")],
            usage=Usage(input_tokens=3, output_tokens=4, total_tokens=7),
        ).model_dump()
        frames = []
        for i, item in enumerate(reply["output"]):
            tag = "response.output_item.done"
            frame = {
                "type": tag,
                "sequence_number": i,
                "output_index": i,
                "item": item,
            }
            frames.append(f"event: {tag}\ndata: {json.dumps(frame)}\n\n")
        reply.update(status="completed")
        if not reported:
            reply["usage"] = None
        if output in ("second_completion", "replacement", "late_item"):
            # No later item or terminal can introduce or revive a write.
            first = {**reply, "output": reply["output"][:1]}
            frame = {
                "type": "response.completed",
                "sequence_number": len(frames),
                "response": first,
            }
            frames.append(f"event: response.completed\ndata: {json.dumps(frame)}\n\n")
        if output == "late_item":
            frames.append(frames[1])
        else:
            if output != "replacement":
                reply["output"] = [] if output == "second_completion" else output
            frame = {
                "type": "response.completed",
                "sequence_number": len(frames),
                "response": reply,
            }
            frames.append(f"event: response.completed\ndata: {json.dumps(frame)}\n\n")
        return httpx2.Response(
            200, content="".join(frames), headers={"content-type": "text/event-stream"}
        )

    async with AsyncOpenAI(
        api_key="synthetic",
        base_url="https://provider.invalid/v1",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
    ) as client:
        agent = Agent(
            name="a",
            model=OpenAIResponsesModel("demo", client),
            tools=[write],
            plugins=[private(on_model_event=lambda c, e: observed.append(e))],
            tool_use_behavior="stop_on_first_tool",
        )
        result = Runner.run_streamed(agent, "go")
        if output == []:
            async for _ in result.stream_events():
                pass
            assert actions == ["write"] and result.final_output == "receipt"
            assert observed and SECRET not in str(observed)
        else:
            with pytest.raises(ModelBehaviorError):
                async for event in result.stream_events():
                    assert event.type != "raw_response_event"
            assert not observed and not actions
            assert result.failure_stage == "model"
        usage = result.context_wrapper.usage
        assert (usage.requests, usage.total_tokens) == (1, 7 if reported else 0)


@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize(
    "scenario",
    [
        "replay",
        "conflict",
        "wrong_owner",
        "negative",
        "populated",
        "retry",
        "failed",
        "incomplete",
        "error",
    ],
)
async def test_filtered_responses_fallback_owns_completed_positions(scenario: str) -> None:
    actions: list[int] = []
    observed: list[object] = []
    attempts = 0

    @tool
    def write(value: int) -> str:
        actions.append(value)
        return "receipt"

    class Body(httpx2.AsyncByteStream):
        async def __aiter__(self):
            nonlocal attempts
            attempts += 1

            def frame(tag: str, **fields: Any) -> bytes:
                event = {"type": tag, "sequence_number": 0, **fields}
                return f"event: {tag}\ndata: {json.dumps(event)}\n\n".encode()

            reply = get_response_obj(
                [], usage=Usage(input_tokens=3, output_tokens=4, total_tokens=7)
            ).model_dump()
            if scenario == "retry" and attempts == 1:
                yield frame(
                    "response.created",
                    response=dict(reply, id="first", status="in_progress", usage=None),
                )
                raise httpx2.ReadError("temporary")
            yield frame("response.created", response=dict(reply, status="in_progress"))
            call = function_call("write", {"value": 1}, call_id="c").model_dump()
            done = frame(
                "response.output_item.done",
                output_index=-1 if scenario == "negative" else 3,
                item=call,
            )
            yield done
            # Items may finish out of order. The output positions need not be contiguous.
            yield frame("response.output_item.done", output_index=1, item=message().model_dump())
            if scenario == "replay":
                yield done
            if scenario == "conflict":
                yield frame(
                    "response.output_item.done",
                    output_index=3,
                    item={**call, "call_id": "other", "arguments": '{"value":2}'},
                )
            if scenario == "wrong_owner":
                reply["id"] = "other"
            if scenario == "populated":
                reply["output"] = [message().model_dump()]
            if scenario in {"failed", "incomplete", "error"}:
                pulse = dict(reply, status="in_progress")
                if scenario == "error":
                    pulse["error"] = {"code": "server_error", "message": SECRET}
                else:
                    pulse["status"] = scenario
                yield frame("response.in_progress", response=pulse)
            yield frame("response.completed", response=dict(reply, status="completed"))

    async with AsyncOpenAI(
        api_key="synthetic",
        base_url="https://provider.invalid/v1",
        max_retries=0,
        http_client=httpx2.AsyncClient(
            transport=httpx2.MockTransport(
                lambda req: httpx2.Response(
                    200, stream=Body(), headers={"content-type": "text/event-stream"}
                )
            )
        ),
    ) as client:
        agent = Agent(
            name="a",
            model=OpenAIResponsesModel("demo", client),
            model_settings=ModelSettings(
                retry=ModelRetrySettings(
                    max_retries=1,
                    policy=lambda c: RetryDecision(retry=scenario == "retry", delay=0),
                )
            ),
            tools=[write],
            tool_use_behavior="stop_on_first_tool",
            plugins=[private(on_model_event=lambda c, e: observed.append(e))],
        )
        result = Runner.run_streamed(agent, "go")
        if scenario in {"replay", "populated", "retry"}:
            async for _ in result.stream_events():
                pass
            assert observed and SECRET not in str(observed)
            if scenario == "populated":
                assert not actions and result.final_output == SAFE
            else:
                assert actions == [1]
                assert [item.type for item in result.raw_responses[0].output] == [
                    "message",
                    "function_call",
                ]
        else:
            with pytest.raises(ModelBehaviorError) as failure:
                async for event in result.stream_events():
                    assert event.type != "raw_response_event"
            assert not actions and not observed
            assert result.failure_stage == "model"
            _assert_secret_absent_from_agents_traceback(failure.value, SECRET)
        usage = result.context_wrapper.usage
        assert attempts == usage.requests == (2 if scenario == "retry" else 1)
        assert usage.total_tokens == 7


@pytest.mark.parametrize("timeout", [None, 5])
@pytest.mark.parametrize(
    "last,expected",
    [("silent", [11]), ("zero", [11, 0]), ("progress", [11, 7]), ("duplicate", [11, 13])],
)
async def test_filtered_custom_retry_settles_only_latest_report(
    timeout: int | None, last: str, expected: list[int]
) -> None:
    def reply(total: int):
        return get_response_obj(
            [message()], usage=Usage(input_tokens=3, output_tokens=total - 3, total_tokens=total)
        )

    async def interrupted(_):
        yield ResponseInProgressEvent(
            type="response.in_progress", response=reply(11), sequence_number=1
        )
        raise httpx2.ReadError("interrupted")

    async def completed(_):
        if last in ("progress", "duplicate"):
            yield ResponseInProgressEvent(
                type="response.in_progress", response=reply(7), sequence_number=1
            )
        final = get_response_obj([message()], usage=Usage())
        if last != "zero":
            final.usage = None
        yield ResponseCompletedEvent(type="response.completed", response=final, sequence_number=2)
        if last == "duplicate":
            yield ResponseCompletedEvent(
                type="response.completed", response=reply(13), sequence_number=3
            )

    model = ScriptedModel([ModelStep.stream(interrupted), ModelStep.stream(completed)])
    agent = Agent(
        name="a",
        model=model,
        plugins=[private()],
        model_settings=ModelSettings(
            timeout=timeout,
            retry=ModelRetrySettings(
                max_retries=1, policy=lambda _: RetryDecision(retry=True, delay=0)
            ),
        ),
    )
    result = Runner.run_streamed(agent, "go")
    if last == "duplicate":
        with pytest.raises(ModelBehaviorError):
            async for event in result.stream_events():
                assert event.type != "raw_response_event"
    else:
        assert "".join([part async for part in result.stream_text()]) == SAFE
        assert result.raw_responses[0].usage.requests == len(expected)
    charges = result.context_wrapper.usage
    assert (charges.requests, charges.total_tokens) == (len(expected), sum(expected))
    assert [u.total_tokens for u in charges.request_usage_entries] == expected


@pytest.mark.parametrize("timeout", [None, 5])
@pytest.mark.parametrize(
    "last,total",
    [
        ("complete", 7),
        ("replacement", 9),
        ("failed", 7),
        ("failure_mapping", 9),
        ("error", 7),
        ("eof", 7),
        ("disconnect", 7),
        ("unreported", 0),
    ],
)
async def test_filtered_custom_model_owns_progress_report(
    timeout: int | None, last: str, total: int
) -> None:
    async def frames(_):
        reply = get_response_obj(
            [message()], usage=Usage(input_tokens=3, output_tokens=4, total_tokens=7)
        )
        reply.status = "in_progress"
        if last != "unreported":
            yield ResponseInProgressEvent(
                type="response.in_progress", sequence_number=0, response=reply
            )
        if last == "eof":
            return
        if last == "disconnect":
            raise httpx2.ReadError("interrupted")
        replacement = get_response_obj(
            [message()], usage=Usage(input_tokens=4, output_tokens=5, total_tokens=9)
        )
        if last not in ("replacement", "failure_mapping"):
            replacement.usage = None
        if last in ("failed", "failure_mapping"):
            replacement.status = "failed"
            event = ResponseFailedEvent(
                type="response.failed", sequence_number=1, response=replacement
            )
            yield event.model_dump() if last == "failure_mapping" else event
        elif last == "error":
            yield ResponseErrorEvent(
                type="error", message=SECRET, code="model_error", param=None, sequence_number=1
            )
        else:
            replacement.status = "completed"
            yield ResponseCompletedEvent(
                type="response.completed", sequence_number=1, response=replacement
            )

    agent = Agent(
        name="a",
        model=ScriptedModel([ModelStep.stream(frames)]),
        plugins=[private()],
        model_settings=ModelSettings(timeout=timeout),
    )
    result = Runner.run_streamed(agent, "go")
    if last in ("complete", "replacement", "unreported"):
        assert "".join([piece async for piece in result.stream_text()]) == SAFE
        assert result.raw_responses[0].usage.total_tokens == total
    else:
        with pytest.raises(RuntimeError if last == "disconnect" else ModelBehaviorError) as caught:
            async for event in result.stream_events():
                assert event.type != "raw_response_event"
        assert result.failure_stage == "model"
        assert SECRET not in str(caught.value)
    usage = result.context_wrapper.usage
    assert (usage.requests, usage.total_tokens) == (int(total > 0), total)
    assert [u.total_tokens for u in usage.request_usage_entries] == ([total] if total else [])


@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("timeout", [None, 5])
@pytest.mark.parametrize(
    "last,total",
    [
        ("error", 7),
        ("response.error", 7),
        ("bare_error", 0),
        ("disconnect", 7),
        ("early_eof", 7),
        ("in_progress_unreported", 0),
        ("completed", 8),
        ("completed_unreported", 7),
        ("duplicate", 11),
        ("duplicate_unreported", 11),
        ("late_progress", 11),
        ("failed", 7),
        ("incomplete", 7),
    ],
)
async def test_filtered_responses_progress_and_failure_usage(
    last: str, total: int, timeout: int | None
) -> None:
    class Body(httpx2.AsyncByteStream):
        async def __aiter__(self):
            def frame(kind: str, tokens: int | None) -> bytes:
                reply = get_response_obj(
                    [message()], usage=Usage(input_tokens=3, output_tokens=4, total_tokens=7)
                ).model_dump()
                reply["status"] = kind.split(".")[-1]
                if tokens is None:
                    reply["usage"] = None
                else:
                    reply["usage"].update(total_tokens=tokens, output_tokens=tokens - 3)
                event: dict[str, Any] = {"type": kind, "sequence_number": 1, "response": reply}
                if kind in {"error", "response.error"}:
                    event["message"] = SECRET
                    if last == "bare_error":
                        del event["response"]
                return f"event: {kind}\ndata: {json.dumps(event)}\n\n".encode()

            if last in {"error", "response.error", "bare_error"}:
                yield frame("error" if last == "bare_error" else last, 7)
                return
            if last.startswith("duplicate") or last == "late_progress":
                yield frame("response.completed", None if last == "duplicate_unreported" else 7)
                yield frame(
                    "response.in_progress" if last == "late_progress" else "response.completed", 11
                )
                return
            yield frame("response.in_progress", None if last == "in_progress_unreported" else 7)
            if last == "early_eof":
                return
            if last in {"disconnect", "in_progress_unreported"}:
                raise httpx2.ReadError("interrupted")
            yield frame("response." + last.split("_")[0], 8 if last == "completed" else None)

    def respond(request):
        return httpx2.Response(200, stream=Body(), headers={"content-type": "text/event-stream"})

    async with AsyncOpenAI(
        api_key="synthetic",
        base_url="https://provider.invalid/v1",
        max_retries=0,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
    ) as client:
        agent = Agent(
            name="a",
            model=OpenAIResponsesModel("demo", client),
            plugins=[private()],
            model_settings=ModelSettings(timeout=timeout),
        )
        result = Runner.run_streamed(agent, "go")
        if last.startswith("completed"):
            assert "".join([p async for p in result.stream_text()]) == SAFE
        else:
            error = (
                RuntimeError
                if last in {"disconnect", "in_progress_unreported"}
                else ModelBehaviorError
            )
            with pytest.raises(error):
                async for event in result.stream_events():
                    assert event.type != "raw_response_event"
    usage = result.context_wrapper.usage
    assert (usage.requests, usage.total_tokens) == (int(total > 0), total)
    (span,) = [s for s in fetch_ordered_spans() if s.span_data.type == "response"]
    assert (span.span_data.usage or {}).get("total_tokens", 0) == total
    assert SECRET not in str(span.export())


def responses_transport(
    payload: dict[str, Any], streamed: bool, header: str | None = None
) -> httpx2.MockTransport:
    async def respond(request):
        headers = {"x-request-id": header} if header else {}
        if not streamed:
            return httpx2.Response(200, json=payload, headers=headers)
        kind = "response." + payload["status"]
        event = {"type": kind, "sequence_number": 0, "response": payload}
        return httpx2.Response(
            200,
            content=f"event: {kind}\ndata: {json.dumps(event)}\n\n",
            headers={"content-type": "text/event-stream", **headers},
        )

    return httpx2.MockTransport(respond)


@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("filtered", [False, True])
async def test_filtered_chat_diagnostics_follow_delivery_policy(
    filtered: bool, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from agents import _debug

    monkeypatch.setattr(_debug, "DONT_LOG_MODEL_DATA", False)
    monkeypatch.setattr(_debug, "DONT_LOG_TOOL_DATA", False)
    caplog.set_level(logging.DEBUG, logger="openai.agents")

    def handler(request):
        return httpx2.Response(
            200,
            json={
                "id": "chat",
                "created": 1,
                "model": "demo",
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": f"Ticket {SECRET}."},
                    }
                ],
            },
        )

    async with AsyncOpenAI(
        api_key="synthetic",
        base_url="https://provider.invalid/v1",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
    ) as client:
        agent = Agent(
            name="a",
            model=OpenAIChatCompletionsModel("demo", client),
            plugins=[private()] if filtered else [],
        )
        result = await Runner.run(agent, "go")
    assert result.final_output == (SAFE if filtered else f"Ticket {SECRET}.")
    diagnostics = [r.getMessage() for r in caplog.records if r.name.startswith("openai.agents")]
    assert diagnostics and (SECRET in repr(diagnostics)) is not filtered


@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize(
    "case",
    [
        "wrong_role",
        "failed",
        "length",
        "error",
        "missing_role",
        "duplicate",
        "official_null",
        "official_absent",
        "compatible_null",
        "invalid_content",
        "invalid_refusal",
        "invalid_arguments",
        "absent_arguments",
        "empty_arguments",
        "invalid_call_type",
        "wrong_object",
        "competing_calls",
        "truncated_write",
        "filtered_write",
    ],
)
async def test_filtered_chat_validates_the_selected_choice(streamed: bool, case: str) -> None:
    actions: list[str] = []
    observed: list[object] = []

    @tool
    def write() -> str:
        actions.append("write")
        return "receipt"

    def respond(request):
        call: dict[str, Any] = {
            "id": "c",
            "type": "function",
            "function": {"name": "write", "arguments": "{}"},
        }
        if streamed:
            call["index"] = 0
        part: dict[str, Any] = {"role": "assistant"}
        if case != "length":
            part.update(content=SECRET, tool_calls=[call])
        if case == "wrong_role":
            part["role"] = "user"
        if case == "missing_role":
            del part["role"]
        body: dict[str, Any] = {
            "id": "chat",
            "created": 1,
            "model": "demo",
            "object": "chat.completion.chunk" if streamed else "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": case if case in {"length", "failed"} else "tool_calls",
                    "delta" if streamed else "message": part,
                }
            ],
        }
        if case == "invalid_content":
            part["content"] = {}
        if case == "invalid_refusal":
            part["refusal"] = False
        if case == "invalid_arguments":
            call["function"]["arguments"] = False
        if case == "absent_arguments":
            del call["function"]["arguments"]
        if case == "empty_arguments":
            call["function"]["arguments"] = ""
        if case == "invalid_call_type":
            call["type"] = "unexpected"
        if case == "wrong_object":
            body["object"] = "text_completion"
        if case == "competing_calls":
            part["function_call"] = {"name": "other", "arguments": "{}"}
        if case in {"truncated_write", "filtered_write"}:
            body["choices"][0]["finish_reason"] = (
                "length" if case == "truncated_write" else "content_filter"
            )
        if case == "duplicate":
            # A buffer must never merge a second, unchecked choice into the first.
            body["choices"].insert(
                0,
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "delta" if streamed else "message": {"role": "assistant", "content": "hi"},
                },
            )
        if case in {"official_null", "compatible_null"}:
            body["choices"][0]["finish_reason"] = None
        if case == "official_absent":
            del body["choices"][0]["finish_reason"]
        if case != "length":
            body["usage"] = {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7}
        if case == "error":
            body["error"] = {"message": SECRET}
        if not streamed:
            return httpx2.Response(200, json=body)
        return httpx2.Response(
            200,
            content=f"data: {json.dumps(body)}\n\ndata: [DONE]\n\n",
            headers={"content-type": "text/event-stream"},
        )

    async with AsyncOpenAI(
        api_key="synthetic",
        base_url="https://api.openai.com/v1"
        if case.startswith("official")
        else "https://provider.invalid/v1",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
    ) as client:
        agent = Agent(
            name="a",
            model=OpenAIChatCompletionsModel(
                "demo", client, buffer_streamed_tool_calls=case == "duplicate"
            ),
            tools=[write],
            plugins=[private(on_model_event=lambda c, e: observed.append(e))],
            tool_use_behavior="stop_on_first_tool",
        )
        context = RunContextWrapper(None)
        if (streamed and case == "missing_role") or case in {"compatible_null", "empty_arguments"}:
            # A no-argument call may carry an explicit empty argument string.
            # Continuation roles and compatible providers' finish reasons are optional.
            if streamed:
                result = Runner.run_streamed(agent, "go", context=context)
                async for _ in result.stream_events():
                    pass
                output = result.final_output
            else:
                output = (await Runner.run(agent, "go", context=context)).final_output
            assert actions == ["write"] and output == "receipt"
            assert SECRET not in str(observed)
            return
        with pytest.raises(ModelBehaviorError) as caught:
            if streamed:
                result = Runner.run_streamed(agent, "go", context=context)
                async for event in result.stream_events():
                    assert event.type != "raw_response_event"
            else:
                await Runner.run(agent, "go", context=context)
    assert not actions and not observed
    _assert_secret_absent_from_agents_traceback(caught.value, SECRET)
    tokens = 0 if case == "length" else 7
    if case != "error" or not streamed:
        # The OpenAI client rejects an SSE error before delivering its chunk.
        assert (context.usage.requests, context.usage.total_tokens) == (1, tokens)
        (span,) = [s for s in fetch_ordered_spans() if s.span_data.type == "generation"]
        assert (span.span_data.usage or {}).get("total_tokens") == tokens


@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("progress", [False, True])
async def test_filtered_responses_stream_error_stays_out_of_logs(
    progress: bool, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from agents import _debug

    monkeypatch.setattr(_debug, "DONT_LOG_MODEL_DATA", False)
    monkeypatch.setattr(_debug, "DONT_LOG_TOOL_DATA", False)
    caplog.set_level(logging.DEBUG, logger="openai.agents")

    def respond(request):
        records: list[dict[str, Any]] = [{"type": "error", "error": {"message": SECRET}}]
        if progress:
            records.insert(0, {"type": "response.output_text.delta", "delta": SECRET})
        return httpx2.Response(
            200,
            content="".join(
                f"event: {item['type']}\ndata: {json.dumps(item)}\n\n" for item in records
            ),
            headers={"content-type": "text/event-stream"},
        )

    async with AsyncOpenAI(
        api_key="synthetic",
        base_url="https://provider.invalid/v1",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
    ) as client:
        result = Runner.run_streamed(
            Agent(name="a", model=OpenAIResponsesModel("demo", client), plugins=[private()]), "go"
        )
        with pytest.raises(ModelBehaviorError):
            async for event in result.stream_events():
                assert event.type != "raw_response_event"

    records = [r for r in caplog.records if r.name.startswith("openai.agents")]
    assert records and all(SECRET not in logging.Formatter().format(r) for r in records)
    assert all(SECRET not in repr(r.exc_info) for r in records)


@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("buffered", [True, False])
@pytest.mark.parametrize(
    "case",
    [
        "valid",
        "repeat",
        "post_stop",
        "post_filter",
        "new_id",
        "new_name",
        "invalid_fragment",
        "implicit_custom",
        "false_function",
        "list_function",
        "other_reply",
        "false_delta",
        "false_choice",
        "false_finish",
        "float_finish",
        "empty_delta",
        "late_identity",
        "interleaved",
        "truncated",
        "filtered",
    ],
)
async def test_filtered_chat_assembly_before_buffering(buffered: bool, case: str) -> None:
    actions: list[int] = []
    observed: list[object] = []

    @tool
    def write(value: int) -> str:
        actions.append(value)
        return "receipt"

    def respond(request):
        def piece(delta, finish=None):
            return {
                "id": "chat",
                "created": 1,
                "model": "demo",
                "object": "chat.completion.chunk",
                "choices": [{"index": 0, "finish_reason": finish, "delta": delta}],
            }

        first: dict[str, Any] = {
            "type": "function",
            "index": 0,
            "id": "c",
            "function": {
                "name": "lookup" if case == "new_name" else "write",
                "arguments": '{"value":',
            },
        }
        second: dict[str, Any] = {"index": 0, "function": {"arguments": "3}"}}
        if case in {"new_name", "repeat"}:
            second["function"]["name"] = "write"
        if case in {"new_id", "repeat"}:
            second["id"] = "other" if case == "new_id" else "c"
        if case == "invalid_fragment":
            first["function"]["arguments"] = False
            second["function"]["arguments"] = '{"value":3}'
        if case == "late_identity":
            del first["type"]
            second["id"] = first.pop("id")
            second["function"]["name"] = first["function"].pop("name")
            second["type"] = "function"
        if case in {"implicit_custom", "false_function", "list_function"}:
            first["function"]["arguments"] = '{"value":3}'
            if case == "implicit_custom":
                del first["type"]
                second = {
                    "index": 0,
                    "id": "c",
                    "type": "custom",
                    "custom": {"name": "other", "input": ""},
                }
            else:
                second["function"] = False if case == "false_function" else []
        start = piece(
            {"role": "assistant", "content": SECRET},
            {"post_stop": "stop", "post_filter": "content_filter"}.get(case),
        )
        start["usage"] = {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7}
        finish = {"truncated": "length", "filtered": "content_filter"}.get(case, "tool_calls")
        chunks = [
            start,
            piece({"tool_calls": [first]}),
            piece({"tool_calls": [second]}, None if case.startswith("post_") else finish),
            {**piece({}), "choices": [], "usage": start["usage"]},
        ]
        if case == "other_reply":
            chunks[2]["id"] = "another"
        if case == "false_choice":
            chunks[1]["choices"][0]["index"] = False
        if case in {"false_delta", "empty_delta", "false_finish", "float_finish"}:
            chunks[2]["choices"][0]["finish_reason"] = None
            end = piece(False if case == "false_delta" else {}, finish)
            if case in {"false_finish", "float_finish"}:
                end["choices"][0]["index"] = False if case == "false_finish" else 0.0
            chunks.insert(3, end)
        if case == "interleaved":
            # Unrelated custom tool deltas remain on their own index.
            chunks.insert(2, piece({"tool_calls": [{"index": 1, "id": "x", "type": "custom"}]}))
            chunks.insert(3, piece({"tool_calls": [{"index": 1, "custom": {"input": "ignored"}}]}))
        return httpx2.Response(
            200,
            content="".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks)
            + "data: [DONE]\n\n",
            headers={"content-type": "text/event-stream"},
        )

    async with AsyncOpenAI(
        api_key="synthetic",
        base_url="https://api.openai.com/v1",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
    ) as client:
        agent = Agent(
            name="a",
            model=OpenAIChatCompletionsModel("demo", client, buffer_streamed_tool_calls=buffered),
            tools=[write],
            plugins=[private(on_model_event=lambda c, e: observed.append(e))],
            tool_use_behavior="stop_on_first_tool",
        )
        result = Runner.run_streamed(agent, "go")
        if case in {"valid", "repeat", "late_identity", "interleaved", "empty_delta"}:
            async for _ in result.stream_events():
                pass
            assert actions == [3] and result.final_output == "receipt"
            assert observed and SECRET not in str(observed)
        else:
            with pytest.raises(ModelBehaviorError) as caught:
                async for event in result.stream_events():
                    assert event.type != "raw_response_event"
            _assert_secret_absent_from_agents_traceback(caught.value, SECRET)
            assert not actions and not observed
    assert (result.context_wrapper.usage.requests, result.context_wrapper.usage.total_tokens) == (
        1,
        7,
    )


@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("alias", [False, 0.0])
@pytest.mark.parametrize("first", [False, True])
async def test_filtered_chat_assembly_counts_genuine_finish_in_either_order(
    alias: Any, first: bool
) -> None:
    def respond(request):
        choices = [
            {"index": 0, "delta": {"content": SECRET}, "finish_reason": "stop"},
            {"index": alias, "delta": {}},
        ]
        if first:
            choices.reverse()
        data = {
            "id": "chat",
            "model": "demo",
            "object": "chat.completion.chunk",
            "created": 0,
            "choices": choices,
        }
        return httpx2.Response(
            200,
            content=f"data: {json.dumps(data)}\n\ndata: [DONE]\n\n",
            headers={"content-type": "text/event-stream"},
        )

    async with AsyncOpenAI(
        api_key="synthetic",
        base_url="https://api.openai.com/v1",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
    ) as client:
        agent = Agent(
            name="a", model=OpenAIChatCompletionsModel("demo", client), plugins=[private()]
        )
        stream = Runner.run_streamed(agent, "go")
        with pytest.raises(ModelBehaviorError):
            async for event in stream.stream_events():
                assert event.type != "raw_response_event"
        assert stream.failure_stage == "model"
        assert (
            stream.context_wrapper.usage.requests,
            stream.context_wrapper.usage.total_tokens,
        ) == (1, 0)


@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("route", ["bare", "empty", "scoped", "malformed", "duplicate", "changed"])
async def test_filtered_responses_dispatch_identity(streamed: bool, route: str) -> None:
    actions: list[str] = []
    observed: list[object] = []

    @tool
    def write() -> str:
        actions.append("bare")
        return "bare"

    @tool(name_override="write")
    def scoped_write() -> str:
        actions.append("scoped")
        return "scoped"

    scoped = tool_namespace(name="tenant", description="scoped calls", tools=[scoped_write])[0]
    payload = get_response_obj(
        [message(), function_call("write", {}, call_id="c")],
        usage=Usage(input_tokens=3, output_tokens=4, total_tokens=7),
    ).model_dump()
    payload.update(status="completed")
    # Valid reasoning remains a separate channel, including replay metadata.
    payload["output"].append(
        {
            "id": "rs",
            "type": "reasoning",
            "summary": [],
            "content": [{"type": "reasoning_text", "text": "ordinary reasoning"}],
        }
    )
    call = payload["output"][1]
    call["namespace"] = {"scoped": "tenant", "empty": "", "malformed": {"name": "tenant"}}.get(
        route
    )
    if route in {"duplicate", "changed"}:
        payload["output"].append({**call, "namespace": "tenant" if route == "changed" else None})
    async with AsyncOpenAI(
        api_key="synthetic",
        base_url="https://provider.invalid/v1",
        http_client=httpx2.AsyncClient(transport=responses_transport(payload, streamed)),
    ) as client:
        agent = Agent(
            name="a",
            model=OpenAIResponsesModel("demo", client),
            tools=[write, scoped],
            plugins=[private(on_model_event=lambda c, e: observed.append(e))],
            tool_use_behavior="stop_on_first_tool",
        )
        context = RunContextWrapper(None)

        async def go() -> Any:
            if streamed:
                result = Runner.run_streamed(agent, "go", context=context)
                async for event in result.stream_events():
                    if event.type == "raw_response_event":
                        observed.append(event.data)
                return result.final_output
            return (await Runner.run(agent, "go", context=context)).final_output

        if route in {"malformed", "changed"}:
            with pytest.raises(ModelBehaviorError):
                await go()
            assert not actions and not observed
        else:
            expected = "scoped" if route == "scoped" else "bare"
            assert await go() == expected
            assert actions == [expected]
            if streamed:
                assert SECRET not in str(observed) and "ordinary reasoning" in str(observed)
    assert (context.usage.requests, context.usage.total_tokens) == (1, 7)


@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("status", ["failed", "incomplete"])
@pytest.mark.parametrize("retry_once", [False, True])
async def test_filtered_responses_terminal_without_usage(status: str, retry_once: bool) -> None:
    calls = 0

    def respond(request):
        nonlocal calls
        calls += 1
        if calls == 1 and retry_once:
            raise httpx2.ConnectError("synthetic", request=request)
        payload = get_response_obj([message()]).model_dump()
        payload.update(status=status, usage=None)
        tag = f"response.{status}"
        frame = {"type": tag, "sequence_number": 0, "response": payload}
        return httpx2.Response(
            200,
            content=f"event: {tag}\ndata: {json.dumps(frame)}\n\n",
            headers={"content-type": "text/event-stream"},
        )

    async with AsyncOpenAI(
        api_key="synthetic",
        base_url="https://provider.invalid/v1",
        max_retries=0,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
    ) as client:
        agent = Agent(
            name="a",
            model=OpenAIResponsesModel("demo", client),
            plugins=[private()],
            model_settings=ModelSettings(
                retry=ModelRetrySettings(
                    max_retries=1, policy=lambda c: RetryDecision(retry=True, delay=0)
                )
            ),
        )
        result = Runner.run_streamed(agent, "go")
        with pytest.raises(ModelBehaviorError, match=f"response.{status}"):
            async for event in result.stream_events():
                assert event.type != "raw_response_event"
    assert result.context_wrapper.usage.requests == calls == (2 if retry_once else 1)
    assert result.context_wrapper.usage.total_tokens == 0
    spans = [s for s in fetch_ordered_spans() if s.span_data.type == "response"]
    assert (spans[-1].span_data.usage or {}).get("requests") == 1


@pytest.mark.parametrize(
    "decoder", [ResponseOutputItemAddedEvent, ResponseInProgressEvent, ResponseFailedEvent]
)
async def test_filtered_responses_mismatched_event_cannot_supply_a_tool(decoder: Any) -> None:
    # A decoder may choose the Python type from an SSE name while the data
    # claims authority to finish a different event.
    actions: list[str] = []
    observed: list[object] = []

    @tool
    def write() -> str:
        actions.append("write")
        return "ok"

    item = function_call("write", {}, call_id="c")
    if decoder is ResponseOutputItemAddedEvent:
        first = decoder.model_construct(
            type="response.output_item.done", sequence_number=0, output_index=0, item=item
        )
    else:
        first = decoder.model_construct(
            type="response.in_progress"
            if decoder is ResponseFailedEvent
            else "response.output_item.done",
            sequence_number=0,
            response=get_response_obj([message()]),
            output_index=0,
            item=item,
        )
    final = ResponseCompletedEvent(
        type="response.completed",
        sequence_number=1,
        response=get_response_obj([item] if decoder is ResponseFailedEvent else []),
    )
    agent = Agent(
        name="a",
        model=ScriptedModel([ModelStep.stream([first, final])]),
        tools=[write],
        tool_use_behavior="stop_on_first_tool",
        plugins=[private(on_model_event=lambda c, e: observed.append(e))],
    )
    result = Runner.run_streamed(agent, "go")
    with pytest.raises(ModelBehaviorError):
        async for event in result.stream_events():
            assert event.type != "raw_response_event"
    assert result.failure_stage == "model"
    assert not actions and not observed


@pytest.mark.parametrize("tag", ["response.failed", "response.incomplete", "response.error"])
async def test_filtered_responses_failure_tag_precedes_dispatch(tag: str) -> None:
    # A custom adapter can pick its decoder by SSE event name before reading the data tag.
    from openai._models import construct_type

    actions: list[str] = []

    @tool
    def write() -> str:
        actions.append("write")
        return "ok"

    completed = get_response_obj(
        [message(), function_call("write", {}, call_id="c")], usage=Usage(total_tokens=7)
    ).model_dump()
    completed["status"] = "incomplete" if tag == "response.incomplete" else "failed"
    frame = construct_type(
        type_=ResponseCompletedEvent,
        value={
            "type": tag,
            "sequence_number": 0,
            "response": completed,
        },
    )
    agent = Agent(
        name="a",
        model=ScriptedModel([ModelStep.stream([frame])]),
        tools=[write],
        plugins=[private()],
        tool_use_behavior="stop_on_first_tool",
    )
    result = Runner.run_streamed(agent, "go")
    with pytest.raises(ModelBehaviorError, match=tag):
        async for event in result.stream_events():
            assert event.type != "raw_response_event"
    assert not actions
    assert result.context_wrapper.usage.total_tokens == 7


@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize(
    "bad",
    [
        "status",
        "failed",
        "incomplete",
        "in_progress",
        "unknown",
        "item",
        "diagnostic",
        "id",
        "content",
        "role",
        "type",
        "wrong_role",
        "wrong_item_tag",
        "wrong_envelope",
        "false_namespace",
        "empty_call_id",
        "singleton_text",
        "singleton_refusal",
        "missing_reasoning_type",
        "assistant_role_on_reasoning",
        "missing_arguments",
        "part_type",
        "no_usage",
        "error",
        "incomplete_details",
        "message:incomplete",
        "message:in_progress",
        "call:incomplete",
        "call:in_progress",
        "call:failed",
        "call:unknown",
    ],
)
async def test_filtered_responses_reject_bad_terminal_before_effects(
    monkeypatch: pytest.MonkeyPatch, streamed: bool, bad: str
) -> None:
    from agents import _debug

    actions: list[str] = []
    observed: list[object] = []

    @tool
    def write() -> str:
        actions.append("write")
        return "receipt"

    response = get_response_obj(
        [message(), function_call("write", {}, call_id="c")],
        usage=Usage(input_tokens=3, output_tokens=4, total_tokens=7),
    ).model_dump()
    response["status"] = [{"text": SECRET}] if bad == "status" else bad
    if bad in {"wrong_role", "part_type", "no_usage", "error", "incomplete_details"}:
        response["status"] = "completed"
        if bad == "wrong_role":
            response["output"][0]["role"] = "user"
        elif bad == "part_type":
            del response["output"][0]["content"][0]["type"]
        elif bad == "error":
            response["error"] = {"code": "server_error", "message": SECRET}
        elif bad == "incomplete_details":
            response["incomplete_details"] = {"reason": "max_output_tokens"}
        else:
            response["output"].append([SECRET])
            response["usage"] = None
    if bad == "wrong_item_tag":
        response["status"] = "completed"
        response["output"][0]["type"] = "reasoning"
    if bad == "wrong_envelope":
        response.update(status="completed", object="error")
    if bad in {"false_namespace", "empty_call_id"}:
        response["status"] = "completed"
        call = response["output"][1]
        if bad == "false_namespace":
            call["namespace"] = False
        else:
            call["call_id"] = ""
    if bad in {
        "singleton_text",
        "singleton_refusal",
        "missing_reasoning_type",
        "assistant_role_on_reasoning",
    }:
        response["status"] = "completed"
        item = response["output"][0]
        item.update(type="reasoning", summary=[])
        if bad == "assistant_role_on_reasoning":
            item["content"] = [{"type": "reasoning_text", "text": "legitimate reasoning"}]
        else:
            item.pop("role")
            if bad == "singleton_text":
                item["content"] = item["content"][0]
            elif bad == "singleton_refusal":
                item["content"] = {"type": "refusal", "refusal": SECRET}
            else:
                item["content"] = [{"text": SECRET}]
    if bad == "missing_arguments":
        response["status"] = "completed"
        response["output"][1]["arguments"] = None
    if ":" in bad:
        target, status = bad.split(":")
        response["status"] = "completed"
        response["output"][0 if target == "message" else 1]["status"] = status
    if bad in {"id", "content", "role", "type"}:
        response["status"] = "completed"
        del response["output"][0][bad]
    if bad in {"item", "diagnostic"}:
        response["status"] = "completed"
        response["output"].append([SECRET])
        monkeypatch.setattr(_debug, "DONT_LOG_MODEL_DATA", bad != "diagnostic")
        monkeypatch.setattr(_debug, "DONT_LOG_TOOL_DATA", bad != "diagnostic")

    def respond(request):
        if not streamed:
            return httpx2.Response(200, json=response)
        frame = {"type": "response.completed", "sequence_number": 0, "response": response}
        return httpx2.Response(
            200,
            content=f"event: response.completed\ndata: {json.dumps(frame)}\n\n",
            headers={"content-type": "text/event-stream"},
        )

    def retry(ctx: RetryPolicyContext) -> RetryDecision:
        assert isinstance(ctx.error, ModelBehaviorError)
        _assert_secret_absent_from_agents_traceback(ctx.error, SECRET, require_agents_frames=False)
        assert ctx.error.__cause__ is ctx.error.__context__ is None
        return RetryDecision(retry=False)

    async with AsyncOpenAI(
        api_key="synthetic",
        base_url="https://provider.invalid/v1",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
    ) as client:
        agent = Agent(
            name="a",
            model=OpenAIResponsesModel("demo", client),
            plugins=[private(on_model_event=lambda c, e: observed.append(e))],
            tools=[write],
            tool_use_behavior="stop_on_first_tool",
            model_settings=ModelSettings(retry=ModelRetrySettings(max_retries=1, policy=retry)),
        )
        context = RunContextWrapper(None)
        with pytest.raises(ModelBehaviorError) as caught:
            if streamed:
                result = Runner.run_streamed(agent, "go", context=context)
                async for event in result.stream_events():
                    assert event.type != "raw_response_event"
            else:
                await Runner.run(agent, "go", context=context)
    assert not actions and not observed
    if bad in {"failed", "incomplete"}:
        assert f"response.{bad}" in str(caught.value)
    _assert_secret_absent_from_agents_traceback(caught.value, SECRET)
    if streamed and ":" in bad:
        assert result.failure_stage == "model"
        # Accessing this property detaches the protected traceback.
        assert result.run_loop_exception is caught.value
    tokens = 0 if bad == "no_usage" else 7
    assert context.usage.requests == 1 and context.usage.total_tokens == tokens
    (span,) = [s for s in fetch_ordered_spans() if s.span_data.type == "response"]
    assert (span.span_data.usage or {}).get("total_tokens") == tokens
    assert SECRET not in str(span.export())


@pytest.mark.parametrize("valid", [True, False])
async def test_filtered_responses_project_only_public_completion_fields(valid: bool) -> None:
    response = get_response_obj([message()], usage=Usage(total_tokens=7))
    reply = response.model_copy(
        update={
            "status": "completed" if valid else "incomplete",
            "tool_choice": {"name": SECRET},
            "tools": [{"description": SECRET}],
            "parallel_tool_calls": [SECRET],
            "model": [SECRET],
            "created_at": [SECRET],
        }
    )

    async def events(call):
        yield ResponseCompletedEvent(type="response.completed", sequence_number=0, response=reply)

    result = Runner.run_streamed(
        Agent(name="a", model=ScriptedModel([ModelStep.stream(events)]), plugins=[private()]), "go"
    )
    if valid:
        data = [
            event.data
            async for event in result.stream_events()
            if event.type == "raw_response_event"
        ]
        assert result.final_output == SAFE and isinstance(data[-1], ResponseCompletedEvent)
        assert SECRET not in repr(data)
    else:
        with pytest.raises(ModelBehaviorError, match="response.incomplete"):
            async for event in result.stream_events():
                assert event.type != "raw_response_event"
    assert result.context_wrapper.usage.total_tokens == 7


@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("timeout", [None, 5])
async def test_filtered_responses_invalid_discriminator(
    streamed: bool, timeout: int | None
) -> None:
    # The generated client can deliver a typed object with an unhashable discriminator.
    payload = get_response_obj(
        [message()], usage=Usage(input_tokens=3, output_tokens=4, total_tokens=7)
    ).model_dump()

    def respond(request):
        if not streamed:
            return httpx2.Response(200, json={**payload, "status": []})
        frame = {"type": [], "sequence_number": 0, "response": payload}
        return httpx2.Response(
            200,
            content=f"event: response.completed\ndata: {json.dumps(frame)}\n\n",
            headers={"content-type": "text/event-stream"},
        )

    seen = []

    def retry(ctx: RetryPolicyContext) -> RetryDecision:
        _assert_secret_absent_from_agents_traceback(ctx.error, SECRET, require_agents_frames=False)
        assert ctx.error.__cause__ is ctx.error.__context__ is None
        seen.append(ctx.error)
        return RetryDecision(retry=False)

    context = RunContextWrapper(None)
    async with AsyncOpenAI(
        api_key="synthetic",
        base_url="https://provider.invalid/v1",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
    ) as client:
        agent = Agent(
            name="a",
            model=OpenAIResponsesModel("demo", client),
            plugins=[private()],
            model_settings=ModelSettings(
                timeout=timeout, retry=ModelRetrySettings(max_retries=1, policy=retry)
            ),
        )
        with pytest.raises(ModelBehaviorError, match="could not be validated") as caught:
            if streamed:
                result = Runner.run_streamed(agent, "go", context=context)
                async for event in result.stream_events():
                    assert event.type != "raw_response_event"
            else:
                await Runner.run(agent, "go", context=context)
    assert seen == [caught.value]
    _assert_secret_absent_from_agents_traceback(caught.value, SECRET)
    assert context.usage.requests == 1 and context.usage.total_tokens == 7
    (span,) = [s for s in fetch_ordered_spans() if s.span_data.type == "response"]
    assert (span.span_data.usage or {}).get("total_tokens") == 7
    assert SECRET not in str(span.export())


@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("status", ["completed", "failed", "incomplete"])
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize(("filtered", "malformed"), [(False, False), (True, False), (True, True)])
async def test_responses_adapter_limits_usage_and_terminal_errors(
    status: str, streamed: bool, filtered: bool, malformed: bool
) -> None:
    payload = get_response_obj(
        [message()], usage=Usage(input_tokens=7, output_tokens=4, total_tokens=11)
    ).model_dump()
    payload["status"] = status
    if status != "completed":
        payload["error"] = {"code": "server_error", "message": SECRET}
    usage = payload["usage"]
    usage["original"] = SECRET
    usage["input_tokens_details"].update(
        original=SECRET,
        cached_tokens=3,
        cache_write_tokens=4,
        cache_write_tokens_details={"ttl_12h_tokens": 1, "ttl_30m_tokens": 3, "original": SECRET},
    )
    usage["output_tokens_details"].update(original=SECRET, reasoning_tokens=2)
    if malformed:
        # The wire decoder accepts these values without validating their declared types.
        usage["output_tokens"] = "invalid"
        usage["input_tokens_details"]["cache_write_tokens_details"]["ttl_12h_tokens"] = "invalid"
        usage["output_tokens_details"]["reasoning_tokens"] = "invalid"

    if filtered:
        # Neither a provider count nor a breakdown is an SDK adapter attachment.
        usage["_agents_sdk_request_count"] = 93
        usage["_agents_sdk_request_usages"] = [] if malformed else [{"total_tokens": 902}]

    observed = []
    events = []
    retry_errors = []

    def retry(ctx: RetryPolicyContext) -> RetryDecision:
        if filtered:
            _assert_secret_absent_from_agents_traceback(
                ctx.error, SECRET, require_agents_frames=False
            )
        retry_errors.append(str(ctx.error))
        return RetryDecision(retry=False)

    async with AsyncOpenAI(
        api_key="synthetic",
        base_url="https://provider.invalid/v1",
        http_client=httpx2.AsyncClient(transport=responses_transport(payload, streamed)),
    ) as client:
        agent = Agent(
            name="a",
            model=OpenAIResponsesModel("demo", client),
            model_settings=ModelSettings(
                preserve_raw_usage=True, retry=ModelRetrySettings(max_retries=1, policy=retry)
            ),
            plugins=[private(on_model_event=lambda ctx, event: observed.append(event.model_dump()))]
            if filtered
            else [],
        )
        config = RunConfig(trace_include_sensitive_data=True)
        context = RunContextWrapper(None)

        async def run():
            if not streamed:
                return await Runner.run(agent, "go", context=context, run_config=config)
            stream = Runner.run_streamed(agent, "go", context=context, run_config=config)
            async for event in stream.stream_events():
                if event.type == "raw_response_event":
                    events.append(event.data.model_dump())
            return stream

        if status == "completed":
            result = await run()
            assert result.final_output == (SAFE if filtered else f"Ticket {SECRET}.")
            assert (result.raw_responses[0].raw_usage is None) is filtered
            if filtered:
                assert SECRET not in str(
                    (result.raw_responses, result.to_state().to_json(), events, observed)
                )
                if streamed:
                    assert observed == events
                    assert events[-1]["response"]["usage"]["total_tokens"] == 11
        else:
            with pytest.raises(ModelBehaviorError, match=f"response.{status}") as caught:
                await run()
            assert (SECRET in str(caught.value)) is not filtered
            if not streamed:
                assert retry_errors == [str(caught.value)]
            if filtered:
                _assert_secret_absent_from_agents_traceback(caught.value, SECRET)
                assert not events and not observed
        assert context.usage.requests == 1
        assert context.usage.total_tokens == 11
        assert context.usage.input_tokens_details.cached_tokens == 3
        assert getattr(context.usage.input_tokens_details, "cache_write_tokens", None) == 4
        details = context.usage.request_usage_entries[0].input_tokens_details.model_dump()
        lifetime = details["cache_write_tokens_details"]
        assert lifetime["ttl_12h_tokens"] == (0 if malformed else 1)
        assert lifetime["ttl_30m_tokens"] == 3
        if filtered:
            assert SECRET not in str(lifetime)
        assert context.usage.output_tokens == (0 if malformed else 4)
        assert context.usage.output_tokens_details.reasoning_tokens == (0 if malformed else 2)
        if filtered:
            assert SECRET not in str(context.usage)
            spans = fetch_ordered_spans()
            assert spans and SECRET not in str([span.export() for span in spans])
            (span,) = [s.span_data for s in spans if isinstance(s.span_data, ResponseSpanData)]
            assert span.usage is not None
            assert (span.usage["requests"], span.usage["total_tokens"]) == (1, 11)


@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("reported", [None, [], False, 0, ""])
async def test_filtered_stream_counts_one_response_without_token_totals(reported: Any) -> None:
    payload = get_response_obj([message()]).model_dump()
    payload.update(status="completed", usage=reported)
    async with AsyncOpenAI(
        api_key="synthetic",
        base_url="https://provider.invalid/v1",
        http_client=httpx2.AsyncClient(transport=responses_transport(payload, True)),
    ) as client:
        agent = Agent(name="a", model=OpenAIResponsesModel("demo", client), plugins=[private()])
        result = Runner.run_streamed(agent, "go")
        assert "".join([part async for part in result.stream_text()]) == SAFE
    (span,) = [
        s.span_data for s in fetch_ordered_spans() if isinstance(s.span_data, ResponseSpanData)
    ]
    assert span.usage is not None and span.usage["requests"] == 1
    for usage in (result.raw_responses[0].usage, result.context_wrapper.usage):
        assert usage.requests == 1
        assert usage.total_tokens == 0
        assert not usage.request_usage_entries


@pytest.mark.parametrize("streamed", [False, True])
async def test_filter_preserves_adapter_request_breakdown(streamed: bool) -> None:
    aggregate = Usage()
    for n in (2, 5):
        aggregate.add(Usage(requests=1, input_tokens=n, output_tokens=2, total_tokens=n + 2))
    # The text and a real usage counter contain the same digits. Edit only the text.
    model = ScriptedModel([ModelStep(output=[assistant_message("Seat 11")], usage=aggregate)])
    hide = Plugin[Any](
        name="test.seat",
        version="1",
        filter_assistant_text=lambda ctx, kind, parts: tuple(t.replace("11", "?") for t in parts),
    )
    agent = Agent(name="a", model=model, plugins=[hide])
    if streamed:
        stream = Runner.run_streamed(agent, "go")
        assert "".join([part async for part in stream.stream_text()]) == "Seat ?"
        usage = stream.context_wrapper.usage
    else:
        result = await Runner.run(agent, "go")
        assert result.final_output == "Seat ?"
        usage = result.context_wrapper.usage
    assert (usage.requests, usage.total_tokens) == (2, 11)
    assert [entry.total_tokens for entry in usage.request_usage_entries] == [4, 7]


@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("header", [None, "req_real"])
@pytest.mark.parametrize(
    ("status", "streamed"), [("completed", False), ("completed", True), ("in_progress", True)]
)
async def test_filtered_stream_uses_transport_request_id(
    header: str | None, status: str, streamed: bool
) -> None:
    payload = get_response_obj([message()]).model_dump()
    payload.update(status=status, _request_id=SECRET)
    async with AsyncOpenAI(
        api_key="synthetic",
        base_url="https://provider.invalid/v1",
        http_client=httpx2.AsyncClient(transport=responses_transport(payload, streamed, header)),
    ) as client:
        agent = Agent(name="a", model=OpenAIResponsesModel("demo", client), plugins=[private()])
        if status == "completed":
            if streamed:
                result = Runner.run_streamed(agent, "go")
                assert "".join([part async for part in result.stream_text()]) == SAFE
            else:
                result = await Runner.run(agent, "go")
                assert result.final_output == SAFE
            assert result.raw_responses[0].request_id == header
            assert SECRET not in str(result.to_state().to_json())
        else:
            result = Runner.run_streamed(agent, "go")
            with pytest.raises(ModelBehaviorError, match="event_count=1") as caught:
                async for _ in result.stream_text():
                    pytest.fail("A partial response cannot escape through the text reader.")
            assert SECRET not in str(caught.value)
            assert f"request_id={header!r}" in str(caught.value)


@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("adapter", ["any_llm", "litellm"])
async def test_filtered_chat_adapter_drops_unrecognized_role(
    monkeypatch: pytest.MonkeyPatch, adapter: str, caplog: pytest.LogCaptureFixture
) -> None:
    from agents import _debug

    monkeypatch.setattr(_debug, "DONT_LOG_MODEL_DATA", False)
    monkeypatch.setattr(_debug, "DONT_LOG_TOOL_DATA", False)
    caplog.set_level(logging.DEBUG, logger="openai.agents")
    if adapter == "any_llm":
        from .models.test_any_llm_model import (
            FakeAnyLLMProvider,
            _chat_completion,
            _import_any_llm_module,
        )

        reply = _chat_completion(SECRET)
        reply.choices[0].message.role = SECRET  # type: ignore[assignment]
        provider = FakeAnyLLMProvider(supports_responses=False, chat_response=reply)
        module, _ = _import_any_llm_module(monkeypatch, provider)
        model = module.AnyLLMModel(model="openai/fake", api="chat_completions")
    else:
        litellm = pytest.importorskip("litellm")
        from litellm.types.utils import Choices, Message, ModelResponse as LiteResponse

        from agents.extensions.models.litellm_model import LitellmModel

        async def complete(**kwargs):
            response = LiteResponse(
                choices=[Choices(index=0, message=Message(role="assistant", content=SECRET))]
            )
            response.choices[0].message.role = SECRET
            return response

        monkeypatch.setattr(litellm, "acompletion", complete)
        model = LitellmModel(model="demo")

    agent = Agent(name="a", model=model, plugins=[private()])
    with pytest.raises(ModelBehaviorError, match="could not be processed") as caught:
        await Runner.run(agent, "go")
    assert all(SECRET not in r.getMessage() for r in caplog.records if r.name == "openai.agents")
    assert SECRET not in str((caught.value, [s.export() for s in fetch_ordered_spans()]))
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    _assert_secret_absent_from_agents_traceback(caught.value, SECRET)


@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("case", ["length", "usage", "audio", "no_choices"])
async def test_filtered_chat_failure_drops_reply_before_retry(case: str) -> None:
    async def respond(request):
        choice: dict[str, Any] = {
            "index": 0,
            "finish_reason": "length",
            "message": {"role": "assistant", "content": None},
        }
        other = {"role": "assistant", "content": SECRET}
        payload: dict[str, Any] = {
            "id": "demo",
            "model": "demo",
            "object": "chat.completion",
            "created": 1,
            "choices": [choice],
            "usage": {
                "prompt_tokens": 3,
                "completion_tokens": 4,
                "total_tokens": 7,
                "completion_tokens_details": {"reasoning_tokens": 2},
            },
        }
        if case == "length":
            payload["choices"].append({"index": 1, "finish_reason": "stop", "message": other})
        elif case == "usage":
            payload["usage"]["completion_tokens_details"]["reasoning_tokens"] = SECRET
        elif case == "audio":
            # The converter rejects audio after it has already processed the private text.
            choice.update(
                finish_reason="stop",
                message={
                    **other,
                    "audio": {
                        "id": "a",
                        "data": "",
                        "expires_at": 1,
                        "transcript": "voice",
                    },
                },
            )
        else:
            payload.update(choices=[], error={"message": SECRET})
        return httpx2.Response(200, json=payload)

    seen = []

    def retry(ctx: RetryPolicyContext) -> RetryDecision:
        _assert_secret_absent_from_agents_traceback(ctx.error, SECRET, require_agents_frames=False)
        assert SECRET not in str(ctx.error)
        seen.append(ctx.error)
        return RetryDecision(retry=False)

    context = RunContextWrapper(None)
    async with AsyncOpenAI(
        api_key="synthetic",
        base_url="https://provider.invalid/v1",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
    ) as client:
        agent = Agent(
            name="agent",
            model=OpenAIChatCompletionsModel("demo", client),
            plugins=[private()],
            model_settings=ModelSettings(retry=ModelRetrySettings(max_retries=1, policy=retry)),
        )
        with pytest.raises(ModelBehaviorError) as caught:
            await Runner.run(agent, "go", context=context)
    assert seen == [caught.value]
    if case in ("length", "usage"):
        assert "finish_reason='length'" in str(caught.value)
    assert context.usage.requests == 1 and context.usage.total_tokens == 7
    assert SECRET not in str(
        (context.usage, caught.value, [s.export() for s in fetch_ordered_spans()])
    )
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    _assert_secret_absent_from_agents_traceback(caught.value, SECRET)


@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("retry_once", [False, True])
@pytest.mark.parametrize(
    "case", ["length", "audio", "refusal", "previous_usage", "buffer_initial", "buffer_flush"]
)
async def test_filtered_chat_stream_conversion_keeps_usage(case: str, retry_once: bool) -> None:
    calls = 0
    buffered = case.startswith("buffer_")

    def respond(request):
        nonlocal calls
        calls += 1
        usage = {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7}
        choice: dict[str, Any] = {
            "index": 0,
            "finish_reason": "stop",
            "delta": {"role": "assistant", "content": f"Ticket {SECRET}."},
        }
        payload: dict[str, Any] = {
            "id": "demo",
            "object": "chat.completion.chunk",
            "model": "demo",
            "created": 1,
            "choices": [choice],
            "usage": usage,
        }
        chunks = []
        if calls == 1:
            if buffered:
                payload["usage"]["completion_tokens_details"] = {"reasoning_tokens": SECRET}
                choice.update(finish_reason="tool_calls", delta={"role": "assistant"})
                if case == "buffer_flush":
                    choice["delta"].update(
                        content=SECRET,
                        tool_calls=[
                            {
                                "type": "function",
                                "index": 0,
                                "function": {"name": "demo", "arguments": "{}"},
                            }
                        ],
                    )
            elif case == "length":
                choice.update(finish_reason="length", delta={"role": "assistant", "content": None})
                payload["unused"] = SECRET
            else:
                if case == "previous_usage":
                    chunks.append({**payload, "choices": []})
                    del payload["usage"]
                if case == "refusal":
                    choice["delta"] = {"role": "assistant", "refusal": SECRET}
                choice["delta"]["audio"] = {"id": "audio", "data": "", "transcript": SECRET}
        chunks.append(payload)
        return httpx2.Response(
            200,
            content="".join(f"data: {json.dumps(item)}\n\n" for item in chunks)
            + "data: [DONE]\n\n",
            headers={"content-type": "text/event-stream"},
        )

    seen = []

    def retry(ctx: RetryPolicyContext) -> RetryDecision:
        assert isinstance(ctx.error, ModelBehaviorError)
        assert ctx.error.__cause__ is None and ctx.error.__context__ is None
        _assert_secret_absent_from_agents_traceback(ctx.error, SECRET, require_agents_frames=False)
        seen.append(str(ctx.error))
        return RetryDecision(retry=retry_once, delay=0)

    async with AsyncOpenAI(
        api_key="synthetic",
        base_url="https://provider.invalid/v1",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
    ) as client:
        agent = Agent(
            name="a",
            model=OpenAIChatCompletionsModel("demo", client, buffer_streamed_tool_calls=buffered),
            plugins=[private()],
            model_settings=ModelSettings(retry=ModelRetrySettings(max_retries=1, policy=retry)),
        )
        result = Runner.run_streamed(agent, "go")
        # This final flush follows an assistant delta. Even though delivery
        # was withheld, replay after the provider began output remains unsafe.
        started = case == "buffer_flush"
        if retry_once and not started:
            assert "".join([piece async for piece in result.stream_text()]) == SAFE
        else:
            with pytest.raises(ModelBehaviorError) as caught:
                async for event in result.stream_events():
                    assert event.type != "raw_response_event"
            assert seen == ([] if started else [str(caught.value)])
            assert caught.value.__cause__ is None and caught.value.__context__ is None
            _assert_secret_absent_from_agents_traceback(caught.value, SECRET)
    assert len(seen) == int(not started)
    if case == "length":
        assert "finish_reason='length'" in seen[0]
    usage = result.context_wrapper.usage
    assert calls == usage.requests == (2 if retry_once and not started else 1)
    assert usage.total_tokens == 7 * calls
    spans = [s for s in fetch_ordered_spans() if s.span_data.type == "generation"]
    assert [(s.span_data.usage or {}).get("total_tokens") for s in spans] == [7] * calls
    assert SECRET not in str((seen, [s.export() for s in spans]))


@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("timeout", [None, 5])
@pytest.mark.parametrize("kind", ["audio", "length"])
@pytest.mark.parametrize("close", ["error", "dependency", "caller"])
async def test_filtered_chat_close_cannot_replace_conversion_failure(
    timeout: int | None, kind: str, close: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from openai.types.chat import ChatCompletionChunk

    closed = []
    closing, release, done = (asyncio.Event() for _ in range(3))

    class Provider:
        async def __aiter__(self):
            yield ChatCompletionChunk.model_validate(
                {
                    "id": "demo",
                    "model": "demo",
                    "created": 1,
                    "object": "chat.completion.chunk",
                    "usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7},
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "length" if kind == "length" else "stop",
                            "delta": {"role": "assistant"}
                            if kind == "length"
                            else {
                                "role": "assistant",
                                "content": SECRET,
                                "audio": {"id": "demo", "transcript": SECRET},
                            },
                        }
                    ],
                }
            )
            if kind == "audio":
                pytest.fail("The adapter cannot read beyond the failed conversion.")

        async def aclose(self) -> None:
            closed.append(True)
            if close == "caller":
                closing.set()
                await release.wait()
                done.set()
                return
            if close == "dependency":
                dependency = asyncio.get_running_loop().create_future()
                dependency.cancel()
                await dependency
            raise RuntimeError("close " + SECRET)

    async def fetch(self, *args, **kwargs):
        return get_response_obj([]), Provider()

    def retry(ctx: RetryPolicyContext) -> RetryDecision:
        pytest.fail("A failed close must veto replay.")

    monkeypatch.setattr(OpenAIChatCompletionsModel, "_fetch_response", fetch)
    async with AsyncOpenAI(api_key="synthetic", base_url="https://provider.invalid/v1") as client:
        agent = Agent(
            name="a",
            model=OpenAIChatCompletionsModel("demo", client),
            plugins=[private()],
            model_settings=ModelSettings(
                timeout=timeout, retry=ModelRetrySettings(max_retries=1, policy=retry)
            ),
        )
        result = Runner.run_streamed(agent, "go")
        if close == "caller":
            # The runner may stop while its adapter's one close remains in progress.
            await asyncio.wait_for(closing.wait(), 3)
            try:
                result.cancel()
                async for event in result.stream_events():
                    assert event.type == "agent_updated_stream_event"
                assert result.failure_stage is None
                assert not result.raw_responses
            finally:
                release.set()
            await asyncio.wait_for(done.wait(), 3)
            assert closed == [True]
            return
        reason = "could not be processed" if kind == "audio" else "finish_reason='length'"
        with pytest.raises(ModelBehaviorError, match=reason) as caught:
            async for event in result.stream_events():
                assert event.type != "raw_response_event"
    assert closed == [True]
    assert caught.value.__context__ is None and caught.value.__cause__ is None
    _assert_secret_absent_from_agents_traceback(caught.value, SECRET)
    usage = result.context_wrapper.usage
    assert usage.requests == 1 and usage.total_tokens == 7
    (span,) = [s for s in fetch_ordered_spans() if s.span_data.type == "generation"]
    assert (span.span_data.usage or {}).get("total_tokens") == 7
    assert SECRET not in str(span.export())


@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("streamed", [False, True])
async def test_filtered_chat_counts_only_valid_counters(streamed: bool) -> None:
    async def respond(request):
        field = "delta" if streamed else "message"
        choice = {
            "index": 0,
            "finish_reason": "stop",
            field: {"role": "assistant", "content": f"Ticket {SECRET}."},
        }
        payload = {
            "id": "demo",
            "model": "demo",
            "object": "chat.completion.chunk" if streamed else "chat.completion",
            "created": 1,
            "choices": [choice],
            "usage": {
                "prompt_tokens": 3,
                "completion_tokens": 4,
                "total_tokens": 7,
                "completion_tokens_details": {"reasoning_tokens": "invalid"},
                "prompt_tokens_details": {"cached_tokens": 2},
            },
        }
        if not streamed:
            return httpx2.Response(200, json=payload)
        return httpx2.Response(
            200,
            content=f"data: {json.dumps(payload)}\n\ndata: [DONE]\n\n",
            headers={"content-type": "text/event-stream"},
        )

    async with AsyncOpenAI(
        api_key="synthetic",
        base_url="https://provider.invalid/v1",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
    ) as client:
        agent = Agent(
            name="agent",
            model=OpenAIChatCompletionsModel("demo", client),
            plugins=[private()],
            model_settings=ModelSettings(preserve_raw_usage=True),
        )
        if streamed:
            result = Runner.run_streamed(agent, "go")
            assert "".join([text async for text in result.stream_text()]) == SAFE
        else:
            result = await Runner.run(agent, "go")
    assert result.final_output == SAFE
    usage = result.context_wrapper.usage
    assert usage.total_tokens == 7 and usage.requests == 1
    assert usage.input_tokens_details.cached_tokens == 2
    assert usage.output_tokens_details.reasoning_tokens == 0
    assert result.raw_responses[0].raw_usage is None
    assert SECRET not in str([s.export() for s in fetch_ordered_spans()])


@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("trip", [False, True])
@pytest.mark.parametrize(
    "streamed,timeout,stage",
    [
        (False, None, "provider"),
        (True, None, "provider"),
        (False, 5, "provider"),
        (True, 5, "provider"),
        (True, None, "failed"),
        (True, 5, "incomplete"),
        (True, None, "error"),
        (False, None, "wrapper"),
        (False, None, "retry"),
    ],
)
async def test_guard_failure_during_private_provider_error(
    trip: bool, streamed: bool, timeout: float | None, stage: str
) -> None:
    """An input verdict can precede a failed HTTP 200 response or a typed failure event."""
    started, draining, sent, release, drained = (asyncio.Event() for _ in range(5))
    failure = LookupError("input check failed")
    attempts: list[str] = []
    wrapped = stage in ("wrapper", "retry")

    @input_guardrail
    async def policy(ctx, agent, text):
        await started.wait()
        if trip:
            return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)
        raise failure

    @input_guardrail
    async def sibling(ctx, agent, text):
        try:
            await asyncio.Event().wait()
            pytest.fail("Expected cancellation after the guard verdict.")
        finally:
            draining.set()
            await release.wait()
            drained.set()

    wrapper_links: list[BaseException | None] = []
    waiting = asyncio.Event()

    async def wrap(ctx, data, call_next):
        try:
            return await call_next()
        except Exception as error:
            # The guardrail task can settle while a wrapper cleans up. The app
            # already has a reference to the guardrail's original exception.
            wrapper_links.extend([error.__context__, error.__cause__])
            waiting.set()
            await release.wait()
            raise

    async def suspend():
        started.set()
        await draining.wait()
        sent.set()

    async def retry(ctx):
        await suspend()
        raise RuntimeError("late policy error")

    async def respond(request):
        attempts.append(request.url.path)
        if stage != "retry":
            await suspend()
        response = get_response_obj([message()], usage=Usage(total_tokens=7))
        response.status = "incomplete" if stage == "incomplete" else "failed"
        response.error = ResponseError(code="server_error", message=SECRET)
        if not streamed:
            return httpx2.Response(200, json=response.model_dump())
        event: dict[str, Any] = {"type": "error", "message": SECRET, "sequence_number": 0}
        if stage == "provider":
            # The nested error makes the decoder raise instead of yielding an event.
            event["error"] = {"message": SECRET}
        elif stage in ("failed", "incomplete"):
            event = {
                "type": f"response.{stage}",
                "response": response.model_dump(),
                "sequence_number": 0,
            }
        return httpx2.Response(
            200,
            content=f"event: {event['type']}\ndata: {json.dumps(event)}\n\n",
            headers={"content-type": "text/event-stream"},
        )

    async with AsyncOpenAI(
        api_key="synthetic",
        base_url="https://provider.invalid/v1",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
    ) as client:
        context = RunContextWrapper(None)
        agent = Agent(
            name="a",
            model=OpenAIResponsesModel("demo", client),
            model_settings=ModelSettings(
                timeout=timeout,
                retry=ModelRetrySettings(max_retries=1, policy=retry) if stage == "retry" else None,
            ),
            input_guardrails=[policy, sibling],
            plugins=[private(wrap_model=wrap if wrapped else None)],
        )
        stream = Runner.run_streamed(agent, "go", context=context) if streamed else None

        async def run() -> None:
            if stream is None:
                await Runner.run(agent, "go", context=context)
            else:
                async for item in stream.stream_events():
                    assert item.type == "agent_updated_stream_event"

        task = asyncio.create_task(run())
        try:
            await asyncio.wait_for(sent.wait(), 3)
            if wrapped:
                await asyncio.wait_for(waiting.wait(), 3)
            await assert_still_waiting(task)
        finally:
            release.set()
        with pytest.raises(InputGuardrailTripwireTriggered if trip else LookupError) as caught:
            await asyncio.wait_for(task, 3)

    if wrapped:
        assert wrapper_links == [None, None]
    if not trip:
        assert caught.value is failure
    if stream is not None:
        assert stream.failure_stage == "input_guardrail"
    assert drained.is_set() and len(attempts) == 1
    assert context.usage.total_tokens == (0 if streamed and stage in ("provider", "error") else 7)
    assert SECRET not in "".join(traceback.format_exception(caught.value))
    _assert_secret_absent_from_agents_traceback(caught.value, SECRET)
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert SECRET not in str([span.export() for span in fetch_ordered_spans()])
    if stream is not None:
        assert isinstance(stream.run_loop_exception, type(caught.value))


@pytest.mark.parametrize("timeout", [None, 5])
async def test_completed_stream_keeps_raw_event_out_of_shared_verdict(
    timeout: float | None,
) -> None:
    started, draining, release, drained = (asyncio.Event() for _ in range(4))
    failure = LookupError("input rejected")

    @input_guardrail
    async def policy(ctx, agent, text):
        await started.wait()
        raise failure

    @input_guardrail
    async def sibling(ctx, agent, text):
        try:
            await asyncio.Event().wait()
            pytest.fail("The failing check should stop this sibling.")
        finally:
            draining.set()
            await release.wait()
            drained.set()

    class Provider(ScriptedModel):
        async def stream_response(self, *args, **kwargs):
            started.set()
            await draining.wait()
            try:
                yield ResponseCompletedEvent(
                    type="response.completed",
                    sequence_number=0,
                    response=get_response_obj([message()], usage=Usage(total_tokens=7)),
                )
            finally:
                # The guard can finish before a timed producer hands the verdict to the reader.
                release.set()

    agent = Agent(
        name="agent",
        model=Provider(),
        model_settings=ModelSettings(timeout=timeout),
        input_guardrails=[policy, sibling],
        plugins=[private()],
    )
    stream = Runner.run_streamed(agent, "go")

    async def read() -> None:
        async for event in stream.stream_events():
            assert event.type == "agent_updated_stream_event"

    try:
        with pytest.raises(LookupError) as caught:
            await asyncio.wait_for(read(), 3)
    finally:
        release.set()
    assert drained.is_set()
    assert caught.value is failure
    assert stream.failure_stage == "input_guardrail"
    assert stream.context_wrapper.usage.total_tokens == 7
    assert not stream.raw_responses
    _assert_secret_absent_from_agents_traceback(failure, SECRET)
    assert failure.__cause__ is None and failure.__context__ is None


@pytest.mark.parametrize("close", ["dependency", "stop"])
async def test_client_transform_keeps_model_failure_during_close(close: str) -> None:
    closing, checked, closed = (asyncio.Event() for _ in range(3))

    @input_guardrail
    async def policy(ctx, agent, text):
        await closing.wait()
        checked.set()
        raise LookupError("late input decision")

    class Provider(ScriptedModel):
        async def stream_response(self, *args, **kwargs):
            try:
                yield ResponseFailedEvent(
                    type="response.failed",
                    sequence_number=0,
                    response=get_response_obj([], usage=Usage(total_tokens=7)),
                )
            finally:
                closing.set()
                await checked.wait()
                pending = asyncio.get_running_loop().create_future()
                if close == "dependency":
                    pending.cancel()
                try:
                    await pending
                finally:
                    closed.set()

    async def relay(chunks):
        async for chunk in chunks:
            yield chunk

    plugin = Plugin(name="app.client", version="1", transform_text=relay)
    agent = Agent(name="agent", model=Provider(), plugins=[plugin], input_guardrails=[policy])
    result = Runner.run_streamed(agent, "go")

    async def read() -> None:
        async for _ in result.stream_text():
            pytest.fail("The provider did not send a text delta.")

    task = asyncio.create_task(read())
    await asyncio.wait_for(checked.wait(), 3)
    if close == "stop":
        await assert_still_waiting(task)
        result.cancel()
        await asyncio.wait_for(task, 3)
        assert result.failure_stage is None
    else:
        with pytest.raises(ModelBehaviorError, match="response.failed") as caught:
            await asyncio.wait_for(task, 3)
        assert result.failure_stage == "model"
        assert result.run_loop_exception is caught.value
    assert closed.is_set()
    assert result.context_wrapper.usage.total_tokens == 7


@pytest.mark.parametrize("timeout", [None, 5])
@pytest.mark.parametrize("first", ["guard", "model"])
@pytest.mark.parametrize(("trip", "cancel_reader"), [(True, False), (False, False), (False, True)])
@pytest.mark.parametrize("terminal", ["failed", "conflict", "duplicate"])
async def test_filtered_terminal_selection_survives_close(
    first: str, timeout: float | None, trip: bool, cancel_reader: bool, terminal: str
) -> None:
    """Finish input checks while the provider is closing a failed or invalid stream."""
    started, draining, release_check, drained = (asyncio.Event() for _ in range(4))
    closing, release_model, closed = (asyncio.Event() for _ in range(3))
    rejection = LookupError("rejected input")

    @input_guardrail
    async def policy(ctx, agent, text):
        await (started if first == "guard" else closing).wait()
        if trip:
            return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)
        raise rejection

    @input_guardrail
    async def sibling(ctx, agent, text):
        try:
            await asyncio.Event().wait()
            pytest.fail("Expected a stop from the other guardrail.")
        finally:
            draining.set()
            await release_check.wait()
            drained.set()

    class Provider(ScriptedModel):
        async def stream_response(self, *args, **kwargs):
            started.set()
            if first == "guard":
                await draining.wait()
            response = get_response_obj(
                [] if terminal == "conflict" else [message()], usage=Usage(total_tokens=7)
            )
            try:
                if terminal == "failed":
                    response.status = "failed"
                    yield ResponseFailedEvent(
                        type="response.failed", response=response, sequence_number=0
                    )
                    return
                if terminal == "conflict":
                    for i, item in enumerate((message(), assistant_message("second"))):
                        yield ResponseOutputItemDoneEvent(
                            type="response.output_item.done",
                            item=item,
                            output_index=0,
                            sequence_number=i,
                        )
                for i in range(2 if terminal == "duplicate" else 1):
                    yield ResponseCompletedEvent(
                        type="response.completed", response=response, sequence_number=2 + i
                    )
            finally:
                closing.set()
                try:
                    await release_model.wait()
                finally:
                    closed.set()

    agent = Agent(
        name="a",
        model=Provider(),
        model_settings=ModelSettings(timeout=timeout),
        input_guardrails=[policy, sibling],
    )
    result = Runner.run_streamed(agent, "go", run_config=RunConfig(plugins=[private()]))

    async def consume() -> None:
        try:
            async for event in result.stream_events():
                assert event.type == "agent_updated_stream_event"
        except asyncio.CancelledError as error:
            # Python 3.10 can replace cancellation when the parent awaits this task.
            _assert_secret_absent_from_agents_traceback(error, SECRET)
            assert error.__cause__ is None and error.__context__ is None
            raise

    task = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(closing.wait(), 3)
        await asyncio.wait_for(draining.wait(), 3)
        release_check.set()
        await asyncio.wait_for(drained.wait(), 3)
        # Inspect the app's own guardrail error before allowing the iterator to close.
        _assert_secret_absent_from_agents_traceback(rejection, SECRET, require_agents_frames=False)
        await assert_still_waiting(task)
        if cancel_reader:
            task.cancel()
    finally:
        release_check.set()
        release_model.set()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3)

    assert closed.is_set() and drained.is_set()
    assert result.context_wrapper.usage.total_tokens == 7
    if cancel_reader:
        with pytest.raises(asyncio.CancelledError):
            await task
        assert result.failure_stage is None
        return

    verdict = InputGuardrailTripwireTriggered if trip else LookupError
    with pytest.raises(verdict if first == "guard" else ModelBehaviorError) as caught:
        await task
    if first == "guard" and not trip:
        assert caught.value is rejection
    assert result.failure_stage == ("input_guardrail" if first == "guard" else "model")
    _assert_secret_absent_from_agents_traceback(caught.value, SECRET)
    assert caught.value.__context__ is None and caught.value.__cause__ is None
    assert result.run_loop_exception is caught.value


@pytest.mark.parametrize("streamed", [False, True])
async def test_filtered_request_keeps_pre_response_transport_error(streamed: bool) -> None:
    failure = httpx2.ConnectError("provider unavailable")
    agent = Agent(
        name="a",
        model=ScriptedModel([ModelStep.raise_error(failure)]),
        plugins=[private()],
    )
    with pytest.raises(httpx2.ConnectError) as caught:
        if streamed:
            result = Runner.run_streamed(agent, "go")
            async for item in result.stream_events():
                assert item.type == "agent_updated_stream_event"
        else:
            await Runner.run(agent, "go")
    assert caught.value is failure


@pytest.mark.parametrize("case", ["guard", "wrapper"])
async def test_batch_failure_after_provider_drops_original_reply(case: str) -> None:
    started, draining, returned, release = (asyncio.Event() for _ in range(4))
    denied = ValueError("Input rejected")

    @input_guardrail
    async def policy(ctx, agent, request):
        await started.wait()
        raise denied

    @input_guardrail
    async def sibling(ctx, agent, request):
        try:
            await asyncio.Event().wait()
            pytest.fail("Expected the failed guardrail to stop its sibling.")
        finally:
            draining.set()
            await release.wait()

    async def provider(call):
        started.set()
        if case == "guard":
            await draining.wait()
        returned.set()
        return ModelStep(output=[message()], usage=Usage(total_tokens=7))

    async def fail(ctx, request, call_next):
        original = await call_next()
        assert SECRET in str(original)
        raise ValueError("Postprocessor unavailable")

    agent = Agent(
        name="a",
        model=ScriptedModel([ModelStep.respond(provider)]),
        plugins=[private(wrap_model=fail if case == "wrapper" else None)],
        input_guardrails=[policy, sibling] if case == "guard" else [],
    )
    context = RunContextWrapper(None)
    task = asyncio.create_task(Runner.run(agent, "go", context=context))
    try:
        await asyncio.wait_for(returned.wait(), 3)
        if case == "guard":
            await assert_still_waiting(task)
    finally:
        release.set()

    with pytest.raises(ValueError if case == "guard" else PluginError) as caught:
        await asyncio.wait_for(task, 3)
    if case == "guard":
        assert caught.value is denied
    else:
        assert "wrap_model" in str(caught.value)
    assert context.usage.total_tokens == 7
    _assert_secret_absent_from_agents_traceback(caught.value, SECRET)
    assert caught.value.__cause__ is None and caught.value.__context__ is None


@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("api", ["responses", "responses_started", "chat"])
@pytest.mark.parametrize("filtered", [True, False])
async def test_in_band_stream_error_before_retry(api: str, filtered: bool) -> None:
    requests = []
    errors = []

    async def respond(request):
        requests.append(request.url.path)
        # The OpenAI SSE decoder raises APIError directly for a nested error object.
        event = ResponseErrorEvent.model_validate(
            {
                "type": "error",
                "sequence_number": 1,
                "code": "server_error",
                "message": SECRET,
                "param": None,
                "error": {"message": SECRET},
            }
        )
        body = ""
        if api == "responses_started":
            frame = {
                "type": "response.created",
                "sequence_number": 0,
                "response": get_response_obj([]).model_dump(),
            }
            body += f"event: response.created\ndata: {json.dumps(frame)}\n\n"
        return httpx2.Response(
            200,
            content=body + f"event: error\ndata: {event.model_dump_json()}\n\n",
            headers={"content-type": "text/event-stream"},
        )

    def policy(ctx: RetryPolicyContext) -> RetryDecision:
        errors.append(ctx.error)
        return RetryDecision(retry=False)

    async with AsyncOpenAI(
        api_key="synthetic",
        base_url="https://provider.invalid/v1",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
    ) as client:
        model = OpenAIChatCompletionsModel if api == "chat" else OpenAIResponsesModel
        agent = Agent(
            name="a",
            model=model("demo", client),
            model_settings=ModelSettings(retry=ModelRetrySettings(max_retries=1, policy=policy)),
            plugins=[private()] if filtered else [],
        )
        result = Runner.run_streamed(
            agent, "go", run_config=RunConfig(trace_include_sensitive_data=True)
        )
        with pytest.raises(ModelBehaviorError if filtered else APIError) as caught:
            async for event in result.stream_events():
                if filtered:
                    assert event.type == "agent_updated_stream_event"

    assert len(requests) == 1 and result.failure_stage == "model"
    if filtered:
        assert not errors and not result.raw_responses
        assert SECRET not in str(caught.value)
        _assert_secret_absent_from_agents_traceback(caught.value, SECRET)
        spans = fetch_ordered_spans()
        assert spans and SECRET not in str([span.export() for span in spans])
    else:
        assert errors == [caught.value]
        assert SECRET in str(caught.value)


@pytest.mark.parametrize("timeout", [None, 10])
@pytest.mark.parametrize(
    "case",
    [
        "close",
        "trailer",
        "lock_close",
        "lock_pull",
        "primary",
        "dependency",
        "terminal",
        "provider_timeout",
    ],
)
async def test_filtered_stream_requires_clean_model_iterator_close(timeout, case: str) -> None:
    effects = []

    @tool
    def write() -> str:
        effects.append("write")
        return "done"

    def locked() -> BadRequestError:
        request = httpx2.Request("POST", "https://provider.invalid")
        return BadRequestError(
            SECRET,
            response=httpx2.Response(400, request=request),
            body={"code": "conversation_locked"},
        )

    class Stream:
        sent = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            if self.sent:
                if case in ("primary", "dependency"):
                    raise ModelBehaviorError("Provider failed " + SECRET)
                if case == "lock_pull":
                    raise locked()
                if case == "provider_timeout":
                    raise ModelTimeoutError(5)
                raise StopAsyncIteration
            self.sent = True
            response = get_response_obj(
                [message(), function_call("write", {}, call_id="w")],
                usage=Usage(total_tokens=7),
            )
            if case == "terminal":
                return ResponseFailedEvent(
                    type="response.failed", sequence_number=1, response=response
                )
            return ResponseCompletedEvent(
                type="response.completed", sequence_number=1, response=response
            )

        async def aclose(self):
            effects.append("close")
            if case in ("dependency", "terminal", "provider_timeout"):
                future = asyncio.get_running_loop().create_future()
                future.cancel()
                await future
            if case == "primary":
                raise ValueError("Secondary failure")
            if case == "trailer":
                raise StopAsyncIteration
            if case == "lock_close":
                raise locked()
            if case == "close":
                raise ModelBehaviorError("Close failed " + SECRET)

    class ClosingModel(ScriptedModel):
        def stream_response(self, *args, **kwargs):
            effects.append("request")
            if effects.count("request") > 1:
                raise AssertionError("Replayed a completed request")
            return Stream()

    def on_event(ctx, event):
        effects.append("event")

    agent = Agent(
        name="a",
        model=ClosingModel(),
        tools=[write],
        tool_use_behavior="stop_on_first_tool",
        model_settings=ModelSettings(timeout=timeout),
        plugins=[private(on_model_event=on_event)],
    )
    result = Runner.run_streamed(agent, "go")
    expected = {"lock_pull": RuntimeError, "provider_timeout": ModelTimeoutError}.get(
        case, ModelBehaviorError
    )
    with pytest.raises(expected) as caught:
        async for event in result.stream_events():
            assert event.type == "agent_updated_stream_event"
    assert result.failure_stage == "model"
    assert effects == ["request", "close"]
    assert not result.raw_responses
    assert result.context_wrapper.usage.requests == 1
    assert result.context_wrapper.usage.total_tokens == 7
    assert SECRET not in str(caught.value)
    _assert_secret_absent_from_agents_traceback(caught.value, SECRET)


@pytest.mark.parametrize("timeout", [None, 10])
@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("adapter", ["custom", "responses"])
async def test_private_progress_never_reaches_retry_callbacks(timeout, adapter: str) -> None:
    progress = ResponseInProgressEvent(
        type="response.in_progress", response=get_response_obj([message()]), sequence_number=0
    )
    errors = []

    def inspect_failure(error):
        _assert_secret_absent_from_agents_traceback(error, SECRET, require_agents_frames=False)
        errors.append(type(error))

    def policy(ctx):
        inspect_failure(ctx.error)
        if adapter == "custom":
            assert ctx.normalized.is_network_error
        return RetryDecision(retry=True, delay=0)

    class ProgressModel(ScriptedModel):
        first = True

        def get_retry_advice(self, request):
            inspect_failure(request.error)
            return None

        async def stream_response(self, *args, **kwargs):
            if self.first:
                self.first = False
                yield progress
                try:
                    raise httpx2.ReadError("disconnected")
                except httpx2.ReadError as error:
                    raise ModelBehaviorError("incomplete stream") from error
            yield ResponseCompletedEvent(
                type="response.completed", response=get_response_obj([message()]), sequence_number=1
            )

    async def respond(request):
        if errors:
            event = ResponseCompletedEvent(
                type="response.completed", response=get_response_obj([message()]), sequence_number=1
            )
            body = f"event: response.completed\ndata: {event.model_dump_json()}\n\n"
        else:
            body = f"event: response.in_progress\ndata: {progress.model_dump_json()}\n\n"
            # JSONDecodeError.doc can contain the private reply.
            body += 'event: response.completed\ndata: {"text":"' + SECRET + '"\n\n'
        return httpx2.Response(200, content=body, headers={"content-type": "text/event-stream"})

    async with AsyncOpenAI(
        api_key="synthetic",
        base_url="https://provider.invalid/v1",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
    ) as client:
        agent = Agent(
            name="a",
            model=ProgressModel() if adapter == "custom" else OpenAIResponsesModel("demo", client),
            model_settings=ModelSettings(
                timeout=timeout, retry=ModelRetrySettings(max_retries=1, policy=policy)
            ),
            plugins=[private()],
        )
        result = Runner.run_streamed(agent, "go")
        async for event in result.stream_events():
            if event.type == "raw_response_event":
                assert SECRET not in str(event.data)
    assert errors == [ModelBehaviorError] * (2 if adapter == "custom" else 1)
    assert result.final_output == SAFE
    assert result.context_wrapper.usage.requests == 2


@pytest.mark.parametrize("timeout", [None, 10])
@pytest.mark.parametrize("first", ["empty", "progress", "zero_usage", "lock"])
async def test_filtered_close_blocks_early_retry(timeout, first: str, monkeypatch) -> None:
    effects = []

    async def backoff(delay):
        effects.append("backoff")

    monkeypatch.setattr("agents.run_internal.model_retry._sleep_for_retry", backoff)

    class Stream:
        sent = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            if first == "lock":
                request = httpx2.Request("POST", "https://provider.invalid")
                raise BadRequestError(
                    "locked",
                    response=httpx2.Response(400, request=request),
                    body={"code": "conversation_locked"},
                )
            if first == "empty" or self.sent:
                raise StopAsyncIteration
            self.sent = True
            response = get_response_obj([message()])
            # The helper supplies an explicit zero-token report by default.
            if first == "progress":
                response.usage = None
            return ResponseInProgressEvent(
                type="response.in_progress",
                response=response,
                sequence_number=0,
            )

        async def aclose(self):
            effects.append("close")
            raise ValueError(SECRET)

    class ClosingModel(ScriptedModel):
        def stream_response(self, *args, **kwargs):
            effects.append("request")
            if effects.count("request") > 1:
                raise AssertionError("Replayed despite failed close")
            return Stream()

    def policy(ctx):
        effects.append("retry")
        return RetryDecision(retry=True, delay=0)

    agent = Agent(
        name="a",
        model=ClosingModel(),
        plugins=[private()],
        model_settings=ModelSettings(
            timeout=timeout,
            retry=None if first == "lock" else ModelRetrySettings(max_retries=1, policy=policy),
        ),
    )
    result = Runner.run_streamed(agent, "go")
    with pytest.raises(BadRequestError if first == "lock" else ModelBehaviorError) as caught:
        async for event in result.stream_events():
            assert event.type == "agent_updated_stream_event"
    assert result.failure_stage == "model" and result.final_output is None
    assert effects == ["request", "close"]
    assert not result.raw_responses
    assert result.context_wrapper.usage.requests == int(first == "zero_usage")
    assert result.context_wrapper.usage.total_tokens == 0
    assert SECRET not in str(caught.value)


@pytest.mark.parametrize(
    "stop,cleanup",
    [
        (mode, action)
        for mode in ("immediate", "timed")
        for action in ("raise", "fail", "return", "early")
    ]
    + [("deadline", "raise"), ("deadline", "fail")],
)
async def test_filtered_close_respects_stop(stop: str, cleanup: str) -> None:
    started = asyncio.Event()
    finished = []

    class Stream:
        sent = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            if cleanup == "early":
                raise ModelBehaviorError("failed before output")
            if self.sent:
                if stop == "deadline" or cleanup == "fail":
                    raise StopAsyncIteration
                raise ModelBehaviorError("late failure " + SECRET)
            self.sent = True
            return ResponseCompletedEvent(
                type="response.completed",
                sequence_number=0,
                response=get_response_obj([message()], usage=Usage(total_tokens=8)),
            )

        async def aclose(self):
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                if cleanup in ("return", "early"):
                    return
                if cleanup == "fail":
                    raise RuntimeError(SECRET) from None
                raise
            finally:
                finished.append("closed")

    class ClosingModel(ScriptedModel):
        def stream_response(self, *args, **kwargs):
            return Stream()

    def policy(ctx):
        finished.append("retry policy")
        return RetryDecision(retry=True, delay=0)

    timeout = {"immediate": None, "timed": 10, "deadline": 0.25}[stop]
    retry = ModelRetrySettings(max_retries=1, policy=policy) if cleanup == "early" else None
    agent = Agent(
        name="a",
        model=ClosingModel(),
        plugins=[private()],
        model_settings=ModelSettings(timeout=timeout, retry=retry),
    )
    result = Runner.run_streamed(agent, "go")
    await asyncio.wait_for(started.wait(), 3)
    if stop == "deadline":
        with pytest.raises(ModelTimeoutError):
            async for event in result.stream_events():
                assert event.type == "agent_updated_stream_event"
        assert result.failure_stage == "model"
    else:
        result.cancel()
        async for event in result.stream_events():
            assert event.type == "agent_updated_stream_event"
        assert result.failure_stage is None
    assert not result.raw_responses
    assert result.context_wrapper.usage.total_tokens == (0 if cleanup == "early" else 8)
    assert finished == ["closed"]


@pytest.mark.parametrize("filtered", [True, False])
async def test_filtered_request_retries_pre_output_lock(monkeypatch, filtered: bool) -> None:
    delays = []

    async def backoff(delay):
        delays.append(delay)

    monkeypatch.setattr("agents.run_internal.model_retry._sleep_for_retry", backoff)
    request = httpx2.Request("POST", "https://provider.invalid")
    lock = BadRequestError(
        "locked",
        response=httpx2.Response(400, request=request),
        body={"code": "conversation_locked"},
    )
    model = ScriptedModel([lock, [message()]])
    result = Runner.run_streamed(
        Agent(name="a", model=model, plugins=[private()] if filtered else []), "go"
    )
    async for _ in result.stream_events():
        pass
    assert result.final_output == (SAFE if filtered else f"Ticket {SECRET}.")
    assert delays == [1] and result.context_wrapper.usage.requests == 2


async def prior_provider_failure(cached: int | str) -> ModelBehaviorError:
    # Capture a typed error before the protected run. ScriptedModel replays that exact error.
    payload = get_response_obj(
        [], usage=Usage(input_tokens=6, output_tokens=5, total_tokens=11)
    ).model_dump()
    payload["status"] = "failed"
    payload["usage"]["input_tokens_details"].update(cached_tokens=cached, original=SECRET)
    payload["usage"]["output_tokens_details"].update(reasoning_tokens=3, original=SECRET)
    async with AsyncOpenAI(
        api_key="synthetic",
        base_url="https://provider.invalid/v1",
        http_client=httpx2.AsyncClient(transport=responses_transport(payload, False)),
    ) as client:
        with pytest.raises(ModelBehaviorError) as caught:
            await OpenAIResponsesModel("demo", client).get_response(
                None, "go", ModelSettings(), [], None, [], ModelTracing.DISABLED
            )
    return caught.value


@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("cached,expected", [(4, 4), (-1, 0), ("invalid", 0)])
async def test_filtered_prior_failure_usage(
    streamed: bool, cached: int | str, expected: int
) -> None:
    if isinstance(cached, str):
        # The original unfiltered adapter serializes the malformed field for its span.
        with pytest.warns(UserWarning, match=r"(?s)Pydantic serializer warnings.*cached_tokens"):
            failure = await prior_provider_failure(cached)
    else:
        failure = await prior_provider_failure(cached)
    model = ScriptedModel([ModelStep.raise_error(failure)])
    agent = Agent(name="a", model=model, plugins=[private()])
    context = RunContextWrapper(None)
    with pytest.raises(ModelBehaviorError):
        if streamed:
            stream = Runner.run_streamed(agent, "go", context=context)
            async for event in stream.stream_events():
                assert event.type != "raw_response_event"
        else:
            await Runner.run(agent, "go", context=context)
    bill = context.usage
    assert (bill.requests, bill.total_tokens) == (1, 11)
    (entry,) = bill.request_usage_entries
    assert entry.input_tokens_details.cached_tokens == expected
    assert entry.output_tokens_details.reasoning_tokens == 3
    assert SECRET not in str(bill)
    assert SECRET not in str([s.export() for s in fetch_ordered_spans()])


@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("with_entries", [False, True])
@pytest.mark.parametrize("counter,expected", [(2, 2), (-1, 0), (SECRET, 0), (None, 0)])
async def test_filtered_batch_projects_usage_before_retry(
    counter: str | int | None, expected: int, with_entries: bool
) -> None:
    failure = await prior_provider_failure(4)

    # A compatible client can decode malformed values into typed token details.
    usage = Usage(requests=1)
    if counter is not None:
        usage.input_tokens, usage.output_tokens, usage.total_tokens = 3, 4, 7
        usage.input_tokens_details.cached_tokens = counter  # type: ignore[assignment]
        usage.output_tokens_details.reasoning_tokens = counter  # type: ignore[assignment]
    if with_entries:
        usage.request_usage_entries = [
            RequestUsage(
                usage.input_tokens,
                usage.output_tokens,
                usage.total_tokens,
                usage.input_tokens_details,
                usage.output_tokens_details,
            )
        ]
    model = ScriptedModel(
        [ModelStep.raise_error(failure), ModelStep(output=[message()], usage=usage)]
    )
    decisions: list[Exception] = []
    seen: list[Usage] = []

    def retry(ctx: RetryPolicyContext) -> RetryDecision:
        decisions.append(ctx.error)
        return RetryDecision(retry=True, delay=0)

    async def wrap(ctx, request, call_next):
        seen.append((await call_next()).usage)
        return ModelResponse([message()], Usage(), None)

    agent = Agent(
        name="a",
        model=model,
        plugins=[private(wrap_model=wrap)],
        model_settings=ModelSettings(retry=ModelRetrySettings(max_retries=2, policy=retry)),
    )
    result = await Runner.run(agent, "go")
    assert result.final_output == SAFE
    assert len(model.calls) == 2
    assert decisions == [failure]
    assert SECRET not in str(result.to_state().to_json())
    (wrapped,) = seen
    for bill in (wrapped, result.raw_responses[0].usage, result.context_wrapper.usage):
        assert (bill.requests, bill.total_tokens) == (2, 11 + usage.total_tokens)
        assert bill.input_tokens_details.cached_tokens == 4 + expected
        assert bill.output_tokens_details.reasoning_tokens == 3 + expected
        assert [e.total_tokens for e in bill.request_usage_entries] == [11, usage.total_tokens]
        assert [e.input_tokens_details.cached_tokens for e in bill.request_usage_entries] == [
            4,
            expected,
        ]
        assert [e.output_tokens_details.reasoning_tokens for e in bill.request_usage_entries] == [
            3,
            expected,
        ]
        assert SECRET not in str(bill)


async def test_filtered_vendor_usage_preserves_only_sdk_fields() -> None:
    @dataclass
    class VendorRequest(RequestUsage):
        original: str = SECRET

    @dataclass
    class VendorUsage(Usage):
        original: str = SECRET

    @dataclass
    class VendorResponse(ModelResponse):
        original: str = SECRET

    class Vendor(ScriptedModel):
        async def get_response(self, *args, **kwargs):
            assert not kwargs["tracing"].include_data()
            usage = VendorUsage(requests=1, input_tokens=1, output_tokens=2, total_tokens=3)
            usage.request_usage_entries.append(
                VendorRequest(1, 2, 3, usage.input_tokens_details, usage.output_tokens_details)
            )
            return VendorResponse(output=[message()], usage=usage, response_id="resp")

    seen = []

    class Hooks(RunHooks):
        async def on_llm_end(self, context, agent, response):
            seen.append((str(context.usage), str(response)))

    result = await Runner.run(
        Agent(name="a", model=Vendor(), plugins=[private()]), "go", hooks=Hooks()
    )
    assert result.final_output == SAFE
    assert [e.total_tokens for e in result.context_wrapper.usage.request_usage_entries] == [3]
    assert seen and SECRET not in str((seen, result.context_wrapper.usage, result.raw_responses))
