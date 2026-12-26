"""Expand approved packages once without starting or connecting clients."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ..plugins import Plugin
from .skill_registration import PluginOrigin, SkillRegistration

if TYPE_CHECKING:
    from ..mcp import MCPServerStreamableHttp


@dataclass(frozen=True, kw_only=True)
class MCPBinding:
    origin: PluginOrigin
    client: MCPServerStreamableHttp = field(repr=False)


@dataclass(frozen=True, kw_only=True)
class PluginOutputs:
    skills: tuple[SkillRegistration, ...] = ()
    bindings: tuple[MCPBinding, ...] = ()
    revisions: tuple[tuple[str, str, str], ...] = field(default=(), repr=False)
    count: int = 0


def expand_plugins(plugins: Sequence[Plugin]) -> PluginOutputs:
    skills: list[SkillRegistration] = []
    bindings: list[MCPBinding] = []
    revisions: list[tuple[str, str, str]] = []
    for plugin in plugins:
        origin = PluginOrigin(
            name=plugin.declared_name, alias=plugin.name, revision=plugin.revision
        )
        skills.extend(SkillRegistration(skill=s, origin=origin) for s in plugin.skills)
        bindings.extend(MCPBinding(origin=origin, client=c) for c in plugin.servers)
        if origin.revision:
            revisions.append((origin.alias, origin.revision, plugin.sha256))
    return PluginOutputs(
        skills=tuple(skills),
        bindings=tuple(bindings),
        revisions=tuple(revisions),
        count=len(plugins),
    )
