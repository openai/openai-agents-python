from __future__ import annotations

import weakref
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ._tool_invocation import tool_invocation_identity_and_scope

if TYPE_CHECKING:
    from openai.types.responses.response_function_tool_call import ResponseFunctionToolCall

    from .result import RunResult, RunResultStreaming

ToolCallSignature = tuple[str, str, str, str, str | None, str | None]
ScopedToolCallSignature = tuple[str | None, ToolCallSignature]
ScopedToolCallObject = tuple[str | None, int]


@dataclass
class _AgentToolResumeCheckpoint:
    state: Any
    approval_identities: frozenset[tuple[str, str, str, str]]

    @property
    def interruptions(self) -> list[Any]:
        interruptions = self.state.get_interruptions()
        return interruptions if isinstance(interruptions, list) else []

    def to_state(self) -> Any:
        return self.state


_AGENT_TOOL_STATE_SCOPE_ATTR = "_agent_tool_state_scope_id"


@dataclass
class _NestedRun:
    result: RunResult | RunResultStreaming | _AgentToolResumeCheckpoint
    signature: ScopedToolCallSignature
    call: weakref.ReferenceType[ResponseFunctionToolCall]


# Exact identity always wins. A reconstructed call can use a signature only when
# it identifies one live result in the requesting run's scope.
_agent_tool_run_results_by_obj: dict[ScopedToolCallObject, _NestedRun] = {}
_agent_tool_run_results_by_signature: dict[ScopedToolCallSignature, set[ScopedToolCallObject]] = {}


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


def _stored_run_key(
    tool_call: ResponseFunctionToolCall, scope_id: str | None
) -> ScopedToolCallObject | None:
    key = (scope_id, id(tool_call))
    if key in _agent_tool_run_results_by_obj:
        return key
    candidates = _agent_tool_run_results_by_signature.get(
        (scope_id, _tool_call_signature(tool_call))
    )
    return next(iter(candidates)) if candidates and len(candidates) == 1 else None


def _drop_agent_tool_run_result(key: ScopedToolCallObject) -> _NestedRun | None:
    # A weakref callback can run while module globals are being torn down.
    results, index = _agent_tool_run_results_by_obj, _agent_tool_run_results_by_signature
    if not isinstance(results, dict) or not isinstance(index, dict):
        return None
    entry = results.pop(key, None)
    if entry is not None:
        candidates = index.get(entry.signature)
        if candidates:
            candidates.discard(key)
            if not candidates:
                del index[entry.signature]
    return entry


def record_agent_tool_run_result(
    tool_call: ResponseFunctionToolCall,
    run_result: RunResult | RunResultStreaming | _AgentToolResumeCheckpoint,
    *,
    scope_id: str | None = None,
) -> None:
    """Store the nested agent run result by tool call identity."""
    key = (scope_id, id(tool_call))
    signature = (scope_id, _tool_call_signature(tool_call))
    # Each scoped entry owns its own callback. Releasing one scope cannot remove
    # the weak reference needed to clean up another scope for the same object.
    ref = weakref.ref(tool_call, lambda _: _drop_agent_tool_run_result(key))
    _agent_tool_run_results_by_obj[key] = _NestedRun(run_result, signature, ref)
    _agent_tool_run_results_by_signature.setdefault(signature, set()).add(key)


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
        _AgentToolResumeCheckpoint(state, approval_identities),
        scope_id=scope_id,
    )


def get_agent_tool_resume_state(run_result: Any) -> Any | None:
    """Return the live nested RunState stored in an in-flight resume checkpoint."""
    return run_result.state if isinstance(run_result, _AgentToolResumeCheckpoint) else None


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
    key = _stored_run_key(tool_call, scope_id)
    entry = _drop_agent_tool_run_result(key) if key is not None else None
    return entry.result if entry else None


def peek_agent_tool_run_result(
    tool_call: ResponseFunctionToolCall,
    *,
    scope_id: str | None = None,
) -> RunResult | RunResultStreaming | _AgentToolResumeCheckpoint | None:
    """Return the stored nested agent run result without removing it."""
    key = _stored_run_key(tool_call, scope_id)
    entry = _agent_tool_run_results_by_obj.get(key) if key is not None else None
    return entry.result if entry else None


def drop_agent_tool_run_result(
    tool_call: ResponseFunctionToolCall,
    *,
    scope_id: str | None = None,
) -> None:
    """Drop the stored nested agent run result, if present."""
    consume_agent_tool_run_result(tool_call, scope_id=scope_id)
