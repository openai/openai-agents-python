"""Request and replay support for persistent reasoning in the OpenAI Responses API."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from openai.types import responses
from pydantic import BaseModel, ValidationError

from ..exceptions import UserError, _AgentToolCheckpointError
from ..items import InputItem, ProviderItem, RunItem, TResponseInputItem
from ..tool import ShellTool

if TYPE_CHECKING:
    from openai.types.responses import Response, ResponseIncludable, ResponseOutputItem, ToolParam

    from ..memory.session import Session
    from ..model_settings import ModelSettings
    from ..tool import Tool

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
    return is_timing_record(item) or is_persistent_update(item)


def _field(value: object, name: str) -> object:
    # The client serializes both mappings and typed Responses items.
    if isinstance(value, Mapping):
        return value.get(name)
    return getattr(value, name, None) if isinstance(value, BaseModel) else None


def is_persistent_update(item: object) -> bool:
    return _field(item, "type") == "configuration_update" and _is_persistent_reasoning(
        _field(item, "reasoning")
    )


def is_deadline_renewal(item: object) -> bool:
    reasoning = _field(item, "reasoning")
    persistent = _field(_field(reasoning, "experimental"), "persistent")
    return (
        _field(item, "type") == "configuration_update"
        and _field(persistent, "deadline") == "24h"
        and _field(reasoning, "effort") is None
    )


def _is_persistent_reasoning(reasoning: object) -> bool:
    return _field(_field(reasoning, "experimental"), "persistent") is not None


def restore_output(raw: Mapping[str, Any]) -> dict[str, Any]:
    kind = raw.get("type")
    cls = _REPLAY_CLASSES.get(kind) if isinstance(kind, str) else None
    if cls is None:
        raise UserError("Unrecognized Responses replay item. Check the OpenAI client version.")
    cls.model_validate(dict(raw))
    return dict(raw)


def has_persistent_reasoning(settings: ModelSettings) -> bool:
    return _is_persistent_reasoning(settings.reasoning)


def validate_worker_deadline(
    settings: ModelSettings | None,
    items: Sequence[TResponseInputItem],
    model: object,
    *,
    required: bool,
) -> None:
    if settings is not None and (check := getattr(type(model), "_require_deadline", None)):
        if required or any(is_persistent_update(item) for item in items):
            check(settings)


def _requests_deadline(
    settings: ModelSettings | None, items: str | Sequence[TResponseInputItem] = ()
) -> bool:
    if settings is not None and has_persistent_reasoning(settings):
        return True
    if not isinstance(items, str) and any(is_persistent_update(item) for item in items):
        return True
    if settings is None:
        return False
    # Raw request overrides can set the same deadline without the typed setting.
    args = settings.extra_args or {}
    for body in (args, settings.extra_body, args.get("extra_body")):
        if not isinstance(body, Mapping):
            continue
        if _is_persistent_reasoning(body.get("reasoning")):
            return True
        raw = body.get("input")
        if isinstance(raw, (list, tuple)) and any(is_persistent_update(item) for item in raw):
            return True
    return False


def validate_agent_tool(
    settings: ModelSettings | None,
    items: str | Sequence[TResponseInputItem] = (),
    _model: object = None,
) -> None:
    """A parent cannot receive or renew a child agent's reasoning checkpoint."""
    if _requests_deadline(settings, items):
        raise _AgentToolCheckpointError(
            "Persistent reasoning requires a top-level agent. Disable it on the agent tool "
            "or run the child separately with Runner."
        )


def reject_persistent_reasoning(
    settings: ModelSettings, items: str | Sequence[TResponseInputItem]
) -> None:
    """Prevent unsupported adapters from silently running without a deadline."""
    if _requests_deadline(settings, items):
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


def validate_conversations(
    settings: ModelSettings | None,
    items: Sequence[TResponseInputItem] = (),
    _model: object = None,
    *,
    has_history: bool = False,
) -> None:
    """Reject timing history before a tool can run against an incompatible store."""
    if has_history or _requests_deadline(settings) or has_provider_history(items):
        raise UserError("Conversations cannot store persistent reasoning history.")


def response_end_turn(response: Response, persistent: bool) -> bool | None:
    return False if persistent and getattr(response, "end_turn", None) is False else None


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


def _validate_reasoning(reasoning: Mapping[str, Any]) -> None:
    if _is_persistent_reasoning(reasoning):
        persistent = reasoning["experimental"]["persistent"]
        if not isinstance(persistent, Mapping) or persistent.get("deadline") != "24h":
            raise UserError('Persistent reasoning requires a deadline of "24h".')
    if reasoning.get("effort") is not None:
        raise UserError("Omit reasoning.effort when using persistent reasoning.")


def require_deadline(
    settings: ModelSettings,
    conversation_id: str | None = None,
    items: Sequence[TResponseInputItem] = (),
) -> None:
    if settings.reasoning is None or not has_persistent_reasoning(settings):
        raise UserError('Set the "24h" deadline in ModelSettings.reasoning on every worker.')
    if not all(_TIMING_CLASSES.values()):
        raise UserError(
            "Upgrade the OpenAI client to use persistent reasoning (tested with openai 3.67.0)."
        )
    _validate_reasoning(settings.reasoning.model_dump(exclude_none=True))
    for item in items:
        if is_persistent_update(item) and isinstance(reasoning := item.get("reasoning"), Mapping):
            _validate_reasoning(reasoning)
    if conversation_id is not None or settings.truncation is not None:
        raise UserError("Persistent reasoning does not support Conversations or truncation.")
    protected = {
        "input",
        "tools",
        "include",
        "reasoning",
        "truncation",
        "conversation",
        "previous_response_id",
    }
    if settings.extra_body is not None and not isinstance(settings.extra_body, Mapping):
        raise UserError("Persistent reasoning expects a mapping for extra_body.")
    args = settings.extra_args or {}
    if any(
        isinstance(body, Mapping) and protected.intersection(body)
        for body in (settings.extra_body, args, args.get("extra_body"))
    ):
        raise UserError(
            "Use model settings and agent tools instead of conflicting request overrides."
        )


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
    items: Sequence[TResponseInputItem],
    tools: list[ToolParam],
    include: set[ResponseIncludable],
) -> None:
    """Add the hosted clock and replay data to the adapter's request-local containers."""
    if not _requests_deadline(settings, items):
        return
    require_deadline(settings, conversation_id, items)
    if any(_reserves_clock(tool) for tool in tools):
        raise UserError("The hosted clock reserves the clock namespace.")
    if not any(tool.get("type") == "clock" for tool in tools):
        tools.append({"type": "clock"})
    include.add("reasoning.encrypted_content")


# These requests need a local result or approval. A hosted tool alone does
# not guarantee another turn, and shell calls can be either local or hosted.
_LOCAL_REQUESTS = {
    "function_call",
    "custom_tool_call",
    "apply_patch_call",
    "computer_call",
    "local_shell_call",
    "mcp_approval_request",
}


def _completed_commentary(item: responses.ResponseOutputMessage) -> bool:
    # The client can decode partial messages. Check the nested content before replay.
    try:
        message = responses.ResponseOutputMessage.model_validate(
            item.model_dump(exclude_unset=True, by_alias=True, warnings=False)
        )
    except ValidationError:
        return False
    return (
        message.status == "completed"
        and message.phase == "commentary"
        and all(part.type == "output_text" for part in message.content)
    )


class StreamedOutput:
    """Keep one completed item per output slot, independent of event arrival order."""

    def __init__(self, *, persistent: bool, tools: Sequence[Tool] = ()) -> None:
        self._local_requests = _LOCAL_REQUESTS
        shell = next((tool for tool in tools if isinstance(tool, ShellTool)), None)
        if shell and shell.environment and shell.environment["type"] == "local":
            self._local_requests = _LOCAL_REQUESTS | {"shell_call"}
        self._persistent = persistent
        self._reconcile_completion = persistent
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
        # A provider can return replay data even when the request didn't set a deadline.
        if event.item.type in _REPLAY_CLASSES:
            self._reconcile_completion = True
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
        if not self._reconcile_completion and not any(
            item.type in _REPLAY_CLASSES for item in response.output
        ):
            return True
        if not is_completion(response):
            return False
        # A tool call continues the run even without an explicit end_turn override.
        output = self.reconcile(response.output, completed=True)
        if output is None:
            return False
        if response.output and len(output) > len(response.output):
            # Fill gaps in a continuation, but never add an action to a populated
            # response that didn't confirm it.
            confirmed = {self._identity(item) for item in response.output}
            kinds = {item.type for item in response.output}
            continues = (self._persistent and getattr(response, "end_turn", None) is False) or (
                not self._local_requests.isdisjoint(kinds)
            )
            for item in output:
                if self._identity(item) in confirmed:
                    continue
                if item.type not in _CHECKPOINT_CLASSES:
                    return False
                # A message omitted from the terminal can supply progress, never an answer.
                if item.type == "message" and (
                    not (continues or "message" in kinds) or not _completed_commentary(item)
                ):
                    return False
            # The runner uses the last message as the answer. A trailing done
            # event must not override the terminal message, even with commentary.
            if "message" in kinds:
                last = next(item for item in reversed(output) if item.type == "message")
                if self._identity(last) not in confirmed:
                    return False
        response.output = output
        return True

    def reconcile(
        self, terminal: list[ResponseOutputItem], *, completed: bool = False
    ) -> list[ResponseOutputItem] | None:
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
            index = self._indices.get(key)
            if index is None:
                index = previous + 1
                # Keep omitted items in their slots. Both callers verify that any
                # omitted message is safe to replay after matching the whole terminal.
                while (
                    (prefix := output.get(index)) is not None
                    and prefix.type in _CHECKPOINT_CLASSES
                    and prefix.type != item.type
                ):
                    index += 1
                self._indices[key] = index
            if index <= previous:
                return None
            previous = index
            done = output.get(index)
            if (
                isinstance(item, responses.ResponseReasoningItem)
                and isinstance(done, responses.ResponseReasoningItem)
                and item.encrypted_content != done.encrypted_content
            ):
                # Either event can omit the ciphertext. A successful completion can
                # also replace it. All other fields must still match.
                if done.encrypted_content and not item.encrypted_content:
                    item = item.model_copy(update={"encrypted_content": done.encrypted_content})
                elif item.encrypted_content and (completed or not done.encrypted_content):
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
        # another worker will need.
        kind = getattr(item, "type", None)
        cls = _CHECKPOINT_CLASSES.get(kind) if isinstance(kind, str) else None
        if cls is None:
            return None
        if item.type == "message":
            if not _completed_commentary(item):
                return None
            continue
        try:
            validated = cls.model_validate(
                item.model_dump(exclude_unset=True, by_alias=True, warnings=False)
            )
        except ValidationError:
            return None
        if item.type == "clock_call":
            if not item.call_id or item.call_id in seen:
                return None
            clocks.add(item.call_id)
            seen.add(item.call_id)
        elif item.type == "clock_call_output":
            if item.call_id not in clocks:
                return None
            clocks.remove(item.call_id)
        elif item.type in {"reasoning", "compaction"}:
            # A saved checkpoint may resume without the provider response ID.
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
