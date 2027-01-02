"""
Session persistence helpers for the run pipeline. Only internal persistence/retry helpers
live here; public session interfaces stay in higher-level modules.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import inspect
import json
from collections import Counter, deque
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping, Sequence
from concurrent.futures import Future
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from itertools import chain
from threading import Lock
from typing import Any, cast
from weakref import WeakValueDictionary

from openai.types.responses.response_function_tool_call import ResponseFunctionToolCall

from .. import _debug
from .._tool_identity import get_hosted_mcp_approval_request_identity
from .._tool_invocation import tool_output_identity
from ..agent import Agent
from ..exceptions import UserError
from ..items import (
    CompactionItem,
    HandoffOutputItem,
    InputItem,
    ItemHelpers,
    MCPApprovalResponseItem,
    MessageOutputItem,
    ModelResponse,
    ReasoningItem,
    RunItem,
    ToolCallItem,
    ToolCallOutputItem,
    ToolSearchCallItem,
    ToolSearchOutputItem,
    TResponseInputItem,
)
from ..logger import (
    log_model_and_tool_action_debug,
    log_model_and_tool_action_warning,
    logger,
)
from ..memory import (
    OpenAIResponsesCompactionArgs,
    Session,
    SessionInputCallback,
    SessionSettings,
    await_session_mutation,
    is_openai_responses_compaction_aware_session,
)
from ..memory.openai_conversations_session import (
    _MAX_ITEMS_PER_REQUEST,
    OpenAIConversationsSession,
)
from ..memory.session import (
    _call_session_method,
    _compaction_tail,
    _CompactionTail,
    _current_history_window,
    _get_session_wrapper,
    _HistoryWindow,
)
from ..model_settings import ModelSettings
from ..models._persistent_reasoning import (
    has_provider_history,
    is_deadline_renewal,
    is_replay_output,
)
from ..models.fake_id import FAKE_RESPONSES_ID
from ..run_config import RunConfig
from ..run_context import RunContextWrapper
from ..run_input_queue._buffer import _RunInputBuffer
from ..run_state import RunState, _PendingSessionWrite
from .blocked_output import (
    _current_response_boundary,
    _identity_sequence_start,
    _should_defer_interrupted_session_items,
)
from .guardrails import validate_run_settings
from .items import (
    _TOOL_CALL_TO_OUTPUT_TYPE,
    NestedHistoryOwnedItem,
    NestedHistoryOwnedItemRef,
    ReasoningItemIdPolicy,
    _anonymous_tool_search_pairs,
    _dedupe_key,
    apply_reasoning_item_id_policy,
    copy_input_items,
    deduplicate_input_items_preferring_latest,
    digest_input_item,
    drop_orphan_function_calls,
    ensure_input_item_format,
    ensure_nested_history_run_item_occurrence_key,
    fingerprint_input_item,
    has_opaque_model_history,
    nested_history_run_item_occurrence_key,
    normalize_input_items_for_api,
    order_current_turn_tool_outputs,
    reasoning_item_ids,
    reconcile_nested_history_owned_input_after_rewrite,
    run_item_to_input_item,
    run_items_to_input_items,
    strip_internal_input_item_metadata,
)
from .live_input import RemoteConsumer
from .oai_conversation import OpenAIServerConversationTracker
from .run_cancellation import _raise_if_stopped
from .run_steps import (
    NextStepFinalOutput,
    NextStepHandoff,
    NextStepInterruption,
    NextStepRunAgain,
    ProcessedResponse,
    SingleStepResult,
)
from .tool_execution import extract_tool_call_id

__all__ = [
    "admit_pending_input",
    "commit_server_response",
    "discard_unaccepted_input",
    "prepare_input_with_session",
    "persist_session_items_for_guardrail_trip",
    "reconcile_nested_history_owned_session_item_refs",
    "resolve_nested_history_owned_session_item_refs",
    "session_items_for_turn",
    "resumed_turn_items",
    "save_result_to_session",
    "save_resumed_turn_items",
    "defer_interrupted_session_write",
    "extend_held_session_write",
    "take_held_session_write",
    "persist_resumed_turn",
    "resume_pending_session_write",
    "update_run_state_after_resume",
    "rewind_session_items",
    "wait_for_session_cleanup",
]


_SESSION_LIMIT_UNSET = object()

# Serialized item types produced locally as the continuation of a model response: the
# output kinds of the canonical call-to-output map, plus the hosted MCP approval
# response, which is the locally produced half of its approval pair. Compaction for
# the response that carried the request must be deferred while any of these still
# needs to be associated with that response chain.
_LOCAL_CONTINUATION_OUTPUT_TYPES = frozenset(_TOOL_CALL_TO_OUTPUT_TYPE.values()) | {
    "mcp_approval_response"
}


def prepare_compaction_model_input(
    session: Session | None,
    wrapper: RunContextWrapper[Any],
    input_items: list[TResponseInputItem],
    model_settings: ModelSettings,
) -> tuple[str, ...] | None:
    """Snapshot the model input without retaining mutable or plaintext history."""
    if session is None or not is_openai_responses_compaction_aware_session(session):
        return None
    # A failed request must not reuse evidence from an earlier model exchange.
    wrapper._session_compaction_model_exchange = ((), None)  # type: ignore[attr-defined]
    # Standalone compaction rejects configuration changes, including changes in a stored
    # response's ancestry. Require a locally inspectable exchange before authorizing it.
    if has_opaque_model_history(model_settings, input_items) or any(
        item.get("type") == "configuration_update" for item in input_items
    ):
        return None
    ignore_ids = _ignore_ids_for_matching(session)
    return tuple(
        digest
        for item in input_items
        if (digest := digest_input_item(item, ignore_ids_for_matching=ignore_ids)) is not None
    )


def record_compaction_model_response(
    session: Session | None,
    wrapper: RunContextWrapper[Any],
    input_digests: tuple[str, ...] | None,
    response: ModelResponse,
    reasoning_item_id_policy: ReasoningItemIdPolicy | None,
) -> None:
    """Authorize automatic compaction only from the latest successful model exchange."""
    if input_digests is None or session is None:
        return
    response_items = apply_reasoning_item_id_policy(
        response.to_input_items(), reasoning_item_id_policy
    )
    if any(item.get("type") == "configuration_update" for item in response_items):
        return
    ignore_ids = _ignore_ids_for_matching(session)
    response_digests = tuple(
        digest
        for item in response_items
        if (digest := digest_input_item(item, ignore_ids_for_matching=ignore_ids)) is not None
    )
    # Keep the resolved replay policy bound to the same successful exchange.
    wrapper._session_compaction_model_exchange = (  # type: ignore[attr-defined]
        input_digests + response_digests,
        reasoning_item_id_policy,
    )


def _checked_input_ids(
    run_state: RunState[Any], checked_input: list[TResponseInputItem]
) -> set[int]:
    # Guardrails and Session writes can await callbacks that stage or withdraw input.
    checked = {id(raw) for raw in checked_input}
    if not checked.issubset(map(id, run_state._pending_input)):
        raise UserError("Pending input was removed during validation. Retry the run.")
    return checked


class _DeadlineRenewal:
    """Bind a single expired Responses checkpoint to its checked input occurrences."""

    def __init__(self, step: NextStepRunAgain) -> None:
        self.step = step
        self.pending: list[InputItem] = []
        self.confirm: Callable[[str], Awaitable[None]]
        self.sources: dict[int, tuple[TResponseInputItem, str | None, str | None]] = {}
        self.prior_dispatches: set[str] | None = None

    def check_failed_turn(
        self,
        state: RunState[Any],
        wrapper: RunContextWrapper[Any],
        partial: list[SingleStepResult],
    ) -> None:
        # A dispatch can finish before output validation or a sibling callback fails.
        # The runner can safely resume only if it retained each dispatched call's output.
        if self.prior_dispatches is None:
            return
        retained = {
            tool_output_identity(item.raw_item)
            for result in partial
            for item in result.new_step_items
            if isinstance(item, ToolCallOutputItem)
        }
        for call_id, record in wrapper._tool_invocations.items():
            if (
                record.executed
                and call_id not in self.prior_dispatches
                and (record.invocation_type, call_id) not in retained
            ):
                state._current_step = NextStepRunAgain()
                state._terminal_unrecoverable = True
                return

    def bind_local(self, items: list[TResponseInputItem], history: list[RunItem]) -> None:
        # Replay prepends caller history and prunes orphan calls, but never drops or
        # reorders configuration updates. Match the generated suffix before filtering.
        updates = (item for item in reversed(history) if is_deadline_renewal(item.raw_item))
        eligible = {item.input_id for item in self.pending}
        for raw in reversed(items):
            if not is_deadline_renewal(raw):
                self.sources[id(raw)] = (raw, None, None)
                continue
            source = next(updates, None)
            key = source.input_id if isinstance(source, InputItem) else None
            if key not in eligible and key != self.step.renewal_input_id:
                key = None
            self.sources[id(raw)] = (raw, key, digest_input_item(raw))

    def select_local(self, items: list[TResponseInputItem]) -> str | None:
        # Resolve retained objects first. A partial copy of identical old and new
        # updates does not establish which one the filter kept.
        retained = {id(item) for item in items}
        copies = Counter(
            digest_input_item(item)
            for item in items
            if id(item) not in self.sources and is_deadline_renewal(item)
        )
        omitted = Counter(
            digest for identity, (_, _, digest) in self.sources.items() if identity not in retained
        )
        for identity, (raw, key, digest) in self.sources.items():
            if key is None:
                continue
            if identity in retained:
                if is_deadline_renewal(raw):
                    return key
            elif digest and copies[digest] == omitted[digest]:
                return key
        return None

    def select_server(
        self, items: list[TResponseInputItem], tracker: OpenAIServerConversationTracker
    ) -> str | None:
        eligible = {item.input_id for item in self.pending if is_deadline_renewal(item.raw_item)}
        for item in items:
            source = tracker.delivered_item_sources.get(id(item))
            if source and source[2] in eligible and is_deadline_renewal(item):
                return source[2]
        return None

    @staticmethod
    def missing() -> UserError:
        return UserError(
            "Resuming an expired reasoning deadline requires a fresh 24h renewal. "
            "Check previous attempts before staging an update with RunState.add_input() "
            "and preserve it in filters and hooks."
        )


async def admit_pending_input(
    *,
    run_state: RunState[Any],
    checked_input: list[TResponseInputItem],
    agent: Any,
    session: Session | None,
    server_conversation_tracker: OpenAIServerConversationTracker | None,
    store: bool | None,
    wrapper: RunContextWrapper[Any],
    generated_items: list[RunItem],
    session_items: list[RunItem],
    input_queue: _RunInputBuffer | None,
    renewal: _DeadlineRenewal | None = None,
) -> list[InputItem]:
    """Admit staged RunState input into the active conversation ownership boundary.

    The caller must run pending-input guardrails first. Client-managed sessions accept the input
    before the model call, while server-managed conversations keep it pending until a model
    response confirms that the server accepted the request.
    """
    checked = _checked_input_ids(run_state, checked_input)
    pending_input = copy.deepcopy(checked_input)

    _raise_if_stopped()
    # History keeps the last response for an approval ID. Check before saving a batch.
    staged = {
        item.get("approval_request_id")
        for item in pending_input
        if item.get("type") == "mcp_approval_response"
    }
    if staged and any(
        isinstance(item, MCPApprovalResponseItem) and item.raw_item["approval_request_id"] in staged
        for item in chain(generated_items, session_items)
    ):
        raise UserError("Pending input cannot replace an issued hosted approval.")
    admission_items = [InputItem(agent=agent, raw_item=item) for item in pending_input]
    if input_queue is not None and server_conversation_tracker is not None:
        live = {id(raw) for _, raw in input_queue._in_flight}
        server_conversation_tracker.distinct_live_receipts = isinstance(input_queue, RemoteConsumer)
        server_conversation_tracker.live_input_ids = {
            item.input_id
            for item, raw in zip(admission_items, checked_input, strict=True)
            if id(raw) in live
        }
    local_session = session if server_conversation_tracker is None else None

    def publish(renewal_id: str | None) -> None:
        generated_items.extend(admission_items)
        session_items.extend(admission_items)
        if server_conversation_tracker is None:
            pending = run_state._pending_input
            pending[:] = [raw for raw in pending if id(raw) not in checked]
            run_state._retain_history(list(generated_items), session_items)
            if renewal is not None:
                run_state._current_step = replace(renewal.step, renewal_input_id=renewal_id)

    async def admit(renewal_id: str | None = None) -> None:
        if local_session is not None:
            try:
                await save_result_to_session(
                    local_session,
                    [],
                    list(admission_items),
                    None,
                    store=store,
                    wrapper=wrapper,
                    resumed_write_state=run_state if renewal is not None else None,
                )
            except BaseException:
                # A registered write owns this batch even if the Session lost the
                # acknowledgement. Reconcile that write instead of staging it twice.
                if renewal is not None and run_state._pending_session_write is not None:
                    publish(renewal_id)
                raise
            if input_queue is not None:
                input_queue._saved = len(input_queue._in_flight)
                if isinstance(input_queue, RemoteConsumer):
                    input_queue.session_saved()
        publish(renewal_id)

    async def confirm(renewal_id: str) -> None:
        _checked_input_ids(run_state, checked_input)
        if server_conversation_tracker is not None:
            # Only the response can acknowledge the staged server delta.
            return
        await resume_pending_session_write(
            run_state, session, wrapper=wrapper, checked_input=checked_input
        )
        if admission_items:
            _checked_input_ids(run_state, checked_input)
            _raise_if_stopped()
            if local_session is None:
                await admit(renewal_id)
            else:
                await await_session_mutation(admit(renewal_id))
        run_state._current_turn_persisted_item_count = 0
        if renewal is not None:
            renewal.prior_dispatches = {
                key for key, record in wrapper._tool_invocations.items() if record.executed
            }

    if renewal is not None:
        renewal.pending = admission_items
        renewal.confirm = confirm
        if server_conversation_tracker is None:
            return admission_items

    if local_session is not None:
        # A Session can commit before propagating cancellation. Publish the same
        # admission before the caller can recover these messages as pending.
        await await_session_mutation(admit())
    else:
        await admit()

    return admission_items


def discard_unaccepted_input(
    *,
    tracker: OpenAIServerConversationTracker,
    admission_items: list[InputItem],
    generated_items: list[RunItem],
    session_items: list[RunItem],
) -> set[str]:
    """Remove unconfirmed occurrences from live history, leaving caller input pending."""
    admission_ids = {item.input_id for item in admission_items}
    accepted_ids = admission_ids & tracker.accepted_input_item_ids
    omitted = admission_ids - accepted_ids
    if omitted:
        for items in (generated_items, session_items):
            items[:] = [
                item
                for item in items
                if not (isinstance(item, InputItem) and item.input_id in omitted)
            ]
    return accepted_ids


def commit_server_response(
    *,
    run_state: RunState[Any],
    tracker: OpenAIServerConversationTracker | None,
    input_queue: _RunInputBuffer | None,
    admission_items: list[InputItem],
    checked_input: list[TResponseInputItem],
    generated_items: list[RunItem],
    session_items: list[RunItem],
    model_response: ModelResponse,
    processed_response: ProcessedResponse | None,
    current_turn: int,
    resuming: bool,
) -> bool:
    """Save confirmed input or protected results before local hooks or tools can fail."""
    if tracker is None:
        if input_queue is not None:
            input_queue._in_flight.clear()
            input_queue._saved = 0
        return False
    accepted_ids: set[str] = set()
    if admission_items:
        accepted_ids = discard_unaccepted_input(
            tracker=tracker,
            admission_items=admission_items,
            generated_items=generated_items,
            session_items=session_items,
        )
        confirmed = {
            id(raw)
            for item, raw in zip(admission_items, checked_input, strict=True)
            if item.input_id in accepted_ids
        }
        pending = run_state._pending_input
        pending[:] = [raw for raw in pending if id(raw) not in confirmed]
        if input_queue is not None:
            live = input_queue._in_flight
            live[:] = [entry for entry in live if id(entry[1]) not in confirmed]

    # A live message can arrive during the request or a filter can omit it.
    # Save any confirmed approval or patch result before running local hooks.
    delivered = bool(model_response._accepted_tool_result_digests)
    hooks_started = False
    if not (
        accepted_ids
        or tracker.tracking_steered_task
        or (delivered and (admission_items or tracker.live_input_ids is not None))
    ):
        if not resuming:
            return False
        # Keep an ordinary step open so tools can stage input.
        protected = delivered and has_provider_history(run_state._original_input, generated_items)
        # Provider control or replay records may precede the confirming response.
        if not protected and not any(
            response.checkpoint_reason is not None
            or response.end_turn is False
            or (
                delivered
                and (
                    response.end_turn is True
                    or any(is_replay_output(item) for item in response._ordered_output())
                )
            )
            for response in chain((model_response,), reversed(run_state._model_responses))
        ):
            # A fully deferred turn stays open for add_input() until the tool batch settles.
            # Only a failed batch calls back with a processed response on this path.
            if not (
                admission_items and processed_response is not None and processed_response.functions
            ):
                return False
            hooks_started = True

    if not run_state._model_responses or run_state._model_responses[-1] is not model_response:
        run_state._model_responses.append(model_response)
    run_state._last_processed_response = processed_response
    run_state._current_step = NextStepInterruption(
        interruptions=(
            list(processed_response.interruptions) if processed_response is not None else []
        ),
        response_accepted=True,
        llm_end_hooks_started=hooks_started,
    )
    run_state._current_turn = current_turn
    run_state._conversation_id = tracker.conversation_id
    run_state._previous_response_id = tracker.previous_response_id
    run_state._auto_previous_response_id = tracker.auto_previous_response_id
    # The accepted model response is durable, but its processed items have not yet been merged
    # because local hooks and tool work can still fail. Preserve that distinction across retries.
    run_state._clear_generated_items_last_processed_marker()
    run_state._retain_history(list(generated_items), session_items)
    return True


_SESSION_RECONCILIATION_ERROR = (
    "Cannot reconcile the pending Session write: history changed or is "
    "ambiguous. Repair the original Session before resuming; do not rerun "
    "the completed tool."
)


@dataclass
class _SessionWrites:
    revision: int = 0
    pending: int = 0
    marker: Future[None] | None = None

    def is_current(self, revision: int | None) -> bool:
        # A peer can publish before its append returns and advances the revision.
        return self.revision == revision and not self.pending


@dataclass
class _SessionHistory:
    writes: _SessionWrites
    revision: int | None

    def is_current(self) -> bool:
        return self.writes.is_current(self.revision)


# Session implementations need not be hashable, weak-referenceable or mutable.
# Only active runs retain the coordination state. No conversation items are retained.
_session_writes: WeakValueDictionary[int, _SessionWrites] = WeakValueDictionary()
_writes_lock = Lock()
_history: ContextVar[_SessionHistory | None] = ContextVar("session_history", default=None)


def _held_marker_was_omitted(state: RunState) -> bool:
    """A guarded final sweep can rebuild the parked response from public items."""
    pending = state._pending_session_write
    response = state._last_processed_response
    if not pending or not pending.get("held") or response is None:
        return False
    boundary = pending.get("current_response")
    if not boundary or boundary["turn"] != state._current_turn:
        return False
    return any(isinstance(item, CompactionItem) for item in response.new_items) and not any(
        item.get("type") == "compaction" for item in pending["items"][boundary["start"] :]
    )


@contextmanager
def _session_history_scope(session: Session | None, resumed: RunState | None) -> Iterator[None]:
    """Give each Runner invocation its own view, even when it shares a context wrapper."""
    history = None
    stale = resumed is not None and (
        resumed._session_history_stale or _held_marker_was_omitted(resumed)
    )
    if session is not None:
        with _writes_lock:
            writes = _session_writes.setdefault(id(session), _SessionWrites())
            revision = None if stale else writes.revision
            history = _SessionHistory(writes, revision)
    elif stale:
        # Detached approvals can extend a held batch before reattaching.
        history = _SessionHistory(_SessionWrites(), None)
    token = _history.set(history)
    try:
        yield
    finally:
        if resumed is not None and _session_history_stale():
            resumed._session_history_stale = True
        _history.reset(token)


def _session_history_stale() -> bool:
    history = _history.get()
    if history is None:
        return False
    with _writes_lock:
        return not history.is_current()


def _session_write_revision() -> int | None:
    history = _history.get()
    if history is None:
        return None
    with _writes_lock:
        return history.writes.revision


@asynccontextmanager
async def _session_append(
    has_marker: bool, *, retry_revision: int | None = None
) -> AsyncIterator[bool]:
    """Allow concurrent appends except while publishing a current inline marker."""
    history = _history.get()
    if history is None:
        yield True
        return

    writes = history.writes
    while True:
        with _writes_lock:
            # Validate and reserve the retry together, before counting our own append.
            if retry_revision is not None and not writes.is_current(retry_revision):
                raise UserError(_SESSION_RECONCILIATION_ERROR)
            barrier = writes.marker
            if barrier is None:
                current = history.is_current()
                marker = Future[None]() if has_marker and current else None
                writes.marker = marker
                writes.pending += 1
                break
        # A cancelled waiter must not release other writers into the marker append.
        await asyncio.shield(asyncio.wrap_future(barrier))

    try:
        yield current
    finally:
        with _writes_lock:
            writes.pending -= 1
            # An exception or cancellation can follow a committed append. Never let
            # a later write by a stale run reclaim ownership of unseen history.
            if current and history.revision == writes.revision:
                history.revision = writes.revision + 1
            writes.revision += 1
            if marker is not None:
                writes.marker = None
        if marker is not None:
            marker.set_result(None)


async def _session_get_items(
    session: Session,
    limit: int | None | object = _SESSION_LIMIT_UNSET,
    *,
    wrapper: RunContextWrapper[Any] | None = None,
    for_run_input: bool = False,
    history_window: _HistoryWindow | None = None,
) -> list[TResponseInputItem]:
    """Read items, capturing the compaction generation when preparing new run input."""
    session_wrapper = _get_session_wrapper(session, wrapper)

    async def read_items() -> list[TResponseInputItem]:
        if for_run_input:
            # A concurrent append can keep this read waiting for the compaction lock.
            _raise_if_stopped()
        if limit is _SESSION_LIMIT_UNSET:
            reader = session.get_items
            if history_window is None:
                result = await _call_session_method(reader, wrapper=session_wrapper)
            else:
                history_window.reader = reader
                history_window.limit = None
                token = _current_history_window.set(history_window)
                try:
                    result = await _call_session_method(reader, wrapper=session_wrapper)
                finally:
                    history_window.reader = None
                    _current_history_window.reset(token)
        else:
            result = await _call_session_method(
                session.get_items, limit=limit, wrapper=session_wrapper
            )
        return cast(list[TResponseInputItem], result)

    if for_run_input and (history := _history.get()) is not None:
        with _writes_lock:
            history.revision = history.writes.revision
    get_with_generation = getattr(session, "_get_items_with_generation", None)
    if for_run_input and wrapper is not None and callable(get_with_generation):
        result, generation = await _call_session_method(get_with_generation, read_items)
        wrapper._session_compaction_generation = generation  # type: ignore[attr-defined]
        return cast(list[TResponseInputItem], result)
    return await read_items()


async def _session_add_items(
    session: Session,
    items: list[TResponseInputItem],
    *,
    wrapper: RunContextWrapper[Any] | None = None,
    generated_markers: tuple[int, ...] = (),
) -> int | None:
    """Append session items and return the verified branch tail, when available."""
    async with _session_append(bool(generated_markers)) as current:
        if generated_markers and not current:
            items = [item for index, item in enumerate(items) if index not in generated_markers]
            if not items:
                return None
        return await _append_session_batch(session, items, wrapper)


async def _append_session_batch(
    session: Session,
    items: list[TResponseInputItem],
    wrapper: RunContextWrapper[Any] | None,
) -> int | None:
    session_wrapper = _get_session_wrapper(session, wrapper)

    async def write_items() -> None:
        await _call_session_method(session.add_items, items, wrapper=session_wrapper)

    add_with_generation = getattr(session, "_add_items_with_generation", None)
    if wrapper is not None and callable(add_with_generation):
        expected_generation = getattr(wrapper, "_session_compaction_generation", None)
        # Carry the backend's append result through adapters without exposing the run context.
        scoped = isinstance(getattr(session, "_compaction_scope", None), tuple)
        tail = _CompactionTail() if scoped else None
        token = _compaction_tail.set(tail)
        try:
            generation = await _call_session_method(
                add_with_generation,
                write_items,
                expected_generation=expected_generation,
            )
        finally:
            _compaction_tail.reset(token)
        if tail is not None:
            wrapper._session_compaction_usage_target = (  # type: ignore[attr-defined]
                tail.usage_target if generation is not None else None
            )
        wrapper._session_compaction_generation = generation  # type: ignore[attr-defined]
        return tail.row_id if tail is not None and generation is not None else None
    await write_items()
    return None


async def _session_pop_item(
    session: Session,
    *,
    wrapper: RunContextWrapper[Any] | None = None,
) -> TResponseInputItem | None:
    """Pop a session item while preserving the legacy method call shape."""
    wrapper = _get_session_wrapper(session, wrapper)
    return cast(
        TResponseInputItem | None,
        await _call_session_method(session.pop_item, wrapper=wrapper),
    )


def resolve_nested_history_owned_session_item_refs(
    session_items: Sequence[RunItem],
    current_input: str | Sequence[TResponseInputItem],
    history_owned_items: Sequence[NestedHistoryOwnedItem],
) -> list[NestedHistoryOwnedItemRef]:
    """Locate explicitly owned nested-history occurrences in full session history."""
    if not history_owned_items or isinstance(current_input, str):
        return []

    session_indexes_by_identity: dict[int, deque[int]] = {}
    session_indexes_by_occurrence_key: dict[str, deque[int]] = {}
    for index, session_item in enumerate(session_items):
        session_indexes_by_identity.setdefault(id(session_item), deque()).append(index)
        occurrence_key = nested_history_run_item_occurrence_key(session_item)
        if occurrence_key is not None:
            session_indexes_by_occurrence_key.setdefault(occurrence_key, deque()).append(index)

    used_session_indexes: set[int] = set()
    resolved: list[NestedHistoryOwnedItemRef] = []

    def _peek_unused(candidates: deque[int] | None) -> int | None:
        while candidates and candidates[0] in used_session_indexes:
            candidates.popleft()
        return candidates[0] if candidates else None

    for owned_item in history_owned_items:
        if owned_item.input_index >= len(current_input):
            continue
        input_item = current_input[owned_item.input_index]
        if digest_input_item(input_item) != owned_item.digest:
            continue

        occurrence_key = nested_history_run_item_occurrence_key(owned_item.run_item)
        identity_index = (
            _peek_unused(session_indexes_by_identity.get(id(owned_item.run_item)))
            if owned_item.run_item is not None
            else None
        )
        occurrence_index = (
            _peek_unused(session_indexes_by_occurrence_key.get(occurrence_key))
            if occurrence_key is not None
            else None
        )
        candidate_indexes = [
            index for index in (identity_index, occurrence_index) if index is not None
        ]
        if not candidate_indexes:
            continue
        session_index = min(candidate_indexes)
        session_input = run_item_to_input_item(session_items[session_index])
        if session_input is None or digest_input_item(session_input) != owned_item.digest:
            continue
        used_session_indexes.add(session_index)
        session_item = session_items[session_index]
        ensure_nested_history_run_item_occurrence_key(session_item)
        resolved.append(
            NestedHistoryOwnedItemRef(
                session_index=session_index,
                digest=owned_item.digest,
                input_index=owned_item.input_index,
                run_item=session_item,
                input_item=input_item,
            )
        )
    return resolved


def reconcile_nested_history_owned_session_item_refs(
    session_items: Sequence[RunItem],
    previous_refs: Sequence[NestedHistoryOwnedItemRef],
    previous_input: str | Sequence[TResponseInputItem],
    current_input: str | Sequence[TResponseInputItem],
    history_owned_items: Sequence[NestedHistoryOwnedItem],
) -> list[NestedHistoryOwnedItemRef]:
    """Retain surviving ownership and add provenance introduced by a history rewrite."""
    _, retained_refs = reconcile_nested_history_owned_input_after_rewrite(
        previous_input,
        current_input,
        previous_refs,
    )
    new_refs = resolve_nested_history_owned_session_item_refs(
        session_items,
        current_input,
        history_owned_items,
    )
    retained_set = set(retained_refs)
    return retained_refs + [item_ref for item_ref in new_refs if item_ref not in retained_set]


async def prepare_input_with_session(
    input: str | list[TResponseInputItem],
    session: Session | None,
    session_input_callback: SessionInputCallback | None,
    session_settings: SessionSettings | None = None,
    *,
    include_history_in_prepared_input: bool = True,
    preserve_dropped_new_items: bool = False,
    session_reasoning_ids: set[str] | None = None,
    reasoning_item_id_policy: ReasoningItemIdPolicy | None = None,
    wrapper: RunContextWrapper[Any] | None = None,
) -> tuple[str | list[TResponseInputItem], list[TResponseInputItem]]:
    """Prepare model input from session history plus the new turn input.

    Returns a tuple of:

    1. The prepared input that should be sent to the model after normalization and dedupe.
    2. The subset of items that should be appended to the session store for this turn.

    The second value is intentionally not "everything returned by the callback". When a
    ``session_input_callback`` reorders or filters history, we still need to persist only the
    items that belong to the new turn. This function therefore compares the callback output
    against deep-copied history and new-input lists, first by object identity and then by
    content frequency, so retries and custom merge strategies do not accidentally re-persist
    old history as fresh input.
    """

    if wrapper is not None:
        # Fresh runs can reuse a context and its cumulative usage, but never the
        # previous run's compaction ownership. Resumed runs bypass input preparation.
        state = vars(wrapper)
        state.pop("_session_compaction_generation", None)
        state.pop("_session_compaction_completed", None)
        state.pop("_session_compaction_usage_target", None)

    if session is None:
        return input, []

    resolved_settings = getattr(session, "session_settings", None) or SessionSettings()
    if session_settings is not None:
        resolved_settings = resolved_settings.resolve(session_settings)

    history_window_limit = resolved_settings.limit
    if resolved_settings.limit is not None:
        history = await _session_get_items(
            session,
            limit=resolved_settings.limit,
            wrapper=wrapper,
            for_run_input=True,
        )
    else:
        # A wrapper can delegate the default read to a store that applies its own window.
        window = (
            _HistoryWindow()
            if session_input_callback is None and include_history_in_prepared_input
            else None
        )
        history = await _session_get_items(
            session,
            wrapper=wrapper,
            for_run_input=True,
            history_window=window,
        )
        if window is not None and window.limit is not None and window.limit > 0:
            history_window_limit = window.limit
    _raise_if_stopped()
    is_openai_conversation_session = isinstance(session, OpenAIConversationsSession)
    converted_history = [
        strip_internal_input_item_metadata(ensure_input_item_format(item)) for item in history
    ]
    if not is_openai_conversation_session:
        # History written before the caller opted into "omit" still carries server-assigned
        # reasoning IDs. Apply the policy on read too, the same way `save_result_to_session`
        # applies it on write, so replaying that history cannot 404 on a stale `rs_...` ID.
        converted_history = apply_reasoning_item_id_policy(
            converted_history, reasoning_item_id_policy
        )

    new_input_list = [
        ensure_input_item_format(item) for item in ItemHelpers.input_to_new_input_list(input)
    ]

    prune_history_indexes: set[int] = set()
    output_pruning_indexes: set[int] | None = None

    if session_input_callback is None or not include_history_in_prepared_input:
        prepared_items_raw: list[TResponseInputItem] = (
            converted_history + new_input_list
            if include_history_in_prepared_input
            else list(new_input_list)
        )
        appended_items = list(new_input_list)
        if include_history_in_prepared_input:
            prune_history_indexes = set(range(len(converted_history)))
            if session_input_callback is None and history_window_limit is not None:
                output_pruning_indexes = set(prune_history_indexes)
                if len(converted_history) == history_window_limit:
                    _omit_boundary_assistant_message_ids(converted_history)
    else:
        if not callable(session_input_callback):
            raise UserError(
                f"Invalid `session_input_callback` value: {session_input_callback}. "
                "Choose between `None` or a custom callable function."
            )
        history_for_callback = copy.deepcopy(converted_history)
        new_items_for_callback = copy.deepcopy(new_input_list)
        # Keep the original history objects alive so their identities remain valid even if the
        # callback removes them from the list it receives.
        original_history_objects = list(history_for_callback)
        original_history_object_ids = {id(item) for item in original_history_objects}
        combined = session_input_callback(history_for_callback, new_items_for_callback)
        if inspect.isawaitable(combined):
            combined = await combined
        if not isinstance(combined, list):
            raise UserError("Session input callback must return a list of input items.")

        # The callback may reorder, drop, or duplicate items. Keep separate reference maps for
        # the copied history and copied new-input lists so we can reconstruct which output items
        # belong to the new turn and therefore still need to be persisted.
        history_refs = _build_reference_map(
            history_for_callback,
            ignore_openai_conversation_item_ids=is_openai_conversation_session,
        )
        new_refs = _build_reference_map(new_items_for_callback)
        history_counts = _build_frequency_map(
            history_for_callback,
            ignore_openai_conversation_item_ids=is_openai_conversation_session,
        )
        new_counts = _build_frequency_map(new_items_for_callback)

        appended: list[Any] = []
        for combined_index, item in enumerate(combined):
            history_key = _session_item_key(
                item,
                ignore_openai_conversation_item_ids=is_openai_conversation_session,
            )
            new_key = _session_item_key(item)
            if _consume_reference(new_refs, new_key, item):
                new_counts[new_key] = max(new_counts.get(new_key, 0) - 1, 0)
                if id(item) in original_history_object_ids:
                    prune_history_indexes.add(combined_index)
                else:
                    appended.append(item)
                continue
            if _consume_reference(history_refs, history_key, item):
                history_counts[history_key] = max(history_counts.get(history_key, 0) - 1, 0)
                prune_history_indexes.add(combined_index)
                continue
            if id(item) in original_history_object_ids:
                prune_history_indexes.add(combined_index)
                continue
            if history_counts.get(history_key, 0) > 0:
                history_counts[history_key] = history_counts.get(history_key, 0) - 1
                prune_history_indexes.add(combined_index)
                continue
            if new_counts.get(new_key, 0) > 0:
                new_counts[new_key] = max(new_counts.get(new_key, 0) - 1, 0)
                appended.append(item)
                continue
            appended.append(item)

        appended_items = [ensure_input_item_format(item) for item in appended]

        if include_history_in_prepared_input:
            prepared_items_raw = combined
        elif appended_items:
            prepared_items_raw = appended_items
        else:
            prepared_items_raw = new_items_for_callback if preserve_dropped_new_items else []

    # Normalize exactly as the runtime does elsewhere so the prepared model input and the
    # persisted session items are derived from the same item shape and dedupe rules.
    if is_openai_conversation_session and prune_history_indexes:
        prepared_items_raw = _sanitize_openai_conversation_history_items_for_model_input(
            prepared_items_raw,
            prune_history_indexes,
        )
    prepared_as_inputs = [ensure_input_item_format(item) for item in prepared_items_raw]
    filtered = drop_orphan_function_calls(
        prepared_as_inputs,
        pruning_indexes=prune_history_indexes,
        output_pruning_indexes=output_pruning_indexes,
        preserve_pending_async_calls=True,
    )
    normalized = normalize_input_items_for_api(filtered)
    deduplicated = deduplicate_input_items_preferring_latest(normalized)

    appended_as_inputs = [ensure_input_item_format(item) for item in appended_items]
    to_append = normalize_input_items_for_api(appended_as_inputs)
    validate_run_settings(items=to_append)
    if session_reasoning_ids is not None and not is_openai_conversation_session:
        # A callback can reorder the inputs. Never claim an ID also supplied by the caller.
        history_ids = reasoning_item_ids(converted_history)
        if history_ids:
            history_ids.intersection_update(reasoning_item_ids(deduplicated))
            history_ids.difference_update(
                reasoning_item_ids(new_input_list), reasoning_item_ids(to_append)
            )
            session_reasoning_ids.update(history_ids)
    return deduplicated, to_append


async def persist_session_items_for_guardrail_trip(
    session: Session | None,
    server_conversation_tracker: OpenAIServerConversationTracker | None,
    session_input_items_for_persistence: list[TResponseInputItem] | None,
    original_user_input: str | list[TResponseInputItem] | None,
    run_state: RunState | None,
    store: bool | None = None,
    wrapper: RunContextWrapper[Any] | None = None,
) -> list[TResponseInputItem] | None:
    """
    Persist input items when a guardrail tripwire is triggered.
    """
    if session is None or server_conversation_tracker is not None:
        return session_input_items_for_persistence

    updated_session_input_items = session_input_items_for_persistence
    if updated_session_input_items is None and original_user_input is not None:
        updated_session_input_items = ItemHelpers.input_to_new_input_list(original_user_input)

    input_items_for_save: list[TResponseInputItem] = (
        updated_session_input_items if updated_session_input_items is not None else []
    )
    await save_result_to_session(
        session,
        input_items_for_save,
        [],
        run_state,
        store=store,
        wrapper=wrapper,
    )
    return updated_session_input_items


def _is_plain_function_batch(items: list[RunItem]) -> bool:
    """Check whether session membership follows from distinct native call and output IDs.

    Custom items can run user code during equality checks. For one agent's plain
    function records, distinct IDs settle equality before any Python tool output.
    """
    # Avoid building two sets for fewer than four call/output pairs.
    if type(items) is not list or len(items) < 8 or type(items[0]) is not ToolCallItem:
        return False
    agent = items[0].agent
    if type(agent) is not Agent:
        return False
    calls: set[str] = set()
    outputs: set[str] = set()
    for item in items:
        if type(item) is ToolCallItem:
            call = item.raw_item
            if (
                type(call) is not ResponseFunctionToolCall
                or getattr(call, "__pydantic_private__", None) is not None
                or call.model_extra
            ):
                return False
            fields: Mapping[str, object] = vars(call)
            expected_type = "tool_call_item"
            ids = calls
        elif type(item) is ToolCallOutputItem and type(item.raw_item) is dict:
            fields = item.raw_item
            expected_type = "tool_call_output_item"
            ids = outputs
        else:
            return False
        if item.agent is not agent or type(item.type) is not str or item.type != expected_type:
            return False
        if any(
            type(key) is not str
            or (value is not None and type(value) is not str and type(value) is not bool)
            for key, value in fields.items()
        ):
            return False
        call_id = fields.get("call_id")
        if type(call_id) is not str or not call_id or call_id in ids:
            return False
        ids.add(call_id)
    return calls == outputs


def session_items_for_turn(turn_result: SingleStepResult) -> list[RunItem]:
    """Return the items to persist for a turn, preferring session_step_items when set."""
    items = (
        turn_result.session_step_items
        if turn_result.session_step_items is not None
        else turn_result.new_step_items
    )
    return list(items)


def resumed_failure_items(
    run_state: RunState, agent: Agent[Any], run_config: RunConfig
) -> list[RunItem]:
    """Expose accepted checkpoint outputs without marking them as already persisted."""
    public_items = list(run_state._session_items)
    if _should_defer_interrupted_session_items(agent, run_config):
        return public_items
    boundary = _current_response_boundary((), run_state._last_processed_response, run_state)
    if boundary.unpublished_prefix:
        return public_items
    return public_items + boundary.pending_items(run_state._generated_items, public_items)


_SearchItem = ToolSearchCallItem | ToolSearchOutputItem


def _search_pairs(items: dict[int, _SearchItem]) -> dict[int, int]:
    """Map each search output to its request, preserving positions in the source list."""
    positions = list(items)
    payloads = [item.to_input_item() for item in items.values()]
    pairs = {
        positions[output]: positions[call]
        for call, output in _anonymous_tool_search_pairs(payloads).items()
    }
    named: dict[str, int] = {}
    for index, payload in zip(positions, payloads, strict=True):
        call_id = payload.get("call_id")
        if not isinstance(call_id, str):
            continue
        if isinstance(items[index], ToolSearchCallItem):
            named[call_id] = index
        elif call_id in named:
            pairs[index] = named.pop(call_id)
    return pairs


def _filtered_search_pairs(
    items: dict[int, _SearchItem],
    original_pairs: dict[int, int],
    identities: dict[int, int],
    replacements: dict[int, int],
) -> dict[int, int]:
    """Reserve original pairs before replaying the filter's remaining replacements."""
    positions: dict[int, list[int]] = {}
    for index in items:
        source = identities.get(index, replacements.get(index))
        if source is not None:
            positions.setdefault(source, []).append(index)

    pairs: dict[int, int] = {}
    inferred: dict[int, int] = {}
    remaining = items.copy()
    for result, call in original_pairs.items():
        requests = positions.get(call, ())
        outputs = positions.get(result, ())
        if len(requests) != 1 or len(outputs) != 1:
            continue
        request, output = requests[0], outputs[0]
        call_id = items[request].to_input_item().get("call_id")
        output_id = items[output].to_input_item().get("call_id")
        compatible = request < output and call_id == output_id
        if request in identities and output in identities:
            # Conflicting identified endpoints cannot be reassigned to other searches.
            if compatible:
                pairs[output] = request
            del remaining[request], remaining[output]
        elif compatible:
            inferred[output] = request

    def callback_pairs(records: dict[int, _SearchItem]) -> dict[int, int]:
        # All remaining pairs of identified endpoints would conflict.
        return {
            output: request
            for output, request in _search_pairs(records).items()
            if request not in identities or output not in identities
        }

    # An edit can make a result look like another. Use content only to resolve
    # partial selections without losing complete pairs supplied by the filter.
    ordered = callback_pairs(remaining)
    if inferred and len(ordered) * 2 < len(remaining):
        reserved = set(inferred).union(inferred.values())
        unmatched = {i: item for i, item in remaining.items() if i not in reserved}
        proposed = {**inferred, **callback_pairs(unmatched)}
        if len(proposed) >= len(ordered):
            ordered = proposed
    return {**pairs, **ordered}


def _handoff_search_selection(
    generated_items: Sequence[RunItem],
    history: Sequence[RunItem],
    split: int,
    response_items: Sequence[RunItem],
) -> tuple[set[int], dict[int, int]]:
    """Return excluded positions and requests that must move with selected results."""
    filtered = {
        i: item
        for i, item in enumerate(history)
        if isinstance(item, (ToolSearchCallItem, ToolSearchOutputItem))
    }
    if not filtered:
        return set(), {}

    current_keys = {
        nested_history_run_item_occurrence_key(item)
        for item in response_items
        if isinstance(item, (ToolSearchCallItem, ToolSearchOutputItem))
    }
    originals = {
        i: item
        for i, item in enumerate(generated_items)
        if isinstance(item, (ToolSearchCallItem, ToolSearchOutputItem))
    }
    original_pairs = _search_pairs(originals)
    by_identity: dict[str, int] = {}
    by_content: dict[tuple[int, str], set[int]] = {}
    outputs_per_agent: Counter[int] = Counter()

    def content(item: _SearchItem) -> tuple[int, str] | None:
        # A rebuilt item can lose both IDs but still carry its originating agent.
        signature = fingerprint_input_item(
            {**item.to_input_item(), "call_id": None}, ignore_ids_for_matching=True
        )
        return (id(item.agent), signature) if signature is not None else None

    for index, item in originals.items():
        if isinstance(item, ToolSearchOutputItem):
            outputs_per_agent[id(item.agent)] += 1
        payload = item.to_input_item()
        # A named result may lose its call ID while retaining the typed provider ID.
        provider = _dedupe_key(
            cast(TResponseInputItem, {"type": payload["type"], "id": payload.get("id")})
        )
        for key in (nested_history_run_item_occurrence_key(item), _dedupe_key(payload), provider):
            if key is not None:
                by_identity[key] = index
        if (signature := content(item)) is not None:
            by_content.setdefault(signature, set()).add(index)

    identities: dict[int, int] = {}
    candidates: dict[int, set[int]] = {}
    rebuilt: set[int] = set()
    for index, item in filtered.items():
        key = nested_history_run_item_occurrence_key(item) or _dedupe_key(item.to_input_item())
        if key is not None:
            if key in by_identity:
                identities[index] = by_identity[key]
                candidates[index] = {by_identity[key]}
            else:
                candidates[index] = set()
        else:
            rebuilt.add(index)
            # A filter can copy any result and rewrite its tools to match another one.
            # Without identity, only an explicitly selected request can resolve that ambiguity.
            if (
                index >= split
                and isinstance(item, ToolSearchOutputItem)
                and outputs_per_agent[id(item.agent)] > 1
            ):
                candidates[index] = set()
                continue
            signature = content(item)
            candidates[index] = by_content.get(signature, set()) if signature is not None else set()

    prefix = {i: item for i, item in filtered.items() if i < split}
    selected = {i: item for i, item in filtered.items() if i >= split}
    excluded = set(filtered)

    # Account for identified endpoints before matching redacted earlier pairs.
    # A changed payload can still belong to a retained pair when no current
    # or selected endpoint of that kind could compete for the same position.
    accounted = set(identities.values())
    remaining: dict[tuple[int, str], set[int]] = {}
    competing = {(id(selected[i].agent), selected[i].type) for i in rebuilt if i in selected}
    for index, item in originals.items():
        if index in accounted:
            continue
        kind = (id(item.agent), item.type)
        remaining.setdefault(kind, set()).add(index)
        owner = nested_history_run_item_occurrence_key(item)
        if owner is None or owner in current_keys:
            competing.add(kind)

    def prefix_sources(index: int) -> set[int]:
        item = prefix[index]
        kind = (id(item.agent), item.type)
        if index in rebuilt and kind not in competing:
            # If all competitors are accounted for, redacted content cannot
            # distinguish the remaining earlier items.
            return remaining.get(kind, set())
        return candidates[index]

    earlier_pairs = {
        result
        for result, call in original_pairs.items()
        if (owner := nested_history_run_item_occurrence_key(originals[call])) is not None
        and owner not in current_keys
    }
    claims = Counter(
        source
        for index, matches in candidates.items()
        if (index in rebuilt or index in selected) and len(matches) == 1
        for source in matches
    )

    # Match replacements to individual originals before using filtered order.
    # A model-only replacement can also have its original in the unchanged prefix.
    replacements: dict[int, int] = {}
    selected_sources = {source for index, source in identities.items() if index in selected}
    for index in rebuilt:
        item = filtered[index]
        if isinstance(item, ToolSearchOutputItem):
            # Redaction can make a result match a different original. A content match
            # cannot identify its source while another result is unaccounted for.
            missing = remaining.get((id(item.agent), item.type), set())
            if len(missing) > 1 or not missing.issubset(candidates[index]):
                candidates[index] = set()
                continue
        possible = candidates[index] - accounted
        if not possible and index in selected:
            possible = candidates[index] - selected_sources
        if len(possible) == 1:
            source = next(iter(possible))
            if claims[source] <= 1:
                replacements[index] = source

    retained = _filtered_search_pairs(selected, original_pairs, identities, replacements)
    prior = _filtered_search_pairs(prefix, original_pairs, identities, replacements)
    for output, request in prior.items():
        if current_keys or selected:
            # Keep a complete filtered pair only if every possible origin predates the pause.
            sources = prefix_sources(request)
            matches = {
                result for result in prefix_sources(output) if original_pairs.get(result) in sources
            }
            if not matches or not matches.issubset(earlier_pairs):
                continue
        retained[output] = request
    excluded.difference_update(retained, retained.values())

    # An identified request owns its source. Only compare content for unclaimed requests.
    available: dict[tuple[int, object], list[int]] = {}
    for index, item in prefix.items():
        if index in excluded and isinstance(item, ToolSearchCallItem):
            call_id = item.to_input_item().get("call_id")
            for source in candidates[index]:
                if index in rebuilt and source in accounted:
                    continue
                available.setdefault((source, call_id), []).append(index)

    for index, item in selected.items():
        if index not in excluded or not isinstance(item, ToolSearchOutputItem):
            continue
        if len(candidates[index]) != 1:
            continue
        output = next(iter(candidates[index]))
        if index in rebuilt and claims[output] > 1:
            continue
        original_request = original_pairs.get(output)
        if original_request is None:
            continue
        call_id = item.to_input_item().get("call_id")
        requests = available.get((original_request, call_id), ())
        if len(requests) != 1 or requests[0] not in excluded:
            continue
        call = requests[0]
        excluded.difference_update((call, index))
        retained[index] = call

    # A single moved result can cross another retained pair. Keep its request
    # beside it whenever replay would associate a different request.
    replay = _search_pairs({i: item for i, item in filtered.items() if i not in excluded})
    moved = {call: output for output, call in retained.items() if replay.get(output) != call}
    return excluded, moved


def _handoff_model_items(
    history: list[RunItem],
    *,
    split: int,
    response_items: Sequence[RunItem],
    original_items: Sequence[RunItem],
    output_start: int | None,
) -> tuple[list[RunItem], int | None]:
    """Apply input_items and retain the ordering boundary for surviving local outputs."""
    # Older checkpoints can store local outputs separately from their processed calls.
    # Match unmarked items by replay identity, including the expected typed output.
    current_keys = {
        key
        for item in response_items
        if (key := nested_history_run_item_occurrence_key(item)) is not None
    }
    current = run_items_to_input_items(response_items)

    def response_identity(item: TResponseInputItem) -> tuple[str, object] | None:
        identity = _dedupe_key(item)
        if identity is None:
            return None
        # Only program results can repeat under the same call ID across turns.
        return identity, item.get("id") if item.get("type") == "program_output" else None

    current_ids = {response_identity(item) for item in current} - {None}
    current_requests = {_held_pair_identity(item) for item in current} - {None}

    excluded, moved = _handoff_search_selection(original_items, history, split, response_items)
    model_items = [
        item for index, item in enumerate(history[split:], split) if index not in excluded
    ]
    selected = run_items_to_input_items(model_items)
    selected_ids = {_dedupe_key(item) for item in selected} - {None}
    selected_outputs = {tool_output_identity(item) for item in selected} - {None}
    requests: dict[int, TResponseInputItem] = {}
    for index, item in enumerate(history[:split]):
        if isinstance(
            item,
            (
                InputItem,
                MessageOutputItem,
                CompactionItem,
                ReasoningItem,
                ToolSearchCallItem,
                ToolSearchOutputItem,
            ),
        ):
            continue
        key = nested_history_run_item_occurrence_key(item)
        if key is not None and key not in current_keys:
            continue
        payload = run_item_to_input_item(item)
        if payload is None:
            continue
        if (
            key is None
            and response_identity(payload) not in current_ids
            and tool_output_identity(payload) not in current_requests
        ):
            continue

        # Replay resolves local outputs and active parent programs.
        excluded.add(index)
        if _dedupe_key(payload) not in selected_ids and (
            _held_pair_identity(payload) in selected_outputs or payload.get("type") == "program"
        ):
            requests[index] = payload

    # Leave the callback's original prefix intact for deferred session redaction.
    required = _held_items_safe_to_settle(list(requests.values()), model_items, None)
    retained = {id(item) for item in required}
    excluded.difference_update(index for index, item in requests.items() if id(item) in retained)
    kept: list[RunItem] = []
    deferred: dict[int, list[RunItem]] = {}
    projected_start = None
    for index, item in enumerate(history):
        if index not in excluded and index not in moved:
            if index in deferred:
                kept.extend(deferred[index])
            # Only local outputs are sortable. Their positions are stable even when a
            # later exclusion removes reasoning or moves a search request.
            if (
                projected_start is None
                and output_start is not None
                and index >= output_start
                and isinstance(item, ToolCallOutputItem)
            ):
                projected_start = len(kept)
            kept.append(item)
            continue
        # Reasoning belongs to the immediately following model item.
        start = len(kept)
        while start and isinstance(kept[start - 1], ReasoningItem):
            start -= 1
        if index in moved:
            deferred[moved[index]] = [*kept[start:], item]
        del kept[start:]
    return kept, projected_start


def resumed_turn_items(
    turn_result: SingleStepResult, session_items: list[RunItem], run_state: RunState
) -> tuple[list[RunItem], list[RunItem], list[RunItem]]:
    """Order this attempt's pending outputs and preserve previously published history."""
    boundary = _current_response_boundary((), run_state._last_processed_response, run_state)
    call_positions: dict[str, int] = {}
    for index, output in enumerate(turn_result.model_response._ordered_output()):
        if (call_id := extract_tool_call_id(output)) is not None:
            call_positions.setdefault(call_id, index)
    # Locate the response in the callback's history before selection removes its anchors.
    generated_items = turn_result.pre_step_items + turn_result.new_step_items
    anchors = generated_items
    if turn_result.handoff_input_filtered:
        # Search wrappers are isolated before the callback. Resolve their original occurrences
        # only for the ordering lookup, leaving the filtered model payloads untouched.
        searches: dict[str, RunItem] = {
            key: item
            for item in boundary.processed_items
            if isinstance(item, (ToolSearchCallItem, ToolSearchOutputItem))
            and (key := nested_history_run_item_occurrence_key(item)) is not None
        }
        if searches:
            anchors = [
                searches.get(key, item)
                if isinstance(item, (ToolSearchCallItem, ToolSearchOutputItem))
                and (key := nested_history_run_item_occurrence_key(item)) is not None
                else item
                for item in generated_items
            ]
    generated_output_start = _identity_sequence_start(anchors, boundary.processed_items)
    session_output_start = boundary.session_output_start
    if generated_output_start is not None:
        generated_output_start += len(boundary.processed_items)
    if turn_result.handoff_input_filtered and turn_result.session_step_items is not None:
        generated_items, generated_output_start = _handoff_model_items(
            generated_items,
            split=len(turn_result.pre_step_items),
            response_items=boundary.items,
            original_items=run_state._generated_items,
            output_start=generated_output_start,
        )
    generated_items = order_current_turn_tool_outputs(
        generated_items,
        start=generated_output_start,
        call_positions=call_positions,
        published_items=(
            session_items[session_output_start:] if session_output_start is not None else ()
        ),
    )
    turn_session_items = order_current_turn_tool_outputs(
        session_items_for_turn(turn_result), start=0, call_positions=call_positions
    )
    session_items = [*session_items, *turn_session_items]
    return generated_items, session_items, turn_session_items


def _withhold_recovered_live_answer(state: RunState[Any], turn: SingleStepResult) -> bool:
    """Keep a recovered live answer out of replay until its guardrails allow publication."""
    step = state._current_step
    if not (
        isinstance(step, NextStepInterruption)
        and step.response_accepted
        and isinstance(turn.next_step, NextStepFinalOutput)
        and turn.next_step.accepts_followup
        and not turn.has_recovered_items
    ):
        return False
    turn.processed_response = state._last_processed_response
    state._last_processed_response = None
    state._model_responses = state._model_responses[:-1]
    state._current_step = NextStepRunAgain()
    return True


def update_run_state_after_resume(
    run_state: RunState,
    *,
    turn_result: SingleStepResult,
    generated_items: list[RunItem],
    session_items: list[RunItem] | None = None,
) -> None:
    """Update run state fields after resolving an interruption."""
    run_state._original_input = copy_input_items(turn_result.original_input)
    next_step = turn_result.next_step
    if isinstance(next_step, NextStepInterruption) and turn_result.processed_response is not None:
        # Both input and result checkpoints now carry the newly offered approval.
        turn_result.processed_response = turn_result.processed_response._published()
        run_state._last_processed_response = turn_result.processed_response
    if isinstance(next_step, NextStepHandoff):
        # The target agent is already committed, so the rest of the turn is an ordinary
        # "run again". Normalizing here, before the fallible Session append, lets the existing
        # pending-write checkpoint carry the handoff batch without a new persisted step type.
        run_state._current_agent = next_step.new_agent
        if turn_result.handoff_input_filtered and run_state._last_processed_response is not None:
            # The filter has committed the model history. Keep the tool bindings for
            # checkpoint validation, but leave no source items for a retry to merge.
            run_state._last_processed_response = replace(
                run_state._last_processed_response, new_items=[]
            )
        next_step = NextStepRunAgain()
    run_state._current_step = next_step  # type: ignore[assignment]
    run_state._retain_history(list(generated_items), session_items)


async def _apply_post_write_compaction(
    session: Session,
    *,
    response_id: str | None,
    store: bool | None,
    has_local_tool_outputs: bool,
    wrapper: RunContextWrapper[Any] | None = None,
) -> None:
    """Evaluate deferred/forced Responses compaction for a settled session append.

    Notify the session of the saved response even when a stop skips automatic compaction.

    Shared by the immediate-write path in ``save_result_to_session`` and the checkpoint
    replay path in ``resume_pending_session_write``, so a batch that only settles later
    (via a separate resume) still gets the same compaction decision it would have gotten
    had the original append succeeded inline. ``wrapper`` is the caller's raw (pre-gating)
    context wrapper; it is used as-is for ``run_compaction`` and re-gated here for
    ``_defer_compaction``, mirroring the two call sites this helper replaces.
    """
    if not response_id or not is_openai_responses_compaction_aware_session(session):
        return

    if has_local_tool_outputs:
        defer_compaction = getattr(session, "_defer_compaction", None)
        if callable(defer_compaction):
            # Carry the originating read through the deferred decision without exposing
            # the run context to a backend that does not accept it.
            ownership = {}
            if isinstance(getattr(session, "_compaction_scope", None), tuple):
                ownership["expected_generation"] = getattr(
                    wrapper, "_session_compaction_generation", None
                )
            await _call_session_method(
                defer_compaction,
                response_id,
                store=store,
                wrapper=_get_session_wrapper(session, wrapper),
                **ownership,
            )
        logger.debug(
            "skip: deferring compaction for response %s due to local tool outputs",
            response_id,
        )
        return

    deferred_response_id = None
    get_deferred = getattr(session, "_get_deferred_compaction_response_id", None)
    if callable(get_deferred):
        deferred_response_id = get_deferred()
    force_compaction = deferred_response_id is not None
    if force_compaction:
        logger.debug(
            "compact: forcing for response %s after deferred %s",
            response_id,
            deferred_response_id,
        )
    compaction_args: OpenAIResponsesCompactionArgs = {
        "response_id": response_id,
        "force": force_compaction,
    }
    if store is not None:
        compaction_args["store"] = store
    if wrapper is not None:
        wrapper._session_compaction_is_automatic = True  # type: ignore[attr-defined]
    try:
        await _call_session_method(
            session.run_compaction,
            compaction_args,
            wrapper=wrapper,
        )
    finally:
        if wrapper is not None:
            wrapper._session_compaction_is_automatic = False  # type: ignore[attr-defined]


async def save_result_to_session(
    session: Session | None,
    original_input: str | list[TResponseInputItem],
    new_items: list[RunItem],
    run_state: RunState | None = None,
    *,
    response_id: str | None = None,
    reasoning_item_id_policy: ReasoningItemIdPolicy | None = None,
    store: bool | None = None,
    wrapper: RunContextWrapper[Any] | None = None,
    resumed_write_state: RunState | None = None,
    settling_held_batch: bool = False,
) -> int:
    """
    Persist a turn to the session store, keeping track of what was already saved so retries
    during streaming do not duplicate tool outputs or inputs.

    ``settling_held_batch`` marks the calls that carry a withheld batch through
    ``original_input``; only those look for local tool outputs in that slot, because on
    an ordinary save the same slot holds the caller's own input. Those calls also count
    the batch items this append actually wrote, which is not the batch's raw length: a
    resolved turn re-delivers the outputs the batch already folded in and they dedup
    away here.

    Returns:
        The number of new run items persisted for this call, plus the settled batch
        items when ``settling_held_batch`` is set.
    """
    already_persisted = run_state._current_turn_persisted_item_count if run_state is not None else 0

    if session is None:
        return 0

    compaction_wrapper = wrapper
    wrapper = _get_session_wrapper(session, wrapper)

    new_run_items: list[RunItem]
    if already_persisted >= len(new_items):
        new_run_items = []
    else:
        new_run_items = new_items[already_persisted:]
    if (
        run_state is not None
        and new_items
        and new_run_items
        and (already_persisted or not _is_plain_function_batch(new_items))
    ):
        # With no persisted prefix, every member of a plain batch is already in the slice.
        # Keep the original comparisons for custom items and partially persisted turns.
        missing_outputs = [
            item
            for item in new_items
            if item.type == "tool_call_output_item" and item not in new_run_items
        ]
        if missing_outputs:
            new_run_items = missing_outputs + new_run_items

    input_list: list[TResponseInputItem] = []
    if original_input:
        input_list = normalize_input_items_for_api(
            [
                ensure_input_item_format(item)
                for item in ItemHelpers.input_to_new_input_list(original_input)
            ]
        )

    is_openai_conversation_session = isinstance(session, OpenAIConversationsSession)
    resolved_reasoning_item_id_policy = (
        reasoning_item_id_policy
        if reasoning_item_id_policy is not None
        else (run_state._reasoning_item_id_policy if run_state is not None else None)
    )
    persistence_reasoning_item_id_policy = (
        None if is_openai_conversation_session else resolved_reasoning_item_id_policy
    )
    # Identify model markers before conversion loses their origin. A held batch
    # carries generated output in the slot otherwise used for caller input.
    marker_sources = {
        id(item) for item in input_list if settling_held_batch and item.get("type") == "compaction"
    }
    new_items_as_input: list[TResponseInputItem] = []
    for run_item in new_run_items:
        converted = run_item_to_input_item(run_item, persistence_reasoning_item_id_policy)
        if converted is None:
            continue
        new_items_as_input.append(ensure_input_item_format(converted))
        if isinstance(run_item, CompactionItem):
            marker_sources.add(id(new_items_as_input[-1]))

    ignore_ids_for_matching = _ignore_ids_for_matching(session)

    new_items_for_fingerprint = (
        [_sanitize_openai_conversation_item(item) for item in new_items_as_input]
        if is_openai_conversation_session
        else new_items_as_input
    )
    serialized_new_items = [
        _fingerprint_or_repr(item, ignore_ids_for_matching=ignore_ids_for_matching)
        for item in new_items_for_fingerprint
    ]

    items_to_save = deduplicate_input_items_preferring_latest(input_list + new_items_as_input)

    if is_openai_conversation_session and items_to_save:
        sanitized = [_sanitize_openai_conversation_item(item) for item in items_to_save]
        if marker_sources:
            marker_sources = {
                id(clean)
                for item, clean in zip(items_to_save, sanitized, strict=True)
                if id(item) in marker_sources
            }
        items_to_save = sanitized

    serialized_to_save: list[str] = [
        _fingerprint_or_repr(item, ignore_ids_for_matching=ignore_ids_for_matching)
        for item in items_to_save
    ]
    serialized_to_save_counts: dict[str, int] = {}
    for serialized in serialized_to_save:
        serialized_to_save_counts[serialized] = serialized_to_save_counts.get(serialized, 0) + 1

    saved_run_items_count = 0
    for serialized in serialized_new_items:
        if serialized_to_save_counts.get(serialized, 0) > 0:
            serialized_to_save_counts[serialized] -= 1
            saved_run_items_count += 1

    if is_openai_conversation_session:
        items_to_save = [
            item for item in items_to_save if not _is_unpersistable_for_openai_conversation(item)
        ]

    if len(items_to_save) == 0:
        if run_state is not None:
            run_state._current_turn_persisted_item_count = already_persisted + saved_run_items_count
        return saved_run_items_count

    has_local_tool_outputs = any(
        isinstance(item, ToolCallOutputItem | HandoffOutputItem | MCPApprovalResponseItem)
        for item in new_items
    ) or (
        settling_held_batch
        and any(item.get("type") in _LOCAL_CONTINUATION_OUTPUT_TYPES for item in items_to_save)
    )
    settled_batch_items = len(items_to_save) - saved_run_items_count if settling_held_batch else 0

    # Positions survive the detached copies used for pending writes.
    generated_markers = (
        tuple(i for i, item in enumerate(items_to_save) if id(item) in marker_sources)
        if marker_sources
        else ()
    )
    if resumed_write_state is not None:
        if resumed_write_state._pending_session_write is not None:
            raise UserError("Resolve the pending Session write before saving another batch")
        resumed_write_state._pending_session_write = {
            "session_id": session.session_id,
            "items": copy.deepcopy(items_to_save),
            "before": None,
            "persisted_count": (
                resumed_write_state._current_turn_persisted_item_count
                + saved_run_items_count
                + settled_batch_items
            ),
            "response_id": response_id,
            "store": store,
            "has_local_tool_outputs": has_local_tool_outputs,
        }
        # A failed append must retry against the original predecessor, even when
        # a newer writer supplied an identical message before reconciliation.
        if isinstance(getattr(session, "_compaction_scope", None), tuple):
            read_tail = getattr(session, "_compaction_tail_for_generation", None)
            if callable(read_tail):
                predecessor = read_tail(
                    getattr(compaction_wrapper, "_session_compaction_generation", None)
                )
                if predecessor is not None:
                    resumed_write_state._pending_session_write["compaction_tail_id"] = predecessor
        model_exchange = getattr(compaction_wrapper, "_session_compaction_model_exchange", None)
        if model_exchange is not None:
            resumed_write_state._pending_session_write["compaction_model_exchange"] = {
                "item_digests": list(model_exchange[0]),
                "reasoning_item_id_policy": model_exchange[1],
            }
        # resume_pending_session_write() applies post-write compaction itself once the
        # checkpoint settles, whether that happens inline below or on a later, separate
        # resume -- so it is not repeated after this call returns.
        await resume_pending_session_write(
            resumed_write_state,
            session,
            wrapper=compaction_wrapper,
            generated_markers=generated_markers,
        )
    else:
        await _session_add_items(
            session,
            items_to_save,
            wrapper=compaction_wrapper,
            generated_markers=generated_markers,
        )

    if run_state is not None:
        run_state._current_turn_persisted_item_count = already_persisted + saved_run_items_count

    if resumed_write_state is None:
        await _apply_post_write_compaction(
            session,
            response_id=response_id,
            store=store,
            has_local_tool_outputs=has_local_tool_outputs,
            wrapper=compaction_wrapper,
        )

    return saved_run_items_count + settled_batch_items


async def save_resumed_turn_items(
    *,
    session: Session | None,
    items: list[RunItem],
    persisted_count: int,
    response_id: str | None,
    reasoning_item_id_policy: ReasoningItemIdPolicy | None = None,
    store: bool | None = None,
    wrapper: RunContextWrapper[Any] | None = None,
    run_state: RunState | None = None,
    held_write: _PendingSessionWrite | None = None,
    claim_held: bool = False,
    handoff_input_filtered: bool = False,
    filtered_context_items: Sequence[RunItem] | None = None,
) -> int:
    """Persist resumed turn items and return the updated persisted count.

    ``held_write`` carries a claimed held batch (see ``take_held_session_write``) into
    the same append as the resolved turn's items, ahead of them. One ordered write
    keeps the interrupted ``function_call`` before its output and lets the whole batch
    register as the one pending append with digest-based crash recovery; settling the
    batch separately would either trip the single-slot rule or advance the persisted
    count and slice the resolved items out of their own save.
    """
    if session is None:
        return persisted_count
    if claim_held:
        held_write = take_held_session_write(run_state)
    settling_held = held_write is not None
    held_input = held_session_items_for_save(
        held_write,
        run_state,
        items,
        handoff_input_filtered=handoff_input_filtered,
        filtered_context_items=filtered_context_items,
        reasoning_item_id_policy=reasoning_item_id_policy,
    )
    if session is None or (not items and not held_input):
        return persisted_count
    if held_input:
        held_input = _held_items_safe_to_settle(
            held_input,
            items,
            reasoning_item_id_policy,
            pending_call_ids=_pending_approval_call_ids(run_state),
        )
    saved_count = await save_result_to_session(
        session,
        list(held_input) if held_input else [],
        list(items),
        None,
        response_id=response_id,
        reasoning_item_id_policy=reasoning_item_id_policy,
        store=store,
        wrapper=wrapper,
        settling_held_batch=settling_held,
        resumed_write_state=(
            run_state
            if run_state is not None
            and (
                isinstance(run_state._current_step, NextStepRunAgain | NextStepInterruption)
                # A settling held batch always registers, so a crash inside the append
                # fails closed with the batch recorded instead of silently losing the
                # only copy of an approved tool's call and output.
                or settling_held
            )
            else None
        ),
    )
    # Settled held items are this turn's persisted items too. Leaving them uncounted
    # would let a later gate-enabled resume pass the resumed-safety validation with a
    # zero count and re-append the stored calls through the final sweep; counting them
    # makes that resume fail fast on the existing persisted-items refusal instead. The
    # append reports them itself, because the raw batch length overcounts whatever the
    # dedup dropped and this count slices a later save of the same turn.
    return persisted_count + saved_count


def resumed_response_store(
    run_state: RunState | None, response_id: str | None, store: bool | None
) -> bool | None:
    """Resolve response-owned storage before settlement or redaction claims its batch."""
    pending = run_state._pending_session_write if run_state is not None else None
    if pending is not None and pending.get("held") and pending.get("response_id") == response_id:
        return pending.get("store", store)
    return store


async def persist_resumed_turn(
    *,
    run_state: RunState | None,
    session: Session | None,
    items: list[RunItem],
    persisted_count: int,
    response_id: str | None,
    defer_settlement: bool = False,
    reasoning_item_id_policy: ReasoningItemIdPolicy | None = None,
    store: bool | None = None,
    wrapper: RunContextWrapper[Any] | None = None,
    handoff_input_filtered: bool = False,
    filtered_context_items: Sequence[RunItem] | None = None,
    current_response_items: Sequence[RunItem] = (),
) -> int:
    """Fold, defer, or settle a resumed turn's authoritative Session view.

    Detached turns retain the view for reattachment. A gated re-interruption keeps
    deferring its write. Every other attached exit settles through the canonical
    append path, even when a filter emptied the turn: earlier accepted history can
    still remain in the held batch.
    """
    if handoff_input_filtered:
        # Only survivors of this response can retain its held payload. An earlier
        # response may contain identical text, including when a filter copies items.
        current_keys = {
            nested_history_run_item_occurrence_key(item) for item in current_response_items
        } - {None}
        current_requests = {
            key
            for item in current_response_items
            if (key := _held_pair_identity(run_item_to_input_item(item, reasoning_item_id_policy)))
            is not None
        }
        filtered_context_items = [
            item
            for item in filtered_context_items or ()
            if nested_history_run_item_occurrence_key(item) in current_keys
            # Public RunItem replacements can lose private occurrence metadata.
            or (
                nested_history_run_item_occurrence_key(item) is None
                and _held_pair_identity(run_item_to_input_item(item, reasoning_item_id_policy))
                in current_requests
            )
        ]
    if session is None:
        extend_held_session_write(
            run_state,
            run_items=items,
            run_items_are_the_session_view=True,
            handoff_input_filtered=handoff_input_filtered,
            filtered_context_items=filtered_context_items,
            reasoning_item_id_policy=reasoning_item_id_policy,
        )
        return persisted_count
    if defer_settlement and run_state is not None:
        defer_interrupted_session_write(
            run_state,
            session,
            run_items=items,
            reasoning_item_id_policy=reasoning_item_id_policy,
            response_id=response_id,
            store=store,
        )
        return persisted_count
    return await save_resumed_turn_items(
        run_state=run_state,
        session=session,
        items=items,
        claim_held=True,
        handoff_input_filtered=handoff_input_filtered,
        filtered_context_items=filtered_context_items,
        persisted_count=persisted_count,
        response_id=response_id,
        reasoning_item_id_policy=reasoning_item_id_policy,
        store=store,
        wrapper=wrapper,
    )


def _held_pair_identity(item: TResponseInputItem | None) -> tuple[str, str] | None:
    """Return the pairing key a held request kind must find an output for.

    The tool-call families come from the canonical ``_TOOL_CALL_TO_OUTPUT_TYPE`` map
    in ``run_internal.items``, which owns the call-to-output pairing rule; hosted MCP
    approvals pair outside that map, keyed by the canonical request identity with the
    response pointing back via ``approval_request_id``.
    """
    if not isinstance(item, dict):
        return None
    item_type = item.get("type")
    if item_type == "mcp_approval_request":
        identity = get_hosted_mcp_approval_request_identity(item)
        request_id = identity.request_id if identity is not None else None
        return (item_type, request_id) if request_id else None
    if item_type not in _TOOL_CALL_TO_OUTPUT_TYPE:
        return None
    call_id = item.get("call_id")
    return (item_type, call_id) if isinstance(call_id, str) and call_id else None


def _pending_approval_call_ids(run_state: RunState | None) -> set[str]:
    """Return the ids still awaiting approval on the state's current step."""
    if run_state is None or not isinstance(run_state._current_step, NextStepInterruption):
        return set()
    ids: set[str] = set()
    for approval in run_state._current_step.interruptions:
        raw = getattr(approval, "raw_item", None)
        for field in ("call_id", "id"):
            value = raw.get(field) if isinstance(raw, dict) else getattr(raw, field, None)
            if isinstance(value, str) and value:
                ids.add(value)
    return ids


def _held_items_safe_to_settle(
    held_items: Sequence[TResponseInputItem],
    run_items: Sequence[RunItem],
    reasoning_item_id_policy: ReasoningItemIdPolicy | None,
    *,
    pending_call_ids: set[str] | None = None,
) -> list[TResponseInputItem]:
    """Drop held calls whose outputs did not survive into the settling batch.

    A handoff ``input_filter`` may drop some resolved outputs while keeping others, so
    the settling batch being non-empty does not make it safe: a held ``function_call``
    settled without its output poisons the Session exactly as the orphaned output does.
    Pairing is the safety predicate, and for outputs folded on the current turn the
    pairing evidence comes from the resolved session view, not from the batch: the
    claim (``take_held_session_write``) and the detached merge drop those copies
    before this guard runs, so here a dropped output takes its call with it and a
    kept output keeps its call. Outputs folded on earlier turns are carried history
    and settle under the plain pairing rules, exactly as the eager path cannot
    unpersist earlier turns.

    ``pending_call_ids`` names calls whose approvals are still open on the current
    step: their outputs are missing because they have not run yet, not because a
    filter removed them, so they settle now and pair up at a later exit, exactly as a
    non-deferred park persists a call before its output exists.
    """
    pending_call_ids = pending_call_ids or set()
    working: list[TResponseInputItem] = list(held_items)
    # A call whose approval is still open is exempt from the orphan prune; the prune
    # only understands outputs, so the exemption rides in as a placeholder output that
    # is discarded with the rest of the context below.
    for item in held_items:
        key = _held_pair_identity(item)
        if key is not None and key[1] in pending_call_ids and key[0] != "mcp_approval_request":
            working.append(
                cast(
                    TResponseInputItem,
                    {"type": _TOOL_CALL_TO_OUTPUT_TYPE[key[0]], "call_id": key[1]},
                )
            )
    for run_item in run_items:
        converted = run_item_to_input_item(run_item, reasoning_item_id_policy)
        if converted is not None:
            working.append(converted)
    pruned = drop_orphan_function_calls(working)
    surviving = {id(item) for item in pruned}

    # Hosted MCP approvals pair outside the canonical map: a request settles only with
    # its response present or its approval still open.
    mcp_response_ids = {
        item.get("approval_request_id")
        for item in working
        if isinstance(item, dict) and item.get("type") == "mcp_approval_response"
    } | pending_call_ids

    kept: list[TResponseInputItem] = []
    for item in held_items:
        if isinstance(item, dict) and item.get("type") == "mcp_approval_request":
            key = _held_pair_identity(item)
            if key is not None and key[1] not in mcp_response_ids:
                continue
            kept.append(item)
        elif id(item) in surviving:
            kept.append(item)
    return kept


def _held_current_response_start(pending: _PendingSessionWrite, current_turn: int) -> int:
    boundary = pending.get("current_response")
    if boundary is None or boundary["turn"] != current_turn:
        return len(pending["items"])
    return boundary["start"]


def _held_view_fingerprint(item: TResponseInputItem) -> str:
    # Compare the persistence view on both sides. A detached resume still carries
    # provider IDs that a Conversations-backed park already removed.
    return _fingerprint_or_repr(
        _sanitize_openai_conversation_item(item), ignore_ids_for_matching=True
    )


def held_session_items_for_save(
    pending: _PendingSessionWrite | None,
    run_state: RunState | None,
    items: Sequence[RunItem],
    *,
    handoff_input_filtered: bool = False,
    filtered_context_items: Sequence[RunItem] | None = None,
    reasoning_item_id_policy: ReasoningItemIdPolicy | None = None,
) -> list[TResponseInputItem]:
    """Reconcile only the current response; earlier held turns are already accepted.

    The park records the response boundary before any approval executes. It therefore
    covers rejected approvals and outputs completed before the park as well as resumed
    tool outputs. A guarded final sweep replaces this suffix, not the whole record.
    """
    if pending is None:
        return []
    current_turn = run_state._current_turn if run_state is not None else 0
    start = _held_current_response_start(pending, current_turn)
    prior, current = pending["items"][:start], pending["items"][start:]
    policy = pending.get("reasoning_item_id_policy", reasoning_item_id_policy)
    converted = [
        value for item in items if (value := run_item_to_input_item(item, policy)) is not None
    ]
    current_requests = {key for item in current if (key := _held_pair_identity(item)) is not None}
    final_requests = {key for item in converted if (key := _held_pair_identity(item)) is not None}
    if current_requests and current_requests <= final_requests:
        return list(prior)
    if handoff_input_filtered:
        view = [
            *converted,
            *[
                value
                for item in filtered_context_items or ()
                if (value := run_item_to_input_item(item, policy)) is not None
            ],
        ]
        filtered_requests = {
            key: item for item in view if (key := _held_pair_identity(item)) is not None
        }

        def match_key(item: TResponseInputItem) -> tuple[str, object]:
            message_id = item.get("id") if item.get("type") == "message" else None
            return _held_view_fingerprint(item), message_id

        # Reserve matching message IDs before matching by content alone. Filters can reorder
        # equal messages, and a provider can reuse the same ID for multiple occurrences.
        current_keys = [match_key(item) for item in current]
        retained = Counter(match_key(item) for item in view)
        exact = Counter(current_keys) & retained
        remaining = Counter(fingerprint for fingerprint, _ in (retained - exact).elements())
        kept = []
        for item, match in zip(current, current_keys, strict=True):
            if (key := _held_pair_identity(item)) is not None:
                # Keep the filtered payload when a call retains its pairing identity.
                kept.append(filtered_requests.get(key, item))
            elif exact[match]:
                kept.append(item)
                exact[match] -= 1
            elif item.get("type") == "message" and remaining[match[0]]:
                # A parked message may already lack an ID. Never restore one removed by the filter.
                if "id" in item:
                    item = cast(TResponseInputItem, {k: v for k, v in item.items() if k != "id"})
                kept.append(item)
                remaining[match[0]] -= 1
        current = kept
    return [*prior, *current]


def defer_interrupted_session_write(
    run_state: RunState,
    session: Session | None,
    *,
    run_items: Sequence[RunItem],
    reasoning_item_id_policy: ReasoningItemIdPolicy | None = None,
    response_id: str | None = None,
    store: bool | None = None,
    run_items_are_the_session_view: bool = False,
    handoff_input_filtered: bool = False,
    filtered_context_items: Sequence[RunItem] | None = None,
) -> None:
    """Register the interruption's withheld batch as a held pending Session write.

    Registering is not writing: this touches only the checkpoint, never the Session,
    so the output-guardrail persistence gate stays intact. The batch settles, extends
    or is discarded only at a gate-legal point of a later resume. A standing held
    record is replaced by the superset of both batches, so a repeated park (a partial
    approval interrupting again) keeps one canonical batch. A standing record that is
    not held means a resumed append is mid-flight, which the existing single-slot rule
    treats as a caller bug.

    Items are converted and deduplicated with the same helpers the real save uses, and
    the count is taken over the converted items: approval placeholders drop out in
    conversion, so counting the raw run items would corrupt the persisted count. A
    detached re-park has no Session and takes its ``session_id`` from the standing
    declaration.

    The batch carries only the withheld response: run input is never registered here,
    because the gate withholds model output, not the user's accepted input, and a
    tripwire discards the batch without inspecting it.
    """
    pending = run_state._pending_session_write
    if pending is not None and not pending.get("held"):
        raise UserError("Resolve the pending Session write before saving another batch")

    # The normal persistence path forces the reasoning-id policy to ``None`` for a
    # Conversations backend so a server-identified reasoning item stays persistable;
    # the registration conversion must match or the sanitization later drops it. A
    # standing record owns the policy its items were converted under, so a re-park
    # folds new items under the same conversion instead of the resuming run's own.
    if isinstance(session, OpenAIConversationsSession):
        reasoning_item_id_policy = None
    if pending is not None and "reasoning_item_id_policy" in pending:
        reasoning_item_id_policy = pending["reasoning_item_id_policy"]
    converted_run_items: list[TResponseInputItem] = []
    for run_item in run_items:
        if isinstance(run_item, CompactionItem) and _session_history_stale():
            continue
        as_input = run_item_to_input_item(run_item, reasoning_item_id_policy)
        if as_input is None:
            continue
        converted_run_items.append(ensure_input_item_format(as_input))

    base_items = list(pending["items"]) if pending is not None else []
    current_start = (
        _held_current_response_start(pending, run_state._current_turn) if pending is not None else 0
    )
    if run_items_are_the_session_view and handoff_input_filtered:
        base_items = held_session_items_for_save(
            pending,
            run_state,
            run_items,
            handoff_input_filtered=True,
            filtered_context_items=filtered_context_items,
            reasoning_item_id_policy=reasoning_item_id_policy,
        )
    prior = base_items[:current_start]
    current = deduplicate_input_items_preferring_latest(
        base_items[current_start:] + converted_run_items
    )
    if isinstance(session, OpenAIConversationsSession):
        current = [_sanitize_openai_conversation_item(item) for item in current]
        current = [item for item in current if not _is_unpersistable_for_openai_conversation(item)]
    items = prior + current
    if not items:
        return

    session_id = (
        session.session_id
        if session is not None
        else (pending["session_id"] if pending is not None else None)
    )
    if session_id is None:
        return
    # Storage belongs to the response, not the later run resolving approvals.
    # A fresh parked response advances the frontier; extensions retain its setting.
    if (
        pending is not None
        and pending.get("current_response", {}).get("turn") == run_state._current_turn
    ):
        response_id = pending.get("response_id", response_id)
        store = pending.get("store", store)
    record: _PendingSessionWrite = {
        "session_id": session_id,
        "items": copy.deepcopy(items),
        "before": None,
        "persisted_count": (
            run_state._current_turn_persisted_item_count + len(converted_run_items)
        ),
        "held": True,
        "response_id": response_id,
        "store": store,
        "reasoning_item_id_policy": reasoning_item_id_policy,
    }
    record["current_response"] = {"turn": run_state._current_turn, "start": len(prior)}
    run_state._pending_session_write = record


def extend_held_session_write(
    run_state: RunState | None,
    *,
    run_items: Sequence[RunItem],
    reasoning_item_id_policy: ReasoningItemIdPolicy | None = None,
    response_id: str | None = None,
    store: bool | None = None,
    run_items_are_the_session_view: bool = False,
    handoff_input_filtered: bool = False,
    filtered_context_items: Sequence[RunItem] | None = None,
) -> None:
    """Fold a detached exit's resolved items into the standing held batch.

    With no Session attached the resolved turn's save is a no-op, so the executed
    tool output exists only in this process; folding it into the held batch lets the
    reattaching resume settle call and output together. Does nothing when no held
    batch stands. The fold converts under the batch's registration policy, not the
    caller's: a detached run cannot see the original backend, and a server reasoning
    id stripped here could not be restored at the settle.
    """
    if run_state is None or run_state._pending_session_write is None:
        return
    if not run_state._pending_session_write.get("held"):
        return
    defer_interrupted_session_write(
        run_state,
        None,
        run_items=run_items,
        reasoning_item_id_policy=reasoning_item_id_policy,
        response_id=response_id,
        store=store,
        run_items_are_the_session_view=run_items_are_the_session_view,
        handoff_input_filtered=handoff_input_filtered,
        filtered_context_items=filtered_context_items,
    )


def discard_held_current_response(run_state: RunState | None) -> None:
    """Remove blocked current-response items while retaining accepted prior turns."""
    if run_state is None:
        return
    pending = run_state._pending_session_write
    if pending is None or not pending.get("held"):
        return
    start = _held_current_response_start(pending, run_state._current_turn)
    if start == 0:
        run_state._pending_session_write = None
        return
    pending["items"] = pending["items"][:start]
    pending["current_response"] = {"turn": run_state._current_turn, "start": start}


def take_held_session_write(run_state: RunState | None) -> _PendingSessionWrite | None:
    """Claim the withheld record, retaining its response boundary until settlement."""
    if run_state is None:
        return None
    pending = run_state._pending_session_write
    if pending is None or not pending.get("held"):
        return None
    run_state._pending_session_write = None
    return pending


async def resume_pending_session_write(
    run_state: RunState,
    session: Session | None,
    *,
    wrapper: RunContextWrapper[Any] | None = None,
    defer_held: bool = False,
    generated_markers: tuple[int, ...] = (),
    checked_input: list[TResponseInputItem] | None = None,
) -> None:
    """Settle a resumed output batch before allowing further model work.

    The application must supply the original backend and serialize access to its history,
    including independently restored RunState copies. Session has no distributed compare-and-swap
    or backend identity contract. A changed tail is not repaired or searched for similar items.
    """
    pending = run_state._pending_session_write
    if pending is None:
        return
    if pending.get("held"):
        # Check ownership at startup even when the resume is still gated. A
        # run-again step can represent a passive checkpoint whose output has
        # never gone back to the model. Wait for pending-input guardrails before
        # releasing it. Approvals settle separately with their resolved outputs.
        if session is not None and session.session_id != pending["session_id"]:
            raise UserError(
                "Resume the pending Session write with the original Session and session ID"
            )
        if session is None or not isinstance(run_state._current_step, NextStepRunAgain):
            return
        if defer_held and run_state.checkpoint_reason:
            return
        if checked_input:
            _checked_input_ids(run_state, checked_input)
        # The entry settle offers the batch with no accompanying resolved items, so the
        # pairing contract applies against the batch alone: a call whose output a
        # detached handoff filter dropped must not land dangling here either.
        settling = _held_items_safe_to_settle(pending["items"], [], None)
        response_id = pending.get("response_id")
        settle_store = pending.get("store")
        run_state._pending_session_write = None
        if not settling:
            return
        # Settle through the canonical persistence path rather than appending behind
        # its back: it owns the Conversations sanitization, the ordered dedup, the
        # pending-write registration that makes a failed append recoverable, and the
        # compaction bookkeeping for the response this batch belongs to. The slot is
        # released first, so the re-entry this causes (``save_result_to_session``
        # registers the batch and calls back into here) sees an ordinary pending write
        # and takes the append-and-reconcile path below, never this branch again.
        await save_result_to_session(
            session,
            settling,
            [],
            run_state,
            response_id=response_id,
            store=settle_store,
            wrapper=wrapper,
            settling_held_batch=True,
            resumed_write_state=run_state,
        )
        return
    if run_state._session_write_in_progress:
        raise UserError("The pending Session write is already in progress for this RunState")
    if session is None or session.session_id != pending["session_id"]:
        raise UserError("Resume the pending Session write with the original Session and session ID")

    def digests(items: Sequence[TResponseInputItem]) -> list[str]:
        return [
            hashlib.sha256(
                _fingerprint_or_repr(
                    item, ignore_ids_for_matching=_ignore_ids_for_matching(session)
                ).encode("utf-8")
            ).hexdigest()
            for item in items
        ]

    async def read_predecessor() -> list[str]:
        tail = await _session_get_items(session, limit=len(pending["items"]) + 1, wrapper=wrapper)
        return digests(tail)

    def omit_stale_markers() -> None:
        # Keep the logical cursor even if the entire storage batch was a marker.
        pending["items"] = [
            item for i, item in enumerate(pending["items"]) if i not in generated_markers
        ]
        if not pending["items"]:
            run_state._current_turn_persisted_item_count = pending["persisted_count"]
            run_state._pending_session_write = None

    run_state._session_write_in_progress = True
    try:
        acknowledged = pending.get("append_acknowledged", False)
        before = pending["before"]
        committed = False
        read_revision = _session_write_revision()
        if before is None and not acknowledged:
            # Keep the initial read outside the marker reservation.
            before = await read_predecessor()
            append = True
        else:
            batch = digests(pending["items"])
            expected = (before or []) + batch
            observed_generation: int | None = None
            get_with_generation = getattr(session, "_get_items_with_generation", None)
            if wrapper is not None and callable(get_with_generation):
                tail, observed_generation = await _call_session_method(
                    get_with_generation,
                    lambda: _session_get_items(session, limit=len(expected), wrapper=wrapper),
                )
            else:
                tail = await _session_get_items(session, limit=len(expected), wrapper=wrapper)
            observed = digests(tail)
            committed = observed == expected
            unchanged = observed[-len(before) :] == before if before else not observed
            # Only a short read proves the full prior count, including repeated items.
            before_count = len(before or [])
            complete_before = before_count < len(batch) + 1
            multi_request = (
                isinstance(session, OpenAIConversationsSession)
                and not acknowledged
                and len(batch) > _MAX_ITEMS_PER_REQUEST
            )
            # Disambiguate an exact append or a possible chunk without rejecting an
            # unrelated writer's matching suffix after a failed atomic append.
            if complete_before and (committed or multi_request):
                unchanged = unchanged and len(observed) == before_count
            partial = False
            if multi_request:
                partial = any(
                    (not complete_before or len(observed) == before_count + count)
                    and observed[-(before_count + count) :] == (before or []) + batch[:count]
                    for count in range(_MAX_ITEMS_PER_REQUEST, len(batch), _MAX_ITEMS_PER_REQUEST)
                )
            if (history := _history.get()) is not None:
                with _writes_lock:
                    if not history.writes.is_current(read_revision):
                        raise UserError(_SESSION_RECONCILIATION_ERROR)
            if (acknowledged and not committed) or (
                not acknowledged and (partial or committed == unchanged)
            ):
                raise UserError(_SESSION_RECONCILIATION_ERROR)
            append = not acknowledged and unchanged
            # The original append can advance the wrapper generation even when it fails
            # atomically. Reconciled unchanged history is also safe to append against;
            # subsequent mutations still revoke ownership through the normal generation check.
            # An acknowledged append can regain compaction ownership only when its exact
            # history remains, as after replacement rollback. Never re-append that batch.
            if (
                observed_generation is not None
                and wrapper is not None
                and (not acknowledged or committed)
            ):
                # Content reconciliation decides whether to append the batch again.
                # Only the original row can authorize replacing a branch suffix.
                if isinstance(getattr(session, "_compaction_scope", None), tuple):
                    original_tail = pending.get("compaction_tail_id")
                    read_tail = getattr(session, "_compaction_tail_for_generation", None)
                    if (
                        original_tail is None
                        or not callable(read_tail)
                        or original_tail != read_tail(observed_generation)
                    ):
                        observed_generation = None
                        wrapper._session_compaction_usage_target = None  # type: ignore[attr-defined]
                wrapper._session_compaction_generation = observed_generation  # type: ignore[attr-defined]
        if append:
            retry_revision = read_revision if pending["before"] is not None else None
            async with _session_append(
                bool(generated_markers), retry_revision=retry_revision
            ) as current:
                if generated_markers and not current:
                    omit_stale_markers()
                    # Cleanup after a failed refresh must not reuse the original positions.
                    generated_markers = ()
                    if not pending["items"]:
                        return
                # A peer can commit during the read or while we wait for its marker.
                # Never replace the original evidence of a previously attempted append.
                if pending["before"] is None:
                    if read_revision != _session_write_revision():
                        before = await read_predecessor()
                    pending["before"] = before
                tail_id = await _append_session_batch(
                    session, copy.deepcopy(pending["items"]), wrapper
                )
            # Once acknowledged, the appended row replaces the predecessor as proof.
            if tail_id is None:
                pending.pop("compaction_tail_id", None)
            else:
                pending["compaction_tail_id"] = tail_id
        # Restore evidence from the successful exchange, never from all stored history.
        # A changed history after replacement must not regain compaction ownership.
        model_exchange = pending.get("compaction_model_exchange")
        if wrapper is not None and model_exchange is not None and (not acknowledged or committed):
            wrapper._session_compaction_model_exchange = (  # type: ignore[attr-defined]
                tuple(model_exchange["item_digests"]),
                model_exchange["reasoning_item_id_policy"],
            )
        pending["append_acknowledged"] = True
        run_state._current_turn_persisted_item_count = pending["persisted_count"]
        # A confirmed atomic replacement settles this write even when the caller is
        # cancelled before receiving its acknowledgement. All other failed replacements
        # retain the checkpoint and must reconcile against the original appended history.
        if wrapper is not None:
            wrapper._session_compaction_completed = False  # type: ignore[attr-defined]
        try:
            await _apply_post_write_compaction(
                session,
                response_id=pending.get("response_id"),
                store=pending.get("store"),
                has_local_tool_outputs=pending.get("has_local_tool_outputs", False),
                wrapper=wrapper,
            )
        finally:
            if wrapper is not None and getattr(wrapper, "_session_compaction_completed", False):
                run_state._pending_session_write = None
        run_state._pending_session_write = None
    finally:
        run_state._session_write_in_progress = False
        # A failed read or cancelled wait can leave a batch for another invocation.
        # Its generated positions are still known here, but not on retry.
        if generated_markers and pending["before"] is None and _session_history_stale():
            omit_stale_markers()


async def rewind_session_items(
    session: Session | None,
    items: Sequence[TResponseInputItem],
    server_tracker: OpenAIServerConversationTracker | None = None,
    *,
    wrapper: RunContextWrapper[Any] | None = None,
) -> None:
    """
    Best-effort helper to roll back items recently persisted to a session when a conversation
    retry is needed, so we do not accumulate duplicate inputs on lock errors.
    """
    if session is None or not items:
        return

    if not callable(getattr(session, "pop_item", None)):
        return

    ignore_ids_for_matching = _ignore_ids_for_matching(session)
    target_serializations: list[str] = []
    for item in items:
        serialized = fingerprint_input_item(item, ignore_ids_for_matching=ignore_ids_for_matching)
        if serialized:
            target_serializations.append(serialized)

    if not target_serializations:
        return

    logger.debug(
        "Rewinding session items due to conversation retry (targets=%d)",
        len(target_serializations),
    )

    if not (_debug.DONT_LOG_MODEL_DATA or _debug.DONT_LOG_TOOL_DATA):
        for i, target in enumerate(target_serializations):
            logger.debug("Rewind target %d (first 300 chars): %s", i, target[:300])

    snapshot_serializations = target_serializations.copy()
    rewound = await _rewind_session_tail_suffix(
        session=session,
        expected_serializations=target_serializations,
        ignore_ids_for_matching=ignore_ids_for_matching,
        mismatch_warning=(
            "Skipping session rewind because the current tail does not match the retry-owned suffix"
        ),
        pop_failure_warning="Failed to rewind session item",
        wrapper=wrapper,
    )
    if not rewound:
        return

    await wait_for_session_cleanup(
        session,
        snapshot_serializations,
        ignore_ids_for_matching=ignore_ids_for_matching,
        wrapper=wrapper,
    )

    if session is None or server_tracker is None:
        return

    try:
        latest_items = await _session_get_items(session, limit=1, wrapper=wrapper)
    except Exception as exc:
        log_model_and_tool_action_debug(logger, "Failed to peek session items while rewinding", exc)
        return

    if not latest_items:
        return

    latest_id = latest_items[0].get("id")
    if isinstance(latest_id, str) and latest_id in server_tracker.server_item_ids:
        return

    try:
        session_items = await _session_get_items(session, wrapper=wrapper)
    except Exception as exc:
        log_model_and_tool_action_debug(
            logger, "Failed to inspect session tail while stripping stray items", exc
        )
        return

    stray_serializations = _collect_retry_owned_tail_serializations(
        session_items,
        server_tracker=server_tracker,
        ignore_ids_for_matching=ignore_ids_for_matching,
    )
    if not stray_serializations:
        return

    logger.debug(
        "Stripping %d retry-owned conversation items until the session tail reaches "
        "a known server item",
        len(stray_serializations),
    )
    await _rewind_session_tail_suffix(
        session=session,
        expected_serializations=stray_serializations,
        ignore_ids_for_matching=ignore_ids_for_matching,
        mismatch_warning=(
            "Skipping stray session cleanup because the current tail no longer matches "
            "retry-owned conversation items"
        ),
        pop_failure_warning="Failed to strip stray session item",
        wrapper=wrapper,
    )


async def wait_for_session_cleanup(
    session: Session | None,
    serialized_targets: Sequence[str],
    *,
    max_attempts: int = 5,
    ignore_ids_for_matching: bool = False,
    wrapper: RunContextWrapper[Any] | None = None,
) -> None:
    """
    Confirm that rewound items are no longer present in the session tail so the store stays
    consistent before the next retry attempt begins.
    """
    if session is None or not serialized_targets:
        return

    window = len(serialized_targets) + 2

    for attempt in range(max_attempts):
        try:
            tail_items = await _session_get_items(session, limit=window, wrapper=wrapper)
        except Exception as exc:
            log_model_and_tool_action_debug(
                logger, f"Failed to verify session cleanup (attempt {attempt + 1})", exc
            )
            await asyncio.sleep(0.1 * (attempt + 1))
            continue

        serialized_tail: set[str] = set()
        for item in tail_items:
            serialized = fingerprint_input_item(
                item, ignore_ids_for_matching=ignore_ids_for_matching
            )
            if serialized:
                serialized_tail.add(serialized)

        if not any(serial in serialized_tail for serial in serialized_targets):
            return

        await asyncio.sleep(0.1 * (attempt + 1))

    logger.debug(
        "Session cleanup verification exhausted attempts; targets may still linger temporarily"
    )


# --------------------------
# Private helpers
# --------------------------


def _ignore_ids_for_matching(session: Session) -> bool:
    """Return whether session fingerprinting should ignore item IDs."""
    return isinstance(session, OpenAIConversationsSession) or getattr(
        session, "_ignore_ids_for_matching", False
    )


_OPENAI_CONVERSATION_ITEM_TYPES_WITH_REQUIRED_ID: frozenset[str] = frozenset(
    {
        "file_search_call",
        "web_search_call",
        "computer_call",
        "code_interpreter_call",
        "image_generation_call",
        "local_shell_call",
        "local_shell_call_output",
        "mcp_list_tools",
        "mcp_approval_request",
        "mcp_call",
        "item_reference",
        "program",
        "program_output",
    }
)


def _sanitize_openai_conversation_item(item: TResponseInputItem) -> TResponseInputItem:
    """Remove provider-specific fields before fingerprinting or persistence.

    Some Responses input item types require their server-assigned ``id`` when they are
    persisted through the Conversations API. Reasoning items also need their server
    identity or encrypted content to remain persistable. Other item IDs remain stripped
    so replayed messages, function calls, and tool outputs do not carry stale provider IDs.

    ``FAKE_RESPONSES_ID`` is the SDK's own placeholder for providers that assign no item ID,
    so it is never a server identity and is stripped from every item type.
    """
    if isinstance(item, dict):
        clean_item = cast(dict[str, Any], strip_internal_input_item_metadata(item))
        if clean_item.get("id") == FAKE_RESPONSES_ID or (
            clean_item.get("type") != "reasoning"
            and not _openai_conversation_item_requires_id(clean_item)
        ):
            clean_item.pop("id", None)
        clean_item.pop("provider_data", None)
        return cast(TResponseInputItem, clean_item)
    return item


def _openai_conversation_item_requires_id(item: dict[str, Any]) -> bool:
    """Return whether the Conversations create-item schema requires this item's top-level ID."""
    return item.get("type") in _OPENAI_CONVERSATION_ITEM_TYPES_WITH_REQUIRED_ID


def _is_unpersistable_for_openai_conversation(item: TResponseInputItem) -> bool:
    """Return whether the item should be counted but not sent to Conversations."""
    if not isinstance(item, dict) or item.get("type") != "reasoning":
        return False
    return not item.get("id") and not item.get("encrypted_content")


def _omit_boundary_assistant_message_ids(history: list[TResponseInputItem]) -> None:
    """Replay the leading response fragment by value if the window cut off its reasoning."""
    for item in history:
        if item.get("type") == "reasoning" or item.get("role") in ("user", "developer", "system"):
            break
        if item.get("type") == "message" and item.get("role") == "assistant":
            message = cast(dict[str, Any], item)
            item_id = message.get("id")
            if isinstance(item_id, str) and item_id.startswith("msg_"):
                del message["id"]


def _sanitize_openai_conversation_history_items_for_model_input(
    items: Sequence[TResponseInputItem],
    history_indexes: set[int],
) -> list[TResponseInputItem]:
    """Remove Conversation item metadata only from session-history items sent to the model."""
    sanitized_items: list[TResponseInputItem] = []
    for index, item in enumerate(items):
        if index in history_indexes:
            sanitized_items.append(_sanitize_openai_conversation_history_item_for_model_input(item))
        else:
            sanitized_items.append(item)
    return sanitized_items


def _sanitize_openai_conversation_history_item_for_model_input(
    item: TResponseInputItem,
) -> TResponseInputItem:
    """Remove Conversation replay metadata from assistant messages only."""
    if isinstance(item, dict) and item.get("type") == "message" and item.get("role") == "assistant":
        clean_item = cast(dict[str, Any], strip_internal_input_item_metadata(item))
        clean_item.pop("id", None)
        clean_item.pop("provider_data", None)
        return cast(TResponseInputItem, clean_item)
    return item


def _fingerprint_or_repr(item: TResponseInputItem, *, ignore_ids_for_matching: bool) -> str:
    """Fingerprint an item or fall back to repr when unavailable."""
    return fingerprint_input_item(item, ignore_ids_for_matching=ignore_ids_for_matching) or repr(
        item
    )


async def _rewind_session_tail_suffix(
    *,
    session: Session,
    expected_serializations: Sequence[str],
    ignore_ids_for_matching: bool,
    mismatch_warning: str,
    pop_failure_warning: str,
    wrapper: RunContextWrapper[Any] | None = None,
) -> bool:
    """Remove an exact serialized suffix from the session tail, aborting when the tail diverges."""
    if not expected_serializations:
        return True

    try:
        tail_items = await _session_get_items(
            session,
            limit=len(expected_serializations),
            wrapper=wrapper,
        )
    except Exception as exc:
        log_model_and_tool_action_warning(logger, pop_failure_warning, exc)
        return False

    if len(tail_items) != len(expected_serializations):
        logger.warning(mismatch_warning)
        return False

    tail_serializations: list[str] = []
    for item in tail_items:
        serialized = fingerprint_input_item(item, ignore_ids_for_matching=ignore_ids_for_matching)
        if not serialized:
            logger.warning(mismatch_warning)
            return False
        tail_serializations.append(serialized)

    if tail_serializations != list(expected_serializations):
        logger.warning(mismatch_warning)
        return False

    popped_items: list[TResponseInputItem] = []
    for expected in reversed(expected_serializations):
        try:
            result = await _session_pop_item(session, wrapper=wrapper)
        except Exception as exc:
            await _restore_popped_session_items(session, popped_items, wrapper=wrapper)
            log_model_and_tool_action_warning(logger, pop_failure_warning, exc)
            return False

        if result is None:
            await _restore_popped_session_items(session, popped_items, wrapper=wrapper)
            logger.warning(mismatch_warning)
            return False

        popped_items.append(result)
        popped_serialized = fingerprint_input_item(
            result, ignore_ids_for_matching=ignore_ids_for_matching
        )
        if popped_serialized != expected:
            await _restore_popped_session_items(session, popped_items, wrapper=wrapper)
            logger.warning(mismatch_warning)
            return False

    return True


async def _restore_popped_session_items(
    session: Session,
    popped_items: Sequence[TResponseInputItem],
    *,
    wrapper: RunContextWrapper[Any] | None = None,
) -> None:
    """Best-effort restoration for items popped during a failed rewind attempt."""
    if not popped_items:
        return

    if not callable(getattr(session, "add_items", None)):
        return

    try:
        await _session_add_items(
            session,
            list(reversed(popped_items)),
            wrapper=wrapper,
        )
    except Exception as exc:
        log_model_and_tool_action_warning(
            logger, "Failed to restore session items after a rewind mismatch", exc
        )


def _collect_retry_owned_tail_serializations(
    session_items: Sequence[TResponseInputItem],
    *,
    server_tracker: OpenAIServerConversationTracker,
    ignore_ids_for_matching: bool,
) -> list[str]:
    """Return the contiguous retry-owned tail suffix that can be safely stripped."""
    stray_tail: list[str] = []

    for item in reversed(session_items):
        item_id = item.get("id") if isinstance(item, dict) else getattr(item, "id", None)
        if isinstance(item_id, str) and item_id in server_tracker.server_item_ids:
            return list(reversed(stray_tail))

        serialized = fingerprint_input_item(item, ignore_ids_for_matching=ignore_ids_for_matching)
        if serialized and serialized in server_tracker.sent_item_fingerprints:
            stray_tail.append(serialized)
            continue

        logger.warning(
            "Skipping stray session cleanup because the current tail contains items unrelated "
            "to this retry"
        )
        return []

    if stray_tail:
        logger.warning(
            "Skipping stray session cleanup because no known server item was found before the "
            "session boundary"
        )
    return []


def _session_item_key(item: Any, *, ignore_openai_conversation_item_ids: bool = False) -> str:
    """Return a stable representation of a session item for comparison."""
    try:
        if hasattr(item, "model_dump"):
            payload = item.model_dump(exclude_unset=True)
        elif isinstance(item, dict):
            payload = item
        else:
            payload = ensure_input_item_format(item)
        if isinstance(payload, dict):
            payload = cast(
                dict[str, Any],
                strip_internal_input_item_metadata(cast(TResponseInputItem, payload)),
            )
            if ignore_openai_conversation_item_ids:
                payload = cast(
                    dict[str, Any],
                    _sanitize_openai_conversation_history_item_for_model_input(
                        cast(TResponseInputItem, payload)
                    ),
                )
        return json.dumps(payload, sort_keys=True, default=str)
    except Exception:
        return repr(item)


def _build_reference_map(
    items: Sequence[Any],
    *,
    ignore_openai_conversation_item_ids: bool = False,
) -> dict[str, list[Any]]:
    """Map serialized keys to the concrete session items used to build them."""
    refs: dict[str, list[Any]] = {}
    for item in items:
        key = _session_item_key(
            item,
            ignore_openai_conversation_item_ids=ignore_openai_conversation_item_ids,
        )
        refs.setdefault(key, []).append(item)
    return refs


def _consume_reference(ref_map: dict[str, list[Any]], key: str, candidate: Any) -> bool:
    """Remove a specific candidate from a reference map when it is consumed."""
    candidates = ref_map.get(key)
    if not candidates:
        return False
    for idx, existing in enumerate(candidates):
        if existing is candidate:
            candidates.pop(idx)
            if not candidates:
                ref_map.pop(key, None)
            return True
    return False


def _build_frequency_map(
    items: Sequence[Any],
    *,
    ignore_openai_conversation_item_ids: bool = False,
) -> dict[str, int]:
    """Count how many times each serialized key appears in a collection."""
    freq: dict[str, int] = {}
    for item in items:
        key = _session_item_key(
            item,
            ignore_openai_conversation_item_ids=ignore_openai_conversation_item_ids,
        )
        freq[key] = freq.get(key, 0) + 1
    return freq
