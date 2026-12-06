"""Typed, per-call checks for application-owned function and local MCP tools."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Literal, TypeAlias


@dataclass(frozen=True, kw_only=True)
class ToolGuardrailDecision:
    """Allow a call, replace it with safe feedback, or abort the turn.

    Feedback is application-approved text for the model on rejection. A tripwire
    aborts the turn instead. Neither outcome reverses an already executed tool.
    """

    action: Literal["allow", "reject", "tripwire"]
    feedback: str | None = None
    action_id: str | None = None
    """Optional trusted identity of the resolved action, including account/version.

    With pre-approval checks, dispatch must return the same identity. Include any
    target or action version not already represented in the reviewed arguments.
    """

    def __post_init__(self) -> None:
        if self.action not in ("allow", "reject", "tripwire"):
            raise ValueError("Unknown tool guardrail action")
        if self.action != "allow" and (
            not isinstance(self.feedback, str) or not self.feedback.strip()
        ):
            raise ValueError("Rejection and tripwire decisions require safe feedback")

    @classmethod
    def allow(cls, *, action_id: str | None = None) -> ToolGuardrailDecision:
        return cls(action="allow", action_id=action_id)

    @classmethod
    def reject(cls, feedback: str) -> ToolGuardrailDecision:
        return cls(action="reject", feedback=feedback)

    @classmethod
    def tripwire(cls, feedback: str) -> ToolGuardrailDecision:
        return cls(action="tripwire", feedback=feedback)


@dataclass(frozen=True, kw_only=True)
class ToolGuardrailContext:
    """A trusted application's view of one check; never sent to the model.

    Arguments and output may contain private data. Callback mutation cannot
    rewrite the actual call. Output is the final text after any output transformation.
    MCP JSON envelopes and their status fields are available only if those
    transformations retain them.
    """

    tool_name: str
    call_id: str
    stage: Literal["before_approval", "dispatch", "after_execution"]
    arguments: dict[str, Any] = field(repr=False)
    output: str | None = field(default=None, repr=False)
    executed: bool = False
    success: bool | None = None


@dataclass(frozen=True, kw_only=True)
class ToolGuardrailResult:
    """A completed check and its triggering input or executed output.

    Callback failures and invalid returns produce an SDK tripwire decision.
    This evidence is for trusted application code. It is not portable history
    and must not be copied to untrusted telemetry or replay inputs.
    """

    context: ToolGuardrailContext = field(repr=False)
    decision: ToolGuardrailDecision
    check_index: int


ToolGuardrail: TypeAlias = Callable[
    [ToolGuardrailContext], ToolGuardrailDecision | Awaitable[ToolGuardrailDecision]
]


class _GuardrailRejected(Exception):
    def __init__(self, feedback: str) -> None:
        self.feedback = feedback


@dataclass
class _GuardrailDispatch:
    """Carry one call's check to the owning function or MCP dispatch boundary."""

    before: Callable[[dict[str, Any]], Coroutine[Any, Any, None]]
    loop: asyncio.AbstractEventLoop
    identity: object = field(default_factory=object, repr=False)
    _sync_check: asyncio.Task[None] | None = field(default=None, init=False, repr=False)

    def cancel_sync_check(self) -> None:
        # The owning turn and this task both run on the event loop.
        if self._sync_check is not None:
            self._sync_check.cancel()

    async def _before_sync(self, arguments: dict[str, Any]) -> None:
        self._sync_check = asyncio.current_task()
        try:
            await self.before(arguments)
        finally:
            self._sync_check = None

    def before_sync(self, arguments: dict[str, Any]) -> None:
        # A decorated sync handler runs in an executor worker. Evaluate on the
        # owning loop and wait before performing any application effect.
        future = asyncio.run_coroutine_threadsafe(self._before_sync(arguments), self.loop)
        try:
            # The event-loop policy owns the deadline and records its typed verdict.
            # Explicit turn cancellation still cancels _sync_check and releases this wait.
            future.result()
        finally:
            future.cancel()


_guardrail_dispatch: ContextVar[_GuardrailDispatch | None] = ContextVar(
    "tool_guardrail_dispatch", default=None
)
