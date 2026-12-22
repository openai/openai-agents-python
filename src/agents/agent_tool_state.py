from __future__ import annotations

import copy
import weakref
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, TypeGuard

from ._tool_identity import get_tool_approval_item_call_id
from ._tool_invocation import tool_invocation_identity_and_scope

if TYPE_CHECKING:
    from openai.types.responses.response_function_tool_call import ResponseFunctionToolCall

    from .items import ToolApprovalItem
    from .result import RunResult, RunResultStreaming
    from .run_context import RunContextWrapper
    from .run_state import RunState

ToolCallSignature = tuple[str, str, str, str, str | None, str | None]
ScopedToolCallSignature = tuple[str | None, ToolCallSignature]
ScopedToolCallObject = tuple[str | None, int]


@dataclass
class _AgentToolInvocation:
    """Keep a child's pending work on the call that issued it."""

    call: ResponseFunctionToolCall | None
    scope_id: str | None
    parked: RunResult | RunResultStreaming | None = None


@dataclass
class _AgentToolResumeCheckpoint:
    state: RunState
    approval_identities: frozenset[tuple[str, str, str, str]]
    has_mcp_approval: bool = False

    def __post_init__(self) -> None:
        if self.state._agent_tool_continuation is None:
            self.state._agent_tool_continuation = "active"

    @property
    def interruptions(self) -> list[Any]:
        if self.state._agent_tool_continuation == "spent":
            return []
        interruptions = self.state.get_interruptions()
        return interruptions if isinstance(interruptions, list) else []

    def to_state(self) -> RunState:
        return self.state


def _holds_unsettled_child(result: Any) -> TypeGuard[_AgentToolResumeCheckpoint]:
    return (
        isinstance(result, _AgentToolResumeCheckpoint)
        and has_pending_agent_tool_run(result)
        and result.state._unsettled_response() is not None
    )


def _interruptions_for_checkpoint(result: Any) -> list[Any] | None:
    """Return None if there's no child checkpoint, or its possibly empty questions."""
    items = getattr(result, "interruptions", None)
    if isinstance(items, list) and callable(getattr(result, "to_state", None)):
        if items or _holds_unsettled_child(result):
            return items
    return None


def _questions_to_offer(result: Any) -> list[ToolApprovalItem]:
    """Keep the issued records inspectable, even when the child no longer needs an answer."""
    issued: list[ToolApprovalItem] = getattr(result, "interruptions", None) or []
    if issued and _holds_unsettled_child(result):
        child = result.state
        return [
            item
            for item in issued
            if not child._approval_has_receipt(
                item, owner=child._find_nested_approval_owner(item, mode="inspect")
            )
        ]
    return issued


class _IssuedApproval:
    """Keep one decision owner for questions held by a parent's live retry plan."""

    def __init__(self, view: RunState) -> None:
        # Inspection must be read-only, including before the first decision or snapshot.
        self.view = view
        self._detached = False

    def checkpoint(self, result: RunResult | RunResultStreaming) -> RunState:
        if not self._detached:
            self.view = result.to_state()
            self._detached = True
        return self.view


def _approval_owner_state(result: Any, *, read_only: bool = False) -> RunState | None:
    if isinstance(result, _AgentToolResumeCheckpoint):
        return result.state
    issued = getattr(result, "_issued_approval", None)
    if isinstance(issued, _IssuedApproval):
        return issued.view if read_only else issued.checkpoint(result)
    return None


def _nested_decision_state(result: Any, *, detach: bool = True) -> RunState:
    """Use the cached child's actual decision when resuming or reading it."""
    state = _approval_owner_state(result, read_only=not detach)
    return result.to_state() if state is None else state


def child_ready_to_resume(
    parent: RunContextWrapper[Any],
    result: Any,
    *,
    planning: bool,
    offers: set[str] | None = None,
) -> bool:
    """Read decisions from the run that issued each question.

    The planner waits for all answers. Once dispatched, the child can process partial
    answers and return new interruptions. Either path can resume to deliver a rejection.
    """
    from .run_state import RunState

    state = _nested_decision_state(result, detach=not planning)
    pending = ready = False
    for question in _questions_to_offer(result):
        nested = (
            state._find_nested_approval_owner(question, mode="plan" if planning else "decide")
            if isinstance(state, RunState)
            else None
        )
        owner, item = (state, question) if nested is None else (nested.state, nested.item)
        context = owner._context if isinstance(owner, RunState) else None
        call_id = get_tool_approval_item_call_id(item)
        if not call_id or context is None:
            pending = True
            continue
        status = context.get_approval_status(
            item.tool_name or "", call_id, existing_pending=item, tool_namespace=item.tool_namespace
        )
        if status is None:
            status = context._legacy_decision(parent, item, apply=not planning)
        if status is False:
            return True
        if status is None:
            review = context._pending_tool_review(call_id)
            if question._matches_review(review) and (
                review is None or offers is None or review.request_id in offers
            ):
                pending = True
                continue
            # Let the supplier deliver a review the caller hasn't seen.
        ready = True
    return not pending or (ready and not planning)


def _checkpoint_for_parent(result: Any, *, detach: bool) -> RunState | None:
    """Carry retry work only for a child this parent still owns."""
    from .run_state import RunState

    state = _approval_owner_state(result)
    if state is None:
        state = result.to_state()
    elif detach:
        state = state._copy_for_result_checkpoint()
    if not isinstance(state, RunState):
        return None
    if state._unsettled_response() is not None and not _holds_unsettled_child(result):
        # Keep lost-result records inspectable without reviving an in-flight resume.
        state = copy.copy(state)
        state._terminal_unrecoverable = True
    return state


_AGENT_TOOL_STATE_SCOPE_ATTR = "_agent_tool_state_scope_id"

# Ephemeral maps linking tool call objects to nested agent results within the same run.
# Store by object identity, and index by a stable signature to avoid call ID collisions.
_agent_tool_run_results_by_obj: dict[
    ScopedToolCallObject, RunResult | RunResultStreaming | _AgentToolResumeCheckpoint
] = {}
_agent_tool_run_results_by_signature: dict[
    ScopedToolCallSignature,
    set[ScopedToolCallObject],
] = {}
_agent_tool_run_result_signature_by_obj: dict[
    ScopedToolCallObject,
    ScopedToolCallSignature,
] = {}
_agent_tool_call_refs_by_obj: dict[int, weakref.ReferenceType[ResponseFunctionToolCall]] = {}


def get_agent_tool_state_scope(context: Any) -> str | None:
    """Read the private agent-tool cache scope id from a context wrapper."""
    scope_id = getattr(context, _AGENT_TOOL_STATE_SCOPE_ATTR, None)
    return scope_id if isinstance(scope_id, str) else None


def set_agent_tool_state_scope(context: Any, scope_id: str | None) -> None:
    """Attach or clear the private agent-tool cache scope id on a context wrapper."""
    if context is None:
        return
    if scope_id is None:
        try:
            delattr(context, _AGENT_TOOL_STATE_SCOPE_ATTR)
        except Exception:
            return
        return
    try:
        setattr(context, _AGENT_TOOL_STATE_SCOPE_ATTR, scope_id)
    except Exception:
        return


def _tool_call_signature(
    tool_call: ResponseFunctionToolCall,
) -> ToolCallSignature:
    """Build a stable signature for fallback lookup across tool call instances."""
    return (
        tool_call.call_id,
        tool_call.name,
        tool_call.arguments,
        tool_call.type,
        tool_call.id,
        tool_call.status,
    )


def _scoped_tool_call_signature(
    tool_call: ResponseFunctionToolCall, *, scope_id: str | None
) -> ScopedToolCallSignature:
    """Build a scope-qualified signature so independently restored states do not collide."""
    return (scope_id, _tool_call_signature(tool_call))


def _index_agent_tool_run_result(
    tool_call: ResponseFunctionToolCall,
    scoped_object: ScopedToolCallObject,
    *,
    scope_id: str | None,
) -> None:
    """Track tool call objects by signature for fallback lookup."""
    signature = _scoped_tool_call_signature(tool_call, scope_id=scope_id)
    _agent_tool_run_result_signature_by_obj[scoped_object] = signature
    _agent_tool_run_results_by_signature.setdefault(signature, set()).add(scoped_object)


def _drop_agent_tool_run_result(scoped_object: ScopedToolCallObject | int) -> None:
    """Remove a tool call object from the fallback index."""
    signature_by_obj = _agent_tool_run_result_signature_by_obj
    if not isinstance(signature_by_obj, dict):
        return
    if isinstance(scoped_object, int):
        for candidate in [key for key in signature_by_obj if key[1] == scoped_object]:
            _drop_agent_tool_run_result(candidate)
        return
    signature = signature_by_obj.pop(scoped_object, None)
    if signature is None:
        return
    results_by_signature = _agent_tool_run_results_by_signature
    if not isinstance(results_by_signature, dict):
        return
    candidate_ids = results_by_signature.get(signature)
    if not candidate_ids:
        return
    candidate_ids.discard(scoped_object)
    if not candidate_ids:
        results_by_signature.pop(signature, None)
    if not any(key[1] == scoped_object[1] for key in _agent_tool_run_results_by_obj):
        _agent_tool_call_refs_by_obj.pop(scoped_object[1], None)


def _register_tool_call_ref(tool_call: ResponseFunctionToolCall, tool_call_obj_id: int) -> None:
    """Tie cached nested run results to the tool call lifetime to avoid leaks."""

    def _on_tool_call_gc(_ref: weakref.ReferenceType[ResponseFunctionToolCall]) -> None:
        run_results = _agent_tool_run_results_by_obj
        if isinstance(run_results, dict):
            scoped_objects = [key for key in run_results if key[1] == tool_call_obj_id]
            for scoped_object in scoped_objects:
                run_results.pop(scoped_object, None)
                _drop_agent_tool_run_result(scoped_object)

    _agent_tool_call_refs_by_obj[tool_call_obj_id] = weakref.ref(tool_call, _on_tool_call_gc)


def record_agent_tool_run_result(
    tool_call: ResponseFunctionToolCall,
    run_result: RunResult | RunResultStreaming | _AgentToolResumeCheckpoint,
    *,
    scope_id: str | None = None,
) -> None:
    """Store the nested agent run result by tool call identity."""
    tool_call_obj_id = id(tool_call)
    scoped_object = (scope_id, tool_call_obj_id)
    _agent_tool_run_results_by_obj[scoped_object] = run_result
    _index_agent_tool_run_result(tool_call, scoped_object, scope_id=scope_id)
    _register_tool_call_ref(tool_call, tool_call_obj_id)


def record_agent_tool_resume_state(
    tool_call: ResponseFunctionToolCall,
    state: Any,
    *,
    scope_id: str | None = None,
    approval_items: list[Any] | None = None,
) -> None:
    """Keep a live nested RunState checkpoint while an approved resume is in flight."""
    resolved_approval_items = approval_items
    if resolved_approval_items is None:
        get_interruptions = getattr(state, "get_interruptions", None)
        interruptions = get_interruptions() if callable(get_interruptions) else []
        resolved_approval_items = interruptions if isinstance(interruptions, list) else []
    approval_identities = frozenset(
        identity
        for item in resolved_approval_items
        if (
            identity := tool_invocation_identity_and_scope(
                item.raw_item,
                tool_lookup_key=getattr(item, "tool_lookup_key", None),
                tool_name=getattr(item, "tool_name", None),
            )
        )
        is not None
    )
    record_agent_tool_run_result(
        tool_call,
        _AgentToolResumeCheckpoint(
            state,
            approval_identities,
            has_mcp_approval=any(
                getattr(item, "_mcp_request_id", None) is not None
                for item in resolved_approval_items
            ),
        ),
        scope_id=scope_id,
    )


def get_agent_tool_resume_state(run_result: Any) -> Any | None:
    """Return the nested state, including a retired state's approval and handoff evidence."""
    return run_result.state if isinstance(run_result, _AgentToolResumeCheckpoint) else None


def has_pending_agent_tool_run(run_result: Any) -> bool:
    """Return whether a nested approval or in-flight resume still permits continuation."""
    if isinstance(run_result, _AgentToolResumeCheckpoint):
        return run_result.state._agent_tool_continuation == "active"
    return bool(getattr(run_result, "interruptions", None))


def agent_tool_resume_has_mcp_approval(run_result: Any) -> bool:
    """Keep the approval boundary after a nested agent has consumed its last interruption."""
    return isinstance(run_result, _AgentToolResumeCheckpoint) and run_result.has_mcp_approval


def agent_tool_resume_checkpoint_owns_approval(run_result: Any, approval_item: Any) -> bool:
    """Return whether an in-flight nested resume accepted the approval item."""
    if not isinstance(run_result, _AgentToolResumeCheckpoint):
        return False
    identity = tool_invocation_identity_and_scope(
        approval_item.raw_item,
        tool_lookup_key=getattr(approval_item, "tool_lookup_key", None),
        tool_name=getattr(approval_item, "tool_name", None),
    )
    return identity is not None and identity in run_result.approval_identities


def consume_agent_tool_run_result(
    tool_call: ResponseFunctionToolCall,
    *,
    scope_id: str | None = None,
) -> RunResult | RunResultStreaming | _AgentToolResumeCheckpoint | None:
    """Return and drop the stored nested agent run result for the given tool call."""
    scoped_object = (scope_id, id(tool_call))
    run_result = _agent_tool_run_results_by_obj.pop(scoped_object, None)
    if run_result is not None:
        _drop_agent_tool_run_result(scoped_object)
        return run_result

    signature = _scoped_tool_call_signature(tool_call, scope_id=scope_id)
    candidate_ids = _agent_tool_run_results_by_signature.get(signature)
    if not candidate_ids:
        return None
    if len(candidate_ids) != 1:
        return None

    candidate_id = next(iter(candidate_ids))
    run_result = _agent_tool_run_results_by_obj.pop(candidate_id, None)
    _drop_agent_tool_run_result(candidate_id)
    return run_result


def peek_agent_tool_run_result(
    tool_call: ResponseFunctionToolCall,
    *,
    scope_id: str | None = None,
) -> RunResult | RunResultStreaming | _AgentToolResumeCheckpoint | None:
    """Return the stored nested agent run result without removing it."""
    scoped_object = (scope_id, id(tool_call))
    run_result = _agent_tool_run_results_by_obj.get(scoped_object)
    if run_result is not None:
        return run_result

    signature = _scoped_tool_call_signature(tool_call, scope_id=scope_id)
    candidate_ids = _agent_tool_run_results_by_signature.get(signature)
    if not candidate_ids:
        return None
    if len(candidate_ids) != 1:
        return None

    candidate_id = next(iter(candidate_ids))
    return _agent_tool_run_results_by_obj.get(candidate_id)


def drop_agent_tool_run_result(
    tool_call: ResponseFunctionToolCall,
    *,
    scope_id: str | None = None,
) -> None:
    """Drop the stored nested agent run result, if present."""
    scoped_object = (scope_id, id(tool_call))
    run_result = _agent_tool_run_results_by_obj.pop(scoped_object, None)
    if run_result is not None:
        _drop_agent_tool_run_result(scoped_object)
        return

    signature = _scoped_tool_call_signature(tool_call, scope_id=scope_id)
    candidate_ids = _agent_tool_run_results_by_signature.get(signature)
    if not candidate_ids:
        return
    if len(candidate_ids) != 1:
        return

    candidate_id = next(iter(candidate_ids))
    _agent_tool_run_results_by_obj.pop(candidate_id, None)
    _drop_agent_tool_run_result(candidate_id)
