"""Experimental settings for the agent's skill catalog and permissions."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import KW_ONLY, dataclass
from typing import Literal

from ..exceptions import UserError
from .internal import contributions
from .internal.skill_binding import SkillBinding, bind_skills
from .plugin import Plugin
from .script_runtime import ScriptRuntime
from .skill import Skill

__all__ = ["Skills"]


@dataclass(frozen=True)
class Skills(contributions.AgentComponent):
    """Configure discovery, file access and script execution for this agent.

    Individual skill and plugin settings override these defaults. Supplying only
    script_runtime selects an environment for explicitly enabled packages.
    Agent-wide execution requires a runtime and never implicitly selects the host.
    """

    catalog: Literal["full", "compact"] = "full"
    _: KW_ONLY
    selected_skills: Sequence[str] = ()
    """Trusted choices to include in this agent's instructions. Clone for a single run."""
    diagnostics: bool = False
    """Trace component_resolution and skill_read for agents with skills."""
    allow_resources: bool = True
    allow_scripts: bool = False
    script_runtime: ScriptRuntime | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.allow_resources, bool) or not isinstance(self.allow_scripts, bool):
            raise TypeError("Skill permissions must be boolean.")
        if self.script_runtime is not None and not isinstance(self.script_runtime, ScriptRuntime):
            raise TypeError("script_runtime must be a ScriptRuntime.")
        if self.allow_scripts and self.script_runtime is None:
            raise UserError("Agent-wide allow_scripts=True requires a script_runtime.")
        if isinstance(self.selected_skills, (str, bytes)):
            raise TypeError("selected_skills must be a sequence of skill IDs.")
        object.__setattr__(self, "selected_skills", tuple(self.selected_skills))

    def configure(self) -> contributions.Contributions:
        if self.catalog not in ("full", "compact"):
            raise UserError("Skills.catalog must be 'full' or 'compact'.")
        return contributions.Contributions(loader=self)

    def bind(
        self,
        skills: Sequence[Skill],
        *,
        plugins: Sequence[Plugin] = (),
        allow_runtime: bool = True,
        allow_local: bool = False,
    ) -> SkillBinding:
        return bind_skills(
            skills,
            settings=self,
            plugins=plugins,
            allow_runtime=allow_runtime,
            allow_local=allow_local,
        )
