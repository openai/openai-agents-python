from typing import Any

from openai_agents.codex.items import RunItem
from openai_agents.codex.result import ConversationState
from openai_agents.codex.usage import Usage


class EngineError(RuntimeError):
    """Base SDK error, including engine startup, connection and protocol failures."""


class RunError(EngineError):
    """A failed run with the items and usage observed before the failure.

    For a settled ``cyber_policy`` or ``step_limit_exceeded`` failure, pass ``state``
    to a new user turn or continue the open session with new input. This starts a
    new run with a fresh allowance. A step-limit error has code
    ``step_limit_exceeded`` and ``retryable=False``. The application decides
    whether to start another user turn. Usage covers completed responses.
    ``details["response_id"]`` holds the failing response ID when available
    and ``None`` otherwise.
    ``usage.turn`` is unknown if any completed response omitted counts; inspect
    ``usage.responses`` for the available counts. ``usage.thread`` includes earlier
    turns and must not be added to the current turn's counts. Usage from the failing
    response itself is unavailable.

    At the experimental model-step worker boundary, a limit stop instead keeps
    the next opaque worker request and completed tool outputs in
    ``details["model_step"]``. The host can replay its recorded activities with
    an explicitly raised or uncapped allowance; ``state`` is not a fabricated
    completed native checkpoint.

    If a nested worker stops, the parent keeps its completed outputs and turn ID.
    The cause retains the child's pending request. A function tool with a policy
    exposes only the stop status and omits the child's data and exception chain.
    """

    def __init__(self, message: str, *, code: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.details = details or {}
        self.turn_id: str | None = None
        self.new_items: list[RunItem] = []
        self.usage = Usage(responses=[])
        self.state: ConversationState | None = None
        """Snapshot for a settled interruption, refusal, or step limit, when available."""

    @property
    def http_status_code(self) -> int | None:
        """The structured HTTP status supplied by Codex, when available."""
        status = self.details.get("http_status_code")
        return status if type(status) is int else None

    @property
    def retryable(self) -> bool | None:
        """Get retryability advice from the error code and HTTP status.

        True indicates a recognized transient failure. False indicates a recognized
        client or request failure. None indicates insufficient or conflicting evidence.
        Reading this property starts no retry. The application must decide whether
        replaying the turn or tool call is safe, even when the value is True.
        """
        return _retryable(self.code, self.http_status_code)


def _is_resumable_refusal(error: RunError) -> bool:
    return error.code in {"cyber_policy", "step_limit_exceeded"} and error.state is not None


class ToolError(RunError):
    """A Python handler failed. The original exception is available as __cause__."""

    def __init__(self, message: str, *, tool_name: str, call_id: str) -> None:
        super().__init__(message, code="tool_error")
        self.tool_name = tool_name
        self.call_id = call_id


def _retryable(code: str, status: int | None) -> bool | None:
    if code == "step_limit_exceeded":
        return False
    code_advice = None
    if code in {"rate_limit_exceeded", "server_overloaded", "internal_server_error"}:
        code_advice = True
    elif code in {"invalid_input", "invalid_prompt", "bad_request", "unauthorized"}:
        code_advice = False

    status_advice = None
    if status in {408, 429, 500, 502, 503, 504}:
        status_advice = True
    elif status in {400, 401, 403, 404, 422}:
        status_advice = False

    if code_advice is not None and status_advice is not None and code_advice != status_advice:
        return None
    return code_advice if code_advice is not None else status_advice


def _error_info(info: str | dict[str, Any] | None) -> tuple[str, dict[str, Any]]:
    # Codex serializes variants carrying fields as {code: {fields}}.
    if isinstance(info, dict) and info:
        return next(iter(info.items()))
    return (info if isinstance(info, str) else "run_failed"), {}
