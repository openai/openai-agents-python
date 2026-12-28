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

    from .script_runtime import ScriptRuntime
    from .sources import GitSource

from .._package_sources.archive import read_zip
from .._skill_metadata import _parse_frontmatter
from ..exceptions import UserError
from . import _resources as resources_api

__all__ = ["Skill"]


def _decode_document(data: bytes) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        # The decoding exception retains the original bytes.
        pass
    raise UserError("SKILL.md must be a valid UTF-8 document.")


@dataclass(frozen=True)
class Skill:
    """An eager snapshot. The source label disambiguates duplicate names."""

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
    # Only the trusted directory factory can grant local execution, never a config mapping.
    _policy: resources_api.SkillPolicy = field(
        default_factory=resources_api.SkillPolicy, repr=False
    )

    @property
    def sha256(self) -> str:
        """Return the digest of the Markdown document."""
        return hashlib.sha256(self.markdown.encode()).hexdigest()

    @property
    def _pin(self) -> str:
        return resources_api.fingerprint(
            self.source,
            self.name,
            self.description,
            self.revision,
            self.sha256,
            self._origin,
            self.manual_only,
            [(p, hashlib.sha256(b).hexdigest()) for p, b in self._files],
        )

    def resource_bytes(self, path: str) -> bytes:
        """Return a snapshotted file, including binary templates, to the application."""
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
        for value in (self.description, self.markdown):
            if not isinstance(value, str) or not value.strip():
                raise UserError("Skills require a nonempty description and Markdown document.")

    @classmethod
    def from_directory(
        cls,
        directory: str | Path,
        *,
        source: str = "standalone",
        manual_only: bool = False,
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
        skill = cls.from_file(Path(directory) / "SKILL.md", source=source, manual_only=manual_only)
        files = resources_api.local_files(Path(directory)) if policy.include_files else ()
        return replace(skill, _files=files, _policy=policy)

    @classmethod
    def from_directories(
        cls,
        directory: str | Path,
        *,
        source: str = "standalone",
        manual_only: bool = False,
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
                manual_only=manual_only,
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
    def from_file(
        cls, path: str | Path, *, source: str = "standalone", manual_only: bool = False
    ) -> Skill:
        """Snapshot one application-selected UTF-8 Markdown file."""
        path = Path(path)
        if not stat.S_ISREG(path.lstat().st_mode):
            raise UserError("SKILL.md must be a regular file, not a symbolic link.")

        # Refuse a replacement link at open time on platforms with O_NOFOLLOW.
        def open_file(filename: str, flags: int) -> int:
            return os.open(filename, flags | getattr(os, "O_NOFOLLOW", 0))

        with open(path, "rb", opener=open_file) as stream:
            markdown = _decode_document(stream.read())
        return replace(
            cls.from_markdown(markdown, source=source, manual_only=manual_only),
            _origin=resources_api.fingerprint("file", str(path.resolve())),
        )

    @classmethod
    def from_zip(
        cls,
        data: str | Path | bytes,
        *,
        source: str = "standalone",
        manual_only: bool = False,
        subpath: str | None = None,
        expected_sha256: str | None = None,
        revision: str | None = None,
        allow_resources: bool | None = None,
        allow_scripts: bool | None = None,
        script_runtime: ScriptRuntime | None = None,
        origin: str = "",
    ) -> Skill:
        """Load a skill from a local ZIP file path or ZIP bytes.

        The optional SHA-256 digest covers the entire archive (up to 16 MiB).
        """
        policy = resources_api.SkillPolicy(
            allow_resources=allow_resources,
            allow_scripts=allow_scripts,
            script_runtime=script_runtime,
        )
        if subpath == "":
            subpath = None
        files = read_zip(data, marker="SKILL.md", subpath=subpath, expected_sha256=expected_sha256)
        markdown = _decode_document(files["SKILL.md"])
        return replace(
            cls.from_markdown(markdown, source=source, revision=revision, manual_only=manual_only),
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
        subpath: str | None = None,
        source: str = "standalone",
        manual_only: bool = False,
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
        if subpath is None:
            subpath = ""
        sha, data = await git.archive(ref, subpath=subpath, resources=policy.include_files)
        return cls.from_zip(
            data,
            source=source,
            revision=sha,
            manual_only=manual_only,
            allow_resources=allow_resources,
            allow_scripts=allow_scripts,
            script_runtime=script_runtime,
            origin=git._identity(subpath),
        )

    @classmethod
    async def from_openai(
        cls,
        skill_id: str,
        *,
        client: AsyncOpenAI | None = None,
        version: str = "default",
        source: str = "standalone",
        manual_only: bool = False,
        allow_resources: bool | None = None,
        allow_scripts: bool | None = None,
        script_runtime: ScriptRuntime | None = None,
    ) -> Skill:
        """Import the default skill version unless another version is specified.

        Use the supplied client or the SDK default client. If neither is set,
        the SDK creates a client for this import and closes it afterwards.
        """
        from ._openai_source import import_skill, skill_client

        policy = resources_api.SkillPolicy(
            allow_resources=allow_resources,
            allow_scripts=allow_scripts,
            script_runtime=script_runtime,
        )
        async with skill_client(client) as resolved:
            skill = await import_skill(
                resolved,
                skill_id,
                version=version,
                source=source,
                resources=policy.include_files,
            )
        return replace(skill, _policy=policy, manual_only=manual_only)

    @classmethod
    def from_markdown(
        cls,
        markdown: str,
        *,
        source: str = "standalone",
        revision: str | None = None,
        manual_only: bool = False,
    ) -> Skill:
        """Parse front matter without reading any files."""
        # Preserve the original document and its digest, including leading blank lines.
        metadata = _parse_frontmatter(re.sub(r"\A(?:[ \t]*\r?\n)+", "", markdown))
        if not metadata:
            raise UserError(
                "Expected SKILL.md front matter with name and description between --- lines."
            )
        for field_name in ("name", "description"):
            if not metadata.get(field_name, "").strip():
                raise UserError(f"SKILL.md front matter is missing a nonempty {field_name}.")
        return cls(
            name=metadata["name"],
            description=metadata["description"],
            manual_only=manual_only,
            markdown=markdown,
            source=source,
            revision=revision,
        )
