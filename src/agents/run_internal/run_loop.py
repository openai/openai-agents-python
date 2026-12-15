"""
Run-loop orchestration helpers used by the Agent runner. This module coordinates tool execution,
approvals, and turn processing; all symbols here are internal and not part of the public SDK.
"""

from __future__ import annotations

import asyncio
import copy
import dataclasses as _dc
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import aclosing, asynccontextmanager
from functools import partial
from typing import Any, TypeVar, cast
from uuid import uuid4

from openai.types.responses import (
    Response,
    ResponseCompletedEvent,
    ResponseIncompleteEvent,
    ResponseOutputItemDoneEvent,
)
from openai.types.responses.response_output_item import ResponseOutputItem
from openai.types.responses.response_prompt_param import ResponsePromptParam

from .._tool_identity import get_tool_trace_name_for_tool
from ..agent import Agent
from ..agent_output import AgentOutputSchemaBase
from ..exceptions import (
    _DATA_REDACTED_ERROR_MESSAGE,
    AgentsException,
    BaseExceptionGroup,
    InputGuardrailTripwireTriggered,
    MaxTurnsExceeded,
    ModelBehaviorError,
    OutputGuardrailTripwireTriggered,
    RunErrorDetails,
    UserError,
    _base_exception_group_exceptions,
    _clear_data_redacted_error_traceback,
    _copy_data_redacted_process_control_error,
    _detach_data_redacted_error_traceback,
    _detach_source_exception_traceback,
    _is_error_data_redacted,
    _is_tool_local_cancellation,
    _mark_error_data_redacted,
    _mark_error_to_drain_stream_events,
)
from ..guardrail import InputGuardrailResult, OutputGuardrailResult
from ..handoffs import Handoff
from ..items import (
    InputItem,
    ItemHelpers,
    ModelResponse,
    RunItem,
    ToolApprovalItem,
    TResponseInputItem,
    TResponseStreamEvent,
    _StreamResponseControl,
)
from ..lifecycle import RunHooks, RunHooksBase
from ..logger import (
    log_model_action_error,
    log_model_action_warning,
    log_model_and_tool_action_debug,
    log_tool_action_warning,
    logger,
)
from ..memory import Session
from ..model_settings import ModelSettings
from ..models._plugins import bundled_plugin, run_plugin_for
from ..models._response_terminal import (
    response_error_event_failure_error,
    response_terminal_failure_error,
)
from ..models._run_context import model_run_context, model_run_context_stream
from ..models.fake_id import normalize_response_id
from ..models.interface import Model
from ..result import RunResultStreaming
from ..run_config import ReasoningItemIdPolicy, RunConfig, _current_input_queue
from ..run_context import AgentHookContext, RunContextWrapper, TContext
from ..run_error_handlers import RunErrorHandlers
from ..run_state import RunState
from ..sandbox.runtime import SandboxRuntime
from ..stream_events import (
    AgentUpdatedStreamEvent,
    RawResponsesStreamEvent,
)
from ..tool import (
    HostedMCPTool,
    ProgrammaticToolCallingTool,
    Tool,
    dispose_resolved_computers,
)
from ..tool_guardrails import ToolInputGuardrailResult, ToolOutputGuardrailResult
from ..tracing import Span, SpanError, agent_span, get_current_trace, task_span, turn_span
from ..tracing.config import include_task_and_turn_spans
from ..tracing.model_tracing import get_model_tracing_impl
from ..tracing.span_data import AgentSpanData, TaskSpanData
from ..usage import (
    Usage,
    _extract_raw_usage_snapshot,
    _requests_for_response_without_usage,
    _response_usage_to_usage,
)
from ..util import _coro, _error_tracing
from ..util._asyncio_tasks import gather_with_cancel
from .agent_bindings import AgentBindings, _PreparedAdapter, bind_public_agent
from .agent_runner_helpers import (
    apply_resumed_conversation_settings,
    attach_usage_to_span,
    get_unsent_tool_call_ids_for_interrupted_state,
    reject_unrecoverable_terminal_state,
    start_span_usage,
    validate_output_guardrails_with_server_managed_conversation,
)
from .agent_tool_configuration import guard_agent_tool_configuration
from .approvals import approvals_from_step
from .blocked_output import (
    OUTPUT_GUARDRAIL_BLOCKED_TOOL_OUTPUT,
    _BlockedOutputOwnerStarts,
    _current_response_boundary,
    _final_turn_items_for_persistence,
    _has_output_guardrails,
    _is_terminal_tool_output_response,
    _resolve_output_guardrail_blocked_message,
    _retained_items_for_blocked_response,
    _sanitize_blocked_output_guardrail_results,
    _should_defer_interrupted_session_items,
    _synchronize_accepted_run_state,
    _validate_resumed_session_output_guardrail_safety,
)
from .error_handlers import (
    attach_generic_agent_error,
    build_run_error_data,
    create_message_output_item,
    format_final_output_text,
    resolve_run_error_handler_result,
    validate_handler_final_output,
)
from .guardrails import (
    input_guardrail_tripwire_triggered_for_stream,
    run_input_guardrails,
    run_input_guardrails_with_queue,
    run_output_guardrails,
    run_single_input_guardrail,
    run_single_output_guardrail,
    track_input_guardrail_task,
    wait_for_parent_input_guardrails,
)
from .items import (
    REJECTION_MESSAGE,
    copy_input_items,
    deduplicate_input_items_preferring_latest,
    ensure_input_item_format,
    ensure_nested_history_run_item_occurrence_key,
    normalize_resumed_input,
    prepare_model_input_items,
    reconcile_nested_history_owned_input_after_rewrite,
    run_items_to_input_items,
)
from .model_retry import (
    _ModelSteered,
    _StreamAttemptSkipped,
    apply_retry_attempt_usage,
    get_response_with_retry,
    record_failed_attempt_usage_on_error,
    stream_response_with_retry,
)
from .oai_conversation import OpenAIServerConversationTracker
from .prompt_cache_key import PromptCacheKeyResolver, model_settings_with_prompt_cache_key
from .run_steps import (
    NextStepFinalOutput,
    NextStepHandoff,
    NextStepInterruption,
    NextStepRunAgain,
    ProcessedResponse,
    QueueCompleteSentinel,
    SingleStepResult,
    ToolRunApplyPatchCall,
    ToolRunComputerAction,
    ToolRunFunction,
    ToolRunHandoff,
    ToolRunLocalShellCall,
    ToolRunMCPApprovalRequest,
    ToolRunShellCall,
)
from .session_persistence import (
    _session_get_items,
    admit_pending_input,
    commit_pending_response,
    defer_interrupted_session_write,
    discard_held_current_response,
    discard_unaccepted_input,
    extend_held_session_write,
    persist_resumed_turn,
    persist_session_items_for_guardrail_trip,
    prepare_compaction_model_input,
    prepare_input_with_session,
    reconcile_nested_history_owned_session_item_refs,
    record_compaction_model_response,
    resume_pending_session_write,
    resumed_failure_items,
    resumed_response_store,
    resumed_turn_items,
    rewind_session_items,
    save_result_to_session,
    save_resumed_turn_items,
    session_items_for_turn,
    take_held_session_write,
    update_run_state_after_resume,
)
from .streaming import stream_step_items_to_queue, stream_step_result_to_queue
from .tool_actions import ApplyPatchAction, ComputerAction, LocalShellAction, ShellAction
from .tool_execution import (
    coerce_shell_call,
    execute_apply_patch_calls,
    execute_computer_actions,
    execute_function_tool_calls,
    execute_local_shell_calls,
    execute_shell_calls,
    extract_tool_call_id,
    initialize_computer_tools,
    maybe_reset_tool_choice,
    normalize_shell_output,
    serialize_shell_output,
)
from .tool_planning import execute_mcp_approval_requests
from .tool_use_tracker import (
    AgentToolUseTracker,
    hydrate_tool_use_tracker,
    serialize_tool_use_tracker,
)
from .turn_preparation import (
    get_all_tools,
    get_handoffs,
    get_model,
    get_model_settings,
    get_output_schema,
    has_provider_history,
    maybe_filter_model_input,
    needs_adapter_defaults,
    plugin_needs_adapter_defaults,
    prepare_adapter_defaults,
    resolve_turn_tools,
    validate_run_hooks,
)
from .turn_resolution import (
    check_for_final_output_from_tools,
    execute_final_output,
    execute_handoffs,
    execute_tools_and_side_effects,
    get_single_step_result_from_response,
    process_model_response,
    resolve_interrupted_turn,
    run_final_output_hooks,
)

__all__ = [
    "extract_tool_call_id",
    "coerce_shell_call",
    "normalize_shell_output",
    "serialize_shell_output",
    "ComputerAction",
    "LocalShellAction",
    "ShellAction",
    "ApplyPatchAction",
    "REJECTION_MESSAGE",
    "AgentToolUseTracker",
    "ToolRunHandoff",
    "ToolRunFunction",
    "ToolRunComputerAction",
    "ToolRunMCPApprovalRequest",
    "ToolRunLocalShellCall",
    "ToolRunShellCall",
    "ToolRunApplyPatchCall",
    "ProcessedResponse",
    "NextStepHandoff",
    "NextStepFinalOutput",
    "NextStepRunAgain",
    "NextStepInterruption",
    "SingleStepResult",
    "QueueCompleteSentinel",
    "execute_tools_and_side_effects",
    "resolve_interrupted_turn",
    "execute_function_tool_calls",
    "execute_local_shell_calls",
    "execute_shell_calls",
    "execute_apply_patch_calls",
    "execute_computer_actions",
    "execute_handoffs",
    "execute_mcp_approval_requests",
    "execute_final_output",
    "run_final_output_hooks",
    "run_single_input_guardrail",
    "run_single_output_guardrail",
    "maybe_reset_tool_choice",
    "initialize_computer_tools",
    "process_model_response",
    "stream_step_items_to_queue",
    "stream_step_result_to_queue",
    "check_for_final_output_from_tools",
    "get_model_tracing_impl",
    "validate_run_hooks",
    "cleanup_models_after_run",
    "finalize_max_turns_handler_output",
    "maybe_filter_model_input",
    "run_input_guardrails_with_queue",
    "start_streaming",
    "run_single_turn_streamed",
    "run_single_turn",
    "get_single_step_result_from_response",
    "run_input_guardrails",
    "run_output_guardrails",
    "get_new_response",
    "get_output_schema",
    "get_handoffs",
    "get_all_tools",
    "get_model",
    "input_guardrail_tripwire_triggered_for_stream",
]

_OUTPUT_GUARDRAIL_BLOCKED_TOOL_OUTPUT = OUTPUT_GUARDRAIL_BLOCKED_TOOL_OUTPUT
_STREAM_EVENT_ITEM_OCCURRENCE_KEY = "_agents_stream_event_item_occurrence_key"


def _stream_event_item_occurrence_key(item: RunItem) -> str | None:
    key = getattr(item, _STREAM_EVENT_ITEM_OCCURRENCE_KEY, None)
    return key if isinstance(key, str) and key else None


def _ensure_stream_event_item_occurrence_key(item: RunItem) -> str:
    key = _stream_event_item_occurrence_key(item)
    if key is None:
        key = uuid4().hex
        setattr(item, _STREAM_EVENT_ITEM_OCCURRENCE_KEY, key)
    return key


async def cleanup_models_after_run(tool_use_tracker: AgentToolUseTracker) -> None:
    """Notify every model resolved during the run that its owning run has ended."""
    for model in tool_use_tracker.models:
        try:
            await model._cleanup_on_run_end(tool_use_tracker)
        except Exception as error:
            log_model_action_warning(logger, "Failed to clean up model resources after run", error)


def _agent_diagnostic_extra(agent: Agent[Any]) -> dict[str, object]:
    return {"agent_name": agent.name}


async def _should_persist_stream_items(
    *,
    session: Session | None,
    server_conversation_tracker: OpenAIServerConversationTracker | None,
    streamed_result: RunResultStreaming,
) -> bool:
    if session is None or server_conversation_tracker is not None:
        return False
    should_skip_session_save = await input_guardrail_tripwire_triggered_for_stream(streamed_result)
    return should_skip_session_save is False


def _prepare_turn_input_items(
    caller_input: str | list[TResponseInputItem],
    generated_items: list[RunItem],
    reasoning_item_id_policy: ReasoningItemIdPolicy | None,
    proposal: InputItem | None = None,
) -> list[TResponseInputItem]:
    caller_items = ItemHelpers.input_to_new_input_list(caller_input)
    continuation_items = run_items_to_input_items(generated_items, reasoning_item_id_policy)
    if proposal is not None:
        continuation_items.append(copy.deepcopy(proposal.raw_item))
    return prepare_model_input_items(caller_items, continuation_items)


def _prepare_local_request(
    bindings: AgentBindings[Any],
    run_config: RunConfig,
    caller_input: str | list[TResponseInputItem],
    generated_items: list[RunItem],
    reasoning_item_id_policy: ReasoningItemIdPolicy | None,
    *,
    model_settings: ModelSettings | None = None,
) -> list[TResponseInputItem]:
    """Limit the request window without changing session or result history."""
    # Streaming has already consumed the prepared adapter and its defaults.
    plugin = (
        bindings.turn_model.plugin
        if model_settings is not None
        else run_plugin_for(bindings.base_settings, run_config.model_settings)
    )
    if (
        plugin is not None
        and run_config.call_model_input_filter is None
        and not run_config.run_handoff_input_guardrails
    ):
        # A filter or handoff check must still see the full history. Otherwise
        # shorten the request before hooks and session checks record its input.
        if model_settings is None:
            model_settings = bindings.base_settings.resolve(
                bindings.model_settings_overrides
            ).resolve(run_config.model_settings)
        start = plugin.local_replay_start(model_settings, generated_items)
        if start is not None:
            caller_input = []
            generated_items = generated_items[start:]
    return _prepare_turn_input_items(
        caller_input, generated_items, reasoning_item_id_policy, bindings.turn_model.continuation
    )


def _track_local_continuation(
    bindings: AgentBindings[Any],
    prepared: list[TResponseInputItem],
    sent: list[TResponseInputItem],
) -> None:
    """Check whether the request still includes the proposed input after filtering."""
    proposal = bindings.turn_model.continuation
    if proposal is None:
        return
    raw = proposal.raw_item
    if prepared and prepared[-1] == raw and any(item is prepared[-1] for item in sent):
        return
    # A filter can return copies. An earlier identical input alone does not
    # establish that the new occurrence also reached the model.
    bindings.turn_model.continuation_omitted = sent.count(raw) <= prepared[:-1].count(raw)


def _complete_stream_interruption(
    streamed_result: RunResultStreaming,
    *,
    interruptions: list[ToolApprovalItem],
    processed_response: ProcessedResponse | None,
    checkpoint_reason: str | None = None,
) -> None:
    if processed_response is not None:
        processed_response.tool_output_guardrail_result_start = None
    streamed_result.interruptions = interruptions
    streamed_result.checkpoint_reason = checkpoint_reason
    streamed_result._last_processed_response = processed_response
    streamed_result.is_complete = True
    streamed_result._event_queue.put_nowait(QueueCompleteSentinel())


async def _wait_for_streamed_turn_events_and_stop_if_cancelled(
    streamed_result: RunResultStreaming,
) -> bool:
    """Let consumers process the completed turn before starting another one."""
    await streamed_result._wait_for_turn_event_consumption()
    return _stop_before_next_turn(streamed_result)


def _stop_before_next_turn(streamed_result: RunResultStreaming) -> bool:
    if not streamed_result.is_complete and streamed_result._cancel_mode == "after_turn":
        streamed_result.is_complete = True
        streamed_result._event_queue.put_nowait(QueueCompleteSentinel())
    return streamed_result.is_complete


def _publish_streamed_result_agent(
    streamed_result: RunResultStreaming,
    agent: Agent[Any],
) -> None:
    """Publish an agent transition before cancellation can complete the streamed run."""
    streamed_result.current_agent = agent
    streamed_result._current_agent_output_schema = get_output_schema(agent)


def _publish_resumed_stream_turn(
    streamed_result: RunResultStreaming,
    run_state: RunState[Any],
    turn_result: SingleStepResult,
    generated_items: list[RunItem],
    session_items: list[RunItem],
) -> None:
    input_before_turn_rewrite = streamed_result.input
    streamed_result.input = turn_result.original_input
    streamed_result._original_input = copy_input_items(turn_result.original_input)
    streamed_result.new_items = session_items
    streamed_result._model_input_items = list(generated_items)
    if turn_result.nested_history_owned_items is not None:
        owned_refs = reconcile_nested_history_owned_session_item_refs(
            streamed_result.new_items,
            streamed_result._nested_history_owned_session_item_refs,
            input_before_turn_rewrite,
            turn_result.original_input,
            turn_result.nested_history_owned_items,
        )
        streamed_result._nested_history_owned_session_item_refs = owned_refs
        run_state._nested_history_owned_session_item_refs = list(owned_refs)
    streamed_result._replay_from_model_input_items = generated_items != streamed_result.new_items
    update_run_state_after_resume(
        run_state,
        turn_result=turn_result,
        generated_items=generated_items,
        session_items=streamed_result.new_items,
    )
    run_state._current_turn_persisted_item_count = (
        streamed_result._current_turn_persisted_item_count
    )


async def _save_resumed_stream_items(
    *,
    session: Session | None,
    server_conversation_tracker: OpenAIServerConversationTracker | None,
    streamed_result: RunResultStreaming,
    run_state: RunState | None,
    items: list[RunItem],
    response_id: str | None,
    store: bool | None = None,
    handoff_input_filtered: bool = False,
    filtered_context_items: list[RunItem] | None = None,
) -> None:
    if not await _should_persist_stream_items(
        session=session,
        server_conversation_tracker=server_conversation_tracker,
        streamed_result=streamed_result,
    ):
        if session is not None:
            # Nothing of this run may persist (an input guardrail tripped), so the
            # held batch must not outlive the run either; a detached run keeps it
            # riding for the reattach instead.
            take_held_session_write(run_state)
        return
    streamed_result._current_turn_persisted_item_count = await save_resumed_turn_items(
        run_state=run_state,
        session=session,
        items=items,
        # This callback saves a completed resumed turn. A retry can finalize from
        # checkpointed tool outputs without producing new items, so it must still
        # settle any held history after the persistence and guardrail gates permit it.
        claim_held=True,
        handoff_input_filtered=handoff_input_filtered,
        filtered_context_items=filtered_context_items,
        persisted_count=streamed_result._current_turn_persisted_item_count,
        response_id=response_id,
        reasoning_item_id_policy=streamed_result._reasoning_item_id_policy,
        store=store,
        wrapper=streamed_result.context_wrapper,
    )
    if run_state is not None:
        run_state._current_turn_persisted_item_count = (
            streamed_result._current_turn_persisted_item_count
        )


async def _save_stream_items(
    *,
    session: Session | None,
    server_conversation_tracker: OpenAIServerConversationTracker | None,
    streamed_result: RunResultStreaming,
    run_state: RunState | None,
    items: list[RunItem],
    response_id: str | None,
    update_persisted_count: bool,
    store: bool | None = None,
    resumed_write_state: RunState | None = None,
) -> None:
    if not await _should_persist_stream_items(
        session=session,
        server_conversation_tracker=server_conversation_tracker,
        streamed_result=streamed_result,
    ):
        return
    await save_result_to_session(
        session,
        [],
        list(items),
        run_state,
        response_id=response_id,
        store=store,
        wrapper=streamed_result.context_wrapper,
        resumed_write_state=resumed_write_state,
    )
    if update_persisted_count and streamed_result._state is not None:
        streamed_result._current_turn_persisted_item_count = (
            streamed_result._state._current_turn_persisted_item_count
        )


async def _run_output_guardrails_for_stream(
    *,
    agent: Agent[TContext],
    run_config: RunConfig,
    output: Any,
    context_wrapper: RunContextWrapper[TContext],
    streamed_result: RunResultStreaming,
) -> list[Any]:
    # Recorded as each guardrail completes so a tripwire still publishes the results that
    # already finished, mirroring the non-streamed path.
    completed_results: list[Any] = []
    streamed_result._output_guardrails_task = asyncio.create_task(
        run_output_guardrails(
            agent.output_guardrails + (run_config.output_guardrails or []),
            agent,
            output,
            context_wrapper,
            completed_results,
        )
    )

    try:
        return cast(list[Any], await streamed_result._output_guardrails_task)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        streamed_result._record_run_loop_failure(exc, "output_guardrail")
        # Publish at a single boundary so no failure path can omit results that already
        # finished. A guardrail raising a non-tripwire error reports the same completed
        # results a tripwire does.
        if not isinstance(exc, OutputGuardrailTripwireTriggered):
            log_model_action_error(logger, "Unexpected error in output guardrails", exc)
        streamed_result.output_guardrail_results = (
            streamed_result.output_guardrail_results + completed_results
        )
        raise


def _retained_items_for_blocked_output(
    items: list[RunItem],
    model_response: ModelResponse | None = None,
) -> list[RunItem]:
    """Return trusted retained items without consulting earlier provider identities."""
    return _retained_items_for_blocked_response(
        items,
        model_response,
    )


def continue_with_live_input(
    run_state: RunState[Any] | None,
    current_turn: int,
    accepts_followup: bool,
    output_guardrail_results: list[OutputGuardrailResult],
) -> bool:
    """Decide after end hooks, output guardrails and persistence have all succeeded."""
    queue = _current_input_queue.get()
    if (
        not accepts_followup
        or queue is None
        or not queue._messages
        or run_state is None
        or (run_state._max_turns is not None and current_turn >= run_state._max_turns)
    ):
        return False
    run_state._output_guardrail_results = list(output_guardrail_results)
    run_state._current_step = NextStepRunAgain()
    return True


async def _wait_for_streamed_input_checks(streamed_result: RunResultStreaming) -> None:
    """Finish the starting agent's speculative checks before any follow-up request."""
    try:
        if streamed_result._input_guardrails_task is not None:
            await streamed_result._input_guardrails_task
        tripwire = streamed_result._triggered_input_guardrail_result
        if tripwire is not None:
            raise streamed_result._input_guardrail_tripwire(tripwire)
    except BaseException:
        # A resume would skip the starting agent's checks.
        if streamed_result._state is not None:
            streamed_result._state._terminal_unrecoverable = True
        raise


async def _finalize_streamed_final_output(
    *,
    streamed_result: RunResultStreaming,
    agent: Agent[TContext],
    run_config: RunConfig,
    output: Any,
    context_wrapper: RunContextWrapper[TContext],
    save_items: Callable[[list[RunItem], str | None, bool | None], Awaitable[None]],
    items: list[RunItem],
    model_response: ModelResponse | None,
    processed_response: ProcessedResponse | None,
    owner_starts: _BlockedOutputOwnerStarts,
    response_id: str | None,
    store_setting: bool | None,
    on_persisted_after_guardrails: Callable[[bool], None] | None = None,
    stream_items_after_guardrails: bool = False,
    retry_on_guardrail_error: bool = False,
    accepts_followup: bool = False,
) -> bool:
    """Finish this answer and return whether a live message requires another turn."""
    output_guardrail_result_start = len(streamed_result.output_guardrail_results)
    # A synthesized limit-handler answer owns no part of the previous response.
    response_state = streamed_result._state if model_response is not None else None
    redacted_persistence_error: BaseException | None = None
    try:
        output_guardrail_results = await _run_output_guardrails_for_stream(
            agent=agent,
            run_config=run_config,
            output=output,
            context_wrapper=context_wrapper,
            streamed_result=streamed_result,
        )
    except OutputGuardrailTripwireTriggered as exc:
        if model_response is None:
            take_held_session_write(streamed_result._state)
            raise
        if not _is_terminal_tool_output_response(
            items,
            processed_response,
            streamed_result._state,
        ):
            raise
        # The blocked output itself is not persisted, but a tool that already ran is: the next run
        # has to see that side effect rather than re-issue it. This turn reaches here with tool
        # items when `tool_use_behavior="stop_on_first_tool"` (or `stop_at_tool_names`, or a custom
        # callable) turned a tool result straight into the final output.
        sanitized_results = _sanitize_blocked_output_guardrail_results(
            streamed_result.output_guardrail_results[output_guardrail_result_start:],
            exc,
        )
        streamed_result.output_guardrail_results = [
            *streamed_result.output_guardrail_results[:output_guardrail_result_start],
            *sanitized_results,
        ]
        blocked_message = _resolve_output_guardrail_blocked_message(
            exc,
            agent=agent,
            run_config=run_config,
            context_wrapper=context_wrapper,
        )
        if blocked_message != OUTPUT_GUARDRAIL_BLOCKED_TOOL_OUTPUT:
            sanitized_results = _sanitize_blocked_output_guardrail_results(
                sanitized_results,
                exc,
                blocked_message,
            )
            streamed_result.output_guardrail_results = [
                *streamed_result.output_guardrail_results[:output_guardrail_result_start],
                *sanitized_results,
            ]
        retained_items = _retained_items_for_blocked_response(
            items,
            model_response,
            streamed_result._state,
            processed_response,
            streamed_result=streamed_result,
            owner_starts=owner_starts,
            blocked_message=blocked_message,
        )
        # Only this response is blocked. Preserve accepted earlier held history
        # for the same recoverable append as the sanitized current response.
        discard_held_current_response(streamed_result._state)
        if retained_items:
            try:
                await save_items(retained_items, response_id, store_setting)
            except BaseException as persistence_error:
                safe_error = _safe_redacted_persistence_error(persistence_error)
                if (
                    isinstance(persistence_error, asyncio.CancelledError)
                    and streamed_result._cancel_mode != "immediate"
                ):
                    streamed_result._stored_exception = safe_error
                    streamed_result._stored_failure_stage = None
                    streamed_result.is_complete = True
                    streamed_result._event_queue.put_nowait(QueueCompleteSentinel())
                    return False
                raise safe_error from None
        raise
    except Exception as guardrail_error:
        guardrail_error_is_redacted = _is_error_data_redacted(guardrail_error)
        if guardrail_error_is_redacted:
            _detach_data_redacted_error_traceback(guardrail_error)
        if retry_on_guardrail_error:
            # A recovered callback output remains pending, including its held
            # Session write, so a retry checks the same accepted output again.
            del streamed_result.output_guardrail_results[output_guardrail_result_start:]
            raise
        try:
            final_turn_items = _final_turn_items_for_persistence(
                items,
                processed_response,
                response_state,
                agent,
                run_config,
            )
            await save_items(final_turn_items, response_id, store_setting)
        except BaseException as persistence_error:
            if guardrail_error_is_redacted:
                safe_persistence_error = _safe_redacted_persistence_error(persistence_error)
                if (
                    isinstance(safe_persistence_error, asyncio.CancelledError)
                    and streamed_result._cancel_mode != "immediate"
                ):
                    streamed_result._stored_exception = safe_persistence_error
                    streamed_result._stored_failure_stage = None
                    streamed_result.is_complete = True
                    streamed_result._event_queue.put_nowait(QueueCompleteSentinel())
                    return False
                if isinstance(safe_persistence_error, asyncio.CancelledError):
                    return False
                redacted_persistence_error = safe_persistence_error
            if (
                isinstance(persistence_error, asyncio.CancelledError)
                and streamed_result._cancel_mode != "immediate"
            ):
                streamed_result._stored_exception = persistence_error
                streamed_result._stored_failure_stage = None
            if redacted_persistence_error is None:
                raise
        else:
            if on_persisted_after_guardrails is not None:
                on_persisted_after_guardrails(False)
        if redacted_persistence_error is None:
            raise

    if redacted_persistence_error is not None:
        raise redacted_persistence_error from None

    streamed_result.output_guardrail_results.extend(output_guardrail_results)
    final_turn_items = _final_turn_items_for_persistence(
        items,
        processed_response,
        response_state,
        agent,
        run_config,
    )

    # Saved as one ordered batch so the session mirrors the model response. Doing it in two
    # halves would both reorder the turn and, because the first save advances the turn's
    # persisted-item count, make the second one a no-op.
    # The output, its guardrails, and its terminal hooks are all complete, so from here until
    # the turn is persisted this run owns a result no resume can reproduce.
    if streamed_result._state is not None:
        streamed_result._state._terminal_unrecoverable = True
    if on_persisted_after_guardrails is None:
        await save_items(final_turn_items, response_id, store_setting)
    else:
        try:
            await save_items(final_turn_items, response_id, store_setting)
        except asyncio.CancelledError as persistence_error:
            if streamed_result._cancel_mode == "immediate":
                raise
            streamed_result._stored_exception = persistence_error
            streamed_result._stored_failure_stage = None
            streamed_result.is_complete = True
            streamed_result._event_queue.put_nowait(QueueCompleteSentinel())
            return False
    # The append and any post-append maintenance both succeeded, so the turn is durable and the
    # state is open again.
    if streamed_result._state is not None:
        streamed_result._state._terminal_unrecoverable = False

    if stream_items_after_guardrails:
        stream_step_items_to_queue(items, streamed_result._event_queue)
    if accepts_followup and _current_input_queue.get() is not None:
        # The consumer can enqueue an update while handling this answer.
        await streamed_result._wait_for_turn_event_consumption()
        if streamed_result._cancel_mode == "none" and continue_with_live_input(
            response_state,
            streamed_result.current_turn,
            accepts_followup,
            streamed_result.output_guardrail_results,
        ):
            await _wait_for_streamed_input_checks(streamed_result)
            return True
    streamed_result.final_output = output
    if on_persisted_after_guardrails is not None:
        on_persisted_after_guardrails(True)
    streamed_result.is_complete = True

    streamed_result._event_queue.put_nowait(QueueCompleteSentinel())
    return False


def _safe_redacted_persistence_leaf_error(error: BaseException) -> BaseException:
    """Snapshot a payload-free non-group replacement without mutating the source."""
    safe_error = _copy_data_redacted_process_control_error(error)
    if isinstance(safe_error, asyncio.CancelledError):
        safe_error.args = (_DATA_REDACTED_ERROR_MESSAGE,)
        _mark_error_data_redacted(safe_error)
        return safe_error
    if isinstance(safe_error, GeneratorExit | KeyboardInterrupt | SystemExit):
        return safe_error

    if issubclass(type(error), Exception):
        safe_error = UserError(_DATA_REDACTED_ERROR_MESSAGE)
        _mark_error_data_redacted(safe_error)
        return safe_error

    safe_error = BaseException()
    _mark_error_data_redacted(safe_error)
    return safe_error


class _RedactedBaseExceptionGroup(BaseExceptionGroup):
    """Payload-free group that remains outside the Exception hierarchy."""


def _safe_redacted_persistence_error(error: BaseException) -> BaseException:
    """Return a payload-free persistence failure without swallowing control flow."""
    if _base_exception_group_exceptions(error) is None:
        safe_error = _safe_redacted_persistence_leaf_error(error)
        _detach_source_exception_traceback(error)
        return safe_error

    group_children: dict[int, tuple[BaseException, ...]] = {}
    group_is_exception: dict[int, bool] = {}
    leaf_errors: dict[int, BaseException] = {}
    safe_errors: dict[int, BaseException] = {}
    group_postorder: list[BaseException] = []
    pending: list[tuple[BaseException, bool]] = [(error, False)]
    try:
        while pending:
            current, expanded = pending.pop()
            current_id = id(current)
            children = _base_exception_group_exceptions(current)
            if children is None:
                leaf_errors.setdefault(current_id, current)
                continue
            if expanded:
                group_postorder.append(current)
                continue
            if current_id in group_children:
                continue
            group_children[current_id] = children
            group_is_exception[current_id] = issubclass(type(current), Exception)
            pending.append((current, True))
            pending.extend((child, False) for child in reversed(children))

        # Snapshot leaf replacements before rebuilding the group topology. Source exceptions
        # and the exceptiongroup backport's instance state remain caller-owned.
        for current_id, current in leaf_errors.items():
            safe_errors[current_id] = _safe_redacted_persistence_leaf_error(current)

        # Detach the source root's retry traceback before constructing replacement groups.
        # Its fields and linked exceptions remain intact and never cross the public boundary.
        _detach_source_exception_traceback(error)

        for group in group_postorder:
            children = group_children[id(group)]
            safe_children = [safe_errors[id(child)] for child in children]
            if not safe_children:
                safe_children = [BaseException()]
            if group_is_exception[id(group)]:
                safe_group: BaseException = BaseExceptionGroup(
                    _DATA_REDACTED_ERROR_MESSAGE,
                    safe_children,
                )
            else:
                safe_group = _RedactedBaseExceptionGroup(
                    _DATA_REDACTED_ERROR_MESSAGE,
                    safe_children,
                )
            _mark_error_data_redacted(safe_group)
            safe_errors[id(group)] = safe_group
        return safe_errors[id(error)]
    except BaseException as conversion_error:
        # Fail closed if traversal or reconstruction itself fails. Detach the caught roots'
        # tracebacks without clearing caller frames or mutating linked exceptions.
        _detach_source_exception_traceback(error)
        safe_error = _safe_redacted_persistence_leaf_error(conversion_error)
        _detach_source_exception_traceback(conversion_error)
        return safe_error


async def finalize_max_turns_handler_output(
    *,
    agent: Agent[TContext],
    hooks: RunHooks[TContext],
    run_config: RunConfig,
    output: Any,
    context_wrapper: RunContextWrapper[TContext],
    output_guardrail_results: list[OutputGuardrailResult],
    save_items_after_guardrails: Callable[[list[RunItem]], Awaitable[None]],
    include_in_history: bool,
    run_state: RunState | None = None,
) -> tuple[Any, RunItem]:
    """Validate and finalize one synthesized max-turn handler output.

    A max-turn handler ends the run, so a held Session write still standing here has
    no later gate-legal exit to settle it: it is discarded, exactly as a detached
    completion discards it, so the finished run's checkpoint stays loadable and both
    runners report the same terminal state. The discard waits for the run to actually
    end, which is either a completed finalization or a decided blocked outcome:
    validation, the final-output hooks and the guardrails can all raise, and a run that
    raises may still be retried or reattached, with the executed tool's call and output
    reachable only through this batch.
    """
    validated_output = validate_handler_final_output(agent, output)
    output_text = format_final_output_text(agent, validated_output)
    synthesized_item = create_message_output_item(agent, output_text)

    await run_final_output_hooks(agent, hooks, context_wrapper, validated_output)

    redacted_persistence_error: BaseException | None = None
    try:
        await run_output_guardrails(
            agent.output_guardrails + (run_config.output_guardrails or []),
            agent,
            validated_output,
            context_wrapper,
            output_guardrail_results,
        )
    except OutputGuardrailTripwireTriggered:
        # A blocked outcome is decided and nothing of the withheld batch may reach the
        # Session, exactly as every other tripwire path disposes of it.
        take_held_session_write(run_state)
        raise
    except Exception as guardrail_error:
        guardrail_error_is_redacted = _is_error_data_redacted(guardrail_error)
        if guardrail_error_is_redacted:
            _detach_data_redacted_error_traceback(guardrail_error)
        try:
            await save_items_after_guardrails([synthesized_item] if include_in_history else [])
        except BaseException as persistence_error:
            if not guardrail_error_is_redacted:
                raise
            redacted_persistence_error = _safe_redacted_persistence_error(persistence_error)
        if redacted_persistence_error is None:
            raise

    if redacted_persistence_error is not None:
        raise redacted_persistence_error from None
    take_held_session_write(run_state)
    return validated_output, synthesized_item


async def _persist_stream_input_if_needed(
    *,
    streamed_result: RunResultStreaming,
    session: Session | None,
    server_conversation_tracker: OpenAIServerConversationTracker | None,
    context_wrapper: RunContextWrapper[TContext],
) -> None:
    if (
        streamed_result._stream_input_persisted
        or session is None
        or server_conversation_tracker is not None
        or streamed_result._original_input_for_persistence is None
        or len(streamed_result._original_input_for_persistence) == 0
    ):
        return

    input_items_to_save = [
        ensure_input_item_format(item)
        for item in ItemHelpers.input_to_new_input_list(
            streamed_result._original_input_for_persistence
        )
    ]
    if input_items_to_save:
        await save_result_to_session(
            session,
            input_items_to_save,
            [],
            streamed_result._state,
            wrapper=context_wrapper,
        )
    streamed_result._stream_input_persisted = True


def _accumulate_tool_guardrail_results(
    streamed_result: RunResultStreaming,
    turn_result: SingleStepResult,
    *,
    accepted_input_results: list[ToolInputGuardrailResult],
    accepted_output_results: list[ToolOutputGuardrailResult],
    publish_output_results: bool = True,
) -> None:
    """Carry a turn's tool guardrail results onto the streamed result.

    The non-streaming loop extends its run-wide lists from every turn result, so the streaming
    loop has to do the same for `RunResultStreaming` to report the guardrails that ran.
    """
    streamed_result.tool_input_guardrail_results = (
        streamed_result.tool_input_guardrail_results + turn_result.tool_input_guardrail_results
    )
    if publish_output_results:
        streamed_result.tool_output_guardrail_results = (
            streamed_result.tool_output_guardrail_results
            + turn_result.tool_output_guardrail_results
        )
    if isinstance(turn_result.next_step, NextStepRunAgain | NextStepHandoff):
        accepted_input_results.extend(turn_result.tool_input_guardrail_results)
        accepted_output_results.extend(turn_result.tool_output_guardrail_results)


async def _finalize_streamed_interruption(
    *,
    streamed_result: RunResultStreaming,
    save_items: Callable[[list[RunItem], str | None, bool | None], Awaitable[None]],
    items: list[RunItem],
    response_id: str | None,
    store_setting: bool | None,
    interruptions: list[ToolApprovalItem],
    processed_response: ProcessedResponse | None,
    checkpoint_reason: str | None = None,
) -> None:
    await save_items(items, response_id, store_setting)
    # A failed or cancelled save must not publish a resumable checkpoint.
    _complete_stream_interruption(
        streamed_result,
        interruptions=interruptions,
        processed_response=processed_response,
        checkpoint_reason=checkpoint_reason,
    )


T = TypeVar("T")


class _ToolTaskCancellation(Exception):
    """Carry selected tool cancellation across Task on Python versions that replace it."""

    def __init__(self, error: asyncio.CancelledError) -> None:
        super().__init__()
        self.error = error


async def preserve_tool_task_cancellation(awaitable: Awaitable[T]) -> T:
    try:
        return await awaitable
    except asyncio.CancelledError as error:
        if _is_tool_local_cancellation(error):
            raise _ToolTaskCancellation(error) from None
        raise


async def start_streaming(
    starting_input: str | list[TResponseInputItem],
    streamed_result: RunResultStreaming,
    starting_agent: Agent[TContext],
    max_turns: int | None,
    hooks: RunHooks[TContext],
    context_wrapper: RunContextWrapper[TContext],
    run_config: RunConfig,
    error_handlers: RunErrorHandlers[TContext] | None,
    previous_response_id: str | None,
    auto_previous_response_id: bool,
    conversation_id: str | None,
    session: Session | None,
    run_state: RunState[TContext] | None = None,
    *,
    trace_workflow_name: str,
    is_resumed_state: bool = False,
    use_default_limit: bool = False,
    sandbox_runtime: SandboxRuntime[TContext] | None = None,
):
    """Run the streaming loop for a run result."""
    if streamed_result.trace is not None:
        streamed_result.trace.start(mark_as_current=True)
    if run_state is not None:
        current_trace = get_current_trace()
        run_state.set_trace(current_trace if current_trace is not None else streamed_result.trace)
        streamed_result._trace_state = run_state._trace_state

    if is_resumed_state and run_state is not None:
        (
            conversation_id,
            previous_response_id,
            auto_previous_response_id,
        ) = apply_resumed_conversation_settings(
            run_state=run_state,
            conversation_id=conversation_id,
            previous_response_id=previous_response_id,
            auto_previous_response_id=auto_previous_response_id,
        )

    use_task_and_turn_spans = include_task_and_turn_spans(run_config.tracing)
    current_task_span: Span[TaskSpanData] | None = (
        task_span(name=trace_workflow_name) if use_task_and_turn_spans else None
    )
    if current_task_span is not None:
        current_task_span.start(mark_as_current=True)
    task_usage_delta = start_span_usage(context_wrapper.usage)

    try:
        resolved_reasoning_item_id_policy: ReasoningItemIdPolicy | None = (
            run_config.reasoning_item_id_policy
            if run_config.reasoning_item_id_policy is not None
            else (run_state._reasoning_item_id_policy if run_state is not None else None)
        )
        if run_state is not None:
            run_state._reasoning_item_id_policy = resolved_reasoning_item_id_policy
        streamed_result._reasoning_item_id_policy = resolved_reasoning_item_id_policy

        if is_resumed_state and run_state is not None:
            reject_unrecoverable_terminal_state(run_state)
            await resume_pending_session_write(
                run_state, session, wrapper=context_wrapper, defer_held=True
            )
            streamed_result._current_turn_persisted_item_count = (
                run_state._current_turn_persisted_item_count
            )

        if (
            conversation_id is not None
            or previous_response_id is not None
            or auto_previous_response_id
        ):
            server_conversation_tracker = OpenAIServerConversationTracker(
                conversation_id=conversation_id,
                previous_response_id=previous_response_id,
                auto_previous_response_id=auto_previous_response_id,
                reasoning_item_id_policy=resolved_reasoning_item_id_policy,
            )
        else:
            server_conversation_tracker = None

        def _sync_conversation_tracking_from_tracker() -> None:
            if server_conversation_tracker is None:
                return
            if run_state is not None:
                run_state._conversation_id = server_conversation_tracker.conversation_id
                run_state._previous_response_id = server_conversation_tracker.previous_response_id
                run_state._auto_previous_response_id = (
                    server_conversation_tracker.auto_previous_response_id
                )
            streamed_result._conversation_id = server_conversation_tracker.conversation_id
            streamed_result._previous_response_id = server_conversation_tracker.previous_response_id
            streamed_result._auto_previous_response_id = (
                server_conversation_tracker.auto_previous_response_id
            )

        if run_state is None:
            run_state = RunState(
                context=context_wrapper,
                original_input=copy_input_items(starting_input),
                starting_agent=starting_agent,
                max_turns=max_turns,
                conversation_id=conversation_id,
                previous_response_id=previous_response_id,
                auto_previous_response_id=auto_previous_response_id,
            )
            run_state._reasoning_item_id_policy = resolved_reasoning_item_id_policy
            streamed_result._state = run_state
        elif streamed_result._state is None:
            streamed_result._state = run_state
        if run_state is not None:
            streamed_result._model_input_items = list(run_state._generated_items)
            streamed_result._nested_history_owned_session_item_refs = list(
                run_state._nested_history_owned_session_item_refs
            )
            # Streamed follow-ups need the same normalized replay signal as sync runs when the
            # runner's continuation differs from the richer session history.
            streamed_result._replay_from_model_input_items = list(
                run_state._generated_items
            ) != list(run_state._session_items)

        if run_state is not None:
            run_state._conversation_id = conversation_id
            run_state._previous_response_id = previous_response_id
            run_state._auto_previous_response_id = auto_previous_response_id
        streamed_result._conversation_id = conversation_id
        streamed_result._previous_response_id = previous_response_id
        streamed_result._auto_previous_response_id = auto_previous_response_id
        prompt_cache_key_resolver = PromptCacheKeyResolver.from_run_state(
            run_state=run_state,
        )

        current_span: Span[AgentSpanData] | None = None
        if run_state is not None and run_state._current_agent is not None:
            current_agent = run_state._current_agent
        else:
            current_agent = starting_agent
        _validate_resumed_session_output_guardrail_safety(
            agent=current_agent,
            run_config=run_config,
            session=session,
            run_state=run_state if is_resumed_state else None,
        )
        if run_state is not None and session is None:
            streamed_result._current_turn_persisted_item_count = (
                run_state._current_turn_persisted_item_count
            )
        if run_state is not None:
            current_turn = run_state._current_turn
        else:
            current_turn = 0
        accepted_tool_input_guardrail_results = (
            list(run_state._tool_input_guardrail_results) if run_state is not None else []
        )
        accepted_tool_output_guardrail_results = (
            list(run_state._tool_output_guardrail_results) if run_state is not None else []
        )
        should_run_agent_start_hooks = True
        tool_use_tracker = AgentToolUseTracker()
        if run_state is not None:
            hydrate_tool_use_tracker(tool_use_tracker, run_state, starting_agent)

        pending_server_items: list[RunItem] | None = None
        pending_input_admission_items: list[InputItem] = []
        session_input_items_for_persistence: list[TResponseInputItem] | None = None

        async def _commit_pending_response(
            model_response: ModelResponse,
            processed_response: ProcessedResponse | None,
        ) -> bool:
            if run_state is None:
                return False
            return await commit_pending_response(
                run_state=run_state,
                tracker=server_conversation_tracker,
                admission_items=pending_input_admission_items,
                turn_model=current_bindings.turn_model,
                session=session,
                wrapper=context_wrapper,
                generated_items=streamed_result._model_input_items,
                session_items=streamed_result.new_items,
                prior_responses=streamed_result.raw_responses,
                model_response=model_response,
                processed_response=processed_response,
                current_turn=current_turn,
            )

        def _mark_response_hooks_started() -> None:
            if run_state is None or not isinstance(run_state._current_step, NextStepInterruption):
                return
            if run_state._current_step.response_accepted:
                run_state._current_step.llm_end_hooks_started = True

        if is_resumed_state and server_conversation_tracker is not None and run_state is not None:
            session_items: list[TResponseInputItem] | None = None
            if session is not None:
                try:
                    session_items = await _session_get_items(
                        session,
                        wrapper=context_wrapper,
                    )
                except Exception:
                    session_items = None
            server_conversation_tracker.hydrate_from_state(
                original_input=run_state._original_input,
                generated_items=run_state._generated_items,
                model_responses=run_state._model_responses,
                session_items=session_items,
                unsent_tool_call_ids=get_unsent_tool_call_ids_for_interrupted_state(run_state),
            )

        streamed_result._event_queue.put_nowait(AgentUpdatedStreamEvent(new_agent=current_agent))

        prepared_input: str | list[TResponseInputItem]
        if is_resumed_state and run_state is not None:
            prepared_input = normalize_resumed_input(starting_input)
            (
                prepared_input,
                run_state._nested_history_owned_session_item_refs,
            ) = reconcile_nested_history_owned_input_after_rewrite(
                starting_input,
                prepared_input,
                run_state._nested_history_owned_session_item_refs,
            )
            run_state._original_input = copy_input_items(prepared_input)
            streamed_result._nested_history_owned_session_item_refs = list(
                run_state._nested_history_owned_session_item_refs
            )
            streamed_result.input = prepared_input
            streamed_result._original_input_for_persistence = []
            streamed_result._stream_input_persisted = True
        else:
            server_manages_conversation = server_conversation_tracker is not None
            prepared_input, session_items_snapshot = await prepare_input_with_session(
                starting_input,
                session,
                run_config.session_input_callback,
                run_config.session_settings,
                include_history_in_prepared_input=not server_manages_conversation,
                preserve_dropped_new_items=True,
                reasoning_item_id_policy=resolved_reasoning_item_id_policy,
                wrapper=context_wrapper,
            )
            streamed_result.input = prepared_input
            streamed_result._original_input = copy_input_items(prepared_input)
            if server_manages_conversation:
                streamed_result._original_input_for_persistence = []
                streamed_result._stream_input_persisted = True
            else:
                session_input_items_for_persistence = session_items_snapshot
                streamed_result._original_input_for_persistence = session_items_snapshot

        async def _save_resumed_items(
            items: list[RunItem],
            response_id: str | None,
            store_setting: bool | None,
            handoff_input_filtered: bool = False,
            filtered_context_items: list[RunItem] | None = None,
        ) -> None:
            await _save_resumed_stream_items(
                session=session,
                server_conversation_tracker=server_conversation_tracker,
                streamed_result=streamed_result,
                run_state=run_state,
                items=items,
                handoff_input_filtered=handoff_input_filtered,
                filtered_context_items=filtered_context_items,
                response_id=response_id,
                store=store_setting,
            )

        async def _persist_resumed_items(
            turn_result: SingleStepResult, *, defer_settlement: bool = False
        ) -> None:
            if session is not None and not await _should_persist_stream_items(
                session=session,
                server_conversation_tracker=server_conversation_tracker,
                streamed_result=streamed_result,
            ):
                take_held_session_write(run_state)
                return
            streamed_result._current_turn_persisted_item_count = await persist_resumed_turn(
                run_state=run_state,
                session=session,
                items=turn_session_items,
                defer_settlement=defer_settlement,
                handoff_input_filtered=turn_result.handoff_input_filtered,
                filtered_context_items=turn_result.pre_step_items,
                current_response_items=resumed_response_boundary.items,
                persisted_count=streamed_result._current_turn_persisted_item_count,
                response_id=turn_result.model_response.response_id,
                reasoning_item_id_policy=streamed_result._reasoning_item_id_policy,
                store=store_setting,
                wrapper=streamed_result.context_wrapper,
            )
            if run_state is not None:
                run_state._current_turn_persisted_item_count = (
                    streamed_result._current_turn_persisted_item_count
                )

        async def _save_stream_items_with_count(
            items: list[RunItem], response_id: str | None, store_setting: bool | None
        ) -> None:
            await _save_stream_items(
                session=session,
                server_conversation_tracker=server_conversation_tracker,
                streamed_result=streamed_result,
                run_state=run_state,
                items=items,
                response_id=response_id,
                update_persisted_count=True,
                store=store_setting,
            )

        async def _save_stream_items_without_count(
            items: list[RunItem], response_id: str | None, store_setting: bool | None
        ) -> None:
            await _save_stream_items(
                session=session,
                server_conversation_tracker=server_conversation_tracker,
                streamed_result=streamed_result,
                run_state=run_state,
                items=items,
                response_id=response_id,
                update_persisted_count=False,
                store=store_setting,
                resumed_write_state=(
                    run_state
                    if run_state is not None
                    and isinstance(run_state._current_step, NextStepRunAgain)
                    else None
                ),
            )

        async def _save_max_turns_items(
            items: list[RunItem], response_id: str | None, store_setting: bool | None
        ) -> None:
            if not await _should_persist_stream_items(
                session=session,
                server_conversation_tracker=server_conversation_tracker,
                streamed_result=streamed_result,
            ):
                return
            saved_count = await save_result_to_session(
                session,
                [],
                list(items),
                None,
                response_id=response_id,
                reasoning_item_id_policy=streamed_result._reasoning_item_id_policy,
                store=store_setting,
                wrapper=streamed_result.context_wrapper,
            )
            streamed_result._current_turn_persisted_item_count += saved_count
    except BaseException:
        if current_task_span is not None:
            attach_usage_to_span(
                current_task_span,
                task_usage_delta(context_wrapper.usage),
            )
            current_task_span.finish(reset_current=True)
        if streamed_result.trace is not None:
            streamed_result.trace.finish(reset_current=True)
        if not streamed_result.is_complete:
            streamed_result.is_complete = True
            streamed_result._event_queue.put_nowait(QueueCompleteSentinel())
        raise

    next_adapter: _PreparedAdapter | None = None
    initial_request = not is_resumed_state
    try:
        while True:
            validate_output_guardrails_with_server_managed_conversation(
                current_agent,
                run_config,
                conversation_id=conversation_id,
                previous_response_id=previous_response_id,
                auto_previous_response_id=auto_previous_response_id,
            )
            if initial_request:
                all_input_guardrails = starting_agent.input_guardrails + (
                    run_config.input_guardrails or []
                )
                # Input preparation can change the configured checks before the first turn.
                streamed_result._initial_input_guardrails_pending = bool(all_input_guardrails)
            else:
                all_input_guardrails = []
            sequential_guardrails = [g for g in all_input_guardrails if not g.run_in_parallel]
            parallel_guardrails = [g for g in all_input_guardrails if g.run_in_parallel]
            current_bindings = bind_public_agent(current_agent)
            execution_agent = current_bindings.execution_agent
            prepared_turn_input = copy_input_items(streamed_result.input)
            if sequential_guardrails and (
                (sandbox_runtime is not None and sandbox_runtime.enabled)
                or (max_turns != 0 and has_provider_history(prepared_turn_input))
            ):
                # A blocking guardrail can prevent sandbox startup or model selection.
                existing_input_guardrail_count = len(streamed_result.input_guardrail_results)
                await run_input_guardrails_with_queue(
                    starting_agent,
                    sequential_guardrails,
                    ItemHelpers.input_to_new_input_list(prepared_turn_input),
                    context_wrapper,
                    streamed_result,
                    None,
                    completes_initial_input=not parallel_guardrails,
                )
                for result in streamed_result.input_guardrail_results[
                    existing_input_guardrail_count:
                ]:
                    if result.output.tripwire_triggered:
                        streamed_result._event_queue.put_nowait(QueueCompleteSentinel())
                        session_input_items_for_persistence = (
                            await persist_session_items_for_guardrail_trip(
                                session,
                                server_conversation_tracker,
                                session_input_items_for_persistence,
                                starting_input,
                                run_state,
                                store=current_agent.model_settings.resolve(
                                    run_config.model_settings
                                ).store,
                                wrapper=context_wrapper,
                            )
                        )
                        raise streamed_result._input_guardrail_tripwire(result)
                sequential_guardrails = []

            if sandbox_runtime is not None:
                input_before_sandbox = copy_input_items(prepared_turn_input)
                prepared_sandbox = await sandbox_runtime.prepare_agent(
                    current_agent=current_agent,
                    current_input=prepared_turn_input,
                    context_wrapper=context_wrapper,
                    is_resumed_state=is_resumed_state,
                )
                current_bindings = prepared_sandbox.bindings
                execution_agent = current_bindings.execution_agent
                prepared_turn_input, retained_owned_refs = (
                    reconcile_nested_history_owned_input_after_rewrite(
                        input_before_sandbox,
                        prepared_sandbox.input,
                        streamed_result._nested_history_owned_session_item_refs,
                    )
                )
                streamed_result._nested_history_owned_session_item_refs = retained_owned_refs
                streamed_result.input = prepared_turn_input
                streamed_result._original_input = copy_input_items(prepared_turn_input)
                if run_state is not None:
                    run_state._original_input = copy_input_items(prepared_turn_input)
                    run_state._nested_history_owned_session_item_refs = list(retained_owned_refs)
                sandbox_runtime.apply_result_metadata(streamed_result)

            current_bindings.turn_model.adapter = next_adapter
            next_adapter = None
            # Resumed tool work belongs to the agent even when it finishes or fails
            # before another model turn starts. Keep turn accounting below.
            if current_span is None:
                if (output_schema := get_output_schema(execution_agent)) is not None:
                    output_type_name = output_schema.name()
                else:
                    output_type_name = "str"

                current_span = agent_span(
                    name=current_agent.name,
                    handoffs=[],
                    tools=[],
                    output_type=output_type_name,
                )
                current_span.start(mark_as_current=True)

            if is_resumed_state and run_state is not None and run_state._current_step is not None:
                if isinstance(run_state._current_step, NextStepInterruption):
                    if not run_state._model_responses:
                        raise UserError("No model response found in previous state")
                    if run_state._last_processed_response is None:
                        if run_state._current_step.response_accepted:
                            raise UserError(
                                "An accepted model response could not be processed; "
                                "start a new run instead of retrying it"
                            )
                        raise UserError("No processed response found in previous state")

                    last_model_response = run_state._model_responses[-1]
                    resumed_response_boundary = _current_response_boundary(
                        (),
                        run_state._last_processed_response,
                        run_state,
                    )
                    for item in resumed_response_boundary.items:
                        ensure_nested_history_run_item_occurrence_key(item)
                    guardrail_result_start = (
                        run_state._last_processed_response.tool_output_guardrail_result_start
                    )
                    blocked_output_owner_starts = _BlockedOutputOwnerStarts(
                        run_state_generated_items=resumed_response_boundary.generated_start,
                        run_state_session_items=resumed_response_boundary.session_start,
                        run_state_model_responses=len(run_state._model_responses) - 1,
                        run_state_tool_output_guardrail_results=(
                            guardrail_result_start
                            if guardrail_result_start is not None
                            else len(run_state._tool_output_guardrail_results)
                        ),
                        streamed_new_items=resumed_response_boundary.session_start,
                        streamed_model_input_items=resumed_response_boundary.generated_start,
                        streamed_raw_responses=len(streamed_result.raw_responses) - 1,
                        streamed_tool_output_guardrail_results=(
                            guardrail_result_start
                            if guardrail_result_start is not None
                            else len(streamed_result.tool_output_guardrail_results)
                        ),
                    )

                    # The resolver can checkpoint outputs before callbacks finish.
                    # Append this attempt's new items to its starting history only.
                    base_session_items = list(run_state._session_items)
                    try:
                        should_run_agent_start_hooks = await start_resumed_tools(
                            current_agent,
                            run_state,
                            session,
                            context_wrapper,
                            hooks,
                            should_run_agent_start_hooks,
                        )
                        turn_result = await resolve_interrupted_turn(
                            agent_span=current_span,
                            bindings=current_bindings,
                            session=session,
                            tool_use_tracker=tool_use_tracker,
                            original_input=run_state._original_input,
                            original_pre_step_items=run_state._generated_items,
                            new_response=last_model_response,
                            processed_response=run_state._last_processed_response,
                            hooks=hooks,
                            context_wrapper=context_wrapper,
                            run_config=run_config,
                            server_manages_conversation=server_conversation_tracker is not None,
                            run_state=run_state,
                            error_handlers=error_handlers,
                        )
                    except (Exception, asyncio.CancelledError) as exc:
                        # Private resumable state follows the source checkpoint even when
                        # a callback propagates a redacted error from a nested run.
                        streamed_result._model_input_items = list(run_state._generated_items)
                        streamed_result._last_processed_response = (
                            run_state._last_processed_response
                        )
                        streamed_result._replay_from_model_input_items = (
                            streamed_result._model_input_items != streamed_result.new_items
                        )
                        if not _is_error_data_redacted(exc):
                            streamed_result.new_items = resumed_failure_items(
                                run_state, current_agent, run_config
                            )
                            streamed_result._replay_from_model_input_items = (
                                streamed_result._model_input_items != streamed_result.new_items
                            )
                            streamed_result.tool_input_guardrail_results = list(
                                run_state._tool_input_guardrail_results
                            )
                            processed = run_state._last_processed_response
                            result_start = processed.tool_output_guardrail_result_start
                            streamed_result.tool_output_guardrail_results = list(
                                run_state._tool_output_guardrail_results
                            )[:result_start]
                        raise

                    tool_use_tracker.record_processed_response(
                        current_agent, run_state._last_processed_response
                    )
                    streamed_result._tool_use_tracker_snapshot = serialize_tool_use_tracker(
                        tool_use_tracker,
                        starting_agent=(
                            run_state._starting_agent
                            if run_state is not None and run_state._starting_agent is not None
                            else starting_agent
                        ),
                    )

                    generated_items, resumed_session_items, turn_session_items = resumed_turn_items(
                        turn_result, base_session_items, run_state
                    )
                    pause_step, should_run_agent_start_hooks = await resolve_resumed_turn_pause(
                        turn_result,
                        run_state,
                        current_bindings,
                        run_config,
                        generated_items,
                        current_turn,
                        context_wrapper,
                        hooks,
                        tool_use_tracker,
                        should_run_agent_start_hooks,
                    )
                    retry_terminal_output = (
                        isinstance(turn_result.next_step, NextStepFinalOutput)
                        and turn_result.has_recovered_tool_outputs
                    )
                    if retry_terminal_output:
                        # Keep approval anchors in the pending checkpoint. The
                        # finalized history drops them and is published after allow.
                        streamed_result._model_input_items = list(run_state._generated_items)
                        streamed_result._replay_from_model_input_items = (
                            streamed_result._model_input_items != streamed_result.new_items
                        )
                    else:
                        _publish_resumed_stream_turn(
                            streamed_result,
                            run_state,
                            turn_result,
                            generated_items,
                            resumed_session_items,
                        )

                    if not isinstance(turn_result.next_step, NextStepFinalOutput):
                        if guardrail_result_start is not None:
                            streamed_result.tool_output_guardrail_results.extend(
                                accepted_tool_output_guardrail_results[guardrail_result_start:]
                            )
                        stream_step_items_to_queue(
                            list(turn_session_items), streamed_result._event_queue
                        )
                    store_setting = resumed_response_store(
                        run_state,
                        turn_result.model_response.response_id,
                        current_agent.model_settings.resolve(run_config.model_settings).store,
                    )

                    _accumulate_tool_guardrail_results(
                        streamed_result,
                        turn_result,
                        accepted_input_results=accepted_tool_input_guardrail_results,
                        accepted_output_results=accepted_tool_output_guardrail_results,
                        publish_output_results=not isinstance(
                            turn_result.next_step, NextStepFinalOutput
                        ),
                    )

                    if pause_step is not None:
                        if run_state is not None:
                            run_state._tool_input_guardrail_results = [
                                *accepted_tool_input_guardrail_results,
                                *turn_result.tool_input_guardrail_results,
                            ]
                            run_state._tool_output_guardrail_results = [
                                *accepted_tool_output_guardrail_results,
                                *turn_result.tool_output_guardrail_results,
                            ]
                        await _persist_resumed_items(
                            turn_result,
                            defer_settlement=_should_defer_interrupted_session_items(
                                current_agent, run_config
                            ),
                        )
                        _complete_stream_interruption(
                            streamed_result,
                            interruptions=approvals_from_step(pause_step),
                            processed_response=run_state._last_processed_response,
                            checkpoint_reason=turn_result.model_response.checkpoint_reason,
                        )
                        break

                    if isinstance(turn_result.next_step, NextStepHandoff):
                        if run_state is not None:
                            # `_accumulate_tool_guardrail_results` already folded this turn's
                            # results in; publish them before the fallible append.
                            run_state._tool_input_guardrail_results = list(
                                accepted_tool_input_guardrail_results
                            )
                            run_state._tool_output_guardrail_results = list(
                                accepted_tool_output_guardrail_results
                            )
                        current_agent = turn_result.next_step.new_agent
                        if run_state is not None:
                            run_state._current_agent = current_agent
                        _publish_streamed_result_agent(streamed_result, current_agent)
                        await _persist_resumed_items(turn_result)
                        if current_span is not None:
                            current_span.finish(reset_current=True)
                        current_span = None
                        should_run_agent_start_hooks = True
                        streamed_result._event_queue.put_nowait(
                            AgentUpdatedStreamEvent(new_agent=current_agent)
                        )
                        if await _wait_for_streamed_turn_events_and_stop_if_cancelled(
                            streamed_result
                        ):
                            break
                        continue

                    if isinstance(turn_result.next_step, NextStepFinalOutput):
                        streamed_result._last_processed_response = (
                            turn_result.processed_response
                            if turn_result.processed_response is not None
                            else run_state._last_processed_response
                        )
                        followup = await _finalize_streamed_final_output(
                            streamed_result=streamed_result,
                            agent=current_agent,
                            run_config=run_config,
                            output=turn_result.next_step.output,
                            accepts_followup=turn_result.next_step.accepts_followup,
                            context_wrapper=context_wrapper,
                            save_items=_save_resumed_items,
                            items=list(turn_session_items),
                            model_response=turn_result.model_response,
                            processed_response=streamed_result._last_processed_response,
                            owner_starts=blocked_output_owner_starts,
                            response_id=turn_result.model_response.response_id,
                            store_setting=store_setting,
                            stream_items_after_guardrails=True,
                            retry_on_guardrail_error=retry_terminal_output,
                        )
                        if streamed_result._stored_exception is not None:
                            break
                        if retry_terminal_output:
                            _publish_resumed_stream_turn(
                                streamed_result,
                                run_state,
                                turn_result,
                                generated_items,
                                resumed_session_items,
                            )
                        if guardrail_result_start is not None:
                            streamed_result.tool_output_guardrail_results.extend(
                                accepted_tool_output_guardrail_results[guardrail_result_start:]
                            )
                        streamed_result.tool_output_guardrail_results.extend(
                            turn_result.tool_output_guardrail_results
                        )
                        if followup:
                            continue
                        if session is None:
                            # A detached final output has no Session to settle against
                            # and the run ends here, so the batch is discarded rather
                            # than left to invalidate the completed run's checkpoint.
                            # Only here, though: the finalization above runs the hooks,
                            # the guardrails and the final save, any of which can raise,
                            # and a run that raises may still be retried or reattached
                            # with the executed tool's call and output reachable only
                            # through this batch.
                            take_held_session_write(run_state)
                        run_state._current_step = None
                        break

                    if isinstance(turn_result.next_step, NextStepRunAgain):
                        await _persist_resumed_items(turn_result)
                        run_state._current_step = turn_result.next_step
                        if await _wait_for_streamed_turn_events_and_stop_if_cancelled(
                            streamed_result
                        ):
                            break
                        next_adapter = current_bindings.turn_model.adapter
                        continue

                    run_state._current_step = None

            if _stop_before_next_turn(streamed_result):
                break

            if run_state is not None:
                should_run_agent_start_hooks = await prepare_turn_input(
                    current_bindings,
                    run_config,
                    tool_use_tracker,
                    run_state,
                    streamed_result.input,
                    streamed_result._model_input_items,
                    current_turn,
                    context_wrapper,
                    hooks,
                    should_run_agent_start_hooks,
                    streamed_result,
                    initial_request=initial_request,
                    session=session,
                    current_span=current_span,
                )
                if _stop_before_next_turn(streamed_result):
                    break
            continuation = current_bindings.turn_model.continuation
            if run_state is not None and (run_state._pending_input or continuation is not None):
                store_setting = current_agent.model_settings.resolve(
                    run_config.model_settings
                ).store
                admission_items = await admit_pending_input(
                    run_state=run_state,
                    continuation=continuation,
                    agent=current_agent,
                    session=session,
                    server_conversation_tracker=server_conversation_tracker,
                    store=store_setting,
                    wrapper=context_wrapper,
                )
                streamed_result._model_input_items.extend(admission_items)
                streamed_result.new_items.extend(admission_items)
                if pending_server_items is not None:
                    pending_server_items.extend(admission_items)
                pending_input_admission_items = admission_items
                if server_conversation_tracker is None:
                    run_state._generated_items = list(streamed_result._model_input_items)
                    run_state._session_items = list(streamed_result.new_items)
                if _stop_before_next_turn(streamed_result):
                    break

            initial_request = False
            current_turn += 1
            streamed_result.current_turn = current_turn
            streamed_result._current_turn_persisted_item_count = 0
            if run_state is not None:
                run_state._current_turn_persisted_item_count = 0

            if max_turns is not None and current_turn > max_turns:
                _error_tracing.attach_error_to_span(
                    current_span,
                    SpanError(
                        message="Max turns exceeded",
                        data={"max_turns": max_turns},
                    ),
                )
                max_turns_error = MaxTurnsExceeded(f"Max turns ({max_turns}) exceeded")
                handler_configured = bool(
                    error_handlers and error_handlers.get("max_turns") is not None
                )
                if handler_configured:
                    streamed_result._max_turns_handled = True
                run_error_data = build_run_error_data(
                    input=streamed_result.input,
                    new_items=streamed_result.new_items,
                    raw_responses=streamed_result.raw_responses,
                    last_agent=current_agent,
                    reasoning_item_id_policy=streamed_result._reasoning_item_id_policy,
                )
                handler_result = await resolve_run_error_handler_result(
                    error_handlers=error_handlers,
                    error_kind="max_turns",
                    error=max_turns_error,
                    context_wrapper=context_wrapper,
                    run_data=run_error_data,
                )
                if handler_result is None:
                    if handler_configured:
                        streamed_result._max_turns_handled = False
                    streamed_result._event_queue.put_nowait(QueueCompleteSentinel())
                    break

                await _persist_stream_input_if_needed(
                    streamed_result=streamed_result,
                    session=session,
                    server_conversation_tracker=server_conversation_tracker,
                    context_wrapper=context_wrapper,
                )

                validated_output = validate_handler_final_output(
                    current_agent, handler_result.final_output
                )
                output_text = format_final_output_text(current_agent, validated_output)
                synthesized_item = create_message_output_item(current_agent, output_text)
                include_in_history = handler_result.include_in_history
                store_setting = current_agent.model_settings.resolve(
                    run_config.model_settings
                ).store

                await run_final_output_hooks(
                    current_agent, hooks, context_wrapper, validated_output
                )

                def _record_max_turns_handler_output(
                    publish_events: bool,
                    include_in_history: bool = include_in_history,
                    synthesized_item: RunItem = synthesized_item,
                ) -> None:
                    if not include_in_history:
                        return
                    streamed_result._model_input_items.append(synthesized_item)
                    streamed_result.new_items.append(synthesized_item)
                    if run_state is not None and not is_resumed_state:
                        run_state._generated_items = list(streamed_result._model_input_items)
                        run_state._clear_generated_items_last_processed_marker()
                        run_state._session_items = list(streamed_result.new_items)
                    if publish_events:
                        stream_step_items_to_queue([synthesized_item], streamed_result._event_queue)

                await _finalize_streamed_final_output(
                    streamed_result=streamed_result,
                    agent=current_agent,
                    run_config=run_config,
                    output=validated_output,
                    context_wrapper=context_wrapper,
                    save_items=_save_max_turns_items,
                    items=[synthesized_item] if include_in_history else [],
                    model_response=None,
                    processed_response=None,
                    owner_starts=_BlockedOutputOwnerStarts(
                        run_state_generated_items=(
                            len(run_state._generated_items) if run_state is not None else None
                        ),
                        run_state_session_items=(
                            len(run_state._session_items) if run_state is not None else None
                        ),
                        run_state_model_responses=(
                            len(run_state._model_responses) if run_state is not None else None
                        ),
                        run_state_tool_output_guardrail_results=(
                            len(run_state._tool_output_guardrail_results)
                            if run_state is not None
                            else None
                        ),
                        streamed_new_items=len(streamed_result.new_items),
                        streamed_model_input_items=len(streamed_result._model_input_items),
                        streamed_raw_responses=len(streamed_result.raw_responses),
                        streamed_tool_output_guardrail_results=len(
                            streamed_result.tool_output_guardrail_results
                        ),
                    ),
                    response_id=None,
                    store_setting=store_setting,
                    on_persisted_after_guardrails=_record_max_turns_handler_output,
                )
                if streamed_result._stored_exception is not None:
                    break
                streamed_result._max_turns_handled = True
                streamed_result.current_turn = max_turns
                # A max-turn handler ends the run, so a held Session write still
                # standing has no later gate-legal exit to settle it. Discarding it
                # keeps the finished run's checkpoint loadable and matches the
                # non-streaming runner, which reports the same terminal state.
                take_held_session_write(run_state)
                if run_state is not None and not is_resumed_state:
                    run_state._current_turn = max_turns
                    run_state._current_step = None
                break

            if current_turn == 1:
                if sequential_guardrails:
                    await run_input_guardrails_with_queue(
                        starting_agent,
                        sequential_guardrails,
                        ItemHelpers.input_to_new_input_list(prepared_turn_input),
                        context_wrapper,
                        streamed_result,
                        current_span,
                        completes_initial_input=not parallel_guardrails,
                    )
                    for result in streamed_result.input_guardrail_results:
                        if result.output.tripwire_triggered:
                            streamed_result._event_queue.put_nowait(QueueCompleteSentinel())
                            session_input_items_for_persistence = (
                                await persist_session_items_for_guardrail_trip(
                                    session,
                                    server_conversation_tracker,
                                    session_input_items_for_persistence,
                                    starting_input,
                                    run_state,
                                    store=current_agent.model_settings.resolve(
                                        run_config.model_settings
                                    ).store,
                                    wrapper=context_wrapper,
                                )
                            )
                            raise streamed_result._input_guardrail_tripwire(result)

                if parallel_guardrails:
                    streamed_result._input_guardrails_task = asyncio.create_task(
                        run_input_guardrails_with_queue(
                            starting_agent,
                            parallel_guardrails,
                            ItemHelpers.input_to_new_input_list(prepared_turn_input),
                            context_wrapper,
                            streamed_result,
                            current_span,
                            completes_initial_input=True,
                        )
                    )
                    track_input_guardrail_task(streamed_result._input_guardrails_task)
            try:
                if run_state is not None and _has_output_guardrails(current_agent, run_config):
                    _synchronize_accepted_run_state(
                        run_state,
                        generated_items=streamed_result._model_input_items,
                        session_items=streamed_result.new_items,
                        model_responses=streamed_result.raw_responses,
                        tool_input_guardrail_results=accepted_tool_input_guardrail_results,
                        tool_output_guardrail_results=accepted_tool_output_guardrail_results,
                        current_turn=current_turn,
                    )

                blocked_output_owner_starts = _BlockedOutputOwnerStarts(
                    run_state_generated_items=(
                        len(run_state._generated_items) if run_state is not None else None
                    ),
                    run_state_session_items=(
                        len(run_state._session_items) if run_state is not None else None
                    ),
                    run_state_model_responses=(
                        len(run_state._model_responses) if run_state is not None else None
                    ),
                    run_state_tool_output_guardrail_results=(
                        len(run_state._tool_output_guardrail_results)
                        if run_state is not None
                        else None
                    ),
                    streamed_new_items=len(streamed_result.new_items),
                    streamed_model_input_items=len(streamed_result._model_input_items),
                    streamed_raw_responses=len(streamed_result.raw_responses),
                    streamed_tool_output_guardrail_results=len(
                        streamed_result.tool_output_guardrail_results
                    ),
                )
                logger.debug(
                    "Starting turn %s, current_agent=%s",
                    current_turn,
                    current_agent.name,
                )
                turn_usage_delta = start_span_usage(context_wrapper.usage)
                current_turn_span = (
                    turn_span(
                        turn=current_turn,
                        agent_name=current_agent.name,
                    )
                    if use_task_and_turn_spans
                    else None
                )
                if current_turn_span is not None:
                    current_turn_span.start(mark_as_current=True)
                partial_tool_results: list[SingleStepResult] = []
                try:
                    if (
                        session is not None
                        and server_conversation_tracker is None
                        and not streamed_result._stream_input_persisted
                    ):
                        streamed_result._original_input_for_persistence = (
                            session_input_items_for_persistence
                            if session_input_items_for_persistence is not None
                            else []
                        )
                    turn_result = await run_single_turn_streamed(
                        streamed_result,
                        current_bindings,
                        hooks,
                        context_wrapper,
                        run_config,
                        should_run_agent_start_hooks,
                        tool_use_tracker,
                        server_conversation_tracker,
                        pending_server_items=pending_server_items,
                        session=session,
                        reasoning_item_id_policy=resolved_reasoning_item_id_policy,
                        prompt_cache_key_resolver=prompt_cache_key_resolver,
                        error_handlers=error_handlers,
                        agent_span=current_span,
                        on_response_accepted=_commit_pending_response,
                        on_response_hooks_started=_mark_response_hooks_started,
                        run_state=run_state,
                        on_tool_execution_error=partial_tool_results.append,
                    )
                except _ModelSteered:
                    await _wait_for_streamed_input_checks(streamed_result)
                    if not current_bindings.turn_model.dispatched:
                        current_turn -= 1
                        streamed_result.current_turn = current_turn
                    pending_server_items = None
                    should_run_agent_start_hooks = False
                    if run_state is not None:
                        run_state._current_turn = current_turn
                        if run_state._current_step is None:
                            run_state._current_step = NextStepRunAgain()
                    continue
                except (Exception, asyncio.CancelledError) as tool_error:
                    if not partial_tool_results:
                        raise
                    input_task = streamed_result._input_guardrails_task
                    if partial_tool_results and input_task is not None and not input_task.done():
                        # The finalizer already waits for this verdict. Settle it before
                        # publishing, without letting a late verdict replace the tool error.
                        streamed_result._tool_error_selected = True
                        try:
                            await input_guardrail_tripwire_triggered_for_stream(
                                streamed_result, ignore_cancelled=True
                            )
                        except Exception:
                            pass
                    input_accepted = input_task is None or (
                        input_task.done()
                        and not input_task.cancelled()
                        and input_task.exception() is None
                    )
                    if (
                        partial_tool_results
                        and input_accepted
                        and streamed_result._triggered_input_guardrail_result is None
                    ):
                        partial_result = partial_tool_results[0]
                        streamed_result._model_input_items.extend(partial_result.new_step_items)
                        streamed_result.new_items.extend(partial_result.new_step_items)
                        streamed_result.raw_responses.append(partial_result.model_response)
                        _accumulate_tool_guardrail_results(
                            streamed_result,
                            partial_result,
                            accepted_input_results=accepted_tool_input_guardrail_results,
                            accepted_output_results=accepted_tool_output_guardrail_results,
                        )
                        streamed_result._tool_use_tracker_snapshot = serialize_tool_use_tracker(
                            tool_use_tracker,
                            starting_agent=(
                                run_state._starting_agent
                                if run_state is not None and run_state._starting_agent is not None
                                else starting_agent
                            ),
                        )
                        if run_state is not None:
                            _synchronize_accepted_run_state(
                                run_state,
                                generated_items=streamed_result._model_input_items,
                                session_items=streamed_result.new_items,
                                model_responses=streamed_result.raw_responses,
                                tool_input_guardrail_results=(
                                    streamed_result.tool_input_guardrail_results
                                ),
                                tool_output_guardrail_results=(
                                    streamed_result.tool_output_guardrail_results
                                ),
                                current_turn=current_turn,
                            )
                            run_state._current_step = NextStepRunAgain()
                            run_state.set_tool_use_tracker_snapshot(
                                streamed_result._tool_use_tracker_snapshot
                            )
                        stream_step_items_to_queue(
                            [
                                item
                                for item in partial_result.new_step_items
                                if item.type == "tool_call_output_item"
                                # Model-provided outputs were already emitted before execution.
                                and _stream_event_item_occurrence_key(item) is None
                            ],
                            streamed_result._event_queue,
                        )
                        _mark_error_to_drain_stream_events(tool_error)
                        try:
                            await _save_stream_items_without_count(
                                partial_result.new_step_items,
                                partial_result.model_response.response_id,
                                current_agent.model_settings.resolve(
                                    run_config.model_settings
                                ).store,
                            )
                        except Exception:
                            logger.warning("Failed to save completed tools after a tool error")
                    raise
                finally:
                    if pending_input_admission_items and server_conversation_tracker is not None:
                        discard_unaccepted_input(
                            tracker=server_conversation_tracker,
                            admission_items=pending_input_admission_items,
                            generated_items=streamed_result._model_input_items,
                            session_items=streamed_result.new_items,
                        )
                    # Publish the inherited limit even if a first-turn hook failed.
                    turn_plugin = current_bindings.turn_model.plugin
                    if use_default_limit and current_turn == 1 and turn_plugin is not None:
                        max_turns = streamed_result.max_turns = turn_plugin.default_max_turns
                        if run_state is not None:
                            run_state._max_turns = max_turns
                    if current_turn_span is not None:
                        attach_usage_to_span(
                            current_turn_span,
                            turn_usage_delta(context_wrapper.usage),
                        )
                        current_turn_span.finish(reset_current=True)
                logger.debug(
                    "Turn %s complete, next_step type=%s",
                    current_turn,
                    type(turn_result.next_step).__name__,
                )
                should_run_agent_start_hooks = False
                streamed_result._tool_use_tracker_snapshot = serialize_tool_use_tracker(
                    tool_use_tracker,
                    starting_agent=(
                        run_state._starting_agent
                        if run_state is not None and run_state._starting_agent is not None
                        else starting_agent
                    ),
                )

                streamed_result.raw_responses = streamed_result.raw_responses + [
                    turn_result.model_response
                ]
                _accumulate_tool_guardrail_results(
                    streamed_result,
                    turn_result,
                    accepted_input_results=accepted_tool_input_guardrail_results,
                    accepted_output_results=accepted_tool_output_guardrail_results,
                )
                input_before_turn_rewrite = streamed_result.input
                streamed_result.input = turn_result.original_input
                if isinstance(turn_result.next_step, NextStepHandoff):
                    streamed_result._original_input = copy_input_items(turn_result.original_input)
                    if run_state is not None:
                        run_state._original_input = copy_input_items(turn_result.original_input)
                streamed_result._model_input_items = (
                    turn_result.pre_step_items + turn_result.new_step_items
                )
                turn_session_items = session_items_for_turn(turn_result)
                streamed_result.new_items.extend(turn_session_items)
                if run_state is not None and (
                    pending_input_admission_items
                    or current_bindings.turn_model.continuation is not None
                    or _current_input_queue.get() is not None
                ):
                    run_state._generated_items = list(streamed_result._model_input_items)
                    run_state._session_items = list(streamed_result.new_items)
                    run_state._model_responses = list(streamed_result.raw_responses)
                    run_state._last_processed_response = turn_result.processed_response
                    run_state._current_turn = current_turn
                    run_state._mark_generated_items_merged_with_last_processed()
                pending_input_admission_items = []
                if turn_result.nested_history_owned_items is not None:
                    owned_refs = reconcile_nested_history_owned_session_item_refs(
                        streamed_result.new_items,
                        streamed_result._nested_history_owned_session_item_refs,
                        input_before_turn_rewrite,
                        turn_result.original_input,
                        turn_result.nested_history_owned_items,
                    )
                    streamed_result._nested_history_owned_session_item_refs = owned_refs
                    if run_state is not None:
                        run_state._nested_history_owned_session_item_refs = list(owned_refs)
                streamed_result._replay_from_model_input_items = list(
                    streamed_result._model_input_items
                ) != list(streamed_result.new_items)
                store_setting = current_agent.model_settings.resolve(
                    run_config.model_settings
                ).store
                if server_conversation_tracker is not None:
                    pending_server_items = list(turn_result.new_step_items)

                if isinstance(turn_result.next_step, NextStepRunAgain):
                    streamed_result._current_turn_persisted_item_count = 0
                    if run_state is not None:
                        run_state._current_turn_persisted_item_count = 0

                if server_conversation_tracker is not None:
                    server_conversation_tracker.track_server_items(turn_result.model_response)

                if isinstance(turn_result.next_step, NextStepHandoff) or (
                    isinstance(turn_result.next_step, NextStepRunAgain)
                    and (max_turns is None or current_turn < max_turns)
                ):
                    await _wait_for_streamed_input_checks(streamed_result)

                if isinstance(turn_result.next_step, NextStepHandoff):
                    current_agent = turn_result.next_step.new_agent
                    if run_state is not None:
                        run_state._current_agent = current_agent
                    _publish_streamed_result_agent(streamed_result, current_agent)
                    if streamed_result._state is not None:
                        streamed_result._state._current_step = NextStepRunAgain()
                    # Queue the agent-transition event before the fallible session append so
                    # stream consumers observe the transition even if the append later raises.
                    streamed_result._event_queue.put_nowait(
                        AgentUpdatedStreamEvent(new_agent=current_agent)
                    )
                    try:
                        await _save_stream_items_without_count(
                            turn_session_items,
                            turn_result.model_response.response_id,
                            store_setting,
                        )
                    except BaseException as session_persistence_error:
                        _mark_error_to_drain_stream_events(session_persistence_error)
                        raise
                    current_span.finish(reset_current=True)
                    current_span = None
                    should_run_agent_start_hooks = True

                    if await _wait_for_streamed_turn_events_and_stop_if_cancelled(streamed_result):
                        break
                elif isinstance(turn_result.next_step, NextStepFinalOutput):
                    followup = await _finalize_streamed_final_output(
                        streamed_result=streamed_result,
                        agent=current_agent,
                        run_config=run_config,
                        output=turn_result.next_step.output,
                        accepts_followup=turn_result.next_step.accepts_followup,
                        context_wrapper=context_wrapper,
                        save_items=_save_stream_items_with_count,
                        items=turn_session_items,
                        model_response=turn_result.model_response,
                        processed_response=turn_result.processed_response,
                        owner_starts=blocked_output_owner_starts,
                        response_id=turn_result.model_response.response_id,
                        store_setting=store_setting,
                    )
                    if streamed_result._stored_exception is not None:
                        break
                    if followup:
                        continue
                    if session is None:
                        # A detached completion has no Session to settle against and
                        # the run ends here, so the batch is discarded rather than
                        # left to invalidate the completed run's checkpoint. Only here,
                        # though: the finalization above runs the hooks, the guardrails
                        # and the final save, any of which can raise, and a run that
                        # raises may still be retried or reattached with the executed
                        # tool's call and output reachable only through this batch.
                        take_held_session_write(run_state)
                    if run_state is not None:
                        run_state._current_step = None
                    break
                elif (
                    pause_step := resolve_turn_pause(
                        turn_result,
                        run_state,
                        current_bindings,
                        run_config,
                        streamed_result._model_input_items,
                        current_turn,
                        tool_use_tracker,
                    )
                ) is not None:
                    processed_response_for_state = turn_result.processed_response
                    if processed_response_for_state is None and run_state is not None:
                        processed_response_for_state = run_state._last_processed_response
                    if run_state is not None:
                        run_state._model_responses = streamed_result.raw_responses
                        run_state._last_processed_response = processed_response_for_state
                        run_state._generated_items = streamed_result._model_input_items
                        run_state._mark_generated_items_merged_with_last_processed()
                        run_state._session_items = list(streamed_result.new_items)
                        run_state._current_step = pause_step
                        run_state._current_turn = current_turn
                        run_state._current_turn_persisted_item_count = (
                            streamed_result._current_turn_persisted_item_count
                        )
                    parked_items_deferred = _should_defer_interrupted_session_items(
                        current_agent,
                        run_config,
                    )
                    if session is None:
                        # A fresh park during a detached resume cannot write, but a
                        # standing held declaration carries the session identity: the
                        # new parked call folds into it so the reattach does not
                        # settle its output orphaned.
                        extend_held_session_write(
                            run_state,
                            run_items=turn_session_items,
                            response_id=turn_result.model_response.response_id,
                            store=store_setting,
                            run_items_are_the_session_view=True,
                            handoff_input_filtered=turn_result.handoff_input_filtered,
                            reasoning_item_id_policy=(streamed_result._reasoning_item_id_policy),
                        )
                    elif parked_items_deferred and await _should_persist_stream_items(
                        session=session,
                        server_conversation_tracker=server_conversation_tracker,
                        streamed_result=streamed_result,
                    ):
                        # The gate withholds this write until the output guardrails
                        # decide; declaring the batch on the checkpoint lets a resume
                        # settle it at a gate-legal exit instead of losing it.
                        defer_interrupted_session_write(
                            run_state,
                            session,
                            run_items=turn_session_items,
                            reasoning_item_id_policy=(streamed_result._reasoning_item_id_policy),
                            response_id=turn_result.model_response.response_id,
                            store=store_setting,
                        )
                    await _finalize_streamed_interruption(
                        streamed_result=streamed_result,
                        checkpoint_reason=turn_result.model_response.checkpoint_reason,
                        save_items=_save_stream_items_with_count,
                        items=([] if parked_items_deferred else turn_session_items),
                        response_id=turn_result.model_response.response_id,
                        store_setting=store_setting,
                        interruptions=approvals_from_step(pause_step),
                        processed_response=processed_response_for_state,
                    )
                    break
                elif isinstance(turn_result.next_step, NextStepRunAgain):
                    next_adapter = current_bindings.turn_model.adapter
                    if streamed_result._state is not None:
                        streamed_result._state._current_step = turn_result.next_step

                    await _save_stream_items_with_count(
                        turn_session_items,
                        turn_result.model_response.response_id,
                        store_setting,
                    )

                    if await _wait_for_streamed_turn_events_and_stop_if_cancelled(streamed_result):
                        break
            except Exception as e:
                attach_generic_agent_error(
                    current_span,
                    e,
                    trace_include_sensitive_data=run_config.trace_include_sensitive_data,
                )
                raise
    except AgentsException as exc:
        streamed_result.is_complete = True
        streamed_result._event_queue.put_nowait(QueueCompleteSentinel())
        if _is_error_data_redacted(exc):
            _detach_data_redacted_error_traceback(exc)
        else:
            attach_generic_agent_error(
                current_span,
                exc,
                trace_include_sensitive_data=run_config.trace_include_sensitive_data,
            )
            _clear_data_redacted_error_traceback(exc)
            exc.run_data = RunErrorDetails(
                input=streamed_result.input,
                new_items=streamed_result.new_items,
                raw_responses=streamed_result.raw_responses,
                last_agent=current_agent,
                context_wrapper=context_wrapper,
                input_guardrail_results=streamed_result.input_guardrail_results,
                output_guardrail_results=streamed_result.output_guardrail_results,
                tool_input_guardrail_results=streamed_result.tool_input_guardrail_results,
                tool_output_guardrail_results=streamed_result.tool_output_guardrail_results,
            )
        raise
    except Exception as e:
        if _is_error_data_redacted(e):
            _detach_data_redacted_error_traceback(e)
        else:
            attach_generic_agent_error(
                current_span,
                e,
                trace_include_sensitive_data=run_config.trace_include_sensitive_data,
            )
        streamed_result.is_complete = True
        streamed_result._event_queue.put_nowait(QueueCompleteSentinel())
        raise
    except BaseException as error:
        if _is_error_data_redacted(error):
            _detach_data_redacted_error_traceback(error)
        if _is_tool_local_cancellation(error) and streamed_result._tool_error_selected:
            # Task.exception() cannot report cancellation. Keep the selected
            # tool failure observable instead of ending the stream successfully.
            streamed_result._stored_exception = error
            streamed_result._stored_failure_stage = None
        raise
    else:
        streamed_result.is_complete = True
    finally:
        await cleanup_models_after_run(tool_use_tracker)
        _sync_conversation_tracking_from_tracker()
        if streamed_result._input_guardrails_task:
            try:
                triggered = await input_guardrail_tripwire_triggered_for_stream(
                    streamed_result, ignore_cancelled=True
                )
                tripwire = streamed_result._triggered_input_guardrail_result
                if triggered and tripwire is not None:
                    raise InputGuardrailTripwireTriggered(tripwire)
            except Exception as e:
                log_model_and_tool_action_debug(
                    logger,
                    "Error finalizing streamed result",
                    e,
                    diagnostic_extra=partial(_agent_diagnostic_extra, current_agent),
                )
        try:
            await dispose_resolved_computers(run_context=context_wrapper)
        except Exception as error:
            log_tool_action_warning(logger, "Failed to dispose computers after streamed run", error)
        if current_span is not None:
            current_span.finish(reset_current=True)
        if current_task_span is not None:
            attach_usage_to_span(
                current_task_span,
                task_usage_delta(context_wrapper.usage),
            )
            current_task_span.finish(reset_current=True)
        if streamed_result.trace is not None:
            streamed_result.trace.finish(reset_current=True)

        if not streamed_result.is_complete:
            streamed_result.is_complete = True
            streamed_result._event_queue.put_nowait(QueueCompleteSentinel())


@asynccontextmanager
async def _record_stream_usage_on_error(
    run_usage: Usage, failed_attempts: list[int], reported_usage: dict[int, Usage]
) -> AsyncIterator[None]:
    """Count reported attempts when a stream raises instead of returning a response."""
    try:
        yield
    except BaseException as error:
        retries = failed_attempts[0]
        terminal = reported_usage.get(retries + 1)
        if terminal is not None and isinstance(error, ModelBehaviorError):
            run_usage.add(apply_retry_attempt_usage(terminal, retries, reported_usage))
        else:
            for usage in reported_usage.values():
                run_usage.add(usage)
        raise


def _has_hosted_mcp(tools: list[Tool], items: list[TResponseInputItem]) -> bool:
    # A forwarded approval can trigger remote work even without a tool definition on this turn.
    return any(isinstance(tool, HostedMCPTool) for tool in tools) or any(
        isinstance(item, Mapping) and item.get("type") == "mcp_approval_response" for item in items
    )


def _steering_signal(
    signal: asyncio.Future[None] | None,
    model: Model,
    tools: list[Tool],
    items: list[TResponseInputItem],
    tracker: OpenAIServerConversationTracker | None,
    settings: ModelSettings,
    prompt: ResponsePromptParam | None,
) -> asyncio.Future[None] | None:
    """Only abandon a request if the previous history can safely be reused."""
    if (
        signal is None
        or model._live_input_mode() != "steer"
        or (tracker is not None and (tracker.conversation_id or settings.store is False))
        or prompt is not None
        or _has_hosted_mcp(tools, items)
        or any(isinstance(tool, ProgrammaticToolCallingTool) for tool in tools)
        or not bundled_plugin.can_interrupt_request(settings, tools)
    ):
        return None
    return signal


def _prepare_request_input(
    items: list[TResponseInputItem],
    settings: ModelSettings,
    tracker: OpenAIServerConversationTracker | None,
    *,
    check_handoffs: bool,
    guarded_handoff: bool,
) -> list[TResponseInputItem]:
    """Deduplicate the request and check whether the destination can inspect its history."""
    prepared = (
        deduplicate_input_items_preferring_latest(items) if isinstance(items, list) else items
    )
    if not check_handoffs or (tracker is None and not guarded_handoff):
        return prepared

    if tracker is None:
        # A local filter can return one-shot content. Materialize it once for both consumers.
        prepared = ItemHelpers.input_to_new_input_list(prepared)

    # Request overrides can supply a different conversation or replace the checked input.
    extra_args = settings.extra_args or {}
    overrides = (extra_args, settings.extra_body, extra_args.get("extra_body"))
    history_keys = {"conversation", "previous_response_id", "input", "messages"}
    opaque = any(
        isinstance(body, Mapping) and not history_keys.isdisjoint(body) for body in overrides
    )
    # An item reference can omit its type. Its ID names content held on the server.
    opaque = opaque or any(
        isinstance(item, Mapping)
        and (
            item.get("type") == "item_reference"
            or (item.get("type") is None and "id" in item and "role" not in item)
        )
        for item in prepared
    )
    if tracker is not None:
        # A later response can inherit an override or reference from any earlier source request.
        # Conflicting versions discarded here also cannot be reconstructed from the local run.
        if opaque or (len(prepared) != len(items) and any(item not in prepared for item in items)):
            tracker.handoff_input_digest = None
        opaque = tracker.handoff_input_digest is None
    if guarded_handoff and opaque:
        raise UserError(
            "Cannot check the full input history for this handoff. Use local history or start "
            "a fresh auto_previous_response_id run without server references or input overrides."
        )
    return prepared


def handoff_input_check(
    *,
    run_state: RunState[Any] | None,
    agent: Agent[TContext],
    context_wrapper: RunContextWrapper[TContext],
    results: list[InputGuardrailResult],
    server_manages_conversation: bool,
    original_input: str | list[TResponseInputItem],
    run_items: list[RunItem],
    reasoning_item_id_policy: ReasoningItemIdPolicy | None,
) -> Callable[[list[TResponseInputItem]], Awaitable[None]] | None:
    if run_state is None or not run_state._handoff_guardrails_pending:
        return None

    async def check(filtered_input: list[TResponseInputItem]) -> None:
        # Server requests carry only a delta. The full local run is available because
        # server-managed handoff checks reject model input filters and handoff filters.
        guard_input = (
            _prepare_turn_input_items(original_input, run_items, reasoning_item_id_policy)
            if server_manages_conversation
            else filtered_input
        )
        try:
            await run_input_guardrails(
                agent, agent.input_guardrails, copy.deepcopy(guard_input), context_wrapper, results
            )
        finally:
            run_state._input_guardrail_results = list(results)

    return check


async def _start_turn(
    public_agent: Agent[TContext],
    original_input: str | list[TResponseInputItem],
    context_wrapper: RunContextWrapper[TContext],
    hooks: RunHooks[TContext],
    should_run_agent_start_hooks: bool,
) -> None:
    try:
        turn_input = ItemHelpers.input_to_new_input_list(original_input)
    except Exception:
        turn_input = []
    context_wrapper.turn_input = list(turn_input)

    if should_run_agent_start_hooks:
        agent_hook_context = AgentHookContext(
            context=context_wrapper.context,
            usage=context_wrapper.usage,
            turn_input=turn_input,
            tool_input=context_wrapper.tool_input,
        )
        context_wrapper._share_tool_state_with(agent_hook_context)
        await gather_with_cancel(
            hooks.on_agent_start(agent_hook_context, public_agent),
            (
                public_agent.hooks.on_start(agent_hook_context, public_agent)
                if public_agent.hooks is not None
                else _coro.noop_coroutine()
            ),
        )


async def start_resumed_tools(
    agent: Agent[TContext],
    run_state: RunState[TContext],
    session: Session | None,
    context_wrapper: RunContextWrapper[TContext],
    hooks: RunHooks[TContext],
    should_run_agent_start_hooks: bool,
) -> bool:
    """Let start hooks change the mode before checking an approval's session."""
    processed = run_state._last_processed_response
    if (
        not should_run_agent_start_hooks
        or bundled_plugin.supports_session(session, run_state._conversation_id)
        or (agent.hooks is None and type(hooks) is RunHooksBase)
        or processed is None
        or not (processed.has_tools_or_approvals_to_run() or processed.has_interruptions())
    ):
        return should_run_agent_start_hooks
    await wait_for_parent_input_guardrails()
    with guard_agent_tool_configuration(agent):
        await _start_turn(agent, run_state._original_input, context_wrapper, hooks, True)
    return False


def resolve_turn_pause(
    turn_result: SingleStepResult,
    run_state: RunState[Any] | None,
    bindings: AgentBindings[Any],
    run_config: RunConfig,
    history: list[RunItem],
    current_turn: int,
    tracker: AgentToolUseTracker,
) -> NextStepInterruption | NextStepRunAgain | None:
    """Pause for approval or for a checkpoint the current settings cannot continue."""
    if isinstance(turn_result.next_step, NextStepInterruption):
        return turn_result.next_step
    reason = turn_result.model_response.checkpoint_reason
    if not isinstance(turn_result.next_step, NextStepRunAgain) or not reason:
        return None
    # Keep the provider's reason for manual resume, even with an empty response.
    # Application pauses need no new fields in an otherwise ordinary snapshot.
    if reason in bundled_plugin.continuation_checkpoints:
        turn_result.next_step.checkpoint_reason = reason
    if bindings.turn_model.continuation_omitted:
        # A filter removed this request's proposal. Do not retry it indefinitely.
        return turn_result.next_step
    if run_state is not None:
        # A manual checkpoint must not start an automatic run. With implicit
        # settings, ask the plugin used for this request (or selected on
        # recovery) for a proposal before looking up the next adapter.
        implicit = plugin_needs_adapter_defaults(bindings.public_agent, run_config)
        plugin = (
            bindings.turn_model.plugin
            if implicit and bindings.turn_model.adapter is None
            else run_plugin_for(bindings.base_settings, run_config.model_settings)
        )
        item = run_state._continuation_input(
            turn_result.original_input, history, current_turn, plugin, reason
        )
        if item is not None:
            if implicit:
                prepare_adapter_defaults(bindings, run_config, tracker)
                if run_plugin_for(bindings.base_settings, run_config.model_settings) is None:
                    return turn_result.next_step
            # The next request computes its own proposal after cancellation and start hooks.
            return None
    return turn_result.next_step


async def resolve_resumed_turn_pause(
    turn_result: SingleStepResult,
    run_state: RunState[TContext],
    bindings: AgentBindings[TContext],
    run_config: RunConfig,
    history: list[RunItem],
    current_turn: int,
    context_wrapper: RunContextWrapper[TContext],
    hooks: RunHooks[TContext],
    tracker: AgentToolUseTracker,
    should_run_agent_start_hooks: bool,
) -> tuple[NextStepInterruption | NextStepRunAgain | None, bool]:
    """Let start hooks change a proposed continuation before staging its input."""
    reason = turn_result.model_response.checkpoint_reason
    # Recovery has no live model. Ask whether this checkpoint can continue
    # before selecting an adapter or starting a new turn.
    if (
        reason
        and run_state._continuation_input(
            turn_result.original_input, history, current_turn, bundled_plugin, reason
        )
        is not None
    ):
        if plugin_needs_adapter_defaults(bindings.public_agent, run_config):
            prepare_adapter_defaults(bindings, run_config, tracker)
        if (
            should_run_agent_start_hooks
            and run_plugin_for(bindings.base_settings, run_config.model_settings) is not None
        ):
            await wait_for_parent_input_guardrails()
            with guard_agent_tool_configuration(bindings.public_agent):
                await _start_turn(
                    bindings.public_agent, turn_result.original_input, context_wrapper, hooks, True
                )
            should_run_agent_start_hooks = False
            # Invalidate a replaced model even when the hook chose an explicit
            # mode or adapter and no further provider lookup is necessary.
            prepare_adapter_defaults(
                bindings,
                run_config,
                tracker,
                allow_lookup=plugin_needs_adapter_defaults(bindings.public_agent, run_config),
            )
    pause = resolve_turn_pause(
        turn_result, run_state, bindings, run_config, history, current_turn, tracker
    )
    return pause, should_run_agent_start_hooks


async def prepare_turn_input(
    bindings: AgentBindings[TContext],
    run_config: RunConfig,
    tracker: AgentToolUseTracker,
    run_state: RunState[TContext],
    original_input: str | list[TResponseInputItem],
    history: list[RunItem],
    current_turn: int,
    context_wrapper: RunContextWrapper[TContext],
    hooks: RunHooks[TContext],
    should_run_agent_start_hooks: bool,
    guardrail_sink: list[InputGuardrailResult] | RunResultStreaming,
    *,
    initial_request: bool,
    session: Session | None,
    current_span: Span[AgentSpanData] | None = None,
) -> bool:
    """Guard caller input and propose a continuation for this request only."""
    agent = bindings.public_agent

    def cancelled() -> bool:
        return not isinstance(guardrail_sink, list) and guardrail_sink._cancel_mode != "none"

    async def check_pending(items: list[TResponseInputItem]) -> None:
        if not items:
            return
        if run_state._current_step is None:
            run_state._current_step = NextStepRunAgain()
        guardrails = agent.input_guardrails + (run_config.input_guardrails or [])
        try:
            if isinstance(guardrail_sink, list):
                await run_input_guardrails(
                    agent, guardrails, items, context_wrapper, guardrail_sink
                )
            else:
                previous_count = len(guardrail_sink.input_guardrail_results)
                await run_input_guardrails_with_queue(
                    agent, guardrails, items, context_wrapper, guardrail_sink, current_span
                )
                for guardrail_result in guardrail_sink.input_guardrail_results[previous_count:]:
                    if guardrail_result.output.tripwire_triggered:
                        raise guardrail_sink._input_guardrail_tripwire(guardrail_result)
        finally:
            run_state._input_guardrail_results = list(
                guardrail_sink
                if isinstance(guardrail_sink, list)
                else guardrail_sink.input_guardrail_results
            )

    checked: list[TResponseInputItem] = []
    item = None
    step = run_state._current_step
    reason = step.checkpoint_reason if isinstance(step, NextStepRunAgain) else None
    has_turn = run_state._max_turns is None or current_turn < run_state._max_turns
    queue = _current_input_queue.get()
    # A steer during an input check also supersedes the request being prepared.
    if queue is not None:
        bindings.turn_model.steer = queue._steering
    # Keep the initial user request intact. Snapshot only the follow-ups that
    # arrived before this request, leaving later messages for the next one.
    messages = queue.pending_input if queue is not None and not initial_request and has_turn else []
    if messages and any(model._live_input_mode() == "defer" for model in tracker.models):
        # Only an open response can constrain the next input. Resolve a named
        # adapter once if necessary, since the application can switch models.
        selected = prepare_adapter_defaults(bindings, run_config, tracker, require_adapter=True)
        if selected is not None and selected._live_input_mode() == "defer":
            messages = []

    def pending_messages() -> list[TResponseInputItem]:
        pending = run_state.pending_input
        for text in messages:
            pending.extend(ItemHelpers.input_to_new_input_list(text))
        return pending

    if has_turn:
        if (should_run_agent_start_hooks or needs_adapter_defaults(agent, run_config)) and (
            reason or has_provider_history(original_input, history)
        ):
            # A start hook can switch models or disable the plugin. Check caller input
            # before running that hook, and check the plugin's addition before admission.
            checked = pending_messages()
            await check_pending(checked)
            if cancelled():
                return should_run_agent_start_hooks
            if should_run_agent_start_hooks:
                await wait_for_parent_input_guardrails()
                with guard_agent_tool_configuration(agent):
                    await _start_turn(agent, original_input, context_wrapper, hooks, True)
                should_run_agent_start_hooks = False
            prepare_adapter_defaults(bindings, run_config, tracker)
        plugin = run_plugin_for(bindings.base_settings, run_config.model_settings)
        item = run_state._continuation_input(original_input, history, current_turn, plugin, reason)
    pending = pending_messages()
    if item is not None:
        pending.append(copy.deepcopy(item))
    await check_pending(pending[len(checked) :] if pending[: len(checked)] == checked else pending)
    # The previous turn is complete. Cancellation during a check must not
    # transfer the queue snapshot or authorize the next request.
    if cancelled():
        return should_run_agent_start_hooks
    # A passive checkpoint may still own withheld output. Only a permitted
    # continuation can publish it, ahead of any newly admitted caller input.
    if has_turn and (held := run_state._pending_session_write) and held.get("held"):
        await resume_pending_session_write(run_state, session, wrapper=context_wrapper)
        if cancelled():
            return should_run_agent_start_hooks
    if queue is not None and messages:
        for text in messages:
            run_state.add_input(text)
        queue._consume(len(messages))
    if item is not None:
        bindings.turn_model.continuation = InputItem(agent=agent, raw_item=item)
    return should_run_agent_start_hooks


def _model_for_request(
    bindings: AgentBindings[TContext],
    run_config: RunConfig,
    tool_use_tracker: AgentToolUseTracker,
    prompt_config: ResponsePromptParam | None,
    has_tools: bool,
    session: Session | None,
    tracker: OpenAIServerConversationTracker | None,
) -> tuple[Model, ModelSettings]:
    """Apply the current overrides after hooks and preserve the actual request's plugin."""
    public_agent = bindings.public_agent
    if bindings.turn_model.adapter is not None:
        prepare_adapter_defaults(bindings, run_config, tool_use_tracker)
    adapter = bindings.turn_model.adapter
    if adapter is None:
        model = get_model(public_agent, run_config)
        tool_use_tracker.record_model(model)
    else:
        model = adapter.model
        bindings.turn_model.adapter = None
    model_settings = get_model_settings(
        public_agent,
        run_config,
        model,
        prepared_overrides=bindings.model_settings_overrides,
        model_defaults=adapter.defaults if adapter is not None else None,
        prompt=prompt_config,
        has_tools=has_tools,
    )
    bundled_plugin.validate_session(
        session, model_settings, False, tracker.conversation_id if tracker is not None else None
    )
    bindings.turn_model.plugin = run_plugin_for(model_settings, None)
    return model, maybe_reset_tool_choice(public_agent, tool_use_tracker, model_settings)


async def run_single_turn_streamed(
    streamed_result: RunResultStreaming,
    bindings: AgentBindings[TContext],
    hooks: RunHooks[TContext],
    context_wrapper: RunContextWrapper[TContext],
    run_config: RunConfig,
    should_run_agent_start_hooks: bool,
    tool_use_tracker: AgentToolUseTracker,
    server_conversation_tracker: OpenAIServerConversationTracker | None = None,
    session: Session | None = None,
    pending_server_items: list[RunItem] | None = None,
    reasoning_item_id_policy: ReasoningItemIdPolicy | None = None,
    prompt_cache_key_resolver: PromptCacheKeyResolver | None = None,
    error_handlers: RunErrorHandlers[TContext] | None = None,
    agent_span: Span[AgentSpanData] | None = None,
    on_response_accepted: Callable[[ModelResponse, ProcessedResponse | None], Awaitable[bool]]
    | None = None,
    on_response_hooks_started: Callable[[], None] | None = None,
    run_state: RunState[Any] | None = None,
    on_tool_execution_error: Callable[[SingleStepResult], None] | None = None,
) -> SingleStepResult:
    """Run a single streamed turn and emit events as results arrive."""
    await wait_for_parent_input_guardrails()
    public_agent = bindings.public_agent
    execution_agent = bindings.execution_agent

    async def raise_if_input_guardrail_tripwire_known() -> None:
        tripwire_result = streamed_result._triggered_input_guardrail_result
        if tripwire_result is not None:
            raise streamed_result._input_guardrail_tripwire(tripwire_result)

        task = streamed_result._input_guardrails_task
        if task is None or not task.done():
            return

        guardrail_exception = task.exception()
        if guardrail_exception is not None:
            raise guardrail_exception

        tripwire_result = streamed_result._triggered_input_guardrail_result
        if tripwire_result is not None:
            raise streamed_result._input_guardrail_tripwire(tripwire_result)

    with guard_agent_tool_configuration(public_agent):
        await _start_turn(
            public_agent,
            streamed_result.input,
            context_wrapper,
            hooks,
            should_run_agent_start_hooks,
        )
        all_tools = await get_all_tools(execution_agent, context_wrapper)
    all_tools = await initialize_computer_tools(tools=all_tools, context_wrapper=context_wrapper)

    output_schema = get_output_schema(execution_agent)

    streamed_result.current_agent = public_agent
    streamed_result._current_agent_output_schema = get_output_schema(public_agent)

    system_prompt, prompt_config = await gather_with_cancel(
        execution_agent.get_system_prompt(context_wrapper),
        execution_agent.get_prompt(context_wrapper),
    )

    handoffs = await get_handoffs(execution_agent, context_wrapper)
    prepare_adapter_defaults(bindings, run_config, tool_use_tracker)
    all_tools, handoffs = resolve_turn_tools(bindings, run_config, all_tools, handoffs)
    if agent_span is not None:
        agent_span.span_data.handoffs = [handoff.agent_name for handoff in handoffs]
        agent_span.span_data.tools = [
            tool_name
            for tool in all_tools
            if (tool_name := get_tool_trace_name_for_tool(tool)) is not None
        ]

    model, model_settings = _model_for_request(
        bindings,
        run_config,
        tool_use_tracker,
        prompt_config,
        bool(all_tools or handoffs),
        session,
        server_conversation_tracker,
    )

    final_response: ModelResponse | None = None
    streamed_response_output: list[ResponseOutputItem] = []
    emitted_model_item_occurrence_keys: set[str] = set()

    if server_conversation_tracker is not None:
        items_for_input = (
            pending_server_items if pending_server_items else streamed_result._model_input_items
        )
        input = server_conversation_tracker.prepare_input(
            streamed_result.input,
            items_for_input,
            track_handoff_input=run_config.run_handoff_input_guardrails,
        )
        logger.debug(
            "prepare_input returned %s items; remaining_initial_input=%s",
            len(input),
            len(server_conversation_tracker.remaining_initial_input)
            if server_conversation_tracker.remaining_initial_input
            else 0,
        )
    else:
        input = _prepare_local_request(
            bindings,
            run_config,
            streamed_result.input,
            streamed_result._model_input_items,
            reasoning_item_id_policy,
            model_settings=model_settings,
        )

    filtered = await maybe_filter_model_input(
        agent=public_agent,
        run_config=run_config,
        context_wrapper=context_wrapper,
        input_items=input,
        system_instructions=system_prompt,
    )
    check_input = handoff_input_check(
        run_state=run_state,
        agent=public_agent,
        context_wrapper=context_wrapper,
        results=streamed_result.input_guardrail_results,
        server_manages_conversation=server_conversation_tracker is not None,
        original_input=streamed_result.input,
        run_items=streamed_result.new_items,
        reasoning_item_id_policy=reasoning_item_id_policy,
    )
    filtered.input = _prepare_request_input(
        filtered.input,
        model_settings,
        server_conversation_tracker,
        check_handoffs=run_config.run_handoff_input_guardrails,
        guarded_handoff=check_input is not None,
    )
    steer = _steering_signal(
        bindings.turn_model.steer,
        model,
        all_tools,
        filtered.input,
        server_conversation_tracker,
        model_settings,
        prompt_config,
    )
    if server_conversation_tracker is not None:
        server_conversation_tracker.validate_pending_input_filter(filtered.input)
        logger.debug(
            "filtered.input has %s items; ids=%s",
            len(filtered.input),
            [id(i) for i in filtered.input],
        )
        # A steer can abandon this branch. Defer tracking until a response arrives.
        if steer is None:
            server_conversation_tracker.mark_input_as_sent(filtered.input)

    await gather_with_cancel(
        hooks.on_llm_start(context_wrapper, public_agent, filtered.instructions, filtered.input),
        (
            public_agent.hooks.on_llm_start(
                context_wrapper,
                public_agent,
                filtered.instructions,
                filtered.input,
            )
            if public_agent.hooks is not None
            else _coro.noop_coroutine()
        ),
    )

    await _persist_stream_input_if_needed(
        streamed_result=streamed_result,
        session=session,
        server_conversation_tracker=server_conversation_tracker,
        context_wrapper=context_wrapper,
    )

    if check_input is not None:
        try:
            await check_input(filtered.input)
        except Exception as error:
            streamed_result._record_run_loop_failure(error, "input_guardrail")
            raise
        except asyncio.CancelledError as error:
            # A cancelled task has no exception for stream_events() to retrieve.
            if streamed_result._cancel_mode != "immediate":
                streamed_result._stored_exception = error
                streamed_result._stored_failure_stage = None
            raise

    previous_response_id = (
        server_conversation_tracker.previous_response_id
        if server_conversation_tracker is not None
        and server_conversation_tracker.previous_response_id is not None
        else None
    )
    conversation_id = (
        server_conversation_tracker.conversation_id
        if server_conversation_tracker is not None
        else None
    )
    if conversation_id:
        logger.debug("Using conversation_id=%s", conversation_id)
    else:
        logger.debug("No conversation_id available for request")

    prompt_cache_key = (
        prompt_cache_key_resolver.resolve(
            model_settings,
            model=model,
            conversation_id=conversation_id,
            session=session,
            group_id=run_config.group_id,
        )
        if prompt_cache_key_resolver is not None
        else None
    )
    model_settings = model_settings_with_prompt_cache_key(model_settings, prompt_cache_key)

    async def rewind_model_request() -> None:
        if server_conversation_tracker is not None and steer is None:
            server_conversation_tracker.rewind_input(filtered.input)

    stream_failed_retry_attempts: list[int] = [0]
    reported_usage: dict[int, Usage] = {}

    compaction_input_digests = prepare_compaction_model_input(
        session, context_wrapper, filtered.input
    )

    def get_model_stream() -> AsyncIterator[TResponseStreamEvent]:
        tripwire = streamed_result._triggered_input_guardrail_result
        if tripwire is not None:
            raise _StreamAttemptSkipped(streamed_result._input_guardrail_tripwire(tripwire))
        bindings.turn_model.dispatched = True
        return model.stream_response(
            filtered.instructions,
            filtered.input,
            model_settings,
            all_tools,
            output_schema,
            handoffs,
            get_model_tracing_impl(
                run_config.tracing_disabled, run_config.trace_include_sensitive_data
            ),
            previous_response_id=previous_response_id,
            conversation_id=conversation_id,
            prompt=prompt_config,
        )

    retry_stream = stream_response_with_retry(
        get_stream=get_model_stream,
        steer=steer,
        rewind=rewind_model_request,
        retry_settings=model_settings.retry,
        get_retry_advice=model.get_retry_advice,
        previous_response_id=previous_response_id,
        conversation_id=conversation_id,
        timeout=model_settings.timeout,
        failed_retry_attempts_out=stream_failed_retry_attempts,
        reported_usage=reported_usage,
        on_failure=lambda error: streamed_result._record_run_loop_failure(error, "model"),
        has_hosted_mcp=_has_hosted_mcp(all_tools, filtered.input),
        replay_unsafe_request=any(
            isinstance(tool, ProgrammaticToolCallingTool) for tool in all_tools
        ),
    )

    stream_event_count = 0
    last_stream_event_type: str | None = None
    stream_response_id: str | None = None
    stream_request_id: str | None = None

    # Raising out of this loop leaves the model stream suspended at its yield, so close it
    # explicitly instead of waiting for garbage collection to finalize the generator chain.
    async with (
        aclosing(model_run_context_stream(retry_stream, tool_use_tracker)) as model_events,
        _record_stream_usage_on_error(
            context_wrapper.usage, stream_failed_retry_attempts, reported_usage
        ),
    ):
        async for event in model_events:
            stream_event_count += 1
            last_stream_event_type = getattr(event, "type", None)
            event_response = getattr(event, "response", None)
            if isinstance(event_response, Response):
                stream_response_id = event_response.id
                stream_request_id = getattr(event_response, "_request_id", None)
            streamed_result._event_queue.put_nowait(RawResponsesStreamEvent(data=event))

            terminal_response: Response | None = None
            control = getattr(event, "_agents_control", None)
            if not isinstance(control, _StreamResponseControl):
                control = None
            is_completed_event = isinstance(event, ResponseCompletedEvent)
            if isinstance(event, ResponseCompletedEvent) or (
                isinstance(event, ResponseIncompleteEvent)
                and control is not None
                and control.checkpoint_reason
            ):
                terminal_response = event.response
            elif getattr(event, "type", None) in {"response.incomplete", "response.failed"}:
                event_type = cast(str, event.type)
                maybe_response = getattr(event, "response", None)
                terminal_error = response_terminal_failure_error(
                    event_type,
                    maybe_response if isinstance(maybe_response, Response) else None,
                )
                terminal_usage = terminal_error._terminal_usage
                if terminal_usage is not None or stream_failed_retry_attempts[0]:
                    # Record usage before raising so a usage error cannot chain the provider error.
                    usage = apply_retry_attempt_usage(
                        _dc.replace(terminal_usage) if terminal_usage is not None else Usage(),
                        stream_failed_retry_attempts[0],
                        reported_usage,
                    )
                    reported_usage.clear()
                    context_wrapper.usage.add(usage)
                streamed_result._record_run_loop_failure(terminal_error, "model")
                raise terminal_error
            elif getattr(event, "type", None) in {"error", "response.error"}:
                terminal_error = response_error_event_failure_error(cast(str, event.type), event)
                streamed_result._record_run_loop_failure(terminal_error, "model")
                raise terminal_error

            if terminal_response is not None:
                if is_completed_event and not terminal_response.output and streamed_response_output:
                    # Some streaming backends emit output items during item.done events while
                    # leaving the terminal response output empty. Preserve those items so the
                    # runner can resolve the completed step correctly.
                    terminal_response.output = list(streamed_response_output)
                # Always fold retry attempts into usage, even when the terminal response omits
                # provider usage (common for some Chat Completions / LiteLLM streams). Skipping
                # apply_retry_attempt_usage here would drop failed-attempt accounting and diverge
                # from the non-streaming get_response_with_retry path.
                usage = apply_retry_attempt_usage(
                    (
                        _response_usage_to_usage(terminal_response.usage)
                        if terminal_response.usage
                        # Defaults to zero requests, so adapters that fold several provider
                        # responses into one and report counts separately are not double-counted.
                        else Usage(requests=_requests_for_response_without_usage(terminal_response))
                    ),
                    stream_failed_retry_attempts[0],
                    reported_usage,
                )
                final_response = ModelResponse(
                    output=terminal_response.output,
                    checkpoint_reason=control.checkpoint_reason if control else None,
                    end_turn=control.end_turn if control else None,
                    usage=usage,
                    response_id=normalize_response_id(terminal_response.id),
                    request_id=getattr(terminal_response, "_request_id", None),
                    raw_usage=(
                        _extract_raw_usage_snapshot(terminal_response)
                        if model_settings.preserve_raw_usage is True
                        else None
                    ),
                )

            if isinstance(event, ResponseOutputItemDoneEvent):
                streamed_response_output.append(event.item)

        if final_response is None:
            terminal_error = ModelBehaviorError(
                "Model did not produce a final response! The stream ended before a "
                "response.completed event was received. "
                f"event_count={stream_event_count}, last_event_type={last_stream_event_type!r}, "
                f"response_id={stream_response_id!r}, request_id={stream_request_id!r}. "
                "Share these IDs when reporting this issue; None means no value was observed."
            )
            streamed_result._record_run_loop_failure(terminal_error, "model")
            raise terminal_error

    record_compaction_model_response(
        session, context_wrapper, compaction_input_digests, final_response, reasoning_item_id_policy
    )
    context_wrapper.usage.add(final_response.usage)

    if server_conversation_tracker is not None:
        # Streaming uses the same rewind helper, so a successful retry must restore delivered
        # input tracking before the next turn computes server-managed deltas.
        server_conversation_tracker.mark_input_as_sent(filtered.input)
        server_conversation_tracker.mark_input_as_accepted(filtered.input)
        server_conversation_tracker.track_server_items(final_response)
    else:
        _track_local_continuation(bindings, input, filtered.input)
    if run_state is not None:
        run_state._handoff_guardrails_pending = False

    response_accepted = False
    if on_response_accepted is not None:
        response_accepted = await on_response_accepted(final_response, None)

    async def after_invocation_validation(
        processed_response: ProcessedResponse | None,
    ) -> bool:
        if response_accepted and on_response_accepted is not None:
            await on_response_accepted(final_response, processed_response)
        if response_accepted and on_response_hooks_started is not None:
            on_response_hooks_started()
        if processed_response is not None:
            model_items = processed_response.new_items
            emitted_model_item_occurrence_keys.update(
                _ensure_stream_event_item_occurrence_key(item) for item in model_items
            )
            stream_step_items_to_queue(model_items, streamed_result._event_queue)
        await gather_with_cancel(
            (
                public_agent.hooks.on_llm_end(context_wrapper, public_agent, final_response)
                if public_agent.hooks is not None
                else _coro.noop_coroutine()
            ),
            hooks.on_llm_end(context_wrapper, public_agent, final_response),
        )
        return response_accepted

    async def check_input_guardrails_before_side_effects() -> None:
        await raise_if_input_guardrail_tripwire_known()

    def on_tool_error_selected() -> None:
        # The category has selected its failure, before draining native finalization.
        streamed_result._tool_error_selected = True

    single_step_result = await get_single_step_result_from_response(
        bindings=bindings,
        original_input=streamed_result.input,
        pre_step_items=streamed_result._model_input_items,
        new_response=final_response,
        output_schema=output_schema,
        all_tools=all_tools,
        handoffs=handoffs,
        hooks=hooks,
        context_wrapper=context_wrapper,
        run_config=run_config,
        error_handlers=error_handlers,
        tool_use_tracker=tool_use_tracker,
        server_manages_conversation=server_conversation_tracker is not None,
        after_invocation_validation=after_invocation_validation,
        before_side_effects=check_input_guardrails_before_side_effects,
        run_state=run_state,
        on_tool_execution_error=on_tool_execution_error,
        on_tool_error_selected=on_tool_error_selected,
    )

    items_to_filter = session_items_for_turn(single_step_result)

    items_to_filter = [
        item
        for item in items_to_filter
        if _stream_event_item_occurrence_key(item) not in emitted_model_item_occurrence_keys
    ]

    filtered_result = _dc.replace(single_step_result, new_step_items=items_to_filter)
    stream_step_result_to_queue(filtered_result, streamed_result._event_queue)
    return single_step_result


async def run_single_turn(
    *,
    bindings: AgentBindings[TContext],
    original_input: str | list[TResponseInputItem],
    generated_items: list[RunItem],
    hooks: RunHooks[TContext],
    context_wrapper: RunContextWrapper[TContext],
    run_config: RunConfig,
    should_run_agent_start_hooks: bool,
    tool_use_tracker: AgentToolUseTracker,
    server_conversation_tracker: OpenAIServerConversationTracker | None = None,
    pending_server_items: list[RunItem] | None = None,
    session: Session | None = None,
    session_items_to_rewind: list[TResponseInputItem] | None = None,
    reasoning_item_id_policy: ReasoningItemIdPolicy | None = None,
    prompt_cache_key_resolver: PromptCacheKeyResolver | None = None,
    error_handlers: RunErrorHandlers[TContext] | None = None,
    agent_span: Span[AgentSpanData] | None = None,
    on_response_accepted: Callable[[ModelResponse, ProcessedResponse | None], Awaitable[bool]]
    | None = None,
    on_response_hooks_started: Callable[[], None] | None = None,
    run_state: RunState[Any] | None = None,
    on_tool_execution_error: Callable[[SingleStepResult], None] | None = None,
    on_tool_error_selected: Callable[[], None] | None = None,
    check_input: Callable[[list[TResponseInputItem]], Awaitable[None]] | None = None,
) -> SingleStepResult | None:
    """Run a single non-streaming turn of the agent loop."""
    await wait_for_parent_input_guardrails()
    public_agent = bindings.public_agent
    execution_agent = bindings.execution_agent
    with guard_agent_tool_configuration(public_agent):
        await _start_turn(
            public_agent, original_input, context_wrapper, hooks, should_run_agent_start_hooks
        )
        all_tools = await get_all_tools(execution_agent, context_wrapper)
    all_tools = await initialize_computer_tools(tools=all_tools, context_wrapper=context_wrapper)

    system_prompt, prompt_config = await gather_with_cancel(
        execution_agent.get_system_prompt(context_wrapper),
        execution_agent.get_prompt(context_wrapper),
    )

    handoffs = await get_handoffs(execution_agent, context_wrapper)
    prepare_adapter_defaults(bindings, run_config, tool_use_tracker)
    all_tools, handoffs = resolve_turn_tools(bindings, run_config, all_tools, handoffs)
    if agent_span is not None:
        agent_span.span_data.handoffs = [handoff.agent_name for handoff in handoffs]
        agent_span.span_data.tools = [
            tool_name
            for tool in all_tools
            if (tool_name := get_tool_trace_name_for_tool(tool)) is not None
        ]

    output_schema = get_output_schema(execution_agent)
    if server_conversation_tracker is not None:
        # Send only the delta, but keep the whole history for later turns and resume.
        input = server_conversation_tracker.prepare_input(
            original_input,
            pending_server_items or generated_items,
            track_handoff_input=run_config.run_handoff_input_guardrails,
        )
    else:
        input = _prepare_local_request(
            bindings,
            run_config,
            original_input,
            generated_items,
            reasoning_item_id_policy,
        )

    try:
        new_response = await get_new_response(
            bindings,
            system_prompt,
            input,
            output_schema,
            all_tools,
            handoffs,
            hooks,
            context_wrapper,
            run_config,
            tool_use_tracker,
            server_conversation_tracker,
            prompt_config,
            session=session,
            session_items_to_rewind=session_items_to_rewind,
            prompt_cache_key_resolver=prompt_cache_key_resolver,
            defer_llm_end_hooks=True,
            check_input=check_input,
            reasoning_item_id_policy=reasoning_item_id_policy,
        )
    except _ModelSteered:
        # Allow the runner's parallel input guardrails to settle normally.
        return None

    if run_state is not None:
        run_state._handoff_guardrails_pending = False
    response_accepted = False
    if on_response_accepted is not None:
        response_accepted = await on_response_accepted(new_response, None)

    async def after_invocation_validation(
        _processed_response: ProcessedResponse | None,
    ) -> bool:
        if response_accepted and on_response_accepted is not None:
            await on_response_accepted(new_response, _processed_response)
        if response_accepted and on_response_hooks_started is not None:
            on_response_hooks_started()
        await gather_with_cancel(
            (
                public_agent.hooks.on_llm_end(context_wrapper, public_agent, new_response)
                if public_agent.hooks is not None
                else _coro.noop_coroutine()
            ),
            hooks.on_llm_end(context_wrapper, public_agent, new_response),
        )
        return response_accepted

    return await get_single_step_result_from_response(
        bindings=bindings,
        original_input=original_input,
        pre_step_items=generated_items,
        new_response=new_response,
        output_schema=output_schema,
        all_tools=all_tools,
        handoffs=handoffs,
        hooks=hooks,
        context_wrapper=context_wrapper,
        run_config=run_config,
        error_handlers=error_handlers,
        tool_use_tracker=tool_use_tracker,
        server_manages_conversation=server_conversation_tracker is not None,
        after_invocation_validation=after_invocation_validation,
        run_state=run_state,
        on_tool_execution_error=on_tool_execution_error,
        on_tool_error_selected=on_tool_error_selected,
    )


async def get_new_response(
    bindings: AgentBindings[TContext],
    system_prompt: str | None,
    input: list[TResponseInputItem],
    output_schema: AgentOutputSchemaBase | None,
    all_tools: list[Tool],
    handoffs: list[Handoff],
    hooks: RunHooks[TContext],
    context_wrapper: RunContextWrapper[TContext],
    run_config: RunConfig,
    tool_use_tracker: AgentToolUseTracker,
    server_conversation_tracker: OpenAIServerConversationTracker | None,
    prompt_config: ResponsePromptParam | None,
    session: Session | None = None,
    session_items_to_rewind: list[TResponseInputItem] | None = None,
    prompt_cache_key_resolver: PromptCacheKeyResolver | None = None,
    defer_llm_end_hooks: bool = False,
    reasoning_item_id_policy: ReasoningItemIdPolicy | None = None,
    check_input: Callable[[list[TResponseInputItem]], Awaitable[None]] | None = None,
) -> ModelResponse:
    """Call the model and return the raw response, handling retries and hooks."""
    public_agent = bindings.public_agent
    filtered = await maybe_filter_model_input(
        agent=public_agent,
        run_config=run_config,
        context_wrapper=context_wrapper,
        input_items=input,
        system_instructions=system_prompt,
    )
    model, model_settings = _model_for_request(
        bindings,
        run_config,
        tool_use_tracker,
        prompt_config,
        bool(all_tools or handoffs),
        session,
        server_conversation_tracker,
    )

    filtered.input = _prepare_request_input(
        filtered.input,
        model_settings,
        server_conversation_tracker,
        check_handoffs=run_config.run_handoff_input_guardrails,
        guarded_handoff=check_input is not None,
    )
    steer = _steering_signal(
        bindings.turn_model.steer,
        model,
        all_tools,
        filtered.input,
        server_conversation_tracker,
        model_settings,
        prompt_config,
    )
    if server_conversation_tracker is not None:
        server_conversation_tracker.validate_pending_input_filter(filtered.input)
        if steer is None:
            server_conversation_tracker.mark_input_as_sent(filtered.input)

    await gather_with_cancel(
        hooks.on_llm_start(context_wrapper, public_agent, filtered.instructions, filtered.input),
        (
            public_agent.hooks.on_llm_start(
                context_wrapper,
                public_agent,
                filtered.instructions,
                filtered.input,
            )
            if public_agent.hooks is not None
            else _coro.noop_coroutine()
        ),
    )

    if check_input is not None:
        await check_input(filtered.input)

    previous_response_id = (
        server_conversation_tracker.previous_response_id
        if server_conversation_tracker is not None
        and server_conversation_tracker.previous_response_id is not None
        else None
    )
    conversation_id = (
        server_conversation_tracker.conversation_id
        if server_conversation_tracker is not None
        else None
    )
    if conversation_id:
        logger.debug("Using conversation_id=%s", conversation_id)
    else:
        logger.debug("No conversation_id available for request")

    prompt_cache_key = (
        prompt_cache_key_resolver.resolve(
            model_settings,
            model=model,
            conversation_id=conversation_id,
            session=session,
            group_id=run_config.group_id,
        )
        if prompt_cache_key_resolver is not None
        else None
    )
    model_settings = model_settings_with_prompt_cache_key(model_settings, prompt_cache_key)

    async def rewind_model_request() -> None:
        if server_conversation_tracker is not None and steer is None:
            items_to_rewind = session_items_to_rewind if session_items_to_rewind is not None else []
            await rewind_session_items(
                session,
                items_to_rewind,
                server_conversation_tracker,
                wrapper=context_wrapper,
            )
            server_conversation_tracker.rewind_input(filtered.input)

    compaction_input_digests = prepare_compaction_model_input(
        session, context_wrapper, filtered.input
    )

    def get_model_response() -> Awaitable[ModelResponse]:
        bindings.turn_model.dispatched = True
        return model.get_response(
            system_instructions=filtered.instructions,
            input=filtered.input,
            model_settings=model_settings,
            tools=all_tools,
            output_schema=output_schema,
            handoffs=handoffs,
            tracing=get_model_tracing_impl(
                run_config.tracing_disabled, run_config.trace_include_sensitive_data
            ),
            previous_response_id=previous_response_id,
            conversation_id=conversation_id,
            prompt=prompt_config,
        )

    with (
        model_run_context(tool_use_tracker),
        record_failed_attempt_usage_on_error(context_wrapper.usage) as reported_usage,
    ):
        new_response = await get_response_with_retry(
            steer=steer,
            get_response=get_model_response,
            rewind=rewind_model_request,
            retry_settings=model_settings.retry,
            reported_usage=reported_usage,
            get_retry_advice=model.get_retry_advice,
            previous_response_id=previous_response_id,
            conversation_id=conversation_id,
            timeout=model_settings.timeout,
            has_hosted_mcp=_has_hosted_mcp(all_tools, filtered.input),
            replay_unsafe_request=any(
                isinstance(tool, ProgrammaticToolCallingTool) for tool in all_tools
            ),
        )
    if server_conversation_tracker is not None:
        # Retry helpers rewind sent-input tracking before replaying a failed request. Mark the
        # filtered input as delivered again once a retry succeeds so subsequent turns only send
        # new deltas.
        server_conversation_tracker.mark_input_as_sent(filtered.input)
        server_conversation_tracker.mark_input_as_accepted(filtered.input)
        server_conversation_tracker.track_server_items(new_response)
    else:
        _track_local_continuation(bindings, input, filtered.input)

    record_compaction_model_response(
        session,
        context_wrapper,
        compaction_input_digests,
        new_response,
        reasoning_item_id_policy,
    )
    context_wrapper.usage.add(new_response.usage)

    if not defer_llm_end_hooks:
        await gather_with_cancel(
            (
                public_agent.hooks.on_llm_end(context_wrapper, public_agent, new_response)
                if public_agent.hooks is not None
                else _coro.noop_coroutine()
            ),
            hooks.on_llm_end(context_wrapper, public_agent, new_response),
        )

    return new_response
