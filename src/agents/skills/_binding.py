"""Build the catalog and tool bindings used by all agent types."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ..exceptions import UserError
from ..run_context import RunContextWrapper
from ..tool import FunctionTool, function_tool
from ..tool_context import ToolContext
from ..tracing import custom_span
from . import _resources as skill_resources, _tracing as skill_tracing
from ._instructions import render_catalog
from ._selection import current_selections
from .config import _resolve_permission, _selector_error
from .skill import Skill

if TYPE_CHECKING:
    from ..agent_internal.skill_registration import SkillRegistration
    from ._scripts import ScriptBinding
    from .config import SkillConfig


@dataclass(frozen=True, kw_only=True)
class SkillBinding:
    instructions: str
    tools: tuple[FunctionTool, ...]
    names: frozenset[str]
    ambiguous_names: frozenset[str]
    catalog: str
    selected: tuple[Skill, ...] = ()
    diagnostics: bool = False
    skills_missing_script_runtime: int = 0
    scripts: tuple[ScriptBinding, ...] = ()
    script_tool: FunctionTool | None = None
    resource_pins: frozenset[str] = frozenset()

    def name_for(self, skill: Skill) -> str:
        return _catalog_name(skill, self.ambiguous_names)

    def selected_script(self, arguments: str) -> str | None:
        """Capture eligibility before approval, including when validation defers the policy."""
        try:
            params = json.loads(arguments)
        except ValueError:
            return None
        if isinstance(params, dict):
            for script in self.scripts:
                if script.name == params.get("skill_name") and params.get("path") in script.paths:
                    return script.selection_pin if script.is_selected() else None
        return None

    def bind_script_selection(
        self, call_id: str, selection: str | None, *, approved: bool = False
    ) -> None:
        calls = current_selections().calls
        if approved or selection is None:
            # An approval cannot grant a selection missing from the original response.
            calls[call_id] = selection
        else:
            # Fresh eligible calls still recheck live access across awaits.
            calls.pop(call_id, None)

    def record(self, status: str, *, size: int | None = None) -> None:
        if self.diagnostics:
            with custom_span("skill_read", data={"status": status, "characters": size}):
                pass

    def document(self, skill: Skill) -> str:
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
    settings: SkillConfig,
    allow_runtime: bool,
    allow_local: bool,
) -> SkillBinding | None:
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
            raise UserError("Duplicate skill identity. Set source= on skills or alias= on plugins.")
        aliases[qualified] = entry
        if counts[skill.name] == 1:
            aliases[skill.name] = entry

    keys = {alias: f"{entry.skill.source}:{entry.skill.name}" for alias, entry in aliases.items()}
    ambiguous = frozenset(name for name, count in counts.items() if count > 1)
    resources = _resolve_permission(settings.allow_resources, keys, "allow_resources", ambiguous)
    execution = _resolve_permission(settings.allow_scripts, keys, "allow_scripts", ambiguous)
    if not registrations:
        if settings.selected_skills:
            raise UserError("Cannot select a skill without a catalog.")
        return None

    selected: list[SkillRegistration] = []
    for index, name in enumerate(settings.selected_skills):
        if name not in aliases:
            raise _selector_error("selected_skills", index, name, ambiguous)
        if aliases[name] not in selected:
            selected.append(aliases[name])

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
        document = binding.document(skill)
        current_selections().names[skill_name] = pins[skill_name]
        if isinstance(ctx, ToolContext):
            skill_tracing.record_read(ctx.tool_call_id, f"{skill.source}:{skill.name}", document)
        return document

    tools = [read_skill] if catalog else []
    if compact and catalog:

        @function_tool
        async def list_skills() -> str:
            """List direct skill names and full descriptions."""
            return listing

        tools.append(list_skills)

    from ._scripts import ScriptBinding, bind_script_tool

    packages: dict[str, Skill] = {}
    scripts: list[ScriptBinding] = []
    missing_runtime = 0
    pins: dict[str, frozenset[str]] = {}
    resource_access: dict[str, str] = {}
    for entry in active:
        skill = entry.skill
        name = _catalog_name(skill, ambiguous)
        policy = skill._policy
        key = f"{skill.source}:{skill.name}"
        readable = policy.allow_resources is not False and (resources is None or key in resources)
        pins[name] = frozenset()
        if readable and _readable(skill):
            packages[name] = skill
            resource_access[name] = entry.selection_pin(skill._pin)
            pins[name] = frozenset([resource_access[name]])

        enabled = policy.allow_scripts is not False and (
            key in execution if execution is not None else policy.allow_scripts is True
        )
        if not allow_runtime or not enabled:
            continue
        runtime = (
            policy.script_runtime if policy.script_runtime is not None else settings.script_runtime
        )
        if runtime is None and allow_local and entry.allows_local:
            from ._local_scripts import local_runtime

            runtime = local_runtime()
        if runtime is None:
            if settings.diagnostics and any(
                path.startswith("scripts/") for path, _ in skill._files
            ):
                missing_runtime += 1
            continue
        if runtime.paths(skill):
            script = ScriptBinding(entry, runtime, name, preselected=name not in catalog)
            scripts.append(script)
            pins[name] |= {script.selection_pin}

    def resource_selected(name: str) -> bool:
        # Callers have already matched an active package. Only application-selected
        # packages bypass the read. For the rest, a handoff can reuse the same name
        # for a different revision, so the earlier read must match the pin too.
        return name not in catalog or resource_access[name] in current_selections().names.get(
            name, ()
        )

    if packages:

        @function_tool
        async def read_skill_resource(skill_name: str, path: str, offset: int = 0) -> str:
            """Read text using the exact skill name from the procedure. Never executes files.

            Pass a relative path or an empty path to list files. Resume with next_offset.
            """
            package = packages.get(skill_name)
            if package is None or not resource_selected(skill_name):
                return (
                    "Unknown package or unselected skill. For a catalog skill, call read_skill "
                    "with its exact name in this run, even if you read it in an earlier run."
                )
            return skill_resources.page(package._files, path, offset)

        tools.append(read_skill_resource)

    script_tool = None
    if scripts:
        script_tool = bind_script_tool(scripts)
        tools.append(script_tool)

    binding = SkillBinding(
        instructions=instructions,
        tools=tuple(tools),
        ambiguous_names=ambiguous,
        names=frozenset(counts) | frozenset(catalog),
        catalog=settings.catalog,
        selected=tuple(entry.skill for entry in selected),
        diagnostics=settings.diagnostics,
        skills_missing_script_runtime=missing_runtime,
        scripts=tuple(scripts),
        script_tool=script_tool,
        resource_pins=frozenset(s._pin for s in packages.values()),
    )
    return binding
