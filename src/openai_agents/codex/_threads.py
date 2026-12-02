import asyncio
import inspect
from collections.abc import Callable
from contextvars import copy_context
from typing import TypeVar

_T = TypeVar("_T")


async def run_sync(operation: Callable[[], _T], *, preserve_cancellation: bool = False) -> _T:
    # Cancellation cannot stop an executor thread. Keep ownership of the
    # turn or storage lock until its side effects have finished.
    future = asyncio.get_running_loop().run_in_executor(None, copy_context().run, operation)
    cancelled = False
    while not future.done():
        try:
            await asyncio.shield(future)
        except asyncio.CancelledError:
            cancelled = True
        except Exception:
            if not (cancelled and preserve_cancellation):
                raise
    if cancelled and preserve_cancellation and future.exception() is not None:
        raise asyncio.CancelledError
    result = future.result()
    if cancelled:
        if inspect.iscoroutine(result):
            result.close()
        raise asyncio.CancelledError
    return result
