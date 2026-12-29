from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any, cast

import pytest
from openai.types.chat import ChatCompletion, ChatCompletionChunk, ChatCompletionMessage
from openai.types.chat.chat_completion_chunk import Choice, ChoiceDelta
from openai.types.completion_usage import (
    CompletionTokensDetails,
    CompletionUsage,
    PromptTokensDetails,
)
from openai.types.responses import (
    Response,
    ResponseOutputMessage,
    ResponseOutputText,
    ResponseReasoningItem,
)

from agents.model_settings import ModelSettings
from agents.models.chatcmpl_converter import Converter
from agents.models.chatcmpl_stream_handler import ChatCmplStreamHandler
from agents.models.interface import ModelTracing
from agents.models.openai_chatcompletions import OpenAIChatCompletionsModel
from agents.models.openai_provider import OpenAIProvider


@pytest.mark.parametrize("as_tuple", [False, True], ids=["list", "tuple"])
def test_plaintext_reasoning_round_trips_on_its_assistant_message(as_tuple: bool) -> None:
    message = ChatCompletionMessage.model_validate(
        {
            "role": "assistant",
            "content": "The answer is 42.",
            "reasoning": "I should calculate this carefully.",
        }
    )

    items = Converter.message_to_output_items(
        message,
        provider_data={"model": "openrouter/reasoning-model", "response_id": "chatcmpl-test"},
    )
    history = [item.model_dump() for item in items]
    if as_tuple:
        history[0]["content"] = tuple(history[0]["content"])
    messages = Converter.items_to_messages(history, model="openrouter/reasoning-model")

    assert len(items) == 2
    assert isinstance(items[0], ResponseReasoningItem)
    assert items[0].content
    assert items[0].content[0].text == "I should calculate this carefully."
    assert messages == [
        {
            "role": "assistant",
            "content": "The answer is 42.",
            "reasoning": "I should calculate this carefully.",
        }
    ]


def test_plaintext_reasoning_round_trips_with_a_tool_call() -> None:
    message = ChatCompletionMessage.model_validate(
        {
            "role": "assistant",
            "content": None,
            "reasoning": "I should call the weather tool.",
            "tool_calls": [
                {
                    "id": "call-weather",
                    "type": "function",
                    "function": {"name": "get_weather", "arguments": '{"city":"Tokyo"}'},
                }
            ],
        }
    )

    items = Converter.message_to_output_items(
        message,
        provider_data={"model": "openrouter/reasoning-model"},
    )
    messages = Converter.items_to_messages(
        [item.model_dump() for item in items], model="openrouter/reasoning-model"
    )

    assert len(messages) == 1
    assistant = messages[0]
    assert assistant["role"] == "assistant"
    assert assistant["content"] is None
    assert assistant["reasoning"] == "I should call the weather tool."  # type: ignore[typeddict-item]
    assert len(assistant["tool_calls"]) == 1  # type: ignore[typeddict-item]


@pytest.mark.parametrize(
    ("model", "field"),
    [("deepseek-chat", "reasoning_content"), ("openrouter/reasoning-model", "reasoning")],
)
@pytest.mark.parametrize(
    "tool_first", [False, True], ids=["legacy-text-first", "stream-tool-first"]
)
def test_reasoning_after_buffered_assistant_text(model: str, field: str, tool_first: bool) -> None:
    call = {"id": "call_1", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}
    previous = {"role": "assistant", "content": "Previous answer", field: "First"}
    current = {
        "role": "assistant",
        "content": "Checking now",
        field: "Second",
        "tool_calls": [call],
    }
    history: list[Any] = []
    for response_id, message in (("previous", previous), ("current", current)):
        # Older histories may lack response IDs but have two distinct text messages.
        metadata = {"model": model}
        if tool_first:
            metadata["response_id"] = response_id
        items = Converter.message_to_output_items(
            ChatCompletionMessage.model_validate(message), provider_data=metadata
        )
        history.extend(item.model_dump() for item in items)
    if tool_first:
        # The previous answer may come from a saved stream with per-chunk IDs.
        history[0]["provider_data"]["response_id"] = "previous-reasoning"
        # Streaming can emit the call before its text.
        history[-2], history[-1] = history[-1], history[-2]
    history.append({"type": "function_call_output", "call_id": "call_1", "output": "42"})

    assert Converter.items_to_messages(history, model=model) == [
        previous,
        current,
        {"role": "tool", "tool_call_id": "call_1", "content": "42"},
    ]


@pytest.mark.parametrize("content", ["Checking now", None], ids=["text-first", "tool-only"])
def test_reasoning_only_response_is_not_replayed_on_a_later_call(content: str | None) -> None:
    model = "deepseek-chat"
    call = {"id": "call_1", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}
    previous = {"role": "assistant", "content": "Previous answer"}
    reasoning_only = {"role": "assistant", "content": None, "reasoning_content": "Unfinished"}
    current = {"role": "assistant", "content": content, "tool_calls": [call]}
    history: list[Any] = []
    # Each reasoning-only completion replaces the last one without producing any text.
    for index, message in enumerate((previous, reasoning_only, reasoning_only, current)):
        # The first historical completion may not identify its response.
        metadata = {"model": model}
        if index != 1:
            metadata["response_id"] = f"response-{index}"
        items = Converter.message_to_output_items(
            ChatCompletionMessage.model_validate(message),
            provider_data=metadata,
        )
        history.extend(item.model_dump() for item in items)
    history.append({"type": "function_call_output", "call_id": "call_1", "output": "42"})

    assert Converter.items_to_messages(history, model=model) == [
        previous,
        current,
        {"role": "tool", "tool_call_id": "call_1", "content": "42"},
    ]


def test_user_message_clears_unconsumed_reasoning_after_buffered_text() -> None:
    prior = ChatCompletionMessage(role="assistant", content="Previous answer")
    history: list[Any] = [item.model_dump() for item in Converter.message_to_output_items(prior)]
    history.extend(
        [
            {"type": "reasoning", "summary": [{"type": "summary_text", "text": "Old reasoning"}]},
            {"role": "user", "content": "New turn"},
            {"type": "function_call", "call_id": "call_1", "name": "lookup", "arguments": "{}"},
        ]
    )
    previous, user, assistant = Converter.items_to_messages(history, model="deepseek-chat")
    assert previous == {"role": "assistant", "content": "Previous answer"}
    assert user == {"role": "user", "content": "New turn"}
    assert assistant["role"] == "assistant"
    assert assistant.get("tool_calls")
    assert "reasoning_content" not in assistant


def test_plaintext_reasoning_is_not_replayed_to_a_different_model() -> None:
    message = ChatCompletionMessage.model_validate(
        {"role": "assistant", "content": "Answer", "reasoning": "Private reasoning"}
    )
    items = Converter.message_to_output_items(
        message,
        provider_data={"model": "openrouter/model-a"},
    )

    messages = Converter.items_to_messages(
        [item.model_dump() for item in items], model="openrouter/model-b"
    )

    assert len(messages) == 1
    assert "reasoning" not in messages[0]


@pytest.mark.parametrize(
    "intervening_reasoning",
    [
        {
            "id": "__fake_id__",
            "summary": [],
            "type": "reasoning",
            "content": [{"text": "Foreign reasoning", "type": "reasoning_text"}],
            "provider_data": {
                "model": "openrouter/model-b",
                "_chat_completions_reasoning_field": "reasoning",
            },
        },
        {
            "id": "__fake_id__",
            "summary": [{"text": "Higher-fidelity reasoning", "type": "summary_text"}],
            "type": "reasoning",
            "content": None,
            "provider_data": {"model": "openrouter/model-a"},
        },
    ],
)
def test_intervening_reasoning_item_clears_pending_plaintext_reasoning(
    intervening_reasoning: dict[str, Any],
) -> None:
    items: list[Any] = [
        {
            "id": "__fake_id__",
            "summary": [],
            "type": "reasoning",
            "content": [{"text": "Stale reasoning", "type": "reasoning_text"}],
            "provider_data": {
                "model": "openrouter/model-a",
                "_chat_completions_reasoning_field": "reasoning",
            },
        },
        intervening_reasoning,
        {
            "id": "__fake_id__",
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [
                {
                    "type": "output_text",
                    "text": "Answer",
                    "annotations": [],
                    "logprobs": [],
                }
            ],
        },
    ]

    messages = Converter.items_to_messages(items, model="openrouter/model-a")

    assert len(messages) == 1
    assert "reasoning" not in messages[0]


def test_plaintext_reasoning_item_clears_pending_native_reasoning_content() -> None:
    items: list[Any] = [
        {
            "id": "__fake_id__",
            "summary": [{"text": "Stale native reasoning", "type": "summary_text"}],
            "type": "reasoning",
            "content": None,
            "provider_data": {"model": "deepseek-r1"},
        },
        {
            "id": "__fake_id__",
            "summary": [],
            "type": "reasoning",
            "content": [{"text": "Fresh plaintext reasoning", "type": "reasoning_text"}],
            "provider_data": {
                "model": "deepseek-r1",
                "_chat_completions_reasoning_field": "reasoning",
            },
        },
        {
            "id": "__fake_id__",
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [
                {
                    "type": "output_text",
                    "text": "Answer",
                    "annotations": [],
                    "logprobs": [],
                }
            ],
        },
    ]

    messages = Converter.items_to_messages(items, model="deepseek-r1")

    assert len(messages) == 1
    assert messages[0]["reasoning"] == "Fresh plaintext reasoning"  # type: ignore[typeddict-item]
    assert "reasoning_content" not in messages[0]


def test_native_thinking_blocks_take_precedence_over_marked_plaintext_reasoning() -> None:
    items: list[Any] = [
        {
            "id": "__fake_id__",
            "summary": [],
            "type": "reasoning",
            "content": [{"text": "Plaintext reasoning", "type": "reasoning_text"}],
            "provider_data": {
                "model": "anthropic/claude-x",
                "_chat_completions_reasoning_field": "reasoning",
                "thinking_blocks": [
                    {"type": "thinking", "thinking": "Native thinking", "signature": "sig"}
                ],
            },
        },
        {
            "id": "__fake_id__",
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [
                {
                    "type": "output_text",
                    "text": "Answer",
                    "annotations": [],
                    "logprobs": [],
                }
            ],
        },
    ]

    messages = Converter.items_to_messages(
        items,
        model="anthropic/claude-x",
        preserve_thinking_blocks=True,
    )

    assert len(messages) == 1
    assert messages[0]["thinking_blocks"] == [  # type: ignore[typeddict-item]
        {"type": "thinking", "thinking": "Native thinking", "signature": "sig"}
    ]
    assert "reasoning" not in messages[0]


@pytest.mark.parametrize("native_thinking_blocks", [False, True])
def test_plaintext_reasoning_item_clears_pending_thinking_blocks(
    native_thinking_blocks: bool,
) -> None:
    provider_data: dict[str, Any] = {"model": "anthropic/claude-x"}
    if native_thinking_blocks:
        provider_data["thinking_blocks"] = [
            {"type": "thinking", "thinking": "Stale thinking", "signature": "sig"}
        ]
    items: list[Any] = [
        {
            "id": "__fake_id__",
            "summary": [],
            "type": "reasoning",
            "content": [{"text": "Stale thinking", "type": "reasoning_text"}],
            "provider_data": provider_data,
        },
        {
            "id": "__fake_id__",
            "summary": [],
            "type": "reasoning",
            "content": [{"text": "Fresh plaintext reasoning", "type": "reasoning_text"}],
            "provider_data": {
                "model": "anthropic/claude-x",
                "_chat_completions_reasoning_field": "reasoning",
            },
        },
        {
            "id": "__fake_id__",
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [
                {
                    "type": "output_text",
                    "text": "Answer",
                    "annotations": [],
                    "logprobs": [],
                }
            ],
        },
    ]

    messages = Converter.items_to_messages(
        items,
        model="anthropic/claude-x",
        preserve_thinking_blocks=True,
    )

    assert messages == [
        {
            "role": "assistant",
            "content": "Answer",
            "reasoning": "Fresh plaintext reasoning",
        }
    ]


def test_reasoning_content_takes_precedence_over_plaintext_reasoning() -> None:
    message = ChatCompletionMessage.model_validate(
        {
            "role": "assistant",
            "content": "Answer",
            "reasoning": "Plaintext reasoning",
            "reasoning_content": "Existing reasoning content",
        }
    )

    items = Converter.message_to_output_items(
        message,
        provider_data={"model": "deepseek-reasoner"},
    )
    messages = Converter.items_to_messages(
        [item.model_dump() for item in items], model="deepseek-reasoner"
    )

    reasoning_item = cast(ResponseReasoningItem, items[0])
    assert reasoning_item.content is None
    assert reasoning_item.summary[0].text == "Existing reasoning content"
    assert messages[0]["reasoning_content"] == "Existing reasoning content"  # type: ignore[typeddict-item]
    assert "reasoning" not in messages[0]


# Helper functions to create test objects consistently
def create_content_delta(content: str) -> dict[str, Any]:
    """Create a delta dictionary with regular content"""
    return {"content": content, "role": None, "function_call": None, "tool_calls": None}


def create_reasoning_delta(content: str) -> dict[str, Any]:
    """Create a delta dictionary with reasoning content. The Only difference is reasoning_content"""
    return {
        "content": None,
        "role": None,
        "function_call": None,
        "tool_calls": None,
        "reasoning_content": content,
    }


def create_chunk(delta: dict[str, Any], include_usage: bool = False) -> ChatCompletionChunk:
    """Create a ChatCompletionChunk with the given delta"""
    # Create a ChoiceDelta object from the dictionary
    delta_obj = ChoiceDelta(
        content=delta.get("content"),
        role=delta.get("role"),
        function_call=delta.get("function_call"),
        tool_calls=delta.get("tool_calls"),
    )

    # Add reasoning_content attribute dynamically if present in the delta
    if "reasoning_content" in delta:
        # Use direct assignment for the reasoning_content attribute
        delta_obj_any = cast(Any, delta_obj)
        delta_obj_any.reasoning_content = delta["reasoning_content"]

    # Create the chunk
    chunk = ChatCompletionChunk(
        id="chunk-id",
        created=1,
        model="deepseek is usually expected",
        object="chat.completion.chunk",
        choices=[Choice(index=0, delta=delta_obj)],
    )

    if include_usage:
        chunk.usage = CompletionUsage(
            completion_tokens=4,
            prompt_tokens=2,
            total_tokens=6,
            completion_tokens_details=CompletionTokensDetails(reasoning_tokens=2),
            prompt_tokens_details=PromptTokensDetails(cached_tokens=0),
        )

    return chunk


async def create_fake_stream(
    chunks: list[ChatCompletionChunk],
) -> AsyncIterator[ChatCompletionChunk]:
    for chunk in chunks:
        yield chunk
    terminal_chunk = create_chunk({})
    terminal_chunk.choices[0].finish_reason = "stop"
    yield terminal_chunk


async def _completed_stream_history(model: str, chunks: list[ChatCompletionChunk]) -> list[Any]:
    # Exercise provider chunk ordering and metadata through the completed event used by the runner.
    response = Response(
        id="resp-id",
        created_at=0,
        model=model,
        object="response",
        output=[],
        tool_choice="none",
        tools=[],
        parallel_tool_calls=True,
    )
    message_indexes: list[int] = []
    async for event in ChatCmplStreamHandler.handle_stream(
        response, cast(Any, create_fake_stream(chunks)), model=model
    ):
        if (
            event.type in ("response.output_item.added", "response.output_item.done")
            and event.item.type == "message"
        ):
            message_indexes.append(event.output_index)
        if event.type == "response.completed":
            assert message_indexes
            for index in message_indexes:
                assert event.response.output[index].type == "message"
            return [item.model_dump() for item in event.response.output]
    raise AssertionError("Missing response.completed event")


async def test_late_reasoning_keeps_the_streamed_call_with_its_text() -> None:
    model = "deepseek-chat"
    call = {"id": "call_1", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}
    chunks = [
        create_chunk({"tool_calls": [dict(call, index=0)]}),
        create_chunk(create_content_delta("Checking now")),
        create_chunk(create_reasoning_delta("Check the value")),
    ]
    history = await _completed_stream_history(model, chunks)
    assert [item["type"] for item in history] == ["reasoning", "message", "function_call"]
    history.append({"type": "function_call_output", "call_id": "call_1", "output": "42"})
    assert Converter.items_to_messages(history, model=model) == [
        {
            "role": "assistant",
            "content": "Checking now",
            "reasoning_content": "Check the value",
            "tool_calls": [call],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "42"},
    ]


@pytest.mark.parametrize(
    ("legacy", "text_first", "reasoning"),
    [
        pytest.param(False, False, True, id="chained-stream"),
        pytest.param(True, False, True, id="saved-stream"),
        pytest.param(True, True, True, id="saved-stream-text-first"),
        pytest.param(True, True, False, id="saved-stream-without-reasoning"),
        pytest.param(False, False, False, id="chained-stream-without-reasoning"),
        pytest.param(False, True, False, id="chained-stream-text-first"),
    ],
)
async def test_replay_keeps_one_assistant_for_per_chunk_ids(
    legacy: bool, text_first: bool, reasoning: bool
) -> None:
    model = "deepseek-chat"
    calls = [
        {"id": f"call_{i}", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}
        for i in range(2)
    ]
    text = create_chunk(create_content_delta("Checking now"))
    tools = [create_chunk({"tool_calls": [dict(call, index=i)]}) for i, call in enumerate(calls)]
    chunks = [text, *tools] if text_first else [*tools, text]
    if reasoning:
        chunks.insert(0, create_chunk(create_reasoning_delta("Check both")))
    # Some adapters assign a different ID to every chunk of a single response.
    for i, chunk in enumerate(chunks):
        chunk.id = f"chunk-{i}"
    history = await _completed_stream_history(model, chunks)
    if legacy:
        # Older SDKs saved each item's chunk ID even within a single assistant turn.
        for i, item in enumerate(history):
            item["provider_data"] = {"model": model, "response_id": f"chunk-{i}"}
    else:
        previous = ChatCompletionMessage(role="assistant", content="Previous answer")
        # A provider can reuse the same ID on the next response.
        prior_id = "prior" if reasoning else "chunk-0"
        prior = Converter.message_to_output_items(previous, provider_data={"response_id": prior_id})
        prefix = [item.model_dump() for item in prior]
        if reasoning:
            # An older reasoning item without an ID must not hide the previous text's ID.
            prefix.append(
                {"type": "reasoning", "summary": [{"type": "summary_text", "text": "Unfinished"}]}
            )
        history = prefix + history
    history.extend(
        {"type": "function_call_output", "call_id": call["id"], "output": "42"} for call in calls
    )
    messages = Converter.items_to_messages(history, model=model)
    if not legacy:
        assert messages.pop(0) == {"role": "assistant", "content": "Previous answer"}
    assert messages == [
        {
            "role": "assistant",
            "content": "Checking now",
            **({"reasoning_content": "Check both"} if reasoning else {}),
            "tool_calls": calls,
        },
        {"role": "tool", "tool_call_id": "call_0", "content": "42"},
        {"role": "tool", "tool_call_id": "call_1", "content": "42"},
    ]


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
async def test_stream_response_yields_events_for_reasoning_content(monkeypatch) -> None:
    """
    Validate that when a model streams reasoning content,
    `stream_response` emits the appropriate sequence of events including
    `response.reasoning_summary_text.delta` events for each chunk of the reasoning content and
    constructs a completed response with a `ResponseReasoningItem` part.
    """
    # Create test chunks
    chunks = [
        # Reasoning content chunks
        create_chunk(create_reasoning_delta("Let me think")),
        create_chunk(create_reasoning_delta(" about this")),
        # Regular content chunks
        create_chunk(create_content_delta("The answer")),
        create_chunk(create_content_delta(" is 42"), include_usage=True),
    ]

    async def patched_fetch_response(self, *args, **kwargs):
        resp = Response(
            id="resp-id",
            created_at=0,
            model="fake-model",
            object="response",
            output=[],
            tool_choice="none",
            tools=[],
            parallel_tool_calls=False,
        )
        return resp, create_fake_stream(chunks)

    monkeypatch.setattr(OpenAIChatCompletionsModel, "_fetch_response", patched_fetch_response)
    model = OpenAIProvider(use_responses=False).get_model("gpt-4")
    output_events = []
    async for event in model.stream_response(
        system_instructions=None,
        input="",
        model_settings=ModelSettings(),
        tools=[],
        output_schema=None,
        handoffs=[],
        tracing=ModelTracing.DISABLED,
        previous_response_id=None,
        conversation_id=None,
        prompt=None,
    ):
        output_events.append(event)

    # verify reasoning content events were emitted
    reasoning_delta_events = [
        e for e in output_events if e.type == "response.reasoning_summary_text.delta"
    ]
    assert len(reasoning_delta_events) == 2
    assert reasoning_delta_events[0].delta == "Let me think"
    assert reasoning_delta_events[1].delta == " about this"

    reasoning_done_index = next(
        index
        for index, event in enumerate(output_events)
        if event.type == "response.reasoning_summary_part.done"
    )
    first_text_delta_index = next(
        index
        for index, event in enumerate(output_events)
        if event.type == "response.output_text.delta"
    )
    assert reasoning_done_index < first_text_delta_index

    # verify regular content events were emitted
    content_delta_events = [e for e in output_events if e.type == "response.output_text.delta"]
    assert len(content_delta_events) == 2
    assert content_delta_events[0].delta == "The answer"
    assert content_delta_events[1].delta == " is 42"

    assistant_message_index_events = []
    for event in output_events:
        event_any = cast(Any, event)
        if event.type in {"response.output_item.added", "response.output_item.done"}:
            if event_any.item.type == "message":
                assistant_message_index_events.append(event_any)
        elif event.type in {
            "response.content_part.added",
            "response.output_text.delta",
            "response.content_part.done",
        }:
            assistant_message_index_events.append(event_any)

    assert assistant_message_index_events
    for event in assistant_message_index_events:
        assert event.output_index == 1
        assert type(event.output_index) is int

    # verify the final response contains both types of content
    response_event = output_events[-1]
    assert response_event.type == "response.completed"
    assert len(response_event.response.output) == 2

    # first item should be reasoning
    assert isinstance(response_event.response.output[0], ResponseReasoningItem)
    assert response_event.response.output[0].summary[0].text == "Let me think about this"

    # second item should be message with text
    assert isinstance(response_event.response.output[1], ResponseOutputMessage)
    assert isinstance(response_event.response.output[1].content[0], ResponseOutputText)
    assert response_event.response.output[1].content[0].text == "The answer is 42"


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
async def test_stream_response_keeps_reasoning_item_open_across_interleaved_text(
    monkeypatch,
) -> None:
    chunks = [
        create_chunk(create_reasoning_delta("Let me think")),
        create_chunk(create_content_delta("The answer")),
        create_chunk(create_reasoning_delta(" more carefully")),
        create_chunk(create_content_delta(" is 42"), include_usage=True),
    ]

    async def patched_fetch_response(self, *args, **kwargs):
        resp = Response(
            id="resp-id",
            created_at=0,
            model="fake-model",
            object="response",
            output=[],
            tool_choice="none",
            tools=[],
            parallel_tool_calls=False,
        )
        return resp, create_fake_stream(chunks)

    monkeypatch.setattr(OpenAIChatCompletionsModel, "_fetch_response", patched_fetch_response)
    model = OpenAIProvider(use_responses=False).get_model("gpt-4")
    output_events = []
    async for event in model.stream_response(
        system_instructions=None,
        input="",
        model_settings=ModelSettings(),
        tools=[],
        output_schema=None,
        handoffs=[],
        tracing=ModelTracing.DISABLED,
        previous_response_id=None,
        conversation_id=None,
        prompt=None,
    ):
        output_events.append(event)

    reasoning_part_added_events = [
        event for event in output_events if event.type == "response.reasoning_summary_part.added"
    ]
    assert [event.summary_index for event in reasoning_part_added_events] == [0, 1]

    reasoning_part_done_events = [
        event for event in output_events if event.type == "response.reasoning_summary_part.done"
    ]
    assert [event.summary_index for event in reasoning_part_done_events] == [0, 1]

    first_reasoning_done_index = output_events.index(reasoning_part_done_events[0])
    first_text_delta_index = next(
        index
        for index, event in enumerate(output_events)
        if event.type == "response.output_text.delta"
    )
    second_reasoning_delta_index = next(
        index
        for index, event in enumerate(output_events)
        if event.type == "response.reasoning_summary_text.delta" and event.summary_index == 1
    )
    reasoning_item_done_index = next(
        index
        for index, event in enumerate(output_events)
        if event.type == "response.output_item.done" and event.item.type == "reasoning"
    )

    assert first_reasoning_done_index < first_text_delta_index
    assert second_reasoning_delta_index > first_text_delta_index
    assert reasoning_item_done_index > second_reasoning_delta_index

    response_event = output_events[-1]
    assert response_event.type == "response.completed"
    assert isinstance(response_event.response.output[0], ResponseReasoningItem)
    assert [summary.text for summary in response_event.response.output[0].summary] == [
        "Let me think",
        " more carefully",
    ]


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
async def test_get_response_with_reasoning_content(monkeypatch) -> None:
    """
    Test that when a model returns reasoning content in addition to regular content,
    `get_response` properly includes both in the response output.
    """
    # create a message with reasoning content
    msg = ChatCompletionMessage(
        role="assistant",
        content="The answer is 42",
    )
    # Use dynamic attribute for reasoning_content
    # We need to cast to Any to avoid mypy errors since reasoning_content is not a defined attribute
    msg_with_reasoning = cast(Any, msg)
    msg_with_reasoning.reasoning_content = "Let me think about this question carefully"

    # create a choice with the message
    mock_choice = {
        "index": 0,
        "finish_reason": "stop",
        "message": msg_with_reasoning,
        "delta": None,
    }

    chat = ChatCompletion(
        id="resp-id",
        created=0,
        model="deepseek is expected",
        object="chat.completion",
        choices=[mock_choice],  # type: ignore[list-item]
        usage=CompletionUsage(
            completion_tokens=10,
            prompt_tokens=5,
            total_tokens=15,
            completion_tokens_details=CompletionTokensDetails(reasoning_tokens=6),
            prompt_tokens_details=PromptTokensDetails(cached_tokens=0),
        ),
    )

    async def patched_fetch_response(self, *args, **kwargs):
        return chat

    monkeypatch.setattr(OpenAIChatCompletionsModel, "_fetch_response", patched_fetch_response)
    model = OpenAIProvider(use_responses=False).get_model("gpt-4")
    resp = await model.get_response(
        system_instructions=None,
        input="",
        model_settings=ModelSettings(),
        tools=[],
        output_schema=None,
        handoffs=[],
        tracing=ModelTracing.DISABLED,
        previous_response_id=None,
        conversation_id=None,
        prompt=None,
    )

    # should have produced a reasoning item and a message with text content
    assert len(resp.output) == 2

    # first output should be the reasoning item
    assert isinstance(resp.output[0], ResponseReasoningItem)
    assert resp.output[0].summary[0].text == "Let me think about this question carefully"

    # second output should be the message with text content
    assert isinstance(resp.output[1], ResponseOutputMessage)
    assert isinstance(resp.output[1].content[0], ResponseOutputText)
    assert resp.output[1].content[0].text == "The answer is 42"


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
async def test_stream_response_preserves_usage_from_earlier_chunk(monkeypatch) -> None:
    """
    Test that when an earlier chunk has usage data and later chunks don't,
    the usage from the earlier chunk is preserved in the final response.
    This handles cases where some providers (e.g., LiteLLM) may not include
    usage in every chunk.
    """
    # Create test chunks where first chunk has usage, last chunk doesn't
    chunks = [
        create_chunk(create_content_delta("Hello"), include_usage=True),  # Has usage
        create_chunk(create_content_delta("")),  # No usage (usage=None)
    ]

    async def patched_fetch_response(self, *args, **kwargs):
        resp = Response(
            id="resp-id",
            created_at=0,
            model="fake-model",
            object="response",
            output=[],
            tool_choice="none",
            tools=[],
            parallel_tool_calls=False,
        )
        return resp, create_fake_stream(chunks)

    monkeypatch.setattr(OpenAIChatCompletionsModel, "_fetch_response", patched_fetch_response)
    model = OpenAIProvider(use_responses=False).get_model("gpt-4")
    output_events = []
    async for event in model.stream_response(
        system_instructions=None,
        input="",
        model_settings=ModelSettings(),
        tools=[],
        output_schema=None,
        handoffs=[],
        tracing=ModelTracing.DISABLED,
        previous_response_id=None,
        conversation_id=None,
        prompt=None,
    ):
        output_events.append(event)

    # Verify the final response preserves usage from the first chunk
    response_event = output_events[-1]
    assert response_event.type == "response.completed"
    assert response_event.response.usage is not None
    assert response_event.response.usage.input_tokens == 2
    assert response_event.response.usage.output_tokens == 4
    assert response_event.response.usage.total_tokens == 6


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
async def test_stream_response_with_empty_reasoning_content(monkeypatch) -> None:
    """
    Test that when a model streams empty reasoning content,
    the response still processes correctly without errors.
    """
    # create test chunks with empty reasoning content
    chunks = [
        create_chunk(create_reasoning_delta("")),
        create_chunk(create_content_delta("The answer is 42"), include_usage=True),
    ]

    async def patched_fetch_response(self, *args, **kwargs):
        resp = Response(
            id="resp-id",
            created_at=0,
            model="fake-model",
            object="response",
            output=[],
            tool_choice="none",
            tools=[],
            parallel_tool_calls=False,
        )
        return resp, create_fake_stream(chunks)

    monkeypatch.setattr(OpenAIChatCompletionsModel, "_fetch_response", patched_fetch_response)
    model = OpenAIProvider(use_responses=False).get_model("gpt-4")
    output_events = []
    async for event in model.stream_response(
        system_instructions=None,
        input="",
        model_settings=ModelSettings(),
        tools=[],
        output_schema=None,
        handoffs=[],
        tracing=ModelTracing.DISABLED,
        previous_response_id=None,
        conversation_id=None,
        prompt=None,
    ):
        output_events.append(event)

    # verify the final response contains the content
    response_event = output_events[-1]
    assert response_event.type == "response.completed"

    # should only have the message, not an empty reasoning item
    assert len(response_event.response.output) == 1
    assert isinstance(response_event.response.output[0], ResponseOutputMessage)
    assert isinstance(response_event.response.output[0].content[0], ResponseOutputText)
    assert response_event.response.output[0].content[0].text == "The answer is 42"
