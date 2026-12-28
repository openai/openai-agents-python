from __future__ import annotations

import asyncio
import contextvars
import logging
import os
import threading
import time
import uuid
from abc import ABC, abstractmethod
from collections.abc import Callable
from contextlib import suppress
from datetime import datetime, timezone
from functools import partial
from inspect import Parameter, signature
from typing import Any, cast

from .. import _debug
from ..logger import log_model_and_tool_action_error, logger
from ..usage import Usage, _usage_for_processor
from .config import TracingConfig
from .processor_interface import TracingProcessor, _notify_exception
from .scope import Scope
from .span_data import AgentSpanData, FunctionSpanData
from .spans import NoOpSpan, Span, SpanImpl, TSpanData
from .traces import NoOpTrace, Trace, TraceImpl


def _safe_debug(message: str | Callable[[], str]) -> None:
    """Best-effort debug logging that tolerates closed streams during shutdown."""

    def _has_closed_stream_handler(log: logging.Logger) -> bool:
        current: logging.Logger | None = log
        while current is not None:
            for handler in current.handlers:
                stream = getattr(handler, "stream", None)
                if stream is not None and getattr(stream, "closed", False):
                    return True
            if not current.propagate:
                break
            current = current.parent
        return False

    try:
        # Avoid emitting debug logs when any handler already owns a closed stream.
        if _has_closed_stream_handler(logger):
            return
        logger.debug(message() if callable(message) else message)
    except Exception:
        # Avoid noisy shutdown errors when the underlying stream is already closed.
        return


def _processor_diagnostic_extra(processor: TracingProcessor) -> dict[str, object]:
    processor_type = type(processor)
    processor_identity = (
        f"{processor_type.__module__}.{processor_type.__qualname__}@{id(processor):x}"
    )
    return {"trace_processor": processor_identity}


def _processor_shutdown_message(processor: TracingProcessor) -> str:
    return f"Shutting down trace processor {processor}"


def _remaining_timeout(deadline: float | None) -> float | None:
    if deadline is None:
        return None
    return max(0.0, deadline - time.monotonic())


def _supports_shutdown_timeout(processor: TracingProcessor) -> bool:
    try:
        parameters = signature(processor.shutdown).parameters
    except (TypeError, ValueError):
        return False

    timeout = parameters.get("timeout")
    # A positional-only parameter never receives the keyword, even with **kwargs.
    if timeout is not None and timeout.kind == Parameter.POSITIONAL_ONLY:
        return False
    if timeout is not None and timeout.kind in (
        Parameter.POSITIONAL_OR_KEYWORD,
        Parameter.KEYWORD_ONLY,
    ):
        return True
    return any(p.kind == Parameter.VAR_KEYWORD for p in parameters.values())


def _is_noop_id(value: str | None) -> bool:
    return value == "no-op"


def _is_noop_span(span: Span[Any] | None) -> bool:
    return isinstance(span, NoOpSpan) or (
        span is not None and (_is_noop_id(span.span_id) or _is_noop_id(span.trace_id))
    )


def _is_noop_trace(trace: Trace | None) -> bool:
    return isinstance(trace, NoOpTrace) or (trace is not None and _is_noop_id(trace.trace_id))


class SynchronousMultiTracingProcessor(TracingProcessor):
    """
    Forwards all calls to a list of TracingProcessors, in order of registration.
    """

    def __init__(self):
        # Using a tuple to avoid race conditions when iterating over processors
        self._processors: tuple[TracingProcessor, ...] = ()
        self._runner_callbacks_disabled = False
        self._lock = threading.Lock()

    def add_tracing_processor(self, tracing_processor: TracingProcessor):
        """
        Add a processor to the list of processors. Each processor will receive all traces/spans.
        """
        with self._lock:
            self._processors += (tracing_processor,)

    def set_processors(self, processors: list[TracingProcessor]):
        """
        Set the list of processors. This will replace the current list of processors.
        """
        with self._lock:
            self._processors = tuple(processors)

    def get_processors(self) -> tuple[TracingProcessor, ...]:
        """Return an immutable snapshot of registered processors."""
        return self._processors

    def remove_processor(self, processor: TracingProcessor) -> None:
        """Remove all registrations of this exact processor instance."""
        with self._lock:
            remaining = tuple(item for item in self._processors if item is not processor)
            if len(remaining) != len(self._processors):
                self._processors = remaining

    def on_trace_start(self, trace: Trace) -> None:
        """
        Called when a trace is started.
        """
        for processor in self._processors:
            try:
                processor.on_trace_start(trace)
            except Exception as e:
                log_model_and_tool_action_error(
                    logger,
                    "Error in trace processor during on_trace_start",
                    e,
                    diagnostic_extra=partial(_processor_diagnostic_extra, processor),
                )

    def on_span_exception(self, span: Span[Any], exception_type: type[BaseException]) -> None:
        for processor in self._processors:
            if self._runner_callbacks_disabled:
                return
            _notify_exception(processor, "on_span_exception", span, exception_type)

    def on_trace_exception(self, trace: Trace, exception_type: type[BaseException]) -> None:
        for processor in self._processors:
            if self._runner_callbacks_disabled:
                return
            _notify_exception(processor, "on_trace_exception", trace, exception_type)

    def on_trace_end(self, trace: Trace) -> None:
        """
        Called when a trace is finished.
        """
        for processor in self._processors:
            try:
                processor.on_trace_end(trace)
            except Exception as e:
                log_model_and_tool_action_error(
                    logger,
                    "Error in trace processor during on_trace_end",
                    e,
                    diagnostic_extra=partial(_processor_diagnostic_extra, processor),
                )

    def on_span_start(self, span: Span[Any]) -> None:
        """
        Called when a span is started.
        """
        for processor in self._processors:
            try:
                processor.on_span_start(span)
            except Exception as e:
                log_model_and_tool_action_error(
                    logger,
                    "Error in trace processor during on_span_start",
                    e,
                    diagnostic_extra=partial(_processor_diagnostic_extra, processor),
                )

    def on_span_end(self, span: Span[Any]) -> None:
        """
        Called when a span is finished.
        """
        for processor in self._processors:
            try:
                processor.on_span_end(span)
            except Exception as e:
                log_model_and_tool_action_error(
                    logger,
                    "Error in trace processor during on_span_end",
                    e,
                    diagnostic_extra=partial(_processor_diagnostic_extra, processor),
                )

    def shutdown(self, timeout: float | None = None) -> None:
        """
        Called when the application stops.
        """
        deadline = None if timeout is None else time.monotonic() + timeout
        for processor in self._processors:
            if _debug.DONT_LOG_MODEL_DATA or _debug.DONT_LOG_TOOL_DATA:
                _safe_debug("Shutting down trace processor")
            else:
                _safe_debug(partial(_processor_shutdown_message, processor))
            try:
                processor_timeout = _remaining_timeout(deadline)
                if processor_timeout is not None and processor_timeout <= 0:
                    logger.warning(
                        "[non-fatal] Tracing: shutdown timeout reached before processor cleanup."
                    )
                    return
                if processor_timeout is not None and _supports_shutdown_timeout(processor):
                    cast(Any, processor.shutdown)(timeout=processor_timeout)
                else:
                    processor.shutdown()
            except Exception as e:
                log_model_and_tool_action_error(
                    logger,
                    "Error shutting down trace processor",
                    e,
                    diagnostic_extra=partial(_processor_diagnostic_extra, processor),
                )

    def force_flush(self):
        """
        Force the processors to flush their buffers.
        """
        for processor in self._processors:
            try:
                processor.force_flush()
            except Exception as e:
                log_model_and_tool_action_error(
                    logger,
                    "Error flushing trace processor",
                    e,
                    diagnostic_extra=partial(_processor_diagnostic_extra, processor),
                )


def _function_tool_id_callback(span: Span[FunctionSpanData]) -> Callable[[str], None] | None:
    if not isinstance(span, SpanImpl) or not isinstance(
        span._processor, SynchronousMultiTracingProcessor
    ):
        return None
    group = span._processor
    processors = group._processors

    def notify(call_id: str) -> None:
        for processor in processors:
            # A replacement processor may not have received on_span_start.
            if group._processors is not processors:
                return
            try:
                cls = type(processor)
                if (
                    issubclass(cls, TracingProcessor)
                    and cls.on_function_tool_call_id
                    is not TracingProcessor.on_function_tool_call_id
                ):
                    processor.on_function_tool_call_id(span, call_id)
            except Exception:
                # The exception can contain the ID even when span content is disabled.
                logger.error("Error in trace processor during on_function_tool_call_id")

    return notify


# The agent span that the runner started for the current agent. Manual agent_span()
# calls never set it, so the agent-level callbacks below skip them.
_runner_agent_span: contextvars.ContextVar[Span[AgentSpanData] | None] = contextvars.ContextVar(
    "openai_agents_runner_agent_span", default=None
)


def _notify_agent_processors(
    span: Span[AgentSpanData] | None, method_name: str, usage: Usage | None = None
) -> None:
    if (
        span is None
        or not isinstance(span, SpanImpl)
        or span.ended_at is not None
        or not isinstance(span._processor, SynchronousMultiTracingProcessor)
    ):
        return
    base = getattr(TracingProcessor, method_name)
    for processor in span._processor._processors:
        if span._processor._runner_callbacks_disabled:
            return
        try:
            cls = type(processor)
            if issubclass(cls, TracingProcessor) and getattr(cls, method_name) is not base:
                callback = getattr(processor, method_name)
                if usage is None:
                    callback(span)
                else:
                    callback(span, _usage_for_processor(usage))
        except (Exception, asyncio.CancelledError):
            # This synchronous callback can observe a cancelled export. Runner
            # cancellation is still delivered at the runner's own awaits.
            with suppress(Exception, asyncio.CancelledError):
                logger.error("Error in trace processor during %s", method_name)


def _start_runner_agent_span(span: Span[AgentSpanData]) -> contextvars.Token[Any]:
    """Mark `span` as the runner's agent span and send `on_agent_run_start`."""
    token = _runner_agent_span.set(span)
    _notify_agent_processors(span, "on_agent_run_start")
    return token


def _reset_runner_agent_span(token: contextvars.Token[Any] | None) -> None:
    if token is None:
        return
    try:
        _runner_agent_span.reset(token)
    except ValueError:
        # The token came from another context, for example after a streamed run
        # moved between tasks. Clear the value instead.
        _runner_agent_span.set(None)


def _notify_model_call_start() -> None:
    _notify_agent_processors(_runner_agent_span.get(), "on_model_call_start")


def _notify_model_call_end(usage: Usage) -> None:
    _notify_agent_processors(_runner_agent_span.get(), "on_model_call_end", usage)


def _notify_local_tool_start() -> None:
    _notify_agent_processors(_runner_agent_span.get(), "on_local_tool_start")


class TraceProvider(ABC):
    """Interface for creating traces and spans."""

    @abstractmethod
    def register_processor(self, processor: TracingProcessor) -> None:
        """Add a processor that will receive all traces and spans."""

    @abstractmethod
    def set_processors(self, processors: list[TracingProcessor]) -> None:
        """Replace the list of processors with ``processors``."""

    def get_processors(self) -> tuple[TracingProcessor, ...]:
        """Return a snapshot of registered processors, in registration order.

        Custom providers can override this optional method to support inspection.
        Existing providers remain usable without implementing it.
        """
        raise NotImplementedError("This trace provider does not support processor inspection")

    def remove_processor(self, processor: TracingProcessor) -> None:
        """Remove all registrations of this exact instance, without shutting it down.

        Custom providers can override this optional method to support removal.
        Existing providers remain usable without implementing it.
        """
        raise NotImplementedError("This trace provider does not support processor removal")

    @abstractmethod
    def get_current_trace(self) -> Trace | None:
        """Return the currently active trace, if any."""

    @abstractmethod
    def get_current_span(self) -> Span[Any] | None:
        """Return the currently active span, if any."""

    @abstractmethod
    def set_disabled(self, disabled: bool) -> None:
        """Enable or disable tracing globally."""

    def is_disabled(self) -> bool:
        """Whether global tracing is disabled.

        Legacy custom providers keep server tracing disabled until they override this
        query to report the same state used by their ``set_disabled`` implementation.
        """
        return True

    @abstractmethod
    def time_iso(self) -> str:
        """Return the current time in ISO 8601 format."""

    @abstractmethod
    def gen_trace_id(self) -> str:
        """Generate a new trace identifier."""

    @abstractmethod
    def gen_span_id(self) -> str:
        """Generate a new span identifier."""

    @abstractmethod
    def gen_group_id(self) -> str:
        """Generate a new group identifier."""

    @abstractmethod
    def create_trace(
        self,
        name: str,
        trace_id: str | None = None,
        group_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        disabled: bool = False,
        tracing: TracingConfig | None = None,
    ) -> Trace:
        """Create a new trace."""

    @abstractmethod
    def create_span(
        self,
        span_data: TSpanData,
        span_id: str | None = None,
        parent: Trace | Span[Any] | None = None,
        disabled: bool = False,
    ) -> Span[TSpanData]:
        """Create a new span."""

    def force_flush(self) -> None:
        """Force all registered processors to flush buffered traces/spans immediately.

        The default implementation is a no-op so existing custom ``TraceProvider``
        implementations continue to work without adding this method.
        """
        return None

    def shutdown(self) -> None:
        """Clean up any resources used by the provider.

        The default implementation is a no-op so existing custom ``TraceProvider``
        implementations continue to work without adding this method.
        """
        return None


class DefaultTraceProvider(TraceProvider):
    def __init__(self) -> None:
        self._multi_processor = SynchronousMultiTracingProcessor()
        # Lazily read env flag on first use to honor env set after import but before first trace.
        self._env_disabled: bool | None = None
        self._manual_disabled: bool | None = None
        self._disabled = False

    def register_processor(self, processor: TracingProcessor):
        """
        Add a processor to the list of processors. Each processor will receive all traces/spans.
        """
        self._multi_processor.add_tracing_processor(processor)

    def set_processors(self, processors: list[TracingProcessor]):
        """
        Set the list of processors. This will replace the current list of processors.
        """
        self._multi_processor.set_processors(processors)

    def get_processors(self) -> tuple[TracingProcessor, ...]:
        """Return a snapshot of registered processors, in registration order."""
        return self._multi_processor.get_processors()

    def remove_processor(self, processor: TracingProcessor) -> None:
        """Remove all registrations of this instance without flushing or shutting it down.

        Missing instances are ignored. Remove processors between traces: removal
        does not wait for callbacks already in progress or balance active traces/spans.
        The processor's owner remains responsible for its cleanup.
        """
        self._multi_processor.remove_processor(processor)

    def get_current_trace(self) -> Trace | None:
        """
        Returns the currently active trace, if any.
        """
        return Scope.get_current_trace()

    def get_current_span(self) -> Span[Any] | None:
        """
        Returns the currently active span, if any.
        """
        return Scope.get_current_span()

    def set_disabled(self, disabled: bool) -> None:
        """
        Set whether tracing is disabled.
        """
        self._manual_disabled = disabled
        self._refresh_disabled_flag()

    def is_disabled(self) -> bool:
        """Return the effective global suppression state."""
        self._refresh_disabled_flag()
        return self._disabled

    def _refresh_disabled_flag(self) -> None:
        """Refresh disabled flag from cached env value and manual override.

        The env flag is read once on first use to avoid surprises mid-run; further env
        changes are ignored after the manual flag is set via set_disabled, which always
        takes precedence over the env value.
        """
        if self._env_disabled is None:
            self._env_disabled = os.environ.get(
                "OPENAI_AGENTS_DISABLE_TRACING", "false"
            ).lower() in (
                "true",
                "1",
            )
        if self._manual_disabled is None:
            self._disabled = bool(self._env_disabled)
        else:
            self._disabled = self._manual_disabled
        # Active spans still finish normally, but stop sending new runner events.
        self._multi_processor._runner_callbacks_disabled = self._disabled

    def time_iso(self) -> str:
        """Return the current time in ISO 8601 format."""
        return datetime.now(timezone.utc).isoformat()

    def gen_trace_id(self) -> str:
        """Generate a new trace ID."""
        return f"trace_{uuid.uuid4().hex}"

    def gen_span_id(self) -> str:
        """Generate a new span ID."""
        return f"span_{uuid.uuid4().hex[:24]}"

    def gen_group_id(self) -> str:
        """Generate a new group ID."""
        return f"group_{uuid.uuid4().hex[:24]}"

    def create_trace(
        self,
        name: str,
        trace_id: str | None = None,
        group_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        disabled: bool = False,
        tracing: TracingConfig | None = None,
    ) -> Trace:
        """
        Create a new trace.
        """
        self._refresh_disabled_flag()
        if self._disabled or disabled:
            logger.debug("Tracing is disabled. Not creating trace")
            return NoOpTrace()

        trace_id = trace_id or self.gen_trace_id()

        logger.debug("Creating trace")

        return TraceImpl(
            name=name,
            trace_id=trace_id,
            group_id=group_id,
            metadata=metadata,
            processor=self._multi_processor,
            tracing_api_key=tracing.get("api_key") if tracing else None,
        )

    def create_span(
        self,
        span_data: TSpanData,
        span_id: str | None = None,
        parent: Trace | Span[Any] | None = None,
        disabled: bool = False,
    ) -> Span[TSpanData]:
        """
        Create a new span.
        """
        self._refresh_disabled_flag()
        tracing_api_key: str | None = None
        trace_metadata: dict[str, Any] | None = None
        if self._disabled or disabled:
            if _debug.DONT_LOG_MODEL_DATA or _debug.DONT_LOG_TOOL_DATA:
                logger.debug("Tracing is disabled. Not creating span")
            else:
                logger.debug("Tracing is disabled. Not creating span %s", span_data)
            return NoOpSpan(span_data)
        if _is_noop_id(span_id):
            logger.debug("Span id is no-op, returning NoOpSpan")
            return NoOpSpan(span_data)

        if parent is None:
            current_span = Scope.get_current_span()
            current_trace = Scope.get_current_trace()
            if current_trace is None:
                _safe_debug(
                    "No active trace. Make sure to start a trace with `trace()` first "
                    "Returning NoOpSpan."
                )
                return NoOpSpan(span_data)
            elif _is_noop_trace(current_trace) or _is_noop_span(current_span):
                if _debug.DONT_LOG_MODEL_DATA or _debug.DONT_LOG_TOOL_DATA:
                    logger.debug("Current trace parent is no-op, returning NoOpSpan")
                else:
                    logger.debug(
                        "Parent %s or %s is no-op, returning NoOpSpan",
                        current_span,
                        current_trace,
                    )
                return NoOpSpan(span_data)

            parent_id = current_span.span_id if current_span is not None else None
            trace_id = current_trace.trace_id
            tracing_api_key = current_trace.tracing_api_key
            # Trace is an interface; custom implementations may omit metadata.
            trace_metadata = getattr(current_trace, "metadata", None)

        elif isinstance(parent, Trace):
            if _is_noop_trace(parent):
                if _debug.DONT_LOG_MODEL_DATA or _debug.DONT_LOG_TOOL_DATA:
                    logger.debug("Parent trace is no-op, returning NoOpSpan")
                else:
                    logger.debug("Parent %s is no-op, returning NoOpSpan", parent)
                return NoOpSpan(span_data)
            trace_id = parent.trace_id
            parent_id = None
            tracing_api_key = parent.tracing_api_key
            # Trace is an interface; custom implementations may omit metadata.
            trace_metadata = getattr(parent, "metadata", None)
        elif isinstance(parent, Span):
            if _is_noop_span(parent):
                if _debug.DONT_LOG_MODEL_DATA or _debug.DONT_LOG_TOOL_DATA:
                    logger.debug("Parent span is no-op, returning NoOpSpan")
                else:
                    logger.debug("Parent %s is no-op, returning NoOpSpan", parent)
                return NoOpSpan(span_data)
            parent_id = parent.span_id
            trace_id = parent.trace_id
            tracing_api_key = parent.tracing_api_key
            trace_metadata = parent.trace_metadata

        if _debug.DONT_LOG_MODEL_DATA or _debug.DONT_LOG_TOOL_DATA:
            logger.debug("Creating span with id %s", span_id)
        else:
            logger.debug("Creating span %s with id %s", span_data, span_id)

        return SpanImpl(
            trace_id=trace_id,
            span_id=span_id or self.gen_span_id(),
            parent_id=parent_id,
            processor=self._multi_processor,
            span_data=span_data,
            tracing_api_key=tracing_api_key,
            trace_metadata=trace_metadata,
        )

    def force_flush(self) -> None:
        """Force all processors to flush their buffers immediately."""
        self._refresh_disabled_flag()
        try:
            self._multi_processor.force_flush()
        except Exception as e:
            log_model_and_tool_action_error(logger, "Error flushing trace provider", e)

    def shutdown(self, timeout: float | None = None) -> None:
        try:
            _safe_debug("Shutting down trace provider")
            self._multi_processor.shutdown(timeout=timeout)
        except Exception as e:
            log_model_and_tool_action_error(logger, "Error shutting down trace provider", e)
