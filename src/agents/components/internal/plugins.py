"""Translate trusted package snapshots into component inputs without activating clients."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ...exceptions import UserError
from ..plugin import Plugin
from ..skill import Skill
from .contributions import (
    AgentComponent,
    Contributions,
    MCPBinding,
    PluginOrigin,
    PluginOutputs,
    SkillRegistration,
)

if TYPE_CHECKING:
    from ...mcp import MCPServerStreamableHttp


# TODO: Revisit public exposure when an import wrapper cannot enforce a required policy.
@dataclass(frozen=True, kw_only=True)
class Plugins(AgentComponent):
    """Apply application policy to resolved packages only. Never connect, fetch or execute."""

    strict: bool = False
    skills_only: bool = False
    # Only compare revisions from a trusted import. A caller-supplied label proves no authenticity.
    approved_revisions: frozenset[tuple[str, str]] | None = field(default=None, repr=False)
    allowed_clients: tuple[MCPServerStreamableHttp, ...] | None = field(default=None, repr=False)
    required_clients: tuple[MCPServerStreamableHttp, ...] = field(default=(), repr=False)
    required_skills: frozenset[str] = frozenset()

    def configure(self) -> Contributions:
        return Contributions(plugins=self)

    def include_skill(self, origin: PluginOrigin, skill: Skill) -> bool:
        """A replacement can narrow the registration without rewriting its grant."""
        return True

    def expand(self, plugins: Sequence[Plugin]) -> PluginOutputs:
        skills: list[SkillRegistration] = []
        bindings: list[MCPBinding] = []
        revisions: list[tuple[str, str, str]] = []
        count = 0
        for plugin in plugins:
            if self.strict and plugin.skipped:
                # The declaration may contain private or untrusted strings. Details stay on Plugin.
                raise UserError("Plugin contains skipped declarations. Inspect Plugin.skipped.")
            # Check revision approval against the manifest name so installing a
            # package under a different catalog alias cannot change its approval.
            origin = PluginOrigin(
                name=plugin._declared_name or plugin.name,
                alias=plugin.name,
                revision=plugin.revision,
            )
            if self.approved_revisions is not None and (
                origin.revision is None
                or (origin.name, origin.revision) not in self.approved_revisions
            ):
                raise UserError("Plugin revision is not approved.")
            accepted = tuple(s for s in plugin.skills if self.include_skill(origin, s))
            clients = (
                ()
                if self.skills_only
                else tuple(
                    client
                    for client in plugin.servers
                    if self.allowed_clients is None
                    or any(client is allowed for allowed in self.allowed_clients)
                )
            )
            if not accepted and not clients and (plugin.skills or plugin.servers):
                continue
            count += 1
            skills.extend(SkillRegistration(skill=s, origin=origin) for s in accepted)
            bindings.extend(MCPBinding(client=c, origin=origin) for c in clients)
            if origin.revision:
                revisions.append((origin.alias, origin.revision, Plugin._digest(accepted)))

        return PluginOutputs(
            skills=tuple(skills), bindings=tuple(bindings), revisions=tuple(revisions), count=count
        )

    def validate(self, outputs: PluginOutputs) -> None:
        """Required entries can be absent even when no declaration was skipped."""
        # Check the filtered plugin outputs before merging direct registrations.
        # An unrelated skill on the agent cannot satisfy a package requirement.
        names = {f"{entry.skill.source}:{entry.skill.name}" for entry in outputs.skills}
        if not self.required_skills.issubset(names):
            raise UserError("Missing required plugin skill.")
        for client in self.required_clients:
            if not any(binding.client is client for binding in outputs.bindings):
                raise UserError("Missing required plugin MCP client.")
