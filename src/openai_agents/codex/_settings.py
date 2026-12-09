"""Portable settings saved alongside the Codex thread history."""

import re
from collections import Counter
from dataclasses import dataclass, field, replace
from os import fspath
from pathlib import Path
from typing import Any, Literal, cast

from pydantic import TypeAdapter

from openai_agents.codex.agent import Agent
from openai_agents.codex.environment import Environment, LocalEnvironment
from openai_agents.codex.errors import RunError
from openai_agents.codex.hooks import _blocking_hook_ids
from openai_agents.codex.provider import CallbackProvider, ChatGPTProvider, ResponsesProvider
from openai_agents.codex.sandbox import Sandbox
from openai_agents.codex.skills import _has_skill_settings, _selector
from openai_agents.codex.tool import FunctionTool

# Versions 9 and 10 wrap checkpoints for interrupted tools.
_SettingsVersion = Literal[1, 2, 3, 4, 5, 6, 7, 8, 11, 12, 13]


@dataclass
class SessionSettings:
    version: _SettingsVersion
    agent: Agent
    needs_approval_handler: bool
    needs_hooks: bool
    sandbox_id: str | None
    workspace_directory: str | None
    needs_skills: bool = False
    needs_provider: bool = False
    tool_policies: dict[str, list[str]] = field(default_factory=dict)
    handoffs: list[str] = field(default_factory=list)
    needs_output_guardrail: bool = False
    needs_input_guardrail: bool = False
    required_subagent_roles: list[str] = field(default_factory=list)
    needs_output_type: bool = False
    required_blocking_hooks: list[str] = field(default_factory=list)

    def bind(self, agent: Agent | None, *, interrupted: bool = False) -> Agent:
        effective = agent if agent is not None else self.agent
        current = {tool.name: tool for tool in effective.tools if isinstance(tool, FunctionTool)}
        retired = set()
        if agent is not None and not interrupted:
            if not isinstance(agent.retired_tools, list):
                raise TypeError("retired_tools must be a list of function names")
            retired = set(agent.retired_tools) - current.keys() - self.tool_policies.keys()
        required = {
            t.name
            for t in self.agent.tools
            if isinstance(t, FunctionTool) and (t.needs_approval or t.name not in retired)
        }
        bound = {
            t.name for t in effective.tools if isinstance(t, FunctionTool) and t.handler is not None
        }
        missing = sorted(required - bound)
        missing.extend(
            f"subagent role {name!r}"
            for name in self.required_subagent_roles
            if agent is None or name not in agent.subagent_roles
        )
        if (self.version == 7 or self.needs_output_type) and (
            effective.output_type is None or effective.output_type is str
        ):
            missing.append("output_type")
        if agent is None and (effective.load_user_instructions or effective.load_config):
            missing.append("current permission to read personal files")
        for name, policies in self.tool_policies.items():
            if name in current:
                present = _policy_fields(current[name], effective.guardian)
                missing.extend(f"{name}.{key}" for key in policies if key not in present)
        if self.needs_approval_handler and effective.approval_handler is None:
            missing.append("approval_handler")
        if self.needs_skills and (agent is None or agent.skills is None):
            missing.append("skills (pass the current selection or skills=[])")
        if self.needs_hooks and not effective.hooks:
            missing.append("hooks")
        elif self.required_blocking_hooks and not Counter(self.required_blocking_hooks) <= Counter(
            _blocking_hook_ids(effective.hooks)
        ):
            missing.append("the original blocking PreToolUse hooks")
        for name in self.handoffs:
            if not any(target.name == name for target in effective.handoffs):
                missing.append(f"handoff to {name}")
        if self.agent.guardian and agent is None:
            missing.append("guardian")
        if missing:
            raise RunError(
                f"Resume with agent.session() to supply {', '.join(missing)}",
                code="session_bindings_required",
            )
        return effective

    def require_model_bindings(
        self,
        provider: ResponsesProvider | CallbackProvider | ChatGPTProvider | None,
        codex_home: str | None,
    ) -> None:
        if (self.version == 3 or self.needs_provider) and provider is None:
            raise RunError(
                "Supply provider= or Agent.provider to resume this session",
                code="session_bindings_required",
            )
        if self.version in (12, 13) and codex_home is None:
            raise RunError(
                "Supply codex_home= to resume this session", code="session_bindings_required"
            )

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
        if (
            isinstance(value, dict)
            and isinstance(value.get("agent"), dict)
            and value["agent"].get("subagent_roles")
        ):
            raise RunError("Stored settings cannot grant subagent roles", code="invalid_state")
        _reject_stored_provider(value)
        version = value.get("version") if isinstance(value, dict) else None
        if version in (11, 13):
            hooks = value.get("required_blocking_hooks")
            if (
                value.get("needs_hooks") is not True
                or not isinstance(hooks, list)
                or not hooks
                or any(
                    not isinstance(key, str) or not re.fullmatch("[0-9a-f]{64}", key)
                    for key in hooks
                )
            ):
                raise RunError("Invalid blocking hook requirements", code="invalid_state")
        elif isinstance(value, dict) and "required_blocking_hooks" in value:
            raise RunError("Invalid blocking hook snapshot version", code="invalid_state")
        if version in (8, 11, 12, 13):
            names = value.get("required_subagent_roles")
            if (
                not isinstance(names, list)
                or (version == 8 and not names)
                or any(type(name) is not str or not name for name in names)
                or type(value.get("needs_output_type")) is not bool
            ):
                raise RunError("Incomplete subagent role snapshot", code="invalid_state")
        elif isinstance(value, dict) and (
            "required_subagent_roles" in value or "needs_output_type" in value
        ):
            raise RunError("Invalid subagent role snapshot version", code="invalid_state")
        settings = _settings.validate_python(value)
        agent = settings.agent
        if agent.skills:
            raise RunError("Stored settings cannot grant skill access", code="invalid_state")
        if settings.version >= 4 and not {
            "needs_provider",
            "needs_skills",
            "tool_policies",
        }.issubset(value):
            raise RunError("Incomplete session snapshot", code="invalid_state")
        if settings.version >= 6 and type(value.get("needs_output_guardrail")) is not bool:
            raise RunError("Incomplete guardrail snapshot", code="invalid_state")
        if settings.version >= 7 and type(value.get("needs_input_guardrail")) is not bool:
            raise RunError("Incomplete guardrail snapshot", code="invalid_state")
        if agent.output_type is not None:
            raise RunError("Stored settings cannot bind an output type", code="invalid_state")
        if settings.version == 4 and not _has_skill_settings(agent):
            raise RunError("Incomplete skill snapshot", code="invalid_state")
        if (
            agent.hooks
            or agent.handoffs
            or agent.approval_handler is not None
            or any(
                isinstance(t, FunctionTool)
                and (
                    t.handler is not None
                    or t.input_transform is not None
                    or t.output_transform is not None
                    or t.input_guardrail is not None
                    or t.output_guardrail is not None
                )
                for t in agent.tools
            )
        ):
            raise RunError(
                "Stored settings cannot include hooks or callbacks", code="invalid_state"
            )
        return settings


def _reject_stored_provider(value: object) -> None:
    agent = value.get("agent") if isinstance(value, dict) else None
    if isinstance(agent, dict) and agent.get("provider") is not None:
        raise RunError("Stored settings cannot grant model providers", code="invalid_state")


def _policy_fields(tool: FunctionTool, guardian: bool) -> list[str]:
    fields = []
    if tool.direct_only:
        fields.append("direct_only")
    if tool._mcp_review(guardian) is not None:
        fields.append("guardian")
    if tool.input_transform is not None:
        fields.append("input_transform")
    if tool.output_transform is not None:
        fields.append("output_transform")
    if tool.input_guardrail is not None:
        fields.append("input_guardrail")
    if tool.output_guardrail is not None:
        fields.append("output_guardrail")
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
    codex_home_required: bool = False,
    input_guarded: bool = False,
    output_guarded: bool = False,
) -> dict[str, Any]:
    policies = {
        tool.name: fields
        for tool in agent.tools
        if isinstance(tool, FunctionTool) and (fields := _policy_fields(tool, agent.guardian))
    }
    tools = [
        replace(
            tool,
            handler=None,
            input_transform=None,
            output_transform=None,
            input_guardrail=None,
            output_guardrail=None,
        )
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
    version: _SettingsVersion = 3 if provider_required else 2 if policies else 1
    if _has_skill_settings(agent):
        version = 4
    if output_guarded:
        # Version 5 also requires a live final-output guardrail.
        version = 5
    if input_guarded:
        # Version 6 requires an input check and records whether output is also protected.
        version = 6
    if agent.output_type is not None and agent.output_type is not str:
        # Older readers cannot enforce a structured default. The caller supplies it again.
        version = 7
    if agent.subagent_roles:
        version = 8
    blocking_hooks = _blocking_hook_ids(agent.hooks)
    if codex_home_required:
        # Version 11 requires blocking hooks. Keep that requirement in 13 when both apply.
        version = 13 if blocking_hooks else 12
    elif blocking_hooks:
        version = 11
    settings = SessionSettings(
        version=version,
        required_blocking_hooks=blocking_hooks,
        needs_output_guardrail=output_guarded,
        needs_input_guardrail=input_guarded,
        required_subagent_roles=sorted(agent.subagent_roles),
        needs_output_type=agent.output_type is not None and agent.output_type is not str,
        tool_policies=policies,
        agent=replace(
            agent,
            tools=tools,
            approval_handler=None,
            hooks=[],
            handoffs=[],
            output_type=None,
            subagent_roles={},
            provider=None,
        ),
        handoffs=[target.name for target in agent.handoffs if target.name],
        needs_approval_handler=agent.approval_handler is not None,
        needs_hooks=bool(agent.hooks),
        sandbox_id=sandbox_id,
        workspace_directory=directory,
        needs_skills=needs_skills,
        needs_provider=provider_required,
    )
    exclude = {"needs_skills", "needs_provider"} if settings.version < 4 else set()
    if not blocking_hooks:
        exclude.add("required_blocking_hooks")
    if settings.version < 8:
        exclude.update({"required_subagent_roles", "needs_output_type"})
    if settings.version < 6:
        exclude.add("needs_output_guardrail")
    if settings.version < 7:
        exclude.add("needs_input_guardrail")
    result = cast(
        dict[str, Any], _settings.dump_python(settings, mode="json", by_alias=True, exclude=exclude)
    )
    result["agent"].pop("provider", None)
    result["agent"].pop("retired_tools", None)
    return result


_settings: TypeAdapter[SessionSettings] = TypeAdapter(SessionSettings)
