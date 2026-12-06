from __future__ import annotations

import asyncio
import inspect
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, Protocol, TypeGuard, TypeVar, runtime_checkable

from typing_extensions import TypedDict

if TYPE_CHECKING:
    from ..items import TResponseInputItem
    from ..run_context import RunContextWrapper
    from .session_settings import SessionSettings


_T = TypeVar("_T")


async def await_session_mutation(awaitable: Awaitable[_T]) -> _T:
    """Wait for a session mutation to settle before propagating caller cancellation.

    Once this coroutine starts, cancellation of its caller does not cancel the
    supplied awaitable. Repeated cancellation requests are deferred until the
    operation finishes. Without caller cancellation, return the result or raise
    the operation's exception. With caller cancellation, retrieve the operation's
    outcome and raise the first caller cancellation instead, even if the operation
    failed. The caller must not interpret that cancellation as a rolled-back write.

    This helper does not provide a timeout, transaction, retry, or mutual exclusion.
    A stuck operation can delay cancellation indefinitely; configure timeouts on
    the underlying client. Independently cancelling the supplied operation can
    still interrupt it. Cancellation before this coroutine starts is not covered.
    """
    task = asyncio.ensure_future(awaitable)
    cancellation: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError as exc:
            if cancellation is None:
                cancellation = exc

    try:
        result = task.result()
    except BaseException:
        if cancellation is not None:
            raise cancellation from None
        raise
    if cancellation is not None:
        raise cancellation from None
    return result


# Preserve internal imports while sharing one implementation with adapter authors.
_await_mutation = await_session_mutation


@dataclass(frozen=True)
class _CompactionSnapshot:
    """Bounded logical history with a backend-owned atomic suffix replacement."""

    items: list[TResponseInputItem]
    complete: bool
    replace_suffix: Callable[[int, list[TResponseInputItem]], Awaitable[bool]]

    @classmethod
    def from_raw_items(
        cls,
        items: list[TResponseInputItem],
        complete: bool,
        replace: Callable[[int, list[TResponseInputItem], list[int] | None], Awaitable[bool]],
    ) -> _CompactionSnapshot:
        """Omit nulls from history while retaining their raw comparison positions.

        The replacement receives a raw start index and selected raw item positions.
        Positions are None for the unchanged all-visible path and otherwise nonempty.
        The backend still owns comparison, deletion and the transaction.
        """
        positions = (
            [index for index, item in enumerate(items) if item is not None]
            if any(item is None for item in items)
            else None
        )

        async def replace_suffix(start: int, output: list[TResponseInputItem]) -> bool:
            if positions is None:
                return await replace(start, output, None)
            selected = positions[start:]
            if not selected:
                return False
            # A full replacement must also compare leading null rows for concurrent edits.
            raw_start = 0 if start == 0 else selected[0]
            return await replace(raw_start, output, selected)

        visible = items if positions is None else [items[index] for index in positions]
        return cls(visible, complete, replace_suffix)


@runtime_checkable
class Session(Protocol):
    """Protocol for session implementations.

    Session stores conversation history for a specific session, allowing
    agents to maintain context without requiring explicit manual memory management.
    """

    session_id: str
    session_settings: SessionSettings | None = None

    async def get_items(self, limit: int | None = None) -> list[TResponseInputItem]:
        """Retrieve the conversation history for this session.

        Args:
            limit: Maximum number of items to retrieve. If None, retrieves all items.
                   When specified, returns the latest N items in chronological order.

        Returns:
            List of input items representing the conversation history
        """
        ...

    async def add_items(self, items: list[TResponseInputItem]) -> None:
        """Add new items to the conversation history.

        Args:
            items: List of input items to add to the history
        """
        ...

    async def pop_item(self) -> TResponseInputItem | None:
        """Remove and return the most recent item from the session.

        Returns:
            The most recent item if it exists, None if the session is empty
        """
        ...

    async def clear_session(self) -> None:
        """Clear all items for this session."""
        ...


class SessionABC(ABC):
    """Abstract base class for session implementations.

    Session stores conversation history for a specific session, allowing
    agents to maintain context without requiring explicit manual memory management.

    This ABC is intended for internal use and as a base class for concrete implementations.
    Third-party libraries should implement the Session protocol instead.
    """

    session_id: str
    session_settings: SessionSettings | None = None

    # Only the matching get_items implementation can describe its default replay window.
    _windowed_get_items: Callable[..., Awaitable[list[TResponseInputItem]]] | None = None

    def _take_history_window(self) -> _HistoryWindow | None:
        """Claim the Runner's window only for the exact built-in read it called."""
        window = _current_history_window.get()
        if (
            window is not None
            and inspect.ismethod(window.reader)
            and window.reader == self._windowed_get_items
        ):
            window.reader = None
            return window
        return None

    @abstractmethod
    async def get_items(self, limit: int | None = None) -> list[TResponseInputItem]:
        """Retrieve the conversation history for this session.

        Args:
            limit: Maximum number of items to retrieve. If None, retrieves all items.
                   When specified, returns the latest N items in chronological order.

        Returns:
            List of input items representing the conversation history
        """
        ...

    @abstractmethod
    async def add_items(self, items: list[TResponseInputItem]) -> None:
        """Add new items to the conversation history.

        Args:
            items: List of input items to add to the history
        """
        ...

    @abstractmethod
    async def pop_item(self) -> TResponseInputItem | None:
        """Remove and return the most recent item from the session.

        Returns:
            The most recent item if it exists, None if the session is empty
        """
        ...

    @abstractmethod
    async def clear_session(self) -> None:
        """Clear all items for this session."""
        ...


@dataclass
class _HistoryWindow:
    """The limit applied by one default history read, across transparent wrappers."""

    reader: Callable[..., Awaitable[list[TResponseInputItem]]] | None = None
    limit: int | None = None


_current_history_window: ContextVar[_HistoryWindow | None] = ContextVar(
    "_current_history_window", default=None
)


class OpenAIResponsesCompactionArgs(TypedDict, total=False):
    """Arguments for the run_compaction method."""

    response_id: str
    """The ID of the last response to use for compaction."""

    compaction_mode: Literal["previous_response_id", "input", "auto"]
    """How to provide history for compaction.

    - "auto": Use input when the last response was not stored or no response ID is available.
    - "previous_response_id": Use server-managed response history.
    - "input": Send locally stored session items as input.
    """

    store: bool
    """Whether the last model response was stored on the server.

    When set to False, compaction should avoid "previous_response_id" unless explicitly requested.
    """

    force: bool
    """Whether to force compaction even if the threshold is not met."""


@runtime_checkable
class OpenAIResponsesCompactionAwareSession(Session, Protocol):
    """Protocol for session implementations that support responses compaction."""

    async def run_compaction(self, args: OpenAIResponsesCompactionArgs | None = None) -> None:
        """Run the compaction process for the session."""
        ...


def is_openai_responses_compaction_aware_session(
    session: Session | None,
) -> TypeGuard[OpenAIResponsesCompactionAwareSession]:
    """Check if a session supports responses compaction."""
    if session is None:
        return False
    try:
        run_compaction = getattr(session, "run_compaction", None)
    except Exception:
        return False
    return callable(run_compaction)


def _session_method_accepts_wrapper(method: Any) -> bool:
    """Return whether a session method opts into receiving ``wrapper``.

    The public ``Session`` protocol keeps its released signatures so existing structural
    implementations remain type-compatible. Custom sessions can opt in by adding a ``wrapper``
    parameter that can be passed by keyword.
    """
    try:
        parameters = inspect.signature(method).parameters.values()
    except Exception:
        return False

    return any(
        parameter.name == "wrapper"
        and parameter.kind
        in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
        for parameter in parameters
    )


def _session_accepts_wrapper(session: Any) -> bool:
    """Return whether every history operation accepts ``wrapper``."""
    try:
        methods = (
            session.get_items,
            session.add_items,
            session.pop_item,
            session.clear_session,
        )
    except Exception:
        return False
    return all(_session_method_accepts_wrapper(method) for method in methods)


def _get_session_wrapper(
    session: Any,
    wrapper: RunContextWrapper[Any] | None,
) -> RunContextWrapper[Any] | None:
    """Return ``wrapper`` only for sessions with a complete context-aware contract."""
    if wrapper is None or not _session_accepts_wrapper(session):
        return None
    return wrapper


async def _call_session_method(
    method: Any,
    /,
    *args: Any,
    wrapper: RunContextWrapper[Any] | None = None,
    **kwargs: Any,
) -> Any:
    """Call a session method with its legacy shape unless it opts into ``wrapper``."""
    if wrapper is not None and _session_method_accepts_wrapper(method):
        kwargs["wrapper"] = wrapper
    result = method(*args, **kwargs)
    if inspect.isawaitable(result):
        return await result
    return result
