from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, TypeVar, cast, overload

T = TypeVar("T")
T1 = TypeVar("T1")
T2 = TypeVar("T2")
T3 = TypeVar("T3")
T4 = TypeVar("T4")
T5 = TypeVar("T5")
T6 = TypeVar("T6")
TProducer = TypeVar("TProducer")
TConsumer = TypeVar("TConsumer")


def _consume_future_exception(future: asyncio.Future[Any]) -> None:
    """Retrieve a completed future's exception without changing its result semantics."""
    try:
        future.exception()
    except asyncio.CancelledError:
        pass


@dataclass
class _RunTasks:
    """An opt-in owner for nested work that must finish before a run releases resources."""

    stopping: asyncio.Event
    deferred: set[asyncio.Task[Any]] = field(default_factory=set)
    cancelled: set[asyncio.Task[Any]] = field(default_factory=set)


_run_tasks: ContextVar[_RunTasks | None] = ContextVar("run_tasks", default=None)


def _cancel_run_task(task: asyncio.Task[Any]) -> None:
    """A guardrail, stream consumer and shutdown can all stop the same producer."""
    owner = _run_tasks.get()
    if owner is not None:
        if task in owner.cancelled:
            return
        owner.cancelled.add(task)
        owner.deferred.add(task)
    task.cancel()


async def _cancel_and_drain(*tasks: asyncio.Task[Any]) -> None:
    """Settle a failed run's siblings without interrupting cleanup on a second stop."""
    for task in tasks:
        if not task.done():
            _cancel_run_task(task)
    if _run_tasks.get() is None:
        await asyncio.gather(*tasks, return_exceptions=True)
    else:
        await _drain(set(tasks))


async def _drain(tasks: set[asyncio.Task[Any]]) -> None:
    """Wait for cleanup and completion callbacks before propagating owner cancellation."""
    cancelled = None
    while tasks:
        try:
            # A nested tool can register more cleanup while its parent is stopping.
            done, _ = await asyncio.wait(tasks)
            # A cancelled reader may never return to the stream's error check.
            for task in done:
                if not task.cancelled():
                    task.exception()
            tasks.difference_update(done)
        except asyncio.CancelledError as error:
            cancelled = cancelled or error
    if cancelled is not None:
        raise cancelled


class _TaskDeadlineExceeded(asyncio.TimeoutError):
    """The owner's deadline expired, as distinct from a timeout raised inside the task."""


async def _wait_for_owned_task(
    task: asyncio.Future[T], timeout: float | None = None, *, stopping: asyncio.Event | None = None
) -> T:
    """Cancel once on timeout or shutdown. Settle cleanup before raising the first error."""
    try:
        done, _ = await asyncio.wait((task,), timeout=timeout)
        if not done:
            raise _TaskDeadlineExceeded
    except BaseException:
        if stopping is not None:
            stopping.set()
        # A second cancellation of the owner must not interrupt the child's finally block.
        task.cancel()
        while not task.done():
            with suppress(asyncio.CancelledError):
                await asyncio.wait((task,))
        _consume_future_exception(task)
        raise
    return task.result()


@overload
async def gather_with_cancel(
    awaitable_1: Awaitable[T1],
    awaitable_2: Awaitable[T2],
    /,
    *,
    on_child_failure: Callable[[BaseException], None] | None = None,
    cancelled_children: set[asyncio.Task[Any]] | None = None,
    cancelled_children_timeout: float = 0.0,
) -> tuple[T1, T2]: ...


@overload
async def gather_with_cancel(
    awaitable_1: Awaitable[T1],
    awaitable_2: Awaitable[T2],
    awaitable_3: Awaitable[T3],
    /,
    *,
    on_child_failure: Callable[[BaseException], None] | None = None,
    cancelled_children: set[asyncio.Task[Any]] | None = None,
    cancelled_children_timeout: float = 0.0,
) -> tuple[T1, T2, T3]: ...


@overload
async def gather_with_cancel(
    awaitable_1: Awaitable[T1],
    awaitable_2: Awaitable[T2],
    awaitable_3: Awaitable[T3],
    awaitable_4: Awaitable[T4],
    /,
    *,
    on_child_failure: Callable[[BaseException], None] | None = None,
    cancelled_children: set[asyncio.Task[Any]] | None = None,
    cancelled_children_timeout: float = 0.0,
) -> tuple[T1, T2, T3, T4]: ...


@overload
async def gather_with_cancel(
    awaitable_1: Awaitable[T1],
    awaitable_2: Awaitable[T2],
    awaitable_3: Awaitable[T3],
    awaitable_4: Awaitable[T4],
    awaitable_5: Awaitable[T5],
    /,
    *,
    on_child_failure: Callable[[BaseException], None] | None = None,
    cancelled_children: set[asyncio.Task[Any]] | None = None,
    cancelled_children_timeout: float = 0.0,
) -> tuple[T1, T2, T3, T4, T5]: ...


@overload
async def gather_with_cancel(
    awaitable_1: Awaitable[T1],
    awaitable_2: Awaitable[T2],
    awaitable_3: Awaitable[T3],
    awaitable_4: Awaitable[T4],
    awaitable_5: Awaitable[T5],
    awaitable_6: Awaitable[T6],
    /,
    *,
    on_child_failure: Callable[[BaseException], None] | None = None,
    cancelled_children: set[asyncio.Task[Any]] | None = None,
    cancelled_children_timeout: float = 0.0,
) -> tuple[T1, T2, T3, T4, T5, T6]: ...


@overload
async def gather_with_cancel(
    *awaitables: Awaitable[T],
    on_child_failure: Callable[[BaseException], None] | None = None,
    cancelled_children: set[asyncio.Task[Any]] | None = None,
    cancelled_children_timeout: float = 0.0,
) -> tuple[T, ...]: ...


async def gather_with_cancel(
    *awaitables: Awaitable[Any],
    on_child_failure: Callable[[BaseException], None] | None = None,
    cancelled_children: set[asyncio.Task[Any]] | None = None,
    cancelled_children_timeout: float = 0.0,
) -> tuple[Any, ...]:
    """Gather awaitables, cancelling and draining siblings when one raises.

    ``cancelled_children`` records children whose cancellation cleanup is already
    owned by the caller. A sibling failure gives them ``cancelled_children_timeout``
    seconds to finish before cancelling again. Parent cancellation always cancels
    all unfinished children without waiting for that grace period.
    """
    tasks = [asyncio.ensure_future(awaitable) for awaitable in awaitables]
    gather_future = asyncio.gather(*tasks)
    gather_future.add_done_callback(_consume_future_exception)
    child_failed = False
    try:
        await asyncio.wait((gather_future,))
        try:
            return tuple(gather_future.result())
        except BaseException as error:
            child_failed = True
            if on_child_failure is not None:
                on_child_failure(error)
            raise
    except GeneratorExit:
        # Coroutine closure cannot suspend; the owner must tear down child tasks.
        raise
    except BaseException:
        owned_pending: list[asyncio.Future[Any]] = []
        for task in tasks:
            if task.done():
                continue
            if child_failed and cancelled_children is not None and task in cancelled_children:
                owned_pending.append(task)
            else:
                task.cancel()
        if owned_pending:
            try:
                _, pending = await asyncio.wait(owned_pending, timeout=cancelled_children_timeout)
            except BaseException:
                # Unlike gather, wait does not forward parent cancellation to children.
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise
            for task in cast(set[asyncio.Task[Any]], pending):
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


async def run_producer_consumer(
    producer: Awaitable[TProducer],
    consumer: Awaitable[TConsumer],
    /,
    *,
    fail_fast_exceptions: tuple[type[BaseException], ...] = (),
    on_failure: Callable[[], None] | None = None,
) -> tuple[TProducer, TConsumer]:
    """Run a producer and consumer with asymmetric failure handling.

    The producer must signal completion to the consumer in a ``finally`` block. A producer
    failure waits for the consumer to drain before propagating, while a consumer failure or
    parent cancellation cancels and drains the sibling task. Producer failures matching
    ``fail_fast_exceptions`` also cancel the consumer without waiting for it to drain;
    the producer must not wait to signal completion in those cases. Before awaiting cancelled
    tasks, ``on_failure`` runs synchronously so callers can stop upstream work during cleanup.
    """
    producer_task = asyncio.ensure_future(producer)
    consumer_task = asyncio.ensure_future(consumer)
    tasks = (producer_task, consumer_task)

    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if consumer_task in done:
            consumer_result = consumer_task.result()
            producer_result = await producer_task
            return producer_result, consumer_result

        try:
            producer_result = producer_task.result()
        except BaseException as exc:
            if isinstance(exc, fail_fast_exceptions):
                raise
            await consumer_task
            raise

        consumer_result = await consumer_task
        return producer_result, consumer_result
    except GeneratorExit:
        # Coroutine closure cannot suspend; the owner must tear down child tasks.
        raise
    except BaseException:
        for task in tasks:
            if not task.done():
                task.cancel()
        if on_failure is not None:
            on_failure()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
