"""Redact one exact value from assistant text and refusals."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

from agents import AssistantTextPart, Plugin, PluginContext


def redact(
    secret: str, replacement: str = "[redacted]", *, client_only: bool = False
) -> Plugin[Any]:
    """Protect model replies. Opt into client_only for incremental display with raw history."""
    if not secret:
        raise ValueError("The value to redact must be nonempty.")
    # A marker could recreate the value by joining text on either side of a match.
    if (
        not replacement
        or secret in replacement
        or replacement[0] in secret
        or replacement[-1] in secret
    ):
        raise ValueError("Choose a marker without the value and with delimiters absent from it.")

    def protect(ctx: PluginContext[Any], parts: tuple[AssistantTextPart, ...]) -> tuple[str, ...]:
        # Clients can display all parts, just text, or just refusals. Find matches
        # in the original views before any replacement can hide another match.
        spans: list[list[tuple[int, int]]] = [[] for _ in parts]
        views = [list(range(len(parts)))]
        mixed = len({part.kind for part in parts}) > 1
        if mixed:
            for kind in ("output_text", "refusal"):
                views.append([i for i, part in enumerate(parts) if part.kind == kind])

        for indices in views:
            text = "".join(parts[i].text for i in indices)
            match = text.find(secret)
            offset = 0
            for i in indices:
                end = offset + len(parts[i].text)
                while 0 <= match < end:
                    stop = match + len(secret)
                    if end > offset:
                        # A negative start continues a match from an earlier part.
                        # For mixed output, mark each affected part so that skipping
                        # the other kind cannot join text into a new secret.
                        start = match - offset
                        if mixed:
                            start = max(0, start)
                        spans[i].append((start, min(stop, end) - offset))
                    if stop > end:
                        break
                    match = text.find(secret, stop)
                offset = end

        output = []
        for part, matches in zip(parts, spans, strict=True):
            cursor = 0
            pieces: list[str] = []
            for start, end in sorted(matches):
                if start >= cursor:
                    pieces.extend((part.text[cursor:start], replacement))
                cursor = max(cursor, end)
            pieces.append(part.text[cursor:])
            value = "".join(pieces)
            # Keep refusal decisions intact even when a whole part was consumed.
            if part.kind == "refusal" and part.text and not value:
                value = replacement
            output.append(value)
        return tuple(output)

    async def transform(chunks: AsyncIterator[str]) -> AsyncIterator[str]:
        pending = ""
        async for chunk in chunks:
            parts = (pending + chunk).split(secret)
            # Only the suffix after the last match can start another match.
            tail = parts[-1]
            cut = max(0, len(tail) - len(secret) + 1)
            while cut < len(tail) and not secret.startswith(tail[cut:]):
                cut += 1
            parts[-1], pending = tail[:cut], tail[cut:]
            if visible := replacement.join(parts):
                yield visible

        # A failed or cancelled stream must never flush an unfinished match.
        if pending:
            yield pending

    return Plugin(
        name="example.redactor",
        version="1.0.1",
        api_version=1,
        filter_assistant_parts=None if client_only else protect,
        transform_text=transform if client_only else None,
    )
