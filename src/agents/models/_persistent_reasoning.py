"""OpenAI's bundled persistent reasoning plugin for the Responses API."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import replace
from time import monotonic, time
from typing import TYPE_CHECKING, Annotated, Any

from openai.types import responses
from openai.types.shared import Reasoning
from pydantic import AwareDatetime, Field, TypeAdapter, ValidationError

from .._tool_identity import get_function_tool_qualified_name
from ..exceptions import UserError
from ..items import CompactionItem, InputItem, ProviderItem, RunItem, TResponseInputItem
from ..tool import FunctionTool, Tool, function_tool

if TYPE_CHECKING:
    from openai.types.responses import Response, ResponseIncludable, ToolParam

    from ..model_settings import ModelSettings

# Older supported OpenAI clients do not decode these output types. Check capability
# on opt-in without raising the minimum client version for ordinary runs.
_TIMING_CLASSES = {
    "reasoning_deadline": getattr(responses, "ResponseReasoningDeadline", None),
    "current_time_reminder": getattr(responses, "ResponseCurrentTimeReminder", None),
    "clock_call": getattr(responses, "ResponseClockCall", None),
    "clock_call_output": getattr(responses, "ResponseClockCallOutput", None),
}


def is_timing_output(item: object) -> bool:
    kind = getattr(item, "type", None)
    cls = _TIMING_CLASSES.get(kind) if isinstance(kind, str) else None
    return cls is not None and isinstance(item, cls)


def is_timing_input(item: object) -> bool:
    if not isinstance(item, Mapping):
        return False
    kind = item.get("type")
    if isinstance(kind, str) and kind in _TIMING_CLASSES:
        return True
    if kind != "configuration_update":
        return False
    reasoning = item.get("reasoning")
    experimental = reasoning.get("experimental") if isinstance(reasoning, Mapping) else None
    return isinstance(experimental, Mapping) and experimental.get("persistent") is not None


def restore_timing_output(raw: Mapping[str, Any]) -> dict[str, Any]:
    kind = raw.get("type")
    cls = _TIMING_CLASSES.get(kind) if isinstance(kind, str) else None
    if cls is None:
        raise UserError("Unrecognized Responses timing item. Check the OpenAI client version.")
    cls.model_validate(dict(raw))
    return dict(raw)


def enabled(settings: ModelSettings | None, override: ModelSettings | None) -> bool | None:
    """Return None only if the mode still depends on unresolved adapter defaults."""
    if override is not None and override.persistent_reasoning is not None:
        return override.persistent_reasoning
    # An explicit mode replaces an inherited one. A summary alone keeps the mode.
    if (
        override is not None
        and override.reasoning is not None
        and (override.reasoning.effort is not None or has_persistent_reasoning(override))
    ):
        return False
    return None if settings is None else settings.persistent_reasoning is True


def request_settings(settings: ModelSettings) -> ModelSettings:
    """Convert the SDK opt-in to native request settings without changing the agent."""
    if not settings.persistent_reasoning:
        return settings
    reasoning = settings.reasoning.model_dump(exclude_none=True) if settings.reasoning else {}
    reasoning.pop("effort", None)
    reasoning["experimental"] = {"persistent": {"deadline": "24h"}}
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


def response_end_turn(response: Response, settings: ModelSettings) -> bool | None:
    if getattr(response, "end_turn", None) is False and has_persistent_reasoning(settings):
        return False
    return None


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


def checkpoint_reason(response: Response | None) -> str | None:
    """Only a replayable, passive response can safely stop before the next inference."""
    if response is None or response.status != "incomplete" or response.error is not None:
        return None
    reason = getattr(response.incomplete_details, "reason", None)
    if reason != "reasoning_deadline_exceeded":
        return None
    clocks: set[str] = set()
    seen: set[str] = set()
    for item in response.output:
        if getattr(item, "status", None) in {"in_progress", "incomplete", "pending"}:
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
        elif item.type not in {"reasoning", "reasoning_deadline", "current_time_reminder"}:
            return None
    return None if clocks else reason


_SleepDuration = Annotated[int, Field(strict=True, ge=1, le=43_200_000)]
_DEADLINE = TypeAdapter(AwareDatetime)
_RENEW_WITHIN_SECONDS = 12 * 60 * 60


def _sleep_tool(wake_event: asyncio.Event | None) -> FunctionTool:
    @function_tool
    async def sleep(duration_ms: _SleepDuration) -> str:
        """Wait for a duration in milliseconds, waking early when new input arrives."""
        start = monotonic()
        interrupted = False
        if wake_event is None:
            await asyncio.sleep(duration_ms / 1000)
        else:
            try:
                await asyncio.wait_for(wake_event.wait(), timeout=duration_ms / 1000)
                interrupted = True
            except asyncio.TimeoutError:
                pass
        message = "Sleep interrupted by new input." if interrupted else "Sleep completed."
        return f"Wall time: {monotonic() - start:.4f} seconds\n{message}"

    sleep._is_run_local = True
    return sleep


def has_tool_conflict(tools: list[Tool], handoff_names: Sequence[str]) -> bool:
    def reserved(name: str | None) -> bool:
        return name == "sleep" or _reserves_clock({"name": name})

    return any(reserved(name) for name in handoff_names) or any(
        reserved(get_function_tool_qualified_name(tool) or getattr(tool, "name", None))
        for tool in tools
    )


def tools_for_run(
    tools: list[Tool],
    settings: ModelSettings,
    wake_event: asyncio.Event | None,
    handoff_names: Sequence[str],
) -> list[Tool]:
    """Expose a run-local wait alongside the tools used to dispatch a model response."""
    _validate_request(request_settings(settings), None)
    if has_tool_conflict(tools, handoff_names):
        raise UserError("Persistent reasoning reserves the sleep tool and clock namespace.")
    return [*tools, _sleep_tool(wake_event)]


def _recent_items(
    original_input: str | Sequence[TResponseInputItem], history: Sequence[RunItem]
) -> Iterator[Mapping[str, Any]]:
    # The session or caller may have supplied the only visible deadline.
    for item in reversed(history):
        if isinstance(item, (CompactionItem, InputItem, ProviderItem)):
            yield item.raw_item
    if not isinstance(original_input, str):
        yield from reversed(original_input)


def renewal_input(
    original_input: str | Sequence[TResponseInputItem],
    history: Sequence[RunItem],
    pending: Sequence[TResponseInputItem],
    checkpoint_reason: str | None,
) -> TResponseInputItem | None:
    # The server's deadline survives approval, serialization, and context compaction.
    # Sending the same top-level setting again does not change it.
    if checkpoint_reason not in (None, "reasoning_deadline_exceeded") or any(
        item.get("type") == "configuration_update" and item.get("reasoning") is not None
        for item in pending
    ):
        return None

    deadline: float | None = None
    saw_update = False
    for item in _recent_items(original_input, history):
        kind = item.get("type")
        # Compacted history can confirm a renewal, but cannot trigger one on its own.
        if kind == "compaction" and deadline is None and checkpoint_reason is None:
            break
        if (
            item.get("role") == "assistant"
            and item.get("status", "completed") == "completed"
            and item.get("phase") in (None, "final_answer")
        ):
            break
        if kind == "configuration_update":
            reasoning = item.get("reasoning")
            if isinstance(reasoning, Mapping) and reasoning.get("effort") is not None:
                break
            if not is_timing_input(item):
                continue
            if deadline is None:
                # The previous update has no acknowledgement. Don't loop on expiry.
                return None
            saw_update = True
        elif kind == "reasoning_deadline":
            try:
                cutoff = _DEADLINE.validate_python(item.get("deadline")).timestamp()
            except ValidationError:
                return None
            if deadline is None:
                deadline = cutoff
                if checkpoint_reason is None and deadline - time() > _RENEW_WITHIN_SECONDS:
                    return None
            elif saw_update:
                # Only a later cutoff confirms a renewal, regardless of the reason.
                if deadline <= cutoff:
                    return None
                break

    if deadline is None and checkpoint_reason is None:
        return None
    return {
        "type": "configuration_update",
        "reasoning": {"experimental": {"persistent": {"deadline": "24h"}}},
    }
