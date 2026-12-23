"""Build the catalog and tool bindings used by all agent types."""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from ...exceptions import UserError
from ...run_context import RunContextWrapper
from ...tool import FunctionTool, function_tool
from ...tool_context import ToolContext
from ...tracing import custom_span
from ..skill import Skill
from . import skill_resources, skill_tracing
from .skill_instructions import render_catalog
from .skill_loading import check_access, read_skill_body


@dataclass(frozen=True, kw_only=True)
class SkillBinding:
    instructions: str
    tools: tuple[FunctionTool, ...]
    names: frozenset[str]
    deferred: tuple[Skill, ...]
    selected: tuple[Skill, ...] = ()
    diagnostics: bool = False

    def record(self, status: str, *, size: int | None = None) -> None:
        if self.diagnostics:
            with custom_span("skill_read", data={"status": status, "characters": size}):
                pass

    def check_access(self) -> None:
        try:
            for skill in self.deferred:
                check_access(skill)
        except UserError:
            self.record("denied")
            raise

    async def document(self, skill: Skill) -> str:
        self.check_access()
        if skill._binding:
            entry = check_access(skill)
            self.record(
                "cache_hit" if entry.body is not None else "join" if entry.pending else "fetch"
            )
            try:
                body = await read_skill_body(skill)
            except UserError as error:
                self.record("denied" if str(error) == "Skill access denied." else "unavailable")
                raise
            self.check_access()
        else:
            body = skill.markdown
        self.record("result", size=len(body))
        if _readable(skill):
            return f"{body}\n\nUse read_skill_resource for linked files. Package ID: {skill._pin}"
        return body


def _readable(skill: Skill) -> bool:
    return any(skill_resources.text(path, data) is not None for path, data in skill._files)


def bind_skills(
    skills: Sequence[Skill],
    *,
    compact: bool,
    selected_skills: Sequence[str] = (),
    diagnostics: bool = False,
) -> SkillBinding:
    """Bind the listing, explicit choices and readers to the same snapshot."""
    counts = Counter(skill.name for skill in skills)
    aliases: dict[str, Skill] = {}
    for skill in skills:
        qualified = f"{skill.source}:{skill.name}"
        if qualified in aliases:
            raise UserError(
                "Duplicate skill identity. Set distinct source labels for same-name skills."
            )
        aliases[qualified] = skill
        if counts[skill.name] == 1:
            aliases[skill.name] = skill

    selected: list[Skill] = []
    for name in selected_skills:
        if name not in aliases:
            raise UserError("Unknown or ambiguous selected skill. Use a qualified source:name.")
        if aliases[name] not in selected:
            selected.append(aliases[name])

    catalog = {
        (s.name if counts[s.name] == 1 else f"{s.source}:{s.name}"): s
        for s in skills
        if not s.manual_only and s not in selected
    }
    active = [*catalog.values(), *selected]
    instructions, listing = render_catalog(catalog, compact=compact) if catalog else ("", "")

    @function_tool
    async def read_skill(ctx: RunContextWrapper[Any], skill_name: str) -> str:
        """Return the Markdown procedure for an exact name in the direct skill catalog."""
        binding.record("request")
        binding.check_access()
        skill = catalog.get(skill_name)
        if skill is None:
            choices = sorted(key for key, item in catalog.items() if item.name == skill_name)
            if choices:
                binding.record("ambiguous")
                return "Ambiguous skill. Choose one of: " + ", ".join(choices)
            binding.record("unknown")
            return "Unknown skill. Choose a name from the direct skill catalog."
        document = await binding.document(skill)
        if isinstance(ctx, ToolContext):
            skill_tracing.record_read(ctx.tool_call_id, f"{skill.source}:{skill.name}", document)
        return document

    tools = [read_skill] if catalog else []
    if compact and catalog:

        @function_tool
        async def list_skills() -> str:
            """List direct skill names and full descriptions."""
            binding.check_access()
            return listing

        tools.append(list_skills)

    packages = {s._pin: s for s in active if _readable(s)}
    if packages:

        @function_tool
        async def read_skill_resource(package_id: str, path: str, offset: int = 0) -> str:
            """Read package text using the ID from the procedure. Never executes files.

            Pass a relative path or an empty path to list files. Resume with next_offset.
            """
            binding.check_access()
            package = packages.get(package_id)
            if package is None:
                return "Unknown package. Read the current procedure first."
            if package._binding:
                await read_skill_body(package)
                binding.check_access()
            return skill_resources.page(package._files, path, offset)

        tools.append(read_skill_resource)

    binding = SkillBinding(
        instructions=instructions,
        tools=tuple(tools),
        names=frozenset(counts) | frozenset(catalog),
        deferred=tuple(s for s in active if s._binding),
        selected=tuple(selected),
        diagnostics=diagnostics,
    )
    return binding
