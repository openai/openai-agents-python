"""
Run-loop orchestration helpers used by the Agent runner. This module coordinates tool execution,
approvals, and turn processing; all symbols here are internal and not part of the public SDK.
"""

from __future__ import annotations

import asyncio
import contextvars
import copy
import dataclasses as _dc
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AsyncExitStack, aclosing, suppress
from functools import partial
from typing import Any, TypeVar, cast
from uuid import uuid4

from openai import RateLimitError
from openai.types.responses import (
    Response,
    ResponseCompletedEvent,
    ResponseIncompleteEvent,
    ResponseOutputItemDoneEvent,
)
from openai.types.responses.response_prompt_param import ResponsePromptParam

from .._tool_identity import (
    get_tool_trace_name_for_tool,
    resolve_tool_name_collisions,
)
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
from ..lifecycle import RunHooks
from ..logger import (
    log_model_action_error,
    log_model_action_warning,
    log_model_and_tool_action_debug,
    log_tool_action_warning,
    logger,
)
from ..memory import Session
from ..model_settings import ModelSettings
from ..models import openai_chatcompletions, openai_responses
from ..models._persistent_reasoning import _field, _requests_deadline
from ..models._response_terminal import (
    response_error_event_failure_error,
    response_terminal_failure_error,
)
from ..models._run_context import defer_model_dispatch, model_run_context, model_run_context_stream
from ..models.fake_id import normalize_response_id
from ..models.interface import Model
from ..result import RunResultStreaming, _BufferedModelEvent
from ..retry import ModelRetryAdvice
from ..run_config import ModelInputData, ReasoningItemIdPolicy, RunConfig
from ..run_context import AgentHookContext, RunContextWrapper, TContext
from ..run_error_handlers import RunErrorHandlers
from ..run_input_queue._buffer import _RunInputBuffer
from ..run_state import RunState
from ..sandbox.runtime import SandboxRuntime
from ..skills._tracing import trace_skill_delivery
from ..stream_events import (
    AgentUpdatedStreamEvent,
    RawResponsesStreamEvent,
)
from ..tool import (
    ApplyPatchTool,
    ComputerTool,
    CustomTool,
    FunctionTool,
    HostedMCPTool,
    LocalShellTool,
    ProgrammaticToolCallingTool,
    ShellTool,
    Tool,
    _dispose_run_computers,
)
from ..tool_guardrails import ToolInputGuardrailResult, ToolOutputGuardrailResult
from ..tracing import Span, SpanError, agent_span, get_current_trace, task_span, turn_span
from ..tracing.config import include_task_and_turn_spans
from ..tracing.model_tracing import get_model_tracing_impl
from ..tracing.provider import (
    _notify_model_call_start,
    _reset_runner_agent_span,
    _start_runner_agent_span,
)
from ..tracing.span_data import AgentSpanData, TaskSpanData
from ..usage import (
    Usage,
    _extract_raw_usage_snapshot,
    _requests_for_response_without_usage,
    _response_usage_to_usage,
)
from ..util import _coro, _error_tracing
from ..util._asyncio_tasks import gather_with_cancel
from .agent_bindings import AgentBindings, bind_public_agent
from .agent_runner_helpers import (
    apply_resumed_conversation_settings,
    attach_usage_to_span,
    hydrate_server_conversation_tracker,
    record_accepted_turn,
    record_cancelled_steer,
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
    cancel_tools_on_input_guardrail_rejection,
    input_guardrail_tripwire_triggered_for_stream,
    run_input_guardrails,
    run_input_guardrails_with_queue,
    run_output_guardrails,
    run_single_input_guardrail,
    run_single_output_guardrail,
    take_renewal_worker,
    track_input_guardrail_task,
    validate_run_settings,
    wait_for_parent_input_guardrails,
)
from .items import (
    REJECTION_MESSAGE,
    GuardrailInput,
    copy_input_items,
    deduplicate_input_items_preferring_latest,
    digest_input_item,
    ensure_input_item_format,
    ensure_nested_history_run_item_occurrence_key,
    has_opaque_model_history,
    normalize_resumed_input,
    prepare_initial_guardrail_input,
    prepare_model_input_items,
    reconcile_nested_history_owned_input_after_rewrite,
    run_items_to_input_items,
)
from .live_input import RemoteConsumer
from .model_retry import (
    _ModelSteered,
    _StreamAttemptSkipped,
    _TurnSteering,
    apply_retry_attempt_usage,
    get_response_with_retry,
    record_failed_attempt_usage_on_error,
    record_model_usage,
    stream_response_with_retry,
)
from .oai_conversation import OpenAIServerConversationTracker
from .prompt_cache_key import PromptCacheKeyResolver, model_settings_with_prompt_cache_key
from .resume_progress import _begin_ordinary_turn, _join_owned_work, _ResumeProgress
from .run_cancellation import (
    _await_callback,
    _create_callback_task,
    _current_owner,
    _in_run_scope,
    _raise_if_stopped,
    _release_all,
    _resume_for,
    _resume_plan_for,
    _run_cleanup,
    _start_if_active,
    _stop_task,
)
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
    _DeadlineRenewal,
    _session_get_items,
    _withhold_recovered_live_answer,
    admit_pending_input,
    commit_server_response,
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
    get_model_selection,
    get_model_settings,
    get_output_schema,
    maybe_filter_model_input,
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
    "check_pending_input",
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

    async def release(model: Model) -> None:
        try:
            await model._cleanup_on_run_end(tool_use_tracker)
        except Exception as error:
            log_model_action_warning(logger, "Failed to clean up model resources after run", error)

    await _release_all(tool_use_tracker.models, release)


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
    renewal: _DeadlineRenewal | None = None,
) -> list[TResponseInputItem]:
    if renewal is not None:
        generated_items = [*generated_items, *renewal.pending]
    caller_items = ItemHelpers.input_to_new_input_list(caller_input)
    continuation_items = run_items_to_input_items(generated_items, reasoning_item_id_policy)
    items = prepare_model_input_items(caller_items, continuation_items)
    if renewal is not None:
        renewal.bind_local(items, generated_items)
    return items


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
    streamed_result._checkpoint_reason = checkpoint_reason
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
        # A cancellation request can also arrive during a successful final answer.
        streamed_result._stopped_after_turn = True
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
    *,
    withhold_answer: bool = False,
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
    if withhold_answer:
        return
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
    completed_results: list[OutputGuardrailResult],
) -> list[OutputGuardrailResult] | None:
    """Return None when input rejection prevents output validation from completing."""
    unreported_results: list[OutputGuardrailResult] = []

    guardrails = agent.output_guardrails + (run_config.output_guardrails or [])
    if not guardrails:
        return []
    if streamed_result._triggered_input_guardrail_result is not None:
        return None

    async def run_checks() -> list[OutputGuardrailResult]:
        return await run_output_guardrails(
            guardrails,
            agent,
            output,
            context_wrapper,
            completed_results,
            unreported_results=unreported_results,
        )

    try:
        input_task = streamed_result._input_guardrails_task
        if input_task is not None and not input_task.done():
            # Stop speculative checks as soon as the verdict is recorded, even while
            # the input task is still draining its other guardrails.
            with cancel_tools_on_input_guardrail_rejection(lambda: _stop_task(checks)):
                checks = _create_callback_task(run_checks())
                return await _await_callback(checks)
        if _in_run_scope():
            return await run_checks()
        streamed_result._output_guardrails_task = asyncio.create_task(run_checks())
        return cast(list[OutputGuardrailResult], await streamed_result._output_guardrails_task)
    except (Exception, asyncio.CancelledError) as exc:
        # Redact blocked tool output even when cancellation beat the collector.
        if streamed_result._triggered_input_guardrail_result is not None:
            completed_results.extend(unreported_results)
            return None
        if isinstance(exc, asyncio.CancelledError):
            raise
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


@_dc.dataclass
class _PreparedTurn:
    tools: list[Tool]
    handoffs: list[Handoff]
    system_prompt: str | None
    prompt_config: ResponsePromptParam | None
    output_schema: AgentOutputSchemaBase | None
    model: Model | None = None
    renewal: _DeadlineRenewal | None = None


async def _prepare_turn(
    bindings: AgentBindings[TContext],
    original_input: str | list[TResponseInputItem],
    hooks: RunHooks[TContext],
    context_wrapper: RunContextWrapper[TContext],
    run_config: RunConfig,
    should_run_agent_start_hooks: bool,
    agent_span: Span[AgentSpanData] | None,
    streamed_result: RunResultStreaming | None = None,
) -> _PreparedTurn:
    """Run start hooks and prepare the tools and prompts once before selecting the model."""
    await wait_for_parent_input_guardrails()
    public_agent = bindings.public_agent
    execution_agent = bindings.execution_agent
    all_tools = await _prepare_turn_tools(
        bindings,
        hooks,
        context_wrapper,
        original_input,
        should_run_agent_start_hooks=should_run_agent_start_hooks,
    )

    output_schema = None
    if streamed_result is not None:
        output_schema = get_output_schema(execution_agent)
        streamed_result.current_agent = public_agent
        streamed_result._current_agent_output_schema = get_output_schema(public_agent)

    system_prompt, prompt_config = await gather_with_cancel(
        _start_if_active(execution_agent.get_system_prompt, context_wrapper),
        _start_if_active(execution_agent.get_prompt, context_wrapper),
    )

    handoffs = await get_handoffs(execution_agent, context_wrapper)
    all_tools, handoffs = resolve_tool_name_collisions(
        all_tools,
        handoffs,
        collision_policy=run_config.tool_name_collision_policy,
    )
    if agent_span is not None:
        agent_span.span_data.handoffs = [handoff.agent_name for handoff in handoffs]
        agent_span.span_data.tools = [
            tool_name
            for tool in all_tools
            if (tool_name := get_tool_trace_name_for_tool(tool)) is not None
        ]

    if streamed_result is None:
        output_schema = get_output_schema(execution_agent)
    return _PreparedTurn(all_tools, handoffs, system_prompt, prompt_config, output_schema)


def _get_turn_model(agent: Agent[Any], config: RunConfig) -> Model:
    worker = take_renewal_worker()
    if worker is not None and worker.resolved is not None and worker.matches(agent, config):
        _raise_if_stopped()
        return worker.resolved[2]
    return get_model(agent, config)


def _pending_guardrail_input(
    staged: list[TResponseInputItem],
    checked_input: list[TResponseInputItem],
    queue: _RunInputBuffer | None,
    messages: list[str],
) -> GuardrailInput:
    # A filter can leave queued messages pending for the next agent. Match the original
    # occurrences so identical text staged by the caller keeps its usual semantics.
    live = {id(raw) for _, raw in queue._in_flight} if queue is not None else set()
    withheld = [i for i, raw in enumerate(checked_input) if id(raw) in live]
    if not messages and not withheld:
        return staged

    def prepare() -> list[TResponseInputItem]:
        batch = staged.copy()
        for index in withheld:
            batch[index] = staged[index].copy()
        for text in messages:
            batch.extend(ItemHelpers.input_to_new_input_list(text))
        return batch

    return prepare


async def check_pending_input(
    bindings: AgentBindings[TContext],
    run_config: RunConfig,
    run_state: RunState[TContext],
    context_wrapper: RunContextWrapper[TContext],
    guardrail_sink: list[InputGuardrailResult] | RunResultStreaming,
    queue: _RunInputBuffer | None,
    tool_use_tracker: AgentToolUseTracker,
    current_span: Span[AgentSpanData] | None,
    *,
    checked_input: list[TResponseInputItem],
    original_input: str | list[TResponseInputItem],
    hooks: RunHooks[TContext],
    should_run_agent_start_hooks: bool,
    completed_turn: tuple[int, list[OutputGuardrailResult]] | None = None,
) -> _PreparedTurn | None:
    """Check pending input before a required turn or before reopening an answer."""
    require_live_input = completed_turn is not None
    if (
        completed_turn is not None
        and run_state._max_turns is not None
        and completed_turn[0] >= run_state._max_turns
    ):
        return None
    if isinstance(queue, RemoteConsumer):
        await queue.prepare(initial=False, after_answer=completed_turn is not None)
        if isinstance(guardrail_sink, RunResultStreaming) and guardrail_sink._cancel_mode != "none":
            return None
        _raise_if_stopped()
    if completed_turn is not None:
        _, output_results = completed_turn
        if queue is None or not queue._messages:
            return None
        if isinstance(guardrail_sink, RunResultStreaming):
            await _wait_for_streamed_input_checks(guardrail_sink)
            if guardrail_sink._cancel_mode != "none":
                return None
        run_state._output_guardrail_results = list(output_results)

    agent = bindings.public_agent
    messages = queue.pending_input if queue is not None else []
    model = None
    probed_selection = None
    probed_provider = None
    if require_live_input:
        if not messages:
            return None
        # A finished answer needs no turn setup unless its receiver can take live text.
        probed_selection = get_model_selection(bindings.execution_agent, run_config)
        probed_provider = run_config.model_provider
        model = _get_turn_model(bindings.execution_agent, run_config)
        tool_use_tracker.record_model(model)
        if model.get_live_input_mode() == "defer":
            return None
    turn = None
    if messages:
        # Required turns still run handoff and start setup before selecting a model.
        turn = await _prepare_turn(
            bindings,
            original_input,
            hooks,
            context_wrapper,
            run_config,
            should_run_agent_start_hooks,
            current_span,
            guardrail_sink if isinstance(guardrail_sink, RunResultStreaming) else None,
        )
        if isinstance(guardrail_sink, RunResultStreaming) and guardrail_sink._cancel_mode != "none":
            return None if require_live_input else turn
        _raise_if_stopped()
        selection = get_model_selection(bindings.execution_agent, run_config)
        same_selection = selection is probed_selection or (
            isinstance(selection, str)
            and isinstance(probed_selection, str)
            and selection == probed_selection
        )
        if model is None or not same_selection or run_config.model_provider is not probed_provider:
            model = _get_turn_model(bindings.execution_agent, run_config)
            tool_use_tracker.record_model(model)
        turn.model = model
        if model.get_live_input_mode() == "defer":
            messages = []
    while True:
        if require_live_input and not messages:
            return None
        checked_input[:] = run_state._pending_input
        if not messages and not checked_input:
            break
        if not require_live_input and run_state._current_step is None:
            run_state._current_step = NextStepRunAgain()
        pending = _pending_guardrail_input(run_state.pending_input, checked_input, queue, messages)
        guardrails = agent.input_guardrails + (run_config.input_guardrails or [])
        try:
            if isinstance(guardrail_sink, list):
                await run_input_guardrails(
                    agent, guardrails, pending, context_wrapper, guardrail_sink
                )
            else:
                await run_input_guardrails_with_queue(
                    agent, guardrails, pending, context_wrapper, guardrail_sink, current_span
                )
                tripwire = guardrail_sink._triggered_input_guardrail_result
                if tripwire is not None:
                    raise guardrail_sink._input_guardrail_tripwire(tripwire)
                if guardrail_sink._cancel_mode != "none":
                    return None if require_live_input else turn
        except Exception:
            if require_live_input:
                # A rejected batch is retryable. Cancellation leaves the answer final.
                run_state._current_step = NextStepRunAgain()
            raise
        finally:
            run_state._input_guardrail_results = list(
                guardrail_sink
                if isinstance(guardrail_sink, list)
                else guardrail_sink.input_guardrail_results
            )
        if not messages or model is None:
            break
        eligible = model.get_live_input_mode() != "defer"
        if eligible and isinstance(queue, RemoteConsumer):
            _raise_if_stopped()
            eligible = await queue.reserve_batch(model)
            _raise_if_stopped()
            if (
                isinstance(guardrail_sink, RunResultStreaming)
                and guardrail_sink._cancel_mode != "none"
            ):
                return None if require_live_input else turn
        if eligible:
            break
        # Recheck staged input alone if the receiver changed during checks or storage I/O.
        messages = []
    step = run_state._current_step
    if (
        isinstance(step, NextStepRunAgain)
        and step.checkpoint_reason == "reasoning_deadline_exceeded"
        and run_state.has_remaining_turns
    ):
        # Resolve the actual adapter after guardrails and start hooks, before admission.
        if turn is None:
            turn = await _prepare_turn(
                bindings,
                original_input,
                hooks,
                context_wrapper,
                run_config,
                should_run_agent_start_hooks,
                current_span,
                guardrail_sink if isinstance(guardrail_sink, RunResultStreaming) else None,
            )
            turn.model = _get_turn_model(bindings.execution_agent, run_config)
            tool_use_tracker.record_model(turn.model)
        if isinstance(turn.model, openai_responses.OpenAIResponsesModel):
            turn.renewal = _DeadlineRenewal(step)
        elif reject := getattr(type(turn.model), "_reject_persistent_reasoning", None):
            reject(agent.model_settings._resolve_for_run(run_config.model_settings), checked_input)
    if queue is not None and messages:
        _raise_if_stopped()
        if require_live_input:
            run_state._current_step = NextStepRunAgain()
        for text in messages:
            run_state.add_input(text)
            raw = run_state._pending_input[-1]
            checked_input.append(raw)
            queue._in_flight.append((text, raw))
        if isinstance(queue, RemoteConsumer):
            queue.bind_batch()
        # Producers may have appended more messages during the checks.
        del queue._messages[: len(messages)]
    return turn


async def _wait_for_streamed_input_checks(streamed_result: RunResultStreaming) -> None:
    """Finish the starting agent's speculative checks before any follow-up request."""
    try:
        if streamed_result._input_guardrails_task is not None:
            await _await_callback(streamed_result._input_guardrails_task)
        tripwire = streamed_result._triggered_input_guardrail_result
        if tripwire is not None:
            raise streamed_result._input_guardrail_tripwire(tripwire)
    except BaseException:
        # A resume would skip the starting agent's checks.
        if streamed_result._state is not None:
            streamed_result._state._terminal_unrecoverable = True
        raise


def _record_streamed_turn(
    streamed_result: RunResultStreaming,
    processed_response: ProcessedResponse | None,
    next_step: NextStepRunAgain | NextStepInterruption | None = None,
) -> None:
    run_state = streamed_result._state
    if run_state is None:
        return
    record_accepted_turn(
        run_state,
        next_step=next_step,
        current_turn=streamed_result.current_turn,
        model_responses=streamed_result.raw_responses,
        processed_response=processed_response,
        generated_items=streamed_result._model_input_items,
        session_items=streamed_result.new_items,
        tool_input_guardrail_results=streamed_result.tool_input_guardrail_results,
        tool_output_guardrail_results=streamed_result.tool_output_guardrail_results,
        tool_use_tracker_snapshot=streamed_result._tool_use_tracker_snapshot,
    )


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
    prepare_followup: Callable[[], Awaitable[_PreparedTurn | None]] | None = None,
    publish_history: bool = False,
) -> _PreparedTurn | None:
    """Finish this answer or return a prepared turn for admitted live input."""
    output_guardrail_result_start = len(streamed_result.output_guardrail_results)
    # A limit-handler answer must not release a previously withheld response.
    response_state = streamed_result._state if model_response is not None else None
    streamed_result._live_output_unverified = (
        prepare_followup is not None and _has_output_guardrails(agent, run_config)
    )
    redacted_persistence_error: BaseException | None = None
    completed_results: list[OutputGuardrailResult] = []

    def redact_terminal_output(blocked_message: str) -> list[RunItem]:
        retained = _retained_items_for_blocked_response(
            items,
            model_response,
            streamed_result._state,
            processed_response,
            streamed_result=streamed_result,
            owner_starts=owner_starts,
            blocked_message=blocked_message,
        )
        # Keep accepted earlier history while discarding the blocked response.
        discard_held_current_response(streamed_result._state)
        return retained

    try:
        output_guardrail_results = await _run_output_guardrails_for_stream(
            agent=agent,
            run_config=run_config,
            output=output,
            context_wrapper=context_wrapper,
            streamed_result=streamed_result,
            completed_results=completed_results,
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
        retained_items = redact_terminal_output(blocked_message)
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
                    return None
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
                    return None
                if isinstance(safe_persistence_error, asyncio.CancelledError):
                    return None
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

    if rejection := streamed_result._triggered_input_guardrail_result:
        input_error = streamed_result._input_guardrail_tripwire(rejection)
        if output_guardrail_results is None and _is_terminal_tool_output_response(
            items, processed_response, streamed_result._state
        ):
            # Interrupted validation cannot authorize replay. Only a real tripwire
            # supplies the guardrail name required by a custom formatter.
            blocked_message = OUTPUT_GUARDRAIL_BLOCKED_TOOL_OUTPUT
            for check in completed_results:
                if check.output.tripwire_triggered:
                    blocked_message = _resolve_output_guardrail_blocked_message(
                        OutputGuardrailTripwireTriggered(check),
                        agent=agent,
                        run_config=run_config,
                        context_wrapper=context_wrapper,
                    )
                    break
            redact_terminal_output(blocked_message)
            input_error.run_data = streamed_result._create_error_details()
            _mark_error_data_redacted(input_error)
        raise input_error
    assert output_guardrail_results is not None
    streamed_result.output_guardrail_results.extend(output_guardrail_results)
    streamed_result._live_output_unverified = False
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
            return None
    # The append and any post-append maintenance both succeeded, so the turn is durable and the
    # state is open again.
    if streamed_result._state is not None:
        streamed_result._state._terminal_unrecoverable = False

    # A Session save can suspend while the input verdict is pending.
    if rejection := streamed_result._triggered_input_guardrail_result:
        del streamed_result.output_guardrail_results[output_guardrail_result_start:]
        raise streamed_result._input_guardrail_tripwire(rejection)
    if stream_items_after_guardrails:
        stream_step_items_to_queue(items, streamed_result._event_queue)
    if publish_history:
        _record_streamed_turn(streamed_result, processed_response)
    if prepare_followup is not None:
        # A consumer can cancel while handling this answer. Close the committed turn
        # first, then reopen it only if a queued update actually starts another turn.
        if streamed_result._state is not None:
            streamed_result._state._current_step = None
        await streamed_result._wait_for_turn_event_consumption()
        if streamed_result._cancel_mode == "none":
            followup = await prepare_followup()
            if followup is not None:
                return followup
    streamed_result.final_output = output
    if on_persisted_after_guardrails is not None:
        on_persisted_after_guardrails(True)
    streamed_result.is_complete = True

    streamed_result._event_queue.put_nowait(QueueCompleteSentinel())
    return None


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
        _raise_if_stopped()
        # Resume skips the initial input. Until the append returns, we cannot tell
        # whether the Session committed it, even if the write raises or is cancelled.
        state = streamed_result._state
        if state is not None:
            state._terminal_unrecoverable = True
        await save_result_to_session(
            session,
            input_items_to_save,
            [],
            state,
            wrapper=context_wrapper,
        )
        if state is not None:
            state._terminal_unrecoverable = False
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
    input_queue: _RunInputBuffer | None = None,
    steer: asyncio.Future[None] | None = None,
    is_resumed_state: bool = False,
    sandbox_runtime: SandboxRuntime[TContext] | None = None,
):
    """Run the streaming loop for a run result."""
    resuming_continuation = (
        is_resumed_state
        and run_state is not None
        and isinstance(run_state._current_step, NextStepInterruption | NextStepRunAgain)
    )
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
                live_input_ids=set() if input_queue is not None else None,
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
        runner_span_token: contextvars.Token[Any] | None = None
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
        checked_input: list[TResponseInputItem] = []
        session_input_items_for_persistence: list[TResponseInputItem] | None = None

        def _commit_model_turn(dispatched: bool) -> None:
            if streamed_result._cancel_mode == "immediate":
                raise asyncio.CancelledError
            if server_conversation_tracker is not None:
                streamed_result._withheld_original = server_conversation_tracker.withheld_original(
                    in_flight=True
                )
            streamed_result.current_turn = current_turn
            if run_state is not None and (
                dispatched or _has_output_guardrails(current_agent, run_config)
            ):
                run_state._current_turn = current_turn

        def _commit_server_response(
            model_response: ModelResponse,
            processed_response: ProcessedResponse | None,
        ) -> bool:
            if run_state is None:
                return False
            if server_conversation_tracker is not None:
                streamed_result._withheld_original = server_conversation_tracker.withheld_original()
            accepted = commit_server_response(
                run_state=run_state,
                tracker=server_conversation_tracker,
                input_queue=input_queue,
                admission_items=pending_input_admission_items,
                checked_input=checked_input,
                generated_items=streamed_result._model_input_items,
                session_items=streamed_result.new_items,
                model_response=model_response,
                processed_response=processed_response,
                current_turn=current_turn,
                resuming=resuming_continuation,
            )
            if accepted:
                # A prior turn can separate the lists. Publish this receipt before end hooks run.
                streamed_result.raw_responses = run_state._model_responses
            return accepted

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
            hydrate_server_conversation_tracker(
                server_conversation_tracker, run_state, session_items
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
            if isinstance(input_queue, RemoteConsumer):
                steer = await input_queue.prepare(initial=True)
            server_manages_conversation = server_conversation_tracker is not None
            session_reasoning_ids: set[str] = set()
            prepared_input, session_items_snapshot = await prepare_input_with_session(
                starting_input,
                session,
                run_config.session_input_callback,
                run_config.session_settings,
                include_history_in_prepared_input=not server_manages_conversation,
                preserve_dropped_new_items=True,
                session_reasoning_ids=session_reasoning_ids,
                reasoning_item_id_policy=resolved_reasoning_item_id_policy,
                wrapper=context_wrapper,
            )
            run_state._session_reasoning_item_ids = frozenset(session_reasoning_ids)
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
            items: list[RunItem],
            response_id: str | None,
            store_setting: bool | None,
            *,
            resumed_write_state: RunState | None = None,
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
                resumed_write_state=resumed_write_state,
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

    async def _prepare_next_input(*, after_answer: bool = True) -> _PreparedTurn | None:
        nonlocal steer
        if run_state is None:
            return None
        # Capture the local signal before admission, which can supersede it.
        if after_answer and input_queue is not None:
            steer = input_queue._steering
        prepared = await check_pending_input(
            current_bindings,
            run_config,
            run_state,
            context_wrapper,
            streamed_result,
            input_queue if after_answer or not initial_request else None,
            tool_use_tracker,
            current_span,
            checked_input=checked_input,
            original_input=streamed_result.input,
            hooks=hooks,
            should_run_agent_start_hooks=should_run_agent_start_hooks,
            completed_turn=(current_turn, streamed_result.output_guardrail_results)
            if after_answer
            else None,
        )
        if isinstance(input_queue, RemoteConsumer):
            steer = input_queue._steering
        return prepared

    prepared_followup: _PreparedTurn | None = None
    initial_request = not is_resumed_state
    if is_resumed_state and run_state is not None and (owner := _current_owner()) is not None:
        owner.resume = _ResumeProgress(run_state)
    delivered = None
    try:
        while True:
            await _begin_ordinary_turn(run_state)
            _raise_if_stopped()
            if not initial_request and input_queue is not None and prepared_followup is None:
                steer = input_queue._steering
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
            if sandbox_runtime is not None and sandbox_runtime.enabled and sequential_guardrails:
                # Mirror the non-streaming path: a blocking first-turn guardrail should fire
                # before sandbox prep can create, start, or mutate sandbox state.
                existing_input_guardrail_count = len(streamed_result.input_guardrail_results)
                await run_input_guardrails_with_queue(
                    starting_agent,
                    sequential_guardrails,
                    prepare_initial_guardrail_input(prepared_turn_input, run_config, streamed=True),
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
                                store=current_agent.model_settings._resolve_for_run(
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
                token = _start_runner_agent_span(current_span)
                if runner_span_token is None:
                    runner_span_token = token
                if not run_config.tracing_disabled:
                    current_agent._skill_plan.trace_resolution()

            turn_result: SingleStepResult | None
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
                        turn_result = await resolve_interrupted_turn(
                            tool_use_tracker=tool_use_tracker,
                            agent_span=current_span,
                            bindings=current_bindings,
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
                            on_tool_error_selected=streamed_result._select_tool_error
                            if streamed_result._settling is not None
                            else None,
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
                    run_state.set_tool_use_tracker_snapshot(
                        streamed_result._tool_use_tracker_snapshot
                    )

                    generated_items, resumed_session_items, turn_session_items = resumed_turn_items(
                        turn_result, base_session_items, run_state
                    )
                    withhold_answer = (
                        input_queue is not None
                        and server_conversation_tracker is None
                        and _has_output_guardrails(current_agent, run_config)
                        and _withhold_recovered_live_answer(run_state, turn_result)
                    )
                    retry_terminal_output = (
                        isinstance(turn_result.next_step, NextStepFinalOutput)
                        and turn_result.has_recovered_items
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
                            withhold_answer=withhold_answer,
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
                        current_agent.model_settings._resolve_for_run(
                            run_config.model_settings
                        ).store,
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

                    if (pause_step := turn_result.pause_step) is not None:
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
                        prepared_followup = await _finalize_streamed_final_output(
                            streamed_result=streamed_result,
                            agent=current_agent,
                            run_config=run_config,
                            output=turn_result.next_step.output,
                            prepare_followup=_prepare_next_input
                            if input_queue is not None and turn_result.next_step.accepts_followup
                            else None,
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
                            publish_history=withhold_answer,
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
                        if prepared_followup is not None:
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
                        run_state._current_step = NextStepRunAgain()
                        if await _wait_for_streamed_turn_events_and_stop_if_cancelled(
                            streamed_result
                        ):
                            break
                        continue

                    run_state._current_step = None

            if _stop_before_next_turn(streamed_result):
                break

            prepared_turn = prepared_followup
            prepared_followup = None
            admit_input = input_queue is None or max_turns is None or current_turn < max_turns
            if run_state is not None and admit_input and prepared_turn is None:
                prepared_turn = await _prepare_next_input(after_answer=False)
                if _stop_before_next_turn(streamed_result):
                    break

            renewal = prepared_turn.renewal if prepared_turn else None
            if (
                run_state is not None
                and renewal is None
                and run_state.checkpoint_reason
                and (max_turns is None or current_turn < max_turns)
            ):
                await resume_pending_session_write(
                    run_state, session, wrapper=context_wrapper, checked_input=checked_input
                )
            if run_state is not None and admit_input and (checked_input or renewal is not None):
                store_setting = current_agent.model_settings._resolve_for_run(
                    run_config.model_settings
                ).store
                pending_input_admission_items = await admit_pending_input(
                    run_state=run_state,
                    checked_input=checked_input,
                    renewal=renewal,
                    agent=current_agent,
                    session=session,
                    server_conversation_tracker=server_conversation_tracker,
                    store=store_setting,
                    wrapper=context_wrapper,
                    generated_items=streamed_result._model_input_items,
                    session_items=streamed_result.new_items,
                    input_queue=input_queue,
                )
                if pending_server_items is not None:
                    pending_server_items.extend(pending_input_admission_items)
                if _stop_before_next_turn(streamed_result):
                    break

            initial_request = False
            current_turn += 1
            streamed_result._current_turn_persisted_item_count = 0
            if run_state is not None:
                run_state._current_turn_persisted_item_count = 0

            if max_turns is not None and current_turn > max_turns:
                streamed_result.current_turn = current_turn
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
                store_setting = current_agent.model_settings._resolve_for_run(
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
                if run_state is not None and (not is_resumed_state or run_state.checkpoint_reason):
                    run_state._current_turn = max_turns
                    run_state._current_step = None
                break

            if current_turn == 1:
                if sequential_guardrails:
                    await run_input_guardrails_with_queue(
                        starting_agent,
                        sequential_guardrails,
                        prepare_initial_guardrail_input(
                            prepared_turn_input, run_config, streamed=True
                        ),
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
                                    store=current_agent.model_settings._resolve_for_run(
                                        run_config.model_settings
                                    ).store,
                                    wrapper=context_wrapper,
                                )
                            )
                            raise streamed_result._input_guardrail_tripwire(result)

                if parallel_guardrails:
                    streamed_result._input_guardrails_task = _create_callback_task(
                        run_input_guardrails_with_queue(
                            starting_agent,
                            parallel_guardrails,
                            prepare_initial_guardrail_input(
                                prepared_turn_input, run_config, streamed=True
                            ),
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
                        # Keep the last committed turn until the request passes validation.
                        current_turn=current_turn - 1,
                    )

                if (resume := _resume_for(run_state)) is not None:
                    resume.start_turn()
                # Keep input admitted before dispatch outside the blocked response.
                deferred_inputs = (
                    len(renewal.pending)
                    if renewal is not None and server_conversation_tracker is None
                    else 0
                )
                blocked_output_owner_starts = _BlockedOutputOwnerStarts(
                    run_state_generated_items=(
                        len(run_state._generated_items) + deferred_inputs
                        if run_state is not None
                        else None
                    ),
                    run_state_session_items=(
                        len(run_state._session_items) + deferred_inputs
                        if run_state is not None
                        else None
                    ),
                    run_state_model_responses=(
                        len(run_state._model_responses) if run_state is not None else None
                    ),
                    run_state_tool_output_guardrail_results=(
                        len(run_state._tool_output_guardrail_results)
                        if run_state is not None
                        else None
                    ),
                    streamed_new_items=len(streamed_result.new_items) + deferred_inputs,
                    streamed_model_input_items=len(streamed_result._model_input_items)
                    + deferred_inputs,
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
                        steer=steer,
                        prepared_turn=prepared_turn,
                        session=session,
                        reasoning_item_id_policy=resolved_reasoning_item_id_policy,
                        prompt_cache_key_resolver=prompt_cache_key_resolver,
                        error_handlers=error_handlers,
                        agent_span=current_span,
                        on_response_accepted=_commit_server_response,
                        retry_deferred_input=resuming_continuation
                        and bool(pending_input_admission_items),
                        remote_consumer=input_queue
                        if isinstance(input_queue, RemoteConsumer)
                        else None,
                        on_model_dispatch=_commit_model_turn,
                        on_response_hooks_started=_mark_response_hooks_started,
                        run_state=run_state,
                        on_tool_execution_error=partial_tool_results.append,
                    )
                    if turn_result is None:
                        break
                except _ModelSteered as change:
                    if isinstance(input_queue, RemoteConsumer):
                        await input_queue.stop_watcher()
                    if not change.dispatched:
                        current_turn -= 1
                        streamed_result.current_turn = current_turn
                    if run_state is not None:
                        run_state._current_turn = current_turn
                    await _wait_for_streamed_input_checks(streamed_result)
                    if server_conversation_tracker is not None:
                        if not is_resumed_state and not streamed_result.raw_responses:
                            server_conversation_tracker.remember_initial_steer()
                        streamed_result._withheld_original = (
                            server_conversation_tracker.withheld_original()
                        )
                    pending_server_items = None
                    should_run_agent_start_hooks = False
                    # Dispatch spends a turn. Only acceptance supersedes the expiry.
                    if run_state is not None and renewal is None:
                        run_state._current_step = NextStepRunAgain()
                    continue
                except (Exception, asyncio.CancelledError) as tool_error:
                    if renewal is not None and run_state is not None:
                        renewal.check_failed_turn(run_state, context_wrapper, partial_tool_results)
                    if isinstance(tool_error, asyncio.CancelledError):
                        record_cancelled_steer(
                            run_state, steer, current_turn, streamed_result.current_turn
                        )
                    if not partial_tool_results:
                        if (
                            renewal is not None
                            and run_state is not None
                            and isinstance(run_state._current_step, NextStepInterruption)
                            and run_state._current_step.response_accepted
                        ):
                            streamed_result.raw_responses = run_state._model_responses
                        raise
                    input_task = streamed_result._input_guardrails_task
                    if partial_tool_results and input_task is not None and not input_task.done():
                        # The finalizer already waits for this verdict. Settle it before
                        # publishing, without letting a late verdict replace the tool error.
                        streamed_result._select_tool_error()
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
                        if resume is not None:
                            resume.record_partial_history(partial_result.new_step_items)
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
                                current_agent.model_settings._resolve_for_run(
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
                    if current_turn_span is not None:
                        attach_usage_to_span(
                            current_turn_span,
                            turn_usage_delta(context_wrapper.usage),
                        )
                        current_turn_span.finish(reset_current=True)
                    if isinstance(input_queue, RemoteConsumer):
                        # Acceptance and steering already checked the watcher. On other exits
                        # join it before returning control and preserve the turn's failure.
                        await input_queue.stop_watcher(raise_on_failure=False)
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

                # Server acceptance may have published this response before the end hooks.
                if (
                    not streamed_result.raw_responses
                    or streamed_result.raw_responses[-1] is not turn_result.model_response
                ):
                    streamed_result.raw_responses = [
                        *streamed_result.raw_responses,
                        turn_result.model_response,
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
                if run_state is not None and run_state.checkpoint_reason:
                    run_state._current_step = NextStepRunAgain()
                # A cooperative agent tool still owns its approval and any unsettled outputs.
                owner = _current_owner()
                owns_turn = owner is None or owner.delegation is None
                continuation = turn_result.continuation_step(
                    resuming=resuming_continuation and owns_turn,
                    with_session=session is not None and server_conversation_tracker is None,
                    fresh_stream=not is_resumed_state and owns_turn,
                )
                publish_history = continuation is None and owns_turn and input_queue is not None
                # Publish final answers only after output guardrails and persistence succeed.
                if publish_history and not isinstance(turn_result.next_step, NextStepFinalOutput):
                    _record_streamed_turn(streamed_result, turn_result.processed_response)
                elif (
                    not publish_history
                    and pending_input_admission_items
                    and run_state is not None
                    and continuation is None
                ):
                    run_state._model_responses = list(streamed_result.raw_responses)
                    run_state._last_processed_response = turn_result.processed_response
                    run_state._current_turn = current_turn
                    run_state._retain_history(
                        list(streamed_result._model_input_items),
                        streamed_result.new_items,
                        pending_interruption=isinstance(
                            turn_result.next_step, NextStepInterruption
                        ),
                    )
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
                store_setting = current_agent.model_settings._resolve_for_run(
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
                    and (
                        turn_result.next_step.checkpoint_reason is not None
                        or max_turns is None
                        or current_turn < max_turns
                    )
                ):
                    await _wait_for_streamed_input_checks(streamed_result)

                if run_state is not None and continuation is not None:
                    _record_streamed_turn(
                        streamed_result, turn_result.processed_response, continuation
                    )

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
                    prepared_followup = await _finalize_streamed_final_output(
                        streamed_result=streamed_result,
                        agent=current_agent,
                        run_config=run_config,
                        output=turn_result.next_step.output,
                        publish_history=publish_history,
                        prepare_followup=_prepare_next_input
                        if input_queue is not None and turn_result.next_step.accepts_followup
                        else None,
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
                    if prepared_followup is not None:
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
                elif (pause_step := turn_result.pause_step) is not None:
                    processed_response_for_state = turn_result.processed_response
                    if processed_response_for_state is None and run_state is not None:
                        processed_response_for_state = run_state._last_processed_response
                    if run_state is not None and isinstance(pause_step, NextStepInterruption):
                        run_state._model_responses = streamed_result.raw_responses
                        run_state._last_processed_response = processed_response_for_state
                        run_state._generated_items = streamed_result._model_input_items
                        run_state._mark_generated_items_merged_with_last_processed()
                        run_state._session_items = list(streamed_result.new_items)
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
                    if not parked_items_deferred:
                        # A cancelled append can still reach the Session. Record the batch
                        # so a new worker can reconcile it before resuming the checkpoint.
                        await _save_stream_items_with_count(
                            turn_session_items,
                            turn_result.model_response.response_id,
                            store_setting,
                            resumed_write_state=run_state if continuation is not None else None,
                        )
                    if run_state is not None and isinstance(pause_step, NextStepInterruption):
                        # An approval is actionable only after saving or holding its call.
                        run_state._current_step = pause_step
                    _complete_stream_interruption(
                        streamed_result=streamed_result,
                        checkpoint_reason=turn_result.model_response.checkpoint_reason,
                        interruptions=approvals_from_step(pause_step),
                        processed_response=processed_response_for_state,
                    )
                    break
                elif isinstance(turn_result.next_step, NextStepRunAgain):
                    if streamed_result._state is not None:
                        streamed_result._state._current_step = NextStepRunAgain()

                    await _save_stream_items_with_count(
                        turn_session_items,
                        turn_result.model_response.response_id,
                        store_setting,
                        resumed_write_state=run_state if resuming_continuation else None,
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
        # A successful stream still owes its input verdict before joining leftover callbacks.
        pending_checks = streamed_result._input_guardrails_task
        if _in_run_scope() and pending_checks is not None and not pending_checks.done():
            await asyncio.wait((pending_checks,))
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
        if (
            isinstance(error, asyncio.CancelledError)
            and streamed_result._cancel_mode == "immediate"
        ):
            # A synchronous stop can raise before the task receives its own cancel request.
            # Deliver it here so it cannot interrupt the first asynchronous disposer.
            with suppress(asyncio.CancelledError):
                await asyncio.sleep(0)
        raise
    else:
        streamed_result.is_complete = True
        if streamed_result._stored_exception is None:
            delivered = streamed_result
    finally:
        try:
            await _join_owned_work(delivered, state=run_state)
            await streamed_result._await_stream_release(
                _run_cleanup("protected", cleanup_models_after_run, tool_use_tracker)
            )
            _sync_conversation_tracking_from_tracker()
            if streamed_result._input_guardrails_task:
                try:
                    triggered = await input_guardrail_tripwire_triggered_for_stream(
                        streamed_result, ignore_cancelled=True
                    )
                    if triggered:
                        first_trigger = next(
                            (
                                result
                                for result in streamed_result.input_guardrail_results
                                if result.output.tripwire_triggered
                            ),
                            None,
                        )
                        if first_trigger is not None:
                            raise InputGuardrailTripwireTriggered(first_trigger)
                except Exception as e:
                    log_model_and_tool_action_debug(
                        logger,
                        "Error finalizing streamed result",
                        e,
                        diagnostic_extra=partial(_agent_diagnostic_extra, current_agent),
                    )
        finally:
            try:
                await streamed_result._await_stream_release(
                    _run_cleanup("protected", _dispose_run_computers, run_context=context_wrapper)
                )
            except Exception as error:
                log_tool_action_warning(
                    logger, "Failed to dispose computers after streamed run", error
                )
            finally:
                _reset_runner_agent_span(runner_span_token)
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


def _has_hosted_mcp(tools: list[Tool], items: list[TResponseInputItem]) -> bool:
    # A forwarded approval can trigger remote work even without a tool definition on this turn.
    return any(isinstance(tool, HostedMCPTool) for tool in tools) or any(
        isinstance(item, Mapping) and item.get("type") == "mcp_approval_response" for item in items
    )


def _tool_waits_for_runner(tool: Tool) -> bool:
    """Only interrupt if the runner controls when a tool can start."""
    if isinstance(tool, ShellTool):
        return tool.environment is None or tool.environment["type"] == "local"
    return isinstance(
        tool, FunctionTool | CustomTool | ComputerTool | LocalShellTool | ApplyPatchTool
    )


def _has_request_override(settings: ModelSettings, fields: set[str]) -> bool:
    extra = settings.extra_args or {}
    return any(
        body is not None and (not isinstance(body, Mapping) or not fields.isdisjoint(body))
        for body in (extra, settings.extra_body, extra.get("extra_body"))
    )


def _steering_signal(
    signal: asyncio.Future[None] | None,
    model: Model,
    tools: list[Tool],
    items: list[TResponseInputItem],
    tracker: OpenAIServerConversationTracker | None,
    settings: ModelSettings,
    prompt: ResponsePromptParam | None,
    remote_consumer: RemoteConsumer | None,
) -> asyncio.Future[None] | None:
    """Only abandon a request if the previous history can safely be reused."""
    if (
        remote_consumer is not None
        and (failure := remote_consumer.failed_watch_signal()) is not None
    ):
        return failure
    # Opaque overrides can change either the history or the tools executed remotely.
    protected = {
        "background",
        "conversation",
        "input",
        "messages",
        "previous_response_id",
        "prompt",
        "store",
        "tools",
        "web_search_options",
    }
    if (
        signal is None
        or model.get_live_input_mode() != "steer"
        or (
            tracker is not None and (tracker.conversation_id is not None or settings.store is False)
        )
        or prompt is not None
        or _has_hosted_mcp(tools, items)
        or not all(_tool_waits_for_runner(tool) for tool in tools)
        or _has_request_override(settings, protected)
    ):
        if remote_consumer is not None:
            remote_consumer.retire_watcher()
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

    opaque = has_opaque_model_history(settings, prepared)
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


def _request_effort(
    items: list[TResponseInputItem],
    settings: ModelSettings,
    tracker: OpenAIServerConversationTracker | None,
) -> str | None:
    """Find the last explicit effort update visible to this request."""
    if has_opaque_model_history(settings, ()):
        return None
    for item in reversed(items):
        kind = _field(item, "type")
        if kind in ("compaction", "compaction_trigger", "item_reference") or (
            kind is None and _field(item, "id") and not _field(item, "role")
        ):
            return None
        if kind == "configuration_update":
            effort = _field(_field(item, "reasoning"), "effort")
            if effort is not None:
                return effort if isinstance(effort, str) and effort else None
    if tracker and tracker.previous_response_id and not tracker.conversation_id:
        return tracker.updated_effort
    return None


def _hosted_decisions(items: list[TResponseInputItem]) -> Counter[str | None]:
    return Counter(
        digest_input_item(item) for item in items if item.get("type") == "mcp_approval_response"
    )


def _local_decisions(
    items: list[TResponseInputItem],
    history: list[RunItem] | None,
    tracker: OpenAIServerConversationTracker | None,
    live: bool,
    renewal: _DeadlineRenewal | None,
) -> Counter[str | None] | None:
    # A saved batch can reach another worker without the original queue.
    pending = renewal is not None or bool(history and isinstance(history[-1], InputItem))
    if tracker is not None or not (live or pending):
        return None
    issued = _hosted_decisions(items)
    return issued if pending or issued else None


async def _prepare_delivery(
    filtered: ModelInputData,
    renewal: _DeadlineRenewal | None,
    tracker: OpenAIServerConversationTracker | None,
    *,
    defer_tracking: bool,
    local_decisions: Counter[str | None] | None,
) -> tuple[ModelInputData, bool]:
    if tracker is None:
        if local_decisions is None:
            return filtered, False
        key = renewal.select_local(filtered.input) if renewal else None
        # A filter may omit a decision, but cannot change or duplicate it.
        snapshot = ItemHelpers.input_to_new_input_list(filtered.input)
        if None in local_decisions or _hosted_decisions(snapshot) - local_decisions:
            raise UserError(
                "Cannot match the hosted approval to its issued decision. Review it again."
            )
        if renewal is not None:
            if not key:
                raise renewal.missing()
            await renewal.confirm(key)
        return _dc.replace(filtered, input=snapshot), True
    # Marking input consumes its source mapping. Resolve post-hook copies first,
    # so dispatch, retry and acceptance all use the same delivery identities.
    items = tracker.snapshot_delivery(filtered.input)
    if items is not None:
        filtered = _dc.replace(filtered, input=items)
    if renewal is not None:
        key = renewal.select_server(filtered.input, tracker)
        if not key:
            raise renewal.missing()
        await renewal.confirm(key)
    if not defer_tracking:
        tracker.mark_input_as_sent(filtered.input)
    return filtered, items is not None


def _snapshot_request_settings(settings: ModelSettings) -> ModelSettings:
    # A shared WebSocket can wait to merge these overrides until it holds the lock.
    # Detach the mappings that can replace the checked input. Keep unrelated options.
    extra = dict(settings.extra_args) if settings.extra_args is not None else None
    if extra is not None and isinstance(body := extra.get("extra_body"), Mapping):
        extra["extra_body"] = dict(body)
    body = settings.extra_body
    return _dc.replace(
        settings, extra_args=extra, extra_body=dict(body) if isinstance(body, Mapping) else body
    )


def _prepare_model_attempt(
    model: Model,
    items: list[TResponseInputItem],
    settings: ModelSettings,
    on_model_dispatch: Callable[[bool], None] | None,
    turn_steering: _TurnSteering | None,
    tracker: OpenAIServerConversationTracker | None,
    protected_input: bool,
    *,
    stream: bool,
    start_model_call: Callable[[], None],
) -> tuple[list[TResponseInputItem], ModelSettings]:
    """Validate the actual request after hooks, including on retries."""
    items = items if isinstance(items, list) else list(items)
    if (turn_steering is not None or protected_input) and isinstance(
        model,
        (openai_responses.OpenAIResponsesModel, openai_chatcompletions.OpenAIChatCompletionsModel),
    ):
        settings = _snapshot_request_settings(settings)
        field = "input" if isinstance(model, openai_responses.OpenAIResponsesModel) else "messages"
        if protected_input and _has_request_override(settings, {field}):
            raise UserError(
                f"Remove the {field} override before sending pending messages or tool results."
            )
    validate_run_settings(settings, items, model=model)
    if tracker is not None:
        tracker.validate_approval_sources(items)
    if turn_steering is not None:
        # A partial would expose request headers in the callback's repr on failure.
        def report_dispatch(sent: bool) -> None:
            turn_steering.dispatch(settings, sent)

        on_model_dispatch = report_dispatch
    if on_model_dispatch is not None:
        # Charge a renewal or a steered attempt only when dispatch starts.
        if model._reports_dispatch(stream=stream) and (
            turn_steering is not None or _requests_deadline(settings, items)
        ):
            defer_model_dispatch(model, partial(on_model_dispatch, True))
            on_model_dispatch = None
        else:
            # A worker can select an incompatible adapter when resuming a checkpoint.
            if reject := getattr(type(model), "_reject_persistent_reasoning", None):
                reject(settings, items)

    # A start processor can synchronously steer or cancel before dispatch counts the request.
    start_model_call()
    if on_model_dispatch is not None:
        on_model_dispatch(False)
    return items, settings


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
                agent,
                agent.input_guardrails,
                lambda: copy.deepcopy(guard_input),
                context_wrapper,
                results,
            )
        finally:
            run_state._input_guardrail_results = list(results)

    return check


async def _prepare_turn_tools(
    bindings: AgentBindings[TContext],
    hooks: RunHooks[TContext],
    context_wrapper: RunContextWrapper[TContext],
    original_input: str | list[TResponseInputItem],
    *,
    should_run_agent_start_hooks: bool,
) -> list[Tool]:
    public_agent = bindings.public_agent
    execution_agent = bindings.execution_agent
    try:
        turn_input = ItemHelpers.input_to_new_input_list(original_input)
    except Exception:
        turn_input = []
    context_wrapper.turn_input = list(turn_input)

    with guard_agent_tool_configuration(public_agent):
        if should_run_agent_start_hooks:
            agent_hook_context = AgentHookContext(
                context=context_wrapper.context,
                usage=context_wrapper.usage,
                turn_input=turn_input,
                tool_input=context_wrapper.tool_input,
            )
            context_wrapper._share_tool_state_with(agent_hook_context)
            await gather_with_cancel(
                _start_if_active(hooks.on_agent_start, agent_hook_context, public_agent),
                (
                    _start_if_active(public_agent.hooks.on_start, agent_hook_context, public_agent)
                    if public_agent.hooks is not None
                    else _coro.noop_coroutine()
                ),
            )

        all_tools = await get_all_tools(execution_agent, context_wrapper)
    return await initialize_computer_tools(tools=all_tools, context_wrapper=context_wrapper)


async def _run_llm_start_hooks(
    hooks: RunHooks[TContext],
    public_agent: Agent[TContext],
    context_wrapper: RunContextWrapper[TContext],
    filtered: ModelInputData,
    *,
    steer: asyncio.Future[None] | None,
    remote_consumer: RemoteConsumer | None,
    get_steer: Callable[[], asyncio.Future[None] | None],
) -> bool:
    """Return whether the plan went through its start hooks and can still be dispatched."""
    if steer is not None:
        # A guardrail or filter may have queued a correction before the watcher starts.
        if remote_consumer is not None:
            await remote_consumer.refresh_steering(enabled=True)
            _raise_if_stopped()
            # A model can revoke steering while the header read is suspended.
            steer = get_steer()
        if steer is not None and steer.done():
            return False

    await gather_with_cancel(
        _start_if_active(
            hooks.on_llm_start, context_wrapper, public_agent, filtered.instructions, filtered.input
        ),
        (
            _start_if_active(
                public_agent.hooks.on_llm_start,
                context_wrapper,
                public_agent,
                filtered.instructions,
                filtered.input,
            )
            if public_agent.hooks is not None
            else _coro.noop_coroutine()
        ),
    )
    return True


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
    on_response_accepted: Callable[[ModelResponse, ProcessedResponse | None], bool] | None = None,
    on_response_hooks_started: Callable[[], None] | None = None,
    run_state: RunState[Any] | None = None,
    on_tool_execution_error: Callable[[SingleStepResult], None] | None = None,
    on_model_dispatch: Callable[[bool], None] | None = None,
    steer: asyncio.Future[None] | None = None,
    remote_consumer: RemoteConsumer | None = None,
    prepared_turn: _PreparedTurn | None = None,
    retry_deferred_input: bool = False,
) -> SingleStepResult | None:
    """Run a streamed turn, or stop before dispatch if cancelled during admission."""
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

    turn = prepared_turn
    if turn is None:
        turn = await _prepare_turn(
            bindings,
            streamed_result.input,
            hooks,
            context_wrapper,
            run_config,
            should_run_agent_start_hooks,
            agent_span,
            streamed_result,
        )
    all_tools = turn.tools
    handoffs = turn.handoffs
    system_prompt = turn.system_prompt
    prompt_config = turn.prompt_config
    output_schema = turn.output_schema

    model = turn.model
    if model is None:
        model = _get_turn_model(execution_agent, run_config)
        tool_use_tracker.record_model(model)
    model_settings = get_model_settings(
        public_agent,
        run_config,
        model,
        prepared_overrides=bindings.model_settings_overrides,
        prompt=prompt_config,
        has_tools=bool(all_tools or handoffs),
    )
    model_settings = maybe_reset_tool_choice(public_agent, tool_use_tracker, model_settings)
    validate_run_settings(model_settings)

    final_response: ModelResponse | None = None
    done_events: list[ResponseOutputItemDoneEvent] = []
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
        input = _prepare_turn_input_items(
            streamed_result.input,
            streamed_result._model_input_items,
            reasoning_item_id_policy,
            turn.renewal,
        )

    renewal = turn.renewal
    live = steer is not None
    local_decisions = _local_decisions(
        input,
        streamed_result._model_input_items,
        server_conversation_tracker,
        live,
        renewal,
    )
    filtered = await maybe_filter_model_input(
        agent=public_agent,
        run_config=run_config,
        context_wrapper=context_wrapper,
        input_items=input,
        system_instructions=system_prompt,
    )
    _raise_if_stopped()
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

    def get_steer(settings: ModelSettings | None = None) -> asyncio.Future[None] | None:
        # Hooks and retries can change the request. Only narrow permission to interrupt.
        nonlocal steer
        steer = _steering_signal(
            steer,
            model,
            all_tools,
            filtered.input,
            server_conversation_tracker,
            settings if settings is not None else model_settings,
            prompt_config,
            remote_consumer,
        )
        return steer

    # Keep steerable input available until the runner accepts a response.
    defer_tracking = get_steer() is not None
    if server_conversation_tracker is not None:
        logger.debug(
            "filtered.input has %s items; ids=%s",
            len(filtered.input),
            [id(i) for i in filtered.input],
        )

    hooks_started = await _run_llm_start_hooks(
        hooks,
        public_agent,
        context_wrapper,
        filtered,
        steer=steer,
        remote_consumer=remote_consumer,
        get_steer=get_steer,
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
        except asyncio.CancelledError as error:
            # A cancelled task has no exception for stream_events() to retrieve.
            if streamed_result._cancel_mode != "immediate":
                streamed_result._stored_exception = error
                streamed_result._stored_failure_stage = None
            raise
        except Exception as error:
            streamed_result._record_run_loop_failure(error, "input_guardrail")
            raise

    if remote_consumer is not None:
        if not hooks_started:
            # A superseded plan cannot be revived after skipping its start hooks.
            _raise_if_stopped()
            raise _ModelSteered()
        await remote_consumer.watch(get_steer() is not None)
        _raise_if_stopped()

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
    filtered, protected_input = await _prepare_delivery(
        filtered,
        renewal,
        server_conversation_tracker,
        defer_tracking=defer_tracking,
        local_decisions=local_decisions,
    )
    if (
        renewal is not None
        and server_conversation_tracker is None
        and _stop_before_next_turn(streamed_result)
    ):
        return None

    async def rewind_model_request() -> None:
        if server_conversation_tracker is not None and not defer_tracking:
            server_conversation_tracker.rewind_input(filtered.input)

    stream_failed_retry_attempts: list[int] = [0]
    reported_usage: dict[int, Usage] = {}
    model_call_started = False

    def start_model_call() -> None:
        nonlocal model_call_started
        if not model_call_started:
            if streamed_result._cancel_mode == "immediate":
                raise asyncio.CancelledError
            model_call_started = True
            _notify_model_call_start()
        if streamed_result._cancel_mode == "immediate":
            raise asyncio.CancelledError

    turn_steering = (
        _TurnSteering(
            get_steer if steer is not None else None,
            on_model_dispatch,
            remote_consumer=remote_consumer,
        )
        if live and (steer is not None or protected_input)
        else None
    )

    compaction_input_digests = prepare_compaction_model_input(
        session, context_wrapper, filtered.input, model_settings
    )

    updated_effort: str | None = None
    sent_function_output = False

    def get_model_stream() -> AsyncIterator[TResponseStreamEvent]:
        nonlocal updated_effort, sent_function_output
        tripwire = streamed_result._triggered_input_guardrail_result
        if tripwire is not None:
            raise _StreamAttemptSkipped(streamed_result._input_guardrail_tripwire(tripwire))
        items, settings = _prepare_model_attempt(
            model,
            filtered.input,
            model_settings,
            on_model_dispatch,
            turn_steering,
            server_conversation_tracker,
            protected_input,
            stream=True,
            start_model_call=start_model_call,
        )
        updated_effort = _request_effort(items, settings, server_conversation_tracker)
        trace_skill_delivery(
            filtered, include_sensitive_data=run_config.trace_include_sensitive_data
        )
        # End hooks can mutate the input list retained by a start hook.
        if server_conversation_tracker is not None:
            sent_function_output = any(
                _field(item, "type") == "function_call_output" for item in items
            )
        return model.stream_response(
            filtered.instructions,
            items,
            settings,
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

    withheld = streamed_result._withheld_original
    stream_event_count = 0

    def recover_steered_input(error: Exception, advice: ModelRetryAdvice) -> bool:
        # Dispatch hid these originals. A hook may since have revoked steering.
        if steer is None or stream_event_count:
            return False
        # Before the first response ID, a plain 429 leaves replay safety unset.
        # Keep the refused task without changing what the retry policy sees.
        if advice.replay_safety != "safe" and not (
            previous_response_id is None
            and isinstance(model, openai_responses.OpenAIResponsesModel)
            and isinstance(error, RateLimitError)
            and advice.suggested is True
            and advice.replay_safety is None
        ):
            return False
        streamed_result._withheld_original = withheld
        return True

    retry_stream = stream_response_with_retry(
        get_stream=get_model_stream,
        turn_steering=turn_steering,
        recover_steered_input=recover_steered_input if withheld and steer is not None else None,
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

    last_stream_event_type: str | None = None
    stream_response_id: str | None = None
    stream_request_id: str | None = None

    # Each request owns its unread events. Once a terminal event arrives, later
    # steering must leave this request's output visible to slow consumers.
    def superseded() -> bool:
        return steer is not None and steer.done()

    # Raising out of this loop leaves the model stream suspended at its yield, so close it
    # explicitly instead of waiting for garbage collection to finalize the generator chain.
    async with AsyncExitStack() as stack:
        model_events = await stack.enter_async_context(
            aclosing(model_run_context_stream(retry_stream, tool_use_tracker))
        )
        stack.enter_context(
            record_failed_attempt_usage_on_error(context_wrapper.usage, reported_usage)
        )
        async for event in model_events:
            stream_event_count += 1
            last_stream_event_type = getattr(event, "type", None)
            event_response = getattr(event, "response", None)
            if isinstance(event_response, Response):
                stream_response_id = event_response.id
                stream_request_id = getattr(event_response, "_request_id", None)
            if last_stream_event_type in {
                "response.completed",
                "response.incomplete",
                "response.failed",
                "response.error",
                "error",
            }:
                steer = None
            streamed_result._event_queue.put_nowait(
                _BufferedModelEvent(data=event, superseded=superseded)
                if steer is not None
                else RawResponsesStreamEvent(data=event)
            )

            terminal_response: Response | None = None
            control = getattr(event, "_agents_control", None)
            if not isinstance(control, _StreamResponseControl):
                control = None
            is_completed_event = isinstance(event, ResponseCompletedEvent)
            if (
                isinstance(event, ResponseCompletedEvent)
                and (control is None or not control.rejected)
            ) or (
                isinstance(event, ResponseIncompleteEvent)
                and control is not None
                and not control.rejected
                and control.checkpoint_reason
            ):
                terminal_response = event.response
            if (
                terminal_response is not None
                and control is not None
                and (control.checkpoint_reason or control.end_turn is False)
                and done_events
            ):
                if not terminal_response.output:
                    # Items can finish out of order. Only replay a complete sequence of slots.
                    done_events.sort(key=lambda done: done.output_index)
                    if any(done.output_index != i for i, done in enumerate(done_events)):
                        terminal_response = None
                elif control.checkpoint_reason:
                    # A partial checkpoint cannot hide an action reported by an item.done event.
                    for done in done_events:
                        index = done.output_index
                        if (
                            not 0 <= index < len(terminal_response.output)
                            or terminal_response.output[index].type != done.item.type
                        ):
                            terminal_response = None
                            break

            if terminal_response is None and (
                is_completed_event
                or getattr(event, "type", None) in {"response.incomplete", "response.failed"}
            ):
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
                    record_model_usage(context_wrapper.usage, usage)
                streamed_result._record_run_loop_failure(terminal_error, "model")
                raise terminal_error
            elif getattr(event, "type", None) in {"error", "response.error"}:
                terminal_error = response_error_event_failure_error(cast(str, event.type), event)
                streamed_result._record_run_loop_failure(terminal_error, "model")
                raise terminal_error

            if terminal_response is not None:
                if not terminal_response.output and done_events:
                    # A completion or a checkpoint may carry output only in item.done events.
                    # Preserve it for history and pending tool validation.
                    terminal_response.output = [done.item for done in done_events]
                usage = (
                    _response_usage_to_usage(terminal_response.usage)
                    if terminal_response.usage
                    else Usage(requests=_requests_for_response_without_usage(terminal_response))
                )
                # Keep known request counts even if the provider omits token usage.
                # Only a clean stream exit permits acting on output, including tool calls.
                if terminal_response.usage is not None or usage.requests:
                    reported_usage[stream_failed_retry_attempts[0] + 1] = usage
                final_response = ModelResponse._from_provider_output(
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
                done_events.append(event)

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

    if final_response._configuration_updates or (
        server_conversation_tracker and not conversation_id and final_response.response_id
    ):
        final_response._updated_effort = updated_effort
    # Fold in earlier attempts once, after the stream has finished successfully.
    final_response.usage = apply_retry_attempt_usage(
        final_response.usage, stream_failed_retry_attempts[0], reported_usage
    )
    record_compaction_model_response(
        session, context_wrapper, compaction_input_digests, final_response, reasoning_item_id_policy
    )
    record_model_usage(context_wrapper.usage, final_response.usage)

    if server_conversation_tracker is not None:
        # Streaming uses the same rewind helper, so a successful retry must restore delivered
        # input tracking before the next turn computes server-managed deltas.
        server_conversation_tracker.mark_input_as_sent(filtered.input)
        server_conversation_tracker.mark_input_as_accepted(filtered.input, final_response)
        server_conversation_tracker.track_server_items(final_response)
    if run_state is not None:
        run_state._handoff_guardrails_pending = False

    response_accepted = False
    if on_response_accepted is not None:
        response_accepted = on_response_accepted(final_response, None)

    has_function_calls = False

    async def after_invocation_validation(
        processed_response: ProcessedResponse | None,
        _skipped_raw_item_ids: set[int],
    ) -> bool:
        nonlocal has_function_calls
        has_function_calls = processed_response is not None and bool(processed_response.functions)
        if response_accepted and on_response_accepted is not None:
            on_response_accepted(final_response, processed_response)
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

    try:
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
            settle_input=remote_consumer.accepted if remote_consumer is not None else None,
            after_invocation_validation=after_invocation_validation,
            on_uncommitted_tool_error=(
                on_response_accepted
                if server_conversation_tracker is not None
                and not response_accepted
                and retry_deferred_input
                else None
            ),
            before_side_effects=check_input_guardrails_before_side_effects,
            run_state=run_state,
            on_tool_execution_error=on_tool_execution_error,
            on_tool_error_selected=streamed_result._select_tool_error,
        )
    except asyncio.CancelledError:
        if (
            streamed_result._cancel_mode == "immediate"
            and server_conversation_tracker is not None
            and not response_accepted
            and run_state is not None
            and (has_function_calls or sent_function_output)
        ):
            # The checkpoint can lack outputs for new calls or still treat outputs
            # accepted by the server as unsent. Resuming could repeat either operation.
            # Clear the previous step so it cannot accept new input.
            run_state._current_step = None
            run_state._terminal_unrecoverable = True
        raise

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
    session: Session | None = None,
    session_items_to_rewind: list[TResponseInputItem] | None = None,
    reasoning_item_id_policy: ReasoningItemIdPolicy | None = None,
    prompt_cache_key_resolver: PromptCacheKeyResolver | None = None,
    error_handlers: RunErrorHandlers[TContext] | None = None,
    agent_span: Span[AgentSpanData] | None = None,
    on_response_accepted: Callable[[ModelResponse, ProcessedResponse | None], bool] | None = None,
    on_response_hooks_started: Callable[[], None] | None = None,
    run_state: RunState[Any] | None = None,
    on_tool_execution_error: Callable[[SingleStepResult], None] | None = None,
    on_tool_error_selected: Callable[[], None] | None = None,
    check_input: Callable[[list[TResponseInputItem]], Awaitable[None]] | None = None,
    on_model_dispatch: Callable[[bool], None] | None = None,
    pending_server_items: list[RunItem] | None = None,
    steer: asyncio.Future[None] | None = None,
    remote_consumer: RemoteConsumer | None = None,
    prepared_turn: _PreparedTurn | None = None,
    retry_deferred_input: bool = False,
) -> SingleStepResult | _ModelSteered:
    """Run a single non-streaming turn of the agent loop."""
    public_agent = bindings.public_agent
    turn = prepared_turn
    if turn is None:
        turn = await _prepare_turn(
            bindings,
            original_input,
            hooks,
            context_wrapper,
            run_config,
            should_run_agent_start_hooks,
            agent_span,
        )
    all_tools = turn.tools
    handoffs = turn.handoffs
    system_prompt = turn.system_prompt
    prompt_config = turn.prompt_config
    output_schema = turn.output_schema
    if server_conversation_tracker is not None:
        # Send only the delta, but keep the full history for later turns and resume.
        input = server_conversation_tracker.prepare_input(
            original_input,
            pending_server_items or generated_items,
            track_handoff_input=run_config.run_handoff_input_guardrails,
        )
    else:
        input = _prepare_turn_input_items(
            original_input, generated_items, reasoning_item_id_policy, turn.renewal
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
            steer=steer,
            remote_consumer=remote_consumer,
            model=turn.model,
            input_history=generated_items,
            renewal=turn.renewal,
            defer_llm_end_hooks=True,
            on_model_dispatch=on_model_dispatch,
            check_input=check_input,
            reasoning_item_id_policy=reasoning_item_id_policy,
        )
    except _ModelSteered as change:
        if remote_consumer is not None:
            await remote_consumer.stop_watcher()
        # Allow the runner's parallel input guardrails to settle normally.
        return change

    if run_state is not None:
        run_state._handoff_guardrails_pending = False
    response_accepted = False
    if on_response_accepted is not None:
        response_accepted = on_response_accepted(new_response, None)

    async def after_invocation_validation(
        _processed_response: ProcessedResponse | None,
        skipped_raw_item_ids: set[int],
    ) -> bool:
        if response_accepted and on_response_accepted is not None:
            on_response_accepted(new_response, _processed_response)
            if (
                _processed_response is not None
                and (plan := _resume_plan_for(run_state)) is not None
            ):
                plan.retain_server_items(skipped_raw_item_ids)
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
        settle_input=remote_consumer.accepted if remote_consumer is not None else None,
        after_invocation_validation=after_invocation_validation,
        on_uncommitted_tool_error=(
            on_response_accepted
            if server_conversation_tracker is not None
            and not response_accepted
            and retry_deferred_input
            else None
        ),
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
    on_model_dispatch: Callable[[bool], None] | None = None,
    steer: asyncio.Future[None] | None = None,
    remote_consumer: RemoteConsumer | None = None,
    model: Model | None = None,
    input_history: list[RunItem] | None = None,
    renewal: _DeadlineRenewal | None = None,
) -> ModelResponse:
    """Call the model and return the raw response, handling retries and hooks."""
    public_agent = bindings.public_agent
    execution_agent = bindings.execution_agent
    live = steer is not None
    local_decisions = _local_decisions(
        input, input_history, server_conversation_tracker, live, renewal
    )
    filtered = await maybe_filter_model_input(
        agent=public_agent,
        run_config=run_config,
        context_wrapper=context_wrapper,
        input_items=input,
        system_instructions=system_prompt,
    )
    if model is None:
        model = _get_turn_model(execution_agent, run_config)
        tool_use_tracker.record_model(model)
    model_settings = get_model_settings(
        public_agent,
        run_config,
        model,
        prepared_overrides=bindings.model_settings_overrides,
        prompt=prompt_config,
        has_tools=bool(all_tools or handoffs),
    )
    model_settings = maybe_reset_tool_choice(public_agent, tool_use_tracker, model_settings)
    validate_run_settings(model_settings)

    filtered.input = _prepare_request_input(
        filtered.input,
        model_settings,
        server_conversation_tracker,
        check_handoffs=run_config.run_handoff_input_guardrails,
        guarded_handoff=check_input is not None,
    )

    def get_steer(settings: ModelSettings | None = None) -> asyncio.Future[None] | None:
        # Hooks and retries can change the request. Only narrow permission to interrupt.
        nonlocal steer
        steer = _steering_signal(
            steer,
            model,
            all_tools,
            filtered.input,
            server_conversation_tracker,
            settings if settings is not None else model_settings,
            prompt_config,
            remote_consumer,
        )
        return steer

    # Keep steerable input available until the runner accepts a response.
    defer_tracking = get_steer() is not None
    hooks_started = await _run_llm_start_hooks(
        hooks,
        public_agent,
        context_wrapper,
        filtered,
        steer=steer,
        remote_consumer=remote_consumer,
        get_steer=get_steer,
    )

    if check_input is not None:
        await check_input(filtered.input)

    if remote_consumer is not None:
        if not hooks_started:
            # A superseded plan cannot be revived after skipping its start hooks.
            _raise_if_stopped()
            raise _ModelSteered()
        await remote_consumer.watch(get_steer() is not None)
        _raise_if_stopped()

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
    filtered, protected_input = await _prepare_delivery(
        filtered,
        renewal,
        server_conversation_tracker,
        defer_tracking=defer_tracking,
        local_decisions=local_decisions,
    )

    async def rewind_model_request() -> None:
        if server_conversation_tracker is not None and not defer_tracking:
            items_to_rewind = session_items_to_rewind if session_items_to_rewind is not None else []
            await rewind_session_items(
                session,
                items_to_rewind,
                server_conversation_tracker,
                wrapper=context_wrapper,
            )
            server_conversation_tracker.rewind_input(filtered.input)

    compaction_input_digests = prepare_compaction_model_input(
        session, context_wrapper, filtered.input, model_settings
    )
    reported_usage: dict[int, Usage] = {}
    turn_steering = (
        _TurnSteering(
            get_steer if steer is not None else None,
            on_model_dispatch,
            remote_consumer=remote_consumer,
        )
        if live and (steer is not None or protected_input)
        else None
    )

    updated_effort: str | None = None

    model_call_started = False

    def start_model_call() -> None:
        nonlocal model_call_started
        if not model_call_started:
            model_call_started = True
            _notify_model_call_start()

    def get_model_response() -> Awaitable[ModelResponse]:
        nonlocal updated_effort
        items, settings = _prepare_model_attempt(
            model,
            filtered.input,
            model_settings,
            on_model_dispatch,
            turn_steering,
            server_conversation_tracker,
            protected_input,
            stream=False,
            start_model_call=start_model_call,
        )
        updated_effort = _request_effort(items, settings, server_conversation_tracker)
        trace_skill_delivery(
            filtered, include_sensitive_data=run_config.trace_include_sensitive_data
        )
        return model.get_response(
            system_instructions=filtered.instructions,
            input=items,
            model_settings=settings,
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
        record_failed_attempt_usage_on_error(context_wrapper.usage, reported_usage),
    ):
        new_response = await get_response_with_retry(
            turn_steering=turn_steering,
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
    if new_response._configuration_updates or (
        server_conversation_tracker and not conversation_id and new_response.response_id
    ):
        new_response._updated_effort = updated_effort
    if server_conversation_tracker is not None:
        # Retry helpers rewind sent-input tracking before replaying a failed request. Mark the
        # filtered input as delivered again once a retry succeeds so subsequent turns only send
        # new deltas.
        server_conversation_tracker.mark_input_as_sent(filtered.input)
        server_conversation_tracker.mark_input_as_accepted(filtered.input, new_response)
        server_conversation_tracker.track_server_items(new_response)

    record_compaction_model_response(
        session,
        context_wrapper,
        compaction_input_digests,
        new_response,
        reasoning_item_id_policy,
    )
    record_model_usage(context_wrapper.usage, new_response.usage)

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
