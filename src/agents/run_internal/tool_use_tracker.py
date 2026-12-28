"""
Tool-use tracking utilities. Hosts AgentToolUseTracker and helpers to serialize/deserialize
its state plus lightweight tool-call type utilities. Internal use only.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, get_args, get_origin

from .._run_state_agent_identity import (
    _build_agent_identity_keys_by_id,
    _build_agent_identity_map,
    _build_agent_map,
)
from .._tool_identity import (
    get_function_tool_approval_keys,
    get_function_tool_lookup_key_for_call,
    get_function_tool_trace_name,
    get_mapping_or_attr,
    get_tool_approval_item_call_id,
    get_tool_call_trace_name,
)
from ..agent import Agent
from ..items import (
    HandoffCallItem,
    ProviderItem,
    ToolApprovalItem,
    ToolCallItem,
    ToolCallItemTypes,
    ToolCallOutputItem,
    ToolSearchCallItem,
    ToolSearchOutputItem,
)
from ..tool_execution_record import ToolExecutionRecord, _RejectionReason, _Status
from .run_steps import ProcessedResponse, ToolRunFunction

if TYPE_CHECKING:
    from openai.types.responses import ResponseFunctionToolCall

    from ..models.interface import Model
    from ..run_context import RunContextWrapper
    from ..run_state import RunState, _NestedApprovalOwner

__all__ = [
    "AgentToolUseTracker",
    "serialize_tool_use_tracker",
    "hydrate_tool_use_tracker",
    "get_tool_call_types",
    "TOOL_CALL_TYPES",
]

_TOOL_USE_RESET_TRACKING_ITEM_TYPES = (
    HandoffCallItem,
    ToolCallItem,
    ToolCallOutputItem,
)

_PROCESSED_RESPONSE_TOOL_ITEM_TYPES = (
    HandoffCallItem,
    ToolCallItem,
    ToolCallOutputItem,
    ToolSearchCallItem,
    ToolSearchOutputItem,
)


def _observed_approval_decision(
    context: RunContextWrapper[Any], item: ToolApprovalItem
) -> bool | None:
    """Read a decision without binding an invocation or reevaluating a policy."""
    call_id = get_tool_approval_item_call_id(item)
    if call_id is None:
        return None
    record, request_id, exact = context._resolve_hosted_mcp_approval_record(
        item, allow_legacy_exact=True
    )
    if request_id is not None:
        if exact:
            return context._get_per_call_approval_status_for_record(record, request_id)
        return context._get_approval_status_for_record(record, request_id)
    keys = [context._resolve_approval_key(item)]
    is_function = get_mapping_or_attr(item.raw_item, "type") == "function_call"
    if is_function:
        # Match dispatch order. A hook can answer a deferred call using its
        # qualified name before the runner issues a canonical approval item.
        for key in get_function_tool_approval_keys(
            tool_name=context._resolve_tool_name(item),
            tool_namespace=context._resolve_tool_namespace(item),
            tool_lookup_key=item.tool_lookup_key,
            include_legacy_deferred_key=True,
        ):
            if key not in keys:
                keys.append(key)
    for key in keys:
        for entry in context._approval_records_for_key(key, item, call_id=call_id):
            # An exact answer takes precedence over a default on the same key.
            if (
                is_function
                and entry.default_decision is not None
                and context._get_per_call_approval_status_for_record(entry, call_id) is None
            ):
                invocation = context._tool_invocations.get(call_id)
                if invocation is None or entry.sticky_scope != invocation.approval_scope:
                    continue
            decision = context._get_approval_status_for_record(entry, call_id)
            if decision is not None:
                return decision
    return None


def _child_still_waiting(
    run_state: RunState | None,
    result: Any,
    owners: dict[int, tuple[RunState[Any, Any], list[_NestedApprovalOwner]]] | None = None,
) -> bool:
    # Cached interruptions can outlive their decisions. A child denial resolves
    # the wait but never counts as a denial of the enclosing agent tool.
    try:
        for item in getattr(result, "interruptions", ()):
            if run_state is None:
                return True
            owner = run_state._find_nested_approval_owner(
                item, read_only=True, _nested_candidates_cache=owners
            )
            if owner is None or owner.child_result is not result:
                return True
            context = owner.state._context
            if context is None or _observed_approval_decision(context, owner.item) is None:
                return True
    except Exception:
        # Preserve the last observation and the original error on ambiguous ownership.
        return True
    return False


class _ToolExecutions:
    """Run-local observations, independent of approval and tool choice state."""

    def __init__(self, previous: _ToolExecutions | None = None) -> None:
        self.records: dict[str, ToolExecutionRecord] = (
            previous.records.copy() if previous is not None else {}
        )

    def __reduce__(self) -> tuple[type[None], tuple[()]]:
        # Older SDKs can unpickle run state without importing the record types.
        return type(None), ()

    def __copy__(self) -> _ToolExecutions:
        return _ToolExecutions(self)

    def __deepcopy__(self, memo: dict[int, Any]) -> _ToolExecutions:
        # Records are immutable. Copies in this process retain their own snapshot.
        return _ToolExecutions(self)

    def record(
        self,
        call: ResponseFunctionToolCall,
        status: _Status,
        reason: _RejectionReason | None = None,
    ) -> None:
        self.record_outcome(
            getattr(call, "call_id", None), get_tool_call_trace_name(call), status, reason
        )

    def record_unstarted(
        self, context: RunContextWrapper[Any], agent: Agent[Any], call: ResponseFunctionToolCall
    ) -> None:
        # A hook or standing decision can deny a call before its task starts.
        item = ToolApprovalItem(
            agent=agent, raw_item=call, tool_lookup_key=get_function_tool_lookup_key_for_call(call)
        )
        if _observed_approval_decision(context, item) is False:
            self.record(call, "rejected", "approval")
        else:
            self.record(call, "cancelled")

    def record_outcome(
        self,
        call_id: str | None,
        name: str | None,
        status: _Status,
        reason: _RejectionReason | None = None,
    ) -> None:
        if name and isinstance(call_id, str) and call_id:
            self.records[call_id] = ToolExecutionRecord(call_id, name, status, reason)

    def snapshot(self) -> tuple[ToolExecutionRecord, ...]:
        return tuple(self.records.values())


class AgentToolUseTracker:
    """Track which tools an agent has used to support model_settings resets."""

    def __init__(self, *, executions: _ToolExecutions | None = None) -> None:
        # Name-keyed map is used for serialization/hydration only.
        self.agent_map: dict[str, set[str]] = {}
        # Instance-keyed list is used for runtime checks.
        self.agent_to_tools: list[tuple[Agent[Any], list[str]]] = []
        # Model instances are tracked by identity for run-scoped resource cleanup.
        self.models: list[Model] = []
        self.executions = executions if executions is not None else _ToolExecutions()

    def record_model(self, model: Model) -> None:
        if not any(existing is model for existing in self.models):
            self.models.append(model)

    def record_used_tools(self, agent: Agent[Any], tools: list[ToolRunFunction]) -> None:
        tool_names = [
            get_function_tool_trace_name(tool.function_tool) or tool.function_tool.name
            for tool in tools
        ]
        self.add_tool_use(agent, tool_names)

    def record_processed_response(
        self, agent: Agent[Any], processed_response: ProcessedResponse
    ) -> None:
        """Track resettable tool usage from a processed model response."""
        tool_name_iter = iter(processed_response.tools_used)
        tool_names: list[str] = []
        for item in processed_response.new_items:
            if isinstance(item, ProviderItem) and item.raw_item.get("type") == "clock_call_output":
                # The hosted clock has no entry in tools_used and needs no local dispatch.
                tool_names.append("clock")
                continue
            if not isinstance(item, _PROCESSED_RESPONSE_TOOL_ITEM_TYPES):
                continue
            tool_name = next(tool_name_iter, None)
            if tool_name is None:
                break
            if isinstance(item, _TOOL_USE_RESET_TRACKING_ITEM_TYPES):
                tool_names.append(tool_name)

        self.add_tool_use(agent, tool_names)

    def add_tool_use(self, agent: Agent[Any], tool_names: list[str]) -> None:
        """Maintain compatibility for callers that append tool usage directly."""
        if not tool_names:
            return

        agent_name = getattr(agent, "name", agent.__class__.__name__)
        names_set = self.agent_map.setdefault(agent_name, set())
        names_set.update(tool_names)

        existing = next((item for item in self.agent_to_tools if item[0] is agent), None)
        if existing:
            existing[1].extend(tool_names)
        else:
            self.agent_to_tools.append((agent, list(tool_names)))

    def has_used_tools(self, agent: Agent[Any]) -> bool:
        existing = next((item for item in self.agent_to_tools if item[0] is agent), None)
        return bool(existing and existing[1])

    def as_serializable(self) -> dict[str, list[str]]:
        if self.agent_map:
            return {name: sorted(tool_names) for name, tool_names in self.agent_map.items()}

        snapshot: dict[str, set[str]] = {}
        for agent, names in self.agent_to_tools:
            agent_name = getattr(agent, "name", agent.__class__.__name__)
            snapshot.setdefault(agent_name, set()).update(names)
        return {name: sorted(tool_names) for name, tool_names in snapshot.items()}

    @classmethod
    def from_serializable(cls, data: dict[str, list[str]]) -> AgentToolUseTracker:
        tracker = cls()
        tracker.agent_map = {name: set(tools) for name, tools in data.items()}
        return tracker


def serialize_tool_use_tracker(
    tool_use_tracker: AgentToolUseTracker,
    *,
    starting_agent: Agent[Any] | None = None,
) -> dict[str, list[str]]:
    """Convert the AgentToolUseTracker into a serializable snapshot."""
    agent_identity_keys_by_id = (
        _build_agent_identity_keys_by_id(starting_agent) if starting_agent is not None else None
    )
    snapshot: dict[str, list[str]] = {}
    for agent, tool_names in tool_use_tracker.agent_to_tools:
        agent_key = None
        if agent_identity_keys_by_id is not None:
            agent_key = agent_identity_keys_by_id.get(id(agent))
        if agent_key is None:
            agent_key = getattr(agent, "name", agent.__class__.__name__)
        snapshot.setdefault(agent_key, []).extend(tool_names)
    return snapshot


def hydrate_tool_use_tracker(
    tool_use_tracker: AgentToolUseTracker,
    run_state: Any,
    starting_agent: Agent[Any],
) -> None:
    """Seed a fresh AgentToolUseTracker using the snapshot stored on the RunState."""
    snapshot = run_state.get_tool_use_tracker_snapshot()
    if not snapshot:
        return

    agent_map = _build_agent_map(starting_agent)
    agent_identity_map = _build_agent_identity_map(starting_agent)
    for agent_name, tool_names in snapshot.items():
        agent = agent_identity_map.get(agent_name)
        if agent is None:
            agent = agent_map.get(agent_name)
        if agent is None:
            continue
        tool_use_tracker.add_tool_use(agent, list(tool_names))


def get_tool_call_types() -> tuple[type, ...]:
    """Return the concrete classes that represent tool call outputs."""
    normalized_types: list[type] = []
    for type_hint in get_args(ToolCallItemTypes):
        origin = get_origin(type_hint)
        candidate = origin or type_hint
        if isinstance(candidate, type):
            normalized_types.append(candidate)
    return tuple(normalized_types)


TOOL_CALL_TYPES: tuple[type, ...] = get_tool_call_types()
