"""Portable settings saved alongside the Codex thread history."""

from dataclasses import dataclass, field, replace
from os import fspath
from pathlib import Path
from typing import Any, Literal, cast

from pydantic import TypeAdapter

from openai_agents.codex.agent import Agent
from openai_agents.codex.environment import Environment, LocalEnvironment
from openai_agents.codex.errors import RunError
from openai_agents.codex.sandbox import Sandbox
from openai_agents.codex.tool import FunctionTool

# Freeze the published presentation shapes; new Agent fields need a distinct contract.
_PRESENTATION_SETTINGS_KEYS = frozenset(
    {
        "version",
        "agent",
        "needs_approval_handler",
        "needs_hooks",
        "sandbox_id",
        "workspace_directory",
        "tool_policies",
    }
)
_PRESENTATION_AGENT_KEYS = frozenset(
    {
        "model",
        "name",
        "instructions",
        "tools",
        "reasoning",
        "hooks",
        "approval_policy",
        "guardian",
        "approval_handler",
        "subagents",
        "instructions_mode",
        "tool_mode",
        "codex_tools",
    }
)


@dataclass
class SessionSettings:
    version: Literal[1, 2, 3, 4, 5, 6]
    agent: Agent
    needs_approval_handler: bool
    needs_hooks: bool
    sandbox_id: str | None
    workspace_directory: str | None
    tool_policies: dict[str, list[str]] = field(default_factory=dict)

    def bind(self, agent: Agent | None) -> Agent:
        effective = agent if agent is not None else self.agent
        required = {t.name for t in effective.tools if isinstance(t, FunctionTool)}
        bound = {
            t.name for t in effective.tools if isinstance(t, FunctionTool) and t.handler is not None
        }
        missing = sorted(required - bound)
        current = {tool.name: tool for tool in effective.tools if isinstance(tool, FunctionTool)}
        for name, policies in self.tool_policies.items():
            if name in current:
                present = _policy_fields(current[name])
                missing.extend(f"{name}.{key}" for key in policies if key not in present)
        if self.needs_approval_handler and effective.approval_handler is None:
            missing.append("approval_handler")
        if self.needs_hooks and not effective.hooks:
            missing.append("hooks")
        if self.agent.guardian and agent is None:
            missing.append("guardian")
        if self.agent.tool_mode == "codex" and agent is None:
            missing.append("tool_mode (supply an agent with explicit tool_mode=codex)")
        if self.agent.codex_tools and agent is None:
            missing.append("codex_tools (supply an agent with explicit codex_tools=True)")
        if missing:
            raise RunError(
                f"Resume with agent.session() to supply {', '.join(missing)}",
                code="session_bindings_required",
            )
        return effective

    def require_no_executor(self) -> None:
        if self.sandbox_id is not None:
            raise RunError(
                f"Supply environment= for sandbox {self.sandbox_id!r}",
                code="sandbox_unavailable",
                details={
                    "sandbox_id": self.sandbox_id,
                    "workspace_directory": self.workspace_directory,
                },
            )
        if self.workspace_directory is not None:
            raise RunError(
                "Supply environment= for a local workspace, or environment=None to disable it",
                code="session_bindings_required",
            )

    @staticmethod
    def read(value: Any) -> "SessionSettings":
        if isinstance(value, dict) and value.get("version") in (4, 5, 6):
            if value["version"] == 5 and not value.get("tool_policies"):
                raise RunError("Missing tool policy requirements", code="invalid_state")
            agent = value.get("agent")
            if (
                type(value["version"]) is not int
                or value.keys() != _PRESENTATION_SETTINGS_KEYS
                or not isinstance(agent, dict)
                or agent.keys() != _PRESENTATION_AGENT_KEYS
                or agent["tool_mode"] not in ("direct", "codex")
                or any(type(agent[key]) is not bool for key in ("codex_tools", "guardian"))
                or (agent["subagents"] is not None and type(agent["subagents"]) is not bool)
                or any(
                    type(value[key]) is not bool
                    for key in ("needs_approval_handler", "needs_hooks")
                )
                or not isinstance(value["tool_policies"], dict)
                or (value["version"] == 4 and value["tool_policies"])
            ):
                raise RunError("Invalid presentation settings contract", code="invalid_state")
        settings = _settings.validate_python(value)
        agent = settings.agent
        if (
            agent.hooks
            or agent.approval_handler is not None
            or any(
                isinstance(t, FunctionTool)
                and (
                    t.handler is not None
                    or t.input_transform is not None
                    or t.output_transform is not None
                )
                for t in agent.tools
            )
        ):
            raise RunError(
                "Stored settings cannot include hooks or callbacks", code="invalid_state"
            )
        return settings


def _policy_fields(tool: FunctionTool) -> list[str]:
    fields = []
    if tool.input_transform is not None:
        fields.append("input_transform")
    if tool.output_transform is not None:
        fields.append("output_transform")
    if tool.policy_timeout is not None:
        fields.append("policy_timeout")
    if fields and tool.needs_approval:
        fields.append("needs_approval")
    return fields


def settings_for(
    agent: Agent, environment: Environment, *, provider_required: bool = False
) -> dict[str, Any]:
    policies = {
        tool.name: fields
        for tool in agent.tools
        if isinstance(tool, FunctionTool) and (fields := _policy_fields(tool))
    }
    tools = [
        replace(tool, handler=None, input_transform=None, output_transform=None)
        if isinstance(tool, FunctionTool)
        else tool
        for tool in agent.tools
    ]
    sandbox_id = directory = None
    if isinstance(environment, LocalEnvironment):
        directory = str(Path(environment.workspace_directory).resolve())
    elif isinstance(environment, Sandbox):
        sandbox_id = environment.id
        directory = fspath(environment.cwd)
    settings = SessionSettings(
        # Earlier readers must reject the presentation and grant contract.
        # Versions 5 and 6 retain the existing policy and provider requirements.
        version=6 if provider_required else 5 if policies else 4,
        tool_policies=policies,
        agent=replace(agent, tools=tools, approval_handler=None, hooks=[]),
        needs_approval_handler=agent.approval_handler is not None,
        needs_hooks=bool(agent.hooks),
        sandbox_id=sandbox_id,
        workspace_directory=directory,
    )
    return cast(dict[str, Any], _settings.dump_python(settings, mode="json"))


_settings: TypeAdapter[SessionSettings] = TypeAdapter(SessionSettings)
