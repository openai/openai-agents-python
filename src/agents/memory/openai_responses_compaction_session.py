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
from ..run_internal.items import (
    ReasoningItemIdPolicy,
    apply_reasoning_item_id_policy,
    digest_input_item,
    drop_orphan_function_calls,
    normalize_input_items_for_api,
)
from ..run_internal.run_cancellation import _stop_requested
from ..usage import _response_usage_to_usage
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
from .session_settings import resolve_session_limit

if TYPE_CHECKING:
    from ..run_context import RunContextWrapper
    from .session import Session

logger = logging.getLogger("openai-agents.openai.compaction")

DEFAULT_COMPACTION_THRESHOLD = 10
_ALL_SESSION_ITEMS_LIMIT = 2_147_483_647

OpenAIResponsesCompactionMode = Literal["previous_response_id", "input", "auto"]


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
class _AggregateWindow:
    """A limited selection and any predecessor that the next write must confirm."""

    width: int
    unconfirmed_digest: bytes | None = None
    ambiguous: bool = False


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

        self._compaction_window: list[TResponseInputItem] | _AggregateWindow | None = None
        self._response_id: str | None = None
        self._response_exchange: tuple[tuple[str, ...], ReasoningItemIdPolicy | None] | None = None
        self._deferred_response_id: str | None = None
        self._deferred_approval: tuple[_ResolvedCompactionMode, tuple[str | None, ...]] | None = (
            None
        )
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

        If Dapr cannot confirm an acknowledged append, compaction skips the request
        even with force=True. After a write with an unknown outcome, compaction waits
        for a new successful write.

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
        read_items: Callable[[int | None], Awaitable[tuple[list[TResponseInputItem], bool]]]
        | None = None,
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
        read_items: Callable[[int | None], Awaitable[tuple[list[TResponseInputItem], bool]]]
        | None = None,
        prepare_items: Callable[[list[TResponseInputItem]], list[TResponseInputItem]] | None = None,
        read_snapshot: Callable[[int], Awaitable[_CompactionSnapshot | None]] | None = None,
    ) -> None:
        scope = self._compaction_scope
        requires_snapshot = scope is not None
        if args and args.get("response_id"):
            self._response_id = args["response_id"]
            self._response_exchange = None
        elif requires_snapshot:
            # A retained response may belong to a different branch.
            self._response_id = None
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

        is_automatic = _is_automatic_compaction(wrapper)
        model_exchange: tuple[tuple[str, ...], ReasoningItemIdPolicy | None] = getattr(
            wrapper, "_session_compaction_model_exchange", ((), None)
        )
        model_items, reasoning_item_id_policy = model_exchange
        # A Runner read can be wider than the policy's window, or be stale itself.
        # Keep the exchange digests with its ID across a policy veto and manual retry.
        if is_automatic and model_items:
            self._response_exchange = model_exchange
        # Keep the saved response ID and store setting even if the run stops.
        if is_automatic and (not model_items or _stop_requested()):
            return
        snapshot: _CompactionSnapshot | None = None
        if read_snapshot is None:
            read_snapshot = getattr(self.underlying_session, "_get_compaction_snapshot", None)
        budget_digest = None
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
            await self._read_rollback_items()
            if self._compaction_read_current is False:
                return
            budget_digest = self._compaction_read_digest

        decision = await self._ensure_compaction_candidates(
            read_items,
            budget=None if is_automatic else self.max_rollback_items,
        )
        if decision is None:
            return
        compaction_candidate_items, session_items, _ = decision
        decision_digest = self._compaction_read_digest
        if budget_digest is not None and budget_digest != decision_digest:
            # A reopened replica can catch up between the budget check and
            # selection. Recheck the selected revision before any dispatch.
            matches = (await self._read_rollback_items())[1]
            if not matches or self._compaction_read_digest != decision_digest:
                return
        if (
            (requested_mode or self.compaction_mode) == "auto"
            and resolved_mode == "previous_response_id"
            and decision_digest is not None
            and self._response_exchange is not None
            and not self._matches_response(session_items, *self._response_exchange)
        ):
            # A filter can substitute one item for another without changing the count.
            # Use the retained input by default. Keep the ID for an explicit request.
            resolved_mode = "input"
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
        if is_automatic and _stop_requested():
            return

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

        suffix_start = 0
        if is_automatic:
            approved_session_items = session_items
            # Deferral allows later turns to extend the approved selection.
            # A different mode or an evicted prefix requires fresh approval.
            approval = self._deferred_approval if force and self._deferred_response_id else None
            approved_mode, approved_prefix = approval or (resolved_mode, ())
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
                if (
                    coverage is None
                    or self._compaction_read_digest != decision_digest
                    or _stop_requested()
                ):
                    return
                _, session_items, complete = coverage
            # Consume model occurrences in order, allowing additional model-only items
            # between stored items while rejecting reordered or missing occurrences.
            # Replay may omit an old reasoning ID, but new caller input and filters can
            # retain it. Select only the representation present in the actual exchange.
            remaining = reversed(model_items)
            matched_items: list[TResponseInputItem] = []
            for item in reversed(session_items):
                digest = digest_input_item(
                    item, ignore_ids_for_matching=self._ignore_ids_for_matching
                )
                normalized_item = apply_reasoning_item_id_policy([item], reasoning_item_id_policy)[
                    0
                ]
                normalized_digest = digest_input_item(
                    normalized_item, ignore_ids_for_matching=self._ignore_ids_for_matching
                )
                matched_digest = next(
                    (
                        candidate
                        for candidate in remaining
                        if candidate in (digest, normalized_digest)
                    ),
                    None,
                )
                if matched_digest is None:
                    break
                matched_items.append(item if matched_digest == digest else normalized_item)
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
            # Keep tool/program groups intact, including pending approval calls in
            # complete history. Wait for their outputs rather than compacting the
            # calls away or sending an incomplete group to the compaction API.
            if (
                drop_orphan_function_calls(
                    session_items, output_pruning_indexes=set(range(len(session_items)))
                )
                != session_items
            ):
                return
            # Hosted MCP approvals use request IDs rather than tool call IDs, so
            # the tool-group check above does not cover their request/response pair.
            mcp_request_ids = {
                identity.request_id
                for item in session_items
                if (identity := get_hosted_mcp_approval_request_identity(item)) is not None
            }
            mcp_response_ids = {
                item.get("approval_request_id")
                for item in session_items
                if item.get("type") == "mcp_approval_response"
            }
            if mcp_request_ids != mcp_response_ids:
                return
            compaction_candidate_items = select_compaction_candidate_items(session_items)
            # A bounded reload may include history omitted from the hook's initial
            # cached/default-limited view. Require approval of the actual snapshot.
            if (
                not should_compact
                or session_items != approved_session_items
                or resolved_mode != approved_mode
                or (
                    approved_prefix
                    and self._item_digests(session_items[: len(approved_prefix)]) != approved_prefix
                )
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
                verified, complete = await check_history(rollback_limit)
                if (
                    not complete
                    or self._compaction_read_current is False
                    or self._compaction_read_digest != decision_digest
                    or not _matches_manual_window(session_items, verified)
                ):
                    return
                # Keep decrypted items outside the approved window out of provider tracebacks.
                del verified

        if is_automatic and snapshot is None and self.max_rollback_items is not None:
            matches = (await self._read_rollback_items())[1]
            if not matches or self._compaction_read_digest != decision_digest or _stop_requested():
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
            compact_kwargs["input"] = normalize_input_items_for_api(session_items)

        compacted = await self.client.responses.compact(**compact_kwargs)

        compacted_usage = getattr(compacted, "usage", None)
        if wrapper is not None and compacted_usage is not None:
            wrapper.usage.add(_response_usage_to_usage(compacted_usage))

        output_items = _strip_orphaned_assistant_ids(
            _normalize_compaction_output_items(compacted.output or [])
        )

        if snapshot is not None:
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
            stored_output_items = (
                prepare_items(output_items) if prepare_items is not None else output_items
            )
            # Refresh after the API request so rollback cannot revive items that
            # expired while awaiting compaction. This read still honors the budget.
            previous_items, matches = await self._read_rollback_items()
            if not matches or self._compaction_read_digest != decision_digest:
                return
            replacement_window = (
                None if read_items is not None else self._window_after_append([], output_items)
            )

            def publish_replacement() -> None:
                # Dapr commits before its metadata update. A cancelled caller
                # must see the same replacement window as a successful caller.
                self._compaction_window = replacement_window
                self._deferred_response_id = None
                if wrapper is not None:
                    wrapper._session_compaction_completed = True  # type: ignore[attr-defined]

            try:
                if not await self._replace_underlying_session_items(
                    output_items=stored_output_items,
                    previous_items=previous_items,
                    publish=publish_replacement,
                    expected_digest=decision_digest,
                ):
                    # A rejection changed nothing. The next decision rereads the
                    # selected window, regardless of intervening public reads.
                    return
            except (Exception, asyncio.CancelledError):
                self._mutation_generation += 1
                raise
            self._mutation_generation += 1
            self._compaction_window = replacement_window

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

    async def _read_rollback_items(self) -> tuple[list[TResponseInputItem], bool]:
        """Return rollback history and whether it still matches the compaction decision."""
        limit = (
            _ALL_SESSION_ITEMS_LIMIT
            if self.max_rollback_items is None
            else self.max_rollback_items + 1
        )
        items = await self.underlying_session.get_items(limit=limit)
        if self.max_rollback_items is not None and len(items) > self.max_rollback_items:
            raise ValueError("Compaction history exceeds max_rollback_items; history was retained")
        # A stale aggregate can match the entire decision suffix and still omit rollback items.
        return items, self._compaction_read_current is not False

    @property
    def _default_read_limit(self) -> int | None:
        """Use the settings of the store that applies the limit to get_items."""
        backend = self.underlying_session
        if isinstance(backend, OpenAIResponsesCompactionSession):
            return backend._default_read_limit
        return resolve_session_limit(None, getattr(backend, "session_settings", None))

    @property
    def _compaction_read_digest(self) -> bytes | None:
        digest = getattr(self.underlying_session, "_compaction_read_digest", None)
        return digest if isinstance(digest, bytes) else None

    @property
    def _compaction_append(self) -> tuple[bytes, int, int | None] | None:
        evidence = getattr(self.underlying_session, "_compaction_append", None)
        return evidence if isinstance(evidence, tuple) else None

    @property
    def _compaction_write_token(self) -> object | None:
        return getattr(self.underlying_session, "_compaction_write_token", None)

    @property
    def _compaction_read_current(self) -> bool | None:
        """Whether the backing store could confirm its last write on this read."""
        current = getattr(self.underlying_session, "_compaction_read_current", None)
        return current if isinstance(current, bool) else None

    async def _atomic_replace_items(
        self,
        items: list[TResponseInputItem],
        *,
        expected_digest: bytes | None = None,
        on_commit: Callable[[], None] | None = None,
    ) -> bool:
        """Carry a conditional replacement through a nested compaction wrapper."""
        if (
            expected_digest is None
            or on_commit is None
            or type(self) is not OpenAIResponsesCompactionSession
        ):
            return False
        async with self._mutation_lock:
            replacement = self._window_after_append([], items)

            def publish() -> None:
                self._mutation_generation += 1
                self._compaction_window = replacement
                self._response_id = None
                self._response_exchange = None
                self._last_unstored_response_id = None
                self._deferred_response_id = None
                on_commit()

            try:
                return await self._replace_underlying_session_items(
                    output_items=items,
                    previous_items=[],
                    expected_digest=expected_digest,
                    publish=publish,
                )
            except (Exception, asyncio.CancelledError):
                if self._compaction_write_token is None:
                    self._mutation_generation += 1
                    self._response_id = None
                    self._deferred_response_id = None
                raise

    async def _replace_underlying_session_items(
        self,
        *,
        output_items: list[TResponseInputItem],
        previous_items: list[TResponseInputItem],
        expected_digest: bytes | None,
        publish: Callable[[], None],
    ) -> bool:
        # Resolve on the immediate backend's type: transparent __getattr__ forwarding
        # must not bypass a wrapper's storage transforms (for example encryption).
        atomic_replace = getattr(type(self.underlying_session), "_atomic_replace_items", None)
        if atomic_replace is not None:
            before = self._compaction_write_token

            async def replace_and_publish() -> bool:
                if expected_digest is not None:
                    return bool(
                        await atomic_replace(
                            self.underlying_session,
                            output_items,
                            expected_digest=expected_digest,
                            on_commit=publish,
                        )
                    )
                replaced = await atomic_replace(self.underlying_session, output_items)
                if replaced:
                    publish()
                return bool(replaced)

            try:
                # Publish the committed outcome to Runner before caller cancellation,
                # just as the atomic snapshot replacement path does.
                if await _await_mutation(replace_and_publish()):
                    return True
            except (Exception, asyncio.CancelledError):
                if expected_digest is None or self._compaction_write_token is None:
                    self._record_uncertain_mutation(before)
                raise

        if expected_digest is not None:
            # A rejected conditional replacement must never become an unconditional clear.
            return False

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
            return True
        except (Exception, asyncio.CancelledError) as error:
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
            current_items, _ = await self._read_rollback_items()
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
        read_items: Callable[[int | None], Awaitable[tuple[list[TResponseInputItem], bool]]]
        | None = None,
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
            compaction_candidate_items, session_items, _ = decision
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
                self._deferred_approval = resolved_mode, self._item_digests(session_items)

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

    def _window_after_append(
        self,
        window: list[TResponseInputItem] | _AggregateWindow | None,
        items: list[TResponseInputItem],
    ) -> list[TResponseInputItem] | _AggregateWindow | None:
        if not items:
            return window
        if self._compaction_scope is not None or hasattr(
            self.underlying_session, "_read_compaction_items"
        ):
            return None
        if isinstance(window, _AggregateWindow):
            return _AggregateWindow(
                window.width + len(items), window.unconfirmed_digest, window.ambiguous
            )
        if isinstance(window, list) and self._compaction_write_token is not None:
            # A replacement can be the first confirmed write on a reopened store.
            return _AggregateWindow(len(window) + len(items))
        if window is None:
            return None
        return window + _normalize_compaction_session_items(items)

    def _record_uncertain_mutation(self, before: object | None) -> None:
        # A lost acknowledgement blocks compaction. A subsequent guarded
        # append can prove the prior selection still applies, even after a timeout.
        window = self._compaction_window
        if isinstance(window, _AggregateWindow):
            if isinstance(before, bytes) and not window.ambiguous:
                self._compaction_window = _AggregateWindow(window.width, before)
        elif isinstance(window, list) and isinstance(before, bytes):
            # A clear or empty replacement also established a selection.
            self._compaction_window = _AggregateWindow(len(window), before)
        else:
            self._compaction_window = None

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
            self._response_id = None
        before = self._compaction_write_token

        def record_append() -> None:
            self._compaction_window = window
            evidence = self._compaction_append
            if not items or not isinstance(window, _AggregateWindow) or evidence is None:
                return
            digest, prior_size, growth = evidence
            configured = self._default_read_limit
            if configured is None or prior_size <= max(0, configured):
                # A peer can remove an item. Only the configured limit can show
                # that the entire predecessor fits, without pulling in hidden rows.
                self._compaction_window = _AggregateWindow(prior_size + len(items))
            elif window.unconfirmed_digest == digest:
                self._compaction_window = _AggregateWindow(window.width)
            elif growth is not None and not window.ambiguous and window.unconfirmed_digest is None:
                self._compaction_window = _AggregateWindow(window.width + growth)
            else:
                # A peer append and replica catch-up can look identical on reopen.
                # Neither widening the selection nor discarding its prefix is safe.
                self._compaction_window = _AggregateWindow(window.width, ambiguous=True)

        try:
            await self.underlying_session.add_items(items)
        except (Exception, asyncio.CancelledError):
            # Preserve the original selection on a definite rejection. A committed
            # append can also raise during metadata cleanup. Only trust known writes.
            after = self._compaction_write_token
            if after is None:
                self._record_uncertain_mutation(before)
            elif after is not before:
                record_append()
            self._mutation_generation += 1
            raise
        self._tail_id = tail.row_id if tail is not None else None
        self._mutation_generation += 1
        record_append()

    async def pop_item(self) -> TResponseInputItem | None:
        async with self._mutation_lock:
            before = self._compaction_write_token
            try:
                popped = await self.underlying_session.pop_item()
            except (Exception, asyncio.CancelledError):
                if self._compaction_write_token is None:
                    self._record_uncertain_mutation(before)
                elif self._compaction_write_token is not before:
                    self._compaction_window = None
                self._response_id = None
                self._deferred_response_id = None
                self._last_unstored_response_id = None
                self._mutation_generation += 1
                raise
            if popped:
                self._compaction_window = None
                self._response_id = None
                self._deferred_response_id = None
                self._last_unstored_response_id = None
                self._mutation_generation += 1
            return popped

    async def clear_session(self) -> None:
        async with self._mutation_lock:
            before = self._compaction_write_token
            try:
                await self.underlying_session.clear_session()
            except (Exception, asyncio.CancelledError):
                if self._compaction_write_token is None:
                    self._record_uncertain_mutation(before)
                elif self._compaction_write_token is not before:
                    self._compaction_window = []
                self._response_id = None
                self._deferred_response_id = None
                self._last_unstored_response_id = None
                self._mutation_generation += 1
                raise
            self._compaction_window = []
            self._response_id = None
            self._deferred_response_id = None
            self._last_unstored_response_id = None
            self._mutation_generation += 1

    def _item_digests(self, items: list[TResponseInputItem]) -> tuple[str | None, ...]:
        ignore_ids = self._ignore_ids_for_matching
        return tuple(digest_input_item(item, ignore_ids_for_matching=ignore_ids) for item in items)

    def _matches_response(
        self,
        items: list[TResponseInputItem],
        exchange: tuple[str, ...],
        policy: ReasoningItemIdPolicy | None,
    ) -> bool:
        """Check the exact exchange before reusing a Runner response in auto mode."""
        if len(items) != len(exchange):
            return False
        stored = self._item_digests(items)
        if stored == exchange:
            return True
        if policy != "omit":
            return False
        replayed = self._item_digests(apply_reasoning_item_id_policy(items, policy))
        return all(
            seen in (original, replay)
            for seen, original, replay in zip(exchange, stored, replayed, strict=True)
        )

    async def _ensure_compaction_candidates(
        self,
        read_items: Callable[[int | None], Awaitable[tuple[list[TResponseInputItem], bool]]]
        | None = None,
        *,
        limit: int | None = None,
        budget: int | None = None,
    ) -> tuple[list[TResponseInputItem], list[TResponseInputItem], bool] | None:
        """Return no decision until the store confirms the appended tail."""
        if read_items is None:
            read_items = getattr(self.underlying_session, "_read_compaction_items", None)
        if read_items is not None:
            # Encrypted policy reads own their logical view, including expiry.
            self._compaction_window = None
            items, complete = await read_items(limit)
            if self._compaction_read_current is False:
                return None
        elif limit is not None or self._compaction_scope is not None:
            items = await self.underlying_session.get_items(limit=limit)
            complete = limit is not None and len(items) < limit
            if self._compaction_read_current is False:
                return None
        else:
            window = self._compaction_window
            bound = None
            if isinstance(window, _AggregateWindow):
                if window.ambiguous and self._default_read_limit is not None:
                    return None
                bound = window.width
            elif isinstance(window, list):
                # Even an empty Dapr selection needs a fresh aggregate digest
                # after a clear or an empty replacement.
                if self._compaction_read_current is None:
                    return select_compaction_candidate_items(window), window[:], False
                bound = len(window)
            if self._compaction_read_current is not None and self._default_read_limit is None:
                # A confirmed aggregate with no retrieval limit owns the full selection.
                bound = None if budget is None else budget + 1
            elif bound is not None and budget is not None:
                bound = min(bound, budget + 1)
            items = await self.underlying_session.get_items(limit=bound)
            current = self._compaction_read_current
            if current is False:
                return None
            if budget is not None and len(items) > budget:
                raise ValueError(
                    "Compaction history exceeds max_rollback_items; history was retained"
                )
            history = _normalize_compaction_session_items(items)
            if current is True:
                # Dapr verifies the aggregate itself. Only retain the selection width.
                self._compaction_window = _AggregateWindow(len(history))
            elif self._compaction_read_digest is not None:
                # On reopen a replica cannot establish a size. Bind the configured
                # limit to this decision, independently of other public reads.
                configured = self._default_read_limit
                self._compaction_window = (
                    None
                    if configured is None
                    else _AggregateWindow(max(0, configured), self._compaction_read_digest)
                )
            else:
                self._compaction_window = history
            return select_compaction_candidate_items(history), history[:], False
        history = _normalize_compaction_session_items(items)
        return select_compaction_candidate_items(history), history, complete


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
