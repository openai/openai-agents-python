import asyncio
import hashlib
import os
from pathlib import Path

import pytest

from openai_agents.codex import Agent
from openai_agents.codex.extensions.project_instructions import load_project_instructions


def test_order_receipts_and_explicit_user_file(tmp_path):
    root = tmp_path / "project"
    cwd = root / "nested"
    cwd.mkdir(parents=True)
    user = tmp_path / "user.txt"
    user.write_text("User guidance", encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("Outside root", encoding="utf-8")
    (root / "AGENTS.md").write_text("Root guidance", encoding="utf-8")
    (cwd / "AGENTS.md").write_text("Nested guidance", encoding="utf-8")
    result = load_project_instructions(root=root, cwd=cwd, user_file=user)
    assert result.instructions == "User guidance\n\nRoot guidance\n\nNested guidance"
    assert [source.source for source in result.sources] == ["user", "project", "project"]
    assert [source.path for source in result.sources] == [
        user,
        root / "AGENTS.md",
        cwd / "AGENTS.md",
    ]
    assert result.sources[0].sha256 == hashlib.sha256(b"User guidance").hexdigest()
    assert result.sha256 == hashlib.sha256(result.instructions.encode()).hexdigest()
    assert result.root == root and result.cwd == cwd
    assert result.filenames == ("AGENTS.md",)
    assert result.user_file == user
    assert result.allow_imports is False and result.import_files == ()


def test_custom_names_and_exact_total_byte_budget(tmp_path):
    (tmp_path / "GUIDE").write_bytes("é".encode())
    (tmp_path / "RULES").write_bytes(b"123")
    (tmp_path / "AGENTS.md").write_bytes(b"Ignored")
    result = load_project_instructions(
        root=tmp_path, cwd=tmp_path, filenames=("GUIDE", "RULES"), max_bytes=5
    )
    assert result.instructions == "é\n\n123"
    assert result.max_bytes == 5
    assert [source.size_bytes for source in result.sources] == [2, 3]
    with pytest.raises(ValueError, match="byte budget"):
        load_project_instructions(
            root=tmp_path, cwd=tmp_path, filenames=("GUIDE", "RULES"), max_bytes=4
        )


def test_no_user_discovery_and_imports_are_literal_by_default(tmp_path):
    (tmp_path / "AGENTS.md").write_text("@private.txt\n", encoding="utf-8")
    (tmp_path / "private.txt").write_text("Must not load", encoding="utf-8")
    result = load_project_instructions(root=tmp_path, cwd=tmp_path)
    assert result.instructions == "@private.txt\n"
    assert len(result.sources) == 1


def test_explicit_import_grants_and_no_duplicate_sources(tmp_path):
    nested = tmp_path / "nested"
    nested.mkdir()
    root_file = tmp_path / "AGENTS.md"
    imported = nested / "AGENTS.md"
    root_file.write_text("Before\n@nested/AGENTS.md\nAfter", encoding="utf-8")
    imported.write_text("Imported guidance", encoding="utf-8")
    with pytest.raises(ValueError, match="grant"):
        load_project_instructions(root=tmp_path, cwd=nested, allow_imports=True)
    result = load_project_instructions(
        root=tmp_path, cwd=nested, allow_imports=True, import_files=(imported,)
    )
    assert result.instructions == "Before\nImported guidance\nAfter"
    assert [source.path for source in result.sources] == [root_file, imported]
    assert result.sources[1].source == "import"
    assert result.sources[1].imported_from == root_file
    assert result.sources[0].sha256 == hashlib.sha256(root_file.read_bytes()).hexdigest()


def test_cycle_and_import_budget(tmp_path):
    first = tmp_path / "AGENTS.md"
    second = tmp_path / "second"
    first.write_text("@second", encoding="utf-8")
    second.write_text("@AGENTS.md", encoding="utf-8")
    with pytest.raises(ValueError, match="cycle"):
        load_project_instructions(
            root=tmp_path, cwd=tmp_path, allow_imports=True, import_files=(first, second)
        )
    second.write_text("x" * 50, encoding="utf-8")
    with pytest.raises(ValueError, match="byte budget"):
        load_project_instructions(
            root=tmp_path,
            cwd=tmp_path,
            allow_imports=True,
            import_files=(first, second),
            max_bytes=20,
        )


@pytest.mark.parametrize("target", ["../secret", "/absolute", "~/secret"])
def test_imports_cannot_expand_authority(tmp_path, target):
    (tmp_path / "AGENTS.md").write_text(f"@{target}", encoding="utf-8")
    with pytest.raises(ValueError):
        load_project_instructions(root=tmp_path, cwd=tmp_path, allow_imports=True)


@pytest.mark.parametrize("name", ["../AGENTS.md", "/AGENTS.md", "nested/AGENTS.md", "..", ""])
def test_reject_non_basename_guidance_names(tmp_path, name):
    with pytest.raises(ValueError, match="filename"):
        load_project_instructions(root=tmp_path, cwd=tmp_path, filenames=(name,))


def test_reject_outside_cwd_and_relative_roots(tmp_path):
    with pytest.raises(ValueError, match="under root"):
        load_project_instructions(root=tmp_path / "root", cwd=tmp_path)
    with pytest.raises(ValueError, match="absolute"):
        load_project_instructions(root=Path("."), cwd=tmp_path)


def test_symlink_files_and_parent_directories_are_rejected(tmp_path):
    secret = tmp_path / "secret"
    secret.write_text("Synthetic private text", encoding="utf-8")
    project = tmp_path / "project"
    project.mkdir()
    (project / "AGENTS.md").symlink_to(secret)
    with pytest.raises(OSError):
        load_project_instructions(root=project, cwd=project)
    alias = tmp_path / "alias"
    alias.symlink_to(project, target_is_directory=True)
    with pytest.raises(OSError):
        load_project_instructions(root=alias, cwd=alias)


def test_import_symlinks_hardlinks_and_non_regular_files(tmp_path):
    guidance = tmp_path / "AGENTS.md"
    target = tmp_path / "target"
    target.write_text("Synthetic private text", encoding="utf-8")
    guidance.write_text("@imported", encoding="utf-8")
    imported = tmp_path / "imported"
    imported.symlink_to(target)
    with pytest.raises(OSError):
        load_project_instructions(
            root=tmp_path, cwd=tmp_path, allow_imports=True, import_files=(imported,)
        )
    imported.unlink()
    os.link(target, imported)
    with pytest.raises(ValueError, match="regular.*single-link"):
        load_project_instructions(
            root=tmp_path, cwd=tmp_path, allow_imports=True, import_files=(imported,)
        )
    imported.unlink()
    os.mkfifo(imported)
    with pytest.raises(ValueError, match="regular.*single-link"):
        load_project_instructions(
            root=tmp_path, cwd=tmp_path, allow_imports=True, import_files=(imported,)
        )


def test_missing_explicit_user_file_and_invalid_utf8_fail(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_project_instructions(root=tmp_path, cwd=tmp_path, user_file=tmp_path / "missing")
    (tmp_path / "AGENTS.md").write_bytes(b"\xff")
    with pytest.raises(UnicodeDecodeError):
        load_project_instructions(root=tmp_path, cwd=tmp_path)


def test_deep_import_chain_is_bounded(tmp_path):
    files = [tmp_path / "AGENTS.md"] + [tmp_path / f"guide{i}" for i in range(70)]
    for current, following in zip(files, files[1:]):
        current.write_text(f"@{following.name}", encoding="utf-8")
    files[-1].write_text("End", encoding="utf-8")
    with pytest.raises(ValueError, match="depth"):
        load_project_instructions(
            root=tmp_path, cwd=tmp_path, allow_imports=True, import_files=tuple(files)
        )


def test_installed_request_without_native_workspace_contains_each_source_once(
    mock_model, workspace
):
    (workspace / "AGENTS.md").write_text("Unique root guidance", encoding="utf-8")
    nested = workspace / "nested"
    nested.mkdir()
    (nested / "AGENTS.md").write_text("Unique nested guidance", encoding="utf-8")
    mock_model.reply("Without discovery")
    mock_model.reply("With discovery")
    user_file = workspace.parent / "user-guidance"
    user_file.write_text("Unique explicit user guidance", encoding="utf-8")
    imported = workspace / "detail"
    imported.write_text("Unique imported guidance", encoding="utf-8")
    (workspace / "AGENTS.md").write_text("Unique root guidance\n@detail", encoding="utf-8")
    result = load_project_instructions(
        root=workspace,
        cwd=nested,
        user_file=user_file,
        allow_imports=True,
        import_files=(imported,),
    )

    async def run():
        await Agent(model="test-model").run("Check", environment=None)
        await Agent(model="test-model", instructions=result.instructions).run(
            "Check", environment=None
        )

    asyncio.run(run())
    for marker in (
        "Unique explicit user guidance",
        "Unique root guidance",
        "Unique imported guidance",
        "Unique nested guidance",
    ):
        assert marker not in str(mock_model.requests[0])
        assert str(mock_model.requests[1]).count(marker) == 1


def test_installed_workspace_discovery_cannot_be_disabled_by_this_utility(mock_model, workspace):
    # A workspace enables the engine's own discovery of project guidance.
    marker = "Unique native discovery guidance"
    (workspace / "AGENTS.md").write_text(marker, encoding="utf-8")
    snapshot = load_project_instructions(root=workspace, cwd=workspace)
    mock_model.reply("Native discovery")
    mock_model.reply("Duplicate discovery")

    async def run():
        await Agent(model="test-model").run("Check", workspace=workspace)
        await Agent(model="test-model", instructions=snapshot.instructions).run(
            "Check", workspace=workspace
        )

    asyncio.run(run())
    assert str(mock_model.requests[0]).count(marker) == 1
    assert str(mock_model.requests[1]).count(marker) == 2
