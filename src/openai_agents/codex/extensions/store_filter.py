"""Explicit application transforms at the conversation storage boundary."""

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from copy import deepcopy

from openai_agents.codex.result import ConversationState
from openai_agents.codex.store import ConversationStore, StoredConversation

__all__ = ["FilteredConversationStore"]


def _identity(state: ConversationState) -> tuple[object, ...]:
    return (
        state.thread_id,
        state.get("session_id"),
        state["version"],
        state.codex_revision,
        tuple(child["thread_id"] for child in state.get("children", [])),
    )


class FilteredConversationStore:
    """Transform changed conversation snapshots before storage.

    Pass the wrapper as store= or storage=. The async transform receives a private
    copy under the backend lock and must return a ConversationState. Reads and
    unchanged snapshots bypass transform. Setting state to None skips the write
    and preserves any existing snapshot.

    The trusted application owns content validity, complete redaction, consistency
    across duplicated history and settings, native identities, and safe replay.
    Preserve resumability. Rewrite opaque, signed, or encrypted records only with
    support from their owning format. The wrapper rejects changes to public snapshot
    identities and does not interpret native records.

    Filtering covers writes through this wrapper, including the first snapshot.
    Existing database pages, backups, logs, exceptions, results, and live state
    remain outside that guarantee. A live session may retain original content.
    Its portable checkpoint reflects the committed snapshot.

    Transform failures and cancellation use the backend's rollback path. The wrapper
    never retries or writes unfiltered data after failure. The backend owns
    transactions, durability, and cleanup. Do not acquire the same conversation
    lock recursively from transform.
    """

    def __init__(
        self,
        store: ConversationStore,
        *,
        transform: Callable[[ConversationState], Awaitable[ConversationState]],
    ) -> None:
        from openai_agents.codex.sqlite import SQLiteSessionStorage

        if isinstance(store, SQLiteSessionStorage) and store.checkpoint_during_turn:
            raise ValueError("FilteredConversationStore does not support checkpoints during a turn")
        self._store = store
        self._transform = transform

    @asynccontextmanager
    async def lock(self, conversation_id: str) -> AsyncIterator[StoredConversation]:
        """Hold the backend lock through snapshot access, transformation, and commit.

        Yield a private conversation record. Transform changed state before storing
        it. Set state to None to skip the write. After a successful commit, the
        yielded record reflects the checkpoint from the innermost store.
        """
        async with self._store.lock(conversation_id) as stored:
            record = StoredConversation(deepcopy(stored.state))
            yield record
            state = record.state
            if state is None or state == stored.state:
                stored.state = None
            else:
                identity = _identity(state)
                filtered = await self._transform(deepcopy(state))
                if not isinstance(filtered, ConversationState):
                    raise TypeError("Transform must return a ConversationState")
                if identity != _identity(filtered):
                    raise ValueError("Transform must preserve conversation identities")
                stored.state = deepcopy(filtered)
        if stored.state is not None:
            record.state = deepcopy(stored.state)
