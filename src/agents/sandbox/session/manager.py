from __future__ import annotations

import asyncio
import logging
import sys
import uuid
from collections.abc import Collection, Sequence
from contextvars import ContextVar

from ...logger import log_model_and_tool_action_error, log_tool_action_error
from ..errors import OpName
from .events import EventPayloadPolicy, SandboxSessionEvent, SandboxSessionFinishEvent
from .sinks import ChainedSink, EventSink, WorkspaceJsonlSink
from .utils import _safe_decode

logger = logging.getLogger(__name__)

_sink_delivery: ContextVar[object | None] = ContextVar("sandbox_sink_delivery", default=None)
# Inline callbacks and their children can block the operation that emitted the event.
_inline_operations: ContextVar[tuple[object, ...]] = ContextVar(
    "sandbox_inline_operations", default=()
)


class Instrumentation:
    """Deliver sandbox audit events to configured sinks with per-sink payload policies."""

    def __init__(
        self,
        *,
        sinks: Sequence[EventSink] | None = None,
        payload_policy: EventPayloadPolicy | None = None,
        payload_policy_by_op: dict[OpName, EventPayloadPolicy] | None = None,
    ) -> None:
        self._sinks: list[EventSink] = list(sinks or [])
        self.payload_policy = payload_policy if payload_policy is not None else EventPayloadPolicy()
        self.payload_policy_by_op = dict(payload_policy_by_op or {})
        self._tasks: set[asyncio.Task[None]] = set()
        self._delivery_id = object()
        self._workspace_tasks: dict[asyncio.Task[None], tuple[uuid.UUID, WorkspaceJsonlSink]] = {}

    def _in_sink_delivery(self) -> bool:
        return _sink_delivery.get() is self._delivery_id

    def _pending_workspace_writes(
        self, session_id: uuid.UUID, *, active_requests: Collection[asyncio.Task[object] | None]
    ) -> list[asyncio.Task[None]]:
        # A shared sink can contact a different workspace from the one that emitted the event.
        return [
            task
            for task, (owner, _) in self._workspace_tasks.items()
            if (owner == session_id or task in active_requests)
            and task in self._tasks
            and not task.done()
            and task is not asyncio.current_task()
        ]

    def _cancel_workspace_writes(self, tasks: Sequence[asyncio.Task[None]]) -> None:
        for task in tasks:
            _, sink = self._workspace_tasks[task]
            # A delayed read must not start a new write after the sandbox is paused.
            sink._disable()
            self._tasks.discard(task)
            task.cancel()

    def _track_delivery(
        self, task: asyncio.Task[None], sink: EventSink, event: SandboxSessionEvent
    ) -> None:
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        # Application callbacks can wait for later events. Only the SDK workspace sink
        # has a delivery lifecycle independent of shutdown notifications.
        if isinstance(sink, WorkspaceJsonlSink):
            self._workspace_tasks[task] = (event.session_id, sink)
            task.add_done_callback(self._workspace_tasks.pop)

    @property
    def sinks(self) -> list[EventSink]:
        return list(self._sinks)

    def add_sink(self, sink: EventSink) -> None:
        self._sinks.append(sink)

    async def emit(self, event: SandboxSessionEvent) -> None:
        if not self._sinks:
            return
        # Inline handlers and tasks spawned during delivery share the same identity.
        token = _sink_delivery.set(self._delivery_id)
        try:
            await self._emit(event)
        finally:
            _sink_delivery.reset(token)

    async def _emit(self, event: SandboxSessionEvent) -> None:
        for sink in self._sinks:
            if isinstance(sink, ChainedSink):
                for inner in sink.sinks:
                    policy = self._policy_for(event.op, inner)
                    per_sink_event = self._apply_policy(event, policy)
                    # ChainedSink promises in-order delivery; ensure each sink completes
                    # before moving on, regardless of inner sink.mode.
                    await self._invoke_sink(
                        inner, per_sink_event, force_no_raise=inner.mode == "best_effort"
                    )
            else:
                policy = self._policy_for(event.op, sink)
                per_sink_event = self._apply_policy(event, policy)
                await self._deliver(sink, per_sink_event)

    async def flush(self) -> None:
        pending = tuple(self._tasks)
        if not pending:
            return
        await asyncio.gather(*pending, return_exceptions=True)

    def _policy_for(self, op: OpName, sink: EventSink) -> EventPayloadPolicy:
        # Merge semantics: default -> per-op overrides -> per-sink overrides.
        effective = self.payload_policy.model_copy(deep=True)

        op_policy = self.payload_policy_by_op.get(op)
        if op_policy is not None:
            effective = effective.model_copy(update=self._overrides(op_policy))

        sink_policy = getattr(sink, "payload_policy", None)
        if sink_policy is not None:
            effective = effective.model_copy(update=self._overrides(sink_policy))

        return effective

    def _overrides(self, policy: EventPayloadPolicy) -> dict[str, object]:
        # Only override fields explicitly set by the user.
        return {name: getattr(policy, name) for name in policy.model_fields_set}

    def _apply_policy(
        self, event: SandboxSessionEvent, policy: EventPayloadPolicy
    ) -> SandboxSessionEvent:
        # Clone per sink so we can redact/augment fields without affecting other sinks.
        out = event.model_copy(deep=True)

        # Generic stream-length metadata redaction.
        if not policy.include_write_len and "bytes" in out.data:
            out.data.pop("bytes", None)

        # Exec output redaction/formatting.
        if isinstance(out, SandboxSessionFinishEvent):
            if not policy.include_exec_output:
                out.stdout = None
                out.stderr = None
                out.stdout_bytes = None
                out.stderr_bytes = None
            else:
                if out.stdout_bytes is not None:
                    out.stdout = _safe_decode(out.stdout_bytes, max_chars=policy.max_stdout_chars)
                if out.stderr_bytes is not None:
                    out.stderr = _safe_decode(out.stderr_bytes, max_chars=policy.max_stderr_chars)

        return out

    async def _deliver(self, sink: EventSink, event: SandboxSessionEvent) -> None:
        if sink.mode == "sync":
            await self._invoke_sink(sink, event)
        elif sink.mode == "async" and sink.on_error == "raise":
            await sink.handle(event)
        elif sink.mode in ("async", "best_effort"):
            delivery = self._invoke_sink(sink, event, force_no_raise=sink.mode == "best_effort")
            # Detached delivery can wait for the emitting operation to finish.
            token = _inline_operations.set(())
            try:
                self._track_delivery(asyncio.create_task(delivery), sink, event)
            finally:
                _inline_operations.reset(token)
        else:
            raise AssertionError(f"unknown sink.mode: {sink.mode!r}")

    async def _invoke_sink(
        self, sink: EventSink, event: SandboxSessionEvent, *, force_no_raise: bool = False
    ) -> None:
        # Inline handlers can run during cleanup with an active model exception.
        active_error = sys.exc_info()[0] is not None
        try:
            await sink.handle(event)
        except Exception as exc:
            self._handle_sink_error(
                sink, event, exc, force_no_raise=force_no_raise, active_error=active_error
            )

    def _handle_sink_error(
        self,
        sink: EventSink,
        event: SandboxSessionEvent,
        exc: Exception,
        *,
        force_no_raise: bool,
        active_error: bool,
    ) -> None:
        if force_no_raise or sink.on_error in ("log", "ignore"):
            if sink.on_error == "log":
                log_error = (
                    log_model_and_tool_action_error if active_error else log_tool_action_error
                )
                log_error(
                    logger,
                    "Sandbox event sink failed (ignored)",
                    exc,
                    diagnostic_extra=lambda: {"sink_type": type(sink).__name__},
                )
            return
        raise RuntimeError(
            "sandbox event sink failed: "
            f"{type(sink).__name__} while handling event {event.event_id}"
        )
