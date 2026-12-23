"""Scope deferred skill reads to an active grant and share pending acquisitions."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ...exceptions import UserError
from ..skill import Skill

if TYPE_CHECKING:
    from ..sources import SkillStore


@dataclass(repr=False, kw_only=True)
class Entry:
    origin: str
    revision: str
    fetch: Callable[[str], Awaitable[str]]
    body: str | None = None
    pending: asyncio.Task[str] | None = None
    readers: int = 0


@dataclass(kw_only=True)
class _Activation:
    store: SkillStore
    active: bool = True


_active: ContextVar[_Activation | None] = ContextVar("active_skill_store", default=None)


@contextmanager
def activate(store: SkillStore) -> Iterator[None]:
    activation = _Activation(store=store)
    token = _active.set(activation)
    try:
        yield
    finally:
        # Child tasks inherit the activation. Resetting this context alone would
        # leave those tasks able to use the store after the caller exits the scope.
        activation.active = False
        _active.reset(token)


def check_access(skill: Skill) -> Entry:
    active = _active.get()
    if active and active.active and skill._binding:
        entry = active.store._entries.get(skill._binding)
        if entry:
            active.store._check(entry.origin, revision=entry.revision)
            return entry
    raise UserError("Skill access denied.")


async def _load(skill: Skill, *, fetch: Callable[[str], Awaitable[str]]) -> str:
    # Authorization may have changed while the acquisition was queued.
    entry = check_access(skill)
    try:
        markdown = await fetch(entry.revision)
        loaded = Skill.from_markdown(markdown, source=skill.source)
        if (loaded.name, loaded.description) == (skill.name, skill.description) and (
            skill.sha256 is None or loaded.sha256 == skill.sha256
        ):
            return markdown
    except Exception:
        pass
    raise UserError("Pinned skill content unavailable.")


async def read_skill_body(skill: Skill) -> str:
    entry = check_access(skill)
    if entry.body is None:
        if entry.pending is None:
            entry.pending = asyncio.create_task(_load(skill, fetch=entry.fetch))
        entry.readers += 1
        try:
            # Cancelling one reader must leave the fetch available to the others.
            # The last reader owns cleanup if the fetch is still running.
            body = await asyncio.shield(entry.pending)
            check_access(skill)
            entry.body = body
        finally:
            entry.readers -= 1
            if not entry.readers:
                task, entry.pending = entry.pending, None
                if task is not None:
                    if not task.done():
                        task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
    check_access(skill)
    return entry.body
