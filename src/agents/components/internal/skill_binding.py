"""Build the catalog and tool bindings used by all agent types."""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ...exceptions import UserError
from ...run_context import RunContextWrapper
from ...tool import FunctionTool, function_tool
from ...tool_context import ToolContext
from ...tracing import custom_span
from ..skill import Skill
from . import skill_resources, skill_tracing
from .skill_instructions import render_catalog
from .skill_loading import check_access, read_skill_body

if TYPE_CHECKING:
    from ...experimental.components import Skills
    from ..plugin import Plugin
    from .skill_scripts import ScriptBinding


@dataclass(frozen=True, kw_only=True)
class SkillBinding:
    instructions: str
    tools: tuple[FunctionTool, ...]
    names: frozenset[str]
    deferred: tuple[Skill, ...]
    selected: tuple[Skill, ...] = ()
    diagnostics: bool = False
    scripts: tuple[ScriptBinding, ...] = ()
    script_tool: FunctionTool | None = None
    resource_pins: frozenset[str] = frozenset()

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
        for scripts in self.scripts:
            if scripts.skill is skill:
                body += (
                    "\n\nUse run_skill_script for the following entry points when needed. "
                    f"Use script_id {scripts.script_id} and pass [] for no arguments.\n"
                    + "\n".join(scripts.paths)
                )
        if self.resource_pins and (pin := skill._pin) in self.resource_pins:
            return f"{body}\n\nUse read_skill_resource for linked files. Package ID: {pin}"
        return body


def _readable(skill: Skill) -> bool:
    return any(skill_resources.text(path, data) is not None for path, data in skill._files)


def bind_skills(
    skills: Sequence[Skill],
    *,
    settings: Skills,
    plugins: Sequence[Plugin],
    allow_runtime: bool,
    allow_local: bool,
) -> SkillBinding:
    """Bind the listing, explicit choices and readers to the same snapshot."""
    compact = settings.catalog == "compact"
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
    for name in settings.selected_skills:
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

    from .skill_scripts import ScriptBinding, bind_script_tool

    # A plugin grant belongs to that import, including any alias applied to its skills.
    packaged = {id(s) for plugin in plugins for s in plugin.skills}
    packages: dict[str, Skill] = {}
    scripts: list[ScriptBinding] = []
    for skill in active:
        policy = skill._policy
        readable = (
            settings.allow_resources if policy.allow_resources is None else policy.allow_resources
        )
        if readable and _readable(skill):
            packages[skill._pin] = skill

        enabled = settings.allow_scripts if policy.allow_scripts is None else policy.allow_scripts
        if not allow_runtime or not enabled:
            continue
        runtime = (
            policy.script_runtime if policy.script_runtime is not None else settings.script_runtime
        )
        source = "plugin" if id(skill) in packaged else "skill"
        if runtime is None and allow_local and policy.local == source:
            from .local_scripts import local_runtime

            runtime = local_runtime()
        if runtime is not None and runtime.paths(skill):
            scripts.append(ScriptBinding(skill, runtime))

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

    script_tool = None
    if scripts:
        script_tool = bind_script_tool(scripts, check_access=lambda: binding.check_access())
        tools.append(script_tool)

    binding = SkillBinding(
        instructions=instructions,
        tools=tuple(tools),
        names=frozenset(counts) | frozenset(catalog),
        deferred=tuple(s for s in active if s._binding),
        selected=tuple(selected),
        diagnostics=settings.diagnostics,
        scripts=tuple(scripts),
        script_tool=script_tool,
        resource_pins=frozenset(packages),
    )
    return binding
