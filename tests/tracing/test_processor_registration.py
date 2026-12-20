from collections.abc import Iterator
from typing import Any

import pytest

from agents import Agent, Runner, get_trace_processors, remove_trace_processor, tracing
from agents.tracing import Span, Trace, TracingProcessor
from agents.tracing.provider import DefaultTraceProvider


class Recorder(TracingProcessor):
    def __init__(self, name: str, events: list[tuple[str, str]]) -> None:
        self.name = name
        self.events = events
        self.stopped = False

    def on_trace_start(self, trace: Trace) -> None:
        self.events.append((self.name, "trace_start"))

    def on_trace_end(self, trace: Trace) -> None:
        self.events.append((self.name, "trace_end"))

    def on_span_start(self, span: Span[Any]) -> None:
        self.events.append((self.name, "span_start"))

    def on_span_end(self, span: Span[Any]) -> None:
        self.events.append((self.name, "span_end"))

    def shutdown(self) -> None:
        self.stopped = True

    def force_flush(self) -> None:
        pass


@pytest.fixture
def provider() -> Iterator[DefaultTraceProvider]:
    original = tracing.get_trace_provider()
    provider = DefaultTraceProvider()
    tracing.set_trace_provider(provider)
    try:
        yield provider
    finally:
        tracing.set_trace_provider(original)
        provider.shutdown()


def test_timed_shutdown_respects_positional_only_timeout(provider: DefaultTraceProvider) -> None:
    calls: list[tuple[str, float | None]] = []

    class Positional(Recorder):
        def shutdown(self, timeout: float | None = None, /) -> None:
            calls.append((self.name, timeout))

    class Mixed(Recorder):
        def shutdown(self, timeout: float | None = None, /, **kwargs: Any) -> None:
            if kwargs:
                raise TypeError("Unexpected keyword")
            calls.append((self.name, timeout))

    class Keyword(Recorder):
        def shutdown(self, *, timeout: float | None = None) -> None:
            calls.append((self.name, timeout))

    class Generic(Recorder):
        def shutdown(self, **kwargs: Any) -> None:
            calls.append((self.name, kwargs.get("timeout")))

    provider.set_processors(
        [
            Positional("positional", []),
            Mixed("mixed", []),
            Keyword("keyword", []),
            Generic("generic", []),
        ]
    )
    provider.shutdown(timeout=5.0)

    assert calls[:2] == [("positional", None), ("mixed", None)]
    assert [name for name, _ in calls[2:]] == ["keyword", "generic"]
    assert all(timeout is not None and 0 < timeout <= 5.0 for _, timeout in calls[2:])


def test_snapshot_and_remove_preserve_other_processors(provider: DefaultTraceProvider) -> None:
    events: list[tuple[str, str]] = []
    first, owned, last = [Recorder(name, events) for name in ("first", "owned", "last")]
    tracing.set_trace_processors([first, owned, last])
    snapshot = get_trace_processors()
    assert isinstance(snapshot, tuple)
    assert snapshot == (first, owned, last)
    assert get_trace_processors is tracing.get_trace_processors
    assert remove_trace_processor is tracing.remove_trace_processor

    assert remove_trace_processor(owned) is None
    tracing.remove_trace_processor(owned)
    with tracing.trace("after removal"):
        with tracing.custom_span("sample"):
            pass
    assert events == [
        (name, event)
        for event in ("trace_start", "span_start", "span_end", "trace_end")
        for name in ("first", "last")
    ]
    assert not owned.stopped
    tracing.add_trace_processor(owned)
    assert tracing.get_trace_processors() == (first, last, owned)
    tracing.set_trace_processors([])
    assert tracing.get_trace_processors() == ()
    assert snapshot == (first, owned, last)
    tracing.set_trace_processors(list(snapshot))
    assert tracing.get_trace_processors() == snapshot
    owned.shutdown()
    assert owned.stopped


def test_removal_uses_identity_and_removes_all_duplicates(provider: DefaultTraceProvider) -> None:
    class EqualRecorder(Recorder):
        def __eq__(self, other: object) -> bool:
            raise AssertionError("Processor equality must not be called")

    first = EqualRecorder("first", [])
    other = EqualRecorder("other", [])
    tracing.set_trace_processors([first, other, first])
    tracing.remove_trace_processor(EqualRecorder("absent", []))
    assert len(tracing.get_trace_processors()) == 3
    tracing.remove_trace_processor(first)
    remaining = tracing.get_trace_processors()
    assert len(remaining) == 1
    assert remaining[0] is other


def test_removal_during_callback_preserves_current_dispatch(provider: DefaultTraceProvider) -> None:
    events: list[tuple[str, str]] = []

    class RemovingRecorder(Recorder):
        def on_trace_start(self, trace: Trace) -> None:
            super().on_trace_start(trace)
            tracing.remove_trace_processor(later)

    first = RemovingRecorder("first", events)
    later = Recorder("later", events)
    tracing.set_trace_processors([first, later])
    with tracing.trace("remove during callback"):
        pass
    assert events == [("first", "trace_start"), ("later", "trace_start"), ("first", "trace_end")]
    assert not later.stopped


def test_registration_during_active_span_preserves_existing_dispatch(
    provider: DefaultTraceProvider,
) -> None:
    events: list[tuple[str, str]] = []
    first, later = [Recorder(name, events) for name in ("first", "later")]
    tracing.add_trace_processor(first)
    with tracing.trace("active"):
        with tracing.custom_span("sample"):
            tracing.remove_trace_processor(first)
            tracing.add_trace_processor(later)
    assert events == [
        ("first", "trace_start"),
        ("first", "span_start"),
        ("later", "span_end"),
        ("later", "trace_end"),
    ]


@pytest.mark.asyncio
async def test_removing_absent_processor_preserves_tool_call_notification(
    provider: DefaultTraceProvider,
) -> None:
    from agents.decorators import tool
    from agents.testing import ScriptedModel, assistant_message, function_call
    from agents.tracing.span_data import FunctionSpanData

    seen: list[str] = []
    absent = Recorder("absent", [])

    class Processor(Recorder):
        def on_span_start(self, span: Span[Any]) -> None:
            tracing.remove_trace_processor(absent)

        def on_function_tool_call_id(self, span: Span[FunctionSpanData], call_id: str) -> None:
            seen.append(call_id)

    tracing.add_trace_processor(Processor("registered", []))

    @tool
    def lookup() -> str:
        return "ok"

    model = ScriptedModel(
        [[function_call("lookup", {}, call_id="call_123")], [assistant_message("done")]]
    )
    result = await Runner.run(Agent(name="test", model=model, tools=[lookup]), "go")
    assert result.final_output == "done"
    assert seen == ["call_123"]
