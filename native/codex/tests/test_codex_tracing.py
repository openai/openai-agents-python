from __future__ import annotations

import asyncio
import subprocess
import sys
from collections.abc import Iterator
from hashlib import sha256
from pathlib import Path

import pytest

pytest.importorskip("opentelemetry.sdk.trace")

from opentelemetry import trace
from opentelemetry.sdk.trace import Span, SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from openai_agents.codex import Agent, CommandExecutionItem, ItemCompleted, RunEvent, RunResult
from openai_agents.codex.extensions.tracing import trace_stream
from openai_agents.codex.testing import MockModel


@pytest.fixture
def recording() -> Iterator[tuple[TracerProvider, InMemorySpanExporter]]:
    class TrackStarts(SpanProcessor):
        def __init__(self) -> None:
            self.started: list[Span] = []

        def on_start(self, span, parent_context=None) -> None:
            del parent_context
            self.started.append(span)

    starts = TrackStarts()
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(starts)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    try:
        yield provider, exporter
    finally:
        provider.shutdown()
        assert all(not span.is_recording() for span in starts.started)


def test_installed_stream_exports_parented_metadata_only(
    mock_model: MockModel,
    workspace: Path,
    recording: tuple[TracerProvider, InMemorySpanExporter],
) -> None:
    provider, exporter = recording
    tracer = provider.get_tracer(__name__)
    mock_model.call("exec_command", {"cmd": "printf private-command-output"})
    mock_model.reply("private-answer")

    async def run() -> list[RunEvent]:
        with tracer.start_as_current_span("business") as parent:
            async with trace_stream(
                Agent(model="fixture").stream("private-prompt", workspace=workspace),
                tracer=tracer,
                correlation_id="business-run",
            ) as events:
                observed = [event async for event in events]
                assert isinstance(observed[-1], RunResult)
                assert (await events.get_final_result()) is observed[-1]
                assert trace.get_current_span() is parent
                return observed

    observed = asyncio.run(run())
    spans = exporter.get_finished_spans()
    business = next(span for span in spans if span.name == "business")
    run_span = next(span for span in spans if span.name == "codex.run")
    turn = next(span for span in spans if span.name == "codex.turn")
    assert run_span.parent is not None and run_span.parent.span_id == business.context.span_id
    assert turn.parent is not None and turn.parent.span_id == run_span.context.span_id
    assert all(span.context.trace_id == business.context.trace_id for span in spans)
    assert run_span.attributes["codex.outcome"] == "completed"
    assert run_span.attributes["codex.correlation.id_hash"] == sha256(b"business-run").hexdigest()
    events = run_span.events
    assert [event.name for event in events] == [event.type for event in observed]
    assert [event.attributes["codex.sequence"] for event in events] == list(range(len(events)))
    assert [event.timestamp for event in events] == sorted(event.timestamp for event in events)
    elapsed = [event.attributes["codex.elapsed_ns"] for event in events]
    assert elapsed == sorted(elapsed)
    assert any(event.name == "response_completed" for event in events)
    commands = [
        event for event in events if event.attributes.get("codex.item.type") == "command_execution"
    ]
    assert commands
    assert any(event.name == "item_completed" for event in commands), commands
    completed_commands = [
        event.item
        for event in observed
        if isinstance(event, ItemCompleted) and isinstance(event.item, CommandExecutionItem)
    ]
    for command in completed_commands:
        exported_command = next(event for event in commands if event.name == "item_completed")
        assert exported_command.attributes["codex.command.status"] == command.status
        assert exported_command.attributes.get("codex.command.exit_code") == command.exit_code
        assert exported_command.attributes.get("codex.command.duration_ms") == command.duration_ms
    exported = repr([(span.attributes, span.events, span.status) for span in spans])
    for secret in ("private-prompt", "private-answer", "private-command-output", str(workspace)):
        assert secret not in exported
    assert not any("model" in span.name for span in spans)


def test_disabled_tracing_preserves_the_original_stream(
    mock_model: MockModel,
    workspace: Path,
    recording: tuple[TracerProvider, InMemorySpanExporter],
) -> None:
    _, exporter = recording
    mock_model.reply("Done")

    async def run() -> None:
        original = Agent(model="fixture").stream("Continue", workspace=workspace)
        async with trace_stream(original, correlation_id="unused") as events:
            assert events is original
            assert (await events.get_final_result()).final_output == "Done"

    asyncio.run(run())
    assert exporter.get_finished_spans() == ()


@pytest.mark.parametrize("close", [False, True])
def test_detached_traced_turn_owns_its_spans_until_completion(
    mock_model: MockModel,
    recording: tuple[TracerProvider, InMemorySpanExporter],
    close: bool,
) -> None:
    from openai_agents.codex import function_tool

    provider, exporter = recording
    mock_model.call("wait", {})
    if not close:
        mock_model.reply("Done")

    async def run() -> None:
        started, release = asyncio.Event(), asyncio.Event()

        @function_tool
        async def wait() -> str:
            started.set()
            await release.wait()
            return "private-receipt"

        agent = Agent(model="test", tools=[wait])
        async with trace_stream(
            agent.stream("Wait"), tracer=provider.get_tracer(__name__)
        ) as events:
            await events.detach()
            await started.wait()
        assert not any(span.name == "codex.run" for span in exporter.get_finished_spans())
        if close:
            await events.aclose()
            with pytest.raises(asyncio.CancelledError):
                await events.get_final_result()
        else:
            release.set()
            assert (await events.get_final_result()).output_text == "Done"

    asyncio.run(asyncio.wait_for(run(), 15))
    (root,) = [span for span in exporter.get_finished_spans() if span.name == "codex.run"]
    assert root.attributes is not None
    assert root.attributes["codex.outcome"] == ("cancelled" if close else "completed")
    assert "private-receipt" not in repr(root.attributes)


def test_explicit_parent_and_unused_stream_close(
    recording: tuple[TracerProvider, InMemorySpanExporter],
) -> None:
    provider, exporter = recording
    tracer = provider.get_tracer(__name__)
    parent = tracer.start_span("business")
    context = trace.set_span_in_context(parent)

    async def run() -> None:
        async with trace_stream(
            Agent(model="fixture").stream("Never started"), tracer=tracer, context=context
        ):
            assert trace.get_current_span() is not parent

    try:
        asyncio.run(run())
        spans = exporter.get_finished_spans()
        assert len(spans) == 1
        assert spans[0].parent is not None
        assert spans[0].parent.span_id == parent.get_span_context().span_id
        assert spans[0].attributes["codex.outcome"] == "closed"
        assert spans[0].events == ()
        assert parent.is_recording()
    finally:
        parent.end()


@pytest.mark.parametrize("consumer_failure", [False, True])
def test_early_close_and_consumer_failure_close_observed_spans(
    mock_model: MockModel,
    workspace: Path,
    recording: tuple[TracerProvider, InMemorySpanExporter],
    consumer_failure: bool,
) -> None:
    provider, exporter = recording
    mock_model.reply("private-answer")
    failure = ValueError("private-consumer-error")

    async def run() -> None:
        async with trace_stream(
            Agent(model="fixture").stream("Continue", workspace=workspace),
            tracer=provider.get_tracer(__name__),
        ) as events:
            # Reach the real response before closing so the script is consumed deterministically.
            async for event in events:
                if event.type == "response_completed":
                    if consumer_failure:
                        raise failure
                    break

    if consumer_failure:
        with pytest.raises(ValueError) as caught:
            asyncio.run(run())
        assert caught.value is failure
    else:
        asyncio.run(run())
    spans = exporter.get_finished_spans()
    assert {span.name for span in spans} >= {"codex.run", "codex.turn"}
    outcome = "failed" if consumer_failure else "closed"
    assert all(span.end_time is not None for span in spans)
    root = next(span for span in spans if span.name == "codex.run")
    assert root.attributes["codex.outcome"] == outcome
    assert "private-consumer-error" not in repr(root)


def test_tool_failure_preserves_error_without_exporting_its_chain(
    mock_model: MockModel,
    workspace: Path,
    recording: tuple[TracerProvider, InMemorySpanExporter],
) -> None:
    from openai_agents.codex import ToolError
    from openai_agents.codex.tool import tool

    @tool
    def fail() -> str:
        raise ValueError("private-tool-error")

    mock_model.call("fail", {})
    provider, exporter = recording

    async def run() -> None:
        async with trace_stream(
            Agent(model="fixture", tools=[fail]).stream("Continue", workspace=workspace),
            tracer=provider.get_tracer(__name__),
        ) as events:
            await events.get_final_result()

    with pytest.raises(ToolError) as caught:
        asyncio.run(run())
    assert isinstance(caught.value.__cause__, ValueError)
    spans = exporter.get_finished_spans()
    root = next(span for span in spans if span.name == "codex.run")
    assert root.attributes["codex.outcome"] == "failed"
    assert root.status.status_code is trace.StatusCode.ERROR
    assert "private-tool-error" not in repr([(s.attributes, s.events, s.status) for s in spans])


def test_cancelling_real_python_tool_closes_stream_and_spans(
    mock_model: MockModel,
    workspace: Path,
    recording: tuple[TracerProvider, InMemorySpanExporter],
) -> None:
    from openai_agents.codex.tool import tool

    provider, exporter = recording
    mock_model.call("wait_for_release", {})

    async def run() -> None:
        entered = asyncio.Event()
        stopped = asyncio.Event()

        @tool
        async def wait_for_release() -> str:
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()
            return "Unreachable"

        async def consume() -> None:
            async with trace_stream(
                Agent(model="fixture", tools=[wait_for_release]).stream(
                    "Continue", workspace=workspace
                ),
                tracer=provider.get_tracer(__name__),
            ) as events:
                await events.get_final_result()

        task = asyncio.create_task(consume())
        try:
            await asyncio.wait_for(entered.wait(), 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 5)
            assert stopped.is_set()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())
    spans = exporter.get_finished_spans()
    root = next(span for span in spans if span.name == "codex.run")
    turn = next(span for span in spans if span.name == "codex.turn")
    assert root.attributes["codex.outcome"] == "cancelled"
    assert turn.attributes["codex.outcome"] == "cancelled"
    assert all(span.end_time is not None for span in spans)


def test_retry_events_preserve_order_without_error_payloads(
    mock_model: MockModel,
    workspace: Path,
    recording: tuple[TracerProvider, InMemorySpanExporter],
) -> None:
    provider, exporter = recording
    mock_model.events(
        {"type": "response.created", "response": {"id": "retry-response"}},
        {
            "type": "response.failed",
            "response": {
                "id": "retry-response",
                "error": {"code": "server_error", "message": "private-retry-error"},
            },
        },
    )
    mock_model.reply("Recovered")

    async def run() -> list[str]:
        async with trace_stream(
            Agent(model="fixture").stream("Continue", workspace=workspace),
            tracer=provider.get_tracer(__name__),
        ) as events:
            return [event.type async for event in events]

    observed = asyncio.run(run())
    root = next(span for span in exporter.get_finished_spans() if span.name == "codex.run")
    assert [event.name for event in root.events] == observed
    assert "retrying" in observed
    assert root.attributes["codex.outcome"] == "completed"
    assert "private-retry-error" not in repr((root.attributes, root.events, root.status))


def test_consumer_error_survives_source_cleanup_failure(
    mock_model: MockModel,
    workspace: Path,
    recording: tuple[TracerProvider, InMemorySpanExporter],
) -> None:
    from contextlib import asynccontextmanager

    from openai_agents.codex import StoredConversation

    class FailingStore:
        @asynccontextmanager
        async def lock(self, _conversation_id: str):
            try:
                yield StoredConversation(None)
            finally:
                raise OSError("private-store-error")

    mock_model.reply("Done")
    provider, exporter = recording
    failure = ValueError("private-consumer-error")

    async def run() -> None:
        async with trace_stream(
            Agent(model="fixture").stream(
                "Continue", workspace=workspace, store=FailingStore(), conversation_id="test"
            ),
            tracer=provider.get_tracer(__name__),
        ) as events:
            async for event in events:
                if event.type == "response_completed":
                    raise failure

    with pytest.raises(ValueError) as caught:
        asyncio.run(run())
    assert caught.value is failure
    root = next(span for span in exporter.get_finished_spans() if span.name == "codex.run")
    assert root.attributes["codex.outcome"] == "failed"
    assert "private-store-error" not in repr((root.attributes, root.events, root.status))


def test_public_file_change_stream_exports_counts_without_paths_or_diff(
    recording: tuple[TracerProvider, InMemorySpanExporter],
) -> None:
    from dataclasses import replace

    from openai_agents.codex import (
        FileChange,
        FileChangeItem,
        ItemCompleted,
        ItemStarted,
        RunError,
        TurnStarted,
        TurnStream,
    )

    provider, exporter = recording
    item = FileChangeItem(
        id="private-item-id",
        raw={"private-raw": "private-raw"},
        status="in_progress",
        changes=[FileChange(path="private-path", kind="add", diff="private-diff")],
    )
    failure = RunError("private-error", code="test_failure")

    async def source():
        # This typed public stream isolates file-change export from host sandbox availability.
        yield TurnStarted(turn_id="private-turn-id")
        yield ItemStarted(item=item)
        yield ItemCompleted(item=replace(item, status="completed"))
        raise failure

    async def run() -> None:
        async with trace_stream(
            TurnStream(source()),
            tracer=provider.get_tracer(__name__),
        ) as events:
            async for _ in events:
                pass

    with pytest.raises(RunError) as caught:
        asyncio.run(run())
    assert caught.value is failure
    spans = exporter.get_finished_spans()
    root = next(span for span in spans if span.name == "codex.run")
    changes = [
        event for event in root.events if event.attributes.get("codex.item.type") == "file_change"
    ]
    assert len(changes) == 2
    assert all(event.attributes["codex.change.add.count"] == 1 for event in changes)
    item_span = next(span for span in spans if span.name == "codex.item.file_change")
    turn = next(span for span in spans if span.name == "codex.turn")
    assert item_span.parent is not None and item_span.parent.span_id == turn.context.span_id
    assert item_span.attributes["codex.outcome"] == "completed"
    assert turn.attributes["codex.outcome"] == "failed"
    assert root.start_time <= turn.start_time <= item_span.start_time
    assert item_span.end_time <= turn.end_time <= root.end_time
    assert "private-" not in repr([(span.attributes, span.events, span.status) for span in spans])


def test_processor_failures_do_not_change_success(
    mock_model: MockModel,
    workspace: Path,
) -> None:
    from opentelemetry.sdk.trace import SpanProcessor

    class FailingProcessor(SpanProcessor):
        def __init__(self) -> None:
            self.ended: list = []

        def on_end(self, span) -> None:
            self.ended.append(span)
            raise ValueError("private-export-error")

    processor = FailingProcessor()
    provider = TracerProvider()
    provider.add_span_processor(processor)
    mock_model.reply("Done")

    async def run() -> None:
        async with trace_stream(
            Agent(model="fixture").stream("Continue", workspace=workspace),
            tracer=provider.get_tracer(__name__),
        ) as events:
            assert (await events.get_final_result()).final_output == "Done"

    try:
        asyncio.run(run())
        assert {span.name for span in processor.ended} >= {"codex.run", "codex.turn"}
        assert all(span.end_time is not None for span in processor.ended)
    finally:
        provider.shutdown()


def test_disabled_extension_imports_without_opentelemetry() -> None:
    script = """
import asyncio
import sys

class RejectTelemetryImports:
    def find_spec(self, fullname, path=None, target=None):
        if fullname.startswith("opentelemetry"):
            raise AssertionError("Disabled tracing imported an optional dependency")

sys.meta_path.insert(0, RejectTelemetryImports())
from openai_agents.codex import RunWarning, TurnStream
from openai_agents.codex.extensions.tracing import trace_stream

async def source():
    yield RunWarning(message="private-message")

async def run():
    original = TurnStream(source())
    async with trace_stream(original) as events:
        assert events is original
        assert [event.type async for event in events] == ["warning"]

asyncio.run(run())
"""
    result = subprocess.run(
        [sys.executable, "-I", "-c", script], capture_output=True, text=True, timeout=10
    )
    assert result.returncode == 0, result.stderr


def test_engine_failure_exports_only_error_metadata(
    mock_model: MockModel,
    workspace: Path,
    recording: tuple[TracerProvider, InMemorySpanExporter],
) -> None:
    from openai_agents.codex import RunError

    mock_model.events(
        {
            "type": "response.failed",
            "response": {
                "id": "private-response-id",
                "error": {"code": "context_length_exceeded", "message": "private-engine-error"},
            },
        }
    )
    provider, exporter = recording

    async def run() -> None:
        async with trace_stream(
            Agent(model="fixture").stream("Continue", workspace=workspace),
            tracer=provider.get_tracer(__name__),
        ) as events:
            await events.get_final_result()

    with pytest.raises(RunError):
        asyncio.run(run())
    spans = exporter.get_finished_spans()
    root = next(span for span in spans if span.name == "codex.run")
    assert root.attributes["codex.outcome"] == "failed"
    assert root.status.status_code is trace.StatusCode.ERROR
    assert "codex.error.code_hash" in root.attributes
    assert not any(event.name == "result" for event in root.events)
    assert "private-" not in repr([(span.attributes, span.events, span.status) for span in spans])
