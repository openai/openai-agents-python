"""Read valid chronological history without spending the limit on corrupt records.

Backends own their lock, transaction, physical ordering, and corruption policy. A
page is a complete suffix, not an offset: re-reading an expanded suffix preserves
backend visibility and allows one stored record to decode to multiple items.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TypeVar

from ..items import TResponseInputItem

_Row = TypeVar("_Row")


async def read_ordered_history(
    fetch: Callable[[int | None], Awaitable[list[_Row]]],
    decode: Callable[[list[_Row]], Awaitable[list[TResponseInputItem]]],
    limit: int | None,
) -> list[TResponseInputItem]:
    """Read chronological pages under the caller's existing storage boundary.

    Fetch preserves each backend's unlimited and non-positive limit semantics.
    Positive limits count decoded items; expand past corrupt records as needed.
    """
    window = limit
    while True:
        rows = await fetch(window)
        items = await decode(rows)
        if limit is None or limit <= 0:
            return items
        if len(items) >= limit:
            return items[-limit:]
        assert window is not None
        if len(rows) < window:
            return items
        window *= 2


def read_ordered_history_sync(
    fetch: Callable[[int | None], list[_Row]],
    decode: Callable[[list[_Row]], list[TResponseInputItem]],
    limit: int | None,
) -> list[TResponseInputItem]:
    """Read using the same policy while a synchronous worker owns its lock."""
    window = limit
    while True:
        rows = fetch(window)
        items = decode(rows)
        if limit is None or limit <= 0:
            return items
        if len(items) >= limit:
            return items[-limit:]
        assert window is not None
        if len(rows) < window:
            return items
        window *= 2
