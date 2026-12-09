from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from ..logger import logger
from .entries import BaseEntry, Dir, Mount
from .workspace_paths import coerce_posix_path, posix_path_as_path

MAX_MANIFEST_DESCRIPTION_CHARS = 5000
MANIFEST_DESCRIPTION_TRUNCATION_MARKER_TEMPLATE = "... (truncated {omitted_chars} chars)"


def _truncate_manifest_description(description: str, max_chars: int | None) -> str:
    if max_chars is None or len(description) <= max_chars:
        return description
    if max_chars <= 0:
        return ""

    omitted_chars = len(description) - max_chars
    while True:
        marker = (
            "\n"
            + MANIFEST_DESCRIPTION_TRUNCATION_MARKER_TEMPLATE.format(omitted_chars=omitted_chars)
            + "\n\nThe filesystem layout above was truncated. "
            "Use `ls` to explore specific directories before relying on omitted paths.\n"
        )
        keep_chars = max(0, max_chars - len(marker))
        actual_omitted_chars = len(description) - keep_chars
        if actual_omitted_chars == omitted_chars:
            break
        omitted_chars = actual_omitted_chars

    truncated = description[:keep_chars].rstrip() + marker
    if len(marker) >= max_chars:
        truncated = marker[:max_chars]
        logger.warning(
            "Manifest description exceeded %s characters and was truncated to %s characters.",
            max_chars,
            len(truncated),
        )
        return truncated
    if len(truncated) > max_chars:
        truncated = truncated[:max_chars]
    logger.warning(
        "Manifest description exceeded %s characters and was truncated to %s characters.",
        max_chars,
        len(truncated),
    )
    return truncated


def render_manifest_description(
    *,
    root: str,
    entries: dict[str | Path, BaseEntry],
    coerce_rel_path: Callable[[str | Path], Path],
    depth: int | None = 1,
    max_chars: int | None = MAX_MANIFEST_DESCRIPTION_CHARS,
) -> str:
    if depth is not None and depth <= 0:
        raise ValueError("depth must be a non-zero positive integer or None")
    if max_chars is not None and max_chars <= 0:
        raise ValueError("max_chars must be a non-zero positive integer or None")

    root = root.rstrip("/") or "/"
    root_path = posix_path_as_path(coerce_posix_path(root))

    def _mount_full_path(entry: str | Path, artifact: Mount) -> Path:
        if artifact.mount_path is not None:
            mount_path = coerce_posix_path(artifact.mount_path)
            return posix_path_as_path(
                mount_path
                if mount_path.is_absolute()
                else coerce_posix_path(root_path) / mount_path
            )
        return root_path / coerce_rel_path(entry)

    class _Node:
        def __init__(self) -> None:
            self.children: dict[str, _Node] = {}
            self.description: str | None = None
            self.is_dir: bool = False
            self.full_path: Path | None = None

    root_node = _Node()
    for entry, artifact in entries.items():
        path = coerce_rel_path(entry)
        if path.is_absolute():
            path = path.relative_to(path.anchor)
        full_path = _mount_full_path(entry, artifact) if isinstance(artifact, Mount) else None
        stack: list[tuple[Path, BaseEntry, Path | None]] = [(path, artifact, full_path)]
        while stack:
            current_path, current_artifact, current_full_path = stack.pop()
            parts = tuple(
                part for part in coerce_posix_path(current_path).parts if part not in {"", "."}
            )
            limit = len(parts) if depth is None else min(len(parts), depth)
            description = current_artifact.description
            is_dir = current_artifact.permissions.directory
            node = root_node
            for index, part in enumerate(parts[:limit]):
                node = node.children.setdefault(part, _Node())
                if index < len(parts) - 1:
                    node.is_dir = True
            if parts:
                if node.description is None and limit == len(parts):
                    node.description = description
                if current_full_path is not None and limit == len(parts):
                    node.full_path = current_full_path
                if is_dir or limit < len(parts):
                    node.is_dir = True
            if not isinstance(current_artifact, Dir) or (depth is not None and len(parts) >= depth):
                continue
            for child_name, child_artifact in current_artifact.children.items():
                child_rel_path = coerce_rel_path(child_name)
                child_full_path = (
                    current_full_path / child_rel_path if current_full_path is not None else None
                )
                stack.append((current_path / child_rel_path, child_artifact, child_full_path))

    lines: list[str] = [root]
    collected: list[tuple[str, str, str, str | None]] = []
    # Each frame owns its display prefix. Visit children in sorted order without recursion.
    pending: list[tuple[_Node, str, tuple[str, ...], bool]] = [(root_node, "", (), True)]
    while pending:
        node, prefix, parts, last = pending.pop()
        if parts:
            connector = "└── " if last else "├── "
            name = parts[-1] + ("/" if node.is_dir or node.children else "")
            display_path = (
                node.full_path.as_posix()
                if node.full_path is not None
                else (coerce_posix_path(root_path) / coerce_posix_path("/".join(parts))).as_posix()
            )
            collected.append((prefix + connector, name, display_path, node.description))
            prefix += "    " if last else "│   "
        for index, child in enumerate(sorted(node.children, reverse=True)):
            pending.append((node.children[child], prefix, (*parts, child), index == 0))

    if collected:
        max_width = max(len(prefix + name) for prefix, name, _, _ in collected)
        for prefix, name, full_path_str, description in collected:
            spacer = " " * (max_width - len(prefix + name) + 2)
            if description:
                comment = f"# {full_path_str} — {description}"
            else:
                comment = f"# {full_path_str}"
            lines.append(f"{prefix}{name}{spacer}{comment}")

    description = "\n".join(lines) + "\n"
    return _truncate_manifest_description(description, max_chars)
