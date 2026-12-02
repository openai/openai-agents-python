from typing import Any

from openai_agents.codex.items import RunItem
from openai_agents.codex.result import ConversationState
from openai_agents.codex.usage import Usage


class EngineError(RuntimeError):
    """Base SDK error, including engine startup, connection and protocol failures."""


class RunError(EngineError):
    """A failed run with the items and usage observed before the failure."""

    def __init__(self, message: str, *, code: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.details = details or {}
        self.turn_id: str | None = None
        self.new_items: list[RunItem] = []
        self.usage = Usage(responses=[])
        self.state: ConversationState | None = None
        """Snapshot returned for a requested interruption; absent on native failure."""

    @property
    def http_status_code(self) -> int | None:
        """The structured HTTP status supplied by Codex, when available."""
        status = self.details.get("http_status_code")
        return status if type(status) is int else None


class ToolError(RunError):
    """A Python handler failed. The original exception is available as __cause__."""

    def __init__(self, message: str, *, tool_name: str, call_id: str) -> None:
        super().__init__(message, code="tool_error")
        self.tool_name = tool_name
        self.call_id = call_id


def _error_info(info: str | dict[str, Any] | None) -> tuple[str, dict[str, Any]]:
    # Codex serializes variants carrying fields as {code: {fields}}.
    if isinstance(info, dict) and info:
        return next(iter(info.items()))
    return (info if isinstance(info, str) else "run_failed"), {}
