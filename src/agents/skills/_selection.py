"""Bind follow-up tools to the procedure read in this run or Realtime dispatch."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field


@dataclass(repr=False)
class SkillSelections:
    names: dict[str, frozenset[str]] = field(default_factory=dict)
    # A missing selection stays missing for the turn. Only approved calls can restore a pin.
    calls: dict[str, str | None] = field(default_factory=dict)


_current: ContextVar[SkillSelections | None] = ContextVar("skill_selections", default=None)


@contextmanager
def skill_selection_scope(selections: SkillSelections | None = None) -> Iterator[None]:
    """Keep selections independent even when callers reuse a context wrapper."""
    token = _current.set(selections if selections is not None else SkillSelections())
    try:
        yield
    finally:
        _current.reset(token)


def current_selections() -> SkillSelections:
    # Standalone tool invocations outside a run cannot share dynamic selections.
    return _current.get() or SkillSelections()
