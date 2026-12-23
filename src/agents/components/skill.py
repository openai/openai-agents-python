"""Public skill snapshots and explicit import factories."""

from __future__ import annotations

import hashlib
import os
import re
import stat
from dataclasses import KW_ONLY, dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from openai import AsyncOpenAI

    from ..experimental.components import ScriptRuntime
    from .sources import GitSource, SkillStore

from .._skill_metadata import _parse_frontmatter
from ..exceptions import UserError
from .internal import skill_resources as resources_api
from .internal.archive import read_zip

__all__ = ["Skill"]


@dataclass(frozen=True)
class Skill:
    """A snapshot or pinned index entry. Deferred entries keep markdown empty until read.

    The reader returns a deferred document without mutating the index entry.
    The source label disambiguates duplicate names.
    """

    name: str
    _: KW_ONLY
    description: str
    markdown: str = field(repr=False)
    source: str = "standalone"

    revision: str | None = field(default=None, repr=False)
    manual_only: bool = False
    """Exclude this skill from discovery until the application selects it explicitly."""
    _origin: str = field(default="", repr=False, compare=False)
    _files: resources_api.Files = field(default=(), repr=False)
    _binding: str | None = field(default=None, repr=False)
    _expected: str | None = field(default=None, repr=False)
    # Only the trusted directory factory can grant local execution, never a config mapping.
    _policy: resources_api.SkillPolicy = field(
        default_factory=resources_api.SkillPolicy, repr=False
    )

    @property
    def sha256(self) -> str | None:
        """Return the document digest, or its optional expected value for deferred reads."""
        return (
            self._expected if self._binding else hashlib.sha256(self.markdown.encode()).hexdigest()
        )

    @property
    def _pin(self) -> str:
        return resources_api.fingerprint(
            self.source,
            self.name,
            self.description,
            self.revision,
            self.sha256,
            self._binding,
            self._origin,
            self.manual_only,
            [(p, hashlib.sha256(b).hexdigest()) for p, b in self._files],
        )

    def resource_bytes(self, path: str) -> bytes:
        """Return a snapshotted file, including binary templates, to the application."""
        if self._binding:
            from .internal.skill_loading import check_access

            check_access(self)
        return dict(self._files)[path]

    def __post_init__(self) -> None:
        if not isinstance(self._policy, resources_api.SkillPolicy):
            raise TypeError("Use a skill factory to configure permissions.")
        for key in ("name", "source"):
            value = getattr(self, key)
            if not isinstance(value, str) or not re.fullmatch(r"[\w.-]+", value):
                raise UserError(f"Skill {key} must be a single identifier without ':' or spaces.")
        if self.revision is not None and (
            not isinstance(self.revision, str) or not self.revision.strip()
        ):
            raise UserError("A skill revision must be a nonempty string.")
        if self._binding is not None and (
            not self.revision or not self._binding or self.markdown != ""
        ):
            raise UserError("Invalid deferred skill.")
        for value in (self.description,) if self._binding else (self.description, self.markdown):
            if not isinstance(value, str) or not value.strip():
                raise UserError("Skills require a nonempty description and Markdown document.")

    @classmethod
    def from_directory(
        cls,
        directory: str | Path,
        *,
        source: str = "standalone",
        allow_resources: bool | None = None,
        allow_scripts: bool | None = None,
        script_runtime: ScriptRuntime | None = None,
    ) -> Skill:
        """Read a trusted directory without starting any scripts.

        allow_scripts=True includes resources. A skill-specific script_runtime overrides the agent
        default. Without either runtime a regular Agent runs Python and JavaScript on this host.
        Only opt in after reviewing the package. This does not provide isolation.
        """
        policy = resources_api.SkillPolicy(
            allow_resources=allow_resources,
            allow_scripts=allow_scripts,
            script_runtime=script_runtime,
            local="skill" if allow_scripts is True else None,
        )
        skill = cls.from_file(Path(directory) / "SKILL.md", source=source)
        files = resources_api.local_files(Path(directory)) if policy.include_files else ()
        return replace(skill, _files=files, _policy=policy)

    @classmethod
    def from_directories(
        cls,
        directory: str | Path,
        *,
        source: str = "standalone",
        allow_resources: bool | None = None,
        allow_scripts: bool | None = None,
        script_runtime: ScriptRuntime | None = None,
    ) -> tuple[Skill, ...]:
        """Load visible direct child directories containing SKILL.md, in path order.

        Skip symlink directories and non-skill entries. Invalid documents raise.
        allow_scripts=True trusts every discovered package for execution on the host.
        """
        resources_api.SkillPolicy(
            allow_resources=allow_resources,
            allow_scripts=allow_scripts,
            script_runtime=script_runtime,
            local="skill" if allow_scripts is True else None,
        )
        root = Path(directory).resolve(strict=True)
        return tuple(
            cls.from_directory(
                entry,
                source=source,
                allow_resources=allow_resources,
                allow_scripts=allow_scripts,
                script_runtime=script_runtime,
            )
            for entry in sorted(root.iterdir())
            if not entry.name.startswith(".")
            and not entry.is_symlink()
            and entry.is_dir()
            and entry.resolve() == entry
            and (entry / "SKILL.md").is_file()
        )

    @classmethod
    def from_file(cls, path: str | Path, *, source: str = "standalone") -> Skill:
        """Snapshot one application-selected UTF-8 Markdown file."""
        path = Path(path)
        if not stat.S_ISREG(path.lstat().st_mode):
            raise UserError("SKILL.md must be a regular file, not a symbolic link.")

        # Refuse a replacement link at open time on platforms with O_NOFOLLOW.
        def open_file(filename: str, flags: int) -> int:
            return os.open(filename, flags | getattr(os, "O_NOFOLLOW", 0))

        with open(path, encoding="utf-8", newline="", opener=open_file) as stream:
            markdown = stream.read()
        return replace(
            cls.from_markdown(markdown, source=source),
            _origin=resources_api.fingerprint("file", str(path.resolve())),
        )

    @classmethod
    def from_zip(
        cls,
        data: bytes,
        *,
        source: str = "standalone",
        subpath: str | None = None,
        expected_sha256: str | None = None,
        revision: str | None = None,
        allow_resources: bool | None = None,
        allow_scripts: bool | None = None,
        script_runtime: ScriptRuntime | None = None,
        origin: str = "",
    ) -> Skill:
        """Load SKILL.md and optional resources. The digest covers the original ZIP bytes."""
        policy = resources_api.SkillPolicy(
            allow_resources=allow_resources,
            allow_scripts=allow_scripts,
            script_runtime=script_runtime,
        )
        files = read_zip(data, marker="SKILL.md", subpath=subpath, expected_sha256=expected_sha256)
        try:
            markdown = files["SKILL.md"].decode()
        except UnicodeDecodeError:
            markdown = ""
        return replace(
            cls.from_markdown(markdown, source=source, revision=revision),
            _policy=policy,
            _origin=resources_api.fingerprint("zip", origin, subpath),
            _files=resources_api.snapshot(files) if policy.include_files else (),
        )

    @classmethod
    async def from_git(
        cls,
        git: GitSource,
        *,
        ref: str,
        subpath: str = "",
        source: str = "standalone",
        allow_resources: bool | None = None,
        allow_scripts: bool | None = None,
        script_runtime: ScriptRuntime | None = None,
    ) -> Skill:
        """Resolve a ref once and import one pinned skill."""
        policy = resources_api.SkillPolicy(
            allow_resources=allow_resources,
            allow_scripts=allow_scripts,
            script_runtime=script_runtime,
        )
        sha, data = await git.archive(ref, subpath=subpath, resources=policy.include_files)
        return cls.from_zip(
            data,
            source=source,
            revision=sha,
            allow_resources=allow_resources,
            allow_scripts=allow_scripts,
            script_runtime=script_runtime,
            origin=git._identity(subpath),
        )

    @classmethod
    async def from_openai(
        cls,
        client: AsyncOpenAI,
        skill_id: str,
        *,
        version: str = "default",
        source: str = "standalone",
        store: SkillStore | None = None,
        allow_resources: bool | None = None,
        allow_scripts: bool | None = None,
        script_runtime: ScriptRuntime | None = None,
    ) -> Skill:
        """Import the default version unless specified. A store defers the pinned ZIP download."""
        from .internal.openai_source import import_skill

        policy = resources_api.SkillPolicy(
            allow_resources=allow_resources,
            allow_scripts=allow_scripts,
            script_runtime=script_runtime,
        )
        skill = await import_skill(
            client,
            skill_id,
            version=version,
            source=source,
            store=store,
            resources=policy.include_files
            if store is None
            else bool(allow_resources or allow_scripts),
        )
        return replace(skill, _policy=policy)

    @classmethod
    def from_markdown(
        cls, markdown: str, *, source: str = "standalone", revision: str | None = None
    ) -> Skill:
        """Parse front matter without reading any files."""
        metadata = _parse_frontmatter(markdown)
        return cls(
            name=metadata.get("name", ""),
            description=metadata.get("description", ""),
            markdown=markdown,
            source=source,
            revision=revision,
        )
