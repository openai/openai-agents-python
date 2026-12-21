"""Opt-in protection for one client-managed Responses turn at a time.

Use RunConfig(plugins=[protect(literal)], trace_include_sensitive_data=False).
The host owns the model and its lifetime. Only one complete text or refusal message or a separate turn of ordinary function calls is supported. The terminal message is authoritative. A successful stream emits at most one sanitized delta, then a synthetic completion without provider metadata. Refusals stay refusals, not successful answers.

Treat turns as separate messages. This does not scrub inputs, tools, logs or provider state. Trust the adapter to honor ModelTracing.DISABLED. Do not use server-managed continuations, hosted tools, handoffs, structured output or provider-specific retries.
"""

from __future__ import annotations

import asyncio
import inspect
import re
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any

from openai.types import responses as resp
from openai.types.responses.response_usage import InputTokensDetails, OutputTokensDetails

import agents
from agents.items import TResponseOutputItem, TResponseStreamEvent
from agents.models.fake_id import FAKE_RESPONSES_ID
from agents.plugins import ModelAttempt, check_cancelled, read_response_usage, set_response_usage
from agents.usage import RequestUsage

from . import MASK

# Never forward provider events, including content snapshots, annotations and logprobs.
_DISCARD = {
    "response.created",
    "response.in_progress",
    "response.output_item.added",
    "response.output_item.done",
    "response.content_part.added",
    "response.content_part.done",
    "response.output_text.delta",
    "response.output_text.done",
    "response.refusal.delta",
    "response.refusal.done",
    "response.function_call_arguments.delta",
    "response.function_call_arguments.done",
}
_CALL_FIELDS = {"type", "id", "call_id", "name", "arguments", "namespace", "status"}


def _counts(source: agents.Usage | RequestUsage) -> dict[str, Any]:
    # Only these numeric fields cross the boundary, even on individual request entries.
    return {
        "input_tokens": source.input_tokens,
        "output_tokens": source.output_tokens,
        "total_tokens": source.total_tokens,
        "input_tokens_details": InputTokensDetails.model_validate(
            {
                "cached_tokens": getattr(source.input_tokens_details, "cached_tokens", 0) or 0,
                "cache_write_tokens": getattr(source.input_tokens_details, "cache_write_tokens", 0)
                or 0,
            }
        ),
        "output_tokens_details": OutputTokensDetails(
            reasoning_tokens=getattr(source.output_tokens_details, "reasoning_tokens", 0) or 0
        ),
    }


@dataclass
class _Attempt:
    """A later error report replaces the same attempt's completion, not a second bill."""

    publish: Callable[[agents.Usage], None] | None
    usage: agents.Usage | None = None

    def report(self, source: agents.Usage | None) -> None:
        if source is not None:
            try:
                self.usage = agents.Usage(
                    requests=source.requests,
                    request_usage_entries=[
                        RequestUsage(**_counts(e)) for e in source.request_usage_entries
                    ],
                    **_counts(source),
                )
            except (TypeError, ValueError, AttributeError):
                # Invalid wire diagnostics must not mask a private provider error.
                return
            if self.publish is not None:
                self.publish(self.usage)


async def _terminal(
    stream: AsyncIterator[TResponseStreamEvent], attempt: _Attempt
) -> resp.Response:
    response = None
    try:
        async for event in stream:
            if response is not None:
                raise ValueError
            if isinstance(
                event,
                (
                    resp.ResponseCompletedEvent,
                    resp.ResponseIncompleteEvent,
                    resp.ResponseFailedEvent,
                ),
            ):
                attempt.report(read_response_usage(event.response))
                if not isinstance(event, resp.ResponseCompletedEvent):
                    raise ValueError
                response = event.response
            elif event.type not in _DISCARD:
                raise ValueError
            # A pull can report usage as it acknowledges cancellation. Keep the
            # counters, but never publish or pull again after the stop.
            check_cancelled()
    except agents.ModelBehaviorError as error:
        # The adapter may raise instead of yielding a failed event. Close can also fail.
        attempt.report(error.terminal_usage)
        raise
    finally:
        close = getattr(stream, "aclose", None)
        if not callable(close):
            close = getattr(stream, "close", None)
        if callable(close):
            closed = close()
            if inspect.isawaitable(closed):
                await closed
    check_cancelled()
    if response is None or response.status != "completed":
        raise ValueError
    if response.error or response.incomplete_details:
        raise ValueError
    return response


class ProtectedModel(agents.Model):
    """Replace exact matches left to right, longest first at each position."""

    def __init__(self, attempt: ModelAttempt, *literals: str):
        if not literals or any(not s or MASK in s for s in literals):
            raise ValueError("Use nonempty literals without the mask character")
        self._source = attempt.model
        self._report_stream_usage = attempt.report_stream_usage
        self._pattern = re.compile(
            "|".join(map(re.escape, sorted(literals, key=len, reverse=True)))
        )

    def get_default_model_settings(self) -> agents.ModelSettings | None:
        return self._source.get_default_model_settings()

    def _output(self, items: list[TResponseOutputItem]) -> list[TResponseOutputItem]:
        if not items:
            raise ValueError
        message = items[0]
        if not isinstance(message, resp.ResponseOutputMessage):
            # Never rewrite a call, its identity or the arguments the user approves.
            calls: list[TResponseOutputItem] = []
            for call in items:
                if not isinstance(call, resp.ResponseFunctionToolCall):
                    raise ValueError
                if call.status not in (None, "completed"):
                    raise ValueError
                fields = call.model_dump(exclude_none=True)
                if fields.keys() - _CALL_FIELDS:
                    raise ValueError
                if any(self._pattern.search(value) for value in fields.values()):
                    raise ValueError
                calls.append(resp.ResponseFunctionToolCall.model_validate(fields))
            return calls
        parts = message.content
        if len(items) != 1 or message.status != "completed" or not parts:
            raise ValueError
        if message.role != "assistant" or message.phase not in (None, "final_answer"):
            raise ValueError
        clean: resp.ResponseOutputText | resp.ResponseOutputRefusal
        if all(isinstance(p, resp.ResponseOutputText) for p in parts):
            text = agents.ItemHelpers.extract_text(message)
            if not text:
                raise ValueError
            clean = resp.ResponseOutputText(
                type="output_text", text=self._pattern.sub(MASK, text), annotations=[]
            )
        elif all(isinstance(p, resp.ResponseOutputRefusal) for p in parts):
            refusal = agents.ItemHelpers.extract_refusal(message)
            if not refusal:
                raise ValueError
            clean = resp.ResponseOutputRefusal(
                type="refusal", refusal=self._pattern.sub(MASK, refusal)
            )
        else:
            raise ValueError
        return [
            resp.ResponseOutputMessage(
                id=FAKE_RESPONSES_ID,
                type="message",
                status="completed",
                role="assistant",
                content=[clean],
            )
        ]

    async def _read(
        self,
        streamed,
        attempt: _Attempt,
        system_instructions,
        input,
        model_settings,
        tools,
        output_schema,
        handoffs,
        tracing,
        **state,
    ) -> tuple[agents.ModelResponse, bool] | None:
        if tracing.include_data():
            raise agents.UserError("Set trace_include_sensitive_data=False for protected replies")
        if (
            output_schema
            or handoffs
            or any(v is not None for v in state.values())
            or any(not isinstance(tool, agents.FunctionTool) for tool in tools)
        ):
            raise agents.UserError("Protected replies require plain text and local function tools")
        try:
            args: tuple[Any, ...] = (
                system_instructions,
                input,
                model_settings,
                tools,
                None,
                [],
                agents.ModelTracing.DISABLED,
            )
            reply: resp.Response | agents.ModelResponse
            if streamed:
                reply = await _terminal(self._source.stream_response(*args, **state), attempt)
            else:
                reply = await self._source.get_response(*args, **state)
                attempt.report(reply.usage)
            clean = agents.ModelResponse(
                output=self._output(reply.output),
                usage=attempt.usage or agents.Usage(),
                response_id=None,
            )
            return clean, reply.usage is not None
        except agents.ModelBehaviorError as error:
            if attempt.usage is None:
                attempt.report(error.terminal_usage)
            return None
        except Exception:
            # Leave the provider's exception context and private frame behind.
            return None

    async def _safe(
        self, streamed: bool, *args: Any, **kwargs: Any
    ) -> tuple[agents.ModelResponse, bool]:
        attempt = _Attempt(self._report_stream_usage)
        try:
            result = await self._read(streamed, attempt, *args, **kwargs)
        except asyncio.CancelledError:
            # Do not chain a provider traceback, even through a subsequent input veto.
            pass
        else:
            check_cancelled()
            if result is not None:
                return result
            raise agents.ModelBehaviorError(
                "Protected model failed or returned unsupported output",
                terminal_usage=attempt.usage,
            )
        raise asyncio.CancelledError

    async def get_response(self, *args: Any, **kwargs: Any) -> agents.ModelResponse:
        reply, _ = await self._safe(False, *args, **kwargs)
        return reply

    async def stream_response(
        self, *args: Any, **kwargs: Any
    ) -> AsyncIterator[TResponseStreamEvent]:
        reply, reported = await self._safe(True, *args, **kwargs)
        response = resp.Response(
            id=FAKE_RESPONSES_ID,
            model="protected",
            created_at=0,
            object="response",
            status="completed",
            output=reply.output,
            tools=[],
            parallel_tool_calls=False,
            tool_choice="none",
        )
        set_response_usage(response, reply.usage, reported=reported)
        item = response.output[0]
        if isinstance(item, resp.ResponseOutputMessage):
            part = item.content[0]
            location: dict[str, Any] = {
                "item_id": item.id,
                "content_index": 0,
                "output_index": 0,
                "sequence_number": 0,
            }
            if isinstance(part, resp.ResponseOutputText):
                yield resp.ResponseTextDeltaEvent(
                    type="response.output_text.delta", delta=part.text, logprobs=[], **location
                )
            else:
                yield resp.ResponseRefusalDeltaEvent(
                    type="response.refusal.delta", delta=part.refusal, **location
                )
        yield resp.ResponseCompletedEvent(
            type="response.completed",
            response=response,
            sequence_number=int(isinstance(item, resp.ResponseOutputMessage)),
        )
