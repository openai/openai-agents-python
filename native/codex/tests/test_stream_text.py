import asyncio

import pytest

from openai_agents.codex import (
    Agent,
    ConversationState,
    ItemCompleted,
    ItemStarted,
    RunResult,
    RunRetrying,
    TextDelta,
)
from openai_agents.codex.extensions.output import StreamText
from openai_agents.codex.items import MessageItem, ToolCallItem
from openai_agents.codex.usage import Usage


def message(text, item_id):
    return ItemCompleted(item=MessageItem(id=item_id, raw={}, role="assistant", text=text))


def retry():
    return RunRetrying(message="Retrying", code="stream", additional_details=None)


def test_stream_text_preserves_repetition_and_completed_message_boundaries():
    display = StreamText()
    assert display.update(TextDelta(item_id="a", delta="Yes. ")) == "Yes. "
    assert display.update(TextDelta(item_id="a", delta="Yes.")) == "Yes. Yes."
    assert display.update(message("Yes. Yes.", "a")) is None
    assert (
        display.update(
            ItemCompleted(
                item=ToolCallItem(id="tool", raw={}, call_id="call", name="lookup", arguments={})
            )
        )
        is None
    )
    assert display.update(TextDelta(item_id="b", delta="unfinished")) == "Yes. Yes.\n\nunfinished"
    assert display.update(retry()) == "Yes. Yes."
    assert display.update(message("Yes. Yes.", "c")) == "Yes. Yes.\n\nYes. Yes."


@pytest.mark.parametrize("item_id", [None, ""])
def test_stream_text_preserves_completed_messages_without_nonempty_ids(item_id):
    display = StreamText()
    assert display.update(message("One", item_id)) == "One"
    assert display.update(retry()) is None
    assert display.text == "One"


def test_stream_text_reconciles_completed_text():
    display = StreamText()
    display.update(TextDelta(item_id="a", delta="Draft"))
    assert display.update(message("Final", "a")) == "Final"
    assert display.update(retry()) is None
    assert display.text == "Final"


def test_stream_text_clears_a_draft_when_a_silent_retry_reuses_the_message_id():
    display = StreamText()
    started = ItemStarted(item=MessageItem(id="a", raw={}, role="assistant", text=""))
    assert display.update(started) is None
    assert display.update(TextDelta(item_id="a", delta="Ticket 42 ")) == "Ticket 42 "
    assert display.update(started) == ""
    assert display.update(TextDelta(item_id="a", delta="No ticket")) == "No ticket"
    assert display.update(message("No ticket was created.", "a")) == "No ticket was created."


@pytest.mark.parametrize(
    "replacement",
    [TextDelta(item_id="c", delta="No ticket"), message("No ticket", "c")],
    ids=["delta", "completion"],
)
def test_stream_text_replaces_a_draft_without_a_start_or_retry_event(replacement):
    display = StreamText()
    display.update(message("Checking.", "a"))
    display.update(TextDelta(item_id="b", delta="Ticket 42 "))
    assert display.update(replacement) == "Checking.\n\nNo ticket"


def test_stream_text_drops_an_abandoned_draft_when_the_turn_ends():
    display = StreamText()
    display.update(TextDelta(item_id="a", delta="Ticket 42 "))
    result = RunResult(
        turn_id="turn",
        final_output=None,
        new_items=[],
        usage=Usage(responses=[]),
        state=ConversationState(thread_id="thread"),
    )
    assert display.update(result) == ""
    assert display.update(result) is None


@pytest.mark.parametrize("answer", ["Ticket 42 is created.", "No ticket was created."])
def test_stream_text_replaces_partial_wire_retry_without_changing_events(mock_model, answer):
    # Raw wire events reproduce a disconnected response; ordinary scripted replies complete.
    def emit(ident, text, complete):
        item = {"type": "message", "id": ident, "role": "assistant", "content": []}
        events = [
            {"type": "response.created", "response": {"id": f"resp_{ident}"}},
            {"type": "response.output_item.added", "output_index": 0, "item": item},
            {
                "type": "response.output_text.delta",
                "item_id": ident,
                "output_index": 0,
                "content_index": 0,
                "delta": text,
            },
        ]
        if complete:
            events.extend(
                [
                    {
                        "type": "response.output_item.done",
                        "output_index": 0,
                        "item": {
                            **item,
                            "content": [{"type": "output_text", "text": text}],
                            "status": "completed",
                        },
                    },
                    {
                        "type": "response.completed",
                        "response": {
                            "id": f"resp_{ident}",
                            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                        },
                    },
                ]
            )
        mock_model.events(*events)

    emit("first", "Ticket 42 ", False)
    emit("second", answer, True)

    async def run():
        display = StreamText()
        snapshots, deltas, retries = [], [], []
        async with Agent(model="test", subagents=False).stream(
            "Question", environment=None
        ) as stream:
            async for event in stream:
                if isinstance(event, TextDelta):
                    deltas.append(event.delta)
                if isinstance(event, RunRetrying):
                    retries.append(event)
                snapshot = display.update(event)
                if snapshot is not None:
                    snapshots.append(snapshot)
            result = await stream.get_final_result()
        assert deltas == ["Ticket 42 ", answer]
        assert "".join(deltas) == "Ticket 42 " + answer
        assert retries
        assert snapshots == ["Ticket 42 ", "", answer]
        assert display.text == result.output_text == answer
        completed = [event for event in result.new_items if isinstance(event, MessageItem)]
        assert completed and all(item.id is not None for item in completed)

    asyncio.run(asyncio.wait_for(run(), 15))
