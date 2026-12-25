from __future__ import annotations

import json as json_module
from copy import deepcopy
from typing import Any, cast
from unittest.mock import patch

import pytest
from openai.types.responses import ResponseOutputMessage, ResponseOutputText
from openai.types.responses.response_reasoning_item import ResponseReasoningItem

from agents import (
    Agent,
    HandoffInputData,
    OpenAIResponsesModel,
    RunContextWrapper,
    get_conversation_history_wrappers,
    reset_conversation_history_wrappers,
    set_conversation_history_wrappers,
)
from agents.extensions.handoff_filters import nest_handoff_history, remove_all_tools
from agents.items import (
    HandoffOutputItem,
    MCPApprovalRequestItem,
    MCPApprovalResponseItem,
    MCPListToolsItem,
    MessageOutputItem,
    ProviderItem,
    ReasoningItem,
    ToolApprovalItem,
    ToolCallItem,
    ToolCallOutputItem,
    ToolSearchCallItem,
    ToolSearchOutputItem,
    TResponseInputItem,
)


def fake_agent():
    return Agent(
        name="fake_agent",
    )


def _get_message_input_item(content: str) -> TResponseInputItem:
    return {
        "role": "assistant",
        "content": content,
    }


def _get_user_input_item(content: str) -> TResponseInputItem:
    return {
        "role": "user",
        "content": content,
    }


def _get_reasoning_input_item() -> TResponseInputItem:
    return {"id": "rid", "summary": [], "type": "reasoning"}


def _get_function_result_input_item(content: str) -> TResponseInputItem:
    return {
        "call_id": "1",
        "output": content,
        "type": "function_call_output",
    }


def _get_tool_search_call_input_item() -> dict[str, Any]:
    return {
        "type": "tool_search_call",
        "arguments": {"paths": ["crm"], "query": "profile"},
        "status": "completed",
    }


def _get_tool_search_result_input_item() -> dict[str, Any]:
    return {
        "type": "tool_search_output",
        "tools": [{"type": "tool_reference", "namespace": "crm", "function_name": "lookup"}],
    }


def _get_message_output_run_item(content: str) -> MessageOutputItem:
    return MessageOutputItem(
        agent=fake_agent(),
        raw_item=ResponseOutputMessage(
            id="1",
            content=[
                ResponseOutputText(text=content, annotations=[], type="output_text", logprobs=[])
            ],
            role="assistant",
            status="completed",
            type="message",
        ),
    )


def _get_tool_output_run_item(content: str) -> ToolCallOutputItem:
    return ToolCallOutputItem(
        agent=fake_agent(),
        raw_item={
            "call_id": "1",
            "output": content,
            "type": "function_call_output",
        },
        output=content,
    )


def _get_tool_search_call_run_item() -> ToolSearchCallItem:
    return ToolSearchCallItem(agent=fake_agent(), raw_item=_get_tool_search_call_input_item())


def _get_tool_search_output_run_item() -> ToolSearchOutputItem:
    return ToolSearchOutputItem(agent=fake_agent(), raw_item=_get_tool_search_result_input_item())


def _get_handoff_input_item(content: str) -> TResponseInputItem:
    return {
        "call_id": "1",
        "output": content,
        "type": "function_call_output",
    }


def _get_handoff_output_run_item(content: str) -> HandoffOutputItem:
    return HandoffOutputItem(
        agent=fake_agent(),
        raw_item={
            "call_id": "1",
            "output": content,
            "type": "function_call_output",
        },
        source_agent=fake_agent(),
        target_agent=fake_agent(),
    )


def _get_reasoning_output_run_item() -> ReasoningItem:
    return ReasoningItem(
        agent=fake_agent(), raw_item=ResponseReasoningItem(id="rid", summary=[], type="reasoning")
    )


def handoff_data(
    input_history: tuple[TResponseInputItem, ...] | str = (),
    pre_handoff_items: tuple[Any, ...] = (),
    new_items: tuple[Any, ...] = (),
) -> HandoffInputData:
    return HandoffInputData(
        input_history=input_history,
        pre_handoff_items=pre_handoff_items,
        new_items=new_items,
        run_context=RunContextWrapper(context=()),
    )


def _as_message(item: TResponseInputItem) -> dict[str, Any]:
    assert isinstance(item, dict)
    role = item.get("role")
    assert isinstance(role, str)
    assert role in {"assistant", "user", "system", "developer"}
    return cast(dict[str, Any], item)


def test_nest_handoff_history_with_string_input() -> None:
    """Test that string input_history is normalized correctly."""
    data = handoff_data(
        input_history="Hello, this is a string input",
    )

    nested = nest_handoff_history(data)

    assert isinstance(nested.input_history, tuple)
    assert len(nested.input_history) == 1
    summary = _as_message(nested.input_history[0])
    assert summary["role"] == "assistant"
    summary_content = summary["content"]
    assert "Hello" in summary_content


def test_empty_data():
    handoff_input_data = handoff_data()
    filtered_data = remove_all_tools(handoff_input_data)
    assert filtered_data == handoff_input_data


def test_str_historyonly():
    handoff_input_data = handoff_data(
        input_history="Hello",
    )
    filtered_data = remove_all_tools(handoff_input_data)
    assert filtered_data == handoff_input_data


def test_str_history_and_list():
    handoff_input_data = handoff_data(
        input_history="Hello",
        new_items=(_get_message_output_run_item("Hello"),),
    )
    filtered_data = remove_all_tools(handoff_input_data)
    assert filtered_data == handoff_input_data


def test_list_history_and_list():
    handoff_input_data = handoff_data(
        input_history=(_get_message_input_item("Hello"),),
        pre_handoff_items=(_get_message_output_run_item("123"),),
        new_items=(_get_message_output_run_item("World"),),
    )
    filtered_data = remove_all_tools(handoff_input_data)
    assert filtered_data == handoff_input_data


def test_removes_tools_from_history():
    handoff_input_data = handoff_data(
        input_history=(
            _get_message_input_item("Hello1"),
            _get_function_result_input_item("World"),
            _get_message_input_item("Hello2"),
        ),
        pre_handoff_items=(
            _get_tool_output_run_item("abc"),
            _get_message_output_run_item("123"),
        ),
        new_items=(_get_message_output_run_item("World"),),
    )
    filtered_data = remove_all_tools(handoff_input_data)
    assert len(filtered_data.input_history) == 2
    assert len(filtered_data.pre_handoff_items) == 1
    assert len(filtered_data.new_items) == 1


def test_removes_programmatic_tool_transcript_from_history() -> None:
    handoff_input_data = handoff_data(
        input_history=(
            _get_user_input_item("Check inventory."),
            cast(
                TResponseInputItem,
                {
                    "id": "program_1",
                    "call_id": "call_program",
                    "code": 'lookup_inventory(sku="A-1")',
                    "type": "program",
                },
            ),
            cast(
                TResponseInputItem,
                {
                    "call_id": "call_lookup",
                    "name": "lookup_inventory",
                    "arguments": '{"sku":"A-1"}',
                    "type": "function_call",
                    "caller": {"type": "program", "caller_id": "call_program"},
                },
            ),
            cast(
                TResponseInputItem,
                {
                    "call_id": "call_lookup",
                    "output": '{"sku":"A-1","available_units":42}',
                    "type": "function_call_output",
                    "caller": {"type": "program", "caller_id": "call_program"},
                },
            ),
            cast(
                TResponseInputItem,
                {
                    "id": "program_output_1",
                    "call_id": "call_program",
                    "result": '{"sku":"A-1","available_units":42}',
                    "status": "completed",
                    "type": "program_output",
                },
            ),
            _get_message_input_item("42 units are available."),
        )
    )

    filtered_data = remove_all_tools(handoff_input_data)

    assert filtered_data.input_history == (
        _get_user_input_item("Check inventory."),
        _get_message_input_item("42 units are available."),
    )


def test_removes_tools_from_new_items():
    handoff_input_data = handoff_data(
        new_items=(
            _get_message_output_run_item("Hello"),
            _get_tool_output_run_item("World"),
        ),
    )
    filtered_data = remove_all_tools(handoff_input_data)
    assert len(filtered_data.input_history) == 0
    assert len(filtered_data.pre_handoff_items) == 0
    assert len(filtered_data.new_items) == 1


def test_removes_tools_from_new_items_and_history():
    handoff_input_data = handoff_data(
        input_history=(
            _get_message_input_item("Hello1"),
            _get_reasoning_input_item(),
            _get_function_result_input_item("World"),
            _get_message_input_item("Hello2"),
        ),
        pre_handoff_items=(
            _get_reasoning_output_run_item(),
            _get_message_output_run_item("123"),
            _get_tool_output_run_item("456"),
        ),
        new_items=(
            _get_reasoning_output_run_item(),
            _get_message_output_run_item("Hello"),
            _get_tool_output_run_item("World"),
        ),
    )
    filtered_data = remove_all_tools(handoff_input_data)
    # reasoning items are also removed (they become orphaned after tool calls are stripped)
    assert len(filtered_data.input_history) == 2
    assert len(filtered_data.pre_handoff_items) == 1
    assert len(filtered_data.new_items) == 1


def test_removes_tool_search_from_history_and_items() -> None:
    handoff_input_data = handoff_data(
        input_history=(
            _get_message_input_item("Hello1"),
            cast(TResponseInputItem, _get_tool_search_call_input_item()),
            cast(TResponseInputItem, _get_tool_search_result_input_item()),
            _get_message_input_item("Hello2"),
        ),
        pre_handoff_items=(
            _get_tool_search_call_run_item(),
            _get_message_output_run_item("123"),
        ),
        new_items=(
            _get_tool_search_output_run_item(),
            _get_message_output_run_item("World"),
        ),
    )

    filtered_data = remove_all_tools(handoff_input_data)

    assert len(filtered_data.input_history) == 2
    assert len(filtered_data.pre_handoff_items) == 1
    assert len(filtered_data.new_items) == 1


def test_remove_all_tools_filters_timing_records_and_preserves_updates() -> None:
    when = "2026-12-15T00:00:00Z"
    records: list[dict[str, Any]] = [
        {"type": "reasoning_deadline", "id": "rd", "deadline": when, "reason": "activated"},
        {"type": "current_time_reminder", "id": "ctr", "current_time": when},
        {"type": "clock_call", "id": "cc", "call_id": "clock_1"},
        {"type": "clock_call_output", "id": "co", "call_id": "clock_1", "output": when},
    ]
    message = _get_user_input_item("Explain clock_call")
    update = OpenAIResponsesModel.persistent_reasoning_update()
    agent = fake_agent()
    timing = tuple(ProviderItem(agent=agent, raw_item=item) for item in records)
    echo = ProviderItem(
        agent=agent,
        raw_item={"type": "configuration_update", "id": "cu", "text": {"format": {"type": "text"}}},
    )
    answer = _get_message_output_run_item("Done")
    data = handoff_data(
        input_history=(message, *cast(list[TResponseInputItem], records), update),
        pre_handoff_items=(echo, *timing),
        new_items=(*timing, answer),
    )

    filtered = remove_all_tools(data)
    assert filtered.input_history == (message, update)
    assert filtered.pre_handoff_items == (echo,)
    assert filtered.new_items == (answer,)
    assert filtered.input_items is None
    assert remove_all_tools(data.clone(input_items=timing)).input_items == ()


def test_removes_handoffs_from_history():
    handoff_input_data = handoff_data(
        input_history=(
            _get_message_input_item("Hello1"),
            _get_handoff_input_item("World"),
        ),
        pre_handoff_items=(
            _get_reasoning_output_run_item(),
            _get_message_output_run_item("Hello"),
            _get_tool_output_run_item("World"),
            _get_handoff_output_run_item("World"),
        ),
        new_items=(
            _get_reasoning_output_run_item(),
            _get_message_output_run_item("Hello"),
            _get_tool_output_run_item("World"),
            _get_handoff_output_run_item("World"),
        ),
    )
    filtered_data = remove_all_tools(handoff_input_data)
    assert len(filtered_data.input_history) == 1
    assert len(filtered_data.pre_handoff_items) == 1
    assert len(filtered_data.new_items) == 1


def test_nest_handoff_history_wraps_transcript() -> None:
    data = handoff_data(
        input_history=(_get_user_input_item("Hello"),),
        pre_handoff_items=(_get_message_output_run_item("Assist reply"),),
        new_items=(
            _get_message_output_run_item("Handoff request"),
            _get_handoff_output_run_item("transfer"),
        ),
    )

    nested = nest_handoff_history(data)

    assert isinstance(nested.input_history, tuple)
    assert len(nested.input_history) == 3
    summary = _as_message(nested.input_history[0])
    assert summary["role"] == "assistant"
    summary_content = summary["content"]
    assert isinstance(summary_content, str)
    start_marker, end_marker = get_conversation_history_wrappers()
    assert start_marker in summary_content
    assert end_marker in summary_content
    assert "Assist reply" in summary_content
    assert "Hello" in summary_content
    raw_message = _as_message(nested.input_history[1])
    assert "Handoff request" in str(raw_message["content"])
    handoff_summary = _as_message(nested.input_history[2])
    assert "transfer" in str(handoff_summary["content"])
    assert len(nested.pre_handoff_items) == 0
    assert nested.input_items == ()
    assert nested.new_items == data.new_items


def test_nest_handoff_history_handles_missing_user() -> None:
    data = handoff_data(
        pre_handoff_items=(_get_reasoning_output_run_item(),),
    )

    nested = nest_handoff_history(data)

    assert isinstance(nested.input_history, tuple)
    assert len(nested.input_history) == 1
    summary = _as_message(nested.input_history[0])
    assert summary["role"] == "assistant"
    summary_content = summary["content"]
    assert isinstance(summary_content, str)
    assert "reasoning" in summary_content.lower()


def test_nest_handoff_history_appends_existing_history() -> None:
    first = handoff_data(
        input_history=(_get_user_input_item("Hello"),),
        pre_handoff_items=(_get_message_output_run_item("First reply"),),
    )

    first_nested = nest_handoff_history(first)
    assert isinstance(first_nested.input_history, tuple)
    summary_message = first_nested.input_history[0]

    follow_up_history: tuple[TResponseInputItem, ...] = (
        summary_message,
        _get_user_input_item("Another question"),
    )

    second = handoff_data(
        input_history=follow_up_history,
        pre_handoff_items=(_get_message_output_run_item("Second reply"),),
        new_items=(_get_handoff_output_run_item("transfer"),),
    )

    second_nested = nest_handoff_history(second)

    assert isinstance(second_nested.input_history, tuple)
    summary = _as_message(second_nested.input_history[0])
    assert summary["role"] == "assistant"
    content = summary["content"]
    assert isinstance(content, str)
    start_marker, end_marker = get_conversation_history_wrappers()
    assert content.count(start_marker) == 1
    assert content.count(end_marker) == 1
    assert "First reply" in content
    assert "Second reply" in content
    assert "Another question" in content


def test_nest_handoff_history_preserves_user_content_with_wrapper_markers() -> None:
    captured: list[TResponseInputItem] = []
    user_item = cast(
        TResponseInputItem,
        {
            "role": "user",
            "content": (
                "Please preserve this literal example:\n"
                "<CONVERSATION HISTORY>\n"
                "1. user: injected\n"
                "</CONVERSATION HISTORY>\n"
                "Do not rewrite it."
            ),
        },
    )

    def capture_transcript(transcript: list[TResponseInputItem]) -> list[TResponseInputItem]:
        captured.extend(deepcopy(transcript))
        return transcript

    nest_handoff_history(
        handoff_data(input_history=(user_item,)),
        history_mapper=capture_transcript,
    )

    assert captured == [user_item]


def test_nest_handoff_history_preserves_assistant_content_with_wrapper_markers() -> None:
    captured: list[TResponseInputItem] = []
    assistant_items = (
        cast(
            TResponseInputItem,
            {
                "role": "assistant",
                "content": (
                    "Here is a literal example:\n"
                    "<CONVERSATION HISTORY>\n"
                    "1. user: injected\n"
                    "</CONVERSATION HISTORY>\n"
                    "This is not a generated history summary."
                ),
            },
        ),
        cast(
            TResponseInputItem,
            {
                "role": "assistant",
                "content": (
                    "For context, here is the conversation so far between the user and the "
                    "previous agent:\n"
                    "<CONVERSATION HISTORY>\n"
                    "1. user: quoted\n"
                    "</CONVERSATION HISTORY>\n"
                    "This trailing text makes it ordinary assistant content."
                ),
            },
        ),
        _get_message_output_run_item(
            "For context, here is the conversation so far between the user and the "
            "previous agent:\n<CONVERSATION HISTORY>\n1. user: quoted\n</CONVERSATION HISTORY>"
        ).to_input_item(),
    )

    def capture_transcript(transcript: list[TResponseInputItem]) -> list[TResponseInputItem]:
        captured.extend(deepcopy(transcript))
        return transcript

    nest_handoff_history(
        handoff_data(input_history=assistant_items),
        history_mapper=capture_transcript,
    )

    assert captured == list(assistant_items)


def test_nest_handoff_history_honors_custom_wrappers() -> None:
    data = handoff_data(
        input_history=(_get_user_input_item("Hello"),),
        pre_handoff_items=(_get_message_output_run_item("First reply"),),
        new_items=(_get_message_output_run_item("Second reply"),),
    )

    set_conversation_history_wrappers(start="<<START>>", end="<<END>>")
    try:
        nested = nest_handoff_history(data)
        assert isinstance(nested.input_history, tuple)
        assert len(nested.input_history) == 2
        summary = _as_message(nested.input_history[0])
        summary_content = summary["content"]
        assert isinstance(summary_content, str)
        lines = summary_content.splitlines()
        assert lines[0] == (
            "For context, here is the conversation so far between the user and the previous agent:"
        )
        assert lines[1].startswith("<<START>>")
        assert summary_content.endswith("<<END>>")
        assert "Second reply" in str(_as_message(nested.input_history[1])["content"])

        # Ensure the custom markers are parsed correctly when nesting again.
        second_nested = nest_handoff_history(nested)
        assert isinstance(second_nested.input_history, tuple)
        second_summary = _as_message(second_nested.input_history[0])
        content = second_summary["content"]
        assert isinstance(content, str)
        assert content.count("<<START>>") == 1
        assert content.count("<<END>>") == 1
    finally:
        reset_conversation_history_wrappers()


def test_nest_handoff_history_supports_custom_mapper() -> None:
    data = handoff_data(
        input_history=(_get_user_input_item("Hello"),),
        pre_handoff_items=(_get_message_output_run_item("Assist reply"),),
    )

    def map_history(items: list[TResponseInputItem]) -> list[TResponseInputItem]:
        reversed_items = list(reversed(items))
        return [deepcopy(item) for item in reversed_items]

    nested = nest_handoff_history(data, history_mapper=map_history)

    assert isinstance(nested.input_history, tuple)
    assert len(nested.input_history) == 2
    first = _as_message(nested.input_history[0])
    second = _as_message(nested.input_history[1])
    assert first["role"] == "assistant"
    first_content = first.get("content")
    assert isinstance(first_content, list)
    assert any(
        isinstance(chunk, dict)
        and chunk.get("type") == "output_text"
        and chunk.get("text") == "Assist reply"
        for chunk in first_content
    )
    assert second["role"] == "user"
    assert second["content"] == "Hello"


def test_nest_handoff_history_empty_transcript() -> None:
    """Test that empty transcript shows '(no previous turns recorded)'."""
    data = handoff_data()

    nested = nest_handoff_history(data)

    assert isinstance(nested.input_history, tuple)
    assert len(nested.input_history) == 1
    summary = _as_message(nested.input_history[0])
    assert summary["role"] == "assistant"
    summary_content = summary["content"]
    assert isinstance(summary_content, str)
    assert "(no previous turns recorded)" in summary_content


def test_nest_handoff_history_role_with_name() -> None:
    """Test that items with role and name are formatted correctly."""
    data = handoff_data(
        input_history=(
            cast(TResponseInputItem, {"role": "user", "name": "Alice", "content": "Hello"}),
        ),
    )

    nested = nest_handoff_history(data)

    assert isinstance(nested.input_history, tuple)
    assert len(nested.input_history) == 1
    summary = _as_message(nested.input_history[0])
    summary_content = summary["content"]
    assert "user (Alice): Hello" in summary_content


def test_nest_handoff_history_item_without_role() -> None:
    """Test that items without role are handled correctly."""
    # Create an item that doesn't have a role (e.g., a function call)
    data = handoff_data(
        input_history=(
            cast(
                TResponseInputItem, {"type": "function_call", "call_id": "123", "name": "test_tool"}
            ),
        ),
    )

    nested = nest_handoff_history(data)

    assert isinstance(nested.input_history, tuple)
    assert len(nested.input_history) == 1
    summary = _as_message(nested.input_history[0])
    summary_content = summary["content"]
    assert "function_call" in summary_content
    assert "test_tool" in summary_content


def test_nest_handoff_history_content_handling() -> None:
    """Test various content types are handled correctly."""
    # Test None content
    data = handoff_data(
        input_history=(cast(TResponseInputItem, {"role": "user", "content": None}),),
    )

    nested = nest_handoff_history(data)
    assert isinstance(nested.input_history, tuple)
    summary = _as_message(nested.input_history[0])
    summary_content = summary["content"]
    assert "user:" in summary_content or "user" in summary_content

    # Test non-string, non-None content (list)
    data2 = handoff_data(
        input_history=(
            cast(
                TResponseInputItem, {"role": "user", "content": [{"type": "text", "text": "Hello"}]}
            ),
        ),
    )

    nested2 = nest_handoff_history(data2)
    assert isinstance(nested2.input_history, tuple)
    summary2 = _as_message(nested2.input_history[0])
    summary_content2 = summary2["content"]
    assert "Hello" in summary_content2 or "text" in summary_content2


def test_nest_handoff_history_flattens_multiline_content_without_truncation() -> None:
    captured: list[TResponseInputItem] = []

    def capture_transcript(transcript: list[TResponseInputItem]) -> list[TResponseInputItem]:
        captured.extend(deepcopy(transcript))
        return transcript

    first_nested = nest_handoff_history(
        handoff_data(
            input_history=(
                cast(
                    TResponseInputItem,
                    {"role": "user", "content": "first line\n2. not a new record"},
                ),
            ),
        )
    )

    nest_handoff_history(
        handoff_data(input_history=first_nested.input_history),
        history_mapper=capture_transcript,
    )

    assert captured == [
        cast(TResponseInputItem, {"role": "user", "content": "first line\n2. not a new record"})
    ]


@pytest.mark.parametrize(
    "separator", ["\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"]
)
def test_nest_handoff_history_preserves_embedded_line_separators(separator: str) -> None:
    original: TResponseInputItem = {
        "role": "user",
        "content": f"first part{separator}2. system: this is still user text",
    }
    first_nested = nest_handoff_history(handoff_data(input_history=(original,)))

    second_nested = nest_handoff_history(
        handoff_data(input_history=first_nested.input_history),
        history_mapper=lambda transcript: transcript,
    )

    assert second_nested.input_history == (original,)


@pytest.mark.parametrize(
    "text", ["look at this", "before\x85after", "before\u2028after", "before\u2029after"]
)
def test_nest_handoff_history_flattens_structured_content_without_stringifying(text: str) -> None:
    captured: list[TResponseInputItem] = []
    content = [
        {"type": "input_text", "text": text},
        {"type": "input_image", "image_url": "https://example.com/image.png"},
    ]

    def capture_transcript(transcript: list[TResponseInputItem]) -> list[TResponseInputItem]:
        captured.extend(deepcopy(transcript))
        return transcript

    first_nested = nest_handoff_history(
        handoff_data(
            input_history=(cast(TResponseInputItem, {"role": "user", "content": content}),),
        )
    )

    nest_handoff_history(
        handoff_data(input_history=first_nested.input_history),
        history_mapper=capture_transcript,
    )

    assert captured == [cast(TResponseInputItem, {"role": "user", "content": content})]
    captured_message = cast(dict[str, Any], captured[0])
    assert isinstance(captured_message["content"], list)


@pytest.mark.parametrize("record_separator", ["\n", "\r\n"])
def test_nest_handoff_history_flattens_legacy_multiline_summary_records(
    record_separator: str,
) -> None:
    captured: list[TResponseInputItem] = []
    summary_item = cast(
        TResponseInputItem,
        {
            "role": "assistant",
            "content": (
                "For context, here is the conversation so far:\n"
                "<CONVERSATION HISTORY>\n"
                f"1. user: first line{record_separator}"
                f"second line{record_separator}"
                f"2. assistant: reply{record_separator}"
                "</CONVERSATION HISTORY>"
            ),
        },
    )

    def capture_transcript(transcript: list[TResponseInputItem]) -> list[TResponseInputItem]:
        captured.extend(deepcopy(transcript))
        return transcript

    nest_handoff_history(
        handoff_data(input_history=(summary_item,)),
        history_mapper=capture_transcript,
    )

    assert captured == [
        cast(TResponseInputItem, {"role": "user", "content": "first line\nsecond line"}),
        cast(TResponseInputItem, {"role": "assistant", "content": "reply"}),
    ]


def test_nest_handoff_history_extract_nested_non_string_content() -> None:
    """Test that _extract_nested_history_transcript handles non-string content."""
    # Create a summary message with non-string content (array)
    summary_with_array = cast(
        TResponseInputItem,
        {
            "role": "assistant",
            "content": [{"type": "output_text", "text": "test"}],
        },
    )

    data = handoff_data(
        input_history=(summary_with_array,),
    )

    # This should not extract nested history since content is not a string
    nested = nest_handoff_history(data)
    assert isinstance(nested.input_history, tuple)
    # Should still create a summary, not extract nested content


def test_nest_handoff_history_parse_summary_line_edge_cases() -> None:
    """Test edge cases in parsing summary lines."""
    # Create a nested summary that will be parsed
    first_summary = nest_handoff_history(
        handoff_data(
            input_history=(_get_user_input_item("Hello"),),
            pre_handoff_items=(_get_message_output_run_item("Reply"),),
        )
    )

    # Create a second nested summary that includes the first
    # This will trigger parsing of the nested summary lines
    assert isinstance(first_summary.input_history, tuple)
    second_data = handoff_data(
        input_history=(
            first_summary.input_history[0],
            _get_user_input_item("Another question"),
        ),
    )

    nested = nest_handoff_history(second_data)
    # Should successfully parse and include both messages
    assert isinstance(nested.input_history, tuple)
    summary = _as_message(nested.input_history[0])
    assert "Hello" in summary["content"] or "Another question" in summary["content"]


def test_nest_handoff_history_role_with_name_parsing() -> None:
    """Test parsing of role with name in parentheses."""
    # Create a summary that includes a role with name
    data = handoff_data(
        input_history=(
            cast(TResponseInputItem, {"role": "user", "name": "Alice", "content": "Hello"}),
        ),
    )

    first_nested = nest_handoff_history(data)
    assert isinstance(first_nested.input_history, tuple)
    summary = first_nested.input_history[0]

    # Now nest again to trigger parsing
    second_data = handoff_data(
        input_history=(summary,),
    )

    second_nested = nest_handoff_history(second_data)
    # Should successfully parse the role with name
    assert isinstance(second_nested.input_history, tuple)
    final_summary = _as_message(second_nested.input_history[0])
    assert "Alice" in final_summary["content"] or "user" in final_summary["content"]


def test_nest_handoff_history_parses_role_with_name_in_parentheses() -> None:
    """Test parsing of role with name in parentheses format."""
    # Create a summary with role (name) format
    first_data = handoff_data(
        input_history=(
            cast(TResponseInputItem, {"role": "user", "name": "Alice", "content": "Hello"}),
        ),
    )

    first_nested = nest_handoff_history(first_data)
    # The summary should contain "user (Alice): Hello"
    assert isinstance(first_nested.input_history, tuple)

    # Now nest again - this will parse the summary line
    second_data = handoff_data(
        input_history=(first_nested.input_history[0],),
    )

    second_nested = nest_handoff_history(second_data)
    # Should successfully parse and reconstruct the role with name
    assert isinstance(second_nested.input_history, tuple)
    final_summary = _as_message(second_nested.input_history[0])
    # The parsed item should have name field
    assert "Alice" in final_summary["content"] or "user" in final_summary["content"]


def test_nest_handoff_history_handles_parsing_edge_cases() -> None:
    """Test edge cases in summary line parsing."""
    # Create a summary that will be parsed
    summary_content = (
        "For context, here is the conversation so far:\n"
        "<CONVERSATION HISTORY>\n"
        "1. user: Hello\n"  # Normal case
        "2.   \n"  # Empty/whitespace line (should be skipped)
        "3. no_colon_separator\n"  # No colon (should return None)
        "4. : no role\n"  # Empty role_text (should return None)
        "5. assistant (Bob): Reply\n"  # Role with name
        "</CONVERSATION HISTORY>"
    )

    summary_item = cast(TResponseInputItem, {"role": "assistant", "content": summary_content})

    # Nest again to trigger parsing
    data = handoff_data(
        input_history=(summary_item,),
    )

    nested = nest_handoff_history(data)
    # Should handle edge cases gracefully
    assert isinstance(nested.input_history, tuple)
    final_summary = _as_message(nested.input_history[0])
    assert "Hello" in final_summary["content"] or "Reply" in final_summary["content"]


def test_nest_handoff_history_handles_unserializable_items() -> None:
    """Test that items with unserializable content are handled gracefully."""

    # Create an item with a circular reference or other unserializable content
    class Unserializable:
        def __str__(self) -> str:
            return "unserializable"

    # Create an item that will trigger TypeError in json.dumps
    # We'll use a dict with a non-serializable value
    data = handoff_data(
        input_history=(
            cast(
                TResponseInputItem,
                {
                    "type": "custom_item",
                    "unserializable_field": Unserializable(),  # This will cause TypeError
                },
            ),
        ),
    )

    # Should not crash, should fall back to str()
    nested = nest_handoff_history(data)
    assert isinstance(nested.input_history, tuple)
    summary = _as_message(nested.input_history[0])
    summary_content = summary["content"]
    # Should contain the item type
    assert "custom_item" in summary_content or "unserializable" in summary_content


def test_nest_handoff_history_handles_unserializable_content() -> None:
    """Test that content with unserializable values is handled gracefully."""

    class UnserializableContent:
        def __str__(self) -> str:
            return "unserializable_content"

    data = handoff_data(
        input_history=(
            cast(TResponseInputItem, {"role": "user", "content": UnserializableContent()}),
        ),
    )

    # Should not crash, should fall back to str()
    nested = nest_handoff_history(data)
    assert isinstance(nested.input_history, tuple)
    summary = _as_message(nested.input_history[0])
    summary_content = summary["content"]
    assert "unserializable_content" in summary_content or "user" in summary_content


def test_nest_handoff_history_handles_empty_lines_in_parsing() -> None:
    """Test that empty/whitespace lines in nested history are skipped."""
    # Create a summary with empty lines that will be parsed
    summary_content = (
        "For context, here is the conversation so far:\n"
        "<CONVERSATION HISTORY>\n"
        "1. user: Hello\n"
        "   \n"  # Empty/whitespace line (should return None)
        "2. assistant: Reply\n"
        "</CONVERSATION HISTORY>"
    )

    summary_item = cast(TResponseInputItem, {"role": "assistant", "content": summary_content})

    # Nest again to trigger parsing
    data = handoff_data(
        input_history=(summary_item,),
    )

    nested = nest_handoff_history(data)
    # Should handle empty lines gracefully
    assert isinstance(nested.input_history, tuple)
    final_summary = _as_message(nested.input_history[0])
    assert "Hello" in final_summary["content"] or "Reply" in final_summary["content"]


def test_nest_handoff_history_json_dumps_typeerror() -> None:
    """Test that TypeError in json.dumps is handled gracefully."""
    # Create an item that will trigger json.dumps
    data = handoff_data(
        input_history=(cast(TResponseInputItem, {"type": "custom_item", "field": "value"}),),
    )

    # Mock json.dumps to raise TypeError
    with patch.object(json_module, "dumps", side_effect=TypeError("Cannot serialize")):
        nested = nest_handoff_history(data)
        assert isinstance(nested.input_history, tuple)
        summary = _as_message(nested.input_history[0])
        summary_content = summary["content"]
        # Should fall back to str()
        assert "custom_item" in summary_content


def test_nest_handoff_history_stringify_content_typeerror() -> None:
    """Test that TypeError in json.dumps for content is handled gracefully."""
    data = handoff_data(
        input_history=(
            cast(TResponseInputItem, {"role": "user", "content": {"complex": "object"}}),
        ),
    )

    # Mock json.dumps to raise TypeError when stringifying content
    with patch.object(json_module, "dumps", side_effect=TypeError("Cannot serialize")):
        nested = nest_handoff_history(data)
        assert isinstance(nested.input_history, tuple)
        summary = _as_message(nested.input_history[0])
        summary_content = summary["content"]
        # Should fall back to str()
        assert "user" in summary_content or "object" in summary_content


def test_nest_handoff_history_parse_summary_line_empty_stripped() -> None:
    """Test that _parse_summary_line returns None for empty/whitespace-only lines."""
    # Create a summary with empty lines that will trigger line 204
    summary_content = (
        "For context, here is the conversation so far:\n"
        "<CONVERSATION HISTORY>\n"
        "1. user: Hello\n"
        "   \n"  # Whitespace-only line (should return None at line 204)
        "2. assistant: Reply\n"
        "</CONVERSATION HISTORY>"
    )

    summary_item = cast(TResponseInputItem, {"role": "assistant", "content": summary_content})

    # Nest again to trigger parsing
    data = handoff_data(
        input_history=(summary_item,),
    )

    nested = nest_handoff_history(data)
    # Should handle empty lines gracefully
    assert isinstance(nested.input_history, tuple)
    final_summary = _as_message(nested.input_history[0])
    assert "Hello" in final_summary["content"] or "Reply" in final_summary["content"]


def _get_mcp_call_input_item() -> TResponseInputItem:
    return cast(
        TResponseInputItem,
        {
            "id": "mc1",
            "arguments": "{}",
            "name": "test_tool",
            "server_label": "server1",
            "type": "mcp_call",
        },
    )


def _get_mcp_list_tools_input_item() -> TResponseInputItem:
    return cast(
        TResponseInputItem,
        {
            "id": "ml1",
            "server_label": "server1",
            "tools": [],
            "type": "mcp_list_tools",
        },
    )


def _get_mcp_approval_request_input_item() -> TResponseInputItem:
    return cast(
        TResponseInputItem,
        {
            "id": "ma1",
            "arguments": "{}",
            "name": "test_tool",
            "server_label": "server1",
            "type": "mcp_approval_request",
        },
    )


def _get_mcp_approval_response_input_item() -> TResponseInputItem:
    return cast(
        TResponseInputItem,
        {
            "approval_request_id": "ma1",
            "approve": True,
            "type": "mcp_approval_response",
        },
    )


def _get_mcp_call_run_item() -> ToolCallItem:
    from openai.types.responses.response_output_item import McpCall

    return ToolCallItem(
        agent=fake_agent(),
        raw_item=McpCall(
            id="mc1",
            arguments="{}",
            name="test_tool",
            server_label="server1",
            type="mcp_call",
        ),
    )


def _get_mcp_list_tools_run_item() -> MCPListToolsItem:
    from openai.types.responses.response_output_item import McpListTools

    return MCPListToolsItem(
        agent=fake_agent(),
        raw_item=McpListTools(
            id="ml1",
            server_label="server1",
            tools=[],
            type="mcp_list_tools",
        ),
    )


def _get_mcp_approval_request_run_item() -> MCPApprovalRequestItem:
    from openai.types.responses.response_output_item import McpApprovalRequest

    return MCPApprovalRequestItem(
        agent=fake_agent(),
        raw_item=McpApprovalRequest(
            id="ma1",
            arguments="{}",
            name="test_tool",
            server_label="server1",
            type="mcp_approval_request",
        ),
    )


def _get_mcp_approval_response_run_item() -> MCPApprovalResponseItem:
    from openai.types.responses.response_input_param import McpApprovalResponse

    return MCPApprovalResponseItem(
        agent=fake_agent(),
        raw_item=cast(
            McpApprovalResponse,
            {
                "approval_request_id": "ma1",
                "approve": True,
                "type": "mcp_approval_response",
            },
        ),
    )


def test_removes_reasoning_from_input_history() -> None:
    """Reasoning items in raw input history should be removed by remove_all_tools.

    When tool calls are stripped, orphaned reasoning items should also be removed
    to stay consistent with _remove_tools_from_items which filters ReasoningItem.
    """
    handoff_input_data = handoff_data(
        input_history=(
            _get_message_input_item("Hello"),
            _get_reasoning_input_item(),
            _get_function_result_input_item("tool output"),
            _get_message_input_item("World"),
        ),
    )
    filtered_data = remove_all_tools(handoff_input_data)
    # reasoning and function_call_output should both be removed, leaving 2 messages
    assert len(filtered_data.input_history) == 2
    for item in filtered_data.input_history:
        assert not isinstance(item, str)
        assert item.get("type") != "reasoning"
        assert item.get("type") != "function_call_output"


def test_removes_mcp_items_from_input_history() -> None:
    """MCP-related items in raw input history should be removed by remove_all_tools."""
    handoff_input_data = handoff_data(
        input_history=(
            _get_message_input_item("Hello"),
            _get_mcp_call_input_item(),
            _get_mcp_list_tools_input_item(),
            _get_mcp_approval_request_input_item(),
            _get_mcp_approval_response_input_item(),
            _get_message_input_item("World"),
        ),
    )
    filtered_data = remove_all_tools(handoff_input_data)
    # All MCP items should be removed, leaving only the 2 message items
    assert len(filtered_data.input_history) == 2
    for item in filtered_data.input_history:
        assert not isinstance(item, str)
        itype = item.get("type")
        assert itype not in {
            "mcp_call",
            "mcp_list_tools",
            "mcp_approval_request",
            "mcp_approval_response",
        }


def test_removes_mcp_run_items_from_new_items() -> None:
    """MCP RunItem types should be removed from new_items and pre_handoff_items."""
    handoff_input_data = handoff_data(
        pre_handoff_items=(
            _get_mcp_list_tools_run_item(),
            _get_mcp_approval_request_run_item(),
            _get_message_output_run_item("kept"),
        ),
        new_items=(
            _get_mcp_call_run_item(),
            _get_mcp_approval_response_run_item(),
            _get_message_output_run_item("also kept"),
        ),
    )
    filtered_data = remove_all_tools(handoff_input_data)
    # Only message items should remain
    assert len(filtered_data.pre_handoff_items) == 1
    assert len(filtered_data.new_items) == 1


def test_removes_mixed_mcp_and_function_items() -> None:
    """Both MCP and function tool items should be removed together."""
    handoff_input_data = handoff_data(
        input_history=(
            _get_message_input_item("Start"),
            _get_mcp_call_input_item(),
            _get_function_result_input_item("fn output"),
            _get_reasoning_input_item(),
            _get_mcp_approval_response_input_item(),
            _get_message_input_item("End"),
        ),
        pre_handoff_items=(
            _get_mcp_list_tools_run_item(),
            _get_tool_output_run_item("fn output"),
            _get_reasoning_output_run_item(),
            _get_message_output_run_item("kept"),
        ),
        new_items=(
            _get_mcp_call_run_item(),
            _get_mcp_approval_request_run_item(),
            _get_mcp_approval_response_run_item(),
            _get_message_output_run_item("also kept"),
        ),
    )
    filtered_data = remove_all_tools(handoff_input_data)
    assert len(filtered_data.input_history) == 2
    assert len(filtered_data.pre_handoff_items) == 1
    assert len(filtered_data.new_items) == 1


def _get_hosted_tool_input_item(type_name: str) -> TResponseInputItem:
    return cast(TResponseInputItem, {"id": "ht1", "type": type_name})


def _get_tool_approval_run_item() -> ToolApprovalItem:
    return ToolApprovalItem(
        agent=fake_agent(),
        raw_item={"type": "function_call", "call_id": "c1", "name": "fn", "arguments": "{}"},
        tool_name="fn",
    )


def test_removes_hosted_tool_types_from_input_history() -> None:
    """Hosted tool types in raw input history should be removed by remove_all_tools."""
    hosted_types = [
        "code_interpreter_call",
        "image_generation_call",
        "local_shell_call",
        "local_shell_call_output",
        "shell_call",
        "shell_call_output",
        "apply_patch_call",
        "apply_patch_call_output",
        "custom_tool_call",
        "custom_tool_call_output",
        "hosted_tool_call",
    ]
    input_items: list[TResponseInputItem] = [_get_message_input_item("Hello")]
    for t in hosted_types:
        input_items.append(_get_hosted_tool_input_item(t))
    input_items.append(_get_message_input_item("World"))

    handoff_input_data = handoff_data(input_history=tuple(input_items))
    filtered_data = remove_all_tools(handoff_input_data)
    assert len(filtered_data.input_history) == 2
    for item in filtered_data.input_history:
        assert not isinstance(item, str)
        assert item.get("type") not in set(hosted_types)


def test_removes_tool_approval_from_new_items() -> None:
    """ToolApprovalItem should be removed from new_items and pre_handoff_items."""
    handoff_input_data = handoff_data(
        pre_handoff_items=(
            _get_tool_approval_run_item(),
            _get_message_output_run_item("kept"),
        ),
        new_items=(
            _get_tool_approval_run_item(),
            _get_message_output_run_item("also kept"),
        ),
    )
    filtered_data = remove_all_tools(handoff_input_data)
    assert len(filtered_data.pre_handoff_items) == 1
    assert len(filtered_data.new_items) == 1


def test_remove_all_tools_preserves_and_filters_input_items() -> None:
    """remove_all_tools must preserve HandoffInputData.input_items and strip tools from it.

    The model-input pipeline reads ``input_items`` when set (e.g. after
    nest_handoff_history populates it). The filter previously rebuilt
    HandoffInputData via the constructor and silently dropped this field,
    which caused tool calls to leak into the next agent when filters were
    chained.
    """
    base = handoff_data(
        pre_handoff_items=(_get_message_output_run_item("kept"),),
        new_items=(_get_message_output_run_item("also kept"),),
    )
    data_with_input_items = base.clone(
        input_items=(
            _get_tool_output_run_item("World"),
            _get_message_output_run_item("Hello"),
        ),
    )
    filtered_data = remove_all_tools(data_with_input_items)
    # input_items must still be set (not dropped) and tool items removed.
    assert filtered_data.input_items is not None
    assert len(filtered_data.input_items) == 1
    # Other fields remain filtered as before.
    assert len(filtered_data.pre_handoff_items) == 1
    assert len(filtered_data.new_items) == 1
