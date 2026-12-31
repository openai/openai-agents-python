"""Tests for the V4A diff helper."""

from __future__ import annotations

from importlib import import_module
from unittest.mock import patch

import pytest

from agents import apply_diff
from agents.apply_diff import _LineIndex, _SourceLines


def _apply_counting_tail_reads(source: str, diff: str, tail: str) -> tuple[str, int]:
    # Instrument the original text to measure search work independently of elapsed time.
    position = source.split("\n").index(tail)
    reads = 0

    class CountingLines(_SourceLines):
        def __getitem__(self, row: int) -> str:
            nonlocal reads
            if row == position:
                reads += 1
            return super().__getitem__(row)

        def span(self, start: int, stop: int) -> str:
            nonlocal reads
            if start <= position < stop:
                reads += 1
            return super().span(start, stop)

    with patch.object(import_module("agents.apply_diff"), "_SourceLines", CountingLines):
        result = apply_diff(source, diff)
    return result, reads


def test_reused_anchor_insertions_do_not_rescan_the_tail() -> None:
    result, reads = _apply_counting_tail_reads("root\ntail\n", "@@ root\n+x\n" * 32, "tail")
    assert result == "root\n" + "x\n" * 32 + "tail\n"
    assert 0 < reads <= 3


def test_reused_anchor_bounds_cached_positions_in_a_blank_suffix() -> None:
    diff = "@@ root\n-a\n+A\n@@ root\n \n+x"
    source = "root\na\n" + "\n" * 8192
    assert apply_diff(source, diff) == "root\nA\n\nx\n" + "\n" * 8191

    # The returned text cannot expose how many offsets the unsuccessful header search retained.
    index = _LineIndex(_SourceLines(source), diff.split("\n"), str.strip)
    assert index.find("root", 2) == -1
    assert len(index.positions[""]) <= 16

    # A blank context beyond the cached prefix still competes with the first match.
    with pytest.raises(ValueError, match="Ambiguous anchor"):
        apply_diff(source + "root\n\n", diff)


def test_repeated_anchor_beyond_cached_positions_still_competes() -> None:
    # The advisory header makes the parser search the entire file before editing setup.
    source = "group\n" * 128 + "setup\nb\ngroup\nb\n"
    diff = "@@ missing\n-setup\n+SETUP\n@@ group\n-b\n+B"
    with pytest.raises(ValueError, match="Ambiguous anchor"):
        apply_diff(source, diff)


@pytest.mark.parametrize(
    ("later", "ending"), [("", ""), ("group\n", ""), ("group\n", "*** End of File\n")]
)
def test_repeated_edits_skip_previously_searched_ranges(later: str, ending: str) -> None:
    prefix = "group\n" * 16 + "setup\n"
    tail = "gap\n" + later + "tail\nx\ny\n"
    source = prefix + "x\n" * 128 + tail
    diff = "@@ setup\n+start\n" + ("@@ group\n x\n-x\n+X\n" + ending) * 64

    for marker in ("gap", "tail"):
        result, reads = _apply_counting_tail_reads(source, diff, marker)
        assert result == prefix + "start\n" + "x\nX\n" * 64 + tail
        assert 0 < reads <= 4


@pytest.mark.parametrize("copies", [1, 2])
def test_reversed_headers_do_not_rescan_a_shared_tail(copies: int) -> None:
    headers = [f"group{i}\n" for i in range(32)]
    prefix = "".join(headers) * 15 + "setup\n"
    tail = "gap\n" + "".join(reversed(headers)) * copies + "before\nx\ntail\nx\ny\n"
    source = prefix + "x\nx\n" * len(headers) + tail
    diff = "@@ setup\n+start\n" + "".join(f"@@ {header} x\n-x\n+X\n" for header in headers)

    for marker in ("gap", "before", "tail"):
        result, reads = _apply_counting_tail_reads(source, diff, marker)
        assert result == prefix + "start\n" + "x\nX\n" * len(headers) + tail
        assert 0 < reads <= 4


@pytest.mark.parametrize("copies", [1, 2])
def test_indexed_contexts_skip_gaps_even_when_the_index_fills(copies: int) -> None:
    keys = [f"k{i}\n" for i in range(16)]
    names = "".join(keys)
    prefix = "group\n" + names * 13 + "setup\n"
    # Occurrence 16 follows the gap. An extra copy puts the same key past the cap.
    tail = "group\n" + names + "gap\n" + names * copies + "other\nend\n"
    source = prefix + "".join(key + "end\n" for key in keys) + tail
    diff = "@@ setup\n+start\n" + "".join(f"@@ group\n {key}-end\n+END\n" for key in keys)

    result, reads = _apply_counting_tail_reads(source, diff, "gap")
    assert result == prefix + "start\n" + "".join(key + "END\n" for key in keys) + tail
    assert 0 < reads <= 4
    with pytest.raises(ValueError, match="Ambiguous anchor"):
        apply_diff(source.replace("other\n", ""), diff)


def test_alternating_edits_reuse_searches_with_the_same_first_line() -> None:
    prefix = "a\nb\nsetup\n"
    tail = "a\ngap\nx\nz\nb\nother\nx\nz\ny\n"
    source = prefix + "x\nx\nx\ny\n" * 16 + tail
    diff = "@@ setup\n+!\n" + "@@ a\n x\n-x\n+X\n@@ b\n x\n-y\n+Y\n" * 16

    result, reads = _apply_counting_tail_reads(source, diff, "gap")
    assert result == prefix + "!\n" + "x\nX\nx\nY\n" * 16 + tail
    assert 0 < reads <= 4


def test_earlier_searches_do_not_recheck_overlapping_context() -> None:
    # The headers are distinct, but each can start a context after stripping.
    headers = [" " * n + "x\n" for n in range(2, 18)]
    prefix = "".join(headers) + "setup\n"
    marker = " " * 128 + "stop"
    tail = "".join(reversed(headers)) + marker + "\n" + " x\n" * 13
    source = prefix + " x\n" * 16 * len(headers) + tail
    hunk = " x\n" * 15 + "-x\n+X\n"
    diff = "@@ setup\n+start\n" + "".join(f"@@ {header}{hunk}" for header in headers)

    result, reads = _apply_counting_tail_reads(source, diff, marker)
    assert result == prefix + "start\n" + (" x\n" * 15 + "X\n") * len(headers) + tail
    assert 0 < reads <= 4


def test_a_competitor_can_cross_a_previously_searched_boundary() -> None:
    # The first alternate search starts just after "far". The second must
    # still find a whitespace-tolerant match starting on that line.
    prefix = "near\n" * 16 + "far\n" * 16 + "x\n" * 16 + "setup\n"
    source = prefix + "far \nx\nfar \nx\nnear\nfar\nx\nnear\nx\ny\n"
    diff = "@@ setup\n+start\n@@ far\n far\t\n-x\n+1\n@@ near\n far\t\n-x\n+2\n"
    with pytest.raises(ValueError, match="Ambiguous anchor"):
        apply_diff(source, diff)


def test_repetitive_competing_context_preserves_ambiguity_without_rescanning() -> None:
    block = "x\n" * 64
    tail = "group\n" + "x\n" * 63 + "gap\n" + "x\n" * 63
    source = "group\na\n" + block + tail
    diff = "@@ group\n-a\n+A\n@@ group\n" + " x\n" * 63 + "-x\n+X\n"

    result, reads = _apply_counting_tail_reads(source, diff, "gap")
    assert result == "group\nA\n" + "x\n" * 63 + "X\n" + tail
    assert 0 < reads <= 4
    with pytest.raises(ValueError, match="Ambiguous anchor"):
        apply_diff(source + "x\n", diff)


def test_reused_anchor_with_distinct_contexts_does_not_rescan_later_blocks() -> None:
    rows = ["a", "a", "b", "c", "d", "e", "f", "g"]
    tail = "  child\nbegin\nother\nend\n"
    source = "  child\n" + "".join(f"begin\n{row}\nend\n" for row in rows) + tail
    diff = "".join(f"@@ child\n begin\n-{row}\n+updated\n end\n" for row in rows)
    result, reads = _apply_counting_tail_reads(source, diff, "other")
    assert result == "  child\n" + "begin\nupdated\nend\n" * len(rows) + tail
    assert 0 < reads <= 5


def test_competing_anchor_checks_full_context_and_respects_eof() -> None:
    diff = "@@ group\n-a\n+A\n@@ group\n begin\n-b\n+B\n end"
    prefix = "group\na\nbegin\nb\nend\ngroup\nbegin\nc\nend\nbegin\nb\nother\n"
    assert (
        apply_diff(prefix, diff)
        == "group\nA\nbegin\nB\nend\ngroup\nbegin\nc\nend\nbegin\nb\nother\n"
    )
    source = prefix + "begin\nb\nend\n"
    with pytest.raises(ValueError, match="Ambiguous anchor"):
        apply_diff(source, diff)
    assert apply_diff(source, diff + "\n*** End of File") == (
        "group\nA\nbegin\nb\nend\ngroup\nbegin\nc\nend\nbegin\nb\nother\nbegin\nB\nend\n"
    )


def test_named_child_narrows_a_repeated_parent_anchor() -> None:
    source = "group\na\nchild\nb\ngroup\nb\n"
    diff = "@@ group\n-a\n+A\n@@ group\n@@ child\n-b\n+B"
    assert apply_diff(source, diff) == "group\nA\nchild\nB\ngroup\nb\n"


def test_ambiguous_eof_fallback_precedes_invalid_later_section() -> None:
    source = "group\nbegin\na\na\ngroup\nbegin\na\nend\n"
    diff = "@@ group\n begin\n-a\n+A\n@@ group\n-a \n+B\n*** End of File\n@@\ninvalid"
    with pytest.raises(ValueError, match="Ambiguous anchor"):
        apply_diff(source, diff)


def test_exact_anchor_precedes_trimmed_competitors() -> None:
    source = "  group\na\nb\ngroup\nb\n"
    first = "@@\n-a\n+A\n"
    assert apply_diff(source, first + "@@ group\n-b\n+B") == "  group\nA\nb\ngroup\nB\n"
    with pytest.raises(ValueError, match="Ambiguous anchor"):
        apply_diff(source, first + "@@  group\n-b\n+B")


def test_competing_anchors_use_their_own_search_ranges() -> None:
    source = "first\nsecond\nsetup\na\nb\nc\nfirst\nc\nsecond\nend"
    first = "@@ setup\n-a\n+A\n"
    assert apply_diff(source, first + "@@ first\n-b\n+B\n@@ second\n-c\n+C") == (
        "first\nsecond\nsetup\nA\nB\nC\nfirst\nc\nsecond\nend"
    )
    with pytest.raises(ValueError, match="Ambiguous anchor"):
        apply_diff(source, first + "@@ second\n-b\n+B\n@@ first\n-c\n+C")


def test_apply_diff_with_floating_hunk_adds_lines() -> None:
    diff = "\n".join(["@@", "+hello", "+world"])  # no trailing newline
    assert apply_diff("", diff) == "hello\nworld\n"


def test_apply_diff_with_empty_input_and_crlf_diff_preserves_crlf() -> None:
    diff = "\r\n".join(["@@", "+hello", "+world"])
    assert apply_diff("", diff) == "hello\r\nworld\r\n"


def test_apply_diff_create_mode_requires_plus_prefix() -> None:
    diff = "plain line"
    with pytest.raises(ValueError):
        apply_diff("", diff, mode="create")


def test_apply_diff_create_mode_preserves_trailing_newline() -> None:
    diff = "\n".join(["+hello", "+world", "+"])
    assert apply_diff("", diff, mode="create") == "hello\nworld\n"


def test_apply_diff_applies_contextual_replacement() -> None:
    input_text = "line1\nline2\nline3\n"
    diff = "\n".join(["@@ line1", "-line2", "+updated", " line3"])
    assert apply_diff(input_text, diff) == "line1\nupdated\nline3\n"


def test_apply_diff_applies_stacked_anchors_from_the_tool_description() -> None:
    """The worked example the apply_patch tool description gives the model."""
    input_text = (
        "\n".join(
            [
                "class BaseClass",
                "    def search():",
                "        pass",
                "",
                "class Subclass",
                "    def search():",
                "        pass",
            ]
        )
        + "\n"
    )
    diff = "\n".join(
        [
            "@@ class BaseClass",
            "@@     def search():",
            "-        pass",
            "+        raise NotImplementedError()",
            "",
            "@@ class Subclass",
            "@@     def search():",
            "-        pass",
            "+        raise NotImplementedError()",
        ]
    )

    assert (
        apply_diff(input_text, diff)
        == "\n".join(
            [
                "class BaseClass",
                "    def search():",
                "        raise NotImplementedError()",
                "",
                "class Subclass",
                "    def search():",
                "        raise NotImplementedError()",
            ]
        )
        + "\n"
    )


def test_apply_diff_reuses_a_prior_parent_anchor_across_stacked_hunks() -> None:
    input_text = (
        "\n".join(
            [
                "class Target",
                "    def first():",
                "        pass",
                "",
                "    def second():",
                "        pass",
            ]
        )
        + "\n"
    )
    diff = "\n".join(
        [
            "@@ class Target",
            "@@     def first():",
            "-        pass",
            "+        return 1",
            "@@ class Target",
            "@@     def second():",
            "-        pass",
            "+        return 2",
        ]
    )

    assert apply_diff(input_text, diff) == (
        "\n".join(
            [
                "class Target",
                "    def first():",
                "        return 1",
                "",
                "    def second():",
                "        return 2",
            ]
        )
        + "\n"
    )


def test_apply_diff_stacked_anchors_narrow_to_the_named_block() -> None:
    """The second anchor skips an earlier matching body inside the selected class."""
    input_text = (
        "\n".join(
            [
                "class First",
                "    def target():",
                "        return 0",
                "",
                "class Second",
                "    def helper():",
                "        pass",
                "",
                "    def target():",
                "        pass",
            ]
        )
        + "\n"
    )
    diff = "\n".join(
        [
            "@@ class Second",
            "@@     def target():",
            "-        pass",
            "+        return 1",
        ]
    )

    assert (
        apply_diff(input_text, diff)
        == "\n".join(
            [
                "class First",
                "    def target():",
                "        return 0",
                "",
                "class Second",
                "    def helper():",
                "        pass",
                "",
                "    def target():",
                "        return 1",
            ]
        )
        + "\n"
    )


def test_apply_diff_rejects_ambiguous_repeated_anchor_between_hunks() -> None:
    source = (
        "def run():\n    return 1\n"
        "def setup():\n    return 2\n"
        "def other():\n    return 1\n"
        "def run():\n    return 1\n"
    )
    first = "@@ def setup():\n-    return 2\n+    return 3\n"
    change = "-    return 1\n+    return 4"

    with pytest.raises(ValueError, match="Ambiguous anchor"):
        apply_diff(source, first + "@@ def run():\n" + change)

    # Including the declaration in the context identifies the intended function.
    assert apply_diff(source, first + "@@\n def run():\n" + change) == (
        "def run():\n    return 1\n"
        "def setup():\n    return 3\n"
        "def other():\n    return 1\n"
        "def run():\n    return 4\n"
    )


@pytest.mark.parametrize("later", ["c", "  b"], ids=["no-match", "weaker-match"])
def test_apply_diff_reuses_prior_anchor_when_its_context_is_stronger(later: str) -> None:
    source = f"group\na\nb\ngroup\n{later}"
    diff = "@@ group\n-a\n+A\n@@ group\n-b\n+B"
    assert apply_diff(source, diff) == f"group\nA\nB\ngroup\n{later}"


def test_apply_diff_single_anchor_stays_advisory_when_unmatched() -> None:
    """A single unmatched anchor keeps its established context fallback."""
    input_text = "a\nb\n"
    diff = "\n".join(["@@ nope", "-b", "+B"])

    assert apply_diff(input_text, diff) == "a\nB\n"


def test_apply_diff_rejects_partially_matched_stacked_anchors() -> None:
    input_text = (
        "\n".join(
            [
                "class Target",
                "    def helper():",
                "        pass",
                "",
                "    def desired():",
                "        return 1",
            ]
        )
        + "\n"
    )
    diff = "\n".join(
        [
            "@@ class Target",
            "@@     def missing():",
            "-        pass",
            "+        return 99",
        ]
    )

    with pytest.raises(ValueError, match="Invalid Anchor"):
        apply_diff(input_text, diff)


def test_apply_diff_rejects_stacked_anchors_when_the_first_is_missing() -> None:
    input_text = "class Wrong\n    def desired():\n        pass\n"
    diff = "\n".join(
        [
            "@@ class Target",
            "@@     def desired():",
            "-        pass",
            "+        return 99",
        ]
    )

    with pytest.raises(ValueError, match="Invalid Anchor"):
        apply_diff(input_text, diff)


def test_apply_diff_rejects_a_missing_anchor_followed_by_a_bare_marker() -> None:
    input_text = "a\nb\n"
    diff = "\n".join(["@@ missing", "@@", "-b", "+B"])

    with pytest.raises(ValueError, match="Invalid Anchor"):
        apply_diff(input_text, diff)


def test_apply_diff_stacked_anchors_accept_a_trailing_bare_anchor() -> None:
    input_text = "class Only\n    def run():\n        pass\n"
    diff = "\n".join(["@@ class Only", "@@", "-        pass", "+        return 1"])

    assert apply_diff(input_text, diff) == "class Only\n    def run():\n        return 1\n"


def test_apply_diff_raises_on_context_mismatch() -> None:
    input_text = "one\ntwo\n"
    diff = "\n".join(["@@ -1,2 +1,2 @@", " x", "-two", "+2"])
    with pytest.raises(ValueError):
        apply_diff(input_text, diff)


def test_apply_diff_with_crlf_input_and_lf_diff_preserves_crlf() -> None:
    input_text = "line1\r\nline2\r\nline3\r\n"
    diff = "\n".join(["@@ line1", "-line2", "+updated", " line3"])
    assert apply_diff(input_text, diff) == "line1\r\nupdated\r\nline3\r\n"


def test_apply_diff_with_lf_input_and_crlf_diff_preserves_lf() -> None:
    input_text = "line1\nline2\nline3\n"
    diff = "\r\n".join(["@@ line1", "-line2", "+updated", " line3"])
    assert apply_diff(input_text, diff) == "line1\nupdated\nline3\n"


def test_apply_diff_with_crlf_input_and_crlf_diff_preserves_crlf() -> None:
    input_text = "line1\r\nline2\r\nline3\r\n"
    diff = "\r\n".join(["@@ line1", "-line2", "+updated", " line3"])
    assert apply_diff(input_text, diff) == "line1\r\nupdated\r\nline3\r\n"


def test_apply_diff_preserves_mixed_line_endings_on_update() -> None:
    original = "header\r\ncontext\nold\nfooter\r\n"
    diff = "@@ header\n context\n-old\n+new\n footer\n"
    assert apply_diff(original, diff) == "header\r\ncontext\nnew\nfooter\r\n"


def test_apply_diff_pairs_replacement_endings_and_uses_default_for_extra_lines() -> None:
    original = "one\r\ntwo\nlast"
    diff = "@@\n-one\n-two\n+first\n+second\n+extra\n last"
    assert apply_diff(original, diff) == "first\r\nsecond\nextra\r\nlast"


def test_apply_diff_preserves_mixed_blank_lines_across_separate_edits() -> None:
    original = "first\n\r\nremove\n\nmiddle\r\n\r\nlast\n"
    diff = "@@\n first\n \n-remove\n \n middle\n \n-last\n+updated\n"
    assert apply_diff(original, diff) == "first\n\r\n\nmiddle\r\n\r\nupdated\n"


def test_apply_diff_create_mode_preserves_crlf_newlines() -> None:
    diff = "\r\n".join(["+hello", "+world", "+"])
    assert apply_diff("", diff, mode="create") == "hello\r\nworld\r\n"


def test_apply_diff_eof_hunk_appends_without_a_blank_line() -> None:
    # Files that end in a newline must not grow a phantom blank line at EOF.
    assert apply_diff("a\nb\n", "@@\n+c\n*** End of File") == "a\nb\nc\n"
    assert apply_diff("a\nb", "@@\n+c\n*** End of File") == "a\nb\nc"


def test_apply_diff_eof_hunk_matches_the_last_context_occurrence() -> None:
    original = "x\nfoo\ny\nfoo\n"
    diff = " foo\n+added\n*** End of File"
    assert apply_diff(original, diff) == "x\nfoo\ny\nfoo\nadded\n"


def test_apply_diff_eof_hunk_preserves_crlf() -> None:
    original = "a\r\nb\r\n"
    diff = "@@\n+c\n*** End of File"
    assert apply_diff(original, diff) == "a\r\nb\r\nc\r\n"


def test_apply_diff_preserves_unicode_and_mixed_endings_across_blocks() -> None:
    # Match across a block boundary and copy multiple blocks between edits.
    prefix = "\n" * (_SourceLines._BLOCK_SIZE - len("keep\r"))
    gap = "猫🐈\r\n\n" * 8192
    source = prefix + "keep\r\n  old  \n" + gap + "last\r\n"
    diff = "@@\n keep\n-old\n+new\n+extra\n@@\n-last\n+end\n*** End of File"
    assert apply_diff(source, diff) == prefix + "keep\r\nnew\nextra\r\n" + gap + "end\r\n"


def test_apply_diff_preserves_literal_carriage_returns_at_block_edges() -> None:
    prefix = "x" * _SourceLines._BLOCK_SIZE
    source = prefix + "\r\r\nold\rvalue\nlast\r"
    assert apply_diff(source, "@@\n-old\rvalue\n+new") == prefix + "\r\r\nnew\nlast\r"


def test_apply_diff_matches_literal_cr_before_crlf_exactly() -> None:
    source = "old\r\nold\r\r\nfooter\r\n"
    assert apply_diff(source, "@@\r\n-old\r\r\n+new\r\n") == "old\r\nnew\r\nfooter\r\n"


def test_apply_diff_preserves_literal_cr_in_replacement() -> None:
    assert apply_diff("old\r\nfooter\r\n", "@@\n-old\n+new\r\r\n") == "new\r\r\nfooter\r\n"


@pytest.mark.parametrize(
    ("diff", "expected"),
    [("+value\r\r\n+", "value\r\r\n"), ("+value\r", "value\r")],
    ids=["crlf", "unterminated"],
)
def test_apply_diff_preserves_literal_cr_in_created_file(diff: str, expected: str) -> None:
    assert apply_diff("", diff, mode="create") == expected


def test_reused_anchor_does_not_repeatedly_split_competing_blocks() -> None:
    keys = [f"k{i}" for i in range(64)]
    head = "group\nsetup\n" + "".join(f"{key}\nend\n" for key in keys)
    gap = "p\n" * (_SourceLines._BLOCK_SIZE // 2)
    tail = "group\n" + "".join(f"{key}\nother\n" for key in keys)
    source = head + gap + tail + "x" * (2 * _SourceLines._BLOCK_SIZE) + "\n"
    diff = "@@ setup\n+start\n" + "".join(f"@@ group\n {key}\n-end\n+END\n" for key in keys)
    expected = source.replace("setup\n", "setup\nstart\n").replace("end\n", "END\n")
    _assert_bounded_copies(source, diff, expected, source.index("other"))


def test_alternating_eof_fallbacks_reuse_a_long_line() -> None:
    tail = "x" * (2 * _SourceLines._BLOCK_SIZE) + "\ny\n"
    source = "old\n" * 96 + tail
    diff = ("@@\n-old\n+new\n*** End of File\n@@\n-old\n-old\n+new\n+new\n*** End of File\n") * 32
    _assert_bounded_copies(source, diff, "new\n" * 96 + tail, source.index("x"))


def _assert_bounded_copies(source: str, diff: str, expected: str, marker: int) -> None:
    # Count slices containing the marker, including the final output copy.
    copies = 0

    class Text(str):
        def __getitem__(self, key):
            nonlocal copies
            if isinstance(key, slice) and marker in range(*key.indices(len(self))):
                copies += 1
            return super().__getitem__(key)

    assert apply_diff(Text(source), diff) == expected
    assert 0 < copies <= 3


def test_eof_fallback_reuses_both_blocks_of_a_failed_match() -> None:
    # The EOF probe starts on the last line of the middle block and fails on the next.
    pairs = _SourceLines._BLOCK_SIZE // len("aaa\nbbb\n")
    head = "aaa\nbbb\n" * pairs
    tail = "aaa\n" * (2 * pairs) + "xxx\n"
    diff = "@@\n-aaa\n-bbb\n+new\n*** End of File\n" * 32
    expected = "new\n" * 32 + "aaa\nbbb\n" * (pairs - 32) + tail
    _assert_bounded_copies(head + tail, diff, expected, len(head))
