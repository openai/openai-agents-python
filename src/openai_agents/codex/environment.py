"""Where Codex can run commands and read project files."""

from dataclasses import dataclass
from os import PathLike
from types import EllipsisType
from typing import TypeAlias

from openai_agents.codex.sandbox import Sandbox


@dataclass(frozen=True, kw_only=True)
class LocalEnvironment:
    """Run commands in a directory on the machine running the harness."""

    workspace_directory: str | PathLike[str] = "."


Environment: TypeAlias = LocalEnvironment | Sandbox | None


def _resolve_environment(
    environment: Environment | EllipsisType,
    workspace: str | PathLike[str] | None,
    sandbox: Sandbox | None,
) -> Environment | EllipsisType:
    if sum((environment is not ..., workspace is not None, sandbox is not None)) > 1:
        raise ValueError("Choose one of environment, workspace or sandbox")
    if workspace is not None:
        return LocalEnvironment(workspace_directory=workspace)
    if sandbox is not None:
        return sandbox
    return environment
