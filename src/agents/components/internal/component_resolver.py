"""Compose the configured components into one plan at agent construction."""

from __future__ import annotations

from collections.abc import Callable, Sequence

from ...exceptions import UserError
from ..plugin import Plugin
from ..skill import Skill
from ..skills import Skills
from ..tool_audit import ToolEvent
from .component_plan import ComponentPlan
from .contributions import AgentComponent, Loader, PluginOutputs, SkillRegistration
from .plugins import Plugins


def resolve_components(
    *,
    skills: Sequence[Skill],
    components: Sequence[AgentComponent],
    plugins: Sequence[Plugin],
    allow_runtime: bool,
    allow_local: bool = False,
) -> ComponentPlan:
    loader: Loader | None = None
    loader_owner: int | None = None
    adapter: Plugins | None = None
    adapter_owner: int | None = None
    observers: list[Callable[[ToolEvent], None]] = []
    for index, component in enumerate(components):
        if not isinstance(component, AgentComponent):
            raise TypeError(f"components[{index}] must be an agent component.")
        contribution = component.configure()
        if contribution.plugins is not None:
            if adapter_owner is not None:
                raise UserError(
                    f"components[{adapter_owner}] and components[{index}] both provide a "
                    "plugin adapter."
                )
            adapter_owner, adapter = index, contribution.plugins
        if contribution.loader is not None:
            if loader_owner is not None:
                raise UserError(
                    f"components[{loader_owner}] and components[{index}] both provide a "
                    "skill loader. "
                    "Keep only one explicit loader."
                )
            loader_owner, loader = index, contribution.loader
        observers.extend(contribution.observers)

    # Choose the adapter and loader independently of their registration order.
    # A plugin can supply the only skills, or just MCP clients. Expand it before
    # deciding whether the combined catalog needs a default loader.
    outputs = PluginOutputs()
    if plugins:
        if adapter is None:
            adapter = Plugins()
        outputs = adapter.expand(plugins)
    if adapter is not None:
        adapter.validate(outputs)
    registrations = tuple(SkillRegistration(skill=s) for s in skills) + outputs.skills
    binding = None
    selection = None
    if not registrations and isinstance(loader, Skills) and loader.selected_skills:
        raise UserError("Cannot select a skill without a catalog.")
    if registrations:
        selected = loader if loader is not None else Skills()
        binding = selected.bind(registrations, allow_runtime=allow_runtime, allow_local=allow_local)
        # Never export a user-defined class name, repr or catalog value.
        if type(selected) is Skills:
            selection = (
                "default" if loader is None else "explicit",
                "compact" if selected.catalog == "compact" else "full",
            )
        else:
            selection = ("replacement", "custom")
    return ComponentPlan(
        skills=binding,
        registrations=registrations,
        plugins=outputs,
        observers=tuple(observers),
        selection=selection,
    )
