"""Read an application-selected, trusted Agent Plugins package without executing it."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import KW_ONLY, dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING

from .._config_coercion import coerce_dataclass_config
from .._package_sources.archive import read_zip
from ..exceptions import UserError
from ..skills import _resources as skill_resources
from ..skills.config import SkillPermission, _permission, _resolve_permission
from ..skills.skill import Skill
from . import _manifest as plugin_manifest
from ._mcp import bind_servers

if TYPE_CHECKING:
    from ..mcp import MCPServerStreamableHttp
    from ..skills.script_runtime import ScriptRuntime
    from ..skills.sources import GitSource

__all__ = ["Plugin"]


@dataclass(frozen=True, kw_only=True)
class _PackagePolicy:
    allow_resources: SkillPermission
    allow_scripts: SkillPermission
    script_runtime: ScriptRuntime | None
    directory: bool = False

    def __post_init__(self) -> None:
        for field_name in ("allow_resources", "allow_scripts"):
            object.__setattr__(self, field_name, _permission(getattr(self, field_name), field_name))
        if self.script_runtime is not None:
            from ..skills.script_runtime import ScriptRuntime

            if not isinstance(self.script_runtime, ScriptRuntime):
                raise TypeError("script_runtime must be a ScriptRuntime.")
            if not self.allow_scripts:
                raise UserError("script_runtime requires a script grant.")

    @property
    def include_files(self) -> bool:
        return self.allow_resources is None or bool(self.allow_resources or self.allow_scripts)

    def apply(self, skills: tuple[Skill, ...]) -> tuple[Skill, ...]:
        names = {s.name: s.name for s in skills}
        resources = _resolve_permission(self.allow_resources, names, "allow_resources")
        scripts = _resolve_permission(self.allow_scripts, names, "allow_scripts")
        result = []
        for skill in skills:
            allowed = None if scripts is None else skill.name in scripts
            policy = skill_resources.SkillPolicy(
                allow_resources=None if resources is None else skill.name in resources,
                allow_scripts=allowed,
                script_runtime=self.script_runtime if allowed else None,
                local="plugin" if self.directory and self.allow_scripts is True else None,
            )
            result.append(
                replace(skill, _files=skill._files if policy.include_files else (), _policy=policy)
            )
        return tuple(result)


@dataclass(frozen=True)
class Plugin:
    """A snapshot of trusted skills and application-owned, connected MCP clients.

    Factory permission lists match exact local names and case-sensitive shell globs within
    this package only. Script lists never enable the local execution shortcut.
    Inspect 'skipped' before use if any entry is required. The application owns all
    connection setup, credentials, approvals and cleanup.
    """

    name: str
    _: KW_ONLY
    skills: tuple[Skill, ...] = ()
    servers: tuple[MCPServerStreamableHttp, ...] = field(default=(), repr=False)
    skipped: tuple[str, ...] = ()

    revision: str | None = field(default=None, repr=False)

    # Keep the manifest identity when an application filters a package with dataclasses.replace().
    _declared_name: str | None = field(default=None, repr=False, compare=False)

    @property
    def declared_name(self) -> str:
        """Manifest identity before installation under an alias."""
        return self._declared_name or self.name

    @property
    def sha256(self) -> str:
        """Digest the effective skill catalog independently of archive compression and clients."""
        return self._digest(self.skills)

    @staticmethod
    def _digest(skills: tuple[Skill, ...]) -> str:
        rows = sorted((s.name, s.description, s.sha256) for s in skills)
        return hashlib.sha256(json.dumps(rows).encode()).hexdigest()

    def __post_init__(self) -> None:
        if not plugin_manifest.valid_name(self.name):
            raise UserError("Invalid plugin name.")
        if self.revision is not None and (
            not isinstance(self.revision, str) or not self.revision.strip()
        ):
            raise UserError("A plugin revision must be a nonempty string.")
        skills = []
        for item in self.skills:
            skill = coerce_dataclass_config(item, Skill, parameter_name="plugin.skills[]")
            if skill.source != self.name:
                skill = replace(
                    skill,
                    source=self.name,
                    _origin=skill_resources.fingerprint(skill.source, skill._origin),
                )
            skills.append(skill)
        object.__setattr__(self, "skills", tuple(skills))
        object.__setattr__(self, "servers", tuple(self.servers))
        object.__setattr__(self, "skipped", tuple(self.skipped))

    @classmethod
    async def from_git(
        cls,
        git: GitSource,
        *,
        ref: str,
        subpath: str | None = None,
        servers: Mapping[str, MCPServerStreamableHttp] | None = None,
        alias: str | None = None,
        allow_resources: SkillPermission = None,
        allow_scripts: SkillPermission = None,
        script_runtime: ScriptRuntime | None = None,
    ) -> Plugin:
        """Import the selected package at a concrete Git commit."""
        policy = _PackagePolicy(
            allow_resources=allow_resources,
            allow_scripts=allow_scripts,
            script_runtime=script_runtime,
        )
        if subpath is None:
            subpath = ""
        sha, data = await git.archive(ref, subpath=subpath, resources=policy.include_files)
        return cls.from_zip(
            data,
            servers=servers,
            alias=alias,
            revision=sha,
            allow_resources=policy.allow_resources,
            allow_scripts=policy.allow_scripts,
            script_runtime=script_runtime,
            origin=git._identity(subpath),
        )

    @classmethod
    def from_zip(
        cls,
        data: str | Path | bytes,
        *,
        subpath: str | None = None,
        expected_sha256: str | None = None,
        servers: Mapping[str, MCPServerStreamableHttp] | None = None,
        alias: str | None = None,
        allow_resources: SkillPermission = None,
        allow_scripts: SkillPermission = None,
        script_runtime: ScriptRuntime | None = None,
        revision: str | None = None,
        origin: str = "",
    ) -> Plugin:
        """Load a plugin from a local ZIP file path or ZIP bytes.

        The optional SHA-256 digest covers the entire archive (up to 16 MiB).
        """
        policy = _PackagePolicy(
            allow_resources=allow_resources,
            allow_scripts=allow_scripts,
            script_runtime=script_runtime,
        )
        if subpath == "":
            subpath = None
        files = read_zip(
            data, marker="plugin.json", subpath=subpath, expected_sha256=expected_sha256
        )
        skipped: list[str] = []
        declared = plugin_manifest.manifest_name(files["plugin.json"], skipped=skipped)
        supplier = skill_resources.fingerprint("plugin", declared, origin, subpath)
        name = alias if alias is not None else declared
        entries = {key.partition("/")[0] for key in files}
        skills = plugin_manifest.load_archive_skills(
            files,
            name=name,
            revision=revision,
            skipped=skipped,
            resources=policy.include_files,
            origin=supplier,
        )
        bound = (
            bind_servers(files.get("mcp.json", b""), servers=servers or {}, skipped=skipped)
            if "mcp.json" in entries
            else ()
        )
        if "hooks.json" in entries:
            skipped.append("Executable hooks are unsupported.")
        return cls(
            name,
            _declared_name=declared,
            skills=policy.apply(skills),
            servers=bound,
            skipped=tuple(skipped),
            revision=revision,
        )

    @classmethod
    def from_directory(
        cls,
        directory: str | Path,
        *,
        servers: Mapping[str, MCPServerStreamableHttp] | None = None,
        alias: str | None = None,
        allow_resources: SkillPermission = None,
        allow_scripts: SkillPermission = None,
        script_runtime: ScriptRuntime | None = None,
    ) -> Plugin:
        """Inspect a trusted, stable local directory without connecting or running commands.

        allow_scripts=True grants a regular Agent permission to execute all supported scripts
        in this plugin's accepted skills on the host. Review all packages before opting in.

        Use an alias to distinguish packages with the same name. Symlink entries are
        unsupported. Only plain HTTPS Streamable HTTP declarations can bind by exact URL.
        """
        policy = _PackagePolicy(
            allow_resources=allow_resources,
            allow_scripts=allow_scripts,
            script_runtime=script_runtime,
            directory=True,
        )
        root = Path(directory).resolve()
        skipped: list[str] = []
        declared = plugin_manifest.manifest_name(root / "plugin.json", skipped=skipped)
        name = alias if alias is not None else declared
        skills = plugin_manifest.load_directory_skills(
            root / "skills", source=declared, skipped=skipped, resources=policy.include_files
        )
        bound = bind_servers(root / "mcp.json", servers=servers or {}, skipped=skipped)
        # TODO: Support hooks only after defining permissions and lifecycle for every hook phase.
        hooks = root / "hooks.json"
        if hooks.is_symlink() or hooks.exists():
            skipped.append("Executable hooks are unsupported.")
        return cls(
            name,
            _declared_name=declared,
            skills=policy.apply(skills),
            servers=bound,
            skipped=tuple(skipped),
        )
