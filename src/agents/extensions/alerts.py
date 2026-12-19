"""Store a one-shot alert independently of a live agent conversation."""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Callable
from contextlib import closing
from contextvars import copy_context
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Protocol

from agents.memory.session import await_session_mutation

__all__ = ["Alert", "AlertInbox", "SQLiteAlertInbox"]


@dataclass(frozen=True, kw_only=True)
class Alert:
    """One saved alert. Only the first committed receive sets is_new to True."""

    id: str = field(repr=False)
    text: str = field(repr=False)
    is_new: bool


class AlertInbox(Protocol):
    """Durable alerts for one authenticated account, shared across devices.

    Use a fresh, stable ID for each opt-in. Check access and consent atomically
    on each operation, including retries. Raise PermissionError on denial.
    """

    async def publish(self, alert_id: str, text: str) -> None:
        """Save approved text once. Repeating the same text is safe.

        Raise ValueError if this ID already holds different text.
        """
        ...

    async def receive(self, alert_id: str) -> Alert | None:
        """Return None before publication. Otherwise return the same ID and text.

        Only the first receive marks the alert new. Render by ID even on retry.
        A lost response can lose the signal to notify, but the alert remains.
        """
        ...


def _check_text(value: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Supply nonempty strings for the account ID, alert ID and text.")


class SQLiteAlertInbox:
    """An optional AlertInbox backed by a shared SQLite file on one host.

    Bind account_id in trusted code. The SDK calls
    authorize(cursor, account_id, alert_id, operation) inside each transaction.
    Return True only if the caller may publish or receive this alert now.
    Use the supplied cursor for short synchronous reads on the worker thread.
    Do not retain it or end the transaction.
    """

    def __init__(
        self,
        db_path: str | Path,
        *,
        account_id: str,
        authorize: Callable[[sqlite3.Cursor, str, str, Literal["publish", "receive"]], bool],
    ) -> None:
        if str(db_path) in ("", ":memory:"):
            raise ValueError("Use a shared SQLite database file for alerts.")
        _check_text(account_id)
        self._path = Path(db_path).expanduser().resolve()
        self._account = account_id
        self._authorize = authorize

    async def publish(self, alert_id: str, text: str) -> None:
        """Store an immutable alert. Retry a failed publication with the same ID and text."""
        _check_text(text)
        await self._apply(alert_id, text)

    async def receive(self, alert_id: str) -> Alert | None:
        """Read a saved alert and atomically mark the first receipt across devices."""
        return await self._apply(alert_id, None)

    async def _apply(self, alert_id: str, text: str | None) -> Alert | None:
        _check_text(alert_id)
        key = self._account, alert_id

        def transact() -> Alert | None:
            with closing(sqlite3.connect(self._path)) as db, db, closing(db.cursor()) as cursor:
                cursor.execute("BEGIN IMMEDIATE")
                try:
                    allowed = self._authorize(
                        cursor, *key, "publish" if text is not None else "receive"
                    )
                except StopIteration as exc:
                    # An executor cannot forward StopIteration through an asyncio future.
                    raise RuntimeError("The authorization callback raised StopIteration.") from exc
                if allowed is not True:
                    raise PermissionError("This alert is not authorized.")
                if not db.in_transaction:
                    raise RuntimeError("The authorization callback ended the transaction.")
                cursor.execute(
                    """CREATE TABLE IF NOT EXISTS agent_alerts (
                        account_id TEXT NOT NULL, alert_id TEXT NOT NULL, text TEXT NOT NULL,
                        received INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (account_id, alert_id)
                    )"""
                )
                row = cursor.execute(
                    "SELECT text, received FROM agent_alerts WHERE account_id=? AND alert_id=?",
                    key,
                ).fetchone()
                if text is not None:
                    if row is None:
                        cursor.execute(
                            "INSERT INTO agent_alerts (account_id, alert_id, text) VALUES(?,?,?)",
                            (*key, text),
                        )
                    elif row[0] != text:
                        raise ValueError("This alert ID already holds different text.")
                    return None
                if row is None:
                    return None
                is_new = not row[1]
                if is_new:
                    cursor.execute(
                        "UPDATE agent_alerts SET received=1 WHERE account_id=? AND alert_id=?",
                        key,
                    )
                return Alert(id=alert_id, text=row[0], is_new=is_new)

        # A caller can disconnect after a commit. Settle the transaction before propagating it.
        future = asyncio.get_running_loop().run_in_executor(None, copy_context().run, transact)
        return await await_session_mutation(future)
