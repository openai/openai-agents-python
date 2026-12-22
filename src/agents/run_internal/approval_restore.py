"""Restore caller-held function decisions at the conversation that issued the question.

Writers before schema 1.15 stored these under the tool name and call ID.
Those can repeat across delegates, even after a payment has completed.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from .._tool_invocation import (
    tool_approval_identity,
    tool_invocation_call_id,
    tool_output_identity,
)
from ..exceptions import UserError
from ..items import ToolApprovalItem
from ..tool import ToolOriginType

if TYPE_CHECKING:
    from .._tool_invocation import InvocationIdentity
    from ..items import RunItem
    from ..run_context import RunContextWrapper
    from ..run_state import RunState

    _Address = tuple[str, str | None]
    _Issuer = tuple[RunState, int, InvocationIdentity | None]

AMBIGUOUS_SAVED_DECISION = (
    "The saved decision cannot be attributed to one pending request. Keep this order on hold. "
    "Reconcile the latest checkpoint with your decision and payment records before resuming."
)


class AmbiguousSavedDecision(UserError):
    """The checkpoint cannot carry this decision without changing its meaning."""

    def __init__(self, message: str = AMBIGUOUS_SAVED_DECISION):
        super().__init__(message)


def _approval_view(entry: RunItem) -> ToolApprovalItem:
    return ToolApprovalItem(
        agent=entry.agent,
        raw_item=cast(Any, entry.raw_item),
        tool_name=getattr(entry, "tool_name", None),
        tool_lookup_key=getattr(entry, "tool_lookup_key", None),
    )


def receipts_preserve_votes(
    state: RunState[Any, Any], context: RunContextWrapper, receipts: set[InvocationIdentity]
) -> bool:
    """Would writing these execution receipts leave unbound decisions unbound?"""
    if not receipts or not context._approvals:
        return True
    records = context._approvals.values()
    voted = {i for r in records for votes in (r.approved, r.rejected) for i in votes}
    standing = {r.sticky_scope for r in records if r.default_decision is not None}
    affected = {key for key in receipts if key[1] in voted or key[2] in standing}
    if not affected:
        return True

    found = set()
    for entry in state._local_history():
        if tool_invocation_call_id(entry.raw_item) is None:
            continue
        item = _approval_view(entry)
        identity = tool_approval_identity(item)
        if identity is not None and identity in affected:
            _, call_id, scope, _ = identity
            keys = context._issued_decision_keys(item)
            for record in context._execution_records(keys, call_id, item, scope):
                if context._get_per_call_approval_status_for_record(record, call_id) is not None:
                    return False
                if record.default_decision is not None and record.sticky_scope == scope:
                    return False
            found.add(identity)
    return found == affected


def _recorded_issuers(
    caller: RunState, source: RunContextWrapper, names: set[str]
) -> dict[_Address, _Issuer | None]:
    """Find who issued each request that could have consumed a legacy decision."""
    issuers: dict[_Address, _Issuer | None] = {}
    remaining = [caller]
    while remaining:
        run = remaining.pop()
        retained = set()
        for call, child in run._child_checkpoint_calls(active_only=False):
            retained.add(call.tool_call.call_id)
            remaining.append(child)

        for entry in run._local_history():
            if (output := tool_output_identity(entry.raw_item)) is not None:
                if output[0] == "function_call" and output[1] not in retained:
                    origin = getattr(entry, "tool_origin", None)
                    if origin is None or origin.type == ToolOriginType.AGENT_AS_TOOL:
                        # Old writers could discard a settled delegate's questions.
                        raise AmbiguousSavedDecision
                continue
            call_id = tool_invocation_call_id(entry.raw_item)
            if call_id is None:
                continue
            item = _approval_view(entry)
            for name in names.intersection(source._issued_decision_keys(item)):
                issuer = run, id(item.agent), tool_approval_identity(item)
                for address in ((name, call_id[1]), (name, None)):
                    if issuers.setdefault(address, issuer) != issuer:
                        issuers[address] = None
    return issuers


def restore_issued_decisions(
    caller: RunState, source: RunContextWrapper, requests: list[tuple[RunState, ToolApprovalItem]]
) -> None:
    issuers = None
    for owner, item in requests:
        recipient = owner._context
        identity = tool_approval_identity(item)
        if identity is None or identity[0] != "function_call" or recipient is None:
            continue
        _, call_id, scope, _ = identity
        keys = source._issued_decision_keys(item)
        for key in keys:
            record = source._approvals.get(key)
            if record is None:
                continue
            exact = source._get_per_call_approval_status_for_record
            vote = exact(record, call_id)
            binding = source._tool_invocations.get(call_id)
            misplaced = (
                owner is not caller and binding is not None and binding.approval_scope == scope
            )
            leaf = recipient._recorded_invocation(identity)
            scoped = recipient._function_approval_key(key, item)
            assert scoped is not None
            address: _Address = key, call_id
            if vote is None:
                if record.default_decision is None or record.sticky_scope not in (None, scope):
                    continue
                if record.default_decision:
                    # Retire a misplaced binding without granting standing permission.
                    if not misplaced:
                        continue
                elif call_id in record.rejection_messages:
                    vote = False
                elif (
                    leaf is not None
                    and call_id not in recipient._restored_unbound_approval_call_ids
                    and exact(recipient._approvals.get(scoped), call_id) is not None
                ):
                    # The issuer already has a directly addressed decision.
                    continue
                else:
                    # A name-only refusal may have applied to any call of this tool.
                    vote, address = False, (key, None)

            if issuers is None:
                names = {
                    k for _, question in requests for k in source._issued_decision_keys(question)
                }
                issuers = _recorded_issuers(caller, source, names)
            if issuers.get(address) != (owner, id(item.agent), identity):
                raise AmbiguousSavedDecision
            if leaf is None:
                raise AmbiguousSavedDecision
            if misplaced and binding is not None:
                if (
                    binding.identity(call_id) != identity
                    or binding.executed
                    or binding.completed
                    or binding.mcp_protected
                    or binding.tool_check_reserved
                    or binding.reserved_from_history
                ):
                    raise AmbiguousSavedDecision
                # A later reader could have saved the child's binding on its caller.
                del source._tool_invocations[call_id]

            if vote is None:
                continue
            reconstruct = (
                source._allow_legacy_approval_binding_reconstruction
                and recipient._allow_legacy_approval_binding_reconstruction
            )
            # An unbound caller-side yes cannot authorize work, even when the
            # child now has a binding for it. Preserve attributable denials.
            if misplaced or reconstruct or vote is False:
                for stored in recipient._execution_records(keys, call_id, item, scope):
                    if exact(stored, call_id) not in (None, vote):
                        raise AmbiguousSavedDecision
                target = recipient._get_or_create_approval_entry(scoped)
                if exact(target, call_id) is None:
                    target.decide(
                        call_id, vote, source._get_rejection_message_for_key(record, call_id)
                    )
                recipient._restored_unbound_approval_call_ids.discard(call_id)
            original = record.approved if vote else record.rejected
            if call_id in original:
                original.remove(call_id)
            record.rejection_messages.pop(call_id, None)
