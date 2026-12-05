from __future__ import annotations

from typing import Any

from openai.types.responses import Response

from ..exceptions import ModelBehaviorError, _mark_error_to_drain_stream_events
from ..usage import _response_usage_to_usage


class _IncompleteResponse(ModelBehaviorError):
    """A terminal response cannot be accepted as a successful completion."""


def require_completed_response(response: Response) -> None:
    """Check the raw payload before adapters discard provider terminal fields."""
    if (
        getattr(response, "status", None) not in (None, "completed")
        or getattr(response, "error", None) is not None
        or getattr(response, "incomplete_details", None) is not None
    ):
        raise _IncompleteResponse("The provider did not return a complete response")


def format_response_terminal_failure(
    event_type: str,
    response: Response | None,
) -> str:
    message = f"Responses stream ended with terminal event `{event_type}`."
    if response is None:
        return message

    details: list[str] = []
    status = getattr(response, "status", None)
    if status:
        details.append(f"status={status}")
    error = getattr(response, "error", None)
    if error is not None:
        details.append(f"error={error}")
    incomplete_details = getattr(response, "incomplete_details", None)
    if incomplete_details is not None:
        details.append(f"incomplete_details={incomplete_details}")

    if details:
        message = f"{message} {'; '.join(details)}."
    return message


def format_response_error_event(event_type: str, event: Any) -> str:
    message = f"Responses stream ended with terminal event `{event_type}`."
    details: list[str] = []
    code = getattr(event, "code", None)
    if code:
        details.append(f"code={code}")
    error_message = getattr(event, "message", None)
    if error_message:
        details.append(f"message={error_message}")
    param = getattr(event, "param", None)
    if param:
        details.append(f"param={param}")

    if details:
        message = f"{message} {'; '.join(details)}."
    return message


def response_terminal_failure_error(
    event_type: str,
    response: Response | None,
) -> ModelBehaviorError:
    error = ModelBehaviorError(format_response_terminal_failure(event_type, response))
    if response is not None and response.usage is not None:
        error._terminal_usage = _response_usage_to_usage(response.usage)
    _mark_error_to_drain_stream_events(error)
    return error


def response_error_event_failure_error(event_type: str, event: Any) -> ModelBehaviorError:
    error = ModelBehaviorError(format_response_error_event(event_type, event))
    _mark_error_to_drain_stream_events(error)
    return error
