"""Apply a turn's assistant text policies once, before publishing any response."""

from __future__ import annotations

import asyncio
import copy
import inspect
from collections.abc import Iterator, Mapping, Sequence
from typing import Any, Literal

from openai.types.responses import (
    Response,
    ResponseCompletedEvent,
    ResponseFunctionToolCall,
    ResponseOutputMessage,
    ResponseOutputRefusal,
    ResponseOutputText,
    ResponseReasoningItem,
    ResponseRefusalDeltaEvent,
    ResponseTextDeltaEvent,
    ResponseUsage,
)
from openai.types.responses.response_reasoning_item import Content, Summary
from pydantic import ValidationError

from ..agent import Agent
from ..exceptions import (
    _mark_error_data_redacted,
    _prepare_data_redacted_error,
    _raise_data_redacted_error,
)
from ..items import ModelResponse, TResponseOutputItem, TResponseStreamEvent
from ..models._response_terminal import RESPONSE_OUTPUT_CLASSES, raise_invalid_response
from ..plugins import Plugin, PluginContext
from ..run_context import RunContextWrapper
from .plugins import _active, _check_stop, _error, _report

_Filter = tuple[Plugin[Any], PluginContext[Any]]
_Kind = Literal["output_text", "refusal"]


def assistant_text_filters(agent: Agent[Any], context: RunContextWrapper[Any]) -> list[_Filter]:
    """Use the same installation for the model's trace policy and response delivery."""
    return [(p, ctx) for p, ctx in _active(agent, context) if p.filter_assistant_text is not None]


def _apply(filters: Sequence[_Filter], kind: _Kind, parts: tuple[str, ...]) -> Iterator[str]:
    if not parts:
        return iter(())
    hook = "filter_assistant_text"
    for plugin, ctx in filters:
        callback = plugin.filter_assistant_text
        assert callback is not None
        _check_stop()
        try:
            edited = callback(ctx, kind, parts)
            if inspect.iscoroutine(edited):
                edited.close()
            if (
                type(edited) is not tuple
                or len(edited) != len(parts)
                or any(type(value) is not str for value in edited)
                or (
                    kind == "refusal"
                    and any(a and not b for a, b in zip(parts, edited, strict=True))
                )
            ):
                raise ValueError
        except asyncio.CancelledError as error:
            _raise_data_redacted_error(_prepare_data_redacted_error(error))
        except Exception:
            # A callback exception or its traceback can hold the entire original message.
            _report(plugin, ctx, hook, "failed")
            failure = _error(plugin, hook, "Return one string per part and preserve refusals.")
            _mark_error_data_redacted(failure)
            _raise_data_redacted_error(failure)
        _check_stop()
        _report(plugin, ctx, hook, "filtered", (kind,))
        parts = edited
    return iter(parts)


def _project_message(item: ResponseOutputMessage) -> ResponseOutputMessage:
    """Validate the provider's own tags and role while dropping untrusted metadata."""
    try:
        content: list[ResponseOutputText | ResponseOutputRefusal] = []
        if not isinstance(item.content, list):
            raise_invalid_response()
        for part in item.content:
            # Annotations index the original text. Logprobs can repeat it.
            if isinstance(part, ResponseOutputText):
                content.append(ResponseOutputText(type=part.type, text=part.text, annotations=[]))
            elif isinstance(part, ResponseOutputRefusal):
                content.append(ResponseOutputRefusal(type=part.type, refusal=part.refusal))
            else:
                raise_invalid_response()
        return ResponseOutputMessage(
            id=item.id,
            type=item.type,
            role=item.role,
            status=item.status,
            phase=item.phase,
            content=content,
        )
    except (AttributeError, ValidationError):
        raise_invalid_response()


def _validate_other_item(item: Any) -> None:
    """Do not let a conflicting item tag bypass message or function checks."""
    if getattr(item, "role", None) == "assistant":
        raise_invalid_response()
    if isinstance(item, ResponseFunctionToolCall):
        # The lookup helper treats absent namespaces as bare tools. A
        # malformed namespace must never change the dispatch route.
        if (
            not isinstance(getattr(item, "namespace", None), (str, type(None)))
            or not all(
                isinstance(getattr(item, name, None), str)
                for name in ("name", "call_id", "arguments")
            )
            or (getattr(item, "id", None) is not None and not isinstance(item.id, str))
        ):
            raise_invalid_response()

    # Reasoning has a distinct content grammar. Its text cannot be
    # reclassified as assistant output, nor can it carry an assistant part.
    content = getattr(item, "content", None)
    if isinstance(item, ResponseReasoningItem):
        for parts, model, tag in (
            (content, Content, "reasoning_text"),
            (getattr(item, "summary", None), Summary, "summary_text"),
        ):
            if parts is not None and (
                not isinstance(parts, list)
                or any(
                    not isinstance(part, model)
                    or getattr(part, "type", None) != tag
                    or not isinstance(getattr(part, "text", None), str)
                    for part in parts
                )
            ):
                raise_invalid_response()
    elif content is not None:
        for part in content if isinstance(content, list) else [content]:
            kind = part.get("type") if isinstance(part, Mapping) else getattr(part, "type", None)
            if isinstance(
                part, (ResponseOutputMessage, ResponseOutputText, ResponseOutputRefusal)
            ) or kind in ("output_text", "refusal"):
                raise_invalid_response()


def project_model_output(response: ModelResponse) -> list[TResponseOutputItem]:
    """Validate the final items before any filter callback can observe them."""
    output: list[TResponseOutputItem] = []
    if not isinstance(response.output, list):
        raise_invalid_response()
    for item in response.output:
        # ModelResponse is mutable. A wrapper can replace a validated message
        # with a dict or an isolated part, neither of which is a top-level item.
        tag = getattr(item, "type", None)
        expected = RESPONSE_OUTPUT_CLASSES.get(tag) if isinstance(tag, str) else None
        if expected is None or not isinstance(item, expected):
            raise_invalid_response()
        # These are the items the runner can deliver as an answer or execute
        # locally. A completed envelope must not commit an unfinished item.
        if isinstance(item, (ResponseOutputMessage, ResponseFunctionToolCall)) and getattr(
            item, "status", None
        ) not in (None, "completed"):
            raise_invalid_response()
        if isinstance(item, ResponseOutputMessage):
            output.append(_project_message(item))
        else:
            _validate_other_item(item)
            output.append(item)
    return output


def filter_assistant_text(
    output: list[TResponseOutputItem], filters: Sequence[_Filter]
) -> list[TResponseOutputItem]:
    """Apply the callbacks to the projected message copies. Keep tool identity intact."""
    parts = [
        part for item in output if isinstance(item, ResponseOutputMessage) for part in item.content
    ]
    texts = _apply(
        filters, "output_text", tuple(p.text for p in parts if isinstance(p, ResponseOutputText))
    )
    refusals = _apply(
        filters, "refusal", tuple(p.refusal for p in parts if isinstance(p, ResponseOutputRefusal))
    )
    for part in parts:
        if isinstance(part, ResponseOutputText):
            part.text = next(texts)
        else:
            part.refusal = next(refusals)
    return output


def filtered_events(response: ModelResponse, completed: Response) -> Iterator[TResponseStreamEvent]:
    """Project a successful turn into safe deltas and one independent completion snapshot."""
    sequence = 0
    for i, item in enumerate(response.output):
        if not isinstance(item, ResponseOutputMessage):
            continue
        for j, part in enumerate(item.content):
            if isinstance(part, ResponseOutputText):
                yield ResponseTextDeltaEvent(
                    type="response.output_text.delta",
                    sequence_number=sequence,
                    item_id=item.id,
                    output_index=i,
                    content_index=j,
                    delta=part.text,
                    logprobs=[],
                )
            else:
                yield ResponseRefusalDeltaEvent(
                    type="response.refusal.delta",
                    sequence_number=sequence,
                    item_id=item.id,
                    output_index=i,
                    content_index=j,
                    delta=part.refusal,
                )
            sequence += 1

    # Rebuild the envelope. Providers can mirror output in extension fields and
    # tool definitions, or return unvalidated JSON in a typed metadata field.
    created_at = getattr(completed, "created_at", None)
    model = getattr(completed, "model", None)
    parallel = getattr(completed, "parallel_tool_calls", None)
    choice = getattr(completed, "tool_choice", None)
    yield ResponseCompletedEvent(
        type="response.completed",
        sequence_number=sequence,
        response=Response.model_construct(
            id=completed.id,
            created_at=created_at if isinstance(created_at, (int, float)) else 0,
            model=model if isinstance(model, str) else "",
            object="response",
            status="completed",
            output=copy.deepcopy(response.output),
            usage=ResponseUsage(
                input_tokens=response.usage.input_tokens,
                output_tokens=response.usage.output_tokens,
                total_tokens=response.usage.total_tokens,
                input_tokens_details=copy.deepcopy(response.usage.input_tokens_details),
                output_tokens_details=copy.deepcopy(response.usage.output_tokens_details),
            )
            if completed.usage is not None
            else None,
            parallel_tool_calls=parallel if type(parallel) is bool else False,
            tool_choice=choice if choice in ("none", "auto", "required") else "auto",
            tools=[],
        ),
    )
