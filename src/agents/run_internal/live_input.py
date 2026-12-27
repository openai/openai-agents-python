"""Bind one remote queue owner to the existing Runner admission pipeline."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

from ..exceptions import UserError
from ..memory.session import await_session_mutation
from ..run_input_queue._buffer import _RunInputBuffer
from ..run_input_queue.remote import (
    RemoteRunInputQueue,
    RunInputMessage,
    _safe_errors,
    _State,
)

if TYPE_CHECKING:
    from ..models.interface import Model
    from ..result import RunResultStreaming


class RemoteConsumer(_RunInputBuffer):
    """Expose only the current snapshot to the local guardrail and receipt machinery."""

    def __init__(self, queue: RemoteRunInputQueue):
        super().__init__()
        self.queue = queue
        self.owner = uuid4().hex
        self._loop = asyncio.get_running_loop()
        self._used = False
        self.stream: RunResultStreaming | None = None
        self._watcher: asyncio.Task[None] | None = None
        self._watcher_phase: Literal["watching", "closing", "failed"] | None = None
        self._request: str | None = None
        self._watermark = 0
        self._batch: list[RunInputMessage] = []
        self._occurrences: dict[int, str] = {}
        self._saved_ids: set[str] = set()
        self._transferred = False
        self._staging: set[str] = set()
        self.handoff: tuple[RunInputMessage, ...] = ()

    def start(self) -> None:
        if self._used or self._loop is not asyncio.get_running_loop():
            raise UserError("A remote consumer is reserved for one run on its event loop.")
        self._used = True

    async def prepare(self, *, initial: bool, after_answer: bool = False) -> asyncio.Future[None]:
        await self.stop_watcher()
        request = uuid4().hex

        def arm(state: _State) -> tuple[int, list[RunInputMessage]]:
            batch = [state.message(e) for e in state.entries if not initial and not e.applying]
            if batch or not after_answer:
                state.request = request
            return state.sequence, batch

        self._watermark, self._batch = await self.queue._update(
            arm, owner=self.owner, with_text=not initial
        )
        self._messages = [e.text for e in self._batch]
        self._request = request
        self._steering = self._loop.create_future()
        return self._steering

    async def reserve_batch(self, model: Model) -> bool:
        # Reserve the checked prefix before copying it into a resumable RunState.
        ids = [entry.id for entry in self._batch]

        def mark(state: _State) -> None:
            if (
                state.request != self._request
                or [e.id for e in state.entries if not e.applying][: len(ids)] != ids
            ):
                raise UserError("Pending input changed during guardrail checks.")
            for entry in state.entries:
                if entry.id in ids:
                    entry.applying = True

        self._staging = set(ids)
        await self.queue._update(mark, owner=self.owner)
        if model.get_live_input_mode() != "defer":
            return True
        await self.queue._update(self._restore_staging, owner=self.owner)
        self._staging.clear()
        return False

    def _restore_staging(self, state: _State) -> None:
        for entry in state.entries:
            if entry.id in self._staging:
                entry.applying = False

    def bind_batch(self) -> None:
        # commit_server_response correlates each raw occurrence with its InputItem.input_id.
        self._staging.clear()
        fresh = self._in_flight[-len(self._batch) :]
        for (_, raw), entry in zip(fresh, self._batch, strict=True):
            self._occurrences[id(raw)] = entry.id

    def session_saved(self) -> None:
        self._saved_ids.update(self._occurrences.values())

    def transferred(self) -> None:
        # The returned state now owns any occurrences omitted by a server-side filter.
        self._transferred = True

    @_safe_errors
    async def refresh_steering(self, *, enabled: bool) -> bool:
        """Check the current plan before start hooks, dispatch and on each wakeup."""
        request = self._request
        signal = self._steering
        if request is None or signal is None:
            return False
        state = await self.queue._head()
        state.check_owner(self.owner)
        if state.request != request:
            raise UserError("Remote input request changed.")
        if enabled and state.steer_sequence > self._watermark:
            if self._request == request and not signal.done():
                signal.set_result(None)
            return True
        return False

    @_safe_errors
    async def watch(self, enabled: bool) -> None:
        """Join the previous attempt's subscription without releasing the turn's request."""
        await self._join_watcher()
        request = self._request
        signal = self._steering
        if request is None or signal is None:
            return
        if await self.refresh_steering(enabled=enabled) or not enabled:
            return

        def fail() -> None:
            # A retry can start while unsubscribe is suspended, even if steering is now unsafe.
            self._watcher_phase = "failed"
            if self._request == request and not signal.done():
                signal.set_result(None)

        async def poll() -> None:
            try:
                changes = self.queue.watch_changes()
                try:
                    while self._watcher_phase == "watching":
                        try:
                            await anext(changes)
                        except StopAsyncIteration:
                            return
                        # A notification can win a race with cancellation of the read.
                        if self._watcher_phase != "watching":
                            return
                        if await self.refresh_steering(enabled=True):
                            self._watcher_phase = "closing"
                            return
                finally:
                    # A normal stop enters closing before cancelling the notification read.
                    # Publish any other failure before waiting for cleanup.
                    if self._watcher_phase == "watching":
                        fail()
                    await changes.aclose()
            except asyncio.CancelledError:
                if self._watcher_phase == "closing":
                    raise
                fail()
            except Exception:
                # Setup and cleanup can also fail. Keep the adapter error out of diagnostics.
                fail()

        self._watcher_phase = "watching"
        self._watcher = asyncio.create_task(poll())

    def failed_watch_signal(self) -> asyncio.Future[None] | None:
        if self._watcher is not None and self._watcher_phase == "failed":
            return self._steering
        return None

    def retire_watcher(self) -> None:
        """Stop polling as soon as a dispatch check rules out interruption."""
        if self._watcher is not None and self._watcher_phase == "watching":
            self._watcher_phase = "closing"
            self._watcher.cancel()

    @_safe_errors
    async def stop_watcher(self, *, raise_on_failure: bool = True) -> None:
        self._request = None
        await self._join_watcher(raise_on_failure=raise_on_failure)

    async def _join_watcher(self, *, raise_on_failure: bool = True) -> None:
        self.retire_watcher()
        watcher, self._watcher = self._watcher, None
        if watcher is not None:
            await await_session_mutation(asyncio.gather(watcher, return_exceptions=True))
            failed = self._watcher_phase == "failed"
            self._watcher_phase = None
            if raise_on_failure and failed:
                raise UserError("Cannot read the remote input queue watcher.")
            if raise_on_failure and not watcher.cancelled():
                watcher.result()

    async def accepted(self) -> None:
        # The existing receipt callback has removed only confirmed raw occurrences.
        remaining = {id(raw) for _, raw in self._in_flight}
        accepted = {key for raw, key in self._occurrences.items() if raw not in remaining}
        self._saved_ids.update(accepted)
        request = self._request
        await self.stop_watcher()

        def settle(state: _State) -> None:
            if state.request != request:
                raise UserError("Remote input request changed.")
            state.request = None
            state.settle(accepted)

        await self.queue._update(settle, owner=self.owner)
        self._saved_ids.difference_update(accepted)
        self._occurrences = {raw: key for raw, key in self._occurrences.items() if raw in remaining}

    @_safe_errors
    async def close(self) -> None:
        def discard_handoff() -> None:
            self.handoff = ()

        def release(state: _State) -> None:
            self._restore_staging(state)
            settled = set(self._saved_ids)
            if self._transferred:
                withheld = set(self._occurrences.values()) - settled
                if self.stream is None:
                    self.handoff = tuple(
                        state.message(e) for e in state.entries if e.id in withheld
                    )
                settled.update(withheld)
            state.settle(settled)
            # Unknown external effects stay blocked until explicit operator reconciliation.
            state.owner = state.request = None

        try:
            if self.stream is not None:
                await self.stream._settle_for_input_queue()
            await self.stop_watcher()
        finally:
            await self.queue._update(
                release,
                owner=self.owner,
                on_conflict=discard_handoff,
                with_text=bool(self._transferred and self.stream is None and self._occurrences),
            )
