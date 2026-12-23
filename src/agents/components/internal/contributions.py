"""Internal contracts for resolving component contributions."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from ...mcp import MCPServerStreamableHttp
    from ..skill import Skill
    from ..tool_audit import ToolEvent
    from .plugins import Plugins
    from .skill_binding import SkillBinding


@dataclass(frozen=True, kw_only=True)
class PluginOrigin:
    """Keep the manifest identity distinct from the catalog namespace."""

    name: str
    alias: str
    revision: str | None = field(repr=False)


@dataclass(frozen=True, kw_only=True)
class SkillRegistration:
    skill: Skill
    origin: PluginOrigin | None = None

    @property
    def allows_local(self) -> bool:
        # A directory grant only applies through the import route that received it.
        return self.skill._policy.local == ("plugin" if self.origin is not None else "skill")

    def selection_pin(self, pin: str) -> str:
        # A manually assembled package can have a revision independent of its skill.
        if (
            self.origin is not None
            and self.origin.revision
            and self.origin.revision != self.skill.revision
        ):
            from .skill_resources import fingerprint

            return fingerprint(pin, self.origin.revision)
        return pin


@dataclass(frozen=True, kw_only=True)
class MCPBinding:
    origin: PluginOrigin
    client: MCPServerStreamableHttp = field(repr=False)


@dataclass(frozen=True, kw_only=True)
class PluginOutputs:
    skills: tuple[SkillRegistration, ...] = ()
    bindings: tuple[MCPBinding, ...] = ()
    revisions: tuple[tuple[str, str, str], ...] = field(default=(), repr=False)
    count: int = 0


class Loader(Protocol):
    def bind(
        self, registrations: Sequence[SkillRegistration], *, allow_runtime: bool, allow_local: bool
    ) -> SkillBinding: ...


@dataclass(frozen=True, kw_only=True)
class Contributions:
    plugins: Plugins | None = None
    loader: Loader | None = None
    observers: tuple[Callable[[ToolEvent], None], ...] = ()


# TODO: Stabilize the author contract after testing independent implementations and run-wide scope.
class AgentComponent:
    """An internal registration. Only trusted application code can provide behavior."""

    def configure(self) -> Contributions:
        raise NotImplementedError
