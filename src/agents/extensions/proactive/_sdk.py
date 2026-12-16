"""Run fresh SDK turns without retaining the SDK's conversation state."""

from __future__ import annotations

import asyncio
import inspect
import json
import math
import sys
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AsyncExitStack, closing
from copy import deepcopy
from dataclasses import replace
from typing import Any, Literal, ParamSpec, TypeVar, cast

import httpx2
from openai import APIConnectionError, APIError, APIStatusError, APITimeoutError, BadRequestError
from openai.types.chat import ChatCompletion, ChatCompletionChunk
from openai.types.completion_usage import CompletionUsage
from openai.types.responses import (
    Response,
    ResponseCompletedEvent,
    ResponseCustomToolCall,
    ResponseFunctionShellToolCall,
    ResponseFunctionToolCall,
    ResponseOutputMessage,
)
from openai.types.responses.response_output_item import LocalShellCall, McpApprovalRequest
from openai.types.responses.response_usage import ResponseUsage
from pydantic import BaseModel, NonNegativeInt, TypeAdapter
from pydantic_core import from_json
from typing_extensions import TypedDict

from ..._httpx_compat import is_legacy_httpx_instance
from ..._tool_identity import get_function_tool_lookup_key_for_tool
from ..._tool_invocation import is_tool_invocation_type
from ...agent import Agent
from ...agent_output import AgentOutputSchemaBase
from ...exceptions import (
    _ERROR_LINKS,
    BaseExceptionGroup,
    ModelBehaviorError,
    _detach_source_exception_traceback,
    _mark_error_data_redacted,
    _protect_checked_error,
    _raise_preserving_context,
    _walk_checked_errors,
)
from ...items import (
    ItemHelpers,
    ModelResponse,
    TResponseInputItem,
    _has_valid_tool_input,
    _output_item_is_incomplete,
    _response_is_incomplete,
    _tool_inputs,
)
from ...lifecycle import RunHooks
from ...memory import SQLiteSession
from ...model_settings import ModelSettings
from ...models._retry_runtime import (
    parse_retry_after_ms,
    parse_retry_after_value,
)
from ...models._run_context import (
    client_stream_response,
    matches_model_request,
    set_model_response_check,
    traceback_has_model_request,
)
from ...models.chatcmpl_helpers import ChatCmplHelpers
from ...models.chatcmpl_stream_handler import ChatCmplStreamHandler
from ...models.interface import Model
from ...result import RunResult, RunResultStreaming
from ...run import Runner
from ...run_config import CallModelData, ModelInputData, RunConfig
from ...run_context import RunContextWrapper
from ...run_internal.guardrails import current_checked_run, raise_if_input_guardrail_rejected
from ...run_internal.model_provider_lifecycle import (
    _close_runner_owned_model_provider,
    _normalize_run_config_for_runner,
)
from ...run_internal.model_retry import _is_httpx_network_error
from ...run_internal.tool_execution import is_apply_patch_name
from ...run_internal.turn_preparation import _CheckedModelInput, _has_opaque_history
from ...run_internal.turn_resolution import _collect_program_parent_state
from ...sandbox import SandboxAgent
from ...tool import ApplyPatchTool, CustomTool, FunctionTool, LocalShellTool, Tool
from ...usage import (
    _REQUEST_WITHOUT_USAGE_ATTR,
    Usage,
    _attach_normalized_usage,
    _requests_for_response_without_usage,
    _response_usage_to_usage,
    _usage_delta,
)
from ._edits import Proposals, TurnFilter
from .types import Conflict, TurnRejected, invalid_input, utf8

T = TypeVar("T", bound=BaseModel)
_Output = TypeVar("_Output")
_P = ParamSpec("_P")


class _ThinkingBlock(TypedDict, total=False):
    thinking: str
    signature: str


class _ChatCall(TypedDict, total=False):
    type: Literal["function"] | None
    extra_content: dict[str, Any] | None


class _ChatMessage(TypedDict, total=False):
    """Provider fields consumed or discarded by the Chat converter."""

    phase: Literal["final_answer"] | None
    reasoning_content: str | None
    thinking_blocks: list[_ThinkingBlock] | None
    tool_calls: list[_ChatCall] | None
    function_call: None
    audio: None


_CHAT_MESSAGE = TypeAdapter(_ChatMessage)


class _CacheWriteCounts(BaseModel):
    """Older supported clients return these counters as an untyped extra field."""

    ttl_12h_tokens: NonNegativeInt
    ttl_30m_tokens: NonNegativeInt


def _check_token_counts(usage: BaseModel) -> None:
    # The client accepts negative integers. Check declared counts only: a
    # provider can also report metadata such as a list of special_tokens.
    for name in type(usage).model_fields:
        value = getattr(usage, name)
        if isinstance(value, BaseModel):
            _check_token_counts(value)
        elif name.endswith("_tokens") and value is not None and value < 0:
            raise ValueError("Invalid token count")


_REQUEST_USAGE_FIELDS = ("_agents_sdk_request_usages", "_agents_sdk_request_count")


def _fill_usage_defaults(usage: dict[str, Any]) -> None:
    # Aggregate request accounting belongs to SDK adapters. Their private
    # attributes never appear in the serialized provider usage.
    if any(field in usage for field in _REQUEST_USAGE_FIELDS):
        raise TurnRejected("The provider returned reserved usage fields.")
    # Accept the same null counts as the SDK. Rebuilding usage would discard
    # nested details that preserve_raw_usage can serialize later.
    for key in (
        "input_tokens",
        "output_tokens",
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
    ):
        if key in usage and usage[key] is None:
            usage[key] = 0
    for field, defaults in (
        ("input_tokens_details", {"cached_tokens": 0, "cache_write_tokens": 0}),
        ("output_tokens_details", {"reasoning_tokens": 0}),
    ):
        if field not in usage:
            continue
        details = usage[field]
        if details is None:
            usage[field] = defaults
        elif isinstance(details, dict):
            for key in defaults:
                if details.get(key) is None:
                    details[key] = 0


def _check_chat_choices(response: ChatCompletion | ChatCompletionChunk) -> str | None:
    """Validate choice identity and return the selected finish reason, if known."""
    choices = getattr(response, "choices", None)
    if not isinstance(choices, list) or getattr(response, "error", None) is not None:
        return None
    direct = isinstance(response, ChatCompletion)
    indexes: set[int] = set()
    selected = None
    for choice in choices:
        index = getattr(choice, "index", None)
        if type(index) is not int or index < 0 or index in indexes:
            raise TurnRejected("The provider returned invalid choice indexes.")
        indexes.add(index)
        if selected is None and (direct or index == 0):
            selected = choice
    if selected is None:
        return None
    reason = getattr(selected, "finish_reason", None)
    if ChatCmplHelpers.content_filter_refusal(reason, recognize_extended_content_filter=True):
        return "content_filter"
    message = getattr(selected, "message" if direct else "delta", None)
    if not isinstance(message, BaseModel) or not isinstance(reason, str):
        return None
    return reason if reason in ("stop", "length", "tool_calls", "function_call") else None


def _has_complete_response(response: Response) -> bool:
    return (
        not _response_is_incomplete(response)
        and isinstance(getattr(response, "id", None), str)
        and bool(response.id.strip())
        and isinstance(getattr(response, "output", None), list)
    )


def _reported_usage(response: Response | ChatCompletion | ChatCompletionChunk) -> Usage | None:
    """Validate counters independently. The provider may report usage on invalid output."""
    raw = getattr(response, "usage", None)
    if raw is None:
        # Preserve an adapter's completed request if a later check or read fails.
        # A same-named field in the provider payload lives in Pydantic extras.
        if (
            isinstance(response, Response)
            and _REQUEST_WITHOUT_USAGE_ATTR in vars(response)
            and _has_complete_response(response)
        ):
            return Usage(requests=_requests_for_response_without_usage(response))
        return None
    try:
        data = raw.model_dump(warnings=False)
        _fill_usage_defaults(data)
        if not isinstance(response, Response):
            chat = CompletionUsage.model_validate(data, strict=True)
            _check_token_counts(chat)
            return _response_usage_to_usage(ChatCmplStreamHandler._build_response_usage(chat))

        report = ResponseUsage.model_validate(data, strict=True)
        _check_token_counts(report)
        # An adapter can attach an aggregate or a per-request breakdown outside
        # the wire payload. Keep that snapshot instead of normalizing it away.
        if any(field in vars(raw) for field in _REQUEST_USAGE_FIELDS):
            return _response_usage_to_usage(raw)
        usage = _response_usage_to_usage(report)

        # Only counters may enter a retry error, parent usage or a span. Keep the raw
        # provider record available separately when the caller explicitly requests it.
        counters = _usage_delta(Usage(), usage)
        writes = getattr(usage.input_tokens_details, "cache_write_tokens_details", None)
        if writes is not None:
            if isinstance(writes, BaseModel):
                counts = writes.model_dump(include={"ttl_12h_tokens", "ttl_30m_tokens"})
                writes = type(writes).model_validate(counts, strict=True)
            else:
                writes = _CacheWriteCounts.model_validate(writes, strict=True)
            counters.input_tokens_details = counters.input_tokens_details.model_copy(
                update={"cache_write_tokens_details": writes}
            )
        _attach_normalized_usage(raw, counters)
        return counters
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        raise TurnRejected("The provider returned invalid token usage.") from None


def _terminal_rejection(response: object) -> TurnRejected:
    error = TurnRejected("The model returned an incomplete response.")
    if isinstance(response, Response):
        try:
            error._terminal_usage = _reported_usage(response)
        except TurnRejected as invalid:
            return invalid
    return error


def _transport_error(error: Exception) -> Exception:
    """Keep retry signals without retaining the actual URL, headers, body or request."""
    request = httpx2.Request("POST", "/")
    safe: Exception
    if isinstance(error, (APIStatusError, httpx2.HTTPStatusError)) or is_legacy_httpx_instance(
        error, "HTTPStatusError"
    ):
        headers: dict[str, str] = {}
        source = cast(APIStatusError | httpx2.HTTPStatusError, error).response
        original = source.headers
        hint = original.get("x-should-retry", "").strip().lower()
        if hint in ("true", "false"):
            headers["x-should-retry"] = hint
        delay = parse_retry_after_ms(original.get("retry-after-ms"))
        if delay is None:
            delay = parse_retry_after_value(original.get("retry-after"))
        if delay is not None and math.isfinite(delay):
            headers["retry-after"] = str(delay)
        response = httpx2.Response(source.status_code, request=request, headers=headers)
        locked = isinstance(error, BadRequestError) and error.code == "conversation_locked"
        error_type = (
            type(error)
            if isinstance(error, APIStatusError) and type(error).__init__ is APIStatusError.__init__
            else APIStatusError
        )
        safe = error_type(
            f"Model request failed with HTTP status {response.status_code}.",
            response=response,
            body={"code": "conversation_locked"} if locked else None,
        )
    elif isinstance(error, (APITimeoutError, httpx2.TimeoutException)) or is_legacy_httpx_instance(
        error, "TimeoutException"
    ):
        safe = APITimeoutError(request)
    elif _is_httpx_network_error(error) or (
        # The client can wrap an invalid response body as a connection failure.
        isinstance(error, APIConnectionError)
        and not isinstance(error.__cause__, httpx2.DecodingError)
        and not is_legacy_httpx_instance(error.__cause__, "DecodingError")
    ):
        safe = APIConnectionError(request=request)
    else:
        safe = TurnRejected("The provider returned an invalid response.")
    _mark_error_data_redacted(safe)
    return safe


class _AbortTurn(TurnRejected):
    """Stop the entire turn even when a nested tool has a failure formatter."""


class SnapshotCheck:
    """A failed read or pending approval invalidates the turn for all its tasks."""

    def __init__(self, read: Callable[[], None] | None):
        self._read = read
        self._cancelled = False
        self._failure: Literal["approval", "conflict", "read"] | None = None
        self._renewal_failure: str | None = None

    async def run(
        self, call: Callable[_P, Awaitable[_Output]], /, *args: _P.args, **kwargs: _P.kwargs
    ) -> _Output:
        """Own cancellation even if a callback catches it and returns a fallback."""

        async def invoke() -> tuple[_Output] | BaseException:
            # A new task keeps retry errors separate from the caller's active exception.
            # Return failures to the owner: asyncio otherwise stops the event loop on
            # SystemExit or KeyboardInterrupt before the owner can release its lease.
            try:
                return (await call(*args, **kwargs),)
            except BaseException as error:
                return error

        task = asyncio.create_task(invoke())
        cancellation = None
        while not task.done():
            try:
                await asyncio.wait({task})
            except asyncio.CancelledError as error:
                # Stop new dispatches before asking the child to clean up.
                self._cancelled = True
                if cancellation is None:
                    cancellation = error
                task.cancel(*error.args)

        result = task.result()
        if isinstance(result, BaseException):
            if cancellation is None or not isinstance(result, Exception):
                _raise_preserving_context(result)
            _protect_checked_error(result, caller=sys.exc_info()[1])
            raise cancellation
        if cancellation is not None:
            raise cancellation
        return result[0]

    def require_active(self) -> None:
        if self._cancelled:
            raise asyncio.CancelledError
        if self._failure == "approval":
            raise _AbortTurn("The run needs approval.")
        if self._failure == "conflict":
            raise Conflict("Could not verify the current turn.")
        if self._failure == "read":
            raise _AbortTurn("Could not verify the current turn.")
        if self._renewal_failure is not None:
            raise _AbortTurn(self._renewal_failure)

    def on_renewal_failure(self, message: str) -> None:
        self._renewal_failure = self._renewal_failure or message

    def check_tool_error(self, error: BaseException) -> None:
        # A parent can handle a child guardrail failure, but a failed renewal
        # stops the entire turn. Preserve the original error for its caller.
        raise_if_input_guardrail_rejected()
        _protect_checked_error(error)
        if self._renewal_failure is not None or isinstance(error, (_AbortTurn, Conflict)):
            _raise_preserving_context(error)

    def on_pending_approval(self) -> None:
        # A timeout or sibling failure can prevent the child from returning a result.
        self._failure = self._failure or "approval"

    def check_agent_tool_result(self, result: RunResult | RunResultStreaming) -> None:
        if result.interruptions:
            self.on_pending_approval()
        self.require_active()
        _check_result(result)

    def _verify_now(self) -> None:
        self.require_active()
        if self._read is None:
            return
        try:
            self._read()
        except Conflict:
            self._failure = "conflict"
            raise
        except (Exception, asyncio.CancelledError):
            # A synchronous clock can fail with cancellation. Remember only
            # the failure kind, never an exception carrying private data.
            self._failure = "read"
        self.require_active()

    async def verify(self) -> None:
        self.require_active()
        if self._read is not None:
            await asyncio.to_thread(self._verify_now)
            # A sibling can fail after this worker returns but before we resume.
            self.require_active()

    async def before_dispatch(self) -> None:
        await self.verify()
        raise_if_input_guardrail_rejected()

    def before_worker(self) -> None:
        self._verify_now()


class _ProviderCheck:
    """Track one attempt. Chat can report usage separately from the last output delta."""

    usage: Usage | None = None
    response_completed = False
    retry_blocked = False
    websocket_response_started = False

    def __init__(self, checks: SnapshotCheck):
        self._checks = checks
        self._response_id: str | None = None
        self._chat_completion_id: str | None = None
        self._chat_fields: dict[tuple[int, str], str] = {}

    async def before_send(self) -> None:
        try:
            await self._checks.before_dispatch()
        except BaseException:
            # A timeout during local validation also precedes dispatch.
            self.retry_blocked = True
            raise

    def protect_http_error(self, error: BaseException, requests: tuple[object, ...]) -> None:
        """Keep application exceptions, replacing only this send's HTTP errors."""

        def is_http_error(exc: BaseException) -> bool:
            return isinstance(exc, (APIError, httpx2.HTTPError)) or is_legacy_httpx_instance(
                exc, "HTTPError"
            )

        def matches(source: Any) -> bool:
            try:
                candidate = source.request
            except RuntimeError:
                # HTTPX raises if it has not attached a request.
                return False
            return matches_model_request(candidate, requests)

        def belongs_to_request(exc: BaseException) -> bool:
            if not is_http_error(exc):
                # Interrupted cleanup can keep a parser error (and its raw
                # event) as a cause, implicit context or task group member.
                origin = exc.__traceback__
                return (
                    origin is not None
                    and (response := client_stream_response(origin.tb_frame)) is not None
                    and matches(response)
                )
            # A redirect can replace the POST with a GET. Errors raised after
            # send returns still carry the original request in response history.
            response = getattr(exc, "response", None)
            return matches(exc) or any(matches(hop) for hop in getattr(response, "history", ()))

        if isinstance(error, Exception) and belongs_to_request(error):
            raise _transport_error(error) from None

        # Task groups have immutable children. Build replacements from the
        # leaves up, then repair mutable links, which can contain cycles.
        parents: list[BaseException] = []
        safe: dict[int, BaseException] = {}
        for source, children, linked in _walk_checked_errors(error):
            if isinstance(source, Exception) and belongs_to_request(source):
                safe[id(source)] = _transport_error(source)
                continue
            if linked and traceback_has_model_request(source, requests):
                _detach_source_exception_traceback(source)
            parents.append(source)
            if children and any(safe[id(child)] is not child for child in children):
                assert isinstance(source, BaseExceptionGroup)
                safe[id(source)] = BaseExceptionGroup.derive(
                    source, [safe[id(child)] for child in children]
                )
            else:
                safe[id(source)] = source

        for source in parents:
            parent = safe[id(source)]
            for link in _ERROR_LINKS:
                child = link.__get__(source, type(source))
                if child is None or (parent is source and safe[id(child)] is child):
                    continue
                if is_http_error(child) and (
                    isinstance(parent, asyncio.CancelledError) or is_http_error(parent)
                ):
                    link.__set__(parent, None)
                else:
                    link.__set__(parent, safe[id(child)])
            if parent is not source:
                parent.__suppress_context__ = source.__suppress_context__
        if safe[id(error)] is not error:
            _raise_preserving_context(safe[id(error)])

    def _stream_id(self, expected: str | None, value: object) -> str:
        if (
            not isinstance(value, str)
            or not value.strip()
            or (expected is not None and value != expected)
        ):
            # A mixed stream cannot establish whether the original request finished.
            self.retry_blocked = True
            raise TurnRejected("Inconsistent streamed response ID.")
        return value

    def check_stream_id(self, event: object) -> None:
        if (identity := getattr(event, "response_id", None)) is not None:
            self._response_id = self._stream_id(self._response_id, identity)
        if isinstance(response := getattr(event, "response", None), Response):
            self._response_id = self._stream_id(self._response_id, getattr(response, "id", None))

    def _record_usage(self, response: Response | ChatCompletion | ChatCompletionChunk) -> None:
        try:
            usage = _reported_usage(response)
        except TurnRejected:
            # Invalid counters do not erase a confirmed request or an earlier report.
            if isinstance(response, Response):
                completed = self.response_completed and _has_complete_response(response)
            else:
                reason = _check_chat_choices(response)
                completed = reason is not None
                if reason in ("stop", "tool_calls", "content_filter"):
                    self.response_completed = True
            if completed and self.usage is None:
                self.usage = Usage(requests=1)
            raise
        if usage is not None and (self.usage is None or response.usage is not None):
            self.usage = usage

    def __call__(self, response: object) -> None:
        if isinstance(response, Exception) and (
            isinstance(response, (APIStatusError, APIConnectionError))
            or _is_httpx_network_error(response)
        ):
            raise _transport_error(response) from None
        try:
            if isinstance(response, ResponseCompletedEvent):
                # Custom streams can bypass the native response check. Validate a
                # wrapper's report too, without replacing the adapter's own counters.
                self.response_completed = True
                if self.usage is None:
                    self._record_usage(response.response)
                else:
                    _reported_usage(response.response)
                return
            if isinstance(response, ChatCompletionChunk):
                # Chat's wire ID is distinct from the Responses placeholder used by the converter.
                self._chat_completion_id = self._stream_id(
                    self._chat_completion_id, getattr(response, "id", None)
                )
            if isinstance(response, (Response, ChatCompletion, ChatCompletionChunk)):
                self._record_usage(response)
            if isinstance(response, (ChatCompletion, ChatCompletionChunk)):
                if _check_chat_choices(response) and self.usage is None:
                    self.usage = Usage(requests=1)
            _check_provider_response(response)
            if isinstance(response, ChatCompletionChunk):
                self._check_chat_chunk(response)
        except TurnRejected as error:
            if error._terminal_usage is None:
                error._terminal_usage = self.usage
            else:
                self.usage = error._terminal_usage
            raise
        except (AttributeError, TypeError, ValueError):
            raise TurnRejected("The provider returned an invalid response.") from None

    def _check_chat_chunk(self, chunk: ChatCompletionChunk) -> None:
        # The Chat converter consumes only choice zero. A filtered choice can omit its delta.
        for choice in chunk.choices:
            if choice.index != 0:
                continue
            delta = getattr(choice, "delta", None)
            if self.response_completed and ChatCmplStreamHandler._delta_has_passthrough_output(
                delta
            ):
                raise TurnRejected("The provider sent output after finishing the choice.")
            if choice.finish_reason is not None:
                # A transport failure while reading the usage trailer can still
                # follow a complete answer, even when a wrapper buffered it.
                self.response_completed = True
            if delta is None:
                continue
            for call in delta.tool_calls or ():
                # A fragment can omit or repeat the identity of the call it extends.
                name = call.function.name if call.function else None
                for field, value in (("id", call.id), ("name", name)):
                    if value and self._chat_fields.setdefault((call.index, field), value) != value:
                        raise TurnRejected("Inconsistent streamed tool call.")


# Chat forwards call.id and function.name. It cannot represent a qualified
# Responses target or a second caller or approval identity.
_CHAT_TOOL_QUALIFIERS = (
    "approval_request_id",
    "call_id",
    "caller",
    "caller_id",
    "container_id",
    "environment",
    "execution",
    "namespace",
    "server_label",
)


def _check_provider_response(response: object, *, tools: list[Tool] | None = None) -> None:
    # Provider clients can construct unchecked objects. Keep Python values
    # until the strict encoding check. JSON-mode dumps can turn infinity into null.
    try:
        if isinstance(response, ModelBehaviorError):
            raise TurnRejected("The model returned an incomplete response.")
        if not isinstance(response, BaseModel):
            raise TurnRejected("The provider returned an invalid response.")
        if isinstance(response, Response) and _response_is_incomplete(response):
            raise TurnRejected("The model returned an incomplete response.")
        event = getattr(response, "type", None)
        if event in ("response.failed", "response.incomplete"):
            error = _terminal_rejection(getattr(response, "response", None))
            error._response_terminal_event = True
            raise error
        if event in ("error", "response.error"):
            raise TurnRejected("The model returned an incomplete response.")
        data = response.model_dump(by_alias=True, warnings=False)
        # The client takes this private attribute from the transport. A body
        # field with the same name can reach ModelResponse through a stream.
        if isinstance(response, (Response, ChatCompletion, ChatCompletionChunk)) and (
            "_request_id" in data
        ):
            raise TurnRejected("The provider returned an invalid request ID.")
        usage = data.get("usage")
        if isinstance(response, (Response, ChatCompletion, ChatCompletionChunk)) and isinstance(
            usage, dict
        ):
            _fill_usage_defaults(usage)
        if isinstance(response, (ChatCompletion, ChatCompletionChunk)):
            if data.get("error") is not None:
                raise TurnRejected("The provider reported an error.")
            # The Chat converter skips legacy and custom calls. Losing one
            # could turn accompanying progress text into a final answer.
            field = "message" if isinstance(response, ChatCompletion) else "delta"
            if isinstance(response, ChatCompletion) and not response.choices:
                raise TurnRejected("The provider returned no choices.")
            for choice in data["choices"]:
                # Some endpoints omit the message or delta for a filtered choice.
                # Normalize only this copy. The adapter decides whether to synthesize a refusal.
                reason = choice.get("finish_reason")
                if (
                    ChatCmplHelpers.content_filter_refusal(
                        reason, recognize_extended_content_filter=True
                    )
                    is not None
                ):
                    reason.encode("utf-8")
                    choice["finish_reason"] = "content_filter"
                    if choice.get(field) is None:
                        choice[field] = {"role": "assistant"} if field == "message" else {}
                _CHAT_MESSAGE.validate_python(choice[field], strict=True)
                for call in choice[field].get("tool_calls") or ():
                    # Chat conversion retains only function.arguments. A delta
                    # may omit it but must never supply a competing input.
                    function = call.get("function") or {}
                    if _tool_inputs(call) or _tool_inputs(function) - {"arguments"}:
                        raise TurnRejected("The model returned an invalid tool input.")
                    if (
                        call.get("name") is not None
                        or function.get("id") is not None
                        or any(
                            source.get(key) is not None
                            for source in (call, function)
                            for key in _CHAT_TOOL_QUALIFIERS
                        )
                    ):
                        raise TurnRejected("The model returned an unsupported Chat tool target.")
        validated = type(response).model_validate(data, strict=True)
        if tools is not None and is_tool_invocation_type(event):
            # Accept one input from the declared tool schema. Approval metadata
            # must describe the same input the tool will receive.
            if not _has_valid_tool_input(response, data):
                raise TurnRejected("The model returned an invalid tool input.")
            if isinstance(validated, (LocalShellCall, ResponseFunctionShellToolCall)):
                # Use the declared action fields. Some providers add a type tag.
                extras = validated.action.model_extra or {}
                if any(
                    value is not None and (key, value) != ("type", "shell_command")
                    for key, value in extras.items()
                ):
                    raise TurnRejected("The model returned an invalid shell action.")
                if isinstance(validated, LocalShellCall):
                    if not any(isinstance(tool, LocalShellTool) for tool in tools):
                        raise TurnRejected("A local shell call requires a local shell tool.")
                    action = validated.action
                    if (
                        not action.command
                        or not action.command[0]
                        or (action.timeout_ms is not None and action.timeout_ms < 0)
                    ):
                        raise TurnRejected("The model returned an invalid local shell action.")
        if tools is not None and isinstance(
            response, (ResponseFunctionToolCall, McpApprovalRequest)
        ):
            # A streamed item can carry partial arguments before the terminal
            # event reports usage. Parse nested JSON only on the assembled response.
            call_id = (
                response.call_id if isinstance(response, ResponseFunctionToolCall) else response.id
            )
            if not call_id.strip() or not response.name.strip():
                raise TurnRejected("The model returned an invalid tool invocation.")
            arguments = from_json(response.arguments.encode("utf-8"), allow_inf_nan=False)
            if not isinstance(arguments, dict):
                raise TurnRejected("The model returned non-object tool arguments.")
            # Keep the parser's depth and Unicode checks, but let the strict
            # encoder below see numbers hidden by a later key in the same object.
            data["arguments"] = json.loads(response.arguments, object_pairs_hook=tuple)
        elif tools is not None and isinstance(response, ResponseCustomToolCall):
            # The SDK consumes editor input as JSON. Registered custom tools own their
            # input format and can accept plain text, including non-JSON patch formats.
            editor = next((tool for tool in tools if isinstance(tool, ApplyPatchTool)), None)
            if is_apply_patch_name(response.name, editor) and not any(
                isinstance(tool, CustomTool) and tool.name == response.name for tool in tools
            ):
                payload = from_json(response.input.encode("utf-8"), allow_inf_nan=False)
                if not isinstance(payload, dict) or (
                    ("operation" in payload or "operations" in payload) and len(payload) != 1
                ):
                    raise TurnRejected("The model returned invalid editor input.")
                data["input"] = json.loads(response.input, object_pairs_hook=tuple)
        json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        raise TurnRejected("The provider returned an invalid response.") from None


def _check_response(response: ModelResponse, tools: list[Tool]) -> None:
    if response._provider_incomplete:
        raise TurnRejected("The model returned an incomplete response.")

    for item in response.output:
        _check_provider_response(item, tools=tools)
        if _output_item_is_incomplete(item):
            raise TurnRejected("The model returned an incomplete response.")


def _plain_text_output(agent: Agent[Any]) -> bool:
    output_type = agent.output_type
    return (
        output_type is None
        or output_type is str
        or (isinstance(output_type, AgentOutputSchemaBase) and output_type.is_plain_text())
    )


def _check_final_message(message: ResponseOutputMessage) -> None:
    if message.phase == "commentary":
        raise TurnRejected("The run ended with an intermediate message.")


def _check_result(result: RunResult | RunResultStreaming, *, require_text: bool = False) -> None:
    if result.interruptions:
        raise _AbortTurn("The run needs approval.")
    # A host can turn a guardrail rejection into an ordinary final message.
    if (
        any(r.output.tripwire_triggered for r in result.input_guardrail_results)
        or any(r.output.tripwire_triggered for r in result.output_guardrail_results)
        or any(r.output.behavior["type"] != "allow" for r in result.tool_input_guardrail_results)
        or any(r.output.behavior["type"] != "allow" for r in result.tool_output_guardrail_results)
    ):
        raise TurnRejected("A guardrail blocked the run.")

    programs, completed = _collect_program_parent_state(result.new_items)
    if programs - completed:
        raise TurnRejected("The run did not finish all programs.")

    output = result.final_output
    last = result.raw_responses[-1].output if result.raw_responses else []
    message = next((item for item in reversed(last) if item.type == "message"), None)

    # A nonblank structured answer can validate to None or "". A missing
    # message must never make Agent.as_tool fall back to earlier output.
    if output is None or (isinstance(output, str) and not output.strip()):
        if (
            require_text
            or _plain_text_output(result.last_agent)
            or message is None
            or not (ItemHelpers.extract_text(message) or "").strip()
            or any(item.type == "function_call" for item in last)
        ):
            raise TurnRejected("The run did not return an answer.")

    # Hooks can switch to a tool result and restore the agent's settings
    # before Runner returns. Require the foreground model message itself.
    if require_text and (
        message is None
        or ItemHelpers.extract_text(message) != output
        or any(item.type == "function_call" for item in last)
    ):
        raise TurnRejected("The run did not end with a model answer.")


def _completed_output(result: RunResult, expected: type[_Output]) -> _Output:
    _check_result(result, require_text=expected is str)
    output = result.final_output
    if not isinstance(output, expected):
        raise TurnRejected("The run did not return a complete output of the expected type.")
    return output


def _check_local_agent(agent: Agent[Any]) -> None:
    if agent.handoffs:
        raise invalid_input("Assistant turns do not support handoffs.")
    if isinstance(agent, SandboxAgent):
        raise invalid_input("Assistant turns do not support sandbox sessions.")


def _check_text_run(
    agent: Agent[Any], text: str, tools: list[FunctionTool], config: RunConfig
) -> None:
    if not isinstance(text, str):
        raise TypeError("Start a fresh turn with a text message.")
    _check_local_agent(agent)
    if config.sandbox is not None:
        raise invalid_input("Assistant turns do not support sandbox sessions.")
    if not _plain_text_output(agent):
        raise invalid_input("Assistant turns require a text output type.")
    if agent.tool_use_behavior != "run_llm_again":
        raise invalid_input("A tool result cannot be the final assistant message.")

    reserved = {get_function_tool_lookup_key_for_tool(tool) for tool in agent.tools}
    for tool in tools:
        if get_function_tool_lookup_key_for_tool(tool) in reserved:
            raise invalid_input(f"Reserved tool name '{tool.name}' is already in use.")


def _storage_settings(settings: ModelSettings) -> ModelSettings:
    # Provider adapters merge these overrides in different orders. Resolve the
    # choice once on copies so null cannot replace False on the wire.
    args = dict(settings.extra_args or {})
    body = settings.extra_body
    nested = args.pop("extra_body", None)
    if nested is not None:
        if body is not None:
            raise invalid_input("Supply extra_body only once.")
        body = nested
    if body is not None and not isinstance(body, Mapping):
        raise invalid_input("Assistant requests require a mapping for extra_body.")
    fields = dict(body) if body is not None else {}
    if "multi_agent" in args or "multi_agent" in fields:
        raise invalid_input("Assistant turns do not support hosted multi-agent orchestration.")
    if "stream" in args or "stream" in fields:
        raise invalid_input("The runner selects the stream mode for assistant turns.")
    store = settings.store
    for override in (args.pop("store", None), fields.pop("store", None)):
        if override is None:
            continue
        if not isinstance(override, bool) or (store is not None and override is not store):
            raise invalid_input("Supply one consistent boolean value for store.")
        store = override
    return replace(
        settings, store=store is True, extra_args=args or None, extra_body=fields or None
    )


def _prepare_settings(model: Model, settings: ModelSettings, tools: list[Tool]) -> ModelSettings:
    for tool in tools:
        if isinstance(tool, FunctionTool):
            if tool._agent_tool_has_history:
                raise invalid_input("Agent tools cannot bind external history.")
            if isinstance(tool._agent_instance, Agent):
                _check_local_agent(tool._agent_instance)
            resolve = tool._resolve_agent_tool_run_config
            if resolve is not None and resolve(None) is not None:
                raise invalid_input("Agent tools must inherit the assistant's run config.")

    try:
        model._validate_checked_request()
    except ValueError as error:
        _mark_error_data_redacted(error)
        raise
    return _storage_settings(settings)


def _checked(
    data: ModelInputData,
    checks: SnapshotCheck,
    observe: Callable[[list[TResponseInputItem]], None] | None = None,
    *,
    tool_free: bool = False,
) -> ModelInputData:
    if not isinstance(data, ModelInputData):
        return data

    async def before_attempt(
        items: list[TResponseInputItem], settings: ModelSettings
    ) -> _ProviderCheck:
        await checks.before_dispatch()
        if _has_opaque_history(items, settings):
            raise invalid_input("Assistant turns require local history and SDK-managed input.")
        check = _ProviderCheck(checks)
        set_model_response_check(settings, check)
        if observe is not None:
            observe(items)
        return check

    async def check_response(response: ModelResponse, tools: list[Tool]) -> None:
        _check_response(response, tools)
        if tool_free and any(
            item.type not in ("message", "reasoning", "compaction") for item in response.output
        ):
            raise TurnRejected("A summary or scheduled decision cannot call tools.")
        await checks.before_dispatch()

    return _CheckedModelInput(
        ItemHelpers.input_to_new_input_list(data.input),
        data.instructions,
        _prepare_settings,
        before_attempt,
        check_response,
        _terminal_rejection,
    )


def _user_text(item: TResponseInputItem) -> str | None:
    if not isinstance(item, Mapping) or item.get("role") != "user":
        return None
    if item.get("type") not in (None, "message"):
        return None
    content = item.get("content")
    if isinstance(content, list) and len(content) == 1:
        part = content[0]
        if isinstance(part, Mapping) and part.get("type") == "input_text":
            content = part.get("text")
    return content if isinstance(content, str) else None


def _track_message(
    items: list[TResponseInputItem], text: str, position: int | None
) -> Callable[[list[TResponseInputItem]], int | None]:
    """Follow one user message by its slot from the end, even after prepending context."""
    # Keep every original reference. The callback may change an older item to match
    # the new text, mutate the current item in place, or reorder the list itself.
    original = list(reversed(items))
    sequence = [_user_text(item) for item in original]

    def locate(result: list[TResponseInputItem]) -> int | None:
        if position is None or position >= len(original) or sequence[position] != text:
            return None
        current = original[position]
        if _user_text(current) != text:
            return None
        remaining = list(reversed(result))
        for i, item in enumerate(remaining):
            if item is current:
                return i
        # A normalizer may copy the request or change its wire representation.
        # Credit a copy only when the full text sequence is unchanged and the
        # other identical occurrences are still identifiable in their own slots.
        if [_user_text(item) for item in remaining] != sequence:
            return None
        if any(remaining[position] is old for old in original):
            return None
        if any(
            remaining[i] is not old
            for i, old in enumerate(original)
            if i != position and sequence[i] == text
        ):
            return None
        return position

    return locate


def _turn_filter(
    apply: Callable[[CallModelData[Any]], Awaitable[ModelInputData]],
    checks: SnapshotCheck,
    is_foreground: Callable[[object], bool],
    proposals: Proposals | None,
) -> TurnFilter:
    return TurnFilter(
        apply=apply,
        check_agent_tool_result=checks.check_agent_tool_result,
        before_dispatch=checks.before_dispatch,
        before_worker=checks.before_worker,
        check_tool_error=checks.check_tool_error,
        on_renewal_failure=checks.on_renewal_failure,
        on_pending_approval=checks.on_pending_approval,
        check_final_message=_check_final_message,
        is_foreground=is_foreground,
        proposals=proposals,
    )


async def run_text(
    agent: Agent[Any],
    text: str,
    *,
    history: list[TResponseInputItem],
    session_id: str,
    view: dict[str, Any],
    tools: list[FunctionTool],
    checks: SnapshotCheck,
    proposals: Proposals | None = None,
    context: Any = None,
    hooks: RunHooks[Any] | None = None,
    run_config: RunConfig | dict[str, Any] | None = None,
    max_turns: int = 10,
) -> tuple[str, bool]:
    """Return the answer and whether the original text reached the foreground model."""
    async with AsyncExitStack() as stack:
        config, owns_provider = _normalize_run_config_for_runner(run_config)
        if owns_provider:
            stack.push_async_callback(_close_runner_owned_model_provider, config.model_provider)
        _check_text_run(agent, text, tools, config)
        host_tools = tuple(agent.tools)
        turn_agent = agent.clone(tools=[*host_tools, *tools])
        app_filter = config.call_model_input_filter
        combine = config.session_input_callback
        payload = json.dumps({"untrusted_data": view}, ensure_ascii=False, allow_nan=False)
        current: int | None = 0
        combined_size: int | None = None
        reusable: bool | None = None
        owner: object | None = None

        def is_foreground(candidate: object) -> bool:
            return candidate is turn_agent and owner is not None and current_checked_run() is owner

        def original_tool_owner(candidate: object, tool: Tool) -> Agent[Any] | None:
            # Hooks can add their own tools to the clone. Only copied functions have two owners.
            if is_foreground(candidate) and any(original is tool for original in host_tools):
                return agent
            return None

        async def track_input(
            old: list[TResponseInputItem], new: list[TResponseInputItem]
        ) -> list[TResponseInputItem]:
            nonlocal current, combined_size
            # The session read can yield to an editor. Guard history before
            # the app merges it and again before input guardrails receive it.
            await checks.verify()
            if combine is None:
                return [*old, *new]
            locate = _track_message([*old, *new], text, 0)
            result = combine(old, new)
            combined = await result if inspect.isawaitable(result) else result
            await checks.verify()
            if isinstance(combined, list):
                current = locate(combined)
                combined_size = len(combined)
            return combined

        async def with_view(call: CallModelData[Any]) -> ModelInputData:
            nonlocal owner
            # Bind once before exposing the filter to tools. A nested run can
            # inherit this filter and even use the same agent object.
            if owner is None:
                owner = current_checked_run()
            foreground = is_foreground(call.agent)
            _check_local_agent(call.agent)
            data = call.model_data
            position = current
            await checks.before_dispatch()
            if foreground:
                # SDK normalization may have pruned items from a custom merge.
                if combined_size is not None and len(data.input) != combined_size:
                    position = None
                data = replace(data, input=[{"role": "user", "content": payload}, *data.input])
            locate = (
                _track_message(data.input, text, position)
                if foreground and reusable is None
                else None
            )
            if app_filter is not None:
                result = app_filter(replace(call, model_data=data))
                data = await result if inspect.isawaitable(result) else result
                await checks.before_dispatch()
            if locate is None or not isinstance(data, ModelInputData):
                return _checked(data, checks)
            position = locate(data.input)

            def observe(items: list[TResponseInputItem]) -> None:
                nonlocal reusable
                if reusable is None:
                    reusable = at_dispatch(items) is not None

            checked = _checked(data, checks, observe)
            # Materializing the SDK input copies messages before the start hooks run.
            at_dispatch = _track_message(checked.input, text, position)
            return checked

        turn_filter = _turn_filter(with_view, checks, is_foreground, proposals)
        turn_filter.original_tool_owner = original_tool_owner
        stack.callback(setattr, turn_filter, "original_tool_owner", None)
        # RunConfig enables tracing by default. Require explicit tracing for personal data.
        config = replace(
            config,
            session_input_callback=(
                track_input if callable(combine) or (combine is None and history) else combine
            ),
            call_model_input_filter=turn_filter,
            tool_name_collision_policy="error",
            tracing_disabled=config.tracing_disabled or config.tracing is None,
            trace_include_sensitive_data=False,
        )
        session = stack.enter_context(closing(SQLiteSession(session_id, db_path=":memory:")))
        await session.add_items(deepcopy(history))
        # Application dependencies can span turns. Approval and tool call IDs cannot.
        if isinstance(context, RunContextWrapper):
            context = RunContextWrapper(context=context.context)
        result = await checks.run(
            Runner.run,
            turn_agent,
            text,
            session=session,
            context=context,
            hooks=hooks,
            run_config=config,
            max_turns=max_turns,
        )
        output = _completed_output(result, str)
    return output, reusable is True


async def run_typed(
    *,
    model: str | Model,
    schema: type[T],
    name: str,
    instructions: str,
    data: dict[str, Any],
    validate: Callable[[], None] | None = None,
) -> T:
    """Run a private, tool-free task with only the supplied JSON input."""
    checks = SnapshotCheck(validate)

    async def check_snapshot(call: CallModelData[Any]) -> ModelInputData:
        return _checked(call.model_data, checks, tool_free=True)

    try:
        payload = json.dumps(data, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        raise invalid_input("Supply finite, JSON-serializable data") from None
    result = await checks.run(
        Runner.run,
        Agent(
            name=name,
            instructions=instructions,
            model=model,
            output_type=schema,
            model_settings=ModelSettings(),
        ),
        utf8(payload),
        run_config={
            "tracing_disabled": True,
            "trace_include_sensitive_data": False,
            "call_model_input_filter": _turn_filter(check_snapshot, checks, lambda _: False, None),
        },
    )
    checks.require_active()
    return _completed_output(result, schema)
