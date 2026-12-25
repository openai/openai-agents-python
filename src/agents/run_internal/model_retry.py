from __future__ import annotations

import asyncio
import random
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from inspect import isawaitable
from typing import TYPE_CHECKING, Any, NoReturn

import httpx2
from openai import APIConnectionError, APITimeoutError, BadRequestError

from .._httpx_compat import is_legacy_httpx_instance
from ..exceptions import ModelBehaviorError, ModelTimeoutError
from ..items import ModelResponse, TResponseStreamEvent, _StreamResponseControl
from ..logger import log_model_action_debug, logger
from ..model_settings import ModelSettings
from ..models._retry_runtime import (
    get_error_code as _get_error_code,
    get_request_id as _get_request_id,
    get_retry_after as _get_retry_after,
    get_status_code as _get_status_code,
    iter_error_chain as _iter_error_chain,
    provider_managed_retries_disabled,
    retry_error_chain,
    websocket_pre_event_retries_disabled,
)
from ..retry import (
    ModelRetryAdvice,
    ModelRetryAdviceRequest,
    ModelRetryBackoffInput,
    ModelRetryNormalizedError,
    ModelRetrySettings,
    RetryDecision,
    RetryPolicy,
    RetryPolicyContext,
    _coerce_backoff_settings,
    _evaluate_policy,
    retry_policy_retries_safe_transport_errors,
)
from ..tracing.provider import _notify_model_call_end
from ..usage import (
    RequestUsage,
    Usage,
    _requests_for_response_without_usage,
    _response_usage_to_usage,
)
from ..util._error_tracing import mark_model_timeout_task
from .run_cancellation import (
    _create_callback_task,
    _invoke_if_active,
    _raise_if_stopped,
    _recovery_stopped,
    _stop_source,
    _stop_task,
)

if TYPE_CHECKING:
    from .live_input import RemoteConsumer

GetResponseCallable = Callable[[], Awaitable[ModelResponse]]
GetStreamCallable = Callable[[], AsyncIterator[TResponseStreamEvent]]
RewindCallable = Callable[[], Awaitable[None]]
GetRetryAdviceCallable = Callable[[ModelRetryAdviceRequest], ModelRetryAdvice | None]
_StreamPull = asyncio.Future[TResponseStreamEvent | BaseException | None]
_GetSteer = Callable[[ModelSettings | None], asyncio.Future[None] | None]

DEFAULT_INITIAL_DELAY_SECONDS = 0.25
DEFAULT_MAX_DELAY_SECONDS = 2.0
DEFAULT_BACKOFF_MULTIPLIER = 2.0
DEFAULT_BACKOFF_JITTER = True
COMPATIBILITY_CONVERSATION_LOCKED_RETRIES = 3
_RETRY_SAFE_STREAM_EVENT_TYPES = frozenset({"response.created", "response.in_progress"})
_NETWORK_ERROR_TYPES = (
    httpx2.ConnectError,
    httpx2.ReadError,
    httpx2.RemoteProtocolError,
    httpx2.TimeoutException,
    httpx2.WriteError,
)
_LEGACY_NETWORK_ERROR_TYPE_NAMES = (
    "ConnectError",
    "ReadError",
    "RemoteProtocolError",
    "TimeoutException",
    "WriteError",
)


class _ModelSteered(BaseException):
    """Return control to the runner without triggering provider error handling."""

    def __init__(self, *, dispatched: bool = False) -> None:
        self.dispatched = dispatched


class _TurnSteering:
    """Count requests at the runner's dispatch boundary across retries of one turn."""

    def __init__(
        self,
        get_signal: _GetSteer | None,
        on_dispatch: Callable[[bool], None] | None,
        *,
        remote_consumer: RemoteConsumer | None = None,
    ) -> None:
        self._remote_consumer = remote_consumer
        self.get_signal = get_signal
        self._on_dispatch = on_dispatch
        self._attempt: _AttemptSteering | None = None
        self.requests = 0

    async def attempt(self, *, retry: bool) -> _AttemptSteering | None:
        # A retry policy can commit a correction before a watcher receives a wakeup.
        # Refresh after backoff and outside the provider error handler in both modes.
        if retry and self._remote_consumer is not None:
            _raise_if_stopped()
            signal = self.get_signal(None) if self.get_signal is not None else None
            await self._remote_consumer.watch(enabled=signal is not None)
            _raise_if_stopped()
        # When interruption is unsafe, count sends without starting a steering task.
        self._attempt = _AttemptSteering(self.get_signal) if self.get_signal is not None else None
        return self._attempt

    def dispatch(self, settings: ModelSettings, dispatched: bool) -> None:
        # The socket may have become writable in the same tick as a correction.
        if self._attempt is not None:
            self._attempt.check(settings)
        if self._on_dispatch is not None:
            self._on_dispatch(dispatched)
        self.requests += 1

    def interrupt(self, reported_usage: dict[int, Usage] | None) -> NoReturn:
        # A dispatched request can be billed even if it never reports tokens.
        if reported_usage is not None:
            for request in range(1, self.requests + 1):
                reported_usage.setdefault(request, Usage(requests=1))
        _raise_if_stopped()
        raise _ModelSteered(dispatched=self.requests > 0) from None


class _AttemptSteering:
    """Decide whether a request can be interrupted in the task that sends it."""

    def __init__(self, get_steer: _GetSteer) -> None:
        self._get_steer = get_steer
        self.ready: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self.signal: asyncio.Future[None] | None = None

    def start(self) -> None:
        # A hook or retry may have enabled remote work. A correction may also have
        # arrived between scheduling this task and its first chance to run.
        try:
            self.check(None)
        finally:
            self.ready.set_result(None)

    def check(self, settings: ModelSettings | None) -> None:
        self.signal = self._get_steer(settings)
        if self.signal is not None and self.signal.done():
            raise _ModelSteered


class _StreamAttemptSkipped(Exception):
    """The runner declined to start the model stream before provider retry handling applies."""

    def __init__(self, reason: Exception) -> None:
        super().__init__(reason)
        self.reason = reason


def _is_conversation_locked_error(error: Exception) -> bool:
    return (
        isinstance(error, BadRequestError) and getattr(error, "code", "") == "conversation_locked"
    )


def _is_abort_like_error(error: Exception) -> bool:
    if isinstance(error, ModelTimeoutError):
        return False

    if isinstance(error, asyncio.CancelledError):
        return True

    for candidate in _iter_error_chain(error):
        if isinstance(candidate, asyncio.CancelledError):
            return True
        if candidate.__class__.__name__ in {"AbortError", "CancelledError"}:
            return True

    return False


def _is_network_like_error(errors: tuple[Exception, ...]) -> bool:
    error = errors[0]
    if isinstance(error, APIConnectionError | APITimeoutError | TimeoutError):
        return True

    if isinstance(error, _NETWORK_ERROR_TYPES):
        return True

    for candidate in errors:
        if isinstance(candidate, _NETWORK_ERROR_TYPES):
            return True
        if is_legacy_httpx_instance(candidate, *_LEGACY_NETWORK_ERROR_TYPE_NAMES):
            return True
        if candidate.__class__.__module__.startswith(
            "websockets"
        ) and candidate.__class__.__name__.startswith("ConnectionClosed"):
            return True

    message = str(error).lower()
    return (
        "connection error" in message
        or "network error" in message
        or "socket hang up" in message
        or "connection closed" in message
    )


def _normalize_retry_error(
    error: Exception,
    provider_advice: ModelRetryAdvice | None,
    *,
    has_hosted_mcp: bool,
) -> ModelRetryNormalizedError:
    errors = retry_error_chain(error, has_hosted_mcp=has_hosted_mcp)
    normalized = ModelRetryNormalizedError(
        status_code=_get_status_code(errors),
        error_code=_get_error_code(errors),
        message=str(error),
        request_id=_get_request_id(errors),
        retry_after=_get_retry_after(errors),
        # Abort evidence remains a veto even when retry metadata excludes implicit context.
        is_abort=_is_abort_like_error(error),
        is_network_error=_is_network_like_error(errors),
        is_timeout=any(
            isinstance(candidate, APITimeoutError | TimeoutError | ModelTimeoutError)
            for candidate in errors
        ),
    )

    if provider_advice is not None:
        if provider_advice.retry_after is not None:
            normalized.retry_after = provider_advice.retry_after
        if provider_advice.normalized is not None:
            override = provider_advice.normalized
            for field_name in (
                "status_code",
                "error_code",
                "message",
                "request_id",
                "retry_after",
                "is_network_error",
                "is_timeout",
            ):
                if field_name in getattr(override, "_explicit_fields", ()):
                    override_value = getattr(override, field_name)
                    setattr(normalized, field_name, override_value)
            if "is_abort" in getattr(override, "_explicit_fields", ()):
                # Provider normalization may add abort evidence but cannot clear an abort
                # inferred from the raw exception.
                normalized.is_abort = normalized.is_abort or override.is_abort

    return normalized


def _default_retry_delay(
    attempt: int,
    backoff: ModelRetryBackoffInput | None,
) -> float:
    backoff = _coerce_backoff_settings(backoff)
    initial_delay = (
        backoff.initial_delay
        if backoff is not None and backoff.initial_delay is not None
        else DEFAULT_INITIAL_DELAY_SECONDS
    )
    max_delay = (
        backoff.max_delay
        if backoff is not None and backoff.max_delay is not None
        else DEFAULT_MAX_DELAY_SECONDS
    )
    multiplier = (
        backoff.multiplier
        if backoff is not None and backoff.multiplier is not None
        else DEFAULT_BACKOFF_MULTIPLIER
    )
    use_jitter = (
        backoff.jitter
        if backoff is not None and backoff.jitter is not None
        else DEFAULT_BACKOFF_JITTER
    )

    base = min(initial_delay * (multiplier ** max(attempt - 1, 0)), max_delay)
    if not use_jitter:
        return base
    return min(max(base * (0.875 + random.random() * 0.25), 0.0), max_delay)


async def _sleep_for_retry(
    delay: float,
    steer: asyncio.Future[None] | None,
    turn_steering: _TurnSteering | None,
    reported_usage: dict[int, Usage] | None,
) -> None:
    if delay <= 0:
        return
    _raise_if_stopped()
    if steer is None or turn_steering is None or turn_steering.get_signal is None:
        await asyncio.sleep(delay)
        return

    loop = asyncio.get_running_loop()
    deadline = loop.time() + delay
    done, _ = await asyncio.wait({steer}, timeout=delay)
    if not done:
        return
    # A policy may have enabled remote work. Only a superseded retry can skip the delay.
    if turn_steering.get_signal(None) is not None:
        turn_steering.interrupt(reported_usage)
    await asyncio.sleep(max(0.0, deadline - loop.time()))


async def _await_cleanup_ignoring_cancellation(
    cleanup_task: asyncio.Task[None],
) -> None:
    """Finish cooperative cleanup before restoring an already-received parent cancellation."""
    while True:
        try:
            return await asyncio.shield(cleanup_task)
        except asyncio.CancelledError:
            if cleanup_task.done():
                return cleanup_task.result()


async def _cancel_and_drain_model_attempt_task(
    task: asyncio.Future[Any],
    timeout_error: ModelTimeoutError | None = None,
    *,
    steer_deadline: float | None = None,
) -> None:
    if timeout_error is not None:
        mark_model_timeout_task(task, timeout_error)
    _stop_task(task)
    # The shielded drain runs in a separate task. Observe the caller's live
    # stop source so an enclosing cancellation can protect provider cleanup.
    source = _stop_source()

    async def drain() -> None:
        if timeout_error is not None:
            # Give the attempt one turn to enter cleanup before enforcing its deadline.
            await asyncio.sleep(0)
        elif steer_deadline is not None:
            await _wait_for_model_result(task, None, steer_deadline)
        if (
            (timeout_error is not None or steer_deadline is not None)
            and not task.done()
            and (source is None or not source.cancelled)
        ):
            _stop_task(task, interrupt="deadline")
        # The owner can still inspect the discarded attempt for reported usage.
        await asyncio.gather(task, return_exceptions=True)

    cleanup_task = asyncio.create_task(drain())
    try:
        return await asyncio.shield(cleanup_task)
    except asyncio.CancelledError:
        await _await_cleanup_ignoring_cancellation(cleanup_task)
        raise


async def _run_stream_attempt_in_one_task(
    get_stream: GetStreamCallable,
    requests: asyncio.Queue[_StreamPull | None],
    steering: _AttemptSteering | None,
) -> None:
    """Own stream construction, pulls, and cleanup in one task context."""
    pull = await requests.get()
    if pull is None:
        return
    stream: AsyncIterator[TResponseStreamEvent] | None = None
    try:
        _raise_if_stopped()
        if steering is not None:
            steering.start()
        stream = get_stream()
        while pull is not None:
            try:
                event = await stream.__anext__()
            except StopAsyncIteration:
                pull.set_result(None)
                return
            pull.set_result(event)
            pull = await requests.get()
    except BaseException as error:
        # Publish the read outcome before closing can yield to a steering producer.
        if pull is not None and not pull.done():
            pull.set_result(error)
    finally:
        await _close_async_iterator_quietly(stream)


async def _wait_for_model_result(
    result: asyncio.Future[Any],
    steering: _AttemptSteering | None,
    deadline: float | None,
    *,
    owner: asyncio.Task[None] | None = None,
) -> asyncio.Future[None] | None:
    """Leave cancellation and late usage accounting to the owner of the attempt."""
    while True:
        signal = None
        if steering is not None:
            signal = steering.signal if steering.ready.done() else steering.ready
        done, _ = await asyncio.wait(
            [f for f in (result, owner, signal) if f is not None],
            timeout=_remaining_time(deadline),
            return_when=asyncio.FIRST_COMPLETED,
        )
        current = steering.signal if steering is not None else None
        # Startup can enable steering. Dispatch can revoke it while a read is pending.
        if not done or result in done or owner in done or signal is current:
            return current


async def _discard_model_response(
    task: asyncio.Future[ModelResponse],
    reported_usage: dict[int, Usage],
    request_attempt: int,
    *,
    timeout_error: ModelTimeoutError | None = None,
    steer_deadline: float | None = None,
) -> None:
    """Drain a discarded response and retain its report even if the caller cancels cleanup."""
    try:
        if not task.done():
            await _cancel_and_drain_model_attempt_task(
                task, timeout_error, steer_deadline=steer_deadline
            )
    finally:
        if task.done() and not task.cancelled():
            error = task.exception()
            usage = task.result().usage if error is None else _terminal_error_usage(error)
            if usage is not None:
                reported_usage[request_attempt] = usage


async def _await_model_attempt(
    get_response: GetResponseCallable,
    timeout: float | None,
    *,
    reported_usage: dict[int, Usage],
    request_attempt: int,
    steering: _AttemptSteering | None = None,
) -> ModelResponse:
    """Await one model operation and turn only this deadline into a timeout error."""
    if timeout is None and steering is None:
        return await _invoke_if_active(get_response)

    deadline = asyncio.get_running_loop().time() + timeout if timeout is not None else None

    async def attempt(callback: GetResponseCallable = get_response) -> ModelResponse:
        _raise_if_stopped()
        if steering is not None:
            steering.start()
        return await callback()

    task = _create_callback_task(attempt())
    try:
        steer = await _wait_for_model_result(task, steering, deadline)
        if not task.done() and steer is not None and steer.done():
            raise _ModelSteered
    except (asyncio.CancelledError, _ModelSteered):
        steer = steering.signal if steering is not None else None
        await _discard_model_response(
            task,
            reported_usage,
            request_attempt,
            steer_deadline=deadline if steer is not None and steer.done() else None,
        )
        raise

    if task.done():
        return await task

    assert timeout is not None
    timeout_error = ModelTimeoutError(timeout)
    await _discard_model_response(
        task, reported_usage, request_attempt, timeout_error=timeout_error
    )
    # A traceback retains this frame's locals. Discard every reference that can keep the
    # cancelled provider task, its cleanup exception, or provider payload locals reachable.
    del get_response, attempt, task
    raise timeout_error from None


def _build_request_usage_entry_from_usage(usage: Usage) -> RequestUsage:
    return RequestUsage(
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        total_tokens=usage.total_tokens,
        input_tokens_details=usage.input_tokens_details,
        output_tokens_details=usage.output_tokens_details,
    )


def apply_retry_attempt_usage(
    usage: Usage, failed_attempts: int, reported_usage: Mapping[int, Usage] | None = None
) -> Usage:
    if failed_attempts <= 0:
        return usage

    successful_entries = usage.request_usage_entries or [
        _build_request_usage_entry_from_usage(usage)
    ]
    usage.requests = max(usage.requests, 1)
    usage.request_usage_entries = []
    for attempt in range(1, failed_attempts + 1):
        attempt_usage = reported_usage.get(attempt) if reported_usage else None
        if attempt_usage is None:
            usage.requests += 1
            usage.request_usage_entries.append(_build_request_usage_entry_from_usage(Usage()))
        else:
            previous_entries = len(usage.request_usage_entries)
            usage.add(attempt_usage)
            if len(usage.request_usage_entries) == previous_entries:
                usage.request_usage_entries.append(
                    _build_request_usage_entry_from_usage(attempt_usage)
                )
    usage.request_usage_entries.extend(successful_entries)
    return usage


def record_model_usage(run_usage: Usage, usage: Usage) -> None:
    """Report the same retry-inclusive counters that the runner records for this call."""
    run_usage.add(usage)
    _notify_model_call_end(usage)


@contextmanager
def record_failed_attempt_usage_on_error(
    run_usage: Usage, reported_usage: dict[int, Usage]
) -> Iterator[None]:
    """Keep provider-reported usage when the retry loop exits without a model response."""
    try:
        yield
    except BaseException:
        # Usage.add can fail after updating some counters. Check each report
        # separately to preserve the original error and the run's totals.
        valid: dict[int, Usage] = {}
        for attempt, report in reported_usage.items():
            snapshot = Usage()
            try:
                snapshot.add(report)
            except (AttributeError, TypeError, ValueError):
                continue
            valid[attempt] = snapshot
        if valid:
            # A report for attempt N confirms every earlier call.
            last = max(valid)
            record_model_usage(run_usage, apply_retry_attempt_usage(valid[last], last - 1, valid))
        raise


async def _close_async_iterator(iterator: Any) -> None:
    aclose = getattr(iterator, "aclose", None)
    if callable(aclose):
        await aclose()
        return

    close = getattr(iterator, "close", None)
    if callable(close):
        close_result = close()
        if isawaitable(close_result):
            await close_result


async def _close_async_iterator_quietly(iterator: Any | None) -> None:
    if iterator is None:
        return

    try:
        await _close_async_iterator(iterator)
    except Exception as exc:
        log_model_action_debug(logger, "Ignoring retry stream cleanup error", exc)


def _get_stream_event_type(event: TResponseStreamEvent) -> str | None:
    if isinstance(event, Mapping):
        event_type = event.get("type")
        return event_type if isinstance(event_type, str) else None
    event_type = getattr(event, "type", None)
    return event_type if isinstance(event_type, str) else None


async def _evaluate_retry(
    *,
    error: Exception,
    attempt: int,
    max_retries: int,
    retry_policy: RetryPolicy | None,
    retry_backoff: ModelRetryBackoffInput | None,
    stream: bool,
    replay_unsafe_request: bool,
    has_hosted_mcp: bool,
    emitted_retry_unsafe_event: bool,
    provider_advice: ModelRetryAdvice | None,
    previous_response_id: str | None = None,
    conversation_id: str | None = None,
) -> RetryDecision:
    if attempt > max_retries:
        return RetryDecision(retry=False)

    normalized = _normalize_retry_error(error, provider_advice, has_hosted_mcp=has_hosted_mcp)
    context = RetryPolicyContext(
        error=error,
        attempt=attempt,
        max_retries=max_retries,
        stream=stream,
        normalized=normalized,
        provider_advice=provider_advice,
        previous_response_id=previous_response_id,
        conversation_id=conversation_id,
    )
    provider_marks_replay_unsafe = context.replay_safety == "unsafe"
    provider_marks_replay_safe = context.replay_safety == "safe"
    # Aborts, and failures that already emitted user-visible streamed output, are absolute
    # vetoes. No application decision can make replaying those safe.
    if normalized.is_abort or emitted_retry_unsafe_event:
        return RetryDecision(
            retry=False,
            reason=provider_advice.reason if provider_advice is not None else None,
        )
    # A provider-unsafe streamed failure and a request with a separate local-side-effect veto
    # stay blocked before the policy runs. Only a non-streamed request without that separate
    # veto can ask the application to approve provider-side replay risk.
    if provider_marks_replay_unsafe and (stream or replay_unsafe_request):
        return RetryDecision(
            retry=False,
            reason=provider_advice.reason if provider_advice is not None else None,
        )

    if retry_policy is None:
        return RetryDecision(retry=False)

    decision = await _evaluate_policy(retry_policy, context)
    if not decision.retry:
        return decision

    stateful_request = bool(previous_response_id or conversation_id)
    # Three separate vetoes, deliberately not folded together.
    #
    # 1. A request-level replay veto (Programmatic Tool Calling, for example) covers
    #    application-local side effects that may already have run. That is outside what
    #    `approve_unsafe_replay` authorizes, so only the provider-owned approval lifts it.
    if replay_unsafe_request and not decision._approves_replay and not provider_marks_replay_safe:
        return RetryDecision(
            retry=False,
            reason=decision.reason
            or (provider_advice.reason if provider_advice is not None else None),
        )
    # 2. A request may have advanced a conversation or invoked a hosted MCP tool.
    #    Application approval covers only a provider-marked unsafe failure, never unknown safety.
    if (stateful_request or has_hosted_mcp) and not (
        decision._approves_replay
        or provider_marks_replay_safe
        or (decision.approve_unsafe_replay and provider_marks_replay_unsafe)
    ):
        return RetryDecision(
            retry=False,
            reason=decision.reason
            or (provider_advice.reason if provider_advice is not None else None),
        )
    # 3. Provider-marked replay unsafety is the case `approve_unsafe_replay` exists for.
    #    Both approvals are explicit; an ordinary `retry=True` is neither.
    if provider_marks_replay_unsafe and not (
        decision._approves_replay or decision.approve_unsafe_replay
    ):
        return RetryDecision(
            retry=False,
            reason=decision.reason
            or (provider_advice.reason if provider_advice is not None else None),
        )

    return RetryDecision(
        retry=True,
        delay=(
            decision.delay
            if decision.delay is not None
            else (
                normalized.retry_after
                if normalized.retry_after is not None
                else _default_retry_delay(attempt, retry_backoff)
            )
        ),
        reason=decision.reason or (provider_advice.reason if provider_advice is not None else None),
    )


def _is_stateful_request(
    *,
    previous_response_id: str | None,
    conversation_id: str | None,
) -> bool:
    return bool(previous_response_id or conversation_id)


def _should_preserve_conversation_locked_compatibility(
    retry_settings: ModelRetrySettings | None,
) -> bool:
    if retry_settings is None:
        return True
    max_retries = retry_settings.max_retries
    # Keep the legacy lock-retry behavior unless the caller explicitly opts out with
    # max_retries=0. This preserves historical behavior for callers enabling retry
    # policies for unrelated failures while still allowing an explicit disable.
    return max_retries is None or max_retries > 0


def _should_disable_provider_managed_retries(
    retry_settings: ModelRetrySettings | None,
    *,
    attempt: int,
    stateful_request: bool,
    requires_explicit_retry: bool,
) -> bool:
    if requires_explicit_retry:
        return True
    if (
        retry_settings is not None
        and retry_settings.max_retries is not None
        and retry_settings.max_retries <= 0
    ):
        # An explicit no-retry budget should also disable hidden provider retries so callers
        # can fully opt out of retries.
        return True

    if attempt > 1:
        if stateful_request:
            # Any stateful replay attempt already passed through runner rewind/safety decisions,
            # including conversation-locked compatibility retries that can run without a policy.
            return True
        if retry_settings is None or retry_settings.policy is None:
            # Without a policy, the runner never schedules stateless retries, so provider retries
            # remain the only transient-failure recovery path.
            return False
        return max(retry_settings.max_retries or 0, 0) > 0

    if retry_settings is None:
        return False
    if not stateful_request:
        # Keep provider-managed retries on the initial attempt for backward compatibility.
        return False

    max_retries = retry_settings.max_retries
    # Stateful requests must route replay decisions through the runner so hidden SDK retries
    # cannot resend conversation-bound deltas before rewind/replay-safety checks run.
    return max_retries is not None and max_retries > 0 and retry_settings.policy is not None


def _should_disable_websocket_pre_event_retry(
    retry_settings: ModelRetrySettings | None,
) -> bool:
    if retry_settings is None:
        return False
    if retry_settings.max_retries is not None and retry_settings.max_retries <= 0:
        return True
    if retry_settings.policy is None:
        return False
    max_retries = retry_settings.max_retries
    return (
        max_retries is not None
        and max_retries > 0
        and retry_policy_retries_safe_transport_errors(retry_settings.policy)
    )


async def get_response_with_retry(
    *,
    get_response: GetResponseCallable,
    rewind: RewindCallable,
    retry_settings: ModelRetrySettings | None,
    get_retry_advice: GetRetryAdviceCallable,
    previous_response_id: str | None,
    conversation_id: str | None,
    timeout: float | None = None,
    replay_unsafe_request: bool = False,
    has_hosted_mcp: bool = False,
    reported_usage: dict[int, Usage] | None = None,
    turn_steering: _TurnSteering | None = None,
) -> ModelResponse:
    policy_attempt = 1
    requires_explicit_retry = replay_unsafe_request or has_hosted_mcp
    if reported_usage is None:
        reported_usage = {}
    compatibility_retries_taken = 0
    disable_websocket_pre_event_retry = replay_unsafe_request or (
        _should_disable_websocket_pre_event_retry(retry_settings)
    )
    stateful_request = _is_stateful_request(
        previous_response_id=previous_response_id,
        conversation_id=conversation_id,
    )

    while True:
        attempt = policy_attempt + compatibility_retries_taken
        request_attempt = turn_steering.requests + 1 if turn_steering is not None else attempt
        steering = (
            await turn_steering.attempt(retry=attempt > 1) if turn_steering is not None else None
        )
        try:
            with (
                provider_managed_retries_disabled(
                    _should_disable_provider_managed_retries(
                        retry_settings,
                        attempt=attempt,
                        stateful_request=stateful_request,
                        requires_explicit_retry=requires_explicit_retry,
                    )
                ),
                websocket_pre_event_retries_disabled(disable_websocket_pre_event_retry),
            ):
                response = await _await_model_attempt(
                    get_response,
                    timeout,
                    reported_usage=reported_usage,
                    request_attempt=request_attempt,
                    steering=steering,
                )
            steer = steering.signal if steering is not None else None
            if steer is not None and steer.done() and not response.checkpoint_reason:
                # A ready checkpoint must pause for explicit resume. Discard other unread replies.
                reported_usage[request_attempt] = response.usage
                raise _ModelSteered
            response.usage = apply_retry_attempt_usage(
                response.usage, request_attempt - 1, reported_usage
            )
            return response
        except _ModelSteered:
            assert turn_steering is not None
            turn_steering.interrupt(reported_usage)
        except Exception as error:
            steer = steering.signal if steering is not None else None
            if isinstance(error, ModelBehaviorError) and error._terminal_usage is not None:
                reported_usage[request_attempt] = error._terminal_usage
            if _recovery_stopped():
                raise
            if (
                not requires_explicit_retry
                and _is_conversation_locked_error(error)
                and _should_preserve_conversation_locked_compatibility(retry_settings)
            ):
                # Preserve the historical conversation_locked retry path for backward
                # compatibility, including when callers enable retry policies for unrelated
                # failures. Callers can explicitly opt out of this compatibility behavior with
                # max_retries=0.
                if compatibility_retries_taken < COMPATIBILITY_CONVERSATION_LOCKED_RETRIES:
                    compatibility_retries_taken += 1
                    delay = 1.0 * (2 ** (compatibility_retries_taken - 1))
                    logger.debug(
                        "Conversation locked, retrying in %ss (attempt %s/%s).",
                        delay,
                        compatibility_retries_taken,
                        COMPATIBILITY_CONVERSATION_LOCKED_RETRIES,
                    )
                    await rewind()
                    await _sleep_for_retry(delay, steer, turn_steering, reported_usage)
                    continue

            provider_advice = get_retry_advice(
                ModelRetryAdviceRequest(
                    error=error,
                    attempt=policy_attempt,
                    stream=False,
                    previous_response_id=previous_response_id,
                    conversation_id=conversation_id,
                    has_hosted_mcp=has_hosted_mcp,
                )
            )
            decision = await _evaluate_retry(
                error=error,
                attempt=policy_attempt,
                max_retries=(
                    max(retry_settings.max_retries or 0, 0) if retry_settings is not None else 0
                ),
                retry_policy=retry_settings.policy if retry_settings is not None else None,
                retry_backoff=retry_settings.backoff if retry_settings is not None else None,
                stream=False,
                replay_unsafe_request=replay_unsafe_request,
                has_hosted_mcp=has_hosted_mcp,
                emitted_retry_unsafe_event=False,
                provider_advice=provider_advice,
                previous_response_id=previous_response_id,
                conversation_id=conversation_id,
            )
            if _recovery_stopped() or not decision.retry:
                raise

            logger.debug(
                "Retrying failed model request in %ss (attempt %s/%s).",
                decision.delay,
                policy_attempt,
                retry_settings.max_retries
                if retry_settings is not None and retry_settings.max_retries is not None
                else 0,
            )
            await rewind()
            await _sleep_for_retry(decision.delay or 0.0, steer, turn_steering, reported_usage)
            policy_attempt += 1


def _terminal_error_usage(error: object) -> Usage | None:
    # Keep a detached report only if it can be added without masking the error.
    if not isinstance(error, ModelBehaviorError) or error._terminal_usage is None:
        return None
    snapshot = Usage()
    try:
        snapshot.add(error._terminal_usage)
    except (AttributeError, TypeError, ValueError):
        return None
    return snapshot


def _stream_result_usage(result: object) -> Usage | None:
    if isinstance(result, BaseException):
        return _terminal_error_usage(result)
    try:
        response = getattr(result, "response", None)
        raw_usage = getattr(response, "usage", None)
        if raw_usage is not None:
            return _response_usage_to_usage(raw_usage)
        requests = _requests_for_response_without_usage(response)
        return Usage(requests=requests) if requests else None
    except (AttributeError, TypeError, ValueError):
        # Invalid usage must not replace the cancellation or failure being handled.
        return None


def _remaining_time(deadline: float | None) -> float | None:
    return None if deadline is None else max(deadline - asyncio.get_running_loop().time(), 0.0)


async def stream_response_with_retry(
    *,
    get_stream: GetStreamCallable,
    rewind: RewindCallable,
    retry_settings: ModelRetrySettings | None,
    get_retry_advice: GetRetryAdviceCallable,
    previous_response_id: str | None,
    conversation_id: str | None,
    timeout: float | None = None,
    failed_retry_attempts_out: list[int] | None = None,
    replay_unsafe_request: bool = False,
    has_hosted_mcp: bool = False,
    reported_usage: dict[int, Usage] | None = None,
    on_failure: Callable[[Exception], None] | None = None,
    turn_steering: _TurnSteering | None = None,
    recover_steered_input: Callable[[Exception, ModelRetryAdvice], bool] | None = None,
) -> AsyncGenerator[TResponseStreamEvent, None]:
    policy_attempt = 1
    # A hidden retry could mask uncertain delivery with a later replay-safe failure.
    requires_explicit_retry = (
        replay_unsafe_request or has_hosted_mcp or recover_steered_input is not None
    )
    compatibility_retries_taken = 0
    disable_websocket_pre_event_retry = replay_unsafe_request or (
        _should_disable_websocket_pre_event_retry(retry_settings)
    )
    stateful_request = _is_stateful_request(
        previous_response_id=previous_response_id,
        conversation_id=conversation_id,
    )

    while True:
        _raise_if_stopped()
        steer: asyncio.Future[None] | None = None
        attempt = policy_attempt + compatibility_retries_taken
        request_attempt = turn_steering.requests + 1 if turn_steering is not None else attempt
        # An attempt can raise before yielding its first event.
        if failed_retry_attempts_out is not None:
            failed_retry_attempts_out[:] = [request_attempt - 1]
        emitted_retry_unsafe_event = False
        event: TResponseStreamEvent | None = None
        stream: AsyncIterator[TResponseStreamEvent] | None = None
        stream_owner: asyncio.Task[None] | None = None
        stream_requests: asyncio.Queue[_StreamPull | None] | None = None
        pull: _StreamPull | None = None
        steering = (
            await turn_steering.attempt(retry=attempt > 1) if turn_steering is not None else None
        )
        deadline = asyncio.get_running_loop().time() + timeout if timeout is not None else None
        try:
            disable_provider_managed_retries = _should_disable_provider_managed_retries(
                retry_settings,
                attempt=attempt,
                stateful_request=stateful_request,
                requires_explicit_retry=requires_explicit_retry,
            )
            if timeout is None and steering is None:
                # Pull stream events under the retry-disable context, but yield them outside it
                # so unrelated model calls made by the consumer do not inherit this setting.
                with (
                    provider_managed_retries_disabled(disable_provider_managed_retries),
                    websocket_pre_event_retries_disabled(disable_websocket_pre_event_retry),
                ):
                    stream = get_stream()
            else:
                stream_requests = asyncio.Queue()
                with (
                    provider_managed_retries_disabled(disable_provider_managed_retries),
                    websocket_pre_event_retries_disabled(disable_websocket_pre_event_retry),
                ):
                    stream_owner = _create_callback_task(
                        _run_stream_attempt_in_one_task(get_stream, stream_requests, steering)
                    )
            owner_timeout: ModelTimeoutError | None = None
            steer_deadline: float | None = None
            try:
                while True:
                    try:
                        if stream_owner is None:
                            assert stream is not None
                            with (
                                provider_managed_retries_disabled(disable_provider_managed_retries),
                                websocket_pre_event_retries_disabled(
                                    disable_websocket_pre_event_retry
                                ),
                            ):
                                event = await stream.__anext__()
                        else:
                            assert stream_requests is not None
                            if steer is not None and steer.done():
                                raise _ModelSteered
                            pull = asyncio.get_running_loop().create_future()
                            stream_requests.put_nowait(pull)
                            steer = await _wait_for_model_result(
                                pull, steering, deadline, owner=stream_owner
                            )
                            if not pull.done():
                                if stream_owner.done():
                                    await stream_owner
                                    return
                                if steer is not None and steer.done():
                                    raise _ModelSteered
                                assert timeout is not None
                                raise ModelTimeoutError(timeout)
                            result_value = pull.result()
                            if result_value is None or isinstance(result_value, BaseException):
                                # Cleanup keeps the attempt deadline and ignores steering.
                                if not stream_owner.done():
                                    await _wait_for_model_result(stream_owner, None, deadline)
                                    if not stream_owner.done():
                                        assert timeout is not None
                                        raise ModelTimeoutError(timeout)
                                # The pull owns the read result. A cancelled cleanup child
                                # can cancel the owner without cancelling this caller.
                                if not stream_owner.cancelled():
                                    stream_owner.result()
                                if result_value is None:
                                    return
                                raise result_value
                            event = result_value
                    except StopAsyncIteration:
                        if stream_owner is None:
                            await _close_async_iterator_quietly(stream)
                        return
                    kind = _get_stream_event_type(event)
                    if kind not in _RETRY_SAFE_STREAM_EVENT_TYPES:
                        emitted_retry_unsafe_event = True
                    # Only a terminal response can authorize local work. An item
                    # may already be visible to the consumer while inference is open.
                    if kind in {
                        "response.failed",
                        "response.incomplete",
                        "response.error",
                        "error",
                    }:
                        steer = steering = None
                    elif steer is not None and steer.done():
                        # A ready pause or adapter rejection must reach the runner's validator.
                        control = getattr(event, "_agents_control", None)
                        if not (
                            kind == "response.completed"
                            and isinstance(control, _StreamResponseControl)
                            and (control.checkpoint_reason or control.rejected)
                        ):
                            raise _ModelSteered
                    if kind == "response.completed":
                        steer = steering = None
                    yield event
            except _ModelSteered:
                steer_deadline = deadline
                raise
            except ModelTimeoutError as error:
                owner_timeout = error
                raise
            finally:
                if stream_owner is not None and not stream_owner.done():
                    # A cancelled read can return one last event. Don't leave the
                    # owner waiting for another pull while we wait for it to exit.
                    assert stream_requests is not None
                    stream_requests.put_nowait(None)
                    await _cancel_and_drain_model_attempt_task(
                        stream_owner, owner_timeout, steer_deadline=steer_deadline
                    )
            return
        except _StreamAttemptSkipped as skipped:
            raise skipped.reason from None
        except _ModelSteered:
            assert turn_steering is not None
            # Only the outstanding pull can report usage during cancellation.
            last_result = pull.result() if pull is not None and pull.done() else None
            usage = _stream_result_usage(last_result)
            if usage is not None and reported_usage is not None:
                reported_usage[request_attempt] = usage
            turn_steering.interrupt(reported_usage)
        except BaseException as error:
            if reported_usage is not None:
                # A cancelled read can still return a final event or rejection. If the
                # last pull reports exhaustion, keep the preceding terminal report.
                usage = _stream_result_usage(
                    pull.result() if pull is not None and pull.done() else error
                )
                if (
                    usage is None
                    and event is not None
                    and _get_stream_event_type(event)
                    in {"response.completed", "response.incomplete"}
                ):
                    usage = _stream_result_usage(event)
                if usage is not None:
                    reported_usage[request_attempt] = usage
            if isinstance(error, ModelTimeoutError):
                # The timed owner has already been cancelled and drained. Do not retain its
                # task, pending pull, or previous event in the public timeout traceback frame.
                stream = None
                stream_owner = None
                stream_requests = None
                pull = None
                event = None
                result_value = None
            if stream_owner is None:
                await _close_async_iterator_quietly(stream)
            if isinstance(error, asyncio.CancelledError | GeneratorExit):
                raise
            if not isinstance(error, Exception) or _recovery_stopped():
                raise
            if (
                not requires_explicit_retry
                and _is_conversation_locked_error(error)
                and _should_preserve_conversation_locked_compatibility(retry_settings)
            ):
                if compatibility_retries_taken < COMPATIBILITY_CONVERSATION_LOCKED_RETRIES:
                    compatibility_retries_taken += 1
                    delay = 1.0 * (2 ** (compatibility_retries_taken - 1))
                    logger.debug(
                        (
                            "Conversation locked during streamed request, retrying in %ss "
                            "(attempt %s/%s)."
                        ),
                        delay,
                        compatibility_retries_taken,
                        COMPATIBILITY_CONVERSATION_LOCKED_RETRIES,
                    )
                    await rewind()
                    await _sleep_for_retry(delay, steer, turn_steering, reported_usage)
                    continue
            provider_advice = get_retry_advice(
                ModelRetryAdviceRequest(
                    error=error,
                    attempt=policy_attempt,
                    stream=True,
                    previous_response_id=previous_response_id,
                    conversation_id=conversation_id,
                    has_hosted_mcp=has_hosted_mcp,
                )
            )
            # Recover before the policy runs. Uncertain delivery rules out recovery
            # even if a later attempt is refused.
            if recover_steered_input is not None and (
                provider_advice is None
                or provider_advice.response_started
                or not recover_steered_input(error, provider_advice)
            ):
                recover_steered_input = None
            decision = await _evaluate_retry(
                error=error,
                attempt=policy_attempt,
                max_retries=(
                    max(retry_settings.max_retries or 0, 0) if retry_settings is not None else 0
                ),
                retry_policy=retry_settings.policy if retry_settings is not None else None,
                retry_backoff=retry_settings.backoff if retry_settings is not None else None,
                stream=True,
                replay_unsafe_request=replay_unsafe_request,
                has_hosted_mcp=has_hosted_mcp,
                emitted_retry_unsafe_event=emitted_retry_unsafe_event,
                provider_advice=provider_advice,
                previous_response_id=previous_response_id,
                conversation_id=conversation_id,
            )
            if _recovery_stopped() or not decision.retry:
                if on_failure is not None:
                    on_failure(error)
                raise

            logger.debug(
                "Retrying failed streamed model request in %ss (attempt %s/%s).",
                decision.delay,
                policy_attempt,
                retry_settings.max_retries
                if retry_settings is not None and retry_settings.max_retries is not None
                else 0,
            )
            await rewind()
            await _sleep_for_retry(decision.delay or 0.0, steer, turn_steering, reported_usage)
            policy_attempt += 1
