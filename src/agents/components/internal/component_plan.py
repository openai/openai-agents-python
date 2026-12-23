"""Apply the resolved tools, instructions and observers for one agent."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from ..._tool_identity import (
    get_function_tool_lookup_key_for_tool,
    get_function_tool_qualified_name,
)
from ...exceptions import UserError
from ...tool import FunctionTool, Tool
from ...tracing import custom_span
from ..tool_audit import ToolEvent
from .contributions import PluginOutputs, SkillRegistration
from .skill_binding import SkillBinding
from .skill_tracing import record_selection

if TYPE_CHECKING:
    from ...mcp import MCPServer


@dataclass(frozen=True, kw_only=True)
class ComponentPlan:
    skills: SkillBinding | None
    observers: tuple[Callable[[ToolEvent], None], ...]

    selection: tuple[str, str] | None
    registrations: tuple[SkillRegistration, ...]
    plugins: PluginOutputs

    # A sandbox adapter owns these session-bound tools, including the explicit empty selection.
    sandbox_tools: tuple[Tool, ...] | None = None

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
            "observers": len(self.observers),
        }
        if self.selection:
            data["skill_loader"], data["catalog"] = self.selection
        with custom_span("component_resolution", data=data):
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

    async def append_instructions(self, prompt: str | None) -> str | None:
        if not self.skills:
            return prompt
        self.skills.check_access()
        parts = [self.skills.instructions] if self.skills.instructions else []
        for skill in self.skills.selected:
            self.skills.record("selected")
            body = await self.skills.document(skill)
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

    def notify(
        self, phase: Literal["start", "end"], *, agent_name: str, tool: FunctionTool, call_id: str
    ) -> None:
        if not self.observers:
            return
        event = ToolEvent(
            phase,
            agent_name=agent_name,
            tool_name=get_function_tool_qualified_name(tool) or tool.name,
            call_id=call_id,
        )
        for emit in self.observers:
            try:
                emit(event)
            except Exception:
                # Optional observers cannot retry an action or expose callback exceptions.
                continue
