"""Internal contracts for resolving component contributions."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from ..skill import Skill
from .skill_binding import SkillBinding

if TYPE_CHECKING:
    from ...experimental.components import ToolEvent


class Loader(Protocol):
    def bind(self, skills: Sequence[Skill]) -> SkillBinding: ...


@dataclass(frozen=True, kw_only=True)
class Contributions:
    loader: Loader | None = None
    observers: tuple[Callable[[ToolEvent], None], ...] = ()


# TODO: Stabilize the author contract after testing independent implementations and run-wide scope.
class AgentComponent:
    """An internal registration. Only trusted application code can provide behavior."""

    def configure(self) -> Contributions:
        raise NotImplementedError
