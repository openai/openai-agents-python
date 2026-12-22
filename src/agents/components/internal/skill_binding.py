"""Build the catalog and tool bindings used by all agent types."""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass

from ...exceptions import UserError
from ...tool import FunctionTool, function_tool
from ..skill import Skill
from .skill_instructions import render_catalog
from .skill_loading import check_access, read_skill_body


@dataclass(frozen=True, kw_only=True)
class SkillBinding:
    instructions: str
    tools: tuple[FunctionTool, ...]
    names: frozenset[str]
    deferred: tuple[Skill, ...]

    def check_access(self) -> None:
        for skill in self.deferred:
            check_access(skill)


def bind_skills(skills: Sequence[Skill], *, compact: bool) -> SkillBinding:
    """Build the listing and readers over exactly the same snapshot."""
    counts = Counter(skill.name for skill in skills)
    catalog: dict[str, Skill] = {}
    for skill in skills:
        key = skill.name if counts[skill.name] == 1 else f"{skill.source}:{skill.name}"
        if key in catalog:
            raise UserError(
                "Duplicate skill identity. Set distinct source labels for same-name skills."
            )
        catalog[key] = skill

    instructions, listing = render_catalog(catalog, compact=compact)

    @function_tool
    async def read_skill(skill_name: str) -> str:
        """Return the Markdown procedure for an exact name in the direct skill catalog."""
        binding.check_access()
        skill = catalog.get(skill_name)
        if skill is None:
            choices = sorted(key for key, item in catalog.items() if item.name == skill_name)
            if choices:
                return "Ambiguous skill. Choose one of: " + ", ".join(choices)
            return "Unknown skill. Choose a name from the direct skill catalog."
        # TODO: Scope reference reads to their source and authorize scripts separately.
        if skill._binding:
            return await read_skill_body(skill)
        return skill.markdown

    tools = [read_skill]
    if compact:

        @function_tool
        async def list_skills() -> str:
            """List direct skill names and full descriptions."""
            binding.check_access()
            return listing

        tools.append(list_skills)

    binding = SkillBinding(
        instructions=instructions,
        tools=tuple(tools),
        names=frozenset(counts) | frozenset(catalog),
        deferred=tuple(s for s in skills if s._binding),
    )
    return binding
