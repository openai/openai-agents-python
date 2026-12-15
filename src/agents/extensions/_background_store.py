"""Atomic storage boundary for background conversations."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal, Protocol, TypeVar

from agents.exceptions import AgentsException

T = TypeVar("T")
WorkQueue = Literal["all", "foreground", "background"]


class BackgroundStoreError(AgentsException):
    """A transaction may have failed. Workers recover from the last committed state."""


@dataclass(frozen=True)
class Conversation:
    """An account and session bound by the authenticated application."""

    account_id: str
    session_id: str


@dataclass
class StoredConversation:
    """Private JSON state and public events owned by one short transaction.

    The store provides the key, database time in Unix seconds, and the last event
    cursor. A new conversation has no state or due times. Its cursor starts at zero.
    A change may replace state, set due times and append JSON events. Assign each
    event the next cursor in order and commit all changes atomically.
    """

    key: Conversation
    now: float
    state: str | None = field(default=None, repr=False)
    cursor: int = 0
    foreground_due_at: float | None = None
    background_due_at: float | None = None
    events: list[str] = field(default_factory=list, repr=False)

    def next_due(self, queue: WorkQueue) -> float | None:
        """Return the earliest eligible time in the selected queue."""
        if queue == "foreground" or (queue == "all" and self.background_due_at is None):
            return self.foreground_due_at
        if queue == "background" or self.foreground_due_at is None:
            return self.background_due_at
        assert self.background_due_at is not None
        return min(self.foreground_due_at, self.background_due_at)


class BackgroundStore(Protocol):
    """Trusted storage shared by workers and clients.

    Raise BackgroundStoreError on a storage failure. Exceptions raised by
    a change must pass through unchanged and roll the transaction back.
    """

    async def transact(
        self,
        key: Conversation | None,
        change: Callable[[StoredConversation], T],
        *,
        queue: WorkQueue = "all",
    ) -> T | None:
        """Serialize changes per conversation. Roll back on error.

        With key=None, select a due conversation and return None if none
        are due. Use next_due(queue) or an equivalent index on both times.
        Both use the database clock. A synchronous change never performs
        inference or network I/O.
        """
        ...

    async def read_events(
        self, key: Conversation, *, after: int, limit: int
    ) -> list[tuple[int, str]]:
        """Read at most limit events with cursor > after, oldest first."""
        ...
