"""Portable settings saved alongside the Codex thread history."""

from dataclasses import dataclass, field, fields, replace
from os import fspath
from pathlib import Path
from typing import Any, Literal, cast

from pydantic import TypeAdapter, ValidationError

from openai_agents.codex.agent import Agent
from openai_agents.codex.environment import Environment, LocalEnvironment
from openai_agents.codex.errors import RunError
from openai_agents.codex.limits import RunLimits
from openai_agents.codex.sandbox import Sandbox
from openai_agents.codex.tool import FunctionTool


def _check_legacy_limits(version: object, limits: object) -> None:
    if version in (1, 2, 3) and limits is not None:
        raise RunError("Legacy settings cannot include compaction limits", code="invalid_state")


@dataclass
class SessionSettings:
    version: Literal[1, 2, 3, 4]
    agent: Agent
    needs_approval_handler: bool
    needs_hooks: bool
    sandbox_id: str | None
    workspace_directory: str | None
    tool_policies: dict[str, list[str]] = field(default_factory=dict)
    needs_provider: bool = False
    needs_compaction_decision: bool = False

    def bind(self, agent: Agent | None) -> Agent:
        effective = agent if agent is not None else self.agent
        if self.agent.limits is not None and effective.limits is None:
            effective = replace(effective, limits=self.agent.limits)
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
        if self.needs_hooks and not effective.hooks:
            missing.append("hooks")
        if self.needs_compaction_decision and effective.should_trigger_compaction is None:
            missing.append("should_trigger_compaction")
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
        version = value.get("version") if isinstance(value, dict) else None
        stored_agent = value.get("agent") if isinstance(value, dict) else None
        limits = stored_agent.get("limits") if isinstance(stored_agent, dict) else None
        _check_legacy_limits(version, limits)
        compaction = version == 4
        if compaction:
            # Validate the writer's shape before defaults or extra-field filtering
            # can erase a foreign policy or a required live binding.
            if (
                not isinstance(limits, dict)
                or set(limits) != {item.name for item in fields(RunLimits)}
                or type(limits.get("auto_compact")) is not bool
                or any(
                    type(value.get(key)) is not bool
                    for key in ("needs_provider", "needs_compaction_decision")
                )
            ):
                raise RunError("Invalid compaction settings", code="invalid_state")
        try:
            settings = _settings.validate_python(value)
        except ValidationError as error:
            if compaction:
                raise RunError("Invalid compaction settings", code="invalid_state") from error
            raise
        agent = settings.agent
        if (
            agent.hooks
            or agent.approval_handler is not None
            or agent.should_trigger_compaction is not None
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
    if agent.should_trigger_compaction is not None and agent.limits is None:
        agent = replace(agent, limits=RunLimits())
    settings = SessionSettings(
        # Earlier readers must reject snapshots that require newer live bindings.
        version=4 if agent.limits is not None else 3 if provider_required else 2 if policies else 1,
        needs_provider=provider_required,
        needs_compaction_decision=agent.should_trigger_compaction is not None,
        tool_policies=policies,
        agent=replace(
            agent, tools=tools, approval_handler=None, hooks=[], should_trigger_compaction=None
        ),
        needs_approval_handler=agent.approval_handler is not None,
        needs_hooks=bool(agent.hooks),
        sandbox_id=sandbox_id,
        workspace_directory=directory,
    )
    result = cast(dict[str, Any], _settings.dump_python(settings, mode="json"))
    if settings.version != 4:
        result.pop("needs_provider")
        result.pop("needs_compaction_decision")
    return result


_settings: TypeAdapter[SessionSettings] = TypeAdapter(SessionSettings)
