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
from openai_agents.codex.skills import _selector
from openai_agents.codex.tool import FunctionTool


@dataclass
class SessionSettings:
    version: Literal[1, 2, 3, 4]
    agent: Agent
    needs_approval_handler: bool
    needs_hooks: bool
    sandbox_id: str | None
    workspace_directory: str | None
    needs_skills: bool = False
    needs_provider: bool = False
    tool_policies: dict[str, list[str]] = field(default_factory=dict)

    def bind(self, agent: Agent | None) -> Agent:
        effective = agent if agent is not None else self.agent
        required = {t.name for t in self.agent.tools if isinstance(t, FunctionTool)}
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
        if self.needs_skills and (agent is None or agent.skills is None):
            missing.append("skills")
        if self.needs_hooks and not effective.hooks:
            missing.append("hooks")
        if self.agent.guardian and agent is None:
            missing.append("guardian")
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
        settings = _settings.validate_python(value)
        agent = settings.agent
        if agent.skills:
            raise RunError("Stored settings cannot grant skill access", code="invalid_state")
        if settings.version == 4 and (
            not {"needs_provider", "needs_skills", "tool_policies"}.issubset(value)
            or not _has_skill_settings(agent)
        ):
            raise RunError("Incomplete skill snapshot", code="invalid_state")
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


def _has_skill_settings(agent: Agent) -> bool:
    return (
        agent.skills is not None
        or bool(agent.disabled_skills)
        or agent.bundled_skills is not None
        or agent.include_skill_instructions is not None
    )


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
    needs_skills = bool(agent.skills)
    if needs_skills or agent.disabled_skills:
        agent = replace(
            agent,
            skills=[] if needs_skills else agent.skills,
            disabled_skills=[_selector(s) for s in agent.disabled_skills],
        )
    # Earlier readers must reject snapshots that need newer bindings. Version
    # 4 carries the provider requirement separately so both policies survive.
    version: Literal[1, 2, 3, 4] = 3 if provider_required else 2 if policies else 1
    if _has_skill_settings(agent):
        version = 4
    settings = SessionSettings(
        version=version,
        tool_policies=policies,
        agent=replace(agent, tools=tools, approval_handler=None, hooks=[]),
        needs_approval_handler=agent.approval_handler is not None,
        needs_hooks=bool(agent.hooks),
        sandbox_id=sandbox_id,
        workspace_directory=directory,
        needs_skills=needs_skills,
        needs_provider=provider_required,
    )
    exclude = {"needs_skills", "needs_provider"} if settings.version < 4 else None
    return cast(dict[str, Any], _settings.dump_python(settings, mode="json", exclude=exclude))


_settings: TypeAdapter[SessionSettings] = TypeAdapter(SessionSettings)
