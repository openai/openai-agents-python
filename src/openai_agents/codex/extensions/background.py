"""Rejoin one privately owned turn inside the same running Python process."""

import asyncio
from collections import deque
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from types import TracebackType

from openai_agents.codex.errors import EngineError, RunError, ToolError
from openai_agents.codex.events import RunEvent, TurnStarted
from openai_agents.codex.result import RunResult
from openai_agents.codex.store import SessionNotFound
from openai_agents.codex.stream import TurnStream


@dataclass(frozen=True, kw_only=True)
class IndexedEvent:
    """One source event; pass index as the next reader's after cursor."""

    index: int
    event: RunEvent = field(repr=False)


class CursorExpired(RuntimeError):
    """The reader fell behind. To read what remains, use after=oldest_index - 1."""

    def __init__(self, oldest_index: int) -> None:
        super().__init__("Background turn cursor expired")
        self.oldest_index = oldest_index


class BackgroundTurn:
    """Keep one stream running while trusted application readers disconnect.

    Enter the owner on the stream's event loop and keep it open across reader
    disconnects. The owner consumes the original stream. For Session.stream(),
    keep the Session open too. Rejoining requires the same process and owner.

    Use wait_started() to get the turn ID. Read events(turn_id=..., after=0)
    or resume after the last index you saw. A reader that falls behind gets
    CursorExpired. Await get_final_result(turn_id=...) to observe the result
    or failure even after earlier events expire.

    Closing a reader leaves the turn running. Calling interrupt() cancels
    active work and waits for cleanup. Reading an interrupted turn raises
    asyncio.CancelledError. Leaving the owner context also discards its data.

    Failures are replayed as fresh SDK errors or cancellation errors. Custom
    RunError subclasses retain their SDK fields on a RunError or ToolError;
    other application failures use EngineError. The unchanged original is the
    cause when its exact type cannot be replayed. Treat shared failure data as
    read-only too.

    Authenticate readers and treat shared events and results as read-only.
    They can include private content and provisional text. The buffer
    caps event count. Individual events and the final result may be large.
    """

    def __init__(self, stream: TurnStream, *, max_events: int = 100) -> None:
        if type(max_events) is not int or max_events <= 0:
            raise ValueError("max_events must be a positive integer")
        self._stream: TurnStream | None = stream
        self._events: deque[IndexedEvent] = deque(maxlen=max_events)
        self._condition = asyncio.Condition()
        self._task: asyncio.Task[None] | None = None
        self._turn_id: str | None = None
        self._index = 0
        self._done = False
        self._closed = False
        self._stopping = False
        self._result: RunResult | None = None
        self._error: BaseException | None = None
        self._error_traceback: TracebackType | None = None

    async def __aenter__(self) -> "BackgroundTurn":
        if self._task is not None or self._closed:
            raise RuntimeError("Background turn owner can only be entered once")
        self._task = asyncio.create_task(self._run())
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.aclose()

    def _require_open(self) -> None:
        if self._closed or self._task is None:
            raise RuntimeError("Background turn owner is not open")

    def _require_turn(self, turn_id: str) -> None:
        self._require_open()
        if self._turn_id is None or self._turn_id != turn_id:
            raise ValueError("Background turn ID does not match")

    def _set_error(self, error: BaseException) -> None:
        self._error = error
        self._error_traceback = BaseException.__dict__["__traceback__"].__get__(error)

    def _raise_error(self) -> None:
        error = self._error
        if error is None:
            return
        fields = BaseException.__dict__
        kind = type(error)
        state = fields["__dict__"].__get__(error)
        target: type[BaseException] | None = None
        attributes: tuple[str, ...] = ()
        if issubclass(kind, RunError):
            target = ToolError if issubclass(kind, ToolError) else RunError
            if kind is SessionNotFound:
                target = SessionNotFound
            attributes = ("code", "details", "turn_id", "new_items", "usage", "state")
            if target is ToolError:
                attributes += ("tool_name", "call_id")
        elif issubclass(kind, asyncio.CancelledError):
            target = asyncio.CancelledError
        elif kind is EngineError:
            target = EngineError
        replay: BaseException
        if target is not None and all(name in state for name in attributes):
            # Allocate only SDK-owned types; never interpret application slots or hooks.
            replay = BaseException.__new__(target, *fields["args"].__get__(error))
            replay.__dict__.update((name, state[name]) for name in attributes)
            notes = state.get("__notes__")
            if isinstance(notes, list):
                replay.__dict__["__notes__"] = list.copy(notes)
            if target is kind:
                replay.__cause__ = fields["__cause__"].__get__(error)
                replay.__suppress_context__ = fields["__suppress_context__"].__get__(error)
            else:
                replay.__cause__ = error
        else:
            replay = EngineError("Background turn failed")
            replay.__cause__ = error
        source_context = fields["__context__"].__get__(error)
        try:
            raise BaseException.with_traceback(replay, self._error_traceback)
        finally:
            # An active reader exception must not become part of the source failure.
            fields["__context__"].__set__(replay, source_context)

    def _append(self, event: RunEvent) -> None:
        self._index += 1
        self._events.append(IndexedEvent(index=self._index, event=event))
        self._condition.notify_all()

    async def _run(self) -> None:
        try:
            result = None
            stream = self._stream
            assert stream is not None
            async with stream:
                async for event in stream:
                    if result is not None:
                        raise EngineError("Background stream continued after its result")
                    if isinstance(event, RunResult):
                        if self._turn_id is None or event.turn_id != self._turn_id:
                            raise EngineError("Background result turn ID does not match")
                        result = event
                        continue
                    async with self._condition:
                        if isinstance(event, TurnStarted):
                            if self._turn_id is not None and self._turn_id != event.turn_id:
                                raise EngineError("Background stream changed turn ID")
                            self._turn_id = event.turn_id
                        self._append(event)
                if result is None:
                    raise EngineError("Stream ended before the result")
            async with self._condition:
                if self._stopping:
                    raise asyncio.CancelledError
                self._result = result
                self._append(result)
        except BaseException as error:
            self._set_error(error)
        finally:
            async with self._condition:
                self._done = True
                self._condition.notify_all()

    async def wait_started(self) -> str:
        """Wait for the source's turn ID without cancelling its execution."""
        async with self._condition:
            self._require_open()
            await self._condition.wait_for(
                lambda: self._turn_id is not None or self._done or self._closed
            )
            self._require_open()
            if self._turn_id is None:
                self._raise_error()
                raise EngineError("Background stream did not start a turn")
            return self._turn_id

    async def events(self, *, turn_id: str, after: int = 0) -> AsyncGenerator[IndexedEvent, None]:
        """Replay retained events after a cursor, then follow this same turn."""
        if type(after) is not int or after < 0:
            raise ValueError("after must be a nonnegative event index")
        async with self._condition:
            self._require_turn(turn_id)
            if after > self._index:
                raise ValueError("after exceeds the last event index")
        while True:
            async with self._condition:
                self._require_turn(turn_id)
                oldest = self._events[0].index if self._events else self._index + 1
                if after < oldest - 1:
                    raise CursorExpired(oldest)
                if after < self._index:
                    event = self._events[after - oldest + 1]
                elif self._done:
                    self._raise_error()
                    return
                else:
                    await self._condition.wait()
                    continue
            after = event.index
            yield event

    async def get_final_result(self, *, turn_id: str) -> RunResult:
        """Wait for successful exhaustion and cleanup, independent of reader cursors."""
        async with self._condition:
            self._require_turn(turn_id)
            await self._condition.wait_for(lambda: self._done or self._closed)
            self._require_turn(turn_id)
            self._raise_error()
            if self._result is None:
                raise EngineError("Stream ended before the result")
            return self._result

    async def interrupt(self) -> None:
        """Cancel once and drain cleanup, delaying caller cancellation until it settles."""
        self._require_open()
        task = self._task
        stream = self._stream
        assert task is not None
        assert stream is not None
        if not self._stopping and not task.done():
            self._stopping = True
            task.cancel()
        interrupted = False
        while not task.done():
            try:
                await asyncio.wait((task,))
            except asyncio.CancelledError:
                interrupted = True
        if task.cancelled():
            # A task cancelled before its first step never enters the stream context.
            await stream.aclose()
            async with self._condition:
                self._set_error(asyncio.CancelledError())
                self._done = True
                self._condition.notify_all()
        else:
            task.result()
        if interrupted:
            raise asyncio.CancelledError

    async def aclose(self) -> None:
        """Drain the worker before clearing private retained events and results."""
        if self._closed:
            return
        try:
            if self._task is None:
                stream = self._stream
                assert stream is not None
                await stream.aclose()
            else:
                await self.interrupt()
        finally:
            async with self._condition:
                self._closed = True
                self._stream = None
                self._events.clear()
                self._result = None
                self._error = None
                self._error_traceback = None
                self._condition.notify_all()
