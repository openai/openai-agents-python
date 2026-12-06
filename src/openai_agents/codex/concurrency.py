"""Application-owned admission for Python tools in one run and its children."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from openai_agents.codex.engine import _TurnControl


@dataclass(frozen=True, kw_only=True)
class ToolConcurrency:
    """Set execution concurrency independently of model tool-call generation.

    max_parallel=1 runs Python tools serially. Positive integers bound overlapping
    reads; None removes the numeric cap. tools grants overlap to exact registered
    function names. The application must ensure these functions, including their
    transformations, are read-only. Missing grants and approval-required tools
    remain exclusive. MCP tools additionally need a read-only discovery hint.

    The outer turn owns one cap across scripts, native child callbacks and
    application children made with Agent.as_tool(). Children declare their own
    grants; an explicit child numeric cap must match the outer cap. Returning
    wrappers release admission while awaiting children and reacquire exclusive
    admission before extracting their results. Other callbacks must not start
    nested runs while holding admission. Native commands and provider-hosted
    effects are outside this Python execution cap.

    Approval rejection refuses only that call; errors and cancellation still
    stop shared admission. Agent.concurrency=None preserves alpha's per-thread
    admission. Select ToolConcurrency() for one shared serial cap across children.
    Grants are live application authority and are never restored from snapshots.
    """

    max_parallel: int | None = 1
    tools: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.max_parallel is not None and (
            type(self.max_parallel) is not int or self.max_parallel < 1
        ):
            raise ValueError("max_parallel must be a positive integer or None")
        if not isinstance(self.tools, (tuple, list)) or any(
            not isinstance(name, str) or not name or name != name.strip() for name in self.tools
        ):
            raise ValueError("tools must contain exact nonempty registered names")
        if len(set(self.tools)) != len(self.tools):
            raise ValueError("tools must not contain duplicate names")
        object.__setattr__(self, "tools", tuple(self.tools))


_Identity = tuple[object, str, str, str, str]


@dataclass(eq=False)
class _Waiting:
    identity: _Identity
    name: str
    parallel: Callable[[], bool]
    ready: asyncio.Future[None]
    arrived: bool = False
    claimed: bool = False
    active: bool = False
    shared: bool = False


class _Lease:
    def __init__(self, scope: _RunSlots, waiting: _Waiting) -> None:
        self.scope = scope
        self.waiting: _Waiting | None = waiting
        self.admission_lost = False

    def release(self) -> None:
        if self.waiting is not None:
            self.scope._release(self.waiting)
            self.waiting = None

    async def reacquire(self) -> None:
        # Returning orchestration is exclusive again before application extraction.
        identity: _Identity = (self, "", "", "return", "return")
        waiting = self.scope.expect(identity, "return", lambda: False)
        self.waiting = waiting
        try:
            await self.scope._acquire(waiting)
        except asyncio.CancelledError:
            # Record this before slot cleanup closes admission for real cancellation.
            self.admission_lost = self.scope.stopped
            raise


class _RunSlots:
    """FIFO reservations on one event loop, shared by every callback in the run."""

    def __init__(self, config: ToolConcurrency) -> None:
        self.limit = config.max_parallel
        self.stopped = False
        self.controls: set[_TurnControl] = set()
        self._queue: deque[_Waiting] = deque()
        self._calls: dict[_Identity, _Waiting] = {}
        self._active = 0
        self._exclusive = False
        self._delegations: dict[object, int] = {}

    def expect(self, identity: _Identity, name: str, parallel: Callable[[], bool]) -> _Waiting:
        waiting = self._calls.get(identity)
        if waiting is not None:
            if waiting.name != name or waiting.arrived:
                raise RuntimeError("Ambiguous function callback identity")
            return waiting
        waiting = _Waiting(identity, name, parallel, asyncio.get_running_loop().create_future())
        self._calls[identity] = waiting
        self._queue.append(waiting)
        return waiting

    def completed(self, identity: _Identity) -> None:
        # A native denial can finish an expected call without a Python callback.
        waiting = self._calls.get(identity)
        if waiting is not None and not waiting.arrived:
            waiting.ready.cancel()
            self._pump()

    def stop(self, *, interrupt: bool = False, completed: _TurnControl | None = None) -> None:
        # Admission is shared; errors and resumable state belong to each control.
        if not self.stopped:
            self.stopped = True
            while self._queue:
                self._queue.popleft().ready.cancel()
        if interrupt:
            for control in tuple(self.controls):
                if control is not completed:
                    try:
                        control._interrupt_local()
                    except Exception as error:
                        # Finish sibling interruption without replacing an owning failure.
                        if control.failure is None:
                            control.failure = error

    async def drain(self) -> None:
        tasks = [task for control in self.controls for task in tuple(control._tasks)]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _pump(self) -> None:
        if self.stopped or self._exclusive:
            return
        native_reviews = {
            waiting.identity[:3]
            for waiting in self._queue
            if waiting.arrived
            and not waiting.ready.done()
            and waiting.identity[3] in ("command", "patch", "permissions")
        }
        blocked: set[object] = set()
        for waiting in tuple(self._queue):
            if waiting.ready.done():
                self._queue.remove(waiting)
                continue
            if waiting.identity[0] in blocked:
                continue
            if not waiting.arrived:
                # Native approval can hold the thread's dispatch lock, preventing
                # reserved Python callbacks from arriving until review settles.
                if (
                    waiting.identity[3] == "function_tool"
                    and waiting.identity[:3] in native_reviews
                ):
                    continue
                # A serial native caller may await its child before delivering its
                # next callback. That later reservation must not block the child.
                if self._delegations.get(waiting.identity[0], 0):
                    blocked.add(waiting.identity[0])
                    continue
                return
            # Recheck live MCP classification when a queued call can dispatch.
            shared = waiting.parallel()
            if (not shared and self._active) or (
                self.limit is not None and self._active >= self.limit
            ):
                return
            self._queue.remove(waiting)
            waiting.active = True
            waiting.shared = shared
            self._active += 1
            self._exclusive = not shared
            waiting.ready.set_result(None)
            if self._exclusive:
                return

    async def _acquire(self, waiting: _Waiting) -> None:
        if self.stopped:
            raise asyncio.CancelledError
        waiting.arrived = True
        self._pump()
        await waiting.ready
        if self.stopped:
            raise asyncio.CancelledError

    def _release(self, waiting: _Waiting) -> None:
        if waiting.active:
            waiting.active = False
            self._active -= 1
            if not waiting.shared:
                self._exclusive = False
        elif waiting in self._queue:
            self._queue.remove(waiting)
            waiting.ready.cancel()
        self._pump()

    @asynccontextmanager
    async def slot(self, waiting: _Waiting) -> AsyncIterator[_Lease]:
        lease = _Lease(self, waiting)
        admitted = False
        try:
            await self._acquire(waiting)
            admitted = True
            yield lease
        except BaseException:
            if admitted or waiting.active:
                # Close admission before releasing a failed or cancelled active slot.
                self.stop()
            raise
        finally:
            lease.release()


_active_slots: ContextVar[_RunSlots | None] = ContextVar("codex_tool_slots", default=None)
_active_lease: ContextVar[_Lease | None] = ContextVar("codex_tool_lease", default=None)


def _has_shared_admission() -> bool:
    lease = _active_lease.get()
    waiting = lease.waiting if lease is not None else None
    return waiting is not None and waiting.active and waiting.shared


@asynccontextmanager
async def _delegating() -> AsyncIterator[None]:
    """Suspend only the SDK returning wrapper while its child owns execution."""
    lease = _active_lease.get()
    if lease is None:
        yield
        return
    assert lease.waiting is not None
    owner = lease.waiting.identity[0]
    scope = lease.scope
    scope._delegations[owner] = scope._delegations.get(owner, 0) + 1
    lease.release()
    token = _active_lease.set(None)
    try:
        yield
    except BaseException:
        lease.scope.stop()
        raise
    else:
        await lease.reacquire()
    finally:
        scope._delegations[owner] -= 1
        if not scope._delegations[owner]:
            del scope._delegations[owner]
        _active_lease.reset(token)
