from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from functools import wraps
from typing import Any, ParamSpec

from openai_agents.codex.errors import EngineError, RunError, _is_resumable_refusal
from openai_agents.codex.events import RunEvent
from openai_agents.codex.result import RunResult


async def _next_turn_event(events: AsyncIterator[RunEvent]) -> RunEvent | RunError:
    # Only the inner turn can supply a checkpoint. Don't catch exceptions thrown
    # by the stream consumer or by the surrounding store and shutdown code.
    try:
        return await anext(events)
    except RunError as error:
        if not _is_resumable_refusal(error):
            raise
        return error
    except StopAsyncIteration:
        raise EngineError("Stream ended before the result") from None


_detached_turns: set[asyncio.Task[RunResult]] = set()


def _drained(task: asyncio.Task[RunResult]) -> None:
    _detached_turns.discard(task)
    if not task.cancelled():
        task.exception()  # Keep failures available without an unhandled task warning.


class TurnStream(AsyncGenerator[RunEvent, None]):
    """Stream one turn, retaining its final result after delivery."""

    def __init__(self, events: AsyncGenerator[RunEvent, None]) -> None:
        self._events = events
        self._close_events: Callable[[], Awaitable[None]] = events.aclose
        self._result: RunResult | None = None
        self._background: asyncio.Task[RunResult] | None = None
        self._readers = 0

    async def __aenter__(self) -> TurnStream:
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._background is None:
            await self.aclose()

    def _observe(self, event: RunEvent) -> RunEvent:
        if isinstance(event, RunResult):
            self._result = event
        return event

    async def asend(self, value: None, /) -> RunEvent:
        if self._background is not None:
            raise StopAsyncIteration
        self._readers += 1
        try:
            return self._observe(await self._events.asend(value))
        finally:
            self._readers -= 1

    async def athrow(self, *args: Any) -> RunEvent:
        if self._background is not None:
            raise EngineError("The stream reader is detached")
        self._readers += 1
        try:
            return self._observe(await self._events.athrow(*args))
        finally:
            self._readers -= 1

    async def aclose(self) -> None:
        """Close the stream and stop its turn, including after detachment."""
        if self._background is not None:
            self._background.cancel()
            await asyncio.gather(self._background, return_exceptions=True)
        await self._close_events()

    async def detach(self) -> None:
        """Release the reader immediately and finish this turn in the background.

        Intermediate events are discarded. Use `get_final_result()` to await
        the saved result or raise the turn's error. Cancelling that wait does
        not cancel the turn. Leaving the stream's `async with` block after
        detaching also leaves the turn running. Explicit `aclose()` still stops it.

        An `Agent.stream()` call keeps its private session alive until it
        finishes. With `Session.stream()`, keep the session open; session exit
        or `session.interrupt()` stops detached work. The event loop must remain
        running. Detachment does not survive process exit.

        ```python
        async with agent.stream("Look up the forecast.") as stream:
            await anext(stream)
            await stream.detach()
        # The application can do other work before collecting the answer.
        result = await stream.get_final_result()
        ```

        Call between reads, rather than while another task awaits an event.
        Repeated calls have no effect.
        """
        if self._background is not None:
            return
        if self._readers:
            raise EngineError("Cannot detach while a reader is awaiting an event")
        self._background = asyncio.create_task(self._drain())
        _detached_turns.add(self._background)
        self._background.add_done_callback(_drained)

    async def _drain(self) -> RunResult:
        try:
            async for event in self._events:
                self._observe(event)
        finally:
            await self._close_events()
        if self._result is None:
            raise EngineError("Stream ended before the result")
        return self._result

    async def get_final_result(self) -> RunResult:
        """Consume remaining events, or await detached work, and return the completed turn."""
        if self._background is not None:
            return await asyncio.shield(self._background)
        if self._result is None:
            async for _ in self:
                pass
        if self._result is None:
            raise EngineError("Stream ended before the result")
        return self._result


_P = ParamSpec("_P")


def _turn_stream(factory: Callable[_P, AsyncGenerator[RunEvent, None]]) -> Callable[_P, TurnStream]:
    @wraps(factory)
    def stream(*args: _P.args, **kwargs: _P.kwargs) -> TurnStream:
        return TurnStream(factory(*args, **kwargs))

    return stream
