from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, cast

from openai import AsyncOpenAI

from .._tool_identity import get_hosted_mcp_approval_request_identity
from ..items import TResponseInputItem
from ..logger import log_model_and_tool_action_warning
from ..models._openai_shared import get_default_openai_client
from ..models._response_output import reject_reasoning_update
from ..models.fake_id import FAKE_RESPONSES_ID
from ..run_internal.items import (
    ReasoningItemIdPolicy,
    apply_reasoning_item_id_policy,
    digest_input_item,
    drop_orphan_function_calls,
    normalize_input_items_for_api,
)
from ..run_internal.run_cancellation import _stop_requested
from ..usage import _derive_missing_response_total, _response_usage_to_usage
from .openai_conversations_session import OpenAIConversationsSession
from .session import (
    OpenAIResponsesCompactionArgs,
    OpenAIResponsesCompactionAwareSession,
    SessionABC,
    _await_mutation,
    _compaction_tail,
    _CompactionSnapshot,
    _CompactionTail,
)

if TYPE_CHECKING:
    from ..run_context import RunContextWrapper
    from .session import Session

logger = logging.getLogger("openai-agents.openai.compaction")

DEFAULT_COMPACTION_THRESHOLD = 10
_ALL_SESSION_ITEMS_LIMIT = 2_147_483_647

OpenAIResponsesCompactionMode = Literal["previous_response_id", "input", "auto"]


_ModelExchange = tuple[tuple[str, ...], ReasoningItemIdPolicy | None]
_CompactionRead = tuple[list[TResponseInputItem], bool, Callable[[int], bool] | None]
_CompactionReader = Callable[[int | None], Awaitable[_CompactionRead]]


def _is_automatic_compaction(wrapper: RunContextWrapper[Any] | None) -> bool:
    return wrapper is not None and bool(getattr(wrapper, "_session_compaction_is_automatic", False))


def _is_user_message(item: TResponseInputItem) -> bool:
    if not isinstance(item, dict):
        return False
    if item.get("type") == "message":
        return item.get("role") == "user"
    return item.get("role") == "user" and "content" in item


def select_compaction_candidate_items(
    items: list[TResponseInputItem],
) -> list[TResponseInputItem]:
    """Select compaction candidate items.

    Excludes user messages and compaction items.
    """

    return [
        item
        for item in items
        if not (
            _is_user_message(item) or (isinstance(item, dict) and item.get("type") == "compaction")
        )
    ]


def default_should_trigger_compaction(context: dict[str, Any]) -> bool:
    """Default decision: compact when >= 10 candidate items exist."""
    return len(context["compaction_candidate_items"]) >= DEFAULT_COMPACTION_THRESHOLD


def is_openai_model_name(model: str) -> bool:
    """Validate model name follows OpenAI conventions."""
    trimmed = model.strip().rsplit("/", 1)[-1]
    if not trimmed:
        return False

    # Handle fine-tuned models: ft:gpt-4.1:org:proj:suffix
    without_ft_prefix = trimmed[3:] if trimmed.startswith("ft:") else trimmed
    root = without_ft_prefix.split(":", 1)[0]

    # Allow gpt-* and o* models
    if root.startswith("gpt-"):
        return True
    if root.startswith("o") and root[1:2].isdigit():
        return True

    return False


@dataclass(frozen=True)
class _PendingCompactionWindow:
    """Verify the visible suffix after an append before trusting a potentially stale read."""

    expected: tuple[str | None, ...]
    use_default_limit: bool
    observed_count: int = 0

    def matches(self, items: tuple[str | None, ...]) -> bool:
        """Require the appended suffix and any longer history already observed."""
        if not items or len(items) < self.observed_count or None in items:
            return False
        # A shorter read ending in a repeated item could predate the append,
        # even if the old aggregate began before the visible window.
        if len(items) < len(self.expected) and items[-1] in self.expected[:-1]:
            return False
        return items[-len(self.expected) :] == self.expected[-len(items) :]


class OpenAIResponsesCompactionSession(SessionABC, OpenAIResponsesCompactionAwareSession):
    """Session decorator that triggers responses.compact when stored history grows.

    Works with OpenAI Responses API models only. Wraps any Session (except
    OpenAIConversationsSession) and automatically calls the OpenAI responses.compact
    API after each turn when the decision hook returns True. The runner skips
    automatic compaction when the exchange contains a configuration update or
    refers to history it cannot inspect.

    Automatic compaction matches stored history against the latest successful model
    exchange, preserving order and repeated occurrences. Native SQLite, async SQLite, and
    SQLAlchemy (SQLite/PostgreSQL/MySQL) stores can atomically replace a bounded,
    model-visible suffix while retaining older
    history. Partial suffixes start at a user message to preserve preceding model item
    groups. Other stores require complete coverage. Partial snapshots use input mode;
    explicit previous_response_id mode requires complete coverage. The decision hook
    must approve the selected snapshot and mode before compaction.
    Item matching respects the wrapped store's declared ID-matching policy and the
    current run's reasoning-ID policy. Explicit manual
    ``run_compaction()`` calls still compact the stored history and should be used
    only when that history may be sent.
    """

    def __init__(
        self,
        session_id: str,
        underlying_session: Session,
        *,
        client: AsyncOpenAI | None = None,
        model: str = "gpt-6-luna",
        compaction_mode: OpenAIResponsesCompactionMode = "auto",
        should_trigger_compaction: Callable[[dict[str, Any]], bool] | None = None,
        max_rollback_items: int | None = None,
    ):
        """Initialize the compaction session.

        Args:
            session_id: Identifier for this session.
            underlying_session: Session store that holds the compacted history. Cannot be
                OpenAIConversationsSession.
            client: OpenAI client for responses.compact API calls. Defaults to
                get_default_openai_client() or new AsyncOpenAI().
            model: Model to use for responses.compact. Defaults to "gpt-6-luna". Must be an
                OpenAI model name (gpt-*, o*, or ft:gpt-*).
            compaction_mode: Controls how the compaction request provides conversation
                history. "auto" (default) uses input when the last response was not
                stored or no response_id is available.
            should_trigger_compaction: Custom decision hook. Defaults to triggering when
                10+ compaction candidates exist.
            max_rollback_items: Optional positive item-count budget for complete history
                snapshots used by manual compaction and legacy whole-history replacement.
                Oversized history raises ValueError before the compaction API call or
                replacement. Reads request at most this budget plus one overflow item.
                None (default) preserves the existing unlimited rollback policy. This is
                not a byte limit or a limit on stored history or model input. Native
                automatic suffix replacement does not need a full-history rollback
                snapshot and is unaffected. SessionSettings.limit remains a retrieval
                default, independent of this budget.
        """
        if isinstance(underlying_session, OpenAIConversationsSession):
            raise ValueError(
                "OpenAIResponsesCompactionSession cannot wrap OpenAIConversationsSession "
                "because it manages its own history on the server."
            )

        if not is_openai_model_name(model):
            raise ValueError(f"Unsupported model for OpenAI responses compaction: {model}")

        if max_rollback_items is not None and max_rollback_items <= 0:
            raise ValueError("max_rollback_items must be positive or None")

        self.session_id = session_id
        self.underlying_session = underlying_session
        self._client = client
        self.model = model
        self.compaction_mode = compaction_mode
        self.max_rollback_items = max_rollback_items
        self.should_trigger_compaction = (
            should_trigger_compaction
            if should_trigger_compaction is not None
            else default_should_trigger_compaction
        )

        # Retain only matching evidence while the store's post-append view is unconfirmed.
        self._compaction_window: list[TResponseInputItem] | _PendingCompactionWindow | None = None
        self._retained_response: tuple[str, _ModelExchange | None] | None = None
        self._deferred_response_id: str | None = None
        self._last_unstored_response_id: str | None = None
        # Serialize wrapper mutations against compaction snapshot/replace/restore so a
        # cancellation rollback cannot rewrite past a newer concurrent write.
        self._mutation_lock = asyncio.Lock()
        # Runner persistence can carry this wrapper-local generation across the
        # append-to-compaction gap. A later wrapper mutation revokes that one
        # pending automatic replacement without inferring ownership from history.
        self._mutation_generation = 0
        self._tail_id: int | None = None
        self._generation_scope = self._compaction_scope

    @property
    def _response_id(self) -> str | None:
        return self._retained_response[0] if self._retained_response else None

    @property
    def _compaction_scope(self) -> object | None:
        scope = getattr(self.underlying_session, "_compaction_scope", None)
        return scope if isinstance(scope, tuple) else None

    @property
    def _ignore_ids_for_matching(self) -> bool:
        """Preserve the wrapped store's declared item-matching policy."""
        return bool(getattr(self.underlying_session, "_ignore_ids_for_matching", False))

    @property
    def client(self) -> AsyncOpenAI:
        if self._client is None:
            default_client = get_default_openai_client()
            self._client = default_client if default_client is not None else AsyncOpenAI()
        return self._client

    def _resolve_compaction_mode_for_response(
        self,
        *,
        response_id: str | None,
        store: bool | None,
        requested_mode: OpenAIResponsesCompactionMode | None,
    ) -> _ResolvedCompactionMode:
        mode = requested_mode or self.compaction_mode
        if (
            mode == "auto"
            and store is None
            and response_id is not None
            and response_id == self._last_unstored_response_id
        ):
            return "input"
        return _resolve_compaction_mode(mode, response_id=response_id, store=store)

    async def run_compaction(
        self,
        args: OpenAIResponsesCompactionArgs | None = None,
        *,
        wrapper: RunContextWrapper[Any] | None = None,
    ) -> None:
        """Run compaction using responses.compact API.

        When a run context is provided, the billed compaction request contributes to
        that run's usage totals.

        If the store cannot confirm an acknowledged append, compaction skips the
        request even with force=True. A later call retries the read.

        In auto mode, manual calls skip compaction when the retained Runner
        response cannot be verified against the full stored history. After a
        mismatch, a retry cannot reuse that ID implicitly, even if history shrinks.

        Manual calls skip compaction if a synchronous function call lacks its
        output or a hosted MCP approval request lacks its response, even with
        force=True. Call again after resolving the pending requests.

        Manual calls replace the complete stored history, even when the underlying
        retrieval default exposes fewer items to the compaction request. A finite
        max_rollback_items budget checks the complete rollback history before loading
        candidates, including forced calls. Overflow leaves history unchanged.
        With EncryptedSession, whole-history compaction skips the request if a
        complete scan cannot verify that every stored row is readable or expired,
        or if the selected input changes during verification.
        For AdvancedSQLiteSession, supply a response_id on each call that needs
        previous_response_id mode. A stored ID may belong to another branch.
        """
        await self._run_compaction(args, wrapper=wrapper)

    async def _run_compaction(
        self,
        args: OpenAIResponsesCompactionArgs | None,
        *,
        wrapper: RunContextWrapper[Any] | None,
        read_items: _CompactionReader | None = None,
        prepare_items: Callable[[list[TResponseInputItem]], list[TResponseInputItem]] | None = None,
        read_snapshot: Callable[[int], Awaitable[_CompactionSnapshot | None]] | None = None,
    ) -> None:
        # Keep one wrapper mutation boundary from the snapshot through replacement.
        # A concurrent add, pop, or clear waits here and then runs against the
        # compacted state instead of being overwritten by a stale replacement.
        async with self._mutation_lock:
            has_expected_generation = wrapper is not None and hasattr(
                wrapper, "_session_compaction_generation"
            )
            expected_generation = (
                getattr(wrapper, "_session_compaction_generation", None)
                if has_expected_generation
                else None
            )
            if has_expected_generation and (
                not isinstance(expected_generation, int)
                or expected_generation != self._mutation_generation
            ):
                if wrapper is not None and self._compaction_scope is not None:
                    wrapper._session_compaction_usage_target = None  # type: ignore[attr-defined]
                logger.warning(
                    "Skipped compaction because the runner could not verify session history. "
                    "This can happen after restoring a saved RunState or if another run "
                    "changed the session."
                )
                return
            await self._run_compaction_locked(
                args,
                wrapper=wrapper,
                read_items=read_items,
                prepare_items=prepare_items,
                read_snapshot=read_snapshot,
            )

    async def _run_compaction_locked(
        self,
        args: OpenAIResponsesCompactionArgs | None,
        *,
        wrapper: RunContextWrapper[Any] | None,
        read_items: _CompactionReader | None = None,
        prepare_items: Callable[[list[TResponseInputItem]], list[TResponseInputItem]] | None = None,
        read_snapshot: Callable[[int], Awaitable[_CompactionSnapshot | None]] | None = None,
    ) -> None:
        scope = self._compaction_scope
        requires_snapshot = scope is not None
        is_automatic = _is_automatic_compaction(wrapper)
        model_exchange: _ModelExchange = getattr(
            wrapper, "_session_compaction_model_exchange", ((), None)
        )
        model_items, _ = model_exchange
        if args and args.get("response_id"):
            # Bind the Runner's evidence to its ID even when the decision hook declines.
            self._retained_response = (
                args["response_id"],
                model_exchange if is_automatic else None,
            )
        elif requires_snapshot:
            # A retained response may belong to a different branch.
            self._retained_response = None
        requested_mode = args.get("compaction_mode") if args else None
        if args and "store" in args:
            store = args["store"]
            if store is False and self._response_id:
                self._last_unstored_response_id = self._response_id
            elif store is True and self._response_id == self._last_unstored_response_id:
                self._last_unstored_response_id = None
        else:
            store = None
        resolved_mode = self._resolve_compaction_mode_for_response(
            response_id=self._response_id,
            store=store,
            requested_mode=requested_mode,
        )

        if resolved_mode == "previous_response_id" and not self._response_id:
            raise ValueError(
                "OpenAIResponsesCompactionSession.run_compaction requires a response_id "
                "when using previous_response_id compaction."
            )

        # Keep the saved response ID and store setting even if the run stops.
        if is_automatic and (not model_items or _stop_requested()):
            return
        retained_exchange = (
            self._retained_response[1]
            if not is_automatic
            and (requested_mode or self.compaction_mode) == "auto"
            and resolved_mode == "previous_response_id"
            and self._retained_response
            else None
        )
        # Outer encryption exposes raw envelopes here. Only compare logical history.
        rollback_exchange = retained_exchange if read_items is None else None
        snapshot: _CompactionSnapshot | None = None
        if read_snapshot is None:
            read_snapshot = getattr(self.underlying_session, "_get_compaction_snapshot", None)
        rollback_limit = (
            _ALL_SESSION_ITEMS_LIMIT
            if self.max_rollback_items is None
            else self.max_rollback_items + 1
        )
        if not is_automatic and requires_snapshot:
            # Pin manual input and replacement to the same branch across the API await.
            if read_snapshot is None:
                return
            snapshot = await read_snapshot(rollback_limit)
            if snapshot is None:
                raise ValueError("Cannot safely compact incomplete branch history")
            if self.max_rollback_items is not None and (
                not snapshot.complete or len(snapshot.items) > self.max_rollback_items
            ):
                raise ValueError(
                    "Compaction history exceeds max_rollback_items; history was retained"
                )
            if not snapshot.complete:
                raise ValueError("Cannot safely compact incomplete branch history")
        elif not is_automatic and self.max_rollback_items is not None:
            # Check all rows that would be replaced without retaining hidden
            # history across the policy callback. Outer encryption verifies below.
            rollback, _ = await self._read_rollback_items(
                observe_tail=read_items is None,
                retained_exchange=rollback_exchange,
            )
            if read_items is None and not self._check_manual_history(rollback, retained_exchange):
                return
            del rollback

        # A revoked ID cannot authorize a retry. Do not cache an incomplete turn
        # again, even when the decision hook would decline the request.
        if retained_exchange is not None and not retained_exchange[0]:
            return

        decision = await self._ensure_compaction_candidates(
            read_items, budget=None if is_automatic else self.max_rollback_items
        )
        if decision is None:
            return
        session_items, _, _ = decision
        # A policy veto can end the run before the snapshot ownership check.
        if (
            is_automatic
            and requires_snapshot
            and self._generation_scope is not self._compaction_scope
        ):
            if wrapper is not None:
                wrapper._session_compaction_usage_target = None  # type: ignore[attr-defined]
            return
        if snapshot is not None:
            if scope is not self._compaction_scope:
                return
            if not _matches_manual_window(session_items, snapshot.items):
                return
            if _has_incomplete_tool_groups(snapshot.items, automatic=False):
                return
        if is_automatic and _stop_requested():
            return

        compaction_candidate_items = select_compaction_candidate_items(session_items)
        force = args.get("force", False) if args else False
        should_compact = force or self.should_trigger_compaction(
            {
                "response_id": self._response_id,
                "compaction_mode": resolved_mode,
                "compaction_candidate_items": compaction_candidate_items,
                "session_items": session_items,
            }
        )

        # A branch's default read can omit items that fit in the model exchange
        # before the latest append. Count the matched suffix before declining.
        if not should_compact and not (
            requires_snapshot
            and is_automatic
            and self.should_trigger_compaction is default_should_trigger_compaction
            and len(model_items) > len(session_items)
        ):
            logger.debug(
                "skip: decision hook declined compaction for %s (mode=%s)",
                self._response_id,
                resolved_mode,
            )
            return

        input_is_current: Callable[[int], bool] | None = None
        suffix_start = 0
        if is_automatic:
            approved_session_items = session_items
            approved_mode = resolved_mode
            if read_snapshot is not None:
                snapshot = await read_snapshot(len(model_items) + 1)
                if _stop_requested():
                    return
            # A sibling containing only a shared prefix can match the model exchange.
            # Require the selection that owned the Runner read until the snapshot is pinned.
            if requires_snapshot and (
                self._generation_scope is not self._compaction_scope
                or self._tail_id is None
                or (snapshot is not None and snapshot.tail_id != self._tail_id)
            ):
                if wrapper is not None:
                    wrapper._session_compaction_usage_target = None  # type: ignore[attr-defined]
                return
            if requires_snapshot and snapshot is None:
                # Unreadable history prevents compaction but does not revoke the verified append.
                return
            if snapshot is not None:
                session_items = _normalize_compaction_session_items(snapshot.items)
                complete = snapshot.complete
            else:
                # Backends without atomic suffix replacement still require complete
                # coverage, established by a finite read after the hook approves.
                coverage = await self._ensure_compaction_candidates(
                    read_items, limit=len(model_items) + 1
                )
                if coverage is None or _stop_requested():
                    return
                session_items, complete, input_is_current = coverage
            matched_items = self._match_model_suffix(session_items, model_exchange)
            suffix_start = len(session_items) - len(matched_items)
            if not matched_items or (snapshot is None and (not complete or suffix_start > 0)):
                logger.warning(
                    "Skipped automatic compaction because complete stored history could not "
                    "be matched to the latest model exchange. Session history was retained."
                )
                return
            if snapshot is not None and (not complete or suffix_start > 0):
                # A response chain may summarize earlier items that will be retained.
                # Only input mode can scope the summary to this exact suffix.
                if (requested_mode or self.compaction_mode) == "previous_response_id":
                    return
                resolved_mode = "input"
            session_items = list(reversed(matched_items))
            if snapshot is not None and (not complete or suffix_start > 0):
                # Start at a caller message so retained reasoning and its following
                # model-emitted item stay together, including outside this window.
                boundary = next(
                    (index for index, item in enumerate(session_items) if _is_user_message(item)),
                    None,
                )
                if boundary is None:
                    return
                suffix_start += boundary
                session_items = session_items[boundary:]
            if _has_incomplete_tool_groups(session_items, automatic=True):
                return
            compaction_candidate_items = select_compaction_candidate_items(session_items)
            # A bounded reload may include history omitted from the hook's initial
            # cached/default-limited view. Require approval of the actual snapshot.
            if (
                not should_compact
                or session_items != approved_session_items
                or resolved_mode != approved_mode
            ) and not self.should_trigger_compaction(
                {
                    "response_id": self._response_id,
                    "compaction_mode": resolved_mode,
                    "compaction_candidate_items": compaction_candidate_items,
                    "session_items": session_items,
                }
            ):
                return
        elif snapshot is None:
            # A retrieval limit can hide rows that the encryption key cannot authenticate.
            # Verify the full history only after the policy has approved the request.
            check_history = read_items
            if check_history is None:
                check_history = getattr(self.underlying_session, "_read_compaction_items", None)
            if check_history is not None:
                verified, complete, input_is_current = await check_history(rollback_limit)
                if not complete or not _matches_manual_window(session_items, verified):
                    return
                if not self._check_manual_history(verified, retained_exchange):
                    return
                # Keep decrypted items outside the approved window out of provider tracebacks.
                del verified
            else:
                # The selected input and rollback history can come from different
                # reads. Neither may contain an unresolved call or approval.
                if _has_incomplete_tool_groups(session_items, automatic=False):
                    return
                if self.max_rollback_items is None:
                    history, _ = await self._read_rollback_items(observe_tail=False)
                    if not self._check_manual_history(history, retained_exchange):
                        return
                    del history

        if is_automatic and snapshot is None and self.max_rollback_items is not None:
            _, matches = await self._read_rollback_items(observe_tail=read_items is None)
            if not matches or _stop_requested():
                return

        logger.debug(
            "compact: start for %s using %s (mode=%s)",
            self._response_id,
            self.model,
            resolved_mode,
        )

        compact_kwargs: dict[str, Any] = {"model": self.model}
        if resolved_mode == "previous_response_id":
            compact_kwargs["previous_response_id"] = self._response_id
        else:
            # Manual compaction may reuse cached raw output from the preceding compaction.
            compact_input = normalize_input_items_for_api(session_items)
            # Direct compaction bypasses Responses model request cleanup.
            for item in compact_input:
                if item.get("role") == "assistant" and item.get("id") == FAKE_RESPONSES_ID:
                    cast(dict[str, Any], item).pop("id")
            compact_kwargs["input"] = compact_input

        compacted = await self.client.responses.compact(**compact_kwargs)

        compacted_usage = getattr(compacted, "usage", None)
        if wrapper is not None and compacted_usage is not None:
            _derive_missing_response_total(compacted)
            wrapper.usage.add(_response_usage_to_usage(compacted_usage))

        output_items = _strip_orphaned_assistant_ids(
            _normalize_compaction_output_items(compacted.output or [])
        )

        if snapshot is not None:
            # A TTL veto starts no transaction, so the caller still owns its generation.
            if (
                resolved_mode == "input"
                and snapshot.input_is_current is not None
                and not snapshot.input_is_current(len(session_items))
            ):
                self._retained_response = None
                return
            committed_tail: _CompactionTail | None = None

            async def replace_snapshot(snapshot: _CompactionSnapshot) -> bool:
                nonlocal committed_tail
                replaced = await snapshot.replace_suffix(suffix_start, output_items)
                if replaced:
                    # Publish the backend's successful outcome before caller cancellation
                    # is propagated. Runner can settle its checkpoint without inferring
                    # success from history that merely differs from the original append.
                    self._deferred_response_id = None
                    committed_tail = snapshot.replacement_tail
                    if wrapper is not None:
                        wrapper._session_compaction_completed = True  # type: ignore[attr-defined]
                if wrapper is not None:
                    # A rejected snapshot must not charge the newer writer's turn.
                    wrapper._session_compaction_usage_target = (  # type: ignore[attr-defined]
                        committed_tail.usage_target if committed_tail is not None else None
                    )
                return replaced

            try:
                replaced = await _await_mutation(replace_snapshot(snapshot))
                if not replaced:
                    logger.warning(
                        "Skipped compaction replacement because the stored suffix changed."
                    )
                    return
            finally:
                # A transaction can commit before cancellation or acknowledgement failure.
                self._mutation_generation += 1
                if (
                    wrapper is not None
                    and committed_tail is not None
                    and committed_tail.row_id is not None
                    and self._generation_scope is self._compaction_scope
                ):
                    # Continue from the committed row, never a later writer's current tail.
                    self._tail_id = committed_tail.row_id
                    wrapper._session_compaction_generation = self._mutation_generation  # type: ignore[attr-defined]
                self._compaction_window = None
        else:
            # Manual calls and legacy complete snapshots retain whole-history
            # replacement with the existing rollback semantics.
            # Refresh after the API request so rollback cannot revive items that
            # expired while awaiting compaction. This read still honors the budget.
            previous_items, matches = await self._read_rollback_items(
                observe_tail=read_items is None,
                retained_exchange=rollback_exchange,
            )
            # Expiry can shorten the read or leave the selected envelopes in place.
            # Keep the confirmed tail because a short read can also be a lagging replica.
            if resolved_mode == "input" and (
                len(previous_items) < len(session_items)
                or (input_is_current is not None and not input_is_current(len(session_items)))
            ):
                self._retained_response = None
                return
            if not matches:
                return
            # A pending call may become visible only after the provider returns.
            if not is_automatic and not self._check_manual_history(
                previous_items, rollback_exchange
            ):
                return
            stored_output_items = (
                prepare_items(output_items) if prepare_items is not None else output_items
            )
            try:
                await self._replace_underlying_session_items(
                    output_items=stored_output_items, previous_items=previous_items, wrapper=wrapper
                )
            except (Exception, asyncio.CancelledError):
                self._mutation_generation += 1
                raise
            self._mutation_generation += 1
            self._compaction_window = (
                None if read_items is not None else self._window_after_append([], output_items)
            )

        # Clear the deferred marker only now that compaction has actually settled. Clearing it
        # before the fallible API call/replacement above would let a failed forced compaction
        # silently lose its "this must be forced" signal: a later retry recomputes `force` from
        # this marker, so an early clear makes the retry decline work that was still owed.
        self._deferred_response_id = None

        logger.debug(
            "compact: done for %s (mode=%s, output=%s)",
            self._response_id,
            resolved_mode,
            len(output_items),
        )

    async def get_items(self, limit: int | None = None) -> list[TResponseInputItem]:
        history_window = self._take_history_window()
        reader = self.underlying_session.get_items
        if history_window is not None:
            history_window.reader = reader
        return await reader(limit)

    _windowed_get_items = get_items

    def _compaction_tail_for_generation(self, generation: int | None) -> int | None:
        """Return the branch row owned by this read or append, never a later writer's tail."""
        if (
            generation != self._mutation_generation
            or self._generation_scope is not self._compaction_scope
        ):
            return None
        return self._tail_id

    async def _get_items_with_generation(
        self, read_items: Callable[[], Awaitable[list[TResponseInputItem]]]
    ) -> tuple[list[TResponseInputItem], int]:
        """Read one Runner snapshot with its exact wrapper generation."""
        async with self._mutation_lock:
            # Read through the outer Session so its decryption and filtering still apply.
            scope = self._compaction_scope
            if self._generation_scope is not scope:
                # A new branch selection invalidates every outstanding Runner read,
                # including reads made before switching away and back.
                self._generation_scope = scope
                self._mutation_generation += 1
                self._deferred_response_id = None
            if scope is None:
                return await read_items(), self._mutation_generation
            tail = _CompactionTail()
            token = _compaction_tail.set(tail)
            try:
                items = await read_items()
            finally:
                _compaction_tail.reset(token)
            if self._tail_id != tail.row_id:
                self._mutation_generation += 1
                self._tail_id = tail.row_id
            return items, self._mutation_generation

    def _match_model_suffix(
        self, session_items: list[TResponseInputItem], exchange: _ModelExchange
    ) -> list[TResponseInputItem]:
        """Return the model-visible suffix in reverse chronological order."""
        model_items, reasoning_item_id_policy = exchange
        # Consume model occurrences in order, allowing additional model-only items
        # between stored items while rejecting reordered or missing occurrences.
        # Replay may omit an old reasoning ID, but new caller input and filters can
        # retain it. Select only the representation present in the actual exchange.
        remaining = reversed(model_items)
        matched_items: list[TResponseInputItem] = []
        for item in reversed(session_items):
            digest = digest_input_item(item, ignore_ids_for_matching=self._ignore_ids_for_matching)
            normalized_item = apply_reasoning_item_id_policy([item], reasoning_item_id_policy)[0]
            normalized_digest = digest_input_item(
                normalized_item, ignore_ids_for_matching=self._ignore_ids_for_matching
            )
            matched_digest = next(
                (candidate for candidate in remaining if candidate in (digest, normalized_digest)),
                None,
            )
            if matched_digest is None:
                break
            matched_items.append(item if matched_digest == digest else normalized_item)
        return matched_items

    def _check_manual_history(
        self, history: list[TResponseInputItem], exchange: _ModelExchange | None
    ) -> bool:
        if _has_incomplete_tool_groups(history, automatic=False):
            return False
        if exchange is None:
            return True
        # Another wrapper may have saved messages before our decision window was read.
        # Never send uncovered history as an implicit input fallback.
        items = _normalize_compaction_session_items(history)
        if exchange[0] and len(self._match_model_suffix(items, exchange)) == len(items):
            return True
        self._revoke_implicit_response()
        return False

    def _revoke_implicit_response(self) -> None:
        # Keep the ID for explicit mode, but revoke its evidence for auto retries.
        # A later clear or pop could otherwise make the remaining prefix match.
        assert self._retained_response is not None
        self._retained_response = (self._retained_response[0], ((), None))
        # Reload the decision window on the next turn. The other writer may still
        # append its answer before then. Preserve any pending append evidence.
        if isinstance(self._compaction_window, list):
            self._compaction_window = None

    async def _read_rollback_items(
        self, *, observe_tail: bool, retained_exchange: _ModelExchange | None = None
    ) -> tuple[list[TResponseInputItem], bool]:
        """Return rollback history and whether it still matches the compaction decision."""
        limit = (
            _ALL_SESSION_ITEMS_LIMIT
            if self.max_rollback_items is None
            else self.max_rollback_items + 1
        )
        items = await self.underlying_session.get_items(limit=limit)
        # Even an overflowing read can reveal a retained item that a lagging retry misses.
        matches = not observe_tail or self._observe_compaction_tail(items)
        if self.max_rollback_items is not None and len(items) > self.max_rollback_items:
            # Even a partial read can prove the exchange has too few occurrences.
            if retained_exchange is not None and len(items) > len(retained_exchange[0]):
                self._revoke_implicit_response()
            raise ValueError("Compaction history exceeds max_rollback_items; history was retained")
        return items, matches

    async def _replace_underlying_session_items(
        self,
        *,
        output_items: list[TResponseInputItem],
        previous_items: list[TResponseInputItem],
        wrapper: RunContextWrapper[Any] | None = None,
    ) -> None:
        # Resolve on the immediate backend's type: transparent __getattr__ forwarding
        # must not bypass a wrapper's storage transforms (for example encryption).
        atomic_replace = getattr(type(self.underlying_session), "_atomic_replace_items", None)
        if atomic_replace is not None:

            async def replace_and_publish() -> bool:
                replaced = await atomic_replace(self.underlying_session, output_items)
                if replaced:
                    self._deferred_response_id = None
                    if wrapper is not None:
                        wrapper._session_compaction_completed = True  # type: ignore[attr-defined]
                return bool(replaced)

            try:
                # Publish the committed outcome to Runner before caller cancellation,
                # just as the atomic snapshot replacement path does.
                if await _await_mutation(replace_and_publish()):
                    return
            except (Exception, asyncio.CancelledError):
                # The transaction may commit before cancellation is delivered.
                self._compaction_window = None
                raise

        # The session may clear the list returned by get_items in place.
        previous_items = list(previous_items)

        # Treat clear → add as one replacement transaction. Exception and CancelledError
        # both restore previous history, and restore settlement is always drained so a
        # cancel during restore cannot leave an empty session.
        cleared = False
        try:
            await self.underlying_session.clear_session()
            cleared = True
            if output_items:
                await self.underlying_session.add_items(output_items)
        except Exception as error:
            await self._recover_from_failed_replacement(
                previous_items=previous_items,
                error=error,
                cleared=cleared,
            )
            raise
        except asyncio.CancelledError as error:
            await self._recover_from_failed_replacement(
                previous_items=previous_items,
                error=error,
                cleared=cleared,
            )
            raise

    async def _recover_from_failed_replacement(
        self,
        *,
        previous_items: list[TResponseInputItem],
        error: BaseException,
        cleared: bool,
    ) -> None:
        if not cleared:
            restore = self._restore_underlying_session_items_after_failed_clear(
                previous_items, error
            )
        else:
            restore = self._restore_underlying_session_items(previous_items, error)
        await self._await_restore_despite_cancellation(restore)

    async def _await_restore_despite_cancellation(self, restore: Awaitable[None]) -> None:
        """Await restore even when the current task keeps receiving cancellation.

        ``asyncio.shield`` alone is not enough: a second ``task.cancel()`` makes
        ``await asyncio.shield(restore)`` raise immediately while restore is still
        running. Keep re-awaiting the shielded task until it settles, then
        re-raise ``CancelledError`` so callers still observe cancellation.
        """
        restore_task = asyncio.ensure_future(restore)
        try:
            await asyncio.shield(restore_task)
        except asyncio.CancelledError:
            while not restore_task.done():
                try:
                    await asyncio.shield(restore_task)
                except asyncio.CancelledError:
                    continue
            # Retrieve the restore outcome so a failed restore does not warn about an
            # unretrieved task exception after we re-raise cancellation.
            _ = restore_task.exception() if not restore_task.cancelled() else None
            raise

    async def _restore_underlying_session_items_after_failed_clear(
        self,
        previous_items: list[TResponseInputItem],
        clear_error: BaseException,
    ) -> None:
        try:
            current_items, _ = await self._read_rollback_items(observe_tail=False)
        except Exception as inspection_error:
            log_model_and_tool_action_warning(
                logger,
                "Failed to inspect session history after compaction replacement clear failed.",
                inspection_error,
            )
            return

        if current_items == previous_items:
            return

        await self._restore_underlying_session_items(
            previous_items, clear_error, surviving_items=current_items
        )

    async def _restore_underlying_session_items(
        self,
        previous_items: list[TResponseInputItem],
        replacement_error: BaseException,
        *,
        surviving_items: list[TResponseInputItem] | None = None,
    ) -> None:
        try:
            if surviving_items is None:
                await self.underlying_session.clear_session()
            else:
                # Keep the intact prefix. Remove only the divergent tail without
                # repeating the clear that just failed.
                prefix = 0
                for current, previous in zip(surviving_items, previous_items, strict=False):
                    if current != previous:
                        break
                    prefix += 1
                for _ in range(len(surviving_items) - prefix):
                    await self.underlying_session.pop_item()
                previous_items = previous_items[prefix:]
            if previous_items:
                await self.underlying_session.add_items(list(previous_items))
        except Exception as restore_error:
            log_model_and_tool_action_warning(
                logger,
                "Failed to restore session history after compaction replacement failed.",
                restore_error,
            )
            return

        log_model_and_tool_action_warning(
            logger,
            "Restored previous session history after compaction replacement failed",
            replacement_error,
        )

    async def _defer_compaction(
        self,
        response_id: str,
        store: bool | None = None,
        *,
        expected_generation: int | None = None,
        read_items: _CompactionReader | None = None,
    ) -> None:
        async with self._mutation_lock:
            scope = self._compaction_scope
            if (
                (scope is not None and expected_generation != self._mutation_generation)
                or scope is not self._generation_scope
                or self._deferred_response_id is not None
                or _stop_requested()
            ):
                return
            decision = await self._ensure_compaction_candidates(read_items)
            if decision is None or _stop_requested():
                return
            session_items, _, _ = decision
            compaction_candidate_items = select_compaction_candidate_items(session_items)
            resolved_mode = self._resolve_compaction_mode_for_response(
                response_id=response_id,
                store=store,
                requested_mode=None,
            )
            should_compact = self.should_trigger_compaction(
                {
                    "response_id": response_id,
                    "compaction_mode": resolved_mode,
                    "compaction_candidate_items": compaction_candidate_items,
                    "session_items": session_items,
                }
            )
            if should_compact and scope is self._compaction_scope:
                self._deferred_response_id = response_id

    def _get_deferred_compaction_response_id(self) -> str | None:
        if self._generation_scope is not self._compaction_scope:
            return None
        return self._deferred_response_id

    def _clear_deferred_compaction(self) -> None:
        self._deferred_response_id = None

    async def add_items(self, items: list[TResponseInputItem]) -> None:
        async with self._mutation_lock:
            await self._add_items_locked(items)

    async def _add_items_with_generation(
        self,
        write_items: Callable[[], Awaitable[None]],
        *,
        expected_generation: int | None,
    ) -> int | None:
        """Append one Runner batch and retain ownership only when its read stayed current."""
        # The outer Session applies its transformations before our public add_items acquires
        # the mutation lock. Any intervening mutation revokes ownership, including a write
        # that completes while the outer Session is awaiting acknowledgement after our append.
        await write_items()
        if (
            expected_generation is not None
            and (self._compaction_scope is None or self._tail_id is not None)
            and self._mutation_generation == expected_generation + 1
            and self._generation_scope is self._compaction_scope
        ):
            return self._mutation_generation
        return None

    @property
    def _preserves_history_on_append(self) -> bool:
        # A subclass may override add_items to enforce a retention policy.
        return vars(type(self.underlying_session)).get("_preserves_history_on_append") is True

    def _window_after_append(
        self,
        window: list[TResponseInputItem] | _PendingCompactionWindow | None,
        items: list[TResponseInputItem],
    ) -> list[TResponseInputItem] | _PendingCompactionWindow | None:
        if not items:
            return window
        if self._preserves_history_on_append:
            if isinstance(window, list):
                return window + _normalize_compaction_session_items(items)
            return None
        if self._compaction_scope is not None or hasattr(
            self.underlying_session, "_read_compaction_items"
        ):
            return None
        if isinstance(window, _PendingCompactionWindow):
            # A short read may be stale. Keep every known position across another append.
            expected = window.expected
            use_default_limit = window.use_default_limit
        else:
            expected = self._item_digests(window or [])
            use_default_limit = window is None
        return _PendingCompactionWindow(expected + self._item_digests(items), use_default_limit)

    async def _add_items_locked(self, items: list[TResponseInputItem]) -> None:
        tail = _compaction_tail.get()
        if tail is not None:
            tail.row_id = self._tail_id
        window = self._compaction_window
        if items:
            # A store may retain references to nested caller-owned content.
            items = deepcopy(items)
            window = self._window_after_append(window, items)
            # An older response cannot cover this batch, even if the write commits before raising.
            self._retained_response = None
        try:
            await self.underlying_session.add_items(items)
        except (Exception, asyncio.CancelledError):
            # An uncertain write must start a fresh window at the store's default.
            self._compaction_window = None
            self._mutation_generation += 1
            raise
        self._tail_id = tail.row_id if tail is not None else None
        self._mutation_generation += 1
        self._compaction_window = window

    async def pop_item(self) -> TResponseInputItem | None:
        async with self._mutation_lock:
            try:
                popped = await self.underlying_session.pop_item()
            except (Exception, asyncio.CancelledError):
                # The deletion may have committed before acknowledgement failed.
                self._compaction_window = None
                self._retained_response = None
                self._deferred_response_id = None
                self._last_unstored_response_id = None
                self._mutation_generation += 1
                raise
            if popped:
                self._compaction_window = None
                self._retained_response = None
                self._deferred_response_id = None
                self._last_unstored_response_id = None
                self._mutation_generation += 1
            return popped

    async def clear_session(self) -> None:
        async with self._mutation_lock:
            try:
                await self.underlying_session.clear_session()
            except (Exception, asyncio.CancelledError):
                # The deletion may have committed before acknowledgement failed.
                self._compaction_window = None
                self._retained_response = None
                self._deferred_response_id = None
                self._last_unstored_response_id = None
                self._mutation_generation += 1
                raise
            self._compaction_window = []
            self._retained_response = None
            self._deferred_response_id = None
            self._last_unstored_response_id = None
            self._mutation_generation += 1

    def _item_digests(self, items: list[TResponseInputItem]) -> tuple[str | None, ...]:
        ignore_ids = self._ignore_ids_for_matching
        return tuple(digest_input_item(item, ignore_ids_for_matching=ignore_ids) for item in items)

    def _observe_compaction_tail(self, items: list[TResponseInputItem]) -> bool:
        """Remember recovered items and report whether the read matches the decision."""
        window = self._compaction_window
        if isinstance(window, _PendingCompactionWindow):
            if window.use_default_limit:
                # Only the default policy read can establish a cold window.
                return False
            current = self._item_digests(items[-len(window.expected) :])
            if not window.matches(current):
                return False
            if len(current) == window.observed_count:
                return True
            # A retry must include every recovered item within the original window.
            self._compaction_window = _PendingCompactionWindow(
                window.expected, use_default_limit=False, observed_count=len(current)
            )
            return False
        if not window:
            return True
        return self._item_digests(items[-len(window) :]) == self._item_digests(window)

    async def _ensure_compaction_candidates(
        self,
        read_items: _CompactionReader | None = None,
        *,
        limit: int | None = None,
        budget: int | None = None,
    ) -> _CompactionRead | None:
        """Return no decision until the store confirms the appended tail."""
        input_is_current = None
        if read_items is None:
            read_items = getattr(self.underlying_session, "_read_compaction_items", None)
        if read_items is not None:
            # Encrypted policy reads own their logical view, including expiry.
            self._compaction_window = None
            items, complete, input_is_current = await read_items(limit)
        elif limit is not None or self._compaction_scope is not None:
            items = await self.underlying_session.get_items(limit=limit)
            complete = limit is not None and len(items) < limit
            if not self._observe_compaction_tail(items) and complete:
                return None
        else:
            window = self._compaction_window
            # Only stores that guarantee retention may reuse input without a fresh read.
            bound = None
            if isinstance(window, list):
                if not window or self._preserves_history_on_append:
                    return window[:], False, None
                bound = len(window)
            elif window is not None and not window.use_default_limit:
                # Preserve the previous decision window plus acknowledged batches.
                bound = len(window.expected)
            if bound is not None and budget is not None:
                bound = min(bound, budget)
            items = await self.underlying_session.get_items(limit=bound)
            if isinstance(window, _PendingCompactionWindow):
                observed = self._item_digests(items)
                if not window.matches(observed):
                    return None
                if not window.use_default_limit and len(items) < len(window.expected):
                    if len(items) < getattr(self.underlying_session, "_saved_message_count", 0):
                        return None
                    # Treat a shorter suffix as provisional until the replacement read.
                    self._compaction_window = _PendingCompactionWindow(
                        window.expected, use_default_limit=False, observed_count=len(items)
                    )
                    history = _normalize_compaction_session_items(items)
                    return history, False, None
            elif not self._observe_compaction_tail(items):
                return None
            history = _normalize_compaction_session_items(items)
            self._compaction_window = history
            return history[:], False, None
        history = _normalize_compaction_session_items(items)
        return history, complete, input_is_current


def _strip_orphaned_assistant_ids(
    items: list[TResponseInputItem],
) -> list[TResponseInputItem]:
    """Remove ``id`` from assistant messages when their paired reasoning items are missing.

    Some models (e.g. gpt-5.4) return compacted output that retains assistant
    message IDs even after stripping the reasoning items those IDs reference.
    Sending these orphaned IDs back to ``responses.create`` causes a 400 error
    because the API expects the paired reasoning item for each assistant message
    ID.  This function detects and removes those orphaned IDs so the compacted
    history can be used safely.
    """
    if not items:
        return items

    has_reasoning = any(
        isinstance(item, dict) and item.get("type") == "reasoning" for item in items
    )
    if has_reasoning:
        return items

    cleaned: list[TResponseInputItem] = []
    for item in items:
        if isinstance(item, dict) and item.get("role") == "assistant" and "id" in item:
            item = {k: v for k, v in item.items() if k != "id"}  # type: ignore[assignment]
        cleaned.append(item)
    return cleaned


def _normalize_compaction_output_items(items: list[Any]) -> list[TResponseInputItem]:
    """Normalize compacted output into replay-safe Responses input items."""
    output_items: list[TResponseInputItem] = []
    for item in items:
        if isinstance(item, dict):
            output_item = item
        else:
            # Suppress Pydantic literal warnings: responses.compact can return
            # user-style input_text content inside ResponseOutputMessage.
            output_item = item.model_dump(exclude_unset=True, warnings=False)

        reject_reasoning_update(output_item)
        if (
            isinstance(output_item, dict)
            and output_item.get("type") == "message"
            and output_item.get("role") == "user"
        ):
            output_items.append(_normalize_compaction_user_message(output_item))
            continue

        output_items.append(cast(TResponseInputItem, output_item))
    return output_items


def _normalize_compaction_user_message(item: dict[str, Any]) -> TResponseInputItem:
    """Normalize compacted user message content before it is reused as input."""
    content = item.get("content")
    if not isinstance(content, list):
        return cast(TResponseInputItem, item)

    normalized_content: list[Any] = []
    for content_item in content:
        if not isinstance(content_item, dict):
            normalized_content.append(content_item)
            continue

        content_type = content_item.get("type")
        if content_type == "input_image":
            normalized_content.append(_normalize_compaction_input_image(content_item))
        elif content_type == "input_file":
            normalized_content.append(_normalize_compaction_input_file(content_item))
        else:
            normalized_content.append(content_item)

    normalized_item = dict(item)
    normalized_item["content"] = normalized_content
    return cast(TResponseInputItem, normalized_item)


def _normalize_compaction_input_image(content_item: dict[str, Any]) -> dict[str, Any]:
    """Return a valid replay shape for a compacted Responses image input."""
    normalized = {"type": "input_image"}

    image_url = content_item.get("image_url")
    file_id = content_item.get("file_id")
    if isinstance(image_url, str) and image_url:
        normalized["image_url"] = image_url
    elif isinstance(file_id, str) and file_id:
        normalized["file_id"] = file_id
    else:
        raise ValueError("Compaction input_image item missing image_url or file_id.")

    detail = content_item.get("detail")
    if isinstance(detail, str) and detail:
        normalized["detail"] = detail

    return normalized


def _normalize_compaction_input_file(content_item: dict[str, Any]) -> dict[str, Any]:
    """Return a valid replay shape for a compacted Responses file input."""
    normalized = {"type": "input_file"}

    file_data = content_item.get("file_data")
    file_url = content_item.get("file_url")
    file_id = content_item.get("file_id")
    if isinstance(file_data, str) and file_data:
        normalized["file_data"] = file_data
    elif isinstance(file_url, str) and file_url:
        normalized["file_url"] = file_url
    elif isinstance(file_id, str) and file_id:
        normalized["file_id"] = file_id
    else:
        raise ValueError("Compaction input_file item missing file_data, file_url, or file_id.")

    filename = content_item.get("filename")
    if isinstance(filename, str) and filename:
        normalized["filename"] = filename

    detail = content_item.get("detail")
    if isinstance(detail, str) and detail:
        normalized["detail"] = detail

    return normalized


def _has_incomplete_tool_groups(items: list[TResponseInputItem], *, automatic: bool) -> bool:
    # Automatic suffixes must be self-contained. Manual history can omit calls
    # through filtering and can include replayable external async calls.
    if (
        drop_orphan_function_calls(
            items,
            pruning_indexes=None
            if automatic
            else {index for index, item in enumerate(items) if item.get("type") == "function_call"},
            output_pruning_indexes=set(range(len(items))) if automatic else None,
            preserve_pending_async_calls=not automatic,
        )
        != items
    ):
        return True

    # Hosted MCP approvals pair by request ID, independently of tool call IDs.
    requests = {
        identity.request_id
        for item in items
        if (identity := get_hosted_mcp_approval_request_identity(item)) is not None
    }
    responses = {
        item.get("approval_request_id")
        for item in items
        if item.get("type") == "mcp_approval_response"
    }
    return requests != responses if automatic else not requests.issubset(responses)


def _matches_manual_window(
    approved: list[TResponseInputItem], history: list[TResponseInputItem]
) -> bool:
    # A retrieval limit can select a shorter tail. Do not widen it or send expired items.
    return not approved or approved == _normalize_compaction_session_items(
        history[-len(approved) :]
    )


def _normalize_compaction_session_items(
    items: list[TResponseInputItem],
) -> list[TResponseInputItem]:
    """Normalize compaction input so SDK-only metadata never reaches responses.compact."""
    return normalize_input_items_for_api(list(items))


_ResolvedCompactionMode = Literal["previous_response_id", "input"]


def _resolve_compaction_mode(
    requested_mode: OpenAIResponsesCompactionMode,
    *,
    response_id: str | None,
    store: bool | None,
) -> _ResolvedCompactionMode:
    if requested_mode != "auto":
        return requested_mode
    if store is False:
        return "input"
    if not response_id:
        return "input"
    return "previous_response_id"
