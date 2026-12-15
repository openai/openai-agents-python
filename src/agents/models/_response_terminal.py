from __future__ import annotations

from typing import Any

from openai.types.responses import Response

from ..exceptions import ModelBehaviorError, _mark_error_to_drain_stream_events
from ..usage import _response_usage_to_usage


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


_TRANSIENT_RESPONSE_CODES = ("server_error", "server_is_overloaded", "rate_limit_exceeded")


def response_terminal_failure_error(
    event_type: str,
    response: Response | None,
) -> ModelBehaviorError:
    error = ModelBehaviorError(format_response_terminal_failure(event_type, response))
    if event_type == "response.incomplete":
        error._terminal_retry = False
    elif getattr(getattr(response, "error", None), "code", None) in _TRANSIENT_RESPONSE_CODES:
        error._terminal_retry = True
    if response is not None and response.usage is not None:
        error._terminal_usage = _response_usage_to_usage(response.usage)
    _mark_error_to_drain_stream_events(error)
    return error


def response_error_event_failure_error(event_type: str, event: Any) -> ModelBehaviorError:
    error = ModelBehaviorError(format_response_error_event(event_type, event))
    if getattr(event, "code", None) in _TRANSIENT_RESPONSE_CODES:
        error._terminal_retry = True
    _mark_error_to_drain_stream_events(error)
    return error
