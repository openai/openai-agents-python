from __future__ import annotations

from collections.abc import AsyncGenerator, Callable, Iterator
from contextlib import aclosing, contextmanager
from contextvars import ContextVar
from typing import TypeVar

from ..exceptions import AgentsException, _is_error_data_redacted
from ..usage import Usage

_MODEL_RUN_OWNER: ContextVar[object | None] = ContextVar("model_run_owner", default=None)
_RESPONSE_CHECK: ContextVar[Callable[[object], None] | None] = ContextVar(
    "model_response_check", default=None
)

T = TypeVar("T")


class _CheckedModelError(AgentsException):
    """A response check can reject a request that still incurred token usage."""

    _terminal_usage: Usage | None = None
    _response_terminal_event = False


@contextmanager
def model_run_context(
    owner: object, *, check_response: Callable[[object], None] | None = None
) -> Iterator[None]:
    token = _MODEL_RUN_OWNER.set(owner)
    check_token = _RESPONSE_CHECK.set(check_response)
    try:
        yield
    finally:
        _RESPONSE_CHECK.reset(check_token)
        _MODEL_RUN_OWNER.reset(token)


def get_model_run_owner() -> object | None:
    return _MODEL_RUN_OWNER.get()


def get_model_response_check() -> Callable[[object], None] | None:
    """Get the current run's check for provider data and model conversion failures."""
    return _RESPONSE_CHECK.get()


def _stream_close_follows_rejection(error: Exception) -> bool:
    """Keep a checked rejection primary so cleanup cannot expose its traceback."""
    if get_model_response_check() is None:
        return False
    primary = error.__context__
    return primary is not None and _is_error_data_redacted(primary)


async def model_run_context_stream(
    stream: AsyncGenerator[T, None],
    owner: object,
    *,
    check_response: Callable[[object], None] | None = None,
) -> AsyncGenerator[T, None]:
    # `aclosing` forwards an early `aclose()` on this generator to the delegate, so the
    # delegate's cleanup runs deterministically instead of waiting for garbage collection.
    with model_run_context(owner, check_response=check_response):
        async with aclosing(stream):
            async for item in stream:
                yield item
