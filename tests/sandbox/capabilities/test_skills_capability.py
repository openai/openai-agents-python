from __future__ import annotations

import asyncio
import io
import os
import subprocess
import sys
import uuid
from pathlib import Path, PurePath, PureWindowsPath
from typing import cast

import pytest

from agents.run_internal.run_cancellation import _run_with_cancellation
from agents.sandbox import Manifest, SandboxPathGrant
from agents.sandbox.capabilities import (
    LazySkillSource,
    LocalDirLazySkillSource,
    Skill,
    SkillMetadata,
    Skills,
)
from agents.sandbox.entries import Dir, File, LocalDir
from agents.sandbox.errors import (
    SkillsConfigError,
    WorkspaceArchiveReadError,
    WorkspaceArchiveWriteError,
    WorkspaceReadNotFoundError,
)
from agents.sandbox.files import EntryKind, FileEntry
from agents.sandbox.session import (
    CallbackSink,
    Instrumentation,
    SandboxSessionEvent,
    SandboxSessionFinishEvent,
)
from agents.sandbox.session.base_sandbox_session import BaseSandboxSession
from agents.sandbox.session.sandbox_session import SandboxSession
from agents.sandbox.snapshot import NoopSnapshot
from agents.sandbox.types import ExecResult, FileMode, Group, Permissions, User
from agents.sandbox.workspace_paths import (
    SandboxWorkspaceScope,
    coerce_posix_path,
    sandbox_path_str,
)
from agents.testing import scripted_sandbox_session
from agents.tool import FunctionTool
from agents.tool_context import ToolContext
from agents.tracing import trace
from tests.testing_processor import fetch_ordered_spans
from tests.utils.factories import TestSessionState


def _children_keys(entry: Dir) -> set[str]:
    return {coerce_posix_path(key).as_posix() for key in entry.children}


def _source_granted_manifest(root: str | Path = "/workspace", *, source: Path) -> Manifest:
    return Manifest(root=str(root), extra_path_grants=(SandboxPathGrant(path=str(source)),))


def _user_name(user: object) -> str | None:
    if user is None:
        return None
    if isinstance(user, User):
        return user.name
    if isinstance(user, str):
        return user
    return str(user)


class _StaticResultLazySkillSource(LazySkillSource):
    result: dict[str, str]
    metadata_path: PurePath | None = None

    def list_skill_metadata(
        self,
        *,
        skills_path: str,
        source_grants: tuple[SandboxPathGrant, ...] = (),
    ) -> list[SkillMetadata]:
        _ = (skills_path, source_grants)
        if self.metadata_path is None:
            return []
        return [
            SkillMetadata(
                name="dynamic-skill",
                description="dynamic description",
                path=self.metadata_path,
            )
        ]

    async def load_skill(
        self,
        *,
        skill_name: str,
        session: BaseSandboxSession,
        skills_path: str,
        user: str | User | None = None,
    ) -> dict[str, str]:
        _ = (skill_name, session, skills_path, user)
        return dict(self.result)


class _SkillsSession(BaseSandboxSession):
    def __init__(self, manifest: Manifest) -> None:
        self.state = TestSessionState(
            manifest=manifest,
            snapshot=NoopSnapshot(id=str(uuid.uuid4())),
        )
        self.read_users: list[str | None] = []
        self.write_users: list[str | None] = []
        self.mkdir_users: list[str | None] = []

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def shutdown(self) -> None:
        return None

    async def running(self) -> bool:
        return True

    async def read(self, path: Path, *, user: object = None) -> io.BytesIO:
        self.read_users.append(_user_name(user))
        normalized = self.normalize_path(path)
        return io.BytesIO(normalized.read_bytes())

    async def write(self, path: Path, data: io.IOBase, *, user: object = None) -> None:
        self.write_users.append(_user_name(user))
        normalized = self.normalize_path(path)
        normalized.parent.mkdir(parents=True, exist_ok=True)
        payload = data.read()
        if isinstance(payload, str):
            normalized.write_text(payload, encoding="utf-8")
        else:
            normalized.write_bytes(bytes(payload))

    async def _exec_internal(
        self,
        *command: str | Path,
        timeout: float | None = None,
    ) -> ExecResult:
        _ = (command, timeout)
        return ExecResult(stdout=b"", stderr=b"", exit_code=0)

    async def persist_workspace(self) -> io.IOBase:
        return io.BytesIO()

    async def hydrate_workspace(self, data: io.IOBase) -> None:
        _ = data

    async def mkdir(
        self,
        path: Path | str,
        *,
        parents: bool = False,
        user: object = None,
    ) -> None:
        self.mkdir_users.append(_user_name(user))
        normalized = self.normalize_path(path)
        normalized.mkdir(parents=parents, exist_ok=True)

    async def ls(
        self,
        path: Path | str,
        *,
        user: object = None,
    ) -> list[FileEntry]:
        _ = user
        normalized = self.normalize_path(path)
        if not normalized.exists():
            raise FileNotFoundError(normalized)
        entries: list[FileEntry] = []
        for child in sorted(normalized.iterdir(), key=lambda entry: entry.name):
            stat_result = child.stat()
            entries.append(
                FileEntry(
                    path=str(child),
                    permissions=Permissions.from_mode(stat_result.st_mode),
                    owner="owner",
                    group="group",
                    size=stat_result.st_size,
                    kind=EntryKind.DIRECTORY if child.is_dir() else EntryKind.FILE,
                )
            )
        return entries


class _WorkspaceNotFoundSkillsSession(_SkillsSession):
    async def read(self, path: Path, *, user: object = None) -> io.BytesIO:
        try:
            return await super().read(path, user=user)
        except FileNotFoundError as exc:
            raise WorkspaceReadNotFoundError(path=path, cause=exc) from exc


class _ExecRecordingSkillsSession(_SkillsSession):
    def __init__(self, manifest: Manifest) -> None:
        super().__init__(manifest)
        self.commands: list[tuple[str, ...]] = []

    async def _exec_internal(
        self,
        *command: str | Path,
        timeout: float | None = None,
    ) -> ExecResult:
        self.commands.append(tuple(str(part) for part in command))
        return await super()._exec_internal(*command, timeout=timeout)


class _ArchiveReadErrorSkillsSession(_SkillsSession):
    async def read(self, path: Path, *, user: object = None) -> io.BytesIO:
        self.read_users.append(_user_name(user))
        raise WorkspaceArchiveReadError(
            path=path,
            cause=PermissionError("simulated permission failure"),
        )


class TestSkillValidation:
    def test_rejects_directory_content_artifact(self) -> None:
        with pytest.raises(SkillsConfigError):
            Skill(name="my-skill", description="desc", content=Dir())

    def test_rejects_duplicate_script_paths_after_normalization(self) -> None:
        with pytest.raises(SkillsConfigError):
            Skill(
                name="my-skill",
                description="desc",
                content="literal",
                scripts={
                    "run.sh": File(content=b"echo one"),
                    Path("run.sh"): File(content=b"echo two"),
                },
            )


class TestSkillsValidation:
    def test_requires_at_least_one_source(self) -> None:
        with pytest.raises(SkillsConfigError):
            Skills()

    def test_rejects_non_directory_from_artifact(self) -> None:
        with pytest.raises(SkillsConfigError):
            Skills(from_=File(content=b"not-a-dir"))

    def test_rejects_duplicate_skill_names(self) -> None:
        with pytest.raises(SkillsConfigError):
            Skills(
                skills=[
                    Skill(name="dup", description="first", content="a"),
                    Skill(name="dup", description="second", content="b"),
                ]
            )

    def test_rejects_combining_literal_and_from_sources(self) -> None:
        with pytest.raises(SkillsConfigError):
            Skills(
                from_=Dir(
                    children={"my-skill": Dir(children={"SKILL.md": File(content=b"imported")})}
                ),
                skills=[Skill(name="my-skill", description="desc", content="literal")],
            )

    def test_rejects_combining_literal_and_lazy_sources(self) -> None:
        with pytest.raises(SkillsConfigError):
            Skills(
                skills=[Skill(name="my-skill", description="desc", content="literal")],
                lazy_from=LocalDirLazySkillSource(source=LocalDir(src=Path("skills"))),
            )

    def test_rejects_absolute_skills_path(self) -> None:
        with pytest.raises(SkillsConfigError):
            Skills(
                skills=[Skill(name="my-skill", description="desc", content="literal")],
                skills_path="/skills",
            )

    def test_rejects_windows_drive_absolute_skills_path(self) -> None:
        with pytest.raises(SkillsConfigError) as exc_info:
            Skills(
                skills=[Skill(name="my-skill", description="desc", content="literal")],
                skills_path="C:\\skills",
            )

        assert exc_info.value.context == {
            "field": "skills_path",
            "path": "C:/skills",
            "reason": "absolute",
        }

    def test_rejects_escape_root_skills_path(self) -> None:
        with pytest.raises(SkillsConfigError):
            Skills(
                skills=[Skill(name="my-skill", description="desc", content="literal")],
                skills_path="../skills",
            )


class TestSkillsManifest:
    def test_literals_materialize_full_skill_structure(self) -> None:
        capability = Skills(
            skills=[
                Skill(
                    name="my-skill",
                    description="desc",
                    content="Use this skill.",
                    scripts={"run.sh": File(content=b"echo run")},
                    references={"docs/readme.md": File(content=b"ref")},
                    assets={"images/icon.txt": File(content=b"asset")},
                )
            ]
        )

        processed = capability.process_manifest(Manifest(root="/workspace"))
        skill_entry = processed.entries[Path(".agents/my-skill")]
        assert isinstance(skill_entry, Dir)
        assert _children_keys(skill_entry) == {"SKILL.md", "assets", "references", "scripts"}

        scripts = skill_entry.children["scripts"]
        assert isinstance(scripts, Dir)
        assert _children_keys(scripts) == {"run.sh"}

        references = skill_entry.children["references"]
        assert isinstance(references, Dir)
        assert _children_keys(references) == {"docs/readme.md"}

        assets = skill_entry.children["assets"]
        assert isinstance(assets, Dir)
        assert _children_keys(assets) == {"images/icon.txt"}

    def test_from_source_is_mapped_to_skills_root(self) -> None:
        source = Dir(children={"imported": Dir(children={"SKILL.md": File(content=b"imported")})})
        capability = Skills(from_=source)

        processed = capability.process_manifest(Manifest(root="/workspace"))
        assert processed.entries[Path(".agents")] is source

    def test_local_dir_from_source_stays_eager_by_default(self, tmp_path: Path) -> None:
        src_root = tmp_path / "skills"
        skill_dir = src_root / "dynamic-skill"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text("# Skill\n", encoding="utf-8")

        capability = Skills(from_=LocalDir(src=src_root))

        processed = capability.process_manifest(Manifest(root="/workspace"))
        assert processed.entries[Path(".agents")].type == "local_dir"

    def test_lazy_local_dir_source_skips_manifest_materialization(self, tmp_path: Path) -> None:
        src_root = tmp_path / "skills"
        skill_dir = src_root / "dynamic-skill"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text("# Skill\n", encoding="utf-8")

        capability = Skills(
            lazy_from=LocalDirLazySkillSource(source=LocalDir(src=src_root)),
        )

        processed = capability.process_manifest(Manifest(root="/workspace"))
        assert processed.entries == {}

    def test_lazy_local_dir_rejects_overlapping_manifest_entries(self, tmp_path: Path) -> None:
        src_root = tmp_path / "skills"
        skill_dir = src_root / "dynamic-skill"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text("# Skill\n", encoding="utf-8")

        capability = Skills(
            lazy_from=LocalDirLazySkillSource(source=LocalDir(src=src_root)),
        )
        manifest = Manifest(
            root="/workspace",
            entries={Path(".agents"): Dir()},
        )

        with pytest.raises(SkillsConfigError) as exc_info:
            capability.process_manifest(manifest)

        assert exc_info.value.message == "skills lazy_from path overlaps existing manifest entries"
        assert exc_info.value.context == {
            "path": ".agents",
            "source": "lazy_from",
            "overlaps": [".agents"],
        }

    def test_literal_skills_allow_existing_manifest_entry_when_content_matches(self) -> None:
        capability = Skills(
            skills=[
                Skill(
                    name="my-skill",
                    description="desc",
                    content="Use this skill.",
                    scripts={"run.sh": File(content=b"echo run")},
                )
            ]
        )
        rendered_skill = capability.skills[0].as_dir_entry()
        manifest = Manifest(
            root="/workspace",
            entries={".agents/my-skill": rendered_skill},
        )

        processed = capability.process_manifest(manifest)

        assert processed is manifest
        assert processed.entries[".agents/my-skill"] == rendered_skill

    def test_process_manifest_rejects_exact_path_collision(self) -> None:
        capability = Skills(skills=[Skill(name="my-skill", description="desc", content="literal")])
        manifest = Manifest(root="/workspace", entries={Path(".agents/my-skill"): Dir()})

        with pytest.raises(SkillsConfigError):
            capability.process_manifest(manifest)

    def test_custom_skills_path_is_used_for_manifest_entries(self) -> None:
        capability = Skills(
            skills=[Skill(name="my-skill", description="desc", content="literal")],
            skills_path=".sandbox/skills",
        )

        processed = capability.process_manifest(Manifest(root="/workspace"))

        assert processed.entries[Path(".sandbox/skills/my-skill")] == (
            capability.skills[0].as_dir_entry()
        )


class TestSkillsInstructions:
    @pytest.mark.asyncio
    async def test_instructions_include_root_and_literal_index(self) -> None:
        capability = Skills(
            skills=[
                Skill(name="z-skill", description="z description", content="z"),
                Skill(name="a-skill", description="a description", content="a"),
            ]
        )

        instructions = await capability.instructions(Manifest(root="/workspace"))
        assert instructions is not None
        assert instructions.startswith("## Skills\n")
        assert "### Available skills" in instructions
        assert "### How to use skills" in instructions
        assert "- a-skill: a description (file: .agents/a-skill)" in instructions
        assert "- z-skill: z description (file: .agents/z-skill)" in instructions
        assert "### Run-scoped skill paths" not in instructions
        assert instructions.index(
            "- a-skill: a description (file: .agents/a-skill)"
        ) < instructions.index("- z-skill: z description (file: .agents/z-skill)")

    @pytest.mark.asyncio
    async def test_instructions_use_custom_skills_path(self) -> None:
        capability = Skills(
            skills=[Skill(name="my-skill", description="desc", content="literal")],
            skills_path=".sandbox/skills",
        )

        instructions = await capability.instructions(Manifest(root="/workspace"))

        assert instructions is not None
        assert "- my-skill: desc (file: .sandbox/skills/my-skill)" in instructions

    @pytest.mark.asyncio
    async def test_instructions_render_session_owned_paths_as_absolute_with_run_cwd(self) -> None:
        capability = Skills(
            skills=[Skill(name="my-skill", description="desc", content="literal")],
        )
        capability.bind_workspace_scope(SandboxWorkspaceScope.from_cwd("tasks/task-a"))

        instructions = await capability.instructions(Manifest(root="/workspace"))

        assert instructions is not None
        assert "- my-skill: desc (file: /workspace/.agents/my-skill)" in instructions
        assert "Treat each listed path as the skill root" in instructions
        assert "write task inputs, outputs, caches, and temporary files" in instructions

    @pytest.mark.asyncio
    async def test_instructions_return_none_when_metadata_is_empty(self) -> None:
        capability = Skills(from_=Dir())

        instructions = await capability.instructions(Manifest(root="/workspace"))
        assert instructions is None

    @pytest.mark.asyncio
    async def test_lazy_local_dir_metadata_requires_extra_path_grant(self, tmp_path: Path) -> None:
        src_root = tmp_path / "skills"
        skill_dir = src_root / "dynamic-skill"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            "---\nname: hidden-skill\ndescription: outside base\n---\n# Skill\n",
            encoding="utf-8",
        )
        capability = Skills(lazy_from=LocalDirLazySkillSource(source=LocalDir(src=src_root)))

        instructions = await capability.instructions(Manifest(root="/workspace"))

        assert instructions is None

    @pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig"])
    @pytest.mark.asyncio
    async def test_instructions_resolve_from_runtime_frontmatter(
        self, tmp_path: Path, encoding: str
    ) -> None:
        workspace_root = tmp_path / "workspace"
        workspace_root.mkdir()
        capability = Skills(
            from_=Dir(
                children={
                    "dynamic-skill": Dir(
                        children={
                            "SKILL.md": File(
                                content=(
                                    "---\n"
                                    "name: discovered-skill\n"
                                    "description: loaded from runtime frontmatter\n"
                                    "---\n\n"
                                    "# Skill\n"
                                ).encode(encoding)
                            )
                        }
                    )
                }
            )
        )
        manifest = capability.process_manifest(Manifest(root=str(workspace_root)))
        session = _SkillsSession(manifest)
        await session.apply_manifest()
        capability.bind(session)
        capability.bind_workspace_scope(SandboxWorkspaceScope.from_cwd("tasks/task-a"))

        instructions = await capability.instructions(session.state.manifest)

        assert instructions is not None
        assert (
            "- discovered-skill: loaded from runtime frontmatter "
            f"(file: {workspace_root.as_posix()}/.agents/dynamic-skill)"
        ) in instructions

    @pytest.mark.asyncio
    async def test_instructions_omit_unmaterialized_from_skills_when_manifest_predeclares_dir(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        workspace_root = tmp_path / "workspace"
        workspace_root.mkdir()
        capability = Skills(
            from_=Dir(
                children={
                    "demo": Dir(
                        description="demo skill",
                        children={
                            "SKILL.md": File(
                                content=(
                                    b"---\nname: demo\ndescription: demo skill\n---\n\n# Demo\n"
                                )
                            )
                        },
                    )
                }
            )
        )
        manifest = capability.process_manifest(
            Manifest(root=str(workspace_root), entries={".agents": Dir()})
        )
        session = _SkillsSession(manifest)
        await session.apply_manifest()
        capability.bind(session)

        with caplog.at_level("WARNING"):
            instructions = await capability.instructions(session.state.manifest)

        assert instructions is None
        assert "SKILL.md could not be read" in caplog.text

    @pytest.mark.asyncio
    @pytest.mark.parametrize("empty_root", [Dir(), LocalDir()], ids=["dir", "empty-local-dir"])
    async def test_instructions_omit_unmaterialized_from_skills_when_unbound_with_predeclared_dir(
        self,
        empty_root: Dir | LocalDir,
    ) -> None:
        capability = Skills(
            from_=Dir(
                children={
                    "demo": Dir(
                        description="demo skill",
                        children={"SKILL.md": File(content=b"# Demo\n")},
                    )
                }
            )
        )
        manifest = capability.process_manifest(
            Manifest(root="/workspace", entries={".agents": empty_root})
        )

        instructions = await capability.instructions(manifest)

        assert instructions is None

    @pytest.mark.asyncio
    async def test_unbound_instructions_follow_each_manifest(self) -> None:
        source = Dir(children={"demo": Dir(), Path("demo/SKILL.md"): File(content=b"# Demo")})
        capability = Skills(from_=source)
        owned = capability.process_manifest(Manifest(root="/workspace")).model_copy(deep=True)
        empty = Manifest(root="/workspace", entries={".agents": Dir()})

        instructions = await capability.instructions(owned)
        assert instructions is not None
        assert "(file: .agents/demo)" in instructions
        assert await capability.instructions(empty) is None
        assert await capability.instructions(owned) == instructions

    @pytest.mark.asyncio
    async def test_unbound_preview_preserves_a_skill_populated_by_local_dir(
        self, tmp_path: Path
    ) -> None:
        source = tmp_path / "source"
        source.mkdir()
        (source / "SKILL.md").write_text("# Demo", encoding="utf-8")
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        capability = Skills(from_=Dir(children={"demo": Dir(children={".": LocalDir(src=source)})}))
        manifest = capability.process_manifest(_source_granted_manifest(workspace, source=source))

        preview = await capability.instructions(manifest)
        session = _SkillsSession(manifest)
        await session.apply_manifest()
        capability.bind(session)
        instructions = await capability.instructions(manifest)

        assert preview is not None and "(file: .agents/demo)" in preview
        assert instructions is not None and "(file: .agents/demo)" in instructions

    @pytest.mark.asyncio
    async def test_unbound_preview_matches_sandbox_paths_case_sensitively(self) -> None:
        capability = Skills(from_=Dir(children={"demo": Dir()}))
        manifest = Manifest(
            root="/workspace",
            entries={".agents": Dir(children={Path("Demo/SKILL.md"): File(content=b"# Demo")})},
        )

        assert await capability.instructions(manifest) is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "listing_fails", [True, False], ids=["failed-listing", "shallow-listing"]
    )
    async def test_declared_skill_stays_available_when_listing_misses_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, listing_fails: bool
    ) -> None:
        name = "demo" if listing_fails else "nested/demo"
        source = Dir(
            children={
                name: Dir(description="demo skill", children={"SKILL.md": File(content=b"# Demo")})
            }
        )
        capability = Skills(from_=source)
        manifest = capability.process_manifest(Manifest(root=str(tmp_path)))
        session = _SkillsSession(manifest)
        await session.apply_manifest()
        capability.bind(session)
        if listing_fails:

            async def deny_listing(*args: object, **kwargs: object) -> list[FileEntry]:
                raise PermissionError("cannot list the skills directory")

            monkeypatch.setattr(session, "ls", deny_listing)

        instructions = await capability.instructions(manifest)

        assert instructions is not None
        assert f"- {name}: demo skill (file: .agents/{name})" in instructions

    @pytest.mark.asyncio
    async def test_unreadable_declared_skill_stays_omitted(self, tmp_path: Path) -> None:
        source = Dir(children={"demo": Dir(children={"SKILL.md": File(content=b"# Demo")})})
        capability = Skills(from_=source)
        manifest = capability.process_manifest(Manifest(root=str(tmp_path)))
        session = _ArchiveReadErrorSkillsSession(manifest)
        await session.apply_manifest()
        capability.bind(session)
        capability.bind_run_as(User(name="sandbox-user"))

        assert await capability.instructions(manifest) is None
        assert set(session.read_users) == {"sandbox-user"}
        reads = len(session.read_users)
        assert await capability.instructions(manifest) is None
        assert len(session.read_users) == reads

    @pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig"])
    @pytest.mark.asyncio
    async def test_instructions_resolve_opt_in_lazy_local_dir_metadata(
        self, tmp_path: Path, encoding: str
    ) -> None:
        src_root = tmp_path / "skills"
        skill_dir = src_root / "dynamic-skill"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            "---\nname: discovered-skill\ndescription: local dir metadata\n---\n# Skill\n",
            encoding=encoding,
        )

        capability = Skills(
            lazy_from=LocalDirLazySkillSource(source=LocalDir(src=src_root)),
        )

        assert await capability.instructions(Manifest(root="/workspace")) is None

        instructions = await capability.instructions(_source_granted_manifest(source=src_root))

        assert instructions is not None
        assert (
            "- discovered-skill: local dir metadata (file: .agents/dynamic-skill)" in instructions
        )
        assert "Call `load_skill` with a single skill name from the list" in instructions
        assert "loaded on demand instead of being present up front" in instructions

    @pytest.mark.parametrize(
        ("frontmatter_description", "expected_description"),
        [
            pytest.param(
                "description: >\n  Use for GitHub issue triage.\n  Triggers: /triage, bug report",
                "Use for GitHub issue triage. Triggers: /triage, bug report",
                id="folded_block_scalar",
            ),
            pytest.param(
                "description: |\n  Use for GitHub issue triage.\n  Triggers: /triage, bug report",
                "Use for GitHub issue triage.\nTriggers: /triage, bug report",
                id="literal_block_scalar",
            ),
            pytest.param(
                "description: >-\n  Use for GitHub issue triage.\n  Triggers: /triage, bug report",
                "Use for GitHub issue triage. Triggers: /triage, bug report",
                id="folded_block_scalar_with_chomping_indicator",
            ),
            pytest.param(
                "description: Use for GitHub issue\n  triage, not for PR review.",
                "Use for GitHub issue triage, not for PR review.",
                id="wrapped_plain_scalar",
            ),
            pytest.param(
                "description: >\n  Use for GitHub issue triage.\n\n  Not for PR review.",
                "Use for GitHub issue triage.\nNot for PR review.",
                id="folded_block_scalar_with_blank_line",
            ),
            pytest.param(
                "description: >\n  first\n    indented\n  last",
                "first\n  indented\nlast",
                id="folded_more_indented_line",
            ),
            pytest.param(
                "description: >\n  first\n\n    indented\n\n  last",
                "first\n\n  indented\n\nlast",
                id="folded_blank_lines_around_more_indented_line",
            ),
            pytest.param(
                "description: >\n  first\n    one\n    two\n  last",
                "first\n  one\n  two\nlast",
                id="folded_more_indented_run",
            ),
            pytest.param(
                "description: >\n  first\n\n\n  last",
                "first\n\nlast",
                id="folded_multiple_blank_lines",
            ),
            pytest.param(
                "description: |\n  first\n    indented\n\n  last",
                "first\n  indented\n\nlast",
                id="literal_indentation_and_paragraph",
            ),
            pytest.param(
                "description: > # a multi-line description + comment\n  first\n  last",
                "first last",
                id="block_header_comment",
            ),
            pytest.param(
                "description: >\n  first\n  ---\n  last",
                "first --- last",
                id="folded_document_marker",
            ),
            pytest.param(
                "description: |\n  first\n  ---\n  name: content\n  last",
                "first\n---\nname: content\nlast",
                id="literal_document_marker_and_key",
            ),
            pytest.param(
                "description: >2\n    indented\n  last",
                "indented\nlast",
                id="explicit_indent_preserves_later_less_indented_text",
            ),
            pytest.param(
                "description: |2\n    indented\n  last",
                "indented\nlast",
                id="literal_explicit_indent",
            ),
            pytest.param(
                "description: >\n  first\n  # content\n  last",
                "first # content last",
                id="block_comment_is_content",
            ),
            pytest.param(
                "description: >\n    first\n    last\n  # maintainer note\n    # name: ignored",
                "first last",
                id="folded_dedented_trailing_comments",
            ),
            pytest.param(
                "description: |\n\n    first\n    last\n\n  # maintainer note",
                "first\nlast",
                id="literal_dedented_trailing_comment",
            ),
            pytest.param(
                "description: >4-\n      first\n    last\n  # maintainer note",
                "first\nlast",
                id="explicit_indent_dedented_trailing_comment",
            ),
            pytest.param(
                "description: |2\n  first\n  last\n # maintainer note",
                "first\nlast",
                id="literal_explicit_indent_dedented_trailing_comment",
            ),
            pytest.param(
                "description: >2\n # maintainer note\n  # name: ignored",
                "",
                id="empty_explicit_block_before_trailing_comments",
            ),
            pytest.param(
                "description: |\n  # content\n  last",
                "# content\nlast",
                id="leading_hash_line_is_block_content",
            ),
            pytest.param(
                "description: first\n\n  last",
                "first\nlast",
                id="plain_paragraph",
            ),
            pytest.param(
                'description: "  quoted content  "\n\n  # explanation',
                "  quoted content  ",
                id="quoted_scalar_with_blank_line_before_comment",
            ),
            pytest.param(
                "description: >\n\n  first  \n  last\n\n",
                "first   last",
                id="folded_trailing_content_spaces",
            ),
            pytest.param(
                "description: >\n  first\n    \n  last",
                "first\n  \nlast",
                id="folded_space_only_more_indented_content",
            ),
            pytest.param(
                "description: |\n  first\n    \n  last",
                "first\n  \nlast",
                id="literal_space_only_more_indented_content",
            ),
            pytest.param(
                "description: >\n  first\n  \tindented\n  last",
                "first\n\tindented\nlast",
                id="tab_content_is_more_indented",
            ),
            pytest.param(
                "description: >\n  Investigate issues.\n  Keep emoji 🐍 and accented café text.",
                "Investigate issues. Keep emoji 🐍 and accented café text.",
                id="unicode_content",
            ),
            *[
                pytest.param(
                    f"description: {style}{indicator} # header\n  first\n  last\n\n",
                    "first last" if style == ">" else "first\nlast",
                    id=f"block_header_{style}_{indicator or 'clip'}",
                )
                for style in (">", "|")
                for indicator in ("", "-", "+", "2", "2-", "-2", "2+", "+2")
            ],
        ],
    )
    @pytest.mark.parametrize("source_mode", ["lazy", "runtime"])
    @pytest.mark.asyncio
    async def test_instructions_keep_multi_line_frontmatter_descriptions(
        self,
        tmp_path: Path,
        frontmatter_description: str,
        expected_description: str,
        source_mode: str,
    ) -> None:
        src_root = tmp_path / "skills"
        skill_dir = src_root / "dynamic-skill"
        skill_dir.mkdir(parents=True)
        # The name follows the description so the test also covers where the value ends.
        (skill_dir / "SKILL.md").write_text(
            f"---\n{frontmatter_description}\nname: discovered-skill\n---\n# Skill\n",
            encoding="utf-8",
        )

        if source_mode == "lazy":
            source = LocalDirLazySkillSource(source=LocalDir(src=src_root))
            manifest = _source_granted_manifest(source=src_root)
            metadata = source.list_skill_metadata(
                skills_path=".agents", source_grants=manifest.extra_path_grants
            )
            assert metadata == [
                SkillMetadata(
                    name="discovered-skill",
                    description=expected_description,
                    path=Path(".agents/dynamic-skill"),
                )
            ]
            capability = Skills(lazy_from=source)
        else:
            workspace_root = tmp_path / "workspace"
            workspace_root.mkdir()
            capability = Skills(
                from_=Dir(
                    children={
                        "dynamic-skill": Dir(
                            children={
                                "SKILL.md": File(
                                    content=(skill_dir / "SKILL.md").read_text(encoding="utf-8")
                                )
                            }
                        )
                    }
                )
            )
            manifest = capability.process_manifest(Manifest(root=str(workspace_root)))
            session = _SkillsSession(manifest)
            await session.apply_manifest()
            capability.bind(session)

        instructions = await capability.instructions(manifest)

        assert instructions is not None
        assert (
            f"- discovered-skill: {expected_description} (file: .agents/dynamic-skill)"
            in instructions
        )

    @pytest.mark.parametrize(
        ("frontmatter", "expected_line"),
        [
            pytest.param(
                "name: discovered-skill\n  # explanation\ndescription: local dir metadata",
                "- discovered-skill: local dir metadata",
                id="indented_comment_after_plain_value",
            ),
            pytest.param(
                'name: discovered-skill\ndescription: "local dir metadata"\n  # note',
                "- discovered-skill: local dir metadata",
                id="indented_comment_after_quoted_value",
            ),
            pytest.param(
                "name: discovered-skill\ndescription: >\n  Use for triage.\n  # kept as content",
                "- discovered-skill: Use for triage. # kept as content",
                id="comment_line_inside_block_scalar_is_content",
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_instructions_treat_comment_lines_the_way_yaml_does(
        self,
        tmp_path: Path,
        frontmatter: str,
        expected_line: str,
    ) -> None:
        src_root = tmp_path / "skills"
        skill_dir = src_root / "dynamic-skill"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            f"---\n{frontmatter}\n---\n# Skill\n",
            encoding="utf-8",
        )

        capability = Skills(
            lazy_from=LocalDirLazySkillSource(source=LocalDir(src=src_root)),
        )

        instructions = await capability.instructions(_source_granted_manifest(source=src_root))

        assert instructions is not None
        assert f"{expected_line} (file: .agents/dynamic-skill)" in instructions

    @pytest.mark.asyncio
    async def test_instructions_keep_skill_name_when_a_description_line_looks_like_a_key(
        self, tmp_path: Path
    ) -> None:
        src_root = tmp_path / "skills"
        skill_dir = src_root / "dynamic-skill"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            "---\n"
            "name: discovered-skill\n"
            "description: >\n"
            "  Use for GitHub issue triage.\n"
            "  name: not-the-skill-name\n"
            "---\n# Skill\n",
            encoding="utf-8",
        )

        capability = Skills(
            lazy_from=LocalDirLazySkillSource(source=LocalDir(src=src_root)),
        )

        instructions = await capability.instructions(_source_granted_manifest(source=src_root))

        assert instructions is not None
        assert (
            "- discovered-skill: Use for GitHub issue triage. name: not-the-skill-name "
            "(file: .agents/dynamic-skill)"
        ) in instructions

    @pytest.mark.parametrize(
        ("frontmatter", "expected_name", "expected_description"),
        [
            pytest.param(
                'name: "discovered-skill"\n\n  # explanation\ndescription: triage',
                "discovered-skill",
                "triage",
                id="quoted_name_before_blank_and_comment",
            ),
            pytest.param(
                "name: 'discovered-skill'\n\n  # explanation\ndescription: triage",
                "discovered-skill",
                "triage",
                id="single_quoted_name_before_blank_and_comment",
            ),
            pytest.param(
                'name: discovered-skill\ndescription: "  keep spaces  "',
                "discovered-skill",
                "  keep spaces  ",
                id="quoted_interior_spaces",
            ),
            pytest.param(
                "name: discovered-skill\ndescription: use the #triage tag",
                "discovered-skill",
                "use the #triage tag",
                id="released_inline_hash_text",
            ),
            pytest.param(
                'name: discovered-skill\ndescription: "literal \\n escape"',
                "discovered-skill",
                "literal \\n escape",
                id="released_quoted_escape_text",
            ),
            pytest.param(
                "name: discovered-skill\ndescription: false",
                "discovered-skill",
                "false",
                id="boolean_looking_string",
            ),
            pytest.param(
                "name: discovered-skill\ndescription: 123",
                "discovered-skill",
                "123",
                id="numeric_looking_string",
            ),
            pytest.param(
                "name: discovered-skill\ndescription:",
                "discovered-skill",
                "",
                id="empty_plain_string",
            ),
            pytest.param(
                "name: discovered-skill\ndescription:\n  first line\n  second line",
                "discovered-skill",
                "first line second line",
                id="plain_string_below_key",
            ),
            pytest.param(
                "name: discovered-skill\ndescription:\n\n  # note\n  first\n\n  last",
                "discovered-skill",
                "first\nlast",
                id="plain_string_below_comment",
            ),
            pytest.param(
                "name: discovered-skill\ndescription:\n  triage # note: nightly",
                "discovered-skill",
                "triage # note: nightly",
                id="plain_string_below_key_with_hash_suffix",
            ),
            pytest.param(
                "name: discovered-skill\ndescription:\n  triage#tag: nightly",
                "discovered-skill",
                "",
                id="mapping_below_key_with_embedded_hash",
            ),
            pytest.param(
                "name: discovered-skill\ndescription:\n  nested: value",
                "discovered-skill",
                "",
                id="mapping_below_key",
            ),
            pytest.param(
                "name: discovered-skill\ndescription:\n  - entry",
                "discovered-skill",
                "",
                id="sequence_below_key",
            ),
            pytest.param(
                'name: discovered-skill\ndescription:\n  "nested": "value"',
                "discovered-skill",
                "",
                id="quoted_mapping_below_key",
            ),
            pytest.param(
                "name: discovered-skill\ndescription:\n  &anchor\n    nested: value",
                "discovered-skill",
                "",
                id="anchored_mapping_below_key",
            ),
            pytest.param(
                "name: discovered-skill\ndescription:\n  >\n    first\n    second",
                "discovered-skill",
                "",
                id="block_header_below_key",
            ),
            pytest.param(
                "description: >\nname: discovered-skill",
                "discovered-skill",
                "",
                id="empty_folded_block",
            ),
            pytest.param(
                "description: |+\n\n  \nname: discovered-skill",
                "discovered-skill",
                "",
                id="blank_literal_block",
            ),
            pytest.param(
                "metadata:\n  name: nested\n  description: nested\n"
                "name: discovered-skill\ndescription: triage",
                "discovered-skill",
                "triage",
                id="nested_mapping_before_metadata",
            ),
            pytest.param(
                "name: discovered-skill\ndescription: triage\n"
                "metadata:\n  name: nested\n  description: nested",
                "discovered-skill",
                "triage",
                id="nested_mapping_after_metadata",
            ),
            pytest.param(
                "metadata:\n  name: nested\n  description: nested",
                "dynamic-skill",
                "No description provided.",
                id="nested_metadata_not_promoted",
            ),
            pytest.param(
                "metadata:\n  - name: nested\n    description: nested\n"
                "name: discovered-skill\ndescription: triage",
                "discovered-skill",
                "triage",
                id="nested_sequence_not_promoted",
            ),
            pytest.param(
                "  name: discovered-skill\n  description: >2\n    first\n    last",
                "discovered-skill",
                "first last",
                id="indented_top_level_fields",
            ),
            pytest.param(
                'name: discovered-skill\ndescription: |\n  "quoted content"',
                "discovered-skill",
                '"quoted content"',
                id="literal_quotes_are_content",
            ),
            pytest.param(
                "name: discovered-skill\ndescription: |\n  \\n is literal",
                "discovered-skill",
                "\\n is literal",
                id="literal_escape_is_content",
            ),
            pytest.param(
                "name: discovered-skill\ndescription: >\n  first\n# trailing comment\n"
                "metadata:\n  name: nested",
                "discovered-skill",
                "first",
                id="dedented_comment_ends_block",
            ),
            pytest.param(
                "name: discovered-skill\nmetadata: &ignored\n  name: nested\ndescription: *ignored",
                "discovered-skill",
                "*ignored",
                id="aliases_are_not_resolved",
            ),
        ],
    )
    @pytest.mark.parametrize("newline", ["\n", "\r\n"])
    def test_local_metadata_preserves_scalar_boundaries(
        self,
        tmp_path: Path,
        frontmatter: str,
        expected_name: str,
        expected_description: str,
        newline: str,
    ) -> None:
        skill_dir = tmp_path / "dynamic-skill"
        skill_dir.mkdir()
        markdown = f"---\n{frontmatter}\n---\n# Body\nname: body-only\n"
        (skill_dir / "SKILL.md").write_bytes(markdown.replace("\n", newline).encode("utf-8"))
        source = LocalDirLazySkillSource(source=LocalDir(src=tmp_path))

        metadata = source.list_skill_metadata(
            skills_path=".agents", source_grants=(SandboxPathGrant(path=str(tmp_path)),)
        )

        assert metadata == [
            SkillMetadata(
                name=expected_name,
                description=expected_description,
                path=Path(".agents/dynamic-skill"),
            )
        ]

    @pytest.mark.parametrize(
        "markdown",
        ["# No frontmatter\n", "---\nname: unfinished\n", "\n---\nname: not-frontmatter\n---"],
    )
    def test_local_metadata_keeps_missing_frontmatter_fallbacks(
        self,
        tmp_path: Path,
        markdown: str,
    ) -> None:
        skill_dir = tmp_path / "dynamic-skill"
        skill_dir.mkdir()
        (skill_dir / "SKILL.md").write_text(markdown, encoding="utf-8")
        source = LocalDirLazySkillSource(source=LocalDir(src=tmp_path))

        assert source.list_skill_metadata(
            skills_path=".agents", source_grants=(SandboxPathGrant(path=str(tmp_path)),)
        ) == [
            SkillMetadata(
                name="dynamic-skill",
                description="No description provided.",
                path=Path(".agents/dynamic-skill"),
            )
        ]

    @pytest.mark.asyncio
    async def test_lazy_local_dir_metadata_skips_symlinked_skill_directory(
        self, tmp_path: Path
    ) -> None:
        src_root = tmp_path / "skills"
        outside_root = tmp_path / "outside"
        outside_skill = outside_root / "linked-skill"
        src_root.mkdir()
        outside_skill.mkdir(parents=True)
        (outside_skill / "SKILL.md").write_text(
            "---\nname: linked-skill\ndescription: linked metadata\n---\n# Skill\n",
            encoding="utf-8",
        )
        try:
            (src_root / "linked-skill").symlink_to(outside_skill, target_is_directory=True)
        except OSError as e:
            pytest.skip(f"symlink unavailable: {e}")

        capability = Skills(
            lazy_from=LocalDirLazySkillSource(source=LocalDir(src=src_root)),
        )

        instructions = await capability.instructions(_source_granted_manifest(source=src_root))

        assert instructions is None

    @pytest.mark.asyncio
    async def test_lazy_local_dir_skips_invalid_utf8_when_listing_and_loading(
        self, tmp_path: Path
    ) -> None:
        src_root = tmp_path / "skills"
        bad = src_root / "bad-skill"
        good = src_root / "good-skill"
        bad.mkdir(parents=True)
        good.mkdir()
        (bad / "SKILL.md").write_bytes(b"---\ndescription: Caf\xe9\n---\n")
        (good / "SKILL.md").write_text("# Good skill\n", encoding="utf-8")

        workspace = tmp_path / "workspace"
        workspace.mkdir()
        capability = Skills(lazy_from=LocalDirLazySkillSource(source=LocalDir(src=src_root)))
        manifest = _source_granted_manifest(workspace, source=src_root)
        # Use a filesystem-backed session to verify the staged file after loading.
        capability.bind(_SkillsSession(manifest))

        instructions = await capability.instructions(manifest)
        assert instructions is not None
        assert "good-skill" in instructions
        assert "bad-skill" not in instructions

        await capability.load_skill("good-skill")
        staged = workspace / ".agents" / "good-skill" / "SKILL.md"
        assert staged.read_text(encoding="utf-8") == "# Good skill\n"

    @pytest.mark.asyncio
    async def test_lazy_local_dir_load_skill_tool_materializes_single_skill(
        self, tmp_path: Path
    ) -> None:
        workspace_root = tmp_path / "workspace"
        workspace_root.mkdir()
        src_root = tmp_path / "skills"
        skill_dir = src_root / "dynamic-skill"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text("# dynamic skill\n", encoding="utf-8")

        capability = Skills(
            lazy_from=LocalDirLazySkillSource(source=LocalDir(src=src_root)),
        )
        manifest = capability.process_manifest(
            _source_granted_manifest(workspace_root, source=src_root)
        )
        assert manifest.entries == {}

        session = _SkillsSession(manifest)
        capability.bind(session)
        tool = cast(FunctionTool, capability.tools()[0])

        with pytest.raises(FileNotFoundError):
            await session.read(Path(".agents/dynamic-skill/SKILL.md"))

        output = await tool.on_invoke_tool(
            cast(ToolContext[object], None),
            '{"skill_name":"dynamic-skill"}',
        )

        assert output == {
            "status": "loaded",
            "skill_name": "dynamic-skill",
            "path": ".agents/dynamic-skill",
        }
        loaded_skill = workspace_root / ".agents" / "dynamic-skill" / "SKILL.md"
        assert loaded_skill.read_text(encoding="utf-8") == "# dynamic skill\n"

    @pytest.mark.asyncio
    async def test_lazy_load_reports_absolute_path_without_relocating_skill(
        self, tmp_path: Path
    ) -> None:
        workspace_root = tmp_path / "workspace"
        workspace_root.mkdir()
        src_root = tmp_path / "skills"
        skill_dir = src_root / "dynamic-skill"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text("# dynamic skill\n", encoding="utf-8")
        capability = Skills(
            lazy_from=LocalDirLazySkillSource(source=LocalDir(src=src_root)),
        )
        session = _SkillsSession(
            capability.process_manifest(_source_granted_manifest(workspace_root, source=src_root))
        )
        capability.bind(session)
        capability.bind_workspace_scope(SandboxWorkspaceScope.from_cwd("tasks/task-a"))

        output = await capability.load_skill("dynamic-skill")

        assert output == {
            "status": "loaded",
            "skill_name": "dynamic-skill",
            "path": f"{workspace_root.as_posix()}/.agents/dynamic-skill",
        }
        assert (workspace_root / ".agents" / "dynamic-skill" / "SKILL.md").is_file()
        assert not (workspace_root / "tasks" / "task-a" / ".agents").exists()

    @pytest.mark.asyncio
    async def test_lazy_local_dir_load_skill_applies_source_metadata(self, tmp_path: Path) -> None:
        workspace_root = tmp_path / "workspace"
        workspace_root.mkdir()
        src_root = tmp_path / "skills"
        skill_dir = src_root / "dynamic-skill"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text("# dynamic skill\n", encoding="utf-8")

        source = LocalDir(
            src=src_root,
            permissions=Permissions(owner=FileMode.ALL, group=0, other=0),
            group=Group(name="staff", users=[]),
        )
        capability = Skills(lazy_from=LocalDirLazySkillSource(source=source))
        manifest = capability.process_manifest(
            _source_granted_manifest(workspace_root, source=src_root)
        )
        session = _ExecRecordingSkillsSession(manifest)
        capability.bind(session)
        tool = cast(FunctionTool, capability.tools()[0])

        await tool.on_invoke_tool(
            cast(ToolContext[object], None),
            '{"skill_name":"dynamic-skill"}',
        )

        skill_dest = sandbox_path_str(workspace_root / ".agents" / "dynamic-skill")
        assert ("chmod", "0700", skill_dest) in session.commands
        assert ("chgrp", "staff", skill_dest) in session.commands
        # The configured source entry must not be repointed at the loaded skill.
        assert source.src == src_root

    @pytest.mark.asyncio
    async def test_lazy_local_dir_load_skill_keeps_default_permissions(
        self, tmp_path: Path
    ) -> None:
        workspace_root = tmp_path / "workspace"
        workspace_root.mkdir()
        src_root = tmp_path / "skills"
        skill_dir = src_root / "dynamic-skill"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text("# dynamic skill\n", encoding="utf-8")

        capability = Skills(
            lazy_from=LocalDirLazySkillSource(source=LocalDir(src=src_root)),
        )
        manifest = capability.process_manifest(
            _source_granted_manifest(workspace_root, source=src_root)
        )
        session = _ExecRecordingSkillsSession(manifest)
        capability.bind(session)
        tool = cast(FunctionTool, capability.tools()[0])

        await tool.on_invoke_tool(
            cast(ToolContext[object], None),
            '{"skill_name":"dynamic-skill"}',
        )

        skill_dest = sandbox_path_str(workspace_root / ".agents" / "dynamic-skill")
        assert ("chmod", "0755", skill_dest) in session.commands
        assert not any(command[:1] == ("chgrp",) for command in session.commands)


class TestSkillsLazyLoading:
    @pytest.mark.asyncio
    async def test_custom_lazy_result_is_unchanged_without_run_cwd(self) -> None:
        expected = {"status": "loaded", "detail": "opaque"}
        capability = Skills(lazy_from=_StaticResultLazySkillSource(result=expected))
        capability.bind(scripted_sandbox_session(manifest=Manifest(root="/workspace")))

        output = await capability.load_skill("dynamic-skill")

        assert output == expected

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("result", "reason"),
        [
            ({"status": "loaded"}, "missing"),
            ({"status": "loaded", "path": "../escape"}, "invalid"),
            ({"status": "loaded", "path": r".agents\dynamic-skill"}, "invalid"),
        ],
    )
    async def test_custom_lazy_result_requires_valid_path_with_run_cwd(
        self,
        result: dict[str, str],
        reason: str,
    ) -> None:
        capability = Skills(lazy_from=_StaticResultLazySkillSource(result=result))
        capability.bind(scripted_sandbox_session(manifest=Manifest(root="/workspace")))
        capability.bind_workspace_scope(SandboxWorkspaceScope.from_cwd("tasks/task-a"))

        with pytest.raises(SkillsConfigError) as exc_info:
            await capability.load_skill("dynamic-skill")

        assert exc_info.value.message == (
            "skill path must be non-empty and workspace-relative when sandbox.cwd is configured"
        )
        assert exc_info.value.context["skill_name"] == "dynamic-skill"
        assert exc_info.value.context["field"] == "path"
        assert exc_info.value.context["reason"] == reason

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "metadata_path",
        [Path("../outside"), PureWindowsPath("../outside")],
    )
    async def test_custom_lazy_metadata_reports_invalid_scoped_path_as_config_error(
        self,
        metadata_path: PurePath,
    ) -> None:
        capability = Skills(
            lazy_from=_StaticResultLazySkillSource(
                result={"status": "loaded", "path": ".agents/dynamic-skill"},
                metadata_path=metadata_path,
            )
        )
        capability.bind_workspace_scope(SandboxWorkspaceScope.from_cwd("tasks/task-a"))

        with pytest.raises(SkillsConfigError) as exc_info:
            await capability.instructions(Manifest(root="/workspace"))

        assert exc_info.value.message == (
            "skill path must be non-empty and workspace-relative when sandbox.cwd is configured"
        )
        assert exc_info.value.context == {
            "skill_name": "dynamic-skill",
            "field": "path",
            "path": "../outside",
            "reason": "invalid",
        }
        assert isinstance(exc_info.value.cause, ValueError)

    def test_tools_returns_empty_without_lazy_source(self) -> None:
        capability = Skills(skills=[Skill(name="my-skill", description="desc", content="literal")])

        assert capability.tools() == []

    def test_lazy_tools_require_bound_session(self, tmp_path: Path) -> None:
        src_root = tmp_path / "skills"
        skill_dir = src_root / "dynamic-skill"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text("# Skill\n", encoding="utf-8")
        capability = Skills(lazy_from=LocalDirLazySkillSource(source=LocalDir(src=src_root)))

        with pytest.raises(ValueError, match="Skills is not bound to a SandboxSession"):
            capability.tools()

    def test_lazy_tools_expose_load_skill_after_bind(self, tmp_path: Path) -> None:
        workspace_root = tmp_path / "workspace"
        workspace_root.mkdir()
        src_root = tmp_path / "skills"
        skill_dir = src_root / "dynamic-skill"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text("# Skill\n", encoding="utf-8")
        capability = Skills(lazy_from=LocalDirLazySkillSource(source=LocalDir(src=src_root)))
        capability.bind(
            scripted_sandbox_session(
                manifest=_source_granted_manifest(workspace_root, source=src_root)
            )
        )

        tools = capability.tools()

        assert len(tools) == 1
        assert isinstance(tools[0], FunctionTool)
        assert tools[0].name == "load_skill"

    @pytest.mark.asyncio
    async def test_load_skill_rejects_non_lazy_capability(self) -> None:
        capability = Skills(skills=[Skill(name="my-skill", description="desc", content="literal")])

        with pytest.raises(SkillsConfigError):
            await capability.load_skill("my-skill")

    @pytest.mark.asyncio
    async def test_load_skill_returns_already_loaded_for_existing_materialized_skill(
        self, tmp_path: Path
    ) -> None:
        workspace_root = tmp_path / "workspace"
        workspace_root.mkdir()
        src_root = tmp_path / "skills"
        skill_dir = src_root / "dynamic-skill"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text("# dynamic skill\n", encoding="utf-8")
        capability = Skills(lazy_from=LocalDirLazySkillSource(source=LocalDir(src=src_root)))
        session = _SkillsSession(_source_granted_manifest(workspace_root, source=src_root))
        capability.bind(session)
        await session.write(
            Path(".agents/dynamic-skill/SKILL.md"),
            io.BytesIO(b"# already loaded\n"),
        )

        output = await capability.load_skill("dynamic-skill")

        assert output == {
            "status": "already_loaded",
            "skill_name": "dynamic-skill",
            "path": ".agents/dynamic-skill",
        }

    @pytest.mark.skipif(os.name == "nt", reason="Requires POSIX source modes.")
    @pytest.mark.asyncio
    async def test_lazy_skill_requires_user_bound_executable_upload(self, tmp_path: Path) -> None:
        root = tmp_path / "workspace"
        source = tmp_path / "skills"
        skill = source / "report"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("# report\n", encoding="utf-8")
        (skill / "SKILL.md").chmod(0o755)
        scripts = skill / "scripts"
        scripts.mkdir()
        script = scripts / "run report"
        script.write_bytes(b"#!/bin/sh\n")
        script.chmod(0o751)

        copied = root / ".agents/report"
        existing = copied / "scripts" / script.name
        existing.parent.mkdir(parents=True)
        existing.write_bytes(b"old")
        existing.chmod(0o600)

        # Model a path-only upload backend that can install as its default account.
        class Provider(_SkillsSession):
            fail_once = True
            fail_cleanup = False

            async def _exec_internal(
                self, *command: str | Path, timeout: float | None = None
            ) -> ExecResult:
                assert command[0] != "sudo"
                if command[0] == "rm":
                    Path(command[-1]).unlink(missing_ok=True)
                    if self.fail_cleanup:
                        return ExecResult(stdout=b"cleanup-out", stderr=b"cleanup-err", exit_code=2)
                    return ExecResult(stdout=b"", stderr=b"", exit_code=0)
                if command[0] != "sh":
                    return await super()._exec_internal(*command, timeout=timeout)
                if len(command) == 5:
                    candidate = Path(command[-1])
                    # Only the skill root permits creating new files as this user.
                    if candidate.parent == existing.parent:
                        return ExecResult(stdout=b"", stderr=b"", exit_code=73)
                    assert candidate.parent == copied
                    candidate.touch(mode=0o600, exist_ok=False)
                    return ExecResult(stdout=b"", stderr=b"", exit_code=0)
                dest, upload = Path(command[-4]), Path(command[-2])
                assert dest.name == script.name
                assert upload != dest
                assert command[-3] == "ugo+x"
                if self.fail_once:
                    self.fail_once = False
                    return ExecResult(stdout=b"private-out", stderr=b"private-err", exit_code=1)
                dest.write_bytes(upload.read_bytes())
                dest.chmod(dest.stat().st_mode | 0o111)
                return ExecResult(stdout=b"", stderr=b"", exit_code=0)

        session = Provider(_source_granted_manifest(root, source=source))
        events: list[SandboxSessionEvent] = []
        instrumentation = Instrumentation(
            sinks=[CallbackSink(lambda event, _: events.append(event), mode="sync")]
        )
        capability = Skills(lazy_from=LocalDirLazySkillSource(source=LocalDir(src=source)))
        capability.bind(SandboxSession(session, instrumentation=instrumentation))
        capability.bind_run_as(User(name="sandbox-user"))

        with pytest.raises(WorkspaceArchiveWriteError) as unsupported:
            await capability.load_skill("report")
        assert unsupported.value.context["reason"] == "unsupported_executable_write_as_user"
        assert not session.write_users
        assert list(copied.iterdir()) == [existing.parent]
        assert existing.read_bytes() == b"old"

        capability.bind_run_as(None)
        with pytest.raises(WorkspaceArchiveWriteError) as failed:
            await capability.load_skill("report")
        assert failed.value.context["exit_code"] == 1
        assert list(copied.iterdir()) == [existing.parent]
        assert existing.read_bytes() == b"old"
        assert any(isinstance(e, SandboxSessionFinishEvent) and not e.ok for e in events)
        assert "private-out" not in repr(events)
        assert "private-err" not in repr(events)

        session.fail_cleanup = True
        with pytest.raises(WorkspaceArchiveWriteError) as cleanup:
            await capability.load_skill("report")
        assert cleanup.value.context["operation"] == "cleanup"
        assert cleanup.value.context["exit_code"] == 2
        assert cleanup.value.__context__ is None
        assert "cleanup-out" not in repr(events)
        assert "cleanup-err" not in repr(events)
        assert not (copied / "SKILL.md").exists()

        session.fail_cleanup = False
        result = await capability.load_skill("report")
        assert result["status"] == "loaded"
        assert (copied / "SKILL.md").read_bytes() == (skill / "SKILL.md").read_bytes()
        assert existing.read_bytes() == script.read_bytes()
        assert existing.stat().st_mode & 0o777 == 0o711
        assert set(copied.iterdir()) == {existing.parent, copied / "SKILL.md"}
        assert (await capability.load_skill("report"))["status"] == "already_loaded"

    @pytest.mark.skipif(os.name == "nt", reason="Requires POSIX source modes.")
    @pytest.mark.asyncio
    @pytest.mark.parametrize("acquired", [True, False])
    async def test_cancel_during_lazy_upload_reservation(
        self, tmp_path: Path, acquired: bool
    ) -> None:
        root = tmp_path / "workspace"
        root.mkdir()
        source = tmp_path / "skills"
        skill = source / "report"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("# report\n", encoding="utf-8")
        helper = skill / "run"
        helper.touch(mode=0o700)
        started = asyncio.get_running_loop().create_future()
        release = asyncio.Event()

        # Control the gap between provider creation and delivery of its result.
        class Provider(_SkillsSession):
            async def _exec_internal(
                self, *command: str | Path, timeout: float | None = None
            ) -> ExecResult:
                path = Path(command[-1])
                if command[0] == "rm":
                    path.unlink()
                    return ExecResult(stdout=b"", stderr=b"", exit_code=0)
                path.write_bytes(b"" if acquired else b"unrelated")
                started.set_result(path)
                await release.wait()
                return ExecResult(stdout=b"", stderr=b"", exit_code=0 if acquired else 1)

        session = Provider(_source_granted_manifest(root, source=source))
        capability = Skills(lazy_from=LocalDirLazySkillSource(source=LocalDir(src=source)))
        capability.bind(session)
        task = asyncio.create_task(_run_with_cancellation(lambda: capability.load_skill("report")))
        try:
            upload = await asyncio.wait_for(started, timeout=5)
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
        assert task.cancelled()
        assert not session.write_users
        if acquired:
            assert not upload.exists()
        else:
            assert upload.read_bytes() == b"unrelated"

    @pytest.mark.skipif(sys.platform != "linux", reason="Runs the Linux provider installer.")
    @pytest.mark.asyncio
    @pytest.mark.parametrize("existing", [False, True])
    async def test_lazy_skill_install_does_not_chmod_a_replacement(
        self, tmp_path: Path, existing: bool
    ) -> None:
        root = tmp_path / "workspace"
        root.mkdir()
        source = tmp_path / "skills"
        skill = source / "report"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("# report\n", encoding="utf-8")
        helper = skill / "scripts" / "run report"
        helper.parent.mkdir()
        helper.write_bytes(b"#!/bin/sh\nexit 0\n")
        helper.chmod(0o700)
        other = root / "other"
        other.write_bytes(helper.read_bytes())
        other.chmod(0o600)
        copied = root / ".agents/report"
        dest = copied / "scripts" / helper.name

        # Run the actual provider command after replacing the leaf at upload completion.
        class Provider(_SkillsSession):
            replace_once = True

            async def write(self, path: Path, data: io.IOBase, *, user: object = None) -> None:
                await super().write(path, data, user=user)
                if self.replace_once:
                    self.replace_once = False
                    dest.unlink(missing_ok=True)
                    dest.symlink_to(other)

            async def _exec_internal(
                self, *command: str | Path, timeout: float | None = None
            ) -> ExecResult:
                result = subprocess.run(command, capture_output=True, timeout=5, check=False)
                return ExecResult(
                    stdout=result.stdout, stderr=result.stderr, exit_code=result.returncode
                )

        capability = Skills(lazy_from=LocalDirLazySkillSource(source=LocalDir(src=source)))
        capability.bind(Provider(_source_granted_manifest(root, source=source)))
        with pytest.raises(WorkspaceArchiveWriteError):
            await capability.load_skill("report")
        assert other.stat().st_mode & 0o777 == 0o600
        assert list(dest.parent.iterdir()) == [dest]
        dest.unlink()
        if existing:
            dest.write_bytes(b"previous, longer helper contents")
            dest.chmod(0o600)
            previous = dest.stat()
            dest.parent.chmod(0o555)
        try:
            assert (await capability.load_skill("report"))["status"] == "loaded"
        finally:
            dest.parent.chmod(0o755)
        if existing:
            assert dest.stat().st_mode & 0o777 == 0o700
            assert os.path.samestat(previous, dest.stat())
        assert dest.read_bytes() == helper.read_bytes()
        assert dest.stat().st_mode & 0o111 == 0o100
        assert list(dest.parent.iterdir()) == [dest]
        assert set(copied.iterdir()) == {dest.parent, copied / "SKILL.md"}

    @pytest.mark.asyncio
    async def test_stopped_lazy_load_does_not_publish_instructions(self, tmp_path: Path) -> None:
        root = tmp_path / "workspace"
        # Drive-qualified paths are host paths only when the workspace already exists.
        root.mkdir()
        source = tmp_path / "skills"
        skill = source / "report"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("# report\n", encoding="utf-8")
        started = asyncio.get_running_loop().create_future()

        # Simulate a provider that finishes directory creation despite cancellation.
        class SlowSession(_SkillsSession):
            async def mkdir(
                self, path: Path | str, *, parents: bool = False, user: object = None
            ) -> None:
                await super().mkdir(path, parents=parents, user=user)
                if not started.done():
                    started.set_result(None)
                    try:
                        await asyncio.Future[None]()
                    except asyncio.CancelledError:
                        return

        session = SlowSession(_source_granted_manifest(root, source=source))
        capability = Skills(lazy_from=LocalDirLazySkillSource(source=LocalDir(src=source)))
        capability.bind(session)
        task = asyncio.create_task(_run_with_cancellation(lambda: capability.load_skill("report")))
        try:
            await asyncio.wait((started, task), return_when=asyncio.FIRST_COMPLETED, timeout=5)
            if task.done():
                await task
                pytest.fail("Skill loading completed before cancellation.")
            assert started.done(), "Skill loading did not reach mkdir."
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert task.cancelled()
        assert not session.write_users
        assert not list((root / ".agents/report").iterdir())

    @pytest.mark.asyncio
    async def test_load_skill_materializes_with_bound_run_as_user(self, tmp_path: Path) -> None:
        workspace_root = tmp_path / "workspace"
        workspace_root.mkdir()
        src_root = tmp_path / "skills"
        skill_dir = src_root / "dynamic-skill"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text("# dynamic skill\n", encoding="utf-8")

        capability = Skills(lazy_from=LocalDirLazySkillSource(source=LocalDir(src=src_root)))
        session = _SkillsSession(_source_granted_manifest(workspace_root, source=src_root))
        capability.bind(session)
        capability.bind_run_as(User(name="sandbox-user"))

        output = await capability.load_skill("dynamic-skill")

        assert output == {
            "status": "loaded",
            "skill_name": "dynamic-skill",
            "path": ".agents/dynamic-skill",
        }
        assert session.read_users == ["sandbox-user"]
        assert session.write_users == ["sandbox-user"]
        assert session.mkdir_users
        assert set(session.mkdir_users) == {"sandbox-user"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "session_type",
        [_SkillsSession, _WorkspaceNotFoundSkillsSession],
    )
    async def test_first_load_omits_only_expected_probe_span_error(
        self,
        tmp_path: Path,
        session_type: type[_SkillsSession],
    ) -> None:
        workspace_root = tmp_path / "workspace"
        workspace_root.mkdir()
        src_root = tmp_path / "skills"
        skill_dir = src_root / "dynamic-skill"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text("# dynamic skill\n", encoding="utf-8")
        capability = Skills(lazy_from=LocalDirLazySkillSource(source=LocalDir(src=src_root)))
        inner = session_type(_source_granted_manifest(workspace_root, source=src_root))

        async with SandboxSession(inner) as session:
            capability.bind(session)
            with trace("lazy_skill_expected_probe_test"):
                output = await capability.load_skill("dynamic-skill")

        assert output == {
            "status": "loaded",
            "skill_name": "dynamic-skill",
            "path": ".agents/dynamic-skill",
        }
        read_spans = [
            span
            for span in fetch_ordered_spans()
            if span.span_data.export().get("name") == "sandbox.read"
        ]
        assert len(read_spans) == 1
        assert read_spans[0].error is None

    @pytest.mark.asyncio
    async def test_load_skill_propagates_non_not_found_read_error(self, tmp_path: Path) -> None:
        workspace_root = tmp_path / "workspace"
        workspace_root.mkdir()
        src_root = tmp_path / "skills"
        skill_dir = src_root / "dynamic-skill"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text("# dynamic skill\n", encoding="utf-8")
        capability = Skills(lazy_from=LocalDirLazySkillSource(source=LocalDir(src=src_root)))
        inner = _ArchiveReadErrorSkillsSession(
            _source_granted_manifest(workspace_root, source=src_root)
        )

        async with SandboxSession(inner) as session:
            capability.bind(session)
            with trace("lazy_skill_unexpected_probe_error_test"):
                with pytest.raises(WorkspaceArchiveReadError):
                    await capability.load_skill("dynamic-skill")

        assert inner.write_users == []
        assert inner.mkdir_users == []
        read_spans = [
            span
            for span in fetch_ordered_spans()
            if span.span_data.export().get("name") == "sandbox.read"
        ]
        assert len(read_spans) == 1
        assert read_spans[0].error is not None

    @pytest.mark.asyncio
    async def test_load_skill_rejects_missing_lazy_source_directory(self, tmp_path: Path) -> None:
        workspace_root = tmp_path / "workspace"
        workspace_root.mkdir()
        capability = Skills(
            lazy_from=LocalDirLazySkillSource(source=LocalDir(src=tmp_path / "missing-skills"))
        )
        capability.bind(
            scripted_sandbox_session(
                manifest=_source_granted_manifest(
                    workspace_root, source=tmp_path / "missing-skills"
                )
            )
        )

        with pytest.raises(SkillsConfigError):
            await capability.load_skill("missing-skill")

    @pytest.mark.asyncio
    async def test_load_skill_rejects_ambiguous_skill_name(self, tmp_path: Path) -> None:
        workspace_root = tmp_path / "workspace"
        workspace_root.mkdir()
        src_root = tmp_path / "skills"
        first_dir = src_root / "skill-one"
        second_dir = src_root / "skill-two"
        first_dir.mkdir(parents=True)
        second_dir.mkdir(parents=True)
        (first_dir / "SKILL.md").write_text(
            "---\nname: shared-skill\ndescription: first\n---\n# Skill\n",
            encoding="utf-8",
        )
        (second_dir / "SKILL.md").write_text(
            "---\nname: shared-skill\ndescription: second\n---\n# Skill\n",
            encoding="utf-8",
        )
        capability = Skills(lazy_from=LocalDirLazySkillSource(source=LocalDir(src=src_root)))
        capability.bind(
            scripted_sandbox_session(
                manifest=_source_granted_manifest(workspace_root, source=src_root)
            )
        )

        with pytest.raises(SkillsConfigError):
            await capability.load_skill("shared-skill")

    @pytest.mark.asyncio
    async def test_lazy_metadata_cache_is_reset_on_bind(self, tmp_path: Path) -> None:
        workspace_root = tmp_path / "workspace"
        workspace_root.mkdir()
        src_root = tmp_path / "skills"
        skill_dir = src_root / "dynamic-skill"
        skill_dir.mkdir(parents=True)
        skill_md = skill_dir / "SKILL.md"
        skill_md.write_text(
            "---\nname: cached-skill\ndescription: old description\n---\n# Skill\n",
            encoding="utf-8",
        )
        capability = Skills(lazy_from=LocalDirLazySkillSource(source=LocalDir(src=src_root)))

        first_instructions = await capability.instructions(
            _source_granted_manifest(workspace_root, source=src_root)
        )
        skill_md.write_text(
            "---\nname: cached-skill\ndescription: new description\n---\n# Skill\n",
            encoding="utf-8",
        )
        second_instructions = await capability.instructions(
            _source_granted_manifest(workspace_root, source=src_root)
        )
        capability.bind(
            scripted_sandbox_session(
                manifest=_source_granted_manifest(workspace_root, source=src_root)
            )
        )
        third_instructions = await capability.instructions(
            _source_granted_manifest(workspace_root, source=src_root)
        )

        assert first_instructions is not None
        assert second_instructions is not None
        assert third_instructions is not None
        assert "- cached-skill: old description (file: .agents/dynamic-skill)" in first_instructions
        assert (
            "- cached-skill: old description (file: .agents/dynamic-skill)" in second_instructions
        )
        assert "- cached-skill: new description (file: .agents/dynamic-skill)" in third_instructions

    @pytest.mark.asyncio
    async def test_lazy_metadata_cache_is_invalidated_when_host_path_changes(
        self,
        tmp_path: Path,
    ) -> None:
        src_root = tmp_path / "skills"
        skill_dir = src_root / "dynamic-skill"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            "---\nname: cached-skill\ndescription: cached description\n---\n# Skill\n",
            encoding="utf-8",
        )
        other_root = tmp_path / "other-skills"
        other_root.mkdir()
        capability = Skills(lazy_from=LocalDirLazySkillSource(source=LocalDir(src=src_root)))

        first_instructions = await capability.instructions(
            Manifest(
                root="/workspace",
                extra_path_grants=(
                    SandboxPathGrant(
                        path="/mnt/skills",
                        host_path=str(src_root),
                    ),
                ),
            )
        )
        second_instructions = await capability.instructions(
            Manifest(
                root="/workspace",
                extra_path_grants=(
                    SandboxPathGrant(
                        path="/mnt/skills",
                        host_path=str(other_root),
                    ),
                ),
            )
        )

        assert first_instructions is not None
        assert (
            "- cached-skill: cached description (file: .agents/dynamic-skill)" in first_instructions
        )
        assert second_instructions is None
