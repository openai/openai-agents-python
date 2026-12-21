from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from concurrent.futures import Future
from contextvars import copy_context
from functools import partial
from typing import Any, ParamSpec, TypeVar, overload

from ..exceptions import _detach_data_redacted_error_traceback
from ..run_internal._asyncio_progress import follow_tool_progress
from ..run_internal.run_cancellation import (
    _accept_current_stop,
    _await_callback,
    _await_tool_worker,
    _create_callback_task,
    _dispatch_stopped,
    _drain_cancelled_tasks,
    _in_run_scope,
    _is_registered_callback,
    _stop_allows_result,
    _stop_source,
    _stop_task,
)

T = TypeVar("T")
T1 = TypeVar("T1")
T2 = TypeVar("T2")
T3 = TypeVar("T3")
T4 = TypeVar("T4")
T5 = TypeVar("T5")
T6 = TypeVar("T6")
TProducer = TypeVar("TProducer")
TConsumer = TypeVar("TConsumer")
P = ParamSpec("P")


def run_sync_tool(
    callback: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs
) -> Coroutine[Any, Any, T]:
    """Withdraw queued work or wait for the running tool to finish using the workspace."""
    source = _stop_source()
    if source is None:
        return asyncio.to_thread(callback, *args, **kwargs)

    def invoke() -> tuple[T] | None:
        if _dispatch_stopped(source):
            return None
        try:
            return (callback(*args, **kwargs),)
        except StopIteration as error:
            # Older event loops cannot deliver StopIteration through a Future.
            raise RuntimeError(
                "StopIteration interacts badly with generators and cannot be raised into a Future"
            ) from error

    queued: Callable[[], tuple[T] | None] | None = partial(copy_context().run, invoke)
    # The executor's asyncio Future can be cancelled before the thread exits.
    lifetime: Future[bool] = Future()

    def worker() -> tuple[T] | None:
        nonlocal queued
        if not lifetime.set_running_or_notify_cancel():
            return None
        work, queued = queued, None
        assert work is not None
        failed = False
        try:
            return work()
        except BaseException as error:
            failed = True
            # A cancelled waiter will never read this failure.
            _detach_data_redacted_error_traceback(error)
            # On Python 3.10 a bare raise would restore the original traceback.
            raise error  # noqa: TRY201
        finally:
            del work
            lifetime.set_result(failed)

    async def run() -> T:
        nonlocal queued
        try:
            result = await _await_tool_worker(
                asyncio.get_running_loop().run_in_executor(None, worker),
                failed=lambda: lifetime.done() and lifetime.result(),
            )
            if result is None:
                raise asyncio.CancelledError
            return result[0]
        except asyncio.CancelledError:
            _accept_current_stop()
            if lifetime.cancel():
                queued = None
            elif not lifetime.done():
                await _drain_cancelled_tasks(asyncio.wrap_future(lifetime), preserve_error=True)
            raise

    return run()


def _consume_future_exception(future: asyncio.Future[Any]) -> None:
    """Retrieve a completed future's exception without changing its result semantics."""
    try:
        future.exception()
    except asyncio.CancelledError:
        pass


async def gather_workspace_io(*operations: Awaitable[None]) -> None:
    """Wait for the last operation to release the workspace, even if another fails."""
    if _in_run_scope():
        tasks = [_schedule(operation) for operation in operations]
        await follow_tool_progress(tasks, gather_with_cancel(*tasks))
    else:
        await asyncio.gather(*operations)


def _schedule(awaitable: Awaitable[T]) -> asyncio.Future[T]:
    # Match ensure_future's distinction between existing tasks and new work.
    if not _in_run_scope() or asyncio.isfuture(awaitable):
        return asyncio.ensure_future(awaitable)
    if asyncio.iscoroutine(awaitable):
        return _create_callback_task(awaitable)

    async def wait() -> T:
        return await awaitable

    return _create_callback_task(wait())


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
    wait_for_completion: Callable[[asyncio.Future[Any]], Awaitable[None]] | None = None,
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
    wait_for_completion: Callable[[asyncio.Future[Any]], Awaitable[None]] | None = None,
    on_child_failure: Callable[[BaseException], None] | None = None,
    cancelled_children: set[asyncio.Task[Any]] | None = None,
    cancelled_children_timeout: float = 0.0,
) -> tuple[Any, ...]:
    """Gather awaitables, cancelling and draining siblings when one raises.

    ``cancelled_children`` records children whose cancellation cleanup is already
    owned by the caller. A sibling failure gives them ``cancelled_children_timeout``
    seconds to publish their results. Parent cancellation skips this grace period.
    Opted-in runs interrupt each such task once and wait for its cleanup.
    """
    tasks = [_schedule(awaitable) for awaitable in awaitables]
    gather_future = asyncio.gather(*tasks)
    gather_future.add_done_callback(_consume_future_exception)
    child_failed = False
    try:
        if wait_for_completion is None:
            await asyncio.wait((gather_future,))
        else:
            await wait_for_completion(gather_future)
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
    except BaseException as error:
        if isinstance(error, asyncio.CancelledError):
            _accept_current_stop()
        allow_result = child_failed or _stop_allows_result()
        owned_pending: list[asyncio.Future[Any]] = []
        for task in tasks:
            if task.done():
                continue
            if child_failed and cancelled_children is not None and task in cancelled_children:
                owned_pending.append(task)
            else:
                _stop_task(task, allow_result=allow_result)
        if owned_pending:
            try:
                _, pending = await asyncio.wait(owned_pending, timeout=cancelled_children_timeout)
            except BaseException:
                # Unlike gather, wait does not forward parent cancellation to children.
                for task in tasks:
                    _stop_task(task)
                await _drain_cancelled_tasks(*tasks)
                raise
            for remaining in pending:
                _stop_task(remaining)
            if pending and _in_run_scope():
                # The Runner joins registered tasks after publication closes.
                tasks = [t for t in tasks if t not in pending or not _is_registered_callback(t)]
        await _drain_cancelled_tasks(*tasks, preserve_error=True)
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
    producer_task = _schedule(producer)
    consumer_task = _schedule(consumer)
    tasks = (producer_task, consumer_task)

    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if consumer_task in done:
            consumer_result = consumer_task.result()
            producer_result = await _await_callback(producer_task)
            return producer_result, consumer_result

        try:
            producer_result = producer_task.result()
        except BaseException as exc:
            if isinstance(exc, fail_fast_exceptions):
                raise
            await _await_callback(consumer_task)
            raise

        consumer_result = await _await_callback(consumer_task)
        return producer_result, consumer_result
    except GeneratorExit:
        # Coroutine closure cannot suspend; the owner must tear down child tasks.
        raise
    except BaseException:
        for task in tasks:
            _stop_task(task)
        if on_failure is not None:
            on_failure()
        await _drain_cancelled_tasks(*tasks, preserve_error=True)
        raise
