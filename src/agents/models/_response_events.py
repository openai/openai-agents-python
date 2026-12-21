"""Synthesize Responses stream events from a completed, normalized answer."""

from __future__ import annotations

import copy
from typing import Any, cast

from openai.types.responses import (
    Response,
    ResponseApplyPatchToolCall,
    ResponseCompletedEvent,
    ResponseContentPartAddedEvent,
    ResponseContentPartDoneEvent,
    ResponseCreatedEvent,
    ResponseFunctionCallArgumentsDeltaEvent,
    ResponseFunctionCallArgumentsDoneEvent,
    ResponseFunctionToolCall,
    ResponseInProgressEvent,
    ResponseOutputItemAddedEvent,
    ResponseOutputItemDoneEvent,
    ResponseOutputMessage,
    ResponseOutputRefusal,
    ResponseOutputText,
    ResponseOutputTextAnnotationAddedEvent,
    ResponseReasoningSummaryPartAddedEvent,
    ResponseReasoningSummaryPartDoneEvent,
    ResponseReasoningSummaryTextDeltaEvent,
    ResponseReasoningSummaryTextDoneEvent,
    ResponseReasoningTextDeltaEvent,
    ResponseReasoningTextDoneEvent,
    ResponseRefusalDeltaEvent,
    ResponseRefusalDoneEvent,
    ResponseTextDeltaEvent,
    ResponseTextDoneEvent,
    ResponseUsage,
)
from openai.types.responses.response_reasoning_item import ResponseReasoningItem
from openai.types.responses.response_reasoning_summary_part_added_event import (
    Part as AddedEventPart,
)
from openai.types.responses.response_reasoning_summary_part_done_event import Part as DoneEventPart
from openai.types.responses.response_text_delta_event import (
    Logprob as ResponseTextDeltaLogprob,
    LogprobTopLogprob as ResponseTextDeltaTopLogprob,
)
from openai.types.responses.response_text_done_event import (
    Logprob as ResponseTextDoneLogprob,
    LogprobTopLogprob as ResponseTextDoneTopLogprob,
)
from openai.types.responses.response_usage import OutputTokensDetails

from ..items import TResponseOutputItem, TResponseStreamEvent
from ..usage import (
    RequestUsage,
    Usage,
    _attach_normalized_usage,
    _attach_raw_usage_snapshot,
    _copy_input_tokens_details,
)


def events_for_response(
    output: list[TResponseOutputItem],
    usage: Usage,
    *,
    response_id: str | None,
    request_id: str | None,
    model: str,
    raw_usage: dict[str, Any] | None = None,
) -> list[TResponseStreamEvent]:
    """Emit the full event sequence in part order, starting with response.created."""
    response = _completed_response(output, usage, response_id, request_id, model)
    in_progress_response = response.model_copy(
        update={"output": [], "status": "in_progress", "usage": None}
    )
    if raw_usage is not None:
        _attach_raw_usage_snapshot(response, raw_usage)
    events: list[TResponseStreamEvent] = []
    sequence_number = 0

    events.append(
        cast(
            TResponseStreamEvent,
            ResponseCreatedEvent(
                type="response.created",
                response=copy.deepcopy(in_progress_response),
                sequence_number=sequence_number,
            ),
        )
    )
    sequence_number += 1
    events.append(
        cast(
            TResponseStreamEvent,
            ResponseInProgressEvent(
                type="response.in_progress",
                response=copy.deepcopy(in_progress_response),
                sequence_number=sequence_number,
            ),
        )
    )
    sequence_number += 1

    for output_index, output_item in enumerate(output):
        events.append(
            cast(
                TResponseStreamEvent,
                ResponseOutputItemAddedEvent(
                    type="response.output_item.added",
                    item=copy.deepcopy(_in_progress_output_item(output_item)),
                    output_index=output_index,
                    sequence_number=sequence_number,
                ),
            )
        )
        sequence_number += 1

        if isinstance(output_item, ResponseReasoningItem):
            for summary_index, summary in enumerate(output_item.summary or []):
                events.extend(
                    [
                        cast(
                            TResponseStreamEvent,
                            ResponseReasoningSummaryPartAddedEvent(
                                type="response.reasoning_summary_part.added",
                                item_id=output_item.id,
                                output_index=output_index,
                                summary_index=summary_index,
                                part=AddedEventPart(text="", type=summary.type),
                                sequence_number=sequence_number,
                            ),
                        ),
                        cast(
                            TResponseStreamEvent,
                            ResponseReasoningSummaryTextDeltaEvent(
                                type="response.reasoning_summary_text.delta",
                                item_id=output_item.id,
                                output_index=output_index,
                                summary_index=summary_index,
                                delta=summary.text,
                                sequence_number=sequence_number + 1,
                            ),
                        ),
                        cast(
                            TResponseStreamEvent,
                            ResponseReasoningSummaryTextDoneEvent(
                                type="response.reasoning_summary_text.done",
                                item_id=output_item.id,
                                output_index=output_index,
                                summary_index=summary_index,
                                text=summary.text,
                                sequence_number=sequence_number + 2,
                            ),
                        ),
                        cast(
                            TResponseStreamEvent,
                            ResponseReasoningSummaryPartDoneEvent(
                                type="response.reasoning_summary_part.done",
                                item_id=output_item.id,
                                output_index=output_index,
                                summary_index=summary_index,
                                part=DoneEventPart(text=summary.text, type=summary.type),
                                sequence_number=sequence_number + 3,
                            ),
                        ),
                    ]
                )
                sequence_number += 4
            for content_index, content in enumerate(output_item.content or []):
                events.extend(
                    [
                        cast(
                            TResponseStreamEvent,
                            ResponseReasoningTextDeltaEvent(
                                type="response.reasoning_text.delta",
                                item_id=output_item.id,
                                output_index=output_index,
                                content_index=content_index,
                                delta=content.text,
                                sequence_number=sequence_number,
                            ),
                        ),
                        cast(
                            TResponseStreamEvent,
                            ResponseReasoningTextDoneEvent(
                                type="response.reasoning_text.done",
                                item_id=output_item.id,
                                output_index=output_index,
                                content_index=content_index,
                                text=content.text,
                                sequence_number=sequence_number + 1,
                            ),
                        ),
                    ]
                )
                sequence_number += 2
        elif isinstance(output_item, ResponseFunctionToolCall):
            item_id = output_item.call_id if output_item.id is None else output_item.id
            events.extend(
                [
                    cast(
                        TResponseStreamEvent,
                        ResponseFunctionCallArgumentsDeltaEvent(
                            type="response.function_call_arguments.delta",
                            item_id=item_id,
                            output_index=output_index,
                            delta=output_item.arguments,
                            sequence_number=sequence_number,
                        ),
                    ),
                    cast(
                        TResponseStreamEvent,
                        # Older openai models require name; newer ones retain it as an extra.
                        ResponseFunctionCallArgumentsDoneEvent.model_validate(
                            {
                                "type": "response.function_call_arguments.done",
                                "item_id": item_id,
                                "output_index": output_index,
                                "arguments": output_item.arguments,
                                "name": output_item.name,
                                "sequence_number": sequence_number + 1,
                            }
                        ),
                    ),
                ]
            )
            sequence_number += 2
        elif isinstance(output_item, ResponseOutputMessage):
            for content_index, content_part in enumerate(output_item.content or []):
                if isinstance(content_part, ResponseOutputText):
                    delta_logprobs = [
                        ResponseTextDeltaLogprob(
                            token=logprob.token,
                            logprob=logprob.logprob,
                            top_logprobs=[
                                ResponseTextDeltaTopLogprob(
                                    token=top_logprob.token,
                                    logprob=top_logprob.logprob,
                                )
                                for top_logprob in logprob.top_logprobs
                            ],
                        )
                        for logprob in content_part.logprobs or []
                    ]
                    done_logprobs = [
                        ResponseTextDoneLogprob(
                            token=logprob.token,
                            logprob=logprob.logprob,
                            top_logprobs=[
                                ResponseTextDoneTopLogprob(
                                    token=top_logprob.token,
                                    logprob=top_logprob.logprob,
                                )
                                for top_logprob in logprob.top_logprobs
                            ],
                        )
                        for logprob in content_part.logprobs or []
                    ]
                    events.extend(
                        [
                            cast(
                                TResponseStreamEvent,
                                ResponseContentPartAddedEvent(
                                    type="response.content_part.added",
                                    item_id=output_item.id,
                                    output_index=output_index,
                                    content_index=content_index,
                                    part=content_part.model_copy(
                                        deep=True,
                                        update={"annotations": [], "logprobs": [], "text": ""},
                                    ),
                                    sequence_number=sequence_number,
                                ),
                            ),
                            cast(
                                TResponseStreamEvent,
                                ResponseTextDeltaEvent(
                                    type="response.output_text.delta",
                                    item_id=output_item.id,
                                    output_index=output_index,
                                    content_index=content_index,
                                    delta=content_part.text,
                                    logprobs=delta_logprobs,
                                    sequence_number=sequence_number + 1,
                                ),
                            ),
                        ]
                    )
                    sequence_number += 2
                    for annotation_index, annotation in enumerate(content_part.annotations or []):
                        events.append(
                            cast(
                                TResponseStreamEvent,
                                ResponseOutputTextAnnotationAddedEvent.model_validate(
                                    {
                                        "type": "response.output_text.annotation.added",
                                        "item_id": output_item.id,
                                        "output_index": output_index,
                                        "content_index": content_index,
                                        "annotation_index": annotation_index,
                                        "annotation": annotation.model_dump(),
                                        "sequence_number": sequence_number,
                                    }
                                ),
                            )
                        )
                        sequence_number += 1
                    events.extend(
                        [
                            cast(
                                TResponseStreamEvent,
                                ResponseTextDoneEvent(
                                    type="response.output_text.done",
                                    item_id=output_item.id,
                                    output_index=output_index,
                                    content_index=content_index,
                                    text=content_part.text,
                                    logprobs=done_logprobs,
                                    sequence_number=sequence_number,
                                ),
                            ),
                            cast(
                                TResponseStreamEvent,
                                ResponseContentPartDoneEvent(
                                    type="response.content_part.done",
                                    item_id=output_item.id,
                                    output_index=output_index,
                                    content_index=content_index,
                                    part=copy.deepcopy(content_part),
                                    sequence_number=sequence_number + 1,
                                ),
                            ),
                        ]
                    )
                    sequence_number += 2
                elif isinstance(content_part, ResponseOutputRefusal):
                    events.extend(
                        [
                            cast(
                                TResponseStreamEvent,
                                ResponseContentPartAddedEvent(
                                    type="response.content_part.added",
                                    item_id=output_item.id,
                                    output_index=output_index,
                                    content_index=content_index,
                                    part=content_part.model_copy(
                                        deep=True,
                                        update={"refusal": ""},
                                    ),
                                    sequence_number=sequence_number,
                                ),
                            ),
                            cast(
                                TResponseStreamEvent,
                                ResponseRefusalDeltaEvent(
                                    type="response.refusal.delta",
                                    item_id=output_item.id,
                                    output_index=output_index,
                                    content_index=content_index,
                                    delta=content_part.refusal,
                                    sequence_number=sequence_number + 1,
                                ),
                            ),
                            cast(
                                TResponseStreamEvent,
                                ResponseRefusalDoneEvent(
                                    type="response.refusal.done",
                                    item_id=output_item.id,
                                    output_index=output_index,
                                    content_index=content_index,
                                    refusal=content_part.refusal,
                                    sequence_number=sequence_number + 2,
                                ),
                            ),
                            cast(
                                TResponseStreamEvent,
                                ResponseContentPartDoneEvent(
                                    type="response.content_part.done",
                                    item_id=output_item.id,
                                    output_index=output_index,
                                    content_index=content_index,
                                    part=copy.deepcopy(content_part),
                                    sequence_number=sequence_number + 3,
                                ),
                            ),
                        ]
                    )
                    sequence_number += 4

        events.append(
            cast(
                TResponseStreamEvent,
                ResponseOutputItemDoneEvent(
                    type="response.output_item.done",
                    item=copy.deepcopy(output_item),
                    output_index=output_index,
                    sequence_number=sequence_number,
                ),
            )
        )
        sequence_number += 1

    events.append(
        cast(
            TResponseStreamEvent,
            ResponseCompletedEvent(
                type="response.completed",
                response=response,
                sequence_number=sequence_number,
            ),
        )
    )
    return events


def _in_progress_output_item(output_item: TResponseOutputItem) -> TResponseOutputItem:
    if isinstance(output_item, ResponseApplyPatchToolCall):
        return output_item.model_copy(update={"status": "in_progress"})
    if isinstance(output_item, ResponseOutputMessage):
        return output_item.model_copy(update={"content": [], "status": "in_progress"})
    if isinstance(output_item, ResponseReasoningItem):
        return output_item.model_copy(
            update={
                "content": [] if output_item.content is not None else None,
                "encrypted_content": None,
                "status": "in_progress",
                "summary": [],
            }
        )
    if isinstance(output_item, ResponseFunctionToolCall):
        return output_item.model_copy(update={"arguments": "", "status": "in_progress"})
    return output_item


def _completed_response(
    output: list[TResponseOutputItem],
    usage: Usage,
    response_id: str | None,
    request_id: str | None,
    model: str,
) -> Response:
    response_usage = _response_usage_for_usage(usage)
    _attach_normalized_usage(response_usage, usage)
    object.__setattr__(response_usage, "_agents_sdk_request_count", usage.requests)
    if usage.request_usage_entries:
        object.__setattr__(
            response_usage,
            "_agents_sdk_request_usages",
            [_response_usage_for_usage(entry) for entry in usage.request_usage_entries],
        )
    response = Response(
        id=response_id if response_id is not None else "",
        created_at=0,
        model=model,
        object="response",
        output=output,
        tool_choice="none",
        tools=[],
        top_p=None,
        parallel_tool_calls=False,
        status="completed",
        usage=response_usage,
    )
    if response_id is None:
        # The normalized Model boundary permits an absent response ID, although Response does not.
        object.__setattr__(response, "id", None)
    if request_id is not None:
        response._request_id = request_id
    return response


def _response_usage_for_usage(usage: Usage | RequestUsage) -> ResponseUsage:
    return ResponseUsage(
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        total_tokens=usage.total_tokens,
        input_tokens_details=_copy_input_tokens_details(usage.input_tokens_details),
        output_tokens_details=OutputTokensDetails(
            reasoning_tokens=getattr(usage.output_tokens_details, "reasoning_tokens", 0)
        ),
    )
