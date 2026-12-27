"""Private per-run storage shared by local input and the remote consumer."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager

from ..exceptions import UserError
from ..items import TResponseInputItem


class _RunInputBuffer:
    """Hold the live input one runner can admit, save and acknowledge.

    The runner snapshots unread text before guardrail checks and tracks each
    admitted occurrence until its destination accepts it. The saved prefix
    prevents cancellation from returning Session-owned messages to the queue.
    A remote consumer loads its snapshot from storage for each eligible turn.
    """

    def __init__(self) -> None:
        self._messages: list[str] = []
        self._steering: asyncio.Future[None] | None = None
        self._in_flight: list[tuple[str, TResponseInputItem]] = []
        self._saved = 0

    @property
    def pending_input(self) -> list[str]:
        """Return a copy of unread messages in arrival order, excluding those in flight."""
        return list(self._messages)


@contextmanager
def _input_queue_scope(
    queue: _RunInputBuffer | None, *, recover: bool = False
) -> Iterator[asyncio.Future[None] | None]:
    """Claim the queue and give the first request its steering signal."""
    if queue is None:
        yield None
        return
    if queue._steering is not None:
        raise UserError("A RunInputQueue can belong to only one active run")
    queue._steering = asyncio.get_running_loop().create_future()
    try:
        yield queue._steering
    finally:
        if recover:
            # A fresh, failed run has no caller-owned state. Leave saved input in the Session.
            queue._messages[:0] = [text for text, _ in queue._in_flight[queue._saved :]]
        queue._in_flight.clear()
        queue._saved = 0
        queue._steering = None
