"""Utility for applying V4A diffs against text inputs."""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import lru_cache
from io import StringIO
from typing import Literal

ApplyDiffMode = Literal["default", "create"]


@dataclass
class Chunk:
    orig_index: int
    del_lines: list[str]
    ins_lines: list[str]


@dataclass
class ParserState:
    lines: list[str]
    index: int = 0
    fuzz: int = 0


@dataclass
class ParsedUpdateDiff:
    chunks: list[Chunk]
    fuzz: int


@dataclass
class ReadSectionResult:
    next_context: list[str]
    section_chunks: list[Chunk]
    end_index: int
    eof: bool


END_PATCH = "*** End Patch"
END_FILE = "*** End of File"
SECTION_TERMINATORS = [
    END_PATCH,
    "*** Update File:",
    "*** Delete File:",
    "*** Add File:",
]
END_SECTION_MARKERS = [*SECTION_TERMINATORS, END_FILE]


class _SourceLines:
    """Index whole-line blocks and split only the block being searched."""

    _BLOCK_SIZE = 16 * 1024

    def __init__(self, text: str) -> None:
        self.text = text
        self._rows = [0]
        self._starts = [0]
        start = 0
        while start + self._BLOCK_SIZE < len(text):
            limit = start + self._BLOCK_SIZE
            end = text.rfind("\n", start, limit + 1)
            if end == -1:
                # Isolate an oversized line so nearby searches never split it.
                end = text.find("\n", limit + 1)
                if end == -1:
                    break
            self._rows.append(self._rows[-1] + text.count("\n", start, end + 1))
            start = end + 1
            self._starts.append(start)
        # Keep the final empty line even if the last block ends at a newline.
        self._rows.append(self._rows[-1] + text.count("\n", start) + 1)
        self._first = self._stop = 0
        self._lines: list[str] = []
        self._row = self._position = 0
        self._single_lines: dict[int, str] = {}

        # A failed EOF match can span two blocks before falling back to a third.
        @lru_cache(maxsize=3)
        def split_block(left: int, right: int) -> list[str]:
            return text[left:right].replace("\r\n", "\n").split("\n")

        self._split_block = split_block

    def __len__(self) -> int:
        return self._rows[-1]

    def __getitem__(self, row: int) -> str:
        if not self._first <= row < self._stop:
            block = bisect_right(self._rows, row) - 1
            self._first = self._rows[block]
            self._stop = self._rows[block + 1]
            left, right = self._starts[block], self._end(self._stop)
            if self._stop == self._first + 1:
                # A single row can be arbitrarily large. Slice it only once per search.
                if block not in self._single_lines:
                    self._single_lines[block] = self.text[left:right]
                self._lines = [self._single_lines[block]]
            else:
                self._lines = self._split_block(left, right)
        return self._lines[row - self._first]

    def clear_cache(self) -> None:
        """Release search storage before allocating the result."""
        self._single_lines.clear()
        self._split_block.cache_clear()
        self._first = self._stop = 0
        self._lines = []

    def _offset(self, row: int) -> int:
        # Output advances in source order. Skip whole blocks and scan each gap only once.
        block = bisect_right(self._rows, row) - 1
        if not self._rows[block] <= self._row <= row:
            self._row = self._rows[block]
            self._position = self._starts[block]
        while self._row < row:
            self._position = self.text.index("\n", self._position) + 1
            self._row += 1
        return self._position

    def separator(self, row: int) -> str:
        return "\r\n" if self.text.endswith("\r\n", 0, self._offset(row + 1)) else "\n"

    def _end(self, stop: int) -> int:
        # Exclude the last separator. Output emits it only if another line follows.
        if stop == len(self):
            return len(self.text)
        return self._offset(stop) - len(self.separator(stop - 1))

    def span(self, start: int, stop: int) -> str:
        return self.text[self._offset(start) : self._end(stop)]


def apply_diff(input: str, diff: str, mode: ApplyDiffMode = "default") -> str:
    """Apply a V4A diff to the provided text.

    This parser understands both the create-file syntax (only "+" prefixed
    lines) and the default update syntax that includes context hunks.

    A repeated header with equally strong competing context matches can raise `ValueError`.
    """
    newline = _detect_newline(input, diff, mode)
    diff_lines = _normalize_diff_lines(diff)
    if mode == "create":
        return _parse_create_diff(diff_lines, newline=newline)

    input_lines = _SourceLines(input)
    parsed = _parse_update_diff(diff_lines, input_lines)
    input_lines.clear_cache()
    return _apply_chunks(input_lines, parsed.chunks, newline=newline)


def _normalize_diff_lines(diff: str) -> list[str]:
    # Any CR left after splitting on LF or CRLF belongs to the line content.
    lines = re.split(r"\r?\n", diff)
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def _detect_newline_from_text(text: str) -> str:
    return "\r\n" if "\r\n" in text else "\n"


def _detect_newline(input: str, diff: str, mode: ApplyDiffMode) -> str:
    # Create-file diffs don't have an input to infer newline style from.
    # Use the diff's newline style if present, otherwise default to LF.
    if mode != "create" and "\n" in input:
        return _detect_newline_from_text(input)
    return _detect_newline_from_text(diff)


def _is_done(state: ParserState, prefixes: Sequence[str]) -> bool:
    if state.index >= len(state.lines):
        return True
    if any(state.lines[state.index].startswith(prefix) for prefix in prefixes):
        return True
    return False


def _read_str(state: ParserState, prefix: str) -> str:
    if state.index >= len(state.lines):
        return ""
    current = state.lines[state.index]
    if current.startswith(prefix):
        state.index += 1
        return current[len(prefix) :]
    return ""


def _parse_create_diff(lines: list[str], newline: str) -> str:
    parser = ParserState(lines=[*lines, END_PATCH])
    output: list[str] = []

    while not _is_done(parser, SECTION_TERMINATORS):
        if parser.index >= len(parser.lines):
            break
        line = parser.lines[parser.index]
        parser.index += 1
        if not line.startswith("+"):
            raise ValueError(f"Invalid Add File Line: {line}")
        output.append(line[1:])

    return newline.join(output)


def _parse_update_diff(lines: list[str], input_lines: _SourceLines) -> ParsedUpdateDiff:
    parser = ParserState(lines=[*lines, END_PATCH])
    indexes = {
        normalize: _LineIndex(input_lines, lines, normalize) for _, normalize in _CONTEXT_STRENGTHS
    }
    chunks: list[Chunk] = []
    cursor = 0

    while not _is_done(parser, END_SECTION_MARKERS):
        anchors, anchor_count = _read_anchors(parser)

        if not (anchor_count > 0 or cursor == 0):
            current_line = parser.lines[parser.index] if parser.index < len(parser.lines) else ""
            raise ValueError(f"Invalid Line:\n{current_line}")

        require_anchor_match = anchor_count > 1
        # Only a subsequent named anchor narrows the search and replaces the alternate cursor.
        prior = None
        for index, anchor in enumerate(anchors):
            cursor, prior = _advance_cursor_to_anchor(
                anchor,
                indexes[_identity],
                indexes[str.strip],
                cursor,
                parser,
                require_match=require_anchor_match,
                force_forward_search=index > 0,
            )

        section = _read_section(parser.lines, parser.index)
        find_result = _find_context(input_lines, section.next_context, cursor, section.eof)
        if find_result.new_index == -1:
            ctx_text = "\n".join(section.next_context)
            if section.eof:
                raise ValueError(f"Invalid EOF Context {cursor}:\n{ctx_text}")
            raise ValueError(f"Invalid Context {cursor}:\n{ctx_text}")

        # The later search is a subset of the primary one, so only a tie can compete.
        if prior is not None and find_result.normalize is not None:
            next_anchor = prior.find(anchors[-1], cursor)
            if find_result.new_index <= next_anchor and indexes[find_result.normalize].matches(
                section.next_context, next_anchor + 1, section.eof
            ):
                raise ValueError(
                    "Ambiguous anchor. Include enough context to identify a single match."
                )

        cursor = find_result.new_index + len(section.next_context)
        parser.fuzz += find_result.fuzz
        parser.index = section.end_index

        for ch in section.section_chunks:
            chunks.append(
                Chunk(
                    orig_index=ch.orig_index + find_result.new_index,
                    del_lines=list(ch.del_lines),
                    ins_lines=list(ch.ins_lines),
                )
            )

    return ParsedUpdateDiff(chunks=chunks, fuzz=parser.fuzz)


def _read_anchors(parser: ParserState) -> tuple[list[str], int]:
    """Consume the ``@@`` header lines that introduce one hunk.

    The patch format lets a hunk carry several stacked headers, so nested code can be
    located when a single header plus context is still ambiguous::

        @@ class BaseClass
        @@     def method():

    Returns the non-empty headers in the order they should narrow the search, plus
    the total number of consumed headers, including bare ``@@`` markers.
    """
    anchors: list[str] = []
    anchor_count = 0

    while True:
        start_index = parser.index
        anchor = _read_str(parser, "@@ ")
        consumed = parser.index != start_index

        if not consumed and parser.index < len(parser.lines) and parser.lines[parser.index] == "@@":
            parser.index += 1
            consumed = True

        if not consumed:
            break
        anchor_count += 1
        if anchor.strip():
            anchors.append(anchor)

    return anchors, anchor_count


def _identity(line: str) -> str:
    return line


_CONTEXT_STRENGTHS: tuple[tuple[int, Callable[[str], str]], ...] = (
    (0, _identity),
    (1, str.rstrip),
    (100, str.strip),
)


class _LineIndex:
    """Index original lines incrementally so short searches only visit the prefix they need."""

    # Bound storage per distinct diff line so frequent lines cannot crowd out rare keys.
    _MAX_POSITIONS_PER_LINE = 16

    def __init__(
        self, lines: _SourceLines, diff: list[str], normalize: Callable[[str], str]
    ) -> None:
        self.lines = lines
        self.diff = diff
        self.normalize = normalize
        self.positions: dict[str, list[int]] = {}
        self.scanned = 0
        self._overflow_ends: dict[str, int] = {}
        self._searches: dict[str, tuple[int, int]] = {}
        self._context_misses: dict[tuple[tuple[str, ...], bool], tuple[int, int, int]] = {}

    def _scan(self, target: str | None = None, start: int = 0) -> int:
        if not self.positions:
            # Keep only possible headers and context lines. Leave validation to the parser.
            for raw in self.diff:
                if raw.startswith("@@ "):
                    self.positions[self.normalize(raw[3:])] = []
                elif not raw or raw.startswith((" ", "-")):
                    self.positions[self.normalize(raw[1:])] = []
        end = len(self.lines)
        while self.scanned < end:
            i = self.scanned
            self.scanned += 1
            key = self.normalize(self.lines[i])
            if key in self.positions:
                positions = self.positions[key]
                if len(positions) < self._MAX_POSITIONS_PER_LINE:
                    positions.append(i)
                else:
                    # Keep the indexed prefix intact. Bound only the uncached suffix.
                    self._overflow_ends[key] = self.scanned
            if i >= start and key == target:
                return i
        return -1

    def find(self, line: str, start: int) -> int:
        target = self.normalize(line)
        positions = self.positions.get(target, [])
        index = bisect_left(positions, start)
        if index < len(positions):
            return positions[index]

        end = self._overflow_ends.get(target, 0)
        if start >= end:
            return self._scan(target, start)

        # Reuse the known gap before a later occurrence. An earlier
        # search need only check the lines before that gap.
        low, match = self._searches.get(target, (end - 1, end - 1))
        if low <= start <= match:
            return match
        if start > match:
            low = match = end - 1
        match = next(
            (i for i in range(start, low) if self.normalize(self.lines[i]) == target), match
        )
        self._searches[target] = start, match
        return match

    def matches(self, context: list[str], start: int, eof: bool) -> bool:
        end = _search_end(self.lines, eof)
        if start + len(context) > end:
            return False
        self._scan()
        # Prefer the shortest complete list, including one that exactly filled the index.
        offset, target = min(
            enumerate(map(self.normalize, context)),
            key=lambda pair: (pair[1] in self._overflow_ends, len(self.positions[pair[1]])),
        )
        positions = self.positions[target]
        for i in positions[bisect_left(positions, start + offset) :]:
            if i - offset + len(context) <= end and _equals_slice(
                self.lines, context, i - offset, self.normalize
            ):
                return True
        if target not in self._overflow_ends:
            return False

        # Every line overflowed, so the first line won the tie. Only
        # starts past its indexed prefix can still compete.
        start = max(start, positions[-1] + 1)
        # Searches can start progressively earlier. Work backwards so each
        # extension can resume a partial match across the old boundary.
        pattern = tuple(map(self.normalize, reversed(context)))
        key = pattern, eof
        end = min(end, self._overflow_ends[pattern[0]])
        if start + len(pattern) > end:
            return False
        miss = self._context_misses.get(key)
        if miss is None:
            first = self.find(context[0], start)
            if first == -1 or first + len(pattern) > end:
                self._context_misses[key] = start, end, 0
                return False
            left, matched = end, 0
        else:
            # We ruled out every start at or past the requested position,
            # but skipped the gap before the first possible match. Include
            # that gap when extending so a match can cross the boundary.
            earliest, left, matched = miss
            if start >= earliest:
                return False
            first = start

        matched = self._match_backwards(pattern, first, left, matched)
        if matched == len(pattern):
            return True
        self._context_misses[key] = start, first, matched
        return False

    def _match_backwards(
        self, pattern: tuple[str, ...], start: int, stop: int, matched: int
    ) -> int:
        """Return the full or partial match length using Knuth-Morris-Pratt in reverse."""
        prefix = [0] * len(pattern)

        def advance(matched: int, line: str) -> int:
            while matched and pattern[matched] != line:
                matched = prefix[matched - 1]
            return matched + 1 if pattern[matched] == line else 0

        for i in range(1, len(pattern)):
            prefix[i] = advance(prefix[i - 1], pattern[i])

        normalize, lines, first = self.normalize, self.lines, pattern[0]
        for i in range(stop - 1, start - 1, -1):
            line = normalize(lines[i])
            if not matched and line != first:
                continue
            matched = advance(matched, line)
            if matched == len(pattern):
                break
        return matched


def _advance_cursor_to_anchor(
    anchor: str,
    exact: _LineIndex,
    stripped: _LineIndex,
    cursor: int,
    parser: ParserState,
    *,
    require_match: bool = False,
    force_forward_search: bool = False,
) -> tuple[int, _LineIndex | None]:
    """Return the search start and the matching index for a reused header."""
    start = cursor if force_forward_search else 0
    for index in (exact, stripped):
        match = index.find(anchor, start)
        if match == -1:
            continue
        if match < cursor:
            return cursor, index
        if index is stripped:
            parser.fuzz += 1
        return match + 1, None

    if require_match:
        raise ValueError(f"Invalid Anchor {cursor}:\n{anchor}")

    return cursor, None


def _read_section(lines: list[str], start_index: int) -> ReadSectionResult:
    context: list[str] = []
    del_lines: list[str] = []
    ins_lines: list[str] = []
    section_chunks: list[Chunk] = []
    mode: Literal["keep", "add", "delete"] = "keep"
    index = start_index
    orig_index = index

    while index < len(lines):
        raw = lines[index]
        if (
            raw.startswith("@@")
            or raw.startswith(END_PATCH)
            or raw.startswith("*** Update File:")
            or raw.startswith("*** Delete File:")
            or raw.startswith("*** Add File:")
            or raw.startswith(END_FILE)
        ):
            break
        if raw == "***":
            break
        if raw.startswith("***"):
            raise ValueError(f"Invalid Line: {raw}")

        index += 1
        last_mode = mode
        line = raw if raw else " "
        prefix = line[0]
        if prefix == "+":
            mode = "add"
        elif prefix == "-":
            mode = "delete"
        elif prefix == " ":
            mode = "keep"
        else:
            raise ValueError(f"Invalid Line: {line}")

        line_content = line[1:]
        switching_to_context = mode == "keep" and last_mode != mode
        if switching_to_context and (del_lines or ins_lines):
            section_chunks.append(
                Chunk(
                    orig_index=len(context) - len(del_lines),
                    del_lines=list(del_lines),
                    ins_lines=list(ins_lines),
                )
            )
            del_lines = []
            ins_lines = []

        if mode == "delete":
            del_lines.append(line_content)
            context.append(line_content)
        elif mode == "add":
            ins_lines.append(line_content)
        else:
            context.append(line_content)

    if del_lines or ins_lines:
        section_chunks.append(
            Chunk(
                orig_index=len(context) - len(del_lines),
                del_lines=list(del_lines),
                ins_lines=list(ins_lines),
            )
        )

    if index < len(lines) and lines[index] == END_FILE:
        return ReadSectionResult(context, section_chunks, index + 1, True)

    if index == orig_index:
        next_line = lines[index] if index < len(lines) else ""
        raise ValueError(f"Nothing in this section - index={index} {next_line}")

    return ReadSectionResult(context, section_chunks, index, False)


@dataclass
class ContextMatch:
    new_index: int
    fuzz: int
    normalize: Callable[[str], str] | None = None


def _search_end(lines: _SourceLines, eof: bool) -> int:
    # Exclude the empty final line from EOF matches, including for an empty file.
    if eof and (not lines.text or lines.text.endswith("\n")):
        return len(lines) - 1
    return len(lines)


def _find_context(lines: _SourceLines, context: list[str], start: int, eof: bool) -> ContextMatch:
    if eof:
        end = _search_end(lines, eof)
        end_start = max(0, end - len(context))
        end_match = _find_context_core(lines, context, end_start, end)
        if end_match.new_index != -1:
            # An EOF match is independent of the anchor and cannot have a competitor.
            return ContextMatch(end_match.new_index, end_match.fuzz)
        fallback = _find_context_core(lines, context, min(start, end), end)
        return ContextMatch(fallback.new_index, fallback.fuzz + 10000, fallback.normalize)
    return _find_context_core(lines, context, start)


def _find_context_core(
    lines: _SourceLines, context: list[str], start: int, end: int | None = None
) -> ContextMatch:
    if not context:
        return ContextMatch(new_index=start, fuzz=0)

    last_start = (len(lines) if end is None else end) - len(context)
    tail = context[1:]
    for fuzz, normalize in _CONTEXT_STRENGTHS:
        first = normalize(context[0])
        for i in range(start, last_start + 1):
            if normalize(lines[i]) == first and (
                not tail or _equals_slice(lines, tail, i + 1, normalize)
            ):
                return ContextMatch(i, fuzz, normalize)

    return ContextMatch(new_index=-1, fuzz=0)


def _equals_slice(
    source: _SourceLines, target: list[str], start: int, map_fn: Callable[[str], str]
) -> bool:
    for offset, target_value in enumerate(target):
        if map_fn(source[start + offset]) != map_fn(target_value):
            return False
    return True


def _apply_chunks(orig_lines: _SourceLines, chunks: list[Chunk], newline: str) -> str:
    output = StringIO()
    cursor = 0
    separator = ""

    def emit(line: str, source_index: int | None) -> None:
        nonlocal separator
        # Write a separator only once the next line is known to exist.
        output.write(separator)
        output.write(line)
        separator = newline
        if source_index is not None and source_index + 1 < len(orig_lines):
            separator = orig_lines.separator(source_index)

    for chunk in chunks:
        if chunk.orig_index > len(orig_lines):
            raise ValueError(
                f"applyDiff: chunk.origIndex {chunk.orig_index} > input length {len(orig_lines)}"
            )
        if cursor > chunk.orig_index:
            raise ValueError(
                f"applyDiff: overlapping chunk at {chunk.orig_index} (cursor {cursor})"
            )

        if cursor < chunk.orig_index:
            emit(orig_lines.span(cursor, chunk.orig_index), chunk.orig_index - 1)
        for offset, line in enumerate(chunk.ins_lines):
            replaced = chunk.orig_index + offset if offset < len(chunk.del_lines) else None
            emit(line, replaced)
        cursor = chunk.orig_index + len(chunk.del_lines)

    if cursor < len(orig_lines):
        emit(orig_lines.span(cursor, len(orig_lines)), None)
    return output.getvalue()


__all__ = ["apply_diff"]
