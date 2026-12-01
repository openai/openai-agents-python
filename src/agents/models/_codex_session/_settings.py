"""Portable settings saved alongside the Codex thread history."""

from dataclasses import dataclass, replace
from os import fspath
from pathlib import Path
from typing import Any, Literal

from pydantic import TypeAdapter

from .._codex_sandbox import Sandbox
from .agent import Agent
from .environment import Environment, LocalEnvironment
from .errors import RunError
from .tool import FunctionTool


@dataclass
class SessionSettings:
    version: Literal[1]
    agent: Agent
    needs_approval_handler: bool
    needs_hooks: bool
    sandbox_id: str | None
    workspace_directory: str | None

    def bind(self, agent: Agent | None) -> Agent:
        effective = agent if agent is not None else self.agent
        required = {t.name for t in self.agent.tools if isinstance(t, FunctionTool)}
        bound = {
            t.name for t in effective.tools if isinstance(t, FunctionTool) and t.handler is not None
        }
        missing = sorted(required - bound)
        if self.needs_approval_handler and effective.approval_handler is None:
            missing.append("approval_handler")
        if self.needs_hooks and not effective.hooks:
            missing.append("hooks")
        if missing:
            raise RunError(
                f"Resume with agent.session() to supply {', '.join(missing)}",
                code="session_bindings_required",
            )
        return effective

    def environment(self) -> Environment:
        if self.sandbox_id is not None:
            raise RunError(
                f"Supply environment= for sandbox {self.sandbox_id!r}",
                code="sandbox_unavailable",
                details={
                    "sandbox_id": self.sandbox_id,
                    "workspace_directory": self.workspace_directory,
                },
            )
        if self.workspace_directory is None:
            return None
        return LocalEnvironment(workspace_directory=self.workspace_directory)

    @staticmethod
    def read(value: Any) -> "SessionSettings":
        return _settings.validate_python(value)


def settings_for(agent: Agent, environment: Environment) -> dict[str, Any]:
    tools = [
        replace(tool, handler=None) if isinstance(tool, FunctionTool) else tool
        for tool in agent.tools
    ]
    sandbox_id = directory = None
    if isinstance(environment, LocalEnvironment):
        directory = str(Path(environment.workspace_directory).resolve())
    elif isinstance(environment, Sandbox):
        sandbox_id = environment.id
        directory = fspath(environment.cwd)
    settings = SessionSettings(
        version=1,
        agent=replace(agent, tools=tools, approval_handler=None, hooks=[]),
        needs_approval_handler=agent.approval_handler is not None,
        needs_hooks=bool(agent.hooks),
        sandbox_id=sandbox_id,
        workspace_directory=directory,
    )
    saved: dict[str, Any] = _settings.dump_python(settings, mode="json")
    return saved


_settings: TypeAdapter[SessionSettings] = TypeAdapter(SessionSettings)
