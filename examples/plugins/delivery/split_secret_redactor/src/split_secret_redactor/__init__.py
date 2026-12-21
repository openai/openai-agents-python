"""Mask private assistant text, or filter only a client text stream."""

from collections.abc import AsyncIterator

from agents.plugins import Plugin

_LITERAL = "DEMO-SECRET"


async def redact(chunks: AsyncIterator[str]) -> AsyncIterator[str]:
    """Release safe text immediately and discard any pending prefix on failure."""
    pending = ""
    async for chunk in chunks:
        text = (pending + chunk).replace(_LITERAL, "[REDACTED]")
        # Only the longest suffix that starts the literal can still become a match.
        cut = max(0, len(text) - len(_LITERAL) + 1)
        while not _LITERAL.startswith(text[cut:]):
            cut += 1
        pending = text[cut:]
        if cut:
            yield text[:cut]

    # Only normal exhaustion rules out a later match.
    if pending:
        yield pending


redactor = Plugin(
    name="split-secret-redactor",
    version="1.1.0",
    api_version=1,
    transform_text=redact,
)


def protect_assistant_text(literal: str) -> Plugin:
    """Mask an app-supplied literal in assistant messages and refusals before delivery."""
    if not literal:
        raise ValueError("Provide a nonempty private value.")

    def mask(text: str) -> str:
        safe = text.replace(literal, "[REDACTED]")
        if literal in safe:
            raise ValueError("The replacement would reveal the private value.")
        return safe

    return Plugin(
        name="assistant-text-redactor",
        version="1.1.0",
        api_version=1,
        filter_assistant_text=mask,
    )
