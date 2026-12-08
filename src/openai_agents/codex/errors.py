from typing import Any

from openai_agents.codex.items import RunItem
from openai_agents.codex.result import ConversationState
from openai_agents.codex.usage import Usage


class EngineError(RuntimeError):
    """Base SDK error, including engine startup, connection and protocol failures."""


class RunError(EngineError):
    """A failed run with the items and usage observed before the failure.

    If the model provider rejects the session's fixed credential with HTTP 401,
    the SDK reports ``unauthorized`` and stops without resending the same key.
    Check the key and gateway access. A 401 alone cannot distinguish a bad key
    from revoked access. Earlier versions could report a connection error or
    exhaust the model call limit instead.

    On initial input, ``input_rejected`` or ``input_guardrail_failed`` means
    no turn started. The open session keeps its last snapshot in ``state``.
    On ``Session.steer()``, these errors reject only the correction. The
    turn continues. Use ``session.snapshot()`` to read the last saved state.

    For ``output_rejected`` or ``output_guardrail_failed``, resume from ``state``
    with the agent and any required guardrails. The session closes after
    saving completed tool calls and results without the turn's assistant messages.

    For a settled ``cyber_policy`` failure, pass ``state`` to a new turn or continue
    the open session. Usage covers completed responses. The failing response ID
    is in ``details["response_id"]`` when available, otherwise it is ``None``.
    ``usage.turn`` is unknown if any completed response omitted counts; inspect
    ``usage.responses`` for the available counts. ``usage.thread`` includes earlier
    turns and must not be added to the current turn's counts. Usage from the failing
    response itself is unavailable.
    """

    def __init__(self, message: str, *, code: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.details = details or {}
        self.turn_id: str | None = None
        self.new_items: list[RunItem] = []
        self.usage = Usage(responses=[])
        self.state: ConversationState | None = None
        """Snapshot to resume from after a supported refusal or interruption, when available."""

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


class MaxTurnsExceeded(RunError):
    """The main agent exhausted its model call limit. Completed tool effects remain."""

    def __init__(self) -> None:
        super().__init__("Model call limit reached (max_turns)", code="max_turns_exceeded")


_DEFAULT_MAX_TURNS: int | None = None


def _validate_max_turns(value: int | None) -> None:
    if value is not None and (type(value) is not int or not 0 <= value < 2**64):
        raise ValueError("max_turns must be a nonnegative 64-bit integer or None")
    if value == 0:
        raise MaxTurnsExceeded()


_OUTPUT_ERRORS = {"output_rejected", "output_guardrail_failed"}


def _is_resumable_refusal(error: RunError) -> bool:
    return error.state is not None and (
        error.code == "cyber_policy" or error.code in _OUTPUT_ERRORS
    )


class ToolError(RunError):
    """A Python handler failed. The original exception is available as __cause__."""

    def __init__(self, message: str, *, tool_name: str, call_id: str) -> None:
        super().__init__(message, code="tool_error")
        self.tool_name = tool_name
        self.call_id = call_id


def _retryable(code: str, status: int | None) -> bool | None:
    code_advice = None
    if code in {"rate_limit_exceeded", "server_overloaded", "internal_server_error"}:
        code_advice = True
    elif code in _OUTPUT_ERRORS or code in {
        "input_rejected",
        "input_guardrail_failed",
        "invalid_input",
        "invalid_prompt",
        "bad_request",
        "unauthorized",
    }:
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
