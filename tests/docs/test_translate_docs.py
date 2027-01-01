from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT_PATH = Path(__file__).resolve().parents[2] / "docs" / "scripts" / "translate_docs.py"

SOURCE = """# Agents

## Dynamic instructions

Text.

## Example

```python
# not a heading
```

## Example
"""

TRANSLATED = """# エージェント

## 動的な指示

本文。

## 例

```python
# not a heading
```

## 例
"""


@pytest.fixture
def translate_docs(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_MODEL", raising=False)
    spec = importlib.util.spec_from_file_location("translate_docs", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_translated_headings_carry_the_english_ids(translate_docs: ModuleType) -> None:
    result = translate_docs.preserve_heading_anchors(SOURCE, TRANSLATED)

    assert "## 動的な指示 {#dynamic-instructions}\n" in result
    assert "## 例 {#example}\n" in result
    assert "## 例 {#example_1}\n" in result
    # The H1 is left for mkdocs to read the page title from.
    assert result.startswith("# エージェント\n")
    # A comment inside a fenced block is not a heading.
    assert "# not a heading\n" in result
    assert "# not a heading {#" not in result


def test_heading_ids_come_from_the_rendered_english_headings(translate_docs: ModuleType) -> None:
    source = (
        "## Using `Agent` with [tools](tools.md)\n\n"
        "## [API][ref]\n\n"
        "## A &amp; B\n\n"
        "## <code>run</code> loop\n\n"
        "[ref]: https://example.com\n"
    )
    translated = "## `Agent` とツール\n\n## API\n\n## A と B\n\n## 実行ループ\n"

    result = translate_docs.preserve_heading_anchors(source, translated)

    assert result == (
        "## `Agent` とツール {#using-agent-with-tools}\n\n"
        "## API {#api}\n\n"
        "## A と B {#a-b}\n\n"
        "## 実行ループ {#run-loop}\n"
    )


def test_preserve_heading_anchors_is_idempotent(translate_docs: ModuleType) -> None:
    once = translate_docs.preserve_heading_anchors(SOURCE, TRANSLATED)

    assert translate_docs.preserve_heading_anchors(SOURCE, once) == once


def test_an_id_written_earlier_follows_the_english_heading(translate_docs: ModuleType) -> None:
    result = translate_docs.preserve_heading_anchors("## Alpha\n", "## アルファ {#old}\n")

    assert result == "## アルファ {#alpha}\n"


def test_mismatched_headings_are_left_alone(translate_docs: ModuleType) -> None:
    missing_one_heading = TRANSLATED.replace("\n## 例\n", "\n", 1)

    result = translate_docs.preserve_heading_anchors(SOURCE, missing_one_heading)

    assert result == missing_one_heading


def test_an_english_setext_heading_still_yields_its_id(translate_docs: ModuleType) -> None:
    # The English side goes through the parser, so setext is just another heading there.
    source = "Alpha\n-----\n\n## Beta\n"
    translated = "## アルファ\n\n## ベータ\n"

    result = translate_docs.preserve_heading_anchors(source, translated)

    assert result == "## アルファ {#alpha}\n\n## ベータ {#beta}\n"


def test_a_setext_heading_in_the_translation_is_outside_the_contract(
    translate_docs: ModuleType,
) -> None:
    source = "## Alpha\n\n## Beta\n"
    translated = "アルファ\n-----\n\n## ベータ\n"

    assert translate_docs.preserve_heading_anchors(source, translated) == translated


def test_a_heading_with_its_own_attribute_list_is_not_rewritten(translate_docs: ModuleType) -> None:
    source = "## Alpha\n\n## Beta\n"
    translated = "## アルファ {.lead}\n\n## ベータ\n"

    assert translate_docs.preserve_heading_anchors(source, translated) == translated


def test_translate_file_keeps_link_destinations_with_their_translated_labels(
    translate_docs: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "index.md"
    target = tmp_path / "zh.md"
    source.write_text(
        "See [History](#history) and [Resume `RunState`](../results.md#resume).\n\n"
        "## History\n\n![Graph](./assets/graph.png)\n",
        encoding="utf-8",
    )

    # Simulate a translator that also translates any visible fragment identifiers.
    def translate_chunk(chunk: str, instructions: str) -> str:
        return (
            chunk.replace("History", "历史记录")
            .replace("Resume", "恢复")
            .replace("#history", "#历史记录")
            .replace("#resume", "#恢复")
            .replace("./assets/", "../assets/")
        )

    monkeypatch.setattr(translate_docs, "translate_chunk", translate_chunk)
    translate_docs.translate_file(str(source), str(target), "zh")

    result = target.read_text(encoding="utf-8")
    assert "[历史记录](#history)" in result
    assert "[恢复 `RunState`](../results.md#resume)" in result
    assert "## 历史记录 {#history}" in result
    assert "![Graph](../assets/graph.png)" in result


def test_translate_file_rejects_changed_link_destinations_before_writing(
    translate_docs: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "index.md"
    target = tmp_path / "ja.md"
    source.write_text("[History](#history)", encoding="utf-8")
    target.write_text("Previous translation", encoding="utf-8")

    # Keep the original placeholder but change the destination around it.
    monkeypatch.setattr(
        translate_docs, "translate_chunk", lambda chunk, instructions: chunk.replace(")", "-new)")
    )
    with pytest.raises(ValueError, match="Protected Markdown changed.*LINK_DEST_T0_0000") as exc:
        translate_docs.translate_file(str(source), str(target), "ja")
    assert "-new" not in str(exc.value)
    assert target.read_text(encoding="utf-8") == "Previous translation"


def test_translate_file_retries_a_reference_link_joined_to_a_parenthetical(
    translate_docs: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "index.md"
    target = tmp_path / "ko.md"
    source.write_text(
        "See [History](#history).\n\n[`option`][agents.option] (default `False`).",
        encoding="utf-8",
    )
    prompts: list[str] = []

    def translate_chunk(chunk: str, instructions: str) -> str:
        prompts.append(instructions)
        # Losing just the space creates a new destination despite preserving every placeholder.
        if len(prompts) == 1:
            return chunk.replace("] (default", "](private-value")
        return chunk.replace("default", "기본값")

    monkeypatch.setattr(translate_docs, "translate_chunk", translate_chunk)
    translate_docs.translate_file(str(source), str(target), "ko")

    assert len(prompts) == 2
    assert "[label][reference] (default value)" in prompts[0]
    assert "unexpected link destination on translated line 3" in prompts[1]
    assert "Keep a space between [label][reference] and (details)" in prompts[1]
    assert "private-value" not in prompts[1]
    assert target.read_text(encoding="utf-8").endswith(
        "See [History](#history).\n\n[`option`][agents.option] (기본값 `False`)."
    )


def test_translate_file_reports_each_failed_check_without_writing(
    translate_docs: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "index.md"
    target = tmp_path / "ko.md"
    source.write_text("Use `run`.\n\n```python\nrun()\n```", encoding="utf-8")
    responses = iter(
        [
            "CODE_BLOCK_T0_000",
            "Use `INLINE_CODE_T0_0000` and `private-value`.\n\nCODE_BLOCK_T0_000",
            "Use `INLINE_CODE_T0_0000`.\n\n    CODE_BLOCK_T0_000",
        ]
    )
    monkeypatch.setattr(translate_docs, "translate_chunk", lambda *_: next(responses))

    with pytest.raises(ValueError, match="Protected Markdown changed") as exc:
        translate_docs.translate_file(str(source), str(target), "ko")

    message = str(exc.value)
    assert "attempt 1: expected `INLINE_CODE_T0_0000` exactly once, found 0" in message
    assert "attempt 2: restored inline code spans changed" in message
    assert "attempt 3: restored fenced code blocks changed" in message
    assert "private-value" not in message
    assert not target.exists()


def test_ref_pages_are_skipped_with_windows_separators(
    translate_docs: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    translated: list[tuple[str, str, str]] = []
    monkeypatch.setattr(translate_docs.os.path, "relpath", lambda *_args: r"ref\voice\model.md")
    monkeypatch.setattr(translate_docs.os, "makedirs", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        translate_docs,
        "translate_file",
        lambda file_path, target_path, lang_code: translated.append(
            (file_path, target_path, lang_code)
        ),
    )

    translate_docs.translate_single_source_file(
        r"docs\ref\voice\model.md",
        check_translation_outdated=False,
    )

    assert translated == []


@pytest.mark.parametrize("file_count", [1, 6, 7])
def test_main_surfaces_directory_translation_failures(
    translate_docs: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    file_count: int,
) -> None:
    source = tmp_path / "docs"
    source.mkdir()
    monkeypatch.chdir(tmp_path)
    for index in range(file_count):
        (source / f"page{index}.md").write_text(f"Page {index}", encoding="utf-8")
    file_names = [f"page{index}.md" for index in range(file_count)]
    # Fix discovery order so the failing page follows the earlier full batch.
    monkeypatch.setattr(translate_docs.os, "walk", lambda path: [(path, [], file_names)])
    failing_content = f"Page {file_count - 1}"

    # Replace only the remote translation boundary while exercising the CLI and real files.
    def translate_chunk(chunk: str, instructions: str) -> str:
        if chunk == failing_content:
            raise RuntimeError("Translation request failed")
        return chunk

    monkeypatch.setattr(translate_docs, "source_dir", "docs")
    monkeypatch.setattr(translate_docs, "languages", {"ja": "Japanese"})
    monkeypatch.setattr(translate_docs, "translate_chunk", translate_chunk)
    monkeypatch.setattr(sys, "argv", [str(SCRIPT_PATH), "--mode", "full"])

    with pytest.raises(RuntimeError, match="Translation request failed"):
        translate_docs.main()

    assert "Translation completed." not in capsys.readouterr().out


@pytest.mark.parametrize("file_count", [0, 1, 6, 7])
def test_main_completes_directory_translations(
    translate_docs: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    file_count: int,
) -> None:
    source = tmp_path / "docs"
    source.mkdir()
    monkeypatch.chdir(tmp_path)
    for index in range(file_count):
        (source / f"page{index}.md").write_text(f"Page {index}", encoding="utf-8")

    monkeypatch.setattr(translate_docs, "source_dir", "docs")
    monkeypatch.setattr(translate_docs, "languages", {"ja": "Japanese"})
    # Return a deterministic translation without making requests.
    monkeypatch.setattr(
        translate_docs, "translate_chunk", lambda chunk, instructions: f"訳 {chunk}"
    )
    monkeypatch.setattr(sys, "argv", [str(SCRIPT_PATH), "--mode", "full"])

    translate_docs.main()

    assert "Translation completed." in capsys.readouterr().out
    for index in range(file_count):
        assert (source / "ja" / f"page{index}.md").read_text(encoding="utf-8") == (
            translate_docs.SEARCH_EXCLUSION + f"訳 Page {index}"
        )


def test_check_models_is_read_only_and_counts_exact_ids(
    translate_docs: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", [str(SCRIPT_PATH), "--mode", "check-models"])
    source = Path("docs/guide.md")
    source.parent.mkdir()
    source.write_text(
        "`openai/gpt-6.2-sol` and `gpt-6.2-sol` with `computer-use-preview`", encoding="utf-8"
    )
    target = Path("docs/ko/guide.md")
    target.parent.mkdir()
    target.write_text("`gpt-6.2-sol` and `gpt-6.2-sol-2026-01-01`", encoding="utf-8")
    ja = Path("docs/ja/guide.md")
    ja.parent.mkdir()
    ja.write_text(
        "## Models {#gpt-5-models}\n`gpt-6.2-sol` `openai/gpt-6.2-sol` `computer-use-preview`",
        encoding="utf-8",
    )
    before = {p: p.read_bytes() for p in Path("docs").rglob("*.md")}

    translate_docs.main()

    warnings = capsys.readouterr().out.splitlines()
    assert len(warnings) == 1
    assert str(target) in warnings[0]
    assert "'computer-use-preview': 1" in warnings[0]
    assert "'gpt-6.2-sol': 1" in warnings[0]
    assert "'gpt-6.2-sol-2026-01-01': 1" in warnings[0]
    assert {p: p.read_bytes() for p in Path("docs").rglob("*.md")} == before


@pytest.mark.parametrize(
    ("link", "oversized_source"),
    [
        ("docs/.guide.md", False),
        ("docs/ja/.guide.md", False),
        ("docs/ja", False),
        ("docs", False),
        ("docs/ja/.guide.md", True),
    ],
)
def test_check_models_rejects_linked_pages(
    translate_docs: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    link: str,
    oversized_source: bool,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", [str(SCRIPT_PATH), "--mode", "check-models"])
    external = tmp_path / "outside"
    external.mkdir()
    page = external / ".guide.md"
    page.write_bytes(b"\xff")
    path = Path(link)
    path.parent.mkdir(parents=True, exist_ok=True)
    if link.startswith("docs/ja"):
        Path("docs/.guide.md").write_bytes(
            b"x" * (1024 * 1024 + 1) if oversized_source else b"gpt-5"
        )
    directory = path.suffix != ".md"
    try:
        path.symlink_to(external if directory else page, target_is_directory=directory)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Creating symlinks requires elevated privileges on Windows.")
        raise

    with pytest.raises(SystemExit, match="Unsafe documentation path"):
        translate_docs.main()


def test_check_models_rejects_non_regular_pages(
    translate_docs: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", [str(SCRIPT_PATH), "--mode", "check-models"])
    Path("docs/guide.md").mkdir(parents=True)

    with pytest.raises(SystemExit, match="Unsafe documentation path"):
        translate_docs.main()


@pytest.mark.parametrize("oversized", ["docs/guide.md", "docs/ja/guide.md"])
def test_check_models_warns_without_comparing_partial_pages(
    translate_docs: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    oversized: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", [str(SCRIPT_PATH), "--mode", "check-models"])
    Path("docs/ja").mkdir(parents=True)
    for page in ("docs/guide.md", "docs/ja/guide.md"):
        Path(page).write_bytes(b"x" * (1024 * 1024) + b"\xff" if page == oversized else b"gpt-5")

    translate_docs.main()

    warnings = capsys.readouterr().out.splitlines()
    assert len(warnings) == 1
    assert warnings[0].startswith("::warning::Skipping model check")
    assert str(Path(oversized)) in warnings[0]


@pytest.mark.parametrize("older", [True, False])
def test_only_changes_checks_each_locale(
    translate_docs: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    older: bool,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", [str(SCRIPT_PATH), "--file", "guide.md"])
    monkeypatch.setattr(
        translate_docs,
        "git_last_commit_timestamp",
        lambda path: 1 if older and "ko" in Path(path).parts else 2,
    )
    monkeypatch.setattr(translate_docs, "translate_chunk", lambda text, _: f"New {text}")
    for lang in ("", "ja", "ko"):
        page = Path("docs", lang, "guide.md")
        page.parent.mkdir(exist_ok=True)
        model = "gpt-5-nano" if lang == "ko" and not older else "gpt-6.2-sol"
        page.write_text(f"`{model}`", encoding="utf-8")

    translate_docs.main()

    assert Path("docs/ja/guide.md").read_text(encoding="utf-8") == "`gpt-6.2-sol`"
    for lang in ("ko", "zh"):
        assert (
            Path("docs", lang, "guide.md").read_text(encoding="utf-8").endswith("New `gpt-6.2-sol`")
        )


def test_default_translator_uses_sol_without_temperature(
    translate_docs: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import Mock

    client = Mock()
    client.responses.create.return_value.output_text = "文書"
    monkeypatch.setattr(translate_docs, "translation_client", lambda: client)
    assert translate_docs.translate_chunk("Docs", "Translate") == "文書"
    request = client.responses.create.call_args.kwargs
    assert request["model"] == "gpt-6.2-sol"
    assert request["reasoning"] == {"effort": "medium"}
    assert "temperature" not in request
