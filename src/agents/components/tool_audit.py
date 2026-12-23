"""Observe function tool invocations without changing their behavior."""

from __future__ import annotations

import inspect
from collections.abc import Callable
from dataclasses import KW_ONLY, dataclass
from typing import Literal

from .internal import contributions

__all__ = ["ToolAudit", "ToolEvent"]


@dataclass(frozen=True)
class ToolEvent:
    """A FunctionTool event. The end phase does not imply business success."""

    phase: Literal["start", "end"]
    _: KW_ONLY
    agent_name: str
    tool_name: str
    call_id: str


@dataclass(frozen=True)
class ToolAudit(contributions.AgentComponent):
    """Observe only FunctionTool invocations dispatched by the Runner for this agent.

    The synchronous callback receives metadata on a best-effort basis.
    """

    emit: Callable[[ToolEvent], None]

    def configure(self) -> contributions.Contributions:
        if (
            not callable(self.emit)
            or inspect.iscoroutinefunction(self.emit)
            or inspect.iscoroutinefunction(type(self.emit).__call__)
        ):
            raise TypeError("ToolAudit.emit must be a synchronous callback.")
        return contributions.Contributions(observers=(self.emit,))
