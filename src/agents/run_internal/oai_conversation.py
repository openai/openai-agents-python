"""
Conversation-state helpers used during agent runs. This module should only host internal
tracking and normalization logic for conversation-aware execution, not public-facing APIs.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from itertools import groupby
from typing import Any, cast

from ..exceptions import UserError
from ..items import (
    InputItem,
    ItemHelpers,
    ModelResponse,
    RunItem,
    TResponseInputItem,
    _output_item_to_input_item,
)
from ..logger import logger
from ..models.fake_id import FAKE_RESPONSES_ID
from .items import (
    ReasoningItemIdPolicy,
    digest_input_item,
    drop_orphan_function_calls,
    fingerprint_input_item,
    normalize_input_items_for_api,
    prepare_model_input_items,
    run_item_to_input_item,
)

# --------------------------
# Private helpers (no public exports in this module)
# --------------------------


def _normalize_server_item_id(value: Any) -> str | None:
    """Return a stable server item id, ignoring placeholder IDs."""
    if value == FAKE_RESPONSES_ID:
        # Fake IDs are placeholders from non-Responses providers; ignore them for dedupe.
        return None
    return value if isinstance(value, str) else None


def _fingerprint_for_tracker(item: Any) -> str | None:
    """Return a stable fingerprint for dedupe, ignoring failures."""
    if _is_tool_search_item(item):
        try:
            replayable_item = _output_item_to_input_item(item)
            item_id = _normalize_server_item_id(
                replayable_item.get("id")
                if isinstance(replayable_item, dict)
                else getattr(replayable_item, "id", None)
            )
            call_id = (
                replayable_item.get("call_id")
                if isinstance(replayable_item, dict)
                else getattr(replayable_item, "call_id", None)
            )
            return fingerprint_input_item(
                replayable_item,
                ignore_ids_for_matching=item_id is None and not isinstance(call_id, str),
            )
        except Exception:
            return None
    return fingerprint_input_item(item)


def _anonymous_tool_search_fingerprint(item: Any) -> str | None:
    """Return a content-only fingerprint for restored anonymous tool_search items."""
    if not _is_tool_search_item(item):
        return None

    try:
        return fingerprint_input_item(
            _output_item_to_input_item(item),
            ignore_ids_for_matching=True,
        )
    except Exception:
        return None


def _is_tool_search_item(item: Any) -> bool:
    """Return True for tool_search items that currently lack stable provider identifiers."""
    item_type = item.get("type") if isinstance(item, dict) else getattr(item, "type", None)
    return item_type in {"tool_search_call", "tool_search_output"}


def _extract_call_id(item: Any) -> str | None:
    """Return a tool call id from mapping or object payloads."""
    call_id = item.get("call_id") if isinstance(item, dict) else getattr(item, "call_id", None)
    return call_id if isinstance(call_id, str) else None


def _tool_result_key(item: Any) -> tuple[str, str] | None:
    """Identify a result across input filter rewrites that preserve its request ID."""
    if not isinstance(item, dict):
        return None
    kind = item.get("type")
    if kind == "apply_patch_call_output":
        identifier = item.get("call_id")
    elif kind == "mcp_approval_response":
        identifier = item.get("approval_request_id")
    else:
        return None
    return (kind, identifier) if isinstance(identifier, str) and identifier else None


def _tool_result_digest(item: Any) -> str | None:
    """Identify results whose delivery cannot be inferred from an output field."""
    if isinstance(item, dict) and (
        item.get("type") == "mcp_approval_response"
        or (item.get("type") == "apply_patch_call_output" and "output" not in item)
    ):
        return digest_input_item(item)
    return None


def _has_output_payload(item: Any) -> bool:
    """Return True when an item carries a local tool output payload."""
    return (isinstance(item, dict) and "output" in item) or hasattr(item, "output")


def _is_tracked_object(items: Sequence[Any], candidate: Any) -> bool:
    """Return True when the exact object instance is already tracked."""
    for item in items:
        if item is candidate:
            return True
    return False


def _track_object_once(items: list[Any], candidate: Any) -> None:
    """Track an object instance once, keeping it alive while identity dedupe is needed."""
    if not _is_tracked_object(items, candidate):
        items.append(candidate)


def _untrack_object(items: list[Any], candidate: Any) -> None:
    """Remove an object instance from an identity-tracking list."""
    for index, item in enumerate(items):
        if item is candidate:
            items.pop(index)
            return


_PreparedItemSource = tuple[TResponseInputItem, TResponseInputItem, str | None]
_PreparedSourceIdentity = tuple[TResponseInputItem, str | None]


@dataclass
class OpenAIServerConversationTracker:
    """Track server-side conversation state for conversation-aware runs.

    This tracker keeps three complementary views of what has already been acknowledged:

    - Object identity for prepared items in the current Python process.
    - Stable server item IDs and tool call IDs returned by the provider.
    - Content fingerprints for retry/resume paths where object identity changes.

    The runner uses these sets together to decide which deltas are still safe to send when a
    run is resumed, retried after a transient failure, or rebuilt from serialized RunState.
    """

    conversation_id: str | None = None
    previous_response_id: str | None = None
    auto_previous_response_id: bool = False

    # In-process object identity for delivered or acknowledged items. Keep object references
    # instead of id(obj) integers so a later allocation cannot reuse a stale address.
    sent_items: list[Any] = field(default_factory=list)
    server_items: list[Any] = field(default_factory=list)

    # Stable provider identifiers returned by the Responses API.
    server_item_ids: set[str] = field(default_factory=set)
    server_tool_call_ids: set[str] = field(default_factory=set)
    server_output_fingerprints: set[str] = field(default_factory=set)

    # Durable occurrence and content dedupe for resume/retry paths where objects are rebuilt.
    sent_item_fingerprints: set[str] = field(default_factory=set)
    accepted_input_item_ids: set[str] = field(default_factory=set)
    restored_anonymous_tool_search_fingerprints: set[str] = field(default_factory=set)
    sent_initial_input: bool = False
    remaining_initial_input: list[TResponseInputItem] | None = None
    primed_from_state: bool = False
    reasoning_item_id_policy: ReasoningItemIdPolicy | None = None

    # Mapping from normalized prepared items back to their original source objects so that
    # mark_input_as_sent() can mark the right object identities after the model call succeeds.
    # Keep the prepared item alive so its object ID cannot be reused before the input is marked.
    prepared_item_sources: dict[int, _PreparedItemSource] = field(default_factory=dict)
    prepared_item_sources_by_fingerprint: dict[str, list[_PreparedSourceIdentity]] = field(
        default_factory=dict
    )
    prepared_tool_results: dict[tuple[str, str], TResponseInputItem | None] = field(
        default_factory=dict
    )
    delivered_item_sources: dict[int, _PreparedItemSource] = field(default_factory=dict)

    # Only inherit effort along a known previous_response_id chain.
    updated_effort: str | None = field(default=None, init=False, repr=False)

    # Only a fresh, unseeded chain can establish that its original input is still available.
    handoff_input_digest: str | None = field(default=None, init=False, repr=False)
    live_input_ids: set[str] | None = field(default=None, kw_only=True, repr=False)
    distinct_live_receipts: bool = field(default=False, init=False, repr=False)
    _steered_original: tuple[TResponseInputItem, ...] = field(default=(), init=False, repr=False)
    _approval_sources: dict[str, TResponseInputItem] | None = field(
        default=None, init=False, repr=False
    )

    def __post_init__(self):
        """Log initial tracker state to make conversation resume behavior debuggable."""
        logger.debug(
            "Created OpenAIServerConversationTracker for conv_id=%s, prev_resp_id=%s",
            self.conversation_id,
            self.previous_response_id,
        )

    def hydrate_from_state(
        self,
        *,
        original_input: str | list[TResponseInputItem],
        generated_items: list[RunItem],
        model_responses: list[ModelResponse],
        session_items: list[TResponseInputItem] | None = None,
        unsent_tool_call_ids: set[str] | None = None,
    ) -> None:
        """Seed tracking from prior state so resumed runs do not replay already-sent content.

        This reconstructs the tracker from the original input, saved model responses, generated
        run items, and optional session history. After hydration, retry logic can treat rebuilt
        items as already acknowledged even though their Python object identities may differ from
        the original run.
        """
        if self.sent_initial_input:
            return
        unsent_tool_call_ids = unsent_tool_call_ids or set()

        normalized_input = original_input
        if isinstance(original_input, list):
            normalized_input = prepare_model_input_items(original_input)

        # Hydrated initial input is reconstructed during resume, so object identity is not a
        # stable dedupe key and can later collide with unrelated freshly allocated items.
        for item in ItemHelpers.input_to_new_input_list(normalized_input):
            if item is None:
                continue
            item_id = _normalize_server_item_id(
                item.get("id") if isinstance(item, dict) else getattr(item, "id", None)
            )
            if item_id is not None:
                self.server_item_ids.add(item_id)
            fp = _fingerprint_for_tracker(item)
            if fp:
                self.sent_item_fingerprints.add(fp)
            anonymous_tool_search_fp = _anonymous_tool_search_fingerprint(item)
            if anonymous_tool_search_fp:
                self.restored_anonymous_tool_search_fingerprints.add(anonymous_tool_search_fp)

        self.sent_initial_input = True
        self.remaining_initial_input = None

        # Pick the most recent response that actually carries an id; live runs preserve the
        # last-known id via track_server_items, so resume must mirror that behavior instead of
        # blindly using model_responses[-1] (which may have response_id=None for non-Responses
        # providers and would silently break the chain).
        latest_response_id: str | None = None
        accepted_results: set[str] = set()
        for response in model_responses:
            accepted_results.update(response._accepted_tool_result_digests)
            if response.response_id is not None:
                latest_response_id = response.response_id
                self.updated_effort = response._updated_effort
            for output_item in response._ordered_output():
                if output_item is None:
                    continue
                _track_object_once(self.server_items, output_item)
                item_id = _normalize_server_item_id(
                    output_item.get("id")
                    if isinstance(output_item, dict)
                    else getattr(output_item, "id", None)
                )
                if item_id is not None:
                    self.server_item_ids.add(item_id)
                call_id = _extract_call_id(output_item)
                has_output_payload = _has_output_payload(output_item)
                if isinstance(call_id, str) and has_output_payload:
                    self.server_tool_call_ids.add(call_id)

        if self.conversation_id is None and latest_response_id is not None:
            self.previous_response_id = latest_response_id

        if session_items:
            for item in session_items:
                item_id = _normalize_server_item_id(
                    item.get("id") if isinstance(item, dict) else getattr(item, "id", None)
                )
                if item_id is not None:
                    self.server_item_ids.add(item_id)
                call_id = _extract_call_id(item)
                has_output = _has_output_payload(item)
                if isinstance(call_id, str) and has_output:
                    self.server_tool_call_ids.add(call_id)
                fp = _fingerprint_for_tracker(item)
                if fp:
                    self.sent_item_fingerprints.add(fp)
                anonymous_tool_search_fp = _anonymous_tool_search_fingerprint(item)
                if anonymous_tool_search_fp:
                    self.restored_anonymous_tool_search_fingerprints.add(anonymous_tool_search_fp)
        for item in generated_items:  # type: ignore[assignment]
            run_item: RunItem = cast(RunItem, item)
            raw_item = run_item.raw_item
            if raw_item is None:
                continue
            is_tool_call_item = run_item.type in {"tool_call_item", "handoff_call_item"}
            is_input_item = isinstance(run_item, InputItem)
            is_tool_search_item = run_item.type in {
                "tool_search_call_item",
                "tool_search_output_item",
            }

            if isinstance(raw_item, dict):
                item_id = _normalize_server_item_id(raw_item.get("id"))
                call_id = _extract_call_id(raw_item)
                has_output_payload = _has_output_payload(raw_item)
                has_call_id = isinstance(call_id, str)
                if (
                    isinstance(call_id, str)
                    and has_output_payload
                    and call_id in unsent_tool_call_ids
                ):
                    continue
                should_mark = (
                    item_id is not None
                    or _tool_result_digest(raw_item) in accepted_results
                    or (has_call_id and (has_output_payload or is_tool_call_item))
                    or is_input_item
                    or is_tool_search_item
                )
                if not should_mark:
                    continue

                _track_object_once(self.sent_items, raw_item)
                fp = _fingerprint_for_tracker(raw_item)
                if is_input_item:
                    self.accepted_input_item_ids.add(run_item.input_id)
                elif fp:
                    self.sent_item_fingerprints.add(fp)
                    if is_tool_search_item:
                        self.server_output_fingerprints.add(fp)
                anonymous_tool_search_fp = _anonymous_tool_search_fingerprint(raw_item)
                if anonymous_tool_search_fp:
                    self.restored_anonymous_tool_search_fingerprints.add(anonymous_tool_search_fp)

                if item_id is not None:
                    self.server_item_ids.add(item_id)
                if isinstance(call_id, str) and has_output_payload:
                    self.server_tool_call_ids.add(call_id)
            else:
                item_id = _normalize_server_item_id(getattr(raw_item, "id", None))
                call_id = _extract_call_id(raw_item)
                has_output_payload = _has_output_payload(raw_item)
                has_call_id = isinstance(call_id, str)
                if (
                    isinstance(call_id, str)
                    and has_output_payload
                    and call_id in unsent_tool_call_ids
                ):
                    continue
                should_mark = (
                    item_id is not None
                    or (has_call_id and (has_output_payload or is_tool_call_item))
                    or is_input_item
                    or is_tool_search_item
                )
                if not should_mark:
                    continue

                _track_object_once(self.sent_items, raw_item)
                fp = _fingerprint_for_tracker(raw_item)
                if is_input_item:
                    self.accepted_input_item_ids.add(run_item.input_id)
                elif fp:
                    self.sent_item_fingerprints.add(fp)
                    if is_tool_search_item:
                        self.server_output_fingerprints.add(fp)
                anonymous_tool_search_fp = _anonymous_tool_search_fingerprint(raw_item)
                if anonymous_tool_search_fp:
                    self.restored_anonymous_tool_search_fingerprints.add(anonymous_tool_search_fp)
                if item_id is not None:
                    self.server_item_ids.add(item_id)
                if isinstance(call_id, str) and has_output_payload:
                    self.server_tool_call_ids.add(call_id)
        self.primed_from_state = True

    def track_server_items(self, model_response: ModelResponse | None) -> None:
        """Track server-acknowledged outputs to avoid re-sending them on retries."""
        if model_response is None:
            return

        server_item_fingerprints: set[str] = set()
        for output_item in model_response._ordered_output():
            if output_item is None:
                continue
            _track_object_once(self.server_items, output_item)
            item_id = _normalize_server_item_id(
                output_item.get("id")
                if isinstance(output_item, dict)
                else getattr(output_item, "id", None)
            )
            if item_id is not None:
                self.server_item_ids.add(item_id)
            call_id = _extract_call_id(output_item)
            has_output_payload = _has_output_payload(output_item)
            if isinstance(call_id, str) and has_output_payload:
                self.server_tool_call_ids.add(call_id)
            fp = _fingerprint_for_tracker(output_item)
            if fp:
                self.sent_item_fingerprints.add(fp)
                server_item_fingerprints.add(fp)
                if _is_tool_search_item(output_item):
                    self.server_output_fingerprints.add(fp)

        if self.remaining_initial_input and server_item_fingerprints:
            remaining: list[TResponseInputItem] = []
            for pending in self.remaining_initial_input:
                pending_fp = _fingerprint_for_tracker(pending)
                if pending_fp and pending_fp in server_item_fingerprints:
                    continue
                remaining.append(pending)
            self.remaining_initial_input = remaining or None

        if (
            self.conversation_id is None
            and (self.previous_response_id is not None or self.auto_previous_response_id)
            and model_response.response_id is not None
        ):
            self.previous_response_id = model_response.response_id
            self.updated_effort = model_response._updated_effort

    def remember_initial_steer(self) -> None:
        """Call only after superseding a fresh chain's first request."""
        if not self._steered_original:
            self._steered_original = tuple(self.remaining_initial_input or ())

    @property
    def tracking_steered_task(self) -> bool:
        return bool(self._steered_original)

    def withheld_original(self, *, in_flight: bool = False) -> dict[int, TResponseInputItem]:
        if not self._steered_original or not self.remaining_initial_input:
            return {}
        withheld = {id(item) for item in self.remaining_initial_input}
        if in_flight:
            # Until a reply arrives, recover only occurrences absent from this request.
            withheld.difference_update(
                id(source) for _, source, _ in self.delivered_item_sources.values()
            )
        return {
            index: item for index, item in enumerate(self._steered_original) if id(item) in withheld
        }

    def mark_input_as_sent(self, items: Sequence[TResponseInputItem]) -> None:
        """Mark delivered inputs so we do not send them again after pauses or retries."""
        if not items:
            return

        delivered_source_ids: set[int] = set()
        initial_batch = not self.sent_items
        delivered_by_content: set[str] = set()
        for index, item in enumerate(items):
            if item is None:
                continue
            source_item, input_id = self._delivery_source(item)
            source_id = id(source_item)
            if source_id in delivered_source_ids:
                continue
            delivered_source_ids.add(source_id)
            if initial_batch:
                self.sent_items.append(source_item)
            elif index >= len(self.sent_items) or self.sent_items[index] is not source_item:
                # Repeated delivery in the same order needs no history scan.
                _track_object_once(self.sent_items, source_item)
            if input_id is None and (fp := _fingerprint_for_tracker(source_item)):
                self.sent_item_fingerprints.add(fp)
                # A bound batch has exact occurrence receipts. Equal text must
                # not acknowledge another original that the caller withheld.
                if self._approval_sources is None:
                    delivered_by_content.add(fp)

        if not self.remaining_initial_input:
            return

        remaining: list[TResponseInputItem] = []
        for pending in self.remaining_initial_input:
            if id(pending) in delivered_source_ids:
                continue
            pending_fp = _fingerprint_for_tracker(pending)
            if pending_fp and pending_fp in delivered_by_content:
                continue
            remaining.append(pending)

        self.remaining_initial_input = remaining or None

    def _delivery_sources(
        self, items: Sequence[TResponseInputItem]
    ) -> list[_PreparedSourceIdentity | None]:
        """Match retained items first, then assign remaining occurrences to unchanged copies."""
        sources: list[_PreparedSourceIdentity | None] = [None] * len(items)
        retained: set[tuple[int, str | None]] = set()
        copies: dict[str, list[int]] = {}
        for index, item in enumerate(items):
            entry = self.prepared_item_sources.get(id(item))
            if entry is not None and entry[0] is item:
                sources[index] = (entry[1], entry[2])
                retained.add((id(entry[1]), entry[2]))
            elif fingerprint := _fingerprint_for_tracker(item):
                copies.setdefault(fingerprint, []).append(index)

        error = (
            "The runner cannot safely associate a reconstructed item with pending RunState "
            "input. Preserve the original item in filters and hooks when the order is ambiguous."
        )
        partial: dict[tuple[int, str | None], str] = {}
        for fingerprint, indices in copies.items():
            candidates = [
                source
                for source in self.prepared_item_sources_by_fingerprint.get(fingerprint, [])
                if (id(source[0]), source[1]) not in retained
            ]
            if len(indices) < len(candidates):
                # An original and a pending item receive different receipts.
                input_ids = {input_id for _, input_id in candidates}
                if None in input_ids and len(input_ids) > 1:
                    raise UserError(error)
                # A copied subset cannot say whether to release queue capacity.
                live = self.live_input_ids
                # Remote queue receipts identify individual messages even for adjacent equal text.
                if live and input_ids & live and (input_ids - live or self.distinct_live_receipts):
                    raise UserError(error)
                partial.update(((id(item), key), fingerprint) for item, key in candidates)
            for index, source in zip(indices, candidates, strict=False):
                sources[index] = source

        matched = {(id(source[0]), source[1]) for source in sources if source is not None}
        ordered = [(id(item), key) for _, item, key in self.prepared_item_sources.values()]
        if any(source is None for source in sources) and any(
            key[1] is not None and key not in matched for key in ordered
        ):
            raise UserError(error)
        if partial:
            # In "A, B, A", sending one copy of A could leave either "A, B"
            # or "B, A" pending. Ignore only items we know were included.
            possible = (partial.get(key) for key in ordered if key in partial or key not in matched)
            groups = [key for key, _ in groupby(possible) if key is not None]
            if len(groups) != len(set(groups)):
                raise UserError(error)
        if (
            self.tracking_steered_task
            and any(
                source is None and item.get("type") == "mcp_approval_response"
                for item, source in zip(items, sources, strict=True)
            )
            and any((id(item), None) not in matched for item in self.withheld_original().values())
        ):
            # Even one missing task and one new approval can be unrelated.
            raise UserError(
                "The runner cannot safely associate a hosted approval with an omitted task. "
                "Edit the original item in place if the approval replaces it, "
                "or include all task messages."
            )
        return sources

    def snapshot_delivery(
        self, items: Sequence[TResponseInputItem]
    ) -> list[TResponseInputItem] | None:
        if self._approval_sources is None:
            return None
        # Hooks can retain the request. Keep each item paired with the source
        # that will receive its receipt, even while the adapter waits to send.
        sources = self._delivery_sources(items)
        snapshot = ItemHelpers.input_to_new_input_list(list(items))
        for item, matched, detached in zip(items, sources, snapshot, strict=True):
            source, input_id = matched if matched is not None else self._delivery_source(item)
            self.delivered_item_sources[id(detached)] = (detached, source, input_id)
        return snapshot

    def validate_approval_sources(self, items: Sequence[TResponseInputItem]) -> None:
        if self._approval_sources is None:
            return
        if not self.primed_from_state and not self.prepared_tool_results:
            # A fresh request can supply an initial approval through its filter.
            return
        # A saved task cannot grant permission again after a lost reply. An
        # issued approval must also receive its own receipt on a fresh run.
        allowed = self._approval_sources.copy()
        for item in items:
            source, input_id = self._delivery_source(item)
            if item.get("type") != "mcp_approval_response" and not (
                isinstance(source, dict) and source.get("type") == "mcp_approval_response"
            ):
                continue
            digest = digest_input_item(item)
            if (
                input_id is not None
                or digest is None
                or source is not allowed.pop(digest, None)
                or digest_input_item(source) != digest
            ):
                raise UserError(
                    "Cannot match the hosted approval to its issued decision. Review it again."
                )

    def rewind_input(self, items: Sequence[TResponseInputItem]) -> None:
        """Rewind previously marked inputs so they can be resent."""
        if not items:
            return

        rewind_items: list[TResponseInputItem] = []
        for item in items:
            if item is None:
                continue
            source_item, input_id = self._delivery_source(item)
            rewind_items.append(source_item)
            _untrack_object(self.sent_items, source_item)
            fp = _fingerprint_for_tracker(source_item)
            if input_id is None and fp:
                self.sent_item_fingerprints.discard(fp)

        if not rewind_items:
            return

        logger.debug("Queued %d items to resend after conversation retry", len(rewind_items))
        existing = self.remaining_initial_input or []
        self.remaining_initial_input = rewind_items + existing

    def prepare_input(
        self,
        original_input: str | list[TResponseInputItem],
        generated_items: list[RunItem],
        *,
        track_handoff_input: bool = False,
    ) -> list[TResponseInputItem]:
        """Assemble the next model input while skipping duplicates and approvals."""
        self.prepared_item_sources.clear()
        self.prepared_item_sources_by_fingerprint.clear()
        self.prepared_tool_results.clear()
        self.delivered_item_sources.clear()
        if not self.remaining_initial_input:
            # Keep the last receipt through response acceptance, then release the task.
            self._steered_original = ()

        prepared_initial_items: list[TResponseInputItem] = []
        prepared_generated_items: list[TResponseInputItem] = []
        generated_item_sources: dict[int, _PreparedSourceIdentity] = {}

        if self.handoff_input_digest is not None and self.handoff_input_digest != digest_input_item(
            ItemHelpers.input_to_new_input_list(original_input)
        ):
            # A later context rewrite cannot remove the original input from the server chain.
            self.handoff_input_digest = None

        if not self.sent_initial_input:
            initial_items = ItemHelpers.input_to_new_input_list(original_input)
            # Hydrated trackers have already sent their initial input. A saved response ID
            # alone cannot establish whether the first request inherited earlier history.
            if (
                track_handoff_input
                and self.auto_previous_response_id
                and self.conversation_id is None
                and self.previous_response_id is None
            ):
                self.handoff_input_digest = digest_input_item(initial_items)
            prepared_initial_items = normalize_input_items_for_api(initial_items)
            for prepared_item, source_item in zip(
                prepared_initial_items, initial_items, strict=False
            ):
                self._register_prepared_item_source(prepared_item, source_item)
            filtered_initials = []
            for item in initial_items:
                if item is None or isinstance(item, str | bytes):
                    continue
                filtered_initials.append(item)
            self.remaining_initial_input = filtered_initials or None
            self.sent_initial_input = True
        elif self.remaining_initial_input:
            prepared_initial_items = normalize_input_items_for_api(self.remaining_initial_input)
            for prepared_item, source_item in zip(
                prepared_initial_items, self.remaining_initial_input, strict=False
            ):
                self._register_prepared_item_source(prepared_item, source_item)

        for item in generated_items:  # type: ignore[assignment]
            run_item: RunItem = cast(RunItem, item)
            if run_item.type == "tool_approval_item":
                continue

            raw_item = run_item.raw_item
            if raw_item is None:
                continue

            input_id = run_item.input_id if isinstance(run_item, InputItem) else None
            if input_id is not None and input_id in self.accepted_input_item_ids:
                continue

            item_id = _normalize_server_item_id(
                raw_item.get("id") if isinstance(raw_item, dict) else getattr(raw_item, "id", None)
            )
            if item_id is not None and item_id in self.server_item_ids:
                continue

            call_id = _extract_call_id(raw_item)
            has_output_payload = _has_output_payload(raw_item)
            if (
                isinstance(call_id, str)
                and has_output_payload
                and call_id in self.server_tool_call_ids
            ):
                continue

            if _is_tracked_object(self.sent_items, raw_item) or _is_tracked_object(
                self.server_items, raw_item
            ):
                continue

            converted_input_item = run_item_to_input_item(run_item, self.reasoning_item_id_policy)
            if converted_input_item is None:
                continue
            fp = _fingerprint_for_tracker(converted_input_item)
            if fp and fp in self.server_output_fingerprints:
                continue
            if (
                input_id is None
                and fp
                and self.primed_from_state
                and fp in self.sent_item_fingerprints
            ):
                continue
            anonymous_tool_search_fp = _anonymous_tool_search_fingerprint(converted_input_item)
            if (
                self.primed_from_state
                and anonymous_tool_search_fp
                and item_id is None
                and not isinstance(call_id, str)
                and anonymous_tool_search_fp in self.restored_anonymous_tool_search_fingerprints
            ):
                continue

            prepared_generated_items.append(converted_input_item)
            generated_item_sources[id(converted_input_item)] = (
                cast(TResponseInputItem, raw_item),
                input_id,
            )

        normalized_generated_items = normalize_input_items_for_api(prepared_generated_items)
        normalized_generated_sources: dict[int, _PreparedSourceIdentity] = {
            id(normalized_item): generated_item_sources[id(source_item)]
            for normalized_item, source_item in zip(
                normalized_generated_items, prepared_generated_items, strict=False
            )
        }
        filtered_generated_items = drop_orphan_function_calls(normalized_generated_items)
        for item in filtered_generated_items:
            prepared_source = normalized_generated_sources.get(id(item))
            if prepared_source is not None:
                source_item, input_id = prepared_source
                self._register_prepared_item_source(item, source_item, input_id=input_id)

        self._approval_sources = None
        pending = any(
            input_id is not None for _, _, input_id in self.prepared_item_sources.values()
        )
        if (
            pending
            or self.tracking_steered_task
            or (self.live_input_ids is not None and self.prepared_tool_results)
        ):
            # A message can arrive after dispatch. Bind issued decisions before
            # hooks can edit them, even when the queue is still empty.
            self._approval_sources = {
                digest: item
                for (kind, _), item in self.prepared_tool_results.items()
                if kind == "mcp_approval_response"
                and item is not None
                and (digest := digest_input_item(item)) is not None
            }
        return prepared_initial_items + filtered_generated_items

    def _register_prepared_item_source(
        self,
        prepared_item: TResponseInputItem,
        source_item: TResponseInputItem | None = None,
        *,
        input_id: str | None = None,
    ) -> None:
        if source_item is None:
            source_item = prepared_item
        self.prepared_item_sources[id(prepared_item)] = (prepared_item, source_item, input_id)
        key = _tool_result_key(source_item)
        if key is not None:
            # Never guess between occurrences or acknowledge pending user input by tool ID.
            self.prepared_tool_results[key] = (
                source_item if input_id is None and key not in self.prepared_tool_results else None
            )
        fingerprint = _fingerprint_for_tracker(prepared_item)
        if fingerprint:
            self.prepared_item_sources_by_fingerprint.setdefault(fingerprint, []).append(
                (source_item, input_id)
            )

    def _consume_prepared_item_source(self, item: TResponseInputItem) -> _PreparedSourceIdentity:
        direct_entry = self.prepared_item_sources.get(id(item))
        direct_source: _PreparedSourceIdentity | None = None
        if direct_entry is not None and direct_entry[0] is item:
            self.prepared_item_sources.pop(id(item), None)
            direct_source = (direct_entry[1], direct_entry[2])

        fingerprint = _fingerprint_for_tracker(item)
        if not fingerprint:
            return direct_source if direct_source is not None else (item, None)

        source_items = self.prepared_item_sources_by_fingerprint.get(fingerprint)
        if not source_items:
            if direct_source is not None:
                return direct_source
            key = _tool_result_key(item)
            source = self.prepared_tool_results.get(key) if key is not None else None
            return (source if source is not None else item, None)

        source_item = direct_source if direct_source is not None else source_items[0]
        for index, candidate in enumerate(source_items):
            if candidate[0] is source_item[0] and candidate[1] == source_item[1]:
                source_items.pop(index)
                break

        if not source_items:
            self.prepared_item_sources_by_fingerprint.pop(fingerprint, None)

        return source_item

    def _delivery_source(self, item: TResponseInputItem) -> _PreparedSourceIdentity:
        delivered_entry = self.delivered_item_sources.get(id(item))
        if delivered_entry is not None and delivered_entry[0] is item:
            return delivered_entry[1], delivered_entry[2]

        source_item, input_id = self._consume_prepared_item_source(item)
        self.delivered_item_sources[id(item)] = (item, source_item, input_id)
        return source_item, input_id

    def mark_input_as_accepted(
        self, items: Sequence[TResponseInputItem], response: ModelResponse
    ) -> None:
        """Record pending-input occurrences present in a successful server request."""
        accepted_results: list[str] = []
        for item in items:
            if item is None:
                continue
            source_item, input_id = self._delivery_source(item)
            if input_id is not None:
                self.accepted_input_item_ids.add(input_id)
            elif (digest := _tool_result_digest(source_item)) is not None:
                accepted_results.append(digest)
        response._accepted_tool_result_digests = tuple(accepted_results)
