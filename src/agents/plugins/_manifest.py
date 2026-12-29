"""Validate plugin metadata and discover local or archived skill entries."""

from __future__ import annotations

import json
import re
import stat
from dataclasses import replace
from pathlib import Path
from typing import Any

from ..exceptions import UserError
from ..skills import _resources as skill_resources
from ..skills.skill import Skill

SCHEMA = "https://agent-plugins.org/schemas/1.1.0/"
_METADATA = {
    "version",
    "displayName",
    "description",
    "homepage",
    "repository",
    "license",
    "privacyPolicyUrl",
    "termsOfServiceUrl",
}
_INVALID = (ValueError, OSError, RuntimeError, UserError)


def _invalid_constant(value: str) -> None:
    raise ValueError("Invalid JSON number.")


def read_object(path: Path | bytes) -> dict[str, Any] | None:
    try:
        if isinstance(path, bytes) or stat.S_ISREG(path.lstat().st_mode):
            obj = json.loads(
                path.decode("utf-8-sig")
                if isinstance(path, bytes)
                else path.read_text(encoding="utf-8-sig"),
                parse_constant=_invalid_constant,
            )
            if isinstance(obj, dict):
                return obj
    except _INVALID:
        # Callers use None to reject an invalid plugin.json or skip an invalid mcp.json.
        pass
    return None


def _extensions_valid(value: object) -> bool:
    return isinstance(value, dict) and all(
        re.fullmatch(r"[^.\s]+(?:\.[^.\s]+)+", key) and isinstance(item, dict)
        for key, item in value.items()
    )


def valid_name(name: object) -> bool:
    return (
        isinstance(name, str)
        and 1 <= len(name) <= 64
        and re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", name) is not None
        and ".." not in name
        and "--" not in name
    )


def manifest_name(path: Path | bytes, *, skipped: list[str]) -> str:
    data = read_object(path)
    if not data or data.get("$schema") != SCHEMA + "plugin.schema.json":
        raise UserError("Expected a readable Agent Plugins 1.1.0 plugin.json.")
    author = data.get("author", {})
    keywords = data.get("keywords", [])
    if not (
        valid_name(data.get("name"))
        and all(isinstance(data[key], str) for key in _METADATA.intersection(data))
        and isinstance(author, dict)
        and author.keys() <= {"name", "email", "url"}
        and all(isinstance(value, str) for value in author.values())
        and isinstance(keywords, list)
        and all(isinstance(k, str) for k in keywords)
        and _extensions_valid(data.get("extensions", {}))
    ):
        raise UserError("Invalid Agent Plugins manifest metadata in plugin.json.")
    known = _METADATA | {"$schema", "name", "author", "keywords", "extensions"}
    for key in sorted(data.keys() - known):
        skipped.append(f"Unknown plugin.json field: {key}")
    if data.get("extensions"):
        skipped.append("Plugin extensions are unsupported.")
    return str(data["name"])


def _validate_entry(skill: Skill, directory: str) -> None:
    name = skill.name
    if (
        name != directory
        or len(name) > 64
        or name != name.lower()
        or name.startswith("-")
        or name.endswith("-")
        or "--" in name
        or not name.replace("-", "").isalnum()
        or len(skill.description) > 1024
    ):
        raise ValueError


def load_directory_skills(
    path: Path, *, source: str, skipped: list[str], resources: bool
) -> tuple[Skill, ...]:
    try:
        if not stat.S_ISDIR(path.lstat().st_mode) or path.resolve() != path:
            raise ValueError
        entries = sorted(path.iterdir())
    except FileNotFoundError:
        return ()
    except _INVALID:
        skipped.append("Invalid skills directory.")
        return ()
    skills = []
    for entry in entries:
        try:
            if not stat.S_ISDIR(entry.lstat().st_mode) or entry.resolve() != entry:
                raise ValueError
            skill = Skill.from_directory(
                entry, source=source, allow_resources=None if resources else False
            )
            _validate_entry(skill, entry.name)
            skills.append(skill)
        except _INVALID:
            skipped.append(f"Invalid skill: {entry.name}")
    return tuple(skills)


def load_archive_skills(
    files: dict[str, bytes],
    *,
    name: str,
    revision: str | None,
    skipped: list[str],
    resources: bool,
    origin: str,
) -> tuple[Skill, ...]:
    if "skills" in files:
        skipped.append("Invalid skills directory.")
    skills = []
    for directory in sorted(
        {key.split("/")[1] for key in files if key.startswith("skills/") and key != "skills/"}
    ):
        try:
            body = files.get(f"skills/{directory}/SKILL.md", b"")
            skill = Skill.from_markdown(body.decode(), source=name, revision=revision)
            _validate_entry(skill, directory)
            attachments = (
                skill_resources.snapshot(files, prefix=f"skills/{directory}/") if resources else ()
            )
            skills.append(replace(skill, _files=attachments, _origin=origin))
        except _INVALID:
            skipped.append(f"Invalid skill: {directory}")
    return tuple(skills)
