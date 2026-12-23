"""Track disposable script resources across SDK tool calls and their nested runs."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Coroutine, Iterator
from concurrent.futures import Future
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from threading import Lock, Thread, current_thread
from typing import Any

from ..exceptions import UserError

# A synchronous tool can call Runner.run_sync on another thread. Share only thread-safe
# signals and use the same lock for session admission and final release snapshots.
_lock = Lock()
_owners: ContextVar[tuple[ScriptSessions, ...]] = ContextVar("script_sessions", default=())
_invoking: ContextVar[asyncio.Task[Any] | Thread | None] = ContextVar(
    "script_invoker", default=None
)


@contextmanager
def script_invocation(*, worker: bool = False) -> Iterator[None]:
    """A task spawned by the application can copy our context without joining this call."""
    token = _invoking.set(current_thread() if worker else asyncio.current_task())
    try:
        yield
    finally:
        _invoking.reset(token)


class ScriptSessions:
    def __init__(self) -> None:
        caller = _invoking.get()
        # Only the SDK's invoking task or synchronous worker owns a nested run.
        # Application jobs can inherit context across both task and thread boundaries.
        nested = caller is not None and (
            caller is current_thread() or caller is asyncio.current_task()
        )
        self.parents = _owners.get() if nested else ()
        self.pending: set[Future[None]] = set()
        self.closed = False

    @asynccontextmanager
    async def track(self) -> AsyncIterator[None]:
        token = _owners.set((*self.parents, self))
        caller = _invoking.set(None)
        try:
            yield
        finally:
            _invoking.reset(caller)
            _owners.reset(token)
            await self.close()

    async def close(self) -> None:
        with _lock:
            self.closed = True
            active = tuple(self.pending)
        if active:
            await _wait_for_completion({asyncio.wrap_future(signal) for signal in active})


@asynccontextmanager
async def script_session() -> AsyncIterator[None]:
    owners = _owners.get()
    released: Future[None] = Future()
    with _lock:
        if any(owner.closed for owner in owners):
            raise UserError("The calling run has already stopped.")
        for owner in owners:
            owner.pending.add(released)
    try:
        yield
    finally:
        released.set_result(None)
        with _lock:
            for owner in owners:
                owner.pending.discard(released)


async def _wait_for_completion(pending: set[asyncio.Future[None]]) -> None:
    """Do not interrupt release or abandon it on a repeated cancellation."""
    cancellation = None
    while pending:
        try:
            done, _ = await asyncio.wait(pending)
            pending.difference_update(done)
        except asyncio.CancelledError as exc:
            cancellation = exc
    if cancellation is not None:
        raise cancellation


async def run_to_completion(work: Coroutine[Any, Any, None]) -> None:
    task = asyncio.create_task(work)
    try:
        await _wait_for_completion({task})
    except asyncio.CancelledError:
        if not task.cancelled():
            task.exception()
        raise
    task.result()
