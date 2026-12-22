from __future__ import annotations

from dataclasses import dataclass, field, fields
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

from openai.types.responses import ResponseFunctionToolCall

from ._tool_identity import get_tool_call_namespace, tool_trace_name
from ._tool_invocation import tool_invocation_identity_and_scope
from .agent_tool_state import (
    _nested_decision_state,
    get_agent_tool_state_scope,
    peek_agent_tool_run_result,
    record_agent_tool_resume_state,
    set_agent_tool_state_scope,
)
from .exceptions import PluginError, UserError
from .run_context import RunContextWrapper, TContext, _IssuedRunContext
from .run_internal.issued_calls import agent_tool_invocation, copy_dispatch_origin, dispatch_origin
from .usage import Usage

if TYPE_CHECKING:
    from ._function_tool_arguments import PreparedFunctionArguments
    from .agent import AgentBase
    from .items import ToolApprovalItem, TResponseInputItem
    from .run_config import RunConfig
    from .run_context import _ApprovalKey, _ApprovalRecord


def _assert_must_pass_tool_call_id() -> str:
    raise ValueError("tool_call_id must be passed to ToolContext")


def _assert_must_pass_tool_name() -> str:
    raise ValueError("tool_name must be passed to ToolContext")


def _assert_must_pass_tool_arguments() -> str:
    raise ValueError("tool_arguments must be passed to ToolContext")


_MISSING = object()


@dataclass(eq=False)
class ToolContext(RunContextWrapper[TContext]):
    """The context of a tool call."""

    tool_name: str = field(default_factory=_assert_must_pass_tool_name)
    """The name of the tool being invoked."""

    tool_call_id: str = field(default_factory=_assert_must_pass_tool_call_id)
    """The ID of the tool call."""

    tool_arguments: str = field(default_factory=_assert_must_pass_tool_arguments)
    """The raw arguments string of the tool call."""

    tool_call: ResponseFunctionToolCall | None = None
    """The tool call object associated with this invocation."""

    tool_namespace: str | None = None
    """The Responses API namespace for this tool call, when present."""

    agent: AgentBase[Any] | None = None
    """The active agent for this tool call, when available."""

    run_config: RunConfig | None = None
    """The active run config for this tool call, when available."""

    def __init__(
        self,
        context: TContext,
        usage: Usage | object = _MISSING,
        tool_name: str | object = _MISSING,
        tool_call_id: str | object = _MISSING,
        tool_arguments: str | object = _MISSING,
        tool_call: ResponseFunctionToolCall | None = None,
        *,
        tool_namespace: str | None = None,
        agent: AgentBase[Any] | None = None,
        run_config: RunConfig | dict[str, Any] | None = None,
        turn_input: list[TResponseInputItem] | None = None,
        _approvals: dict[_ApprovalKey, _ApprovalRecord] | None = None,
        tool_input: Any | None = None,
    ) -> None:
        """Preserve the v0.7 positional constructor while accepting new context fields."""
        resolved_usage = Usage() if usage is _MISSING else cast(Usage, usage)
        super().__init__(
            context=context,
            usage=resolved_usage,
            turn_input=list(turn_input or []),
            _approvals={} if _approvals is None else _approvals,
            tool_input=tool_input,
        )
        self.tool_name = (
            _assert_must_pass_tool_name() if tool_name is _MISSING else cast(str, tool_name)
        )
        self.tool_arguments = (
            _assert_must_pass_tool_arguments()
            if tool_arguments is _MISSING
            else cast(str, tool_arguments)
        )
        self.tool_call_id = (
            _assert_must_pass_tool_call_id()
            if tool_call_id is _MISSING
            else cast(str, tool_call_id)
        )
        self.tool_call = tool_call
        self.tool_namespace = (
            tool_namespace
            if isinstance(tool_namespace, str)
            else get_tool_call_namespace(tool_call)
        )
        self.agent = agent
        if run_config is not None:
            from .run_config import _coerce_run_config

            self.run_config = _coerce_run_config(run_config)
        else:
            self.run_config = None
        # Internal adapter hook used to attach SDK-only custom data to the emitted output item.
        self._custom_data: dict[str, Any] | None = None
        self._function_tool_arguments: PreparedFunctionArguments | None = None

    @property
    def qualified_tool_name(self) -> str:
        """Return the tool name qualified by namespace when available."""
        return tool_trace_name(self.tool_name, self.tool_namespace) or self.tool_name

    @property
    def invocation_id(self) -> str:
        """Match this attempt's PluginEvents with its on_tool_start or on_tool_end hook.

        Each attempt gets a fresh ID, even for the same provider call ID.
        The SDK omits this ID from approval decisions and saved state.
        """
        owner = vars(dispatch_origin(self) or self)
        if "_invocation_id" not in owner:
            # Concurrent loggers can read this context before any listener has used the ID.
            owner.setdefault("_invocation_id", uuid4().hex)
        return cast(str, owner["_invocation_id"])

    def _owns_pending_approval(self, approval_item: ToolApprovalItem) -> bool:
        target_identity_and_scope = tool_invocation_identity_and_scope(
            approval_item.raw_item,
            tool_lookup_key=approval_item.tool_lookup_key,
            tool_name=approval_item.tool_name,
        )
        if target_identity_and_scope is None:
            return False
        invocation_type, call_id, approval_scope, fingerprint = target_identity_and_scope
        record = self._tool_invocations.get(call_id)
        return (
            record is not None
            and not record.completed
            and record.invocation_type == invocation_type
            and record.approval_scope == approval_scope
            and record.fingerprint == fingerprint
        )

    def _apply_tool_context_decision(
        self,
        approval_item: ToolApprovalItem,
        *,
        approve: bool,
        always: bool,
        rejection_message: str | None = None,
    ) -> None:
        from .result import RunResultBase

        owner, invocation = agent_tool_invocation(self)
        call = invocation.call
        scope_id = invocation.scope_id
        pending = peek_agent_tool_run_result(call, scope_id=scope_id) if call is not None else None
        state = _nested_decision_state(pending) if pending is not None else None
        target = state._find_current_approval_item(approval_item) if state is not None else None
        if target is None or state is None:
            owner._apply_approval_decision(
                approval_item, approve=approve, always=always, rejection_message=rejection_message
            )
            return
        if owner._owns_pending_approval(approval_item):
            raise UserError(
                "Cannot apply approval because the same tool invocation identity belongs to both "
                "the current run and a nested agent-tool run."
            )
        if approve:
            state.approve(target, always_approve=always)
        else:
            state.reject(target, always_reject=always, rejection_message=rejection_message)
        # Retain the decided checkpoint because a live result's next to_state() copies again.
        if isinstance(pending, RunResultBase) and call is not None:
            record_agent_tool_resume_state(
                call, state, scope_id=scope_id, approval_items=pending.interruptions
            )

    def approve_tool(self, approval_item: ToolApprovalItem, always_approve: bool = False) -> None:
        """Approve this context's call or route a surfaced nested approval to its owner."""
        self._apply_tool_context_decision(approval_item, approve=True, always=always_approve)

    def reject_tool(
        self,
        approval_item: ToolApprovalItem,
        always_reject: bool = False,
        rejection_message: str | None = None,
    ) -> None:
        """Reject this context's call or route a surfaced nested rejection to its owner."""
        self._apply_tool_context_decision(
            approval_item, approve=False, always=always_reject, rejection_message=rejection_message
        )

    @classmethod
    def from_agent_context(
        cls,
        context: RunContextWrapper[TContext],
        tool_call_id: str,
        tool_call: ResponseFunctionToolCall | None = None,
        agent: AgentBase[Any] | None = None,
        *,
        tool_name: str | None = None,
        tool_arguments: str | None = None,
        tool_namespace: str | None = None,
        run_config: RunConfig | dict[str, Any] | None = None,
    ) -> ToolContext:
        """Create a tool context, preserving who issued an SDK invocation.

        For plugins, call this factory on ToolContext itself. A supplier can
        forward the view to the selected invoker through an in-process queue,
        including with dataclasses.replace. Await that work before returning.

        A pickle of this view can't learn that a later delegate used a plugin.
        A custom subclass can also lose the issuing call on replacement.
        Either can start a fresh order on replay. If a call already needs
        plugins, using this factory on a custom subclass raises PluginError.

        To continue a paused order on another worker, save
        result.to_state().to_string() and restore with RunState.from_string.
        """
        factory: type[ToolContext[TContext]] = cls
        if origin := dispatch_origin(context):
            if cls is ToolContext:
                factory = _IssuedToolContext
            elif cls is not _IssuedToolContext and origin.configured:
                raise PluginError(
                    "A custom context subclass cannot copy this invocation's plugin policy. "
                    "Forward the supplied context or use ToolContext.from_agent_context."
                )
        # Grab the names of the RunContextWrapper's init=True fields
        base_values: dict[str, Any] = {
            f.name: getattr(context, f.name)
            for f in fields(RunContextWrapper)
            if f.init and f.name != "_approvals"
        }
        resolved_tool_name = (
            tool_name
            if tool_name is not None
            else (tool_call.name if tool_call is not None else _assert_must_pass_tool_name())
        )
        resolved_tool_args = (
            tool_arguments
            if tool_arguments is not None
            else (
                tool_call.arguments if tool_call is not None else _assert_must_pass_tool_arguments()
            )
        )
        tool_agent = agent
        if tool_agent is None and isinstance(context, ToolContext):
            tool_agent = context.agent
        tool_run_config = run_config
        if tool_run_config is None and isinstance(context, ToolContext):
            tool_run_config = context.run_config

        tool_context = factory(
            tool_name=resolved_tool_name,
            tool_call_id=tool_call_id,
            tool_arguments=resolved_tool_args,
            tool_call=tool_call,
            tool_namespace=(
                tool_namespace
                if isinstance(tool_namespace, str)
                else (
                    getattr(tool_call, "namespace", None)
                    if tool_call is not None
                    and isinstance(getattr(tool_call, "namespace", None), str)
                    else None
                )
            ),
            agent=tool_agent,
            run_config=tool_run_config,
            **base_values,
        )
        context._share_tool_state_with(tool_context)
        if origin is not None:
            copy_dispatch_origin(context, tool_context)
        set_agent_tool_state_scope(tool_context, get_agent_tool_state_scope(context))
        return tool_context


@dataclass(eq=False, init=False)
class _IssuedToolContext(_IssuedRunContext[TContext], ToolContext[TContext]):
    """The SDK-issued view, including call metadata."""
