"""Storage contract for a conversation shared by independent workers."""

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager, nullcontext
from copy import deepcopy
from dataclasses import dataclass, field
from threading import Lock
from typing import Protocol

from openai_agents.codex.errors import RunError
from openai_agents.codex.result import ConversationState


@dataclass
class StoredConversation:
    """The snapshot held under a lock. A new conversation starts with state=None."""

    state: ConversationState | None
    _checkpoint: Callable[[], Awaitable[None]] | None = field(
        default=None, init=False, repr=False, compare=False
    )

    async def checkpoint(self) -> None:
        """Commit progress while retaining the exclusive conversation lease.

        Only an explicitly enabled backend supplies this capability. A successful
        checkpoint survives a later exceptional exit; subsequent unsaved changes
        still roll back. The backend must finish the write before releasing its
        lease, including during cancellation. Await checkpoints in the task that
        owns the lease, before leaving its context.
        """
        if self._checkpoint is None:
            raise RunError(
                "Storage does not support progress checkpoints", code="unsupported_storage"
            )
        await self._checkpoint()


class ConversationStore(Protocol):
    """Session storage with an exclusive lock per ID.

    The `ConversationStore` name is deprecated. Import this protocol as `SessionStorage`.
    """

    def lock(self, conversation_id: str) -> AbstractAsyncContextManager[StoredConversation]:
        """Acquire exclusive access to the ID before reading its last committed state.

        Acquire even for an ID that has no snapshot yet. Yield a private copy.
        On normal exit, commit the new state if set, then release the lock.
        On exceptional exit, discard changes and release the lock. A worker
        that loses the lock must be unable to commit its snapshot. An explicitly
        enabled StoredConversation.checkpoint() commits an intermediate state
        without releasing the lock; those earlier commits survive an exception.
        """
        ...


SessionStorage = ConversationStore
"""Protocol for reading and saving session snapshots under an exclusive lock per ID."""


class SessionNotFound(RunError):
    def __init__(self, session_id: str):
        super().__init__(
            f"Session {session_id!r} was not found",
            code="session_not_found",
            details={"session_id": session_id},
        )


def _validate_id(conversation_id: str) -> None:
    if not isinstance(conversation_id, str) or not conversation_id.strip():
        raise ValueError("Expected a non-empty conversation ID")


def _busy(conversation_id: str) -> RunError:
    return RunError(
        "Conversation already has an active turn",
        code="conversation_busy",
        details={"conversation_id": conversation_id},
    )


class InMemorySessionStorage:
    """Share snapshots by ID for the lifetime of this object."""

    def __init__(self) -> None:
        self._states: dict[str, ConversationState] = {}
        self._active: set[str] = set()
        self._guard = Lock()

    @asynccontextmanager
    async def lock(self, conversation_id: str) -> AsyncIterator[StoredConversation]:
        _validate_id(conversation_id)
        with self._guard:
            if conversation_id in self._active:
                raise _busy(conversation_id)
            self._active.add(conversation_id)
        try:
            stored = StoredConversation(deepcopy(self._states.get(conversation_id)))
            yield stored
            if stored.state is not None:
                self._states[conversation_id] = deepcopy(stored.state)
        finally:
            with self._guard:
                self._active.remove(conversation_id)


def _lock_conversation(
    store: ConversationStore | None,
    conversation_id: str | None,
    state: ConversationState | None,
) -> AbstractAsyncContextManager[StoredConversation]:
    if store is None and conversation_id is None:
        return nullcontext(StoredConversation(state))
    if store is None or conversation_id is None:
        raise ValueError("Pass store and conversation_id together")
    if state is not None:
        raise ValueError("Pass either state or a stored conversation ID")
    _validate_id(conversation_id)
    return store.lock(conversation_id)
