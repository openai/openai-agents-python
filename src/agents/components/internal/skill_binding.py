"""Build the catalog and tool bindings used by all agent types."""

from __future__ import annotations

import json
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
from .skill_selection import current_selections

if TYPE_CHECKING:
    from ..skills import Skills
    from .contributions import SkillRegistration
    from .skill_scripts import ScriptBinding


@dataclass(frozen=True, kw_only=True)
class SkillBinding:
    instructions: str
    tools: tuple[FunctionTool, ...]
    names: frozenset[str]
    ambiguous_names: frozenset[str]
    deferred: tuple[Skill, ...]
    selected: tuple[Skill, ...] = ()
    diagnostics: bool = False
    scripts: tuple[ScriptBinding, ...] = ()
    script_tool: FunctionTool | None = None
    resource_pins: frozenset[str] = frozenset()

    def name_for(self, skill: Skill) -> str:
        return _catalog_name(skill, self.ambiguous_names)

    def bind_approved_script(self, call_id: str, arguments: str) -> None:
        try:
            name = json.loads(arguments)["skill_name"]
        except (ValueError, TypeError, KeyError):
            raise UserError("Cannot resume an invalid skill script request.") from None
        for script in self.scripts:
            if script.name == name and script.runtime.needs_approval:
                current_selections().calls[call_id] = script.script_id
                return
        raise UserError("Restore the original approved skill script.")

    def record(self, status: str, *, size: int | None = None) -> None:
        if self.diagnostics:
            with custom_span("skill_read", data={"status": status, "characters": size}):
                pass

    def check_access(self) -> None:
        # The agent advertises one fixed catalog. If a grant expires, silently
        # dropping an entry could change which skill a short name identifies.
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
        name = self.name_for(skill)
        for scripts in self.scripts:
            if scripts.skill is skill:
                body += (
                    "\n\nUse run_skill_script for the following entry points when needed. "
                    f"Use skill_name {name} and pass [] for no arguments.\n"
                    + "\n".join(scripts.paths)
                )
        if self.resource_pins and skill._pin in self.resource_pins:
            return f"{body}\n\nUse read_skill_resource with skill_name {name} for linked files."
        return body


def _catalog_name(skill: Skill, ambiguous: frozenset[str]) -> str:
    return f"{skill.source}:{skill.name}" if skill.name in ambiguous else skill.name


def _readable(skill: Skill) -> bool:
    return any(skill_resources.text(path, data) is not None for path, data in skill._files)


def bind_skills(
    registrations: Sequence[SkillRegistration],
    *,
    settings: Skills,
    allow_runtime: bool,
    allow_local: bool,
) -> SkillBinding:
    """Bind the listing, explicit choices and readers to the same snapshot."""
    compact = settings.catalog == "compact"
    # Reserve names before filtering. If one of two "status" skills is manual-only,
    # the other still needs its source prefix so the name means the same thing
    # to the application and the model.
    counts = Counter(entry.skill.name for entry in registrations)
    aliases: dict[str, SkillRegistration] = {}
    for entry in registrations:
        skill = entry.skill
        qualified = f"{skill.source}:{skill.name}"
        if qualified in aliases:
            raise UserError(
                "Duplicate skill identity. Set distinct source labels for same-name skills."
            )
        aliases[qualified] = entry
        if counts[skill.name] == 1:
            aliases[skill.name] = entry

    selected: list[SkillRegistration] = []
    for name in settings.selected_skills:
        if name not in aliases:
            raise UserError("Unknown or ambiguous selected skill. Use a qualified source:name.")
        if aliases[name] not in selected:
            selected.append(aliases[name])

    ambiguous = frozenset(name for name, count in counts.items() if count > 1)
    available = {
        _catalog_name(entry.skill, ambiguous): entry
        for entry in registrations
        if not entry.skill.manual_only and entry not in selected
    }
    # The plan puts selected procedures directly in the instructions. They still
    # need their resource and script bindings even though they bypass read_skill.
    active = [*available.values(), *selected]
    catalog = {name: entry.skill for name, entry in available.items()}
    instructions, listing = render_catalog(catalog, compact=compact) if catalog else ("", "")

    @function_tool
    async def read_skill(ctx: RunContextWrapper[Any], skill_name: str) -> str:
        """Return the Markdown procedure for an exact name in the direct skill catalog."""
        binding.record("request")
        binding.check_access()
        # Application selections accept aliases. The model can only read a name
        # as displayed, so guessing a qualified alias cannot reveal a hidden skill.
        skill = catalog.get(skill_name)
        if skill is None:
            choices = sorted(key for key, item in catalog.items() if item.name == skill_name)
            if choices:
                binding.record("ambiguous")
                return "Ambiguous skill. Choose one of: " + ", ".join(choices)
            binding.record("unknown")
            return "Unknown skill. Choose a name from the direct skill catalog."
        document = await binding.document(skill)
        if skill_name in pins:
            current_selections().names[skill_name] = pins[skill_name]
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

    packages: dict[str, Skill] = {}
    scripts: list[ScriptBinding] = []
    pins: dict[str, str] = {}
    for entry in active:
        skill = entry.skill
        name = _catalog_name(skill, ambiguous)
        policy = skill._policy
        readable = (
            settings.allow_resources if policy.allow_resources is None else policy.allow_resources
        )
        if readable and _readable(skill):
            packages[name] = skill
            pins[name] = entry.selection_pin(skill._pin)

        enabled = settings.allow_scripts if policy.allow_scripts is None else policy.allow_scripts
        if not allow_runtime or not enabled:
            continue
        runtime = (
            policy.script_runtime if policy.script_runtime is not None else settings.script_runtime
        )
        if runtime is None and allow_local and entry.allows_local:
            from .local_scripts import local_runtime

            runtime = local_runtime()
        if runtime is not None and runtime.paths(skill):
            script = ScriptBinding(skill, runtime, name)
            scripts.append(script)
            pins[name] = entry.selection_pin(script.script_id)

    def is_selected(name: str) -> bool:
        # Callers have already matched an active package. Only application-selected
        # packages bypass the read. For the rest, a handoff can reuse the same name
        # for a different revision, so the earlier read must match the pin too.
        return name not in catalog or current_selections().names.get(name) == pins[name]

    if packages:

        @function_tool
        async def read_skill_resource(skill_name: str, path: str, offset: int = 0) -> str:
            """Read text using the exact skill name from the procedure. Never executes files.

            Pass a relative path or an empty path to list files. Resume with next_offset.
            """
            binding.check_access()
            package = packages.get(skill_name)
            if package is None or not is_selected(skill_name):
                return (
                    "Unknown package or unselected skill. For a catalog skill, call read_skill "
                    "with its exact name in this run, even if you read it in an earlier run."
                )
            if package._binding:
                await read_skill_body(package)
                binding.check_access()
            return skill_resources.page(package._files, path, offset)

        tools.append(read_skill_resource)

    script_tool = None
    if scripts:
        script_tool = bind_script_tool(
            scripts, is_selected=is_selected, check_access=lambda: binding.check_access()
        )
        tools.append(script_tool)

    binding = SkillBinding(
        instructions=instructions,
        tools=tuple(tools),
        ambiguous_names=ambiguous,
        names=frozenset(counts) | frozenset(catalog),
        deferred=tuple(entry.skill for entry in active if entry.skill._binding),
        selected=tuple(entry.skill for entry in selected),
        diagnostics=settings.diagnostics,
        scripts=tuple(scripts),
        script_tool=script_tool,
        resource_pins=frozenset(s._pin for s in packages.values()),
    )
    return binding
