from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from typing import Any, cast

from openai import AsyncStream
from openai.types.chat import ChatCompletionChunk
from openai.types.chat.chat_completion_chunk import (
    Choice,
    ChoiceDelta,
    ChoiceDeltaToolCall,
    ChoiceDeltaToolCallFunction,
    ChoiceLogprobs as _ChoiceLogprobs,
)
from openai.types.completion_usage import CompletionUsage
from openai.types.responses import (
    Response,
    ResponseCompletedEvent,
    ResponseContentPartAddedEvent,
    ResponseContentPartDoneEvent,
    ResponseCreatedEvent,
    ResponseFunctionCallArgumentsDeltaEvent,
    ResponseFunctionToolCall,
    ResponseOutputItem,
    ResponseOutputItemAddedEvent,
    ResponseOutputItemDoneEvent,
    ResponseOutputMessage,
    ResponseOutputRefusal,
    ResponseOutputText,
    ResponseReasoningItem,
    ResponseReasoningSummaryPartAddedEvent,
    ResponseReasoningSummaryPartDoneEvent,
    ResponseReasoningSummaryTextDeltaEvent,
    ResponseRefusalDeltaEvent,
    ResponseTextDeltaEvent,
    ResponseUsage,
)
from openai.types.responses.response_reasoning_item import Content, Summary
from openai.types.responses.response_reasoning_summary_part_added_event import (
    Part as AddedEventPart,
)
from openai.types.responses.response_reasoning_summary_part_done_event import Part as DoneEventPart
from openai.types.responses.response_reasoning_text_delta_event import (
    ResponseReasoningTextDeltaEvent,
)
from openai.types.responses.response_reasoning_text_done_event import (
    ResponseReasoningTextDoneEvent,
)
from openai.types.responses.response_usage import OutputTokensDetails

from ..exceptions import AgentsException, ModelBehaviorError, UserError
from ..items import TResponseStreamEvent
from ..logger import logger
from ..usage import (
    _attach_raw_usage_snapshot,
    _cache_write_tokens,
    _extract_raw_usage_snapshot,
    _make_input_tokens_details,
    _mark_request_completed_without_usage,
    _response_usage_to_usage,
)
from .chatcmpl_helpers import ChatCmplHelpers
from .fake_id import FAKE_RESPONSES_ID
from .reasoning_content_replay import _CHAT_COMPLETIONS_REASONING_FIELD_KEY


# Define a Part class for internal use
class Part:
    def __init__(self, text: str, type: str):
        self.text = text
        self.type = type


@dataclass
class StreamingState:
    started: bool = False
    text_content_index_and_output: tuple[int, ResponseOutputText] | None = None
    refusal_content_index_and_output: tuple[int, ResponseOutputRefusal] | None = None
    reasoning_content_index_and_output: tuple[int, ResponseReasoningItem] | None = None
    active_reasoning_summary_index: int | None = None
    reasoning_item_done: bool = False
    function_calls: dict[int, ResponseFunctionToolCall] = field(default_factory=dict)
    # Fields for real-time function call streaming
    function_call_streaming: dict[int, bool] = field(default_factory=dict)
    ignored_tool_call_indexes: set[int] = field(default_factory=set)
    # Store the ordered Anthropic thinking block sequence for replay. Text and signatures
    # cannot be flattened into scalars: each block carries its own signature, and a
    # redacted_thinking block carries neither text nor signature.
    thinking_blocks: list[dict[str, Any]] = field(default_factory=list)
    # Store provider data for all output items
    provider_data: dict[str, Any] = field(default_factory=dict)
    has_warned_unsupported_choice: bool = False

    def accumulate_thinking_block(self, block: dict[str, Any]) -> bool:
        """Fold one streamed thinking delta into the ordered block sequence.

        Anthropic streams a thinking block as a run of `thinking_delta` chunks terminated by a
        single `signature_delta`, so a signature both belongs to the block being accumulated and
        marks its end. A `redacted_thinking` block arrives whole and is kept verbatim.
        """
        block_type = block.get("type", "thinking")
        if block_type == "redacted_thinking":
            self.thinking_blocks.append(dict(block))
            return True

        if block_type != "thinking":
            return False

        for field_name in ("thinking", "signature"):
            if field_name not in block:
                continue
            field_value = block[field_name]
            if not isinstance(field_value, str):
                raise ModelBehaviorError(
                    f"Expected streamed thinking block field '{field_name}' to be a string, "
                    f"got {type(field_value).__name__}."
                )

        thinking_text = block.get("thinking") or ""
        signature = block.get("signature") or ""
        metadata = {
            key: value
            for key, value in block.items()
            if key not in {"type", "thinking", "signature"}
        }
        if not thinking_text and not signature and not metadata:
            return False

        current = self._open_thinking_block()
        current.update(metadata)
        if thinking_text:
            current["thinking"] = f"{current.get('thinking', '')}{thinking_text}"
        if signature:
            # A signature closes the block, so later text starts a new one.
            current["signature"] = signature
        return True

    def _open_thinking_block(self) -> dict[str, Any]:
        """Return the thinking block still accepting deltas, creating one when needed."""
        if self.thinking_blocks:
            last_block = self.thinking_blocks[-1]
            if last_block.get("type") == "thinking" and "signature" not in last_block:
                return last_block
        new_block: dict[str, Any] = {"type": "thinking", "thinking": ""}
        self.thinking_blocks.append(new_block)
        return new_block


@dataclass
class _BufferedToolCall:
    """Accumulates a streamed Chat Completions function tool call."""

    index: int
    call_id: str | None = None
    name: str | None = None
    arguments: str = ""
    provider_specific_fields: dict[str, Any] | None = None
    extra_content: dict[str, Any] | None = None


def _merge_buffered_metadata(
    current: dict[str, Any] | None,
    incoming: dict[str, Any],
) -> dict[str, Any] | None:
    """Merge provider metadata without letting empty chunks erase earlier fields."""
    if not incoming:
        return current

    if current is None:
        return incoming.copy()

    merged = current.copy()
    for key, value in incoming.items():
        current_value = merged.get(key)
        if isinstance(current_value, dict) and isinstance(value, dict):
            merged[key] = _merge_buffered_metadata(current_value, value) or {}
        elif isinstance(value, dict) and not value and key in merged:
            continue
        else:
            merged[key] = value

    return merged


class SequenceNumber:
    def __init__(self):
        self._sequence_number = 0

    def get_and_increment(self) -> int:
        num = self._sequence_number
        self._sequence_number += 1
        return num


@dataclass
class _StreamOutputLayout:
    """Tracks output slots that have been exposed to stream consumers."""

    assistant_message_output_idx: int | None = None
    function_call_output_idxs: dict[int, int] = field(default_factory=dict)

    @staticmethod
    def _reasoning_output_count(state: StreamingState) -> int:
        return 1 if state.reasoning_content_index_and_output is not None else 0

    def assistant_message_output_index(self, state: StreamingState) -> int:
        if self.assistant_message_output_idx is None:
            output_index = self._reasoning_output_count(state)
            if self.function_call_output_idxs:
                output_index += len(state.function_calls)
            self.assistant_message_output_idx = output_index

        return self.assistant_message_output_idx

    def function_call_output_index(
        self,
        state: StreamingState,
        function_call_index: int,
    ) -> int:
        if function_call_index in self.function_call_output_idxs:
            return self.function_call_output_idxs[function_call_index]

        function_call_indices = list(state.function_calls)
        try:
            function_call_offset = function_call_indices.index(function_call_index)
        except ValueError as exc:
            raise KeyError(
                f"Function call index {function_call_index} has not been tracked"
            ) from exc

        output_index = self._reasoning_output_count(state)
        if self.assistant_message_output_idx is None:
            output_index += function_call_offset
        else:
            function_calls_before_message = (
                self.assistant_message_output_idx - self._reasoning_output_count(state)
            )
            if function_call_offset < function_calls_before_message:
                output_index += function_call_offset
            else:
                output_index += function_call_offset + 1

        self.function_call_output_idxs[function_call_index] = output_index
        return output_index

    def function_calls_before_message(
        self,
        state: StreamingState,
    ) -> list[ResponseFunctionToolCall]:
        if self.assistant_message_output_idx is None:
            return []

        function_call_count = self.assistant_message_output_idx - self._reasoning_output_count(
            state
        )
        return list(state.function_calls.values())[:function_call_count]

    def function_calls_after_message(
        self,
        state: StreamingState,
    ) -> list[ResponseFunctionToolCall]:
        if self.assistant_message_output_idx is None:
            return list(state.function_calls.values())

        function_call_count = self.assistant_message_output_idx - self._reasoning_output_count(
            state
        )
        return list(state.function_calls.values())[function_call_count:]


class ChatCmplStreamHandler:
    @staticmethod
    def _choice_finished_tool_calls(choice: Choice) -> bool:
        return choice.finish_reason == "tool_calls"

    @staticmethod
    def _should_buffer_tool_call_delta(tool_call_delta: ChoiceDeltaToolCall) -> bool:
        tool_call_type = getattr(tool_call_delta, "type", None)
        return tool_call_type in (None, "function")

    @staticmethod
    def _delta_has_passthrough_output(delta: ChoiceDelta | None) -> bool:
        if delta is None:
            return False

        if delta.content is not None or delta.tool_calls:
            return True

        if hasattr(delta, "refusal") and delta.refusal:
            return True

        if hasattr(delta, "reasoning_content") and delta.reasoning_content:
            return True

        if hasattr(delta, "reasoning") and delta.reasoning:
            return True

        if hasattr(delta, "thinking_blocks") and delta.thinking_blocks:
            return True

        if getattr(delta, "annotations", None):
            return True

        if getattr(delta, "audio", None):
            return True

        return False

    @staticmethod
    def _accumulate_tool_call_delta(
        buffered_calls: dict[int, _BufferedToolCall],
        tool_call_delta: ChoiceDeltaToolCall,
    ) -> None:
        buffered_call = buffered_calls.setdefault(
            tool_call_delta.index,
            _BufferedToolCall(index=tool_call_delta.index),
        )

        if tool_call_delta.id:
            buffered_call.call_id = tool_call_delta.id

        if tool_call_delta.function:
            if tool_call_delta.function.name:
                buffered_call.name = tool_call_delta.function.name
            if tool_call_delta.function.arguments:
                buffered_call.arguments += tool_call_delta.function.arguments

        provider_specific_fields = getattr(tool_call_delta, "provider_specific_fields", None)
        if isinstance(provider_specific_fields, dict):
            buffered_call.provider_specific_fields = _merge_buffered_metadata(
                buffered_call.provider_specific_fields,
                provider_specific_fields,
            )

        extra_content = getattr(tool_call_delta, "extra_content", None)
        if isinstance(extra_content, dict):
            buffered_call.extra_content = _merge_buffered_metadata(
                buffered_call.extra_content,
                extra_content,
            )

    @staticmethod
    def _buffered_tool_call_delta(
        buffered_call: _BufferedToolCall,
    ) -> ChoiceDeltaToolCall:
        if not buffered_call.call_id:
            raise ModelBehaviorError(
                "Buffered Chat Completions tool call stream ended without a tool call id."
            )

        if not buffered_call.name:
            raise ModelBehaviorError(
                "Buffered Chat Completions tool call stream ended without a function name."
            )

        tool_call_delta = ChoiceDeltaToolCall(
            index=buffered_call.index,
            id=buffered_call.call_id,
            function=ChoiceDeltaToolCallFunction(
                name=buffered_call.name,
                arguments=buffered_call.arguments,
            ),
            type="function",
        )

        tool_call_delta_any = cast(Any, tool_call_delta)
        if buffered_call.provider_specific_fields is not None:
            tool_call_delta_any.provider_specific_fields = buffered_call.provider_specific_fields
        if buffered_call.extra_content is not None:
            tool_call_delta_any.extra_content = buffered_call.extra_content

        return tool_call_delta

    @classmethod
    def _buffered_tool_calls_chunk(
        cls,
        template_chunk: ChatCompletionChunk,
        buffered_calls: dict[int, _BufferedToolCall],
    ) -> ChatCompletionChunk:
        tool_call_deltas = [
            cls._buffered_tool_call_delta(buffered_call)
            for _, buffered_call in sorted(buffered_calls.items())
        ]
        choice = Choice(
            index=0,
            delta=ChoiceDelta(tool_calls=tool_call_deltas),
            # Assembling buffered deltas does not prove the provider finished the choice.
            finish_reason=None,
        )
        return template_chunk.model_copy(update={"choices": [choice], "usage": None})

    @classmethod
    async def buffer_tool_call_stream(
        cls,
        stream: AsyncIterator[ChatCompletionChunk],
    ) -> AsyncIterator[ChatCompletionChunk]:
        """Buffer streamed function tool-call deltas until they are complete."""
        buffered_calls: dict[int, _BufferedToolCall] = {}
        passthrough_tool_call_indexes: set[int] = set()
        saw_passthrough_tool_call = False
        last_chunk: ChatCompletionChunk | None = None

        async for chunk in stream:
            last_chunk = chunk

            if not chunk.choices:
                yield chunk
                continue

            passthrough_choices: list[Choice] = []
            for choice in chunk.choices:
                if choice.index != 0:
                    if choice.delta and choice.delta.tool_calls:
                        saw_passthrough_tool_call = True
                    passthrough_choices.append(choice)
                    continue

                delta = choice.delta

                if tool_call_deltas := (delta.tool_calls if delta and delta.tool_calls else None):
                    remaining_tool_calls: list[ChoiceDeltaToolCall] = []
                    for tool_call_delta in tool_call_deltas:
                        if tool_call_delta.index in passthrough_tool_call_indexes:
                            saw_passthrough_tool_call = True
                            remaining_tool_calls.append(tool_call_delta)
                        elif cls._should_buffer_tool_call_delta(tool_call_delta):
                            cls._accumulate_tool_call_delta(buffered_calls, tool_call_delta)
                        else:
                            passthrough_tool_call_indexes.add(tool_call_delta.index)
                            saw_passthrough_tool_call = True
                            remaining_tool_calls.append(tool_call_delta)

                    delta = delta.model_copy(update={"tool_calls": remaining_tool_calls or None})
                    choice = choice.model_copy(update={"delta": delta})

                has_passthrough_output = cls._delta_has_passthrough_output(choice.delta)
                if (
                    cls._choice_finished_tool_calls(choice)
                    and not buffered_calls
                    and not saw_passthrough_tool_call
                    and not has_passthrough_output
                ):
                    raise ModelBehaviorError(
                        "Chat Completions stream finished with finish_reason='tool_calls' "
                        "but did not include any streamed tool call deltas."
                    )

                if has_passthrough_output:
                    passthrough_choices.append(choice)
                elif choice.finish_reason is not None:
                    # Preserve real terminal evidence even when all output was buffered.
                    passthrough_choices.append(choice.model_copy(update={"delta": ChoiceDelta()}))

            if passthrough_choices or chunk.usage is not None:
                yield chunk.model_copy(update={"choices": passthrough_choices})

        if buffered_calls:
            if last_chunk is None:
                return
            yield cls._buffered_tool_calls_chunk(last_chunk, buffered_calls)

    @staticmethod
    def _merged_provider_data(
        state: StreamingState,
        function_call: ResponseFunctionToolCall,
    ) -> dict[str, Any] | None:
        if not (
            state.provider_data
            or (hasattr(function_call, "provider_data") and function_call.provider_data)
        ):
            return None

        merged_provider_data = state.provider_data.copy() if state.provider_data else {}
        if hasattr(function_call, "provider_data") and function_call.provider_data:
            merged_provider_data.update(function_call.provider_data)
        return merged_provider_data

    @classmethod
    def _function_call_item(
        cls,
        state: StreamingState,
        function_call: ResponseFunctionToolCall,
        *,
        arguments: str,
    ) -> ResponseFunctionToolCall:
        function_call_kwargs: dict[str, Any] = {
            "id": FAKE_RESPONSES_ID,
            "call_id": function_call.call_id,
            "arguments": arguments,
            "name": function_call.name,
            "type": "function_call",
        }

        if merged_provider_data := cls._merged_provider_data(state, function_call):
            function_call_kwargs["provider_data"] = merged_provider_data

        return ResponseFunctionToolCall(**function_call_kwargs)

    @classmethod
    def _finish_reasoning_summary_part(
        cls,
        state: StreamingState,
        sequence_number: SequenceNumber,
    ) -> Iterator[TResponseStreamEvent]:
        if (
            not state.reasoning_content_index_and_output
            or state.active_reasoning_summary_index is None
        ):
            return

        reasoning_item = state.reasoning_content_index_and_output[1]
        summary_index = state.active_reasoning_summary_index
        if not reasoning_item.summary or summary_index >= len(reasoning_item.summary):
            state.active_reasoning_summary_index = None
            return

        yield ResponseReasoningSummaryPartDoneEvent(
            item_id=FAKE_RESPONSES_ID,
            output_index=0,
            summary_index=summary_index,
            part=DoneEventPart(
                text=reasoning_item.summary[summary_index].text,
                type="summary_text",
            ),
            type="response.reasoning_summary_part.done",
            sequence_number=sequence_number.get_and_increment(),
        )
        state.active_reasoning_summary_index = None

    @staticmethod
    def _finalize_thinking_blocks(state: StreamingState) -> None:
        if not state.thinking_blocks or not state.reasoning_content_index_and_output:
            return

        reasoning_item = state.reasoning_content_index_and_output[1]
        provider_data = getattr(reasoning_item, "provider_data", None)
        reasoning_provider_data = provider_data.copy() if isinstance(provider_data, dict) else {}
        reasoning_provider_data["thinking_blocks"] = [
            dict(block) for block in state.thinking_blocks
        ]
        reasoning_item.provider_data = reasoning_provider_data  # type: ignore[attr-defined]

        # Retain the released normalized representation for callers and legacy replay.
        thinking_text = ""
        last_signature: str | None = None
        for block in state.thinking_blocks:
            if block.get("type") != "thinking":
                continue
            thinking_text += block.get("thinking") or ""
            if signature := block.get("signature"):
                last_signature = signature
        if thinking_text:
            if not reasoning_item.content:
                reasoning_item.content = []
            reasoning_item.content.append(Content(text=thinking_text, type="reasoning_text"))
        if last_signature:
            reasoning_item.encrypted_content = last_signature

    @staticmethod
    def _discard_plaintext_reasoning_replay_marker(
        reasoning_item: ResponseReasoningItem,
    ) -> None:
        provider_data = getattr(reasoning_item, "provider_data", None)
        if not isinstance(provider_data, dict):
            return
        if provider_data.get(_CHAT_COMPLETIONS_REASONING_FIELD_KEY) != "reasoning":
            return

        reasoning_provider_data = provider_data.copy()
        del reasoning_provider_data[_CHAT_COMPLETIONS_REASONING_FIELD_KEY]
        reasoning_item.provider_data = reasoning_provider_data  # type: ignore[attr-defined]

    @classmethod
    def _finish_reasoning_item(
        cls,
        state: StreamingState,
        sequence_number: SequenceNumber,
    ) -> Iterator[TResponseStreamEvent]:
        if not state.reasoning_content_index_and_output or state.reasoning_item_done:
            return

        reasoning_item = state.reasoning_content_index_and_output[1]
        if reasoning_item.summary and len(reasoning_item.summary) > 0:
            yield from cls._finish_reasoning_summary_part(state, sequence_number)
        elif reasoning_item.content is not None:
            yield ResponseReasoningTextDoneEvent(
                item_id=FAKE_RESPONSES_ID,
                output_index=0,
                content_index=0,
                text=reasoning_item.content[0].text,
                type="response.reasoning_text.done",
                sequence_number=sequence_number.get_and_increment(),
            )

        yield ResponseOutputItemDoneEvent(
            item=reasoning_item,
            output_index=0,
            type="response.output_item.done",
            sequence_number=sequence_number.get_and_increment(),
        )
        state.reasoning_item_done = True

    @classmethod
    async def handle_stream(
        cls,
        response: Response,
        stream: AsyncStream[ChatCompletionChunk],
        model: str | None = None,
        strict_feature_validation: bool = False,
        preserve_raw_usage: bool = False,
        raise_on_length_truncation: bool = False,
        require_finish_reason: bool = False,
        recognize_extended_content_filter: bool = False,
    ) -> AsyncIterator[TResponseStreamEvent]:
        """
        Handle a streaming chat completion response and yield response events.

        Args:
            response: The initial Response object to populate with streamed data
            stream: The async stream of chat completion chunks from the model
            model: The source model that is generating this stream. Used to handle
                provider-specific stream processing.
            preserve_raw_usage: Whether to retain the last provider usage payload before
                converting it to the Responses usage shape.
            raise_on_length_truncation: Whether to raise ModelBehaviorError when the
                stream terminates with finish_reason == "length" and no visible output.
                This is an internal option enabled only by OpenAIChatCompletionsModel:
                the shared handler also serves LiteLLM and AnyLLM, whose streaming
                behavior must remain unchanged.
            require_finish_reason: Whether choice zero must have a provider finish reason
                before completion. Enabled for the official OpenAI endpoint only.
            recognize_extended_content_filter: Also recognize colon-suffixed content-filter reasons.
        """
        owner = _ChatResponseStream(
            response,
            model,
            strict_feature_validation,
            preserve_raw_usage,
            raise_on_length_truncation,
            require_finish_reason,
            recognize_extended_content_filter,
            cls,
        )
        async for chunk in stream:
            for event in owner.accept(chunk):
                yield event
        for event in owner.finish():
            yield event

    @staticmethod
    def _build_response_usage(usage: CompletionUsage | None) -> ResponseUsage | None:
        """Convert the streamed provider usage into a Responses usage payload."""
        if usage is None:
            return None
        return ResponseUsage(
            input_tokens=usage.prompt_tokens or 0,
            output_tokens=usage.completion_tokens or 0,
            total_tokens=usage.total_tokens or 0,
            output_tokens_details=OutputTokensDetails(
                reasoning_tokens=usage.completion_tokens_details.reasoning_tokens
                if usage.completion_tokens_details
                and usage.completion_tokens_details.reasoning_tokens
                else 0
            ),
            input_tokens_details=_make_input_tokens_details(
                cached_tokens=usage.prompt_tokens_details.cached_tokens
                if usage.prompt_tokens_details and usage.prompt_tokens_details.cached_tokens
                else 0,
                cache_write_tokens=_cache_write_tokens(usage.prompt_tokens_details),
            ),
        )


class _ChatResponseStream:
    """Translate chunks directly into the typed response being exposed to callers.

    One owner records content slots, output positions, reasoning blocks, and tool
    arguments. The same objects supply deltas, done events, and the final response;
    provider extensions never pass through an unrelated JSON accumulator.
    """

    def __init__(
        self,
        response: Response,
        model: str | None,
        strict_feature_validation: bool,
        preserve_raw_usage: bool,
        raise_on_length_truncation: bool,
        require_finish_reason: bool,
        recognize_extended_content_filter: bool,
        handler: type[ChatCmplStreamHandler],
    ) -> None:
        self.handler = handler
        self.response = response
        self.model = model
        self.strict = strict_feature_validation
        self.preserve_raw_usage = preserve_raw_usage
        self.raise_on_length = raise_on_length_truncation
        self.require_finish = require_finish_reason
        self.extended_filter = recognize_extended_content_filter
        self.state = StreamingState()
        self.layout = _StreamOutputLayout()
        self.sequence = SequenceNumber()
        self.usage: CompletionUsage | None = None
        self.raw_usage: dict[str, Any] | None = None
        self.refusal: str | None = None
        self.saw_length = False
        self.saw_finish = False

    def message(self, *, completed: bool = False) -> ResponseOutputMessage:
        message = ResponseOutputMessage(
            id=FAKE_RESPONSES_ID,
            content=[],
            role="assistant",
            type="message",
            status="completed" if completed else "in_progress",
        )
        if self.state.provider_data:
            message.provider_data = self.state.provider_data.copy()  # type: ignore[attr-defined]
        if completed:
            # Final content keeps the indexes exposed on the wire, even if refusal
            # preceded text. Done events separately retain their text-first order.
            parts = [
                part
                for part in (
                    self.state.text_content_index_and_output,
                    self.state.refusal_content_index_and_output,
                )
                if part is not None
            ]
            message.content.extend(part for _, part in sorted(parts, key=lambda part: part[0]))
        return message

    def content_delta(
        self, text: str, *, refusal: bool = False, logprobs: _ChoiceLogprobs | None = None
    ) -> Iterator[TResponseStreamEvent]:
        state = self.state
        indexed_part = (
            state.refusal_content_index_and_output
            if refusal
            else state.text_content_index_and_output
        )
        if indexed_part is None:
            # Drop a leading empty text delta. Bedrock safety filtering emits this
            # warm-up chunk; opening it would hide the later synthesized refusal.
            if not text:
                return
            index = int(
                bool(
                    state.text_content_index_and_output
                    if refusal
                    else state.refusal_content_index_and_output
                )
            )
            part: ResponseOutputText | ResponseOutputRefusal = (
                ResponseOutputRefusal(refusal="", type="refusal")
                if refusal
                else ResponseOutputText(text="", type="output_text", annotations=[], logprobs=[])
            )
            if refusal:
                state.refusal_content_index_and_output = (index, cast(ResponseOutputRefusal, part))
            else:
                state.text_content_index_and_output = (index, cast(ResponseOutputText, part))
            if index == 0:
                yield ResponseOutputItemAddedEvent(
                    item=self.message(),
                    output_index=self.layout.assistant_message_output_index(state),
                    type="response.output_item.added",
                    sequence_number=self.sequence.get_and_increment(),
                )
            # An added event carries an empty snapshot, not the mutable accumulated part.
            yield ResponseContentPartAddedEvent(
                content_index=index,
                item_id=FAKE_RESPONSES_ID,
                output_index=self.layout.assistant_message_output_index(state),
                part=part.model_copy(deep=True),
                type="response.content_part.added",
                sequence_number=self.sequence.get_and_increment(),
            )
        else:
            index, part = indexed_part
        output_index = self.layout.assistant_message_output_index(state)
        if isinstance(part, ResponseOutputRefusal):
            yield ResponseRefusalDeltaEvent(
                content_index=index,
                delta=text,
                item_id=FAKE_RESPONSES_ID,
                output_index=output_index,
                type="response.refusal.delta",
                sequence_number=self.sequence.get_and_increment(),
            )
            part.refusal += text
        else:
            tokens = logprobs.content if logprobs is not None else None
            yield ResponseTextDeltaEvent(
                content_index=index,
                delta=text,
                item_id=FAKE_RESPONSES_ID,
                output_index=output_index,
                type="response.output_text.delta",
                sequence_number=self.sequence.get_and_increment(),
                logprobs=ChatCmplHelpers.convert_logprobs_for_text_delta(tokens) or [],
            )
            part.text += text
            if converted := ChatCmplHelpers.convert_logprobs_for_output_text(tokens):
                # Extend in place rather than copying the entire accumulated list per delta.
                if part.logprobs is None:
                    part.logprobs = converted
                else:
                    part.logprobs.extend(converted)

    def start_reasoning(self, *, plain_text: bool = False) -> Iterator[TResponseStreamEvent]:
        if self.state.reasoning_content_index_and_output is not None:
            return
        item = ResponseReasoningItem(id=FAKE_RESPONSES_ID, summary=[], type="reasoning")
        provider_data = self.state.provider_data.copy()
        if plain_text:
            item.content = [Content(text="", type="reasoning_text")]
            provider_data[_CHAT_COMPLETIONS_REASONING_FIELD_KEY] = "reasoning"
        if provider_data:
            item.provider_data = provider_data  # type: ignore[attr-defined]
        self.state.reasoning_content_index_and_output = (0, item)
        yield ResponseOutputItemAddedEvent(
            item=item,
            output_index=0,
            type="response.output_item.added",
            sequence_number=self.sequence.get_and_increment(),
        )

    def reasoning_delta(self, delta: ChoiceDelta) -> Iterator[TResponseStreamEvent]:
        state = self.state
        thinking_blocks = getattr(delta, "thinking_blocks", None)
        has_blocks = False
        if thinking_blocks:
            for block in thinking_blocks:
                if isinstance(block, dict):
                    has_blocks |= state.accumulate_thinking_block(block)
        summary = getattr(delta, "reasoning_content", None)
        if has_blocks or summary:
            yield from self.start_reasoning()
            assert state.reasoning_content_index_and_output is not None
            item = state.reasoning_content_index_and_output[1]
            self.handler._discard_plaintext_reasoning_replay_marker(item)
            if summary:
                if state.active_reasoning_summary_index is None:
                    state.active_reasoning_summary_index = len(item.summary)
                    item.summary.append(Summary(text="", type="summary_text"))
                    yield ResponseReasoningSummaryPartAddedEvent(
                        item_id=FAKE_RESPONSES_ID,
                        output_index=0,
                        summary_index=state.active_reasoning_summary_index,
                        part=AddedEventPart(text="", type="summary_text"),
                        type="response.reasoning_summary_part.added",
                        sequence_number=self.sequence.get_and_increment(),
                    )
                index = state.active_reasoning_summary_index
                yield ResponseReasoningSummaryTextDeltaEvent(
                    delta=summary,
                    item_id=FAKE_RESPONSES_ID,
                    output_index=0,
                    summary_index=index,
                    type="response.reasoning_summary_text.delta",
                    sequence_number=self.sequence.get_and_increment(),
                )
                item.summary[index] = Summary(
                    text=item.summary[index].text + summary, type="summary_text"
                )
        reasoning = getattr(delta, "reasoning", None)
        if isinstance(reasoning, str) and reasoning:
            yield from self.start_reasoning(plain_text=True)
            assert state.reasoning_content_index_and_output is not None
            item = state.reasoning_content_index_and_output[1]
            yield ResponseReasoningTextDeltaEvent(
                delta=reasoning,
                item_id=FAKE_RESPONSES_ID,
                output_index=0,
                content_index=0,
                type="response.reasoning_text.delta",
                sequence_number=self.sequence.get_and_increment(),
            )
            if not item.content:
                item.content = [Content(text="", type="reasoning_text")]
            item.content[0] = Content(text=item.content[0].text + reasoning, type="reasoning_text")
        if not summary and (
            delta.content is not None or getattr(delta, "refusal", None) or delta.tool_calls
        ):
            yield from self.handler._finish_reasoning_summary_part(state, self.sequence)

    def tool_delta(self, delta: ChoiceDeltaToolCall) -> Iterator[TResponseStreamEvent]:
        state = self.state
        index = delta.index
        if index in state.ignored_tool_call_indexes:
            return
        if getattr(delta, "type", None) == "custom":
            if self.strict:
                raise UserError(
                    "Custom tool calls are not supported by the Chat Completions converter"
                )
            state.ignored_tool_call_indexes.add(index)
            return
        if index not in state.function_calls:
            state.function_calls[index] = ResponseFunctionToolCall(
                id=FAKE_RESPONSES_ID, arguments="", name="", type="function_call", call_id=""
            )
            state.function_call_streaming[index] = False
        call = state.function_calls[index]
        function = delta.function
        arguments = function.arguments if function else None
        call.arguments += arguments or ""
        if function and function.name:
            call.name = function.name
        if delta.id:
            # LiteLLM adds a __thought__ suffix for Gemini calls; restore the provider ID.
            call.call_id = ChatCmplHelpers.clean_gemini_tool_call_id(delta.id, self.model)
        if not hasattr(call, "provider_data") and state.provider_data:
            call.provider_data = state.provider_data.copy()  # type: ignore[attr-defined]
        signature = ChatCmplHelpers._tool_call_thought_signature(delta, model=self.model)
        if signature:
            call.provider_data = {**state.provider_data, "thought_signature": signature}  # type: ignore[attr-defined]
        if not state.function_call_streaming[index] and call.name and call.call_id:
            # Flush buffered arguments only when the indexed call has both ID and name.
            # Without an index, fragments may belong to different calls.
            if index is not None or (delta.id and arguments):
                arguments = call.arguments
            state.function_call_streaming[index] = True
            yield ResponseOutputItemAddedEvent(
                item=self.handler._function_call_item(state, call, arguments=""),
                output_index=self.layout.function_call_output_index(state, index),
                type="response.output_item.added",
                sequence_number=self.sequence.get_and_increment(),
            )
        if state.function_call_streaming[index] and arguments:
            yield ResponseFunctionCallArgumentsDeltaEvent(
                delta=arguments,
                item_id=FAKE_RESPONSES_ID,
                output_index=self.layout.function_call_output_index(state, index),
                type="response.function_call_arguments.delta",
                sequence_number=self.sequence.get_and_increment(),
            )

    def accept(self, chunk: ChatCompletionChunk) -> Iterator[TResponseStreamEvent]:
        state = self.state
        if not state.started:
            state.started = True
            yield ResponseCreatedEvent(
                response=self.response,
                type="response.created",
                sequence_number=self.sequence.get_and_increment(),
            )
        if getattr(chunk, "usage", None) is not None:
            self.usage = chunk.usage
            if self.preserve_raw_usage:
                self.raw_usage = _extract_raw_usage_snapshot(chunk, fallback=chunk.usage)
        if not chunk.choices:
            return
        if len(chunk.choices) > 1 or any(choice.index != 0 for choice in chunk.choices):
            message = (
                "Chat Completions streaming with multiple choices or nonzero choice indexes "
                "is not fully supported; only choice index 0 can be processed."
            )
            if self.strict:
                raise UserError(message)
            if not state.has_warned_unsupported_choice:
                logger.warning(
                    "%s Ignoring the other choices; enable strict feature validation to "
                    "raise an error instead.",
                    message,
                )
                state.has_warned_unsupported_choice = True
        choice = next((choice for choice in chunk.choices if choice.index == 0), None)
        if choice is None:
            return
        if choice.finish_reason is not None:
            self.saw_finish = True
            self.saw_length |= choice.finish_reason == "length"
            refusal = ChatCmplHelpers.content_filter_refusal(
                choice.finish_reason, recognize_extended_content_filter=self.extended_filter
            )
            if refusal:
                self.refusal = refusal
        delta = choice.delta
        if not delta:
            return
        model = self.model or getattr(chunk, "model", None)
        if model:
            state.provider_data["model"] = model
        if getattr(chunk, "id", None):
            state.provider_data["response_id"] = chunk.id
        if getattr(delta, "audio", None):
            # Match the non-streaming converter instead of returning a silent empty stream.
            raise AgentsException("Audio is not currently supported")
        yield from self.reasoning_delta(delta)
        if delta.content is not None:
            yield from self.content_delta(delta.content, logprobs=choice.logprobs)
        if state.text_content_index_and_output:
            state.text_content_index_and_output[1].annotations.extend(
                ChatCmplHelpers.convert_url_citations(getattr(delta, "annotations", None))
            )
        refusal_delta: str | None = getattr(delta, "refusal", None)
        if refusal_delta:
            yield from self.content_delta(refusal_delta, refusal=True)
        for tool in delta.tool_calls or ():
            yield from self.tool_delta(tool)

    def finish(self) -> Iterator[TResponseStreamEvent]:
        state = self.state
        empty = (
            state.text_content_index_and_output is None
            and state.refusal_content_index_and_output is None
            and not state.function_calls
        )
        if self.refusal is not None and empty:
            yield from self.content_delta(self.refusal, refusal=True)
            empty = False
        missing_finish = self.require_finish and not self.saw_finish
        truncated = self.raise_on_length and self.saw_length and empty
        if missing_finish or truncated:
            # Failure still accounts for the completed request and any reported usage.
            if self.usage is None:
                _mark_request_completed_without_usage(self.response)
            else:
                self.response.usage = self.handler._build_response_usage(self.usage)
            if self.preserve_raw_usage and self.raw_usage is not None:
                _attach_raw_usage_snapshot(self.response, self.raw_usage)
            message = (
                "Chat Completions stream ended before receiving a finish_reason for choice 0."
                if missing_finish
                else "Chat Completions stream terminated with finish_reason='length' "
                "but produced no assistant text, tool call, or refusal."
            )
            error = ModelBehaviorError(message)
            if not missing_finish and self.response.usage is not None:
                error._terminal_usage = _response_usage_to_usage(self.response.usage)
            raise error
        self.handler._finalize_thinking_blocks(state)
        yield from self.handler._finish_reasoning_item(state, self.sequence)
        for indexed_part in (
            state.text_content_index_and_output,
            state.refusal_content_index_and_output,
        ):
            if indexed_part is not None:
                index, part = indexed_part
                yield ResponseContentPartDoneEvent(
                    content_index=index,
                    item_id=FAKE_RESPONSES_ID,
                    output_index=self.layout.assistant_message_output_index(state),
                    part=part,
                    type="response.content_part.done",
                    sequence_number=self.sequence.get_and_increment(),
                )
        for index, call in state.function_calls.items():
            output_index = self.layout.function_call_output_index(state, index)
            item = self.handler._function_call_item(state, call, arguments=call.arguments)
            if not state.function_call_streaming.get(index, False):
                # Missing names retain the released fallback: publish the complete call
                # and buffered arguments together before the done event.
                yield ResponseOutputItemAddedEvent(
                    item=item,
                    output_index=output_index,
                    type="response.output_item.added",
                    sequence_number=self.sequence.get_and_increment(),
                )
                yield ResponseFunctionCallArgumentsDeltaEvent(
                    delta=call.arguments,
                    item_id=FAKE_RESPONSES_ID,
                    output_index=output_index,
                    type="response.function_call_arguments.delta",
                    sequence_number=self.sequence.get_and_increment(),
                )
            yield ResponseOutputItemDoneEvent(
                item=item,
                output_index=output_index,
                type="response.output_item.done",
                sequence_number=self.sequence.get_and_increment(),
            )
        outputs: list[ResponseOutputItem] = []
        if state.reasoning_content_index_and_output:
            outputs.append(state.reasoning_content_index_and_output[1])
        outputs.extend(self.layout.function_calls_before_message(state))
        if state.text_content_index_and_output or state.refusal_content_index_and_output:
            assistant_message = self.message(completed=True)
            outputs.append(assistant_message)
            yield ResponseOutputItemDoneEvent(
                item=assistant_message,
                output_index=self.layout.assistant_message_output_index(state),
                type="response.output_item.done",
                sequence_number=self.sequence.get_and_increment(),
            )
        outputs.extend(self.layout.function_calls_after_message(state))
        final = self.response.model_copy()
        final.output = outputs
        final.usage = self.handler._build_response_usage(self.usage)
        if self.preserve_raw_usage:
            _attach_raw_usage_snapshot(final, self.raw_usage)
        if self.usage is None:
            # Do not invent zero-token usage when the provider omitted its payload.
            _mark_request_completed_without_usage(final)
        yield ResponseCompletedEvent(
            response=final,
            type="response.completed",
            sequence_number=self.sequence.get_and_increment(),
        )
