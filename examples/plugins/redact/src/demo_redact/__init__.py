"""A client-text filter. The app, session and raw events retain the model output."""

from collections.abc import AsyncIterator
from importlib.metadata import version

from agents.plugins import Plugin


def redact(value: str) -> Plugin:
    """Replace literal, non-overlapping matches in the client text stream."""
    if not value:
        raise ValueError("The value to redact must be nonempty")

    async def transform(chunks: AsyncIterator[str]) -> AsyncIterator[str]:
        pending = ""
        async for chunk in chunks:
            *matches, tail = (pending + chunk).split(value)
            for prefix in matches:
                yield prefix + "[redacted]"
            # Retain at most len(value) - 1 characters until the next chunk.
            safe = len(tail) - len(value) + 1
            if safe > 0:
                yield tail[:safe]
                pending = tail[safe:]
            else:
                pending = tail
        if pending:
            yield pending

    return Plugin(
        name="demo.redact", version=version("demo-redact"), api_version=1, transform_text=transform
    )
