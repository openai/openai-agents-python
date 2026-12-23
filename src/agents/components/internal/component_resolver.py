"""Validate experimental configuration and compose one plan at agent construction."""

from __future__ import annotations

from collections.abc import Callable, Sequence

from ...exceptions import UserError
from ...experimental import ExperimentalAgentConfig
from ...experimental.components import SkillLoader, ToolEvent
from ..skill import Skill
from .component_plan import ComponentPlan
from .contributions import AgentComponent, Loader


def snapshot_experimental(config: ExperimentalAgentConfig | None) -> ExperimentalAgentConfig | None:
    if config is None:
        return None
    if not isinstance(config, dict):
        raise TypeError("Agent experimental must be a dictionary.")
    if any(key != "components" for key in config):
        raise UserError("Unknown experimental setting. Only 'components' is supported.")
    if "components" not in config:
        return {}
    items = config["components"]
    if not isinstance(items, Sequence) or isinstance(items, (str, bytes)):
        raise TypeError("Agent experimental.components must be a sequence.")
    return {"components": tuple(items)}


def resolve_components(
    *, skills: Sequence[Skill], components: Sequence[AgentComponent], plugin_count: int
) -> ComponentPlan:
    loader: Loader | None = None
    owner: int | None = None
    observers: list[Callable[[ToolEvent], None]] = []
    for index, component in enumerate(components):
        if not isinstance(component, AgentComponent):
            raise TypeError(f"components[{index}] must be an agent component.")
        contribution = component.configure()
        if contribution.loader is not None:
            if owner is not None:
                raise UserError(
                    f"components[{owner}] and components[{index}] both provide a skill loader. "
                    "Keep only one explicit loader."
                )
            owner, loader = index, contribution.loader
        observers.extend(contribution.observers)
    binding = None
    selection = None
    if not skills and isinstance(loader, SkillLoader) and loader.selected_skills:
        raise UserError("Cannot select a skill without a catalog.")
    if skills:
        selected = loader if loader is not None else SkillLoader()
        binding = selected.bind(skills)
        # Never export a user-defined class name, repr or catalog value.
        if type(selected) is SkillLoader:
            selection = (
                "default" if loader is None else "explicit",
                "compact" if selected.catalog == "compact" else "full",
            )
        else:
            selection = ("replacement", "custom")
    return ComponentPlan(
        skills=binding, observers=tuple(observers), selection=selection, plugin_count=plugin_count
    )
