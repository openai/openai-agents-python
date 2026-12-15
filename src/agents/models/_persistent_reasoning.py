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
from ..items import (
    CompactionItem,
    InputItem,
    MessageOutputItem,
    ProviderItem,
    RunItem,
    TResponseInputItem,
)
from ..tool import CodeInterpreterTool, FunctionTool, ShellTool, Tool, function_tool
from ._response_output import normalize_output_item

if TYPE_CHECKING:
    from openai.types.responses import Response, ResponseIncludable, ToolParam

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


def is_replay_output(item: object) -> bool:
    kind = getattr(item, "type", None)
    cls = _REPLAY_CLASSES.get(kind) if isinstance(kind, str) else None
    return cls is not None and isinstance(item, cls)


def can_interrupt_request(settings: ModelSettings, tools: Sequence[Tool]) -> bool:
    """Do not restart opaque requests or abandon work in a hosted environment."""
    extra = settings.extra_args or {}
    protected = {
        "background",
        "conversation",
        "input",
        "messages",
        "previous_response_id",
        "prompt",
        "store",
        "tools",
    }
    for body in (extra, settings.extra_body, extra.get("extra_body")):
        if body is not None and (not isinstance(body, Mapping) or protected.intersection(body)):
            return False
    return not any(
        isinstance(tool, CodeInterpreterTool)
        or (
            isinstance(tool, ShellTool)
            and tool.environment is not None
            and tool.environment["type"] != "local"
        )
        for tool in tools
    )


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


def restore_output(raw: Mapping[str, Any]) -> dict[str, Any]:
    kind = raw.get("type")
    cls = _REPLAY_CLASSES.get(kind) if isinstance(kind, str) else None
    if cls is None:
        raise UserError("Unrecognized Responses replay item. Check the OpenAI client version.")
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


_FOLLOW_THROUGH = (
    "Use these defaults where the task instructions allow. Work toward the requested result "
    "within the user's scope and permissions. If an approach fails, try other useful steps. "
    "Follow ongoing work through completion. Wait only when progress depends on an update. "
    "Share meaningful progress on long tasks and act on new user input. "
    "Verify the result before finishing. Stop when the task is complete or you need help, "
    "and explain any remaining blocker."
)


def _overrides(settings: ModelSettings, key: str) -> bool:
    return key in (settings.extra_args or {}) or (
        isinstance(settings.extra_body, Mapping) and key in settings.extra_body
    )


def request_instructions(
    settings: ModelSettings, instructions: str | None, *, has_prompt: bool
) -> str | None:
    """Apply defaults once per request, leaving caller-supplied overrides alone."""
    if not settings.persistent_reasoning or _overrides(settings, "instructions"):
        return instructions
    if instructions is None and (has_prompt or _overrides(settings, "prompt")):
        # Supplying new instructions could replace the saved prompt's instructions.
        return None
    return f"{_FOLLOW_THROUGH}\n\n{instructions}" if instructions else _FOLLOW_THROUGH


def request_settings(settings: ModelSettings) -> ModelSettings:
    """Convert the SDK opt-in to native request settings without changing the agent."""
    if not settings.persistent_reasoning:
        return settings
    reasoning = settings.reasoning.model_dump(exclude_none=True) if settings.reasoning else {}
    reasoning.pop("effort", None)
    reasoning["experimental"] = {"persistent": {"deadline": "24h"}}
    context_management = settings.context_management
    if (
        context_management is None
        and not _overrides(settings, "context_management")
        and not _overrides(settings, "compact_threshold")
    ):
        # Let Responses choose a threshold for the active model. An explicit
        # empty list disables compaction, including on a run-level override.
        context_management = [{"type": "compaction"}]
    return replace(
        settings,
        reasoning=Reasoning.model_validate(reasoning),
        persistent_reasoning=None,
        context_management=context_management,
    )


def local_replay_start(settings: ModelSettings, history: Sequence[RunItem]) -> int | None:
    """Send only the latest inline summary and its suffix on stateless requests."""
    if (
        settings.context_management == []
        or _overrides(settings, "context_management")
        or _overrides(settings, "previous_response_id")
    ):
        return None
    # Consider generated items only. An input supplied by a session or caller
    # may come from a standalone compaction and still need its earlier messages.
    for index in range(len(history) - 1, -1, -1):
        item = history[index]
        if isinstance(item, CompactionItem):
            if item._preserve_prefix or not item.raw_item.get("encrypted_content"):
                return None
            return index
    return None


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


CONTINUATION_CHECKPOINTS = frozenset({"reasoning_deadline_exceeded"})


def checkpoint_reason(response: Response | None) -> str | None:
    """Only a replayable, passive response can safely stop before the next inference."""
    if response is None or response.status != "incomplete" or response.error is not None:
        return None
    reason = getattr(response.incomplete_details, "reason", None)
    if reason not in CONTINUATION_CHECKPOINTS:
        return None
    clocks: set[str] = set()
    seen: set[str] = set()
    for index, item in enumerate(response.output):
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
        elif item.type == "compaction":
            # Compaction can finish just before the deadline expires.
            if not getattr(item, "encrypted_content", None):
                return None
        elif getattr(item, "type", None) == "configuration_update":
            # Only the service's format echo immediately after a summary is
            # passive. A fresh reasoning setting could change the deadline.
            if index == 0 or response.output[index - 1].type != "compaction":
                return None
            try:
                update = normalize_output_item(item)
            except ValidationError:
                return None
            if not is_replay_output(update) or update.reasoning is not None or update.text is None:
                return None
        elif item.type not in {"reasoning", "reasoning_deadline", "current_time_reminder"}:
            return None
    return None if clocks else reason


_SleepDuration = Annotated[int, Field(strict=True, ge=1, le=43_200_000)]
_DEADLINE = TypeAdapter(AwareDatetime)
_RENEW_WITHIN_SECONDS = 12 * 60 * 60


def _sleep_tool(wake_events: Sequence[asyncio.Event]) -> FunctionTool:
    @function_tool
    async def sleep(duration_ms: _SleepDuration) -> str:
        """Wait for a duration in milliseconds, waking early when new input arrives."""
        start = monotonic()
        interrupted = False
        if not wake_events:
            await asyncio.sleep(duration_ms / 1000)
        else:
            waiters = [asyncio.create_task(event.wait()) for event in wake_events]
            try:
                done, _ = await asyncio.wait(
                    waiters, timeout=duration_ms / 1000, return_when=asyncio.FIRST_COMPLETED
                )
                for waiter in done:
                    waiter.result()
                interrupted = bool(done)
            finally:
                for waiter in waiters:
                    waiter.cancel()
                await asyncio.gather(*waiters, return_exceptions=True)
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
    wake_events: Sequence[asyncio.Event],
    handoff_names: Sequence[str],
) -> list[Tool]:
    """Expose a run-local wait alongside the tools used to dispatch a model response."""
    _validate_request(request_settings(settings), None)
    if has_tool_conflict(tools, handoff_names):
        raise UserError("Persistent reasoning reserves the sleep tool and clock namespace.")
    return [*tools, _sleep_tool(wake_events)]


def _recent_items(
    original_input: str | Sequence[TResponseInputItem],
    history: Sequence[RunItem],
    *,
    check_last_answer: bool,
) -> Iterator[Mapping[str, Any]]:
    # The session or caller may have supplied the only visible deadline.
    for item in reversed(history):
        if isinstance(item, (CompactionItem, InputItem, ProviderItem)):
            yield item.raw_item
        elif check_last_answer and isinstance(item, MessageOutputItem):
            # A new user message after a completed answer starts a fresh budget.
            # A tool call or other model work after the message keeps the turn open.
            yield item.to_input_item()
        if not isinstance(item, InputItem):
            check_last_answer = False
    if not isinstance(original_input, str):
        yield from reversed(original_input)


def renewal_input(
    original_input: str | Sequence[TResponseInputItem],
    history: Sequence[RunItem],
    pending: Sequence[TResponseInputItem],
    checkpoint_reason: str | None,
    last_end_turn: bool | None,
) -> TResponseInputItem | None:
    # The server's deadline survives approval, serialization, and context compaction.
    # Sending the same top-level setting again does not change it.
    if any(
        item.get("type") == "configuration_update" and item.get("reasoning") is not None
        for item in pending
    ):
        return None

    deadline: float | None = None
    saw_update = False
    for item in _recent_items(
        original_input,
        history,
        check_last_answer=checkpoint_reason is None and last_end_turn is not False,
    ):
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
