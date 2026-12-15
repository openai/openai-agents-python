"""Test cancellation where the task receives it on every supported Python version."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from typing import Any, TypeVar

_T = TypeVar("_T")


def task_expecting_cancellation(coro: Coroutine[Any, Any, _T], *, message: str) -> asyncio.Task[_T]:
    # Python 3.10 drops the message when the cancelled task hands control to its awaiter.
    async def run() -> _T:
        try:
            return await coro
        except asyncio.CancelledError as exc:
            assert exc.args == (message,)
            raise

    return asyncio.create_task(run())
