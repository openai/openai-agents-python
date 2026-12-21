"""Literal filters for client delivery or assistant messages."""

from collections.abc import AsyncIterator
from dataclasses import fields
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


def redact_assistant(value: str) -> Plugin:
    """Mask a literal in each complete assistant text or refusal before the runner uses it."""
    if not value:
        raise ValueError("The value to redact must be nonempty")
    if not any(field.name == "filter_assistant_text" for field in fields(Plugin)):
        raise RuntimeError("redact_assistant requires an SDK with Plugin.filter_assistant_text")

    def replace(text: str) -> str:
        masked = text.replace(value, "[redacted]")
        if value in masked:
            raise ValueError("The replacement would contain the private value")
        return masked

    return Plugin(
        name="demo.redact_assistant",
        version=version("demo-redact"),
        api_version=1,
        filter_assistant_text=replace,
    )
