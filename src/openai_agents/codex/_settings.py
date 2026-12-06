"""Portable settings saved alongside the Codex thread history."""

from dataclasses import dataclass, field, replace
from os import fspath
from pathlib import Path
from typing import Any, Literal, cast

from pydantic import TypeAdapter

from openai_agents.codex.agent import Agent
from openai_agents.codex.environment import Environment, LocalEnvironment
from openai_agents.codex.errors import RunError
from openai_agents.codex.extensions.controls import _is_required_input_check
from openai_agents.codex.messages import InputCheck
from openai_agents.codex.sandbox import Sandbox
from openai_agents.codex.tool import FunctionTool

_V4_REQUIREMENTS = (
    "needs_input_check",
    "needs_run_input_check",
    "needs_provider",
    "needs_tool_policies",
)


def _policy_version(value: Any) -> int | None:
    if not isinstance(value, dict):
        return None
    version = value.get("version")
    # Older writers never emitted these fields, even with false values. Check
    # their presence before a legacy reader can skip live policy binding.
    if type(version) is not int or (version != 4 and any(key in value for key in _V4_REQUIREMENTS)):
        raise RunError("Invalid policy snapshot", code="invalid_state")
    return version


@dataclass
class SessionSettings:
    version: Literal[1, 2, 3, 4]
    agent: Agent
    needs_approval_handler: bool
    needs_hooks: bool
    sandbox_id: str | None
    workspace_directory: str | None
    tool_policies: dict[str, list[str]] = field(default_factory=dict)

    needs_input_check: bool = False
    needs_run_input_check: bool = False
    needs_provider: bool = False
    needs_tool_policies: bool = False

    def bind(self, agent: Agent | None, *, input_check: InputCheck | None = None) -> Agent:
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
        if self.needs_hooks and not effective.hooks:
            missing.append("hooks")
        if self.agent.guardian and agent is None:
            missing.append("guardian")
        if self.needs_input_check and not _is_required_input_check(effective.input_check):
            missing.append("input_check on the agent")
        if self.needs_run_input_check and not _is_required_input_check(input_check):
            missing.append("input_check on the run or session")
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
        if _policy_version(value) == 4:
            policies = value.get("tool_policies")
            if (
                any(type(value.get(key)) is not bool for key in _V4_REQUIREMENTS)
                or not (value["needs_input_check"] or value["needs_run_input_check"])
                or type(policies) is not dict
                or bool(policies) != value["needs_tool_policies"]
            ):
                raise RunError("Invalid policy requirements", code="invalid_state")
            for name, fields in policies.items():
                if (
                    type(name) is not str
                    or type(fields) is not list
                    or not fields
                    or any(
                        type(key) is not str
                        or key
                        not in (
                            "input_transform",
                            "output_transform",
                            "policy_timeout",
                            "needs_approval",
                        )
                        for key in fields
                    )
                    or len(set(fields)) != len(fields)
                    or not set(fields) - {"needs_approval"}
                ):
                    raise RunError("Invalid tool policy requirements", code="invalid_state")
        settings = _settings.validate_python(value)
        agent = settings.agent
        if settings.version == 4:
            tools = {tool.name: tool for tool in agent.tools if isinstance(tool, FunctionTool)}
            for name, fields in settings.tool_policies.items():
                tool = tools.get(name)
                if (
                    tool is None
                    or ("policy_timeout" in fields) != (tool.policy_timeout is not None)
                    or ("needs_approval" in fields) != tool.needs_approval
                ):
                    raise RunError("Inconsistent tool policy requirements", code="invalid_state")
            if any(
                tool.policy_timeout is not None and name not in settings.tool_policies
                for name, tool in tools.items()
            ):
                raise RunError("Missing tool policy requirements", code="invalid_state")
        if (
            agent.hooks
            or agent.approval_handler is not None
            or agent.input_check is not None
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
    agent: Agent,
    environment: Environment,
    *,
    provider_required: bool = False,
    input_check_required: bool = False,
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
    needs_input_check = _is_required_input_check(agent.input_check)
    settings = SessionSettings(
        # Earlier readers must reject snapshots that require newer live bindings.
        version=4
        if needs_input_check or input_check_required
        else 3
        if provider_required
        else 2
        if policies
        else 1,
        needs_input_check=needs_input_check,
        needs_run_input_check=input_check_required,
        needs_provider=provider_required,
        needs_tool_policies=bool(policies),
        tool_policies=policies,
        agent=replace(agent, tools=tools, approval_handler=None, hooks=[], input_check=None),
        needs_approval_handler=agent.approval_handler is not None,
        needs_hooks=bool(agent.hooks),
        sandbox_id=sandbox_id,
        workspace_directory=directory,
    )
    result = cast(dict[str, Any], _settings.dump_python(settings, mode="json"))
    result["agent"].pop("input_check", None)
    if settings.version != 4:
        for key in _V4_REQUIREMENTS:
            result.pop(key)
    return result


_settings: TypeAdapter[SessionSettings] = TypeAdapter(SessionSettings)
