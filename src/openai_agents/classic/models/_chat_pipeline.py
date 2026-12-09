"""Shared Chat Completions request preparation and response grammar.

Provider adapters keep their wire types and conversion policies. This module owns the
common representation after those boundaries, including tracing and stream lifetime.
"""

from __future__ import annotations

import json
import time
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Sequence
from typing import Any, NamedTuple, TypeVar, cast

from openai import AsyncStream, Omit
from openai.types.chat import ChatCompletionChunk, ChatCompletionMessage, ChatCompletionMessageParam
from openai.types.chat.chat_completion_tool_param import ChatCompletionToolParam
from openai.types.chat.completion_create_params import ResponseFormat
from openai.types.completion_usage import CompletionUsage
from openai.types.responses import (
    Response,
    ResponseOutputItem,
    ResponseOutputMessage,
    ResponseOutputText,
)
from openai.types.responses.response_output_text import Logprob
from openai.types.responses.response_usage import OutputTokensDetails
from pydantic import BaseModel

from .. import _debug
from ..agent_output import AgentOutputSchemaBase
from ..exceptions import ModelBehaviorError
from ..handoffs import Handoff
from ..items import ModelResponse, TResponseStreamEvent
from ..logger import logger
from ..model_settings import ModelSettings
from ..tool import Tool
from ..tracing.span_data import GenerationSpanData
from ..tracing.spans import Span
from ..usage import Usage, _cache_write_tokens, _make_input_tokens_details
from ..util._json import _to_dump_compatible
from ._stream_cleanup import _StreamCleanup
from ._trace import populate_generation_span, record_generation_tools
from .chatcmpl_converter import Converter, _ChatToolChoice
from .chatcmpl_stream_handler import ChatCmplStreamHandler
from .fake_id import FAKE_RESPONSES_ID
from .interface import ModelTracing

_Message = TypeVar("_Message", bound=BaseModel)


def finish_chat_completion(
    *,
    message: _Message | None,
    finish_reason: str | None,
    normalize: Callable[[_Message], ChatCompletionMessage],
    apply_terminal: Callable[[_Message | None, str | None], _Message | None],
    usage: Usage,
    has_usage: bool,
    model: str,
    response_id: str | None,
    span: Span[GenerationSpanData],
    tracing: ModelTracing,
    logprobs: list[Logprob] | None,
    attach_logprobs: Callable[[list[ResponseOutputItem], list[Logprob]], None],
    strict_feature_validation: bool = False,
    raise_on_length_truncation: bool = False,
    request_id: str | None = None,
    raw_usage: dict[str, Any] | None = None,
    trace_before_terminal: bool = False,
    warn_missing_usage: bool = False,
) -> ModelResponse:
    if _debug.DONT_LOG_MODEL_DATA:
        logger.debug("Received model response")
    elif message is not None:
        logger.debug(
            "LLM resp:\n%s\n", json.dumps(message.model_dump(), indent=2, ensure_ascii=False)
        )
    else:
        logger.debug("LLM resp had no message. finish_reason: %s", finish_reason or "-")

    if warn_missing_usage:
        logger.warning("No usage information returned from Litellm")
    if trace_before_terminal and tracing.include_data():
        span.span_data.output = [message.model_dump()] if message is not None else []

    # Record request and token usage before terminal validation, so a truncated empty
    # completion still leaves the completed request accounted for on the span.
    span.span_data.usage = {
        "requests": usage.requests,
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
        "total_tokens": usage.total_tokens,
        "input_tokens_details": usage.input_tokens_details.model_dump(),
        "output_tokens_details": usage.output_tokens_details.model_dump(),
    }
    message = apply_terminal(message, finish_reason)
    if (
        raise_on_length_truncation
        and message is not None
        and finish_reason == "length"
        and not getattr(message, "content", None)
        and not getattr(message, "refusal", None)
        and not getattr(message, "tool_calls", None)
    ):
        # Budget exhaustion is a model behavior error, not a policy refusal.
        error = ModelBehaviorError(
            "Chat Completions response terminated with finish_reason='length' "
            "but produced no assistant text, tool call, or refusal."
        )
        if has_usage:
            error._terminal_usage = usage
        raise error

    if tracing.include_data() and not trace_before_terminal:
        span.span_data.output = [message.model_dump()] if message is not None else []
    provider_data = {"model": model}
    if message is not None and response_id is not None:
        provider_data["response_id"] = response_id
    items = (
        Converter.message_to_output_items(
            normalize(message),
            provider_data=provider_data,
            strict_feature_validation=strict_feature_validation,
        )
        if message is not None
        else []
    )
    if logprobs:
        attach_logprobs(items, logprobs)
    return ModelResponse(
        output=items, usage=usage, response_id=None, request_id=request_id, raw_usage=raw_usage
    )


def attach_logprobs_to_output(
    output_items: Sequence[ResponseOutputItem], logprobs: list[Logprob]
) -> None:
    for item in output_items:
        if isinstance(item, ResponseOutputMessage):
            for content in item.content:
                if isinstance(content, ResponseOutputText):
                    content.logprobs = logprobs
                    return


async def stream_chat_completion(
    response: Response,
    stream: AsyncIterator[ChatCompletionChunk],
    *,
    source: AsyncIterator[ChatCompletionChunk] | None = None,
    model: str,
    span: Span[GenerationSpanData],
    tracing: ModelTracing,
    strict_feature_validation: bool = False,
    preserve_raw_usage: bool = False,
    raise_on_length_truncation: bool = False,
    recognize_extended_content_filter: bool = False,
    require_finish_reason: bool = False,
) -> AsyncGenerator[TResponseStreamEvent, None]:
    # The source owns the resource even when buffering or normalization supplies a
    # different iterator to the grammar. Populate the span before yielding completion:
    # consumers may stop there without ever resuming this generator.
    async with _StreamCleanup(source if source is not None else stream) as cleanup:
        try:
            options: dict[str, bool] = {}
            if strict_feature_validation or raise_on_length_truncation:
                options.update(
                    strict_feature_validation=strict_feature_validation,
                    raise_on_length_truncation=raise_on_length_truncation,
                    recognize_extended_content_filter=recognize_extended_content_filter,
                    require_finish_reason=require_finish_reason,
                )
            if preserve_raw_usage:
                options["preserve_raw_usage"] = True
            async for event in ChatCmplStreamHandler.handle_stream(
                response, cast(AsyncStream[ChatCompletionChunk], stream), model=model, **options
            ):
                if event.type == "response.completed":
                    cleanup.terminal_event_seen = True
                    populate_generation_span(span, event.response, tracing)
                yield event
        except ModelBehaviorError:
            if raise_on_length_truncation:
                # Terminal failure retains the request and reported usage on the base
                # response. Other adapters preserve their existing failure accounting.
                populate_generation_span(span, response, tracing)
            raise


def order_tool_messages(
    messages: list[ChatCompletionMessageParam], *, any_llm: bool = False
) -> list[ChatCompletionMessageParam]:
    """Pair tool calls with their results for Anthropic and Vertex Gemini.

    Split multi-tool assistant messages while retaining signed thinking and text only
    on the first split. Repeating those blocks makes Anthropic reject the history.
    AnyLLM also replays a separate ``reasoning`` field and counts only valid calls
    when deciding which split retains shared content.
    """
    if not messages:
        return messages

    calls: dict[Any, tuple[int, ChatCompletionMessageParam]] = {}
    results: dict[Any, tuple[int, ChatCompletionMessageParam]] = {}
    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            continue
        payload = cast(dict[str, Any], message)
        if payload.get("role") == "assistant" and payload.get("tool_calls"):
            tool_calls = payload["tool_calls"]
            if not isinstance(tool_calls, list):
                continue
            valid_index = 0
            for split_index, call in enumerate(tool_calls):
                if not isinstance(call, dict) or not call.get("id"):
                    continue
                single = payload.copy()
                single["tool_calls"] = [call]
                if (valid_index if any_llm else split_index) > 0:
                    for field in ("content", "thinking_blocks", "reasoning_content"):
                        single.pop(field, None)
                    if any_llm:
                        single.pop("reasoning", None)
                call_id = str(call["id"]) if any_llm else call["id"]
                calls[call_id] = (index, cast(ChatCompletionMessageParam, single))
                valid_index += 1
        elif payload.get("role") == "tool" and payload.get("tool_call_id"):
            call_id = str(payload["tool_call_id"]) if any_llm else payload["tool_call_id"]
            results[call_id] = (index, message)

    paired_results = {results[call_id][0] for call_id in calls if call_id in results}
    ordered: list[ChatCompletionMessageParam] = []
    used: set[int] = set()
    for index, message in enumerate(messages):
        if index in used:
            continue
        if not isinstance(message, dict):
            ordered.append(message)
        elif message.get("role") == "assistant" and message.get("tool_calls"):
            tool_calls = message.get("tool_calls")
            if isinstance(tool_calls, list):
                for call in tool_calls:
                    if not isinstance(call, dict):
                        continue
                    call_id = call.get("id")
                    if any_llm and not isinstance(call_id, str):
                        continue
                    if not call_id or call_id not in calls:
                        continue
                    call_index, call_message = calls[call_id]
                    ordered.append(call_message)
                    used.add(call_index)
                    if call_id in results:
                        result_index, result_message = results[call_id]
                        ordered.append(result_message)
                        used.add(result_index)
        elif message.get("role") != "tool" or index not in paired_results:
            # Unmatched results keep their original position; paired results appear
            # only next to their call, even if the original result preceded the call.
            ordered.append(message)
        used.add(index)
    return ordered


class ChatCompletionRequest(NamedTuple):
    """The provider-independent portion of a materialized Chat Completions request."""

    messages: list[ChatCompletionMessageParam]
    tools: list[ChatCompletionToolParam]
    tool_choice: _ChatToolChoice
    response_format: ResponseFormat | Omit

    @classmethod
    def prepare(
        cls,
        messages: list[ChatCompletionMessageParam],
        system_instructions: str | None,
        settings: ModelSettings,
        tools: list[Tool],
        handoffs: list[Handoff],
        output_schema: AgentOutputSchemaBase | None,
        span: Span[GenerationSpanData],
        tracing: ModelTracing,
    ) -> ChatCompletionRequest:
        if system_instructions:
            messages.insert(0, {"content": system_instructions, "role": "system"})
        messages = _to_dump_compatible(messages)
        if tracing.include_data():
            span.span_data.input = messages
        choice = Converter.convert_tool_choice(settings.tool_choice)
        response_format = Converter.convert_response_format(output_schema)
        converted_tools = [Converter.tool_to_openai(tool) for tool in tools] if tools else []
        for handoff in handoffs:
            converted_tools.append(Converter.convert_handoff_tool(handoff))
        converted_tools = _to_dump_compatible(converted_tools)
        record_generation_tools(span, tracing, converted_tools)
        return cls(messages, converted_tools, choice, response_format)

    def stream_response(
        self, model: str, settings: ModelSettings, parallel_tool_calls: bool | Omit | None
    ) -> Response:
        return Response(
            id=FAKE_RESPONSES_ID,
            created_at=time.time(),
            model=model,
            object="response",
            output=[],
            tool_choice=Converter.convert_tool_choice_for_response(self.tool_choice),
            top_p=settings.top_p,
            temperature=settings.temperature,
            tools=[],
            parallel_tool_calls=parallel_tool_calls or False,
            reasoning=settings.reasoning,
        )


def usage_from_chat_completion(usage: CompletionUsage | None) -> Usage:
    """Normalize the shared Chat Completions usage grammar once at the boundary."""
    if usage is None:
        # A completed request counts even when the provider omits token usage.
        return Usage(requests=1)
    return Usage(
        requests=1,
        input_tokens=usage.prompt_tokens or 0,
        output_tokens=usage.completion_tokens or 0,
        total_tokens=usage.total_tokens or 0,
        input_tokens_details=_make_input_tokens_details(
            cached_tokens=getattr(usage.prompt_tokens_details, "cached_tokens", 0) or 0,
            cache_write_tokens=_cache_write_tokens(usage.prompt_tokens_details),
        ),
        output_tokens_details=OutputTokensDetails(
            reasoning_tokens=getattr(usage.completion_tokens_details, "reasoning_tokens", 0) or 0
        ),
    )
