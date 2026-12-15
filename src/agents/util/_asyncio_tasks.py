from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager, ExitStack, nullcontext
from contextvars import Context, ContextVar, Token
from typing import Any, ClassVar, Generic, TypeVar, cast, overload
from weakref import WeakKeyDictionary, WeakValueDictionary

T = TypeVar("T")
T1 = TypeVar("T1")
T2 = TypeVar("T2")
T3 = TypeVar("T3")
T4 = TypeVar("T4")
T5 = TypeVar("T5")
T6 = TypeVar("T6")
TProducer = TypeVar("TProducer")
TConsumer = TypeVar("TConsumer")

# A task factory can give siblings the same Python context. Keep the SDK's
# request state separate without copying or replacing application variables.
_contexts: ContextVar[WeakKeyDictionary[asyncio.Task[Any], Context | None] | None] = ContextVar(
    "checked_task_contexts", default=None
)


def _task_context() -> Context | None:
    tasks = _contexts.get()
    if not tasks:
        return None
    try:
        task = asyncio.current_task()
    except RuntimeError:
        # A worker thread can inherit the caller's context without its event loop.
        return None
    return tasks.get(task) if task is not None else None


class _RunVar(Generic[T]):
    """Use an ordinary context variable outside explicitly bound SDK tasks."""

    def __init__(self, name: str, *, default: T) -> None:
        self._var = ContextVar(name, default=default)

    def get(self) -> T:
        context = _task_context()
        return self._var.get() if context is None else context.run(self._var.get)

    def set(self, value: T) -> Token[T]:
        context = _task_context()
        return self._var.set(value) if context is None else context.run(self._var.set, value)

    def reset(self, token: Token[T]) -> None:
        context = _task_context()
        if context is None:
            self._var.reset(token)
        else:
            context.run(self._var.reset, token)


def _bind_task_context(context: Context | None) -> Callable[[], None]:
    """Install a fresh SDK context or resume ordinary context inheritance."""
    tasks = _contexts.get()
    token = None
    if tasks is None:
        tasks = WeakKeyDictionary()
        token = _contexts.set(tasks)
    task = asyncio.current_task()
    assert task is not None
    # None temporarily resumes ordinary context inheritance within a checked task.
    was_bound = task in tasks
    previous = tasks.get(task)
    tasks[task] = context

    # Use an explicit cleanup function. A generator context manager can
    # overwrite the traceback of an immutable application exception.
    def restore() -> None:
        # The weak entry can disappear before a dropped task's coroutine closes.
        if task not in tasks:
            return
        if was_bound:
            tasks[task] = previous
        else:
            del tasks[task]
        if token is not None and not tasks:
            _contexts.reset(token)

    return restore


class _RequestContext:
    """Let a wrapper await the same SDK request in another task."""

    _active: ClassVar[WeakValueDictionary[tuple[int, ...], _RequestContext]] = WeakValueDictionary()
    _closed: ClassVar[_RunVar[asyncio.Event | None]] = _RunVar(
        "forwarded_request_closed", default=None
    )

    def __init__(self, *arguments: object) -> None:
        # Hold the actual arguments while registered so their ids cannot be reused.
        self.arguments = arguments
        self.context = _task_context()
        self.key = tuple(map(id, arguments))
        self.closed = asyncio.Event()
        self._active[self.key] = self

    def close(self) -> None:
        self.closed.set()
        if self._active.get(self.key) is self:
            del self._active[self.key]

    @classmethod
    def require_open(cls) -> None:
        closed = cls._closed.get()
        if closed is not None and closed.is_set():
            raise asyncio.CancelledError

    @classmethod
    def resume(cls, *arguments: object) -> AbstractContextManager[Any]:
        owner = cls._active.get(tuple(map(id, arguments)))
        # A batching wrapper can await one request inside a different checked turn.
        if owner is None or owner.context is None or _task_context() is owner.context:
            return nullcontext()
        # A retry can reuse the same arguments. Do not revive a closed attempt.
        cls.require_open()
        # Copy only SDK variables. A task factory can drop or share user context.
        stack = ExitStack()
        stack.callback(_bind_task_context(owner.context.copy()))
        cls._closed.set(owner.closed)
        return stack


def _consume_future_exception(future: asyncio.Future[Any]) -> None:
    """Retrieve a completed future's exception without changing its result semantics."""
    try:
        future.exception()
    except asyncio.CancelledError:
        pass


@overload
async def gather_with_cancel(
    awaitable_1: Awaitable[T1],
    awaitable_2: Awaitable[T2],
    /,
    *,
    on_child_failure: Callable[[BaseException], None] | None = None,
    parent_cancelled: asyncio.Event | None = None,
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
    parent_cancelled: asyncio.Event | None = None,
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
    parent_cancelled: asyncio.Event | None = None,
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
    parent_cancelled: asyncio.Event | None = None,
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
    parent_cancelled: asyncio.Event | None = None,
    cancelled_children: set[asyncio.Task[Any]] | None = None,
    cancelled_children_timeout: float = 0.0,
) -> tuple[T1, T2, T3, T4, T5, T6]: ...


@overload
async def gather_with_cancel(
    *awaitables: Awaitable[T],
    on_child_failure: Callable[[BaseException], None] | None = None,
    parent_cancelled: asyncio.Event | None = None,
    cancelled_children: set[asyncio.Task[Any]] | None = None,
    cancelled_children_timeout: float = 0.0,
) -> tuple[T, ...]: ...


async def gather_with_cancel(
    *awaitables: Awaitable[Any],
    on_child_failure: Callable[[BaseException], None] | None = None,
    parent_cancelled: asyncio.Event | None = None,
    cancelled_children: set[asyncio.Task[Any]] | None = None,
    cancelled_children_timeout: float = 0.0,
) -> tuple[Any, ...]:
    """Gather awaitables, cancelling and draining siblings when one raises.

    ``cancelled_children`` records children whose cancellation cleanup is already
    owned by the caller. A sibling failure gives them ``cancelled_children_timeout``
    seconds to finish before cancelling again. Parent cancellation always cancels
    all unfinished children without waiting for that grace period. The optional
    ``parent_cancelled`` event records parent cancellation before a child callback
    can suppress it.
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
        if not child_failed and parent_cancelled is not None:
            parent_cancelled.set()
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
                if parent_cancelled is not None:
                    parent_cancelled.set()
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
