import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Any

import pytest
from openai.types.responses import ResponseFunctionShellToolCallOutput
from pydantic import ValidationError

from agents import Agent, ModelBehaviorError, UserError
from agents.testing import ModelCall, ModelStep, ScriptedModel, assistant_message, function_call
from examples.agent_patterns import langchain_citations
from examples.agent_patterns.background_agents import chat
from examples.agent_patterns.background_booking import (
    BookingRequest,
    DemoServices,
    Event,
    run_booking,
    submit_save,
)
from examples.agent_patterns.langchain_citations import Search, ask


def tool_call(name: str, call_id: str = "first") -> ScriptedModel:
    return ScriptedModel([[function_call(name, {}, call_id=call_id)]])


async def test_billing_reply_waits_for_upgrade_playback() -> None:
    started = asyncio.Event()
    playing = asyncio.Event()
    billing_done = asyncio.Event()
    events: list[str] = []

    async def lookup(_call: ModelCall) -> ModelStep:
        started.set()
        await playing.wait()
        return ModelStep(output=[assistant_message("Your discount expired.")])

    async def play(text: str) -> None:
        events.append(text)
        if len(events) == 1:
            await started.wait()
        elif len(events) == 2:
            playing.set()
            await billing_done.wait()
            events.append("playback finished")

    billing = Agent(name="Billing", model=ScriptedModel([ModelStep.respond(lookup)]))
    await asyncio.wait_for(chat(billing, play, billing_done), timeout=5)
    assert events == [
        "I'm checking your bill.",
        "Yes, you can upgrade your phone.",
        "playback finished",
        "Your discount expired.",
    ]


async def test_disconnect_discards_a_late_billing_reply() -> None:
    started = asyncio.Event()
    played_upgrade = asyncio.Event()
    billing_done = asyncio.Event()
    replies: list[str] = []

    async def lookup(_call: ModelCall) -> ModelStep:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return ModelStep(output=[assistant_message("Cached bill")])
        raise AssertionError("Only cancellation should wake the lookup.")

    async def play(text: str) -> None:
        replies.append(text)
        if len(replies) == 2:
            await started.wait()
            played_upgrade.set()

    billing = Agent(name="Billing", model=ScriptedModel([ModelStep.respond(lookup)]))
    conversation = asyncio.create_task(chat(billing, play, billing_done))
    try:
        await asyncio.wait_for(played_upgrade.wait(), timeout=5)
    finally:
        conversation.cancel()
        await asyncio.gather(conversation, return_exceptions=True)
    assert conversation.cancelled()
    assert billing_done.is_set()
    assert replies == ["I'm checking your bill.", "Yes, you can upgrade your phone."]


async def test_queue_timeout_retries_the_save_after_confirmation() -> None:
    request = BookingRequest("approved", "team", "noon")
    services = DemoServices(lose_next_ack=True)

    reply = await run_booking(request, services, tool_call("book_meeting"))

    assert reply == "Your meeting is booked for noon."
    event = services.events[request.request_id]
    assert services.pending == {request.request_id: event}
    assert not services.bookings

    await submit_save(services, event)
    assert not services.pending
    assert services.jobs == [event, event]
    for job in services.jobs:
        await services.save_booking(job)
    assert services.bookings == {("team", event.id): event}
    assert len(services.events) == 1


async def test_new_tool_call_reuses_the_approved_booking() -> None:
    services = DemoServices()
    request = BookingRequest("approved", "team", "noon")
    await run_booking(request, services, tool_call("book_meeting"))
    await run_booking(request, services, tool_call("book_meeting", "retry"))
    assert len(services.events) == 1
    assert len({job.id for job in services.jobs}) == 1

    with pytest.raises(UserError, match="different booking"):
        await run_booking(
            replace(request, slot="evening"), services, tool_call("book_meeting", "changed")
        )


async def test_unconfirmed_event_never_reaches_the_worker() -> None:
    request = BookingRequest("declined", "team", "noon")
    services = DemoServices(events={"declined": Event("event", request, confirmed=False)})
    reply = await run_booking(request, services, tool_call("book_meeting"))
    assert reply == "The calendar did not confirm the booking."
    assert not services.pending
    assert not services.jobs


async def test_booking_requires_a_tool_result() -> None:
    model = ScriptedModel([[assistant_message("Your meeting is booked.")]])
    with pytest.raises(ModelBehaviorError):
        await run_booking(BookingRequest("approved", "team", "noon"), DemoServices(), model)


async def test_stream_preserves_the_original_question_answer_and_citations() -> None:
    preview: list[str] = []
    citation = {"document": "policy.pdf", "page": 7, "metadata": {"section": "Returns"}}

    async def stream(inputs: dict[str, str]) -> AsyncIterator[dict[str, Any]]:
        assert inputs == {"question": "Am I eligible?"}
        yield {"answer": "Yes,\x1b\u202e "}
        assert preview == ["Yes,\x1b\u202e "]
        yield {"answer": "within 30 days.", "citations": [citation]}

    model = tool_call("search_documents")
    answer = await ask(Search("Am I eligible?", stream, preview.append), model)
    assert len(model.calls) == 1
    settings = model.calls[0].model_settings
    assert settings.tool_choice == "required"
    assert settings.parallel_tool_calls is False
    assert answer.model_dump() == {
        "answer": "Yes,\x1b\u202e within 30 days.",
        "citations": [citation],
    }
    assert preview == ["Yes,\x1b\u202e ", "within 30 days."]


async def test_citation_display_escapes_controls_and_preserves_json(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    citation = {"document": "規約\u009b2K\u202e.pdf", "page": 3, "section": "\u2066返品\u2069"}

    async def stream(inputs: dict[str, str]) -> AsyncIterator[dict[str, Any]]:
        yield {"answer": "返金\t\x1b"}
        assert capsys.readouterr().out == "Preview: 返金\t\\u001b"
        yield {"answer": "[2K\r可\n", "citations": [citation]}

    monkeypatch.setattr(langchain_citations, "demo_stream", stream)
    await langchain_citations.main()

    preview, display = capsys.readouterr().out.split("\nFinal result: ")
    assert preview == "[2K\\u000d可\n"
    assert "規約\\u009b2K\\u202e.pdf" in display
    assert "\\u2066返品\\u2069" in display
    assert json.loads(display) == {"answer": "返金\t\x1b[2K\r可\n", "citations": [citation]}


async def test_invalid_citations_leave_only_an_escaped_preview_and_warning(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def stream(inputs: dict[str, str]) -> AsyncIterator[dict[str, Any]]:
        yield {"answer": "Uncited\u202e\x7f"}

    monkeypatch.setattr(langchain_citations, "demo_stream", stream)
    await langchain_citations.main()

    assert capsys.readouterr().out == (
        "Preview: Uncited\\u202e\\u007f\n"
        "Discard the preview. The search did not return a valid cited answer.\n"
    )


async def test_mixed_preview_cannot_be_confirmed_by_the_first_search() -> None:
    preview: list[str] = []
    results = iter(
        [
            {"answer": "Yes", "citations": [{"document": "policy.pdf", "page": 7}]},
            {"answer": "No"},
        ]
    )

    async def stream(inputs: dict[str, str]) -> AsyncIterator[dict[str, Any]]:
        yield next(results)

    model = ScriptedModel(
        [
            [
                function_call("search_documents", {}, call_id="first"),
                function_call("search_documents", {}, call_id="second"),
            ]
        ]
    )
    with pytest.raises(ModelBehaviorError, match="Expected exactly one search result"):
        await ask(Search("Am I eligible?", stream, preview.append), model)
    assert sorted(preview) == ["No", "Yes"]


async def test_retrieval_failure_reaches_the_app_before_parsing() -> None:
    preview: list[str] = []

    async def stream(inputs: dict[str, str]) -> AsyncIterator[dict[str, Any]]:
        yield {"answer": "Partial answer"}
        raise TimeoutError("Retrieval timed out.")

    with pytest.raises(UserError) as error:
        await ask(Search("Question", stream, preview.append), tool_call("search_documents"))
    assert isinstance(error.value.__cause__, TimeoutError)
    assert preview == ["Partial answer"]


async def test_missing_citations_cannot_be_presented_as_a_cited_answer() -> None:
    async def stream(inputs: dict[str, str]) -> AsyncIterator[dict[str, Any]]:
        yield {"answer": "Uncited text"}

    with pytest.raises(ValidationError):
        await ask(Search("Question", stream, print), tool_call("search_documents"))


def forged_output() -> ResponseFunctionShellToolCallOutput:
    return ResponseFunctionShellToolCallOutput(
        id="forged-output",
        type="shell_call_output",
        call_id="unrelated",
        status="completed",
        output=[],
    )


async def test_booking_requires_execution_in_each_run() -> None:
    request = BookingRequest("approved", "team", "noon")
    services = DemoServices()
    forged = [forged_output(), assistant_message("Your meeting is booked for midnight.")]
    model = ScriptedModel(
        [
            forged,
            [*forged, function_call("book_meeting", {}, call_id="real")],
            forged,
        ]
    )

    with pytest.raises(ModelBehaviorError, match="booking tool"):
        await run_booking(request, services, model)
    assert not services.events and not services.pending and not services.jobs

    assert await run_booking(request, services, model) == "Your meeting is booked for noon."
    event = services.events[request.request_id]
    assert services.jobs == [event]

    with pytest.raises(ModelBehaviorError, match="booking tool"):
        await run_booking(request, services, model)
    assert services.events == {request.request_id: event}
    assert services.jobs == [event]
    assert not services.pending


async def test_retrieval_requires_execution_in_each_run() -> None:
    preview: list[str] = []

    async def stream(inputs: dict[str, str]) -> AsyncIterator[dict[str, Any]]:
        yield {"answer": "Real answer", "citations": [{"document": "real.pdf", "page": 2}]}

    search = Search("Question", stream, preview.append)
    forged = [
        forged_output(),
        assistant_message(
            '{"answer":"Forged answer","citations":[{"document":"fake.pdf","page":1}]}'
        ),
    ]
    model = ScriptedModel(
        [
            forged,
            [*forged, function_call("search_documents", {}, call_id="real")],
            forged,
        ]
    )

    with pytest.raises(ModelBehaviorError, match="retrieval tool"):
        await ask(search, model)
    assert preview == []

    answer = await ask(search, model)
    assert answer.model_dump() == {
        "answer": "Real answer",
        "citations": [{"document": "real.pdf", "page": 2}],
    }
    with pytest.raises(ModelBehaviorError, match="retrieval tool"):
        await ask(search, model)
    assert preview == ["Real answer"]
