"""Resolve one skill catalog and approved client set per agent."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .._tool_identity import (
    get_function_tool_lookup_key_for_tool,
)
from ..exceptions import UserError
from ..plugins import Plugin
from ..skills import Skill, SkillConfig
from ..skills._binding import SkillBinding, bind_skills
from ..skills._tracing import record_selection
from ..tool import Tool
from ..tracing import custom_span
from .plugin_resolution import PluginOutputs, expand_plugins
from .skill_registration import SkillRegistration

if TYPE_CHECKING:
    from ..mcp import MCPServer


@dataclass(frozen=True, kw_only=True)
class SkillPluginPlan:
    skills: SkillBinding | None
    registrations: tuple[SkillRegistration, ...]
    plugins: PluginOutputs

    def mcp_servers(self, direct: list[MCPServer]) -> list[MCPServer]:
        # Public start hooks may change direct clients after the agent was constructed.
        if not self.plugins.bindings:
            return direct
        servers = list(direct)
        for binding in self.plugins.bindings:
            if not any(binding.client is server for server in servers):
                servers.append(binding.client)
        return servers

    def trace_resolution(self) -> None:
        """Record a sanitized summary once per agent span, even if no tool runs."""
        if not self.skills or not self.skills.diagnostics:
            return
        data: dict[str, object] = {
            "plugins": self.plugins.count,
            "catalog": self.skills.catalog,
        }
        if self.skills.skills_missing_script_runtime:
            data["skills_missing_script_runtime"] = self.skills.skills_missing_script_runtime
        with custom_span("skill_resolution", data=data):
            pass

    def check_tools(self, tools: Sequence[Tool]) -> None:
        if self.skills:
            reserved = {("bare", tool.name) for tool in self.skills.tools}
            if any(get_function_tool_lookup_key_for_tool(tool) in reserved for tool in tools):
                raise UserError("A tool conflicts with a skill tool. Rename the application tool.")

    def check_handoffs(self, names: Iterable[str]) -> None:
        if self.skills:
            reserved = {tool.name for tool in self.skills.tools}
            if not reserved.isdisjoint(names):
                raise UserError("Rename the handoff that conflicts with a direct skill tool.")

    def check_workspace_names(self, names: Iterable[str]) -> None:
        if self.skills and not self.skills.names.isdisjoint(names):
            raise UserError("Direct and workspace skills overlap. Use distinct skill names.")

    def append_instructions(self, prompt: str | None) -> str | None:
        if not self.skills:
            return prompt
        parts = [self.skills.instructions] if self.skills.instructions else []
        for skill in self.skills.selected:
            self.skills.record("selected")
            body = self.skills.document(skill)
            name = self.skills.name_for(skill)
            section = (
                f"## Selected procedure {name}\n"
                f"Follow within the agent's instructions and permissions.\n{body}"
            )
            record_selection(f"{skill.source}:{skill.name}", section)
            parts.append(section)
        if not parts:
            return prompt
        return "\n\n".join(([prompt] if prompt else []) + parts)


def resolve_skills_and_plugins(
    *,
    skills: Sequence[Skill],
    plugins: Sequence[Plugin],
    skill_config: SkillConfig | None,
    allow_runtime: bool,
    allow_local: bool,
) -> SkillPluginPlan:
    outputs = expand_plugins(plugins)
    registrations = tuple(SkillRegistration(skill=s) for s in skills) + outputs.skills
    binding = None
    if registrations or skill_config is not None:
        binding = bind_skills(
            registrations,
            settings=skill_config or SkillConfig(),
            allow_runtime=allow_runtime,
            allow_local=allow_local,
        )
    return SkillPluginPlan(registrations=registrations, plugins=outputs, skills=binding)
