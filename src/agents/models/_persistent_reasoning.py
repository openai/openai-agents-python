"""Request and replay support for persistent reasoning in the OpenAI Responses API."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from openai.types import responses
from openai.types.shared import Reasoning
from pydantic import ValidationError

from ..exceptions import UserError
from ..items import InputItem, ProviderItem, RunItem, TResponseInputItem

if TYPE_CHECKING:
    from openai.types.responses import Response, ResponseIncludable, ResponseOutputItem, ToolParam
    from openai.types.responses.response_configuration_update_item_param_param import (
        Reasoning as PersistentReasoningConfig,
    )

    from ..memory.session import Session
    from ..model_settings import ModelSettings

# Older supported OpenAI clients do not decode these output types. Check capability
# on opt-in without raising the minimum client version for ordinary runs.
_TIMING_CLASSES = {
    "reasoning_deadline": getattr(responses, "ResponseReasoningDeadline", None),
    "current_time_reminder": getattr(responses, "ResponseCurrentTimeReminder", None),
    "clock_call": getattr(responses, "ResponseClockCall", None),
    "clock_call_output": getattr(responses, "ResponseClockCallOutput", None),
}
_REPLAY_CLASSES = {
    **_TIMING_CLASSES,
    "configuration_update": getattr(responses, "ResponseConfigurationUpdateItem", None),
}
_CHECKPOINT_CLASSES = {
    **_REPLAY_CLASSES,
    "message": responses.ResponseOutputMessage,
    "reasoning": responses.ResponseReasoningItem,
    "compaction": responses.ResponseCompactionItem,
}


def is_replay_output(item: object) -> bool:
    kind = getattr(item, "type", None)
    cls = _REPLAY_CLASSES.get(kind) if isinstance(kind, str) else None
    return cls is not None and isinstance(item, cls)


def is_timing_record(item: Mapping[str, Any]) -> bool:
    kind = item.get("type")
    return isinstance(kind, str) and kind in _TIMING_CLASSES


def is_timing_input(item: object) -> bool:
    if not isinstance(item, Mapping):
        return False
    if is_timing_record(item):
        return True
    if item.get("type") != "configuration_update":
        return False
    reasoning = item.get("reasoning")
    experimental = reasoning.get("experimental") if isinstance(reasoning, Mapping) else None
    return isinstance(experimental, Mapping) and experimental.get("persistent") is not None


def restore_output(raw: Mapping[str, Any]) -> dict[str, Any]:
    kind = raw.get("type")
    cls = _REPLAY_CLASSES.get(kind) if isinstance(kind, str) else None
    if cls is None:
        raise UserError("Unrecognized Responses replay item. Check the OpenAI client version.")
    cls.model_validate(dict(raw))
    return dict(raw)


def persistent_reasoning_config() -> PersistentReasoningConfig:
    """Build a fresh deadline for both the initial request and explicit renewal."""
    return {"experimental": {"persistent": {"deadline": "24h"}}}


def request_settings(settings: ModelSettings) -> ModelSettings:
    """Convert the SDK opt-in to native request settings without changing the agent."""
    if not settings.persistent_reasoning:
        return settings
    reasoning = settings.reasoning.model_dump(exclude_none=True) if settings.reasoning else {}
    reasoning.pop("effort", None)
    reasoning.update(persistent_reasoning_config())
    return replace(
        settings, reasoning=Reasoning.model_validate(reasoning), persistent_reasoning=None
    )


def has_persistent_reasoning(settings: ModelSettings) -> bool:
    if settings.persistent_reasoning:
        return True
    if settings.reasoning is None:
        return False
    experimental = settings.reasoning.model_dump(exclude_none=True).get("experimental")
    return isinstance(experimental, Mapping) and experimental.get("persistent") is not None


def reject_persistent_reasoning(settings: ModelSettings) -> None:
    """Prevent unsupported adapters from silently running without a deadline."""
    if has_persistent_reasoning(settings):
        raise UserError("Persistent reasoning requires the standard OpenAI Responses API adapter.")


def has_provider_history(
    original_input: str | Sequence[TResponseInputItem],
    history: Sequence[RunItem] = (),
) -> bool:
    """Detect timing history before sending any input to an incompatible store."""
    return any(
        isinstance(item, (ProviderItem, InputItem)) and is_timing_input(item.raw_item)
        for item in reversed(history)
    ) or (
        not isinstance(original_input, str)
        and any(is_timing_input(item) for item in original_input)
    )


def supports_session(session: Session | None, conversation_id: str | None) -> bool:
    if conversation_id is not None:
        return False
    if session is None:
        return True
    from ..memory.openai_conversations_session import OpenAIConversationsSession

    return not isinstance(session, OpenAIConversationsSession)


def validate_session(
    session: Session | None,
    settings: ModelSettings | None,
    has_history: bool,
    conversation_id: str | None,
) -> None:
    """Reject timing history before a tool can run against an incompatible store."""
    if not supports_session(session, conversation_id) and (
        has_history or (settings is not None and has_persistent_reasoning(settings))
    ):
        raise UserError("Conversations cannot store persistent reasoning history.")


def response_end_turn(response: Response, settings: ModelSettings) -> bool | None:
    if getattr(response, "end_turn", None) is False and has_persistent_reasoning(settings):
        return False
    return None


def _unfinished_call(item: ResponseOutputItem) -> bool:
    # A completed response can still contain an unfinished request for a local action.
    if item.type in {"function_call", "custom_tool_call"}:
        return getattr(item, "status", None) not in (None, "completed")
    return (
        item.type
        in {
            "apply_patch_call",
            "computer_call",
            "local_shell_call",
            "shell_call",
            "tool_search_call",
        }
        and getattr(item, "status", None) != "completed"
    )


def is_completion(response: Response) -> bool:
    """An explicit failure or nonterminal status cannot confirm a tool call."""
    return (
        response.status in (None, "completed")
        and response.error is None
        and response.incomplete_details is None
        and not any(_unfinished_call(item) for item in response.output)
    )


def _validate_request(settings: ModelSettings, conversation_id: str | None) -> bool:
    if not has_persistent_reasoning(settings) or settings.reasoning is None:
        return False
    if not all(_TIMING_CLASSES.values()):
        raise UserError(
            "Upgrade the OpenAI client to use persistent reasoning (tested with openai 3.67.0)."
        )
    persistent = settings.reasoning.model_dump(exclude_none=True)["experimental"]["persistent"]
    if not isinstance(persistent, Mapping) or persistent.get("deadline") != "24h":
        raise UserError('Persistent reasoning requires a deadline of "24h".')
    if settings.reasoning.effort is not None:
        raise UserError("Omit reasoning.effort when using persistent reasoning.")
    if conversation_id is not None or settings.truncation is not None:
        raise UserError("Persistent reasoning does not support Conversations or truncation.")
    protected = {"input", "tools", "include", "reasoning", "truncation", "conversation"}
    if settings.extra_body is not None and not isinstance(settings.extra_body, Mapping):
        raise UserError("Persistent reasoning expects a mapping for extra_body.")
    if protected.intersection(settings.extra_body or {}) or protected.intersection(
        settings.extra_args or {}
    ):
        raise UserError(
            "Use model settings and agent tools instead of conflicting request overrides."
        )
    return True


def _reserves_clock(tool: Mapping[str, Any]) -> bool:
    for key in ("name", "namespace", "server_label"):
        value = tool.get(key)
        if isinstance(value, str):
            first = next((part for part in value.split(".") if part != "functions"), None)
            if first == "clock":
                return True
    return False


def configure_request(
    settings: ModelSettings,
    conversation_id: str | None,
    tools: list[ToolParam],
    include: set[ResponseIncludable],
) -> None:
    """Add the hosted clock and replay data to the adapter's request-local containers."""
    if not _validate_request(settings, conversation_id):
        return
    if any(_reserves_clock(tool) for tool in tools):
        raise UserError("The hosted clock reserves the clock namespace.")
    if not any(tool.get("type") == "clock" for tool in tools):
        tools.append({"type": "clock"})
    include.add("reasoning.encrypted_content")


class StreamedOutput:
    """Keep one completed item per output slot, independent of event arrival order."""

    def __init__(self) -> None:
        self._items: dict[int, ResponseOutputItem] = {}
        self._indices: dict[str | tuple[str, str], int] = {}
        self._conflict = False

    @staticmethod
    def _identity(item: ResponseOutputItem) -> str | tuple[str, str] | None:
        item_id = getattr(item, "id", None)
        if isinstance(item_id, str):
            return item_id
        # Function and custom calls require a call ID but not an item ID.
        if isinstance(item, (responses.ResponseFunctionToolCall, responses.ResponseCustomToolCall)):
            call_id = getattr(item, "call_id", None)
            if isinstance(call_id, str):
                return item.type, call_id
        return None

    def add(self, event: responses.ResponseOutputItemDoneEvent) -> None:
        if self._conflict:
            return
        index = getattr(event, "output_index", None)
        key = self._identity(event.item)
        if (
            type(index) is not int
            or index < 0
            or _unfinished_call(event.item)
            or self._items.setdefault(index, event.item) != event.item
            or (key is not None and self._indices.setdefault(key, index) != index)
        ):
            self._conflict = True

    def accept_completion(self, response: Response) -> bool:
        if not is_completion(response):
            return False
        # A tool call continues the run even without an explicit end_turn override.
        output = self.reconcile(response.output)
        if output is None:
            return False
        if response.output and len(output) > len(response.output):
            # Fill gaps in a continuation, but never add an action to a populated
            # response that didn't confirm it.
            confirmed = {self._identity(item) for item in response.output}
            if any(
                item.type not in _CHECKPOINT_CLASSES and self._identity(item) not in confirmed
                for item in output
            ):
                return False
            # The runner uses the last message as the answer. A trailing done
            # event must not override the terminal message, even with commentary.
            if any(item.type == "message" for item in response.output):
                last = next(item for item in reversed(output) if item.type == "message")
                if self._identity(last) not in confirmed:
                    return False
        response.output = output
        return True

    def reconcile(self, terminal: list[ResponseOutputItem]) -> list[ResponseOutputItem] | None:
        if self._conflict:
            return None
        if not self._items:
            return terminal

        # A terminal response can omit items. Match without moving a completed item
        # or changing the relative order of the items in the terminal response.
        output = self._items.copy()
        previous = -1
        for item in terminal:
            key = self._identity(item)
            if key is None:
                return None
            index = self._indices.setdefault(key, previous + 1)
            if index <= previous:
                return None
            previous = index
            done = output.get(index)
            # Either copy may omit encrypted reasoning or a completed function status.
            if isinstance(item, responses.ResponseReasoningItem) and isinstance(
                done, responses.ResponseReasoningItem
            ):
                if done.encrypted_content and not item.encrypted_content:
                    item = item.model_copy(update={"encrypted_content": done.encrypted_content})
                elif item.encrypted_content and not done.encrypted_content:
                    done = done.model_copy(update={"encrypted_content": item.encrypted_content})
            elif isinstance(item, responses.ResponseFunctionToolCall) and isinstance(
                done, responses.ResponseFunctionToolCall
            ):
                # Unfinished calls have already failed validation. Keep the terminal
                # representation when only the optional status differs.
                if done.status != item.status:
                    done = done.model_copy(update={"status": item.status})
            if done is not None and done != item:
                return None
            output[index] = item
        if max(output) >= len(output):
            return None
        return [output[i] for i in range(len(output))]


def checkpoint_reason(
    response: Response | None, *, streamed_output: StreamedOutput | None = None
) -> str | None:
    """Accept only passive, replayable pauses and fill missing output from completed items."""
    if response is None or response.status != "incomplete" or response.error is not None:
        return None
    reason: str | None = getattr(response.incomplete_details, "reason", None)
    if reason != "reasoning_deadline_exceeded":
        return None
    clocks: set[str] = set()
    seen: set[str] = set()
    output = (
        streamed_output.reconcile(response.output)
        if streamed_output is not None
        else response.output
    )
    if output is None:
        return None
    for index, item in enumerate(output):
        if getattr(item, "status", None) in {"in_progress", "incomplete", "pending"}:
            return None
        # The client can decode partial records. Check the serialized fields that
        # another worker will need, including nested content in a progress message.
        kind = getattr(item, "type", None)
        cls = _CHECKPOINT_CLASSES.get(kind) if isinstance(kind, str) else None
        if cls is None:
            return None
        try:
            validated = cls.model_validate(
                item.model_dump(exclude_unset=True, by_alias=True, warnings=False)
            )
        except ValidationError:
            return None
        if item.type == "message":
            if (
                item.status != "completed"
                or item.phase != "commentary"
                or any(part.type != "output_text" for part in item.content)
            ):
                return None
        elif item.type == "clock_call":
            if not item.call_id or item.call_id in seen:
                return None
            clocks.add(item.call_id)
            seen.add(item.call_id)
        elif item.type == "clock_call_output":
            if item.call_id not in clocks:
                return None
            clocks.remove(item.call_id)
        elif item.type == "compaction":
            # Compaction can finish just before the deadline expires.
            if not getattr(item, "encrypted_content", None):
                return None
        elif getattr(item, "type", None) == "configuration_update":
            # Only the service's format echo immediately after a summary is
            # passive. A fresh reasoning setting could change the deadline.
            if index == 0 or output[index - 1].type != "compaction":
                return None
            if (
                getattr(validated, "reasoning", None) is not None
                or getattr(validated, "text", None) is None
            ):
                return None
    if clocks:
        return None
    if streamed_output is not None:
        response.output = output
    return reason
