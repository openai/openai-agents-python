"""Codex entry points for the OpenAI Agents SDK."""

from typing import TYPE_CHECKING, Any

from .version import __version__

if TYPE_CHECKING:
    from .codex import Agent, Runner

__all__ = ["Agent", "Runner", "__version__"]


def __getattr__(name: str) -> Any:
    if name in ("Agent", "Runner"):
        from . import codex

        globals()[name] = getattr(codex, name)
        return globals()[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
