"""Internal helpers for AgentRunner.run."""

from __future__ import annotations

import asyncio
import contextvars
import copy
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, cast
from weakref import WeakValueDictionary

from openai.types.responses.response_usage import OutputTokensDetails

from ..agent import Agent
from ..agent_tool_state import (
    set_agent_tool_state_scope,
)
from ..exceptions import UserError
from ..guardrail import InputGuardrailResult
from ..items import ModelResponse, RunItem, TResponseInputItem
from ..memory import Session
from ..models.openai_agent_registration import add_openai_harness_id_to_metadata
from ..models.openai_chatcompletions import OpenAIChatCompletionsModel
from ..result import RunResult, RunResultStreaming
from ..run_config import ReasoningItemIdPolicy, RunConfig
from ..run_context import RunContextWrapper, TContext
from ..run_state import RunState
from ..tool_guardrails import ToolInputGuardrailResult, ToolOutputGuardrailResult
from ..tracing import Span
from ..tracing.config import TracingConfig
from ..tracing.provider import _reset_runner_agent_span
from ..tracing.spans import _report_span_exception
from ..tracing.traces import TraceState, _report_trace_exception
from ..usage import (
    Usage,
    _cache_write_tokens,
    _copy_input_tokens_details,
    _span_usage_scopes,
    _usage_delta as usage_delta,
    task_usage_to_span_data,
    total_usage_to_span_metadata,
    turn_usage_to_span_data,
)
from .approvals import approvals_from_step
from .blocked_output import _synchronize_accepted_run_state
from .items import copy_input_items
from .oai_conversation import OpenAIServerConversationTracker
from .run_steps import (
    NextStepFinalOutput,
    NextStepHandoff,
    NextStepInterruption,
    NextStepRunAgain,
    ProcessedResponse,
)
from .session_persistence import (
    _held_items_safe_to_settle,
    _pending_approval_call_ids,
    held_session_items_for_save,
    save_result_to_session,
    save_resumed_turn_items,
    take_held_session_write,
)
from .tool_use_tracker import AgentToolUseTracker, serialize_tool_use_tracker
from .turn_preparation import get_model

__all__ = [
    "apply_resumed_conversation_settings",
    "append_model_response_if_new",
    "attach_usage_to_span",
    "build_generated_items_details",
    "build_interruption_result",
    "build_resumed_stream_debug_extra",
    "describe_run_state_step",
    "reject_unrecoverable_terminal_state",
    "ensure_context_wrapper",
    "finalize_conversation_tracking",
    "get_unsent_tool_call_ids_for_interrupted_state",
    "hydrate_server_conversation_tracker",
    "input_guardrails_triggered",
    "record_accepted_turn",
    "record_cancelled_steer",
    "validate_output_guardrails_with_server_managed_conversation",
    "validate_session_conversation_settings",
    "resolve_trace_settings",
    "resolve_processed_response",
    "resolve_resumed_context",
    "save_final_turn_items_after_guardrails",
    "save_turn_items_if_needed",
    "should_cancel_parallel_model_task_on_input_guardrail_trip",
    "update_run_state_for_interruption",
]

_PARALLEL_INPUT_GUARDRAIL_CANCEL_PATCH_ID = (
    "openai_agents.cancel_parallel_model_task_on_input_guardrail_trip.v1"
)


def snapshot_usage(usage: Usage) -> Usage:
    """Create a usage snapshot for computing invocation-local deltas."""
    return Usage(
        requests=usage.requests,
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        total_tokens=usage.total_tokens,
        input_tokens_details=_copy_input_tokens_details(usage.input_tokens_details),
        output_tokens_details=OutputTokensDetails(
            reasoning_tokens=(
                usage.output_tokens_details.reasoning_tokens
                if usage.output_tokens_details and usage.output_tokens_details.reasoning_tokens
                else 0
            )
        ),
    )


@contextmanager
def track_span_usage() -> Iterator[None]:
    """Keep each invocation's additions available to its descendants."""
    token = _span_usage_scopes.set((*_span_usage_scopes.get(), WeakValueDictionary()))
    try:
        yield
    finally:
        _span_usage_scopes.reset(token)


def start_span_usage(usage: Usage) -> Callable[[Usage], Usage]:
    """Measure changes since this boundary, excluding attributable sibling additions."""
    start = snapshot_usage(usage)
    scopes = _span_usage_scopes.get()
    if len(scopes) < 2:
        return lambda end: usage_delta(start, end)

    # The interval keeps the receiver and both counters alive. Weak entries let them
    # go when the last span measuring this receiver releases its delta function.
    root = scopes[0].setdefault(id(usage), Usage())
    local = scopes[-1].setdefault(id(usage), Usage())
    outside_start = usage_delta(local, root)

    def delta(end: Usage) -> Usage:
        shared = usage_delta(start, end)
        # Preserve the original shared delta when a hook replaces the accumulator.
        if end is not usage:
            return shared
        # Direct updates and unrelated workers have no known owner and keep their timing.
        outside_end = usage_delta(local, root)
        outside = usage_delta(outside_start, outside_end)
        return usage_delta(outside, shared)

    return delta


def attach_usage_to_span(
    span: Span[Any] | None,
    usage: Usage,
) -> None:
    """Attach aggregate token usage to a span export metadata bag."""
    cached_tokens = (
        usage.input_tokens_details.cached_tokens
        if usage.input_tokens_details and usage.input_tokens_details.cached_tokens
        else 0
    )
    cache_write_tokens = _cache_write_tokens(usage.input_tokens_details)
    reasoning_tokens = (
        usage.output_tokens_details.reasoning_tokens
        if usage.output_tokens_details and usage.output_tokens_details.reasoning_tokens
        else 0
    )
    if span is None or (
        usage.requests == 0
        and usage.input_tokens == 0
        and usage.output_tokens == 0
        and usage.total_tokens == 0
        and cached_tokens == 0
        and cache_write_tokens == 0
        and reasoning_tokens == 0
    ):
        return

    if span.span_data.type == "turn":
        span.span_data.usage = turn_usage_to_span_data(usage)
        return

    if span.span_data.type == "task":
        span.span_data.usage = task_usage_to_span_data(usage)
        return

    metadata = dict(getattr(span.span_data, "metadata", None) or {})
    metadata["usage"] = total_usage_to_span_metadata(usage)
    span.span_data.metadata = metadata


# Use __exit__ directly. A generator context manager assigns __traceback__
# when it re-raises, which can replace a frozen exception with FrozenInstanceError.
@dataclass(slots=True, repr=False)
class _UsageSpan:
    """Finish a task or turn with the error that escaped its entire scope."""

    span: Span[Any] | None
    context: RunContextWrapper[Any]
    usage_delta: Callable[[Usage], Usage]

    def __enter__(self) -> None:
        if self.span is not None:
            self.span.start(mark_as_current=True)

    def __exit__(self, error_type: type[BaseException] | None, *_: object) -> None:
        self.finish(error_type)

    def finish(self, error_type: type[BaseException] | None) -> None:
        if self.span is not None:
            attach_usage_to_span(self.span, self.usage_delta(self.context.usage))
            _report_span_exception(self.span, error_type)
            self.span.finish(reset_current=True)


@dataclass(slots=True, repr=False)
class _RunSpanCleanup:
    """Keep runner scopes open through cleanup, which may itself be cancelled."""

    agent_span: Span[Any] | None
    agent_token: contextvars.Token[Any] | None
    task: _UsageSpan
    error_type: type[BaseException] | None
    stream: RunResultStreaming | None = None

    def __enter__(self) -> None:
        pass

    def __exit__(self, cleanup_error: type[BaseException] | None, *_: object) -> None:
        _reset_runner_agent_span(self.agent_token)
        error_type = cleanup_error if cleanup_error is not None else self.error_type
        if self.stream is not None:
            error_type = self.stream._stream_failure_type(error_type)
        if self.agent_span is not None:
            _report_span_exception(self.agent_span, error_type)
            self.agent_span.finish(reset_current=True)
        self.task.finish(error_type)
        if self.stream is not None and self.stream.trace is not None:
            _report_trace_exception(self.stream.trace, error_type)
            self.stream.trace.finish(reset_current=True)


def should_cancel_parallel_model_task_on_input_guardrail_trip() -> bool:
    """Return whether an in-flight model task should be cancelled on guardrail trip."""
    try:
        from temporalio import (
            workflow as temporal_workflow,  # type: ignore[import-not-found,unused-ignore]
        )
    except Exception:
        return True

    try:
        if not temporal_workflow.in_workflow():
            return True
        # Preserve replay compatibility for histories created before cancellation.
        return bool(temporal_workflow.patched(_PARALLEL_INPUT_GUARDRAIL_CANCEL_PATCH_ID))
    except Exception:
        return True


def apply_resumed_conversation_settings(
    *,
    run_state: RunState[TContext],
    conversation_id: str | None,
    previous_response_id: str | None,
    auto_previous_response_id: bool,
) -> tuple[str | None, str | None, bool]:
    """Apply RunState conversation identifiers and return the resolved values."""
    conversation_id, previous_response_id, auto_previous_response_id = (
        resolve_resumed_conversation_settings(
            run_state=run_state,
            conversation_id=conversation_id,
            previous_response_id=previous_response_id,
            auto_previous_response_id=auto_previous_response_id,
        )
    )
    run_state._conversation_id = conversation_id
    run_state._previous_response_id = previous_response_id
    run_state._auto_previous_response_id = auto_previous_response_id
    return conversation_id, previous_response_id, auto_previous_response_id


def resolve_resumed_conversation_settings(
    *,
    run_state: RunState[TContext],
    conversation_id: str | None,
    previous_response_id: str | None,
    auto_previous_response_id: bool,
) -> tuple[str | None, str | None, bool]:
    """Resolve resume overrides without changing the caller's checkpoint."""
    conversation_id = conversation_id or run_state._conversation_id
    previous_response_id = previous_response_id or run_state._previous_response_id
    if auto_previous_response_id is False and run_state._auto_previous_response_id:
        auto_previous_response_id = True
    return conversation_id, previous_response_id, auto_previous_response_id


def _extract_tool_call_id(raw: Any) -> str | None:
    if isinstance(raw, Mapping):
        candidate = raw.get("call_id") or raw.get("id")
    else:
        candidate = getattr(raw, "call_id", None) or getattr(raw, "id", None)
    return candidate if isinstance(candidate, str) else None


def _latest_response_tool_call_ids(run_state: RunState[Any]) -> set[str]:
    """Return the call or item identifiers carried by the most recent model response."""
    if not run_state._model_responses:
        return set()
    return {
        call_id
        for item in run_state._model_responses[-1].output
        if (call_id := _extract_tool_call_id(item)) is not None
    }


def get_unsent_tool_call_ids_for_interrupted_state(run_state: RunState[Any] | None) -> set[str]:
    """Return tool call IDs whose local outputs have not reached a server conversation."""
    if run_state is None:
        return set()

    if isinstance(run_state._current_step, NextStepRunAgain):
        return _latest_response_tool_call_ids(run_state)

    if not isinstance(run_state._current_step, NextStepInterruption):
        return set()

    processed_response = run_state._last_processed_response
    if processed_response is None:
        return set()

    # An interrupted turn stops before its next model request, so every tool output it built
    # locally is still unsent. Some of those outputs have no pending tool run left to enumerate
    # below, such as the error synthesized for a call to a tool that does not exist, and that
    # classification is not part of the serialized `RunState`. The latest model response is the
    # source of truth that survives both cases. Seeding from it stays safe because
    # `hydrate_from_state` records everything that response reported as server-owned before it
    # consults this set, so a server-owned item is never resent.
    tool_call_ids = _latest_response_tool_call_ids(run_state)
    tool_run_groups = (
        processed_response.handoffs,
        processed_response.functions,
        processed_response.computer_actions,
        processed_response.custom_tool_calls,
        processed_response.local_shell_calls,
        processed_response.shell_calls,
        processed_response.apply_patch_calls,
    )
    for tool_runs in tool_run_groups:
        for tool_run in tool_runs:
            call_id = _extract_tool_call_id(getattr(tool_run, "tool_call", None))
            if call_id is not None:
                tool_call_ids.add(call_id)
    return tool_call_ids


def hydrate_server_conversation_tracker(
    tracker: OpenAIServerConversationTracker,
    run_state: RunState[Any],
    session_items: list[TResponseInputItem] | None,
) -> None:
    """Seed the server tracker before publishing a recovered response to local history."""
    generated = run_state._generated_items
    step = run_state._current_step
    processed = run_state._last_processed_response
    if isinstance(step, NextStepInterruption) and step.response_accepted and processed is not None:
        # JSON restores the model output and its history copy separately. Track the exact
        # items that resume will publish, including calls without a provider item ID.
        generated = [*generated, *processed.new_items]
    tracker.hydrate_from_state(
        original_input=run_state._original_input,
        generated_items=generated,
        model_responses=run_state._model_responses,
        session_items=session_items,
        unsent_tool_call_ids=get_unsent_tool_call_ids_for_interrupted_state(run_state),
    )


def validate_session_conversation_settings(
    session: Session | None,
    *,
    run_config: RunConfig,
    conversation_id: str | None,
    previous_response_id: str | None,
    auto_previous_response_id: bool,
) -> None:
    if conversation_id is None and previous_response_id is None and not auto_previous_response_id:
        return
    if run_config.run_handoff_input_guardrails and run_config.call_model_input_filter is not None:
        raise UserError(
            "run_handoff_input_guardrails cannot be combined with call_model_input_filter "
            "and server-managed conversations. Earlier filtered inputs cannot be reconstructed. "
            "Use client-managed history or omit call_model_input_filter."
        )
    if session is None:
        return
    raise UserError(
        "Session persistence cannot be combined with conversation_id, "
        "previous_response_id, or auto_previous_response_id."
    )


def validate_output_guardrails_with_server_managed_conversation(
    agent: Agent[Any],
    run_config: RunConfig,
    *,
    conversation_id: str | None,
    previous_response_id: str | None,
    auto_previous_response_id: bool,
) -> None:
    """Reject an output-guardrail run whose rejected history cannot be locally replaced."""
    if conversation_id is None and previous_response_id is None and not auto_previous_response_id:
        return
    if not agent.output_guardrails and not run_config.output_guardrails:
        return
    if isinstance(get_model(agent, run_config), OpenAIChatCompletionsModel):
        # Chat Completions owns its released warn-and-ignore or strict rejection behavior.
        return
    raise UserError(
        "Output guardrails cannot be combined with conversation_id, previous_response_id, "
        "or auto_previous_response_id because rejected output cannot be removed from "
        "server-managed conversation history."
    )


def resolve_trace_settings(
    *,
    run_state: RunState[TContext] | None,
    run_config: RunConfig,
) -> tuple[str, str | None, str | None, dict[str, Any] | None, TracingConfig | None]:
    """Resolve tracing settings, preferring explicit run_config overrides."""
    trace_state: TraceState | None = run_state._trace_state if run_state is not None else None
    default_workflow_name = RunConfig().workflow_name
    workflow_name = run_config.workflow_name

    trace_id: str | None = run_config.trace_id
    group_id: str | None = run_config.group_id
    metadata: dict[str, Any] | None = run_config.trace_metadata
    tracing: TracingConfig | None = run_config.tracing

    if trace_state is not None:
        if workflow_name == default_workflow_name and trace_state.workflow_name:
            workflow_name = trace_state.workflow_name
        if trace_id is None:
            trace_id = trace_state.trace_id
        if group_id is None:
            group_id = trace_state.group_id
        if metadata is None and trace_state.metadata is not None:
            metadata = dict(trace_state.metadata)

    metadata = add_openai_harness_id_to_metadata(
        metadata,
        model_provider=run_config.model_provider,
    )

    return workflow_name, trace_id, group_id, metadata, tracing


def resolve_resumed_context(
    *,
    run_state: RunState[TContext],
    context: RunContextWrapper[TContext] | TContext | None,
) -> RunContextWrapper[TContext]:
    """Return the context wrapper for a resumed run, overriding when provided.

    When an override is supplied, the restored ``RunContextWrapper`` stays
    authoritative. Only its application ``context`` value is replaced so
    run-owned wrapper state (approvals, usage, turn input, tool input, ...)
    survives the override instead of being dropped by a fresh wrapper.
    Nested ``Agent.as_tool()`` resumes should pass the parent application
    context into ``Runner.run`` / ``Runner.run_streamed`` so this same path
    applies there.
    """
    if context is not None:
        existing_context = run_state._context
        if existing_context is not None:
            application_context = (
                context.context if isinstance(context, RunContextWrapper) else context
            )
            if existing_context is not context:
                existing_context.context = application_context
            set_agent_tool_state_scope(existing_context, run_state._agent_tool_state_scope_id)
            run_state._context = existing_context
            return existing_context

        context_wrapper = ensure_context_wrapper(context)
        set_agent_tool_state_scope(context_wrapper, run_state._agent_tool_state_scope_id)
        run_state._context = context_wrapper
        return context_wrapper
    if run_state._context is None:
        run_state._context = ensure_context_wrapper(context)
    set_agent_tool_state_scope(run_state._context, run_state._agent_tool_state_scope_id)
    return run_state._context


def ensure_context_wrapper(
    context: RunContextWrapper[TContext] | TContext | None,
) -> RunContextWrapper[TContext]:
    """Normalize a context value into a RunContextWrapper."""
    if isinstance(context, RunContextWrapper):
        return context
    return RunContextWrapper(context=cast(TContext, context))


def describe_run_state_step(step: object | None) -> str | int | None:
    """Return a debug-friendly label for the current run state step."""
    if step is None:
        return None
    if isinstance(step, NextStepInterruption):
        return "next_step_interruption"
    if isinstance(step, NextStepHandoff):
        return "next_step_handoff"
    if isinstance(step, NextStepFinalOutput):
        return "next_step_final_output"
    if isinstance(step, NextStepRunAgain):
        return "next_step_run_again"
    return type(step).__name__


def build_generated_items_details(
    items: list[RunItem],
    *,
    include_tool_output: bool,
) -> list[dict[str, object]]:
    """Return debug-friendly metadata for generated items."""
    details: list[dict[str, object]] = []
    for idx, item in enumerate(items):
        item_info: dict[str, object] = {"index": idx, "type": item.type}
        if hasattr(item, "raw_item") and isinstance(item.raw_item, dict):
            item_info["raw_type"] = item.raw_item.get("type")
            item_info["name"] = item.raw_item.get("name")
            item_info["call_id"] = item.raw_item.get("call_id")
            if item.type == "tool_call_output_item" and include_tool_output:
                output_str = str(item.raw_item.get("output", ""))[:100]
                item_info["output"] = output_str
        details.append(item_info)
    return details


def build_resumed_stream_debug_extra(
    run_state: RunState[TContext],
    *,
    include_tool_output: bool,
) -> dict[str, object]:
    """Build the logger extra payload when resuming a streamed run."""
    return {
        "current_turn": run_state._current_turn,
        "current_agent": (
            run_state._current_agent.name if run_state._current_agent is not None else None
        ),
        "generated_items_count": len(run_state._generated_items),
        "generated_items_types": [item.type for item in run_state._generated_items],
        "generated_items_details": build_generated_items_details(
            run_state._generated_items,
            include_tool_output=include_tool_output,
        ),
        "current_step_type": describe_run_state_step(run_state._current_step),
    }


def finalize_conversation_tracking(
    result: RunResult,
    *,
    server_conversation_tracker: OpenAIServerConversationTracker | None,
    run_state: RunState | None,
) -> RunResult:
    """Propagate conversation metadata to the result and run state."""
    if server_conversation_tracker is None:
        return result
    result._conversation_id = server_conversation_tracker.conversation_id
    result._previous_response_id = server_conversation_tracker.previous_response_id
    result._auto_previous_response_id = server_conversation_tracker.auto_previous_response_id
    if run_state is not None:
        run_state._conversation_id = server_conversation_tracker.conversation_id
        run_state._previous_response_id = server_conversation_tracker.previous_response_id
        run_state._auto_previous_response_id = server_conversation_tracker.auto_previous_response_id
    return result


def build_interruption_result(
    *,
    result_input: str | list[TResponseInputItem],
    session_items: list[RunItem],
    model_responses: list[ModelResponse],
    current_agent: Agent[Any],
    input_guardrail_results: list[InputGuardrailResult],
    tool_input_guardrail_results: list[ToolInputGuardrailResult],
    tool_output_guardrail_results: list[ToolOutputGuardrailResult],
    context_wrapper: RunContextWrapper[TContext],
    pause_step: NextStepInterruption | NextStepRunAgain,
    processed_response: ProcessedResponse | None,
    tool_use_tracker: AgentToolUseTracker,
    max_turns: int | None,
    current_turn: int,
    generated_items: list[RunItem],
    run_state: RunState | None,
    original_input: str | list[TResponseInputItem],
) -> RunResult:
    """Create a RunResult for an interruption path."""
    if processed_response is not None:
        processed_response.tool_output_guardrail_result_start = None
    identity_root_agent = (
        run_state._starting_agent
        if run_state is not None and run_state._starting_agent is not None
        else current_agent
    )
    result = RunResult(
        input=result_input,
        new_items=session_items,
        raw_responses=model_responses,
        final_output=None,
        _last_agent=current_agent,
        input_guardrail_results=input_guardrail_results,
        output_guardrail_results=(
            list(run_state._output_guardrail_results) if run_state is not None else []
        ),
        tool_input_guardrail_results=tool_input_guardrail_results,
        tool_output_guardrail_results=tool_output_guardrail_results,
        context_wrapper=context_wrapper,
        interruptions=approvals_from_step(pause_step),
        _checkpoint_reason=(
            pause_step.checkpoint_reason if isinstance(pause_step, NextStepRunAgain) else None
        ),
        _last_processed_response=processed_response,
        _tool_use_tracker_snapshot=serialize_tool_use_tracker(
            tool_use_tracker,
            starting_agent=identity_root_agent,
        ),
        max_turns=max_turns,
    )
    result._current_turn = current_turn
    result._model_input_items = list(generated_items)
    result._replay_from_model_input_items = list(generated_items) != list(session_items)
    if run_state is not None:
        result._current_turn_persisted_item_count = run_state._current_turn_persisted_item_count
        result._trace_state = run_state._trace_state
        # The held pending write must survive the result checkpoint: a non-streamed
        # caller serializes ``result.to_state()``, which has no live ``RunState`` to
        # read the declaration from.
        result._pending_session_write = copy.deepcopy(run_state._pending_session_write)
    result._original_input = copy_input_items(original_input)
    return result


def reject_unrecoverable_terminal_state(run_state: RunState | None) -> None:
    """Fail closed when a previous run reached a boundary that cannot safely be resumed.

    This includes failed terminal persistence and a speculative handoff rejected by an input
    guardrail. Resuming would repeat completed work or bypass the failed input check. Reject
    before any Session, sandbox, model, tool, guardrail, or hook work.
    """
    if run_state is not None and (
        run_state._terminal_unrecoverable or run_state._handoff_guardrails_pending
    ):
        raise UserError(
            "This RunState ended at an unrecoverable boundary and cannot be resumed. "
            "Start a new run instead."
        )


def append_model_response_if_new(
    model_responses: list[ModelResponse],
    response: ModelResponse,
) -> None:
    """Append a model response only when it is not already in the list tail."""
    if not model_responses or model_responses[-1] is not response:
        model_responses.append(response)


def input_guardrails_triggered(results: list[InputGuardrailResult]) -> bool:
    """Return True when any guardrail tripwire has fired."""
    return any(result.output.tripwire_triggered for result in results)


def record_cancelled_steer(
    run_state: RunState[Any] | None,
    steer: asyncio.Future[None] | None,
    current_turn: int,
    dispatched_turn: int,
) -> None:
    """Cancellation during cleanup can bypass the normal steering result."""
    if (
        run_state is not None
        and steer is not None
        and steer.done()
        and current_turn == dispatched_turn
    ):
        run_state._current_turn = current_turn


def record_accepted_turn(
    run_state: RunState[Any],
    *,
    next_step: NextStepRunAgain | NextStepInterruption | None,
    current_turn: int,
    model_responses: list[ModelResponse],
    processed_response: ProcessedResponse | None,
    generated_items: list[RunItem],
    session_items: list[RunItem],
    tool_input_guardrail_results: list[ToolInputGuardrailResult],
    tool_output_guardrail_results: list[ToolOutputGuardrailResult],
    tool_use_tracker_snapshot: dict[str, list[str]],
) -> None:
    """Keep the last completed turn on the state a caller may transfer after a failure."""
    _synchronize_accepted_run_state(
        run_state,
        generated_items=generated_items,
        session_items=session_items,
        model_responses=model_responses,
        tool_input_guardrail_results=tool_input_guardrail_results,
        tool_output_guardrail_results=tool_output_guardrail_results,
        current_turn=current_turn,
    )
    run_state._last_processed_response = processed_response
    run_state._mark_generated_items_merged_with_last_processed()
    run_state.set_tool_use_tracker_snapshot(tool_use_tracker_snapshot)
    if next_step is not None:
        run_state._current_step = next_step


def update_run_state_for_interruption(
    *,
    run_state: RunState[TContext],
    model_responses: list[ModelResponse],
    processed_response: ProcessedResponse | None,
    generated_items: list[RunItem],
    session_items: list[RunItem] | None,
    current_turn: int,
    next_step: NextStepInterruption | NextStepRunAgain,
) -> None:
    """Sync run-state fields needed to resume after an interruption."""
    run_state._model_responses = model_responses
    run_state._last_processed_response = processed_response
    run_state._current_step = next_step
    run_state._current_turn = current_turn
    run_state._retain_history(generated_items, session_items)


async def save_turn_items_if_needed(
    *,
    session: Session | None,
    run_state: RunState | None,
    session_persistence_enabled: bool,
    input_guardrail_results: list[InputGuardrailResult],
    items: list[RunItem],
    response_id: str | None,
    store: bool | None = None,
    wrapper: RunContextWrapper[Any] | None = None,
) -> None:
    """Persist turn items when persistence is enabled and guardrails allow it."""
    if not session_persistence_enabled:
        return
    if input_guardrails_triggered(input_guardrail_results):
        return
    if run_state is not None and run_state._current_turn_persisted_item_count > 0:
        return
    await save_result_to_session(
        session,
        [],
        list(items),
        run_state,
        response_id=response_id,
        store=store,
        wrapper=wrapper,
    )


async def save_final_turn_items_after_guardrails(
    *,
    session: Session | None,
    run_state: RunState | None,
    session_persistence_enabled: bool,
    input_guardrail_results: list[InputGuardrailResult],
    items: list[RunItem],
    response_id: str | None,
    reasoning_item_id_policy: ReasoningItemIdPolicy | None = None,
    store: bool | None = None,
    wrapper: RunContextWrapper[Any] | None = None,
) -> int:
    """Persist deferred final-turn items without skipping a partially persisted resumed turn.

    Claim held history only after persistence is enabled and input guardrails permit
    the write. Detached failures retain their checkpoint until the owning terminal
    exit decides whether completion succeeded.
    """
    if session is None or not session_persistence_enabled:
        return 0
    if input_guardrails_triggered(input_guardrail_results):
        return 0
    held_write = take_held_session_write(run_state)
    if not items and held_write is None:
        return 0
    # Whether a held batch is being claimed at all, captured before any dedup empties
    # it: the recovery registration below must stay armed even when the guardrail
    # rebuild already carries the batch.
    settling_held = held_write is not None
    if run_state is not None and run_state._current_turn_persisted_item_count > 0:
        # save_resumed_turn_items owns the dedup, pairing, and recovery arming; the raw
        # held batch rides in so it can arm from its own pre-dedup view.
        run_state._current_turn_persisted_item_count = await save_resumed_turn_items(
            session=session,
            items=items,
            persisted_count=run_state._current_turn_persisted_item_count,
            response_id=response_id,
            reasoning_item_id_policy=run_state._reasoning_item_id_policy,
            store=store,
            wrapper=wrapper,
            run_state=run_state,
            held_write=held_write,
        )
        return run_state._current_turn_persisted_item_count
    held_input = held_session_items_for_save(
        held_write, run_state, items, reasoning_item_id_policy=reasoning_item_id_policy
    )
    if held_input:
        held_input = _held_items_safe_to_settle(
            held_input,
            items,
            reasoning_item_id_policy,
            pending_call_ids=_pending_approval_call_ids(run_state),
        )
    return await save_result_to_session(
        session,
        list(held_input) if held_input else [],
        list(items),
        run_state,
        response_id=response_id,
        reasoning_item_id_policy=reasoning_item_id_policy,
        store=store,
        wrapper=wrapper,
        # A settling held batch always registers, so a crash inside this append fails
        # closed with the batch recorded instead of silently losing it, even when the
        # payload was deduplicated from the append.
        resumed_write_state=run_state if settling_held else None,
        settling_held_batch=settling_held,
    )


def resolve_processed_response(
    *,
    run_state: RunState | None,
    processed_response: ProcessedResponse | None,
) -> ProcessedResponse | None:
    """Return a processed response, falling back to the run state when missing."""
    if processed_response is None and run_state is not None:
        return run_state._last_processed_response
    return processed_response
