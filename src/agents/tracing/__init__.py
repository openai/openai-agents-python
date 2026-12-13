from .config import TracingConfig
from .context import TraceCtxManager
from .create import (
    agent_span,
    custom_span,
    function_span,
    generation_span,
    get_current_span,
    get_current_trace,
    guardrail_span,
    handoff_span,
    mcp_tools_span,
    response_span,
    speech_group_span,
    speech_span,
    task_span,
    trace,
    transcription_span,
    turn_span,
)
from .processor_interface import TracingProcessor
from .processors import default_exporter
from .provider import TraceProvider
from .setup import get_trace_provider, set_trace_provider
from .span_data import (
    AgentSpanData,
    CustomSpanData,
    FunctionSpanData,
    GenerationSpanData,
    GuardrailSpanData,
    HandoffSpanData,
    MCPListToolsSpanData,
    ResponseSpanData,
    SpanData,
    SpeechGroupSpanData,
    SpeechSpanData,
    TaskSpanData,
    TranscriptionSpanData,
    TurnSpanData,
)
from .spans import Span, SpanError
from .traces import Trace
from .util import gen_span_id, gen_trace_id

__all__ = [
    "add_trace_processor",
    "agent_span",
    "custom_span",
    "flush_traces",
    "function_span",
    "generation_span",
    "get_current_span",
    "get_current_trace",
    "get_trace_provider",
    "get_trace_processors",
    "guardrail_span",
    "handoff_span",
    "response_span",
    "remove_trace_processor",
    "set_trace_processors",
    "set_trace_provider",
    "set_tracing_disabled",
    "TracingConfig",
    "TraceCtxManager",
    "trace",
    "task_span",
    "turn_span",
    "Trace",
    "SpanError",
    "Span",
    "SpanData",
    "AgentSpanData",
    "CustomSpanData",
    "FunctionSpanData",
    "GenerationSpanData",
    "GuardrailSpanData",
    "HandoffSpanData",
    "MCPListToolsSpanData",
    "ResponseSpanData",
    "SpeechGroupSpanData",
    "SpeechSpanData",
    "TaskSpanData",
    "TranscriptionSpanData",
    "TurnSpanData",
    "TracingProcessor",
    "TraceProvider",
    "gen_trace_id",
    "gen_span_id",
    "speech_group_span",
    "speech_span",
    "transcription_span",
    "mcp_tools_span",
]


def add_trace_processor(span_processor: TracingProcessor) -> None:
    """
    Adds a new trace processor. This processor will receive all traces/spans.
    """
    get_trace_provider().register_processor(span_processor)


def set_trace_processors(processors: list[TracingProcessor]) -> None:
    """
    Set the list of trace processors. This will replace the current list of processors.
    """
    get_trace_provider().set_processors(processors)


def get_trace_processors() -> tuple[TracingProcessor, ...]:
    """Return an immutable snapshot of processors in registration order.

    Later registration changes do not alter this tuple. To restore it with
    ``set_trace_processors(list(snapshot))``, coordinate changes between traces;
    snapshot and restore are not atomic with respect to other registrations.
    Custom providers must opt in by implementing ``get_processors``; otherwise
    this raises ``NotImplementedError``.
    """
    return get_trace_provider().get_processors()


def remove_trace_processor(processor: TracingProcessor) -> None:
    """Remove all registrations of this exact processor instance.

    Missing instances are ignored by the default provider. Remove processors
    between traces: removal does not wait for callbacks already in progress or
    balance active traces/spans. It does not flush or shut down the processor;
    its owner remains responsible for cleanup after its work finishes.
    Custom providers must opt in by implementing ``remove_processor``; otherwise
    this raises ``NotImplementedError``.
    """
    get_trace_provider().remove_processor(processor)


def set_tracing_disabled(disabled: bool) -> None:
    """
    Set whether tracing is globally disabled.
    """
    get_trace_provider().set_disabled(disabled)


def set_tracing_export_api_key(api_key: str) -> None:
    """
    Set the OpenAI API key for the backend exporter.
    """
    default_exporter().set_api_key(api_key)


def flush_traces() -> None:
    """Force immediate export of buffered traces and spans.

    The default ``BatchTraceProcessor`` already exports traces periodically in the
    background. Call this when a worker, background job, or request handler needs
    traces to be visible immediately after a unit of work finishes instead of
    waiting for the next scheduled flush.
    """
    get_trace_provider().force_flush()
