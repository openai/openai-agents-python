from __future__ import annotations

from collections.abc import AsyncGenerator, AsyncIterator, Callable
from functools import wraps
from typing import Any, ParamSpec

from openai_agents.codex.errors import (
    EngineError,
    RunError,
    _CallbackCancelled,
    _is_checkpointed_failure,
)
from openai_agents.codex.events import RunEvent
from openai_agents.codex.result import RunResult


async def _next_turn_event(
    events: AsyncIterator[RunEvent],
) -> RunEvent | RunError | _CallbackCancelled:
    # Only the inner turn can supply a checkpoint. Don't catch exceptions thrown
    # by the stream consumer or by the surrounding store and shutdown code.
    try:
        return await anext(events)
    except (RunError, _CallbackCancelled) as error:
        if not _is_checkpointed_failure(error):
            raise
        return error
    except StopAsyncIteration:
        raise EngineError("Stream ended before the result") from None


class TurnStream(AsyncGenerator[RunEvent, None]):
    """Stream one turn, retaining its final result after delivery."""

    def __init__(self, events: AsyncGenerator[RunEvent, None]) -> None:
        self._events = events
        self._result: RunResult | None = None

    async def __aenter__(self) -> TurnStream:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    def _observe(self, event: RunEvent) -> RunEvent:
        if isinstance(event, RunResult):
            self._result = event
        return event

    async def asend(self, value: None, /) -> RunEvent:
        return self._observe(await self._events.asend(value))

    async def athrow(self, *args: Any) -> RunEvent:
        return self._observe(await self._events.athrow(*args))

    async def aclose(self) -> None:
        await self._events.aclose()

    async def get_final_result(self) -> RunResult:
        """Consume any remaining events and return the completed turn."""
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
