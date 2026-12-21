"""Filter a completed model turn before exposing its messages to the application."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from openai import APIResponseValidationError
from openai.types.responses import (
    Response,
    ResponseCompletedEvent,
    ResponseOutputMessage,
    ResponseOutputRefusal,
    ResponseOutputText,
    ResponseRefusalDeltaEvent,
    ResponseTextDeltaEvent,
)
from openai.types.responses.response_usage import ResponseUsage

from ..agent import Agent
from ..exceptions import (
    ModelBehaviorError,
    UserError,
    _mark_error_data_redacted,
    _prepare_data_redacted_error,
    _raise_data_redacted_error,
)
from ..items import ItemHelpers, ModelResponse, TResponseOutputItem, TResponseStreamEvent
from ..run_state import RunState
from .guardrails import input_guardrail_failure

if TYPE_CHECKING:
    from ..result import RunResultStreaming

_TextFilters = tuple[Callable[[str], str], ...]


def assistant_text_filters(agent: Agent[Any], state: RunState[Any] | None) -> _TextFilters:
    """Keep the starting agent's policy in force after handoffs and approval pauses."""
    root = state._starting_agent if state is not None else None
    agents = (agent, root) if isinstance(root, Agent) and root is not agent else (agent,)
    return tuple(
        plugin.filter_assistant_text
        for owner in agents
        if owner._plugins is not None
        for plugin in owner._plugins.plugins
        if plugin.filter_assistant_text is not None
    )


@contextmanager
def protect_model_errors(enabled: bool, stream: RunResultStreaming | None = None) -> Iterator[None]:
    """Keep provider objects and validation errors out of protected model failures."""
    try:
        yield
        return
    except asyncio.CancelledError as exc:
        if not enabled:
            raise
        # A stop during retry can otherwise retain the provider error as its context.
        _raise_data_redacted_error(_prepare_data_redacted_error(exc))
    except (
        APIResponseValidationError,
        ModelBehaviorError,
        AttributeError,
        LookupError,
        TypeError,
        ValueError,
        ArithmeticError,
    ) as failure:
        # An admission check can propagate the app's own exception before dispatch.
        if not enabled or failure is input_guardrail_failure():
            raise
    # Raise outside the handler. A conversion error may include the entire provider response.
    error = ModelBehaviorError("Model did not produce a valid final response.")
    _mark_error_data_redacted(error)
    if stream is not None:
        stream._record_run_loop_failure(error, "model")
    raise error


def _filter(text: str, filters: _TextFilters, *, refusal: bool = False) -> str:
    try:
        for transform in filters:
            text = transform(text)
            if not isinstance(text, str) or (refusal and not text):
                break
        else:
            return text
    except Exception:
        # A filter exception can quote its input. Do not expose it, even as context.
        pass
    error = UserError("Assistant text filter failed or returned an invalid result.")
    _mark_error_data_redacted(error)
    raise error


def filter_assistant_output(
    output: list[TResponseOutputItem], filters: _TextFilters
) -> list[TResponseOutputItem]:
    """Match the runner's text and refusal grouping, dropping original token metadata."""
    result: list[TResponseOutputItem] = []
    for item in output:
        if not isinstance(item, ResponseOutputMessage):
            result.append(item)
            continue
        content: list[ResponseOutputText | ResponseOutputRefusal] = []
        text = ItemHelpers.extract_text(item)
        refusal = ItemHelpers.extract_refusal(item)
        if text is not None:
            content.append(
                ResponseOutputText(type="output_text", text=_filter(text, filters), annotations=[])
            )
        if refusal:
            content.append(
                ResponseOutputRefusal(
                    type="refusal", refusal=_filter(refusal, filters, refusal=True)
                )
            )
        result.append(
            ResponseOutputMessage(
                id=item.id,
                role="assistant",
                type="message",
                status=item.status,
                phase=item.phase,
                content=content,
            )
        )
    return result


def filtered_events(response: Response, result: ModelResponse) -> Iterator[TResponseStreamEvent]:
    """Emit only fresh events. Raw deltas, snapshots and annotations can all repeat text."""
    output = result.output
    usage = result.usage
    # Validate the projection before yielding even the first delta. Compatible providers
    # can send objects in scalar fields and echo arbitrary text in tool configuration.
    completion = Response(
        id=result.response_id or "",
        created_at=response.created_at,
        model=response.model,
        object="response",
        status=response.status,
        output=output,
        parallel_tool_calls=response.parallel_tool_calls,
        tool_choice="none",
        tools=[],
        usage=ResponseUsage(
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            total_tokens=usage.total_tokens,
            input_tokens_details=usage.input_tokens_details,
            output_tokens_details=usage.output_tokens_details,
        )
        if response.usage is not None
        else None,
    )
    # The Model protocol permits a missing ID. Never invent a chainable ID for it.
    if result.response_id is None:
        completion = completion.model_copy(update={"id": None})
    sequence = 0
    for index, item in enumerate(output):
        if not isinstance(item, ResponseOutputMessage):
            continue
        for part_index, part in enumerate(item.content):
            if isinstance(part, ResponseOutputText):
                yield ResponseTextDeltaEvent(
                    type="response.output_text.delta",
                    item_id=item.id,
                    output_index=index,
                    content_index=part_index,
                    sequence_number=sequence,
                    delta=part.text,
                    logprobs=[],
                )
            else:
                yield ResponseRefusalDeltaEvent(
                    type="response.refusal.delta",
                    item_id=item.id,
                    output_index=index,
                    content_index=part_index,
                    sequence_number=sequence,
                    delta=part.refusal,
                )
            sequence += 1
    yield ResponseCompletedEvent(
        type="response.completed", sequence_number=sequence, response=completion
    )
