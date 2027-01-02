from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable, Container, Iterator, Mapping, Sequence
from contextlib import suppress
from copy import copy, deepcopy
from dataclasses import replace
from typing import Any, TypeVar, cast

from openai.types.responses import (
    ResponseCompactionItem,
    ResponseComputerToolCall,
    ResponseCustomToolCall,
    ResponseFileSearchToolCall,
    ResponseFunctionShellToolCallOutput,
    ResponseFunctionToolCall,
    ResponseFunctionWebSearch,
    ResponseOutputMessage,
)
from openai.types.responses.response_code_interpreter_tool_call import (
    ResponseCodeInterpreterToolCall,
)
from openai.types.responses.response_output_item import (
    ImageGenerationCall,
    LocalShellCall,
    McpApprovalRequest,
    McpCall,
    McpListTools,
    Program,
    ProgramOutput,
)
from openai.types.responses.response_reasoning_item import ResponseReasoningItem

from .. import _debug
from .._function_tool_arguments import FunctionToolApproval
from .._mcp_tool_metadata import collect_mcp_list_tools_metadata
from .._tool_identity import (
    FunctionToolLookupKey,
    build_function_tool_lookup_map,
    get_function_tool_lookup_key,
    get_function_tool_lookup_key_for_call,
    get_function_tool_lookup_key_for_tool,
    get_tool_approval_item_call_id,
    get_tool_call_namespace,
    get_tool_call_qualified_name,
    get_tool_call_trace_name,
    get_tool_trace_name_for_tool,
    has_mcp_approval_policy,
    is_same_mcp_server,
    resolve_tool_name_collisions,
    restore_tool_call_routing_identity,
    should_allow_bare_name_approval_alias,
)
from .._tool_invocation import (
    tool_invocation_call_id,
    tool_invocation_identity_and_scope,
    tool_output_identity,
)
from ..agent import Agent, AgentBase, ToolsToFinalOutputResult
from ..agent_output import AgentOutputSchemaBase
from ..agent_tool_state import (
    _interruptions_for_checkpoint,
    _nested_decision_state,
    _questions_to_offer,
    agent_tool_resume_checkpoint_owns_approval,
    agent_tool_resume_has_mcp_approval,
    drop_agent_tool_run_result,
    get_agent_tool_resume_state,
    get_agent_tool_state_scope,
    has_pending_agent_tool_run,
    peek_agent_tool_run_result,
    record_agent_tool_run_result,
)
from ..exceptions import (
    _DATA_REDACTED_ERROR_MESSAGE,
    InputGuardrailTripwireTriggered,
    ModelBehaviorError,
    ModelRefusalError,
    UserError,
    _detach_data_redacted_error_traceback,
    _is_error_data_redacted,
    _is_tool_local_cancellation,
    _mark_error_data_redacted,
)
from ..handoffs import Handoff, HandoffInputData, HandoffInputFilter, nest_handoff_history
from ..handoffs.history import (
    _get_nested_history_owned_items,
    _nest_handoff_history_with_provenance,
)
from ..items import (
    CompactionItem,
    HandoffCallItem,
    HandoffOutputItem,
    ItemHelpers,
    MCPApprovalRequestItem,
    MCPListToolsItem,
    MessageOutputItem,
    ModelResponse,
    ProviderItem,
    ReasoningItem,
    RunItem,
    ToolApprovalItem,
    ToolCallItem,
    ToolCallOutputItem,
    ToolSearchCallItem,
    ToolSearchOutputItem,
    TResponseInputItem,
    coerce_tool_search_call_raw_item,
    coerce_tool_search_output_raw_item,
)
from ..lifecycle import RunHooks
from ..logger import log_tool_action_error, logger
from ..models import _persistent_reasoning
from ..run_config import RunConfig, SandboxRunConfig, ToolErrorFormatterArgs
from ..run_context import AgentHookContext, RunContextWrapper, TContext
from ..run_error_handlers import RunErrorHandlers
from ..run_state import (
    RunState,
    _existing_child_state,
    _NestedApprovalOwner,
    _tool_results_may_end_run,
)
from ..tool import (
    ApplyPatchTool,
    CodeInterpreterTool,
    ComputerTool,
    CustomTool,
    FunctionTool,
    FunctionToolResult,
    HostedMCPTool,
    LocalShellTool,
    ProgrammaticToolCallingTool,
    ShellTool,
    Tool,
    ToolOrigin,
    ToolOriginType,
    ToolOutputFileContent,
    ToolOutputImage,
    ToolOutputText,
    get_function_tool_origin,
)
from ..tool_guardrails import (
    ToolGuardrailFunctionOutput,
    ToolInputGuardrailResult,
    ToolOutputGuardrailResult,
)
from ..tracing import AgentSpanData, Span, SpanError, TurnSpanData, get_current_span, handoff_span
from ..util import _coro, _error_tracing
from ..util._approvals import evaluate_needs_approval_setting
from ..util._asyncio_tasks import gather_with_cancel
from .agent_bindings import AgentBindings
from .agent_tool_configuration import register_agent_tool_configuration, snapshot_agent_tools
from .blocked_output import _current_response_boundary, _should_defer_interrupted_session_items
from .error_handlers import (
    build_run_error_data,
    create_message_output_item,
    format_final_output_text,
    resolve_run_error_handler_result,
    validate_handler_final_output,
)
from .guardrails import (
    bind_renewal_worker,
    input_guardrail_rejection,
    validate_provider_item,
    validate_provider_output,
)
from .items import (
    REJECTION_MESSAGE,
    NestedHistoryOwnedItem,
    _bind_handoff_search_occurrences,
    apply_patch_rejection_item,
    drop_orphan_function_calls,
    extract_mcp_request_id_from_run,
    function_rejection_item,
    order_current_turn_tool_outputs,
    run_item_to_input_item,
    shell_rejection_item,
)
from .run_cancellation import (
    _close_tool_results,
    _in_run_scope,
    _raise_if_stopped,
    _recovery_stopped,
    _resume_for,
    _resume_plan_for,
    _start_if_active,
)
from .run_steps import (
    NOT_FINAL_OUTPUT,
    NextStepFinalOutput,
    NextStepHandoff,
    NextStepInterruption,
    NextStepRunAgain,
    ProcessedResponse,
    SingleStepResult,
    ToolRunApplyPatchCall,
    ToolRunComputerAction,
    ToolRunCustom,
    ToolRunFunction,
    ToolRunFunctionNotFound,
    ToolRunHandoff,
    ToolRunLocalShellCall,
    ToolRunMCPApprovalRequest,
    ToolRunShellCall,
)
from .session_persistence import extend_held_session_write
from .tool_caller import ensure_programmatic_tool_call_parent, ensure_tool_caller_allowed
from .tool_execution import (
    _commit_tool_refusal,
    build_litellm_json_tool_call,
    coerce_apply_patch_operations,
    coerce_shell_call,
    extract_apply_patch_call_id,
    extract_shell_call_id,
    extract_tool_call_id,
    function_needs_approval,
    get_mapping_or_attr,
    index_approval_items_by_call_id,
    is_apply_patch_name,
    normalize_apply_patch_fallback_call,
    process_hosted_mcp_approvals,
    resolve_approval_rejection_message,
    should_keep_hosted_mcp_item,
    validate_tool_settings,
)
from .tool_planning import (
    _append_mcp_callback_results,
    _build_plan_for_fresh_turn,
    _build_plan_for_resume_turn,
    _build_tool_output_index,
    _build_tool_result_items,
    _collect_runs_by_approval,
    _collect_tool_interruptions,
    _dedupe_processed_response_invocations,
    _dedupe_tool_call_items,
    _execute_tool_plan,
    _make_unique_item_appender,
    _register_tool_call_items,
    _select_function_tool_runs_for_resume,
    _validate_unresolved_function_calls,
)
from .tool_use_tracker import AgentToolUseTracker
from .turn_preparation import RenewalWorker, get_all_tools, get_handoffs, get_output_schema

_DEFAULT_NEST_HANDOFF_HISTORY = nest_handoff_history

__all__ = [
    "execute_final_output_step",
    "execute_final_output",
    "execute_handoffs",
    "check_for_final_output_from_tools",
    "is_handoff_tool_call",
    "process_model_response",
    "execute_tools_and_side_effects",
    "resolve_interrupted_turn",
    "get_single_step_result_from_response",
    "run_final_output_hooks",
]


def is_handoff_tool_call(output: Any, handoff_tool_names: Container[str]) -> bool:
    """Return whether a model output item routes to a handoff instead of a tool.

    Namespaced calls never resolve to a handoff, so only bare names are matched.
    """
    if not isinstance(output, ResponseFunctionToolCall):
        return False
    return get_tool_call_qualified_name(output) == output.name and output.name in handoff_tool_names


async def _maybe_finalize_from_tool_results(
    *,
    public_agent: Agent[TContext],
    original_input: str | list[TResponseInputItem],
    new_response: ModelResponse,
    pre_step_items: list[RunItem],
    new_step_items: list[RunItem],
    function_results: list[FunctionToolResult],
    hooks: RunHooks[TContext],
    context_wrapper: RunContextWrapper[TContext],
    tool_input_guardrail_results: list[ToolInputGuardrailResult],
    tool_output_guardrail_results: list[ToolOutputGuardrailResult],
) -> SingleStepResult | None:
    check_tool_use = await check_for_final_output_from_tools(
        public_agent, function_results, context_wrapper
    )
    if not check_tool_use.is_final_output:
        return None

    if public_agent.output_type is None or public_agent.output_type is str:
        check_tool_use.final_output = str(check_tool_use.final_output)

    if check_tool_use.final_output is None:
        logger.error(
            "Model returned a final output of None. Not raising an error because we assume"
            "you know what you're doing."
        )

    return await execute_final_output(
        public_agent=public_agent,
        original_input=original_input,
        new_response=new_response,
        pre_step_items=pre_step_items,
        new_step_items=new_step_items,
        final_output=check_tool_use.final_output,
        hooks=hooks,
        context_wrapper=context_wrapper,
        tool_input_guardrail_results=tool_input_guardrail_results,
        tool_output_guardrail_results=tool_output_guardrail_results,
    )


def _default_tool_not_found_message(tool_name: str) -> str:
    return f"Tool '{tool_name}' not found."


async def _resolve_tool_not_found_message(
    *,
    context_wrapper: RunContextWrapper[Any],
    run_config: RunConfig,
    tool_call: ResponseFunctionToolCall,
    tool_name: str,
    call_id: str,
) -> str:
    default_message = _default_tool_not_found_message(tool_name)
    formatter = run_config.tool_error_formatter
    if formatter is None:
        return default_message

    _raise_if_stopped()
    with context_wrapper._mark_tool_invocation_executed(tool_call):
        try:
            maybe_message = formatter(
                ToolErrorFormatterArgs(
                    kind="tool_not_found",
                    tool_type="function",
                    tool_name=tool_name,
                    call_id=call_id,
                    default_message=default_message,
                    run_context=context_wrapper,
                )
            )
            message = await maybe_message if inspect.isawaitable(maybe_message) else maybe_message
        except Exception as exc:
            log_tool_action_error(logger, "Tool error formatter failed for missing tool", exc)
            return default_message

    if message is None:
        return default_message

    if not isinstance(message, str):
        if _debug.DONT_LOG_TOOL_DATA:
            logger.error("Tool error formatter returned a non-string value for a missing tool")
        else:
            logger.error(
                "Tool error formatter returned non-string for missing tool %s: %s",
                tool_name,
                type(message).__name__,
            )
        return default_message

    return message


async def _build_tool_not_found_output_items(
    *,
    agent: Agent[Any],
    calls: Sequence[ToolRunFunctionNotFound],
    context_wrapper: RunContextWrapper[Any],
    run_config: RunConfig,
    commit: Callable[[RunItem], None] | None,
) -> list[RunItem]:
    items: list[RunItem] = []
    for call in calls:
        message = await _resolve_tool_not_found_message(
            context_wrapper=context_wrapper,
            run_config=run_config,
            tool_call=call.tool_call,
            tool_name=call.tool_name,
            call_id=call.tool_call.call_id,
        )
        item = ToolCallOutputItem(
            output=message,
            raw_item=ItemHelpers.tool_call_output_item(call.tool_call, message),
            agent=agent,
        )
        items.append(_commit_tool_refusal(item, commit))
    return items


async def run_final_output_hooks(
    agent: Agent[TContext],
    hooks: RunHooks[TContext],
    context_wrapper: RunContextWrapper[TContext],
    final_output: Any,
) -> None:
    agent_hook_context = AgentHookContext(
        context=context_wrapper.context,
        usage=context_wrapper.usage,
        turn_input=context_wrapper.turn_input,
        tool_input=context_wrapper.tool_input,
    )
    context_wrapper._share_tool_state_with(agent_hook_context)

    await gather_with_cancel(
        hooks.on_agent_end(agent_hook_context, agent, final_output),
        agent.hooks.on_end(agent_hook_context, agent, final_output)
        if agent.hooks is not None
        else _coro.noop_coroutine(),
    )


async def execute_final_output_step(
    *,
    public_agent: Agent[Any],
    original_input: str | list[TResponseInputItem],
    new_response: ModelResponse,
    pre_step_items: list[RunItem],
    new_step_items: list[RunItem],
    final_output: Any,
    accepts_followup: bool = False,
    hooks: RunHooks[Any],
    context_wrapper: RunContextWrapper[Any],
    tool_input_guardrail_results: list[ToolInputGuardrailResult],
    tool_output_guardrail_results: list[ToolOutputGuardrailResult],
    run_final_output_hooks_fn: Callable[
        [Agent[Any], RunHooks[Any], RunContextWrapper[Any], Any], Awaitable[None]
    ]
    | None = None,
) -> SingleStepResult:
    """Finalize a turn once final output is known and run end hooks."""
    final_output_hooks = (
        run_final_output_hooks_fn
        if run_final_output_hooks_fn is not None
        else run_final_output_hooks
    )
    await final_output_hooks(public_agent, hooks, context_wrapper, final_output)

    return SingleStepResult(
        original_input=original_input,
        model_response=new_response,
        pre_step_items=pre_step_items,
        new_step_items=new_step_items,
        next_step=NextStepFinalOutput(final_output, accepts_followup=accepts_followup),
        tool_input_guardrail_results=tool_input_guardrail_results,
        tool_output_guardrail_results=tool_output_guardrail_results,
        output_guardrail_results=[],
    )


async def execute_final_output(
    *,
    public_agent: Agent[Any],
    original_input: str | list[TResponseInputItem],
    new_response: ModelResponse,
    pre_step_items: list[RunItem],
    new_step_items: list[RunItem],
    final_output: Any,
    accepts_followup: bool = False,
    hooks: RunHooks[Any],
    context_wrapper: RunContextWrapper[Any],
    tool_input_guardrail_results: list[ToolInputGuardrailResult],
    tool_output_guardrail_results: list[ToolOutputGuardrailResult],
    run_final_output_hooks_fn: Callable[
        [Agent[Any], RunHooks[Any], RunContextWrapper[Any], Any], Awaitable[None]
    ]
    | None = None,
) -> SingleStepResult:
    """Convenience wrapper to finalize a turn and run end hooks."""
    return await execute_final_output_step(
        public_agent=public_agent,
        original_input=original_input,
        new_response=new_response,
        pre_step_items=pre_step_items,
        new_step_items=new_step_items,
        final_output=final_output,
        accepts_followup=accepts_followup,
        hooks=hooks,
        context_wrapper=context_wrapper,
        tool_input_guardrail_results=tool_input_guardrail_results,
        tool_output_guardrail_results=tool_output_guardrail_results,
        run_final_output_hooks_fn=run_final_output_hooks_fn,
    )


async def _resolve_invalid_final_output(
    *,
    error_handlers: RunErrorHandlers[TContext] | None,
    error: ModelBehaviorError,
    public_agent: Agent[TContext],
    original_input: str | list[TResponseInputItem],
    new_response: ModelResponse,
    new_items: list[RunItem],
    context_wrapper: RunContextWrapper[TContext],
) -> tuple[Any, MessageOutputItem | None] | None:
    redacted = _is_error_data_redacted(error) or _debug.DONT_LOG_MODEL_DATA
    run_error_data = build_run_error_data(
        input=original_input,
        new_items=new_items,
        raw_responses=[new_response],
        last_agent=public_agent,
    )
    _detach_data_redacted_error_traceback(error)
    safe_error: UserError | None = None
    try:
        handler_result = await resolve_run_error_handler_result(
            error_handlers=error_handlers,
            error_kind="invalid_final_output",
            error=error,
            context_wrapper=context_wrapper,
            run_data=run_error_data,
        )
        if handler_result is None:
            return None

        final_output = validate_handler_final_output(
            public_agent,
            handler_result.final_output,
            data_redacted=redacted,
        )
        message_item = (
            create_message_output_item(
                public_agent,
                format_final_output_text(
                    public_agent,
                    final_output,
                    data_redacted=redacted,
                ),
            )
            if handler_result.include_in_history
            else None
        )
        return final_output, message_item
    except Exception as exc:
        # The current turn's verdict is not an error produced by the recovery handler.
        if not redacted or (
            isinstance(exc, InputGuardrailTripwireTriggered)
            and _in_run_scope()
            and exc.guardrail_result is input_guardrail_rejection()
        ):
            raise
        safe_error = UserError(_DATA_REDACTED_ERROR_MESSAGE)
        _mark_error_data_redacted(safe_error)

    error = cast(Any, None)
    error_handlers = cast(Any, None)
    public_agent = cast(Any, None)
    original_input = cast(Any, None)
    new_response = cast(Any, None)
    new_items = cast(Any, None)
    context_wrapper = cast(Any, None)
    run_error_data = cast(Any, None)
    handler_result = cast(Any, None)
    final_output = cast(Any, None)
    message_item = cast(Any, None)
    assert safe_error is not None
    raise safe_error from None


def _check_server_handoff_settings(
    from_agent: Agent[Any],
    to_agent: Agent[Any],
    input_filter: HandoffInputFilter | None,
    nest_history: bool,
) -> None:
    if input_filter is not None:
        raise UserError(
            "Server-managed conversations do not support handoff input filters. "
            "Remove Handoff.input_filter or RunConfig.handoff_input_filter, "
            "or disable conversation_id, previous_response_id, and auto_previous_response_id."
        )

    if not nest_history:
        return

    logger.warning(
        "Server-managed conversations do not support nest_handoff_history for handoff "
        "%s -> %s. Disabling nested handoff history and continuing with delta-only input.",
        from_agent.name,
        to_agent.name,
    )


def _mark_handoff_guardrails_pending(
    state: RunState[Any] | None, config: RunConfig, target: Agent[Any]
) -> None:
    # A retry can enable destination checks after the original transfer was recorded.
    if state is not None and config.run_handoff_input_guardrails and target.input_guardrails:
        state._handoff_guardrails_pending = True


def _check_selected_handoff(
    handoffs: Sequence[ToolRunHandoff], run_config: RunConfig
) -> AgentBase[Any] | None:
    """Check a known destination before sibling actions and again before transfer."""
    ref = handoffs[0].handoff._agent_ref if handoffs else None
    target = ref() if ref is not None else None
    if isinstance(target, Agent):
        validate_tool_settings(target, run_config)
    return target


async def execute_handoffs(
    *,
    public_agent: Agent[TContext],
    original_input: str | list[TResponseInputItem],
    pre_step_items: list[RunItem],
    new_step_items: list[RunItem],
    new_response: ModelResponse,
    run_handoffs: list[ToolRunHandoff],
    hooks: RunHooks[TContext],
    context_wrapper: RunContextWrapper[TContext],
    run_config: RunConfig,
    server_manages_conversation: bool = False,
    nest_handoff_history_fn: Callable[..., HandoffInputData] | None = None,
    tool_input_guardrail_results: list[ToolInputGuardrailResult] | None = None,
    tool_output_guardrail_results: list[ToolOutputGuardrailResult] | None = None,
    handoff_output_committer: Callable[[HandoffOutputItem, Agent[Any]], None] | None = None,
    is_resumed: bool = False,
    run_state: RunState[Any] | None = None,
) -> SingleStepResult:
    """Execute a handoff and prepare the next turn for the new agent."""

    def nest_history(
        data: HandoffInputData,
        mapper: Any | None = None,
    ) -> tuple[HandoffInputData, list[NestedHistoryOwnedItem]]:
        if (
            nest_handoff_history_fn is None
            and nest_handoff_history is _DEFAULT_NEST_HANDOFF_HISTORY
        ):
            nested, history_owned_items = _nest_handoff_history_with_provenance(
                data,
                history_mapper=mapper,
            )
            return nested, list(history_owned_items)
        if nest_handoff_history_fn is not None:
            return nest_handoff_history_fn(data, mapper), []
        return nest_handoff_history(data, history_mapper=mapper), []

    multiple_handoffs = len(run_handoffs) > 1
    if multiple_handoffs:
        output_message = "Multiple handoffs detected, ignoring this one."
        new_step_items.extend(
            [
                ToolCallOutputItem(
                    output=output_message,
                    raw_item=ItemHelpers.tool_call_output_item(handoff.tool_call, output_message),
                    agent=public_agent,
                )
                for handoff in run_handoffs[1:]
            ]
        )

    _raise_if_stopped()
    actual_handoff = run_handoffs[0]
    with handoff_span(from_agent=public_agent.name) as span_handoff:
        handoff = actual_handoff.handoff
        target_agent = _check_selected_handoff(run_handoffs, run_config)
        if target_agent is not None:
            register_agent_tool_configuration(target_agent)
        with context_wrapper._mark_tool_invocation_executed(
            actual_handoff.tool_call,
            invocation_role="handoff",
        ):
            try:
                new_agent: Agent[Any] = await handoff.on_invoke_handoff(
                    context_wrapper, actual_handoff.tool_call.arguments
                )
            except Exception as error:
                if handoff.failure_error_function is None or _recovery_stopped():
                    raise
                # A failed invocation is not a transfer. Do not run transfer hooks or filters.
                span_handoff.set_error(SpanError(message="Handoff invocation failed", data={}))
                error_output = handoff.failure_error_function(context_wrapper, error)
                if inspect.isawaitable(error_output):
                    error_output = await error_output
                output_item = ToolCallOutputItem(
                    agent=public_agent,
                    output=error_output,
                    raw_item=ItemHelpers.tool_call_output_item(
                        actual_handoff.tool_call, error_output
                    ),
                )
                new_step_items.append(output_item)
                _register_tool_call_items(context_wrapper, [output_item])
                return SingleStepResult(
                    original_input=original_input,
                    model_response=new_response,
                    pre_step_items=pre_step_items,
                    new_step_items=new_step_items,
                    next_step=NextStepRunAgain(),
                    tool_input_guardrail_results=list(tool_input_guardrail_results or []),
                    tool_output_guardrail_results=list(tool_output_guardrail_results or []),
                )
        # The callback can select a destination or change its settings.
        validate_tool_settings(new_agent, run_config)
        register_agent_tool_configuration(new_agent)
        span_handoff.span_data.to_agent = new_agent.name
        if multiple_handoffs:
            requested_agents = [handoff.handoff.agent_name for handoff in run_handoffs]
            span_handoff.set_error(
                SpanError(
                    message="Multiple handoffs requested",
                    data={
                        "requested_agents": requested_agents,
                    },
                )
            )

        handoff_output = HandoffOutputItem(
            agent=public_agent,
            raw_item=ItemHelpers.tool_call_output_item(
                actual_handoff.tool_call,
                handoff.get_transfer_message(new_agent),
            ),
            source_agent=public_agent,
            target_agent=new_agent,
        )
        new_step_items.append(handoff_output)
        # Resume can publish the destination before transfer hooks and filters finish.
        _mark_handoff_guardrails_pending(run_state, run_config, new_agent)
        if handoff_output_committer is not None:
            _register_tool_call_items(context_wrapper, [handoff_output])
            handoff_output_committer(handoff_output, new_agent)

        try:
            await gather_with_cancel(
                _start_if_active(
                    hooks.on_handoff,
                    context=context_wrapper,
                    from_agent=public_agent,
                    to_agent=new_agent,
                ),
                (
                    _start_if_active(
                        public_agent.hooks.on_handoff,
                        context_wrapper,
                        agent=new_agent,
                        source=public_agent,
                    )
                    if public_agent.hooks is not None
                    else _coro.noop_coroutine()
                ),
            )
        finally:
            input_filter = (
                handoff.input_filter
                if handoff.input_filter is not None
                else run_config.handoff_input_filter
            )
            handoff_nest_setting = handoff.nest_handoff_history
            nest_requested = (
                handoff_nest_setting
                if handoff_nest_setting is not None
                else run_config.nest_handoff_history
            )
            should_nest_history = nest_requested and not server_manages_conversation
            # An approved transfer can already have a receipt when notification fails.
            # Determine which input the destination could actually continue from.
            if (
                handoff_output_committer is not None
                and (resume := _resume_for(run_state)) is not None
            ):
                resume.record_transfer(
                    handoff_output,
                    requires_input_change=input_filter is not None or should_nest_history,
                )

        if server_manages_conversation:
            _check_server_handoff_settings(public_agent, new_agent, input_filter, nest_requested)
        handoff_input_data: HandoffInputData | None = None
        session_step_items: list[RunItem] | None = None
        nested_history_owned_items: list[NestedHistoryOwnedItem] | None = None
        if input_filter is not None or should_nest_history:
            _raise_if_stopped()
            if is_resumed and input_filter is not None:
                # Isolate checkpointed searches only when the transfer reaches the filter.
                # A handled invocation failure needs the original items to order tool outputs.
                for index, item in enumerate(pre_step_items):
                    if isinstance(item, (ToolSearchCallItem, ToolSearchOutputItem)):
                        filtered_item = copy(item)
                        filtered_item.raw_item = deepcopy(item.raw_item)
                        pre_step_items[index] = filtered_item
            handoff_input_data = HandoffInputData(
                input_history=tuple(original_input)
                if isinstance(original_input, list)
                else original_input,
                pre_handoff_items=tuple(pre_step_items),
                new_items=tuple(new_step_items),
                run_context=context_wrapper,
            )

        if input_filter is not None and handoff_input_data is not None:
            filter_name = getattr(input_filter, "__qualname__", repr(input_filter))
            from_agent = getattr(public_agent, "name", public_agent.__class__.__name__)
            to_agent = getattr(new_agent, "name", new_agent.__class__.__name__)
            logger.debug(
                "Filtering handoff inputs with %s for %s -> %s",
                filter_name,
                from_agent,
                to_agent,
            )
            if not callable(input_filter):
                _error_tracing.attach_error_to_span(
                    span_handoff,
                    SpanError(
                        message="Invalid input filter",
                        data={"details": "not callable()"},
                    ),
                )
                raise UserError(f"Invalid input filter: {input_filter}")
            filtered = input_filter(handoff_input_data)
            if inspect.isawaitable(filtered):
                filtered = await filtered
            if not isinstance(filtered, HandoffInputData):
                _error_tracing.attach_error_to_span(
                    span_handoff,
                    SpanError(
                        message="Invalid input filter result",
                        data={"details": "not a HandoffInputData"},
                    ),
                )
                raise UserError(f"Invalid input filter result: {filtered}")

            original_input = (
                filtered.input_history
                if isinstance(filtered.input_history, str)
                else list(filtered.input_history)
            )
            pre_step_items = list(filtered.pre_handoff_items)
            new_step_items = list(filtered.new_items)
            # For custom input filters, keep full new_items for session history and
            # use input_items for model input when provided.
            if filtered.input_items is not None:
                session_step_items = list(filtered.new_items)
                new_step_items = list(filtered.input_items)
            else:
                session_step_items = None
            nested_history_owned_items = list(
                _get_nested_history_owned_items(filtered, source_data=handoff_input_data)
            )
        elif should_nest_history and handoff_input_data is not None:
            nested, nested_history_owned_items = nest_history(
                handoff_input_data,
                run_config.handoff_history_mapper,
            )
            original_input = (
                nested.input_history
                if isinstance(nested.input_history, str)
                else list(nested.input_history)
            )
            pre_step_items = list(nested.pre_handoff_items)
            # Keep full new_items for session history.
            session_step_items = list(nested.new_items)
            # Use input_items (filtered) for model input if available.
            if nested.input_items is not None:
                new_step_items = list(nested.input_items)
            else:
                new_step_items = session_step_items
        else:
            # No filtering or nesting - session_step_items not needed.
            session_step_items = None

        if handoff_output_committer is None and (
            handoff_output in new_step_items
            or (session_step_items is not None and handoff_output in session_step_items)
        ):
            _register_tool_call_items(context_wrapper, [handoff_output])

    return SingleStepResult(
        original_input=original_input,
        model_response=new_response,
        pre_step_items=pre_step_items,
        new_step_items=new_step_items,
        next_step=NextStepHandoff(new_agent),
        tool_input_guardrail_results=list(tool_input_guardrail_results or []),
        tool_output_guardrail_results=list(tool_output_guardrail_results or []),
        session_step_items=session_step_items,
        nested_history_owned_items=nested_history_owned_items,
        handoff_input_filtered=input_filter is not None,
    )


async def check_for_final_output_from_tools(
    agent: Agent[TContext],
    tool_results: list[FunctionToolResult],
    context_wrapper: RunContextWrapper[TContext],
) -> ToolsToFinalOutputResult:
    """Determine if tool results should produce a final output."""
    if not tool_results:
        return NOT_FINAL_OUTPUT

    if agent.tool_use_behavior == "run_llm_again":
        return NOT_FINAL_OUTPUT
    elif agent.tool_use_behavior == "stop_on_first_tool":
        return ToolsToFinalOutputResult(is_final_output=True, final_output=tool_results[0].output)
    elif isinstance(agent.tool_use_behavior, dict):
        names = agent.tool_use_behavior.get("stop_at_tool_names", [])
        for tool_result in tool_results:
            if tool_result.tool.name in names or tool_result.tool.qualified_name in names:
                return ToolsToFinalOutputResult(
                    is_final_output=True, final_output=tool_result.output
                )
        return ToolsToFinalOutputResult(is_final_output=False, final_output=None)
    elif callable(agent.tool_use_behavior):
        _raise_if_stopped()
        # Resume checkpoints belong to approval handling, even after the child finishes.
        callback_results = [
            replace(item, agent_run_result=None)
            if get_agent_tool_resume_state(item.agent_run_result) is not None
            else item
            for item in tool_results
        ]
        result = agent.tool_use_behavior(context_wrapper, callback_results)
        if inspect.isawaitable(result):
            result = await result
        if not isinstance(result, ToolsToFinalOutputResult):
            raise UserError(
                "Agent tool_use_behavior callable must return ToolsToFinalOutputResult."
            )
        return result

    logger.error("Invalid tool_use_behavior: %s", agent.tool_use_behavior)
    raise UserError(f"Invalid tool_use_behavior: {agent.tool_use_behavior}")


def _prepare_snapshot_memo(root: Any, memo: dict[int, Any]) -> None:
    """Prepare children before their parents so a scoped snapshot doesn't need recursion."""
    stack: list[tuple[Any, Iterator[Any]]] = [(None, iter((root,)))]
    while stack:
        parent, children = stack[-1]
        for child in children:
            if id(child) in memo:
                continue
            if type(child) is dict:
                memo[id(child)] = {}
                stack.append((child, iter(child.values())))
                break
            if type(child) is list or type(child) is tuple:
                # Reserve mutable containers before following possible links back to them.
                if type(child) is list:
                    memo[id(child)] = []
                stack.append((child, iter(child)))
                break
        else:
            stack.pop()
            if parent is not None:
                _snapshot_output_value(parent, memo, target=memo.get(id(parent)))


def _snapshot_output_value(
    value: Any, memo: dict[int, Any] | None = None, *, target: Any = None
) -> Any:
    """Detach live tool data without applying JSON conversion or copying opaque values."""
    if memo is None:
        memo = {}
        if _in_run_scope():
            _prepare_snapshot_memo(value, memo)
    identity = id(value)
    if target is None and identity in memo:
        return memo[identity]
    if type(value) is dict:
        mapping: dict[Any, Any] = target if target is not None else {}
        memo[identity] = mapping
        mapping.update((key, _snapshot_output_value(item, memo)) for key, item in value.items())
        return mapping
    if type(value) is list:
        sequence: list[Any] = target if target is not None else []
        memo[identity] = sequence
        sequence.extend(_snapshot_output_value(item, memo) for item in value)
        return sequence
    if type(value) is tuple:
        items = tuple(_snapshot_output_value(item, memo) for item in value)
        # A backlink through a mutable child may already have copied this tuple.
        return memo.setdefault(identity, items)
    if type(value) in (ToolOutputText, ToolOutputImage, ToolOutputFileContent):
        # SDK structured output models contain immutable scalar fields. A shallow
        # model copy preserves the Python type without invoking arbitrary deepcopy hooks.
        memo[identity] = value.model_copy()
        return memo[identity]
    return value


_ToolVerdict = TypeVar("_ToolVerdict", ToolInputGuardrailResult, ToolOutputGuardrailResult)


def _snapshot_tool_guardrail_results(
    results: list[_ToolVerdict],
    prior: list[_ToolVerdict],
    *,
    output_checks: bool = False,
) -> list[_ToolVerdict]:
    """Preserve prior results and detach this batch's published verdicts."""
    scoped = _in_run_scope()
    if not output_checks and not scoped:
        return results
    copy_behavior = _snapshot_output_value if scoped else copy
    snapshots = list(prior)
    for result in results[len(prior) :]:
        output = result.output
        if not scoped or type(output) is ToolGuardrailFunctionOutput:
            output = replace(
                output,
                output_info=_snapshot_output_value(output.output_info),
                behavior=copy_behavior(output.behavior),
            )
        snapshots.append(replace(result, output=output))
    return snapshots


def _snapshot_tool_outputs(items: list[RunItem], live_outputs: list[RunItem]) -> list[RunItem]:
    """Detach failed-run replay data from finalizers that may still be running."""
    # A scoped retry may only have this live value. Preserve opaque application types.
    copy_payload = _snapshot_output_value if _in_run_scope() else deepcopy
    live_output_ids = {id(item) for item in live_outputs}
    snapshots: list[RunItem] = []
    for item in items:
        if isinstance(item, ToolCallOutputItem) and id(item) in live_output_ids:
            # Preserve occurrence markers and the live Python output type, which
            # recovery reads independently of the model-facing raw_item.
            snapshot = copy(item)
            snapshot.raw_item = copy_payload(item.raw_item)
            snapshot.custom_data = copy_payload(item.custom_data)
            snapshot.output = _snapshot_output_value(item.output)
            snapshots.append(snapshot)
        else:
            snapshots.append(item)
    return snapshots


class _ToolOutputCommitter:
    """Checkpoint accepted tool outputs and their checks.

    At cutoff, scoped runs copy plain containers and SDK output models.

    Opaque application values retain their identity. Hooks should edit their own copies.
    """

    def __init__(
        self,
        commit: Callable[[_ToolOutputCommitter, RunItem], None],
        state: RunState[Any] | None,
        *,
        ledger: RunContextWrapper | None = None,
    ) -> None:
        self._commit: Callable[[_ToolOutputCommitter, RunItem], None] | None = commit
        self._ledger = ledger
        if state is not None and (plan := _resume_plan_for(state)) is not None:
            if ledger is None:
                self._ledger = state._context
            plan.checkpoint_checks = self.checkpoint_checks
        self.input_checks: list[ToolInputGuardrailResult] = []
        self.output_checks: list[ToolOutputGuardrailResult] = []
        self._prior_input = list(state._tool_input_guardrail_results) if state is not None else []
        self._prior_output = list(state._tool_output_guardrail_results) if state is not None else []

    def __call__(self, item: RunItem) -> None:
        if self._commit is not None:
            self._commit(self, item)
            if self._ledger is not None:
                _register_tool_call_items(self._ledger, [item])

    def formatted(self, item: RunItem) -> None:
        """A resumed rejection is reversible until a formatter runs for that invocation."""
        key = tool_output_identity(item.raw_item)
        if key is None or self._ledger is None:
            return
        kind, call_id = key
        record = self._ledger._tool_invocations.get(call_id)
        if record is not None and record.invocation_type == kind and record.executed:
            self(item)

    def checkpoint_checks(self, state: RunState[Any], response: ProcessedResponse) -> bool:
        if self._commit is None:
            return False
        if self.output_checks and response.tool_output_guardrail_result_start is None:
            response.tool_output_guardrail_result_start = len(self._prior_output)
        state._tool_input_guardrail_results = self._prior_input + self.input_checks
        state._tool_output_guardrail_results = self._prior_output + self.output_checks
        return True

    def close(
        self,
        state: RunState[Any] | None,
        live_outputs: list[RunItem],
        *,
        for_client_replay: bool,
        publish_partial: Callable[[], None] | None = None,
    ) -> None:
        self._commit = None
        try:
            if state is not None and (for_client_replay or _in_run_scope()):
                self._snapshot(state, live_outputs)
            if publish_partial is not None:
                publish_partial()
        finally:
            # Cancelling an awaited future can immediately release a callback's buffer.
            _close_tool_results()

    def _snapshot(self, state: RunState[Any], live_outputs: list[RunItem]) -> None:
        state._generated_items = _snapshot_tool_outputs(state._generated_items, live_outputs)
        state._tool_input_guardrail_results = _snapshot_tool_guardrail_results(
            state._tool_input_guardrail_results, self._prior_input
        )
        state._tool_output_guardrail_results = _snapshot_tool_guardrail_results(
            state._tool_output_guardrail_results,
            self._prior_output,
            output_checks=True,
        )


def _completed_tool_step_items(
    pre_step_items: list[RunItem], model_items: list[RunItem], outputs: list[RunItem]
) -> list[RunItem]:
    """Keep accepted call/output pairs in model order and their preceding reasoning."""
    outputs_by_call_id = {extract_tool_call_id(item.raw_item): item for item in outputs}
    accepted_output_ids = {id(item) for item in outputs_by_call_id.values()}
    model_output_ids = {id(item) for item in model_items if isinstance(item, ToolCallOutputItem)}
    retained: list[RunItem] = []
    ordered_outputs: list[RunItem] = []
    reasoning: list[RunItem] = []
    for item in model_items:
        if isinstance(item, ReasoningItem):
            reasoning.append(item)
            continue
        if (
            isinstance(item, ProviderItem) and _persistent_reasoning.is_timing_record(item.raw_item)
        ) or (
            isinstance(item, (ToolSearchCallItem, ToolSearchOutputItem))
            and get_mapping_or_attr(item.raw_item, "execution") == "server"
            and get_mapping_or_attr(item.raw_item, "status") == "completed"
        ):
            retained.extend(reasoning)
            retained.append(item)
        elif isinstance(item, ToolCallOutputItem) and id(item) in accepted_output_ids:
            retained.extend(reasoning)
            retained.append(item)
        elif isinstance(item, ToolCallItem):
            output = outputs_by_call_id.get(extract_tool_call_id(item.raw_item))
            provider_completed = (
                isinstance(
                    item.raw_item,
                    (
                        ResponseFileSearchToolCall,
                        ResponseFunctionWebSearch,
                        ResponseCodeInterpreterToolCall,
                        ImageGenerationCall,
                        McpCall,
                    ),
                )
                and item.raw_item.status == "completed"
            )
            if output is not None or provider_completed or isinstance(item.raw_item, Program):
                retained.extend(reasoning)
                retained.append(item)
                if output is not None and id(output) not in model_output_ids:
                    ordered_outputs.append(output)
        # Reasoning belongs to the next model item, even when that item is omitted.
        reasoning.clear()
    candidates = [*retained, *ordered_outputs]
    inputs = [item.to_input_item() for item in candidates]
    prior_inputs = [
        payload for item in pre_step_items if (payload := run_item_to_input_item(item)) is not None
    ]
    replayable_inputs = {
        id(item)
        for item in drop_orphan_function_calls(
            [*prior_inputs, *inputs],
            output_pruning_indexes=set(range(len(prior_inputs), len(prior_inputs) + len(inputs))),
        )
    }
    return [
        item
        for item, payload in zip(candidates, inputs, strict=True)
        if id(payload) in replayable_inputs
    ]


def _has_local_renewal(state: RunState[Any]) -> bool:
    step = state._current_step
    return isinstance(step, NextStepRunAgain) and step.renewal_input_id is not None


def _retain_renewal_response(
    state: RunState[Any] | None,
    response: ModelResponse,
    processed: ProcessedResponse,
    *,
    hooks_started: bool = True,
) -> bool:
    """Recover a validated local renewal after queue settlement or an end hook fails."""
    if state is None or not _has_local_renewal(state):
        return False
    state._model_responses = [*state._model_responses, response]
    state._last_processed_response = processed
    state._current_step = NextStepInterruption(
        interruptions=list(processed.interruptions),
        response_accepted=True,
        llm_end_hooks_started=hooks_started,
    )
    state._clear_generated_items_last_processed_marker()
    return True


async def execute_tools_and_side_effects(
    *,
    bindings: AgentBindings[TContext],
    original_input: str | list[TResponseInputItem],
    pre_step_items: list[RunItem],
    new_response: ModelResponse,
    processed_response: ProcessedResponse,
    output_schema: AgentOutputSchemaBase | None,
    hooks: RunHooks[TContext],
    context_wrapper: RunContextWrapper[TContext],
    run_config: RunConfig,
    error_handlers: RunErrorHandlers[TContext] | None = None,
    server_manages_conversation: bool = False,
    precomputed_skipped_raw_item_ids: set[int] | None = None,
    run_state: RunState[Any] | None = None,
    on_uncommitted_tool_error: Callable[[ModelResponse, ProcessedResponse | None], bool]
    | None = None,
    on_tool_execution_error: Callable[[SingleStepResult], None] | None = None,
    on_tool_error_selected: Callable[[], None] | None = None,
) -> SingleStepResult:
    """Run one turn of the loop, coordinating tools, approvals, guardrails, and handoffs."""
    public_agent = bindings.public_agent

    execute_final_output_call = execute_final_output
    execute_handoffs_call = execute_handoffs

    pre_step_items = list(pre_step_items)
    _register_tool_call_items(
        context_wrapper,
        pre_step_items,
        validate_invocations=False,
    )
    skipped_raw_item_ids = (
        precomputed_skipped_raw_item_ids
        if precomputed_skipped_raw_item_ids is not None
        else _dedupe_processed_response_invocations(
            processed_response,
            context_wrapper=context_wrapper,
            existing_items=pre_step_items,
        )
    )
    _register_tool_call_items(context_wrapper, processed_response.new_items)
    _validate_unresolved_function_calls(
        context_wrapper,
        processed_response.function_tools_not_found,
    )
    approval_items_by_call_id = index_approval_items_by_call_id(pre_step_items)

    # Response hooks can change a child's settings before approval policies run.
    if processed_response.has_tools_or_approvals_to_run():
        validate_tool_settings(public_agent, run_config, bindings.model_settings_overrides)
    _check_selected_handoff(processed_response.handoffs, run_config)
    # A read earlier in this batch must not make an ineligible call eligible for approval.
    if processed_response.functions and (skills := public_agent._skill_plan.skills):
        for run in processed_response.functions:
            if run.function_tool is skills.script_tool:
                call_id = run.tool_call.call_id
                skills.bind_script_selection(
                    call_id, processed_response.skill_script_selections.get(call_id)
                )
    plan = _build_plan_for_fresh_turn(
        processed_response=processed_response,
        agent=public_agent,
        context_wrapper=context_wrapper,
        approval_items_by_call_id=approval_items_by_call_id,
    )

    def _accepted_response_checkpoint() -> RunState[Any] | None:
        return (
            run_state
            if run_state is not None
            and isinstance(run_state._current_step, NextStepInterruption)
            and run_state._current_step.response_accepted
            else None
        )

    retained_plan = _resume_plan_for(_accepted_response_checkpoint())
    if retained_plan is not None and retained_plan.retained_prefix:
        new_step_items = list(processed_response.new_items)
    else:
        new_step_items = _dedupe_tool_call_items(
            existing_items=pre_step_items,
            new_items=processed_response.new_items,
            skipped_raw_item_ids=skipped_raw_item_ids,
        )

    committed_outputs: list[RunItem] = []
    provider_outputs: list[RunItem] = [
        item
        for item in new_step_items
        if isinstance(item, ToolCallOutputItem)
        and get_mapping_or_attr(item.raw_item, "status") == "completed"
    ]

    def _commit_accepted_response_tool_output(batch: _ToolOutputCommitter, item: RunItem) -> None:
        committed_outputs.append(item)
        if (accepted_state := _accepted_response_checkpoint()) is not None:
            if item not in accepted_state._generated_items:
                accepted_state._generated_items.append(item)
            batch.checkpoint_checks(accepted_state, processed_response)

    def _publish_completed_tools() -> None:
        # Server-managed continuation retains its separate recovery path.
        if (
            on_tool_execution_error is not None
            and not server_manages_conversation
            and not _should_defer_interrupted_session_items(public_agent, run_config)
        ):
            retained_items = _snapshot_tool_outputs(
                _completed_tool_step_items(
                    pre_step_items, new_step_items, provider_outputs + committed_outputs
                ),
                committed_outputs,
            )
            if retained_items:
                on_tool_execution_error(
                    SingleStepResult(
                        original_input=original_input,
                        model_response=new_response,
                        pre_step_items=pre_step_items,
                        new_step_items=retained_items,
                        next_step=NextStepRunAgain(),
                        tool_input_guardrail_results=_snapshot_tool_guardrail_results(
                            committer.input_checks, []
                        ),
                        tool_output_guardrail_results=_snapshot_tool_guardrail_results(
                            committer.output_checks, [], output_checks=True
                        ),
                    )
                )

    committer = _ToolOutputCommitter(_commit_accepted_response_tool_output, run_state)
    try:
        (
            function_results,
            tool_input_guardrail_results,
            tool_output_guardrail_results,
            computer_results,
            custom_tool_results,
            shell_results,
            apply_patch_results,
            local_shell_results,
        ) = await _execute_tool_plan(
            plan=plan,
            # A fully deferred server response is retained only after a tool error.
            retryable=_accepted_response_checkpoint() is not None
            or on_uncommitted_tool_error is not None,
            bindings=bindings,
            hooks=hooks,
            context_wrapper=context_wrapper,
            run_config=run_config,
            tool_output_committer=committer,
            on_tool_error_selected=on_tool_error_selected,
            tool_input_guardrail_results=committer.input_checks,
            tool_output_guardrail_results=committer.output_checks,
        )
    except BaseException as error:
        save_partial_history = (
            _is_tool_local_cancellation(error)
            if issubclass(type(error), asyncio.CancelledError)
            else issubclass(type(error), Exception)
        )
        if (
            save_partial_history
            and on_uncommitted_tool_error is not None
            and on_uncommitted_tool_error(new_response, processed_response)
            and (accepted := _accepted_response_checkpoint()) is not None
        ):
            accepted._generated_items.extend(committed_outputs)
            committer.checkpoint_checks(accepted, processed_response)
        if save_partial_history or _in_run_scope():
            committer.close(
                _accepted_response_checkpoint(),
                committed_outputs,
                for_client_replay=False,
                publish_partial=_publish_completed_tools if save_partial_history else None,
            )
        raise

    new_step_items.extend(
        _build_tool_result_items(
            function_results=function_results,
            computer_results=computer_results,
            custom_tool_results=custom_tool_results,
            shell_results=shell_results,
            apply_patch_results=apply_patch_results,
            local_shell_results=local_shell_results,
        )
    )

    def append_answer(item: RunItem) -> None:
        if retained_plan is not None:
            committer(item)
        new_step_items.append(item)

    new_step_items.extend(
        await _build_tool_not_found_output_items(
            agent=public_agent,
            calls=processed_response.function_tools_not_found,
            context_wrapper=context_wrapper,
            run_config=run_config,
            commit=committer if retained_plan is not None else None,
        )
    )

    interruptions = _collect_tool_interruptions(
        function_results=function_results,
        custom_tool_results=custom_tool_results,
        shell_results=shell_results,
        apply_patch_results=apply_patch_results,
    )
    for item in plan.approved_mcp_responses:
        append_answer(item)
    if plan.pending_interruptions:
        interruptions.extend(plan.pending_interruptions)
        new_step_items.extend(plan.pending_interruptions)

    _register_tool_call_items(context_wrapper, new_step_items)

    processed_response.interruptions = interruptions

    if interruptions:
        return SingleStepResult(
            original_input=original_input,
            model_response=new_response,
            pre_step_items=pre_step_items,
            new_step_items=new_step_items,
            next_step=NextStepInterruption(interruptions=interruptions),
            tool_input_guardrail_results=tool_input_guardrail_results,
            tool_output_guardrail_results=tool_output_guardrail_results,
            processed_response=processed_response,
        )

    finalizing_answer = False
    try:
        await _append_mcp_callback_results(
            agent=public_agent,
            requests=plan.mcp_requests_with_callback,
            context_wrapper=context_wrapper,
            append_item=append_answer,
            validate_settings=lambda: validate_tool_settings(
                public_agent, run_config, bindings.model_settings_overrides
            ),
        )
        _register_tool_call_items(context_wrapper, new_step_items)

        if run_handoffs := processed_response.handoffs:

            def _commit_accepted_handoff(_item: HandoffOutputItem, _agent: Agent[Any]) -> None:
                # The notification can fail after the destination and all sibling replies are ready.
                if run_state is not None:
                    run_state._generated_items = [*pre_step_items, *new_step_items]
                    _register_tool_call_items(context_wrapper, new_step_items)

            return await execute_handoffs_call(
                public_agent=public_agent,
                original_input=original_input,
                pre_step_items=pre_step_items,
                new_step_items=new_step_items,
                new_response=new_response,
                run_handoffs=run_handoffs,
                run_state=run_state,
                handoff_output_committer=_commit_accepted_handoff
                if retained_plan is not None
                else None,
                hooks=hooks,
                context_wrapper=context_wrapper,
                run_config=run_config,
                server_manages_conversation=server_manages_conversation,
                tool_input_guardrail_results=tool_input_guardrail_results,
                tool_output_guardrail_results=tool_output_guardrail_results,
            )
        tool_final_output = await _maybe_finalize_from_tool_results(
            public_agent=public_agent,
            original_input=original_input,
            new_response=new_response,
            pre_step_items=pre_step_items,
            new_step_items=new_step_items,
            function_results=function_results,
            hooks=hooks,
            context_wrapper=context_wrapper,
            tool_input_guardrail_results=tool_input_guardrail_results,
            tool_output_guardrail_results=tool_output_guardrail_results,
        )
        if tool_final_output is not None:
            return tool_final_output
        message_items = [item for item in new_step_items if isinstance(item, MessageOutputItem)]
        refusal = ItemHelpers.extract_refusal(message_items[-1].raw_item) if message_items else None
        potential_final_output_text = (
            ItemHelpers.extract_text(message_items[-1].raw_item) if message_items else None
        )

        # A provider can request another model turn even after a text message.
        # Refusals and explicit tool stopping policies still take priority.
        if not processed_response.has_tools_or_approvals_to_run() and (
            new_response.end_turn is not False or refusal
        ):
            has_tool_activity_without_message = not message_items and bool(
                processed_response.tools_used or skipped_raw_item_ids
            )
            if not has_tool_activity_without_message:
                if refusal:
                    refusal_error = ModelRefusalError(refusal)
                    run_error_data = build_run_error_data(
                        input=original_input,
                        new_items=pre_step_items + new_step_items,
                        raw_responses=[new_response],
                        last_agent=public_agent,
                    )
                    handler_result = await resolve_run_error_handler_result(
                        error_handlers=error_handlers,
                        error_kind="model_refusal",
                        error=refusal_error,
                        context_wrapper=context_wrapper,
                        run_data=run_error_data,
                    )
                    if handler_result is None:
                        raise refusal_error

                    final_output = validate_handler_final_output(
                        public_agent, handler_result.final_output
                    )
                    if handler_result.include_in_history:
                        output_text = format_final_output_text(public_agent, final_output)
                        new_step_items.append(create_message_output_item(public_agent, output_text))
                    finalizing_answer = True
                    return await execute_final_output_call(
                        public_agent=public_agent,
                        original_input=original_input,
                        new_response=new_response,
                        pre_step_items=pre_step_items,
                        new_step_items=new_step_items,
                        final_output=final_output,
                        hooks=hooks,
                        context_wrapper=context_wrapper,
                        tool_input_guardrail_results=tool_input_guardrail_results,
                        tool_output_guardrail_results=tool_output_guardrail_results,
                    )
                if output_schema is not None:
                    _raise_if_stopped()
                if output_schema is not None and not output_schema.is_plain_text():
                    accepts_followup = False
                    if potential_final_output_text:
                        validation_error: ModelBehaviorError | None = None
                        try:
                            final_output = output_schema.validate_json(potential_final_output_text)
                            accepts_followup = True
                        except ModelBehaviorError as error:
                            if _is_error_data_redacted(error):
                                validation_error = error
                            else:
                                resolved_handler_output = await _resolve_invalid_final_output(
                                    error_handlers=error_handlers,
                                    error=error,
                                    public_agent=public_agent,
                                    original_input=original_input,
                                    new_response=new_response,
                                    new_items=pre_step_items + new_step_items,
                                    context_wrapper=context_wrapper,
                                )
                                if resolved_handler_output is None:
                                    raise
                                final_output, message_item = resolved_handler_output
                                if message_item is not None:
                                    new_step_items.append(message_item)

                        if validation_error is not None:
                            resolved_handler_output = await _resolve_invalid_final_output(
                                error_handlers=error_handlers,
                                error=validation_error,
                                public_agent=public_agent,
                                original_input=original_input,
                                new_response=new_response,
                                new_items=pre_step_items + new_step_items,
                                context_wrapper=context_wrapper,
                            )
                            if resolved_handler_output is None:
                                raise validation_error
                            final_output, message_item = resolved_handler_output
                            if message_item is not None:
                                new_step_items.append(message_item)
                    else:
                        resolved_handler_output = await _resolve_invalid_final_output(
                            error_handlers=error_handlers,
                            error=ModelBehaviorError(
                                "Model returned no final output for the structured output type."
                            ),
                            public_agent=public_agent,
                            original_input=original_input,
                            new_response=new_response,
                            new_items=pre_step_items + new_step_items,
                            context_wrapper=context_wrapper,
                        )
                        if resolved_handler_output is None:
                            return SingleStepResult(
                                original_input=original_input,
                                model_response=new_response,
                                pre_step_items=pre_step_items,
                                new_step_items=new_step_items,
                                next_step=NextStepRunAgain(),
                                tool_input_guardrail_results=tool_input_guardrail_results,
                                tool_output_guardrail_results=tool_output_guardrail_results,
                            )
                        final_output, message_item = resolved_handler_output
                        if message_item is not None:
                            new_step_items.append(message_item)

                else:
                    final_output = potential_final_output_text or ""
                    accepts_followup = True
                finalizing_answer = True
                return await execute_final_output_call(
                    public_agent=public_agent,
                    original_input=original_input,
                    new_response=new_response,
                    pre_step_items=pre_step_items,
                    new_step_items=new_step_items,
                    final_output=final_output,
                    accepts_followup=accepts_followup,
                    hooks=hooks,
                    context_wrapper=context_wrapper,
                    tool_input_guardrail_results=tool_input_guardrail_results,
                    tool_output_guardrail_results=tool_output_guardrail_results,
                )

    except (Exception, asyncio.CancelledError) as error:
        # Preserve the complete answer if finalization failed before any local work.
        if (
            finalizing_answer
            and not processed_response.has_tools_or_approvals_to_run()
            and _retain_renewal_response(run_state, new_response, processed_response)
        ):
            raise
        if not isinstance(error, asyncio.CancelledError):
            _publish_completed_tools()
        raise

    return SingleStepResult(
        original_input=original_input,
        model_response=new_response,
        pre_step_items=pre_step_items,
        new_step_items=new_step_items,
        next_step=NextStepRunAgain(),
        tool_input_guardrail_results=tool_input_guardrail_results,
        tool_output_guardrail_results=tool_output_guardrail_results,
    )


def _collect_program_parent_state(
    items: Sequence[Any],
    *,
    server_manages_conversation: bool = False,
) -> tuple[set[str], set[str]]:
    """Collect retained program parents and completed program outputs."""
    program_call_ids: set[str] = set()
    completed_program_call_ids: set[str] = set()
    for item in items:
        raw_item = getattr(item, "raw_item", item)
        item_type = get_mapping_or_attr(raw_item, "type")
        call_id = get_mapping_or_attr(raw_item, "call_id")
        if not isinstance(call_id, str) or not call_id:
            call_id = None
        if item_type == "program" and call_id is not None:
            program_call_ids.add(call_id)
        elif item_type == "program_output" and call_id is not None:
            if server_manages_conversation:
                program_call_ids.add(call_id)
            if get_mapping_or_attr(raw_item, "status") == "completed":
                completed_program_call_ids.add(call_id)
        if server_manages_conversation:
            caller = get_mapping_or_attr(raw_item, "caller")
            caller_id = get_mapping_or_attr(caller, "caller_id")
            if (
                get_mapping_or_attr(caller, "type") == "program"
                and isinstance(caller_id, str)
                and caller_id
            ):
                program_call_ids.add(caller_id)
    return program_call_ids, completed_program_call_ids


def _checkpoint_step(
    original_input: str | list[TResponseInputItem],
    pre_step_items: list[RunItem],
    response: ModelResponse,
    processed: ProcessedResponse,
) -> SingleStepResult:
    """Keep a provider pause distinct from final text, including after a failed callback."""
    if processed.has_tools_or_approvals_to_run() or processed.has_interruptions():
        raise ModelBehaviorError("Cannot checkpoint a response with pending actions")
    return SingleStepResult(
        original_input=original_input,
        model_response=response,
        pre_step_items=list(pre_step_items),
        new_step_items=list(processed.new_items),
        next_step=NextStepRunAgain(checkpoint_reason=response.checkpoint_reason),
        tool_input_guardrail_results=[],
        tool_output_guardrail_results=[],
        processed_response=processed,
    )


def _history_before_replayed_completions(
    items: list[RunItem], replayed: Sequence[Any]
) -> list[RunItem]:
    """Exclude one retained copy of each program completion being classified again."""

    # Provider item IDs survive serialization even in checkpoints without response ownership.
    def completion_key(raw: Any) -> tuple[str, str] | None:
        if (
            get_mapping_or_attr(raw, "type") == "program_output"
            and get_mapping_or_attr(raw, "status") == "completed"
        ):
            item_id = get_mapping_or_attr(raw, "id")
            call_id = get_mapping_or_attr(raw, "call_id")
            if isinstance(item_id, str) and isinstance(call_id, str):
                return item_id, call_id
        return None

    pending = {key for output in replayed if (key := completion_key(output)) is not None}
    if not pending:
        return items

    history = []
    for item in items:
        key = completion_key(item.raw_item)
        if key is not None and key in pending:
            pending.remove(key)
        else:
            history.append(item)
    return history


class _ResponseHistory:
    """The facts from preceding items needed to classify one response."""

    def __init__(
        self,
        existing_items: Sequence[RunItem],
        server_managed_input_items: Sequence[Any],
        *,
        server_manages_conversation: bool,
    ) -> None:
        self.mcp_tools = collect_mcp_list_tools_metadata(existing_items)
        self.program_ids, self.completed_program_ids = _collect_program_parent_state(
            [*server_managed_input_items, *existing_items],
            server_manages_conversation=server_manages_conversation,
        )


async def resolve_interrupted_turn(
    *,
    tool_use_tracker: AgentToolUseTracker | None = None,
    bindings: AgentBindings[TContext],
    original_input: str | list[TResponseInputItem],
    original_pre_step_items: list[RunItem],
    new_response: ModelResponse,
    processed_response: ProcessedResponse,
    hooks: RunHooks[TContext],
    context_wrapper: RunContextWrapper[TContext],
    run_config: RunConfig,
    server_manages_conversation: bool = False,
    run_state: RunState | None = None,
    error_handlers: RunErrorHandlers[TContext] | None = None,
    nest_handoff_history_fn: Callable[..., HandoffInputData] | None = None,
    agent_span: Span[AgentSpanData] | None = None,
    on_tool_error_selected: Callable[[], None] | None = None,
) -> SingleStepResult:
    """Continue an approval or finish processing a response accepted by the server."""
    # A saved approval can resume without reclassifying the original response.
    for index, item in enumerate(processed_response.new_items):
        if isinstance(item, ProviderItem):
            validate_provider_item(
                cast(TResponseInputItem, item.raw_item),
                processed_response.new_items[index - 1].raw_item if index else None,
                new_response._updated_effort,
            )

    public_agent = bindings.public_agent
    execution_agent = bindings.execution_agent
    output_index = _build_tool_output_index(original_pre_step_items)
    response_boundary = _current_response_boundary((), processed_response, run_state)
    generated_output_start = response_boundary.generated_output_start
    session_output_start = response_boundary.session_output_start

    current_step = run_state._current_step if run_state is not None else None
    if (
        isinstance(current_step, NextStepInterruption)
        and current_step.response_accepted
        and generated_output_start is None
        and run_state is not None
    ):
        # A later turn may have no newly staged input. Match only the trailing outputs
        # committed for this accepted response before a callback failed.
        calls = {
            key
            for item in processed_response.new_items
            if (key := tool_invocation_call_id(item.raw_item)) is not None
        }
        start = len(original_pre_step_items)
        while start:
            previous = original_pre_step_items[start - 1]
            if (
                not isinstance(previous, ToolCallOutputItem)
                or tool_output_identity(previous.raw_item) not in calls
            ):
                break
            start -= 1
        generated_output_start = start
        session_output_start = len(run_state._session_items)

    recovered_items = (
        response_boundary.pending_items(
            original_pre_step_items, run_state._session_items[session_output_start:]
        )
        if run_state is not None and session_output_start is not None
        else []
    )

    # Accepted outputs can outlive a failing callback without having reached public
    # history. Recover only this response's locally appended outputs, not provider
    # items in its immutable prefix or history omitted by an earlier input filter.
    if (
        not response_boundary.proven
        and run_state is not None
        and generated_output_start is not None
        and session_output_start is not None
    ):
        public_outputs = {
            tool_output_identity(item.raw_item)
            for item in run_state._session_items[session_output_start:]
            if isinstance(item, ToolCallOutputItem)
        }
        recovered_items = [
            item
            for item in original_pre_step_items[generated_output_start:]
            if isinstance(item, ToolCallOutputItem)
            and tool_output_identity(item.raw_item) not in public_outputs
        ]

    if (transfer := processed_response._prepared_transfer) is not None:
        _mark_handoff_guardrails_pending(run_state, run_config, transfer.target_agent)
        # Preparation is known even for older inputs whose publication
        # frontier isn't provable. Keep their released rich history in that case.
        moving = {id(item) for item in recovered_items}
        return SingleStepResult(
            original_input=original_input,
            model_response=new_response,
            pre_step_items=[
                item
                for item in original_pre_step_items
                if id(item) not in moving and not isinstance(item, ToolApprovalItem)
            ],
            new_step_items=recovered_items,
            processed_response=processed_response,
            next_step=NextStepHandoff(transfer.target_agent),
            tool_input_guardrail_results=[],
            tool_output_guardrail_results=[],
        )

    if (
        isinstance(current_step, NextStepInterruption)
        and current_step.response_accepted
        and not current_step.llm_end_hooks_started
    ):
        current_step.llm_end_hooks_started = True
        await gather_with_cancel(
            (
                public_agent.hooks.on_llm_end(context_wrapper, public_agent, new_response)
                if public_agent.hooks is not None
                else _coro.noop_coroutine()
            ),
            hooks.on_llm_end(context_wrapper, public_agent, new_response),
        )

    if new_response.checkpoint_reason:
        return _checkpoint_step(
            original_input, original_pre_step_items, new_response, processed_response
        )

    if (
        isinstance(current_step, NextStepInterruption)
        and current_step.response_accepted
        and not recovered_items
        and not any(
            get_mapping_or_attr(output, "type") == "custom_tool_call"
            and (
                (call_id := extract_tool_call_id(output)) is None
                or ("custom_tool_call_output", call_id) not in output_index
            )
            for output in new_response._ordered_output()
        )
        and not processed_response.has_tools_or_approvals_to_run()
    ):
        return await execute_tools_and_side_effects(
            bindings=bindings,
            original_input=original_input,
            pre_step_items=original_pre_step_items,
            new_response=new_response,
            processed_response=processed_response,
            output_schema=get_output_schema(execution_agent),
            hooks=hooks,
            context_wrapper=context_wrapper,
            run_config=run_config,
            error_handlers=error_handlers,
            server_manages_conversation=server_manages_conversation,
            run_state=run_state,
        )

    execute_handoffs_call = execute_handoffs

    _register_tool_call_items(
        context_wrapper,
        original_pre_step_items,
        validate_invocations=False,
    )

    def _pending_approvals_from_state() -> list[ToolApprovalItem]:
        if (
            run_state is not None
            and hasattr(run_state, "_current_step")
            and isinstance(run_state._current_step, NextStepInterruption)
        ):
            return [
                item
                for item in run_state._current_step.interruptions
                if isinstance(item, ToolApprovalItem)
            ]
        return [item for item in original_pre_step_items if isinstance(item, ToolApprovalItem)]

    def _keep_refusal(item: ToolCallOutputItem) -> ToolCallOutputItem:
        return _commit_tool_refusal(item, committer.formatted)

    async def _record_function_rejection(
        call_id: str | None,
        tool_call: ResponseFunctionToolCall,
        function_tool: FunctionTool,
    ) -> None:
        if isinstance(call_id, str) and call_id in rejected_function_call_ids:
            return
        approval_record = (
            function_approval_items_by_call_id.get(call_id)
            or approval_items_by_call_id.get(call_id)
            if call_id
            else None
        )
        rejection_message = REJECTION_MESSAGE
        if call_id:
            tool_namespace = get_tool_call_namespace(tool_call)
            rejection_message = await resolve_approval_rejection_message(
                context_wrapper=context_wrapper,
                run_config=run_config,
                tool_call=tool_call,
                tool_type="function",
                tool_name=get_tool_call_trace_name(tool_call) or function_tool.name,
                call_id=call_id,
                tool_namespace=tool_namespace,
                tool_lookup_key=get_function_tool_lookup_key_for_tool(function_tool),
                existing_pending=approval_record
                or ToolApprovalItem(
                    agent=public_agent,
                    raw_item=tool_call,
                    tool_name=function_tool.name,
                    tool_namespace=tool_namespace,
                    tool_lookup_key=get_function_tool_lookup_key_for_tool(function_tool),
                ),
            )
        rejected_function_outputs.append(
            _keep_refusal(
                function_rejection_item(
                    public_agent,
                    tool_call,
                    rejection_message=rejection_message,
                    output_json_schema=function_tool.output_json_schema,
                    scope_id=tool_state_scope_id,
                    tool_origin=(
                        approval_record.tool_origin
                        if approval_record is not None
                        else get_function_tool_origin(function_tool)
                    ),
                )
            )
        )
        if isinstance(call_id, str):
            rejected_function_call_ids.add(call_id)

    async def _function_requires_approval(run: ToolRunFunction) -> FunctionToolApproval:
        call_id = run.tool_call.call_id
        pending = FunctionToolApproval(
            "require_approval",
            run.function_tool,
            run.function_tool.on_invoke_tool,
            run.tool_call.arguments,
        )
        if call_id and call_id in approval_items_by_call_id:
            return pending

        try:
            return await function_needs_approval(
                run.function_tool,
                context_wrapper,
                run.tool_call,
            )
        except UserError:
            raise
        except Exception:
            if has_mcp_approval_policy(run.function_tool._mcp_tool_binding):
                raise
            return pending

    try:
        context_wrapper.turn_input = ItemHelpers.input_to_new_input_list(original_input)
    except Exception:
        context_wrapper.turn_input = []

    pending_approval_items = _pending_approvals_from_state()

    def _allow_legacy_name_agent_match() -> bool:
        schema_version = getattr(run_state, "_schema_version", None)
        if not isinstance(schema_version, str):
            return False
        try:
            version_parts = tuple(int(part) for part in schema_version.split("."))
        except ValueError:
            return False
        # Schema 1.6 and earlier only serialized approval owners by agent name. With duplicate-name
        # agents, deserialization can legitimately resolve the approval to a sibling instance, so
        # resume must accept a same-name match for those legacy snapshots. Schema 1.7+ persists
        # duplicate-name identities, so newer snapshots should continue requiring object identity.
        return version_parts < (1, 7)

    allow_legacy_name_agent_match = _allow_legacy_name_agent_match()

    def _approval_matches_agent(approval: ToolApprovalItem) -> bool:
        approval_agent = approval.agent
        if approval_agent is None:
            return False
        if approval_agent is public_agent:
            return True
        return allow_legacy_name_agent_match and approval_agent.name == public_agent.name

    approval_items_by_call_id = index_approval_items_by_call_id(
        [item for item in pending_approval_items if _approval_matches_agent(item)]
    )
    retained_plan = _resume_plan_for(run_state)
    if retained_plan is not None:
        retained_plan.local_requests.update(approval_items_by_call_id)
    tool_state_scope_id = get_agent_tool_state_scope(context_wrapper)

    rejected_function_outputs: list[RunItem] = []
    rejected_function_call_ids: set[str] = set()
    rerun_function_call_ids: set[str] = set()
    pending_interruptions: list[ToolApprovalItem] = []
    pending_interruption_keys: set[str | int | ToolApprovalItem] = set()
    carried_nested_interruptions: dict[ToolApprovalItem, _NestedApprovalOwner] = {}
    stable_function_approval_sources: dict[int, ToolApprovalItem] = {}

    def _has_output_item(call_id: str, expected_type: str) -> bool:
        return (expected_type, call_id) in output_index

    def _shell_call_id_from_run(run: ToolRunShellCall) -> str:
        return extract_shell_call_id(run.tool_call)

    def _apply_patch_call_id_from_run(run: ToolRunApplyPatchCall) -> str:
        return extract_apply_patch_call_id(run.tool_call)

    def _custom_call_id_from_run(run: ToolRunCustom) -> str:
        call_id = extract_tool_call_id(run.tool_call)
        if not call_id:
            raise ModelBehaviorError("Custom tool call is missing call_id.")
        return call_id

    def _computer_call_id_from_run(run: ToolRunComputerAction) -> str:
        call_id = extract_tool_call_id(run.tool_call)
        if not call_id:
            raise ModelBehaviorError("Computer action is missing call_id.")
        return call_id

    def _shell_tool_name(run: ToolRunShellCall) -> str:
        return run._binding.name

    def _apply_patch_tool_name(run: ToolRunApplyPatchCall) -> str:
        return run._binding.name

    def _custom_tool_name(run: ToolRunCustom) -> str:
        return run.custom_tool.name

    async def _build_shell_rejection(run: ToolRunShellCall, call_id: str) -> RunItem:
        rejection_message = await resolve_approval_rejection_message(
            context_wrapper=context_wrapper,
            run_config=run_config,
            tool_call=run.tool_call,
            tool_type="shell",
            tool_name=run._binding.name,
            call_id=call_id,
            existing_pending=ToolApprovalItem(
                agent=public_agent, raw_item=run.tool_call, tool_name=run._binding.name
            ),
        )
        return _keep_refusal(
            shell_rejection_item(
                public_agent,
                call_id,
                tool_call=run.tool_call,
                rejection_message=rejection_message,
            ),
        )

    async def _build_apply_patch_rejection(run: ToolRunApplyPatchCall, call_id: str) -> RunItem:
        rejection_message = await resolve_approval_rejection_message(
            context_wrapper=context_wrapper,
            run_config=run_config,
            tool_call=run.tool_call,
            tool_type="apply_patch",
            tool_name=run._binding.name,
            call_id=call_id,
            existing_pending=ToolApprovalItem(
                agent=public_agent, raw_item=run.tool_call, tool_name=run._binding.name
            ),
        )
        return _keep_refusal(
            apply_patch_rejection_item(
                public_agent,
                call_id,
                tool_call=run.tool_call,
                output_type="apply_patch_call_output",
                rejection_message=rejection_message,
            ),
        )

    async def _build_custom_rejection(run: ToolRunCustom, call_id: str) -> RunItem:
        rejection_message = await resolve_approval_rejection_message(
            context_wrapper=context_wrapper,
            run_config=run_config,
            tool_call=run.tool_call,
            tool_type="custom",
            tool_name=run.custom_tool.name,
            call_id=call_id,
            existing_pending=ToolApprovalItem(
                agent=public_agent, raw_item=run.tool_call, tool_name=run.custom_tool.name
            ),
        )
        raw_item = {
            "type": "custom_tool_call_output",
            "call_id": call_id,
            "output": rejection_message,
        }
        ItemHelpers.copy_tool_call_caller(run.tool_call, raw_item)
        return _keep_refusal(
            ToolCallOutputItem(
                agent=public_agent,
                output=rejection_message,
                raw_item=cast(Any, raw_item),
            )
        )

    async def _shell_needs_approval(run: ToolRunShellCall) -> bool:
        shell_call = coerce_shell_call(run.tool_call)
        return await evaluate_needs_approval_setting(
            run.shell_tool.needs_approval,
            context_wrapper,
            shell_call.action,
            shell_call.call_id,
        )

    async def _apply_patch_needs_approval(run: ToolRunApplyPatchCall) -> bool:
        operations = coerce_apply_patch_operations(
            run.tool_call,
            context_wrapper=context_wrapper,
        )
        call_id = extract_apply_patch_call_id(run.tool_call)
        for operation in operations:
            _raise_if_stopped()
            needs_approval = await evaluate_needs_approval_setting(
                run.apply_patch_tool.needs_approval, context_wrapper, operation, call_id
            )
            approval_status = context_wrapper.get_approval_status(
                run.apply_patch_tool.name,
                call_id,
                existing_pending=approval_items_by_call_id.get(call_id),
            )
            if approval_status is not None or needs_approval:
                return needs_approval
        return False

    async def _custom_tool_needs_approval(run: ToolRunCustom) -> bool:
        tool_input = get_mapping_or_attr(run.tool_call, "input")
        call_id = _custom_call_id_from_run(run)
        if not isinstance(tool_input, str):
            raise ModelBehaviorError("Custom tool call is missing input.")
        return await evaluate_needs_approval_setting(
            run.custom_tool.runtime_needs_approval(),
            context_wrapper,
            tool_input,
            call_id,
        )

    def _shell_output_exists(call_id: str) -> bool:
        return _has_output_item(call_id, "shell_call_output")

    def _apply_patch_output_exists(call_id: str) -> bool:
        return _has_output_item(call_id, "apply_patch_call_output")

    def _custom_tool_output_exists(call_id: str) -> bool:
        return _has_output_item(call_id, "custom_tool_call_output")

    def _computer_output_exists(call_id: str) -> bool:
        return _has_output_item(call_id, "computer_call_output")

    def _can_continue_child(nested_run_result: Any) -> bool:
        interruptions = _questions_to_offer(nested_run_result)
        nested_state = _nested_decision_state(nested_run_result)
        has_pending = False
        for interruption in interruptions:
            nested_owner = (
                nested_state._find_nested_approval_state(interruption)
                if isinstance(nested_state, RunState)
                else None
            )
            decision_state, decision_item = nested_owner or (nested_state, interruption)
            nested_decision_context = getattr(decision_state, "_context", None)
            call_id = get_tool_approval_item_call_id(decision_item)
            if not call_id:
                has_pending = True
                continue
            status = (
                nested_decision_context.get_approval_status(
                    decision_item.tool_name or "",
                    call_id,
                    tool_namespace=decision_item.tool_namespace,
                    existing_pending=decision_item,
                )
                if isinstance(nested_decision_context, RunContextWrapper)
                else None
            )
            if status is None and context_wrapper._allow_legacy_approval_binding_reconstruction:
                status = context_wrapper.get_approval_status(
                    decision_item.tool_name or "",
                    call_id,
                    tool_namespace=decision_item.tool_namespace,
                    existing_pending=decision_item,
                )
            if status is False:
                return True
            if status is None:
                has_pending = True
        return not has_pending

    deferred_agent_tools: list[ToolRunFunction] = []

    def _has_committed_function_output(call_id: str) -> bool:
        return call_id not in approval_items_by_call_id and _has_output_item(
            call_id, "function_call_output"
        )

    def _function_output_exists(run: ToolRunFunction) -> bool:
        call_id = extract_tool_call_id(run.tool_call)
        if not call_id:
            return False

        if _has_committed_function_output(call_id):
            if run._sibling_fork:
                deferred_agent_tools.append(run)
            return True

        pending_run_result = peek_agent_tool_run_result(
            run.tool_call,
            scope_id=tool_state_scope_id,
        )
        if pending_run_result and getattr(pending_run_result, "interruptions", None):
            if _can_continue_child(pending_run_result):
                rerun_function_call_ids.add(call_id)
                return False
            # A paused child may already own a fork for a shared workspace.
            deferred_agent_tools.append(run)
            return True

        binding_status = context_wrapper._approved_tool_invocation_status(
            run.tool_call,
            tool_lookup_key=get_function_tool_lookup_key_for_tool(run.function_tool),
        )
        if binding_status is not None:
            if binding_status[1] and run._sibling_fork:
                deferred_agent_tools.append(run)
            return binding_status[1]

        return False

    def _add_pending_interruption(
        item: ToolApprovalItem | None, *, nested_owner: _NestedApprovalOwner | None = None
    ) -> None:
        if item is None:
            return
        # A per-call approval can expire on restore. Check whether this
        # issuer already holds the receipt before offering the question.
        if run_state is not None and run_state._approval_has_receipt(item, owner=nested_owner):
            return
        source_item = stable_function_approval_sources.get(id(item))
        if source_item is not None:
            source_item.agent = item.agent
            source_item.raw_item = cast(
                ResponseFunctionToolCall,
                item.raw_item,
            ).model_copy(deep=True)
            source_item.tool_name = item.tool_name
            source_item.tool_namespace = item.tool_namespace
            source_item.tool_origin = item.tool_origin
            source_item.tool_lookup_key = item.tool_lookup_key
            source_item._allow_bare_name_alias = item._allow_bare_name_alias
            item = source_item
        # Call IDs are local to each run. Keep child approval items themselves
        # as identity keys because a checkpoint can return temporary copies.
        key: str | int | ToolApprovalItem
        if _approval_matches_agent(item):
            key = get_tool_approval_item_call_id(item) or id(item.raw_item)
        else:
            key = nested_owner.item if nested_owner is not None else item
        if key in pending_interruption_keys:
            return
        pending_interruption_keys.add(key)
        pending_interruptions.append(item)
        if nested_owner is not None:
            carried_nested_interruptions[item] = nested_owner

    def _approval_persisted_lookup_key(
        approval: ToolApprovalItem,
    ) -> FunctionToolLookupKey | None:
        persisted_key = approval.tool_lookup_key
        if persisted_key is not None:
            return persisted_key
        if not approval.tool_name:
            return None
        return get_function_tool_lookup_key(
            approval.tool_name,
            approval.tool_namespace,
        )

    deferred_binding_validation_raw_item_ids = {
        id(run.tool_call)
        for run in processed_response.functions
        if has_pending_agent_tool_run(
            peek_agent_tool_run_result(run.tool_call, scope_id=tool_state_scope_id)
        )
    }
    for function_run in processed_response.functions:
        if id(function_run.tool_call) not in deferred_binding_validation_raw_item_ids:
            continue
        approval_item = approval_items_by_call_id.get(function_run.tool_call.call_id)
        persisted_lookup_key = (
            _approval_persisted_lookup_key(approval_item)
            if approval_item is not None
            else get_function_tool_lookup_key_for_tool(function_run.function_tool)
        )
        current_lookup_key = get_function_tool_lookup_key_for_tool(function_run.function_tool)
        if persisted_lookup_key != current_lookup_key:
            # Preserve the more specific interrupted Agent.as_tool() replacement error below.
            continue
        context_wrapper._approved_tool_invocation_status(
            function_run.tool_call,
            tool_lookup_key=persisted_lookup_key,
        )
    _dedupe_processed_response_invocations(
        processed_response,
        context_wrapper=context_wrapper,
        existing_items=original_pre_step_items,
        deferred_binding_validation_raw_item_ids=deferred_binding_validation_raw_item_ids,
        filter_completed=False,
    )

    if processed_response._pending_publication == "response" and any(
        ("local_shell_call_output", run.tool_call.call_id) not in output_index
        for run in processed_response.local_shell_calls
    ):
        # The approval resolver cannot dispatch a queued LocalShellTool call.
        raise ModelBehaviorError(
            "The accepted response has an unanswered LocalShellTool call. "
            "Check the outcome before starting another run."
        )

    queued_call_id_counts: dict[str, int] = {}
    for queued_call_item in processed_response._queued_calls():
        queued_call_id = extract_tool_call_id(queued_call_item)
        if queued_call_id is not None:
            queued_call_id_counts[queued_call_id] = queued_call_id_counts.get(queued_call_id, 0) + 1
    duplicate_queued_call_ids = {
        call_id for call_id, count in queued_call_id_counts.items() if count > 1
    }
    non_function_owned_call_ids = {
        call_id
        for call_item in [
            *(run.tool_call for run in processed_response.computer_actions),
            *(run.tool_call for run in processed_response.custom_tool_calls),
            *(run.tool_call for run in processed_response.local_shell_calls),
            *(run.tool_call for run in processed_response.shell_calls),
            *(run.tool_call for run in processed_response.apply_patch_calls),
            *(run.request_item for run in processed_response.mcp_approval_requests),
        ]
        if (call_id := extract_tool_call_id(call_item)) is not None
    }

    stable_function_call_sources: dict[int, ResponseFunctionToolCall] = {}
    stable_function_nested_results: dict[int, Any] = {}

    def _snapshot_function_run(run: ToolRunFunction) -> ToolRunFunction:
        if run.tool_call.call_id in duplicate_queued_call_ids:
            return run
        stable_call = run.tool_call.model_copy(deep=True)
        stable_function_call_sources[id(stable_call)] = run.tool_call
        nested_result = peek_agent_tool_run_result(
            run.tool_call,
            scope_id=tool_state_scope_id,
        )
        if nested_result is not None:
            stable_function_nested_results[id(stable_call)] = nested_result
        return ToolRunFunction(
            tool_call=stable_call,
            function_tool=run.function_tool,
            _sibling_fork=run._sibling_fork.copy(),
        )

    stable_function_runs = [_snapshot_function_run(run) for run in processed_response.functions]
    stable_handoff_runs = [
        run
        if run.tool_call.call_id in duplicate_queued_call_ids
        else ToolRunHandoff(
            handoff=run.handoff,
            tool_call=run.tool_call.model_copy(deep=True),
        )
        for run in processed_response.handoffs
    ]
    response_function_calls = [
        output.model_copy(deep=True)
        for output in new_response._ordered_output()
        if isinstance(output, ResponseFunctionToolCall)
    ]
    authoritative_response_function_calls = [
        call for call in response_function_calls if call.call_id not in non_function_owned_call_ids
    ]
    response_call_positions: dict[str, int] = {}
    for index, output in enumerate(new_response._ordered_output()):
        output_call_id = extract_tool_call_id(output)
        if output_call_id is not None:
            response_call_positions.setdefault(output_call_id, index)

    queued_function_call_ids_by_lookup_key: dict[FunctionToolLookupKey, set[str]] = {}
    queued_function_lookup_keys_by_call_id: dict[str, set[FunctionToolLookupKey]] = {}
    canonical_queued_function_calls: dict[str, ResponseFunctionToolCall] = {}
    authoritative_function_calls = [
        *(run.tool_call for run in stable_function_runs),
        *authoritative_response_function_calls,
    ]
    for function_call in authoritative_function_calls:
        lookup_key = get_function_tool_lookup_key_for_call(function_call)
        if lookup_key is None:
            continue
        queued_function_call_ids_by_lookup_key.setdefault(lookup_key, set()).add(
            function_call.call_id
        )
        queued_function_lookup_keys_by_call_id.setdefault(
            function_call.call_id,
            set(),
        ).add(lookup_key)
    for function_run in stable_function_runs:
        if function_run.tool_call.call_id not in duplicate_queued_call_ids:
            canonical_queued_function_calls[function_run.tool_call.call_id] = function_run.tool_call
    for response_call in authoritative_response_function_calls:
        if response_call.call_id not in duplicate_queued_call_ids:
            canonical_queued_function_calls.setdefault(response_call.call_id, response_call)
    queued_function_call_ids = {
        call_id
        for call_ids in queued_function_call_ids_by_lookup_key.values()
        for call_id in call_ids
    }

    def _is_function_approval(approval: ToolApprovalItem) -> bool:
        call_id = get_tool_approval_item_call_id(approval)
        if call_id in non_function_owned_call_ids and call_id not in queued_function_call_ids:
            return False
        if get_mapping_or_attr(approval.raw_item, "type") == "function_call":
            return True
        return approval.tool_lookup_key is not None or call_id in queued_function_call_ids

    function_approval_items = [
        approval
        for approval in pending_approval_items
        if _approval_matches_agent(approval) and _is_function_approval(approval)
    ]

    def _validate_approval_identity(approval: ToolApprovalItem) -> None:
        persisted_key = _approval_persisted_lookup_key(approval)
        raw_name = get_mapping_or_attr(approval.raw_item, "name")
        if persisted_key is None or not isinstance(raw_name, str) or not raw_name:
            return
        raw_namespace = get_tool_call_namespace(approval.raw_item)
        raw_key = get_function_tool_lookup_key(raw_name, raw_namespace)
        if persisted_key[-1] == raw_name and (raw_namespace is None or persisted_key == raw_key):
            return
        raw_identity = get_tool_call_qualified_name(approval.raw_item) or raw_name
        raise ModelBehaviorError(
            f"Persisted tool identity {persisted_key!r} does not match raw tool call "
            f"{raw_identity}. Restore a consistent RunState before resuming."
        )

    def _coerce_approval_call(
        approval: ToolApprovalItem,
    ) -> ResponseFunctionToolCall | None:
        raw = approval.raw_item
        if get_mapping_or_attr(raw, "type") != "function_call":
            return None
        name = get_mapping_or_attr(raw, "name")
        call_id = get_mapping_or_attr(raw, "call_id")
        arguments = get_mapping_or_attr(raw, "arguments")
        if not (
            isinstance(name, str)
            and isinstance(call_id, str)
            and call_id
            and isinstance(arguments, str)
        ):
            return None
        payload: dict[str, Any] = {
            "type": "function_call",
            "name": name,
            "call_id": call_id,
            "arguments": arguments,
        }
        status = get_mapping_or_attr(raw, "status")
        if status in ("in_progress", "completed", "incomplete"):
            payload["status"] = status
        namespace = get_tool_call_namespace(raw)
        if namespace is not None:
            payload["namespace"] = namespace
        caller = get_mapping_or_attr(raw, "caller")
        if caller is not None:
            payload["caller"] = deepcopy(caller)
        item_id = get_mapping_or_attr(raw, "id")
        if isinstance(item_id, str):
            payload["id"] = item_id
        call = ResponseFunctionToolCall(**payload)

        persisted_key = _approval_persisted_lookup_key(approval)
        if get_tool_call_namespace(call) is None and persisted_key is not None:
            call = cast(
                ResponseFunctionToolCall,
                restore_tool_call_routing_identity(call, persisted_key),
            )
        return call

    validated_function_approval_items: dict[ToolApprovalItem, ToolApprovalItem] = {}
    malformed_function_approvals: list[ToolApprovalItem] = []
    for approval in function_approval_items:
        _validate_approval_identity(approval)
        approval_call = _coerce_approval_call(approval)
        if approval_call is None:
            malformed_function_approvals.append(approval)
            continue
        persisted_key = _approval_persisted_lookup_key(approval)
        queued_lookup_keys = queued_function_lookup_keys_by_call_id.get(
            approval_call.call_id,
            set(),
        )
        if queued_lookup_keys and (
            persisted_key is None or persisted_key not in queued_lookup_keys
        ):
            malformed_function_approvals.append(approval)
            continue
        queued_call_ids = (
            queued_function_call_ids_by_lookup_key.get(persisted_key, set())
            if persisted_key is not None
            else set()
        )
        if queued_call_ids and approval_call.call_id not in queued_call_ids:
            malformed_function_approvals.append(approval)
            continue
        stable_approval = ToolApprovalItem(
            agent=public_agent,
            raw_item=approval_call,
            tool_name=approval.tool_name,
            tool_namespace=approval.tool_namespace,
            tool_origin=approval.tool_origin,
            tool_lookup_key=approval.tool_lookup_key,
            _allow_bare_name_alias=approval._allow_bare_name_alias,
        )
        validated_function_approval_items[approval] = stable_approval
        stable_function_approval_sources[id(stable_approval)] = approval

    if malformed_function_approvals:
        processed_response.interruptions = list(pending_approval_items)
        return SingleStepResult(
            original_input=original_input,
            model_response=new_response,
            pre_step_items=original_pre_step_items,
            new_step_items=[],
            next_step=NextStepInterruption(interruptions=list(pending_approval_items)),
            tool_input_guardrail_results=[],
            tool_output_guardrail_results=[],
            processed_response=processed_response,
        )

    if allow_legacy_name_agent_match:
        # Before schema 1.7, duplicate-name owners could restore to a sibling.
        # Honor the validated current decision, including a fresh sticky choice,
        # without transferring its future scope to the reconciled owner.
        for original, stable in validated_function_approval_items.items():
            if original.agent is stable.agent:
                continue
            call_id = cast(ResponseFunctionToolCall, stable.raw_item).call_id
            status = context_wrapper.get_approval_status(
                original.tool_name or "",
                call_id,
                existing_pending=original,
            )
            if status is True:
                context_wrapper.approve_tool(stable)
            elif status is False:
                context_wrapper.reject_tool(
                    stable,
                    rejection_message=context_wrapper.get_rejection_message(
                        original.tool_name or "", call_id, existing_pending=original
                    ),
                )

    function_approval_items = list(validated_function_approval_items.values())
    function_approval_items_by_call_id = {
        cast(ResponseFunctionToolCall, approval.raw_item).call_id: approval
        for approval in function_approval_items
    }

    classifier_context_items = [
        deepcopy(output)
        for output in new_response._ordered_output()
        if get_mapping_or_attr(output, "type") in ("program", "program_output")
    ]
    # Capture parent IDs and MCP metadata before discovery can change the history.
    # Reconstructing every previous output could invoke application constructors.
    classifier_history = _ResponseHistory(
        _history_before_replayed_completions(original_pre_step_items, classifier_context_items),
        ItemHelpers.input_to_new_input_list(original_input) if server_manages_conversation else (),
        server_manages_conversation=server_manages_conversation,
    )

    custom_calls_to_reconcile: list[ResponseCustomToolCall] = []
    custom_call_identities: dict[str, tuple[str, str, str, str]] = {}
    rejected_custom_approvals_by_call_id: dict[
        str,
        tuple[ToolApprovalItem, ResponseCustomToolCall],
    ] = {}

    def _custom_reconciliation_approval(
        call: ResponseCustomToolCall,
        identity: tuple[str, str, str, str],
    ) -> tuple[ToolApprovalItem, bool | None] | None:
        for approval in pending_approval_items:
            if not _approval_matches_agent(approval):
                continue
            if get_mapping_or_attr(approval.raw_item, "type") != "custom_tool_call":
                continue
            if get_tool_approval_item_call_id(approval) != call.call_id:
                continue
            approval_name = get_mapping_or_attr(approval.raw_item, "name")
            if not isinstance(approval_name, str):
                continue
            approval_identity = tool_invocation_identity_and_scope(
                approval.raw_item,
                tool_name=approval_name,
            )
            if approval_identity != identity:
                continue
            return (
                approval,
                context_wrapper.get_approval_status(
                    approval.tool_name or call.name,
                    call.call_id,
                    tool_namespace=approval.tool_namespace,
                    existing_pending=approval,
                ),
            )
        return None

    def _append_custom_reconciliation_call(raw_item: Any) -> None:
        if isinstance(raw_item, ResponseCustomToolCall):
            call = raw_item.model_copy(deep=True)
        elif isinstance(raw_item, Mapping) and raw_item.get("type") == "custom_tool_call":
            try:
                call = ResponseCustomToolCall(**dict(raw_item))
            except Exception as error:
                raise ModelBehaviorError(
                    "Persisted custom tool call is invalid. Start a new run instead of "
                    "resuming this RunState."
                ) from error
        else:
            return

        call_id = extract_tool_call_id(call)
        if call_id is None:
            raise ModelBehaviorError("Custom tool call is missing call_id.")
        identity = tool_invocation_identity_and_scope(call, tool_name=call.name)
        if identity is None:
            raise ModelBehaviorError("Custom tool call has an invalid invocation identity.")
        previous_identity = custom_call_identities.get(call_id)
        if previous_identity is not None:
            if previous_identity != identity:
                raise ModelBehaviorError(
                    "Run state reused a custom tool call ID for different invocations. "
                    "Start a new run instead of resuming this RunState."
                )
            return
        custom_call_identities[call_id] = identity
        if _custom_tool_output_exists(call_id):
            return
        approval_decision = _custom_reconciliation_approval(call, identity)
        if approval_decision is not None:
            approval, approval_status = approval_decision
            if approval_status is False:
                rejected_custom_approvals_by_call_id[call_id] = (approval, call)
                return
            if approval_status is None:
                return
        custom_calls_to_reconcile.append(call)

    for output in new_response._ordered_output():
        _append_custom_reconciliation_call(output)
    for custom_run in processed_response.custom_tool_calls:
        _append_custom_reconciliation_call(custom_run.tool_call)
    for approval_item in pending_approval_items:
        if _approval_matches_agent(approval_item):
            _append_custom_reconciliation_call(approval_item.raw_item)

    # Approved work can run before the next model request. Check the current
    # settings before and after tool discovery, which can change them.
    if tool_use_tracker is not None:
        bind_renewal_worker(RenewalWorker(bindings, run_config, tool_use_tracker))
    validate_tool_settings(public_agent, run_config, bindings.model_settings_overrides)
    available_handoffs = await get_handoffs(execution_agent, context_wrapper)
    with execution_agent._use_mcp_handoff_snapshot(available_handoffs):
        current_tool_inventory = await get_all_tools(execution_agent, context_wrapper)
    validate_tool_settings(public_agent, run_config, bindings.model_settings_overrides)
    resolved_tools, resolved_handoffs = resolve_tool_name_collisions(
        current_tool_inventory,
        available_handoffs,
        collision_policy=run_config.tool_name_collision_policy,
    )
    configured_native_tools = tuple(
        tool
        for tool in snapshot_agent_tools(execution_agent)
        if isinstance(tool, ShellTool | ApplyPatchTool)
    )

    def _validate_native_bindings() -> None:
        # Reuse discovery, but observe local configuration again after every callback await.
        current_configured_tools = tuple(
            tool
            for tool in snapshot_agent_tools(execution_agent)
            if isinstance(tool, ShellTool | ApplyPatchTool)
        )
        for native_runs, tool_type, output_type in (
            (processed_response.shell_calls, ShellTool, "shell_call_output"),
            (processed_response.apply_patch_calls, ApplyPatchTool, "apply_patch_call_output"),
        ):
            configured = next(
                (tool for tool in configured_native_tools if isinstance(tool, tool_type)), None
            )
            current_configured = next(
                (tool for tool in current_configured_tools if isinstance(tool, tool_type)), None
            )
            current_tool = next(
                (tool for tool in resolved_tools if isinstance(tool, tool_type)), None
            )
            for native_run in native_runs:
                call_id = extract_tool_call_id(native_run.tool_call)
                if call_id is not None and (output_type, call_id) in output_index:
                    continue
                if call_id is None:
                    raise ModelBehaviorError("Native tool call is missing call_id.")
                name = native_run._binding.name
                status = context_wrapper.get_approval_status(
                    name, call_id, existing_pending=approval_items_by_call_id.get(call_id)
                )
                if status is False:
                    continue
                invocation = context_wrapper._tool_invocation_status(
                    native_run.tool_call, tool_name=name
                )
                if invocation is not None and invocation[1]:
                    continue
                if configured is not current_configured or not native_run._binding.matches(
                    current_tool
                ):
                    raise UserError(
                        "Cannot resume pending native tool work after its tool or configuration "
                        "changed. Restore the original tool configuration before retrying "
                        "unstarted work. If a hook ran, check its effects before a new run."
                    )

    _validate_native_bindings()

    if agent_span is not None:
        agent_span.span_data.handoffs = [handoff.agent_name for handoff in resolved_handoffs]
        agent_span.span_data.tools = [
            tool_name
            for tool in resolved_tools
            if (tool_name := get_tool_trace_name_for_tool(tool)) is not None
        ]
    resolved_function_tools = [tool for tool in resolved_tools if isinstance(tool, FunctionTool)]
    local_function_tool_ids = {
        id(tool) for tool in execution_agent._local_tools() if isinstance(tool, FunctionTool)
    }
    available_function_tools = [
        tool for tool in resolved_function_tools if id(tool) in local_function_tool_ids
    ]

    stale_functions = {
        run.tool_call.call_id: run
        for run in stable_function_runs
        if run.tool_call.call_id not in duplicate_queued_call_ids
    }
    executed_handoff_call_ids = {
        executed_handoff_call_id
        for item in original_pre_step_items
        if isinstance(item, HandoffOutputItem)
        and (executed_handoff_call_id := extract_tool_call_id(item.raw_item)) is not None
    }

    calls_to_reconcile: list[ResponseFunctionToolCall] = []
    reconciled_call_ids: set[str] = set()

    def _append_reconciliation_call(call: ResponseFunctionToolCall) -> None:
        call_id = call.call_id
        if (
            call_id in duplicate_queued_call_ids
            or call_id in reconciled_call_ids
            or call_id in executed_handoff_call_ids
        ):
            return
        stale_run = stale_functions.get(call_id)
        nested_result = (
            peek_agent_tool_run_result(stale_run.tool_call, scope_id=tool_state_scope_id)
            if stale_run is not None
            else None
        )
        if _has_output_item(call_id, "function_call_output") and not (
            nested_result and getattr(nested_result, "interruptions", None)
        ):
            return
        approval = function_approval_items_by_call_id.get(call_id)
        queued_call = canonical_queued_function_calls.get(call_id)
        if queued_call is not None:
            call = queued_call.model_copy(deep=True)
        elif approval is not None:
            call = cast(ResponseFunctionToolCall, approval.raw_item)
        reconciled_call_ids.add(call_id)
        calls_to_reconcile.append(call)

    for output in authoritative_response_function_calls:
        _append_reconciliation_call(output)
    for function_run in stable_function_runs:
        _append_reconciliation_call(function_run.tool_call)
    for handoff_run in stable_handoff_runs:
        _append_reconciliation_call(handoff_run.tool_call)
    for approval_item in function_approval_items:
        _append_reconciliation_call(cast(ResponseFunctionToolCall, approval_item.raw_item))

    classifier_tools: list[Tool] = [*resolved_function_tools]
    classifier_tools.extend(
        tool
        for tool in resolved_tools
        if isinstance(tool, ProgrammaticToolCallingTool | CustomTool | ApplyPatchTool)
    )
    classifier_response = ModelResponse(
        output=cast(
            Any,
            [*classifier_context_items, *calls_to_reconcile, *custom_calls_to_reconcile],
        ),
        usage=new_response.usage,
        response_id=new_response.response_id,
        request_id=new_response.request_id,
    )
    classified = _classify_model_response(
        agent=public_agent,
        all_tools=classifier_tools,
        response=classifier_response,
        output_schema=get_output_schema(execution_agent),
        handoffs=cast(list[Handoff], resolved_handoffs),
        history=classifier_history,
        run_config=replace(run_config, tool_not_found_behavior="return_error_to_model"),
        allow_apply_patch_function_fallback=False,
    )
    # Completed reads were excluded above. A pending name has no durable source revision.
    if skill_binding := execution_agent._skill_plan.skills:
        if any(
            run.function_tool is reader
            for run in classified.functions
            for reader in skill_binding.tools
            if reader is not skill_binding.script_tool
        ):
            raise UserError("Cannot resume a pending direct skill request. Select the skill again.")
    current_functions = {run.tool_call.call_id: run for run in classified.functions}
    current_handoffs = {run.tool_call.call_id: run for run in classified.handoffs}
    current_missing = {run.tool_call.call_id: run for run in classified.function_tools_not_found}
    call_positions = dict(response_call_positions)
    next_call_position = len(new_response._ordered_output())
    for call in calls_to_reconcile:
        if call.call_id not in call_positions:
            call_positions[call.call_id] = next_call_position
            next_call_position += 1

    committed_tool_outputs: list[RunItem] = []

    def _commit_tool_output(batch: _ToolOutputCommitter, item: RunItem) -> None:
        if any(existing is item for existing in committed_tool_outputs):
            return
        committed_tool_outputs.append(item)
        if run_state is not None:
            if not response_boundary.proven:
                # Keep failed callbacks closed until this response returns successfully.
                run_state._terminal_unrecoverable = True
            run_state._generated_items = order_current_turn_tool_outputs(
                [*original_pre_step_items, *committed_tool_outputs],
                start=generated_output_start,
                call_positions=call_positions,
                published_items=(
                    run_state._session_items[session_output_start:]
                    if session_output_start is not None
                    else ()
                ),
            )
            batch.checkpoint_checks(run_state, processed_response)
            # The approved tool's side effect is done and its output is committed, so
            # the withheld batch takes it at this boundary rather than at the turn
            # exit. A post-output callback that raises (``custom_data_extractor``,
            # ``on_tool_end``) leaves a retry that skips the completed invocation and
            # produces no new session items, and the batch would otherwise settle, or
            # be discarded as an emptied turn, without the output the tool produced.
            extend_held_session_write(
                run_state,
                run_items=committed_tool_outputs,
                reasoning_item_id_policy=run_state._reasoning_item_id_policy,
            )

    committer = _ToolOutputCommitter(_commit_tool_output, run_state, ledger=context_wrapper)

    rejected_custom_approval_outputs: list[RunItem] = []
    for call_id, (approval, rejected_custom_call) in rejected_custom_approvals_by_call_id.items():
        rejection_message = await resolve_approval_rejection_message(
            context_wrapper=context_wrapper,
            run_config=run_config,
            tool_call=rejected_custom_call,
            tool_type="custom",
            tool_name=approval.tool_name or rejected_custom_call.name,
            call_id=call_id,
            tool_namespace=approval.tool_namespace,
            existing_pending=approval,
        )
        raw_item = {
            "type": "custom_tool_call_output",
            "call_id": call_id,
            "output": rejection_message,
        }
        ItemHelpers.copy_tool_call_caller(rejected_custom_call, raw_item)
        rejected_custom_approval_outputs.append(
            _keep_refusal(
                ToolCallOutputItem(
                    agent=public_agent,
                    output=rejection_message,
                    raw_item=cast(Any, raw_item),
                )
            )
        )
    # Keep a rejected call available for the executed-call check if its formatter stops.
    processed_response.custom_tool_calls = [
        run
        for run in processed_response.custom_tool_calls
        if _custom_tool_output_exists(_custom_call_id_from_run(run))
    ]
    processed_response.custom_tool_calls.extend(classified.custom_tool_calls)
    pending_nested_transfers: list[tuple[ResponseFunctionToolCall, Any]] = []
    pending_nested_drops: list[ResponseFunctionToolCall] = []

    def _cached_nested_result(run: ToolRunFunction) -> Any | None:
        stable_result = stable_function_nested_results.get(id(run.tool_call))
        if stable_result is not None:
            return stable_result
        return peek_agent_tool_run_result(run.tool_call, scope_id=tool_state_scope_id)

    def _drop_stable_nested_result(call: ResponseFunctionToolCall) -> None:
        stable_function_nested_results.pop(id(call), None)
        drop_agent_tool_run_result(call, scope_id=tool_state_scope_id)
        source_call = stable_function_call_sources.get(id(call))
        if source_call is not None:
            drop_agent_tool_run_result(source_call, scope_id=tool_state_scope_id)

    def _pending_nested_result(run: ToolRunFunction) -> Any | None:
        result = _cached_nested_result(run)
        live_state = get_agent_tool_resume_state(result)
        if isinstance(live_state, RunState) and (
            live_state._has_checkpoint_requirement(include_unsettled=False)
            or agent_tool_resume_has_mcp_approval(result)
        ):
            return result
        return result if _interruptions_for_checkpoint(result) is not None else None

    def _reject_nested_replacement(run: ToolRunFunction) -> None:
        if _pending_nested_result(run) is None:
            pending_nested_drops.append(run.tool_call)
            return
        qualified_name = get_tool_call_qualified_name(run.tool_call) or run.tool_call.name
        # TODO: Persist Agent.as_tool() owner identity so replacement before RunState
        # restoration can be detected and safely migrated.
        raise ModelBehaviorError(
            f"Cannot reconcile queued tool {qualified_name} with a new tool or handoff while "
            "its Agent.as_tool() run is interrupted. Restore the original tool configuration "
            "or start a new run."
        )

    def _rebind_function_run(
        stale_run: ToolRunFunction | None,
        current_run: ToolRunFunction,
    ) -> ToolRunFunction:
        if stale_run is None:
            return current_run
        current_run._sibling_fork = stale_run._sibling_fork.copy()
        cached_result = _cached_nested_result(stale_run)
        pending_result = _pending_nested_result(stale_run)
        if stale_run.function_tool is not current_run.function_tool:
            stale_owner = getattr(stale_run.function_tool, "_agent_instance", None)
            current_owner = getattr(current_run.function_tool, "_agent_instance", None)
            if pending_result is not None and (
                stale_owner is None or stale_owner is not current_owner
            ):
                _reject_nested_replacement(stale_run)
            if cached_result is not None and pending_result is None:
                pending_nested_drops.append(stale_run.tool_call)
        if pending_result is not None:
            # Use the actual enabled wrapper after discovery, before dispatching this batch.
            # The parent may have needed to set up a sandbox to supply that wrapper.
            child = _nested_decision_state(pending_result)
            if isinstance(child, RunState) and child._requires_handoff_input_guardrails:
                resolve = current_run.function_tool._resolve_agent_tool_run_config
                child_config = resolve(run_config) if resolve is not None else run_config
                child._validate_handoff_guardrails(
                    child_config is not None and child_config.run_handoff_input_guardrails
                )
        if pending_result is not None and current_run.tool_call is not stale_run.tool_call:
            pending_nested_transfers.append((current_run.tool_call, pending_result))
            pending_nested_drops.append(stale_run.tool_call)
        return current_run

    reconciled_functions: list[ToolRunFunction] = [
        run for run in stable_function_runs if run.tool_call.call_id not in reconciled_call_ids
    ]
    reconciled_handoffs: list[ToolRunHandoff] = [
        run for run in stable_handoff_runs if run.tool_call.call_id not in reconciled_call_ids
    ]
    missing_function_tools: list[ToolRunFunctionNotFound] = []
    missing_state_calls: list[ResponseFunctionToolCall] = []
    missing_function_call_ids: set[str] = set()

    for call in calls_to_reconcile:
        call_id = call.call_id
        approval_record = function_approval_items_by_call_id.get(call_id)
        approval_status = (
            context_wrapper.get_approval_status(
                approval_record.tool_name or call.name,
                call_id,
                tool_namespace=approval_record.tool_namespace,
                existing_pending=approval_record,
                current_invocation=ToolApprovalItem(
                    agent=public_agent,
                    raw_item=call,
                    tool_name=call.name,
                    tool_namespace=get_tool_call_namespace(call),
                ),
            )
            if approval_record is not None
            else True
        )
        stale_function = stale_functions.get(call_id)
        original_binding = processed_response.mcp_tool_bindings.get(call_id)
        current_function = current_functions.get(call_id)
        # A missing-tool response cannot transfer a shared checkpoint to another owner.
        if (
            stale_function is not None
            and stale_function._sibling_fork
            and (
                current_function is None
                or current_function.function_tool._agent_instance
                is not stale_function.function_tool._agent_instance
            )
        ):
            if stale_function._sibling_fork.get("storage") != "retired":
                raise UserError("Restore the original sandbox tool to resume its checkpoint.")
            stale_function._sibling_fork.clear()
        if current_function is not None:
            current_binding = current_function.function_tool._mcp_tool_binding
            missing_mcp_binding = (
                original_binding is None
                and approval_record is not None
                and approval_record.tool_origin is not None
                and approval_record.tool_origin.type == ToolOriginType.MCP
            )
            # A restored run binds to the server discovered at restore time before fresh approval.
            changed_server = has_mcp_approval_policy(original_binding) and (
                stale_function is None
                or not is_same_mcp_server(
                    stale_function.function_tool._mcp_server_ref,
                    current_function.function_tool._mcp_server_ref,
                )
            )
            # Rejected calls cannot execute.
            if approval_status is not False and (
                missing_mcp_binding or original_binding != current_binding or changed_server
            ):
                raise UserError(
                    "Cannot resume a local MCP tool call with a missing or different recipient "
                    "binding. Restore the original MCP server configuration and tool listing, "
                    "or start a new run."
                )
            if (
                skill_binding is not None
                and current_function.function_tool is skill_binding.script_tool
                and approval_record is not None
                and approval_status is True
            ):
                skill_binding.bind_script_selection(
                    call_id, processed_response.skill_script_selections.get(call_id), approved=True
                )
            reconciled_functions.append(_rebind_function_run(stale_function, current_function))
            continue

        current_handoff = current_handoffs.get(call_id)
        if current_handoff is not None and approval_record is not None:
            approval_status = context_wrapper.get_approval_status(
                approval_record.tool_name or call.name,
                call_id,
                tool_namespace=approval_record.tool_namespace,
                existing_pending=approval_record,
                current_invocation=ToolApprovalItem(
                    agent=public_agent,
                    raw_item=current_handoff.tool_call,
                    tool_name=current_handoff.tool_call.name,
                    tool_namespace=get_tool_call_namespace(current_handoff.tool_call),
                ),
            )
        if current_handoff is not None and approval_status is True:
            if original_binding is not None:
                raise UserError(
                    "Cannot resume a local MCP tool call as a handoff. Restore the original "
                    "tool configuration, or start a new run."
                )
            if stale_function is not None:
                _reject_nested_replacement(stale_function)
            reconciled_handoffs.append(current_handoff)
            continue

        missing = current_missing.get(call_id)
        if missing is not None and approval_status is True:
            if run_config.tool_not_found_behavior != "return_error_to_model":
                qualified_name = (
                    get_tool_call_qualified_name(missing.tool_call) or missing.tool_name
                )
                raise ModelBehaviorError(
                    f"Tool {qualified_name} not found in agent {public_agent.name}"
                )
            cached_result = (
                _cached_nested_result(stale_function)
                if stale_function is not None
                else peek_agent_tool_run_result(
                    missing.tool_call,
                    scope_id=tool_state_scope_id,
                )
            )
            if cached_result is not None:
                state_call = missing.tool_call
                if stale_function is not None:
                    reconciled_functions.append(stale_function)
                    state_call = stale_function.tool_call
                missing_state_calls.append(state_call)
            missing_function_call_ids.add(call_id)
            missing_function_tools.append(missing)
            continue

        if stale_function is not None:
            reconciled_functions.append(stale_function)
        elif approval_record is not None:
            if approval_status is None:
                _add_pending_interruption(approval_record)
            elif approval_status is False:
                rejection_call = cast(
                    ResponseFunctionToolCall,
                    approval_record.raw_item,
                )
                rejection_message = await resolve_approval_rejection_message(
                    context_wrapper=context_wrapper,
                    run_config=run_config,
                    tool_call=rejection_call,
                    tool_type="function",
                    tool_name=get_tool_call_trace_name(rejection_call) or rejection_call.name,
                    call_id=call_id,
                    tool_namespace=get_tool_call_namespace(rejection_call),
                    tool_lookup_key=approval_record.tool_lookup_key,
                    existing_pending=approval_record,
                )
                rejected_function_outputs.append(
                    _keep_refusal(
                        function_rejection_item(
                            public_agent,
                            rejection_call,
                            rejection_message=rejection_message,
                            output_json_schema=None,
                            scope_id=tool_state_scope_id,
                            tool_origin=approval_record.tool_origin,
                        )
                    )
                )
                rejected_function_call_ids.add(call_id)

    # An active sibling may have answered its last question or lost its enabled wrapper.
    # Check the whole saved batch before selecting calls or consuming any child result.
    if len(stable_function_nested_results) > 1:
        pending_sandboxes: list[tuple[dict[str, Any], SandboxRunConfig]] = []
        for call_id, original_run in stale_functions.items():
            cached = stable_function_nested_results.get(id(original_run.tool_call))
            if _has_committed_function_output(call_id) or not has_pending_agent_tool_run(cached):
                continue
            child = _existing_child_state(cached)
            # A child can pause again just before another tool fails the batch.
            # Its result already holds the saved sandbox even without an issued state.
            saved_sandbox = (
                child._sandbox
                if child is not None
                else getattr(cached, "_sandbox_resume_state", None)
            )
            if not saved_sandbox:
                continue
            wrapper = current_functions.get(call_id, original_run).function_tool
            resolve = wrapper._resolve_agent_tool_run_config
            child_config = resolve(run_config) if resolve is not None else run_config
            if child_config is not None and child_config.sandbox is not None:
                pending_sandboxes.append((saved_sandbox, child_config.sandbox))
        if len(pending_sandboxes) > 1:
            from ..sandbox.runtime_session_manager import _check_sibling_snapshot_sources

            _check_sibling_snapshot_sources(pending_sandboxes)

    collector_owned_call_ids = {
        *(_shell_call_id_from_run(run) for run in processed_response.shell_calls),
        *(_apply_patch_call_id_from_run(run) for run in processed_response.apply_patch_calls),
        *(_custom_call_id_from_run(run) for run in processed_response.custom_tool_calls),
        *(extract_mcp_request_id_from_run(run) for run in processed_response.mcp_approval_requests),
    }
    for original_approval in pending_approval_items:
        if not _approval_matches_agent(original_approval):
            nested_approval = (
                run_state._find_nested_approval_owner(original_approval)
                if run_state is not None
                else None
            )
            if nested_approval is None:
                if any(
                    agent_tool_resume_checkpoint_owns_approval(
                        nested_result,
                        original_approval,
                    )
                    for nested_result in stable_function_nested_results.values()
                ):
                    if retained_plan is not None:
                        retained_plan.replace_requests({original_approval}, [])
                    continue
                _add_pending_interruption(original_approval)
                continue
            if retained_plan is not None:
                retained_plan.bind(nested_approval.enclosing_call_id, original_approval)
            nested_item = nested_approval.item
            nested_context = nested_approval.state._context
            nested_call_id = get_tool_approval_item_call_id(nested_item)
            nested_status = (
                nested_context.get_approval_status(
                    nested_item.tool_name or "",
                    nested_call_id,
                    tool_namespace=nested_item.tool_namespace,
                    existing_pending=nested_item,
                )
                if nested_context is not None and nested_call_id is not None
                else None
            )
            if nested_status is None:
                _add_pending_interruption(original_approval, nested_owner=nested_approval)
            continue
        approval_snapshot = validated_function_approval_items.get(original_approval)
        if approval_snapshot is None:
            approval = original_approval
            approval_call_id = get_tool_approval_item_call_id(approval)
            if approval_call_id in collector_owned_call_ids:
                continue
            if (
                approval_call_id is None
                or context_wrapper.get_approval_status(
                    approval.tool_name or "",
                    approval_call_id,
                    tool_namespace=approval.tool_namespace,
                    existing_pending=approval,
                )
                is None
            ):
                _add_pending_interruption(approval)
            continue
        approval_call_id = cast(
            ResponseFunctionToolCall,
            approval_snapshot.raw_item,
        ).call_id
        if (
            approval_call_id not in reconciled_call_ids
            and context_wrapper.get_approval_status(
                approval_snapshot.tool_name or "",
                approval_call_id,
                tool_namespace=approval_snapshot.tool_namespace,
                existing_pending=approval_snapshot,
            )
            is None
        ):
            _add_pending_interruption(approval_snapshot)

    selectable_function_runs = [
        run
        for run in reconciled_functions
        if run.tool_call.call_id not in missing_function_call_ids
    ]

    # Validate every current execution candidate before any dynamic approval callback or
    # output-based replay suppression can run. This keeps a changed invocation under an approved
    # call ID from triggering sibling user code or hiding behind a previously committed output.
    for function_run in selectable_function_runs:
        context_wrapper._approved_tool_invocation_status(
            function_run.tool_call,
            tool_lookup_key=get_function_tool_lookup_key_for_tool(function_run.function_tool),
        )
    for handoff_run in reconciled_handoffs:
        context_wrapper._approved_tool_invocation_status(
            handoff_run.tool_call,
            invocation_role="handoff",
        )
    _validate_unresolved_function_calls(context_wrapper, missing_function_tools)

    pending_handoffs = [
        handoff
        for handoff in reconciled_handoffs
        if not handoff.tool_call.call_id
        or handoff.tool_call.call_id not in executed_handoff_call_ids
    ]
    _check_selected_handoff(pending_handoffs, run_config)

    # Older checkpoints can lose a handoff during live tool resolution without an
    # invocation binding error. Protect staged input before executing a terminal tool.
    if (
        run_state is not None
        and run_state._pending_input
        and not pending_handoffs
        and selectable_function_runs
        and any(isinstance(item, HandoffCallItem) for item in processed_response.new_items)
        and _tool_results_may_end_run(public_agent, selectable_function_runs)
    ):
        raise UserError(
            "Cannot resume with pending input because the handoff is no longer available "
            "and a tool result may end the run. Restore the handoff or clear the pending input."
        )

    function_tool_runs = await _select_function_tool_runs_for_resume(
        selectable_function_runs,
        deferred_agent_tools=deferred_agent_tools,
        approval_items_by_call_id=function_approval_items_by_call_id,
        context_wrapper=context_wrapper,
        needs_approval_checker=_function_requires_approval,
        output_exists_checker=_function_output_exists,
        record_rejection=_record_function_rejection,
        pending_interruption_adder=_add_pending_interruption,
        pending_item_builder=lambda run: ToolApprovalItem(
            agent=public_agent,
            raw_item=run.tool_call,
            tool_name=run.function_tool.name,
            tool_namespace=get_tool_call_namespace(run.tool_call),
            tool_origin=get_function_tool_origin(run.function_tool),
            tool_lookup_key=get_function_tool_lookup_key_for_call(run.tool_call),
            _allow_bare_name_alias=should_allow_bare_name_approval_alias(
                run.function_tool,
                available_function_tools,
            ),
        ),
    )

    pending_computer_actions: list[ToolRunComputerAction] = []
    for action in processed_response.computer_actions:
        call_id = _computer_call_id_from_run(action)
        if _computer_output_exists(call_id):
            continue
        pending_computer_actions.append(action)

    approved_shell_calls, rejected_shell_results = await _collect_runs_by_approval(
        processed_response.shell_calls,
        call_id_extractor=_shell_call_id_from_run,
        tool_name_resolver=_shell_tool_name,
        rejection_builder=_build_shell_rejection,
        context_wrapper=context_wrapper,
        approval_items_by_call_id=approval_items_by_call_id,
        agent=public_agent,
        pending_interruption_adder=_add_pending_interruption,
        needs_approval_checker=_shell_needs_approval,
        output_exists_checker=_shell_output_exists,
    )

    approved_apply_patch_calls, rejected_apply_patch_results = await _collect_runs_by_approval(
        processed_response.apply_patch_calls,
        call_id_extractor=_apply_patch_call_id_from_run,
        tool_name_resolver=_apply_patch_tool_name,
        rejection_builder=_build_apply_patch_rejection,
        context_wrapper=context_wrapper,
        approval_items_by_call_id=approval_items_by_call_id,
        agent=public_agent,
        pending_interruption_adder=_add_pending_interruption,
        needs_approval_checker=_apply_patch_needs_approval,
        output_exists_checker=_apply_patch_output_exists,
    )

    approved_custom_tool_calls, rejected_custom_tool_results = await _collect_runs_by_approval(
        processed_response.custom_tool_calls,
        call_id_extractor=_custom_call_id_from_run,
        tool_name_resolver=_custom_tool_name,
        rejection_builder=_build_custom_rejection,
        context_wrapper=context_wrapper,
        approval_items_by_call_id=approval_items_by_call_id,
        agent=public_agent,
        pending_interruption_adder=_add_pending_interruption,
        needs_approval_checker=_custom_tool_needs_approval,
        output_exists_checker=_custom_tool_output_exists,
    )

    plan = _build_plan_for_resume_turn(
        processed_response=processed_response,
        agent=public_agent,
        context_wrapper=context_wrapper,
        approval_items_by_call_id=approval_items_by_call_id,
        pending_interruptions=pending_interruptions,
        pending_interruption_adder=_add_pending_interruption,
        function_runs=function_tool_runs,
        computer_actions=pending_computer_actions,
        custom_tool_calls=approved_custom_tool_calls,
        shell_calls=approved_shell_calls,
        apply_patch_calls=approved_apply_patch_calls,
    )
    plan.deferred_agent_tools = deferred_agent_tools
    missing_output_items = await _build_tool_not_found_output_items(
        agent=public_agent,
        calls=missing_function_tools,
        context_wrapper=context_wrapper,
        run_config=run_config,
        commit=committer.formatted,
    )

    approved_native_calls: list[ToolRunShellCall | ToolRunApplyPatchCall] = [
        *approved_shell_calls,
        *approved_apply_patch_calls,
    ]
    for current_call, nested_result in pending_nested_transfers:
        record_agent_tool_run_result(
            current_call,
            nested_result,
            scope_id=tool_state_scope_id,
        )
    processed_response.functions = reconciled_functions
    processed_response.handoffs = reconciled_handoffs
    processed_response.function_tools_not_found = missing_function_tools
    dropped_nested_call_ids: set[int] = set()
    for stale_call in pending_nested_drops:
        if id(stale_call) in dropped_nested_call_ids:
            continue
        dropped_nested_call_ids.add(id(stale_call))
        _drop_stable_nested_result(stale_call)

    # Keep completed formatter effects if a sibling fails validation. A rejection
    # with no callback is still reversible until the turn commits normally.
    if not _in_run_scope() and (
        processed_response.shell_calls or processed_response.apply_patch_calls
    ):
        for rejected_output in [
            *rejected_function_outputs,
            *rejected_shell_results,
            *rejected_apply_patch_results,
            *rejected_custom_tool_results,
            *rejected_custom_approval_outputs,
            *missing_output_items,
        ]:
            committer.formatted(rejected_output)
    _validate_native_bindings()

    prior_child_results = (
        [_cached_nested_result(run) for run in function_tool_runs]
        if carried_nested_interruptions
        else []
    )

    for native_run in approved_native_calls:
        native_run._validate_binding = _validate_native_bindings

    try:
        (
            function_results,
            tool_input_guardrail_results,
            tool_output_guardrail_results,
            computer_results,
            custom_tool_results,
            shell_results,
            apply_patch_results,
            _local_shell_results,
        ) = await _execute_tool_plan(
            plan=plan,
            retryable=run_state is not None,
            bindings=bindings,
            hooks=hooks,
            context_wrapper=context_wrapper,
            run_config=run_config,
            tool_output_committer=committer,
            on_tool_error_selected=on_tool_error_selected,
            tool_input_guardrail_results=committer.input_checks,
            tool_output_guardrail_results=committer.output_checks,
        )
    except BaseException:
        committer.close(
            run_state, committed_tool_outputs, for_client_replay=not server_manages_conversation
        )
        raise
    finally:
        for native_run in approved_native_calls:
            native_run._validate_binding = None

    if carried_nested_interruptions:
        # A resumed child publishes its current approvals. The parent's carried
        # copies remain pending until it publishes a result. An in-flight checkpoint
        # can also be returned after a child fails, so it is not a publication.
        replaced_child_results = {
            id(previous)
            for previous, current in zip(prior_child_results, function_results, strict=True)
            if previous is not None
            and current.agent_run_result is not None
            and current.agent_run_result is not previous
            and get_agent_tool_resume_state(current.agent_run_result) is None
        }
        superseded_items = {
            item: owner.item
            for item, owner in carried_nested_interruptions.items()
            if id(owner.child_result) in replaced_child_results
        }
        if superseded_items:
            pending_interruptions[:] = [
                item for item in pending_interruptions if item not in superseded_items
            ]
            pending_interruption_keys.difference_update(superseded_items.values())

    for interruption in _collect_tool_interruptions(
        function_results=function_results,
        custom_tool_results=custom_tool_results,
        shell_results=shell_results,
        apply_patch_results=apply_patch_results,
    ):
        _add_pending_interruption(interruption)

    # Planning used the complete checkpoint to skip completed calls. Move recovered
    # items into this turn's delta so normal filtering, persistence and events own them.
    recovered_ids = {id(item) for item in recovered_items}
    original_pre_step_items = [
        item for item in original_pre_step_items if id(item) not in recovered_ids
    ]
    new_items, append_if_new = _make_unique_item_appender(original_pre_step_items)
    if (
        isinstance(current_step, NextStepInterruption)
        and current_step.response_accepted
        and not response_boundary.unpublished_prefix
    ):
        # The model's calls were accepted before the callback failed. Publish
        # them alongside their outcomes without repeating an older saved call.
        for item in _dedupe_tool_call_items(
            existing_items=original_pre_step_items,
            new_items=processed_response.new_items,
            skipped_raw_item_ids=set(),
        ):
            append_if_new(item)
    for item in recovered_items:
        append_if_new(item)

    function_result_items = _build_tool_result_items(
        function_results=function_results,
        computer_results=[],
        custom_tool_results=[],
        shell_results=[],
        apply_patch_results=[],
        local_shell_results=[],
    )
    function_outcomes = [
        *function_result_items,
        *missing_output_items,
        *rejected_function_outputs,
    ]
    function_outcomes.sort(
        key=lambda item: call_positions.get(
            extract_tool_call_id(getattr(item, "raw_item", None)) or "",
            len(call_positions),
        )
    )
    for item in function_outcomes:
        append_if_new(item)
    for item in _build_tool_result_items(
        function_results=[],
        computer_results=computer_results,
        custom_tool_results=custom_tool_results,
        shell_results=shell_results,
        apply_patch_results=apply_patch_results,
        local_shell_results=[],
    ):
        append_if_new(item)
    for pending_item in pending_interruptions:
        append_if_new(pending_item)
    for shell_rejection in rejected_shell_results:
        append_if_new(shell_rejection)
    for custom_tool_rejection in rejected_custom_tool_results:
        append_if_new(custom_tool_rejection)
    for custom_tool_rejection in rejected_custom_approval_outputs:
        append_if_new(custom_tool_rejection)
    for apply_patch_rejection in rejected_apply_patch_results:
        append_if_new(apply_patch_rejection)
    for approved_response in plan.approved_mcp_responses:
        append_if_new(approved_response)

    def _checkpoint_new_items() -> None:
        if run_state is not None:
            run_state._generated_items = order_current_turn_tool_outputs(
                [*original_pre_step_items, *new_items],
                start=generated_output_start,
                call_positions=call_positions,
                published_items=(
                    run_state._session_items[session_output_start:]
                    if session_output_start is not None
                    else ()
                ),
            )
            # A retry skips checkpointed results, including hosted approval responses.
            # Retain them in the withheld batch before later callbacks can fail.
            extend_held_session_write(
                run_state,
                run_items=new_items,
                reasoning_item_id_policy=run_state._reasoning_item_id_policy,
            )
        _register_tool_call_items(context_wrapper, new_items)

    _checkpoint_new_items()

    def _commit_missing_state(result: SingleStepResult) -> SingleStepResult:
        result.has_recovered_items = bool(recovered_items)
        _checkpoint_new_items()
        if missing_function_call_ids:
            processed_response.functions = [
                run
                for run in processed_response.functions
                if run.tool_call.call_id not in missing_function_call_ids
            ]
        for call in missing_state_calls:
            _drop_stable_nested_result(call)
        if run_state is not None and committed_tool_outputs and not response_boundary.proven:
            run_state._terminal_unrecoverable = False
        return result

    processed_response.interruptions = pending_interruptions
    if pending_interruptions:
        return _commit_missing_state(
            SingleStepResult(
                original_input=original_input,
                model_response=new_response,
                pre_step_items=original_pre_step_items,
                new_step_items=new_items,
                next_step=NextStepInterruption(interruptions=list(pending_interruptions)),
                tool_input_guardrail_results=tool_input_guardrail_results,
                tool_output_guardrail_results=tool_output_guardrail_results,
                processed_response=processed_response,
            )
        )

    requests = plan.mcp_requests_with_callback
    if requests and recovered_items:
        recovered_outputs = _build_tool_output_index(recovered_items)
        requests = [
            request
            for request in requests
            if ("mcp_approval_response", extract_mcp_request_id_from_run(request))
            not in recovered_outputs
        ]
    await _append_mcp_callback_results(
        agent=public_agent,
        requests=requests,
        context_wrapper=context_wrapper,
        append_item=append_if_new,
        validate_settings=lambda: validate_tool_settings(
            public_agent, run_config, bindings.model_settings_overrides
        ),
    )
    _checkpoint_new_items()
    (
        pending_hosted_mcp_approvals,
        pending_hosted_mcp_approval_ids,
    ) = process_hosted_mcp_approvals(
        original_pre_step_items=original_pre_step_items,
        mcp_approval_requests=processed_response.mcp_approval_requests,
        context_wrapper=context_wrapper,
        agent=public_agent,
        append_item=append_if_new,
    )

    pre_step_items = [
        item
        for item in original_pre_step_items
        if should_keep_hosted_mcp_item(
            item,
            pending_hosted_mcp_approvals=pending_hosted_mcp_approvals,
            pending_hosted_mcp_approval_ids=pending_hosted_mcp_approval_ids,
        )
    ]

    if rejected_function_call_ids:
        pre_step_items = [
            item
            for item in pre_step_items
            if not (
                item.type == "tool_call_output_item"
                and (
                    extract_tool_call_id(getattr(item, "raw_item", None))
                    in rejected_function_call_ids
                )
            )
        ]

    if rerun_function_call_ids:
        pre_step_items = [
            item
            for item in pre_step_items
            if not (
                item.type == "tool_call_output_item"
                and (
                    extract_tool_call_id(getattr(item, "raw_item", None)) in rerun_function_call_ids
                )
            )
        ]

    if pending_handoffs:
        _bind_handoff_search_occurrences(
            response_boundary.items, original_pre_step_items, response_boundary.generated_start
        )

        def _commit_handoff_output(
            _handoff_output: HandoffOutputItem,
            new_agent: Agent[Any],
        ) -> None:
            _checkpoint_new_items()
            # Scoped retries activate the destination with its prepared input.
            if run_state is not None and retained_plan is None:
                run_state._current_agent = new_agent

        return _commit_missing_state(
            await execute_handoffs_call(
                public_agent=public_agent,
                original_input=original_input,
                pre_step_items=pre_step_items,
                new_step_items=new_items,
                new_response=new_response,
                run_handoffs=pending_handoffs,
                hooks=hooks,
                context_wrapper=context_wrapper,
                run_config=run_config,
                server_manages_conversation=server_manages_conversation,
                nest_handoff_history_fn=nest_handoff_history_fn,
                tool_input_guardrail_results=tool_input_guardrail_results,
                tool_output_guardrail_results=tool_output_guardrail_results,
                handoff_output_committer=_commit_handoff_output,
                is_resumed=True,
                run_state=run_state,
            )
        )

    # Completed siblings are deliberately skipped during resumed execution, but their
    # results still participate in the interrupted turn's final-output decision.
    results_by_call_id = {
        extract_tool_call_id(result.run_item.raw_item): result
        for result in function_results
        if result.run_item is not None
    }
    completed_outputs = {
        item.call_id: item
        for item in [*original_pre_step_items, *new_items]
        if isinstance(item, ToolCallOutputItem)
        and get_mapping_or_attr(item.raw_item, "type") == "function_call_output"
    }
    turn_function_results = []
    for run in sorted(
        selectable_function_runs,
        key=lambda run: call_positions.get(run.tool_call.call_id, len(call_positions)),
    ):
        call_id = run.tool_call.call_id
        result = results_by_call_id.get(call_id)
        if result is not None:
            turn_function_results.append(result)
        elif (output_item := completed_outputs.get(call_id)) is not None:
            turn_function_results.append(
                FunctionToolResult(
                    tool=run.function_tool, output=output_item.output, run_item=output_item
                )
            )

    tool_final_output = await _maybe_finalize_from_tool_results(
        public_agent=public_agent,
        original_input=original_input,
        new_response=new_response,
        pre_step_items=pre_step_items,
        new_step_items=new_items,
        function_results=turn_function_results,
        hooks=hooks,
        context_wrapper=context_wrapper,
        tool_input_guardrail_results=tool_input_guardrail_results,
        tool_output_guardrail_results=tool_output_guardrail_results,
    )
    if tool_final_output is not None:
        return _commit_missing_state(tool_final_output)

    return _commit_missing_state(
        SingleStepResult(
            original_input=original_input,
            model_response=new_response,
            pre_step_items=pre_step_items,
            new_step_items=new_items,
            next_step=NextStepRunAgain(),
            tool_input_guardrail_results=tool_input_guardrail_results,
            tool_output_guardrail_results=tool_output_guardrail_results,
        )
    )


def process_model_response(
    *,
    agent: Agent[Any],
    all_tools: list[Tool],
    response: ModelResponse,
    output_schema: AgentOutputSchemaBase | None,
    handoffs: list[Handoff],
    existing_items: Sequence[RunItem] | None = None,
    run_config: RunConfig | None = None,
    server_manages_conversation: bool = False,
    server_managed_input_items: Sequence[Any] | None = None,
    allow_apply_patch_function_fallback: bool = True,
) -> ProcessedResponse:
    return _classify_model_response(
        agent=agent,
        all_tools=all_tools,
        response=response,
        output_schema=output_schema,
        handoffs=handoffs,
        history=_ResponseHistory(
            existing_items or (),
            server_managed_input_items or (),
            server_manages_conversation=server_manages_conversation,
        ),
        run_config=run_config,
        allow_apply_patch_function_fallback=allow_apply_patch_function_fallback,
    )


def _classify_model_response(
    *,
    agent: Agent[Any],
    all_tools: list[Tool],
    response: ModelResponse,
    output_schema: AgentOutputSchemaBase | None,
    handoffs: list[Handoff],
    history: _ResponseHistory,
    run_config: RunConfig | None,
    allow_apply_patch_function_fallback: bool,
) -> ProcessedResponse:
    items: list[RunItem] = []

    run_handoffs = []
    functions = []
    computer_actions = []
    custom_tool_calls = []
    local_shell_calls = []
    shell_calls = []
    apply_patch_calls = []
    mcp_approval_requests = []
    function_tools_not_found = []
    tools_used: list[str] = []
    handoff_map = {handoff.tool_name: handoff for handoff in handoffs}
    function_map = build_function_tool_lookup_map(
        [tool for tool in all_tools if isinstance(tool, FunctionTool)]
    )
    custom_tool_map = {tool.name: tool for tool in all_tools if isinstance(tool, CustomTool)}
    computer_tool = next((tool for tool in all_tools if isinstance(tool, ComputerTool)), None)
    local_shell_tool = next((tool for tool in all_tools if isinstance(tool, LocalShellTool)), None)
    shell_tool = next((tool for tool in all_tools if isinstance(tool, ShellTool)), None)
    apply_patch_tool = next((tool for tool in all_tools if isinstance(tool, ApplyPatchTool)), None)
    code_interpreter_tool = next(
        (tool for tool in all_tools if isinstance(tool, CodeInterpreterTool)),
        None,
    )
    programmatic_tool = next(
        (tool for tool in all_tools if isinstance(tool, ProgrammaticToolCallingTool)), None
    )
    hosted_mcp_server_map = {
        tool.tool_config["server_label"]: tool
        for tool in all_tools
        if isinstance(tool, HostedMCPTool)
    }
    hosted_mcp_tool_metadata = history.mcp_tools
    hosted_mcp_tool_metadata.update(collect_mcp_list_tools_metadata(response.output))

    program_call_ids = history.program_ids
    completed_program_call_ids = history.completed_program_ids
    _, response_completed_program_call_ids = _collect_program_parent_state(response.output)

    for output_index, output in enumerate(response._ordered_output()):
        output_type = get_mapping_or_attr(output, "type")
        logger.debug(
            "Processing output item type=%s class=%s",
            output_type,
            output.__class__.__name__ if hasattr(output, "__class__") else type(output),
        )
        caller = get_mapping_or_attr(output, "caller")
        is_program_owned = get_mapping_or_attr(caller, "type") == "program"
        if (
            output_type in ("program", "program_output") or is_program_owned
        ) and programmatic_tool is None:
            tools_used.append("programmatic_tool_calling")
            _error_tracing.attach_error_to_current_span(
                SpanError(
                    message="Programmatic tool not found",
                    data={},
                )
            )
            raise ModelBehaviorError(
                f"Model produced {output_type} item without a programmatic_tool_calling tool."
            )
        if is_program_owned:
            ensure_programmatic_tool_call_parent(
                tool_call=output,
                programmatic_tool_present=programmatic_tool is not None,
                program_call_ids=program_call_ids,
                completed_program_call_ids=(
                    completed_program_call_ids | response_completed_program_call_ids
                ),
                agent_name=agent.name,
            )
        if output_type == "program":
            call_id = get_mapping_or_attr(output, "call_id")
            if not isinstance(call_id, str) or not call_id:
                _error_tracing.attach_error_to_current_span(
                    SpanError(
                        message="Program call ID missing",
                        data={"call_id": call_id},
                    )
                )
                raise ModelBehaviorError("Model produced program item without a valid call_id.")
            program_call_ids.add(call_id)
            items.append(ToolCallItem(raw_item=cast(Program, output), agent=agent))
            tools_used.append("programmatic_tool_calling")
            continue
        if output_type == "program_output":
            call_id = get_mapping_or_attr(output, "call_id")
            if not isinstance(call_id, str) or call_id not in program_call_ids:
                _error_tracing.attach_error_to_current_span(
                    SpanError(
                        message="Program parent not found",
                        data={
                            "output_type": output_type,
                            "call_id": call_id,
                        },
                    )
                )
                raise ModelBehaviorError(
                    "Model produced program_output item that does not match a parent program item."
                )
            if call_id in completed_program_call_ids:
                _error_tracing.attach_error_to_current_span(
                    SpanError(
                        message="Program parent already completed",
                        data={
                            "output_type": output_type,
                            "call_id": call_id,
                        },
                    )
                )
                raise ModelBehaviorError(
                    "Model produced program_output item whose parent program is already completed."
                )
            status = get_mapping_or_attr(output, "status")
            if status not in ("completed", "incomplete"):
                _error_tracing.attach_error_to_current_span(
                    SpanError(
                        message="Program output status invalid",
                        data={
                            "call_id": call_id,
                            "status": status,
                        },
                    )
                )
                raise ModelBehaviorError(
                    "Model produced program_output item without a valid status."
                )
            result = get_mapping_or_attr(output, "result")
            if not isinstance(result, str):
                _error_tracing.attach_error_to_current_span(
                    SpanError(
                        message="Program output result invalid",
                        data={
                            "call_id": call_id,
                            "result_type": type(result).__name__,
                        },
                    )
                )
                raise ModelBehaviorError(
                    "Model produced program_output item without a string result."
                )
            items.append(
                ToolCallOutputItem(
                    raw_item=cast(ProgramOutput, output),
                    output=result,
                    agent=agent,
                )
            )
            if status == "completed":
                completed_program_call_ids.add(call_id)
            tools_used.append("programmatic_tool_calling")
            continue
        if output_type == "shell_call":
            if isinstance(output, dict):
                shell_call_raw = dict(output)
            elif hasattr(output, "model_dump"):
                shell_call_raw = cast(Any, output).model_dump(exclude_unset=True)
            else:
                shell_call_raw = {
                    "type": "shell_call",
                    "id": get_mapping_or_attr(output, "id"),
                    "call_id": get_mapping_or_attr(output, "call_id"),
                    "status": get_mapping_or_attr(output, "status"),
                    "action": get_mapping_or_attr(output, "action"),
                    "environment": get_mapping_or_attr(output, "environment"),
                    "created_by": get_mapping_or_attr(output, "created_by"),
                }
            shell_call_raw.pop("created_by", None)
            if shell_tool is None:
                tools_used.append("shell")
                _error_tracing.attach_error_to_current_span(
                    SpanError(
                        message="Shell tool not found",
                        data={},
                    )
                )
                raise ModelBehaviorError("Model produced shell call without a shell tool.")
            items.append(
                ToolCallItem(
                    raw_item=cast(Any, shell_call_raw),
                    agent=agent,
                    _resolved_tool_name=shell_tool.name,
                )
            )
            ensure_tool_caller_allowed(
                tool_call=output,
                allowed_callers=shell_tool.allowed_callers,
                tool_name=shell_tool.name,
                agent_name=agent.name,
            )
            tools_used.append(shell_tool.name)
            shell_environment = shell_tool.environment
            if shell_environment is None or shell_environment["type"] != "local":
                logger.debug(
                    "Skipping local shell execution for hosted shell tool %s", shell_tool.name
                )
                continue
            if shell_tool.executor is None:
                _error_tracing.attach_error_to_current_span(
                    SpanError(
                        message="Local shell executor not found",
                        data={},
                    )
                )
                raise ModelBehaviorError(
                    "Model produced local shell call without a local shell executor."
                )
            call_identifier = get_mapping_or_attr(output, "call_id")
            logger.debug("Queuing shell_call %s", call_identifier)
            shell_calls.append(ToolRunShellCall(tool_call=output, shell_tool=shell_tool))
            continue
        if output_type == "shell_call_output" and isinstance(
            output, dict | ResponseFunctionShellToolCallOutput
        ):
            ensure_tool_caller_allowed(
                tool_call=output,
                allowed_callers=shell_tool.allowed_callers if shell_tool is not None else None,
                tool_name=shell_tool.name if shell_tool is not None else "shell",
                agent_name=agent.name,
            )
            tools_used.append(shell_tool.name if shell_tool is not None else "shell")
            if isinstance(output, dict):
                shell_output_raw = dict(output)
            else:
                shell_output_raw = output.model_dump(exclude_unset=True)
            shell_output_raw.pop("created_by", None)
            shell_outputs = shell_output_raw.get("output")
            if isinstance(shell_outputs, list):
                for shell_output in shell_outputs:
                    if isinstance(shell_output, dict):
                        shell_output.pop("created_by", None)
            items.append(
                ToolCallOutputItem(
                    raw_item=cast(Any, shell_output_raw),
                    output=shell_output_raw.get("output"),
                    agent=agent,
                )
            )
            continue
        if output_type == "apply_patch_call":
            if isinstance(output, dict):
                apply_patch_call_raw = dict(output)
            elif hasattr(output, "model_dump"):
                apply_patch_call_raw = cast(Any, output).model_dump(exclude_unset=True)
            else:
                apply_patch_call_raw = {
                    "type": "apply_patch_call",
                    "id": get_mapping_or_attr(output, "id"),
                    "call_id": get_mapping_or_attr(output, "call_id"),
                    "status": get_mapping_or_attr(output, "status"),
                    "operation": get_mapping_or_attr(output, "operation"),
                    "created_by": get_mapping_or_attr(output, "created_by"),
                }
            apply_patch_call_raw.pop("created_by", None)
            if apply_patch_tool is not None:
                ensure_tool_caller_allowed(
                    tool_call=apply_patch_call_raw,
                    allowed_callers=apply_patch_tool.allowed_callers,
                    tool_name=apply_patch_tool.name,
                    agent_name=agent.name,
                )
                items.append(
                    ToolCallItem(
                        raw_item=cast(Any, apply_patch_call_raw),
                        agent=agent,
                        _resolved_tool_name=apply_patch_tool.name,
                    )
                )
                tools_used.append(apply_patch_tool.name)
                call_identifier = get_mapping_or_attr(apply_patch_call_raw, "call_id")
                logger.debug("Queuing apply_patch_call %s", call_identifier)
                apply_patch_calls.append(
                    ToolRunApplyPatchCall(
                        tool_call=apply_patch_call_raw,
                        apply_patch_tool=apply_patch_tool,
                    )
                )
            else:
                tools_used.append("apply_patch")
                _error_tracing.attach_error_to_current_span(
                    SpanError(
                        message="Apply patch tool not found",
                        data={},
                    )
                )
                raise ModelBehaviorError(
                    "Model produced apply_patch call without an apply_patch tool."
                )
            continue
        if output_type == "compaction":
            if isinstance(output, dict):
                compaction_raw = dict(output)
            elif isinstance(output, ResponseCompactionItem):
                compaction_raw = output.model_dump(exclude_unset=True)
            else:
                logger.warning("Unexpected compaction output type, ignoring: %s", type(output))
                continue
            compaction_raw.pop("created_by", None)
            items.append(
                CompactionItem(agent=agent, raw_item=cast(TResponseInputItem, compaction_raw))
            )
            continue
        if output_type == "tool_search_call":
            ensure_tool_caller_allowed(
                tool_call=output,
                allowed_callers=None,
                tool_name="tool_search",
                agent_name=agent.name,
            )
            tool_search_call_raw = coerce_tool_search_call_raw_item(output)
            if get_mapping_or_attr(tool_search_call_raw, "execution") == "client":
                raise ModelBehaviorError(
                    "Client-executed tool_search calls are not supported by the standard "
                    "agent runner. Handle the tool_search_call yourself and return a matching "
                    "tool_search_output item with the same call_id."
                )
            items.append(ToolSearchCallItem(raw_item=tool_search_call_raw, agent=agent))
            tools_used.append("tool_search")
            continue
        if output_type == "tool_search_output":
            ensure_tool_caller_allowed(
                tool_call=output,
                allowed_callers=None,
                tool_name="tool_search",
                agent_name=agent.name,
            )
            items.append(
                ToolSearchOutputItem(
                    raw_item=coerce_tool_search_output_raw_item(output),
                    agent=agent,
                )
            )
            tools_used.append("tool_search")
            continue
        if isinstance(output, ResponseOutputMessage):
            items.append(MessageOutputItem(raw_item=output, agent=agent))
        elif isinstance(output, ResponseFileSearchToolCall):
            ensure_tool_caller_allowed(
                tool_call=output,
                allowed_callers=None,
                tool_name="file_search",
                agent_name=agent.name,
            )
            items.append(ToolCallItem(raw_item=output, agent=agent))
            tools_used.append("file_search")
        elif isinstance(output, ResponseFunctionWebSearch):
            ensure_tool_caller_allowed(
                tool_call=output,
                allowed_callers=None,
                tool_name="web_search",
                agent_name=agent.name,
            )
            items.append(ToolCallItem(raw_item=output, agent=agent))
            tools_used.append("web_search")
        elif _persistent_reasoning.is_replay_output(output):
            replay_item = output.model_dump(exclude_unset=True, by_alias=True)
            items.append(ProviderItem(agent=agent, raw_item=replay_item))
        elif isinstance(output, ResponseReasoningItem):
            items.append(ReasoningItem(raw_item=output, agent=agent))
        elif isinstance(output, ResponseComputerToolCall):
            if computer_tool is None:
                tools_used.append("computer")
                _error_tracing.attach_error_to_current_span(
                    SpanError(
                        message="Computer tool not found",
                        data={},
                    )
                )
                raise ModelBehaviorError("Model produced computer action without a computer tool.")
            ensure_tool_caller_allowed(
                tool_call=output,
                allowed_callers=None,
                tool_name=computer_tool.name,
                agent_name=agent.name,
            )
            items.append(
                ToolCallItem(
                    raw_item=output,
                    agent=agent,
                    _resolved_tool_name=computer_tool.name,
                )
            )
            tools_used.append(computer_tool.name)
            computer_actions.append(
                ToolRunComputerAction(tool_call=output, computer_tool=computer_tool)
            )
        elif isinstance(output, McpApprovalRequest):
            if output.server_label not in hosted_mcp_server_map:
                _error_tracing.attach_error_to_current_span(
                    SpanError(
                        message="MCP server label not found",
                        data={"server_label": output.server_label},
                    )
                )
                raise ModelBehaviorError(f"MCP server label {output.server_label} not found")
            server = hosted_mcp_server_map[output.server_label]
            ensure_tool_caller_allowed(
                tool_call=output,
                allowed_callers=server.tool_config.get("allowed_callers"),
                tool_name=server.name,
                agent_name=agent.name,
            )
            items.append(MCPApprovalRequestItem(raw_item=output, agent=agent))
            mcp_approval_requests.append(
                ToolRunMCPApprovalRequest(
                    request_item=output,
                    mcp_tool=server,
                )
            )
            if server.on_approval_request is None:
                logger.debug(
                    "Hosted MCP server %s has no on_approval_request hook; approvals will be "
                    "surfaced as interruptions for the caller to handle.",
                    output.server_label,
                )
        elif isinstance(output, McpListTools):
            mcp_server = hosted_mcp_server_map.get(output.server_label)
            ensure_tool_caller_allowed(
                tool_call=output,
                allowed_callers=(
                    mcp_server.tool_config.get("allowed_callers")
                    if mcp_server is not None
                    else None
                ),
                tool_name=mcp_server.name if mcp_server is not None else "hosted_mcp",
                agent_name=agent.name,
            )
            items.append(MCPListToolsItem(raw_item=output, agent=agent))
        elif isinstance(output, McpCall):
            mcp_server = hosted_mcp_server_map.get(output.server_label)
            ensure_tool_caller_allowed(
                tool_call=output,
                allowed_callers=(
                    mcp_server.tool_config.get("allowed_callers")
                    if mcp_server is not None
                    else None
                ),
                tool_name=mcp_server.name if mcp_server is not None else "hosted_mcp",
                agent_name=agent.name,
            )
            metadata = hosted_mcp_tool_metadata.get((output.server_label, output.name))
            items.append(
                ToolCallItem(
                    raw_item=output,
                    agent=agent,
                    description=metadata.description if metadata is not None else None,
                    title=metadata.title if metadata is not None else None,
                    tool_origin=ToolOrigin(
                        type=ToolOriginType.MCP,
                        mcp_server_name=output.server_label,
                    ),
                )
            )
            tools_used.append("mcp")
        elif isinstance(output, ImageGenerationCall):
            ensure_tool_caller_allowed(
                tool_call=output,
                allowed_callers=None,
                tool_name="image_generation",
                agent_name=agent.name,
            )
            items.append(ToolCallItem(raw_item=output, agent=agent))
            tools_used.append("image_generation")
        elif isinstance(output, ResponseCodeInterpreterToolCall):
            ensure_tool_caller_allowed(
                tool_call=output,
                allowed_callers=(
                    code_interpreter_tool.tool_config.get("allowed_callers")
                    if code_interpreter_tool is not None
                    else None
                ),
                tool_name=(
                    code_interpreter_tool.name
                    if code_interpreter_tool is not None
                    else "code_interpreter"
                ),
                agent_name=agent.name,
            )
            items.append(ToolCallItem(raw_item=output, agent=agent))
            tools_used.append("code_interpreter")
        elif isinstance(output, LocalShellCall):
            if local_shell_tool is not None:
                ensure_tool_caller_allowed(
                    tool_call=output,
                    allowed_callers=None,
                    tool_name=local_shell_tool.name,
                    agent_name=agent.name,
                )
                items.append(
                    ToolCallItem(
                        raw_item=output,
                        agent=agent,
                        _resolved_tool_name=local_shell_tool.name,
                    )
                )
                tools_used.append("local_shell")
                local_shell_calls.append(
                    ToolRunLocalShellCall(tool_call=output, local_shell_tool=local_shell_tool)
                )
            elif shell_tool is not None:
                ensure_tool_caller_allowed(
                    tool_call=output,
                    allowed_callers=shell_tool.allowed_callers,
                    tool_name=shell_tool.name,
                    agent_name=agent.name,
                )
                items.append(
                    ToolCallItem(
                        raw_item=output,
                        agent=agent,
                        _resolved_tool_name=shell_tool.name,
                    )
                )
                tools_used.append(shell_tool.name)
                shell_calls.append(ToolRunShellCall(tool_call=output, shell_tool=shell_tool))
            else:
                tools_used.append("local_shell")
                _error_tracing.attach_error_to_current_span(
                    SpanError(
                        message="Local shell tool not found",
                        data={},
                    )
                )
                raise ModelBehaviorError(
                    "Model produced local shell call without a local shell tool."
                )
        elif isinstance(output, ResponseCustomToolCall):
            custom_tool = custom_tool_map.get(output.name)
            if custom_tool is not None:
                ensure_tool_caller_allowed(
                    tool_call=output,
                    allowed_callers=custom_tool.allowed_callers,
                    tool_name=custom_tool.name,
                    agent_name=agent.name,
                )
                items.append(ToolCallItem(raw_item=cast(Any, output), agent=agent))
                tools_used.append(custom_tool.name)
                custom_tool_calls.append(ToolRunCustom(tool_call=output, custom_tool=custom_tool))
            elif is_apply_patch_name(output.name, apply_patch_tool):
                pseudo_call = normalize_apply_patch_fallback_call(output)
                assert pseudo_call is not None
                if apply_patch_tool is not None:
                    ensure_tool_caller_allowed(
                        tool_call=pseudo_call,
                        allowed_callers=apply_patch_tool.allowed_callers,
                        tool_name=apply_patch_tool.name,
                        agent_name=agent.name,
                    )
                    items.append(
                        ToolCallItem(
                            raw_item=cast(Any, pseudo_call),
                            agent=agent,
                            _resolved_tool_name=apply_patch_tool.name,
                        )
                    )
                    tools_used.append(apply_patch_tool.name)
                    apply_patch_calls.append(
                        ToolRunApplyPatchCall(
                            tool_call=pseudo_call,
                            apply_patch_tool=apply_patch_tool,
                        )
                    )
                else:
                    tools_used.append("apply_patch")
                    _error_tracing.attach_error_to_current_span(
                        SpanError(
                            message="Apply patch tool not found",
                            data={},
                        )
                    )
                    raise ModelBehaviorError(
                        "Model produced apply_patch call without an apply_patch tool."
                    )
            else:
                items.append(ToolCallItem(raw_item=cast(Any, output), agent=agent))
                _error_tracing.attach_error_to_current_span(
                    SpanError(
                        message="Custom tool not found",
                        data={"tool_name": output.name},
                    )
                )
                raise ModelBehaviorError(f"Tool {output.name} not found in agent {agent.name}")
        elif (
            isinstance(output, ResponseFunctionToolCall)
            and allow_apply_patch_function_fallback
            and is_apply_patch_name(output.name, apply_patch_tool)
            and get_function_tool_lookup_key_for_call(output) not in function_map
        ):
            pseudo_call = normalize_apply_patch_fallback_call(output)
            assert pseudo_call is not None
            if apply_patch_tool is not None:
                ensure_tool_caller_allowed(
                    tool_call=pseudo_call,
                    allowed_callers=apply_patch_tool.allowed_callers,
                    tool_name=apply_patch_tool.name,
                    agent_name=agent.name,
                )
                items.append(
                    ToolCallItem(
                        raw_item=cast(Any, pseudo_call),
                        agent=agent,
                        _resolved_tool_name=apply_patch_tool.name,
                    )
                )
                tools_used.append(apply_patch_tool.name)
                apply_patch_calls.append(
                    ToolRunApplyPatchCall(tool_call=pseudo_call, apply_patch_tool=apply_patch_tool)
                )
            else:
                tools_used.append("apply_patch")
                _error_tracing.attach_error_to_current_span(
                    SpanError(
                        message="Apply patch tool not found",
                        data={},
                    )
                )
                raise ModelBehaviorError(
                    "Model produced apply_patch call without an apply_patch tool."
                )
            continue

        elif not isinstance(output, ResponseFunctionToolCall):
            logger.warning("Unexpected output type, ignoring: %s", type(output))
            continue

        if not isinstance(output, ResponseFunctionToolCall):
            continue

        tools_used.append(get_tool_call_trace_name(output) or output.name)
        qualified_output_name = get_tool_call_qualified_name(output)

        if is_handoff_tool_call(output, handoff_map):
            ensure_tool_caller_allowed(
                tool_call=output,
                allowed_callers=None,
                tool_name=output.name,
                agent_name=agent.name,
            )
            items.append(HandoffCallItem(raw_item=output, agent=agent))
            handoff = ToolRunHandoff(
                tool_call=output,
                handoff=handoff_map[output.name],
            )
            run_handoffs.append(handoff)
        else:
            lookup_key = get_function_tool_lookup_key_for_call(output)
            func_tool = function_map.get(lookup_key) if lookup_key is not None else None
            if func_tool is None:
                if output_schema is not None and output.name == "json_tool_call":
                    synthetic_tool = build_litellm_json_tool_call(output)
                    ensure_tool_caller_allowed(
                        tool_call=output,
                        allowed_callers=None,
                        tool_name=synthetic_tool.name,
                        agent_name=agent.name,
                    )
                    items.append(
                        ToolCallItem(
                            raw_item=output,
                            agent=agent,
                            description=synthetic_tool.description,
                            tool_origin=get_function_tool_origin(synthetic_tool),
                        )
                    )
                    functions.append(
                        ToolRunFunction(
                            tool_call=output,
                            function_tool=synthetic_tool,
                        )
                    )
                    continue
                _error_tracing.attach_error_to_current_span(
                    SpanError(
                        message="Tool not found",
                        data={"tool_name": qualified_output_name or output.name},
                    )
                )
                if run_config is not None and (
                    run_config.tool_not_found_behavior == "return_error_to_model"
                ):
                    tool_name = qualified_output_name or output.name
                    items.append(ToolCallItem(raw_item=output, agent=agent))
                    function_tools_not_found.append(
                        ToolRunFunctionNotFound(tool_call=output, tool_name=tool_name)
                    )
                    continue
                error = (
                    f"Tool {qualified_output_name or output.name} not found in agent {agent.name}"
                )
                raise ModelBehaviorError(error)

            ensure_tool_caller_allowed(
                tool_call=output,
                allowed_callers=func_tool.allowed_callers,
                tool_name=qualified_output_name or func_tool.name,
                agent_name=agent.name,
            )
            # History and execution must share the same invocation for replay detection.
            function_run = ToolRunFunction(tool_call=output, function_tool=func_tool)
            if function_run.omitted_mcp_arguments:
                response._omitted_mcp_arguments[output_index] = function_run.omitted_mcp_arguments
            items.append(
                ToolCallItem(
                    raw_item=function_run.tool_call,
                    agent=agent,
                    description=func_tool.description,
                    title=func_tool._mcp_title,
                    tool_origin=get_function_tool_origin(func_tool),
                )
            )
            functions.append(function_run)

    # Snapshot eligible calls before parallel reads or deferred validation can intervene.
    selections: dict[str, str] = {}
    if functions and (skills := agent._skill_plan.skills) and skills.script_tool is not None:
        for run in functions:
            if run.function_tool is skills.script_tool:
                pin = skills.selected_script(run.tool_call.arguments)
                if pin is not None:
                    selections[run.tool_call.call_id] = pin

    return ProcessedResponse(
        skill_script_selections=selections,
        new_items=items,
        handoffs=run_handoffs,
        functions=functions,
        computer_actions=computer_actions,
        custom_tool_calls=custom_tool_calls,
        local_shell_calls=local_shell_calls,
        shell_calls=shell_calls,
        apply_patch_calls=apply_patch_calls,
        tools_used=tools_used,
        mcp_approval_requests=mcp_approval_requests,
        interruptions=[],
        function_tools_not_found=function_tools_not_found,
        mcp_tool_bindings={
            run.tool_call.call_id: binding
            for run in functions
            if (binding := run.function_tool._mcp_tool_binding) is not None
        },
    )


def _preflight_response_invocations_after_processing_error(
    *,
    response: ModelResponse,
    all_tools: Sequence[Tool],
    handoffs: Sequence[Handoff],
    context_wrapper: RunContextWrapper[Any],
) -> None:
    """Reject call-ID reuse before reporting an unrelated response-processing error."""
    handoff_map = {handoff.tool_name: handoff for handoff in handoffs}
    function_map = build_function_tool_lookup_map(
        [tool for tool in all_tools if isinstance(tool, FunctionTool)]
    )
    custom_tool_map = {tool.name: tool for tool in all_tools if isinstance(tool, CustomTool)}
    computer_tool = next((tool for tool in all_tools if isinstance(tool, ComputerTool)), None)
    local_shell_tool = next((tool for tool in all_tools if isinstance(tool, LocalShellTool)), None)
    shell_tool = next((tool for tool in all_tools if isinstance(tool, ShellTool)), None)
    apply_patch_tool = next((tool for tool in all_tools if isinstance(tool, ApplyPatchTool)), None)
    response_identities: dict[str, tuple[str, str, str, str] | None] = {}

    for output in response.output:
        raw_item: Any = output
        output_type = get_mapping_or_attr(output, "type")
        tool_lookup_key: FunctionToolLookupKey | None = None
        tool_name: str | None = None
        invocation_role: str | None = None

        if isinstance(output, ResponseFunctionToolCall):
            tool_lookup_key = get_function_tool_lookup_key_for_call(output)
            if is_handoff_tool_call(output, handoff_map):
                invocation_role = "handoff"
            elif (
                is_apply_patch_name(output.name, apply_patch_tool)
                and tool_lookup_key not in function_map
            ):
                raw_item = normalize_apply_patch_fallback_call(output) or output
                tool_name = apply_patch_tool.name if apply_patch_tool is not None else None
        elif isinstance(output, ResponseCustomToolCall):
            custom_tool = custom_tool_map.get(output.name)
            if custom_tool is not None:
                tool_name = custom_tool.name
            elif is_apply_patch_name(output.name, apply_patch_tool):
                raw_item = normalize_apply_patch_fallback_call(output) or output
                tool_name = apply_patch_tool.name if apply_patch_tool is not None else None
        elif output_type == "shell_call":
            tool_name = shell_tool.name if shell_tool is not None else None
        elif isinstance(output, LocalShellCall):
            selected_shell_tool = local_shell_tool if local_shell_tool is not None else shell_tool
            tool_name = selected_shell_tool.name if selected_shell_tool is not None else None
        elif output_type == "apply_patch_call":
            tool_name = apply_patch_tool.name if apply_patch_tool is not None else None
        elif isinstance(output, ResponseComputerToolCall):
            tool_name = computer_tool.name if computer_tool is not None else None

        call_identity = tool_invocation_call_id(raw_item)
        if call_identity is None:
            continue
        _, call_id = call_identity
        if call_id is None:
            raise ModelBehaviorError(
                "Tool invocations require a non-empty string call ID before execution."
            )
        identity = tool_invocation_identity_and_scope(
            raw_item,
            tool_lookup_key=tool_lookup_key,
            tool_name=tool_name,
            invocation_role=invocation_role,
        )
        if call_id in response_identities:
            previous_identity = response_identities[call_id]
            if previous_identity is None or identity is None or previous_identity != identity:
                raise ModelBehaviorError(
                    "Model reused a tool call ID for a different invocation in one response. "
                    "Use a unique call ID for each tool invocation."
                )
        response_identities[call_id] = identity

        record = context_wrapper._tool_invocations.get(call_id)
        if record is None:
            continue
        if identity is None:
            if not isinstance(output, McpApprovalRequest):
                raise ModelBehaviorError(
                    "Model reused a tool call ID for a different invocation. "
                    "Use a unique call ID for each tool invocation."
                )
            continue
        invocation_type, _, approval_scope, fingerprint = identity
        if (
            record.invocation_type != invocation_type
            or record.approval_scope != approval_scope
            or record.fingerprint != fingerprint
        ):
            raise ModelBehaviorError(
                "Model reused a tool call ID for a different invocation. "
                "Use a unique call ID for each tool invocation."
            )


async def get_single_step_result_from_response(
    *,
    bindings: AgentBindings[TContext],
    all_tools: list[Tool],
    original_input: str | list[TResponseInputItem],
    pre_step_items: list[RunItem],
    new_response: ModelResponse,
    output_schema: AgentOutputSchemaBase | None,
    handoffs: list[Handoff],
    hooks: RunHooks[TContext],
    context_wrapper: RunContextWrapper[TContext],
    run_config: RunConfig,
    tool_use_tracker,
    error_handlers: RunErrorHandlers[TContext] | None = None,
    server_manages_conversation: bool = False,
    settle_input: Callable[[], Awaitable[None]] | None = None,
    after_invocation_validation: Callable[[ProcessedResponse | None, set[int]], Awaitable[bool]]
    | None = None,
    before_side_effects: Callable[[], Awaitable[None]] | None = None,
    run_state: RunState[Any] | None = None,
    on_uncommitted_tool_error: Callable[[ModelResponse, ProcessedResponse | None], bool]
    | None = None,
    on_tool_execution_error: Callable[[SingleStepResult], None] | None = None,
    on_tool_error_selected: Callable[[], None] | None = None,
) -> SingleStepResult:
    item_agent = bindings.public_agent

    async def classify(
        *, recovering: bool = False
    ) -> tuple[ProcessedResponse, set[int], SingleStepResult | None]:
        # Even a classification error can invoke a response hook.
        validate_provider_output(new_response)
        try:
            processed_response = process_model_response(
                agent=item_agent,
                all_tools=all_tools,
                response=new_response,
                output_schema=output_schema,
                handoffs=handoffs,
                existing_items=pre_step_items,
                run_config=run_config,
                server_manages_conversation=server_manages_conversation,
                server_managed_input_items=(
                    ItemHelpers.input_to_new_input_list(original_input)
                    if server_manages_conversation
                    else None
                ),
            )
        except ModelBehaviorError:
            _preflight_response_invocations_after_processing_error(
                response=new_response,
                all_tools=all_tools,
                handoffs=handoffs,
                context_wrapper=context_wrapper,
            )
            if not recovering and after_invocation_validation is not None:
                await after_invocation_validation(None, set())
            raise

        _register_tool_call_items(
            context_wrapper,
            pre_step_items,
            validate_invocations=False,
        )
        try:
            skipped_raw_item_ids = _dedupe_processed_response_invocations(
                processed_response,
                context_wrapper=context_wrapper,
                existing_items=pre_step_items,
            )
        except ModelBehaviorError:
            try:
                span = get_current_span()
                if (
                    span is not None
                    and isinstance(span.span_data, TurnSpanData)
                    and span.error is None
                ):
                    span.set_error(SpanError(message="Invalid tool call", data={}))
            except Exception:
                # Tracing must not replace the invocation-validation error.
                pass
            raise

        checkpoint = (
            _checkpoint_step(original_input, pre_step_items, new_response, processed_response)
            if new_response.checkpoint_reason
            else None
        )
        return processed_response, skipped_raw_item_ids, checkpoint

    if settle_input is not None:
        try:
            await settle_input()
            _raise_if_stopped()
        except BaseException:
            if run_state is not None and _has_local_renewal(run_state):
                # Keep the queue failure primary if the response also fails validation.
                with suppress(Exception):
                    received, _, _ = await classify(recovering=True)
                    _retain_renewal_response(run_state, new_response, received, hooks_started=False)
            raise

    processed_response, skipped_raw_item_ids, checkpoint = await classify()
    if after_invocation_validation is not None:
        try:
            await after_invocation_validation(processed_response, skipped_raw_item_ids)
        except BaseException:
            _retain_renewal_response(run_state, new_response, processed_response)
            raise

    if before_side_effects is not None:
        await before_side_effects()

    tool_use_tracker.record_processed_response(item_agent, processed_response)

    if checkpoint is not None:
        return checkpoint

    return await execute_tools_and_side_effects(
        bindings=bindings,
        original_input=original_input,
        pre_step_items=pre_step_items,
        new_response=new_response,
        processed_response=processed_response,
        output_schema=output_schema,
        hooks=hooks,
        context_wrapper=context_wrapper,
        run_config=run_config,
        error_handlers=error_handlers,
        server_manages_conversation=server_manages_conversation,
        precomputed_skipped_raw_item_ids=skipped_raw_item_ids,
        run_state=run_state,
        on_uncommitted_tool_error=on_uncommitted_tool_error,
        on_tool_execution_error=on_tool_execution_error,
        on_tool_error_selected=on_tool_error_selected,
    )
