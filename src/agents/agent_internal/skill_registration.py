"""Retain the route and revision that authorized each skill."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..skills.skill import Skill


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
        if self.origin is None:
            return pin
        from ..skills._resources import fingerprint

        # The same document can be installed directly or under a separately approved package.
        return fingerprint(pin, self.origin.name, self.origin.alias, self.origin.revision)
