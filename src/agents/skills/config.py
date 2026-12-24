"""Discovery and execution settings for direct and packaged skills."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from fnmatch import fnmatchcase
from typing import Literal

from typing_extensions import TypedDict, Unpack

from ..exceptions import UserError
from .script_runtime import ScriptRuntime

SkillPermission = bool | Sequence[str] | None


class SkillConfigDict(TypedDict, total=False):
    """Dictionary form of SkillConfig. Supplying a new dictionary replaces all settings."""

    catalog: Literal["full", "compact"]
    selected_skills: Sequence[str]
    diagnostics: bool
    allow_resources: SkillPermission
    allow_scripts: SkillPermission
    script_runtime: ScriptRuntime | None


def _selectors(value: Sequence[str], field: str) -> tuple[str, ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise TypeError(f"{field} must be a sequence of skill names.")
    items = tuple(value)
    if any(not isinstance(item, str) or not item for item in items):
        raise TypeError(f"{field} must contain nonempty strings.")
    return items


def _permission(value: SkillPermission, field: str) -> SkillPermission:
    return value if value is None or isinstance(value, bool) else _selectors(value, field)


def _selector_error(
    field: str, index: int, name: str, ambiguous: frozenset[str] | None
) -> UserError:
    # Identify the setting without including the supplied name or catalog in diagnostics.
    location = f"{field}[{index}]"
    if ambiguous is None:
        return UserError(
            f"{location} refers to an unknown skill. Use a local skill name in this plugin."
        )
    if name in ambiguous:
        return UserError(f"{location} is ambiguous. Use a qualified source:name.")
    return UserError(f"{location} refers to an unknown skill. Check the installed source and name.")


def _resolve_permission(
    rule: SkillPermission,
    aliases: dict[str, str],
    field: str,
    ambiguous: frozenset[str] | None = None,
) -> set[str] | None:
    """Return the allowed canonical keys, preserving an unspecified rule."""
    if rule is None:
        return None
    keys = set(aliases.values())
    if isinstance(rule, bool):
        return keys if rule else set()
    matches: set[str] = set()
    for index, selector in enumerate(rule):
        if any(char in selector for char in "*?["):
            matches.update(key for key in keys if fnmatchcase(key, selector))
        elif selector in aliases:
            matches.add(aliases[selector])
        else:
            raise _selector_error(field, index, selector, ambiguous)
    return matches


@dataclass(frozen=True, kw_only=True)
class SkillConfig:
    """Configure one catalog across direct and packaged skills.

    Full lists descriptions. Compact lists names and adds list_skills. Select exact names
    to include procedures in instructions. Permission lists accept unique short names,
    qualified names and case-sensitive shell globs against the entire source:name key.
    Unmatched globs grant nothing. Explicit restrictions at either level always apply.
    Resources default to readable, scripts to disabled. A runtime alone grants no access.
    """

    catalog: Literal["full", "compact"] = "full"
    selected_skills: Sequence[str] = ()
    diagnostics: bool = False
    allow_resources: SkillPermission = None
    allow_scripts: SkillPermission = None
    script_runtime: ScriptRuntime | None = None

    def __post_init__(self) -> None:
        if self.catalog not in ("full", "compact"):
            raise UserError("SkillConfig.catalog must be 'full' or 'compact'.")
        if not isinstance(self.diagnostics, bool):
            raise TypeError("diagnostics must be a boolean.")
        object.__setattr__(
            self, "selected_skills", _selectors(self.selected_skills, "selected_skills")
        )
        for name in ("allow_resources", "allow_scripts"):
            value = getattr(self, name)
            object.__setattr__(self, name, _permission(value, name))
        if self.script_runtime is not None and not isinstance(self.script_runtime, ScriptRuntime):
            raise TypeError("script_runtime must be a ScriptRuntime.")
        if self.allow_scripts and self.script_runtime is None:
            raise UserError("Agent-wide script execution requires a script_runtime.")

    def replace(self, **changes: Unpack[SkillConfigDict]) -> SkillConfig:
        """Return a validated copy retaining all settings omitted from changes."""
        return replace(self, **changes)
