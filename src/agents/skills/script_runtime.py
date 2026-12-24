"""Execution settings for explicitly authorized skill scripts."""

from __future__ import annotations

import shlex
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, TypeVar

from ..exceptions import UserError
from . import _resources as skill_resources
from .skill import Skill

if TYPE_CHECKING:
    from ..sandbox.session import BaseSandboxClient

__all__ = ["ScriptRuntime"]

_Options = TypeVar("_Options")


@dataclass(frozen=True, kw_only=True)
class ScriptRuntime:
    """Execution environment and policy for skills with script execution enabled.

    Set the default on SkillConfig or pass script_runtime to an individual skill
    factory. A skill override takes precedence. Change runtime_id when the destination
    or policy changes. Custom runners receive the skill, relative path, untrusted args
    and a catalog access check. Recheck before committing effects after suspension.
    """

    runner: Callable[[Skill, str, list[str], Callable[[], None]], Awaitable[str]] = field(
        repr=False
    )
    runtime_id: str
    extensions: Sequence[str]
    allowed_scripts: Sequence[str] | None = None
    needs_approval: bool = False

    def __post_init__(self) -> None:
        from .._package_sources.archive import path_parts

        if not callable(self.runner):
            raise TypeError("Supply an async script runner.")
        if not isinstance(self.runtime_id, str) or not self.runtime_id.strip():
            raise UserError("Specify a stable runtime_id for the execution environment.")
        if not isinstance(self.needs_approval, bool):
            raise TypeError("ScriptRuntime.needs_approval must be a boolean.")
        extensions = _strings(self.extensions)
        if not extensions or any(not ext.startswith(".") for ext in extensions):
            raise UserError("Specify supported extensions such as '.js'.")
        object.__setattr__(self, "extensions", extensions)
        if self.allowed_scripts is not None:
            allowed = _strings(self.allowed_scripts)
            for path in allowed:
                if not path.startswith("scripts/") or not path.endswith(extensions):
                    raise UserError("Choose supported scripts/ files.")
                path_parts(path)
            object.__setattr__(self, "allowed_scripts", allowed)

    def paths(self, skill: Skill) -> tuple[str, ...]:
        """List matching entry points without granting permission to run them."""
        return tuple(
            path
            for path, _ in skill._files
            if path.startswith("scripts/")
            and path.endswith(tuple(self.extensions))
            and (self.allowed_scripts is None or path in self.allowed_scripts)
        )

    def script_id(self, skill: Skill) -> str:
        """Identify a snapshot and its execution policy for approvals."""
        return skill_resources.fingerprint(
            skill._pin,
            self.paths(skill),
            self.allowed_scripts is not None,
            self.runtime_id,
            self.needs_approval,
        )[:32]

    @classmethod
    def sandbox(
        cls,
        *,
        client: BaseSandboxClient[_Options],
        options: _Options,
        command: str | Sequence[str],
        extensions: Sequence[str],
        runtime_id: str,
        allowed_scripts: Sequence[str] | None = None,
        needs_approval: bool = False,
    ) -> ScriptRuntime:
        """Run a trusted package in a fresh session on the supplied sandbox backend.

        The client and options determine isolation, credentials, and network access.
        Choose a stable runtime_id and change it when that configuration changes.
        Pass an argument sequence or a string with POSIX quoting. The SDK splits
        strings once with shlex.split and runs the command with shell=False.
        The relative script path and untrusted arguments are appended as separate arguments.
        """
        from ._scripts import sandbox_runner

        if isinstance(command, str):
            try:
                command = shlex.split(command)
            except ValueError as exc:
                raise UserError("Invalid quoting in sandbox command.") from exc
        argv = _strings(command)
        if not argv or not argv[0].strip():
            raise UserError("Specify a sandbox command.")
        if not isinstance(runtime_id, str) or not runtime_id.strip():
            raise UserError("Specify a stable runtime_id for the execution environment.")
        return cls(
            runner=sandbox_runner(client, options=options, command=argv),
            runtime_id=skill_resources.fingerprint(runtime_id, client.backend_id, argv),
            extensions=extensions,
            allowed_scripts=allowed_scripts,
            needs_approval=needs_approval,
        )


def _strings(values: Sequence[str]) -> tuple[str, ...]:
    if not isinstance(values, Sequence) or isinstance(values, (str, bytes)):
        raise TypeError("Expected a sequence of strings.")
    items = tuple(values)
    if not all(isinstance(item, str) for item in items):
        raise TypeError("Expected a sequence of strings.")
    return items
