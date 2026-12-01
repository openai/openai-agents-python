from __future__ import annotations

import copy
import json
from asyncio import CancelledError as _CancelledError
from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING, Any, Literal, Protocol
from uuid import uuid4

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr as _PrivateAttr,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_core import PydanticCustomError

from .._redaction import current_redactor, require_clean
from ..exceptions import (
    UserError,
    _data_redacted_error_boundary,
    _mark_error_data_redacted,
)
from ..items import TResponseInputItem
from ..models._codex_state import _ThreadState
from .session import await_session_mutation

if TYPE_CHECKING:
    from ..agent import Agent
    from ..models._run_context import ModelToolHooks
    from ..run_config import ToolNotFoundBehavior
    from ..run_state import ContextDeserializer, ContextOverride, RunState


@dataclass(frozen=True)
class _ResumableSessionBinding:
    """A live checkpoint reference; serialized state alone cannot grant this authority."""

    session: ResumableSession
    revision: str

    def __deepcopy__(self, memo: dict[int, Any]) -> _ResumableSessionBinding:
        return self


class ResumableSessionStore(Protocol):
    """Application-owned, trusted storage for one complete checkpoint per session.

    Scope the store to the authenticated tenant. Both operations must address the
    same durable record. Configure storage timeouts in the application. The SDK
    does not authenticate serialized state or coordinate external side effects.
    """

    async def load(self, session_id: str) -> str | None:
        """Return the entire record, or ``None`` for a missing or expired ID."""
        ...

    async def save(self, session_id: str, value: str, *, expected: str | None) -> bool:
        """Atomically replace the record only if it equals ``expected``.

        ``expected=None`` creates a record only if the ID does not exist. Return
        whether the replacement committed. Never replace a missing record when
        ``expected`` is a string. Do not retry an uncertain write automatically.
        """
        ...


ResumableSessionErrorReason = Literal[
    "missing",
    "malformed",
    "incompatible",
    "unavailable",
    "conflict",
    "active",
    "paused",
    "invalid_state",
]


class ResumableSessionError(UserError):
    """An explicit checkpoint failure without stored prompts or tool payloads."""

    def __init__(self, reason: ResumableSessionErrorReason) -> None:
        self.reason: ResumableSessionErrorReason = reason
        messages: dict[ResumableSessionErrorReason, str] = {
            "missing": "The resumable session is missing or expired.",
            "malformed": "The resumable session checkpoint is malformed.",
            "incompatible": "The resumable session checkpoint version is unsupported.",
            "unavailable": "The resumable session store could not confirm the checkpoint.",
            "conflict": "The resumable session changed; reload it before continuing.",
            "active": (
                "The resumable session has an unfinished attempt with an unknown outcome. "
                "Reconcile external effects before retrying."
            ),
            "paused": "The resumable session requires its saved approval state, not a new prompt.",
            "invalid_state": (
                "The run state is not attached to this session's current approval checkpoint. "
                "Reload it through session.load_state(agent)."
            ),
        }
        super().__init__(messages[reason])
        _mark_error_data_redacted(self)


@lru_cache(maxsize=1)
def _history_adapter() -> TypeAdapter[list[TResponseInputItem]]:
    return TypeAdapter(list[TResponseInputItem])


class _Checkpoint(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    version: Literal[1, 2]
    revision: str = Field(min_length=1)
    status: Literal["ready", "paused", "active"]
    history: list[Any]
    run_state: str | None
    _thread_state: _ThreadState | None = _PrivateAttr(default=None)

    @field_validator("history")
    @classmethod
    def validate_history(cls, value: list[Any]) -> list[Any]:
        # Validate the supported union without its coercion or loss of provider metadata.
        _history_adapter().validate_python(value)
        json.dumps(value, allow_nan=False)
        return value

    @model_validator(mode="after")
    def validate_status(self) -> _Checkpoint:
        if (self.status == "ready" and self.run_state is not None) or (
            self.status == "paused" and not self.run_state
        ):
            raise ValueError("Checkpoint status and pending run state do not agree.")
        return self

    @field_validator("run_state")
    @classmethod
    def validate_run_state(cls, value: str | None) -> str | None:
        if value is not None:
            from ..run_state import SUPPORTED_SCHEMA_VERSIONS

            state = json.loads(value)
            if not isinstance(state, dict) or "$schemaVersion" not in state:
                raise ValueError("Checkpoint run state is malformed.")
            if state["$schemaVersion"] not in SUPPORTED_SCHEMA_VERSIONS:
                raise PydanticCustomError("checkpoint_version", "Unsupported RunState version.")
        return value


def _parse_checkpoint(value: str) -> _Checkpoint:
    reason: ResumableSessionErrorReason = "malformed"
    checkpoint = None
    try:
        parsed = _Checkpoint.model_validate_json(value)
        revision, snapshot = _ThreadState.unpack(parsed.revision)
        if snapshot is not None:
            parsed = parsed.model_copy(update={"revision": revision})
            parsed._thread_state = snapshot
        checkpoint = parsed
    except ValidationError as error:
        if any(
            (item["loc"] == ("version",) and item["type"] == "literal_error")
            or item["type"] == "checkpoint_version"
            for item in error.errors(include_input=False, include_context=False)
        ):
            reason = "incompatible"
    except Exception:
        pass
    if checkpoint is None:
        raise ResumableSessionError(reason)
    return checkpoint


def _enrichment(stored: str, expected: str) -> _ThreadState | None:
    """Recognize the one allowed change to the exact public checkpoint."""
    try:
        record = json.loads(stored)
        if json.dumps(record, allow_nan=False, separators=(",", ":")) != stored:
            return None
        record["revision"], snapshot = _ThreadState.unpack(record["revision"])
        if (
            snapshot is not None
            and json.dumps(record, allow_nan=False, separators=(",", ":")) == expected
            and snapshot.matches(record["history"])
        ):
            return snapshot
    except Exception:
        pass
    return None


class ResumableSession:
    """Save a conversation and its pending tool approvals under one ID.

    Start with ``await ResumableSession.create(store)``. On another worker, use
    ``await ResumableSession.resume(store, session_id)`` to load the session.
    For a new message, call ``Runner.run(agent, message, session=session)``.
    If ``session.is_paused``, load the state with ``await session.load_state(agent)``.
    Apply the user's decision and call ``Runner.run(agent, state)``. The state
    remembers which session to update. The same calls work with ``Runner.run_streamed``.
    Wait for the run to finish before acting on its final output or interruptions.
    Raw model stream events describe work in progress.

    The store receives conversation history, tool arguments and results, and the
    serialized RunState for a pending approval. Supply trusted tenant-scoped storage,
    rebuild the agent and its tools, and allow one writer per session. Keep secrets
    out of model inputs, tool outputs, and serializable context.

    If resume reports an active attempt, check whether its worker is still running.
    After worker loss, inspect the last checkpoint with ``store.load(session_id)``
    and reconcile any external effects before starting a new session.
    """

    def __init__(
        self,
        store: ResumableSessionStore,
        session_id: str,
        *,
        _checkpoint: _Checkpoint,
        _serialized: str,
    ) -> None:
        self.session_id = session_id
        self._store = store
        self._checkpoint = _checkpoint
        self._serialized = _serialized

    @property
    def is_paused(self) -> bool:
        """Whether this loaded checkpoint contains a pending approval run."""
        return self._checkpoint.status == "paused"

    @classmethod
    @_data_redacted_error_boundary
    async def create(cls, store: ResumableSessionStore) -> ResumableSession:
        """Create and confirm a new empty session with an SDK-generated ID."""
        checkpoint = _Checkpoint(
            version=1, revision=uuid4().hex, status="ready", history=[], run_state=None
        )
        session = cls(store, uuid4().hex, _checkpoint=checkpoint, _serialized="")
        await session._replace(checkpoint, expected=None)
        return session

    @classmethod
    @_data_redacted_error_boundary
    async def resume(cls, store: ResumableSessionStore, session_id: str) -> ResumableSession:
        """Load an existing checkpoint, rejecting missing, invalid, or active state."""
        value = await cls._load(store, session_id)
        if value is None:
            raise ResumableSessionError("missing")
        checkpoint = _parse_checkpoint(value)
        if checkpoint.status == "active":
            raise ResumableSessionError("active")
        return cls(store, session_id, _checkpoint=checkpoint, _serialized=value)

    @staticmethod
    async def _load(store: ResumableSessionStore, session_id: str) -> str | None:
        reason: ResumableSessionErrorReason | None = None
        value = None
        try:
            value = await store.load(session_id)
        except ResumableSessionError as error:
            reason = error.reason
        except Exception:
            reason = "unavailable"
        if reason is not None:
            raise ResumableSessionError(reason)
        return value

    @_data_redacted_error_boundary
    async def load_state(
        self,
        agent: Agent[Any],
        *,
        context_override: ContextOverride | None = None,
        context_deserializer: ContextDeserializer | None = None,
        strict_context: bool = False,
    ) -> RunState[Any, Any]:
        """Load the run waiting for approval, using this worker's agent and tools.

        Match the user's decision to a call in ``state.get_interruptions()``. Call
        ``state.approve(call)`` or ``state.reject(call)``, then ``Runner.run(agent, state)``.
        The runner saves the outcome in this session. If you also pass ``session=``,
        pass the session that loaded the state. On another worker, resume by session
        ID and call ``load_state`` again to restore the connection to the store.
        """
        from ..run_state import RunState

        checkpoint = self._checkpoint
        if checkpoint.status != "paused" or checkpoint.run_state is None:
            raise ResumableSessionError("invalid_state")
        failed = False
        state = None
        try:
            state = await RunState.from_string(
                agent,
                checkpoint.run_state,
                context_override=context_override,
                context_deserializer=context_deserializer,
                strict_context=strict_context,
            )
            if not state.get_interruptions():
                failed = True
        except Exception:
            failed = True
        if failed or state is None:
            raise ResumableSessionError("invalid_state")
        state._resumable_binding = _ResumableSessionBinding(self, checkpoint.revision)
        return state

    def _validate_run(self, input: Any) -> None:
        from ..run_internal.native_approvals import native_receipts_from_snapshot
        from ..run_state import RunState

        if self._checkpoint.status == "active":
            raise ResumableSessionError("active")
        if self._checkpoint.status == "ready":
            if isinstance(input, RunState):
                raise ResumableSessionError("invalid_state")
            return
        if not isinstance(input, RunState):
            raise ResumableSessionError("paused")
        binding = input._resumable_binding
        if (
            not isinstance(binding, _ResumableSessionBinding)
            or binding.session is not self
            or binding.revision != self._checkpoint.revision
        ):
            raise ResumableSessionError("invalid_state")
        invalid_native_state = False
        try:
            assert self._checkpoint.run_state is not None
            original = json.loads(self._checkpoint.run_state)
            original_receipts = native_receipts_from_snapshot(original)
            processed = input._last_processed_response
            if original_receipts is not None or (
                processed is not None and processed.native_approvals
            ):
                invalid_native_state = (
                    native_receipts_from_snapshot(input.to_json()) != original_receipts
                )
        except Exception:
            invalid_native_state = True
        if invalid_native_state:
            raise ResumableSessionError("invalid_state")

    def _get_history(self) -> list[TResponseInputItem]:
        return copy.deepcopy(self._checkpoint.history)

    async def _begin_run(
        self, input: Any, tool_hooks: ModelToolHooks, tool_not_found_behavior: ToolNotFoundBehavior
    ) -> None:
        self._validate_run(input)
        checkpoint, expected = self._checkpoint, self._serialized
        if current_redactor() is not None:
            require_clean(tool_hooks.context.context)
        if not self.is_paused:
            from ..models.codex import _validate_static_children

            _validate_static_children(tool_hooks)
        else:
            from ..run_internal.native_approvals import validate_native_restore_hooks
            from ..run_internal.tool_planning import (
                _check_approved_functions,
                _check_workspace_approvals,
            )
            from ..run_internal.tool_text import validate_pending_text_transforms

            processed = input._last_processed_response
            if processed is not None and processed.native_approvals:
                validate_native_restore_hooks(processed, tool_hooks)
            else:
                pending = input.get_interruptions()
                if processed is not None:
                    _check_workspace_approvals(pending, tool_hooks.agent, processed)
                if tool_not_found_behavior == "raise_error":
                    _check_approved_functions(pending, tool_hooks.agent, tool_hooks.context)
            await validate_pending_text_transforms(input, tool_hooks.settings, tool_hooks.context)
        active = checkpoint.model_copy(
            update={
                "version": 2 if current_redactor() is not None else checkpoint.version,
                "status": "active",
                "revision": uuid4().hex,
            }
        )
        await self._replace(active, expected=expected)

    async def _save_checkpoint(
        self,
        history: list[TResponseInputItem],
        state: RunState[Any, Any] | None,
        *,
        thread_state: _ThreadState | None = None,
    ) -> _ResumableSessionBinding:
        if self._checkpoint.status != "active":
            raise ResumableSessionError("conflict")
        checkpoint = None
        try:
            checkpoint = _Checkpoint(
                version=self._checkpoint.version,
                revision=uuid4().hex,
                status="paused" if state is not None else "ready",
                history=copy.deepcopy(history),
                run_state=state.to_string() if state is not None else None,
            )
            checkpoint._thread_state = thread_state
        except Exception:
            pass
        if checkpoint is None:
            raise ResumableSessionError("invalid_state")
        await self._replace(checkpoint, expected=self._serialized)
        return _ResumableSessionBinding(self, checkpoint.revision)

    async def _replace(self, checkpoint: _Checkpoint, *, expected: str | None) -> None:
        if checkpoint.version == 2 and current_redactor() is None:
            error = UserError("Continuing this resumable session requires RunConfig.redact_text.")
            _mark_error_data_redacted(error)
            raise error
        value = None
        try:
            record = checkpoint.model_dump()
            snapshot = checkpoint._thread_state
            if snapshot is not None and (
                current_redactor() is not None or not snapshot.matches(checkpoint.history)
            ):
                snapshot = None
            checkpoint._thread_state = snapshot if checkpoint.status == "active" else None
            value = json.dumps(record, allow_nan=False, separators=(",", ":"))
        except Exception:
            pass
        if value is None:
            raise ResumableSessionError("malformed")
        require_clean(value)
        for attempt in range(2):
            committed = None
            try:
                committed = await await_session_mutation(
                    self._store.save(self.session_id, value, expected=expected)
                )
            except Exception:
                pass
            if committed is True:
                break
            stored = await self._load(self._store, self.session_id)
            if stored == value:
                break
            if committed is None:
                raise ResumableSessionError("unavailable")
            if expected is not None and stored is None:
                raise ResumableSessionError("missing")
            # Only a rejected claim can switch to the enriched bytes of this exact row.
            if (
                committed is False
                and attempt == 0
                and checkpoint.status == "active"
                and stored is not None
                and expected is not None
                and (prior := _enrichment(stored, expected)) is not None
            ):
                checkpoint._thread_state = prior if current_redactor() is None else None
                expected = stored
                continue
            raise ResumableSessionError("conflict")
        self._checkpoint = checkpoint
        self._serialized = value

        if checkpoint.status == "active" or snapshot is None:
            return
        # The complete public row is durable. Enrichment can only replace these exact bytes.
        try:
            record["revision"] = snapshot.pack(checkpoint.revision)
            enriched = json.dumps(record, allow_nan=False, separators=(",", ":"))
            require_clean(enriched)
            attached = await await_session_mutation(self._attach(enriched, expected=value))
            if attached is True and self._serialized == value:
                checkpoint._thread_state = snapshot
                self._serialized = enriched
        except Exception:
            pass

    async def _attach(self, value: str, *, expected: str) -> bool:
        # Only store cancellation reaches this task. Caller cancellation stays with the waiter.
        try:
            return await self._store.save(self.session_id, value, expected=expected)
        except _CancelledError:
            return False
