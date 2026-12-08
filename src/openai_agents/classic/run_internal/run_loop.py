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
from typing import Any, Generic as _Generic, TypeVar, cast
from uuid import uuid4

from openai.types.responses import (
    Response,
    ResponseCompletedEvent,
    ResponseOutputItemDoneEvent,
)
from openai.types.responses.response_output_item import ResponseOutputItem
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
from ..guardrail import (
    InputGuardrail as _InputGuardrail,
    InputGuardrailResult,
    OutputGuardrailResult,
)
from ..handoffs import Handoff
from ..items import (
    InputItem,
    ItemHelpers,
    ModelResponse,
    RunItem,
    ToolApprovalItem,
    TResponseInputItem,
    TResponseStreamEvent,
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
from ..models._response_terminal import (
    response_error_event_failure_error,
    response_terminal_failure_error,
)
from ..models._run_context import model_run_context, model_run_context_stream
from ..models.fake_id import normalize_response_id
from ..models.interface import Model as _Model
from ..result import RunResultStreaming, _NonstreamRunResult
from ..run_config import ModelInputData as _ModelInputData, ReasoningItemIdPolicy, RunConfig
from ..run_context import AgentHookContext, RunContextWrapper, TContext
from ..run_error_handlers import RunErrorHandlers
from ..run_state import RunState
from ..sandbox.runtime import SandboxRuntime
from ..stream_events import (
    AgentUpdatedStreamEvent,
    RawResponsesStreamEvent,
)
from ..tool import (
    ProgrammaticToolCallingTool,
    Tool,
    dispose_resolved_computers,
)
from ..tool_guardrails import ToolInputGuardrailResult, ToolOutputGuardrailResult
from ..tracing import Span, SpanError, agent_span, get_current_trace, task_span, turn_span
from ..tracing.config import include_task_and_turn_spans
from ..tracing.context import create_trace_for_run as _create_trace_for_run
from ..tracing.model_tracing import get_model_tracing_impl
from ..tracing.span_data import AgentSpanData, TaskSpanData
from ..usage import (
    Usage,
    _extract_raw_usage_snapshot,
    _requests_for_response_without_usage,
    _response_usage_to_usage,
)
from ..util import _coro, _error_tracing
from ..util._asyncio_tasks import _consume_future_exception, gather_with_cancel
from .agent_bindings import AgentBindings, bind_public_agent
from .agent_runner_helpers import (
    apply_resumed_conversation_settings,
    attach_usage_to_span,
    get_unsent_tool_call_ids_for_interrupted_state,
    reject_unrecoverable_terminal_state,
    resolve_processed_response as _resolve_processed_response,
    resolve_trace_settings as _resolve_trace_settings,
    snapshot_usage,
    usage_delta,
    validate_output_guardrails_with_server_managed_conversation,
)
from .agent_tool_configuration import guard_agent_tool_configuration
from .approvals import approvals_from_step
from .blocked_output import (
    OUTPUT_GUARDRAIL_BLOCKED_TOOL_OUTPUT,
    _current_response_boundary,
    _final_turn_items_for_persistence,
    _has_output_guardrails,
    _is_terminal_tool_output_response,
    _resolve_output_guardrail_blocked_message,
    _retained_items_for_blocked_response,
    _sanitize_blocked_output_guardrail_results,
    _should_defer_interrupted_session_items,
    _TurnBoundary,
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
    _cancel_on_input_rejection,
    input_guardrail_tripwire_triggered_for_stream,
    run_input_guardrails,
    run_input_guardrails_with_queue,
    run_output_guardrails,
    run_single_input_guardrail,
    run_single_output_guardrail,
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
    commit_server_pending_input,
    defer_interrupted_session_write,
    discard_held_current_response,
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


def _prepare_turn_input_items(
    caller_input: str | list[TResponseInputItem],
    generated_items: list[RunItem],
    reasoning_item_id_policy: ReasoningItemIdPolicy | None,
) -> list[TResponseInputItem]:
    caller_items = ItemHelpers.input_to_new_input_list(caller_input)
    continuation_items = run_items_to_input_items(generated_items, reasoning_item_id_policy)
    return prepare_model_input_items(caller_items, continuation_items)


def _complete_stream_interruption(
    streamed_result: RunResultStreaming,
    *,
    interruptions: list[ToolApprovalItem],
    processed_response: ProcessedResponse | None,
) -> None:
    if processed_response is not None:
        processed_response.tool_output_guardrail_result_start = None
    streamed_result.interruptions = interruptions
    streamed_result._last_processed_response = processed_response
    streamed_result.is_complete = True
    streamed_result._event_queue.put_nowait(QueueCompleteSentinel())


async def _wait_for_streamed_turn_events_and_stop_if_cancelled(
    streamed_result: RunResultStreaming,
) -> bool:
    """Let consumers process the completed turn before starting another one."""
    await streamed_result._wait_for_turn_event_consumption()
    if streamed_result._cancel_mode != "after_turn":
        return False

    streamed_result.is_complete = True
    streamed_result._event_queue.put_nowait(QueueCompleteSentinel())
    return True


def _publish_streamed_result_agent(
    streamed_result: RunResultStreaming,
    agent: Agent[Any],
) -> None:
    """Publish an agent transition before cancellation can complete the streamed run."""
    streamed_result.current_agent = agent
    streamed_result._current_agent_output_schema = get_output_schema(agent)


@_dc.dataclass(frozen=True)
class _ResumedHistory:
    """Saved output order and the views to expose after a successful guarded retry."""

    previous: tuple[RunItem, ...]
    generated: list[RunItem]
    session: list[RunItem]
    guardrail_start: int | None
    retry_output: bool


@_dc.dataclass(frozen=True)
class _RunHistory:
    """Publish one step to the caller, the resumable checkpoint, and the session.

    A stream can expose provisional items. Keep accepted verdicts separately until
    the response can be published or safely discarded.
    """

    session: Session | None
    tracker: OpenAIServerConversationTracker | None
    result: RunResultStreaming
    state: RunState[Any]
    accepted_inputs: list[ToolInputGuardrailResult]
    accepted_outputs: list[ToolOutputGuardrailResult]

    def publish_held_guardrails(self, resumed: _ResumedHistory) -> None:
        if resumed.guardrail_start is not None:
            self.result.tool_output_guardrail_results.extend(
                self.accepted_outputs[resumed.guardrail_start :]
            )

    def record_guardrails(self, turn: SingleStepResult, *, publish_outputs: bool = True) -> None:
        result = self.result
        result.tool_input_guardrail_results = (
            result.tool_input_guardrail_results + turn.tool_input_guardrail_results
        )
        if publish_outputs:
            result.tool_output_guardrail_results = (
                result.tool_output_guardrail_results + turn.tool_output_guardrail_results
            )
        if isinstance(turn.next_step, NextStepRunAgain | NextStepHandoff):
            self.accepted_inputs.extend(turn.tool_input_guardrail_results)
            self.accepted_outputs.extend(turn.tool_output_guardrail_results)

    def checkpoint(self, current_turn: int, *, partial: bool = False) -> None:
        result, state = self.result, self.state
        state._generated_items = list(result._model_input_items)
        state._session_items = list(result.new_items)
        state._model_responses = list(result.raw_responses)
        # A completed sibling must remain observable even when another tool failed.
        if partial:
            state._tool_input_guardrail_results = list(result.tool_input_guardrail_results)
            state._tool_output_guardrail_results = list(result.tool_output_guardrail_results)
        else:
            state._tool_input_guardrail_results = list(self.accepted_inputs)
            state._tool_output_guardrail_results = list(self.accepted_outputs)
        state._current_turn = current_turn

    def _bind_history(
        self, turn: SingleStepResult, previous_input: str | list[TResponseInputItem]
    ) -> None:
        if turn.nested_history_owned_items is None:
            return
        refs = reconcile_nested_history_owned_session_item_refs(
            self.result.new_items,
            self.result._nested_history_owned_session_item_refs,
            previous_input,
            turn.original_input,
            turn.nested_history_owned_items,
        )
        self.result._nested_history_owned_session_item_refs = refs
        self.state._nested_history_owned_session_item_refs = list(refs)

    def publish(self, turn: SingleStepResult, *, admission_turn: int | None) -> list[RunItem]:
        """Append a new response, keeping filtered model input separate from session history."""
        result, state = self.result, self.state
        result.raw_responses = result.raw_responses + [turn.model_response]
        self.record_guardrails(turn)
        previous = result.input
        result.input = turn.original_input
        if isinstance(turn.next_step, NextStepHandoff):
            result._original_input = copy_input_items(turn.original_input)
            state._original_input = copy_input_items(turn.original_input)
        result._model_input_items = turn.pre_step_items + turn.new_step_items
        items = session_items_for_turn(turn)
        result.new_items.extend(items)
        if admission_turn is not None:
            state._generated_items = list(result._model_input_items)
            state._session_items = list(result.new_items)
            state._model_responses = list(result.raw_responses)
            state._last_processed_response = turn.processed_response
            state._current_turn = admission_turn
            state._mark_generated_items_merged_with_last_processed()
        self._bind_history(turn, previous)
        result._replay_from_model_input_items = list(result._model_input_items) != list(
            result.new_items
        )
        return items

    def publish_resume(self, turn: SingleStepResult, resumed: _ResumedHistory) -> None:
        """Replace the interrupted response without publishing approval anchors twice."""
        result, state = self.result, self.state
        previous = result.input
        result.input = turn.original_input
        result._original_input = copy_input_items(turn.original_input)
        result.new_items = resumed.session
        # Only a batch keeps these private until return. A stream needs its own working list.
        result._model_input_items = (
            resumed.generated
            if isinstance(result, _NonstreamRunResult)
            else list(resumed.generated)
        )
        self._bind_history(turn, previous)
        result._replay_from_model_input_items = resumed.generated != result.new_items
        update_run_state_after_resume(
            state,
            turn_result=turn,
            generated_items=resumed.generated,
            session_items=result.new_items,
        )
        state._current_turn_persisted_item_count = result._current_turn_persisted_item_count

    async def can_save(self) -> bool:
        if self.session is None or self.tracker is not None:
            return False
        return await input_guardrail_tripwire_triggered_for_stream(self.result) is False

    async def save_batch_input(self, store: bool | None) -> None:
        # A batch caller can observe this append even if the first guardrail or turn limit
        # stops the run. Keep the saved items for conversation-lock retries.
        items = self.result._original_input_for_persistence
        if not items or self.session is None or self.result._stream_input_persisted:
            return
        await save_result_to_session(
            self.session,
            list(items),
            [],
            self.state,
            store=store,
            wrapper=self.result.context_wrapper,
        )
        self.result._stream_input_persisted = True

    async def save_turn(
        self,
        items: list[RunItem],
        response_id: str | None,
        store: bool | None,
        *,
        update_count: bool = True,
    ) -> None:
        if not await self.can_save():
            return
        await save_result_to_session(
            self.session,
            [],
            list(items),
            self.state,
            response_id=response_id,
            store=store,
            wrapper=self.result.context_wrapper,
            resumed_write_state=(
                self.state
                if not update_count and isinstance(self.state._current_step, NextStepRunAgain)
                else None
            ),
        )
        if update_count:
            self.result._current_turn_persisted_item_count = (
                self.state._current_turn_persisted_item_count
            )

    async def save_resumed_turn(
        self,
        turn: SingleStepResult,
        items: list[RunItem],
        previous: tuple[RunItem, ...],
        store: bool | None,
        *,
        defer: bool = False,
    ) -> None:
        if self.session is not None and not await self.can_save():
            take_held_session_write(self.state)
            return
        count = await persist_resumed_turn(
            run_state=self.state,
            session=self.session,
            items=items,
            defer_settlement=defer,
            handoff_input_filtered=turn.handoff_input_filtered,
            filtered_context_items=turn.pre_step_items,
            current_response_items=previous,
            persisted_count=self.result._current_turn_persisted_item_count,
            response_id=turn.model_response.response_id,
            reasoning_item_id_policy=self.result._reasoning_item_id_policy,
            store=store,
            wrapper=self.result.context_wrapper,
        )
        self.set_persisted_count(count)

    async def save_resumed_output(
        self, items: list[RunItem], response_id: str | None, store: bool | None
    ) -> None:
        if not await self.can_save():
            if self.session is not None:
                # An input trip drops the held batch. A detached run keeps it for reattachment.
                take_held_session_write(self.state)
            return
        # Retries can finish from checkpointed tool outputs without producing new items.
        # Settle any earlier held history together with the new turn.
        count = await save_resumed_turn_items(
            run_state=self.state,
            session=self.session,
            items=items,
            claim_held=True,
            persisted_count=self.result._current_turn_persisted_item_count,
            response_id=response_id,
            reasoning_item_id_policy=self.result._reasoning_item_id_policy,
            store=store,
            wrapper=self.result.context_wrapper,
        )
        self.set_persisted_count(count)

    def set_persisted_count(self, count: int) -> None:
        self.result._current_turn_persisted_item_count = count
        self.state._current_turn_persisted_item_count = count

    async def save_max_turns_output(
        self, items: list[RunItem], response_id: str | None, store: bool | None
    ) -> None:
        if not await self.can_save():
            return
        saved = await save_result_to_session(
            self.session,
            [],
            list(items),
            None,
            response_id=response_id,
            reasoning_item_id_policy=self.result._reasoning_item_id_policy,
            store=store,
            wrapper=self.result.context_wrapper,
        )
        self.result._current_turn_persisted_item_count += saved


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
    checks = run_output_guardrails(
        agent.output_guardrails + (run_config.output_guardrails or []),
        agent,
        output,
        context_wrapper,
        completed_results,
    )
    try:
        if isinstance(streamed_result, _NonstreamRunResult):
            return await checks
        streamed_result._output_guardrails_task = asyncio.create_task(checks)
        return cast(list[Any], await streamed_result._output_guardrails_task)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        # Publish at a single boundary so no failure path can omit results that already
        # finished. A guardrail raising a non-tripwire error reports the same completed
        # results a tripwire does.
        if not isinstance(streamed_result, _NonstreamRunResult) and not isinstance(
            exc, OutputGuardrailTripwireTriggered
        ):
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
    owner_starts: _TurnBoundary,
    response_id: str | None,
    store_setting: bool | None,
    on_persisted_after_guardrails: Callable[[bool], None] | None = None,
    stream_items_after_guardrails: bool = False,
    retry_on_guardrail_error: bool = False,
) -> None:
    output_guardrail_result_start = len(streamed_result.output_guardrail_results)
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
                    streamed_result.is_complete = True
                    streamed_result._event_queue.put_nowait(QueueCompleteSentinel())
                    return
                raise safe_error from None
        raise
    except asyncio.CancelledError:
        if isinstance(
            streamed_result, _NonstreamRunResult
        ) and not _is_terminal_tool_output_response(
            items,
            processed_response,
            streamed_result._state,
        ):
            final_turn_items = _final_turn_items_for_persistence(
                items,
                processed_response,
                streamed_result._state,
                agent,
                run_config,
            )
            await save_items(final_turn_items, response_id, store_setting)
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
                streamed_result._state,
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
                    streamed_result.is_complete = True
                    streamed_result._event_queue.put_nowait(QueueCompleteSentinel())
                    return
                if isinstance(safe_persistence_error, asyncio.CancelledError):
                    return
                redacted_persistence_error = safe_persistence_error
            if (
                isinstance(persistence_error, asyncio.CancelledError)
                and streamed_result._cancel_mode != "immediate"
            ):
                streamed_result._stored_exception = persistence_error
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
        streamed_result._state,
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
            streamed_result.is_complete = True
            streamed_result._event_queue.put_nowait(QueueCompleteSentinel())
            return
    # The append and any post-append maintenance both succeeded, so the turn is durable and the
    # state is open again.
    if streamed_result._state is not None:
        streamed_result._state._terminal_unrecoverable = False

    if stream_items_after_guardrails and not isinstance(streamed_result, _NonstreamRunResult):
        stream_step_items_to_queue(items, streamed_result._event_queue)
    streamed_result.final_output = output
    if on_persisted_after_guardrails is not None:
        on_persisted_after_guardrails(True)
    streamed_result.is_complete = True

    streamed_result._event_queue.put_nowait(QueueCompleteSentinel())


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


def _sandbox_memory_input(
    *,
    memory_input_items_for_persistence: list[TResponseInputItem] | None,
    original_user_input: str | list[TResponseInputItem] | None,
    original_input: str | list[TResponseInputItem],
) -> str | list[TResponseInputItem]:
    if memory_input_items_for_persistence is not None:
        return list(memory_input_items_for_persistence)
    if original_user_input is not None:
        return copy_input_items(original_user_input)
    return copy_input_items(original_input)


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
    sandbox_runtime: SandboxRuntime[TContext] | None = None,
):
    """Run the streaming loop for a run result."""
    result = streamed_result
    tracker = AgentToolUseTracker()
    span: Span[AgentSpanData] | None = None
    conversation: OpenAIServerConversationTracker | None = None
    agent = starting_agent
    # Batch runs drive this loop inline and publish results only after successful completion.
    streaming = not isinstance(result, _NonstreamRunResult)

    # A resumed batch keeps earlier verdicts for reporting, but only the current
    # attempt can block a handoff or discard a completed tool's output.
    attempt_start = 0 if streaming else len(result.input_guardrail_results)

    def first_input_tripwire(start: int = attempt_start) -> InputGuardrailResult | None:
        for verdict in result.input_guardrail_results[start:]:
            if verdict.output.tripwire_triggered:
                return verdict
        return None

    async def check_input(
        agent: Agent[TContext],
        guardrails: list[_InputGuardrail[TContext]],
        items: str | list[TResponseInputItem],
        span: Span[Any] | None,
    ) -> None:
        if streaming:
            await run_input_guardrails_with_queue(
                agent,
                guardrails,
                items,
                context_wrapper,
                result,
                span,
            )
            return
        try:
            await run_input_guardrails(
                agent,
                guardrails,
                items,
                context_wrapper,
                result.input_guardrail_results,
            )
        except InputGuardrailTripwireTriggered as error:
            result._triggered_input_guardrail_result = error.guardrail_result

    if result.trace is not None and streaming:
        result.trace.start(mark_as_current=True)
    if run_state is not None and streaming:
        current_trace = get_current_trace()
        run_state.set_trace(current_trace if current_trace is not None else result.trace)
        result._trace_state = run_state._trace_state

    if streaming and is_resumed_state and run_state is not None:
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
    task_scope: Span[TaskSpanData] | None = (
        task_span(name=trace_workflow_name) if use_task_and_turn_spans and streaming else None
    )
    if task_scope is not None:
        task_scope.start(mark_as_current=True)
    task_usage = snapshot_usage(context_wrapper.usage)
    run_error: BaseException | None = None

    def finish_tracing() -> None:
        if task_scope is not None:
            attach_usage_to_span(
                task_scope,
                usage_delta(task_usage, context_wrapper.usage),
            )
            task_scope.finish(reset_current=True)
        if result.trace is not None:
            result.trace.finish(reset_current=True)

        if not result.is_complete:
            result.is_complete = True
            result._event_queue.put_nowait(QueueCompleteSentinel())

    try:
        state = (
            run_state
            if run_state is not None
            else RunState(
                context=context_wrapper,
                original_input=copy_input_items(starting_input),
                conversation_id=conversation_id,
                previous_response_id=previous_response_id,
                auto_previous_response_id=auto_previous_response_id,
                starting_agent=starting_agent,
                max_turns=max_turns,
            )
        )
        policy = (
            run_config.reasoning_item_id_policy
            if run_config.reasoning_item_id_policy is not None
            else state._reasoning_item_id_policy
        )
        state._reasoning_item_id_policy = result._reasoning_item_id_policy = policy
        if is_resumed_state and run_state is not None:
            reject_unrecoverable_terminal_state(state)
            await resume_pending_session_write(state, session, wrapper=context_wrapper)
            result._current_turn_persisted_item_count = state._current_turn_persisted_item_count
        conversation = (
            OpenAIServerConversationTracker(
                conversation_id=conversation_id,
                previous_response_id=previous_response_id,
                auto_previous_response_id=auto_previous_response_id,
                reasoning_item_id_policy=policy,
            )
            if conversation_id is not None
            or previous_response_id is not None
            or auto_previous_response_id
            else None
        )
        if run_state is None or result._state is None:
            result._state = state
        result._model_input_items = list(state._generated_items)
        result._nested_history_owned_session_item_refs = list(
            state._nested_history_owned_session_item_refs
        )
        result._replay_from_model_input_items = state._generated_items != state._session_items
        result._conversation_id = conversation_id
        result._previous_response_id = previous_response_id
        result._auto_previous_response_id = auto_previous_response_id
        if streaming:
            state._conversation_id = conversation_id
            state._previous_response_id = previous_response_id
            state._auto_previous_response_id = auto_previous_response_id
        resolver = PromptCacheKeyResolver.from_run_state(run_state=state)
        agent = state._current_agent if state._current_agent is not None else starting_agent
        _validate_resumed_session_output_guardrail_safety(
            agent=agent,
            run_config=run_config,
            session=session,
            run_state=state if is_resumed_state else None,
        )
        if session is None:
            result._current_turn_persisted_item_count = state._current_turn_persisted_item_count
        history = _RunHistory(
            session,
            conversation,
            result,
            state,
            list(state._tool_input_guardrail_results),
            list(state._tool_output_guardrail_results),
        )
        hydrate_tool_use_tracker(tracker, state, starting_agent)
        if is_resumed_state and conversation is not None:
            loaded_items = None
            if session is not None:
                try:
                    loaded_items = await _session_get_items(session, wrapper=context_wrapper)
                except Exception:
                    pass
            conversation.hydrate_from_state(
                original_input=state._original_input,
                generated_items=state._generated_items,
                model_responses=state._model_responses,
                session_items=loaded_items,
                unsent_tool_call_ids=get_unsent_tool_call_ids_for_interrupted_state(state),
            )
        if streaming:
            result._event_queue.put_nowait(AgentUpdatedStreamEvent(new_agent=agent))
        if is_resumed_state:
            prepared = normalize_resumed_input(starting_input)
            prepared, state._nested_history_owned_session_item_refs = (
                reconcile_nested_history_owned_input_after_rewrite(
                    starting_input, prepared, state._nested_history_owned_session_item_refs
                )
            )
            state._original_input = copy_input_items(prepared)
            result._nested_history_owned_session_item_refs = list(
                state._nested_history_owned_session_item_refs
            )
            result._original_input_for_persistence = []
            result._stream_input_persisted = True
        else:
            prepared, snapshot = await prepare_input_with_session(
                starting_input,
                session,
                run_config.session_input_callback,
                run_config.session_settings,
                include_history_in_prepared_input=conversation is None,
                preserve_dropped_new_items=True,
                reasoning_item_id_policy=policy,
                wrapper=context_wrapper,
            )
            result._original_input = copy_input_items(prepared)
            if conversation is not None:
                result._original_input_for_persistence = []
                result._stream_input_persisted = True
            else:
                result._original_input_for_persistence = snapshot
        result.input = prepared
        if isinstance(result, _NonstreamRunResult):
            result._memory_input = _sandbox_memory_input(
                memory_input_items_for_persistence=(
                    result._original_input_for_persistence
                    if session is not None and conversation is None
                    else None
                ),
                original_user_input=starting_input,
                original_input=prepared,
            )
            if not run_config.tracing_disabled:
                workflow_name, trace_id, group_id, metadata, tracing = _resolve_trace_settings(
                    run_state=state,
                    run_config=run_config,
                )
                result.trace = _create_trace_for_run(
                    workflow_name=workflow_name,
                    trace_id=trace_id,
                    group_id=group_id,
                    metadata=metadata,
                    tracing=tracing,
                    disabled=False,
                    trace_state=state._trace_state,
                    reattach_resumed_trace=is_resumed_state,
                )
            if result.trace is not None:
                result.trace.start(mark_as_current=True)
            state.set_trace(get_current_trace())
            result._trace_state = state._trace_state
            if use_task_and_turn_spans:
                task_scope = task_span(name=trace_workflow_name)
                task_scope.start(mark_as_current=True)
            if sandbox_runtime is not None:
                sandbox_runtime.assert_agent_supported(agent)

        if not streaming and not (sandbox_runtime and sandbox_runtime.enabled):
            await history.save_batch_input(
                agent.model_settings.resolve(run_config.model_settings).store
            )
    except BaseException:
        # No turn has started. Leave caller-owned state and resources untouched.
        finish_tracing()
        raise

    start_hooks = True
    resumed = is_resumed_state and isinstance(state._current_step, NextStepInterruption)
    pending_server_items: list[RunItem] | None = None
    admissions: list[InputItem] = []

    def snapshot_tools() -> None:
        root = state._starting_agent
        result._tool_use_tracker_snapshot = serialize_tool_use_tracker(
            tracker, starting_agent=root if root is not None else starting_agent
        )

    def accept_response(
        model_response: ModelResponse, processed_response: ProcessedResponse | None
    ) -> bool:
        if conversation is None or not admissions:
            return False
        return commit_server_pending_input(
            run_state=state,
            tracker=conversation,
            admission_items=admissions,
            generated_items=result._model_input_items,
            session_items=result.new_items,
            model_response=model_response,
            processed_response=processed_response,
            current_turn=result.current_turn,
        )

    def hooks_started() -> None:
        step = state._current_step
        if isinstance(step, NextStepInterruption) and step.response_accepted:
            step.llm_end_hooks_started = True

    async def check_initial_input(
        items: str | list[TResponseInputItem],
        guardrails: list[_InputGuardrail[TContext]],
        span: Span[Any] | None,
        *,
        start: int = 0,
    ) -> None:
        """Stop before side effects and persist the input that tripped a blocking guardrail."""
        await check_input(
            starting_agent,
            guardrails,
            ItemHelpers.input_to_new_input_list(items) if streaming else copy_input_items(items),
            span,
        )
        tripwire = first_input_tripwire(start)
        if tripwire is not None:
            result._event_queue.put_nowait(QueueCompleteSentinel())
            if not result._stream_input_persisted:
                await persist_session_items_for_guardrail_trip(
                    session,
                    conversation,
                    result._original_input_for_persistence,
                    starting_input,
                    state,
                    store=agent.model_settings.resolve(run_config.model_settings).store,
                    wrapper=context_wrapper,
                )
            raise InputGuardrailTripwireTriggered(tripwire)

    async def handle_turn_limit(max_turns: int, span: Span[AgentSpanData]) -> None:
        """Settle the handler's response independently of the last model turn."""
        # A handler response is a new batch, not part of the prior interrupted turn.
        result._current_turn_persisted_item_count = 0
        if streaming:
            state._current_turn_persisted_item_count = 0
        _error_tracing.attach_error_to_span(
            span, SpanError(message="Max turns exceeded", data={"max_turns": max_turns})
        )
        limit_error = MaxTurnsExceeded(f"Max turns ({max_turns}) exceeded")
        result._max_turns_handled = bool(
            error_handlers and error_handlers.get("max_turns") is not None
        )
        handled = await resolve_run_error_handler_result(
            error_handlers=error_handlers,
            error_kind="max_turns",
            error=limit_error,
            context_wrapper=context_wrapper,
            run_data=build_run_error_data(
                input=result.input,
                new_items=result.new_items,
                raw_responses=result.raw_responses,
                last_agent=agent,
                reasoning_item_id_policy=policy,
            ),
        )
        if handled is None:
            if not streaming:
                raise limit_error
            # Let the consumer select a tripped input guardrail before the turn limit.
            result._max_turns_handled = False
            result._event_queue.put_nowait(QueueCompleteSentinel())
            return
        if streaming:
            await _persist_stream_input_if_needed(
                streamed_result=result,
                session=session,
                server_conversation_tracker=conversation,
                context_wrapper=context_wrapper,
            )
            output = validate_handler_final_output(agent, handled.final_output)
            item = create_message_output_item(agent, format_final_output_text(agent, output))
            store = agent.model_settings.resolve(run_config.model_settings).store
            await run_final_output_hooks(agent, hooks, context_wrapper, output)
            include = handled.include_in_history

            def publish_handler(emit: bool) -> None:
                if not include:
                    return
                result._model_input_items.append(item)
                result.new_items.append(item)
                if not is_resumed_state:
                    state._generated_items = list(result._model_input_items)
                    state._clear_generated_items_last_processed_marker()
                    state._session_items = list(result.new_items)
                if emit:
                    stream_step_items_to_queue([item], result._event_queue)

            await _finalize_streamed_final_output(
                streamed_result=result,
                agent=agent,
                run_config=run_config,
                output=output,
                context_wrapper=context_wrapper,
                save_items=history.save_max_turns_output,
                items=[item] if include else [],
                model_response=None,
                processed_response=None,
                owner_starts=_TurnBoundary.capture(state, result),
                response_id=None,
                store_setting=store,
                on_persisted_after_guardrails=publish_handler,
            )
            if result._stored_exception is not None:
                return
            result._max_turns_handled = True
            take_held_session_write(state)
            if not is_resumed_state:
                state._current_turn = max_turns
                state._current_step = None
        else:

            async def save_handler(items: list[RunItem]) -> None:
                if items:
                    await history.save_max_turns_output(
                        items, None, agent.model_settings.resolve(run_config.model_settings).store
                    )
                    result._model_input_items.extend(items)
                    result.new_items.extend(items)

            output, handler_item = await finalize_max_turns_handler_output(
                agent=agent,
                hooks=hooks,
                run_config=run_config,
                output=handled.final_output,
                context_wrapper=context_wrapper,
                output_guardrail_results=result.output_guardrail_results,
                save_items_after_guardrails=save_handler,
                include_in_history=handled.include_in_history,
                run_state=state,
            )
            if handled.include_in_history:
                state._terminal_unrecoverable = True
                await save_handler([handler_item])
                state._terminal_unrecoverable = False
            result.final_output = output
        result.current_turn = max_turns

    async def preserve_completed_tools(
        error: BaseException, partial_result: SingleStepResult
    ) -> None:
        """Keep completed side effects on an accepted input without replacing the error."""
        task = result._input_guardrails_task
        if task is not None:
            if not task.done():
                # A late verdict must not replace the tool error.
                result._tool_error_selected = True
                try:
                    await input_guardrail_tripwire_triggered_for_stream(
                        result, ignore_cancelled=True
                    )
                except Exception:
                    pass
            if not task.done() or task.cancelled() or task.exception() is not None:
                return
        if first_input_tripwire() is not None:
            return
        items = partial_result.new_step_items
        result._model_input_items.extend(items)
        result.new_items.extend(items)
        result.raw_responses.append(partial_result.model_response)
        history.record_guardrails(partial_result)
        snapshot_tools()
        history.checkpoint(result.current_turn, partial=True)
        state._current_step = NextStepRunAgain()
        state.set_tool_use_tracker_snapshot(result._tool_use_tracker_snapshot)
        if streaming:
            # Do not publish the same model-provided output a second time.
            stream_step_items_to_queue(
                [
                    i
                    for i in items
                    if i.type == "tool_call_output_item"
                    and _stream_event_item_occurrence_key(i) is None
                ],
                result._event_queue,
            )
        _mark_error_to_drain_stream_events(error)
        try:
            await history.save_turn(
                items,
                partial_result.model_response.response_id,
                agent.model_settings.resolve(run_config.model_settings).store,
                update_count=False,
            )
        except Exception:
            logger.warning("Failed to save completed tools after a tool error")

    async def resume_turn(
        bindings: AgentBindings[TContext],
    ) -> tuple[SingleStepResult, list[RunItem], _ResumedHistory, _TurnBoundary, bool | None]:
        """Finish a response the model already returned without spending another turn."""
        if not state._model_responses:
            raise UserError("No model response found in previous state")
        if state._last_processed_response is None:
            if (
                isinstance(state._current_step, NextStepInterruption)
                and state._current_step.response_accepted
            ):
                raise UserError(
                    "An accepted model response could not be processed; "
                    "start a new run instead of retrying it"
                )
            raise UserError("No processed response found in previous state")
        response_boundary = _current_response_boundary((), state._last_processed_response, state)
        for item in response_boundary.items:
            ensure_nested_history_run_item_occurrence_key(item)
        guard_start = state._last_processed_response.tool_output_guardrail_result_start
        boundary = _TurnBoundary.capture(state, result, response_boundary, guard_start)
        prior_items = list(state._session_items)
        try:
            turn = await resolve_interrupted_turn(
                agent_span=span,
                bindings=bindings,
                original_input=state._original_input,
                original_pre_step_items=state._generated_items,
                new_response=state._model_responses[-1],
                processed_response=state._last_processed_response,
                hooks=hooks,
                context_wrapper=context_wrapper,
                run_config=run_config,
                server_manages_conversation=conversation is not None,
                run_state=state,
                error_handlers=error_handlers,
            )
        except (Exception, asyncio.CancelledError) as error:
            result._model_input_items = list(state._generated_items)
            result._last_processed_response = state._last_processed_response
            if not _is_error_data_redacted(error):
                result.new_items = resumed_failure_items(state, agent, run_config)
                result.tool_input_guardrail_results = list(state._tool_input_guardrail_results)
                result.tool_output_guardrail_results = list(state._tool_output_guardrail_results)[
                    : state._last_processed_response.tool_output_guardrail_result_start
                ]
            result._replay_from_model_input_items = result._model_input_items != result.new_items
            raise
        tracker.record_processed_response(agent, state._last_processed_response)
        snapshot_tools()
        generated, session_items, turn_items = resumed_turn_items(turn, prior_items, state)
        terminal = isinstance(turn.next_step, NextStepFinalOutput)
        resumed_view = _ResumedHistory(
            response_boundary.items,
            generated,
            session_items,
            guard_start,
            terminal and turn.has_recovered_tool_outputs,
        )
        if resumed_view.retry_output:
            result._model_input_items = list(state._generated_items)
            result._replay_from_model_input_items = result._model_input_items != result.new_items
        else:
            history.publish_resume(turn, resumed_view)
        if not terminal:
            history.publish_held_guardrails(resumed_view)
            if streaming:
                stream_step_items_to_queue(list(turn_items), result._event_queue)
        store = resumed_response_store(
            state,
            turn.model_response.response_id,
            agent.model_settings.resolve(run_config.model_settings).store,
        )
        history.record_guardrails(turn, publish_outputs=not terminal)
        return turn, turn_items, resumed_view, boundary, store

    try:
        while True:
            validate_output_guardrails_with_server_managed_conversation(
                agent,
                run_config,
                conversation_id=conversation_id,
                previous_response_id=previous_response_id,
                auto_previous_response_id=auto_previous_response_id,
            )
            resumed_view: _ResumedHistory | None = None
            if is_resumed_state and not streaming:
                state._conversation_id = conversation_id
                state._previous_response_id = previous_response_id
                state._auto_previous_response_id = auto_previous_response_id
            guards = (
                starting_agent.input_guardrails + (run_config.input_guardrails or [])
                if result.current_turn == 0 and not is_resumed_state
                else []
            )
            blocking = [g for g in guards if not g.run_in_parallel]
            parallel = [g for g in guards if g.run_in_parallel]
            prepared_input = copy_input_items(result.input)
            if sandbox_runtime is None:
                bindings = bind_public_agent(agent)
            else:
                if sandbox_runtime.enabled and blocking:
                    await check_initial_input(
                        prepared_input, blocking, None, start=len(result.input_guardrail_results)
                    )
                    blocking = []
                before = copy_input_items(prepared_input)
                sandbox = await sandbox_runtime.prepare_agent(
                    current_agent=agent,
                    current_input=prepared_input,
                    context_wrapper=context_wrapper,
                    is_resumed_state=is_resumed_state,
                )
                bindings = sandbox.bindings
                result.input, refs = reconcile_nested_history_owned_input_after_rewrite(
                    before, sandbox.input, result._nested_history_owned_session_item_refs
                )
                result._nested_history_owned_session_item_refs = refs
                prepared_input = result.input
                result._original_input = copy_input_items(prepared_input)
                state._original_input = copy_input_items(prepared_input)
                state._nested_history_owned_session_item_refs = list(refs)
                sandbox_runtime.apply_result_metadata(result)
                if not streaming and sandbox_runtime.enabled:
                    await history.save_batch_input(
                        agent.model_settings.resolve(run_config.model_settings).store
                    )
            if span is None:
                schema = get_output_schema(bindings.execution_agent)
                span = agent_span(
                    name=agent.name,
                    handoffs=[],
                    tools=[],
                    output_type=schema.name() if schema is not None else "str",
                )
                span.start(mark_as_current=True)
            if not streaming:
                is_resumed_state = False
            if resumed:
                turn, turn_items, resumed_view, boundary, store = await resume_turn(bindings)
                resumed = False
            else:
                if result._cancel_mode == "after_turn":
                    result.is_complete = True
                    result._event_queue.put_nowait(QueueCompleteSentinel())
                    break
                if result.is_complete:
                    break
                if state._current_step is None and (not streaming or state._pending_input):
                    state._current_step = NextStepRunAgain()
                if state._pending_input:
                    previous_count = len(result.input_guardrail_results)
                    try:
                        await check_input(
                            agent,
                            agent.input_guardrails + (run_config.input_guardrails or []),
                            state.pending_input,
                            span,
                        )
                    finally:
                        state._input_guardrail_results = list(result.input_guardrail_results)
                    if (trip := first_input_tripwire(previous_count)) is not None:
                        raise InputGuardrailTripwireTriggered(trip)
                    additions = await admit_pending_input(
                        run_state=state,
                        agent=agent,
                        session=session,
                        server_conversation_tracker=conversation,
                        store=agent.model_settings.resolve(run_config.model_settings).store,
                        wrapper=context_wrapper,
                    )
                    result._model_input_items.extend(additions)
                    result.new_items.extend(additions)
                    if pending_server_items is not None:
                        pending_server_items.extend(additions)
                    admissions = [item for item in additions if isinstance(item, InputItem)]
                    if not state._pending_input:
                        state._generated_items = list(result._model_input_items)
                        state._session_items = list(result.new_items)
                result.current_turn += 1
                if max_turns is not None and result.current_turn > max_turns:
                    await handle_turn_limit(max_turns, span)
                    break
                history.set_persisted_count(0)
                if blocking:
                    await check_initial_input(prepared_input, blocking, span)
                if streaming and parallel:
                    result._input_guardrails_task = asyncio.create_task(
                        run_input_guardrails_with_queue(
                            starting_agent,
                            parallel,
                            ItemHelpers.input_to_new_input_list(prepared_input),
                            context_wrapper,
                            result,
                            span,
                        )
                    )
                if _has_output_guardrails(agent, run_config):
                    history.checkpoint(result.current_turn)
                boundary = _TurnBoundary.capture(state, result)
                logger.debug("Starting turn %s, current_agent=%s", result.current_turn, agent.name)
                operation = (
                    run_single_turn_streamed
                    if streaming
                    else partial(_run_nonstream_turn, parallel_guardrails=parallel)
                )
                turn_usage = snapshot_usage(context_wrapper.usage)
                turn_scope = (
                    turn_span(turn=result.current_turn, agent_name=agent.name)
                    if task_scope is not None
                    else None
                )
                if turn_scope is not None:
                    turn_scope.start(mark_as_current=True)
                completed: list[SingleStepResult] = []
                try:
                    turn = await operation(
                        result,
                        bindings,
                        hooks,
                        context_wrapper,
                        run_config,
                        start_hooks,
                        tracker,
                        conversation,
                        session=session,
                        pending_server_items=pending_server_items,
                        reasoning_item_id_policy=policy,
                        prompt_cache_key_resolver=resolver,
                        error_handlers=error_handlers,
                        agent_span=span,
                        run_state=state,
                        on_response_accepted=accept_response,
                        on_response_hooks_started=hooks_started,
                        on_tool_execution_error=completed.append,
                    )
                except (Exception, asyncio.CancelledError) as error:
                    if (
                        not streaming
                        and isinstance(error, asyncio.CancelledError)
                        and not _is_tool_local_cancellation(error)
                    ):
                        raise
                    if completed:
                        await preserve_completed_tools(error, completed[0])
                    raise
                finally:
                    if turn_scope is not None:
                        attach_usage_to_span(
                            turn_scope, usage_delta(turn_usage, context_wrapper.usage)
                        )
                        turn_scope.finish(reset_current=True)
                logger.debug(
                    "Turn %s complete, next_step type=%s",
                    result.current_turn,
                    type(turn.next_step).__name__,
                )
                start_hooks = False
                snapshot_tools()
                turn_items = history.publish(
                    turn, admission_turn=result.current_turn if admissions else None
                )
                admissions = []
                store = agent.model_settings.resolve(run_config.model_settings).store
                if isinstance(turn.next_step, NextStepRunAgain):
                    history.set_persisted_count(0)
                if conversation is not None:
                    pending_server_items = list(turn.new_step_items)
                    conversation.track_server_items(turn.model_response)
            step = turn.next_step
            if isinstance(step, NextStepFinalOutput):
                processed = turn.processed_response
                save: Callable[[list[RunItem], str | None, bool | None], Awaitable[None]] = (
                    history.save_turn
                )
                if resumed_view is not None:
                    processed = _resolve_processed_response(
                        run_state=state, processed_response=processed
                    )
                    result._last_processed_response = processed
                    save = history.save_resumed_output
                    turn_items = list(turn_items)
                await _finalize_streamed_final_output(
                    streamed_result=result,
                    agent=agent,
                    run_config=run_config,
                    output=step.output,
                    context_wrapper=context_wrapper,
                    save_items=save,
                    items=turn_items,
                    model_response=turn.model_response,
                    processed_response=processed,
                    owner_starts=boundary,
                    response_id=turn.model_response.response_id,
                    store_setting=store,
                    stream_items_after_guardrails=resumed_view is not None,
                    retry_on_guardrail_error=resumed_view is not None and resumed_view.retry_output,
                )
                if result._stored_exception is not None:
                    break
                if resumed_view is not None:
                    if resumed_view.retry_output:
                        history.publish_resume(turn, resumed_view)
                    history.publish_held_guardrails(resumed_view)
                    result.tool_output_guardrail_results.extend(turn.tool_output_guardrail_results)
                if session is None:
                    take_held_session_write(state)
                state._current_step = None
                if not streaming:
                    if resumed_view is None:
                        result._trace_state = None
                    else:
                        result._last_processed_response = None
                        result._current_turn_persisted_item_count = 0
                break
            if isinstance(step, NextStepInterruption):
                if resumed_view is None:
                    state._model_responses = result.raw_responses
                    state._last_processed_response = _resolve_processed_response(
                        run_state=state, processed_response=turn.processed_response
                    )
                    state._generated_items = result._model_input_items
                    state._mark_generated_items_merged_with_last_processed()
                    state._session_items = list(result.new_items)
                    state._current_step = step
                    state._current_turn = result.current_turn
                    state._current_turn_persisted_item_count = (
                        result._current_turn_persisted_item_count
                    )
                else:
                    state._tool_input_guardrail_results = [
                        *history.accepted_inputs,
                        *turn.tool_input_guardrail_results,
                    ]
                    state._tool_output_guardrail_results = [
                        *history.accepted_outputs,
                        *turn.tool_output_guardrail_results,
                    ]
                defer = _should_defer_interrupted_session_items(agent, run_config)
                if resumed_view is not None:
                    await history.save_resumed_turn(
                        turn, turn_items, resumed_view.previous, store, defer=defer
                    )
                else:
                    if session is None:
                        extend_held_session_write(
                            state,
                            run_items=turn_items,
                            response_id=turn.model_response.response_id,
                            store=store,
                            run_items_are_the_session_view=True,
                            handoff_input_filtered=turn.handoff_input_filtered,
                            reasoning_item_id_policy=policy,
                        )
                    elif defer and await history.can_save():
                        defer_interrupted_session_write(
                            state,
                            session,
                            run_items=turn_items,
                            reasoning_item_id_policy=policy,
                            response_id=turn.model_response.response_id,
                            store=store,
                        )
                    await history.save_turn(
                        [] if defer else turn_items, turn.model_response.response_id, store
                    )
                _complete_stream_interruption(
                    result,
                    interruptions=approvals_from_step(step),
                    processed_response=state._last_processed_response,
                )
                break
            if isinstance(step, NextStepHandoff):
                if resumed_view is not None:
                    state._tool_input_guardrail_results = list(history.accepted_inputs)
                    state._tool_output_guardrail_results = list(history.accepted_outputs)
                else:
                    try:
                        if result._input_guardrails_task is not None:
                            await result._input_guardrails_task
                        if (rejection := first_input_tripwire()) is not None:
                            raise InputGuardrailTripwireTriggered(rejection)
                    except BaseException:
                        state._terminal_unrecoverable = True
                        raise
                agent = state._current_agent = step.new_agent
                _publish_streamed_result_agent(result, agent)
            handoff = isinstance(step, NextStepHandoff)
            if resumed_view is not None:
                await history.save_resumed_turn(turn, turn_items, resumed_view.previous, store)
                if not handoff:
                    state._current_step = NextStepRunAgain()
            else:
                state._current_step = NextStepRunAgain()
                if handoff and streaming:
                    result._event_queue.put_nowait(AgentUpdatedStreamEvent(new_agent=agent))
                try:
                    await history.save_turn(
                        turn_items,
                        turn.model_response.response_id,
                        store,
                        update_count=not (handoff and streaming),
                    )
                except BaseException as error:
                    if handoff:
                        _mark_error_to_drain_stream_events(error)
                    raise
            if handoff:
                span.finish(reset_current=True)
                span = None
                start_hooks = True
                if resumed_view is not None and streaming:
                    result._event_queue.put_nowait(AgentUpdatedStreamEvent(new_agent=agent))
            if await _wait_for_streamed_turn_events_and_stop_if_cancelled(result):
                break
    except BaseException as error:
        run_error = error
        if isinstance(error, Exception):
            result.is_complete = True
            result._event_queue.put_nowait(QueueCompleteSentinel())
        if _is_error_data_redacted(error):
            _detach_data_redacted_error_traceback(error)
        elif isinstance(error, Exception):
            attach_generic_agent_error(
                span, error, trace_include_sensitive_data=run_config.trace_include_sensitive_data
            )
            if isinstance(error, AgentsException):
                _clear_data_redacted_error_traceback(error)
                error.run_data = RunErrorDetails(
                    input=result.input,
                    new_items=result.new_items,
                    raw_responses=result.raw_responses,
                    last_agent=agent,
                    context_wrapper=context_wrapper,
                    input_guardrail_results=result.input_guardrail_results,
                    output_guardrail_results=result.output_guardrail_results,
                    tool_input_guardrail_results=result.tool_input_guardrail_results,
                    tool_output_guardrail_results=result.tool_output_guardrail_results,
                )
        if _is_tool_local_cancellation(error) and result._tool_error_selected:
            result._stored_exception = error
        raise
    else:
        result.is_complete = True
    finally:
        await cleanup_models_after_run(tracker)
        if conversation is not None and (streaming or run_error is None):
            state._conversation_id = result._conversation_id = conversation.conversation_id
            state._previous_response_id = result._previous_response_id = (
                conversation.previous_response_id
            )
            state._auto_previous_response_id = result._auto_previous_response_id = (
                conversation.auto_previous_response_id
            )
        if result._input_guardrails_task:
            try:
                triggered = await input_guardrail_tripwire_triggered_for_stream(
                    result, ignore_cancelled=True
                )
                if triggered:
                    first_trigger = first_input_tripwire()
                    if first_trigger is not None:
                        raise InputGuardrailTripwireTriggered(first_trigger)
            except Exception as e:
                log_model_and_tool_action_debug(
                    logger,
                    "Error finalizing streamed result",
                    e,
                    diagnostic_extra=partial(_agent_diagnostic_extra, agent),
                )
        if not streaming:
            if run_error is None:
                result._check_errors()
            else:
                result._stored_exception = run_error
            await result._run_sandbox_cleanup()
        try:
            await dispose_resolved_computers(run_context=context_wrapper)
        except Exception as error:
            log_tool_action_warning(
                logger,
                "Failed to dispose computers after run"
                if not streaming
                else "Failed to dispose computers after streamed run",
                error,
            )
        if span is not None:
            span.finish(reset_current=True)
        finish_tracing()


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


async def _run_nonstream_turn(
    result: RunResultStreaming,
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
    *,
    parallel_guardrails: list[_InputGuardrail[TContext]],
) -> SingleStepResult:
    """Use the batch model transport and keep the first turn concurrent with input checks."""
    check_input = handoff_input_check(
        run_state=run_state,
        agent=bindings.public_agent,
        context_wrapper=context_wrapper,
        results=result.input_guardrail_results,
        server_manages_conversation=server_conversation_tracker is not None,
        original_input=result.input,
        run_items=result.new_items,
        reasoning_item_id_policy=reasoning_item_id_policy,
    )

    def on_tool_error_selected() -> None:
        result._tool_error_selected = True

    has_partial_result = False

    def record_partial(step: SingleStepResult) -> None:
        nonlocal has_partial_result
        has_partial_result = True
        if on_tool_execution_error is not None:
            on_tool_execution_error(step)

    async def generate() -> SingleStepResult:
        return await run_single_turn(
            bindings=bindings,
            original_input=result.input,
            generated_items=pending_server_items
            if pending_server_items
            else result._model_input_items,
            hooks=hooks,
            context_wrapper=context_wrapper,
            run_config=run_config,
            should_run_agent_start_hooks=should_run_agent_start_hooks,
            tool_use_tracker=tool_use_tracker,
            server_conversation_tracker=server_conversation_tracker,
            session_items_to_rewind=result._original_input_for_persistence or None,
            session=session,
            reasoning_item_id_policy=reasoning_item_id_policy,
            prompt_cache_key_resolver=prompt_cache_key_resolver,
            error_handlers=error_handlers,
            agent_span=agent_span,
            on_response_accepted=on_response_accepted,
            on_response_hooks_started=on_response_hooks_started,
            run_state=run_state,
            on_tool_execution_error=record_partial,
            check_input=check_input,
            on_tool_error_selected=on_tool_error_selected,
        )

    # Only the first turn races input guardrails. Later calls must observe and update
    # the caller's task-local context.
    if result.current_turn > 1:
        return await generate()
    turn = asyncio.create_task(preserve_tool_task_cancellation(generate()))
    if not parallel_guardrails:
        try:
            return await turn
        except _ToolTaskCancellation as error:
            raise error.error from None
    # Schedule the model first, as the batch runner has always done. A synchronous
    # guardrail can otherwise finish before the agent start hook even runs.
    guard = asyncio.create_task(
        run_input_guardrails(
            bindings.public_agent,
            parallel_guardrails,
            copy_input_items(result.input),
            context_wrapper,
            result.input_guardrail_results,
        )
    )
    result._input_guardrails_task = guard
    combined = asyncio.gather(guard, turn)
    combined.add_done_callback(_consume_future_exception)
    # A cancelled child and a cancelled caller require different teardown.
    parent_cancelled = False
    try:
        try:
            await asyncio.wait((combined,))
        except asyncio.CancelledError:
            parent_cancelled = True
            raise
        _, answer = combined.result()
        return answer
    except InputGuardrailTripwireTriggered:
        if not guard.done() and not any(
            verdict.output.tripwire_triggered for verdict in result.input_guardrail_results
        ):
            guard.cancel()
            await asyncio.gather(guard, return_exceptions=True)
            raise
        await asyncio.gather(guard, return_exceptions=True)
        if result._tool_error_selected:
            try:
                try:
                    await turn
                except _ToolTaskCancellation as tool_error:
                    raise tool_error.error from None
            finally:
                if not turn.done():
                    turn.cancel()
                await asyncio.gather(turn, return_exceptions=True)
        if _cancel_on_input_rejection():
            if not turn.done():
                turn.cancel()
            await asyncio.gather(turn, return_exceptions=True)
        raise
    except BaseException as error:
        try:
            if result._tool_error_selected and not parent_cancelled:
                await asyncio.wait((turn,))
                if has_partial_result:
                    await asyncio.wait((guard,))
                try:
                    await turn
                except _ToolTaskCancellation as tool_error:
                    raise tool_error.error from None
            if has_partial_result and (
                not isinstance(error, asyncio.CancelledError) or _is_tool_local_cancellation(error)
            ):
                await asyncio.wait((guard,))
        finally:
            for task in (guard, turn):
                if not task.done():
                    task.cancel()
            await asyncio.gather(guard, turn, return_exceptions=True)
        if isinstance(error, _ToolTaskCancellation):
            raise error.error from None
        raise


@_dc.dataclass
class _ModelTurn(_Generic[TContext]):
    """One prepared turn owns request transport and validated response processing."""

    bindings: AgentBindings[TContext]
    hooks: RunHooks[TContext]
    context_wrapper: RunContextWrapper[TContext]
    run_config: RunConfig
    tool_use_tracker: AgentToolUseTracker
    server_conversation_tracker: OpenAIServerConversationTracker | None
    session: Session | None
    prompt_cache_key_resolver: PromptCacheKeyResolver | None
    reasoning_item_id_policy: ReasoningItemIdPolicy | None
    system_prompt: str | None = None
    input: list[TResponseInputItem] = _dc.field(default_factory=list)
    output_schema: AgentOutputSchemaBase | None = None
    all_tools: list[Tool] = _dc.field(default_factory=list)
    handoffs: list[Handoff] = _dc.field(default_factory=list)
    prompt_config: ResponsePromptParam | None = None

    async def run(
        self,
        original_input: str | list[TResponseInputItem],
        generated_items: list[RunItem],
        should_run_agent_start_hooks: bool,
        agent_span: Span[AgentSpanData] | None,
        error_handlers: RunErrorHandlers[TContext] | None,
        on_response_accepted: Callable[[ModelResponse, ProcessedResponse | None], bool] | None,
        on_response_hooks_started: Callable[[], None] | None,
        run_state: RunState[TContext] | None,
        on_tool_execution_error: Callable[[SingleStepResult], None] | None,
        on_tool_error_selected: Callable[[], None] | None = None,
        check_input: Callable[[list[TResponseInputItem]], Awaitable[None]] | None = None,
        session_items_to_rewind: list[TResponseInputItem] | None = None,
        stream: RunResultStreaming | None = None,
        pending_server_items: list[RunItem] | None = None,
    ) -> SingleStepResult:
        public_agent = self.bindings.public_agent
        execution_agent = self.bindings.execution_agent
        try:
            turn_input = ItemHelpers.input_to_new_input_list(original_input)
        except Exception:
            turn_input = []
        self.context_wrapper.turn_input = list(turn_input)

        with guard_agent_tool_configuration(public_agent):
            if should_run_agent_start_hooks:
                agent_hook_context = AgentHookContext(
                    context=self.context_wrapper.context,
                    usage=self.context_wrapper.usage,
                    turn_input=turn_input,
                    tool_input=self.context_wrapper.tool_input,
                )
                self.context_wrapper._share_tool_state_with(agent_hook_context)
                await gather_with_cancel(
                    self.hooks.on_agent_start(agent_hook_context, public_agent),
                    (
                        public_agent.hooks.on_start(agent_hook_context, public_agent)
                        if public_agent.hooks is not None
                        else _coro.noop_coroutine()
                    ),
                )

            self.all_tools = await get_all_tools(execution_agent, self.context_wrapper)
        self.all_tools = await initialize_computer_tools(
            tools=self.all_tools, context_wrapper=self.context_wrapper
        )

        # A stream publishes its current agent before the application prompt callbacks run.
        if stream is not None:
            self.output_schema = get_output_schema(execution_agent)
            _publish_streamed_result_agent(stream, public_agent)

        self.system_prompt, self.prompt_config = await gather_with_cancel(
            execution_agent.get_system_prompt(self.context_wrapper),
            execution_agent.get_prompt(self.context_wrapper),
        )

        self.handoffs = await get_handoffs(execution_agent, self.context_wrapper)
        self.all_tools, self.handoffs = resolve_tool_name_collisions(
            self.all_tools,
            self.handoffs,
            collision_policy=self.run_config.tool_name_collision_policy,
        )
        if agent_span is not None:
            agent_span.span_data.handoffs = [handoff.agent_name for handoff in self.handoffs]
            agent_span.span_data.tools = [
                tool_name
                for tool in self.all_tools
                if (tool_name := get_tool_trace_name_for_tool(tool)) is not None
            ]

        if stream is None:
            self.output_schema = get_output_schema(execution_agent)

        # Streaming resolves the model before application input callbacks, as before.
        resolved_model = self._resolve_model() if stream is not None else None
        if self.server_conversation_tracker is not None:
            self.input = self.server_conversation_tracker.prepare_input(
                original_input,
                pending_server_items
                if stream is not None and pending_server_items
                else generated_items,
                track_handoff_input=self.run_config.run_handoff_input_guardrails,
            )
        else:
            self.input = _prepare_turn_input_items(
                original_input,
                generated_items,
                self.reasoning_item_id_policy,
            )
        if stream is not None:
            check_input = handoff_input_check(
                run_state=run_state,
                agent=self.bindings.public_agent,
                context_wrapper=self.context_wrapper,
                results=stream.input_guardrail_results,
                server_manages_conversation=self.server_conversation_tracker is not None,
                original_input=original_input,
                run_items=stream.new_items,
                reasoning_item_id_policy=self.reasoning_item_id_policy,
            )

            def on_stream_tool_error_selected() -> None:
                stream._tool_error_selected = True

            on_tool_error_selected = on_stream_tool_error_selected

        new_response = await self.request(
            session_items_to_rewind,
            check_input,
            stream,
            resolved_model,
        )
        if run_state is not None:
            run_state._handoff_guardrails_pending = False
        response_accepted = False
        if on_response_accepted is not None:
            response_accepted = on_response_accepted(new_response, None)

        emitted_model_item_occurrence_keys: set[str] = set()

        async def after_invocation_validation(
            _processed_response: ProcessedResponse | None,
        ) -> bool:
            if response_accepted and on_response_accepted is not None:
                on_response_accepted(new_response, _processed_response)
            if response_accepted and on_response_hooks_started is not None:
                on_response_hooks_started()
            if stream is not None and _processed_response is not None:
                model_items = _processed_response.new_items
                emitted_model_item_occurrence_keys.update(
                    _ensure_stream_event_item_occurrence_key(item) for item in model_items
                )
                stream_step_items_to_queue(model_items, stream._event_queue)
            await self.end_hooks(new_response)
            return response_accepted

        async def raise_if_input_guardrail_tripwire_known() -> None:
            assert stream is not None
            tripwire_result = stream._triggered_input_guardrail_result
            if tripwire_result is not None:
                raise InputGuardrailTripwireTriggered(tripwire_result)

            task = stream._input_guardrails_task
            if task is None or not task.done():
                return

            guardrail_exception = task.exception()
            if guardrail_exception is not None:
                raise guardrail_exception

            tripwire_result = stream._triggered_input_guardrail_result
            if tripwire_result is not None:
                raise InputGuardrailTripwireTriggered(tripwire_result)

        single_step_result = await get_single_step_result_from_response(
            bindings=self.bindings,
            original_input=original_input,
            pre_step_items=generated_items,
            new_response=new_response,
            output_schema=self.output_schema,
            all_tools=self.all_tools,
            handoffs=self.handoffs,
            hooks=self.hooks,
            context_wrapper=self.context_wrapper,
            run_config=self.run_config,
            error_handlers=error_handlers,
            tool_use_tracker=self.tool_use_tracker,
            server_manages_conversation=self.server_conversation_tracker is not None,
            after_invocation_validation=after_invocation_validation,
            before_side_effects=raise_if_input_guardrail_tripwire_known
            if stream is not None
            else None,
            run_state=run_state,
            on_tool_execution_error=on_tool_execution_error,
            on_tool_error_selected=on_tool_error_selected,
        )

        if stream is not None:
            items_to_filter = [
                item
                for item in session_items_for_turn(single_step_result)
                if _stream_event_item_occurrence_key(item) not in emitted_model_item_occurrence_keys
            ]
            filtered_result = _dc.replace(single_step_result, new_step_items=items_to_filter)
            stream_step_result_to_queue(filtered_result, stream._event_queue)
        return single_step_result

    def _resolve_model(self) -> tuple[_Model, ModelSettings]:
        public_agent = self.bindings.public_agent
        model = get_model(self.bindings.execution_agent, self.run_config)
        self.tool_use_tracker.record_model(model)
        model_settings = get_model_settings(
            public_agent,
            self.run_config,
            model,
            prepared_overrides=self.bindings.model_settings_overrides,
            prompt=self.prompt_config,
            has_tools=bool(self.all_tools or self.handoffs),
        )
        return model, maybe_reset_tool_choice(public_agent, self.tool_use_tracker, model_settings)

    async def end_hooks(self, new_response: ModelResponse) -> None:
        await gather_with_cancel(
            (
                self.bindings.public_agent.hooks.on_llm_end(
                    self.context_wrapper, self.bindings.public_agent, new_response
                )
                if self.bindings.public_agent.hooks is not None
                else _coro.noop_coroutine()
            ),
            self.hooks.on_llm_end(self.context_wrapper, self.bindings.public_agent, new_response),
        )

    async def _read_stream(
        self,
        streamed_result: RunResultStreaming,
        model: _Model,
        model_settings: ModelSettings,
        filtered: _ModelInputData,
        previous_response_id: str | None,
        conversation_id: str | None,
        rewind_model_request: Callable[[], Awaitable[None]],
    ) -> ModelResponse:
        """Read and close a retried stream, preserving raw events and terminal usage."""
        final_response: ModelResponse | None = None
        streamed_response_output: list[ResponseOutputItem] = []
        stream_failed_retry_attempts: list[int] = [0]
        reported_usage: dict[int, Usage] = {}

        def get_model_stream() -> AsyncIterator[TResponseStreamEvent]:
            tripwire = streamed_result._triggered_input_guardrail_result
            if tripwire is not None:
                raise _StreamAttemptSkipped(InputGuardrailTripwireTriggered(tripwire))
            return model.stream_response(
                filtered.instructions,
                filtered.input,
                model_settings,
                self.all_tools,
                self.output_schema,
                self.handoffs,
                get_model_tracing_impl(
                    self.run_config.tracing_disabled, self.run_config.trace_include_sensitive_data
                ),
                previous_response_id=previous_response_id,
                conversation_id=conversation_id,
                prompt=self.prompt_config,
            )

        retry_stream = stream_response_with_retry(
            get_stream=get_model_stream,
            rewind=rewind_model_request,
            retry_settings=model_settings.retry,
            get_retry_advice=model.get_retry_advice,
            previous_response_id=previous_response_id,
            conversation_id=conversation_id,
            timeout=model_settings.timeout,
            failed_retry_attempts_out=stream_failed_retry_attempts,
            reported_usage=reported_usage,
            replay_unsafe_request=any(
                isinstance(tool, ProgrammaticToolCallingTool) for tool in self.all_tools
            ),
        )

        stream_event_count = 0
        last_stream_event_type: str | None = None
        stream_response_id: str | None = None
        stream_request_id: str | None = None

        # Raising out of this loop leaves the model stream suspended at its yield, so close it
        # explicitly instead of waiting for garbage collection to finalize the generator chain.
        async with (
            aclosing(model_run_context_stream(retry_stream, self.tool_use_tracker)) as model_events,
            _record_stream_usage_on_error(
                self.context_wrapper.usage, stream_failed_retry_attempts, reported_usage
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
                is_completed_event = False
                if isinstance(event, ResponseCompletedEvent):
                    is_completed_event = True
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
                        # Record usage first to avoid chaining the provider error.
                        usage = apply_retry_attempt_usage(
                            _dc.replace(terminal_usage) if terminal_usage is not None else Usage(),
                            stream_failed_retry_attempts[0],
                            reported_usage,
                        )
                        reported_usage.clear()
                        self.context_wrapper.usage.add(usage)
                    raise terminal_error
                elif getattr(event, "type", None) in {"error", "response.error"}:
                    raise response_error_event_failure_error(cast(str, event.type), event)

                if terminal_response is not None:
                    if (
                        is_completed_event
                        and not terminal_response.output
                        and streamed_response_output
                    ):
                        # Some streaming backends emit output items during item.done events while
                        # leaving the terminal response output empty. Preserve those items so the
                        # runner can resolve the completed step correctly.
                        terminal_response.output = list(streamed_response_output)
                    # Include failed-attempt usage even when the provider omits terminal usage.
                    usage = apply_retry_attempt_usage(
                        (
                            _response_usage_to_usage(terminal_response.usage)
                            if terminal_response.usage
                            # Preserve explicit adapter request counts without double-counting.
                            else Usage(
                                requests=_requests_for_response_without_usage(terminal_response)
                            )
                        ),
                        stream_failed_retry_attempts[0],
                        reported_usage,
                    )
                    final_response = ModelResponse(
                        output=terminal_response.output,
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
                raise ModelBehaviorError(
                    "Model did not produce a final response! The stream ended before a "
                    "response.completed event was received. "
                    f"event_count={stream_event_count}, "
                    f"last_event_type={last_stream_event_type!r}, "
                    f"response_id={stream_response_id!r}, request_id={stream_request_id!r}. "
                    "Share these IDs when reporting this issue; None means no value was observed."
                )

        return final_response

    async def request(
        self,
        session_items_to_rewind: list[TResponseInputItem] | None = None,
        check_input: Callable[[list[TResponseInputItem]], Awaitable[None]] | None = None,
        stream: RunResultStreaming | None = None,
        resolved_model: tuple[_Model, ModelSettings] | None = None,
    ) -> ModelResponse:
        public_agent = self.bindings.public_agent
        filtered = await maybe_filter_model_input(
            agent=public_agent,
            run_config=self.run_config,
            context_wrapper=self.context_wrapper,
            input_items=self.input,
            system_instructions=self.system_prompt,
        )
        model, model_settings = resolved_model or self._resolve_model()

        filtered.input = _prepare_request_input(
            filtered.input,
            model_settings,
            self.server_conversation_tracker,
            check_handoffs=self.run_config.run_handoff_input_guardrails,
            guarded_handoff=check_input is not None,
        )
        if self.server_conversation_tracker is not None:
            self.server_conversation_tracker.validate_pending_input_filter(filtered.input)
            if stream is not None:
                logger.debug(
                    "filtered.input has %s items; ids=%s",
                    len(filtered.input),
                    [id(i) for i in filtered.input],
                )
            # Retry helpers rewind only the filtered input the model actually receives.
            self.server_conversation_tracker.mark_input_as_sent(filtered.input)

        await gather_with_cancel(
            self.hooks.on_llm_start(
                self.context_wrapper, public_agent, filtered.instructions, filtered.input
            ),
            (
                public_agent.hooks.on_llm_start(
                    self.context_wrapper,
                    public_agent,
                    filtered.instructions,
                    filtered.input,
                )
                if public_agent.hooks is not None
                else _coro.noop_coroutine()
            ),
        )

        if stream is not None:
            await _persist_stream_input_if_needed(
                streamed_result=stream,
                session=self.session,
                server_conversation_tracker=self.server_conversation_tracker,
                context_wrapper=self.context_wrapper,
            )

        if check_input is not None:
            try:
                await check_input(filtered.input)
            except asyncio.CancelledError as error:
                # A cancelled task has no exception for stream_events() to retrieve.
                if stream is not None and stream._cancel_mode != "immediate":
                    stream._stored_exception = error
                raise

        previous_response_id = (
            self.server_conversation_tracker.previous_response_id
            if self.server_conversation_tracker is not None
            else None
        )
        conversation_id = (
            self.server_conversation_tracker.conversation_id
            if self.server_conversation_tracker is not None
            else None
        )
        if conversation_id:
            logger.debug("Using conversation_id=%s", conversation_id)
        else:
            logger.debug("No conversation_id available for request")

        prompt_cache_key = (
            self.prompt_cache_key_resolver.resolve(
                model_settings,
                model=model,
                conversation_id=conversation_id,
                session=self.session,
                group_id=self.run_config.group_id,
            )
            if self.prompt_cache_key_resolver is not None
            else None
        )
        model_settings = model_settings_with_prompt_cache_key(model_settings, prompt_cache_key)

        async def rewind_model_request() -> None:
            if self.server_conversation_tracker is not None:
                if stream is None:
                    items_to_rewind = (
                        session_items_to_rewind if session_items_to_rewind is not None else []
                    )
                    await rewind_session_items(
                        self.session,
                        items_to_rewind,
                        self.server_conversation_tracker,
                        wrapper=self.context_wrapper,
                    )
                self.server_conversation_tracker.rewind_input(filtered.input)

        compaction_input_digests = prepare_compaction_model_input(
            self.session, self.context_wrapper, filtered.input
        )
        if stream is not None:
            new_response = await self._read_stream(
                stream,
                model,
                model_settings,
                filtered,
                previous_response_id,
                conversation_id,
                rewind_model_request,
            )
        else:
            with (
                model_run_context(self.tool_use_tracker),
                record_failed_attempt_usage_on_error(self.context_wrapper.usage) as reported_usage,
            ):
                new_response = await get_response_with_retry(
                    get_response=lambda: model.get_response(
                        system_instructions=filtered.instructions,
                        input=filtered.input,
                        model_settings=model_settings,
                        tools=self.all_tools,
                        output_schema=self.output_schema,
                        handoffs=self.handoffs,
                        tracing=get_model_tracing_impl(
                            self.run_config.tracing_disabled,
                            self.run_config.trace_include_sensitive_data,
                        ),
                        previous_response_id=previous_response_id,
                        conversation_id=conversation_id,
                        prompt=self.prompt_config,
                    ),
                    rewind=rewind_model_request,
                    retry_settings=model_settings.retry,
                    reported_usage=reported_usage,
                    get_retry_advice=model.get_retry_advice,
                    previous_response_id=previous_response_id,
                    conversation_id=conversation_id,
                    timeout=model_settings.timeout,
                    replay_unsafe_request=any(
                        isinstance(tool, ProgrammaticToolCallingTool) for tool in self.all_tools
                    ),
                )

        def record_response() -> None:
            record_compaction_model_response(
                self.session,
                self.context_wrapper,
                compaction_input_digests,
                new_response,
                self.reasoning_item_id_policy,
            )
            self.context_wrapper.usage.add(new_response.usage)

        if stream is not None:
            record_response()
        if self.server_conversation_tracker is not None:
            # Retry helpers rewind sent-input tracking before replaying a failed request. Mark the
            # filtered input as delivered again once a retry succeeds so subsequent turns only send
            # new deltas.
            self.server_conversation_tracker.mark_input_as_sent(filtered.input)
            self.server_conversation_tracker.mark_input_as_accepted(filtered.input)
            self.server_conversation_tracker.track_server_items(new_response)

        if stream is None:
            record_response()

        return new_response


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
) -> SingleStepResult:
    """Run a single streamed turn and emit events as results arrive."""
    turn = _ModelTurn(
        bindings,
        hooks,
        context_wrapper,
        run_config,
        tool_use_tracker,
        server_conversation_tracker,
        session,
        prompt_cache_key_resolver,
        reasoning_item_id_policy,
    )
    return await turn.run(
        streamed_result.input,
        streamed_result._model_input_items,
        should_run_agent_start_hooks,
        agent_span,
        error_handlers,
        on_response_accepted,
        on_response_hooks_started,
        run_state,
        on_tool_execution_error,
        stream=streamed_result,
        pending_server_items=pending_server_items,
    )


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
) -> SingleStepResult:
    """Run a single non-streaming turn of the agent loop."""
    turn = _ModelTurn(
        bindings,
        hooks,
        context_wrapper,
        run_config,
        tool_use_tracker,
        server_conversation_tracker,
        session,
        prompt_cache_key_resolver,
        reasoning_item_id_policy,
    )
    return await turn.run(
        original_input,
        generated_items,
        should_run_agent_start_hooks,
        agent_span,
        error_handlers,
        on_response_accepted,
        on_response_hooks_started,
        run_state,
        on_tool_execution_error,
        on_tool_error_selected,
        check_input,
        session_items_to_rewind,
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
    turn = _ModelTurn(
        bindings,
        hooks,
        context_wrapper,
        run_config,
        tool_use_tracker,
        server_conversation_tracker,
        session,
        prompt_cache_key_resolver,
        reasoning_item_id_policy,
        system_prompt,
        input,
        output_schema,
        all_tools,
        handoffs,
        prompt_config,
    )
    new_response = await turn.request(
        session_items_to_rewind=session_items_to_rewind,
        check_input=check_input,
    )
    if not defer_llm_end_hooks:
        await turn.end_hooks(new_response)
    return new_response
