from __future__ import annotations

import asyncio
import sys
import traceback
from collections.abc import AsyncGenerator, Iterator, Sequence
from concurrent.futures import CancelledError as FutureCancelledError
from contextlib import (
    AbstractContextManager,
    ExitStack,
    aclosing,
    closing,
    contextmanager,
    nullcontext,
)
from dataclasses import dataclass
from types import FrameType, TracebackType
from typing import TYPE_CHECKING, Any, Literal, Protocol, TypeVar

import httpx2
from openai import APIError

from .._httpx_compat import is_legacy_httpx_instance, legacy_httpx_types
from ..exceptions import (
    _ERROR_LINKS,
    AgentsException,
    UserError,
    _detach_data_redacted_error_traceback,
    _is_error_data_redacted,
    _mark_error_data_redacted,
    _protect_checked_error,
    _raise_preserving_context,
    _walk_checked_errors,
)
from ..model_settings import ModelSettings
from ..tracing.scope import Scope
from ..usage import Usage, model_usage_to_span_usage
from ..util._asyncio_tasks import _RequestContext, _RunVar

if TYPE_CHECKING:
    from ..tracing.span_data import GenerationSpanData, ResponseSpanData
    from ..tracing.spans import Span, TSpanData
    from .interface import Model

T = TypeVar("T")


class _ModelResponseCheck(Protocol):
    """One attempt can report usage before the transport finishes."""

    usage: Usage | None
    retry_blocked: bool
    websocket_response_started: bool
    response_completed: bool

    async def before_send(self) -> None:
        """Recheck permission just before the adapter sends this request."""

    def check_stream_id(self, event: object) -> None:
        """Reject a stream that switches response IDs."""

    def protect_http_error(self, error: BaseException, requests: tuple[object, ...]) -> None:
        """Redact errors for this request without replacing unrelated application errors."""

    def __call__(self, response: object, /) -> None:
        """Validate the response and record any usage the provider reports."""


@dataclass
class _ModelRun:
    owner: object
    request: tuple[ModelSettings, _ModelResponseCheck] | None = None


_MODEL_RUN: _RunVar[_ModelRun | None] = _RunVar("model_run", default=None)


class _CheckedModelError(AgentsException):
    """A response check can reject a request that still incurred token usage."""

    _terminal_usage: Usage | None = None
    _response_terminal_event = False
    _suggests_retry = False


@contextmanager
def model_run_context(owner: object) -> Iterator[None]:
    run = _ModelRun(owner)
    token = _MODEL_RUN.set(run)
    try:
        yield
    finally:
        # Tasks spawned by a callback may keep a copy of this context after the run.
        run.request = None
        _MODEL_RUN.reset(token)


def get_model_run_owner() -> object | None:
    run = _MODEL_RUN.get()
    return run.owner if run is not None else None


def set_model_response_check(settings: ModelSettings, check: _ModelResponseCheck) -> None:
    """Bind validation to one request without modifying reusable model settings."""
    run = _MODEL_RUN.get()
    if run is None:
        raise RuntimeError("Response checks require an active model run.")
    run.request = (settings, check)


def get_model_response_check(settings: ModelSettings) -> _ModelResponseCheck | None:
    run = _MODEL_RUN.get()
    if run is None or run.request is None or run.request[0] is not settings:
        return None
    return run.request[1]


def check_forwarded_model(model: Model, settings: ModelSettings) -> None:
    """A wrapper may have selected a different adapter after the runner checked it."""
    with _RequestContext.resume(settings):
        if (check := get_model_response_check(settings)) is None:
            return
        try:
            model._validate_checked_request()
        except ValueError as error:
            check.retry_blocked = True
            _mark_error_data_redacted(error)
            raise


def forward_model_request() -> AbstractContextManager[Any]:
    """Keep the request's retry policy and validator together while the adapter runs."""
    run = _MODEL_RUN.get()
    if run is None or run.request is None:
        return nullcontext()
    return closing(_RequestContext(run.request[0]))


async def check_model_send(settings: ModelSettings) -> None:
    """A wrapper may have waited or stopped since the runner admitted this attempt."""
    _RequestContext.require_open()
    if (check := get_model_response_check(settings)) is not None:
        await check.before_send()
        _RequestContext.require_open()


def model_stream_span(
    first_pull: ExitStack, settings: ModelSettings, span: Span[TSpanData]
) -> AbstractContextManager[Span[TSpanData]]:
    first_pull.enter_context(_RequestContext.resume(settings))
    if get_model_response_check(settings) is None:
        return span
    return _checked_stream_span(first_pull, span)


@contextmanager
def _checked_stream_span(first_pull: ExitStack, span: Span[TSpanData]) -> Iterator[Span[TSpanData]]:
    # A consumer may await each event in a different task. Finish the span
    # with the stream, but restore task-local state before the first yield.
    span.start()
    try:
        first_pull.callback(Scope.reset_current_span, Scope.set_current_span(span))
        yield span
    finally:
        span.finish()


_CREDENTIAL_CALLBACKS = ("_prepare_options", "_prepare_request", "_refresh_api_key")


def _response_requests(response: Any) -> list[object]:
    requests: list[object] = []
    for hop in (*response.history, response):
        try:
            requests.append(hop.request)
        except RuntimeError:
            # A custom client can construct a response without a request.
            continue
    return requests


def matches_model_request(candidate: object, requests: Sequence[object]) -> bool:
    """Follow a forwarded request without comparing its URL or body by value."""
    for request in requests:
        if candidate is request or (
            (stream := getattr(request, "stream", None)) is not None
            and stream is getattr(candidate, "stream", None)
        ):
            return True
        # HTTPX shallow copies drop the stream but keep the URL and buffered body.
        if (
            (url := getattr(request, "url", None)) is not None
            and url is getattr(candidate, "url", None)
            and (body := getattr(request, "_content", None)) is not None
            and body is getattr(candidate, "_content", None)
        ):
            return True
    return False


def traceback_has_model_request(error: BaseException, requests: Sequence[object]) -> bool:
    """A relay task's callback frame can outlive its HTTPX caller."""
    request_types: tuple[type[Any], ...] = (httpx2.Request, *legacy_httpx_types("Request"))
    response_types: tuple[type[Any], ...] = (httpx2.Response, *legacy_httpx_types("Response"))
    for frame, _ in traceback.walk_tb(error.__traceback__):
        for value in frame.f_locals.values():
            if issubclass(type(value), request_types) and matches_model_request(value, requests):
                return True
            if issubclass(type(value), response_types) and any(
                matches_model_request(hop, requests) for hop in _response_requests(value)
            ):
                return True
    return False


def _send_chains(
    frames: Iterator[tuple[FrameType, int]],
) -> list[tuple[Sequence[object], list[object]]]:
    """Collect each send's starting request and the hops that belong to it."""
    response_types: tuple[type[Any], ...] = (httpx2.Response, *legacy_httpx_types("Response"))
    chains: list[tuple[Sequence[object], list[object]]] = []
    requests: list[object] | None = None
    for frame, _ in frames:
        module = frame.f_globals.get("__name__")
        name = frame.f_code.co_name
        if type(module) is not str or (module == "openai._base_client" and name == "_send_request"):
            break
        state = frame.f_locals
        if (
            module in ("httpx2._client", "httpx._client")
            and name in ("send", "_send_handling_auth", "_send_handling_redirects")
            and (client := sys.modules.get(module)) is not None
            and vars(client) is frame.f_globals
        ):
            request = state.get("request")
            if name == "send":
                if request is None:
                    break
                requests = []
                chains.append(((request,), requests))
            if requests is not None:
                # Auth can replace the request. Response hooks run before
                # HTTPX attaches the history to the current response.
                if request is not None:
                    requests.append(request)
                if name == "_send_handling_redirects":
                    requests.extend(hop.request for hop in state.get("history", ()))
                if (response := state.get("response")) is not None:
                    requests.extend(_response_requests(response))
            continue

        # A helper can raise on the final GET after HTTPX has returned.
        for value in state.values():
            if issubclass(type(value), response_types) and value.history:
                hops = _response_requests(value)
                chains.append((hops, hops))
    return chains


def client_stream_response(frame: FrameType) -> Any:
    """The initial read and a second close refer to the same response."""
    if frame.f_globals.get("__name__") == "openai._streaming":
        if frame.f_code.co_name == "__stream__":
            return frame.f_locals.get("response")
        if frame.f_code.co_name in ("close", "aclose"):
            return getattr(frame.f_locals.get("self"), "response", None)
    return None


def _send_requests(error: BaseException, *, interrupted: bool = False) -> list[object]:
    """Start at the native model request, never a callback's separate client."""
    frames = traceback.walk_tb(error.__traceback__)
    for frame, _ in frames:
        module = frame.f_globals.get("__name__")
        name = frame.f_code.co_name
        if type(module) is not str or (
            module.startswith("openai.") and name in _CREDENTIAL_CALLBACKS
        ):
            break
        if module == "openai._base_client" and name == "_send_request":
            if (request := frame.f_locals.get("request")) is None:
                break
            chains = _send_chains(frames)
            for member, _, _ in _walk_checked_errors(error):
                if member is not error:
                    chains.extend(_send_chains(traceback.walk_tb(member.__traceback__)))
            # A child task can fail on a redirect before we visit the parent
            # that authenticated its request. An error can have several parents.
            requests: list[object] = [request]
            while chains:
                pending = []
                for starts, hops in chains:
                    if any(matches_model_request(start, requests) for start in starts):
                        requests.extend(hops)
                    else:
                        pending.append((starts, hops))
                if len(pending) == len(chains):
                    break
                chains = pending
            return requests
        # A streamed body can be read or closed after send has returned.
        if interrupted and (response := client_stream_response(frame)) is not None:
            return _response_requests(response)
    return []


def _check_http_error(error: BaseException, check: _ModelResponseCheck) -> bool:
    requests = _send_requests(error)
    if requests:
        check.protect_http_error(error, tuple(requests))
    return bool(requests)


def _client_frames(error: BaseException) -> Iterator[FrameType]:
    """Stop at the first callback so it cannot claim a separate client request."""
    active = False
    for frame, _ in traceback.walk_tb(error.__traceback__):
        if frame.f_globals.get("__name__") == "openai._base_client" and frame.f_code.co_name in (
            "request",
            "_request_with_retries",
            "_build_request",
            "_process_response",
        ):
            active = True
            yield frame
        elif active:
            return


def _protect_client_error(failure: BaseException, check: _ModelResponseCheck) -> None:
    """Retry processing and client callbacks can fail after send has unwound."""
    requests = _send_requests(failure, interrupted=True)
    frames = set(_client_frames(failure))
    if frames:
        for member, _, _ in _walk_checked_errors(failure):
            for link in _ERROR_LINKS:
                error = link.__get__(member, type(member))
                origin = error.__traceback__ if error is not None else None
                if origin is None or origin.tb_frame not in frames:
                    continue
                requests.extend(_send_requests(error))
                # Both the retry callback and the completion callback can stop.
                for frame in _client_frames(error):
                    frames.add(frame)
                    # A decoding failure can hold the body without a request.
                    if frame.f_code.co_name in (
                        "_process_response",
                        "_build_request",
                    ) and not isinstance(error, APIError):
                        link.__set__(member, None)
    for frame in frames:
        if (request := frame.f_locals.get("request")) is not None:
            requests.append(request)
        if (response := frame.f_locals.get("response")) is not None:
            requests.extend(_response_requests(response))
    if requests:
        check.protect_http_error(failure, tuple(requests))


def _failure_phase(
    error: Exception, *, websocket: bool = False
) -> Literal["request", "response"] | None:
    # Credential callbacks can use the same HTTP and JSON libraries as the
    # client. Check the phase that raised, without inspecting request locals.
    client = False
    origin = None
    for frame, _ in traceback.walk_tb(error.__traceback__):
        origin = frame
        module = frame.f_globals.get("__name__")
        if type(module) is not str:
            client = False
            continue
        name = frame.f_code.co_name
        if module == "openai._streaming" and name == "__stream__":
            # Errors reading or closing a client stream can retain the entire request.
            return "response"
        if module.startswith("openai.") and name in _CREDENTIAL_CALLBACKS:
            return None
        if module == "openai._utils._transform" or (
            module == "openai._base_client" and name == "_build_request"
        ):
            # Client transforms and HTTP encoders can retain the complete input.
            return "request"
        if module in ("httpx2._models", "httpx._models") and name in ("aiter_bytes", "aclose"):
            return "response"
        # Body decoding and client model construction can raise plain Python
        # errors before the adapter gets a parsed response or stream event.
        if (
            client
            and module.startswith(("openai.", "httpx2.", "httpx."))
            and name in ("json", "text", "_process_response_data")
        ):
            return "response"
        client = module.startswith("openai.")
    # The SSE decoder converts bytes to text before it attempts JSON.
    if (
        websocket
        or isinstance(error, (APIError, httpx2.RequestError))
        or is_legacy_httpx_instance(error, "RequestError")
        or (client and isinstance(error, UnicodeDecodeError))
    ):
        return "response"
    if (
        origin is not None
        # Argument binding and format validation can fail in the client
        # before the transport builds a request.
        and (client or origin.f_globals.get("__package__") == __package__)
        and isinstance(error, (UserError, TypeError, ValueError, LookupError, AttributeError))
    ):
        return "request"
    return None


def _primary_stream_error(error: Exception) -> Exception:
    # The client closes its SSE stream in a finally block. Cleanup can
    # raise several times and supply unrelated explicit causes. Follow
    # the implicit context only within the same client stream invocation.
    if error.__context__ is not None:
        for frame, _ in traceback.walk_tb(error.__traceback__):
            if (
                frame.f_globals.get("__name__") != "openai._streaming"
                or frame.f_code.co_name != "__stream__"
            ):
                continue
            primary: BaseException | None = error.__context__
            seen = {id(error)}
            while primary is not None and id(primary) not in seen:
                seen.add(id(primary))
                origin = primary.__traceback__
                if (
                    origin is not None
                    and origin.tb_frame is frame
                    and isinstance(primary, Exception)
                ):
                    return primary
                primary = primary.__context__
    return error


def model_response_checks(
    settings: ModelSettings, span: Span[GenerationSpanData] | Span[ResponseSpanData]
) -> AbstractContextManager[_ModelResponseCheck | None]:
    """Check transport errors before retry hooks and account for rejected output."""
    check = get_model_response_check(settings)
    return nullcontext() if check is None else _CheckedResponse(check, span)


def _client_cancelled(error: Exception) -> bool:
    # Ignore unrelated errors being handled by a caller. A timeout can
    # explicitly chain the task cancellation that implemented its deadline.
    for member, children, _ in _walk_checked_errors(error, include_context=False):
        if isinstance(member, FutureCancelledError):
            return True
        if any(isinstance(child, asyncio.CancelledError) for child in children):
            return True
        if not isinstance(member, asyncio.TimeoutError) and isinstance(
            member.__cause__, asyncio.CancelledError
        ):
            return True
    return False


@dataclass
class _CheckedResponse:
    check: _ModelResponseCheck
    span: Span[GenerationSpanData] | Span[ResponseSpanData]

    def __enter__(self) -> _ModelResponseCheck:
        return self.check

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        error: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        try:
            if error is None:
                return
            _check_model_failure(error, self.check)
        except BaseException as replacement:
            error = replacement
        finally:
            if self.check.usage is not None and self.span.span_data.usage is None:
                self.span.span_data.usage = model_usage_to_span_usage(self.check.usage)

        # A wrapper can catch or group the failure before the runner sees it.
        # A generator context manager would keep the original error in its frame.
        del self, tb
        _detach_data_redacted_error_traceback(error)
        _protect_checked_error(error)
        _raise_preserving_context(error)


def _check_model_failure(error: BaseException, check: _ModelResponseCheck) -> None:
    if not isinstance(error, Exception) or _client_cancelled(error):
        if isinstance(error, Exception):
            check.retry_blocked = True
        _protect_client_error(error, check)
        return
    if check.retry_blocked:
        return
    failure = _primary_stream_error(error)
    # A hook can call another OpenAI client. An APIError from that
    # request belongs to the application, even at the same endpoint.
    if isinstance(failure, APIError) and _check_http_error(failure, check):
        return
    phase = _failure_phase(failure)
    if phase == "response":
        check(failure)
    elif phase == "request":
        safe = UserError(
            "The SDK could not prepare the model request. Check inputs, tools and settings."
        )
        _mark_error_data_redacted(safe)
        raise safe from None
    else:
        _protect_client_error(error, check)


def _stream_close_follows_rejection(error: Exception) -> bool:
    """Keep a checked rejection primary so cleanup cannot expose its traceback."""
    primary = error.__context__
    # Some transports retry close after the client failed to close its own stream.
    return primary is not None and (
        _is_error_data_redacted(primary)
        or (
            isinstance(primary, Exception)
            and _failure_phase(_primary_stream_error(primary)) == "response"
        )
    )


async def model_run_context_stream(
    stream: AsyncGenerator[T, None],
    owner: object,
) -> AsyncGenerator[T, None]:
    # `aclosing` forwards an early `aclose()` on this generator to the delegate, so the
    # delegate's cleanup runs deterministically instead of waiting for garbage collection.
    with model_run_context(owner):
        async with aclosing(stream):
            async for item in stream:
                yield item
