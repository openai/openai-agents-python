"""Experimental agent components. Their configuration and imports may change."""

from __future__ import annotations

import inspect
from collections.abc import Callable, Sequence
from dataclasses import KW_ONLY, dataclass
from typing import Literal

from ..components import Skill
from ..components.internal import contributions
from ..components.internal.skill_binding import SkillBinding, bind_skills
from ..exceptions import UserError

# TODO: On graduation, promote components= and the public imports while keeping the same resolver.
# Decide how callers migrate both experimental paths and whether mixed declarations are legal.
__all__ = ["SkillLoader", "ToolAudit", "ToolEvent"]


@dataclass(frozen=True)
class ToolEvent:
    """A FunctionTool event. The end phase does not imply business success."""

    phase: Literal["start", "end"]
    _: KW_ONLY
    agent_name: str
    tool_name: str
    call_id: str


@dataclass(frozen=True)
class ToolAudit(contributions.AgentComponent):
    """Observe only FunctionTool invocations dispatched by the Runner for this agent.

    The synchronous callback receives metadata on a best-effort basis.
    """

    emit: Callable[[ToolEvent], None]

    def configure(self) -> contributions.Contributions:
        if (
            not callable(self.emit)
            or inspect.iscoroutinefunction(self.emit)
            or inspect.iscoroutinefunction(type(self.emit).__call__)
        ):
            raise TypeError("ToolAudit.emit must be a synchronous callback.")
        return contributions.Contributions(observers=(self.emit,))


@dataclass(frozen=True)
class SkillLoader(contributions.AgentComponent):
    """Configure discovery for all standalone and packaged skills on this agent."""

    catalog: Literal["full", "compact"] = "full"
    _: KW_ONLY
    selected_skills: Sequence[str] = ()
    """Trusted choices to include in this agent's instructions. Clone for a single run."""
    diagnostics: bool = False
    """Trace component_resolution and skill_read for agents with skills."""

    def __post_init__(self) -> None:
        if isinstance(self.selected_skills, (str, bytes)):
            raise TypeError("selected_skills must be a sequence of skill IDs.")
        object.__setattr__(self, "selected_skills", tuple(self.selected_skills))

    def configure(self) -> contributions.Contributions:
        if self.catalog not in ("full", "compact"):
            raise UserError("SkillLoader.catalog must be 'full' or 'compact'.")
        return contributions.Contributions(loader=self)

    def bind(self, skills: Sequence[Skill]) -> SkillBinding:
        return bind_skills(
            skills,
            compact=self.catalog == "compact",
            selected_skills=self.selected_skills,
            diagnostics=self.diagnostics,
        )
