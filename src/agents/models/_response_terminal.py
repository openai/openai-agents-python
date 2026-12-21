from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal, NoReturn, get_args, get_origin

from openai import APIResponseValidationError
from openai.types.responses import (
    Response,
    ResponseCompletedEvent,
    ResponseOutputItem,
    ResponseUsage,
)
from pydantic import BaseModel, ValidationError

from ..exceptions import (
    ModelBehaviorError,
    _is_error_data_redacted,
    _mark_error_data_redacted,
    _mark_error_to_drain_stream_events,
    _raise_data_redacted_error,
)
from ..logger import log_model_action_debug, logger
from ..usage import (
    Usage,
    _chat_usage_fields,
    _requests_for_response_without_usage,
    _response_usage_to_usage,
    _token_counts,
    _usage_token_counts,
)
from ._run_context import current_model_attempt, model_text_is_filtered


def _response_output_classes() -> dict[str, type[BaseModel]]:
    """Use the same generated item union for hosted decoding and protected delivery."""
    output_union = (
        get_args(ResponseOutputItem)[0]
        if get_origin(ResponseOutputItem) is Annotated
        else ResponseOutputItem
    )
    classes: dict[str, type[BaseModel]] = {}
    for model in get_args(output_union):
        field_info = getattr(model, "model_fields", {}).get("type")
        for tag in get_args(getattr(field_info, "annotation", None)):
            if isinstance(tag, str):
                classes[tag] = model
    return classes


RESPONSE_OUTPUT_CLASSES = _response_output_classes()


async def close_model_stream(
    close: Awaitable[None],
    detach: Callable[[asyncio.Future[None]], None],
    *,
    completed: bool = False,
    failure: BaseException | None = None,
    require_clean_close: bool = False,
) -> None:
    """Keep a single close alive on caller cancellation. Never replay a failed close."""
    attempt = current_model_attempt()
    task = asyncio.ensure_future(close)
    try:
        if attempt is not None and (failure is not None or require_clean_close):
            # wait() separates cancellation of the caller from a cancelled dependency.
            # The caller may displace a previously selected failure. A close error cannot.
            await asyncio.wait((task,))
            try:
                task.result()
            except (Exception, asyncio.CancelledError):
                attempt.close_failed = True
                if failure is None:
                    error = ModelBehaviorError("The model stream failed to close.")
                    _mark_error_data_redacted(error)
                    _raise_data_redacted_error(error)
        else:
            try:
                await asyncio.shield(task)
            except Exception as error:
                if not completed:
                    raise
                log_model_action_debug(
                    logger, "Ignoring stream cleanup error after terminal event", error
                )
    except asyncio.CancelledError:
        if attempt is not None:
            attempt.close_failed = True
        detach(task)
        del close, task
        raise


def _field(value: Any, key: str) -> Any:
    return value.get(key) if isinstance(value, Mapping) else getattr(value, key, None)


def response_usage(response: Any) -> Any:
    return _field(response, "usage")


def record_provider_usage(usage: Any, *, chat: bool = False) -> None:
    """Snapshot one physical response, including a completion with no token report."""
    if (attempt := current_model_attempt()) is None:
        return
    attempt.adapter_manages_usage = True
    if usage is None:
        attempt.usage = Usage(requests=1)
    elif chat:
        attempt.usage = Usage(requests=1, **_chat_usage_fields(usage))
    else:
        attempt.usage = _response_usage_to_usage(usage)


@dataclass
class _ChatCall:
    """Stable fields of one selected tool call, before conversion."""

    kind: str | None = None
    call_id: str | None = None
    name: str | None = None
    has_arguments: bool = False

    def accept(self, call: Any, *, streamed: bool) -> None:
        kind = _field(call, "type")
        if kind is None and streamed:
            # Both converters start an untyped index as a function. Once
            # selected, later fragments can omit the discriminator.
            kind = self.kind or "function"
        if kind not in ("function", "custom") or (self.kind is not None and self.kind != kind):
            raise_invalid_response(chat=True)
        self.kind = kind
        self.call_id = _stable_chat_field(self.call_id, _field(call, "id"))
        function = _field(call, "function")
        if kind == "custom":
            if function is not None:
                raise_invalid_response(chat=True)
            return

        if _field(call, "custom") is not None:
            raise_invalid_response(chat=True)
        if function is None and streamed:
            return
        # Converters skip false values. Check the container itself before
        # treating an absent field as a continuation of an earlier fragment.
        if not (
            isinstance(function, Mapping)
            or hasattr(function, "name")
            or hasattr(function, "arguments")
        ):
            raise_invalid_response(chat=True)
        self.name = _stable_chat_field(self.name, _field(function, "name"))
        arguments = _field(function, "arguments")
        if arguments is not None:
            if not isinstance(arguments, str):
                raise_invalid_response(chat=True)
            self.has_arguments = True


def _stable_chat_field(previous: str | None, value: Any) -> str | None:
    if value is None:
        return previous
    if not isinstance(value, str) or (value and previous and previous != value):
        raise_invalid_response(chat=True)
    return value or previous


@dataclass
class ChatToolCalls:
    """Validate a single batch choice or the selected deltas of one physical stream."""

    calls: dict[int, _ChatCall] = field(default_factory=dict)
    legacy: bool = False

    def check_complete(self) -> None:
        # Streaming converters initialize arguments to "". Distinguish an
        # explicit empty string from never receiving an argument field at all.
        for call in self.calls.values():
            if call.kind == "function" and not (call.call_id and call.name and call.has_arguments):
                raise_invalid_response(chat=True)

    def check(self, part: Any, finish: str | None, *, streamed: bool) -> None:
        self.legacy |= _field(part, "function_call") is not None
        calls = _field(part, "tool_calls")
        if calls is not None and not isinstance(calls, list):
            raise_invalid_response(chat=True)
        for position, call in enumerate(calls or ()):
            index = _chat_index(_field(call, "index")) if streamed else position
            if index is None:
                raise_invalid_response(chat=True)
            self.calls.setdefault(index, _ChatCall()).accept(call, streamed=streamed)
        if self.legacy and self.calls:
            raise_invalid_response(chat=True)
        # Truncation and filtering can end a visible reply, but cannot
        # authorize a local action. Legacy calls use a different protocol.
        if finish is not None and finish not in ("tool_calls", "stop"):
            if any(call.kind == "function" for call in self.calls.values()):
                raise_invalid_response(chat=True)


def _chat_index(value: Any, *, allow_string: bool = False) -> int | None:
    # The mapping adapter accepts decimal indexes. Reject boolean and float
    # aliases before either validation or equality can treat them as integers.
    if type(value) is int and value >= 0:
        return value
    if allow_string and isinstance(value, str) and value.isascii() and value.isdecimal():
        try:
            return int(value)
        except ValueError:
            # Python can limit the length of integer strings.
            pass
    return None


def select_chat_choices(reply: Any, *, streamed: bool, normalize: bool = False) -> list[Any]:
    """Check structural indexes before mapping conversion and again before buffering."""
    choices = _field(reply, "choices")
    if not isinstance(choices, (list, tuple)) or not choices:
        return []
    if not streamed:
        # Batch consumes the first choice regardless of its position.
        index = _field(choices[0], "index")
        if index is not None and _chat_index(index, allow_string=normalize) is None:
            raise_invalid_response(chat=True)
        return [c for c in choices if _field(c, "index") == index]

    # Find the whole selected set before rejecting an invalid sibling. Its
    # position cannot change the charge for a genuine finish in this chunk.
    selected = []
    ambiguous = False
    for choice in choices:
        raw_index = _field(choice, "index")
        index = _chat_index(raw_index, allow_string=normalize)
        if index == 0:
            selected.append(choice)
        elif index is None and (normalize or raw_index == 0):
            ambiguous = True
    attempt = current_model_attempt()
    if (
        attempt is not None
        and attempt.usage is None
        and any(_field(c, "finish_reason") is not None for c in selected)
    ):
        record_provider_usage(None, chat=True)

    if ambiguous:
        raise_invalid_response(chat=True)
    if normalize:
        # A mapping converter can coerce the nested slot, too. Check it
        # before that conversion can merge two calls into one.
        for choice in selected:
            calls = _field(_field(choice, "delta"), "tool_calls")
            if isinstance(calls, (list, tuple)) and any(
                _chat_index(_field(call, "index"), allow_string=True) is None for call in calls
            ):
                raise_invalid_response(chat=True)
    return selected


def validate_chat_reply(
    reply: Any,
    *,
    require_finish_reason: bool = False,
    stream_calls: ChatToolCalls | None = None,
) -> Any:
    """Return the selected normalized choice before conversion loses wire information."""
    attempt = current_model_attempt()
    if attempt is None:
        return None
    streamed = stream_calls is not None
    usage = response_usage(reply)
    if not streamed and attempt.usage is None:
        record_provider_usage(usage, chat=True)
    choices = _field(reply, "choices")
    if choices is not None and not isinstance(choices, list):
        raise_invalid_response(usage, chat=True)
    selected = select_chat_choices(reply, streamed=streamed)
    choice = selected[0] if selected else None
    finish = _field(choice, "finish_reason")
    expected = "chat.completion.chunk" if streamed else "chat.completion"
    if (
        len(selected) > 1
        or _field(reply, "error") is not None
        or _field(reply, "object") not in (None, expected)
        or (_field(reply, "id") is not None and not isinstance(_field(reply, "id"), str))
    ):
        raise_invalid_response(usage, chat=True)
    if require_finish_reason and choice is not None and finish is None:
        raise_invalid_response(usage, chat=True)
    if finish is not None and not (
        isinstance(finish, str)
        and (
            finish in {"stop", "length", "tool_calls", "function_call", "content_filter"}
            or finish.startswith("content_filter:")
        )
    ):
        raise_invalid_response(usage, chat=True)
    part = _field(choice, "delta" if streamed else "message")
    # An absent or empty delta can carry a finish signal. A scalar or
    # sequence cannot authorize the tool fragments buffered before it.
    if part is not None and not isinstance(part, (Mapping, BaseModel)):
        raise_invalid_response(usage, chat=True)
    role = _field(part, "role")
    # A continuation delta need not repeat the role. A provider can also signal
    # a refusal without a message. A present batch message must carry its role.
    if part is not None and role != "assistant" and (not streamed or role is not None):
        raise_invalid_response(usage, chat=True)

    # Converters concatenate argument fragments and skip empty values. Validate
    # present fields first so false, [] and {} cannot become an empty string.
    for name in ("content", "refusal"):
        if (value := _field(part, name)) is not None and not isinstance(value, str):
            raise_invalid_response(usage, chat=True)
    tools = stream_calls if stream_calls is not None else ChatToolCalls()
    tools.check(part, finish, streamed=streamed)
    if not streamed:
        tools.check_complete()
    return choice


def model_failure_usage(error: BaseException | None = None) -> Usage | None:
    """Keep physical reports on early EOF, timeout and transport failure."""
    attempt = current_model_attempt()
    if attempt is not None and attempt.usage is not None:
        return attempt.usage
    usage = error._terminal_usage if isinstance(error, ModelBehaviorError) else None
    if attempt is not None and usage is not None:
        # A model can replay a failure from outside this run. Only copy known
        # counters into protected accounting and leave the original error intact.
        return _usage_token_counts(usage)
    return usage


@dataclass
class ResponseOutputFallback:
    """Reconstruct an empty response from one attempt's completed item positions.

    Wait until the provider selects this fallback before rejecting ambiguous
    positions. A populated terminal owns its own output, even when it omits a
    previously reported tool. A hosted pause consumes only the current items.
    """

    _owners: set[str] = field(default_factory=set)
    _positions: dict[int, Any] = field(default_factory=dict, repr=False)
    _delivered: set[int] = field(default_factory=set)
    _ambiguous: bool = False

    def observe(self, event: Any) -> None:
        kind = _field(event, "type")
        if kind in (
            "response.created",
            "response.in_progress",
            "response.queued",
            "response.completed",
        ):
            if (owner := _field(_field(event, "response"), "id")) is not None:
                self._owners.add(owner)
            if kind == "response.created" and (self._positions or self._delivered):
                self._ambiguous = True
        if kind != "response.output_item.done":
            return
        index = _field(event, "output_index")
        item = _field(event, "item")
        if (
            type(index) is not int
            or index < 0
            or item is None
            or index in self._delivered
            or (index in self._positions and self._positions[index] != item)
        ):
            self._ambiguous = True
            return
        self._positions[index] = item

    def check_owner(self) -> None:
        if len(self._owners) > 1:
            raise_invalid_response()

    def take(self) -> list[Any]:
        self.check_owner()
        if self._ambiguous:
            raise_invalid_response()
        items = [self._positions[index] for index in sorted(self._positions)]
        self._delivered.update(self._positions)
        self._positions.clear()
        return items


def response_event_fields(event: Any) -> tuple[Any, Any]:
    """Read the same tag and response for validation, trace and terminal selection."""
    if isinstance(event, Mapping) and model_text_is_filtered():
        return event.get("type"), event.get("response")
    return getattr(event, "type", None), getattr(event, "response", None)


def validate_response_event(
    event: Any, *, source: Literal["websocket", "transport", "hosted", "model"]
) -> None:
    """Check raw transport events, hosted physical frames or a model's logical stream."""
    attempt = current_model_attempt()
    if attempt is None:
        return
    kind, response = response_event_fields(event)
    if source != "model":
        attempt.adapter_manages_usage = True
    transport = source in ("transport", "websocket")
    if response is not None and (transport or not attempt.adapter_manages_usage):
        # A custom model can report usage without an SDK transport. Preserve
        # the latest explicit report on success, validation failure and EOF.
        report = response_usage(response)
        if report is not None:
            attempt.usage = _response_usage_to_usage(report)
            if source == "websocket" and isinstance(response, dict):
                # The decoder can coerce strings and booleans into counters.
                response["usage"] = _token_counts(report)
        elif kind == "response.completed" and attempt.usage is not None:
            # Both the adapter span and the runner read this same response.
            counts = _token_counts(attempt.usage)
            if isinstance(response, Response):
                response.usage = ResponseUsage(**counts)
            elif isinstance(response, dict):
                response["usage"] = counts
        elif (
            transport
            and attempt.usage is None
            and kind in ("response.completed", "response.failed", "response.incomplete")
        ):
            # Only a physical transport attests to an unreported request.
            record_provider_usage(None)
    if not isinstance(kind, str):
        raise_invalid_response(response_usage(response))
    # A decoder may select its class from the SSE event name while the
    # payload declares another tag. Bind both directions to the generated
    # type's literal. Raw WebSocket frames have only the payload tag.
    if isinstance(event, BaseModel) and (tag := type(event).model_fields.get("type")) is not None:
        if get_origin(tag.annotation) is Literal and kind not in get_args(tag.annotation):
            if kind in {"response.failed", "response.incomplete", "error", "response.error"}:
                raise response_terminal_failure_error(kind, response)
            raise_invalid_response(response_usage(response))
    if kind == "response.completed":
        if response is None:
            raise_invalid_response()
        check_response_status(response)
        # Transports may decode dictionaries. The runner only consumes typed
        # completions. It must never skip one and accept a subsequent write.
        if source in ("model", "transport") and (
            not isinstance(event, ResponseCompletedEvent) or not isinstance(response, Response)
        ):
            raise_invalid_response(response_usage(response))
        if source == "model" and attempt.usage is None:
            # A Chat converter may mark a request without a finish or usage
            # payload. A synthetic completion without such a marker is free.
            if requests := _requests_for_response_without_usage(response):
                attempt.usage = Usage(requests=requests)
    elif kind in ("response.created", "response.queued", "response.in_progress"):
        check_response_status(response, progress=True)


def check_response_status(response: Any, *, progress: bool = False) -> None:
    """Select explicit terminal failures before converting unused partial output."""
    status = _field(response, "status")
    # A logical completion may omit status. An explicit status must agree with
    # the envelope before the runner can act on its contents.
    if status in ("failed", "incomplete"):
        raise response_terminal_failure_error(f"response.{status}", response)
    if model_text_is_filtered():
        valid_status = ("queued", "in_progress") if progress else ("completed",)
        if status is not None and status not in valid_status:
            raise_invalid_response(response_usage(response))
        if _field(response, "error") is not None:
            raise response_terminal_failure_error("response.failed", response)
        if _field(response, "incomplete_details") is not None:
            raise response_terminal_failure_error("response.incomplete", response)
        response_id = _field(response, "id")
        if _field(response, "object") not in (None, "response") or (
            response_id is not None and not isinstance(response_id, str)
        ):
            raise_invalid_response(response_usage(response))
        # Only a genuinely empty list permits the runner to use item.done
        # events. A progress snapshot need not contain output yet.
        if not progress and not isinstance(_field(response, "output"), list):
            raise_invalid_response(response_usage(response))


def raise_invalid_response(usage: Any = None, *, chat: bool = False) -> NoReturn:
    """Report a decoded reply's charges without keeping the reply in an exception."""
    error = ModelBehaviorError(
        "The model returned a Chat response that could not be processed."
        if chat
        else "The model returned a response that could not be validated."
    )
    if usage is not None:
        error._terminal_usage = (
            Usage(requests=1, **_chat_usage_fields(usage))
            if chat
            else _response_usage_to_usage(usage)
        )
    _mark_error_data_redacted(error)
    _raise_data_redacted_error(error)


@contextmanager
def protect_response_validation() -> Iterator[None]:
    """Do not expose a decoder's raw input to retry callbacks, wrappers or callers."""
    try:
        yield
    except (ValidationError, APIResponseValidationError, json.JSONDecodeError, UnicodeDecodeError):
        if not model_text_is_filtered():
            raise
        raise_invalid_response()


@contextmanager
def protect_model_output(usage: Any = None, *, chat: bool = False) -> Iterator[None]:
    """Keep decoded replies out of conversion errors and their traceback locals."""
    try:
        yield
    except Exception as error:
        if not model_text_is_filtered() or _is_error_data_redacted(error):
            raise
        raise_invalid_response(usage, chat=chat)


def format_response_terminal_failure(
    event_type: str,
    response: Response | None,
) -> str:
    message = f"Responses stream ended with terminal event `{event_type}`."
    if response is None:
        return message

    details: list[str] = []
    status = getattr(response, "status", None)
    if status:
        details.append(f"status={status}")
    error = getattr(response, "error", None)
    if error is not None:
        details.append(f"error={error}")
    incomplete_details = getattr(response, "incomplete_details", None)
    if incomplete_details is not None:
        details.append(f"incomplete_details={incomplete_details}")

    if details:
        message = f"{message} {'; '.join(details)}."
    return message


def format_response_error_event(event_type: str, event: Any) -> str:
    message = f"Responses stream ended with terminal event `{event_type}`."
    details: list[str] = []
    code = getattr(event, "code", None)
    if code:
        details.append(f"code={code}")
    error_message = getattr(event, "message", None)
    if error_message:
        details.append(f"message={error_message}")
    param = getattr(event, "param", None)
    if param:
        details.append(f"param={param}")

    if details:
        message = f"{message} {'; '.join(details)}."
    return message


def response_terminal_failure_error(
    event_type: str,
    response: Response | None,
) -> ModelBehaviorError:
    # Both stream events and HTTP 200 terminal errors can quote the original text.
    filtered = model_text_is_filtered()
    error = ModelBehaviorError(
        format_response_terminal_failure(event_type, None if filtered else response)
    )
    if filtered:
        _mark_error_data_redacted(error)
    if (usage := response_usage(response)) is not None:
        error._terminal_usage = _response_usage_to_usage(usage)
    _mark_error_to_drain_stream_events(error)
    return error


def response_error_event_failure_error(event_type: str, event: Any) -> ModelBehaviorError:
    filtered = model_text_is_filtered()
    error = ModelBehaviorError(format_response_error_event(event_type, None if filtered else event))
    if filtered:
        _mark_error_data_redacted(error)
    _mark_error_to_drain_stream_events(error)
    return error
