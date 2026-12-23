from __future__ import annotations

from collections.abc import AsyncGenerator, Callable, Iterator
from contextlib import aclosing, contextmanager
from contextvars import ContextVar
from typing import TypeVar

_MODEL_RUN_OWNER: ContextVar[object | None] = ContextVar("model_run_owner", default=None)

_DEFERRED_DISPATCH: ContextVar[list[tuple[object, Callable[[], None]]] | None] = ContextVar(
    "deferred_model_dispatch", default=None
)

T = TypeVar("T")


@contextmanager
def model_run_context(owner: object) -> Iterator[None]:
    token = _MODEL_RUN_OWNER.set(owner)
    dispatch_token = _DEFERRED_DISPATCH.set(None)
    try:
        yield
    finally:
        _DEFERRED_DISPATCH.reset(dispatch_token)
        _MODEL_RUN_OWNER.reset(token)


def defer_model_dispatch(model: object, on_dispatch: Callable[[], None]) -> None:
    _DEFERRED_DISPATCH.set([(model, on_dispatch)])


def take_model_dispatch(model: object) -> Callable[[], None] | None:
    """Claim this attempt before validation so a failure cannot charge a later request."""
    dispatch = _DEFERRED_DISPATCH.get()
    # Timed attempts can run in a copy of the caller's context. Consume the
    # shared entry so the caller's retry policy cannot claim it a second time.
    return dispatch.pop()[1] if dispatch and dispatch[0][0] is model else None


def get_model_run_owner() -> object | None:
    return _MODEL_RUN_OWNER.get()


async def model_run_context_stream(
    stream: AsyncGenerator[T, None],
    owner: object,
) -> AsyncGenerator[T, None]:
    # `aclosing` forwards an early `aclose()` on this generator to the delegate, so the
    # delegate's cleanup runs deterministically instead of waiting for garbage collection.
    with model_run_context(owner):
        async with aclosing(stream):
            async for item in stream:
                yield item
