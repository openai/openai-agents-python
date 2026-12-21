"""Redact one exact value from assistant text and refusals."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any, Literal

from agents import Plugin, PluginContext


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

    def protect(
        ctx: PluginContext[Any],
        kind: Literal["output_text", "refusal"],
        parts: tuple[str, ...],
    ) -> tuple[str, ...]:
        # A match can also cross two parts or messages. Put its marker where it starts.
        text = "".join(parts)
        match = text.find(secret)
        if match < 0:
            return parts
        cursor = end = 0
        output = []
        for part in parts:
            end += len(part)
            pieces: list[str] = []
            while 0 <= match < end:
                pieces.extend((text[cursor:match], replacement))
                cursor = match + len(secret)
                match = text.find(secret, cursor)
            if cursor < end:
                pieces.append(text[cursor:end])
                cursor = end
            value = "".join(pieces)
            # A refusal must stay a refusal even if a match spans the whole part.
            output.append(replacement if kind == "refusal" and part and not value else value)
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
        version="1.0.0",
        api_version=1,
        filter_assistant_text=None if client_only else protect,
        transform_text=transform if client_only else None,
    )
