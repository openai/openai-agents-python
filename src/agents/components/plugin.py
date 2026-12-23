"""Read an application-selected, trusted Agent Plugins package without executing it."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import KW_ONLY, dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING

from .._config_coercion import coerce_dataclass_config
from ..exceptions import UserError
from .internal import plugin_manifest, skill_resources
from .internal.archive import read_zip
from .internal.plugin_mcp import bind_servers
from .skill import Skill

if TYPE_CHECKING:
    from ..mcp import MCPServerStreamableHttp
    from .script_runtime import ScriptRuntime
    from .sources import GitSource

__all__ = ["Plugin"]


@dataclass(frozen=True)
class Plugin:
    """A snapshot of trusted skills and application-owned, connected MCP clients.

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
    def sha256(self) -> str:
        """Digest the effective skill catalog independently of archive compression and clients."""
        return self._digest(self.skills)

    @staticmethod
    def _digest(skills: tuple[Skill, ...]) -> str:
        rows = sorted((s.name, s.description, s.sha256 or "", s._binding or "") for s in skills)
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
        subpath: str = "",
        servers: Mapping[str, MCPServerStreamableHttp] | None = None,
        alias: str | None = None,
        allow_resources: bool | None = None,
        allow_scripts: bool | None = None,
        script_runtime: ScriptRuntime | None = None,
    ) -> Plugin:
        """Import the selected package at a concrete Git commit."""
        policy = skill_resources.SkillPolicy(
            allow_resources=allow_resources,
            allow_scripts=allow_scripts,
            script_runtime=script_runtime,
        )
        sha, data = await git.archive(ref, subpath=subpath, resources=policy.include_files)
        return cls.from_zip(
            data,
            servers=servers,
            alias=alias,
            revision=sha,
            allow_resources=allow_resources,
            allow_scripts=allow_scripts,
            script_runtime=script_runtime,
            origin=git._identity(subpath),
        )

    @classmethod
    def from_zip(
        cls,
        data: bytes,
        *,
        subpath: str | None = None,
        expected_sha256: str | None = None,
        servers: Mapping[str, MCPServerStreamableHttp] | None = None,
        alias: str | None = None,
        allow_resources: bool | None = None,
        allow_scripts: bool | None = None,
        script_runtime: ScriptRuntime | None = None,
        revision: str | None = None,
        origin: str = "",
    ) -> Plugin:
        """Inspect an in-memory bundle. The optional digest covers the original ZIP bytes."""
        policy = skill_resources.SkillPolicy(
            allow_resources=allow_resources,
            allow_scripts=allow_scripts,
            script_runtime=script_runtime,
        )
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
            skills=tuple(replace(s, _policy=policy) for s in skills),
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
        allow_resources: bool | None = None,
        allow_scripts: bool | None = None,
        script_runtime: ScriptRuntime | None = None,
    ) -> Plugin:
        """Inspect a trusted, stable local directory without connecting or running commands.

        allow_scripts=True grants a regular Agent permission to execute all supported scripts
        in this plugin's accepted skills on the host. Review all packages before opting in.

        Use an alias to distinguish packages with the same name. Symlink entries are
        unsupported. Only plain HTTPS Streamable HTTP declarations can bind by exact URL.
        """
        policy = skill_resources.SkillPolicy(
            allow_resources=allow_resources,
            allow_scripts=allow_scripts,
            script_runtime=script_runtime,
            local="plugin" if allow_scripts is True else None,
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
            skills=tuple(replace(s, _policy=policy) for s in skills),
            servers=bound,
            skipped=tuple(skipped),
        )
