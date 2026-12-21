from __future__ import annotations

from collections.abc import AsyncGenerator, Callable, Iterator
from contextlib import aclosing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, TypeVar

if TYPE_CHECKING:
    from ..run_internal.tool_use_tracker import AgentToolUseTracker
    from ..usage import Usage


@dataclass
class ModelAttempt:
    """Only sanitized accounting and cleanup decisions. Never retain a provider response."""

    usage: Usage | None = None
    # Some adapters combine physical requests or transfer a charge to the
    # run owner. Their snapshot, even when empty, supersedes logical events.
    adapter_manages_usage: bool = False
    close_failed: bool = False


_DispatchCheck = Callable[[], None] | None
_MODEL_RUN: ContextVar[tuple[AgentToolUseTracker | None, ModelAttempt | None, _DispatchCheck]] = (
    ContextVar("model_run", default=(None, None, None))
)

T = TypeVar("T")


@contextmanager
def model_run_context(
    owner: AgentToolUseTracker,
    *,
    filter_assistant_text: bool = False,
    check_dispatch: _DispatchCheck = None,
) -> Iterator[None]:
    token = _MODEL_RUN.set(
        (owner, ModelAttempt() if filter_assistant_text else None, check_dispatch)
    )
    try:
        yield
    finally:
        _MODEL_RUN.reset(token)


def get_model_run_owner() -> AgentToolUseTracker | None:
    return _MODEL_RUN.get()[0]


def model_text_is_filtered() -> bool:
    """Adapters publish usage and errors before the runner can filter model output."""
    return current_model_attempt() is not None


def current_model_attempt() -> ModelAttempt | None:
    return _MODEL_RUN.get()[1]


def begin_model_attempt() -> ModelAttempt | None:
    """Bind a fresh record before starting a timed owner or provider iterator.

    model_run_context restores the enclosing call. Each retry replaces the record
    so detached work from a prior attempt keeps only its own object.
    """
    owner, current, check = _MODEL_RUN.get()
    if current is None:
        return None
    attempt = ModelAttempt()
    _MODEL_RUN.set((owner, attempt, check))
    return attempt


def adapter_marker(target: Any, name: str, default: Any = None) -> Any:
    """Read SDK and transport metadata without accepting provider extras as private fields."""
    if model_text_is_filtered():
        # SDK adapters attach these attributes directly. getattr also falls back
        # to provider JSON extras, which cannot attest to request identity or count.
        return getattr(target, "__dict__", {}).get(name, default)
    return getattr(target, name, default)


def model_dispatch_check() -> _DispatchCheck:
    """Keep composed retry predicates under the same admission check as the model."""
    return _MODEL_RUN.get()[2]


async def model_run_context_stream(
    stream: AsyncGenerator[T, None],
    owner: AgentToolUseTracker,
    *,
    filter_assistant_text: bool = False,
    check_dispatch: _DispatchCheck = None,
) -> AsyncGenerator[T, None]:
    # `aclosing` forwards an early `aclose()` on this generator to the delegate, so the
    # delegate's cleanup runs deterministically instead of waiting for garbage collection.
    with model_run_context(
        owner, filter_assistant_text=filter_assistant_text, check_dispatch=check_dispatch
    ):
        async with aclosing(stream):
            async for item in stream:
                yield item
