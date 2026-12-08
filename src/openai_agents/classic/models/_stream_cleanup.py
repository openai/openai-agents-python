"""Close provider streams without delaying cancellation or hiding terminal results."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable
from types import TracebackType

from ..logger import log_model_action_debug, logger


async def _close_if_supported(value: object) -> None:
    aclose: Callable[[], Awaitable[object]] | None = getattr(value, "aclose", None)
    if callable(aclose):
        await aclose()
        return

    close = getattr(value, "close", None)
    if callable(close):
        result = close()
        if inspect.isawaitable(result):
            await result


def _observe_close(task: asyncio.Future[None]) -> None:
    try:
        task.result()
    except asyncio.CancelledError:
        pass
    except Exception as exc:
        log_model_action_debug(logger, "Background stream cleanup failed after cancellation", exc)


def _detach_close(task: asyncio.Future[None]) -> None:
    if task.done():
        _observe_close(task)
    else:
        task.add_done_callback(_observe_close)


class _StreamCleanup:
    """The adapter marks a terminal event before yielding it to the consumer."""

    def __init__(self, stream: object) -> None:
        self.stream = stream
        self.terminal_event_seen = False

    async def __aenter__(self) -> _StreamCleanup:
        return self

    async def __aexit__(
        self,
        _exc_type: type[BaseException] | None,
        exc: BaseException | None,
        _tb: TracebackType | None,
    ) -> None:
        close = _close_if_supported(self.stream)
        if isinstance(exc, asyncio.CancelledError):
            _detach_close(asyncio.ensure_future(close))
            return

        try:
            task = asyncio.ensure_future(close)
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                # Closing may have side effects. Let the original close finish exactly once.
                _detach_close(task)
                raise
        except Exception as error:
            if not self.terminal_event_seen:
                raise
            log_model_action_debug(
                logger, "Ignoring stream cleanup error after terminal event", error
            )
