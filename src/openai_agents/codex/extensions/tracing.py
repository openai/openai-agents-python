"""Opt-in OpenTelemetry spans for the public Codex stream observation boundary.

Applications supply a tracer and own its provider, export, flush, and shutdown.

OpenTelemetry's API is required only with a tracer. No global provider is configured.

Use ``async with trace_stream(agent.stream(...), tracer=tracer) as events``.

Spans measure Python observation time, including consumer backpressure, not native execution time.

Only public item starts create item spans. Completed-only tools and responses remain events.

No model start or native child-agent hierarchy is inferred.

Explicit ``context`` selects a business parent; otherwise the current context is captured.

SDK spans are never attached to the application context.

Export excludes payloads, commands, paths, diffs, messages, exception text and raw records.

Identifiers and tool names are SHA-256 digests for equality correlation, not anonymization.

Supply an opaque ``correlation_id``; guessable values remain guessable after hashing.

Original events and results remain unchanged. Exit the async context even after breaking iteration.

Export is best effort. Delivery and retention limits belong to the application provider.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import asynccontextmanager
from hashlib import sha256
from time import monotonic_ns, time_ns
from typing import TYPE_CHECKING, TypeVar

from openai_agents.codex.errors import RunError
from openai_agents.codex.events import (
    CommandOutputDelta,
    GuardianAssessment,
    HookCompleted,
    HookStarted,
    ItemCompleted,
    ItemStarted,
    PlanDelta,
    ReasoningSummaryDelta,
    ResponseCompleted,
    RunEvent,
    RunRetrying,
    TextDelta,
    TurnStarted,
)
from openai_agents.codex.items import (
    CommandExecutionItem,
    FileChangeItem,
    ToolCallItem,
    ToolCallOutputItem,
)
from openai_agents.codex.result import RunResult
from openai_agents.codex.stream import TurnStream

if TYPE_CHECKING:
    from opentelemetry.context import Context
    from opentelemetry.trace import Span, Tracer

__all__ = ["trace_stream"]

_Attribute = str | int | bool
_T = TypeVar("_T")


def _attempt(callback: Callable[[], _T]) -> _T | None:
    try:
        return callback()
    except Exception:
        # Exporter failures must not expose their payloads or replace application failures.
        return None


def _digest(value: str) -> str:
    return sha256(value.encode()).hexdigest()


def _metadata(event: RunEvent) -> dict[str, _Attribute]:
    attributes: dict[str, _Attribute] = {}
    if isinstance(event, (TurnStarted, RunResult)):
        attributes["codex.turn.id_hash"] = _digest(event.turn_id)
    if isinstance(event, RunResult):
        attributes["codex.session.id_hash"] = _digest(event.session_id)
    if isinstance(event, (HookStarted, HookCompleted, GuardianAssessment)):
        attributes["codex.thread.id_hash"] = _digest(event.thread_id)
    if isinstance(event, (HookStarted, HookCompleted)) and event.turn_id is not None:
        attributes["codex.turn.id_hash"] = _digest(event.turn_id)
    if isinstance(event, RunRetrying):
        attributes["codex.retry.code_hash"] = _digest(event.code)
    if isinstance(event, ResponseCompleted):
        attributes["codex.response.id_hash"] = _digest(event.response.response_id)
        tokens = event.response.tokens
        if tokens is not None:
            for name in (
                "input_tokens",
                "cached_input_tokens",
                "cache_write_input_tokens",
                "output_tokens",
                "reasoning_output_tokens",
                "total_tokens",
            ):
                attributes[f"codex.usage.{name}"] = getattr(tokens, name)
    if isinstance(event, (ItemStarted, ItemCompleted)):
        item = event.item
        attributes["codex.item.type"] = item.type
        if item.id is not None:
            attributes["codex.item.id_hash"] = _digest(item.id)
        if isinstance(item, (ToolCallItem, ToolCallOutputItem)) and item.call_id is not None:
            attributes["codex.tool.call_id_hash"] = _digest(item.call_id)
        if isinstance(item, ToolCallItem):
            attributes["codex.tool.name_hash"] = _digest(item.name)
            if item.namespace is not None:
                attributes["codex.tool.namespace_hash"] = _digest(item.namespace)
        if isinstance(item, ToolCallOutputItem) and item.success is not None:
            attributes["codex.tool.success"] = item.success
        if isinstance(item, CommandExecutionItem):
            attributes["codex.command.status"] = item.status
            if item.exit_code is not None:
                attributes["codex.command.exit_code"] = item.exit_code
            if item.duration_ms is not None:
                attributes["codex.command.duration_ms"] = item.duration_ms
        if isinstance(item, FileChangeItem):
            attributes["codex.change.status"] = item.status
            attributes["codex.change.count"] = len(item.changes)
            for kind in ("add", "update", "delete"):
                attributes[f"codex.change.{kind}.count"] = sum(
                    change.kind == kind for change in item.changes
                )
    if isinstance(event, (TextDelta, ReasoningSummaryDelta, CommandOutputDelta, PlanDelta)):
        attributes["codex.item.id_hash"] = _digest(event.item_id)
    return attributes


class _Observation:
    def __init__(self, tracer: Tracer, context: Context | None, correlation_id: str | None) -> None:
        from opentelemetry import context as otel_context, trace

        self.tracer = tracer
        self.context = context if context is not None else otel_context.get_current()
        self.started = monotonic_ns()
        self.sequence = 0
        self.outcome = "closed"
        attributes = (
            {"codex.correlation.id_hash": _digest(correlation_id)}
            if correlation_id is not None
            else {}
        )
        self.root = _attempt(
            lambda: tracer.start_span("codex.run", context=self.context, attributes=attributes)
        )
        self.run_context = (
            trace.set_span_in_context(self.root, self.context) if self.root is not None else None
        )
        self.turn: Span | None = None
        self.items: dict[str, Span] = {}

    def _end(self, span: Span | None, outcome: str) -> None:
        if span is not None:
            from opentelemetry.trace import StatusCode

            _attempt(lambda: span.set_attribute("codex.outcome", outcome))
            if outcome == "failed":
                _attempt(lambda: span.set_status(StatusCode.ERROR))
            _attempt(span.end)

    def _close_turn(self, outcome: str) -> None:
        for span in self.items.values():
            self._end(span, "incomplete" if outcome == "completed" else outcome)
        self.items.clear()
        self._end(self.turn, outcome)
        self.turn = None

    def observe(self, event: RunEvent) -> None:
        from opentelemetry.trace import set_span_in_context

        attributes = _metadata(event)
        attributes["codex.sequence"] = self.sequence
        attributes["codex.elapsed_ns"] = monotonic_ns() - self.started
        self.sequence += 1
        if self.root is None:
            return
        root = self.root
        _attempt(lambda: root.add_event(event.type, attributes=attributes, timestamp=time_ns()))
        if isinstance(event, TurnStarted):
            self._close_turn("incomplete")
            self.turn = _attempt(
                lambda: self.tracer.start_span(
                    "codex.turn", context=self.run_context, attributes=_metadata(event)
                )
            )
        elif isinstance(event, ItemStarted) and event.item.id is not None:
            item_id = event.item.id
            self._end(self.items.pop(item_id, None), "incomplete")
            parent = (
                set_span_in_context(self.turn, self.run_context)
                if self.turn is not None
                else self.run_context
            )
            span = _attempt(
                lambda: self.tracer.start_span(
                    f"codex.item.{event.item.type}", context=parent, attributes=_metadata(event)
                )
            )
            if span is not None:
                self.items[item_id] = span
        elif isinstance(event, ItemCompleted) and event.item.id is not None:
            span = self.items.pop(event.item.id, None)
            if span is not None:
                _attempt(lambda: span.set_attributes(attributes))
            failed = (
                isinstance(event.item, (CommandExecutionItem, FileChangeItem))
                and event.item.status in ("failed", "declined")
            ) or (isinstance(event.item, ToolCallOutputItem) and event.item.success is False)
            self._end(span, "failed" if failed else "completed")
        elif isinstance(event, RunResult):
            self.outcome = "completed"
            _attempt(lambda: root.set_attributes(_metadata(event)))
            self._close_turn("completed")

    def fail(self, error: BaseException) -> None:
        if isinstance(error, GeneratorExit):
            return
        self.outcome = "cancelled" if isinstance(error, asyncio.CancelledError) else "failed"
        root = self.root
        if root is not None:
            _attempt(lambda: root.set_attribute("error.type", type(error).__name__))
            if isinstance(error, RunError):
                _attempt(lambda: root.set_attribute("codex.error.code_hash", _digest(error.code)))

    def finish(self) -> None:
        self._close_turn(self.outcome)
        self._end(self.root, self.outcome)


@asynccontextmanager
async def trace_stream(
    stream: TurnStream,
    *,
    tracer: Tracer | None = None,
    context: Context | None = None,
    correlation_id: str | None = None,
) -> AsyncIterator[TurnStream]:
    """Observe a public stream with an application-supplied tracer.

    With no tracer, yield the original stream. A detached turn keeps its spans
    open until it finishes or the app explicitly closes the stream.
    """
    if tracer is None:
        async with stream:
            yield stream
        return

    observation = _Observation(tracer, context, correlation_id)

    async def forward() -> AsyncGenerator[RunEvent, None]:
        try:
            async for event in stream:
                _attempt(lambda: observation.observe(event))
                yield event
        except BaseException as error:
            observation.fail(error)
            raise

    forwarded = forward()
    primary_failure = False
    closed = False

    async def close() -> None:
        nonlocal closed
        if closed:
            return
        closed = True
        cleanup_failure: BaseException | None = None
        try:
            for source in (forwarded, stream):
                try:
                    await source.aclose()
                except BaseException as error:
                    if cleanup_failure is None:
                        cleanup_failure = error
            if cleanup_failure is not None and not primary_failure:
                observation.fail(cleanup_failure)
                raise cleanup_failure
        finally:
            observation.finish()

    async with TurnStream(forwarded) as observed:
        # Keep cleanup with the reader, even if it moves to a background task
        # or is closed before the first event.
        observed._close_events = close
        try:
            yield observed
        except BaseException as error:
            primary_failure = True
            observation.fail(error)
            raise
