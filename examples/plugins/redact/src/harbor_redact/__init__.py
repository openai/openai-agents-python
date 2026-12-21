"""Literal redaction for the SDK's text-only delivery channel."""

from collections.abc import Callable
from importlib.metadata import version

from agents.plugins import Plugin

MASK = "█"


def redact(literal: str) -> Plugin:
    """Hide exact non-overlapping matches. Do not reuse the mask in a secret."""
    if not literal or MASK in literal:
        raise ValueError("Use a nonempty literal without the mask character")

    def create_filter() -> Callable[[str, bool], str]:
        pending = ""

        def feed(chunk: str, final: bool) -> str:
            nonlocal pending
            parts = (pending + chunk).split(literal)
            pending = ""
            if not final:
                # Only the unmatched suffix could start a match in the next chunk.
                tail = parts[-1]
                for n in range(min(len(tail), len(literal) - 1), 0, -1):
                    if literal.startswith(tail[-n:]):
                        pending, parts[-1] = tail[-n:], tail[:-n]
                        break
            return MASK.join(parts)

        return feed

    return Plugin(
        name="harbor-redact",
        version=version("harbor-redact"),
        api_version=1,
        create_text_filter=create_filter,
    )


def protect(*literals: str) -> Plugin:
    """Buffer a complete assistant message before the SDK can expose any of its text."""
    from .protected import ProtectedModel

    if not literals or any(not s or MASK in s for s in literals):
        raise ValueError("Use nonempty literals without the mask character")
    return Plugin(
        name="harbor-redact",
        version=version("harbor-redact"),
        api_version=1,
        wrap_model=lambda attempt: ProtectedModel(attempt, *literals),
    )
