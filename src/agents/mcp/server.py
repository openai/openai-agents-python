from __future__ import annotations

import abc
import asyncio
import inspect
import json
import math
import sys
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterator
from contextlib import (
    AbstractAsyncContextManager,
    AsyncExitStack,
    asynccontextmanager,
    contextmanager,
)
from contextvars import Context, ContextVar, copy_context
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, NoReturn, TypeVar, Union, cast

import anyio

if sys.version_info < (3, 11):
    from exceptiongroup import BaseExceptionGroup  # pyright: ignore[reportMissingImports]
from anyio import ClosedResourceError
from mcp import ClientSession, StdioServerParameters, Tool as MCPTool, stdio_client
from mcp.client.session import MessageHandlerFnT
from mcp.client.sse import sse_client
from mcp.shared.message import SessionMessage
from mcp.types import (
    CallToolResult,
    GetPromptResult,
    InitializeResult,
    ListPromptsResult,
    ListResourcesResult,
    ListResourceTemplatesResult,
    ListToolsResult,
    PaginatedRequestParams,
    ReadResourceResult,
)
from typing_extensions import NotRequired, TypedDict

from .. import _debug
from ..exceptions import UserError, _raise_preserving_context
from ..logger import (
    log_tool_action_debug,
    log_tool_action_error,
    logger,
)
from ..run_context import RunContextWrapper
from ..tool import ToolErrorFunction
from ..tool_guardrails import ToolInputGuardrail, ToolOutputGuardrail
from ..util._asyncio_tasks import _RequestContext
from ..util._types import MaybeAwaitable
from . import _compat as mcp_compat
from ._compat import (
    MCP_HTTPX,
    MCP_V2,
    MCPError,
    clear_result_next_cursor,
    create_v2_client,
    http_reason_phrase,
    http_status_code,
    is_http_connect_error,
    is_http_request_error,
    is_http_status_error,
    is_http_timeout_error,
    is_mcp_connection_closed_error,
    is_mcp_timeout_error,
    resource_uri,
    result_next_cursor,
    streamable_http_client_v2,
    tool_input_schema,
)
from ._logging import get_mcp_server_log_message, get_mcp_server_log_name
from .util import (
    HttpClientFactory,
    MCPToolCustomDataExtractor,
    MCPToolMetaResolver,
    ToolFilter,
    ToolFilterContext,
    ToolFilterStatic,
    _check_mcp_dispatch,
    _current_mcp_call_check,
    _get_tool_approval_policy,
    _invocation_tool_snapshot,
    _mcp_call_check,
    _mcp_invocation_tool,
    _mcp_transport_context,
    _MCPDispatchRejected,
    _tool_definition_digest,
)


class RequireApprovalToolList(TypedDict, total=False):
    tool_names: list[str]


class RequireApprovalObject(TypedDict, total=False):
    always: RequireApprovalToolList
    never: RequireApprovalToolList


RequireApprovalPolicy = Literal["always", "never"]
RequireApprovalMapping = dict[str, RequireApprovalPolicy]
if TYPE_CHECKING:
    LocalMCPApprovalCallable = Callable[
        [RunContextWrapper[Any], "AgentBase", MCPTool],
        MaybeAwaitable[bool],
    ]
else:
    LocalMCPApprovalCallable = Callable[..., Any]

if TYPE_CHECKING:
    RequireApprovalSetting = (
        RequireApprovalPolicy
        | RequireApprovalObject
        | RequireApprovalMapping
        | LocalMCPApprovalCallable
        | bool
        | None
    )
else:
    RequireApprovalSetting = Union[  # noqa: UP007
        RequireApprovalPolicy,
        RequireApprovalObject,
        RequireApprovalMapping,
        LocalMCPApprovalCallable,
        bool,
        None,
    ]


T = TypeVar("T")
GetSessionIdCallback = Callable[[], str | None]

_streamable_http_module = __import__(
    "mcp.client.streamable_http", fromlist=["StreamableHTTPTransport"]
)
StreamableHTTPTransport = cast(Any, vars(_streamable_http_module)["StreamableHTTPTransport"])
streamablehttp_client = vars(_streamable_http_module).get("streamablehttp_client")

_SAFE_EXCEPTION_GROUP_MESSAGE = "MCP request failed with additional errors."
_SAFE_EXCEPTION_MESSAGE = "An additional error occurred during the MCP request."


def _snapshot_tools(tools: list[MCPTool]) -> list[MCPTool]:
    """Return deep-copied tools so callers cannot mutate cached schemas."""
    return [tool.model_copy(deep=True) for tool in tools]


def _client_session_read_timeout(timeout_seconds: float | None) -> timedelta | float | None:
    """Convert an MCP read timeout while intentionally treating zero as no timeout."""
    if timeout_seconds is None:
        return None
    if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, int | float):
        raise TypeError("client_session_timeout_seconds must be a number of seconds or None.")
    if timeout_seconds == 0:
        return None
    try:
        is_finite = math.isfinite(timeout_seconds)
    except OverflowError as error:
        raise ValueError(
            "client_session_timeout_seconds must fit in a datetime.timedelta."
        ) from error
    if not is_finite or timeout_seconds < 0:
        raise ValueError("client_session_timeout_seconds must be zero or a positive finite value.")
    if timeout_seconds < timedelta.resolution.total_seconds():
        raise ValueError("client_session_timeout_seconds must be zero or at least one microsecond.")
    try:
        timeout = timedelta(seconds=timeout_seconds)
    except OverflowError as error:
        raise ValueError(
            "client_session_timeout_seconds must fit in a datetime.timedelta."
        ) from error
    return timeout_seconds if MCP_V2 else timeout


def _validate_retry_backoff_seconds_max(value: float | None) -> None:
    """Validate the optional maximum retry delay."""
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise TypeError("retry_backoff_seconds_max must be a number of seconds or None.")
    try:
        is_finite = math.isfinite(value)
    except OverflowError as error:
        raise ValueError(
            "retry_backoff_seconds_max must be a non-negative finite number of seconds or None."
        ) from error
    if not is_finite or value < 0:
        raise ValueError(
            "retry_backoff_seconds_max must be a non-negative finite number of seconds or None."
        )


def _transport_error_urls_are_safe(
    http_error: Exception,
) -> bool:
    """Return whether one HTTPX exception contains only credential-safe URLs."""
    request_urls: list[str] = []
    try:
        request_urls.append(str(cast(Any, http_error).request.url))
    except RuntimeError:
        pass

    if is_http_status_error(http_error):
        original_response = cast(Any, http_error).response
        for response in [*original_response.history, original_response]:
            try:
                response_url = response.request.url
            except RuntimeError:
                return False

            request_urls.append(str(response_url))
            redirect_location = response.headers.get("location")
            if redirect_location is not None:
                try:
                    request_urls.append(str(response_url.join(redirect_location)))
                except mcp_compat.HTTP_INVALID_URL_TYPES + (ValueError,):
                    return False

    return all(get_mcp_server_log_name(url) == url for url in request_urls)


@contextmanager
def _isolate_retry_cancellation(failure: BaseException, *, checked: bool) -> Iterator[None]:
    """Keep a checked retry's interruption separate from its preceding attempt."""
    try:
        yield
    except asyncio.CancelledError as cancelled:
        if checked and cancelled.__context__ is failure:
            cancelled.__context__ = None
        raise


def _safe_transport_cause(http_error: Exception) -> Exception | None:
    """Keep an unchained transport exception only when its HTTPX URLs are credential-safe."""
    if not _is_http_transport_error(http_error):
        return http_error

    if not _transport_error_urls_are_safe(http_error):
        return None
    if BaseException.__getattribute__(http_error, "__cause__") is not None:
        return None
    if BaseException.__getattribute__(http_error, "__context__") is not None:
        return None
    if BaseException.__getattribute__(http_error, "__dict__").get("__notes__"):
        return None

    return http_error


def _first_unsafe_transport_error(http_errors: list[Exception]) -> Exception | None:
    """Return the first transport error whose HTTPX URLs require sanitization."""
    return next(
        (
            error
            for error in http_errors
            if _is_http_transport_error(error) and not _transport_error_urls_are_safe(error)
        ),
        None,
    )


def _first_unretainable_transport_error(http_errors: list[Exception]) -> Exception | None:
    """Return the first transport error that cannot be retained as an exception cause."""
    return next((error for error in http_errors if _safe_transport_cause(error) is None), None)


def _is_http_transport_error(error: BaseException) -> bool:
    """Return whether an exception is an HTTPX transport error."""
    return is_http_status_error(error) or is_http_request_error(error)


def _credential_safe_exception_group(error_group: BaseExceptionGroup) -> BaseExceptionGroup:
    """Replace an exception group with a fixed-data graph that retains control semantics."""
    safe_exceptions = [
        _credential_safe_exception_group(error)
        if isinstance(error, BaseExceptionGroup)
        else _credential_safe_exception_leaf(error)
        for error in error_group.exceptions
    ]
    return BaseExceptionGroup(_SAFE_EXCEPTION_GROUP_MESSAGE, safe_exceptions)


def _credential_safe_exception_leaf(error: BaseException) -> BaseException:
    """Create a fixed-data replacement for one retained exception leaf."""
    if isinstance(error, asyncio.CancelledError):
        return asyncio.CancelledError()
    if isinstance(error, KeyboardInterrupt):
        return KeyboardInterrupt()
    if isinstance(error, SystemExit):
        return SystemExit()
    if isinstance(error, GeneratorExit):
        return GeneratorExit()
    if isinstance(error, Exception):
        return RuntimeError(_SAFE_EXCEPTION_MESSAGE)
    return BaseException(_SAFE_EXCEPTION_MESSAGE)


def _log_transport_warning(message: str, http_error: Exception) -> None:
    """Transport warnings have been retaining only fixed failure diagnostics."""
    if is_http_status_error(http_error):
        diagnostic = f"HTTP error {http_status_code(http_error)}"
    elif is_http_connect_error(http_error):
        diagnostic = "Connection lost. The server may have disconnected."
    elif is_http_timeout_error(http_error):
        diagnostic = "Connection timeout."
    else:
        diagnostic = "Request failed."
    logger.warning("%s: %s", message, diagnostic, stacklevel=3)


def _get_cleanup_transport_error_message(http_error: Exception) -> str:
    """Return the cleanup warning message for an HTTPX transport failure."""
    if is_http_status_error(http_error):
        return "HTTP error during cleanup of MCP server"
    if is_http_connect_error(http_error):
        return "Connection error during cleanup of MCP server"
    if is_http_timeout_error(http_error):
        return "Timeout error during cleanup of MCP server"
    return "Request error during cleanup of MCP server"


def _log_cleanup_transport_warning(message: str) -> None:
    """Log a fixed cleanup warning without retaining the transport exception."""
    logger.warning("%s", message, stacklevel=3)


def _create_default_streamable_http_client(
    headers: dict[str, str] | None = None,
    timeout: Any = None,
    auth: Any = None,
) -> Any:
    kwargs: dict[str, Any] = {"follow_redirects": False}
    if MCP_V2:
        _validate_v2_http_auth(auth)
        if timeout is not None:
            kwargs["timeout"] = timeout
        if headers is not None:
            kwargs["headers"] = headers
        if auth is not None:
            kwargs["auth"] = auth
        return MCP_HTTPX.AsyncClient(**kwargs)

    if timeout is not None:
        kwargs["timeout"] = timeout
    if headers is not None:
        kwargs["headers"] = headers
    if auth is not None:
        kwargs["auth"] = auth
    return MCP_HTTPX.AsyncClient(**kwargs)


def _validate_v2_http_auth(auth: Any) -> None:
    if auth is None or isinstance(auth, MCP_HTTPX.Auth):
        return
    raise UserError(
        "MCP Python SDK v2 requires auth to be an httpx2.Auth instance. "
        "Use httpx2 authentication, configure an Authorization header, or pin mcp<2."
    )


def _validated_v2_http_client_factory(factory: Callable[..., Any]) -> Callable[..., Any]:
    def create_client(
        headers: dict[str, str] | None = None,
        timeout: Any = None,
        auth: Any = None,
    ) -> Any:
        _validate_v2_http_auth(auth)
        client = factory(headers=headers, timeout=timeout, auth=auth)
        if not isinstance(client, MCP_HTTPX.AsyncClient):
            raise UserError(
                "MCP Python SDK v2 requires httpx_client_factory to return an "
                "httpx2.AsyncClient. Use an httpx2 factory or pin mcp<2."
            )
        return client

    return create_client


def _jsonrpc_message_payload(request: Any) -> dict[str, Any] | None:
    """Return the JSON-RPC message this request carries, or `None` for any other request."""
    try:
        try:
            content = request.content
        except MCP_HTTPX.RequestNotRead:
            # Redirects can reuse a buffered ByteStream. Subclasses may consume data on read.
            if type(request.stream) is not MCP_HTTPX.ByteStream:
                return None
            content = request.read()
        payload = json.loads(content)
    except (TypeError, ValueError, UnicodeDecodeError):
        return None
    if not isinstance(payload, dict) or "jsonrpc" not in payload:
        return None
    return payload


_V2_HANDSHAKE_REQUEST_METHODS = frozenset({"server/discover", "initialize"})


def _is_v2_post_handshake_message(payload: dict[str, Any] | None) -> bool:
    """Whether MCP v2 owns the failure handling for this transport message."""
    if payload is None:
        return False
    method = payload.get("method")
    if method is None:
        # A response the client sends for a server-initiated request.
        return True
    return isinstance(method, str) and method not in _V2_HANDSHAKE_REQUEST_METHODS


def _configure_v2_session_id_hook(
    client: Any,
    *,
    on_session_id: Callable[[str], None] | None,
) -> None:
    async def handle_response(response: Any) -> None:
        payload = _jsonrpc_message_payload(response.request)
        if response.status_code >= 500 and not _is_v2_post_handshake_message(payload):
            # MCP v2 fails a post-handshake transport message on its own, so raising here would
            # tear down the transport that every later request shares. Every other response keeps
            # the existing HTTP error mapping: a handshake 5xx must fail the connection instead of
            # looking like a legacy server, and OAuth sub-request failures stay on that path too.
            response.raise_for_status()
        if (
            on_session_id is not None
            and payload is not None
            and payload.get("method") == "initialize"
            and 200 <= response.status_code < 300
        ):
            session_id = response.headers.get("mcp-session-id")
            if session_id:
                on_session_id(session_id)

    client.event_hooks.setdefault("response", []).append(handle_response)


@asynccontextmanager
async def _streamablehttp_client_v2(
    url: str,
    *,
    headers: dict[str, str] | None,
    timeout: float | timedelta,  # noqa: ASYNC109
    sse_read_timeout: float | timedelta,
    terminate_on_close: bool,
    httpx_client_factory: Callable[..., Any],
    auth: Any,
    on_session_id: Callable[[str], None] | None,
) -> AsyncGenerator[MCPStreamTransport, None]:
    timeout_seconds = timeout.total_seconds() if isinstance(timeout, timedelta) else timeout
    sse_read_timeout_seconds = (
        sse_read_timeout.total_seconds()
        if isinstance(sse_read_timeout, timedelta)
        else sse_read_timeout
    )
    factory = _validated_v2_http_client_factory(httpx_client_factory)
    client = factory(
        headers=headers,
        timeout=MCP_HTTPX.Timeout(timeout_seconds, read=sse_read_timeout_seconds),
        auth=auth,
    )
    _configure_v2_session_id_hook(
        client,
        on_session_id=on_session_id,
    )
    async with client:
        async with streamable_http_client_v2(
            url,
            http_client=client,
            terminate_on_close=terminate_on_close,
        ) as streams:
            yield streams


class _InitializedNotificationTolerantStreamableHTTPTransport(
    StreamableHTTPTransport  # type: ignore[misc, valid-type]
):
    async def _handle_post_request(self, ctx: Any) -> None:
        message = ctx.session_message.message
        if not self._is_initialized_notification(message):
            await super()._handle_post_request(ctx)
            return

        try:
            await super()._handle_post_request(ctx)
        except mcp_compat.HTTP_ERROR_TYPES as exc:
            _log_transport_warning(
                "Ignoring initialized notification HTTP failure",
                exc,
            )
            return


@asynccontextmanager
async def _streamablehttp_client_with_transport(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    # This configures the HTTP client rather than an async cancellation scope.
    timeout: float | timedelta = 30,  # noqa: ASYNC109
    sse_read_timeout: float | timedelta = 60 * 5,
    terminate_on_close: bool = True,
    httpx_client_factory: HttpClientFactory = _create_default_streamable_http_client,
    auth: Any = None,
    transport_factory: Callable[[str], Any] = StreamableHTTPTransport,
) -> AsyncGenerator[MCPStreamTransport, None]:
    timeout_seconds = timeout.total_seconds() if isinstance(timeout, timedelta) else timeout
    sse_read_timeout_seconds = (
        sse_read_timeout.total_seconds()
        if isinstance(sse_read_timeout, timedelta)
        else sse_read_timeout
    )

    client = httpx_client_factory(
        headers=headers,
        timeout=MCP_HTTPX.Timeout(timeout_seconds, read=sse_read_timeout_seconds),
        auth=auth,
    )
    transport = transport_factory(url)
    read_stream_writer, read_stream = anyio.create_memory_object_stream[SessionMessage | Exception](
        0
    )
    write_stream, write_stream_reader = anyio.create_memory_object_stream[SessionMessage](0)

    async with client:
        async with anyio.create_task_group() as tg:
            try:
                if _debug.DONT_LOG_TOOL_DATA:
                    logger.debug("Connecting to StreamableHTTP endpoint")
                else:
                    logger.debug(
                        "Connecting to StreamableHTTP endpoint: %s",
                        get_mcp_server_log_name(url),
                    )

                def start_get_stream() -> None:
                    tg.start_soon(transport.handle_get_stream, client, read_stream_writer)

                tg.start_soon(
                    transport.post_writer,
                    client,
                    write_stream_reader,
                    read_stream_writer,
                    write_stream,
                    start_get_stream,
                    tg,
                )

                try:
                    yield (
                        read_stream,
                        write_stream,
                        transport.get_session_id,
                    )
                finally:
                    if transport.session_id and terminate_on_close:
                        await transport.terminate_session(client)
                    tg.cancel_scope.cancel()
            finally:
                await read_stream_writer.aclose()
                await write_stream.aclose()


def _require_streamablehttp_client_v1() -> Callable[..., Any]:
    if streamablehttp_client is None:  # pragma: no cover - guarded by MCP major
        raise RuntimeError("The legacy streamable HTTP client requires MCP Python SDK v1.")
    return cast(Callable[..., Any], streamablehttp_client)


def _should_retry_in_isolated_session(exc: BaseException) -> bool:
    if isinstance(exc, _ToolCallListError):
        return exc.retryable
    if isinstance(exc, asyncio.CancelledError | ClosedResourceError):
        return True
    if is_http_connect_error(exc) or is_http_timeout_error(exc):
        return True
    if is_http_status_error(exc):
        return http_status_code(exc) >= 500
    if isinstance(exc, MCPError):
        return is_mcp_timeout_error(exc) or is_mcp_connection_closed_error(exc)
    if isinstance(exc, BaseExceptionGroup):
        return bool(exc.exceptions) and all(
            _should_retry_in_isolated_session(inner) for inner in exc.exceptions
        )
    return False


class _ToolCallListError(UserError):
    """Preserve the retry decision without retaining the listing request or cursor."""

    def __init__(self, message: str, *, retryable: bool):
        super().__init__(message)
        self.retryable = retryable


_ConnectionStage = Literal["transport", "handshake"]


def _connection_error(message: str, *, checked_renewal: bool) -> UserError:
    if checked_renewal:
        from ..run_internal.guardrails import record_mcp_renewal_failure

        record_mcp_renewal_failure(message)
    return UserError(message)


@dataclass(repr=False)
class _HttpSession:
    """Track only a single transport, including the lifetime of its response hook."""

    renewed: bool = False
    session_id: str | None = None
    expired: bool = False
    active: int = 0
    pending: anyio.CancelScope | None = None
    transport_error: str | None = None
    connection_status: int | None = None
    list_status: int | None = None
    before_connect: Callable[[_ConnectionStage], Awaitable[None]] | None = None
    close_on_failure: Callable[[], Awaitable[None]] | None = None

    def check(self, current: _HttpSession | None, *, checked_renewal: bool = False) -> None:
        if self is not current or self.expired:
            raise _connection_error(
                "The MCP session changed before the request could be sent.",
                checked_renewal=checked_renewal,
            )


class _SharedSessionRequestNeedsIsolation(Exception):
    """Raised when a shared-session request should be retried on an isolated session."""


class _IsolatedSessionRetryFailed(Exception):
    """Raised when an isolated-session retry fails after consuming retry budget."""

    def __init__(self, *, expired: bool = False):
        self.expired = expired


class _UnsetType:
    pass


_UNSET = _UnsetType()

if TYPE_CHECKING:
    from ..agent import AgentBase


MCPStreamTransport = tuple[Any, Any] | tuple[Any, Any, GetSessionIdCallback | None]
_RenewalResult = _HttpSession | str | None


class _Renewal:
    """Ask an active waiter to authorize each stage of a shared connection."""

    def __init__(self) -> None:
        make_future = asyncio.get_running_loop().create_future
        self._stages: dict[_ConnectionStage, tuple[asyncio.Future[None], asyncio.Future[None]]] = {
            "transport": (make_future(), make_future()),
            "handshake": (make_future(), make_future()),
        }
        self._waiters = 0
        self._entering = False
        self.abandoned = False

    async def authorize(self, stage: _ConnectionStage) -> None:
        if self.abandoned:
            raise asyncio.CancelledError
        self._entering = True
        ready, permit = self._stages[stage]
        ready.set_result(None)
        await permit
        if self.abandoned:
            raise asyncio.CancelledError
        self._entering = stage == "transport"

    async def wait(
        self, opening: asyncio.Future[_RenewalResult], check: Callable[[], Awaitable[None]] | None
    ) -> None:
        self._waiters += 1
        try:
            for ready, permit in self._stages.values():
                if self.abandoned:
                    break
                signals: tuple[asyncio.Future[Any], ...] = (ready, opening)
                await asyncio.wait(signals, return_when=asyncio.FIRST_COMPLETED)
                if opening.done():
                    return
                if permit.done():
                    continue
                # Run each policy in its own request. A sibling can authorize
                # the connection without seeing this waiter's data or error.
                if check is not None:
                    await check()
                if not permit.done():
                    permit.set_result(None)
            await asyncio.wait({opening})
        finally:
            self._waiters -= 1
            if not self._waiters and not opening.done():
                self.abandoned = True
                if self._entering:
                    # Stop abandoned setup, never retirement or an admitted handshake.
                    opening.cancel()


def _connection_streams(
    state: _HttpSession | None,
    factory: Callable[[], AbstractAsyncContextManager[MCPStreamTransport]],
) -> AbstractAsyncContextManager[MCPStreamTransport]:
    if state is None or state.before_connect is None:
        return factory()
    return _checked_streams(factory, state)


@asynccontextmanager
async def _checked_streams(
    factory: Callable[[], AbstractAsyncContextManager[MCPStreamTransport]],
    state: _HttpSession,
) -> AsyncGenerator[MCPStreamTransport, None]:
    # Retirement and transport setup can each suspend. Validate before
    # entering the transport and before MCP starts protocol negotiation.
    check = state.before_connect
    assert check is not None
    async with AsyncExitStack() as stack:
        try:
            await check("transport")
            opened = await stack.enter_async_context(factory())
            state.before_connect = state.close_on_failure = None
            await check("handshake")
        except BaseException:
            # Leave the transport's task group without handing it a local
            # verdict. A failed __aenter__ can also leave an open HTTP client.
            close, state.close_on_failure = state.close_on_failure, None
            state.before_connect = None
            try:
                await (close() if close is not None else stack.aclose())
            except (Exception, asyncio.CancelledError):
                _log_cleanup_transport_warning("Failed to close an interrupted MCP connection.")
            raise
        del check
        yield opened


class MCPServer(abc.ABC):
    """Base class for Model Context Protocol servers."""

    def __init__(
        self,
        use_structured_content: bool = False,
        require_approval: RequireApprovalSetting = None,
        failure_error_function: ToolErrorFunction | None | _UnsetType = _UNSET,
        tool_meta_resolver: MCPToolMetaResolver | None = None,
        custom_data_extractor: MCPToolCustomDataExtractor | None = None,
        *,
        tool_input_guardrails: list[ToolInputGuardrail[Any]] | None = None,
        tool_output_guardrails: list[ToolOutputGuardrail[Any]] | None = None,
    ):
        """
        Args:
            use_structured_content: Whether to use `tool_result.structured_content` when calling an
                MCP tool. Defaults to False for backwards compatibility - most MCP servers still
                include the structured content in the `tool_result.content`, and using it by
                default will cause duplicate content. You can set this to True if you know the
                server will not duplicate the structured content in the `tool_result.content`.
            require_approval: Approval policy for tools on this server. Accepts "always"/"never",
                a dict of tool names to those values, a boolean, an object with always/never
                tool lists (mirroring TS requireApproval), or a sync/async callable that receives
                `(run_context, agent, tool)` and returns whether the tool call needs approval.
                Normalized into a needs_approval policy.
            failure_error_function: Optional function used to convert MCP tool failures into
                a model-visible error message. If explicitly set to None, tool errors will be
                raised instead of converted. If left unset, the agent-level configuration (or
                SDK default) will be used.
            tool_meta_resolver: Optional callable that produces MCP request metadata (`_meta`) for
                tool calls. It is invoked by the Agents SDK before calling `call_tool`.
            custom_data_extractor: Optional callable that produces SDK-only custom data for
                emitted MCP tool output items.
            tool_input_guardrails: Optional list of guardrails applied to every tool on this
                server before the tool is invoked.
            tool_output_guardrails: Optional list of guardrails applied to every tool on this
                server after the tool returns.
        """
        self.use_structured_content = use_structured_content
        self._needs_approval_policy = self._normalize_needs_approval(
            require_approval=require_approval
        )
        self._failure_error_function = failure_error_function
        self.tool_meta_resolver = tool_meta_resolver
        self.custom_data_extractor = custom_data_extractor
        self.tool_input_guardrails = tool_input_guardrails
        self.tool_output_guardrails = tool_output_guardrails

    @abc.abstractmethod
    async def connect(self):
        """Connect to the server. For example, this might mean spawning a subprocess or
        opening a network connection. The server is expected to remain connected until
        `cleanup()` is called.
        """
        pass

    @property
    @abc.abstractmethod
    def name(self) -> str:
        """A readable name for the server."""
        pass

    @property
    def _error_name(self) -> str:
        """Return a diagnostic server name with URL credentials removed."""
        return get_mcp_server_log_name(self.name)

    @abc.abstractmethod
    async def cleanup(self):
        """Cleanup the server. For example, this might mean closing a subprocess or
        closing a network connection.
        """
        pass

    @abc.abstractmethod
    async def list_tools(
        self,
        run_context: RunContextWrapper[Any] | None = None,
        agent: AgentBase | None = None,
    ) -> list[MCPTool]:
        """List the tools available on the server."""
        pass

    @abc.abstractmethod
    async def call_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None,
        meta: dict[str, Any] | None = None,
    ) -> CallToolResult:
        """Invoke a tool on the server."""
        pass

    @property
    def cached_tools(self) -> list[MCPTool] | None:
        """Return the most recently fetched tools list, if available.

        Implementations may return `None` when tools have not been fetched yet or caching is
        disabled.
        """

        return None

    @abc.abstractmethod
    async def list_prompts(
        self,
    ) -> ListPromptsResult:
        """List the prompts available on the server."""
        pass

    @abc.abstractmethod
    async def get_prompt(
        self, name: str, arguments: dict[str, Any] | None = None
    ) -> GetPromptResult:
        """Get a specific prompt from the server."""
        pass

    async def list_resources(self, cursor: str | None = None) -> ListResourcesResult:
        """List the resources available on the server.

        Args:
            cursor: An opaque pagination cursor returned in a previous
                :class:`~mcp.types.ListResourcesResult` as ``next_cursor`` under
                MCP v2 or ``nextCursor`` under MCP v1.  Pass it here to fetch the
                next page of results.  ``None`` fetches the first page.

        Returns a :class:`~mcp.types.ListResourcesResult`.  When the result contains
        a ``next_cursor`` field under MCP v2 or ``nextCursor`` under MCP v1, call
        this method again with that cursor to retrieve the next page.  Subclasses
        that do not support resources may leave this unimplemented; it will raise
        :exc:`NotImplementedError` at call time.
        """
        raise NotImplementedError(
            f"MCP server '{self._error_name}' does not support list_resources. "
            "Override this method in your server implementation."
        )

    async def list_resource_templates(
        self, cursor: str | None = None
    ) -> ListResourceTemplatesResult:
        """List the resource templates available on the server.

        Args:
            cursor: An opaque pagination cursor returned in a previous
                :class:`~mcp.types.ListResourceTemplatesResult` as ``next_cursor``
                under MCP v2 or ``nextCursor`` under MCP v1.  Pass it here to fetch
                the next page of results.  ``None`` fetches the first page.

        Returns a :class:`~mcp.types.ListResourceTemplatesResult`.  When the result
        contains a ``next_cursor`` field under MCP v2 or ``nextCursor`` under MCP
        v1, call this method again with that cursor to retrieve the next page.
        Subclasses that do not support resource templates may leave this
        unimplemented; it will raise :exc:`NotImplementedError` at call time.
        """
        raise NotImplementedError(
            f"MCP server '{self._error_name}' does not support list_resource_templates. "
            "Override this method in your server implementation."
        )

    async def read_resource(self, uri: str) -> ReadResourceResult:
        """Read the contents of a specific resource by URI.

        Args:
            uri: The URI of the resource to read. See :class:`~pydantic.networks.AnyUrl`
                for the supported URI formats.

        Returns a :class:`~mcp.types.ReadResourceResult`.  Subclasses that do not
        support resources may leave this unimplemented; it will raise
        :exc:`NotImplementedError` at call time.
        """
        raise NotImplementedError(
            f"MCP server '{self._error_name}' does not support read_resource. "
            "Override this method in your server implementation."
        )

    @staticmethod
    def _normalize_needs_approval(
        *,
        require_approval: RequireApprovalSetting,
    ) -> (
        bool
        | dict[str, bool]
        | Callable[[RunContextWrapper[Any], AgentBase, MCPTool], MaybeAwaitable[bool]]
    ):
        """Normalize approval inputs to booleans or a name->bool map."""

        if require_approval is None:
            return False

        def _to_bool(value: object, *, location: str) -> bool:
            if value == "always":
                return True
            if value == "never":
                return False
            raise UserError(
                f"Invalid require_approval value at {location}: "
                f"expected 'always' or 'never', got {value!r}."
            )

        def _validate_tool_names(value: object, *, location: str) -> list[str]:
            if not isinstance(value, list):
                raise UserError(
                    f"Invalid require_approval tool_names at {location}: "
                    f"expected a list of strings, got {type(value).__name__}."
                )

            tool_names: list[str] = []
            for index, tool_name in enumerate(value):
                if not isinstance(tool_name, str):
                    raise UserError(
                        f"Invalid require_approval tool name at {location}[{index}]: "
                        f"expected a string, got {type(tool_name).__name__}."
                    )
                tool_names.append(tool_name)
            return tool_names

        def _get_tool_names_entry(value: object, *, policy: str) -> list[str]:
            if not isinstance(value, dict):
                raise UserError(
                    f"Invalid require_approval.{policy}: "
                    f"expected an object with tool_names, got {type(value).__name__}."
                )
            return _validate_tool_names(
                value.get("tool_names", []),
                location=f"require_approval.{policy}.tool_names",
            )

        def _is_tool_list_schema(value: object) -> bool:
            if not isinstance(value, dict):
                return False
            for key in ("always", "never"):
                if key not in value:
                    continue
                entry = value.get(key)
                if isinstance(entry, dict) and "tool_names" in entry:
                    return True
            return False

        if isinstance(require_approval, dict) and _is_tool_list_schema(require_approval):
            always_entry: RequireApprovalToolList | Any = require_approval.get("always", {})
            never_entry: RequireApprovalToolList | Any = require_approval.get("never", {})
            invalid_keys = sorted(set(require_approval) - {"always", "never"})
            if invalid_keys:
                raise UserError(
                    "Invalid require_approval tool list policy: "
                    f"unexpected keys {invalid_keys!r}; expected only 'always' and 'never'."
                )
            always_names = _get_tool_names_entry(always_entry, policy="always")
            never_names = _get_tool_names_entry(never_entry, policy="never")
            overlapping_names = sorted(set(always_names) & set(never_names))
            if overlapping_names:
                raise UserError(
                    "Invalid require_approval tool list policy: "
                    f"tool names cannot appear in both always and never: {overlapping_names!r}."
                )
            tool_list_mapping: dict[str, bool] = {}
            for name in always_names:
                tool_list_mapping[name] = True
            for name in never_names:
                tool_list_mapping[name] = False
            return tool_list_mapping

        if isinstance(require_approval, dict):
            tool_mapping: dict[str, bool] = {}
            for name, value in require_approval.items():
                if isinstance(value, bool):
                    tool_mapping[str(name)] = value
                else:
                    tool_mapping[str(name)] = _to_bool(
                        value, location=f"require_approval[{name!r}]"
                    )
            return tool_mapping

        if callable(require_approval):
            return require_approval

        if isinstance(require_approval, bool):
            return require_approval

        return _to_bool(require_approval, location="require_approval")

    def _get_needs_approval_for_tool(
        self,
        tool: MCPTool,
        agent: AgentBase | None,
    ) -> bool | Callable[[RunContextWrapper[Any], dict[str, Any], str], Awaitable[bool]]:
        """Return a FunctionTool.needs_approval value for a given MCP tool.

        Legacy callers may omit ``agent`` when using ``MCPUtil.to_function_tool()`` directly.
        When approval is configured with a callable policy and no agent is available, this method
        returns ``True`` to preserve the historical fail-closed behavior.
        """

        policy = self._needs_approval_policy

        if callable(policy):
            if agent is None:
                return True

            async def _needs_approval(
                run_context: RunContextWrapper[Any], _args: dict[str, Any], _call_id: str
            ) -> bool:
                # A policy must not mutate the definition bound to this wrapper.
                result = policy(run_context, agent, _invocation_tool_snapshot(self, tool) or tool)
                if inspect.isawaitable(result):
                    result = await result
                return bool(result)

            return _needs_approval

        if isinstance(policy, dict):
            return bool(policy.get(tool.name, False))

        return bool(policy)

    def _get_failure_error_function(
        self, agent_failure_error_function: ToolErrorFunction | None
    ) -> ToolErrorFunction | None:
        """Return the effective error handler for MCP tool failures."""
        if self._failure_error_function is _UNSET:
            return agent_failure_error_function
        return cast(ToolErrorFunction | None, self._failure_error_function)


_checking_tool: ContextVar[bool] = ContextVar("mcp_checking_tool", default=False)
_MAX_CHECK_RESTARTS = 3
_MCP_DEFINITION_UNAVAILABLE = (
    "Local MCP tool definition changed or is unavailable. Rediscover the tools."
)


_MCP_TOOL_DELIVERY_UNCERTAIN = (
    "The approved MCP tool call failed and may already have completed. "
    "It was not retried. Reconcile the action before making a new request."
)


class _MCPToolDefinitionError(UserError):
    """The listing cannot confirm the approved definition. Stop retrying the call."""


class _MCPServerWithClientSession(MCPServer, abc.ABC):
    """Base class for MCP servers that use a `ClientSession` to communicate with the server."""

    @property
    def cached_tools(self) -> list[MCPTool] | None:
        """A snapshot of the cached tools list, or `None` when nothing is cached.

        This returns deep-copied tools so callers cannot mutate the server's cache.
        """
        return None if self._tools_list is None else _snapshot_tools(self._tools_list)

    def __init__(
        self,
        cache_tools_list: bool,
        client_session_timeout_seconds: float | None,
        tool_filter: ToolFilter = None,
        use_structured_content: bool = False,
        max_retry_attempts: int = 0,
        retry_backoff_seconds_base: float = 1.0,
        message_handler: MessageHandlerFnT | None = None,
        require_approval: RequireApprovalSetting = None,
        failure_error_function: ToolErrorFunction | None | _UnsetType = _UNSET,
        tool_meta_resolver: MCPToolMetaResolver | None = None,
        custom_data_extractor: MCPToolCustomDataExtractor | None = None,
        retry_backoff_seconds_max: float | None = None,
        *,
        tool_input_guardrails: list[ToolInputGuardrail[Any]] | None = None,
        tool_output_guardrails: list[ToolOutputGuardrail[Any]] | None = None,
        max_list_pages: int | None = None,
    ):
        """
        Args:
            cache_tools_list: Whether to cache the tools list. If `True`, the tools list will be
            cached and only fetched from the server once. If `False`, the tools list will be
            fetched from the server on each call to `list_tools()`. The cache can be invalidated
            by calling `invalidate_tools_cache()`. You should set this to `True` if you know the
            server will not change its tools list, because it can drastically improve latency
            (by avoiding a round-trip to the server every time).

            client_session_timeout_seconds: The MCP ClientSession read timeout. Positive finite
                values representable by `datetime.timedelta` and at least one microsecond set a
                timeout; `None` and `0` disable it. Other values are rejected during server
                construction.
            tool_filter: The tool filter to use for filtering tools.
            use_structured_content: Whether to use `tool_result.structured_content` when calling an
                MCP tool. Defaults to False for backwards compatibility - most MCP servers still
                include the structured content in the `tool_result.content`, and using it by
                default will cause duplicate content. You can set this to True if you know the
                server will not duplicate the structured content in the `tool_result.content`.
            max_retry_attempts: Number of times to retry failed list_tools/call_tool calls.
                Defaults to no retries.
            retry_backoff_seconds_base: The base delay, in seconds, used for exponential
                backoff between retries.
            message_handler: Optional handler invoked for session messages as delivered by the
                ClientSession.
            require_approval: Approval policy for tools on this server. Accepts "always"/"never",
                a dict of tool names to those values, a boolean, or an object with always/never
                tool lists.
            failure_error_function: Optional function used to convert MCP tool failures into
                a model-visible error message. If explicitly set to None, tool errors will be
                raised instead of converted. If left unset, the agent-level configuration (or
                SDK default) will be used.
            tool_meta_resolver: Optional callable that produces MCP request metadata (`_meta`) for
                tool calls. It is invoked by the Agents SDK before calling `call_tool`.
            custom_data_extractor: Optional callable that produces SDK-only custom data for
                emitted MCP tool output items.
            retry_backoff_seconds_max: The non-negative finite maximum delay, in seconds, between
                retries. Defaults to `None`, which leaves exponential backoff uncapped.
            tool_input_guardrails: Optional list of guardrails applied to every tool on this
                server before the tool is invoked.
            tool_output_guardrails: Optional list of guardrails applied to every tool on this
                server after the tool returns.
            max_list_pages: Maximum successful pages per automatic `list_tools()` or
                `list_prompts()` call. Set a positive integer to bound pagination; `None`
                (the default) applies no page limit. A final page at the limit succeeds;
                otherwise `UserError` is raised without returning or caching a partial list.
                Failed requests follow the existing retry policy and do not reset this budget.
                This does not limit page size or apply to explicit resource pagination.
        """
        mcp_compat.enable_legacy_httpx_compat()
        super().__init__(
            use_structured_content=use_structured_content,
            require_approval=require_approval,
            failure_error_function=failure_error_function,
            tool_meta_resolver=tool_meta_resolver,
            custom_data_extractor=custom_data_extractor,
            tool_input_guardrails=tool_input_guardrails,
            tool_output_guardrails=tool_output_guardrails,
        )
        self.session: ClientSession | None = None
        self.exit_stack: AsyncExitStack = AsyncExitStack()
        self._cleanup_lock: asyncio.Lock = asyncio.Lock()
        self._request_queue = asyncio.Lock()
        self._request_lock: asyncio.Lock = asyncio.Lock()
        self._checking_call = False
        self._pending_reads = 0
        self.cache_tools_list = cache_tools_list
        self.server_initialize_result: InitializeResult | None = None

        # Validate during construction, then convert again when connecting in case callers mutate
        # the public timeout attribute before a later connection attempt.
        _client_session_read_timeout(client_session_timeout_seconds)
        _validate_retry_backoff_seconds_max(retry_backoff_seconds_max)
        if max_list_pages is not None:
            if isinstance(max_list_pages, bool) or not isinstance(max_list_pages, int):
                raise TypeError("max_list_pages must be a positive integer or None.")
            if max_list_pages < 1:
                raise ValueError("max_list_pages must be a positive integer or None.")
        self.max_list_pages = max_list_pages
        self.client_session_timeout_seconds = client_session_timeout_seconds
        self.max_retry_attempts = max_retry_attempts
        self.retry_backoff_seconds_base = retry_backoff_seconds_base
        self.retry_backoff_seconds_max = retry_backoff_seconds_max
        self.message_handler = message_handler

        # The cache is always dirty at startup, so that we fetch tools at least once
        self._cache_dirty = True
        self._tools_cache_generation = 0
        self._tools_refresh_sequence = 0
        self._tools_last_published_refresh_sequence = 0
        self._tools_list: list[MCPTool] | None = None
        self._tools_list_session: ClientSession | None = None

        self.tool_filter = tool_filter
        self._serialize_session_requests = False
        self._get_session_id: GetSessionIdCallback | None = None
        self._v2_session_id: str | None = None
        self._http_session: _HttpSession | None = None
        self._renew_expired_session = False

    async def _session_for_request(
        self, *, before_renewal: Callable[[], Awaitable[None]] | None = None
    ) -> ClientSession:
        if self.session is None:
            raise UserError("Server not initialized. Make sure you call `connect()` first.")
        return self.session

    def _require_checked_session(
        self, owner: ClientSession | None, generation: int | None = None
    ) -> None:
        if (
            owner is None
            or owner is not self.session
            or self._cleanup_lock.locked()
            or (generation is not None and generation != self._tools_cache_generation)
        ):
            raise _MCPToolDefinitionError(_MCP_DEFINITION_UNAVAILABLE)

    async def _maybe_serialize_request(
        self,
        func: Callable[[], Awaitable[T]],
        *,
        session: ClientSession | None = None,
        checked_call: bool = False,
        before_send: Callable[[], Awaitable[None]] | None = None,
    ) -> T:
        async def send() -> T:
            state = self._http_session
            if not self._renew_expired_session:
                return await func()
            if state is None or session is not self.session or state.expired:
                raise UserError("The MCP session changed before the request could be sent.")
            state.active += 1
            try:
                if MCP_V2:
                    return await func()
                # The v1 owner can exit without delivering a response. Only one request
                # holds the session lock, so signal just that request on transport exit.
                result: T | None = None
                with anyio.CancelScope() as scope:
                    state.pending = scope
                    result = await func()
                if scope.cancelled_caught:
                    raise UserError(
                        state.transport_error or "The MCP transport closed during a request."
                    )
                return cast(T, result)
            finally:
                state.pending = None
                state.active -= 1

        if not self._serialize_session_requests:
            if before_send is not None:
                await before_send()
            return await send()

        # An eligibility callback can read from this server or another one
        # with call_tool. Keep checked and approved calls in line, but don't
        # queue a lookup behind the callback waiting for it.
        if (
            self._checking_call
            and not checked_call
            # A custom task factory can drop the marker on a gathered read.
            and (_checking_tool.get() or asyncio.get_running_loop().get_task_factory() is not None)
        ):
            self._pending_reads += 1
            try:
                async with self._request_lock:
                    return await send()
            finally:
                self._pending_reads -= 1

        async with self._request_queue:
            overlaps = 0
            while before_send is not None:
                self._checking_call = True
                token = _checking_tool.set(True)
                try:
                    await before_send()
                finally:
                    _checking_tool.reset(token)
                    self._checking_call = False
                if not self._pending_reads:
                    break
                # Recheck after the last outstanding read. If new reads keep
                # intervening, stop rather than polling the callback indefinitely.
                if overlaps >= _MAX_CHECK_RESTARTS:
                    raise _MCPDispatchRejected from UserError(
                        "Concurrent MCP reads blocked the tool check. Retry on an idle connection."
                    )
                async with self._request_lock:
                    overlaps += 1
            async with self._request_lock:
                return await send()

    async def _list_prompts_page(
        self, session: ClientSession, cursor: str | None = None
    ) -> ListPromptsResult:
        return await self._run_request_with_transport_error_redaction(
            "list prompts",
            lambda: self._maybe_serialize_request(
                lambda: (
                    session.list_prompts()
                    if cursor is None
                    else session.list_prompts(params=PaginatedRequestParams(cursor=cursor))
                ),
                session=session,
            ),
        )

    async def _apply_tool_filter(
        self,
        tools: list[MCPTool],
        run_context: RunContextWrapper[Any] | None = None,
        agent: AgentBase | None = None,
    ) -> list[MCPTool]:
        """Apply the tool filter to the list of tools."""
        if self.tool_filter is None:
            return tools

        # Handle static tool filter
        if isinstance(self.tool_filter, dict):
            return self._apply_static_tool_filter(tools, self.tool_filter)

        # Handle callable tool filter (dynamic filter)
        else:
            if run_context is None or agent is None:
                raise UserError("run_context and agent are required for dynamic tool filtering")
            return await self._apply_dynamic_tool_filter(tools, run_context, agent)

    def _apply_static_tool_filter(
        self, tools: list[MCPTool], static_filter: ToolFilterStatic
    ) -> list[MCPTool]:
        """Apply static tool filtering based on allowlist and blocklist."""
        filtered_tools = tools

        # Apply allowed_tool_names filter (whitelist)
        if "allowed_tool_names" in static_filter:
            allowed_names = static_filter["allowed_tool_names"]
            filtered_tools = [t for t in filtered_tools if t.name in allowed_names]

        # Apply blocked_tool_names filter (blacklist)
        if "blocked_tool_names" in static_filter:
            blocked_names = static_filter["blocked_tool_names"]
            filtered_tools = [t for t in filtered_tools if t.name not in blocked_names]

        return filtered_tools

    async def _apply_dynamic_tool_filter(
        self,
        tools: list[MCPTool],
        run_context: RunContextWrapper[Any],
        agent: AgentBase,
    ) -> list[MCPTool]:
        """Apply dynamic tool filtering using a callable filter function."""

        # Ensure we have a callable filter
        if not callable(self.tool_filter):
            raise ValueError("Tool filter must be callable for dynamic filtering")
        tool_filter_func = self.tool_filter

        # Create filter context
        filter_context = ToolFilterContext(
            run_context=run_context,
            agent=agent,
            server_name=self.name,
        )

        from ..run_internal.guardrails import current_dispatch_check

        before_dispatch = current_dispatch_check()
        owner, generation = self.session, self._tools_cache_generation
        filtered_tools = []
        for tool, detached in zip(tools, _snapshot_tools(tools), strict=True):
            if before_dispatch is not None:
                await before_dispatch()
                if owner is not None:
                    self._require_checked_session(owner, generation)
            try:
                # Inspect a detached copy so a mutating filter cannot corrupt the cache.
                result = tool_filter_func(filter_context, detached)

                if inspect.isawaitable(result):
                    should_include = await result
                else:
                    should_include = result

                if should_include:
                    filtered_tools.append(tool)
            except Exception as e:
                if _debug.DONT_LOG_TOOL_DATA:
                    message = "Error applying MCP tool filter"
                else:
                    server_name = get_mcp_server_log_name(self.name)
                    message = (
                        f"Error applying MCP tool filter to tool '{tool.name}' "
                        f"on server '{server_name}'"
                    )
                log_tool_action_error(logger, message, e)
                # On error, exclude the tool for safety
                continue

        return filtered_tools

    @abc.abstractmethod
    def create_streams(
        self,
    ) -> AbstractAsyncContextManager[MCPStreamTransport]:
        """Create the streams for the server."""
        pass

    async def __aenter__(self):
        await self.connect()
        return self

    async def __aexit__(self, exc_type, exc_value, traceback):
        await self.cleanup()

    def invalidate_tools_cache(self):
        """Invalidate the tools cache."""
        self._tools_cache_generation += 1
        self._cache_dirty = True

    def _extract_http_errors_from_exception(self, e: BaseException) -> list[Exception]:
        """Extract all HTTP errors from an exception or nested ExceptionGroup."""
        if _is_http_transport_error(e):
            assert isinstance(e, Exception)
            return [e]

        if isinstance(e, BaseExceptionGroup):
            http_errors: list[Exception] = []
            for exc in e.exceptions:
                http_errors.extend(self._extract_http_errors_from_exception(exc))
            return http_errors

        return []

    def _select_cleanup_transport_error(self, error: BaseException) -> Exception | None:
        """Select a cleanup transport error for specialized handling."""
        unsafe_http_error = _first_unsafe_transport_error(
            self._extract_http_errors_from_exception(error)
        )
        if unsafe_http_error is not None:
            return unsafe_http_error

        candidates = error.exceptions if isinstance(error, BaseExceptionGroup) else (error,)
        for error_types in (
            mcp_compat.HTTP_STATUS_ERROR_TYPES,
            mcp_compat.HTTP_CONNECT_ERROR_TYPES,
            mcp_compat.HTTP_TIMEOUT_ERROR_TYPES,
        ):
            selected_http_error = next(
                (
                    candidate
                    for candidate in reversed(candidates)
                    if isinstance(candidate, Exception) and isinstance(candidate, error_types)
                ),
                None,
            )
            if selected_http_error is not None:
                return selected_http_error

        return None

    def _user_error_for_http_error(
        self,
        http_error: Exception,
        *,
        include_http_reason_phrase: bool = True,
    ) -> UserError:
        """Build a UserError from safe HTTP diagnostics."""
        error_message = f"Failed to connect to MCP server '{self._error_name}': "
        if is_http_status_error(http_error):
            status = http_status_code(http_error)
            error_message += f"HTTP error {status}"
            if self._http_session is not None and self._http_session.renewed:
                self._http_session.connection_status = status
            if include_http_reason_phrase:
                error_message += f" ({http_reason_phrase(http_error)})"

        elif is_http_connect_error(http_error):
            error_message += "Could not reach the server."

        elif is_http_timeout_error(http_error):
            error_message += "Connection timeout."

        elif is_http_request_error(http_error):
            error_message += "Request failed."

        return UserError(error_message)

    @staticmethod
    def _raise_mapped_transport_error(error: UserError, cause: Exception | None) -> NoReturn:
        """Raise a mapped transport error without retaining unsafe URL data."""
        try:
            raise error from cause
        finally:
            # Python 3.10 task runners can retain an active exception while resuming a coroutine.
            # Clear implicit context after raising; retain only the explicitly approved cause.
            error.__context__ = None

    def _user_error_for_request_operation(
        self,
        operation: str,
        http_error: Exception,
    ) -> UserError:
        """Build a credential-safe error for an MCP request operation."""
        error_message = f"Failed to {operation} on MCP server '{self._error_name}': "
        if is_http_status_error(http_error):
            error_message += f"HTTP error {http_status_code(http_error)}"
        elif is_http_connect_error(http_error):
            error_message += "Connection lost. The server may have disconnected."
        elif is_http_timeout_error(http_error):
            error_message += "Connection timeout."
        else:
            error_message += "Request failed."
        return UserError(error_message)

    async def _run_request_with_transport_error_redaction(
        self,
        operation: str,
        func: Callable[[], Awaitable[T]],
    ) -> T:
        """Run an MCP request without retaining credential-bearing HTTP errors."""
        transport_error: UserError | None = None
        base_error_group: BaseExceptionGroup | None = None
        try:
            return await func()
        except (
            mcp_compat.HTTP_STATUS_ERROR_TYPES + mcp_compat.HTTP_REQUEST_ERROR_TYPES
        ) as http_error:
            transport_error = self._user_error_for_request_operation(operation, http_error)
        except BaseExceptionGroup as error_group:
            http_errors = self._extract_http_errors_from_exception(error_group)
            if not http_errors:
                raise
            selected_http_error = http_errors[0]
            http_group, remaining_group = error_group.split(_is_http_transport_error)
            assert http_group is not None
            mapped_transport_error = self._user_error_for_request_operation(
                operation,
                selected_http_error,
            )
            if remaining_group is None:
                transport_error = mapped_transport_error
            else:
                safe_remaining_group = _credential_safe_exception_group(remaining_group)
                base_error_group = BaseExceptionGroup(
                    _SAFE_EXCEPTION_GROUP_MESSAGE,
                    [mapped_transport_error, *safe_remaining_group.exceptions],
                )
            http_errors.clear()
            del selected_http_error
            del http_group
            del remaining_group

        if base_error_group is not None:
            raise base_error_group
        assert transport_error is not None
        self._raise_mapped_transport_error(transport_error, None)

    def _retry_backoff_seconds(self, backoffs_taken: int) -> float:
        """Return the configured exponential delay after the given number of backoffs."""
        if self.retry_backoff_seconds_max is None:
            return cast(float, self.retry_backoff_seconds_base * (2**backoffs_taken))

        try:
            backoff = math.ldexp(self.retry_backoff_seconds_base, backoffs_taken)
        except OverflowError:
            backoff = math.copysign(math.inf, self.retry_backoff_seconds_base)
        return min(backoff, self.retry_backoff_seconds_max)

    async def _run_with_retries(self, func: Callable[[], Awaitable[T]]) -> T:
        from ..run_internal.guardrails import current_checked_run

        # A forwarded request can finish after the caller releases its checks.
        checked = current_checked_run() is not None
        state = self._http_session
        attempts = 0
        while True:
            if state is not None:
                state.check(self._http_session)
            try:
                return await func()
            except (_MCPToolDefinitionError, _MCPDispatchRejected):
                raise
            except Exception as error:
                if state is not None and (
                    state.expired or state is not self._http_session or self.session is None
                ):
                    raise
                attempts += 1
                if self.max_retry_attempts != -1 and attempts > self.max_retry_attempts:
                    raise
                with _isolate_retry_cancellation(error, checked=checked):
                    await asyncio.sleep(self._retry_backoff_seconds(attempts - 1))

    @asynccontextmanager
    async def _client_session_context(
        self,
        read_timeout: timedelta | float | None,
        *,
        streams: AbstractAsyncContextManager[MCPStreamTransport] | None = None,
    ):
        """Create one initialized or discovered client session for the installed MCP major."""
        async with AsyncExitStack() as exit_stack:
            if MCP_V2 or (self._renew_expired_session and streams is None):
                # A renewed shared connection can be closed from a different request task.
                # Keep both AnyIO context transitions on the same long-lived task.
                session_ready: asyncio.Future[ClientSession] = (
                    asyncio.get_running_loop().create_future()
                )
                close_client = asyncio.Event()

                async def run_client() -> None:
                    try:
                        if not MCP_V2:
                            # Keep v1 setup and cleanup together. An HTTP failure can cancel
                            # initialize and only surface when the transport task group exits.
                            state = self._http_session
                            assert state is not None
                            await self._connect(self._cleanup_client)
                            try:
                                assert self.session is not None
                                session_ready.set_result(self.session)
                                await close_client.wait()
                            except asyncio.CancelledError:
                                # Transport cancellation after setup belongs to the request.
                                if close_client.is_set():
                                    raise
                            finally:
                                try:
                                    await self._cleanup_client()
                                finally:
                                    if state.pending is not None:
                                        state.pending.cancel()
                            return

                        client = create_v2_client(
                            _connection_streams(self._http_session, self.create_streams)
                            if streams is None
                            else streams,
                            read_timeout_seconds=cast(float | None, read_timeout),
                            message_handler=self.message_handler,
                        )
                        async with client as connected_client:
                            session_ready.set_result(connected_client.session)
                            await close_client.wait()
                    except BaseException as exc:
                        if not session_ready.done():
                            session_ready.set_exception(exc)
                            return
                        raise

                client_task = asyncio.create_task(run_client())
                try:
                    try:
                        session = await asyncio.shield(session_ready)
                    except asyncio.CancelledError:
                        session_ready.cancel()
                        client_task.cancel()
                        try:
                            await client_task
                        except BaseException:
                            pass
                        raise
                    except BaseException:
                        await client_task
                        raise

                    try:
                        yield session
                    finally:
                        close_client.set()
                        try:
                            await client_task
                        except asyncio.CancelledError:
                            client_task.cancel()
                            try:
                                await client_task
                            except BaseException:
                                pass
                            raise
                finally:
                    close_client.set()
                return

            yield await self._open_v1_session(
                exit_stack,
                self.create_streams() if streams is None else streams,
                read_timeout,
                shared=False,
            )

    async def _open_v1_session(
        self,
        stack: AsyncExitStack,
        streams: AbstractAsyncContextManager[MCPStreamTransport],
        read_timeout: timedelta | float | None,
        *,
        shared: bool = True,
    ) -> ClientSession:
        read, write, *rest = await stack.enter_async_context(streams)
        if shared:
            self._get_session_id = rest[0] if rest and callable(rest[0]) else None
        session: ClientSession = await stack.enter_async_context(
            cast(Any, ClientSession)(
                read,
                write,
                cast(timedelta | None, read_timeout),
                message_handler=self.message_handler,
            )
        )
        result = await session.initialize()
        if shared:
            self.server_initialize_result = result
        return session

    async def connect(self):
        """Connect to the server."""
        await self._connect(self.cleanup)

    async def _connect(self, cleanup: Callable[[], Awaitable[None]]) -> None:
        read_timeout = _client_session_read_timeout(self.client_session_timeout_seconds)
        connection_succeeded = False
        connection_error: UserError | None = None
        connection_cause: Exception | None = None
        connection_exception: BaseException | None = None
        cleanup_failure: BaseException | None = None
        try:
            if MCP_V2:
                session = await self.exit_stack.enter_async_context(
                    self._client_session_context(read_timeout)
                )
                self.server_initialize_result = getattr(session, "initialize_result", None)
            else:
                session = await self._open_v1_session(
                    self.exit_stack,
                    _connection_streams(self._http_session, self.create_streams),
                    read_timeout,
                )
            self.session = session
            connection_succeeded = True
        except BaseException as e:
            if not isinstance(e, Exception):
                connection_exception = e
            else:
                http_errors = self._extract_http_errors_from_exception(e)
                if not http_errors:
                    connection_exception = e
                else:
                    unsafe_http_error = _first_unretainable_transport_error(http_errors)
                    http_error = unsafe_http_error or http_errors[0]
                    connection_cause = _safe_transport_cause(http_error)
                    maps_safe_error = (
                        is_http_status_error(http_error)
                        or is_http_connect_error(http_error)
                        or is_http_timeout_error(http_error)
                    )
                    if connection_cause is not None and not maps_safe_error:
                        connection_exception = e
                        connection_cause = None
                    else:
                        connection_error = self._user_error_for_http_error(http_error)
                    http_errors.clear()
                    del http_error
                    del unsafe_http_error

        # Run cleanup after leaving the connection exception handler so a cleanup UserError does
        # not retain the pending connection failure as its implicit context.
        if not connection_succeeded:
            try:
                await cleanup()
            except UserError as e:
                cleanup_failure = e
            except Exception as cleanup_error:
                # Suppress RuntimeError about cancel scopes during cleanup - this is a known
                # issue with the MCP library's async generator cleanup and shouldn't mask the
                # original error.
                if isinstance(cleanup_error, RuntimeError) and "cancel scope" in str(cleanup_error):
                    logger.debug(
                        "%s",
                        get_mcp_server_log_message(
                            "Ignoring cancel scope error during cleanup of MCP server", self
                        ),
                        stacklevel=2,
                    )
                else:
                    # Log other cleanup errors but don't raise - original error is more important.
                    logger.warning(
                        "%s",
                        get_mcp_server_log_message("Error during cleanup of MCP server", self),
                        stacklevel=2,
                    )
            except BaseException as e:
                cleanup_failure = e

        if cleanup_failure is not None:
            connection_exception = None
            connection_error = None
            connection_cause = None
            if isinstance(cleanup_failure, UserError):
                self._raise_mapped_transport_error(cleanup_failure, None)
            raise cleanup_failure

        if connection_exception is not None:
            raise connection_exception

        if connection_error is not None:
            self._raise_mapped_transport_error(connection_error, connection_cause)

    async def _list_session_tools(
        self,
        session: ClientSession,
        *,
        call_is_current: Callable[[], bool] | None = None,
        isolated: _HttpSession | None = None,
    ) -> list[MCPTool]:
        """Read a complete listing and publish it only for the current shared session."""
        from ..run_internal.guardrails import current_dispatch_check

        before_dispatch = current_dispatch_check()
        state = self._http_session
        owner = self.session if isolated is not None else session
        for_call = isolated is not None or call_is_current is not None
        refresh_generation = self._tools_cache_generation
        refresh_sequence = 0
        tools: list[MCPTool] = []
        cursor: str | None = None
        seen_cursors: set[str | None] = set()

        async def fetch_page() -> ListToolsResult:
            nonlocal refresh_sequence
            # The lock, previous page or retry backoff may outlive the turn.
            if before_dispatch is not None:
                try:
                    await before_dispatch()
                    self._require_checked_session(owner, refresh_generation)
                except Exception as error:
                    raise _MCPDispatchRejected from error
                if state is not None:
                    state.check(self._http_session)
            if cursor is not None:
                return await session.list_tools(params=PaginatedRequestParams(cursor=cursor))
            # Order shared listings at the first wire request, after any wait for the lock.
            if isolated is None:
                self._tools_refresh_sequence += 1
                refresh_sequence = self._tools_refresh_sequence
            return await session.list_tools()

        async def fetch_pages() -> Literal["complete", "repeated_cursor", "page_limit", "detached"]:
            nonlocal cursor
            while True:
                if call_is_current is not None and (
                    not call_is_current() or refresh_generation != self._tools_cache_generation
                ):
                    return "detached"
                if self.max_list_pages is not None and len(seen_cursors) >= self.max_list_pages:
                    return "page_limit"
                if isolated is not None:
                    isolated.list_status = None
                # Call retries already hold the shared request lock or own an isolated session.
                result = (
                    await fetch_page()
                    if for_call
                    else await self._maybe_serialize_request(fetch_page, session=session)
                )
                tools.extend(result.tools)
                seen_cursors.add(cursor)
                next_cursor = result_next_cursor(result)
                if next_cursor is None:
                    return "complete"
                if next_cursor in seen_cursors:
                    return "repeated_cursor"
                cursor = next_cursor

        pagination_status: str | None = None
        pagination_failure: BaseException | None = None
        try:
            pagination_status = (
                await fetch_pages() if for_call else await self._run_with_retries(fetch_pages)
            )
        except _MCPDispatchRejected as rejection:
            if for_call:
                # Keep the marker until the enclosing tool retry loop exits.
                raise
            pagination_failure = rejection
        except BaseException as error:
            if isinstance(error, (KeyboardInterrupt, SystemExit, GeneratorExit)):
                raise
            if (
                for_call
                and isinstance(self, MCPServerStreamableHttp)
                and isinstance(error, Exception)
            ):
                # Classify the original failure before removing any cursor-bearing request data.
                pagination_failure = self._tool_call_list_error(error)
            elif cursor is None:
                raise
            elif isinstance(error, BaseExceptionGroup):
                pagination_failure = _credential_safe_exception_group(error)
            elif isinstance(error, Exception):
                pagination_failure = self._user_error_for_request_operation("list tools", error)
            else:
                pagination_failure = _credential_safe_exception_leaf(error)

        if pagination_failure is not None or pagination_status != "complete":
            cursor = None
            seen_cursors.clear()
            tools.clear()
            del fetch_pages
            if isinstance(pagination_failure, _MCPDispatchRejected):
                assert pagination_failure.__cause__ is not None
                _raise_preserving_context(pagination_failure.__cause__)
            if pagination_failure is not None:
                raise pagination_failure from None
            if pagination_status == "detached":
                raise _MCPToolDefinitionError(_MCP_DEFINITION_UNAVAILABLE) from None
            error_type = _MCPToolDefinitionError if for_call else UserError
            if pagination_status == "page_limit":
                raise error_type(
                    "MCP tool listing exceeded max_list_pages. Increase max_list_pages "
                    "to allow more pages, or check the server pagination."
                ) from None
            raise error_type(
                f"MCP server '{self._error_name}' returned a repeated cursor while listing tools."
            ) from None

        cursor = None
        seen_cursors.clear()
        del fetch_pages
        if (
            isolated is None
            and session is self.session
            and refresh_generation == self._tools_cache_generation
            and refresh_sequence > self._tools_last_published_refresh_sequence
        ):
            self._tools_list = tools
            self._tools_list_session = session
            self._cache_dirty = False
            self._tools_last_published_refresh_sequence = refresh_sequence
        return tools

    async def list_tools(
        self,
        run_context: RunContextWrapper[Any] | None = None,
        agent: AgentBase | None = None,
    ) -> list[MCPTool]:
        """List the tools available on the server."""

        async def discover() -> list[MCPTool]:
            from ..run_internal.guardrails import current_dispatch_check

            session = await self._session_for_request(before_renewal=current_dispatch_check())
            return await self._list_tools(session, run_context, agent, apply_filter=True)

        with _RequestContext.resume(run_context, agent):
            return await self._run_tool_request("list tools", discover)

    async def _run_tool_request(self, operation: str, send: Callable[[], Awaitable[T]]) -> T:
        from ..run_internal.guardrails import current_checked_run

        if current_checked_run() is None:
            return await send()
        try:
            return await self._run_request_with_transport_error_redaction(operation, send)
        except UserError as error:
            # A mapped failure can keep the HTTP exchange even if its URL
            # is safe. Do not mutate a renewal error shared with other calls.
            cause = error.__cause__
            if cause is None or not _is_http_transport_error(cause):
                raise
            diagnostic = self._user_error_for_request_operation(operation, cast(Exception, cause))
        self._raise_mapped_transport_error(diagnostic, None)

    def _tool_call_list_error(self, error: Exception) -> _ToolCallListError:
        # A continuation request can contain a sensitive cursor even on a credential-free URL.
        http_errors = self._extract_http_errors_from_exception(error)
        diagnostic = self._user_error_for_request_operation(
            "list tools", http_errors[0] if http_errors else error
        )
        return _ToolCallListError(
            diagnostic.message, retryable=_should_retry_in_isolated_session(error)
        )

    async def _list_tools(
        self,
        session: ClientSession,
        run_context: RunContextWrapper[Any] | None,
        agent: AgentBase | None,
        *,
        apply_filter: bool,
    ) -> list[MCPTool]:
        from ..run_internal.guardrails import current_dispatch_check

        checked = current_dispatch_check() is not None
        generation = self._tools_cache_generation
        transport_error: UserError | None = None
        transport_cause: Exception | None = None
        try:
            tools: list[MCPTool]
            if (
                self.cache_tools_list
                and not self._cache_dirty
                and self._tools_list is not None
                and (
                    self._tools_list_session is session
                    or (not checked and _get_tool_approval_policy(agent) is False)
                )
            ):
                tools = self._tools_list
            else:
                tools = await self._list_session_tools(session)

            if checked:
                self._require_checked_session(session, generation)
            # Filter tools based on tool_filter
            filtered_tools = tools
            if apply_filter and self.tool_filter is not None:
                filtered_tools = await self._apply_tool_filter(filtered_tools, run_context, agent)
                if checked:
                    self._require_checked_session(session, generation)
            # Always deep-copy tools. Even when filters build a new list, the Tool
            # objects (and nested input schemas) would otherwise remain shared with
            # the cache and let callers corrupt required-parameter validation.
            return _snapshot_tools(filtered_tools)
        except mcp_compat.HTTP_STATUS_ERROR_TYPES as e:
            status_code = http_status_code(e)
            transport_error = UserError(
                f"Failed to list tools from MCP server '{self._error_name}': "
                f"HTTP error {status_code}"
            )
            transport_cause = _safe_transport_cause(e)
        except mcp_compat.HTTP_REQUEST_ERROR_TYPES as e:
            transport_cause = _safe_transport_cause(e)
            if transport_cause is not None and not is_http_connect_error(e):
                raise
            if is_http_connect_error(e):
                transport_error = UserError(
                    f"Failed to list tools from MCP server '{self._error_name}': Connection lost. "
                    f"The server may have disconnected."
                )
            elif is_http_timeout_error(e):
                transport_error = UserError(
                    f"Failed to list tools from MCP server '{self._error_name}': "
                    "Connection timeout."
                )
            else:
                transport_error = UserError(
                    f"Failed to list tools from MCP server '{self._error_name}': Request failed."
                )

        assert transport_error is not None
        return self._raise_mapped_transport_error(transport_error, transport_cause)

    async def call_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None,
        meta: dict[str, Any] | None = None,
    ) -> CallToolResult:
        """Invoke a tool on the server."""
        with _RequestContext.resume(arguments), _mcp_transport_context(self, tool_name, arguments):
            return await self._run_tool_request(
                f"call tool '{tool_name}'",
                lambda: self._call_tool_with_server_retries(tool_name, arguments, meta),
            )

    async def _call_tool_with_server_retries(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None,
        meta: dict[str, Any] | None,
    ) -> CallToolResult:
        session = await self._session_for_request()

        transport_error: UserError | None = None
        transport_cause: Exception | None = None
        try:
            self._validate_required_parameters(tool_name=tool_name, arguments=arguments)
            first_attempt = True

            async def attempt() -> CallToolResult:
                nonlocal first_attempt
                retry = not first_attempt
                first_attempt = False
                return await self._call_tool_with_session(
                    session, tool_name, arguments, meta, retry=retry
                )

            if self._approval_digest_for_call(tool_name) is not None:
                try:
                    return await attempt()
                except (_MCPToolDefinitionError, _MCPDispatchRejected):
                    raise
                except Exception:
                    logger.warning(_MCP_TOOL_DELIVERY_UNCERTAIN)
                    raise
            return await self._run_with_retries(attempt)
        except mcp_compat.HTTP_STATUS_ERROR_TYPES as e:
            status_code = http_status_code(e)
            transport_error = UserError(
                f"Failed to call tool '{tool_name}' on MCP server '{self._error_name}': "
                f"HTTP error {status_code}"
            )
            transport_cause = _safe_transport_cause(e)
        except mcp_compat.HTTP_REQUEST_ERROR_TYPES as e:
            transport_cause = _safe_transport_cause(e)
            if transport_cause is not None and not is_http_connect_error(e):
                raise
            if is_http_connect_error(e):
                transport_error = UserError(
                    f"Failed to call tool '{tool_name}' on MCP server '{self._error_name}': "
                    "Connection lost. The server may have disconnected."
                )
            elif is_http_timeout_error(e):
                transport_error = UserError(
                    f"Failed to call tool '{tool_name}' on MCP server '{self._error_name}': "
                    "Connection timeout."
                )
            else:
                transport_error = UserError(
                    f"Failed to call tool '{tool_name}' on MCP server '{self._error_name}': "
                    "Request failed."
                )

        assert transport_error is not None
        self._raise_mapped_transport_error(transport_error, transport_cause)

    def _check_renewed_tool(
        self, name: str, arguments: dict[str, Any] | None, tools: list[MCPTool] | None
    ) -> None:
        matching = [tool for tool in tools or [] if tool.name == name]
        if not matching:
            raise UserError("Tool is not available in the renewed MCP session.")
        if len(matching) != 1:
            raise UserError("Tool definition is ambiguous. Rediscover MCP tools.")
        current = matching[0]
        snapshot = _mcp_invocation_tool.get()
        if snapshot is not None and snapshot.server is self and snapshot.tool.name == name:
            digest = snapshot.approval_digest or _tool_definition_digest(snapshot.tool)
            if digest != _tool_definition_digest(current):
                raise UserError("Tool definition changed. Rediscover MCP tools.")
        self._validate_tool_arguments(current, name, arguments)

    def _approval_digest_for_call(self, tool_name: str) -> str | None:
        invocation = _mcp_invocation_tool.get()
        if invocation is None or invocation.server is not self or invocation.tool.name != tool_name:
            return None
        return invocation.approval_digest

    async def _call_tool_with_session(
        self,
        session: ClientSession,
        tool_name: str,
        arguments: dict[str, Any] | None,
        meta: dict[str, Any] | None = None,
        *,
        retry: bool,
        isolated: bool = False,
        isolated_tools: list[MCPTool] | None = None,
        owner: ClientSession | None = None,
        generation: int | None = None,
    ) -> CallToolResult:
        approval_digest = self._approval_digest_for_call(tool_name)
        check = _current_mcp_call_check(self, tool_name)
        digest = approval_digest or (check.definition_digest if check is not None else None)

        def matches(tools: list[MCPTool] | None) -> bool:
            listed = [tool for tool in tools or [] if tool.name == tool_name]
            return len(listed) == 1 and _tool_definition_digest(listed[0]) == digest

        def session_is_current() -> bool:
            return session is self.session and (
                self._http_session is None or not self._http_session.expired
            )

        recheck = check.recheck if check is not None else None

        def needs_listing() -> bool:
            # A retry can reach a changed tool even on the same session.
            return digest is not None and (
                retry or self._tools_list_session is not session or self._cache_dirty
            )

        async def refresh() -> None:
            tools = await self._list_session_tools(session, call_is_current=session_is_current)
            if not matches(tools):
                raise _MCPToolDefinitionError(_MCP_DEFINITION_UNAVAILABLE)

        async def dispatch() -> CallToolResult:
            # Waits for the shared lock, backoff and discovery can all outlive the
            # original tool call. Keep the final definition checks after this await.
            state = self._http_session
            if await _check_mcp_dispatch(self, tool_name):
                if state is not None:
                    state.check(self._http_session)
                self._require_checked_session(session if owner is None else owner, generation)
                # A concurrent shared refresh can remove the tool while an isolated retry lists it.
                if owner is not None and (
                    owner is not self._tools_list_session or not matches(self._tools_list)
                ):
                    raise _MCPToolDefinitionError(_MCP_DEFINITION_UNAVAILABLE)
            if digest is not None:
                if isolated_tools is not None:
                    if self._cache_dirty or not matches(isolated_tools):
                        raise _MCPToolDefinitionError(_MCP_DEFINITION_UNAVAILABLE)
                elif (
                    not session_is_current()
                    or self._cache_dirty
                    or session is not self._tools_list_session
                    or not matches(self._tools_list)
                ):
                    raise _MCPToolDefinitionError(_MCP_DEFINITION_UNAVAILABLE)
            if (
                self._http_session is not None
                and self._http_session.renewed
                and session is self.session
            ):
                self._check_renewed_tool(
                    tool_name, arguments, None if self._cache_dirty else self._tools_list
                )
            if meta is None:
                return await session.call_tool(tool_name, arguments)
            return cast(
                CallToolResult,
                await cast(Any, session).call_tool(tool_name, arguments, meta=meta),
            )

        if isolated:
            # Isolated retries already own a fresh session and its listing.
            if recheck is not None:
                await recheck()
            return await dispatch()

        if recheck is None:

            async def attempt() -> CallToolResult:
                if needs_listing():
                    await refresh()
                return await dispatch()

            return await self._maybe_serialize_request(
                attempt, session=session, checked_call=digest is not None
            )

        # An application predicate can use this session itself. Only hold the
        # transport lock for discovery and the final checked send, not the predicate.
        if needs_listing():
            await self._maybe_serialize_request(refresh, session=session)
        return await self._maybe_serialize_request(
            dispatch, session=session, checked_call=True, before_send=recheck
        )

    def _validate_required_parameters(
        self, tool_name: str, arguments: dict[str, Any] | None
    ) -> None:
        """Validate required tool parameters from cached MCP tool schemas before invocation."""
        if self._cache_dirty or self._tools_list is None:
            return
        tool = next((item for item in self._tools_list if item.name == tool_name), None)
        self._validate_tool_arguments(tool, tool_name, arguments)

    def _validate_tool_arguments(
        self, tool: MCPTool | None, tool_name: str, arguments: dict[str, Any] | None
    ) -> None:
        if tool is None or not isinstance(tool_input_schema(tool), dict):
            return

        raw_required = tool_input_schema(tool).get("required")
        if not isinstance(raw_required, list) or not raw_required:
            return

        if arguments is None:
            arguments_to_validate: dict[str, Any] = {}
        elif isinstance(arguments, dict):
            arguments_to_validate = arguments
        else:
            raise UserError(
                f"Failed to call tool '{tool_name}' on MCP server '{self._error_name}': "
                "arguments must be an object."
            )

        required_names = [name for name in raw_required if isinstance(name, str)]
        missing = [name for name in required_names if name not in arguments_to_validate]
        if missing:
            missing_text = ", ".join(sorted(missing))
            raise UserError(
                f"Failed to call tool '{tool_name}' on MCP server '{self._error_name}': "
                f"missing required parameters: {missing_text}"
            )

    async def list_prompts(
        self,
    ) -> ListPromptsResult:
        """List the prompts available on the server."""
        session = await self._session_for_request()
        result = await self._list_prompts_page(session)
        if result_next_cursor(result) is None:
            return result

        prompts = list(result.prompts)
        cursor: str | None = result_next_cursor(result)
        seen_cursors: set[str | None] = {None}
        pagination_failure: BaseException | None = None
        repeated_cursor = False
        page_limit_reached = False
        page: ListPromptsResult | None = None
        next_cursor: str | None = None
        while cursor is not None:
            if self.max_list_pages is not None and len(seen_cursors) >= self.max_list_pages:
                page_limit_reached = True
                break
            try:
                page = await self._list_prompts_page(session, cursor)
            except BaseException as error:
                if isinstance(error, BaseExceptionGroup):
                    pagination_failure = _credential_safe_exception_group(error)
                elif isinstance(error, Exception):
                    pagination_failure = self._user_error_for_request_operation(
                        "list prompts", error
                    )
                else:
                    pagination_failure = _credential_safe_exception_leaf(error)
                break
            prompts.extend(page.prompts)
            seen_cursors.add(cursor)
            next_cursor = result_next_cursor(page)
            if next_cursor is not None and next_cursor in seen_cursors:
                repeated_cursor = True
                break
            cursor = next_cursor

        if pagination_failure is not None or repeated_cursor or page_limit_reached:
            cursor = None
            seen_cursors.clear()
            prompts.clear()
            page = None
            next_cursor = None
            del result
            if pagination_failure is not None:
                raise pagination_failure from None
            if page_limit_reached:
                raise UserError(
                    "MCP prompt listing exceeded max_list_pages. Increase max_list_pages "
                    "to allow more pages, or check the server pagination."
                ) from None
            raise UserError(
                f"MCP server '{self._error_name}' returned a repeated cursor while listing prompts."
            ) from None

        return cast(ListPromptsResult, clear_result_next_cursor(result, prompts=prompts))

    async def get_prompt(
        self, name: str, arguments: dict[str, Any] | None = None
    ) -> GetPromptResult:
        """Get a specific prompt from the server."""
        session = await self._session_for_request()
        return await self._run_request_with_transport_error_redaction(
            "get prompt",
            lambda: self._maybe_serialize_request(
                lambda: session.get_prompt(name, arguments), session=session
            ),
        )

    async def list_resources(self, cursor: str | None = None) -> ListResourcesResult:
        """List the resources available on the server."""
        session = await self._session_for_request()
        return await self._run_request_with_transport_error_redaction(
            "list resources",
            lambda: self._maybe_serialize_request(
                lambda: (
                    (
                        session.list_resources()
                        if cursor is None
                        else session.list_resources(params=PaginatedRequestParams(cursor=cursor))
                    )
                    if MCP_V2
                    else cast(Any, session).list_resources(cursor)
                ),
                session=session,
            ),
        )

    async def list_resource_templates(
        self, cursor: str | None = None
    ) -> ListResourceTemplatesResult:
        """List the resource templates available on the server."""
        session = await self._session_for_request()
        return await self._run_request_with_transport_error_redaction(
            "list resource templates",
            lambda: self._maybe_serialize_request(
                lambda: (
                    (
                        session.list_resource_templates()
                        if cursor is None
                        else session.list_resource_templates(
                            params=PaginatedRequestParams(cursor=cursor)
                        )
                    )
                    if MCP_V2
                    else cast(Any, session).list_resource_templates(cursor)
                ),
                session=session,
            ),
        )

    async def read_resource(self, uri: str) -> ReadResourceResult:
        """Read the contents of a specific resource by URI.

        Args:
            uri: The URI of the resource to read. See :class:`~pydantic.networks.AnyUrl`
                for the supported URI formats.
        """
        session = await self._session_for_request()
        return await self._run_request_with_transport_error_redaction(
            "read resource",
            lambda: self._maybe_serialize_request(
                lambda: cast(Any, session).read_resource(resource_uri(uri)), session=session
            ),
        )

    async def cleanup(self):
        """Cleanup the server."""
        await self._cleanup_client()

    async def _cleanup_client(self) -> None:
        async with self._cleanup_lock:
            # Only raise HTTP errors if we're cleaning up after a failed connection.
            # During normal teardown (via __aexit__), log but don't raise to avoid
            # masking the original exception.
            is_failed_connection_cleanup = self.session is None
            cleanup_error: UserError | None = None

            try:
                await self.exit_stack.aclose()
            except asyncio.CancelledError as e:
                log_tool_action_debug(
                    logger,
                    get_mcp_server_log_message("Cleanup cancelled for MCP server", self),
                    e,
                )
                raise
            except (  # type: ignore[misc]
                BaseExceptionGroup,
                *mcp_compat.HTTP_STATUS_ERROR_TYPES,
                *mcp_compat.HTTP_REQUEST_ERROR_TYPES,
            ) as e:
                selected_http_error = self._select_cleanup_transport_error(e)
                if selected_http_error is not None:
                    if is_failed_connection_cleanup:
                        cleanup_error = self._user_error_for_http_error(
                            selected_http_error,
                            include_http_reason_phrase=False,
                        )
                        del selected_http_error
                    elif self._http_session is not None and self._http_session.pending is not None:
                        self._http_session.transport_error = str(
                            self._user_error_for_request_operation(
                                "complete request", selected_http_error
                            )
                        )
                    else:
                        _log_cleanup_transport_warning(
                            get_mcp_server_log_message(
                                _get_cleanup_transport_error_message(selected_http_error), self
                            )
                        )
                elif is_http_request_error(e):
                    _log_cleanup_transport_warning(
                        get_mcp_server_log_message(_get_cleanup_transport_error_message(e), self)
                    )
                elif isinstance(e, BaseExceptionGroup):
                    http_errors = self._extract_http_errors_from_exception(e)
                    if http_errors:
                        safe_error_group = _credential_safe_exception_group(e)
                        log_tool_action_error(
                            logger,
                            get_mcp_server_log_message("Error cleaning up MCP server", self),
                            safe_error_group,
                        )
                    else:
                        # No HTTP error found, suppress RuntimeError about cancel scopes.
                        has_cancel_scope_error = any(
                            isinstance(exc, RuntimeError) and "cancel scope" in str(exc)
                            for exc in e.exceptions
                        )
                        if has_cancel_scope_error:
                            log_tool_action_debug(
                                logger,
                                get_mcp_server_log_message(
                                    "Ignoring cancel scope error during cleanup of MCP server", self
                                ),
                                e,
                            )
                        else:
                            log_tool_action_error(
                                logger,
                                get_mcp_server_log_message("Error cleaning up MCP server", self),
                                e,
                            )
                else:
                    log_tool_action_error(
                        logger,
                        get_mcp_server_log_message("Error cleaning up MCP server", self),
                        e,
                    )
            except Exception as e:
                # Suppress RuntimeError about cancel scopes - this is a known issue with the MCP
                # library when background tasks fail during async generator cleanup
                if isinstance(e, RuntimeError) and "cancel scope" in str(e):
                    log_tool_action_debug(
                        logger,
                        get_mcp_server_log_message(
                            "Ignoring cancel scope error during cleanup of MCP server", self
                        ),
                        e,
                    )
                else:
                    log_tool_action_error(
                        logger,
                        get_mcp_server_log_message("Error cleaning up MCP server", self),
                        e,
                    )
            finally:
                self.session = None
                self._tools_list_session = None
                self._get_session_id = None
                self._v2_session_id = None

            if cleanup_error is not None:
                self._raise_mapped_transport_error(cleanup_error, None)


class MCPServerStdioParams(TypedDict):
    """Mirrors `mcp.client.stdio.StdioServerParameters`, but lets you pass params without another
    import.
    """

    command: str
    """The executable to run to start the server. For example, `python` or `node`."""

    args: NotRequired[list[str]]
    """Command line args to pass to the `command` executable. For example, `['foo.py']` or
    `['server.js', '--port', '8080']`."""

    env: NotRequired[dict[str, str]]
    """The environment variables to set for the server."""

    cwd: NotRequired[str | Path]
    """The working directory to use when spawning the process."""

    encoding: NotRequired[str]
    """The text encoding used when sending/receiving messages to the server. Defaults to `utf-8`."""

    encoding_error_handler: NotRequired[Literal["strict", "ignore", "replace"]]
    """The text encoding error handler. Defaults to `strict`.

    See https://docs.python.org/3/library/codecs.html#codec-base-classes for
    explanations of possible values.
    """


class MCPServerStdio(_MCPServerWithClientSession):
    """MCP server implementation that uses the stdio transport. See the [spec]
    (https://spec.modelcontextprotocol.io/specification/2024-11-05/basic/transports/#stdio) for
    details.
    """

    def __init__(
        self,
        params: MCPServerStdioParams,
        cache_tools_list: bool = False,
        name: str | None = None,
        client_session_timeout_seconds: float | None = 5,
        tool_filter: ToolFilter = None,
        use_structured_content: bool = False,
        max_retry_attempts: int = 0,
        retry_backoff_seconds_base: float = 1.0,
        message_handler: MessageHandlerFnT | None = None,
        require_approval: RequireApprovalSetting = None,
        failure_error_function: ToolErrorFunction | None | _UnsetType = _UNSET,
        tool_meta_resolver: MCPToolMetaResolver | None = None,
        custom_data_extractor: MCPToolCustomDataExtractor | None = None,
        retry_backoff_seconds_max: float | None = None,
        *,
        tool_input_guardrails: list[ToolInputGuardrail[Any]] | None = None,
        tool_output_guardrails: list[ToolOutputGuardrail[Any]] | None = None,
        max_list_pages: int | None = None,
    ):
        """Create a new MCP server based on the stdio transport.

        Args:
            params: The params that configure the server. This includes the command to run to
                start the server, the args to pass to the command, the environment variables to
                set for the server, the working directory to use when spawning the process, and
                the text encoding used when sending/receiving messages to the server.
            cache_tools_list: Whether to cache the tools list. If `True`, the tools list will be
                cached and only fetched from the server once. If `False`, the tools list will be
                fetched from the server on each call to `list_tools()`. The cache can be
                invalidated by calling `invalidate_tools_cache()`. You should set this to `True`
                if you know the server will not change its tools list, because it can drastically
                improve latency (by avoiding a round-trip to the server every time).
            name: A readable name for the server. If not provided, we'll create one from the
                command.
            client_session_timeout_seconds: The MCP ClientSession read timeout. Positive finite
                values representable by `datetime.timedelta` and at least one microsecond set a
                timeout; `None` and `0` disable it. Other values are rejected during server
                construction.
            tool_filter: The tool filter to use for filtering tools.
            use_structured_content: Whether to use `tool_result.structured_content` when calling an
                MCP tool. Defaults to False for backwards compatibility - most MCP servers still
                include the structured content in the `tool_result.content`, and using it by
                default will cause duplicate content. You can set this to True if you know the
                server will not duplicate the structured content in the `tool_result.content`.
            max_retry_attempts: Number of times to retry failed list_tools/call_tool calls.
                Defaults to no retries.
            retry_backoff_seconds_base: The base delay, in seconds, for exponential
                backoff between retries.
            message_handler: Optional handler invoked for session messages as delivered by the
                ClientSession.
            require_approval: Approval policy for tools on this server. Accepts "always"/"never",
                a dict of tool names to those values, or an object with always/never tool lists.
            failure_error_function: Optional function used to convert MCP tool failures into
                a model-visible error message. If explicitly set to None, tool errors will be
                raised instead of converted. If left unset, the agent-level configuration (or
                SDK default) will be used.
            tool_meta_resolver: Optional callable that produces MCP request metadata (`_meta`) for
                tool calls. It is invoked by the Agents SDK before calling `call_tool`.
            custom_data_extractor: Optional callable that produces SDK-only custom data for
                emitted MCP tool output items.
            retry_backoff_seconds_max: The non-negative finite maximum delay, in seconds, between
                retries. Defaults to `None`, which leaves exponential backoff uncapped.
            tool_input_guardrails: Optional list of guardrails applied to every tool on this
                server before the tool is invoked.
            tool_output_guardrails: Optional list of guardrails applied to every tool on this
                server after the tool returns.
            max_list_pages: Maximum successful pages per automatic `list_tools()` or
                `list_prompts()` call. Set a positive integer to bound pagination; `None`
                (the default) applies no page limit. A final page at the limit succeeds;
                otherwise `UserError` is raised without returning or caching a partial list.
                Failed requests follow the existing retry policy and do not reset this budget.
                This does not limit page size or apply to explicit resource pagination.
        """
        super().__init__(
            cache_tools_list=cache_tools_list,
            client_session_timeout_seconds=client_session_timeout_seconds,
            tool_filter=tool_filter,
            use_structured_content=use_structured_content,
            max_retry_attempts=max_retry_attempts,
            retry_backoff_seconds_base=retry_backoff_seconds_base,
            message_handler=message_handler,
            require_approval=require_approval,
            failure_error_function=failure_error_function,
            tool_meta_resolver=tool_meta_resolver,
            custom_data_extractor=custom_data_extractor,
            retry_backoff_seconds_max=retry_backoff_seconds_max,
            max_list_pages=max_list_pages,
            tool_input_guardrails=tool_input_guardrails,
            tool_output_guardrails=tool_output_guardrails,
        )

        self.params = StdioServerParameters(
            command=params["command"],
            args=params.get("args", []),
            env=params.get("env"),
            cwd=params.get("cwd"),
            encoding=params.get("encoding", "utf-8"),
            encoding_error_handler=params.get("encoding_error_handler", "strict"),
        )

        self._name = name or f"stdio: {self.params.command}"

    async def _run_with_retries(self, func: Callable[[], Awaitable[T]]) -> T:
        try:
            return await super()._run_with_retries(func)
        except (anyio.ClosedResourceError, anyio.BrokenResourceError) as error:
            if sys.version_info >= (3, 11):
                try:
                    note = (
                        "The connection to the MCP stdio server is closed or broken. "
                        "The server process may have exited."
                    )
                    if note not in getattr(error, "__notes__", []):
                        error.add_note(note)
                except Exception:
                    # Notes are best-effort diagnostics; preserve the original failure.
                    pass
            raise

    def create_streams(
        self,
    ) -> AbstractAsyncContextManager[MCPStreamTransport]:
        """Create the streams for the server."""
        return stdio_client(self.params)

    @property
    def name(self) -> str:
        """A readable name for the server."""
        return self._name


class MCPServerSseParams(TypedDict):
    """Mirrors the params in `mcp.client.sse.sse_client`."""

    url: str
    """The URL of the server."""

    headers: NotRequired[dict[str, str]]
    """The headers to send to the server."""

    timeout: NotRequired[float]
    """The timeout for the HTTP request. Defaults to 5 seconds."""

    sse_read_timeout: NotRequired[float]
    """The timeout for the SSE connection, in seconds. Defaults to 5 minutes."""

    auth: NotRequired[Any]
    """Optional authentication handler for the installed MCP SDK's HTTP stack.

    Use ``httpx.Auth`` with MCP v1 or ``httpx2.Auth`` with MCP v2.
    """

    httpx_client_factory: NotRequired[HttpClientFactory]
    """Custom HTTP client factory for the installed MCP SDK's HTTP stack.

    Return ``httpx.AsyncClient`` with MCP v1 or ``httpx2.AsyncClient`` with MCP v2.
    """


class MCPServerSse(_MCPServerWithClientSession):
    """MCP server implementation that uses the HTTP with SSE transport. See the [spec]
    (https://spec.modelcontextprotocol.io/specification/2024-11-05/basic/transports/#http-with-sse)
    for details.
    """

    def __init__(
        self,
        params: MCPServerSseParams,
        cache_tools_list: bool = False,
        name: str | None = None,
        client_session_timeout_seconds: float | None = 5,
        tool_filter: ToolFilter = None,
        use_structured_content: bool = False,
        max_retry_attempts: int = 0,
        retry_backoff_seconds_base: float = 1.0,
        message_handler: MessageHandlerFnT | None = None,
        require_approval: RequireApprovalSetting = None,
        failure_error_function: ToolErrorFunction | None | _UnsetType = _UNSET,
        tool_meta_resolver: MCPToolMetaResolver | None = None,
        custom_data_extractor: MCPToolCustomDataExtractor | None = None,
        retry_backoff_seconds_max: float | None = None,
        *,
        tool_input_guardrails: list[ToolInputGuardrail[Any]] | None = None,
        tool_output_guardrails: list[ToolOutputGuardrail[Any]] | None = None,
        max_list_pages: int | None = None,
    ):
        """Create a new MCP server based on the HTTP with SSE transport.

        Args:
            params: The params that configure the server. This includes the URL of the server,
                the headers to send to the server, the timeout for the HTTP request, and the
                timeout for the SSE connection.

            cache_tools_list: Whether to cache the tools list. If `True`, the tools list will be
                cached and only fetched from the server once. If `False`, the tools list will be
                fetched from the server on each call to `list_tools()`. The cache can be
                invalidated by calling `invalidate_tools_cache()`. You should set this to `True`
                if you know the server will not change its tools list, because it can drastically
                improve latency (by avoiding a round-trip to the server every time).

            name: A readable name for the server. If not provided, we'll create one from the
                URL.

            client_session_timeout_seconds: The MCP ClientSession read timeout. Positive finite
                values representable by `datetime.timedelta` and at least one microsecond set a
                timeout; `None` and `0` disable it. Other values are rejected during server
                construction.
            tool_filter: The tool filter to use for filtering tools.
            use_structured_content: Whether to use `tool_result.structured_content` when calling an
                MCP tool. Defaults to False for backwards compatibility - most MCP servers still
                include the structured content in the `tool_result.content`, and using it by
                default will cause duplicate content. You can set this to True if you know the
                server will not duplicate the structured content in the `tool_result.content`.
            max_retry_attempts: Number of times to retry failed list_tools/call_tool calls.
                Defaults to no retries.
            retry_backoff_seconds_base: The base delay, in seconds, for exponential
                backoff between retries.
            message_handler: Optional handler invoked for session messages as delivered by the
                ClientSession.
            require_approval: Approval policy for tools on this server. Accepts "always"/"never",
                a dict of tool names to those values, or an object with always/never tool lists.
            failure_error_function: Optional function used to convert MCP tool failures into
                a model-visible error message. If explicitly set to None, tool errors will be
                raised instead of converted. If left unset, the agent-level configuration (or
                SDK default) will be used.
            tool_meta_resolver: Optional callable that produces MCP request metadata (`_meta`) for
                tool calls. It is invoked by the Agents SDK before calling `call_tool`.
            custom_data_extractor: Optional callable that produces SDK-only custom data for
                emitted MCP tool output items.
            retry_backoff_seconds_max: The non-negative finite maximum delay, in seconds, between
                retries. Defaults to `None`, which leaves exponential backoff uncapped.
            tool_input_guardrails: Optional list of guardrails applied to every tool on this
                server before the tool is invoked.
            tool_output_guardrails: Optional list of guardrails applied to every tool on this
                server after the tool returns.
            max_list_pages: Maximum successful pages per automatic `list_tools()` or
                `list_prompts()` call. Set a positive integer to bound pagination; `None`
                (the default) applies no page limit. A final page at the limit succeeds;
                otherwise `UserError` is raised without returning or caching a partial list.
                Failed requests follow the existing retry policy and do not reset this budget.
                This does not limit page size or apply to explicit resource pagination.
        """
        super().__init__(
            cache_tools_list=cache_tools_list,
            client_session_timeout_seconds=client_session_timeout_seconds,
            tool_filter=tool_filter,
            use_structured_content=use_structured_content,
            max_retry_attempts=max_retry_attempts,
            retry_backoff_seconds_base=retry_backoff_seconds_base,
            message_handler=message_handler,
            require_approval=require_approval,
            failure_error_function=failure_error_function,
            tool_meta_resolver=tool_meta_resolver,
            custom_data_extractor=custom_data_extractor,
            retry_backoff_seconds_max=retry_backoff_seconds_max,
            max_list_pages=max_list_pages,
            tool_input_guardrails=tool_input_guardrails,
            tool_output_guardrails=tool_output_guardrails,
        )

        self.params = params
        self._name = name or f"sse: {self.params['url']}"

    def create_streams(
        self,
    ) -> AbstractAsyncContextManager[MCPStreamTransport]:
        """Create the streams for the server."""
        kwargs: dict[str, Any] = {
            "url": self.params["url"],
            "headers": self.params.get("headers", None),
            "timeout": self.params.get("timeout", 5),
            "sse_read_timeout": self.params.get("sse_read_timeout", 60 * 5),
        }
        if MCP_V2:
            _validate_v2_http_auth(self.params.get("auth"))
            factory = (
                self.params.get("httpx_client_factory") or _create_default_streamable_http_client
            )
            kwargs["httpx_client_factory"] = _validated_v2_http_client_factory(factory)
            if "auth" in self.params:
                kwargs["auth"] = self.params["auth"]
            return sse_client(**kwargs)

        if "auth" in self.params:
            kwargs["auth"] = self.params["auth"]
        kwargs["httpx_client_factory"] = (
            self.params.get("httpx_client_factory") or _create_default_streamable_http_client
        )
        return sse_client(**kwargs)

    @property
    def name(self) -> str:
        """A readable name for the server."""
        return self._name


class MCPServerStreamableHttpParams(TypedDict):
    """Mirrors the params in `mcp.client.streamable_http.streamablehttp_client`."""

    url: str
    """The URL of the server."""

    headers: NotRequired[dict[str, str]]
    """The headers to send to the server."""

    timeout: NotRequired[timedelta | float]
    """The timeout for the HTTP request. Defaults to 5 seconds."""

    sse_read_timeout: NotRequired[timedelta | float]
    """The timeout for the SSE connection, in seconds. Defaults to 5 minutes."""

    terminate_on_close: NotRequired[bool]
    """Terminate on close"""

    httpx_client_factory: NotRequired[HttpClientFactory]
    """Custom HTTP client factory for the installed MCP SDK's HTTP stack.

    Return ``httpx.AsyncClient`` with MCP v1 or ``httpx2.AsyncClient`` with MCP v2.
    """

    auth: NotRequired[Any]
    """Optional authentication handler for the installed MCP SDK's HTTP stack.

    Use ``httpx.Auth`` with MCP v1 or ``httpx2.Auth`` with MCP v2.
    """

    ignore_initialized_notification_failure: NotRequired[bool]
    """Whether to ignore failures when sending the best-effort
    ``notifications/initialized`` POST.

    Defaults to ``False``. When set to ``True``, initialized-notification failures are
    logged and ignored so subsequent requests on the same transport can continue. This
    option requires MCP Python SDK v1; MCP v2 rejects it before connecting because its
    public transport API does not expose these failures.
    """


class MCPServerStreamableHttp(_MCPServerWithClientSession):
    """MCP server implementation that uses the Streamable HTTP transport. See the [spec]
    (https://modelcontextprotocol.io/specification/2025-03-26/basic/transports#streamable-http)
    for details.
    """

    def __init__(
        self,
        params: MCPServerStreamableHttpParams,
        cache_tools_list: bool = False,
        name: str | None = None,
        client_session_timeout_seconds: float | None = 5,
        tool_filter: ToolFilter = None,
        use_structured_content: bool = False,
        max_retry_attempts: int = 0,
        retry_backoff_seconds_base: float = 1.0,
        message_handler: MessageHandlerFnT | None = None,
        require_approval: RequireApprovalSetting = None,
        failure_error_function: ToolErrorFunction | None | _UnsetType = _UNSET,
        tool_meta_resolver: MCPToolMetaResolver | None = None,
        custom_data_extractor: MCPToolCustomDataExtractor | None = None,
        retry_backoff_seconds_max: float | None = None,
        *,
        tool_input_guardrails: list[ToolInputGuardrail[Any]] | None = None,
        tool_output_guardrails: list[ToolOutputGuardrail[Any]] | None = None,
        max_list_pages: int | None = None,
        renew_expired_session: bool = False,
    ):
        """Create a new MCP server based on the Streamable HTTP transport.

        MCP v2 allows concurrent requests on one session. If the connection drops, multiple
        tools may have taken effect before the client receives their results. Enable retries
        for those tools only when replay is safe.

        Args:
            renew_expired_session: After a request with a server-issued session ID receives
                HTTP 404, return the error without retrying. The next operation after pending
                requests finish starts a new session in the context of the explicit connect.
                Server-side state may be lost. Tools invoked through MCPUtil must match their
                discovered definition on renewed sessions and isolated retries. Rediscover tools
                after a change. Caller-supplied IDs are never replaced. Defaults to False.
            params: The params that configure the server. This includes the URL of the server,
                the headers to send to the server, the timeout for the HTTP request, the
                timeout for the Streamable HTTP connection, whether we need to
                terminate on close, and an optional custom HTTP client factory.

            cache_tools_list: Whether to cache the tools list. If `True`, the tools list will be
                cached and only fetched from the server once. If `False`, the tools list will be
                fetched from the server on each call to `list_tools()`. The cache can be
                invalidated by calling `invalidate_tools_cache()`. You should set this to `True`
                if you know the server will not change its tools list, because it can drastically
                improve latency (by avoiding a round-trip to the server every time).

            name: A readable name for the server. If not provided, we'll create one from the
                URL.

            client_session_timeout_seconds: The MCP ClientSession read timeout. Positive finite
                values representable by `datetime.timedelta` and at least one microsecond set a
                timeout; `None` and `0` disable it. Other values are rejected during server
                construction.
            tool_filter: The tool filter to use for filtering tools.
            use_structured_content: Whether to use `tool_result.structured_content` when calling an
                MCP tool. Defaults to False for backwards compatibility - most MCP servers still
                include the structured content in the `tool_result.content`, and using it by
                default will cause duplicate content. You can set this to True if you know the
                server will not duplicate the structured content in the `tool_result.content`.
            max_retry_attempts: Number of times to retry failed list_tools/call_tool calls.
                Defaults to no retries.
            retry_backoff_seconds_base: The base delay, in seconds, for exponential
                backoff between retries.
            message_handler: Optional handler invoked for session messages as delivered by the
                ClientSession.
            require_approval: Approval policy for tools on this server. Accepts "always"/"never",
                a dict of tool names to those values, or an object with always/never tool lists.
            failure_error_function: Optional function used to convert MCP tool failures into
                a model-visible error message. If explicitly set to None, tool errors will be
                raised instead of converted. If left unset, the agent-level configuration (or
                SDK default) will be used.
            tool_meta_resolver: Optional callable that produces MCP request metadata (`_meta`) for
                tool calls. It is invoked by the Agents SDK before calling `call_tool`.
            custom_data_extractor: Optional callable that produces SDK-only custom data for
                emitted MCP tool output items.
            retry_backoff_seconds_max: The non-negative finite maximum delay, in seconds, between
                retries. Defaults to `None`, which leaves exponential backoff uncapped.
            tool_input_guardrails: Optional list of guardrails applied to every tool on this
                server before the tool is invoked.
            tool_output_guardrails: Optional list of guardrails applied to every tool on this
                server after the tool returns.
            max_list_pages: Maximum successful pages per automatic `list_tools()` or
                `list_prompts()` call. Set a positive integer to bound pagination; `None`
                (the default) applies no page limit. A final page at the limit succeeds;
                otherwise `UserError` is raised without returning or caching a partial list.
                Failed requests follow the existing retry policy and do not reset this budget.
                This does not limit page size or apply to explicit resource pagination.
        """
        super().__init__(
            cache_tools_list=cache_tools_list,
            client_session_timeout_seconds=client_session_timeout_seconds,
            tool_filter=tool_filter,
            use_structured_content=use_structured_content,
            max_retry_attempts=max_retry_attempts,
            retry_backoff_seconds_base=retry_backoff_seconds_base,
            message_handler=message_handler,
            require_approval=require_approval,
            failure_error_function=failure_error_function,
            tool_meta_resolver=tool_meta_resolver,
            custom_data_extractor=custom_data_extractor,
            retry_backoff_seconds_max=retry_backoff_seconds_max,
            max_list_pages=max_list_pages,
            tool_input_guardrails=tool_input_guardrails,
            tool_output_guardrails=tool_output_guardrails,
        )

        self.params = params
        self._name = name or f"streamable_http: {self.params['url']}"
        # A failed HTTP request on MCP v1 can cancel other requests on the same session.
        self._serialize_session_requests = not MCP_V2
        self._renew_expired_session = renew_expired_session
        self._connection_context: Context | None = None
        self._opening: asyncio.Task[_RenewalResult] | None = None
        self._renewal: _Renewal | None = None
        self._lifecycle = asyncio.Lock()
        # The v1 worker owns the server's regular exit stack. Its caller owns only the worker.
        self._v1_owner = AsyncExitStack() if renew_expired_session and not MCP_V2 else None

    async def connect(self) -> None:
        if not self._renew_expired_session:
            await super().connect()
            return
        async with self._lifecycle:
            await self._stop_connection()
            # The shared factory and auth provider belong to the explicit connection.
            # Do not capture an invocation's policy decision or the first renewal waiter.
            token = _mcp_invocation_tool.set(None)
            try:
                context = copy_context()
                await self._open_connection(renewed=False)
                self._connection_context = context
            finally:
                _mcp_invocation_tool.reset(token)

    async def _close_connection(self) -> None:
        if self._v1_owner is not None:
            await self._v1_owner.aclose()
        else:
            await super().cleanup()

    async def _open_connection(self, *, renewed: bool) -> _HttpSession:
        if renewed:
            if self._http_session is not None:
                self._http_session.connection_status = None
            await self._close_connection()
            self.server_initialize_result = None
            if self._lifecycle.locked():
                raise UserError("The MCP connection closed during renewal.")
        state = self._http_session = _HttpSession(renewed=renewed)
        if renewed and self._renewal is not None:
            state.before_connect = self._renewal.authorize
        try:
            if self._v1_owner is not None:
                timeout = _client_session_read_timeout(self.client_session_timeout_seconds)
                await self._v1_owner.enter_async_context(self._client_session_context(timeout))
            else:
                await self._connect(super().cleanup)
        except BaseException:
            state.expired = renewed
            raise
        return state

    async def _stop_connection(self) -> None:
        try:
            opening = self._opening
            if opening is not None:
                # The expired owner stays installed until its close finishes. Join that
                # retirement without interrupting it, but cancel an unfinished initialize.
                if self._http_session is not None and not self._http_session.expired:
                    opening.cancel()
                await asyncio.gather(opening, return_exceptions=True)
        finally:
            # A manager timeout can interrupt the join while initialization unwinds.
            self._opening = None
            self._renewal = None
            self._connection_context = None
            if self._http_session is not None:
                self._http_session.expired = True
                try:
                    await self._close_connection()
                finally:
                    self._http_session = None
                    self.server_initialize_result = None
                    self.invalidate_tools_cache()
                    self._tools_list = None

    async def cleanup(self) -> None:
        if not self._renew_expired_session:
            await super().cleanup()
            return
        async with self._lifecycle:
            await self._stop_connection()

    def _renewal_diagnostic(self, error: BaseException) -> str | None:
        if not isinstance(error, Exception):
            return None
        state = self._http_session
        status = state.connection_status if state is not None else None
        message = "The shared MCP connection could not be renewed."
        if type(status) is int and 400 <= status <= 599:
            return f"{message} HTTP error {status}"
        return message

    async def _renew_checked_connection(
        self, failure: asyncio.Future[BaseException]
    ) -> _RenewalResult:
        try:
            return await self._open_connection(renewed=True)
        except (asyncio.CancelledError, KeyboardInterrupt, SystemExit):
            raise
        except BaseException as error:
            # Only the checked owner receives its own failure. Other requests
            # can wait for this task without acquiring any of its context.
            diagnostic = self._renewal_diagnostic(error)
            state = self._http_session
            if (
                isinstance(error, UserError)
                and state is not None
                and state.connection_status is not None
                and diagnostic is not None
            ):
                # An HTTP reason phrase can echo data even without an HTTP cause.
                error = UserError(diagnostic)
            failure.set_result(error)
            return diagnostic

    def _observe_unchecked_renewal(
        self, opening: asyncio.Future[_RenewalResult]
    ) -> asyncio.Future[_RenewalResult]:
        """Wait on a checked result, including during cancellation."""
        observed: asyncio.Future[_RenewalResult] = asyncio.get_running_loop().create_future()

        def finish(task: asyncio.Future[_RenewalResult]) -> None:
            if task.cancelled():
                observed.cancel()
            elif (error := task.exception()) is not None:
                observed.set_result(self._renewal_diagnostic(error))
            else:
                observed.set_result(task.result())

        opening.add_done_callback(finish, context=self._connection_context)
        return observed

    def _renewal_done(self, task: asyncio.Task[_RenewalResult]) -> None:
        if self._opening is task:
            self._opening = None
            self._renewal = None
        if not task.cancelled():
            task.exception()

    async def _session_for_request(
        self, *, before_renewal: Callable[[], Awaitable[None]] | None = None
    ) -> ClientSession:
        context = self._connection_context
        checked = before_renewal is not None
        while self._renew_expired_session:
            if (
                before_renewal is not None
                and self._http_session is not None
                and self._http_session.expired
            ):
                await before_renewal()
            if self._lifecycle.locked() or context is not self._connection_context:
                raise _connection_error(
                    "The MCP connection is being opened or closed.", checked_renewal=checked
                )
            state = self._http_session
            opening: asyncio.Future[_RenewalResult] | None = self._opening
            failure: asyncio.Future[BaseException] | None = None
            if opening is None and state is not None and state.expired:
                if state.active:
                    raise _connection_error(
                        "Cannot renew the MCP session while requests are in flight.",
                        checked_renewal=checked,
                    )
                assert context is not None
                self._renewal = _Renewal() if checked else None
                if self._renewal is not None:
                    failure = asyncio.get_running_loop().create_future()
                    connect = self._renew_checked_connection(failure)
                else:
                    connect = self._open_connection(renewed=True)
                opening = self._opening = context.run(asyncio.create_task, connect)
                # A cancelled waiter must not cancel a sibling's renewal or lose its exception.
                opening.add_done_callback(self._renewal_done, context=context)
            if opening is None:
                break
            renewal = self._renewal
            if renewal is None:
                if checked:
                    opening = self._observe_unchecked_renewal(opening)
                await asyncio.wait({opening})
            else:
                await renewal.wait(opening, before_renewal)
                if renewal.abandoned and opening.cancelled():
                    # This new waiter arrived while a previous attempt unwound.
                    continue
            if opening.cancelled() or self._lifecycle.locked():
                raise _connection_error(
                    "The MCP connection closed during renewal.", checked_renewal=checked
                )
            result = opening.result()
            if not isinstance(result, _HttpSession):
                error = _connection_error(
                    result or "The shared MCP connection could not be renewed.",
                    checked_renewal=checked,
                )
                if failure is not None:
                    raise failure.result()
                if result is None:
                    raise asyncio.CancelledError
                raise error
            result.check(self._http_session, checked_renewal=checked)
            break
        return await super()._session_for_request()

    def _observe_session(
        self, factory: HttpClientFactory, state: _HttpSession, *, isolated: bool
    ) -> HttpClientFactory:
        pinned = any(
            name.lower() == "mcp-session-id" for name in (self.params.get("headers") or {})
        )
        if pinned and not isolated:
            return factory

        async def before_request(request: Any) -> None:
            # An auth handler can retry initialization and fail before receiving
            # a new response. The earlier challenge no longer describes the failure.
            if state.connection_status is not None and request.method == "POST":
                payload = _jsonrpc_message_payload(request)
                if payload and payload.get("method") == "initialize":
                    state.connection_status = None

        async def observe(response: Any) -> None:
            request = response.request
            if request.method != "POST":
                return
            if not isolated and state.session_id and response.status_code != 404:
                return
            payload = _jsonrpc_message_payload(request)
            if not payload or "id" not in payload or not isinstance(payload.get("method"), str):
                return
            # Observe discovery before application hooks can turn a rejection into a disconnect.
            if isolated and payload["method"] == "tools/list":
                state.list_status = response.status_code
            if state.renewed and payload["method"] == "initialize" and response.status_code >= 400:
                state.connection_status = response.status_code
            if pinned:
                return
            sent_id = request.headers.get("mcp-session-id")
            if payload["method"] == "initialize" and 200 <= response.status_code < 300:
                # A caller can also pin a session through its own factory or auth handler.
                if sent_id is None:
                    state.session_id = response.headers.get("mcp-session-id")
            elif (
                response.status_code == 404
                and state.session_id
                and sent_id == state.session_id
                and payload["method"] not in _V2_HANDSHAKE_REQUEST_METHODS
                and not state.expired
            ):
                state.expired = True
                if state is self._http_session:
                    self.invalidate_tools_cache()
                    self._tools_list = None

        def create_client(
            headers: dict[str, str] | None = None, timeout: Any = None, auth: Any = None
        ) -> Any:
            client = factory(headers=headers, timeout=timeout, auth=auth)
            if isinstance(client, MCP_HTTPX.AsyncClient):
                if state.before_connect is not None:
                    state.close_on_failure = client.aclose
                if state.renewed:
                    client.event_hooks.setdefault("request", []).insert(0, before_request)
                client.event_hooks.setdefault("response", []).insert(0, observe)
            return client

        return create_client

    def create_streams(
        self,
    ) -> AbstractAsyncContextManager[MCPStreamTransport]:
        """Create the streams for the server."""
        return self._create_streams(self._http_session if self.session is None else None)

    def _create_streams(
        self, state: _HttpSession | None, *, isolated: bool = False
    ) -> AbstractAsyncContextManager[MCPStreamTransport]:
        kwargs: dict[str, Any] = {
            "url": self.params["url"],
            "headers": self.params.get("headers", None),
            "timeout": self.params.get("timeout", 5),
            "sse_read_timeout": self.params.get("sse_read_timeout", 60 * 5),
            "terminate_on_close": self.params.get("terminate_on_close", True),
        }
        httpx_client_factory = self.params.get("httpx_client_factory")
        if state is not None:
            httpx_client_factory = self._observe_session(
                httpx_client_factory or _create_default_streamable_http_client,
                state,
                isolated=isolated,
            )
        if MCP_V2:
            if self.params.get("ignore_initialized_notification_failure", False):
                raise UserError(
                    "ignore_initialized_notification_failure is not supported with MCP Python "
                    "SDK v2 because its public transport API does not expose initialized-"
                    "notification failures. Leave it disabled or pin mcp<2."
                )
            _validate_v2_http_auth(self.params.get("auth"))
            on_session_id: Callable[[str], None] | None = None
            if not isolated and self.session is None:
                self._v2_session_id = None

                def capture_session_id(session_id: str) -> None:
                    self._v2_session_id = session_id

                on_session_id = capture_session_id
                self._get_session_id = lambda: self._v2_session_id
            return _streamablehttp_client_v2(
                **kwargs,
                httpx_client_factory=httpx_client_factory or _create_default_streamable_http_client,
                auth=self.params.get("auth"),
                on_session_id=on_session_id,
            )

        if self.params.get("ignore_initialized_notification_failure", False):
            return _streamablehttp_client_with_transport(
                **kwargs,
                httpx_client_factory=httpx_client_factory or _create_default_streamable_http_client,
                auth=self.params.get("auth"),
                transport_factory=_InitializedNotificationTolerantStreamableHTTPTransport,
            )
        kwargs["httpx_client_factory"] = (
            httpx_client_factory or _create_default_streamable_http_client
        )
        if "auth" in self.params:
            kwargs["auth"] = self.params["auth"]
        return cast(
            AbstractAsyncContextManager[MCPStreamTransport],
            _require_streamablehttp_client_v1()(**kwargs),
        )

    @asynccontextmanager
    async def _isolated_client_session(self, state: _HttpSession | None = None):
        read_timeout = _client_session_read_timeout(self.client_session_timeout_seconds)
        streams = (
            _connection_streams(state, lambda: self._create_streams(state, isolated=True))
            if state is not None
            else None
        )
        async with self._client_session_context(read_timeout, streams=streams) as session:
            yield session

    def _stop_tool_retry(self, state: _HttpSession | None, error: Exception) -> bool:
        if state is not None and (state.expired or state is not self._http_session):
            return True
        if isinstance(error, _IsolatedSessionRetryFailed) and error.expired:
            return True
        failure = error.__cause__ if isinstance(error, _IsolatedSessionRetryFailed) else error
        if isinstance(failure, _ToolCallListError):
            return not failure.retryable
        return state is not None and isinstance(failure, UserError)

    async def _call_tool_with_shared_session(
        self,
        state: _HttpSession | None,
        tool_name: str,
        arguments: dict[str, Any] | None,
        meta: dict[str, Any] | None = None,
        *,
        allow_isolated_retry: bool,
        retry: bool,
        owner: ClientSession | None,
    ) -> CallToolResult:
        if state is not None:
            state.check(self._http_session)
        # Ordinary retries select the live session at the start of each attempt.
        if owner is not None:
            self._require_checked_session(owner)
        session = owner if owner is not None else await super()._session_for_request()
        try:
            return await self._call_tool_with_session(
                session, tool_name, arguments, meta, retry=retry
            )
        except BaseException as exc:
            if state is not None and (state.expired or session is not self.session):
                raise
            # A single cancelled MCP request can signal a closed connection.
            # A group containing cancellation must reach the checked caller intact.
            if owner is not None and not isinstance(exc, Exception | asyncio.CancelledError):
                raise
            if allow_isolated_retry and _should_retry_in_isolated_session(exc):
                raise _SharedSessionRequestNeedsIsolation from exc
            raise

    async def _call_tool_with_isolated_retry(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None,
        meta: dict[str, Any] | None = None,
        *,
        allow_isolated_retry: bool,
        retry: bool,
        owner: ClientSession | None,
    ) -> tuple[CallToolResult, bool]:
        from ..run_internal.guardrails import bind_run_checks

        state = self._http_session
        call_state = (_mcp_invocation_tool, _mcp_call_check)
        request_task = asyncio.create_task(
            bind_run_checks(self._call_tool_with_shared_session, *call_state)(
                state,
                tool_name,
                arguments,
                meta,
                allow_isolated_retry=allow_isolated_retry,
                retry=retry,
                owner=owner,
            )
        )
        try:
            return await self._wait_for_tool_request(request_task), False
        except _SharedSessionRequestNeedsIsolation:
            # Release the failed request before a retry can raise.
            del request_task

        invocation = _mcp_invocation_tool.get()
        check_listing = (
            owner is not None
            or (invocation is not None and invocation.server is self)
            or (state is not None and state.renewed)
        )
        # Discovery can finish during teardown even when shared session renewal is disabled.
        isolated = _HttpSession() if state is not None or check_listing else None
        attempt = bind_run_checks(self._call_tool_on_isolated_session, *call_state)(
            state,
            tool_name,
            arguments,
            meta,
            isolated=isolated,
            check_listing=check_listing,
            owner=owner,
        )
        if isolated is not None and not MCP_V2:
            # A v1 transport failure can cancel its owning task. Keep the caller
            # outside that task so simultaneous external cancellation always wins.
            return await self._wait_for_tool_request(asyncio.create_task(attempt)), True
        return await attempt, True

    @staticmethod
    async def _wait_for_tool_request(request_task: asyncio.Task[CallToolResult]) -> CallToolResult:
        try:
            return await asyncio.shield(request_task)
        except asyncio.CancelledError:
            if not request_task.done():
                request_task.cancel()
            try:
                await request_task
            except BaseException:
                pass
            raise

    async def _call_tool_on_isolated_session(
        self,
        state: _HttpSession | None,
        tool_name: str,
        arguments: dict[str, Any] | None,
        meta: dict[str, Any] | None,
        *,
        isolated: _HttpSession | None,
        check_listing: bool,
        owner: ClientSession | None,
    ) -> CallToolResult:
        async def validate(_stage: _ConnectionStage = "transport") -> None:
            if owner is not None:
                await _check_mcp_dispatch(self, tool_name)
            if state is not None:
                state.check(self._http_session)
            if owner is not None:
                self._require_checked_session(owner)

        await validate()
        if owner is not None:
            from ..run_internal.guardrails import bind_run_checks

            assert isolated is not None
            isolated.before_connect = bind_run_checks(validate, _mcp_call_check)
        listing_tools = False
        exit_stack = AsyncExitStack()
        try:
            context = (
                self._isolated_client_session(isolated)
                if isolated is not None
                else self._isolated_client_session()
            )
            session = await exit_stack.enter_async_context(context)
            if state is not None:
                state.check(self._http_session)
            if owner is not None:
                self._require_checked_session(owner)
            tools = None
            generation = self._tools_cache_generation
            if check_listing:
                # Renewal, approval and the turn check share the same isolated listing.
                assert isolated is not None
                listing_tools = True
                tools = await self._list_session_tools(session, isolated=isolated)
                listing_tools = False
                if state is not None:
                    state.check(self._http_session)
                    self._check_renewed_tool(tool_name, arguments, tools)
            result = await self._call_tool_with_session(
                session,
                tool_name,
                arguments,
                meta,
                retry=True,
                isolated=True,
                isolated_tools=tools,
                owner=owner,
                generation=generation,
            )
        except BaseException as exc:
            # Decide about replay only after teardown. A secondary close error must
            # not replace an expired request or a rejected tool definition.
            failure = exc
            try:
                with _isolate_retry_cancellation(exc, checked=owner is not None):
                    await exit_stack.aclose()
            except Exception as close_error:
                # A page waiter may see only a disconnect when a response hook rejects discovery.
                # The owner's failure must also be transient to allow another attempt.
                if isolated is None:
                    if not isinstance(exc, _MCPDispatchRejected):
                        raise
                elif isinstance(exc, _ToolCallListError) and exc.retryable:
                    failure = self._tool_call_list_error(close_error)
                elif not MCP_V2 and isinstance(exc, asyncio.CancelledError):
                    # A v1 POST failure can cancel its owning task before reporting the error.
                    if listing_tools:
                        failure = self._tool_call_list_error(close_error)
                    elif self._extract_http_errors_from_exception(close_error):
                        raise _IsolatedSessionRetryFailed(expired=isolated.expired) from close_error
                    else:
                        # Keep application exceptions out of the transport diagnostic.
                        diagnostic = " (HTTP error 404)" if isolated.expired else ""
                        self._raise_mapped_transport_error(
                            UserError(f"Isolated MCP request failed{diagnostic}."), None
                        )
            if isinstance(
                failure, asyncio.CancelledError | _MCPToolDefinitionError | _MCPDispatchRejected
            ) or (owner is not None and not isinstance(failure, Exception)):
                raise
            # A timed-out page can still receive a response while the transport closes.
            # Only now is its HTTP status final, even if an application hook raised.
            if isolated is not None and isinstance(failure, _ToolCallListError):
                status = isolated.list_status
                if status is not None and status >= 400:
                    failure = _ToolCallListError(
                        f"Failed to list tools on MCP server '{self._error_name}': "
                        f"HTTP error {status}",
                        retryable=status >= 500,
                    )
            raise _IsolatedSessionRetryFailed(
                expired=isolated is not None and isolated.expired
            ) from failure
        try:
            await exit_stack.aclose()
        except Exception:
            if self._approval_digest_for_call(tool_name) is None:
                raise
            # The approved call already completed. A cleanup error must not trigger another send.
            _log_cleanup_transport_warning(
                "Failed to close the isolated MCP session after the tool returned a result."
            )
        return result

    async def _call_tool_with_server_retries(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None,
        meta: dict[str, Any] | None,
    ) -> CallToolResult:
        async def validate() -> None:
            await _check_mcp_dispatch(self, tool_name)

        checked = _current_mcp_call_check(self, tool_name) is not None
        session = await self._session_for_request(before_renewal=validate if checked else None)
        state = self._http_session
        # A checked call and its isolated retries belong to this connection.
        owner = session if checked else None
        approved_call = self._approval_digest_for_call(tool_name) is not None
        if state is not None and state.renewed:
            if self._cache_dirty:
                await self._list_tools(session, None, None, apply_filter=False)
            state.check(self._http_session)

        transport_error: UserError | None = None
        transport_cause: Exception | None = None
        try:
            if state is None or not state.renewed:
                self._validate_required_parameters(tool_name=tool_name, arguments=arguments)
            retries_used = 0
            # `retries_used` measures the retry budget, not elapsed backoffs: it is
            # deliberately not advanced while `max_retry_attempts` is -1, and a single
            # isolated-session retry charges it twice. Count backoffs separately so the
            # delay follows the configured schedule in both cases.
            backoffs_taken = 0
            first_attempt = True
            while True:
                if state is not None:
                    state.check(self._http_session)
                if not first_attempt and self.max_retry_attempts != -1:
                    retries_used += 1
                # A failed approved call can already have performed its action. Neither a
                # protocol error nor a timeout proves non-delivery, including on custom streams.
                allow_isolated_retry = not approved_call and (
                    self.max_retry_attempts == -1 or retries_used < self.max_retry_attempts
                )
                try:
                    result, used_isolated_retry = await self._call_tool_with_isolated_retry(
                        tool_name,
                        arguments,
                        meta,
                        allow_isolated_retry=allow_isolated_retry,
                        retry=not first_attempt,
                        owner=owner,
                    )
                    if used_isolated_retry and self.max_retry_attempts != -1:
                        retries_used += 1
                    return result
                except (_MCPToolDefinitionError, _MCPDispatchRejected):
                    raise
                except Exception as error:
                    if approved_call:
                        logger.warning(_MCP_TOOL_DELIVERY_UNCERTAIN)
                        raise
                    if isinstance(error, _IsolatedSessionRetryFailed):
                        retries_used += 1
                    if (
                        self.session is None
                        or self._stop_tool_retry(state, error)
                        or (
                            self.max_retry_attempts != -1
                            and retries_used >= self.max_retry_attempts
                        )
                    ):
                        if (
                            isinstance(error, _IsolatedSessionRetryFailed)
                            and error.__cause__ is not None
                        ):
                            if isinstance(error.__cause__, _ToolCallListError):
                                self._raise_mapped_transport_error(error.__cause__, None)
                            raise error.__cause__ from error
                        raise
                    backoff = self._retry_backoff_seconds(backoffs_taken)
                    backoffs_taken += 1
                    with _isolate_retry_cancellation(error, checked=owner is not None):
                        await asyncio.sleep(backoff)
                first_attempt = False
        except mcp_compat.HTTP_STATUS_ERROR_TYPES as e:
            status_code = http_status_code(e)
            transport_error = UserError(
                f"Failed to call tool '{tool_name}' on MCP server '{self._error_name}': "
                f"HTTP error {status_code}"
            )
            transport_cause = _safe_transport_cause(e)
        except mcp_compat.HTTP_REQUEST_ERROR_TYPES as e:
            transport_cause = _safe_transport_cause(e)
            if transport_cause is not None and not is_http_connect_error(e):
                raise
            if is_http_connect_error(e):
                transport_error = UserError(
                    f"Failed to call tool '{tool_name}' on MCP server '{self._error_name}': "
                    "Connection lost. The server may have disconnected."
                )
            elif is_http_timeout_error(e):
                transport_error = UserError(
                    f"Failed to call tool '{tool_name}' on MCP server '{self._error_name}': "
                    "Connection timeout."
                )
            else:
                transport_error = UserError(
                    f"Failed to call tool '{tool_name}' on MCP server '{self._error_name}': "
                    "Request failed."
                )
        except BaseExceptionGroup as e:
            if owner is not None:
                # The checked request mapper preserves cancellation siblings.
                raise
            http_errors = self._extract_http_errors_from_exception(e)
            if not http_errors:
                raise

            unsafe_http_error = _first_unretainable_transport_error(http_errors)
            http_error = unsafe_http_error or http_errors[0]
            transport_cause = _safe_transport_cause(http_error)
            if is_http_status_error(http_error):
                status_code = http_status_code(http_error)
                transport_error = UserError(
                    f"Failed to call tool '{tool_name}' on MCP server '{self._error_name}': "
                    f"HTTP error {status_code}"
                )
            elif is_http_connect_error(http_error):
                transport_error = UserError(
                    f"Failed to call tool '{tool_name}' on MCP server '{self._error_name}': "
                    "Connection lost. The server may have disconnected."
                )
            elif is_http_timeout_error(http_error):
                transport_error = UserError(
                    f"Failed to call tool '{tool_name}' on MCP server '{self._error_name}': "
                    "Connection timeout."
                )
            elif is_http_request_error(http_error):
                if transport_cause is not None:
                    raise
                transport_error = UserError(
                    f"Failed to call tool '{tool_name}' on MCP server '{self._error_name}': "
                    "Request failed."
                )
            else:
                raise
            if transport_cause is None:
                http_errors.clear()
                del http_error
                del unsafe_http_error

        assert transport_error is not None
        self._raise_mapped_transport_error(transport_error, transport_cause)

    @property
    def name(self) -> str:
        """A readable name for the server."""
        return self._name

    @property
    def session_id(self) -> str | None:
        """The legacy MCP session ID assigned by the server, if one is available.

        MCP 2026-07-28 does not use protocol sessions, so this property returns None for a
        modern connection. It also returns None before connection or when a legacy server does
        not issue a session ID. A legacy session ID is stable for this instance's connection and
        can be passed through the Mcp-Session-Id request header when reconnecting to a server that
        supports legacy session resumption.

        Example::

            async with MCPServerStreamableHttp(params={"url": url}) as server:
                session_id = server.session_id

            # In a new worker / process:
            async with MCPServerStreamableHttp(
                params={"url": url, "headers": {"Mcp-Session-Id": session_id}}
            ) as server:
                # Resumes the same server-side session.
                ...
        """
        if self._get_session_id is None:
            return None
        return self._get_session_id()
