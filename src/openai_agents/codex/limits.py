"""Model-step admission limits for an embedded agent run."""

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from threading import Lock
from typing import Protocol

from openai_agents.codex.usage import ResponseUsage


@dataclass(frozen=True, kw_only=True)
class RunLimits:
    """Bound agent decision steps, including native children and Agent tools.

    Each user turn gets ten model steps by default. A response uses one step
    no matter how many tools it calls. Automatic compaction requests also
    count. The SDK reserves each step before dispatch. Failed or cancelled
    requests still consume that step.

    With Agent.limits=None, a top-level agent uses the default and a child
    shares its parent's allowance. A child cannot set a different limit.
    Use RunLimits(max_steps=None) to remove the limit or max_steps=0 to
    block the first decision request.

    When you reopen a session, explicit limits must match its saved settings.

    Embedded finite runs disable automatic transport retries and background compaction.
    A settled limit error keeps completed work in its checkpoint.

    Guardian reviews do not count toward max_steps or Usage.steps. Guardian
    can still review a proposed action after the last decision step.
    Usage.responses excludes private Guardian receipts.
    """

    max_steps: int | None = 10

    def __post_init__(self) -> None:
        if self.max_steps is not None and (
            type(self.max_steps) is not int or not 0 <= self.max_steps < 2**64
        ):
            raise ValueError("max_steps must be a nonnegative 64-bit integer or None")

    @classmethod
    def _resolve(cls, configured: "RunLimits | None") -> "RunLimits":
        parent = _active_budget.get()
        if parent is not None:
            if configured is not None and configured != parent.limits:
                from openai_agents.codex.errors import RunError

                raise RunError(
                    "An agent tool cannot override its parent limits", code="invalid_input"
                )
            return parent.limits
        return configured if configured is not None else cls()


class _Budget(Protocol):
    @property
    def steps(self) -> int: ...

    def reserve(self) -> bool: ...

    def close(self) -> None: ...


class _StepCounter:
    """One atomic admission source for embedded dispatch and deterministic replay."""

    def __init__(self, maximum: int) -> None:
        self.maximum = maximum
        self._steps = 0
        self._closed = False
        self._lock = Lock()

    @property
    def steps(self) -> int:
        with self._lock:
            return self._steps

    def reserve(self) -> bool:
        with self._lock:
            if self._closed or self._steps >= self.maximum:
                return False
            self._steps += 1
            return True

    def close(self) -> None:
        # Retirement and reservation share one lock, including native callers.
        with self._lock:
            self._closed = True


@dataclass(frozen=True)
class _Binding:
    limits: RunLimits
    budget: _Budget | None
    responses: list[ResponseUsage] = field(default_factory=list)
    tasks: set[asyncio.Task[object]] = field(default_factory=set, compare=False, repr=False)

    @contextmanager
    def track(self) -> Iterator[None]:
        task = asyncio.current_task()
        assert task is not None
        registered = task not in self.tasks
        if registered:
            self.tasks.add(task)
        try:
            yield
        finally:
            if registered:
                self.tasks.discard(task)

    async def finish(self) -> None:
        if self.budget is not None:
            self.budget.close()
        pending = [task for task in self.tasks if task is not asyncio.current_task()]
        for task in pending:
            task.cancel()
        cleanup = asyncio.gather(*pending, return_exceptions=True)
        cancelled = False
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                cancelled = True
        if cancelled:
            raise asyncio.CancelledError


_active_budget: ContextVar[_Binding | None] = ContextVar("agents_active_budget", default=None)
