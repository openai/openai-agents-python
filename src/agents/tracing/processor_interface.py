import abc
import asyncio
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from ..logger import logger

if TYPE_CHECKING:
    from ..usage import Usage
    from .span_data import AgentSpanData, FunctionSpanData
    from .spans import Span
    from .traces import Trace


class TracingProcessor(abc.ABC):
    """Interface for processing and monitoring traces and spans in the OpenAI Agents system.

    This abstract class defines the interface that all tracing processors must implement.
    Processors receive notifications when traces and spans start and end, allowing them
    to collect, process, and export tracing data.

    Example:
        ```python
        class CustomProcessor(TracingProcessor):
            def __init__(self):
                self.active_traces = {}
                self.active_spans = {}

            def on_trace_start(self, trace):
                self.active_traces[trace.trace_id] = trace

            def on_trace_end(self, trace):
                # Process completed trace
                del self.active_traces[trace.trace_id]

            def on_span_start(self, span):
                self.active_spans[span.span_id] = span

            def on_span_end(self, span):
                # Process completed span
                del self.active_spans[span.span_id]

            def shutdown(self):
                # Clean up resources
                self.active_traces.clear()
                self.active_spans.clear()

            def force_flush(self):
                # Force processing of any queued items
                pass
        ```

    Notes:
        - All methods should be thread-safe
        - Methods should not block for long periods
        - Handle errors gracefully to prevent disrupting agent execution
    """

    @abc.abstractmethod
    def on_trace_start(self, trace: "Trace") -> None:
        """Called when a new trace begins execution.

        Args:
            trace: The trace that started. Contains workflow name and metadata.

        Notes:
            - Called synchronously on trace start
            - Should return quickly to avoid blocking execution
            - Any errors should be caught and handled internally
        """
        pass

    @abc.abstractmethod
    def on_trace_end(self, trace: "Trace") -> None:
        """Called when a trace completes execution.

        Args:
            trace: The completed trace containing all spans and results.

        Notes:
            - Called synchronously when trace finishes
            - Good time to export/process the complete trace
            - Should handle cleanup of any trace-specific resources
        """
        pass

    @abc.abstractmethod
    def on_span_start(self, span: "Span[Any]") -> None:
        """Called when a new span begins execution.

        Args:
            span: The span that started. Contains operation details and context.

        Notes:
            - Called synchronously on span start
            - Should return quickly to avoid blocking execution
            - Spans are automatically nested under current trace/span
        """
        pass

    def on_function_tool_call_id(self, span: "Span[FunctionSpanData]", call_id: str) -> None:
        """Receive a tool call ID after `on_span_start` for a runner function tool.

        Override this method on a `TracingProcessor` subclass to opt in. The
        default provider passes the ID even with `trace_include_sensitive_data=False`.
        Treat it as untrusted and potentially sensitive. The SDK does not add
        the ID to the shared span or its export.

        Match by span. A guardrail or approval can stop the tool from running.
        After approval, a new span can have the same call ID. This callback
        excludes manual spans, other kinds of tools and runs with tracing disabled.
        """
        return None

    def on_agent_run_start(self, span: "Span[AgentSpanData]") -> None:
        """Receive the agent span when the runner starts it, before the agent does any work.

        Override this method on a `TracingProcessor` subclass to opt in. Use it to
        set up per-agent counters, so an agent that makes no calls reports zero.
        On resume it fires before approved tools run, even when `on_agent_start`
        hooks do not. It excludes manual `agent_span()` calls and runs with tracing
        disabled.
        """
        return None

    def on_model_call_start(self, span: "Span[AgentSpanData]") -> None:
        """Receive the runner's agent span just before it calls the model.

        The runner calls this once for a logical model call, even if it retries.
        A failed start hook does not count. The callback carries no prompt or instructions.
        """
        return None

    def on_model_call_end(self, span: "Span[AgentSpanData]", usage: "Usage") -> None:
        """Receive the runner's agent span when it records usage for a model call.

        Each processor receives its own copy of the SDK counters, including any
        per-request counts across retries. This includes usage reported on failure.
        A failed call without recorded usage has no end callback. The callback
        carries no model output.
        """
        return None

    def on_local_tool_start(self, span: "Span[AgentSpanData]") -> None:
        """Receive the agent span after the local tool's start hooks succeed.

        This counts tool starts. Argument validation can still prevent the
        function body from running. Local tools include function, computer,
        shell, local shell, apply patch and custom tools. The callback carries no
        tool object, arguments or results.
        """
        return None

    def on_span_exception(self, span: "Span[Any]", exception_type: type[BaseException]) -> None:
        """Receive the exception type before the SDK ends a failed span.

        Override this method to record failures, including cancellation. An exception
        handled inside the span, such as a tool error converted to output, does not
        end the span. Check `span.error` for those errors.

        The SDK passes the type that reached the span boundary, even when tracing
        excludes sensitive data. If the SDK already replaced a sensitive error, this
        is the replacement's type. The SDK never passes the exception object to this
        callback or adds the type to the span export.
        """
        return None

    def on_trace_exception(self, trace: "Trace", exception_type: type[BaseException]) -> None:
        """Receive the exception type before the SDK ends a failed trace.

        Override this method for `with trace(...)` blocks and runner-created traces.
        For streamed runs, this includes errors the runner stores for the reader.
        If the caller owns the trace, only an error escaping its block counts.
        The same privacy rules apply as for `on_span_exception`.
        """
        return None

    @abc.abstractmethod
    def on_span_end(self, span: "Span[Any]") -> None:
        """Called when a span completes execution.

        Args:
            span: The completed span containing execution results.

        Notes:
            - Called synchronously when span finishes
            - Should not block or raise exceptions
            - Good time to export/process the individual span
        """
        pass

    @abc.abstractmethod
    def shutdown(self) -> None:
        """Called when the application stops to clean up resources.

        Should perform any necessary cleanup like:
        - Flushing queued traces/spans
        - Closing connections
        - Releasing resources
        """
        pass

    @abc.abstractmethod
    def force_flush(self) -> None:
        """Forces immediate processing of any queued traces/spans.

        Notes:
            - Should process all queued items before returning
            - Useful before shutdown or when immediate processing is needed
            - May block while processing completes
        """
        pass


class TracingExporter(abc.ABC):
    """Exports traces and spans. For example, could log them or send them to a backend."""

    @abc.abstractmethod
    def export(self, items: list["Trace | Span[Any]"]) -> None:
        """Exports a list of traces and spans.

        Args:
            items: The items to export.
        """
        pass


def _notify_exception(
    processor: TracingProcessor, method: str, target: Any, exception_type: type[BaseException]
) -> None:
    """Notify only processors that override the optional callback."""
    try:
        cls = type(processor)
        if issubclass(cls, TracingProcessor) and getattr(cls, method) is not getattr(
            TracingProcessor, method
        ):
            getattr(processor, method)(target, exception_type)
    except (Exception, asyncio.CancelledError):
        # A cancelled export must not replace the failure or interrupt cleanup.
        with suppress(Exception, asyncio.CancelledError):
            logger.error("Error in trace processor during %s", method)
