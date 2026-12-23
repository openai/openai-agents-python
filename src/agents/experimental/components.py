"""Experimental agent components. Their configuration and imports may change."""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import KW_ONLY, dataclass, field
from typing import TYPE_CHECKING, Literal, TypeVar

from ..components import Plugin, Skill
from ..components.internal import contributions, skill_resources
from ..components.internal.skill_binding import SkillBinding, bind_skills
from ..exceptions import UserError

if TYPE_CHECKING:
    from ..sandbox.session import BaseSandboxClient

_Options = TypeVar("_Options")

# TODO: On graduation, promote components= and the public imports while keeping the same resolver.
# Decide how callers migrate both experimental paths and whether mixed declarations are legal.
__all__ = ["Skills", "ScriptRuntime", "ToolAudit", "ToolEvent"]


@dataclass(frozen=True)
class ToolEvent:
    """A FunctionTool event. The end phase does not imply business success."""

    phase: Literal["start", "end"]
    _: KW_ONLY
    agent_name: str
    tool_name: str
    call_id: str


@dataclass(frozen=True)
class ToolAudit(contributions.AgentComponent):
    """Observe only FunctionTool invocations dispatched by the Runner for this agent.

    The synchronous callback receives metadata on a best-effort basis.
    """

    emit: Callable[[ToolEvent], None]

    def configure(self) -> contributions.Contributions:
        if (
            not callable(self.emit)
            or inspect.iscoroutinefunction(self.emit)
            or inspect.iscoroutinefunction(type(self.emit).__call__)
        ):
            raise TypeError("ToolAudit.emit must be a synchronous callback.")
        return contributions.Contributions(observers=(self.emit,))


@dataclass(frozen=True, kw_only=True)
class ScriptRuntime:
    """Execution environment and policy for skills with script execution enabled.

    Set the default on Skills or pass script_runtime to an individual skill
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
        from ..components.internal.archive import path_parts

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
        command: Sequence[str],
        extensions: Sequence[str],
        runtime_id: str,
        allowed_scripts: Sequence[str] | None = None,
        needs_approval: bool = False,
    ) -> ScriptRuntime:
        """Run a trusted package in a fresh session on the supplied sandbox backend.

        The client and options determine isolation, credentials, and network access.
        Choose a stable runtime_id and change it when that configuration changes.
        The command receives the relative script path followed by untrusted arguments.
        """
        from ..components.internal.skill_scripts import sandbox_runner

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


@dataclass(frozen=True)
class Skills(contributions.AgentComponent):
    """Configure discovery, file access and script execution for this agent.

    Individual skill and plugin settings override these defaults. Supplying only
    script_runtime selects an environment for explicitly enabled packages.
    Agent-wide execution requires a runtime and never implicitly selects the host.
    """

    catalog: Literal["full", "compact"] = "full"
    _: KW_ONLY
    selected_skills: Sequence[str] = ()
    """Trusted choices to include in this agent's instructions. Clone for a single run."""
    diagnostics: bool = False
    """Trace component_resolution and skill_read for agents with skills."""
    allow_resources: bool = True
    allow_scripts: bool = False
    script_runtime: ScriptRuntime | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.allow_resources, bool) or not isinstance(self.allow_scripts, bool):
            raise TypeError("Skill permissions must be boolean.")
        if self.script_runtime is not None and not isinstance(self.script_runtime, ScriptRuntime):
            raise TypeError("script_runtime must be a ScriptRuntime.")
        if self.allow_scripts and self.script_runtime is None:
            raise UserError("Agent-wide allow_scripts=True requires a script_runtime.")
        if isinstance(self.selected_skills, (str, bytes)):
            raise TypeError("selected_skills must be a sequence of skill IDs.")
        object.__setattr__(self, "selected_skills", tuple(self.selected_skills))

    def configure(self) -> contributions.Contributions:
        if self.catalog not in ("full", "compact"):
            raise UserError("Skills.catalog must be 'full' or 'compact'.")
        return contributions.Contributions(loader=self)

    def bind(
        self,
        skills: Sequence[Skill],
        *,
        plugins: Sequence[Plugin] = (),
        allow_runtime: bool = True,
        allow_local: bool = False,
    ) -> SkillBinding:
        return bind_skills(
            skills,
            settings=self,
            plugins=plugins,
            allow_runtime=allow_runtime,
            allow_local=allow_local,
        )
