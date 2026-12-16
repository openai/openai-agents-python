from __future__ import annotations

import asyncio
import dataclasses as _dc
import inspect
import json
from collections.abc import Awaitable, Callable, Hashable, Iterable, Iterator, Mapping, Sequence
from functools import partial
from typing import Any, TypeVar, cast

from openai.types.responses import ResponseFunctionToolCall
from openai.types.responses.response_input_param import McpApprovalResponse
from openai.types.responses.response_output_item import (
    LocalShellCallOutput,
    McpApprovalRequest,
    McpCall,
)

from .._function_tool_arguments import FunctionToolApproval
from .._tool_identity import (
    FunctionToolLookupKey,
    get_function_tool_lookup_key_for_call,
    get_function_tool_lookup_key_for_tool,
    get_tool_call_namespace,
    has_mcp_approval_policy,
)
from .._tool_invocation import (
    tool_invocation_call_id,
    tool_invocation_identity,
    tool_output_identity,
)
from ..agent import Agent
from ..exceptions import ModelBehaviorError, UserError, _mark_tool_local_cancellation
from ..items import (
    HandoffCallItem,
    HandoffOutputItem,
    ItemHelpers,
    MCPApprovalRequestItem,
    MCPApprovalResponseItem,
    ModelResponse,
    ReasoningItem,
    RunItem,
    RunItemBase,
    ToolApprovalItem,
    ToolCallItem,
    ToolCallOutputItem,
    _same_stream_arguments,
    _stream_status,
)
from ..run_context import RunContextWrapper
from ..tool import FunctionTool, MCPToolApprovalRequest, get_function_tool_origin
from ..tool_guardrails import ToolInputGuardrailResult, ToolOutputGuardrailResult
from ..util._asyncio_tasks import gather_with_cancel
from . import tool_execution
from .agent_bindings import AgentBindings
from .guardrails import bind_run_checks, current_dispatch_check, tool_cancellation_event
from .items import _TOOL_CALL_TO_OUTPUT_TYPE
from .run_steps import (
    ProcessedResponse,
    ToolRunApplyPatchCall,
    ToolRunComputerAction,
    ToolRunCustom,
    ToolRunFunction,
    ToolRunLocalShellCall,
    ToolRunMCPApprovalRequest,
    ToolRunShellCall,
)
from .tool_execution import (
    collect_manual_mcp_approvals,
    execute_apply_patch_calls,
    execute_computer_actions,
    execute_custom_tool_calls,
    execute_function_tool_calls,
    execute_local_shell_calls,
    execute_shell_calls,
    get_mapping_or_attr,
    log_tool_action_error,
)

T = TypeVar("T")

__all__ = [
    "execute_mcp_approval_requests",
    "_build_tool_output_index",
    "_checked_provider_items",
    "_dedupe_tool_call_items",
    "_dedupe_processed_response_invocations",
    "_register_tool_call_items",
    "_validate_unresolved_function_calls",
    "ToolExecutionPlan",
    "_build_plan_for_fresh_turn",
    "_build_plan_for_resume_turn",
    "_collect_mcp_approval_plan",
    "_collect_tool_interruptions",
    "_build_tool_result_items",
    "_make_unique_item_appender",
    "_collect_runs_by_approval",
    "_apply_manual_mcp_approvals",
    "_append_mcp_callback_results",
    "_select_function_tool_runs_for_resume",
    "_execute_tool_plan",
]


def _hashable_identity_value(value: Any) -> Hashable | None:
    """Convert a tool call field into a stable, hashable representation."""
    if value is None:
        return None
    if isinstance(value, dict | list | tuple):
        try:
            return json.dumps(value, sort_keys=True, default=str)
        except Exception:
            return repr(value)
    if isinstance(value, Hashable):
        return value
    return str(value)


def _tool_call_identity(raw: Any) -> tuple[str | None, str | None, Hashable | None]:
    """Return a tuple that identifies a tool call when call_id/id may be missing."""
    call_id = getattr(raw, "call_id", None) or getattr(raw, "id", None)
    name = getattr(raw, "name", None)
    args = getattr(raw, "arguments", None)
    if args is None:
        args = getattr(raw, "input", None)
    if isinstance(raw, dict):
        call_id = raw.get("call_id") or raw.get("id") or call_id
        name = raw.get("name", name)
        args = raw.get("arguments", args)
        if args is None:
            args = raw.get("input")
    return call_id, name, _hashable_identity_value(args)


async def execute_mcp_approval_requests(
    *,
    agent: Agent[Any],
    approval_requests: list[ToolRunMCPApprovalRequest],
    context_wrapper: RunContextWrapper[Any],
) -> list[RunItem]:
    """Run hosted MCP approval callbacks and return approval response items."""

    approval_requests, _ = _preflight_mcp_approval_requests(approval_requests)
    before_dispatch = current_dispatch_check()

    @bind_run_checks
    async def run_single_approval(approval_request: ToolRunMCPApprovalRequest) -> RunItem:
        request_item = approval_request.request_item
        request_id = (
            request_item.id
            if hasattr(request_item, "id")
            else cast(dict[str, Any], request_item).get("id", "")
        )
        approval_item = ToolApprovalItem(
            agent=agent,
            raw_item=request_item,
            tool_name=get_mapping_or_attr(request_item, "name"),
        )
        approval_status = context_wrapper.get_approval_status(
            approval_item.tool_name or "",
            request_id,
            existing_pending=approval_item,
            current_invocation=approval_item,
        )
        reason = context_wrapper.get_rejection_message(
            approval_item.tool_name or "",
            request_id,
            existing_pending=approval_item,
        )
        if approval_status is None:
            invocation_status = context_wrapper._tool_invocation_status(request_item)
            if invocation_status is None:
                raise ModelBehaviorError(
                    "Hosted MCP approval requests require a canonical invocation identity."
                )
            if invocation_status[2]:
                raise ModelBehaviorError(
                    "A Hosted MCP approval callback already ran, but its response was not "
                    "committed. Start a new request instead of retrying the invocation."
                )
            if before_dispatch is not None:
                await before_dispatch()
            context_wrapper._mark_tool_invocation_executed(request_item)
            callback = approval_request.mcp_tool.on_approval_request
            assert callback is not None, "Callback is required for MCP approval requests"
            maybe_awaitable_result = callback(
                MCPToolApprovalRequest(context_wrapper, approval_request.request_item)
            )
            if inspect.isawaitable(maybe_awaitable_result):
                result = await maybe_awaitable_result
            else:
                result = maybe_awaitable_result
            approval_status = result["approve"]
            reason = result.get("reason", None)
            if approval_status:
                context_wrapper.approve_tool(approval_item)
            else:
                context_wrapper.reject_tool(
                    approval_item,
                    rejection_message=reason if isinstance(reason, str) else None,
                )
        raw_item: McpApprovalResponse = {
            "approval_request_id": request_id,
            "approve": approval_status,
            "type": "mcp_approval_response",
        }
        if not approval_status and reason:
            raw_item["reason"] = reason
        ItemHelpers.copy_tool_call_caller(request_item, raw_item)
        return MCPApprovalResponseItem(
            raw_item=raw_item,
            agent=agent,
        )

    tasks = [run_single_approval(approval_request) for approval_request in approval_requests]
    return list(await gather_with_cancel(*tasks))


def _preflight_mcp_approval_requests(
    approval_requests: Sequence[ToolRunMCPApprovalRequest],
    *,
    checked: bool = False,
) -> tuple[list[ToolRunMCPApprovalRequest], set[int]]:
    """Reject changed same-ID MCP siblings and coalesce exact duplicates."""
    seen_by_call: dict[tuple[str, str], tuple[str, ToolRunMCPApprovalRequest]] = {}
    deduped: list[ToolRunMCPApprovalRequest] = []
    skipped_raw_item_ids: set[int] = set()
    for approval_request in approval_requests:
        raw_item = approval_request.request_item
        identity = tool_invocation_identity(raw_item)
        if identity is None:
            deduped.append(approval_request)
            continue
        call_key, fingerprint = identity[:2], identity[2]
        previous = seen_by_call.get(call_key)
        if previous is None:
            seen_by_call[call_key] = fingerprint, approval_request
            deduped.append(approval_request)
            continue
        # The persisted fingerprint normalizes object members and rounds JSON numbers.
        previous_fingerprint, previous_request = previous
        if previous_fingerprint != fingerprint or (
            checked
            and not _same_stream_arguments(
                previous_request.request_item.arguments, raw_item.arguments, allow_repair=False
            )
        ):
            raise ModelBehaviorError(
                "Model reused an approval-gated tool call ID for a different invocation. "
                "Use a unique call ID for each approval-gated invocation."
            )
        skipped_raw_item_ids.add(id(raw_item))
    return deduped, skipped_raw_item_ids


def _build_tool_output_index(items: Sequence[RunItem]) -> set[tuple[str, str]]:
    """Index tool call output items by (type, call_id) for fast lookups."""
    index: set[tuple[str, str]] = set()
    for item in items:
        if not isinstance(item, ToolCallOutputItem):
            continue
        raw_item = item.raw_item
        if isinstance(raw_item, dict):
            raw_type = raw_item.get("type")
            call_id = raw_item.get("call_id") or raw_item.get("id")
        else:
            raw_type = getattr(raw_item, "type", None)
            call_id = getattr(raw_item, "call_id", None) or getattr(raw_item, "id", None)
        if isinstance(raw_type, str) and isinstance(call_id, str):
            index.add((raw_type, call_id))
    return index


def _dedupe_tool_call_items(
    *,
    existing_items: Sequence[RunItem],
    new_items: Sequence[RunItem],
    skipped_raw_item_ids: set[int],
) -> list[RunItem]:
    """Return new items while skipping tool call duplicates already seen by identity."""
    existing_call_keys: set[tuple[str | None, str | None, Hashable | None]] = set()
    for item in existing_items:
        if isinstance(item, ToolCallItem):
            existing_call_keys.add(_tool_call_identity(item.raw_item))
    deduped: list[RunItem] = []
    for item in new_items:
        if isinstance(item, ToolCallItem | HandoffCallItem | MCPApprovalRequestItem):
            if id(item.raw_item) in skipped_raw_item_ids:
                continue
            identity = _tool_call_identity(item.raw_item)
            if identity in existing_call_keys:
                continue
            existing_call_keys.add(identity)
        deduped.append(item)
    return deduped


def _register_tool_call_items(
    context_wrapper: RunContextWrapper[Any],
    items: Sequence[RunItem],
    *,
    validate_invocations: bool = True,
) -> None:
    """Validate approval-bound calls and record their committed outputs."""
    call_item_types = (ToolCallItem, HandoffCallItem, MCPApprovalRequestItem, ToolApprovalItem)
    for item in items:
        if isinstance(item, ToolApprovalItem):
            context_wrapper._restore_pending_approval_binding(item)
    for item in items:
        if not isinstance(item, call_item_types):
            continue
        if isinstance(item, ToolApprovalItem):
            continue
        if (
            not validate_invocations
            and context_wrapper._allow_legacy_approval_binding_reconstruction
            and isinstance(item, ToolCallItem | MCPApprovalRequestItem)
        ):
            raw_type = get_mapping_or_attr(item.raw_item, "type")
            tool_name = get_mapping_or_attr(item.raw_item, "name")
            if not isinstance(tool_name, str):
                tool_name = {
                    "apply_patch_call": "apply_patch",
                    "computer_call": "computer",
                    "local_shell_call": "local_shell",
                    "shell_call": "shell",
                }.get(raw_type)
            if isinstance(tool_name, str):
                context_wrapper._restore_pending_approval_binding(
                    ToolApprovalItem(
                        agent=item.agent,
                        raw_item=cast(Any, item.raw_item),
                        tool_name=tool_name,
                        tool_namespace=get_tool_call_namespace(item.raw_item),
                        tool_lookup_key=(
                            get_function_tool_lookup_key_for_call(item.raw_item)
                            if raw_type == "function_call"
                            else None
                        ),
                    )
                )
        if not validate_invocations:
            continue
        if (
            isinstance(item, ToolCallItem)
            and get_mapping_or_attr(item.raw_item, "type") == "function_call"
        ):
            # Resolved function calls are validated from the plan, where canonical routing identity
            # is available. Raw calls can omit deferred-loading routing metadata.
            continue
        context_wrapper._tool_invocation_status(
            item.raw_item,
            tool_name=(item.tool_name if isinstance(item, ToolCallItem) else None),
            invocation_role=("handoff" if isinstance(item, HandoffCallItem) else None),
        )
    for item in items:
        if isinstance(item, call_item_types):
            continue
        if isinstance(item, ToolCallOutputItem | HandoffOutputItem | MCPApprovalResponseItem):
            context_wrapper._mark_tool_call_completed(item.raw_item)


def _validate_unresolved_function_calls(
    context_wrapper: RunContextWrapper[Any],
    runs: Sequence[Any],
) -> None:
    """Validate unresolved function calls before any sibling tool starts."""
    for run in runs:
        context_wrapper._tool_invocation_status(get_mapping_or_attr(run, "tool_call"))


# The runner doesn't replay these hosted calls. Their wire IDs still belong to the call.
_UNREPLAYED_CALLS = ("clock_call", "video_metadata_call", "video_read_call")
_WIRE_OUTPUT_TYPES = {
    **_TOOL_CALL_TO_OUTPUT_TYPE,
    **{kind: f"{kind}_output" for kind in _UNREPLAYED_CALLS},
    "mcp_approval_request": "mcp_approval_response",
}


def _wire_tool_ids(items: Iterable[Any]) -> Iterator[tuple[str, str]]:
    """Reserve every named call. Only program outputs can repeat as a program resumes."""
    for item in items:
        kind = get_mapping_or_attr(item, "type")
        if kind in ("mcp_approval_request", "mcp_approval_response"):
            # The decision belongs to the request, not to the response's own item ID.
            identity = (
                tool_invocation_call_id(item)
                if kind == "mcp_approval_request"
                else tool_output_identity(item)
            )
            if identity is None or not identity[1] or not identity[1].strip():
                raise ModelBehaviorError("An MCP approval requires a non-empty request ID.")
            yield identity[1], kind
            continue
        if kind == "program_output" or (
            kind not in _WIRE_OUTPUT_TYPES and kind not in _WIRE_OUTPUT_TYPES.values()
        ):
            continue
        call_id = get_mapping_or_attr(item, "call_id")
        if isinstance(call_id, str) and call_id:
            yield call_id, kind
        if isinstance(item, LocalShellCallOutput) and item.id != call_id:
            yield item.id, kind


def _check_mcp_call_references(response: ModelResponse, existing_items: Sequence[RunItem]) -> None:
    """Check the provider's report against the approval it names, not the call's own ID."""
    linked = [
        (item.approval_request_id, item)
        for item in response.output
        if isinstance(item, McpCall) and item.approval_request_id is not None
    ]
    incoming = {item.id: item for item in response.output if isinstance(item, McpApprovalRequest)}
    if not linked and not incoming:
        return

    requests: dict[str, McpApprovalRequest] = {}
    approved: set[str] = set()
    reported: set[str] = set()
    for item in existing_items:
        if isinstance(item, MCPApprovalRequestItem):
            requests[item.raw_item.id] = item.raw_item
        elif isinstance(item, MCPApprovalResponseItem) and item.raw_item["approve"]:
            approved.add(item.raw_item["approval_request_id"])
        elif isinstance(item, ToolCallItem) and isinstance(item.raw_item, McpCall):
            if item.raw_item.approval_request_id is not None:
                reported.add(item.raw_item.approval_request_id)
    if reported.intersection(incoming):
        raise ModelBehaviorError("The provider already reported a call for this approval ID.")
    requests.update(incoming)
    for request_id, call in linked:
        request = requests.get(request_id)
        if request is None:
            # A provider can reference an approval outside this run.
            continue
        if (
            request_id in reported
            or call.server_label != request.server_label
            or call.name != request.name
            or not _same_stream_arguments(request.arguments, call.arguments, allow_repair=False)
            or (request_id not in approved and _stream_status(call) != "failed")
        ):
            raise ModelBehaviorError("The hosted MCP call conflicts with its approval.")
        reported.add(request_id)


def _checked_provider_items(
    response: ModelResponse, existing_items: Sequence[RunItem], prior_items: Mapping[str, str]
) -> dict[str, str]:
    """A named call owns its ID even while waiting for a hosted result."""
    _check_mcp_call_references(response, existing_items)
    calls: dict[str, str] = {}
    results: dict[str, str] = {}
    for call_id, kind in _wire_tool_ids(response.output):
        if kind == "mcp_approval_request" and calls.get(call_id) == kind:
            # Approval preflight coalesces exact siblings and rejects changed requests.
            continue
        target = results if kind in _WIRE_OUTPUT_TYPES.values() else calls
        prior = prior_items.get(call_id)
        if call_id in target or (prior is not None and _WIRE_OUTPUT_TYPES.get(prior) != kind):
            raise ModelBehaviorError("A tool call ID can have only one call and one result.")
        target[call_id] = kind

    if calls or results:
        for call_id, kind in _wire_tool_ids(item.raw_item for item in existing_items):
            if call_id in results and kind in _WIRE_OUTPUT_TYPES.values():
                raise ModelBehaviorError("The provider returned a second tool result.")
            if call_id in calls:
                raise ModelBehaviorError("Use a new tool call ID in each model response.")
            if call_id in results:
                calls[call_id] = kind

    for call_id, kind in calls.items():
        if call_id in results and results[call_id] != _WIRE_OUTPUT_TYPES.get(kind):
            raise ModelBehaviorError("The result does not match the type of the tool call.")
    # Allow one matching result after a call omitted from history, never a second call.
    pending = {key: kind for key, kind in calls.items() if kind in _UNREPLAYED_CALLS}
    return pending | results


def _dedupe_processed_response_invocations(
    processed_response: ProcessedResponse,
    *,
    context_wrapper: RunContextWrapper[Any],
    existing_items: Sequence[RunItem],
    deferred_binding_validation_raw_item_ids: set[int] | None = None,
    filter_completed: bool = True,
    provider_items: Mapping[str, str] | None = None,
) -> set[int]:
    """Validate and coalesce one response's tool invocations before user callbacks run."""
    deferred_binding_validation_raw_item_ids = deferred_binding_validation_raw_item_ids or set()
    completed_output_keys = {
        output_identity
        for item in existing_items
        if (output_identity := tool_output_identity(getattr(item, "raw_item", None))) is not None
    }
    # Fingerprinting every completed call in the history on every turn is quadratic in run
    # length, so only call IDs that are reused in history or by this response are fingerprinted.
    historical_entries: dict[str, list[tuple[str, str, str] | RunItem]] = {}
    for item in existing_items:
        call_identity = tool_invocation_call_id(getattr(item, "raw_item", None))
        if (
            call_identity is None
            or call_identity[1] is None
            or call_identity not in completed_output_keys
        ):
            continue
        entry: tuple[str, str, str] | RunItem = item
        if (
            context_wrapper._allow_legacy_approval_binding_reconstruction
            and isinstance(item, ToolCallItem)
            and item.tool_name is None
        ):
            legacy_record = context_wrapper._tool_invocations.get(call_identity[1])
            if (
                legacy_record is not None
                and legacy_record.completed
                and legacy_record.invocation_type == call_identity[0]
            ):
                entry = (
                    legacy_record.invocation_type,
                    call_identity[1],
                    legacy_record.fingerprint,
                )
        historical_entries.setdefault(call_identity[1], []).append(entry)

    def historical_entry_identity(
        entry: tuple[str, str, str] | RunItem,
    ) -> tuple[str, str, str] | None:
        if isinstance(entry, tuple):
            return entry
        return tool_invocation_identity(
            entry.raw_item,
            tool_lookup_key=(
                entry.tool_lookup_key if isinstance(entry, ToolApprovalItem) else None
            ),
            tool_name=(
                entry.tool_name if isinstance(entry, ToolCallItem | ToolApprovalItem) else None
            ),
            invocation_role=("handoff" if isinstance(entry, HandoffCallItem) else None),
        )

    completed_historical_invocations: dict[str, tuple[str, str, str] | None] = {}
    for call_id, entries in historical_entries.items():
        if len(entries) < 2:
            continue
        resolved_identity: tuple[str, str, str] | None = None
        for entry in entries:
            identity = historical_entry_identity(entry)
            if identity is None:
                continue
            if resolved_identity is not None and resolved_identity != identity:
                raise ModelBehaviorError(
                    "Run history reused a tool call ID for different completed invocations. "
                    "Use a unique call ID for each tool invocation."
                )
            resolved_identity = identity
        completed_historical_invocations[call_id] = resolved_identity

    def get_historical_identity(call_id: str) -> tuple[str, str, str] | None:
        if call_id not in completed_historical_invocations:
            entries = historical_entries.get(call_id)
            completed_historical_invocations[call_id] = (
                historical_entry_identity(entries[0]) if entries else None
            )
        return completed_historical_invocations[call_id]

    current_response_invocations: dict[str, tuple[str, str, str]] = {}
    (
        processed_response.mcp_approval_requests,
        skipped_raw_item_ids,
    ) = _preflight_mcp_approval_requests(
        processed_response.mcp_approval_requests, checked=provider_items is not None
    )
    uncanonical_response_call_ids: set[str] = set()

    def should_keep(
        raw_item: Any,
        tool_lookup_key: FunctionToolLookupKey | None = None,
        tool_name: str | None = None,
        invocation_role: str | None = None,
        mcp_policy: bool = False,
    ) -> bool:
        call_identity = tool_invocation_call_id(raw_item)
        if call_identity is not None and call_identity[1] is None:
            raise ModelBehaviorError(
                "Tool invocations require a non-empty string call ID before execution."
            )
        if provider_items is not None and call_identity is not None:
            if call_identity[1] in historical_entries:
                raise ModelBehaviorError("Use a new tool call ID in each model response.")
            # Use the wire ID because editor aliases change type during tool routing.
            if call_identity[1] in provider_items:
                raise ModelBehaviorError("The provider already returned a result for a local tool.")
        identity = tool_invocation_identity(
            raw_item,
            tool_lookup_key=tool_lookup_key,
            tool_name=tool_name,
            invocation_role=invocation_role,
        )
        if identity is None:
            context_wrapper._tool_invocation_status(
                raw_item,
                tool_lookup_key=tool_lookup_key,
                tool_name=tool_name,
                invocation_role=invocation_role,
            )
            if call_identity is not None and call_identity[1] is not None:
                call_id = call_identity[1]
                if (
                    call_id in current_response_invocations
                    or call_id in uncanonical_response_call_ids
                ):
                    raise ModelBehaviorError(
                        "Model reused a tool call ID for a different invocation in one response. "
                        "Use a unique call ID for each tool invocation."
                    )
                uncanonical_response_call_ids.add(call_id)
            return True

        if identity[1] in uncanonical_response_call_ids:
            raise ModelBehaviorError(
                "Model reused a tool call ID for a different invocation in one response. "
                "Use a unique call ID for each tool invocation."
            )

        historical_identity = get_historical_identity(identity[1])
        if historical_identity is not None:
            if historical_identity != identity:
                raise ModelBehaviorError(
                    "Model reused a completed tool call ID for a different invocation. "
                    "Use a unique call ID for each tool invocation."
                )
            if filter_completed:
                skipped_raw_item_ids.add(id(raw_item))
                return False
        previous_identity = current_response_invocations.get(identity[1])
        if previous_identity is not None:
            if previous_identity != identity:
                raise ModelBehaviorError(
                    "Model reused a tool call ID for a different invocation in one response. "
                    "Use a unique call ID for each tool invocation."
                )
            skipped_raw_item_ids.add(id(raw_item))
            return False
        current_response_invocations[identity[1]] = identity

        if id(raw_item) not in deferred_binding_validation_raw_item_ids:
            try:
                binding_status = context_wrapper._tool_invocation_status(
                    raw_item,
                    tool_lookup_key=tool_lookup_key,
                    tool_name=tool_name,
                    invocation_role=invocation_role,
                    # Even a missing tool can produce an output that completes a call ID.
                    # Check every fresh function call before checkpointing the response.
                    fresh_function_mcp_policy=(
                        mcp_policy if filter_completed and identity[0] == "function_call" else None
                    ),
                )
            except ModelBehaviorError:
                # A completed exact sibling with the same provider ID can predate approval
                # binding, so preserve that released cross-kind resume behavior. Changed content
                # has no exact historical identity and still fails closed.
                if historical_identity == identity:
                    return True
                raise
            if filter_completed and binding_status is not None and binding_status[1]:
                skipped_raw_item_ids.add(id(raw_item))
                return False
            if binding_status is not None and binding_status[2] and not binding_status[1]:
                raise ModelBehaviorError(
                    "A tool call already executed, but its output was not committed. "
                    "Start a new run instead of retrying the invocation."
                )
        return True

    processed_response.functions = [
        run
        for run in processed_response.functions
        if should_keep(
            run.tool_call,
            get_function_tool_lookup_key_for_tool(run.function_tool),
            mcp_policy=has_mcp_approval_policy(run.function_tool._mcp_tool_binding),
        )
    ]
    processed_response.handoffs = [
        run
        for run in processed_response.handoffs
        if should_keep(run.tool_call, invocation_role="handoff")
    ]
    processed_response.function_tools_not_found = [
        run for run in processed_response.function_tools_not_found if should_keep(run.tool_call)
    ]
    processed_response.computer_actions = [
        run
        for run in processed_response.computer_actions
        if should_keep(run.tool_call, tool_name=run.computer_tool.name)
    ]
    processed_response.custom_tool_calls = [
        run
        for run in processed_response.custom_tool_calls
        if should_keep(run.tool_call, tool_name=run.custom_tool.name)
    ]
    processed_response.local_shell_calls = [
        run
        for run in processed_response.local_shell_calls
        if should_keep(run.tool_call, tool_name=run.local_shell_tool.name)
    ]
    processed_response.shell_calls = [
        run
        for run in processed_response.shell_calls
        if should_keep(run.tool_call, tool_name=run._binding.name)
    ]
    processed_response.apply_patch_calls = [
        run
        for run in processed_response.apply_patch_calls
        if should_keep(run.tool_call, tool_name=run._binding.name)
    ]
    processed_response.mcp_approval_requests = [
        run for run in processed_response.mcp_approval_requests if should_keep(run.request_item)
    ]
    dropped_item_indexes = {
        index
        for index, item in enumerate(processed_response.new_items)
        if isinstance(item, ToolCallItem | HandoffCallItem | MCPApprovalRequestItem)
        and id(item.raw_item) in skipped_raw_item_ids
    }
    dropped_reasoning_indexes: set[int] = set()
    for index in range(len(processed_response.new_items) - 1, -1, -1):
        if not isinstance(processed_response.new_items[index], ReasoningItem):
            continue
        for next_index in range(index + 1, len(processed_response.new_items)):
            if isinstance(processed_response.new_items[next_index], ReasoningItem):
                continue
            if next_index in dropped_item_indexes:
                dropped_reasoning_indexes.add(index)
            break
    excluded_item_indexes = dropped_item_indexes | dropped_reasoning_indexes
    processed_response.new_items = [
        item
        for index, item in enumerate(processed_response.new_items)
        if index not in excluded_item_indexes
    ]
    return skipped_raw_item_ids


@_dc.dataclass
class ToolExecutionPlan:
    """Represents tool execution work to perform in a single turn."""

    function_runs: list[ToolRunFunction] = _dc.field(default_factory=list)
    computer_actions: list[ToolRunComputerAction] = _dc.field(default_factory=list)
    custom_tool_calls: list[ToolRunCustom] = _dc.field(default_factory=list)
    shell_calls: list[ToolRunShellCall] = _dc.field(default_factory=list)
    apply_patch_calls: list[ToolRunApplyPatchCall] = _dc.field(default_factory=list)
    local_shell_calls: list[ToolRunLocalShellCall] = _dc.field(default_factory=list)
    pending_interruptions: list[ToolApprovalItem] = _dc.field(default_factory=list)
    approved_mcp_responses: list[RunItem] = _dc.field(default_factory=list)
    mcp_requests_with_callback: list[ToolRunMCPApprovalRequest] = _dc.field(default_factory=list)

    @property
    def has_interruptions(self) -> bool:
        return bool(self.pending_interruptions)


def _partition_mcp_approval_requests(
    requests: Sequence[ToolRunMCPApprovalRequest],
) -> tuple[list[ToolRunMCPApprovalRequest], list[ToolRunMCPApprovalRequest]]:
    """Split MCP approval requests into callback-handled and manual buckets."""
    with_callback: list[ToolRunMCPApprovalRequest] = []
    manual: list[ToolRunMCPApprovalRequest] = []
    for request in requests:
        if (
            request.mcp_tool.on_approval_request is not None
            and tool_invocation_identity(request.request_item) is not None
        ):
            with_callback.append(request)
        else:
            manual.append(request)
    return with_callback, manual


def _collect_mcp_approval_plan(
    *,
    processed_response,
    agent: Agent[Any],
    context_wrapper: RunContextWrapper[Any],
    approval_items_by_call_id: Mapping[str, ToolApprovalItem],
    pending_interruption_adder: Callable[[ToolApprovalItem], None],
) -> tuple[list[ToolRunMCPApprovalRequest], list[RunItem]]:
    """Return MCP approval callback requests and approved responses."""
    approved_mcp_responses: list[RunItem] = []
    (
        mcp_requests_with_callback,
        mcp_requests_requiring_manual_approval,
    ) = _partition_mcp_approval_requests(processed_response.mcp_approval_requests)
    if mcp_requests_requiring_manual_approval:
        approved_mcp_responses, _ = _apply_manual_mcp_approvals(
            agent=agent,
            requests=mcp_requests_requiring_manual_approval,
            context_wrapper=context_wrapper,
            approval_items_by_call_id=approval_items_by_call_id,
            pending_interruption_adder=pending_interruption_adder,
        )

    return list(mcp_requests_with_callback), approved_mcp_responses


def _build_plan_for_fresh_turn(
    *,
    processed_response,
    agent: Agent[Any],
    context_wrapper: RunContextWrapper[Any],
    approval_items_by_call_id: Mapping[str, ToolApprovalItem],
) -> ToolExecutionPlan:
    """Build a ToolExecutionPlan for a fresh turn."""
    pending_interruptions: list[ToolApprovalItem] = []
    mcp_requests_with_callback, approved_mcp_responses = _collect_mcp_approval_plan(
        processed_response=processed_response,
        agent=agent,
        context_wrapper=context_wrapper,
        approval_items_by_call_id=approval_items_by_call_id,
        pending_interruption_adder=pending_interruptions.append,
    )

    return ToolExecutionPlan(
        function_runs=processed_response.functions,
        computer_actions=processed_response.computer_actions,
        custom_tool_calls=processed_response.custom_tool_calls,
        shell_calls=processed_response.shell_calls,
        apply_patch_calls=processed_response.apply_patch_calls,
        local_shell_calls=processed_response.local_shell_calls,
        pending_interruptions=pending_interruptions,
        approved_mcp_responses=approved_mcp_responses,
        mcp_requests_with_callback=list(mcp_requests_with_callback),
    )


def _build_plan_for_resume_turn(
    *,
    processed_response,
    agent: Agent[Any],
    context_wrapper: RunContextWrapper[Any],
    approval_items_by_call_id: Mapping[str, ToolApprovalItem],
    pending_interruptions: list[ToolApprovalItem],
    pending_interruption_adder: Callable[[ToolApprovalItem], None],
    function_runs: list[ToolRunFunction],
    computer_actions: list[ToolRunComputerAction],
    shell_calls: list[ToolRunShellCall],
    custom_tool_calls: list[ToolRunCustom],
    apply_patch_calls: list[ToolRunApplyPatchCall],
) -> ToolExecutionPlan:
    """Build a ToolExecutionPlan for a resumed turn."""
    mcp_requests_with_callback, approved_mcp_responses = _collect_mcp_approval_plan(
        processed_response=processed_response,
        agent=agent,
        context_wrapper=context_wrapper,
        approval_items_by_call_id=approval_items_by_call_id,
        pending_interruption_adder=pending_interruption_adder,
    )

    return ToolExecutionPlan(
        function_runs=function_runs,
        computer_actions=computer_actions,
        custom_tool_calls=custom_tool_calls,
        shell_calls=shell_calls,
        apply_patch_calls=apply_patch_calls,
        local_shell_calls=[],
        pending_interruptions=pending_interruptions,
        approved_mcp_responses=approved_mcp_responses,
        mcp_requests_with_callback=list(mcp_requests_with_callback),
    )


def _collect_tool_interruptions(
    *,
    function_results: Sequence[Any],
    custom_tool_results: Sequence[RunItem],
    shell_results: Sequence[RunItem],
    apply_patch_results: Sequence[RunItem],
) -> list[ToolApprovalItem]:
    """Collect tool approval interruptions from tool results."""
    interruptions: list[ToolApprovalItem] = []
    for result in function_results:
        if isinstance(result.run_item, ToolApprovalItem):
            interruptions.append(result.run_item)
        if getattr(result, "interruptions", None):
            interruptions.extend(result.interruptions)
        elif getattr(result, "agent_run_result", None) and hasattr(
            result.agent_run_result, "interruptions"
        ):
            nested_interruptions = result.agent_run_result.interruptions
            if nested_interruptions:
                interruptions.extend(nested_interruptions)
    for custom_tool_result in custom_tool_results:
        if isinstance(custom_tool_result, ToolApprovalItem):
            interruptions.append(custom_tool_result)
    for shell_result in shell_results:
        if isinstance(shell_result, ToolApprovalItem):
            interruptions.append(shell_result)
    for apply_patch_result in apply_patch_results:
        if isinstance(apply_patch_result, ToolApprovalItem):
            interruptions.append(apply_patch_result)
    return interruptions


def _build_tool_result_items(
    *,
    function_results: Sequence[Any],
    computer_results: Sequence[RunItem],
    custom_tool_results: Sequence[RunItem],
    shell_results: Sequence[RunItem],
    apply_patch_results: Sequence[RunItem],
    local_shell_results: Sequence[RunItem] | None = None,
) -> list[RunItem]:
    """Build ordered tool result items for inclusion in new step items."""
    results: list[RunItem] = []
    for result in function_results:
        run_item = getattr(result, "run_item", None)
        if isinstance(run_item, RunItemBase):
            results.append(cast(RunItem, run_item))
    results.extend(computer_results)
    results.extend(custom_tool_results)
    results.extend(shell_results)
    results.extend(apply_patch_results)
    if local_shell_results:
        results.extend(local_shell_results)
    return results


def _make_unique_item_appender(
    existing_items: Sequence[RunItem],
) -> tuple[list[RunItem], Callable[[RunItem], None]]:
    """Return (items, append_fn) that skips duplicates by object identity."""
    existing_ids = {id(item) for item in existing_items}
    new_items: list[RunItem] = []
    new_item_ids: set[int] = set()

    def append_if_new(item: RunItem) -> None:
        item_id = id(item)
        if item_id in existing_ids or item_id in new_item_ids:
            return
        new_items.append(item)
        new_item_ids.add(item_id)

    return new_items, append_if_new


async def _collect_runs_by_approval(
    runs: Sequence[T],
    *,
    call_id_extractor: Callable[[T], str],
    tool_name_resolver: Callable[[T], str],
    rejection_builder: Callable[[T, str], Awaitable[RunItem] | RunItem],
    context_wrapper: RunContextWrapper[Any],
    approval_items_by_call_id: Mapping[str, ToolApprovalItem],
    agent: Agent[Any],
    pending_interruption_adder: Callable[[ToolApprovalItem], None],
    needs_approval_checker: Callable[[T], Awaitable[bool]] | None = None,
    output_exists_checker: Callable[[str], bool] | None = None,
) -> tuple[list[T], list[RunItem]]:
    """Return approved runs and rejection items, adding pending approvals via callback."""
    approved_runs: list[T] = []
    rejection_items: list[RunItem] = []
    for run in runs:
        call_id = call_id_extractor(run)
        if output_exists_checker is not None and output_exists_checker(call_id):
            continue
        tool_name = tool_name_resolver(run)
        existing_pending = approval_items_by_call_id.get(call_id)
        function_tool = get_mapping_or_attr(run, "function_tool")
        current_item = ToolApprovalItem(
            agent=agent,
            raw_item=get_mapping_or_attr(run, "tool_call"),
            tool_name=tool_name,
            tool_namespace=get_tool_call_namespace(get_mapping_or_attr(run, "tool_call")),
            tool_origin=(
                get_function_tool_origin(function_tool)
                if isinstance(function_tool, FunctionTool)
                else None
            ),
            tool_lookup_key=(
                get_function_tool_lookup_key_for_tool(function_tool)
                if isinstance(function_tool, FunctionTool)
                else None
            ),
        )
        approval_status = context_wrapper.get_approval_status(
            tool_name,
            call_id,
            existing_pending=existing_pending,
            current_invocation=current_item,
        )

        needs_approval = True
        if approval_status is None and needs_approval_checker is not None:
            try:
                needs_approval = await needs_approval_checker(run)
            except UserError:
                raise
            except Exception:
                needs_approval = True
            approval_status = context_wrapper.get_approval_status(
                tool_name,
                call_id,
                existing_pending=existing_pending,
                current_invocation=current_item,
            )

        if approval_status is False:
            rejection = rejection_builder(run, call_id)
            if inspect.isawaitable(rejection):
                rejection_item = await cast(Awaitable[RunItem], rejection)
            else:
                rejection_item = rejection
            rejection_items.append(rejection_item)
            continue

        if approval_status is True:
            approved_runs.append(run)
            continue

        if not needs_approval:
            approved_runs.append(run)
            continue

        pending_item = existing_pending if existing_pending is not None else current_item
        pending_interruption_adder(pending_item)

    return approved_runs, rejection_items


def _apply_manual_mcp_approvals(
    *,
    agent: Agent[Any],
    requests: Sequence[ToolRunMCPApprovalRequest],
    context_wrapper: RunContextWrapper[Any],
    approval_items_by_call_id: Mapping[str, ToolApprovalItem],
    pending_interruption_adder: Callable[[ToolApprovalItem], None],
) -> tuple[list[RunItem], list[ToolApprovalItem]]:
    """Collect manual MCP approvals and record pending interruptions via callback."""
    approved_responses, pending_items = collect_manual_mcp_approvals(
        agent=agent,
        requests=requests,
        context_wrapper=context_wrapper,
        existing_pending_by_call_id=approval_items_by_call_id,
    )
    approved_items: list[RunItem] = list(approved_responses)
    for approval_item in pending_items:
        pending_interruption_adder(approval_item)
    return approved_items, pending_items


async def _append_mcp_callback_results(
    *,
    agent: Agent[Any],
    requests: Sequence[ToolRunMCPApprovalRequest],
    context_wrapper: RunContextWrapper[Any],
    append_item: Callable[[RunItem], None],
) -> None:
    """Execute MCP approval callbacks and append results when present."""
    if not requests:
        return
    approval_results = await execute_mcp_approval_requests(
        agent=agent,
        approval_requests=list(requests),
        context_wrapper=context_wrapper,
    )
    for result in approval_results:
        append_item(result)


async def _select_function_tool_runs_for_resume(
    runs: Sequence[ToolRunFunction],
    *,
    approval_items_by_call_id: Mapping[str, ToolApprovalItem],
    context_wrapper: RunContextWrapper[Any],
    needs_approval_checker: Callable[[ToolRunFunction], Awaitable[FunctionToolApproval]],
    output_exists_checker: Callable[[ToolRunFunction], bool],
    record_rejection: Callable[
        [str | None, ResponseFunctionToolCall, FunctionTool], Awaitable[None]
    ],
    pending_interruption_adder: Callable[[ToolApprovalItem], None],
    pending_item_builder: Callable[[ToolRunFunction], ToolApprovalItem],
) -> list[ToolRunFunction]:
    """Filter function tool runs during resume, honoring approvals and outputs."""
    selected: list[ToolRunFunction] = []
    for run in runs:
        call_id = run.tool_call.call_id
        if output_exists_checker(run):
            continue

        current_item = pending_item_builder(run)
        protected = has_mcp_approval_policy(run.function_tool._mcp_tool_binding)
        if protected:
            # An accepted response can be checkpointed before its first approval request.
            context_wrapper._bind_mcp_request(current_item)
        existing_pending = approval_items_by_call_id.get(call_id)
        approval_status = context_wrapper.get_approval_status(
            run.function_tool.name,
            call_id,
            tool_namespace=get_tool_call_namespace(run.tool_call),
            existing_pending=existing_pending,
            tool_lookup_key=current_item.tool_lookup_key,
            current_invocation=current_item,
        )

        requires_approval = True
        run._approval_evaluation = None
        if approval_status is None and not (existing_pending is not None and protected):
            evaluation = await needs_approval_checker(run)
            evaluation.check_invocation(run.function_tool, run.tool_call.arguments)
            run._approval_evaluation = evaluation
            requires_approval = evaluation.outcome != "invoke"
            approval_status = context_wrapper.get_approval_status(
                run.function_tool.name,
                call_id,
                tool_namespace=get_tool_call_namespace(run.tool_call),
                existing_pending=existing_pending,
                tool_lookup_key=current_item.tool_lookup_key,
                current_invocation=current_item,
            )

        if approval_status is False:
            run._approval_evaluation = None
            await record_rejection(call_id, run.tool_call, run.function_tool)
            continue

        if approval_status is True:
            selected.append(run)
            continue

        if not requires_approval:
            selected.append(run)
            continue

        run._approval_evaluation = None
        pending_item = existing_pending if existing_pending is not None else current_item
        pending_interruption_adder(pending_item)

    return selected


async def _execute_tool_plan(
    *,
    plan: ToolExecutionPlan,
    bindings: AgentBindings[Any],
    hooks,
    context_wrapper: RunContextWrapper[Any],
    run_config,
    parallel: bool = True,
    tool_output_committer: Callable[[RunItem], None] | None = None,
    on_tool_error_selected: Callable[[], None] | None = None,
    tool_input_guardrail_results: list[ToolInputGuardrailResult] | None = None,
    tool_output_guardrail_results: list[ToolOutputGuardrailResult] | None = None,
) -> tuple[
    list[Any],
    list[ToolInputGuardrailResult],
    list[ToolOutputGuardrailResult],
    list[RunItem],
    list[RunItem],
    list[RunItem],
    list[RunItem],
    list[RunItem],
]:
    """Execute tool runs captured in a ToolExecutionPlan."""
    public_agent = bindings.public_agent
    has_native_calls = bool(
        plan.computer_actions
        or plan.custom_tool_calls
        or plan.shell_calls
        or plan.apply_patch_calls
        or plan.local_shell_calls
    )
    isolate_function_tool_failures = len(plan.function_runs) > 1 or (parallel and has_native_calls)
    if parallel:
        sibling_category_failure = asyncio.Event()
        native_category_failure = asyncio.Event()
        parent_cancelled = tool_cancellation_event()
        # Keep admission inside the existing cancellation group. No native
        # action may start while the checked function batch is unresolved.
        admitted = asyncio.Event() if parent_cancelled is not None and has_native_calls else None
        native_tasks: set[asyncio.Task[Any]] = set()
        cancelled_native_tasks: set[asyncio.Task[Any]] = set()
        function_error_selected = False

        def on_function_error_selected() -> None:
            nonlocal function_error_selected
            function_error_selected = True
            native_category_failure.set()
            for task in native_tasks:
                if not task.done():
                    cancelled_native_tasks.add(task)
                    task.cancel()
            if on_tool_error_selected is not None:
                on_tool_error_selected()

        async def execute_native_category(
            execute: Callable[[], Awaitable[list[RunItem]]],
        ) -> list[RunItem]:
            if admitted is not None:
                await admitted.wait()
            # A function failure may be selected before this category is scheduled.
            if function_error_selected:
                return []
            task = asyncio.current_task()
            assert task is not None
            native_tasks.add(task)
            try:
                return await execute()
            except asyncio.CancelledError:
                if not function_error_selected:
                    raise
                # The function category owns this failure. Let its original error
                # reach gather after bounded cleanup, rather than replacing it with
                # the cancellation used to stop native invocations. Cancellation of
                # the parent still propagates through gather_with_cancel itself.
                return []
            except Exception as error:
                if task not in cancelled_native_tasks:
                    raise
                log_tool_action_error(
                    "Native tool failed during sibling cancellation cleanup", error
                )
                return []
            finally:
                native_tasks.discard(task)

        run_native_category = bind_run_checks(
            execute_native_category,
            tool_cancelled=(parent_cancelled, native_category_failure)
            if parent_cancelled is not None
            else None,
        )

        def on_category_failure(error: BaseException) -> None:
            sibling_category_failure.set()
            native_category_failure.set()
            if on_tool_error_selected is not None:
                on_tool_error_selected()
            if isinstance(error, asyncio.CancelledError):
                _mark_tool_local_cancellation(error)

        (
            (function_results, tool_input_guardrail_results, tool_output_guardrail_results),
            computer_results,
            custom_tool_results,
            shell_results,
            apply_patch_results,
            local_shell_results,
        ) = await gather_with_cancel(
            bind_run_checks(execute_function_tool_calls, tool_cancelled=parent_cancelled)(
                bindings=bindings,
                tool_runs=plan.function_runs,
                hooks=hooks,
                context_wrapper=context_wrapper,
                config=run_config,
                isolate_parallel_failures=isolate_function_tool_failures,
                on_tool_error_selected=on_function_error_selected,
                sibling_category_failure=sibling_category_failure,
                admitted=admitted,
                tool_output_committer=tool_output_committer,
                tool_input_guardrail_results=tool_input_guardrail_results,
                tool_output_guardrail_results=tool_output_guardrail_results,
            ),
            run_native_category(
                partial(
                    execute_computer_actions,
                    public_agent=public_agent,
                    actions=plan.computer_actions,
                    hooks=hooks,
                    context_wrapper=context_wrapper,
                    config=run_config,
                    tool_output_committer=tool_output_committer,
                    sibling_category_failure=native_category_failure,
                )
            ),
            run_native_category(
                partial(
                    execute_custom_tool_calls,
                    public_agent=public_agent,
                    calls=plan.custom_tool_calls,
                    hooks=hooks,
                    context_wrapper=context_wrapper,
                    config=run_config,
                    tool_output_committer=tool_output_committer,
                    sibling_category_failure=native_category_failure,
                )
            ),
            run_native_category(
                partial(
                    execute_shell_calls,
                    public_agent=public_agent,
                    calls=plan.shell_calls,
                    hooks=hooks,
                    context_wrapper=context_wrapper,
                    config=run_config,
                    tool_output_committer=tool_output_committer,
                    sibling_category_failure=native_category_failure,
                )
            ),
            run_native_category(
                partial(
                    execute_apply_patch_calls,
                    public_agent=public_agent,
                    calls=plan.apply_patch_calls,
                    hooks=hooks,
                    context_wrapper=context_wrapper,
                    config=run_config,
                    tool_output_committer=tool_output_committer,
                    sibling_category_failure=native_category_failure,
                )
            ),
            run_native_category(
                partial(
                    execute_local_shell_calls,
                    public_agent=public_agent,
                    calls=plan.local_shell_calls,
                    hooks=hooks,
                    context_wrapper=context_wrapper,
                    config=run_config,
                    tool_output_committer=tool_output_committer,
                    sibling_category_failure=native_category_failure,
                )
            ),
            on_child_failure=on_category_failure,
            parent_cancelled=parent_cancelled,
            cancelled_children=cancelled_native_tasks,
            # Preserve both the finalization wait and its cancellation-cleanup window.
            cancelled_children_timeout=2 * tool_execution._FUNCTION_TOOL_POST_INVOKE_WAIT_SECONDS,
        )
    else:
        (
            function_results,
            tool_input_guardrail_results,
            tool_output_guardrail_results,
        ) = await execute_function_tool_calls(
            bindings=bindings,
            tool_runs=plan.function_runs,
            hooks=hooks,
            context_wrapper=context_wrapper,
            config=run_config,
            isolate_parallel_failures=isolate_function_tool_failures,
            on_tool_error_selected=on_tool_error_selected,
            tool_output_committer=tool_output_committer,
            tool_input_guardrail_results=tool_input_guardrail_results,
            tool_output_guardrail_results=tool_output_guardrail_results,
        )
        computer_results = await execute_computer_actions(
            public_agent=public_agent,
            actions=plan.computer_actions,
            hooks=hooks,
            context_wrapper=context_wrapper,
            config=run_config,
            tool_output_committer=tool_output_committer,
        )
        custom_tool_results = await execute_custom_tool_calls(
            public_agent=public_agent,
            calls=plan.custom_tool_calls,
            hooks=hooks,
            context_wrapper=context_wrapper,
            config=run_config,
            tool_output_committer=tool_output_committer,
        )
        shell_results = await execute_shell_calls(
            public_agent=public_agent,
            calls=plan.shell_calls,
            hooks=hooks,
            context_wrapper=context_wrapper,
            config=run_config,
            tool_output_committer=tool_output_committer,
        )
        apply_patch_results = await execute_apply_patch_calls(
            public_agent=public_agent,
            calls=plan.apply_patch_calls,
            hooks=hooks,
            context_wrapper=context_wrapper,
            config=run_config,
            tool_output_committer=tool_output_committer,
        )
        local_shell_results = await execute_local_shell_calls(
            public_agent=public_agent,
            calls=plan.local_shell_calls,
            hooks=hooks,
            context_wrapper=context_wrapper,
            config=run_config,
            tool_output_committer=tool_output_committer,
        )

    return (
        function_results,
        tool_input_guardrail_results,
        tool_output_guardrail_results,
        computer_results,
        custom_tool_results,
        shell_results,
        apply_patch_results,
        local_shell_results,
    )
