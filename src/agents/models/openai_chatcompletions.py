from __future__ import annotations

import asyncio
import inspect
import json
import sys
import time
from collections.abc import AsyncIterator, Mapping
from contextlib import ExitStack
from typing import TYPE_CHECKING, Any, Literal, cast, overload

from openai import AsyncOpenAI, AsyncStream, Omit, omit
from openai.types import ChatModel
from openai.types.chat import ChatCompletion, ChatCompletionChunk, ChatCompletionMessage
from openai.types.chat.chat_completion import Choice
from openai.types.responses import (
    Response,
    ResponseOutputItem,
    ResponseOutputMessage,
    ResponseOutputText,
)
from openai.types.responses.response_output_text import Logprob
from openai.types.responses.response_prompt_param import ResponsePromptParam

from .. import _debug
from ..agent_output import AgentOutputSchemaBase
from ..exceptions import ModelBehaviorError, UserError
from ..handoffs import Handoff
from ..items import ModelResponse, TResponseInputItem, TResponseStreamEvent, _response_is_incomplete
from ..logger import log_model_action_debug, logger
from ..retry import ModelRetryAdvice, ModelRetryAdviceRequest
from ..tool import Tool
from ..tracing import generation_span
from ..tracing.span_data import GenerationSpanData
from ..tracing.spans import Span
from ..usage import (
    Usage,
    _raw_usage_snapshot,
)
from ..util._asyncio_tasks import _RequestContext
from ..util._error_tracing import model_span_errors
from ..util._json import _to_dump_compatible
from ._openai_retry import get_openai_retry_advice
from ._retry_runtime import should_disable_provider_managed_retries
from ._run_context import (
    _stream_close_follows_rejection,
    check_model_send,
    get_model_response_check,
    model_response_checks,
    model_stream_span,
)
from ._trace import model_config_for_trace, populate_generation_span, record_generation_tools
from .chatcmpl_converter import Converter
from .chatcmpl_helpers import HEADERS, HEADERS_OVERRIDE, ChatCmplHelpers
from .chatcmpl_stream_handler import ChatCmplStreamHandler
from .default_models import _omit_model_defaults
from .fake_id import FAKE_RESPONSES_ID
from .interface import Model, ModelTracing
from .reasoning_content_replay import ShouldReplayReasoningContent

if TYPE_CHECKING:
    from ..model_settings import ModelSettings


class OpenAIChatCompletionsModel(Model):
    """Adapt the Chat Completions API for the Agents SDK.

    Set ``recognize_extended_content_filter=True`` on this model to treat ``content_filter`` and
    ``content_filter:<reason>`` as refusals when a provider returns no text, refusal, or tool
    calls. This includes a missing message or delta and applies to non-streaming, streaming, and
    buffered streaming. Known block codes such as ``OTHER`` appear in the refusal. Other suffixes
    are omitted.

    By default, the adapter only synthesizes a refusal for bare ``content_filter`` when the
    message is present but empty or the stream produces no text, refusal, or tool calls. A missing
    non-streaming message keeps its empty output.
    """

    _OFFICIAL_OPENAI_SUPPORTED_INPUT_CONTENT_TYPES = frozenset(
        {"input_text", "input_image", "input_audio", "input_file"}
    )

    def __init__(
        self,
        model: str | ChatModel,
        openai_client: AsyncOpenAI,
        should_replay_reasoning_content: ShouldReplayReasoningContent | None = None,
        strict_feature_validation: bool = False,
        buffer_streamed_tool_calls: bool = False,
        recognize_extended_content_filter: bool = False,
    ) -> None:
        self.model = model
        self._client = openai_client
        self.should_replay_reasoning_content = should_replay_reasoning_content
        self._strict_feature_validation = strict_feature_validation
        self._buffer_streamed_tool_calls = buffer_streamed_tool_calls
        self._recognize_extended_content_filter = recognize_extended_content_filter
        self._has_warned_unsupported_prompt = False
        self._has_warned_unsupported_conversation_state = False
        self._has_warned_unsupported_reasoning_settings = False

    def _non_null_or_omit(self, value: Any) -> Any:
        return value if value is not None else omit

    @staticmethod
    def _forced_function_name(settings: ModelSettings) -> str | None:
        # Overrides can change the selector or stop the output early.
        for overrides in (settings.extra_args, settings.extra_body):
            if isinstance(overrides, Mapping) and not {"tool_choice", "tools", "stop"}.isdisjoint(
                overrides
            ):
                return None
        choice = Converter.convert_tool_choice(settings.tool_choice)
        return choice["function"]["name"] if isinstance(choice, dict) else None

    def _supports_default_prompt_cache_key(self) -> bool:
        return ChatCmplHelpers.is_openai(self._get_client())

    def _tools_require_non_reasoning_mode(self, has_tools: bool) -> bool:
        return has_tools and self.model in {"gpt-6-sol", "gpt-6-luna"}

    def _get_request_settings(
        self,
        settings: ModelSettings,
        *,
        prompt: ResponsePromptParam | None,
        has_tools: bool,
        implicit_fields: set[str],
    ) -> ModelSettings:
        extra_args = settings.extra_args or {}
        return _omit_model_defaults(
            settings,
            implicit_fields,
            reasoning=self._tools_require_non_reasoning_mode(has_tools)
            or "reasoning_effort" in extra_args,
            verbosity="verbosity" in extra_args,
        )

    def _handle_unsupported_prompt(self, prompt: ResponsePromptParam | None) -> None:
        if prompt is None:
            return

        message = (
            "Reusable prompts are only supported by the Responses API. "
            "OpenAIChatCompletionsModel does not support `prompt`; use a Responses model "
            "instead."
        )
        if self._strict_feature_validation:
            raise UserError(message)

        if not self._has_warned_unsupported_prompt:
            logger.warning(
                "%s Ignoring `prompt`; enable strict feature validation to raise an error instead.",
                message,
            )
            self._has_warned_unsupported_prompt = True

    def _handle_unsupported_reasoning_settings(self, model_settings: ModelSettings) -> None:
        reasoning = model_settings.reasoning
        if reasoning is None:
            return

        unsupported = [
            name for name in ("mode", "context") if getattr(reasoning, name, None) is not None
        ]
        if not unsupported:
            return

        unsupported_params = ", ".join(f"reasoning.{name}" for name in unsupported)
        message = (
            f"OpenAIChatCompletionsModel does not support {unsupported_params}. "
            "These reasoning settings require the Responses API; Chat Completions only "
            "uses reasoning.effort."
        )
        if self._strict_feature_validation:
            raise UserError(message)

        if not self._has_warned_unsupported_reasoning_settings:
            logger.warning(
                "%s Ignoring unsupported reasoning settings; enable strict feature validation "
                "to raise an error instead.",
                message,
            )
            self._has_warned_unsupported_reasoning_settings = True

    def get_retry_advice(self, request: ModelRetryAdviceRequest) -> ModelRetryAdvice | None:
        return get_openai_retry_advice(request)

    async def _maybe_aclose_async_iterator(self, iterator: Any) -> None:
        aclose = getattr(iterator, "aclose", None)
        if callable(aclose):
            await aclose()
            return

        close = getattr(iterator, "close", None)
        if callable(close):
            close_result = close()
            if inspect.isawaitable(close_result):
                await close_result

    def _schedule_async_iterator_close(self, iterator: Any) -> None:
        self._detach_stream_close(
            asyncio.ensure_future(self._maybe_aclose_async_iterator(iterator))
        )

    async def _close_stream_allowing_background_completion(self, iterator: Any) -> None:
        """Close the provider stream, letting an in-flight close finish in the background.

        Cancellation can arrive while `aclose()` is already awaiting the provider. Shielding the
        close and detaching that exact task keeps it running instead of abandoning it half-done,
        and avoids starting a second close: re-closing a provider stream is not guaranteed to be
        safe or idempotent.
        """
        close_task = asyncio.ensure_future(self._maybe_aclose_async_iterator(iterator))
        try:
            await asyncio.shield(close_task)
        except asyncio.CancelledError:
            self._detach_stream_close(close_task)
            # The detached task owns the stream. Do not retain either in the cancellation traceback.
            del iterator, close_task
            raise

    def _detach_stream_close(self, close_task: asyncio.Future[None]) -> None:
        if close_task.done():
            self._consume_background_cleanup_task_result(close_task)
            return
        close_task.add_done_callback(self._consume_background_cleanup_task_result)

    @staticmethod
    def _consume_background_cleanup_task_result(task: asyncio.Future[Any]) -> None:
        try:
            task.result()
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            log_model_action_debug(
                logger, "Background stream cleanup failed after cancellation", exc
            )

    def _validate_official_openai_input_content_types(
        self, request_input: str | list[TResponseInputItem]
    ) -> None:
        if not ChatCmplHelpers.is_openai(self._client) or isinstance(request_input, str):
            return

        for item in request_input:
            message = Converter.maybe_easy_input_message(item) or Converter.maybe_input_message(
                item
            )
            if message is None or message["role"] != "user":
                continue

            content_parts = message["content"]
            if isinstance(content_parts, str):
                continue

            for part in content_parts:
                if not isinstance(part, dict):
                    continue

                normalized_part = Converter._normalize_input_content_part_alias(part)
                if not isinstance(normalized_part, dict):
                    continue

                content_type = normalized_part.get("type")
                if content_type in self._OFFICIAL_OPENAI_SUPPORTED_INPUT_CONTENT_TYPES:
                    continue

                raise UserError(
                    "Unsupported content type for official OpenAI Chat Completions: "
                    f"{content_type!r} in {part}"
                )

    async def get_response(
        self,
        system_instructions: str | None,
        input: str | list[TResponseInputItem],
        model_settings: ModelSettings,
        tools: list[Tool],
        output_schema: AgentOutputSchemaBase | None,
        handoffs: list[Handoff],
        tracing: ModelTracing,
        previous_response_id: str | None = None,
        conversation_id: str | None = None,
        prompt: ResponsePromptParam | None = None,
    ) -> ModelResponse:
        self._handle_unsupported_server_managed_conversation_state(
            previous_response_id=previous_response_id,
            conversation_id=conversation_id,
        )
        self._handle_unsupported_prompt(prompt)

        with (
            generation_span(
                model=str(self.model),
                model_config=model_config_for_trace(
                    model_settings, tracing, base_url=self._client.base_url
                ),
                disabled=tracing.is_disabled(),
            ) as span_generation,
            model_span_errors(
                span_generation,
                message="Error getting response",
                trace_include_sensitive_data=tracing.include_data(),
            ),
            _RequestContext.resume(model_settings),
            model_response_checks(model_settings, span_generation) as check,
        ):
            forced_name = self._forced_function_name(model_settings) if check is not None else None
            response = await self._fetch_response(
                system_instructions,
                input,
                model_settings,
                tools,
                output_schema,
                handoffs,
                span_generation,
                tracing,
                stream=False,
                prompt=None,
            )

            if check is not None:
                check(response)
            if not response.choices:
                provider_error = getattr(response, "error", None)
                error_details = f": {provider_error}" if provider_error is not None else ""
                raise ModelBehaviorError(
                    f"ChatCompletion response has no choices (possible provider error payload)"
                    f"{error_details}"
                )

            message: ChatCompletionMessage | None = None
            first_choice: Choice | None = None
            if response.choices and len(response.choices) > 0:
                first_choice = response.choices[0]
                message = first_choice.message

            if _debug.DONT_LOG_MODEL_DATA or _debug.DONT_LOG_TOOL_DATA:
                logger.debug("Received model response")
            else:
                if message is not None:
                    logger.debug(
                        "LLM resp:\n%s\n",
                        json.dumps(message.model_dump(), indent=2, ensure_ascii=False),
                    )
                else:
                    finish_reason = first_choice.finish_reason if first_choice is not None else "-"
                    logger.debug("LLM resp had no message. finish_reason: %s", finish_reason)

            usage = (
                Usage(
                    requests=1,
                    input_tokens=response.usage.prompt_tokens or 0,
                    output_tokens=response.usage.completion_tokens or 0,
                    total_tokens=response.usage.total_tokens or 0,
                    # BeforeValidator in Usage normalizes these from Chat Completions types
                    input_tokens_details=response.usage.prompt_tokens_details,  # type: ignore[arg-type]
                    output_tokens_details=response.usage.completion_tokens_details,  # type: ignore[arg-type]
                )
                if response.usage is not None
                # The request completed, so it counts even when the provider omits usage.
                else Usage(requests=1)
            )

            # Record the request and token usage on the span before the terminal
            # branches below, so a ModelBehaviorError raised for a truncated empty
            # completion still leaves the request and usage accounted for.
            span_generation.span_data.usage = {
                "requests": usage.requests,
                "input_tokens": usage.input_tokens,
                "output_tokens": usage.output_tokens,
                "total_tokens": usage.total_tokens,
                "input_tokens_details": usage.input_tokens_details.model_dump(),
                "output_tokens_details": usage.output_tokens_details.model_dump(),
            }

            # Some providers signal a filtered non-streaming completion only through a
            # content-filter finish_reason and an empty or missing message. Preserve
            # that terminal signal as a refusal instead of returning an empty output.
            content_filter_refusal = (
                ChatCmplHelpers.content_filter_refusal(
                    first_choice.finish_reason,
                    recognize_extended_content_filter=self._recognize_extended_content_filter,
                )
                if first_choice is not None
                and (message is not None or self._recognize_extended_content_filter)
                else None
            )
            if content_filter_refusal is not None:
                if message is None:
                    message = ChatCompletionMessage(
                        role="assistant", refusal=content_filter_refusal
                    )
                elif not message.content and not message.refusal and not message.tool_calls:
                    message.refusal = content_filter_refusal

            # A completion truncated before any visible token (finish_reason="length")
            # is a token- or reasoning-budget exhaustion, not a policy refusal.
            # Surface it as a model behavior error rather than manufacturing a
            # refusal that would route through model_refusal handlers.
            if (
                message is not None
                and first_choice is not None
                and first_choice.finish_reason == "length"
                and not message.content
                and not message.refusal
                and not message.tool_calls
            ):
                error = ModelBehaviorError(
                    "Chat Completions response terminated with finish_reason='length' "
                    "but produced no assistant text, tool call, or refusal."
                )
                if response.usage is not None:
                    error._terminal_usage = usage
                if check is not None:
                    check(error)
                raise error

            if tracing.include_data():
                span_generation.span_data.output = (
                    [message.model_dump()] if message is not None else []
                )

            # Build provider_data for provider_specific_fields
            provider_data = {"model": self.model}
            if message is not None and hasattr(response, "id"):
                provider_data["response_id"] = response.id

            items = (
                Converter.message_to_output_items(
                    message,
                    provider_data=provider_data,
                    strict_feature_validation=self._strict_feature_validation,
                )
                if message is not None
                else []
            )

            logprob_models = None
            if (
                first_choice is not None
                and first_choice.logprobs is not None
                and first_choice.logprobs.content
            ):
                logprob_models = ChatCmplHelpers.convert_logprobs_for_output_text(
                    first_choice.logprobs.content
                )

            if logprob_models:
                self._attach_logprobs_to_output(items, logprob_models)

            if check is not None:
                # A wrapper can copy or serialize the result before Runner sees it.
                if not ChatCmplHelpers._matches_finish_reason(
                    getattr(first_choice, "finish_reason", None),
                    items,
                    filtered=content_filter_refusal is not None,
                    forced_name=forced_name,
                ):
                    check(None)
                check.response_completed = True

            return ModelResponse(
                output=items,
                usage=usage,
                response_id=None,
                # The OpenAI SDK records the `x-request-id` header on every parsed response,
                # so callers can inspect the same debugging handle as on the Responses path.
                request_id=getattr(response, "_request_id", None),
                raw_usage=(
                    _raw_usage_snapshot(response.usage)
                    if model_settings.preserve_raw_usage is True
                    else None
                ),
            )

    @staticmethod
    def _attach_stream_request_id(response: Response, stream: Any) -> None:
        """Copy the OpenAI request ID onto the synthesized streamed response.

        The streamed Chat Completions response is built locally rather than returned by the
        API, so the `x-request-id` header has to be carried over from the underlying HTTP
        response. The terminal response is a `model_copy()` of this object, and that copy
        preserves the private attribute, so `Runner` can read it back. Custom clients and
        test doubles may yield a bare async iterator with no HTTP response attached.
        """
        headers = getattr(getattr(stream, "response", None), "headers", None)
        if headers is None:
            return
        request_id = headers.get("x-request-id")
        if request_id is None:
            return
        try:
            response._request_id = request_id
        except Exception:
            # Matches the Responses adapter: a custom response object that rejects the
            # attribute must not break the stream for a debugging field.
            return

    def _attach_logprobs_to_output(
        self, output_items: list[ResponseOutputItem], logprobs: list[Logprob]
    ) -> None:
        for output_item in output_items:
            if not isinstance(output_item, ResponseOutputMessage):
                continue

            for content in output_item.content:
                if isinstance(content, ResponseOutputText):
                    content.logprobs = logprobs
                    return

    async def stream_response(
        self,
        system_instructions: str | None,
        input: str | list[TResponseInputItem],
        model_settings: ModelSettings,
        tools: list[Tool],
        output_schema: AgentOutputSchemaBase | None,
        handoffs: list[Handoff],
        tracing: ModelTracing,
        previous_response_id: str | None = None,
        conversation_id: str | None = None,
        prompt: ResponsePromptParam | None = None,
    ) -> AsyncIterator[TResponseStreamEvent]:
        """
        Yields a partial message as it is generated, as well as the usage information.
        """
        self._handle_unsupported_server_managed_conversation_state(
            previous_response_id=previous_response_id,
            conversation_id=conversation_id,
        )
        self._handle_unsupported_prompt(prompt)

        span = generation_span(
            model=str(self.model),
            model_config=model_config_for_trace(
                model_settings, tracing, base_url=self._client.base_url
            ),
            disabled=tracing.is_disabled(),
        )
        with (
            ExitStack() as first_pull,
            model_stream_span(first_pull, model_settings, span) as span_generation,
            model_span_errors(
                span_generation,
                message="Error streaming response",
                trace_include_sensitive_data=tracing.include_data(),
            ),
            model_response_checks(model_settings, span_generation) as check,
        ):
            forced_name = self._forced_function_name(model_settings) if check is not None else None
            response, stream = await self._fetch_response(
                system_instructions,
                input,
                model_settings,
                tools,
                output_schema,
                handoffs,
                span_generation,
                tracing,
                stream=True,
                prompt=None,
            )

            self._attach_stream_request_id(response, stream)

            final_response: Response | None = None
            stream_for_handler: AsyncIterator[ChatCompletionChunk] = stream
            if check is not None:
                # Validate each original delta before buffering or concatenating
                # arguments. The outer finally still owns the provider stream.
                async def checked_chunks() -> AsyncIterator[ChatCompletionChunk]:
                    async for raw in stream:
                        check(raw)
                        # Reject before conversion. A transport callback can also
                        # raise UserError and must keep its original exception.
                        if (
                            self._strict_feature_validation
                            and ChatCmplStreamHandler._has_unsupported_choices(raw)
                        ):
                            check.response_completed = False
                            check(None)
                        yield raw

                stream_for_handler = checked_chunks()
            if self._buffer_streamed_tool_calls:
                stream_for_handler = ChatCmplStreamHandler.buffer_tool_call_stream(
                    stream_for_handler
                )

            raw_usage_options: dict[str, Any] = (
                {"preserve_raw_usage": True} if model_settings.preserve_raw_usage is True else {}
            )
            close_stream_in_background = False
            yielded_terminal_event = False
            try:
                async for chunk in ChatCmplStreamHandler.handle_stream(
                    response,
                    cast(AsyncStream[ChatCompletionChunk], stream_for_handler),
                    model=self.model,
                    strict_feature_validation=self._strict_feature_validation,
                    raise_on_length_truncation=True,
                    recognize_extended_content_filter=self._recognize_extended_content_filter,
                    require_finish_reason=check is not None
                    or ChatCmplHelpers.is_openai(self._client),
                    forced_name=forced_name,
                    **raw_usage_options,
                ):
                    if chunk.type == "response.completed":
                        final_response = chunk.response
                        if check is not None and _response_is_incomplete(final_response):
                            check.response_completed = False
                            check(None)
                        yielded_terminal_event = True
                        # Populate the span before yielding, because a caller that stops
                        # consuming at the terminal event closes this generator and never
                        # resumes it, which would leave the span without usage.
                        self._populate_stream_generation_span(
                            span_generation, final_response, tracing
                        )

                    if check is not None:
                        first_pull.close()
                    yield chunk
            except ModelBehaviorError as error:
                if check is not None:
                    # Conversion rejected the buffered choice despite a finish reason.
                    check.response_completed = False
                    # Use the original choices and counters for checked failure spans.
                    check(error)
                self._populate_stream_generation_span(span_generation, response, tracing)
                raise
            except asyncio.CancelledError:
                close_stream_in_background = True
                self._schedule_async_iterator_close(stream)
                raise
            finally:
                if not close_stream_in_background:
                    try:
                        await self._close_stream_allowing_background_completion(stream)
                    except Exception as exc:
                        if check is not None and _stream_close_follows_rejection(exc):
                            logger.debug("Ignoring stream cleanup error after a rejected response")
                        elif yielded_terminal_event:
                            log_model_action_debug(
                                logger,
                                "Ignoring stream cleanup error after terminal event",
                                exc,
                            )
                        else:
                            raise

    @staticmethod
    def _populate_stream_generation_span(
        span_generation: Span[GenerationSpanData],
        final_response: Response,
        tracing: ModelTracing,
    ) -> None:
        populate_generation_span(span_generation, final_response, tracing)

    def _handle_unsupported_server_managed_conversation_state(
        self,
        *,
        previous_response_id: str | None,
        conversation_id: str | None,
    ) -> None:
        unsupported: list[str] = []
        if previous_response_id is not None:
            unsupported.append("previous_response_id")
        if conversation_id is not None:
            unsupported.append("conversation_id")
        if not unsupported:
            return

        unsupported_params = ", ".join(unsupported)
        message = (
            "OpenAIChatCompletionsModel does not support server-managed conversation state "
            f"({unsupported_params}). Chat Completions requires callers to pass the full "
            "conversation history; use a Responses API model for previous_response_id or a "
            "conversation-capable model for conversation_id."
        )
        if self._strict_feature_validation:
            raise UserError(message)

        if not self._has_warned_unsupported_conversation_state:
            logger.warning(
                "%s Ignoring unsupported server-managed conversation state; enable strict feature "
                "validation to raise an error instead.",
                message,
            )
            self._has_warned_unsupported_conversation_state = True

    @overload
    async def _fetch_response(
        self,
        system_instructions: str | None,
        input: str | list[TResponseInputItem],
        model_settings: ModelSettings,
        tools: list[Tool],
        output_schema: AgentOutputSchemaBase | None,
        handoffs: list[Handoff],
        span: Span[GenerationSpanData],
        tracing: ModelTracing,
        stream: Literal[True],
        prompt: ResponsePromptParam | None = None,
    ) -> tuple[Response, AsyncStream[ChatCompletionChunk]]: ...

    @overload
    async def _fetch_response(
        self,
        system_instructions: str | None,
        input: str | list[TResponseInputItem],
        model_settings: ModelSettings,
        tools: list[Tool],
        output_schema: AgentOutputSchemaBase | None,
        handoffs: list[Handoff],
        span: Span[GenerationSpanData],
        tracing: ModelTracing,
        stream: Literal[False],
        prompt: ResponsePromptParam | None = None,
    ) -> ChatCompletion: ...

    async def _fetch_response(
        self,
        system_instructions: str | None,
        input: str | list[TResponseInputItem],
        model_settings: ModelSettings,
        tools: list[Tool],
        output_schema: AgentOutputSchemaBase | None,
        handoffs: list[Handoff],
        span: Span[GenerationSpanData],
        tracing: ModelTracing,
        stream: bool = False,
        prompt: ResponsePromptParam | None = None,
    ) -> ChatCompletion | tuple[Response, AsyncStream[ChatCompletionChunk]]:
        self._handle_unsupported_prompt(prompt)
        self._handle_unsupported_reasoning_settings(model_settings)
        self._validate_official_openai_input_content_types(input)
        converted_messages = Converter.items_to_messages(
            input,
            model=self.model,
            base_url=str(self._client.base_url),
            should_replay_reasoning_content=self.should_replay_reasoning_content,
            strict_feature_validation=self._strict_feature_validation,
        )

        if system_instructions:
            converted_messages.insert(
                0,
                {
                    "content": system_instructions,
                    "role": "system",
                },
            )
        converted_messages = _to_dump_compatible(converted_messages)

        if tracing.include_data():
            span.span_data.input = converted_messages

        tool_choice = Converter.convert_tool_choice(model_settings.tool_choice)
        response_format = Converter.convert_response_format(output_schema)

        converted_tools = [Converter.tool_to_openai(tool) for tool in tools] if tools else []

        for handoff in handoffs:
            converted_tools.append(Converter.convert_handoff_tool(handoff))

        converted_tools = _to_dump_compatible(converted_tools)
        record_generation_tools(span, tracing, converted_tools)
        tools_param = converted_tools if converted_tools else omit
        # Chat Completions rejects parallel_tool_calls unless tools are present, so derive it
        # from the converted list, which also covers handoff-only turns.
        parallel_tool_calls: bool | Omit = (
            self._non_null_or_omit(model_settings.parallel_tool_calls) if converted_tools else omit
        )

        if _debug.DONT_LOG_MODEL_DATA or _debug.DONT_LOG_TOOL_DATA:
            logger.debug("Calling LLM")
        else:
            messages_json = json.dumps(
                converted_messages,
                indent=2,
                ensure_ascii=False,
            )
            tools_json = json.dumps(
                converted_tools,
                indent=2,
                ensure_ascii=False,
            )
            logger.debug(
                "%s\nTools:\n%s\nStream: %s\nTool choice: %s\nResponse format: %s\n",
                messages_json,
                tools_json,
                stream,
                tool_choice,
                response_format,
            )

        reasoning_effort = (
            model_settings.reasoning.effort if model_settings.reasoning is not None else None
        )
        # These models require non-reasoning mode for Chat Completions function tools.
        # Keep Responses defaults and caller-provided effort overrides unchanged.
        if (
            reasoning_effort is None
            and self._tools_require_non_reasoning_mode(bool(converted_tools))
            and "reasoning_effort" not in (model_settings.extra_args or {})
        ):
            reasoning_effort = "none"
        store = ChatCmplHelpers.get_store_param(self._get_client(), model_settings)

        stream_options = ChatCmplHelpers.get_stream_options_param(
            self._get_client(), model_settings, stream=stream
        )

        stream_param: Literal[True] | Omit = True if stream else omit

        create_kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": converted_messages,
            "tools": tools_param,
            "temperature": self._non_null_or_omit(model_settings.temperature),
            "top_p": self._non_null_or_omit(model_settings.top_p),
            "frequency_penalty": self._non_null_or_omit(model_settings.frequency_penalty),
            "presence_penalty": self._non_null_or_omit(model_settings.presence_penalty),
            "max_tokens": self._non_null_or_omit(model_settings.max_tokens),
            "tool_choice": tool_choice,
            "response_format": response_format,
            "parallel_tool_calls": parallel_tool_calls,
            "stream": cast(Any, stream_param),
            "stream_options": self._non_null_or_omit(stream_options),
            "store": self._non_null_or_omit(store),
            "reasoning_effort": self._non_null_or_omit(reasoning_effort),
            "verbosity": self._non_null_or_omit(model_settings.verbosity),
            "top_logprobs": self._non_null_or_omit(model_settings.top_logprobs),
            "prompt_cache_retention": self._non_null_or_omit(model_settings.prompt_cache_retention),
            "prompt_cache_options": self._non_null_or_omit(model_settings.prompt_cache_options),
            "extra_headers": self._merge_headers(model_settings),
            "extra_query": model_settings.extra_query,
            "extra_body": model_settings.extra_body,
            "metadata": self._non_null_or_omit(model_settings.metadata),
        }
        # The Chat Completions API requires logprobs=True whenever top_logprobs is set.
        # Skip the key when the caller already supplies logprobs via extra_args, so that
        # extra_args={"logprobs": ...} keeps passing through and setting both top_logprobs
        # and extra_args["logprobs"] (a pre-existing workaround) does not collide with the
        # duplicate-key check below.
        if model_settings.top_logprobs is not None and "logprobs" not in (
            model_settings.extra_args or {}
        ):
            create_kwargs["logprobs"] = True
        duplicate_extra_arg_keys = sorted(
            key
            for key in model_settings.extra_args or {}
            if key in create_kwargs and not isinstance(create_kwargs[key], Omit)
        )
        if duplicate_extra_arg_keys:
            if len(duplicate_extra_arg_keys) == 1:
                key = duplicate_extra_arg_keys[0]
                raise TypeError(
                    f"chat.completions.create() got multiple values for keyword argument '{key}'"
                )
            keys = ", ".join(repr(key) for key in duplicate_extra_arg_keys)
            raise TypeError(
                f"chat.completions.create() got multiple values for keyword arguments {keys}"
            )
        # Preserve explicit token fields. Predicted outputs do not support max_completion_tokens.
        if (
            model_settings.max_tokens is not None
            and ChatCmplHelpers.is_openai(self._get_client())
            and model_settings.extra_body is None
            and {"max_tokens", "max_completion_tokens", "prediction"}.isdisjoint(
                model_settings.extra_args or {}
            )
        ):
            create_kwargs["max_tokens"] = omit
            create_kwargs["max_completion_tokens"] = model_settings.max_tokens
        create_kwargs.update(model_settings.extra_args or {})

        with _RequestContext.resume(model_settings):
            await check_model_send(model_settings)
            client = self._get_client()
        ret = await client.chat.completions.create(**create_kwargs)

        if isinstance(ret, ChatCompletion):
            return ret

        if not stream:
            try:
                if callable(getattr(ret, "aclose", None)) or callable(getattr(ret, "close", None)):
                    await self._close_stream_allowing_background_completion(ret)
            except Exception:
                # Keep the provider response error primary even if closing the stream fails.
                pass
            finally:
                # Avoid retaining the rejected response in traceback locals, even on cancellation.
                del ret
            # Preserve the AttributeError callers handle without attaching the response as .obj.
            error = AttributeError("'tuple' object has no attribute 'choices'", name="choices")
            if sys.version_info >= (3, 11):
                error.add_note(
                    "Expected a ChatCompletion for a non-streaming Chat Completions request. "
                    "Remove any 'stream' override from ModelSettings.extra_args. "
                    "Configure the provider to return a non-streaming completion or use "
                    "Runner.run_streamed()."
                )
            if (check := get_model_response_check(model_settings)) is not None:
                check(error)
            raise error

        response = Response(
            id=FAKE_RESPONSES_ID,
            created_at=time.time(),
            model=self.model,
            object="response",
            output=[],
            tool_choice=Converter.convert_tool_choice_for_response(tool_choice),
            top_p=model_settings.top_p,
            temperature=model_settings.temperature,
            tools=[],
            parallel_tool_calls=parallel_tool_calls or False,
            reasoning=model_settings.reasoning,
        )
        return response, ret

    def _get_client(self) -> AsyncOpenAI:
        if self._client is None:
            self._client = AsyncOpenAI()
        if should_disable_provider_managed_retries():
            with_options = getattr(self._client, "with_options", None)
            if callable(with_options):
                return cast(AsyncOpenAI, with_options(max_retries=0))
        return self._client

    def _merge_headers(self, model_settings: ModelSettings):
        return {
            **HEADERS,
            **(model_settings.extra_headers or {}),
            **(HEADERS_OVERRIDE.get() or {}),
        }
