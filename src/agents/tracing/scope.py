# Holds the current active span
import contextvars
from typing import TYPE_CHECKING, Any, NamedTuple

from ..logger import logger

if TYPE_CHECKING:
    from .spans import Span
    from .traces import Trace


class _UntracedSpan(NamedTuple):
    """A current helper that cannot parent spans in a later trace."""

    span: "Span[Any]"


_SpanToken = contextvars.Token["Span[Any] | _UntracedSpan | None"]
_current_span: contextvars.ContextVar["Span[Any] | _UntracedSpan | None"] = contextvars.ContextVar(
    "current_span", default=None
)

_current_trace: contextvars.ContextVar["Trace | None"] = contextvars.ContextVar(
    "current_trace", default=None
)


class Scope:
    """
    Manages the current span and trace in the context.
    """

    @classmethod
    def get_current_span(cls) -> "Span[Any] | None":
        current = _current_span.get()
        return current.span if isinstance(current, _UntracedSpan) else current

    @classmethod
    def get_implicit_parent(cls) -> "Span[Any] | None":
        current = _current_span.get()
        return None if isinstance(current, _UntracedSpan) else current

    @classmethod
    def set_untraced_span(cls, span: "Span[Any]") -> _SpanToken:
        # A helper entered late must still mask the active scope, like any other no-op.
        if cls.get_current_trace() is None and cls.get_implicit_parent() is None:
            return _current_span.set(_UntracedSpan(span))
        return _current_span.set(span)

    @classmethod
    def set_current_span(cls, span: "Span[Any] | None") -> _SpanToken:
        return _current_span.set(span)

    @classmethod
    def reset_current_span(cls, token: _SpanToken) -> None:
        _current_span.reset(token)

    @classmethod
    def get_current_trace(cls) -> "Trace | None":
        return _current_trace.get()

    @classmethod
    def set_current_trace(cls, trace: "Trace | None") -> "contextvars.Token[Trace | None]":
        logger.debug("Setting current trace")
        return _current_trace.set(trace)

    @classmethod
    def reset_current_trace(cls, token: "contextvars.Token[Trace | None]") -> None:
        logger.debug("Resetting current trace")
        _current_trace.reset(token)
