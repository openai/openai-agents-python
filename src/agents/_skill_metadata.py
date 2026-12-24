"""Shared SKILL.md metadata parsing for direct and workspace delivery."""

import re

_BLOCK_SCALAR_HEADER = re.compile(r"[>|](?:[1-9][+-]?|[+-][1-9]?)?(?:[ \t]+#.*)?")
# Exclude leading YAML indicators and mapping separators when looking for plain text.
_NON_PLAIN_VALUE = re.compile(r"""[\[\]{},#&*!|>'"%@`]|[-?](?:[ \t]|$)|.*:(?:[ \t]|$)""")


def _indent_of(line: str) -> int:
    """Count indentation spaces, leaving tabs in scalar content."""

    return len(line) - len(line.lstrip(" "))


def _fold_lines(lines: list[str]) -> str:
    """Fold ordinary lines, retaining paragraphs and more-indented block content."""

    parts: list[str] = []
    previous = ""
    blank_lines = 0
    for line in lines:
        if not line:
            blank_lines += 1
            continue
        if parts:
            more_indented = previous.startswith((" ", "\t")) or line.startswith((" ", "\t"))
            parts.append("\n" * (blank_lines + 1) if more_indented else "\n" * blank_lines or " ")
        parts.append(line)
        previous = line
        blank_lines = 0
    return "".join(parts)


def _take_continuation_lines(
    lines: list[str], start: int, end: int, key_indent: int, *, block_header: str | None
) -> tuple[list[str], int]:
    """Consume a field's indented body and strip a block scalar's content indentation."""

    content_indent: int | None = None
    if block_header is not None:
        content_indent = next(
            (key_indent + int(char) for char in block_header[1:] if char.isdigit()), None
        )
    body: list[str] = []
    index = start
    while index < end:
        line = lines[index]
        stripped = line.strip()
        # Plain-scalar comments may have any indentation and are not scalar content.
        if block_header is None and stripped.startswith("#"):
            index += 1
            continue
        if stripped:
            indent = _indent_of(line)
            # A dedented comment ends a block just like any other nonblank line.
            if indent < (content_indent if content_indent is not None else key_indent + 1):
                break
            if block_header is not None and content_indent is None:
                content_indent = indent
        body.append(line)
        index += 1
    while body and not body[-1].strip():
        body.pop()
    if content_indent is not None:
        body = [line[content_indent:] for line in body]
    return body, index


def _parse_frontmatter(markdown: str) -> dict[str, str]:
    """Read the string metadata subset used by skill indexes, without a YAML dependency.

    Supports single-line values, indented wrapped plain values that may start on the next
    line, and folded/literal blocks with optional indentation/chomping indicators and
    header comments. Block values have outer whitespace removed for the index. Chomping
    indicators are accepted but do not change that normalization. Internal paragraph
    breaks and block indentation survive.

    This is not a general YAML loader: tags, aliases, collections, multiline quoted values,
    and quoted escape decoding are not interpreted. Nested fields are consumed without
    promoting their keys. Single-line quote stripping and inline hash text retain their
    historical behavior. Supply explicit Skill metadata or a LazySkillSource when a full
    YAML loader is needed.
    """

    lines = markdown.removeprefix("\ufeff").splitlines()
    if not lines or lines[0].strip() != "---":
        return {}

    # Indented document markers inside scalar content do not close the frontmatter.
    delimiter_indent = _indent_of(lines[0])
    end_index = next(
        (
            index
            for index, line in enumerate(lines[1:], start=1)
            if line.strip() == "---" and _indent_of(line) <= delimiter_indent
        ),
        None,
    )
    if end_index is None:
        return {}

    metadata: dict[str, str] = {}
    index = 1
    while index < end_index:
        line = lines[index]
        index += 1
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or ":" not in stripped:
            continue
        key, value = stripped.split(":", 1)
        parsed_value = value.strip()
        # Header comments cannot supply an indentation or chomping indicator.
        block_header = (
            parsed_value.split()[0] if _BLOCK_SCALAR_HEADER.fullmatch(parsed_value) else None
        )
        key_indent = _indent_of(line)
        continuation, index = _take_continuation_lines(
            lines, index, end_index, key_indent, block_header=block_header
        )

        if block_header is not None:
            parsed_value = (
                "\n".join(continuation) if block_header[0] == "|" else _fold_lines(continuation)
            ).strip()
        elif (
            len(parsed_value) >= 2
            and parsed_value[0] == parsed_value[-1]
            and parsed_value[0] in {"'", '"'}
        ):
            parsed_value = parsed_value[1:-1]
        elif continuation:
            first_value = parsed_value or next(
                item.strip() for item in continuation if item.strip()
            )
            # Ignore the comment when detecting mappings, but keep it in the indexed text.
            if parsed_value or not _NON_PLAIN_VALUE.match(
                re.split(r"[ \t]#", first_value, maxsplit=1)[0]
            ):
                parsed_value = _fold_lines([parsed_value, *(item.strip() for item in continuation)])

        metadata[key.strip()] = parsed_value
    return metadata
