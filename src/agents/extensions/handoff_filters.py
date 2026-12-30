"""Contains common handoff input filters, for convenience."""

from __future__ import annotations

from copy import copy
from typing import cast

from ..handoffs import (
    HandoffInputData,
    default_handoff_history_mapper,
    nest_handoff_history,
)
from ..items import (
    HandoffCallItem,
    HandoffOutputItem,
    InputItem,
    MCPApprovalRequestItem,
    MCPApprovalResponseItem,
    MCPListToolsItem,
    MessageOutputItem,
    ProviderItem,
    ReasoningItem,
    RunItem,
    ToolApprovalItem,
    ToolCallItem,
    ToolCallOutputItem,
    ToolSearchCallItem,
    ToolSearchOutputItem,
    TResponseInputItem,
)
from ..models._persistent_reasoning import is_timing_record
from ..models.fake_id import FAKE_RESPONSES_ID

__all__ = [
    "remove_all_tools",
    "nest_handoff_history",
    "default_handoff_history_mapper",
]


def remove_all_tools(handoff_input_data: HandoffInputData) -> HandoffInputData:
    """Remove tool calls and outputs, reasoning items, and persistent reasoning timing records.

    Replay assistant messages following removed reasoning without their linked IDs.
    """

    history = handoff_input_data.input_history
    new_items = handoff_input_data.new_items

    filtered_history = (
        _remove_tool_types_from_input(history) if isinstance(history, tuple) else history
    )
    filtered_pre_handoff_items = _remove_tools_from_items(handoff_input_data.pre_handoff_items)
    filtered_new_items = _remove_tools_from_items(new_items)
    # Preserve and filter input_items so chained filters (e.g. after
    # nest_handoff_history) don't drop or re-introduce tool items.
    existing_input_items = handoff_input_data.input_items
    filtered_input_items = (
        _remove_tools_from_items(existing_input_items) if existing_input_items is not None else None
    )

    return handoff_input_data.clone(
        input_history=filtered_history,
        pre_handoff_items=filtered_pre_handoff_items,
        new_items=filtered_new_items,
        input_items=filtered_input_items,
    )


def _remove_tools_from_items(items: tuple[RunItem, ...]) -> tuple[RunItem, ...]:
    filtered_items = []
    for index, item in enumerate(items):
        if (
            isinstance(item, HandoffCallItem)
            or isinstance(item, HandoffOutputItem)
            or isinstance(item, ToolSearchCallItem)
            or isinstance(item, ToolSearchOutputItem)
            or isinstance(item, ToolCallItem)
            or isinstance(item, ToolCallOutputItem)
            or isinstance(item, ReasoningItem)
            or (isinstance(item, (ProviderItem, InputItem)) and is_timing_record(item.raw_item))
            or isinstance(item, MCPListToolsItem)
            or isinstance(item, MCPApprovalRequestItem)
            or isinstance(item, MCPApprovalResponseItem)
            or isinstance(item, ToolApprovalItem)
        ):
            continue
        if (
            isinstance(item, MessageOutputItem)
            and index
            and isinstance(items[index - 1], ReasoningItem)
        ):
            # A typed output requires an ID. The Responses adapter omits this placeholder on replay.
            # Keep the occurrence keys used for stream events and pending session writes.
            item = copy(item)
            item.raw_item = item.raw_item.model_copy(update={"id": FAKE_RESPONSES_ID})
        filtered_items.append(item)
    return tuple(filtered_items)


def _remove_tool_types_from_input(
    items: tuple[TResponseInputItem, ...],
) -> tuple[TResponseInputItem, ...]:
    tool_types = [
        "function_call",
        "function_call_output",
        "computer_call",
        "computer_call_output",
        "file_search_call",
        "tool_search_call",
        "tool_search_output",
        "web_search_call",
        "mcp_call",
        "mcp_list_tools",
        "mcp_approval_request",
        "mcp_approval_response",
        "reasoning",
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
        "program",
        "program_output",
    ]

    filtered_items: list[TResponseInputItem] = []
    for index, item in enumerate(items):
        itype = item.get("type")
        if itype in tool_types or is_timing_record(item):
            continue
        if (
            itype == "message"
            and item.get("role") == "assistant"
            and "id" in item
            and index
            and items[index - 1].get("type") == "reasoning"
        ):
            # A stored message ID can require the reasoning item we just removed.
            item = cast(TResponseInputItem, {k: v for k, v in item.items() if k != "id"})
        filtered_items.append(item)
    return tuple(filtered_items)
