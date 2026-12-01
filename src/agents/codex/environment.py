"""Where Codex can run commands and read project files."""

from dataclasses import dataclass
from os import PathLike
from typing import TypeAlias

from agents.codex.sandbox import Sandbox


@dataclass(frozen=True, kw_only=True)
class LocalEnvironment:
    """Run commands in a directory on the machine running the harness."""

    workspace_directory: str | PathLike[str] = "."


Environment: TypeAlias = LocalEnvironment | Sandbox | None
_DEFAULT_ENVIRONMENT = LocalEnvironment()


def _resolve_environment(
    environment: Environment,
    workspace: str | PathLike[str] | None,
    sandbox: Sandbox | None,
) -> Environment:
    if (
        sum((environment is not _DEFAULT_ENVIRONMENT, workspace is not None, sandbox is not None))
        > 1
    ):
        raise ValueError("Choose one of environment, workspace or sandbox")
    if workspace is not None:
        return LocalEnvironment(workspace_directory=workspace)
    if sandbox is not None:
        return sandbox
    return environment
