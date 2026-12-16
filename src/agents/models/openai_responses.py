from __future__ import annotations

import asyncio
import contextlib
import hashlib
import inspect
import json
import weakref
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import asdict, dataclass, is_dataclass
from enum import Enum
from typing import (
    TYPE_CHECKING,
    Any,
    ClassVar,
    Literal,
    TypedDict,
    cast,
    overload,
)

import httpx2
from openai import AsyncOpenAI, NotGiven, Omit, omit
from openai.types import ChatModel
from openai.types.responses import (
    ApplyPatchToolParam,
    CustomToolParam,
    FileSearchToolParam,
    FunctionToolParam,
    Response,
    ResponseCompletedEvent,
    ResponseIncludable,
    ResponseOutputItemDoneEvent,
    ResponseStreamEvent,
    ResponseTextConfigParam,
    ToolParam as ResponsesToolParam,
    ToolSearchToolParam,
    response_create_params,
)
from openai.types.responses.response_prompt_param import ResponsePromptParam
from openai.types.responses.tool_param import LocalShell
from typing_extensions import NotRequired

from .. import _debug
from .._httpx_compat import is_legacy_httpx_instance
from .._tool_identity import (
    get_explicit_function_tool_namespace,
    get_function_tool_namespace_description,
)
from ..agent_output import AgentOutputSchemaBase
from ..computer import AsyncComputer, Computer
from ..exceptions import (
    _ERROR_LINKS,
    ModelBehaviorError,
    UserError,
    _is_error_data_redacted,
    _mark_error_data_redacted,
    _walk_checked_errors,
)
from ..handoffs import Handoff
from ..items import (
    ItemHelpers,
    ModelResponse,
    TResponseInputItem,
    _CheckedStreamOutput,
    _response_is_incomplete,
)
from ..logger import log_model_action_debug, log_model_and_tool_action_error, logger
from ..model_settings import MCPToolChoice
from ..retry import (
    ModelRetryAdvice,
    ModelRetryAdviceRequest,
    ModelRetryNormalizedError,
    _StartedModelRequest,
)
from ..tool import (
    ApplyPatchTool,
    CodeInterpreterTool,
    ComputerTool,
    CustomTool,
    FileSearchTool,
    FunctionTool,
    HostedMCPTool,
    ImageGenerationTool,
    LocalShellTool,
    ProgrammaticToolCallingTool,
    ShellTool,
    ShellToolEnvironment,
    Tool,
    ToolSearchTool,
    WebSearchTool,
    has_required_tool_search_surface,
    validate_responses_programmatic_tool_calling_configuration,
    validate_responses_tool_search_configuration,
)
from ..tracing import SpanError, response_span
from ..usage import (
    Usage,
    _attach_raw_usage_snapshot,
    _mark_request_completed_without_usage,
    _raw_usage_snapshot,
    _requests_for_response_without_usage,
    _response_usage_to_usage,
    model_usage_to_span_usage,
)
from ..util._asyncio_tasks import _RequestContext
from ..util._error_tracing import (
    get_current_task_model_timeout_error,
    record_current_task_model_timeout_on_span,
    record_model_error_on_span,
)
from ..util._json import _to_dump_compatible
from ..version import __version__
from ._openai_retry import get_openai_retry_advice
from ._openai_websocket import (
    _filter_openai_websocket_handshake_tracebacks,
    await_openai_websocket_handshake,
    get_openai_websocket_logger,
    merge_openai_client_websocket_headers,
    prepare_openai_client_websocket_base_url,
    refresh_openai_client_api_key_if_supported,
)
from ._response_terminal import response_error_event_failure_error, response_terminal_failure_error
from ._retry_runtime import (
    iter_error_chain,
    mark_websocket_response_started as _mark_websocket_response_started,
    should_disable_provider_managed_retries,
    should_disable_websocket_pre_event_retries,
)
from ._run_context import (
    _CheckedModelError,
    _failure_phase,
    _ModelResponseCheck,
    _stream_close_follows_rejection,
    check_model_send,
    get_model_response_check,
    model_response_checks,
    model_stream_span,
)
from .default_models import _omit_model_defaults
from .fake_id import FAKE_RESPONSES_ID
from .interface import Model, ModelTracing
from .openai_client_utils import is_official_openai_base_url, is_official_openai_client

if TYPE_CHECKING:
    from ..model_settings import ModelSettings


_USER_AGENT = f"Agents/Python {__version__}"
_HEADERS = {"User-Agent": _USER_AGENT}

# Override headers used by the Responses API.
_HEADERS_OVERRIDE: ContextVar[dict[str, str] | None] = ContextVar(
    "openai_responses_headers_override", default=None
)


class _NamespaceToolParam(TypedDict):
    type: Literal["namespace"]
    name: str
    description: str
    tools: list[FunctionToolParam]


def _json_dumps_default(value: Any) -> Any:
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        try:
            return model_dump(mode="json", exclude_none=True)
        except TypeError:
            return model_dump()

    if is_dataclass(value) and not isinstance(value, type):
        return asdict(value)

    if isinstance(value, Enum):
        return value.value

    raise TypeError(f"Object of type {value.__class__.__name__} is not JSON serializable")


def _is_openai_omitted_value(value: Any) -> bool:
    return isinstance(value, Omit | NotGiven)


def _require_responses_tool_param(value: object) -> ResponsesToolParam:
    if not isinstance(value, Mapping):
        raise TypeError(f"Invalid Responses tool param payload: {value!r}")

    tool_type = value.get("type")
    if not isinstance(tool_type, str):
        raise TypeError(f"Invalid Responses tool param payload: {value!r}")

    return cast(ResponsesToolParam, value)


def _coerce_response_includables(values: Sequence[str]) -> list[ResponseIncludable]:
    includables: list[ResponseIncludable] = []
    for value in values:
        if not isinstance(value, str):
            raise UserError(f"Unsupported Responses include value: {value}")
        # ModelSettings.response_include deliberately accepts arbitrary strings so callers can
        # pass through new server-supported flags before the local SDK updates its enum union.
        includables.append(cast(ResponseIncludable, value))
    return includables


def _materialize_responses_tool_params(
    tools: Sequence[ResponsesToolParam],
) -> list[ResponsesToolParam]:
    materialized = _to_dump_compatible(list(tools))
    if not isinstance(materialized, list):
        raise TypeError("Materialized Responses tools payload must be a list.")

    typed_tools: list[ResponsesToolParam] = []
    for tool in materialized:
        typed_tools.append(_require_responses_tool_param(tool))
    return typed_tools


def _tools_for_logging(tools: Sequence[ResponsesToolParam]) -> list[Mapping[str, object]]:
    """Leave wire payloads intact when redacting hosted MCP credentials for debug logs."""
    return [
        {
            key: "[REDACTED]" if key in {"authorization", "headers"} else value
            for key, value in tool.items()
        }
        if tool.get("type") == "mcp"
        else tool
        for tool in tools
    ]


async def _refresh_openai_client_api_key_if_supported(client: Any) -> None:
    """Backward-compatible wrapper around shared WebSocket client credential refresh."""
    await refresh_openai_client_api_key_if_supported(client)


def _construct_response_stream_event_from_payload(
    payload: Mapping[str, Any],
) -> ResponseStreamEvent:
    """Parse websocket event payloads via the OpenAI SDK's internal type constructor."""
    try:
        from openai._models import construct_type
    except Exception as exc:  # pragma: no cover - exercised only on SDK incompatibility
        raise RuntimeError(
            "Unable to parse Responses websocket events because the installed OpenAI SDK "
            "does not expose the expected internal type constructor. Please upgrade this SDK "
            "version pair or switch Responses transport back to HTTP."
        ) from exc
    return cast(
        ResponseStreamEvent,
        construct_type(type_=ResponseStreamEvent, value=dict(payload)),
    )


@dataclass(frozen=True)
class _WebsocketRequestTimeouts:
    lock: float | None
    connect: float | None
    send: float | None
    recv: float | None


class OpenAIResponsesWebSocketOptions(TypedDict):
    """Low-level OpenAI Responses websocket connection options."""

    ping_interval: NotRequired[float | None]
    """Time in seconds between keepalive pings sent by the client.

    The underlying ``websockets`` library usually defaults to 20.0. Set to ``None`` to
    disable keepalive pings.
    """

    ping_timeout: NotRequired[float | None]
    """Time in seconds to wait for a pong response before disconnecting.

    Set to ``None`` to keep pings enabled but disable heartbeat timeouts during large latency
    spikes.
    """

    max_size: NotRequired[int | None]
    """Maximum size in bytes of an incoming websocket message.

    The SDK defaults to ``None`` (no limit). Set an explicit byte limit to bound memory usage
    for long-lived agent processes running behind proxies or in memory-constrained containers.
    """


def _mark_transport_request_without_usage(response: object) -> None:
    """Mark one adapter-owned request when its completed response omits usage."""
    if isinstance(response, Response) and response.usage is None:
        _mark_request_completed_without_usage(response)


def _usage_from_response(response: Response) -> Usage:
    """Convert provider usage while preserving an adapter-owned request marker."""
    if response.usage is not None:
        return _response_usage_to_usage(response.usage)
    return Usage(requests=_requests_for_response_without_usage(response))


async def _no_stream_cleanup() -> None:
    """Provide a no-op cleanup callback for an externally owned stream."""


class _ResponseStreamWithRequestId:
    """Wrap an SDK event stream and retain the originating request ID."""

    _TERMINAL_EVENT_TYPES: ClassVar[set[str]] = {
        "response.completed",
        "response.failed",
        "response.incomplete",
        "error",
        "response.error",
    }

    def __init__(
        self,
        stream: AsyncIterator[ResponseStreamEvent] | AsyncIterable[ResponseStreamEvent],
        *,
        request_id: str | None,
        cleanup: Callable[[], Awaitable[object]],
    ) -> None:
        self._source = stream
        self._stream: AsyncIterator[ResponseStreamEvent] | None = None
        self.request_id = request_id
        self._cleanup = cleanup
        self._closed = False
        self._stream_close_complete = False
        self._cleanup_complete = False
        self._yielded_terminal_event = False
        self._close_task: asyncio.Future[None] | None = None

    def __aiter__(self) -> _ResponseStreamWithRequestId:
        return self

    async def __anext__(self) -> ResponseStreamEvent:
        if self._closed:
            raise StopAsyncIteration

        stream = self._stream
        if stream is None:
            stream = self._source.__aiter__()
            self._stream = stream

        try:
            event = await stream.__anext__()
        except StopAsyncIteration:
            self._closed = True
            await self._cleanup_after_exhaustion()
            raise

        self._attach_request_id(event)
        event_type = getattr(event, "type", None)
        if isinstance(event_type, str) and event_type in self._TERMINAL_EVENT_TYPES:
            self._yielded_terminal_event = True
        if event_type == "response.completed":
            _mark_transport_request_without_usage(getattr(event, "response", None))
        return event

    async def aclose(self) -> None:
        self._closed = True
        await self._close_stream_and_cleanup()

    async def close(self) -> None:
        await self.aclose()

    def _attach_request_id(self, event: ResponseStreamEvent) -> None:
        if self.request_id is None:
            return

        response = getattr(event, "response", None)
        if response is None:
            return

        try:
            response._request_id = self.request_id
        except Exception:
            return

    async def _cleanup_once(self) -> None:
        if self._cleanup_complete:
            return
        self._cleanup_complete = True
        await self._cleanup()

    async def _cleanup_after_exhaustion(self) -> None:
        try:
            await self._close_stream_and_cleanup()
        except Exception as exc:
            if self._yielded_terminal_event:
                log_model_action_debug(
                    logger, "Ignoring stream cleanup error after terminal event", exc
                )
                return
            raise

    async def _close_stream_and_cleanup(self) -> None:
        if self._close_task is None:
            self._close_task = asyncio.ensure_future(self._finish_stream_close_and_cleanup())
        await asyncio.shield(self._close_task)

    async def _finish_stream_close_and_cleanup(self) -> None:
        try:
            await self._close_stream_once()
        except BaseException:
            with contextlib.suppress(BaseException):
                await self._cleanup_once()
            raise
        await self._cleanup_once()

    async def _close_stream_once(self) -> None:
        if self._stream_close_complete:
            return
        self._stream_close_complete = True

        # An async iterable may create a separate iterator that owns its cleanup. Close both the
        # resolved iterator and the source object, while avoiding duplicate close calls when they
        # are the same object.
        resolved = self._stream
        if self._source is resolved:
            await self._close_object(resolved)
            return

        try:
            await self._close_object(resolved)
        except BaseException:
            # The source may own transport cleanup independently of its iterator. Preserve the
            # iterator's original error while still making a best effort to release the source.
            with contextlib.suppress(BaseException):
                await self._close_object(self._source)
            raise
        await self._close_object(self._source)

    @staticmethod
    async def _close_object(target: object | None) -> None:
        if target is None:
            return

        aclose = getattr(target, "aclose", None)
        if callable(aclose):
            await aclose()
            return

        close = getattr(target, "close", None)
        if callable(close):
            close_result = close()
            if inspect.isawaitable(close_result):
                await close_result


class ResponsesWebSocketError(RuntimeError):
    """Error raised for websocket transport error frames."""

    def __init__(self, payload: Mapping[str, Any]):
        event_type = str(payload.get("type") or "error")
        self.event_type = event_type
        self.payload = dict(payload)

        error_data = payload.get("error")
        error_obj = error_data if isinstance(error_data, Mapping) else {}
        self.code = self._coerce_optional_str(error_obj.get("code"))
        self.error_type = self._coerce_optional_str(error_obj.get("type"))
        self.request_id = self._coerce_optional_str(
            payload.get("request_id") or error_obj.get("request_id")
        )
        self.error_message = self._coerce_optional_str(error_obj.get("message"))

        prefix = (
            "Responses websocket error"
            if event_type == "error"
            else f"Responses websocket {event_type}"
        )
        super().__init__(f"{prefix}: {json.dumps(payload, default=_json_dumps_default)}")

    @property
    def _suggests_retry(self) -> bool:
        return self.event_type == "error" and (
            self.code == "server_is_overloaded"
            or (self.error_type == "server_error" and self.code is None)
        )

    @staticmethod
    def _coerce_optional_str(value: Any) -> str | None:
        return value if isinstance(value, str) else None


def _get_wrapped_websocket_replay_safety(error: Exception) -> str | None:
    replay_safety = getattr(error, "_openai_agents_ws_replay_safety", None)
    return replay_safety if replay_safety in {"safe", "unsafe"} else None


def _mark_websocket_close_invalidation(error: Exception) -> None:
    setattr(error, "_openai_agents_ws_close_invalidated", True)  # noqa: B010


def _did_websocket_close_invalidate(errors: Sequence[Exception]) -> bool:
    return any(
        getattr(candidate, "_openai_agents_ws_close_invalidated", False) for candidate in errors
    )


def _websocket_close_invalidation_error() -> RuntimeError:
    error = RuntimeError("Responses websocket connection closed while establishing a connection.")
    _mark_websocket_close_invalidation(error)
    return error


def _did_start_websocket_response(error: Exception) -> bool:
    return bool(getattr(error, "_openai_agents_ws_response_started", False))


def _is_websocket_disconnect_error(error: Exception) -> bool:
    exc_module = error.__class__.__module__
    exc_name = error.__class__.__name__
    # websockets reports a peer closing before a valid HTTP upgrade as InvalidMessage. Only an
    # InvalidMessage caused by EOFError is transient according to websockets' retry policy.
    return exc_module.startswith("websockets") and (
        exc_name.startswith("ConnectionClosed")
        or (exc_name == "InvalidMessage" and isinstance(error.__cause__, EOFError))
    )


def _is_never_sent_websocket_error(errors: Sequence[Exception]) -> bool:
    for candidate in errors:
        if _is_websocket_disconnect_error(candidate):
            if "client closed" not in str(candidate).lower():
                return True
    return False


def _is_ambiguous_websocket_replay_error(errors: Sequence[Exception]) -> bool:
    for candidate in errors:
        message = str(candidate)
        if message.startswith(
            "Responses websocket connection closed before a terminal response event."
        ):
            return True
    return False


def _get_websocket_timeout_phase(errors: Sequence[Exception]) -> str | None:
    for candidate in errors:
        if not isinstance(candidate, TimeoutError):
            continue
        message = str(candidate)
        for phase in ("request lock wait", "connect", "send", "receive"):
            if message.startswith(f"Responses websocket {phase} timed out"):
                return phase
    return None


def _should_retry_pre_event_websocket_disconnect() -> bool:
    return not should_disable_websocket_pre_event_retries()


class OpenAIResponsesModel(Model):
    """
    Implementation of `Model` that uses the OpenAI Responses API.
    """

    def __init__(
        self,
        model: str | ChatModel,
        openai_client: AsyncOpenAI,
        *,
        model_is_explicit: bool = True,
    ) -> None:
        self.model = model
        self._model_is_explicit = model_is_explicit
        self._client = openai_client

    def _non_null_or_omit(self, value: Any) -> Any:
        return value if value is not None else omit

    def _uses_official_openai_endpoint(self) -> bool:
        return is_official_openai_client(self._get_client())

    def _supports_default_prompt_cache_key(self) -> bool:
        return is_official_openai_client(self._get_client())

    def _prompt_owns_model(self, prompt: ResponsePromptParam | None) -> bool:
        return prompt is not None and not self._model_is_explicit

    def _get_request_settings(
        self,
        settings: ModelSettings,
        *,
        prompt: ResponsePromptParam | None,
        has_tools: bool,
        implicit_fields: set[str],
    ) -> ModelSettings:
        extra_args = settings.extra_args or {}
        prompt_owns_model = self._prompt_owns_model(prompt)
        return _omit_model_defaults(
            settings,
            implicit_fields,
            reasoning=prompt_owns_model or "reasoning" in extra_args,
            verbosity=prompt_owns_model or "text" in extra_args,
        )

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
        with (
            response_span(disabled=tracing.is_disabled()) as span_response,
            _RequestContext.resume(model_settings),
            model_response_checks(model_settings, span_response) as check,
        ):
            try:
                redacted_response_id_endpoint_is_trusted = (
                    not tracing.include_data()
                    and not tracing.is_disabled()
                    and self._uses_official_openai_endpoint()
                )
                response = await self._fetch_response(
                    system_instructions,
                    input,
                    model_settings,
                    tools,
                    output_schema,
                    handoffs,
                    previous_response_id=previous_response_id,
                    conversation_id=conversation_id,
                    stream=False,
                    prompt=prompt,
                )

                if check is not None:
                    # A completed request can still have invalid counters or output.
                    if isinstance(response, Response) and (
                        response.status == "completed" or not _response_is_incomplete(response)
                    ):
                        check.response_completed = True
                    check(response)
                if _debug.DONT_LOG_MODEL_DATA or _debug.DONT_LOG_TOOL_DATA:
                    logger.debug("LLM responded")
                else:
                    logger.debug(
                        "LLM resp:\n%s\n",
                        json.dumps(
                            [x.model_dump() for x in response.output],
                            indent=2,
                            ensure_ascii=False,
                        ),
                    )

                usage = _usage_from_response(response)
                if response.usage is not None or usage.requests:
                    span_response.span_data.usage = model_usage_to_span_usage(usage)

                if tracing.include_data():
                    span_response.span_data.response = response
                    span_response.span_data.input = input
                elif (
                    redacted_response_id_endpoint_is_trusted
                    and self._uses_official_openai_endpoint()
                ):
                    span_response.span_data._response_id = response.id
            except asyncio.CancelledError:
                # WebSocket settings can contain handshake credentials; drop our local reference.
                if isinstance(self, OpenAIResponsesWSModel):
                    del model_settings
                record_current_task_model_timeout_on_span(
                    span_response,
                    message="Error getting response",
                    trace_include_sensitive_data=tracing.include_data(),
                )
                raise
            except Exception as e:
                if isinstance(self, OpenAIResponsesWSModel):
                    del model_settings
                if isinstance(e, ModelBehaviorError) and e._terminal_usage is not None:
                    span_response.span_data.usage = model_usage_to_span_usage(e._terminal_usage)
                span_response.set_error(
                    SpanError(
                        message="Error getting response",
                        data={
                            "error": str(e)
                            if tracing.include_data()
                            else "Error details are redacted.",
                        },
                    )
                )
                with contextlib.suppress(Exception):
                    message = "Error getting response"
                    if not (_debug.DONT_LOG_MODEL_DATA or _debug.DONT_LOG_TOOL_DATA):
                        message = f"{message} (request_id: {getattr(e, 'request_id', None)})"
                    log_model_and_tool_action_error(logger, message, e)
                raise

        return ModelResponse(
            output=response.output,
            usage=usage,
            response_id=response.id,
            request_id=getattr(response, "_request_id", None),
            raw_usage=(
                _raw_usage_snapshot(response.usage)
                if model_settings.preserve_raw_usage is True
                else None
            ),
        )._with_provider_status(response)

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
    ) -> AsyncIterator[ResponseStreamEvent]:
        """
        Yields a partial message as it is generated, as well as the usage information.
        """
        span = response_span(disabled=tracing.is_disabled())
        with (
            contextlib.ExitStack() as first_pull,
            model_stream_span(first_pull, model_settings, span) as span_response,
            model_response_checks(model_settings, span_response) as check,
        ):
            try:
                redacted_response_id_endpoint_is_trusted = (
                    not tracing.include_data()
                    and not tracing.is_disabled()
                    and self._uses_official_openai_endpoint()
                )
                stream = await self._fetch_response(
                    system_instructions,
                    input,
                    model_settings,
                    tools,
                    output_schema,
                    handoffs,
                    previous_response_id=previous_response_id,
                    conversation_id=conversation_id,
                    stream=True,
                    prompt=prompt,
                )

                final_response: Response | None = None
                terminal_failure_error: ModelBehaviorError | None = None
                yielded_terminal_event = False
                close_stream_in_background = False
                try:
                    async for chunk in stream:
                        chunk_type = getattr(chunk, "type", None)
                        if check is not None:
                            # Reject a late event before it can replace terminal usage.
                            if yielded_terminal_event or not isinstance(chunk_type, str):
                                check(None)
                            check.check_stream_id(chunk)
                            # Runner can use done items when the final output is empty.
                            if isinstance(chunk, ResponseOutputItemDoneEvent):
                                check(chunk.item)
                        if isinstance(chunk, ResponseCompletedEvent):
                            if check is not None:
                                check.response_completed = True
                                check(chunk.response)
                            final_response = chunk.response
                            if (
                                redacted_response_id_endpoint_is_trusted
                                and self._uses_official_openai_endpoint()
                            ):
                                span_response.span_data._response_id = chunk.response.id
                            if model_settings.preserve_raw_usage is True:
                                _attach_raw_usage_snapshot(chunk.response, chunk.response.usage)
                            usage = _usage_from_response(chunk.response)
                            if chunk.response.usage is not None or usage.requests:
                                # Record before yielding the terminal event because consumers may
                                # close the generator immediately after receiving it.
                                span_response.span_data.usage = model_usage_to_span_usage(usage)
                            if tracing.include_data():
                                # Same reason as usage: a consumer that stops at the terminal
                                # event closes the generator and never reaches the post-loop
                                # assignment, so record the model I/O before yielding.
                                span_response.span_data.response = chunk.response
                                span_response.span_data.input = input
                        elif chunk_type in {
                            "response.failed",
                            "response.incomplete",
                        }:
                            terminal_response = getattr(chunk, "response", None)
                            if check is not None:
                                check(chunk)
                            terminal_failure_error = response_terminal_failure_error(
                                cast(str, chunk_type),
                                terminal_response
                                if isinstance(terminal_response, Response)
                                else None,
                            )
                            if terminal_failure_error._terminal_usage is not None:
                                span_response.span_data.usage = model_usage_to_span_usage(
                                    terminal_failure_error._terminal_usage
                                )
                        elif chunk_type in {"error", "response.error"}:
                            if check is not None:
                                check(chunk)
                            terminal_failure_error = response_error_event_failure_error(
                                cast(str, chunk_type),
                                chunk,
                            )
                        if chunk_type in {
                            "response.completed",
                            "response.failed",
                            "response.incomplete",
                            "error",
                            "response.error",
                        }:
                            yielded_terminal_event = True
                            if terminal_failure_error is not None:
                                # A consumer that stops at this event closes the
                                # generator, which raises GeneratorExit at the yield
                                # below and skips the raise after the loop, so the
                                # span has to be annotated here or not at all.
                                record_model_error_on_span(
                                    span_response,
                                    message="Error streaming response",
                                    error=terminal_failure_error,
                                    trace_include_sensitive_data=tracing.include_data(),
                                )
                        if check is not None:
                            first_pull.close()
                        yield chunk
                        if terminal_failure_error is not None:
                            # Close explicitly rather than advancing a failed stream: transport
                            # teardown during iteration must not replace the provider's error.
                            break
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
                                logger.debug(
                                    "Ignoring stream cleanup error after a rejected response"
                                )
                            elif yielded_terminal_event:
                                log_model_action_debug(
                                    logger,
                                    "Ignoring stream cleanup error after terminal event",
                                    exc,
                                )
                            else:
                                raise
                if terminal_failure_error is not None:
                    raise terminal_failure_error

                if final_response is not None and tracing.include_data():
                    span_response.span_data.response = final_response
                    span_response.span_data.input = input
            except asyncio.CancelledError:
                if isinstance(self, OpenAIResponsesWSModel):
                    del model_settings
                record_current_task_model_timeout_on_span(
                    span_response,
                    message="Error streaming response",
                    trace_include_sensitive_data=tracing.include_data(),
                )
                raise
            except Exception as e:
                if isinstance(self, OpenAIResponsesWSModel):
                    del model_settings
                span_response.set_error(
                    SpanError(
                        message="Error streaming response",
                        data={
                            "error": str(e)
                            if tracing.include_data()
                            else "Error details are redacted.",
                        },
                    )
                )
                with contextlib.suppress(Exception):
                    log_model_and_tool_action_error(logger, "Error streaming response", e)
                raise

    @overload
    async def _fetch_response(
        self,
        system_instructions: str | None,
        input: str | list[TResponseInputItem],
        model_settings: ModelSettings,
        tools: list[Tool],
        output_schema: AgentOutputSchemaBase | None,
        handoffs: list[Handoff],
        previous_response_id: str | None,
        conversation_id: str | None,
        stream: Literal[True],
        prompt: ResponsePromptParam | None = None,
    ) -> AsyncIterator[ResponseStreamEvent]: ...

    @overload
    async def _fetch_response(
        self,
        system_instructions: str | None,
        input: str | list[TResponseInputItem],
        model_settings: ModelSettings,
        tools: list[Tool],
        output_schema: AgentOutputSchemaBase | None,
        handoffs: list[Handoff],
        previous_response_id: str | None,
        conversation_id: str | None,
        stream: Literal[False],
        prompt: ResponsePromptParam | None = None,
    ) -> Response: ...

    async def _fetch_response(
        self,
        system_instructions: str | None,
        input: str | list[TResponseInputItem],
        model_settings: ModelSettings,
        tools: list[Tool],
        output_schema: AgentOutputSchemaBase | None,
        handoffs: list[Handoff],
        previous_response_id: str | None = None,
        conversation_id: str | None = None,
        stream: Literal[True] | Literal[False] = False,
        prompt: ResponsePromptParam | None = None,
    ) -> Response | AsyncIterator[ResponseStreamEvent]:
        create_kwargs = self._build_response_create_kwargs(
            system_instructions=system_instructions,
            input=input,
            model_settings=model_settings,
            tools=tools,
            output_schema=output_schema,
            handoffs=handoffs,
            previous_response_id=previous_response_id,
            conversation_id=conversation_id,
            stream=stream,
            prompt=prompt,
        )
        with _RequestContext.resume(model_settings):
            await check_model_send(model_settings)
            client = self._get_client()

        if not stream:
            response = await client.responses.create(**create_kwargs)
            if getattr(response, "status", None) in ("failed", "incomplete"):
                if (check := get_model_response_check(model_settings)) is not None:
                    check(response)
                raise response_terminal_failure_error(f"response.{response.status}", response)
            _mark_transport_request_without_usage(response)
            return cast(Response, response)

        streaming_response = getattr(client.responses, "with_streaming_response", None)
        stream_create = getattr(streaming_response, "create", None)
        if not callable(stream_create):
            # Some tests and custom clients only implement `responses.create()`. Fall back to the
            # older path in that case and simply omit request IDs for streamed calls. Keep it in
            # the existing stream wrapper so terminal request accounting stays transport-owned.
            response = await client.responses.create(**create_kwargs)
            return _ResponseStreamWithRequestId(
                cast(AsyncIterator[ResponseStreamEvent], response),
                request_id=None,
                cleanup=_no_stream_cleanup,
            )

        # Keep the raw API response open while callers consume the SSE stream so we can expose
        # its request ID on terminal response payloads before cleanup closes the transport.
        api_response_cm = stream_create(**create_kwargs)
        api_response = await api_response_cm.__aenter__()
        try:
            stream_response = await api_response.parse()
        except BaseException as exc:
            await api_response_cm.__aexit__(type(exc), exc, exc.__traceback__)
            raise

        return _ResponseStreamWithRequestId(
            cast(AsyncIterator[ResponseStreamEvent], stream_response),
            request_id=getattr(api_response, "request_id", None),
            cleanup=lambda: api_response_cm.__aexit__(None, None, None),
        )

    def _build_response_create_kwargs(
        self,
        system_instructions: str | None,
        input: str | list[TResponseInputItem],
        model_settings: ModelSettings,
        tools: list[Tool],
        output_schema: AgentOutputSchemaBase | None,
        handoffs: list[Handoff],
        previous_response_id: str | None = None,
        conversation_id: str | None = None,
        stream: bool = False,
        prompt: ResponsePromptParam | None = None,
    ) -> dict[str, Any]:
        list_input = ItemHelpers.input_to_new_input_list(input)
        list_input = _to_dump_compatible(list_input)
        list_input = self._remove_openai_responses_api_incompatible_fields(list_input)

        should_omit_model = self._prompt_owns_model(prompt)
        effective_request_model: str | ChatModel | None = None if should_omit_model else self.model
        effective_computer_tool_model = Converter.resolve_computer_tool_model(
            request_model=effective_request_model,
            tools=tools,
        )
        if prompt is None:
            converted_tools = Converter.convert_tools(
                tools,
                handoffs,
                model=effective_computer_tool_model,
                tool_choice=model_settings.tool_choice,
            )
        else:
            converted_tools = Converter.convert_tools(
                tools,
                handoffs,
                allow_opaque_tool_search_surface=True,
                model=effective_computer_tool_model,
                tool_choice=model_settings.tool_choice,
            )
        tool_choice = converted_tools.tool_choice
        converted_tools_payload = _materialize_responses_tool_params(converted_tools.tools)
        parallel_tool_calls: bool | Omit = (
            self._non_null_or_omit(model_settings.parallel_tool_calls)
            if prompt is not None or converted_tools_payload
            else omit
        )
        response_format = Converter.get_response_format(output_schema)
        model_param: str | ChatModel | Omit = (
            effective_request_model if effective_request_model is not None else omit
        )
        should_omit_tools = prompt is not None and len(converted_tools_payload) == 0
        # In prompt-managed tool flows without local tools payload, omit only named tool choices
        # that must match an explicit tool list. Keep control literals like "none"/"required".
        should_omit_tool_choice = should_omit_tools and isinstance(tool_choice, dict)
        tools_param: list[ResponsesToolParam] | Omit = (
            converted_tools_payload if not should_omit_tools else omit
        )
        tool_choice_param: response_create_params.ToolChoice | Omit = (
            tool_choice if not should_omit_tool_choice else omit
        )

        include_set: set[ResponseIncludable] = set(converted_tools.includes)
        if model_settings.response_include is not None:
            include_set.update(_coerce_response_includables(model_settings.response_include))
        if model_settings.top_logprobs is not None:
            include_set.add("message.output_text.logprobs")
        include: list[ResponseIncludable] = list(include_set)

        if _debug.DONT_LOG_MODEL_DATA or _debug.DONT_LOG_TOOL_DATA:
            logger.debug("Calling LLM")
        else:
            input_json = json.dumps(
                list_input,
                indent=2,
                ensure_ascii=False,
            )
            tools_json = json.dumps(
                _tools_for_logging(converted_tools_payload),
                indent=2,
                ensure_ascii=False,
            )
            logger.debug(
                "Calling LLM %s with input:\n%s\nTools:\n%s\nStream: %s\nTool choice: %s\n"
                "Response format: %s\nPrevious response id: %s\nConversation id: %s\n",
                self.model,
                input_json,
                tools_json,
                stream,
                tool_choice_param,
                response_format,
                previous_response_id,
                conversation_id,
            )

        extra_args = dict(model_settings.extra_args or {})
        if model_settings.top_logprobs is not None:
            extra_args["top_logprobs"] = model_settings.top_logprobs
        if model_settings.verbosity is not None:
            if response_format is not omit:
                response_format["verbosity"] = model_settings.verbosity  # type: ignore [index]
            else:
                response_format = {"verbosity": model_settings.verbosity}

        stream_param: Literal[True] | Omit = True if stream else omit

        create_kwargs: dict[str, Any] = {
            "previous_response_id": self._non_null_or_omit(previous_response_id),
            "conversation": self._non_null_or_omit(conversation_id),
            "instructions": self._non_null_or_omit(system_instructions),
            "model": model_param,
            "input": list_input,
            "include": include,
            "tools": tools_param,
            "prompt": self._non_null_or_omit(prompt),
            "temperature": self._non_null_or_omit(model_settings.temperature),
            "top_p": self._non_null_or_omit(model_settings.top_p),
            "truncation": self._non_null_or_omit(model_settings.truncation),
            "max_output_tokens": self._non_null_or_omit(model_settings.max_tokens),
            "tool_choice": tool_choice_param,
            "parallel_tool_calls": parallel_tool_calls,
            "stream": cast(Any, stream_param),
            "extra_headers": self._merge_headers(model_settings),
            "extra_query": model_settings.extra_query,
            "extra_body": model_settings.extra_body,
            "text": response_format,
            "store": self._non_null_or_omit(model_settings.store),
            "prompt_cache_retention": self._non_null_or_omit(model_settings.prompt_cache_retention),
            "prompt_cache_options": self._non_null_or_omit(model_settings.prompt_cache_options),
            "reasoning": self._non_null_or_omit(model_settings.reasoning),
            "metadata": self._non_null_or_omit(model_settings.metadata),
            "context_management": self._non_null_or_omit(model_settings.context_management),
        }
        duplicate_extra_arg_keys = sorted(
            k
            for k in extra_args
            if k in create_kwargs and not _is_openai_omitted_value(create_kwargs[k])
        )
        if duplicate_extra_arg_keys:
            if len(duplicate_extra_arg_keys) == 1:
                key = duplicate_extra_arg_keys[0]
                raise TypeError(
                    f"responses.create() got multiple values for keyword argument '{key}'"
                )
            keys = ", ".join(repr(key) for key in duplicate_extra_arg_keys)
            raise TypeError(f"responses.create() got multiple values for keyword arguments {keys}")
        create_kwargs.update(extra_args)
        return create_kwargs

    def _remove_openai_responses_api_incompatible_fields(self, list_input: list[Any]) -> list[Any]:
        """
        Remove or transform input items that are incompatible with the OpenAI Responses API.

        This data transformation does not always guarantee that items from other provider
        interactions are accepted by the OpenAI Responses API.

        This function handles the following incompatibilities:
        - provider_data: Removes fields specific to other providers (e.g., Gemini, Claude).
        - Fake IDs: Removes temporary IDs (FAKE_RESPONSES_ID) that should not be sent to OpenAI.
        - Reasoning items: Filters out provider-specific reasoning items entirely.
        """
        # Early return optimization: skip the copy when nothing needs cleaning. Placeholder IDs
        # are emitted without provider_data by several SDK paths, so they have to be checked
        # independently of it.
        needs_cleaning = any(
            isinstance(item, dict)
            and (item.get("provider_data") or item.get("id") == FAKE_RESPONSES_ID)
            for item in list_input
        )
        if not needs_cleaning:
            return list_input

        result = []
        for item in list_input:
            cleaned = self._clean_item_for_openai(item)
            if cleaned is not None:
                result.append(cleaned)
        return result

    def _clean_item_for_openai(self, item: Any) -> Any | None:
        # Only process dict items
        if not isinstance(item, dict):
            return item

        # Filter out reasoning items with provider_data (provider-specific reasoning).
        if item.get("type") == "reasoning" and item.get("provider_data"):
            return None

        # Remove fake response ID.
        if item.get("id") == FAKE_RESPONSES_ID:
            del item["id"]

        # Remove provider_data field.
        if "provider_data" in item:
            del item["provider_data"]

        return item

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
            **_HEADERS,
            **(model_settings.extra_headers or {}),
            **(_HEADERS_OVERRIDE.get() or {}),
        }


class OpenAIResponsesWSModel(OpenAIResponsesModel):
    """
    Implementation of `Model` that uses the OpenAI Responses API over a websocket transport.

    The websocket transport currently sends `response.create` frames and always streams events.
    `get_response()` is implemented by consuming the streamed events until a terminal response
    event is received. Successful websocket responses do not currently expose a request ID, so
    `ModelResponse.request_id` remains `None` on this transport.
    """

    def __init__(
        self,
        model: str | ChatModel,
        openai_client: AsyncOpenAI,
        *,
        model_is_explicit: bool = True,
        websocket_options: OpenAIResponsesWebSocketOptions | None = None,
    ) -> None:
        super().__init__(
            model=model, openai_client=openai_client, model_is_explicit=model_is_explicit
        )
        self._websocket_options = cast(
            OpenAIResponsesWebSocketOptions, dict(websocket_options or {})
        )
        self._ws_connection: Any | None = None
        self._ws_connection_identity: bytes | None = None
        self._ws_connection_loop_ref: weakref.ReferenceType[asyncio.AbstractEventLoop] | None = None
        self._ws_request_lock: asyncio.Lock | None = None
        self._ws_request_lock_loop_ref: weakref.ReferenceType[asyncio.AbstractEventLoop] | None = (
            None
        )
        self._ws_client_close_generation = 0

    def _uses_official_openai_endpoint(self) -> bool:
        try:
            base_url = prepare_openai_client_websocket_base_url(
                self._client,
                context="Responses websocket",
            )
        except BaseException as error:
            _filter_openai_websocket_handshake_tracebacks(error, redact_url_errors=True)
            # Keep the filtered traceback on Python 3.10 as well as 3.11+.
            raise BaseException.with_traceback(error, error.__traceback__)  # noqa: B904
        return is_official_openai_base_url(base_url, websocket=True)

    def _supports_default_prompt_cache_key(self) -> bool:
        if self._client.websocket_base_url is not None:
            try:
                return is_official_openai_base_url(self._client.websocket_base_url, websocket=True)
            except BaseException as error:
                _filter_openai_websocket_handshake_tracebacks(
                    error,
                    redact_url_errors=True,
                    additional_owned_modules=("agents.models.openai_client_utils",),
                )
                raise BaseException.with_traceback(error, error.__traceback__)  # noqa: B904
        return super()._supports_default_prompt_cache_key()

    def get_retry_advice(self, request: ModelRetryAdviceRequest) -> ModelRetryAdvice | None:
        errors = tuple(iter_error_chain(request.error, include_context=not request.has_hosted_mcp))
        if _did_websocket_close_invalidate(errors):
            return ModelRetryAdvice(
                suggested=False,
                reason=str(request.error),
                normalized=ModelRetryNormalizedError(is_abort=True),
            )

        if isinstance(request, _StartedModelRequest):
            return super().get_retry_advice(request)

        stateful_request = bool(request.previous_response_id or request.conversation_id)
        wrapped_replay_safety = _get_wrapped_websocket_replay_safety(request.error)
        if wrapped_replay_safety == "unsafe":
            response_started = _did_start_websocket_response(request.error)
            if stateful_request or request.has_hosted_mcp or response_started:
                return ModelRetryAdvice(
                    suggested=False,
                    replay_safety="unsafe",
                    reason=str(request.error),
                    response_started=response_started,
                )
            return ModelRetryAdvice(
                suggested=True,
                reason=str(request.error),
            )
        if wrapped_replay_safety == "safe":
            return ModelRetryAdvice(
                suggested=True,
                replay_safety="safe",
                reason=str(request.error),
            )
        if _is_ambiguous_websocket_replay_error(errors):
            if stateful_request:
                return ModelRetryAdvice(
                    suggested=False,
                    replay_safety="unsafe",
                    reason=str(request.error),
                )
            return ModelRetryAdvice(
                suggested=True,
                reason=str(request.error),
            )
        timeout_phase = _get_websocket_timeout_phase(errors)
        if timeout_phase is not None:
            if timeout_phase in {"request lock wait", "connect"}:
                return ModelRetryAdvice(
                    suggested=True,
                    replay_safety="safe",
                    reason=str(request.error),
                )
            if stateful_request:
                return ModelRetryAdvice(
                    suggested=False,
                    replay_safety="unsafe",
                    reason=str(request.error),
                )
            return ModelRetryAdvice(
                suggested=True,
                reason=str(request.error),
            )
        if _is_never_sent_websocket_error(errors):
            return ModelRetryAdvice(
                suggested=True,
                replay_safety="safe",
                reason=str(request.error),
            )
        if (
            isinstance(request.error, (ResponsesWebSocketError, _CheckedModelError))
            and request.error._suggests_retry
        ):
            return ModelRetryAdvice(
                suggested=True,
                reason=str(request.error),
            )
        return super().get_retry_advice(request)

    def _get_ws_request_lock(self) -> asyncio.Lock:
        running_loop = asyncio.get_running_loop()
        if (
            self._ws_request_lock is None
            or self._ws_request_lock_loop_ref is None
            or self._ws_request_lock_loop_ref() is not running_loop
        ):
            self._ws_request_lock = asyncio.Lock()
            self._ws_request_lock_loop_ref = weakref.ref(running_loop)
        return self._ws_request_lock

    @overload
    async def _fetch_response(
        self,
        system_instructions: str | None,
        input: str | list[TResponseInputItem],
        model_settings: ModelSettings,
        tools: list[Tool],
        output_schema: AgentOutputSchemaBase | None,
        handoffs: list[Handoff],
        previous_response_id: str | None,
        conversation_id: str | None,
        stream: Literal[True],
        prompt: ResponsePromptParam | None = None,
    ) -> AsyncIterator[ResponseStreamEvent]: ...

    @overload
    async def _fetch_response(
        self,
        system_instructions: str | None,
        input: str | list[TResponseInputItem],
        model_settings: ModelSettings,
        tools: list[Tool],
        output_schema: AgentOutputSchemaBase | None,
        handoffs: list[Handoff],
        previous_response_id: str | None,
        conversation_id: str | None,
        stream: Literal[False],
        prompt: ResponsePromptParam | None = None,
    ) -> Response: ...

    async def _fetch_response(
        self,
        system_instructions: str | None,
        input: str | list[TResponseInputItem],
        model_settings: ModelSettings,
        tools: list[Tool],
        output_schema: AgentOutputSchemaBase | None,
        handoffs: list[Handoff],
        previous_response_id: str | None = None,
        conversation_id: str | None = None,
        stream: Literal[True] | Literal[False] = False,
        prompt: ResponsePromptParam | None = None,
    ) -> Response | AsyncIterator[ResponseStreamEvent]:
        create_kwargs = self._build_response_create_kwargs(
            system_instructions=system_instructions,
            input=input,
            model_settings=model_settings,
            tools=tools,
            output_schema=output_schema,
            handoffs=handoffs,
            previous_response_id=previous_response_id,
            conversation_id=conversation_id,
            stream=True,
            prompt=prompt,
        )

        # No await below needs the caller's settings object.
        check = get_model_response_check(model_settings)
        del model_settings
        events = (
            self._iter_websocket_response_events(create_kwargs, check=check)
            if check is not None
            else self._iter_websocket_response_events(create_kwargs)
        )
        create_kwargs = {}
        if stream:
            return events

        final_response: Response | None = None
        terminal_event_type: str | None = None
        checked_output = _CheckedStreamOutput() if check is not None else None
        async for event in events:
            if checked_output is not None:
                event = checked_output.observe(event)
            event_type = getattr(event, "type", None)
            if isinstance(event, ResponseCompletedEvent):
                final_response = event.response
                terminal_event_type = event.type
            elif event_type in {"response.incomplete", "response.failed"}:
                terminal_event_type = cast(str, event_type)
                terminal_response = getattr(event, "response", None)

                # Close the owned iterator without advancing past a failed terminal event.
                try:
                    await self._close_stream_allowing_background_completion(events)
                except Exception as exc:
                    log_model_action_debug(
                        logger, "Ignoring stream cleanup error after terminal event", exc
                    )
                if check is not None:
                    check(event)
                raise response_terminal_failure_error(
                    terminal_event_type,
                    terminal_response if isinstance(terminal_response, Response) else None,
                )

        if final_response is None:
            if check is not None:
                check(None)
            terminal_event_hint = (
                f" Terminal event: `{terminal_event_type}`." if terminal_event_type else ""
            )
            raise RuntimeError(
                "Responses websocket stream ended without a terminal response payload."
                f"{terminal_event_hint}"
            )

        if check is not None and checked_output is not None:
            checked_output.finish(final_response)
            if checked_output.incomplete:
                check(None)
        return final_response

    async def _iter_websocket_response_events(
        self, create_kwargs: dict[str, Any], *, check: _ModelResponseCheck | None = None
    ) -> AsyncIterator[ResponseStreamEvent]:
        request_lock = self._get_ws_request_lock()
        lock_acquired = False
        received_any_event = False
        try:
            request_timeout = create_kwargs.get("timeout", omit)
            if _is_openai_omitted_value(request_timeout):
                request_timeout = getattr(self._client, "timeout", None)
            request_timeouts = self._get_websocket_request_timeouts(request_timeout)
            request_close_generation = self._ws_client_close_generation
            if request_timeouts.lock == 0 and not request_lock.locked():
                # `wait_for(..., timeout=0)` can time out before an uncontended acquire runs.
                await request_lock.acquire()
            elif request_timeouts.lock == 0:
                acquire = asyncio.create_task(request_lock.acquire())
                try:
                    await self._await_websocket_with_timeout(
                        acquire, request_timeouts.lock, "request lock wait"
                    )
                except asyncio.CancelledError:
                    # The waiter may already own the lock when cancellation reaches this request.
                    acquire.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await acquire
                        request_lock.release()
                    raise
            else:
                await self._await_websocket_with_timeout(
                    request_lock.acquire(),
                    request_timeouts.lock,
                    "request lock wait",
                )
            lock_acquired = True
            if check is not None:
                # Personal turns use a fresh connection for each request.
                await self._drop_websocket_connection()
            request_frame, ws_url, request_headers = await await_openai_websocket_handshake(
                lambda: self._prepare_websocket_request(create_kwargs),
                redact_url_errors=True,
            )
            retry_pre_event_disconnect = _should_retry_pre_event_websocket_disconnect()
            while True:
                connection: Any = None
                yielded_terminal_event = False
                sent_request_frame = False
                try:
                    connection = await self._await_websocket_with_timeout(
                        self._ensure_websocket_connection(
                            ws_url,
                            request_headers,
                            connect_timeout=request_timeouts.connect,
                            request_close_generation=request_close_generation,
                        ),
                        request_timeouts.connect,
                        "connect",
                    )
                    # Both the request lock and connection setup can outlive the input.
                    if check is not None:
                        await check.before_send()
                        _RequestContext.require_open()
                    if self._ws_client_close_generation != request_close_generation:
                        await self._drop_websocket_connection()
                        connection = None
                        raise _websocket_close_invalidation_error()

                    # Once we begin awaiting `send()`, treat the request as potentially
                    # transmitted to avoid replaying it on send/close races.
                    sent_request_frame = True
                    await self._await_websocket_with_timeout(
                        connection.send(json.dumps(request_frame, default=_json_dumps_default)),
                        request_timeouts.send,
                        "send",
                    )

                    while True:
                        frame = await self._await_websocket_with_timeout(
                            connection.recv(),
                            request_timeouts.recv,
                            "receive",
                        )
                        if frame is None:
                            raise RuntimeError(
                                "Responses websocket connection closed before a terminal "
                                "response event."
                            )

                        if isinstance(frame, bytes):
                            frame = frame.decode("utf-8")

                        payload = json.loads(frame)
                        event_type = payload.get("type")
                        if check is not None and not isinstance(event_type, str):
                            check(None)
                        if event_type == "error":
                            raise ResponsesWebSocketError(payload)
                        if check is not None and not received_any_event:
                            # A wrapper can await this request or each pull in a different task.
                            check.websocket_response_started = True
                        if event_type == "response.error":
                            received_any_event = True
                            raise ResponsesWebSocketError(payload)

                        # Successful websocket frames currently expose no per-request ID.
                        # Unlike the HTTP transport, the websocket upgrade response does not
                        # include `x-request-id`, and success events carry no equivalent field.
                        event = _construct_response_stream_event_from_payload(payload)
                        received_any_event = True
                        is_terminal_event = event_type in {
                            "response.completed",
                            "response.failed",
                            "response.incomplete",
                            "response.error",
                        }
                        if is_terminal_event:
                            yielded_terminal_event = True
                        if event_type == "response.completed":
                            _mark_transport_request_without_usage(getattr(event, "response", None))
                        if check is not None:
                            # A direct request can time out while closing the socket.
                            # Verify identity before recording the terminal frame's report.
                            check.check_stream_id(event)
                            if isinstance(event, ResponseCompletedEvent):
                                check.response_completed = True
                                check(event.response)
                            elif is_terminal_event:
                                check(event)
                        yield event

                        if is_terminal_event:
                            return
                except BaseException as exc:
                    is_non_terminal_generator_exit = (
                        isinstance(exc, GeneratorExit) and not yielded_terminal_event
                    )
                    if connection is not None:
                        if (
                            isinstance(exc, asyncio.CancelledError)
                            or is_non_terminal_generator_exit
                        ):
                            self._force_abort_websocket_connection(connection)
                            self._clear_websocket_connection_state()
                        elif not (yielded_terminal_event and isinstance(exc, GeneratorExit)):
                            try:
                                await self._drop_websocket_connection()
                            except BaseException as signal:
                                # Teardown can link the raw peer frame to a stop
                                # signal through another failure or task group.
                                if check is not None:
                                    for member, _, _ in _walk_checked_errors(signal, caller=exc):
                                        for link in _ERROR_LINKS:
                                            if link.__get__(member, type(member)) is exc:
                                                link.__set__(member, None)
                                raise

                    if isinstance(exc, Exception) and received_any_event:
                        _mark_websocket_response_started(exc)

                    is_pre_event_disconnect = (
                        not received_any_event
                        and isinstance(exc, Exception)
                        and self._should_wrap_pre_event_websocket_disconnect(exc)
                    )
                    # Do not replay a request after the frame was sent; the server may already
                    # be executing it even if no response event arrived yet.
                    is_retryable_pre_event_disconnect = (
                        is_pre_event_disconnect and not sent_request_frame
                    )
                    if (
                        isinstance(exc, Exception)
                        and self._ws_client_close_generation != request_close_generation
                    ):
                        _mark_websocket_close_invalidation(exc)
                        if is_pre_event_disconnect:
                            raise
                    if retry_pre_event_disconnect and is_retryable_pre_event_disconnect:
                        retry_pre_event_disconnect = False
                        continue
                    if is_pre_event_disconnect:
                        wrapped_disconnect = RuntimeError(
                            "Responses websocket connection closed before any response events "
                            "were received. The feature may not be enabled for this account/model "
                            "yet, or the server closed the connection."
                        )
                        setattr(  # noqa: B010
                            wrapped_disconnect,
                            "_openai_agents_ws_replay_safety",
                            "safe" if is_retryable_pre_event_disconnect else "unsafe",
                        )
                        if check is not None:
                            _mark_error_data_redacted(wrapped_disconnect)
                        raise wrapped_disconnect from exc
                    raise
        except Exception as error:
            if (
                check is None
                or check.retry_blocked
                or _is_error_data_redacted(error)
                or _failure_phase(error, websocket=True) != "response"
            ):
                raise
            # Classify disconnects before dropping peer messages, frames and tracebacks.
            safe: Exception
            if isinstance(error, (TimeoutError, asyncio.TimeoutError)):
                phase = _get_websocket_timeout_phase((error,))
                safe = TimeoutError(f"Responses websocket {phase or 'request'} timed out.")
                _mark_error_data_redacted(safe)
            else:
                try:
                    check(None)
                except _CheckedModelError as rejection:
                    if isinstance(error, ResponsesWebSocketError):
                        rejection._suggests_retry = error._suggests_retry
                    safe = rejection
                else:
                    raise
            if _did_start_websocket_response(error):
                _mark_websocket_response_started(safe)
            if _did_websocket_close_invalidate((error,)):
                _mark_websocket_close_invalidation(safe)
            raise safe from None
        finally:
            create_kwargs = {}
            request_headers = {}
            ws_url = ""
            if lock_acquired:
                try:
                    if check is not None:
                        await self._drop_websocket_connection()
                finally:
                    request_lock.release()
                    # Ordinary requests use the timeout on the runner's model task.
                    if check is None and received_any_event:
                        timeout = get_current_task_model_timeout_error()
                        if timeout is not None:
                            _mark_websocket_response_started(timeout)

    def _should_wrap_pre_event_websocket_disconnect(self, exc: Exception) -> bool:
        if isinstance(exc, UserError):
            return False
        if isinstance(exc, ResponsesWebSocketError):
            return False

        if isinstance(exc, RuntimeError):
            message = str(exc)
            if message.startswith("Responses websocket error:"):
                return False
            return message.startswith(
                "Responses websocket connection closed before a terminal response event."
            )

        return _is_websocket_disconnect_error(exc)

    def _get_websocket_request_timeouts(self, timeout: Any) -> _WebsocketRequestTimeouts:
        if timeout is None or _is_openai_omitted_value(timeout):
            return _WebsocketRequestTimeouts(lock=None, connect=None, send=None, recv=None)

        if isinstance(timeout, httpx2.Timeout) or is_legacy_httpx_instance(timeout, "Timeout"):
            return _WebsocketRequestTimeouts(
                lock=None if timeout.pool is None else float(timeout.pool),
                connect=None if timeout.connect is None else float(timeout.connect),
                send=None if timeout.write is None else float(timeout.write),
                recv=None if timeout.read is None else float(timeout.read),
            )

        if isinstance(timeout, int | float):
            timeout_seconds = float(timeout)
            return _WebsocketRequestTimeouts(
                lock=timeout_seconds,
                connect=timeout_seconds,
                send=timeout_seconds,
                recv=timeout_seconds,
            )

        return _WebsocketRequestTimeouts(lock=None, connect=None, send=None, recv=None)

    async def _await_websocket_with_timeout(
        self,
        awaitable: Awaitable[Any],
        timeout_seconds: float | None,
        phase: str,
    ) -> Any:
        if timeout_seconds is None:
            return await awaitable

        if timeout_seconds == 0:
            # `wait_for(..., timeout=0)` can time out before an immediately-ready awaitable runs.
            task = asyncio.ensure_future(awaitable)
            if not task.done():
                await asyncio.sleep(0)
            if task.done():
                return task.result()
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            raise TimeoutError(
                f"Responses websocket {phase} timed out after {timeout_seconds} seconds."
            )

        try:
            return await asyncio.wait_for(awaitable, timeout=timeout_seconds)
        except asyncio.TimeoutError as exc:
            raise TimeoutError(
                f"Responses websocket {phase} timed out after {timeout_seconds} seconds."
            ) from exc

    async def _prepare_websocket_request(
        self, create_kwargs: dict[str, Any]
    ) -> tuple[dict[str, Any], str, dict[str, str]]:
        await _refresh_openai_client_api_key_if_supported(self._client)

        request_kwargs = dict(create_kwargs)
        extra_headers_raw = request_kwargs.pop("extra_headers", None)
        if extra_headers_raw is None or _is_openai_omitted_value(extra_headers_raw):
            extra_headers_raw = {}
        extra_query = request_kwargs.pop("extra_query", None)
        extra_body = request_kwargs.pop("extra_body", None)
        # Request options like `timeout` are transport-level settings, not websocket
        # `response.create` payload fields. They are applied separately when sending/receiving.
        request_kwargs.pop("timeout", None)

        if not isinstance(extra_headers_raw, Mapping):
            raise UserError("Responses websocket extra headers must be a mapping.")

        handshake_headers = self._merge_websocket_headers(extra_headers_raw)
        ws_url = self._prepare_websocket_url(extra_query)

        frame: dict[str, Any] = {"type": "response.create"}
        for key, value in request_kwargs.items():
            if _is_openai_omitted_value(value):
                continue
            frame[key] = value

        frame["stream"] = True

        if extra_body is not None and not _is_openai_omitted_value(extra_body):
            if not isinstance(extra_body, Mapping):
                raise UserError("Responses websocket extra_body must be a mapping.")
            for key, value in extra_body.items():
                if _is_openai_omitted_value(value):
                    continue
                frame[str(key)] = value

        # Preserve websocket envelope fields regardless of `extra_body` contents.
        frame["type"] = "response.create"
        frame["stream"] = True

        return frame, ws_url, handshake_headers

    def _merge_websocket_headers(self, extra_headers: Mapping[str, Any]) -> dict[str, str]:
        return merge_openai_client_websocket_headers(
            self._client,
            extra_headers=extra_headers,
        )

    def _prepare_websocket_url(self, extra_query: Any) -> str:
        base_url = prepare_openai_client_websocket_base_url(
            self._client,
            extra_query=extra_query,
            context="Responses websocket",
        )
        path = base_url.path.rstrip("/") + "/responses"
        return str(base_url.copy_with(path=path))

    async def _ensure_websocket_connection(
        self,
        ws_url: str,
        headers: Mapping[str, str],
        *,
        connect_timeout: float | None,
        request_close_generation: int | None = None,
    ) -> Any:
        running_loop = asyncio.get_running_loop()
        identity = hashlib.sha256(
            json.dumps(
                [ws_url, sorted((str(key).lower(), str(value)) for key, value in headers.items())]
            ).encode()
        ).digest()

        try:
            if (
                request_close_generation is not None
                and self._ws_client_close_generation != request_close_generation
            ):
                raise _websocket_close_invalidation_error()

            if self._ws_connection is not None and self._ws_connection_identity == identity:
                if (
                    self._ws_connection_loop_ref is not None
                    and self._ws_connection_loop_ref() is running_loop
                    and self._is_websocket_connection_reusable(self._ws_connection)
                ):
                    return self._ws_connection
            if self._ws_connection is not None:
                await self._drop_websocket_connection()
            if (
                request_close_generation is not None
                and self._ws_client_close_generation != request_close_generation
            ):
                raise _websocket_close_invalidation_error()
            self._ws_connection = await self._open_websocket_connection(
                ws_url,
                headers,
                connect_timeout=connect_timeout,
            )
            self._ws_connection_identity = identity
            self._ws_connection_loop_ref = weakref.ref(running_loop)
            return self._ws_connection
        finally:
            headers = {}
            ws_url = ""

    def _is_websocket_connection_reusable(self, connection: Any) -> bool:
        try:
            state = getattr(connection, "state", None)
            state_name = getattr(state, "name", None)
            if isinstance(state_name, str):
                return state_name == "OPEN"

            closed = getattr(connection, "closed", None)
            if isinstance(closed, bool):
                return not closed

            is_open = getattr(connection, "open", None)
            if isinstance(is_open, bool):
                return is_open

            close_code = getattr(connection, "close_code", None)
            if close_code is not None:
                return False
        except Exception:
            return False

        return True

    async def close(self) -> None:
        """Close the persistent websocket connection, if one is open."""
        self._ws_client_close_generation += 1
        request_lock = self._get_current_loop_ws_request_lock()
        if request_lock is not None and request_lock.locked():
            if self._ws_connection is not None:
                self._force_abort_websocket_connection(self._ws_connection)
            self._clear_websocket_connection_state()
            return

        await self._drop_websocket_connection()

    def _get_current_loop_ws_request_lock(self) -> asyncio.Lock | None:
        if self._ws_request_lock is None or self._ws_request_lock_loop_ref is None:
            return None

        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            return None

        if self._ws_request_lock_loop_ref() is not running_loop:
            return None

        return self._ws_request_lock

    def _force_abort_websocket_connection(self, connection: Any) -> None:
        """Best-effort fallback for cross-loop cleanup when awaiting close() fails."""
        try:
            transport = getattr(connection, "transport", None)
            if transport is not None:
                abort = getattr(transport, "abort", None)
                if callable(abort):
                    abort()
                    return
                close_transport = getattr(transport, "close", None)
                if callable(close_transport):
                    close_transport()
                    return
        except Exception:
            pass

    def _force_drop_websocket_connection_sync(self) -> None:
        """Synchronously abort and clear cached websocket state without awaiting close()."""
        self._ws_client_close_generation += 1
        if self._ws_connection is not None:
            self._force_abort_websocket_connection(self._ws_connection)
        self._clear_websocket_connection_state()
        # Also clear the loop-bound lock so closed-loop models don't retain stale lock state.
        self._ws_request_lock = None
        self._ws_request_lock_loop_ref = None

    def _clear_websocket_connection_state(self) -> None:
        """Clear cached websocket connection metadata."""
        self._ws_connection = None
        self._ws_connection_identity = None
        self._ws_connection_loop_ref = None

    async def _drop_websocket_connection(self) -> None:
        if self._ws_connection is None:
            self._clear_websocket_connection_state()
            return

        try:
            await self._ws_connection.close()
        except BaseException as error:
            self._force_abort_websocket_connection(self._ws_connection)
            if not isinstance(error, Exception):
                raise
        finally:
            self._clear_websocket_connection_state()

    async def _open_websocket_connection(
        self,
        ws_url: str,
        headers: Mapping[str, str],
        *,
        connect_timeout: float | None,
    ) -> Any:
        try:
            from websockets.asyncio.client import connect
        except ImportError as exc:
            raise UserError(
                "OpenAIResponsesWSModel requires the `websockets` package. "
                "Install `websockets` or `openai[realtime]`."
            ) from exc

        connect_kwargs: dict[str, Any] = {
            "user_agent_header": None,
            "additional_headers": dict(headers),
            "logger": get_openai_websocket_logger(),
            "max_size": None,
            "open_timeout": connect_timeout,
        }
        if "ping_interval" in self._websocket_options:
            connect_kwargs["ping_interval"] = self._websocket_options["ping_interval"]
        if "ping_timeout" in self._websocket_options:
            connect_kwargs["ping_timeout"] = self._websocket_options["ping_timeout"]
        if "max_size" in self._websocket_options:
            connect_kwargs["max_size"] = self._websocket_options["max_size"]

        try:
            return await await_openai_websocket_handshake(
                lambda: connect(ws_url, **connect_kwargs), redact_url_errors=True
            )
        finally:
            headers = {}
            connect_kwargs = {}
            ws_url = ""


@dataclass
class ConvertedTools:
    tools: list[ResponsesToolParam]
    includes: list[ResponseIncludable]
    tool_choice: response_create_params.ToolChoice | Omit = omit


class Converter:
    @classmethod
    def _convert_shell_environment(cls, environment: ShellToolEnvironment | None) -> dict[str, Any]:
        """Convert shell environment settings to OpenAI payload shape."""
        if environment is None:
            return {"type": "local"}
        if not isinstance(environment, Mapping):
            raise UserError("Shell environment must be a mapping.")

        payload = dict(environment)
        if "type" not in payload:
            payload["type"] = "local"
        return payload

    @classmethod
    def convert_tool_choice(
        cls,
        tool_choice: Literal["auto", "required", "none"] | str | MCPToolChoice | None,
        *,
        tools: Sequence[Tool] | None = None,
        handoffs: Sequence[Handoff[Any, Any]] | None = None,
        tool_params: Sequence[ResponsesToolParam] = (),
        model: str | ChatModel | None = None,
    ) -> response_create_params.ToolChoice | Omit:
        if tool_choice is None:
            return omit
        elif isinstance(tool_choice, MCPToolChoice):
            return {
                "server_label": tool_choice.server_label,
                "type": "mcp",
                "name": tool_choice.name,
            }
        elif tool_choice == "required":
            cls._validate_required_tool_choice(tools=tools)
            return "required"
        elif tool_choice == "auto":
            return "auto"
        elif tool_choice == "none":
            return "none"
        elif tool_choice in {
            "computer",
            "computer_use",
            "computer_use_preview",
        } and cls._has_computer_tool(tools):
            return cls._convert_builtin_computer_tool_choice(
                tool_choice=tool_choice,
                model=model,
            )
        elif tool_choice == "shell" and cls._has_shell_tool(tools):
            return {
                "type": "shell",
            }
        elif tool_choice == "apply_patch" and cls._has_apply_patch_tool(tools):
            return {
                "type": "apply_patch",
            }
        elif tool_choice in {
            "code_interpreter",
            "computer_use_preview",
            "file_search",
            "image_generation",
            "mcp",
            "programmatic_tool_calling",
            "web_search",
            "web_search_preview",
        }:
            # WebSearchTool advertises web_search for both search selectors.
            hosted_type = "web_search" if tool_choice == "web_search_preview" else tool_choice
            if not any(tool["type"] == hosted_type for tool in tool_params) and any(
                tool["type"] == "function"
                and tool["name"] == tool_choice
                and not tool.get("defer_loading")
                and "direct" in (tool.get("allowed_callers") or ["direct"])
                for tool in tool_params
            ):
                return {"type": "function", "name": tool_choice}
            return cast(response_create_params.ToolChoice, {"type": tool_choice})
        else:
            cls._validate_named_function_tool_choice(
                tool_choice,
                tools=tools,
                handoffs=handoffs,
            )
            return {
                "type": "function",
                "name": tool_choice,
            }

    @classmethod
    def _validate_required_tool_choice(
        cls,
        *,
        tools: Sequence[Tool] | None,
    ) -> None:
        """Reject required tool choice only when deferred tools cannot surface any tool call."""
        if not tools:
            return

        if any(isinstance(tool, ToolSearchTool) for tool in tools):
            return

        if has_required_tool_search_surface(list(tools)):
            raise UserError(
                "tool_choice='required' is not currently supported when deferred-loading "
                "Responses tools are configured without ToolSearchTool() on the OpenAI "
                "Responses API. Add ToolSearchTool() or use `auto`."
            )

    @classmethod
    def _validate_named_function_tool_choice(
        cls,
        tool_choice: str,
        *,
        tools: Sequence[Tool] | None,
        handoffs: Sequence[Handoff[Any, Any]] | None = None,
    ) -> None:
        """Reject named tool choices that would point at unsupported namespace surfaces."""
        if not tools and not handoffs:
            return

        top_level_function_names: set[str] = set()
        all_local_function_names: set[str] = set()
        deferred_only_function_names: set[str] = set()
        namespaced_function_names: set[str] = set()
        namespace_names: set[str] = set()
        has_hosted_tool_search = any(isinstance(tool, ToolSearchTool) for tool in tools or ())

        for handoff in handoffs or ():
            top_level_function_names.add(handoff.tool_name)
            all_local_function_names.add(handoff.tool_name)

        for tool in tools or ():
            if not isinstance(tool, FunctionTool):
                continue

            all_local_function_names.add(tool.name)
            explicit_namespace = get_explicit_function_tool_namespace(tool)
            if explicit_namespace is None:
                if tool.defer_loading:
                    deferred_only_function_names.add(tool.name)
                else:
                    top_level_function_names.add(tool.name)
                continue

            namespaced_function_names.add(tool.name)
            namespace_names.add(explicit_namespace)

        if (
            tool_choice == "tool_search"
            and has_hosted_tool_search
            and tool_choice not in all_local_function_names
        ):
            raise UserError(
                "tool_choice='tool_search' is not supported for ToolSearchTool() on the "
                "OpenAI Responses API. Use `auto` or `required`, or target a real "
                "top-level function tool named `tool_search`."
            )
        if (
            tool_choice == "tool_search"
            and not has_hosted_tool_search
            and tool_choice not in all_local_function_names
        ):
            raise UserError(
                "tool_choice='tool_search' requires ToolSearchTool() or a real top-level "
                "function tool named `tool_search` on the OpenAI Responses API."
            )
        if (
            tool_choice in namespaced_function_names and tool_choice not in top_level_function_names
        ) or (tool_choice in namespace_names and tool_choice not in top_level_function_names):
            raise UserError(
                "Named tool_choice must target a callable tool, not a namespace wrapper or "
                "bare inner name from tool_namespace(), on the OpenAI Responses API. Use "
                "`auto`, `required`, `none`, or target a top-level or qualified namespaced "
                "function tool."
            )
        if (
            tool_choice in deferred_only_function_names
            and tool_choice not in top_level_function_names
        ):
            raise UserError(
                "Named tool_choice is not currently supported for deferred-loading function "
                "tools on the OpenAI Responses API. Use `auto`, `required`, `none`, or load "
                "the tool via ToolSearchTool() first."
            )

    @classmethod
    def _has_shell_tool(cls, tools: Sequence[Tool] | None) -> bool:
        return any(isinstance(tool, ShellTool) for tool in tools or ())

    @classmethod
    def _has_apply_patch_tool(cls, tools: Sequence[Tool] | None) -> bool:
        return any(isinstance(tool, ApplyPatchTool) for tool in tools or ())

    @classmethod
    def _has_computer_tool(cls, tools: Sequence[Tool] | None) -> bool:
        return any(isinstance(tool, ComputerTool) for tool in tools or ())

    @classmethod
    def _has_unresolved_computer_tool(cls, tools: Sequence[Tool] | None) -> bool:
        return any(
            isinstance(tool, ComputerTool)
            and not isinstance(tool.computer, Computer | AsyncComputer)
            for tool in tools or ()
        )

    @classmethod
    def _is_preview_computer_model(cls, model: str | ChatModel | None) -> bool:
        return isinstance(model, str) and model.startswith("computer-use-preview")

    @classmethod
    def _is_ga_computer_model(cls, model: str | ChatModel | None) -> bool:
        return isinstance(model, str) and (
            model.startswith("gpt-5.4") or model.startswith("gpt-5.5")
        )

    @classmethod
    def resolve_computer_tool_model(
        cls,
        *,
        request_model: str | ChatModel | None,
        tools: Sequence[Tool] | None,
    ) -> str | ChatModel | None:
        if not cls._has_computer_tool(tools):
            return None
        return request_model

    @classmethod
    def _should_use_preview_computer_tool(
        cls,
        *,
        model: str | ChatModel | None,
        tool_choice: Literal["auto", "required", "none"] | str | MCPToolChoice | None,
    ) -> bool:
        # Choose the computer tool wire shape from the effective request model when we know it.
        # For prompt-managed calls that omit `model`, default to the released preview payload
        # unless the caller explicitly opts into a GA computer-tool selector. The prompt may pin
        # a different model than the local default, so we must not infer the wire shape from
        # `self.model` when the request payload itself omits `model`.
        if cls._is_preview_computer_model(model):
            return True
        if model is not None:
            return False
        if isinstance(tool_choice, str) and tool_choice in {"computer", "computer_use"}:
            return False
        return True

    @classmethod
    def _convert_builtin_computer_tool_choice(
        cls,
        *,
        tool_choice: Literal["auto", "required", "none"] | str | MCPToolChoice | None,
        model: str | ChatModel | None,
    ) -> response_create_params.ToolChoice:
        # Preview models only support the preview computer tool selector, even if callers force
        # a GA-era alias such as "computer" or "computer_use".
        if cls._is_preview_computer_model(model):
            return {
                "type": "computer_use_preview",
            }
        if cls._should_use_preview_computer_tool(model=model, tool_choice=tool_choice):
            return {
                "type": "computer_use_preview",
            }
        # `computer_use` is a compatibility alias, but the GA built-in tool surface is `computer`.
        return {
            "type": "computer",
        }

    @classmethod
    def get_response_format(
        cls, output_schema: AgentOutputSchemaBase | None
    ) -> ResponseTextConfigParam | Omit:
        if output_schema is None or output_schema.is_plain_text():
            return omit
        else:
            return {
                "format": {
                    "type": "json_schema",
                    "name": "final_output",
                    "schema": output_schema.json_schema(),
                    "strict": output_schema.is_strict_json_schema(),
                }
            }

    @classmethod
    def convert_tools(
        cls,
        tools: list[Tool],
        handoffs: list[Handoff[Any, Any]],
        *,
        allow_opaque_tool_search_surface: bool = False,
        model: str | ChatModel | None = None,
        tool_choice: Literal["auto", "required", "none"] | str | MCPToolChoice | None = None,
    ) -> ConvertedTools:
        converted_tools: list[ResponsesToolParam | None] = []
        includes: list[ResponseIncludable] = []
        namespace_index_by_name: dict[str, int] = {}
        namespace_tools_by_name: dict[str, list[FunctionToolParam]] = {}
        namespace_descriptions: dict[str, str] = {}
        use_preview_computer_tool = cls._should_use_preview_computer_tool(
            model=model,
            tool_choice=tool_choice,
        )
        validate_responses_tool_search_configuration(
            tools,
            allow_opaque_search_surface=allow_opaque_tool_search_surface,
        )

        computer_tools = [tool for tool in tools if isinstance(tool, ComputerTool)]
        if len(computer_tools) > 1:
            raise UserError(f"You can only provide one computer tool. Got {len(computer_tools)}")

        for tool in tools:
            namespace_name = (
                get_explicit_function_tool_namespace(tool)
                if isinstance(tool, FunctionTool)
                else None
            )
            if isinstance(tool, FunctionTool) and namespace_name:
                if namespace_name not in namespace_index_by_name:
                    namespace_index_by_name[namespace_name] = len(converted_tools)
                    converted_tools.append(None)
                    namespace_tools_by_name[namespace_name] = []
                    namespace_descriptions[namespace_name] = (
                        get_function_tool_namespace_description(tool) or ""
                    )
                else:
                    expected_description = namespace_descriptions.get(namespace_name)
                    actual_description = get_function_tool_namespace_description(tool) or ""
                    if expected_description != actual_description:
                        raise UserError(
                            f"All tools in namespace '{namespace_name}' must share the same "
                            "description."
                        )

                converted_tool, include = cls._convert_function_tool(
                    tool,
                    include_defer_loading=True,
                )
                namespace_tools_by_name[namespace_name].append(converted_tool)
                if include:
                    includes.append(include)
                continue

            converted_non_namespace_tool, include = cls._convert_tool(
                tool,
                use_preview_computer_tool=use_preview_computer_tool,
            )
            converted_tools.append(converted_non_namespace_tool)
            if include:
                includes.append(include)

        for namespace_name, index in namespace_index_by_name.items():
            namespace_payload: _NamespaceToolParam = {
                "type": "namespace",
                "name": namespace_name,
                "description": namespace_descriptions[namespace_name],
                "tools": namespace_tools_by_name[namespace_name],
            }
            converted_tools[index] = _require_responses_tool_param(namespace_payload)

        for handoff in handoffs:
            converted_tools.append(cls._convert_handoff_tool(handoff))

        tool_params = [tool for tool in converted_tools if tool is not None]
        resolved_choice = cls.convert_tool_choice(
            tool_choice, tools=tools, handoffs=handoffs, model=model, tool_params=tool_params
        )
        validate_responses_programmatic_tool_calling_configuration(
            tools,
            tool_choice=resolved_choice["type"] if isinstance(resolved_choice, dict) else None,
            allow_opaque_tool_search_surface=allow_opaque_tool_search_surface,
        )
        return ConvertedTools(tools=tool_params, includes=includes, tool_choice=resolved_choice)

    @classmethod
    def _convert_function_tool(
        cls,
        tool: FunctionTool,
        *,
        include_defer_loading: bool = True,
    ) -> tuple[FunctionToolParam, ResponseIncludable | None]:
        function_tool_param: FunctionToolParam = {
            "name": tool.name,
            "parameters": tool.params_json_schema,
            "strict": tool.strict_json_schema,
            "type": "function",
            "description": tool.description,
        }
        if include_defer_loading and tool.defer_loading:
            function_tool_param["defer_loading"] = True
        if tool.allowed_callers is not None:
            function_tool_param["allowed_callers"] = tool.allowed_callers
        if tool.output_json_schema is not None:
            function_tool_param["output_schema"] = tool.output_json_schema
        return function_tool_param, None

    @classmethod
    def _convert_preview_computer_tool(cls, tool: ComputerTool[Any]) -> ResponsesToolParam:
        computer = tool.computer
        if not isinstance(computer, Computer | AsyncComputer):
            raise UserError(
                "Computer tool is not initialized for serialization. Call "
                "resolve_computer({ tool, run_context }) with a run context first "
                "when building payloads manually."
            )
        environment = computer.environment
        dimensions = computer.dimensions
        if environment is None or dimensions is None:
            raise UserError(
                "Preview computer tool payloads require `environment` and `dimensions` on the "
                "Computer/AsyncComputer implementation."
            )
        return _require_responses_tool_param(
            {
                "type": "computer_use_preview",
                "environment": environment,
                "display_width": dimensions[0],
                "display_height": dimensions[1],
            }
        )

    @classmethod
    def _convert_tool(
        cls,
        tool: Tool,
        *,
        use_preview_computer_tool: bool = False,
    ) -> tuple[ResponsesToolParam, ResponseIncludable | None]:
        """Returns converted tool and includes"""

        if isinstance(tool, FunctionTool):
            return cls._convert_function_tool(tool)
        elif isinstance(tool, WebSearchTool):
            web_search_tool: dict[str, Any] = {
                "type": "web_search",
                "filters": tool.filters.model_dump() if tool.filters is not None else None,
                "user_location": tool.user_location,
                "search_context_size": tool.search_context_size,
            }
            if tool.external_web_access is not None:
                web_search_tool["external_web_access"] = tool.external_web_access
            if tool.search_content_types is not None:
                web_search_tool["search_content_types"] = list(tool.search_content_types)
            if tool.image_settings is not None:
                web_search_tool["image_settings"] = dict(tool.image_settings)
            web_search_include: ResponseIncludable | None = (
                "web_search_call.results"
                if tool.search_content_types is not None and "image" in tool.search_content_types
                else None
            )
            return (
                _require_responses_tool_param(web_search_tool),
                web_search_include,
            )
        elif isinstance(tool, FileSearchTool):
            file_search_tool_param: FileSearchToolParam = {
                "type": "file_search",
                "vector_store_ids": tool.vector_store_ids,
            }
            if tool.max_num_results is not None:
                if (
                    isinstance(tool.max_num_results, bool)
                    or not isinstance(tool.max_num_results, int)
                    or not 0 <= tool.max_num_results <= 50
                ):
                    raise UserError(
                        "FileSearchTool max_num_results must be zero, an integer between 1 and 50, "
                        "or None."
                    )
                # Zero intentionally follows the released provider-default path, just like None.
                if tool.max_num_results > 0:
                    file_search_tool_param["max_num_results"] = tool.max_num_results
            if tool.ranking_options:
                file_search_tool_param["ranking_options"] = tool.ranking_options
            if tool.filters:
                file_search_tool_param["filters"] = tool.filters

            include: ResponseIncludable | None = (
                "file_search_call.results" if tool.include_search_results else None
            )
            return file_search_tool_param, include
        elif isinstance(tool, ComputerTool):
            return (
                cls._convert_preview_computer_tool(tool)
                if use_preview_computer_tool
                else _require_responses_tool_param({"type": "computer"}),
                None,
            )
        elif isinstance(tool, CustomTool):
            custom_tool_param: CustomToolParam = tool.tool_config
            return custom_tool_param, None
        elif isinstance(tool, HostedMCPTool):
            return tool.tool_config, None
        elif isinstance(tool, ApplyPatchTool):
            tool_config = getattr(tool, "tool_config", None)
            if tool_config is not None:
                converted_tool_config = dict(tool_config)
            else:
                converted_tool_config = dict(ApplyPatchToolParam(type="apply_patch"))
            if tool.allowed_callers is not None:
                converted_tool_config["allowed_callers"] = tool.allowed_callers
            return _require_responses_tool_param(converted_tool_config), None
        elif isinstance(tool, ShellTool):
            shell_tool_config: dict[str, Any] = {
                "type": "shell",
                "environment": cls._convert_shell_environment(tool.environment),
            }
            if tool.allowed_callers is not None:
                shell_tool_config["allowed_callers"] = tool.allowed_callers
            return (
                _require_responses_tool_param(shell_tool_config),
                None,
            )
        elif isinstance(tool, ImageGenerationTool):
            return cast(ResponsesToolParam, tool.tool_config), None
        elif isinstance(tool, CodeInterpreterTool):
            return tool.tool_config, None
        elif isinstance(tool, LocalShellTool):
            return LocalShell(type="local_shell"), None
        elif isinstance(tool, ToolSearchTool):
            tool_search_tool_param = ToolSearchToolParam(type="tool_search")
            if isinstance(tool.description, str):
                tool_search_tool_param["description"] = tool.description
            if tool.execution is not None:
                tool_search_tool_param["execution"] = tool.execution
            if tool.parameters is not None:
                tool_search_tool_param["parameters"] = tool.parameters
            return tool_search_tool_param, None
        elif isinstance(tool, ProgrammaticToolCallingTool):
            return _require_responses_tool_param({"type": "programmatic_tool_calling"}), None
        else:
            raise UserError(f"Unknown tool type: {type(tool)}, tool")

    @classmethod
    def _convert_handoff_tool(cls, handoff: Handoff) -> ResponsesToolParam:
        return FunctionToolParam(
            name=handoff.tool_name,
            parameters=handoff.input_json_schema,
            strict=handoff.strict_json_schema,
            type="function",
            description=handoff.tool_description,
        )
