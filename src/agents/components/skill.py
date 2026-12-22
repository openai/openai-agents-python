"""Public skill snapshots and explicit import factories."""

from __future__ import annotations

import hashlib
import os
import re
import stat
from dataclasses import KW_ONLY, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from openai import AsyncOpenAI

    from .sources import GitSource, SkillStore

from .._skill_metadata import _parse_frontmatter
from ..exceptions import UserError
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
    _binding: str | None = field(default=None, repr=False)
    _expected: str | None = field(default=None, repr=False)

    @property
    def sha256(self) -> str | None:
        """Return the document digest, or its optional expected value for deferred reads."""
        return (
            self._expected if self._binding else hashlib.sha256(self.markdown.encode()).hexdigest()
        )

    def __post_init__(self) -> None:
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
    def from_directory(cls, directory: str | Path, *, source: str = "standalone") -> Skill:
        """Read SKILL.md once from an application-selected, trusted directory."""
        return cls.from_file(Path(directory) / "SKILL.md", source=source)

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
        return cls.from_markdown(markdown, source=source)

    @classmethod
    def from_zip(
        cls,
        data: bytes,
        *,
        source: str = "standalone",
        subpath: str | None = None,
        expected_sha256: str | None = None,
        revision: str | None = None,
    ) -> Skill:
        """Load only SKILL.md. The optional digest covers the original ZIP bytes."""
        files = read_zip(data, marker="SKILL.md", subpath=subpath, expected_sha256=expected_sha256)
        try:
            markdown = files["SKILL.md"].decode()
        except UnicodeDecodeError:
            markdown = ""
        return cls.from_markdown(markdown, source=source, revision=revision)

    @classmethod
    async def from_git(
        cls, git: GitSource, *, ref: str, subpath: str = "", source: str = "standalone"
    ) -> Skill:
        """Resolve a ref once and import one pinned skill."""
        sha, data = await git.archive(ref, subpath=subpath)
        return cls.from_zip(data, source=source, revision=sha)

    @classmethod
    async def from_openai(
        cls,
        client: AsyncOpenAI,
        skill_id: str,
        *,
        version: str = "default",
        source: str = "standalone",
        store: SkillStore | None = None,
    ) -> Skill:
        """Import the default version unless specified. A store defers the pinned ZIP download."""
        from .internal.openai_source import import_skill

        return await import_skill(client, skill_id, version=version, source=source, store=store)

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
