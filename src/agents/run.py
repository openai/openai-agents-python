from __future__ import annotations

import asyncio
import contextlib
import contextvars
import warnings
from functools import partial
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

from typing_extensions import Unpack

from . import _debug
from .agent import Agent
from .agent_tool_state import set_agent_tool_state_scope
from .exceptions import (
    AgentsException,
    InputGuardrailTripwireTriggered,
    MaxTurnsExceeded,
    ModelBehaviorError,
    OutputGuardrailTripwireTriggered,
    RunErrorDetails,
    UserError,
    _await_data_redacted_error_boundary,
    _clear_data_redacted_error_traceback,
    _data_redacted_cancellation_source,
    _detach_data_redacted_error_traceback,
    _is_error_data_redacted,
    _is_tool_local_cancellation,
    _mark_error_data_redacted,
    _prepare_data_redacted_error,
    _raise_data_redacted_error,
    _SandboxSnapshotConflictError,
)
from .guardrail import (
    InputGuardrailResult,
    OutputGuardrailResult,
)
from .items import (
    InputItem,
    ItemHelpers,
    ModelResponse,
    RunItem,
    TResponseInputItem,
)
from .lifecycle import RunHooks
from .logger import log_model_and_tool_action_warning, log_tool_action_warning, logger
from .memory import Session
from .models import _persistent_reasoning
from .result import RunResult, RunResultStreaming
from .run_config import (
    DEFAULT_MAX_TURNS,
    CallModelData,
    CallModelInputFilter,
    ModelInputData,
    OutputGuardrailBlockedMessageArgs,
    OutputGuardrailBlockedMessageFormatter,
    ReasoningItemIdPolicy,
    RemoteRunInputQueue,
    RunConfig,
    RunInputMessage,
    RunInputQueue,
    RunInputRecovery,
    RunOptions,
    ToolErrorFormatter,
    ToolErrorFormatterArgs,
    ToolExecutionConfig,
    ToolNameCollisionPolicy as ToolNameCollisionPolicy,
    ToolNotFoundBehavior,
)
from .run_context import RunContextWrapper, TContext
from .run_error_handlers import RunErrorHandlers
from .run_input_queue._buffer import _input_queue_scope, _RunInputBuffer
from .run_internal._asyncio_progress import wait_for_owned_tasks
from .run_internal.agent_bindings import bind_public_agent
from .run_internal.agent_runner_helpers import (
    append_model_response_if_new,
    attach_usage_to_span,
    build_interruption_result,
    build_resumed_stream_debug_extra,
    ensure_context_wrapper,
    finalize_conversation_tracking,
    hydrate_server_conversation_tracker,
    input_guardrails_triggered,
    record_accepted_turn,
    record_cancelled_steer,
    reject_unrecoverable_terminal_state,
    resolve_processed_response,
    resolve_resumed_context,
    resolve_resumed_conversation_settings,
    resolve_trace_settings,
    save_final_turn_items_after_guardrails,
    save_turn_items_if_needed,
    should_cancel_parallel_model_task_on_input_guardrail_trip,
    start_span_usage,
    track_span_usage,
    update_run_state_for_interruption,
    validate_output_guardrails_with_server_managed_conversation,
    validate_session_conversation_settings,
)
from .run_internal.agent_tool_configuration import agent_tool_configuration_run
from .run_internal.approvals import approvals_from_step
from .run_internal.blocked_output import (
    OUTPUT_GUARDRAIL_BLOCKED_TOOL_OUTPUT,
    _blocked_output_failure_items,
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
from .run_internal.error_handlers import (
    attach_generic_agent_error,
    build_run_error_data,
    resolve_run_error_handler_result,
)
from .run_internal.guardrails import (
    RunSettingsCheck,
    input_guardrail_tool_gate_scope,
    track_input_guardrail_task,
    validate_provider_output,
)
from .run_internal.items import (
    copy_input_items,
    ensure_nested_history_run_item_occurrence_key,
    normalize_resumed_input,
    prepare_initial_guardrail_input,
    reconcile_nested_history_owned_input_after_rewrite,
)
from .run_internal.live_input import RemoteConsumer
from .run_internal.model_provider_lifecycle import (
    _close_runner_owned_model_provider,
    _normalize_run_config_for_runner,
)
from .run_internal.model_retry import _ModelSteered
from .run_internal.oai_conversation import OpenAIServerConversationTracker
from .run_internal.prompt_cache_key import PromptCacheKeyResolver
from .run_internal.resume_progress import (
    _begin_ordinary_turn,
    _join_owned_work,
    _ResumeProgress,
    _run_with_response_owner,
    _stream_loop,
)
from .run_internal.run_cancellation import (
    _cancel_and_drain_turn_tasks,
    _create_callback_task,
    _current_owner,
    _in_run_scope,
    _IndependentRunnerScope,
    _owner_cancelled,
    _preserve_run_failure,
    _raise_if_stopped,
    _reraise_redacted_task_cancellation,
    _run_cleanup,
    _run_scoped,
)
from .run_internal.run_grouping import resolve_run_grouping_id
from .run_internal.run_loop import (
    _PreparedTurn,
    _safe_redacted_persistence_error,
    _ToolTaskCancellation,
    check_pending_input,
    cleanup_models_after_run,
    finalize_max_turns_handler_output,
    get_output_schema,
    handoff_input_check,
    preserve_tool_task_cancellation,
    resolve_interrupted_turn,
    run_input_guardrails,
    run_output_guardrails,
    run_single_turn,
    start_streaming,
    validate_run_hooks,
)
from .run_internal.run_steps import (
    NextStepFinalOutput,
    NextStepHandoff,
    NextStepInterruption,
    NextStepRunAgain,
    ProcessedResponse,
    SingleStepResult,
)
from .run_internal.script_sessions import ScriptSessions
from .run_internal.session_persistence import (
    _is_plain_function_batch,
    _session_get_items,
    _session_history_scope,
    _session_history_stale,
    _withhold_recovered_live_answer,
    admit_pending_input,
    commit_server_response,
    defer_interrupted_session_write,
    discard_held_current_response,
    discard_unaccepted_input,
    extend_held_session_write,
    persist_resumed_turn,
    persist_session_items_for_guardrail_trip,
    prepare_input_with_session,
    reconcile_nested_history_owned_session_item_refs,
    resume_pending_session_write,
    resumed_failure_items,
    resumed_response_store,
    resumed_turn_items,
    save_result_to_session,
    session_items_for_turn,
    take_held_session_write,
    update_run_state_after_resume,
)
from .run_internal.tool_use_tracker import (
    AgentToolUseTracker,
    hydrate_tool_use_tracker,
    serialize_tool_use_tracker,
)
from .run_state import RunState
from .sandbox.memory.rollouts import terminal_metadata_for_exception
from .sandbox.runtime import SandboxRuntime
from .sandbox.runtime_session_manager import _sibling_snapshot_cleanup
from .skills._selection import skill_selection_scope
from .skills._tracing import track_skill_deliveries
from .tool import _computer_run_scope, _dispose_run_computers
from .tool_guardrails import ToolInputGuardrailResult, ToolOutputGuardrailResult
from .tracing import (
    Span,
    SpanError,
    agent_span,
    custom_span,
    get_current_trace,
    task_span,
    turn_span,
)
from .tracing.config import include_task_and_turn_spans
from .tracing.context import TraceCtxManager, create_trace_for_run
from .tracing.provider import _reset_runner_agent_span, _start_runner_agent_span
from .tracing.span_data import AgentSpanData, TaskSpanData
from .util import _error_tracing
from .util._asyncio_tasks import _consume_future_exception

DEFAULT_AGENT_RUNNER: AgentRunner = None  # type: ignore
# the value is set at the end of the module

__all__ = [
    "AgentRunner",
    "Runner",
    "RunConfig",
    "RemoteRunInputQueue",
    "RunInputMessage",
    "RunInputQueue",
    "RunInputRecovery",
    "RunOptions",
    "RunState",
    "RunContextWrapper",
    "ModelInputData",
    "CallModelData",
    "CallModelInputFilter",
    "OutputGuardrailBlockedMessageArgs",
    "OutputGuardrailBlockedMessageFormatter",
    "ToolNameCollisionPolicy",
    "ReasoningItemIdPolicy",
    "ToolExecutionConfig",
    "ToolErrorFormatter",
    "ToolErrorFormatterArgs",
    "ToolNotFoundBehavior",
    "DEFAULT_MAX_TURNS",
    "set_default_agent_runner",
    "get_default_agent_runner",
]


def set_default_agent_runner(runner: AgentRunner | None) -> None:
    """
    WARNING: this class is experimental and not part of the public API
    It should not be used directly.
    """
    global DEFAULT_AGENT_RUNNER
    DEFAULT_AGENT_RUNNER = runner if runner is not None else AgentRunner()


def get_default_agent_runner() -> AgentRunner:
    """
    WARNING: this class is experimental and not part of the public API
    It should not be used directly.
    """
    global DEFAULT_AGENT_RUNNER
    return DEFAULT_AGENT_RUNNER


def _sandbox_memory_rollout_id(
    *,
    run_config: RunConfig,
    conversation_id: str | None,
    session: Session | None,
) -> str | None:
    if run_config.sandbox is None:
        return None
    return resolve_run_grouping_id(
        conversation_id=conversation_id,
        session=session,
        group_id=run_config.group_id,
    )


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


def _validate_initial_session(
    session: Session | None,
    conversation_id: str | None,
    agent: Agent[Any],
    run_config: RunConfig,
    input: str | list[TResponseInputItem] | RunState[Any],
    has_hooks: bool,
) -> RunSettingsCheck | None:
    expired = False
    if isinstance(input, RunState):
        if conversation_id is None:
            conversation_id = input._conversation_id
        # A saved approval can follow an expiry or an update from an earlier response.
        for response in input._model_responses:
            if response._configuration_updates:
                validate_provider_output(response)
            if response.checkpoint_reason == "reasoning_deadline_exceeded":
                expired = True
    if _persistent_reasoning.supports_session(session, conversation_id):
        if not isinstance(input, RunState):
            return None
        return partial(_persistent_reasoning.validate_worker_deadline, required=expired)
    if isinstance(input, RunState):
        # Approved work can run before the next model call, even after an opt-out.
        history = _persistent_reasoning.has_provider_history(
            input._original_input, input._session_items
        ) or (_persistent_reasoning.has_provider_history(input._pending_input))
    else:
        history = _persistent_reasoning.has_provider_history(input)
    # Start hooks can change the mode. Each request checks the resolved settings again.
    settings = (
        None
        if has_hooks or agent.hooks is not None
        else agent.model_settings._resolve_for_run(run_config.model_settings)
    )
    _persistent_reasoning.validate_conversations(settings, has_history=history)
    return _persistent_reasoning.validate_conversations


class Runner:
    @classmethod
    async def run(
        cls,
        starting_agent: Agent[TContext],
        input: str | list[TResponseInputItem] | RunState[TContext],
        *,
        context: TContext | None = None,
        max_turns: int | None = DEFAULT_MAX_TURNS,
        hooks: RunHooks[TContext] | None = None,
        run_config: RunConfig | dict[str, Any] | None = None,
        error_handlers: RunErrorHandlers[TContext] | None = None,
        previous_response_id: str | None = None,
        auto_previous_response_id: bool = False,
        conversation_id: str | None = None,
        session: Session | None = None,
    ) -> RunResult:
        """
        Run a workflow starting at the given agent.

        The runner calls the model, runs tools and follows handoffs until the
        agent produces a final answer, a tool needs approval or the model pauses
        at a checkpoint. A progress response with ``end_turn=False`` requests
        another turn within the original ``max_turns`` limit.
        With ``RunConfig.input_queue``, a queued follow-up can start another
        turn after an answer. When using a ``RemoteRunInputQueue``, the runner
        acquires and releases the queue automatically. Keep the storage client
        open until the run returns.

        If ``result.checkpoint_reason`` is set, ``final_output`` is ``None`` and
        ``interruptions`` is empty. Save ``result.to_state()`` without approving
        anything. Resume with the saved state when the provider can continue.
        The next request uses one of the remaining turns.

        The runner calls ``RunHooks.on_agent_end`` and ``AgentHooks.on_end`` before
        it runs output guardrails for each answer. These hooks and checks can run more
        than once. Await ``Runner.run()`` before publishing ``result.final_output``.

        In two cases, the agent may raise an exception:

          1. If the max_turns is exceeded, a MaxTurnsExceeded exception is raised unless handled.
          2. If a guardrail tripwire is triggered, the matching tripwire exception is raised,
             e.g. InputGuardrailTripwireTriggered or OutputGuardrailTripwireTriggered.

        Note:
            By default, handoffs skip the destination's input guardrails. Set
            ``RunConfig.run_handoff_input_guardrails`` to run them before its first model call.

        Args:
            starting_agent: The starting agent to run.
            input: The initial input to the agent. You can pass a single string for a
                user message, or a list of input items.
            context: The context to run the agent with.
            max_turns: The maximum number of turns to run the agent for. A turn is
                defined as one AI invocation (including any tool calls that might occur).
                Pass ``None`` to disable the turn limit.
            hooks: An object that receives callbacks on various lifecycle events.
            run_config: Global settings for the entire agent run.
            error_handlers: Error handlers keyed by error kind.
            previous_response_id: The ID of the previous response. If using OpenAI
                models via the Responses API, this allows you to skip passing in input
                from the previous turn.
            auto_previous_response_id: If True, enable Responses API response chaining
                automatically for the first turn even when no
                ``previous_response_id`` is supplied yet.
            conversation_id: The conversation ID
                (https://platform.openai.com/docs/guides/conversation-state?api-mode=responses).
                If provided, the conversation will be used to read and write items.
                Every agent will have access to the conversation history so far,
                and its output items will be written to the conversation.
                We recommend only using this if you are exclusively using OpenAI models;
                other model providers don't write to the Conversation object,
                so you'll end up having partial conversations stored.
            session: A session for automatic conversation history management.

        Returns:
            A run result with the final output, pending approvals or a checkpoint.
        """

        runner = DEFAULT_AGENT_RUNNER
        redacted_error: BaseException | None = None
        try:
            return await _run_scoped(
                runner.run,
                starting_agent,
                input,
                context=context,
                max_turns=max_turns,
                hooks=hooks,
                run_config=run_config,
                error_handlers=error_handlers,
                previous_response_id=previous_response_id,
                auto_previous_response_id=auto_previous_response_id,
                conversation_id=conversation_id,
                session=session,
            )
        except BaseException as error:
            if not _is_error_data_redacted(error):
                raise
            _detach_data_redacted_error_traceback(error)
            redacted_error = error

        starting_agent = cast(Any, None)
        input = cast(Any, None)
        context = cast(Any, None)
        hooks = cast(Any, None)
        run_config = cast(Any, None)
        error_handlers = cast(Any, None)
        previous_response_id = None
        auto_previous_response_id = cast(Any, None)
        conversation_id = None
        session = cast(Any, None)
        runner = cast(Any, None)
        assert redacted_error is not None
        _raise_data_redacted_error(redacted_error)

    @classmethod
    def run_sync(
        cls,
        starting_agent: Agent[TContext],
        input: str | list[TResponseInputItem] | RunState[TContext],
        *,
        context: TContext | None = None,
        max_turns: int | None = DEFAULT_MAX_TURNS,
        hooks: RunHooks[TContext] | None = None,
        run_config: RunConfig | dict[str, Any] | None = None,
        error_handlers: RunErrorHandlers[TContext] | None = None,
        previous_response_id: str | None = None,
        auto_previous_response_id: bool = False,
        conversation_id: str | None = None,
        session: Session | None = None,
    ) -> RunResult:
        """
        Run a workflow synchronously, starting at the given agent.

        Note:
            This just wraps the `run` method, so it will not work if there's already an
            event loop (e.g. inside an async function, or in a Jupyter notebook or async
            context like FastAPI). For those cases, use the `run` method instead.

        The runner calls the model, runs tools and follows handoffs until the
        agent produces a final answer, a tool needs approval or the model pauses
        at a checkpoint. A progress response with ``end_turn=False`` requests
        another turn within the original ``max_turns`` limit.
        With ``RunConfig.input_queue``, a queued follow-up can start another
        turn after an answer. When using a ``RemoteRunInputQueue``, the runner
        acquires and releases the queue automatically. Keep the storage client
        open until the run returns.

        If ``result.checkpoint_reason`` is set, ``final_output`` is ``None`` and
        ``interruptions`` is empty. Save ``result.to_state()`` without approving
        anything. Resume with the saved state when the provider can continue.
        The next request uses one of the remaining turns.

        As in ``Runner.run()``, end hooks and output guardrails can run for several
        answers. Wait for ``run_sync()`` to return before publishing ``result.final_output``.

        In two cases, the agent may raise an exception:

          1. If the max_turns is exceeded, a MaxTurnsExceeded exception is raised unless handled.
          2. If a guardrail tripwire is triggered, the matching tripwire exception is raised,
             e.g. InputGuardrailTripwireTriggered or OutputGuardrailTripwireTriggered.

        Note:
            By default, handoffs skip the destination's input guardrails. Set
            ``RunConfig.run_handoff_input_guardrails`` to run them before its first model call.

        Args:
            starting_agent: The starting agent to run.
            input: The initial input to the agent. You can pass a single string for a
                user message, or a list of input items.
            context: The context to run the agent with.
            max_turns: The maximum number of turns to run the agent for. A turn is
                defined as one AI invocation (including any tool calls that might occur).
                Pass ``None`` to disable the turn limit.
            hooks: An object that receives callbacks on various lifecycle events.
            run_config: Global settings for the entire agent run.
            error_handlers: Error handlers keyed by error kind.
            previous_response_id: The ID of the previous response, if using OpenAI
                models via the Responses API, this allows you to skip passing in input
                from the previous turn.
            auto_previous_response_id: If True, enable Responses API response chaining
                automatically for the first turn even when no
                ``previous_response_id`` is supplied yet.
            conversation_id: The ID of the stored conversation, if any.
            session: A session for automatic conversation history management.

        Returns:
            A run result with the final output, pending approvals or a checkpoint.
        """

        runner = DEFAULT_AGENT_RUNNER
        redacted_error: BaseException | None = None
        try:
            return runner.run_sync(
                starting_agent,
                input,
                context=context,
                max_turns=max_turns,
                hooks=hooks,
                run_config=run_config,
                error_handlers=error_handlers,
                previous_response_id=previous_response_id,
                conversation_id=conversation_id,
                session=session,
                auto_previous_response_id=auto_previous_response_id,
            )
        except BaseException as error:
            if not _is_error_data_redacted(error):
                raise
            _detach_data_redacted_error_traceback(error)
            redacted_error = error

        starting_agent = cast(Any, None)
        input = cast(Any, None)
        context = cast(Any, None)
        hooks = cast(Any, None)
        run_config = cast(Any, None)
        error_handlers = cast(Any, None)
        previous_response_id = None
        auto_previous_response_id = cast(Any, None)
        conversation_id = None
        session = cast(Any, None)
        runner = cast(Any, None)
        assert redacted_error is not None
        _raise_data_redacted_error(redacted_error)

    @classmethod
    def run_streamed(
        cls,
        starting_agent: Agent[TContext],
        input: str | list[TResponseInputItem] | RunState[TContext],
        context: TContext | None = None,
        max_turns: int | None = DEFAULT_MAX_TURNS,
        hooks: RunHooks[TContext] | None = None,
        run_config: RunConfig | dict[str, Any] | None = None,
        previous_response_id: str | None = None,
        auto_previous_response_id: bool = False,
        conversation_id: str | None = None,
        session: Session | None = None,
        *,
        error_handlers: RunErrorHandlers[TContext] | None = None,
    ) -> RunResultStreaming:
        """
        Run a workflow starting at the given agent in streaming mode.

        The returned result object contains a method you can use to stream semantic
        events as they are generated.

        The runner calls the model, runs tools and follows handoffs until the
        agent produces a final answer, a tool needs approval or the model pauses
        at a checkpoint. A progress response with ``end_turn=False`` requests
        another turn within the original ``max_turns`` limit.
        With ``RunConfig.input_queue``, a queued follow-up can start another
        turn after an answer. If you pass a ``RemoteRunInputQueue``, enter
        ``async with queue.consumer():`` before calling ``run_streamed()`` and
        consume all events inside that scope. See ``RemoteRunInputQueue.consumer``
        for an example. Wait for the scope to exit before publishing the answer.

        Finish reading ``result.stream_events()`` before checking the outcome.
        ``result.is_complete`` can be true even when the run paused.
        If ``result.checkpoint_reason`` is set, ``final_output`` is ``None`` and
        ``interruptions`` is empty. Save ``result.to_state()`` without approving
        anything. Resume with the saved state when the provider can continue.
        The next request uses one of the remaining turns.

        The runner calls ``RunHooks.on_agent_end`` and ``AgentHooks.on_end`` before
        it runs output guardrails for each answer. These hooks and checks can run
        more than once. A message event can arrive before the checks finish. Wait
        for the stream to end before publishing ``result.final_output``.

        In two cases, the agent may raise an exception:

          1. If the max_turns is exceeded, a MaxTurnsExceeded exception is raised unless handled.
          2. If a guardrail tripwire is triggered, the matching tripwire exception is raised,
             e.g. InputGuardrailTripwireTriggered or OutputGuardrailTripwireTriggered.

        Note:
            By default, handoffs skip the destination's input guardrails. Set
            ``RunConfig.run_handoff_input_guardrails`` to run them before its first model call.

        Args:
            starting_agent: The starting agent to run.
            input: The initial input to the agent. You can pass a single string for a
                user message, or a list of input items.
            context: The context to run the agent with.
            max_turns: The maximum number of turns to run the agent for. A turn is
                defined as one AI invocation (including any tool calls that might occur).
                Pass ``None`` to disable the turn limit.
            hooks: An object that receives callbacks on various lifecycle events.
            run_config: Global settings for the entire agent run.
            error_handlers: Error handlers keyed by error kind.
            previous_response_id: The ID of the previous response, if using OpenAI
                models via the Responses API, this allows you to skip passing in input
                from the previous turn.
            auto_previous_response_id: If True, enable Responses API response chaining
                automatically for the first turn even when no
                ``previous_response_id`` is supplied yet.
            conversation_id: The ID of the stored conversation, if any.
            session: A session for automatic conversation history management.

        Returns:
            A result object that contains data about the run, as well as a method to
            stream events.
        """

        runner = DEFAULT_AGENT_RUNNER
        try:
            return runner.run_streamed(
                starting_agent,
                input,
                context=context,
                max_turns=max_turns,
                hooks=hooks,
                run_config=run_config,
                error_handlers=error_handlers,
                previous_response_id=previous_response_id,
                auto_previous_response_id=auto_previous_response_id,
                conversation_id=conversation_id,
                session=session,
            )
        except UserError as error:
            if not _is_error_data_redacted(error):
                raise
            _detach_data_redacted_error_traceback(error)
            failure = error
        del runner, starting_agent, input, context, hooks, run_config, error_handlers, session
        del previous_response_id, conversation_id
        _raise_data_redacted_error(failure)


class AgentRunner:
    """
    WARNING: this class is experimental and not part of the public API
    It should not be used directly or subclassed.
    """

    async def run(
        self,
        starting_agent: Agent[TContext],
        input: str | list[TResponseInputItem] | RunState[TContext],
        **kwargs: Unpack[RunOptions[TContext]],
    ) -> RunResult:
        run_config, owns_model_provider = _normalize_run_config_for_runner(kwargs.get("run_config"))
        cast(dict[str, Any], kwargs)["run_config"] = run_config
        redacted_error: BaseException | None = None
        input_queue: _RunInputBuffer | None = None
        configured_queue = None
        result: RunResult | None = None
        # Mask caller tracing before any run-owned preparation or cleanup can execute.
        try:
            async with (
                _sibling_snapshot_cleanup(
                    input if isinstance(input, RunState) else None, run_config
                ),
                contextlib.AsyncExitStack() as trace_stack,
            ):
                failed = True
                try:
                    if run_config.tracing_disabled:
                        workflow_name, trace_id, group_id, metadata, tracing = (
                            resolve_trace_settings(
                                run_state=input if isinstance(input, RunState) else None,
                                run_config=run_config,
                            )
                        )
                        trace_stack.enter_context(
                            TraceCtxManager(
                                workflow_name=workflow_name,
                                trace_id=trace_id,
                                group_id=group_id,
                                metadata=metadata,
                                tracing=tracing,
                                disabled=True,
                            )
                        )
                    if isinstance(input, RunState):
                        input._validate_handoff_guardrails(run_config.run_handoff_input_guardrails)
                    configuration_agent = (
                        input._current_agent
                        if isinstance(input, RunState) and input._current_agent is not None
                        else starting_agent
                    )
                    settings_check = _validate_initial_session(
                        kwargs.get("session"),
                        kwargs.get("conversation_id"),
                        configuration_agent,
                        run_config,
                        input,
                        kwargs.get("hooks") is not None,
                    )
                    configured_queue = run_config.input_queue
                    if isinstance(configured_queue, RemoteRunInputQueue):
                        await trace_stack.enter_async_context(configured_queue.consumer())
                        input_queue = configured_queue._bind()
                    else:
                        input_queue = configured_queue
                    steer = trace_stack.enter_context(
                        _input_queue_scope(input_queue, recover=not isinstance(input, RunState))
                    )

                    @ScriptSessions().track()
                    async def run_body() -> RunResult:
                        # The response owner can run this body in a separate task.
                        async with contextlib.AsyncExitStack() as resources:
                            return await self._run_impl(
                                starting_agent, input, resources, input_queue, steer, **kwargs
                            )

                    with (
                        _session_history_scope(
                            kwargs.get("session"), input if isinstance(input, RunState) else None
                        ),
                        agent_tool_configuration_run(configuration_agent),
                        input_guardrail_tool_gate_scope(
                            should_cancel_parallel_model_task_on_input_guardrail_trip,
                            settings_check=settings_check,
                            run_state=input if isinstance(input, RunState) else None,
                        ),
                    ):
                        result = await _run_with_response_owner(
                            input if isinstance(input, RunState) else None,
                            run_body,
                        )
                        result._session_history_stale = _session_history_stale()
                        failed = False
                        return result
                finally:
                    if owns_model_provider:
                        with _preserve_run_failure(failed):
                            await _run_cleanup(
                                "protected",
                                _close_runner_owned_model_provider,
                                run_config.model_provider,
                            )
                    if not failed and input_queue is not None and input_queue._in_flight:
                        # Deliver cleanup cancellation before handing off the state.
                        await asyncio.sleep(0)
                        input_queue._in_flight.clear()
                    if not failed and isinstance(input_queue, RemoteConsumer):
                        input_queue.transferred()

        except BaseException as error:
            # Marked cancellations and process-control exceptions also require redaction.
            if not _is_error_data_redacted(error):
                raise
            _detach_data_redacted_error_traceback(error)
            redacted_error = error

        # Cleanup can fail after a result is ready. Keep both objects out of this traceback.
        del configured_queue, result
        input_queue = None
        self = cast(Any, None)
        starting_agent = cast(Any, None)
        input = cast(Any, None)
        run_config = cast(Any, None)
        cast(dict[str, Any], kwargs).clear()
        assert redacted_error is not None
        _detach_data_redacted_error_traceback(redacted_error)
        _raise_data_redacted_error(redacted_error)

    async def _run_impl(
        self,
        starting_agent: Agent[TContext],
        input: str | list[TResponseInputItem] | RunState[TContext],
        resources: contextlib.AsyncExitStack,
        input_queue: _RunInputBuffer | None,
        steer: asyncio.Future[None] | None,
        **kwargs: Unpack[RunOptions[TContext]],
    ) -> RunResult:
        context = kwargs.get("context")
        max_turns = kwargs.get("max_turns", DEFAULT_MAX_TURNS)
        hooks = cast(RunHooks[TContext], validate_run_hooks(kwargs.get("hooks")))
        run_config = kwargs.get("run_config")
        error_handlers = kwargs.get("error_handlers")
        previous_response_id = kwargs.get("previous_response_id")
        auto_previous_response_id = kwargs.get("auto_previous_response_id", False)
        conversation_id = kwargs.get("conversation_id")
        session = kwargs.get("session")

        run_config = cast(RunConfig, run_config)

        is_resumed_state = isinstance(input, RunState)
        if isinstance(input_queue, RemoteConsumer) and not is_resumed_state:
            steer = await input_queue.prepare(initial=True)
        run_state: RunState[TContext] | None = (
            cast(RunState[TContext], input) if is_resumed_state else None
        )
        resuming_continuation = run_state is not None and isinstance(
            run_state._current_step, NextStepInterruption | NextStepRunAgain
        )
        resolved_reasoning_item_id_policy: ReasoningItemIdPolicy | None = (
            run_config.reasoning_item_id_policy
            if run_config.reasoning_item_id_policy is not None
            else (run_state._reasoning_item_id_policy if run_state is not None else None)
        )
        if run_state is not None:
            run_state._reasoning_item_id_policy = resolved_reasoning_item_id_policy
        starting_input = input if not is_resumed_state else None
        session_reasoning_ids: set[str] = set()
        original_user_input: str | list[TResponseInputItem] | None = None
        session_input_items_for_persistence: list[TResponseInputItem] | None = (
            [] if (session is not None and is_resumed_state) else None
        )
        # Track the most recent input batch we persisted so conversation-lock retries can rewind
        # exactly those items (and not the full history).
        last_saved_input_snapshot_for_rewind: list[TResponseInputItem] | None = None

        if is_resumed_state and run_state is not None:
            (
                conversation_id,
                previous_response_id,
                auto_previous_response_id,
            ) = resolve_resumed_conversation_settings(
                run_state=run_state,
                conversation_id=conversation_id,
                previous_response_id=previous_response_id,
                auto_previous_response_id=auto_previous_response_id,
            )
            validate_session_conversation_settings(
                session,
                run_config=run_config,
                conversation_id=conversation_id,
                previous_response_id=previous_response_id,
                auto_previous_response_id=auto_previous_response_id,
            )
            starting_input = run_state._original_input
            original_user_input = copy_input_items(run_state._original_input)

            context_wrapper = resolve_resumed_context(
                run_state=run_state,
                context=context,
            )
            await resources.enter_async_context(_computer_run_scope(context_wrapper))
            context_wrapper._resolve_function_approval_owners(starting_agent)
            context = context_wrapper.context

            reject_unrecoverable_terminal_state(run_state)
            await resume_pending_session_write(
                run_state, session, wrapper=context_wrapper, defer_held=True
            )
            max_turns = run_state._max_turns
        else:
            raw_input = cast(str | list[TResponseInputItem], input)
            original_user_input = raw_input

            validate_session_conversation_settings(
                session,
                run_config=run_config,
                conversation_id=conversation_id,
                previous_response_id=previous_response_id,
                auto_previous_response_id=auto_previous_response_id,
            )
            context_wrapper = ensure_context_wrapper(context)
            await resources.enter_async_context(_computer_run_scope(context_wrapper))
            context_wrapper._resolve_function_approval_owners(starting_agent)
            context = context_wrapper.context
            set_agent_tool_state_scope(context_wrapper, uuid4().hex)

            server_manages_conversation = (
                conversation_id is not None
                or previous_response_id is not None
                or auto_previous_response_id
            )

            if server_manages_conversation:
                prepared_input, _ = await prepare_input_with_session(
                    raw_input,
                    session,
                    run_config.session_input_callback,
                    run_config.session_settings,
                    include_history_in_prepared_input=False,
                    preserve_dropped_new_items=True,
                    reasoning_item_id_policy=resolved_reasoning_item_id_policy,
                    wrapper=context_wrapper,
                )
                original_input_for_state = raw_input
                session_input_items_for_persistence = []
            else:
                (
                    prepared_input,
                    session_input_items_for_persistence,
                ) = await prepare_input_with_session(
                    raw_input,
                    session,
                    run_config.session_input_callback,
                    run_config.session_settings,
                    reasoning_item_id_policy=resolved_reasoning_item_id_policy,
                    wrapper=context_wrapper,
                    session_reasoning_ids=session_reasoning_ids,
                )
                original_input_for_state = prepared_input

        # Check whether to enable OpenAI server-managed conversation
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
        session_persistence_enabled = session is not None and server_conversation_tracker is None
        memory_input_items_for_persistence = (
            list(session_input_items_for_persistence)
            if session_persistence_enabled and session_input_items_for_persistence is not None
            else None
        )

        if server_conversation_tracker is not None and is_resumed_state and run_state is not None:
            session_input_items: list[TResponseInputItem] | None = None
            if session is not None:
                try:
                    session_input_items = await _session_get_items(
                        session,
                        wrapper=context_wrapper,
                    )
                except Exception:
                    session_input_items = None
            hydrate_server_conversation_tracker(
                server_conversation_tracker, run_state, session_input_items
            )

        tool_use_tracker = AgentToolUseTracker()
        if is_resumed_state and run_state is not None:
            hydrate_tool_use_tracker(tool_use_tracker, run_state, starting_agent)

        (
            trace_workflow_name,
            trace_id,
            trace_group_id,
            trace_metadata,
            trace_config,
        ) = resolve_trace_settings(run_state=run_state, run_config=run_config)

        # Disabled tracing already covers the complete run in AgentRunner.run.
        # Keep enabled tracing's existing preparation and resume boundaries.
        with (
            contextlib.nullcontext()
            if run_config.tracing_disabled
            else TraceCtxManager(
                workflow_name=trace_workflow_name,
                trace_id=trace_id,
                group_id=trace_group_id,
                metadata=trace_metadata,
                tracing=trace_config,
                disabled=run_config.tracing_disabled,
                trace_state=run_state._trace_state if run_state is not None else None,
                reattach_resumed_trace=is_resumed_state,
            ),
            track_span_usage(),
            skill_selection_scope(),
            track_skill_deliveries(
                disabled=run_config.tracing_disabled
                or not include_task_and_turn_spans(run_config.tracing)
            ),
        ):
            if is_resumed_state and run_state is not None:
                run_state.set_trace(get_current_trace())
                current_turn = run_state._current_turn
                raw_original_input = run_state._original_input
                original_input = normalize_resumed_input(
                    raw_original_input,
                    reasoning_item_id_policy=resolved_reasoning_item_id_policy,
                    session_reasoning_ids=run_state._session_reasoning_item_ids,
                )
                (
                    original_input,
                    run_state._nested_history_owned_session_item_refs,
                ) = reconcile_nested_history_owned_input_after_rewrite(
                    raw_original_input,
                    original_input,
                    run_state._nested_history_owned_session_item_refs,
                )
                run_state._original_input = copy_input_items(original_input)
                # Copy every list adopted from the state: the run appends to these, and
                # the caller still owns the state as a resumable snapshot.
                generated_items = list(run_state._generated_items)
                session_items = list(run_state._session_items)
                model_responses = list(run_state._model_responses)
                # Cast to the correct type since we know this is TContext
                context_wrapper = cast(RunContextWrapper[TContext], run_state._context)
            else:
                current_turn = 0
                original_input = copy_input_items(original_input_for_state)
                generated_items = []
                session_items = []
                model_responses = []
                run_state = RunState(
                    context=context_wrapper,
                    original_input=original_input,
                    starting_agent=starting_agent,
                    max_turns=max_turns,
                    conversation_id=conversation_id,
                    previous_response_id=previous_response_id,
                    auto_previous_response_id=auto_previous_response_id,
                )
                run_state._session_reasoning_item_ids = frozenset(session_reasoning_ids)
                run_state._reasoning_item_id_policy = resolved_reasoning_item_id_policy
                run_state.set_trace(get_current_trace())

            run_state._requires_handoff_input_guardrails = run_config.run_handoff_input_guardrails
            use_task_and_turn_spans = include_task_and_turn_spans(run_config.tracing)
            current_task_span: Span[TaskSpanData] | None = (
                task_span(name=trace_workflow_name) if use_task_and_turn_spans else None
            )
            if current_task_span is not None:
                current_task_span.start(mark_as_current=True)
            task_usage_delta = start_span_usage(context_wrapper.usage)
            resume = None
            if is_resumed_state and (owner := _current_owner()) is not None:
                resume = owner.resume = _ResumeProgress(run_state)

            try:
                sandbox_runtime = SandboxRuntime(
                    starting_agent=starting_agent,
                    run_config=run_config,
                    rollout_id=_sandbox_memory_rollout_id(
                        run_config=run_config,
                        conversation_id=conversation_id,
                        session=session,
                    ),
                    run_state=run_state,
                )
                resources.enter_context(sandbox_runtime._session_manager.agent_tool_scope())
                prompt_cache_key_resolver = PromptCacheKeyResolver.from_run_state(
                    run_state=run_state,
                )

                completed_result: RunResult | None = None
                run_exception: BaseException | None = None

                def _with_reasoning_item_id_policy(result: RunResult) -> RunResult:
                    result._reasoning_item_id_policy = resolved_reasoning_item_id_policy
                    if run_state is not None:
                        run_state._reasoning_item_id_policy = resolved_reasoning_item_id_policy
                    return result

                def _tool_use_tracker_snapshot() -> dict[str, list[str]]:
                    identity_root_agent = starting_agent
                    if run_state is not None and run_state._starting_agent is not None:
                        identity_root_agent = run_state._starting_agent
                    return serialize_tool_use_tracker(
                        tool_use_tracker,
                        starting_agent=identity_root_agent,
                    )

                def _finalize_result(result: RunResult) -> RunResult:
                    nonlocal completed_result
                    result._starting_agent_for_state = (
                        run_state._starting_agent
                        if run_state is not None and run_state._starting_agent is not None
                        else starting_agent
                    )
                    finalized_result = finalize_conversation_tracking(
                        _with_reasoning_item_id_policy(result),
                        server_conversation_tracker=server_conversation_tracker,
                        run_state=run_state,
                    )
                    if server_conversation_tracker is not None:
                        finalized_result._withheld_original = (
                            server_conversation_tracker.withheld_original()
                        )
                    sandbox_runtime.apply_result_metadata(finalized_result)
                    if run_state is not None:
                        finalized_result._session_reasoning_item_ids = (
                            run_state._session_reasoning_item_ids
                        )
                        finalized_result._generated_prompt_cache_key = (
                            run_state._generated_prompt_cache_key
                        )
                        finalized_result._pending_input_for_state = run_state.pending_input
                        finalized_result._current_step_for_state = run_state._current_step
                        finalized_result._requires_handoff_input_guardrails = (
                            run_state._requires_handoff_input_guardrails
                        )
                        finalized_result._handoff_guardrails_pending = (
                            run_state._handoff_guardrails_pending
                        )
                        finalized_result._nested_history_owned_session_item_refs = list(
                            run_state._nested_history_owned_session_item_refs
                        )
                    completed_result = finalized_result
                    return finalized_result

                turn_result: SingleStepResult | _ModelSteered
                pending_server_items: list[RunItem] | None = None
                pending_input_admission_items: list[InputItem] = []
                checked_input: list[TResponseInputItem] = []
                input_guardrail_results: list[InputGuardrailResult] = (
                    list(run_state._input_guardrail_results) if run_state is not None else []
                )
                input_guardrail_attempt_start = len(input_guardrail_results)

                def _attempt_input_guardrail_results() -> list[InputGuardrailResult]:
                    return input_guardrail_results[input_guardrail_attempt_start:]

                dispatched_turn = current_turn

                def _commit_model_turn(dispatched: bool) -> None:
                    nonlocal dispatched_turn
                    dispatched_turn = current_turn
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
                    return commit_server_response(
                        run_state=run_state,
                        tracker=server_conversation_tracker,
                        input_queue=input_queue,
                        admission_items=pending_input_admission_items,
                        checked_input=checked_input,
                        generated_items=generated_items,
                        session_items=session_items,
                        model_response=model_response,
                        processed_response=processed_response,
                        current_turn=current_turn,
                        resuming=resuming_continuation,
                    )

                def _record_turn(
                    turn: SingleStepResult,
                    next_step: NextStepRunAgain | NextStepInterruption | None = None,
                ) -> None:
                    if run_state is None:
                        return
                    record_accepted_turn(
                        run_state,
                        next_step=next_step,
                        current_turn=current_turn,
                        model_responses=model_responses,
                        processed_response=turn.processed_response,
                        generated_items=generated_items,
                        session_items=session_items,
                        tool_input_guardrail_results=tool_input_guardrail_results,
                        tool_output_guardrail_results=tool_output_guardrail_results,
                        tool_use_tracker_snapshot=_tool_use_tracker_snapshot(),
                    )

                def _mark_response_hooks_started() -> None:
                    if run_state is None or not isinstance(
                        run_state._current_step, NextStepInterruption
                    ):
                        return
                    if run_state._current_step.response_accepted:
                        run_state._current_step.llm_end_hooks_started = True

                # Output guardrails run once, at the end of the run. Accumulate their results
                # here so the failure handler below can report them on the raised exception.
                output_guardrail_results: list[OutputGuardrailResult] = (
                    list(run_state._output_guardrail_results) if run_state is not None else []
                )
                tool_input_guardrail_results: list[ToolInputGuardrailResult] = (
                    list(getattr(run_state, "_tool_input_guardrail_results", []))
                    if run_state is not None
                    else []
                )
                tool_output_guardrail_results: list[ToolOutputGuardrailResult] = (
                    list(getattr(run_state, "_tool_output_guardrail_results", []))
                    if run_state is not None
                    else []
                )

                current_span: Span[AgentSpanData] | None = None
                runner_span_token: contextvars.Token[Any] | None = None
                if (
                    is_resumed_state
                    and run_state is not None
                    and run_state._current_agent is not None
                ):
                    current_agent = run_state._current_agent
                else:
                    current_agent = starting_agent
                _validate_resumed_session_output_guardrail_safety(
                    agent=current_agent,
                    run_config=run_config,
                    session=session,
                    run_state=run_state if is_resumed_state else None,
                )
                sandbox_runtime.assert_agent_supported(current_agent)
                should_run_agent_start_hooks = True
                store_setting = current_agent.model_settings._resolve_for_run(
                    run_config.model_settings
                ).store

                if (
                    not is_resumed_state
                    and session_persistence_enabled
                    and original_user_input is not None
                    and session_input_items_for_persistence is None
                ):
                    sandbox_runtime.assert_agent_supported(current_agent)
                    session_input_items_for_persistence = ItemHelpers.input_to_new_input_list(
                        original_user_input
                    )

                async def save_initial_input() -> None:
                    nonlocal last_saved_input_snapshot_for_rewind
                    nonlocal session_input_items_for_persistence
                    if not session_persistence_enabled or not session_input_items_for_persistence:
                        return
                    _raise_if_stopped()
                    last_saved_input_snapshot_for_rewind = list(session_input_items_for_persistence)
                    await save_result_to_session(
                        session,
                        session_input_items_for_persistence,
                        [],
                        run_state,
                        store=store_setting,
                        wrapper=context_wrapper,
                    )
                    session_input_items_for_persistence = []

                if not sandbox_runtime.enabled:
                    await save_initial_input()
            except BaseException:
                if current_task_span is not None:
                    attach_usage_to_span(
                        current_task_span,
                        task_usage_delta(context_wrapper.usage),
                    )
                    current_task_span.finish(reset_current=True)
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
                    input_guardrail_results,
                    input_queue if after_answer or not initial_request else None,
                    tool_use_tracker,
                    current_span,
                    checked_input=checked_input,
                    original_input=original_input,
                    hooks=hooks,
                    should_run_agent_start_hooks=should_run_agent_start_hooks,
                    completed_turn=(current_turn, output_guardrail_results)
                    if after_answer
                    else None,
                )
                if isinstance(input_queue, RemoteConsumer):
                    steer = input_queue._steering
                return prepared

            prepared_followup: _PreparedTurn | None = None
            initial_request = not is_resumed_state
            try:
                while True:
                    if await _begin_ordinary_turn(run_state):
                        resume = None
                    if (
                        not initial_request
                        and input_queue is not None
                        and prepared_followup is None
                    ):
                        steer = input_queue._steering
                    validate_output_guardrails_with_server_managed_conversation(
                        current_agent,
                        run_config,
                        conversation_id=conversation_id,
                        previous_response_id=previous_response_id,
                        auto_previous_response_id=auto_previous_response_id,
                    )
                    if is_resumed_state and run_state is not None:
                        (
                            run_state._conversation_id,
                            run_state._previous_response_id,
                            run_state._auto_previous_response_id,
                        ) = conversation_id, previous_response_id, auto_previous_response_id
                    if TYPE_CHECKING:
                        # Keep loop-carried types explicit to bound Pyright's flow analysis.
                        original_input = cast(  # type: ignore[redundant-cast]
                            str | list[TResponseInputItem], original_input
                        )
                        run_state = cast(RunState[TContext] | None, run_state)
                    resuming_turn = is_resumed_state
                    all_input_guardrails = (
                        starting_agent.input_guardrails + (run_config.input_guardrails or [])
                        if initial_request
                        else []
                    )
                    sequential_guardrails = [
                        g for g in all_input_guardrails if not g.run_in_parallel
                    ]
                    parallel_guardrails = [g for g in all_input_guardrails if g.run_in_parallel]
                    if sandbox_runtime.enabled and sequential_guardrails:
                        # Blocking first-turn guardrails must run before sandbox prep so a tripwire
                        # can prevent session creation, startup, or live-session mutation.
                        try:
                            await run_input_guardrails(
                                starting_agent,
                                sequential_guardrails,
                                prepare_initial_guardrail_input(
                                    original_input, run_config, streamed=False
                                ),
                                context_wrapper,
                                input_guardrail_results,
                            )
                        except InputGuardrailTripwireTriggered:
                            session_input_items_for_persistence = (
                                await persist_session_items_for_guardrail_trip(
                                    session,
                                    server_conversation_tracker,
                                    session_input_items_for_persistence,
                                    original_user_input,
                                    run_state,
                                    store=store_setting,
                                    wrapper=context_wrapper,
                                )
                            )
                            raise
                        sequential_guardrails = []

                    current_bindings = bind_public_agent(current_agent)
                    execution_agent = current_bindings.execution_agent
                    input_before_sandbox = copy_input_items(original_input)
                    prepared_sandbox = await sandbox_runtime.prepare_agent(
                        current_agent=current_agent,
                        current_input=original_input,
                        context_wrapper=context_wrapper,
                        is_resumed_state=resuming_turn,
                    )
                    current_bindings = prepared_sandbox.bindings
                    execution_agent = current_bindings.execution_agent
                    if run_state is not None:
                        (
                            original_input,
                            run_state._nested_history_owned_session_item_refs,
                        ) = reconcile_nested_history_owned_input_after_rewrite(
                            input_before_sandbox,
                            prepared_sandbox.input,
                            run_state._nested_history_owned_session_item_refs,
                        )
                    else:
                        original_input = copy_input_items(prepared_sandbox.input)
                    if starting_input is not None and not isinstance(starting_input, RunState):
                        starting_input = copy_input_items(original_input)
                    if run_state is not None:
                        run_state._original_input = copy_input_items(original_input)

                    normalized_starting_input: str | list[TResponseInputItem] = (
                        starting_input
                        if starting_input is not None and not isinstance(starting_input, RunState)
                        else ""
                    )
                    store_setting = current_agent.model_settings._resolve_for_run(
                        run_config.model_settings
                    ).store
                    await save_initial_input()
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

                    if run_state is not None and run_state._current_step is not None:
                        if isinstance(run_state._current_step, NextStepInterruption):
                            logger.debug("Continuing from interruption")
                            if not run_state._model_responses:
                                raise UserError("No model response found in previous state")
                            if run_state._last_processed_response is None:
                                if run_state._current_step.response_accepted:
                                    raise UserError(
                                        "An accepted model response could not be processed; "
                                        "start a new run instead of retrying it"
                                    )
                                raise UserError("No processed response found in previous state")

                            resumed_response_boundary = _current_response_boundary(
                                (),
                                run_state._last_processed_response,
                                run_state,
                            )
                            for item in resumed_response_boundary.items:
                                ensure_nested_history_run_item_occurrence_key(item)
                            processed = run_state._last_processed_response
                            guardrail_result_start = processed.tool_output_guardrail_result_start
                            blocked_output_owner_starts = _BlockedOutputOwnerStarts(
                                nonstreamed_session_items=(resumed_response_boundary.session_start),
                                run_state_generated_items=(
                                    resumed_response_boundary.generated_start
                                ),
                                run_state_session_items=resumed_response_boundary.session_start,
                                run_state_model_responses=len(run_state._model_responses) - 1,
                                run_state_tool_output_guardrail_results=(
                                    guardrail_result_start
                                    if guardrail_result_start is not None
                                    else len(run_state._tool_output_guardrail_results)
                                ),
                            )

                            turn_result = await resolve_interrupted_turn(
                                tool_use_tracker=tool_use_tracker,
                                agent_span=current_span,
                                bindings=current_bindings,
                                original_input=original_input,
                                original_pre_step_items=generated_items,
                                new_response=run_state._model_responses[-1],
                                processed_response=run_state._last_processed_response,
                                hooks=hooks,
                                context_wrapper=context_wrapper,
                                run_config=run_config,
                                server_manages_conversation=(
                                    server_conversation_tracker is not None
                                ),
                                run_state=run_state,
                                error_handlers=error_handlers,
                            )

                            store_setting = resumed_response_store(
                                run_state, turn_result.model_response.response_id, store_setting
                            )

                            if run_state._last_processed_response is not None:
                                tool_use_tracker.record_processed_response(
                                    current_agent,
                                    run_state._last_processed_response,
                                )
                                run_state.set_tool_use_tracker_snapshot(
                                    _tool_use_tracker_snapshot()
                                )

                            input_before_turn_rewrite = original_input
                            original_input = turn_result.original_input
                            generated_items, session_items, turn_session_items = resumed_turn_items(
                                turn_result, session_items, run_state
                            )
                            pause_step = turn_result.pause_step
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
                            if run_state is not None:
                                if turn_result.nested_history_owned_items is not None:
                                    run_state._nested_history_owned_session_item_refs = (
                                        reconcile_nested_history_owned_session_item_refs(
                                            session_items,
                                            run_state._nested_history_owned_session_item_refs,
                                            input_before_turn_rewrite,
                                            turn_result.original_input,
                                            turn_result.nested_history_owned_items,
                                        )
                                    )
                                if not retry_terminal_output and not withhold_answer:
                                    update_run_state_after_resume(
                                        run_state,
                                        turn_result=turn_result,
                                        generated_items=generated_items,
                                        session_items=session_items,
                                    )
                                if isinstance(
                                    turn_result.next_step,
                                    NextStepInterruption | NextStepHandoff,
                                ):
                                    # Publish before the fallible append so a retry does not
                                    # lose guardrail results for work that already ran.
                                    run_state._tool_input_guardrail_results = [
                                        *tool_input_guardrail_results,
                                        *turn_result.tool_input_guardrail_results,
                                    ]
                                    run_state._tool_output_guardrail_results = [
                                        *tool_output_guardrail_results,
                                        *turn_result.tool_output_guardrail_results,
                                    ]

                            if (
                                run_state is not None
                                # A final output is persisted by the final-turn sweep
                                # below, which claims the held batch itself.
                                and not isinstance(turn_result.next_step, NextStepFinalOutput)
                            ):
                                run_state._current_turn_persisted_item_count = (
                                    # Keep the count returned by the shared persistence operation.
                                    await persist_resumed_turn(
                                        run_state=run_state,
                                        session=session if session_persistence_enabled else None,
                                        items=turn_session_items,
                                        defer_settlement=(
                                            pause_step is not None
                                            and _should_defer_interrupted_session_items(
                                                current_agent, run_config
                                            )
                                        ),
                                        handoff_input_filtered=turn_result.handoff_input_filtered,
                                        filtered_context_items=turn_result.pre_step_items,
                                        current_response_items=resumed_response_boundary.items,
                                        persisted_count=run_state._current_turn_persisted_item_count,
                                        response_id=turn_result.model_response.response_id,
                                        reasoning_item_id_policy=run_state._reasoning_item_id_policy,
                                        store=store_setting,
                                        wrapper=context_wrapper,
                                    )
                                )

                            # After the resumed turn, treat subsequent turns as fresh so
                            # counters and input saving behave normally.
                            is_resumed_state = False
                            tool_input_guardrail_results.extend(
                                turn_result.tool_input_guardrail_results
                            )
                            tool_output_guardrail_results.extend(
                                turn_result.tool_output_guardrail_results
                            )

                            if pause_step is not None:
                                interruption_result_input: str | list[TResponseInputItem] = (
                                    original_input
                                )
                                append_model_response_if_new(
                                    model_responses, turn_result.model_response
                                )
                                processed_response_for_state = resolve_processed_response(
                                    run_state=run_state,
                                    processed_response=turn_result.processed_response,
                                )
                                if run_state is not None:
                                    update_run_state_for_interruption(
                                        run_state=run_state,
                                        model_responses=model_responses,
                                        processed_response=processed_response_for_state,
                                        generated_items=generated_items,
                                        session_items=session_items,
                                        current_turn=current_turn,
                                        next_step=pause_step,
                                    )
                                result = build_interruption_result(
                                    result_input=interruption_result_input,
                                    session_items=session_items,
                                    model_responses=model_responses,
                                    current_agent=current_agent,
                                    input_guardrail_results=input_guardrail_results,
                                    tool_input_guardrail_results=tool_input_guardrail_results,
                                    tool_output_guardrail_results=tool_output_guardrail_results,
                                    context_wrapper=context_wrapper,
                                    pause_step=pause_step,
                                    processed_response=processed_response_for_state,
                                    tool_use_tracker=tool_use_tracker,
                                    max_turns=max_turns,
                                    current_turn=current_turn,
                                    generated_items=generated_items,
                                    run_state=run_state,
                                    original_input=original_input,
                                )
                                return _finalize_result(result)

                            if isinstance(turn_result.next_step, NextStepRunAgain):
                                continue

                            append_model_response_if_new(
                                model_responses, turn_result.model_response
                            )

                            if isinstance(turn_result.next_step, NextStepFinalOutput):
                                if run_state is not None and _has_output_guardrails(
                                    current_agent, run_config
                                ):
                                    run_state._tool_output_guardrail_results = list(
                                        tool_output_guardrail_results
                                    )
                                current_processed_response = (
                                    turn_result.processed_response
                                    if turn_result.processed_response is not None
                                    else run_state._last_processed_response
                                )
                                output_guardrail_result_start = len(output_guardrail_results)
                                try:
                                    await run_output_guardrails(
                                        current_agent.output_guardrails
                                        + (run_config.output_guardrails or []),
                                        current_agent,
                                        turn_result.next_step.output,
                                        context_wrapper,
                                        output_guardrail_results,
                                    )
                                except OutputGuardrailTripwireTriggered as exc:
                                    if not _is_terminal_tool_output_response(
                                        turn_session_items,
                                        current_processed_response,
                                        run_state,
                                    ):
                                        raise
                                    sanitized_results = _sanitize_blocked_output_guardrail_results(
                                        output_guardrail_results[output_guardrail_result_start:],
                                        exc,
                                    )
                                    output_guardrail_results[output_guardrail_result_start:] = (
                                        sanitized_results
                                    )
                                    session_items = _blocked_output_failure_items(
                                        session_items,
                                        (),
                                        blocked_output_owner_starts,
                                    )
                                    blocked_message = _resolve_output_guardrail_blocked_message(
                                        exc,
                                        agent=current_agent,
                                        run_config=run_config,
                                        context_wrapper=context_wrapper,
                                    )
                                    if blocked_message != OUTPUT_GUARDRAIL_BLOCKED_TOOL_OUTPUT:
                                        sanitized_results = (
                                            _sanitize_blocked_output_guardrail_results(
                                                sanitized_results,
                                                exc,
                                                blocked_message,
                                            )
                                        )
                                        output_guardrail_results[output_guardrail_result_start:] = (
                                            sanitized_results
                                        )
                                    retained_items = _retained_items_for_blocked_response(
                                        turn_session_items,
                                        turn_result.model_response,
                                        run_state,
                                        current_processed_response,
                                        owner_starts=blocked_output_owner_starts,
                                        blocked_message=blocked_message,
                                    )
                                    list.extend(session_items, retained_items)
                                    # Redaction owns only this response; accepted prior
                                    # held turns still need to reach the Session.
                                    discard_held_current_response(run_state)
                                    try:
                                        await save_final_turn_items_after_guardrails(
                                            session=session,
                                            run_state=run_state,
                                            session_persistence_enabled=(
                                                session_persistence_enabled
                                            ),
                                            input_guardrail_results=(
                                                _attempt_input_guardrail_results()
                                            ),
                                            items=retained_items,
                                            response_id=turn_result.model_response.response_id,
                                            store=store_setting,
                                            wrapper=context_wrapper,
                                        )
                                    except BaseException as persistence_error:
                                        raise _safe_redacted_persistence_error(
                                            persistence_error
                                        ) from None
                                    raise
                                except (Exception, asyncio.CancelledError) as guardrail_error:
                                    if retry_terminal_output:
                                        # Keep accepted execution private and retryable until
                                        # the final guardrails permit delivery.
                                        del output_guardrail_results[output_guardrail_result_start:]
                                        session_items = list(run_state._session_items)
                                        raise
                                    if not isinstance(
                                        guardrail_error, asyncio.CancelledError
                                    ) or not _is_terminal_tool_output_response(
                                        turn_session_items,
                                        current_processed_response,
                                        run_state,
                                    ):
                                        final_turn_items = _final_turn_items_for_persistence(
                                            turn_session_items,
                                            current_processed_response,
                                            run_state,
                                            current_agent,
                                            run_config,
                                        )
                                        await save_final_turn_items_after_guardrails(
                                            session=session,
                                            run_state=run_state,
                                            session_persistence_enabled=session_persistence_enabled,
                                            input_guardrail_results=(
                                                _attempt_input_guardrail_results()
                                            ),
                                            items=final_turn_items,
                                            response_id=turn_result.model_response.response_id,
                                            store=store_setting,
                                            wrapper=context_wrapper,
                                        )
                                    raise

                                if retry_terminal_output:
                                    update_run_state_after_resume(
                                        run_state,
                                        turn_result=turn_result,
                                        generated_items=generated_items,
                                        session_items=session_items,
                                    )
                                final_turn_items = _final_turn_items_for_persistence(
                                    list(turn_session_items),
                                    current_processed_response,
                                    run_state,
                                    current_agent,
                                    run_config,
                                )
                                # The output, its guardrails, and its terminal hooks are all
                                # complete, so from here until the turn is persisted this run owns
                                # a result no resume can reproduce.
                                if run_state is not None:
                                    run_state._terminal_unrecoverable = True
                                await save_final_turn_items_after_guardrails(
                                    session=session,
                                    run_state=run_state,
                                    session_persistence_enabled=session_persistence_enabled,
                                    input_guardrail_results=_attempt_input_guardrail_results(),
                                    items=final_turn_items,
                                    # Safe even when the guardrail rebuild above already
                                    # recovered the parked response: the save deduplicates
                                    # the combined batch.
                                    response_id=turn_result.model_response.response_id,
                                    store=store_setting,
                                    wrapper=context_wrapper,
                                )
                                # The append and any post-append maintenance both succeeded,
                                # so the turn is durable and the state is open again.
                                if run_state is not None:
                                    run_state._terminal_unrecoverable = False
                                if withhold_answer:
                                    _record_turn(turn_result)
                                if turn_result.next_step.accepts_followup:
                                    prepared_followup = await _prepare_next_input(after_answer=True)
                                    if prepared_followup is not None:
                                        continue
                                if session is None:
                                    take_held_session_write(run_state)
                                current_step = getattr(run_state, "_current_step", None)
                                approvals_from_state = approvals_from_step(current_step)
                                result = RunResult(
                                    input=turn_result.original_input,
                                    new_items=session_items,
                                    raw_responses=model_responses,
                                    final_output=turn_result.next_step.output,
                                    _last_agent=current_agent,
                                    input_guardrail_results=input_guardrail_results,
                                    output_guardrail_results=output_guardrail_results,
                                    tool_input_guardrail_results=tool_input_guardrail_results,
                                    tool_output_guardrail_results=tool_output_guardrail_results,
                                    context_wrapper=context_wrapper,
                                    interruptions=approvals_from_state,
                                    _tool_use_tracker_snapshot=_tool_use_tracker_snapshot(),
                                    max_turns=max_turns,
                                )
                                result._current_turn = current_turn
                                result._model_input_items = list(generated_items)
                                # Keep normalized replay aligned with the model-facing
                                # continuation whenever session history preserved extra items.
                                result._replay_from_model_input_items = list(
                                    generated_items
                                ) != list(session_items)
                                if run_state is not None:
                                    result._trace_state = run_state._trace_state
                                result._original_input = copy_input_items(original_input)
                                run_state._current_step = None
                                return _finalize_result(result)
                            elif isinstance(turn_result.next_step, NextStepHandoff):
                                current_agent = cast(
                                    Agent[TContext], turn_result.next_step.new_agent
                                )
                                if run_state is not None:
                                    run_state._current_agent = current_agent
                                starting_input = turn_result.original_input
                                original_input = turn_result.original_input
                                if current_span is not None:
                                    current_span.finish(reset_current=True)
                                current_span = None
                                should_run_agent_start_hooks = True
                                continue

                            continue

                    prepared_turn = prepared_followup
                    prepared_followup = None
                    renewal = None
                    admit_input = (
                        input_queue is None or max_turns is None or current_turn < max_turns
                    )
                    if run_state is not None and admit_input:
                        if run_state._current_step is None:
                            run_state._current_step = NextStepRunAgain()
                        if prepared_turn is None:
                            prepared_turn = await _prepare_next_input(after_answer=False)
                        renewal = prepared_turn.renewal if prepared_turn else None
                        if (
                            renewal is None
                            and run_state.checkpoint_reason
                            and (max_turns is None or current_turn < max_turns)
                        ):
                            await resume_pending_session_write(
                                run_state,
                                session,
                                wrapper=context_wrapper,
                                checked_input=checked_input,
                            )
                        if checked_input or renewal is not None:
                            pending_input_admission_items = await admit_pending_input(
                                run_state=run_state,
                                checked_input=checked_input,
                                renewal=renewal,
                                agent=current_agent,
                                session=session,
                                server_conversation_tracker=server_conversation_tracker,
                                store=store_setting,
                                wrapper=context_wrapper,
                                generated_items=generated_items,
                                session_items=session_items,
                                input_queue=input_queue,
                            )
                            if pending_server_items is not None:
                                pending_server_items.extend(pending_input_admission_items)
                    initial_request = False
                    current_turn += 1
                    if max_turns is not None and current_turn > max_turns:
                        _error_tracing.attach_error_to_span(
                            current_span,
                            SpanError(
                                message="Max turns exceeded",
                                data={"max_turns": max_turns},
                            ),
                        )
                        max_turns_error = MaxTurnsExceeded(f"Max turns ({max_turns}) exceeded")
                        run_error_data = build_run_error_data(
                            input=original_input,
                            new_items=session_items,
                            raw_responses=model_responses,
                            last_agent=current_agent,
                            reasoning_item_id_policy=resolved_reasoning_item_id_policy,
                        )
                        handler_result = await resolve_run_error_handler_result(
                            error_handlers=error_handlers,
                            error_kind="max_turns",
                            error=max_turns_error,
                            context_wrapper=context_wrapper,
                            run_data=run_error_data,
                        )
                        if handler_result is None:
                            raise max_turns_error

                        include_in_history = handler_result.include_in_history
                        handler_output_recorded = False
                        handler_persisted_item_count = 0

                        async def _save_max_turns_handler_output(
                            items: list[RunItem],
                            store_setting: bool | None = store_setting,
                            generated_items: list[RunItem] = generated_items,
                            session_items: list[RunItem] = session_items,
                        ) -> None:
                            nonlocal handler_output_recorded, handler_persisted_item_count
                            handler_persisted_item_count = (
                                await save_final_turn_items_after_guardrails(
                                    session=session,
                                    run_state=None,
                                    session_persistence_enabled=session_persistence_enabled,
                                    input_guardrail_results=_attempt_input_guardrail_results(),
                                    items=items,
                                    response_id=None,
                                    reasoning_item_id_policy=resolved_reasoning_item_id_policy,
                                    store=store_setting,
                                    wrapper=context_wrapper,
                                )
                            )
                            if not items:
                                return
                            generated_items.extend(items)
                            session_items.extend(items)
                            handler_output_recorded = True

                        (
                            validated_output,
                            synthesized_item,
                        ) = await finalize_max_turns_handler_output(
                            agent=current_agent,
                            hooks=hooks,
                            run_config=run_config,
                            output=handler_result.final_output,
                            context_wrapper=context_wrapper,
                            output_guardrail_results=output_guardrail_results,
                            save_items_after_guardrails=_save_max_turns_handler_output,
                            include_in_history=include_in_history,
                            run_state=run_state,
                        )
                        if include_in_history and not handler_output_recorded:
                            # Only reachable once the handler output cleared its guardrails and
                            # ran its end hooks, so this append carries an accepted result like
                            # any other terminal one. The callback itself stays unmarked because
                            # finalize_max_turns_handler_output() also drives it from its
                            # guardrail-error path, where no output was ever accepted.
                            if run_state is not None:
                                run_state._terminal_unrecoverable = True
                            await _save_max_turns_handler_output([synthesized_item])
                            if run_state is not None:
                                run_state._terminal_unrecoverable = False
                        if run_state is not None and run_state.checkpoint_reason:
                            run_state._current_step = None
                        current_step = getattr(run_state, "_current_step", None)
                        approvals_from_state = approvals_from_step(current_step)
                        result = RunResult(
                            input=original_input,
                            new_items=session_items,
                            raw_responses=model_responses,
                            final_output=validated_output,
                            _last_agent=current_agent,
                            input_guardrail_results=input_guardrail_results,
                            output_guardrail_results=output_guardrail_results,
                            tool_input_guardrail_results=tool_input_guardrail_results,
                            tool_output_guardrail_results=tool_output_guardrail_results,
                            context_wrapper=context_wrapper,
                            interruptions=approvals_from_state,
                            _tool_use_tracker_snapshot=_tool_use_tracker_snapshot(),
                            max_turns=max_turns,
                        )
                        result._current_turn = max_turns
                        result._model_input_items = list(generated_items)
                        result._replay_from_model_input_items = list(generated_items) != list(
                            session_items
                        )
                        if run_state is not None:
                            result._trace_state = run_state._trace_state
                        result._current_turn_persisted_item_count = handler_persisted_item_count
                        result._original_input = copy_input_items(original_input)
                        return _finalize_result(result)

                    if run_state is not None and (
                        not resuming_turn or isinstance(run_state._current_step, NextStepRunAgain)
                    ):
                        run_state._current_turn_persisted_item_count = 0

                    logger.debug("Running agent %s (turn %s)", current_agent.name, current_turn)

                    if session_persistence_enabled:
                        try:
                            last_saved_input_snapshot_for_rewind = (
                                ItemHelpers.input_to_new_input_list(original_input)
                            )
                        except Exception:
                            last_saved_input_snapshot_for_rewind = None

                    if run_state is not None and _has_output_guardrails(current_agent, run_config):
                        _synchronize_accepted_run_state(
                            run_state,
                            generated_items=generated_items,
                            session_items=session_items,
                            model_responses=model_responses,
                            tool_input_guardrail_results=tool_input_guardrail_results,
                            tool_output_guardrail_results=tool_output_guardrail_results,
                            # Keep the last committed turn until the request passes validation.
                            current_turn=current_turn - 1,
                        )

                    if resume is not None:
                        resume.start_turn()
                    # Keep input admitted before dispatch outside the blocked response.
                    deferred_inputs = (
                        len(renewal.pending)
                        if renewal is not None and server_conversation_tracker is None
                        else 0
                    )
                    blocked_output_owner_starts = _BlockedOutputOwnerStarts(
                        nonstreamed_session_items=len(session_items) + deferred_inputs,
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
                    )

                    check_input = handoff_input_check(
                        run_state=run_state,
                        agent=current_agent,
                        context_wrapper=context_wrapper,
                        results=input_guardrail_results,
                        server_manages_conversation=server_conversation_tracker is not None,
                        original_input=original_input,
                        run_items=session_items,
                        reasoning_item_id_policy=resolved_reasoning_item_id_policy,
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
                    tool_error_selected = False

                    def on_tool_error_selected() -> None:
                        nonlocal tool_error_selected
                        tool_error_selected = True

                    try:
                        if current_turn <= 1:
                            try:
                                if sequential_guardrails:
                                    await run_input_guardrails(
                                        starting_agent,
                                        sequential_guardrails,
                                        prepare_initial_guardrail_input(
                                            original_input, run_config, streamed=False
                                        ),
                                        context_wrapper,
                                        input_guardrail_results,
                                    )
                            except InputGuardrailTripwireTriggered:
                                session_input_items_for_persistence = (
                                    await persist_session_items_for_guardrail_trip(
                                        session,
                                        server_conversation_tracker,
                                        session_input_items_for_persistence,
                                        original_user_input,
                                        run_state,
                                        store=store_setting,
                                        wrapper=context_wrapper,
                                    )
                                )
                                raise

                            model_task = _create_callback_task(
                                preserve_tool_task_cancellation(
                                    run_single_turn(
                                        bindings=current_bindings,
                                        original_input=original_input,
                                        generated_items=generated_items,
                                        pending_server_items=pending_server_items,
                                        steer=steer,
                                        prepared_turn=prepared_turn,
                                        hooks=hooks,
                                        context_wrapper=context_wrapper,
                                        run_config=run_config,
                                        should_run_agent_start_hooks=should_run_agent_start_hooks,
                                        check_input=check_input,
                                        tool_use_tracker=tool_use_tracker,
                                        server_conversation_tracker=server_conversation_tracker,
                                        session=session,
                                        session_items_to_rewind=(
                                            last_saved_input_snapshot_for_rewind
                                            if not is_resumed_state and session_persistence_enabled
                                            else None
                                        ),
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
                                        on_tool_error_selected=on_tool_error_selected,
                                    )
                                )
                            )

                            if parallel_guardrails:
                                guardrail_task = _create_callback_task(
                                    run_input_guardrails(
                                        starting_agent,
                                        parallel_guardrails,
                                        prepare_initial_guardrail_input(
                                            original_input, run_config, streamed=False
                                        ),
                                        context_wrapper,
                                        input_guardrail_results,
                                    )
                                )
                                track_input_guardrail_task(guardrail_task)
                                guardrail_model_future = asyncio.gather(guardrail_task, model_task)
                                guardrail_model_future.add_done_callback(_consume_future_exception)
                                parent_cancelled = False
                                try:
                                    try:
                                        # Waiting on the future separates cancellation of this
                                        # runner from a cancelled child reported by result().
                                        await asyncio.wait((guardrail_model_future,))
                                    except asyncio.CancelledError:
                                        parent_cancelled = True
                                        raise
                                    _, turn_result = guardrail_model_future.result()
                                except InputGuardrailTripwireTriggered:
                                    # A nested run can trip while this run's checks are pending.
                                    if not guardrail_task.done() and not input_guardrails_triggered(
                                        _attempt_input_guardrail_results()
                                    ):
                                        await _cancel_and_drain_turn_tasks(guardrail_task)
                                        raise

                                    # A stop can skip teardown if gathering a done task yields.
                                    if not guardrail_task.done() or not _in_run_scope():
                                        await asyncio.gather(guardrail_task, return_exceptions=True)
                                    if tool_error_selected:
                                        # Finish the selected tool failure's bounded cleanup.
                                        # A late verdict still rejects admission, but cannot
                                        # replace the error that initiated teardown.
                                        try:
                                            await model_task
                                        finally:
                                            await _cancel_and_drain_turn_tasks(model_task)
                                    if should_cancel_parallel_model_task_on_input_guardrail_trip():
                                        await _cancel_and_drain_turn_tasks(model_task)
                                    session_input_items_for_persistence = (
                                        await persist_session_items_for_guardrail_trip(
                                            session,
                                            server_conversation_tracker,
                                            session_input_items_for_persistence,
                                            original_user_input,
                                            run_state,
                                            store=store_setting,
                                            wrapper=context_wrapper,
                                        )
                                    )
                                    raise
                                except BaseException as error:
                                    try:
                                        if tool_error_selected and not parent_cancelled:
                                            # Finish the selected failure's cleanup first so
                                            # publication has collected any completed outputs.
                                            # Admission matters only when there is history to keep.
                                            await asyncio.wait((model_task,))
                                            if partial_tool_results:
                                                await asyncio.wait((guardrail_task,))
                                            await model_task
                                        if partial_tool_results and (
                                            not isinstance(error, asyncio.CancelledError)
                                            or _is_tool_local_cancellation(error)
                                        ):
                                            # Settle admission without replacing the selected tool
                                            # error. Only successful verdicts admit partial history.
                                            await asyncio.wait((guardrail_task,))
                                    finally:
                                        # Parent cancellation still cancels and drains both tasks.
                                        await _cancel_and_drain_turn_tasks(
                                            guardrail_task, model_task
                                        )
                                    raise
                            else:
                                if _in_run_scope():
                                    # Route the stop through the callback's release policy.
                                    try:
                                        await wait_for_owned_tasks((model_task,))
                                    except asyncio.CancelledError:
                                        await _cancel_and_drain_turn_tasks(model_task)
                                        raise
                                turn_result = await model_task
                        else:
                            turn_result = await run_single_turn(
                                bindings=current_bindings,
                                original_input=original_input,
                                generated_items=generated_items,
                                pending_server_items=pending_server_items,
                                steer=steer,
                                prepared_turn=prepared_turn,
                                hooks=hooks,
                                context_wrapper=context_wrapper,
                                run_config=run_config,
                                should_run_agent_start_hooks=should_run_agent_start_hooks,
                                check_input=check_input,
                                tool_use_tracker=tool_use_tracker,
                                server_conversation_tracker=server_conversation_tracker,
                                session=session,
                                session_items_to_rewind=(
                                    last_saved_input_snapshot_for_rewind
                                    if not is_resumed_state and session_persistence_enabled
                                    else None
                                ),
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
                    except (Exception, asyncio.CancelledError) as error:
                        if renewal is not None and run_state is not None:
                            renewal.check_failed_turn(
                                run_state, context_wrapper, partial_tool_results
                            )
                        if isinstance(
                            error, asyncio.CancelledError
                        ) and not _is_tool_local_cancellation(error):
                            record_cancelled_steer(run_state, steer, current_turn, dispatched_turn)
                            raise
                        if (
                            partial_tool_results
                            and len(_attempt_input_guardrail_results()) >= len(all_input_guardrails)
                            and not input_guardrails_triggered(_attempt_input_guardrail_results())
                        ):
                            partial_result = partial_tool_results[0]
                            if resume is not None:
                                resume.record_partial_history(partial_result.new_step_items)
                            generated_items.extend(partial_result.new_step_items)
                            session_items.extend(partial_result.new_step_items)
                            model_responses.append(partial_result.model_response)
                            tool_input_guardrail_results.extend(
                                partial_result.tool_input_guardrail_results
                            )
                            tool_output_guardrail_results.extend(
                                partial_result.tool_output_guardrail_results
                            )
                            if run_state is not None:
                                _synchronize_accepted_run_state(
                                    run_state,
                                    generated_items=generated_items,
                                    session_items=session_items,
                                    model_responses=model_responses,
                                    tool_input_guardrail_results=tool_input_guardrail_results,
                                    tool_output_guardrail_results=tool_output_guardrail_results,
                                    current_turn=current_turn,
                                )
                                run_state._current_step = NextStepRunAgain()
                                run_state.set_tool_use_tracker_snapshot(
                                    _tool_use_tracker_snapshot()
                                )
                            try:
                                if session_persistence_enabled:
                                    await save_result_to_session(
                                        session,
                                        [],
                                        partial_result.new_step_items,
                                        run_state,
                                        response_id=partial_result.model_response.response_id,
                                        store=store_setting,
                                        wrapper=context_wrapper,
                                        resumed_write_state=run_state,
                                    )
                            except Exception:
                                logger.warning("Failed to save completed tools after a tool error")
                        if isinstance(error, _ToolTaskCancellation):
                            # Raising the cancellation here replaces its original exception context.
                            if _in_run_scope():
                                _reraise_redacted_task_cancellation(error.error)
                            raise error.error from None
                        raise
                    finally:
                        if (
                            pending_input_admission_items
                            and server_conversation_tracker is not None
                        ):
                            discard_unaccepted_input(
                                tracker=server_conversation_tracker,
                                admission_items=pending_input_admission_items,
                                generated_items=generated_items,
                                session_items=session_items,
                            )
                        if current_turn_span is not None:
                            attach_usage_to_span(
                                current_turn_span,
                                turn_usage_delta(context_wrapper.usage),
                            )
                            current_turn_span.finish(reset_current=True)

                    # Start hooks should only run on the first turn unless reset by a handoff.
                    last_saved_input_snapshot_for_rewind = None
                    should_run_agent_start_hooks = False

                    if isinstance(turn_result, _ModelSteered):
                        # A steer before dispatch supersedes the plan, not a model attempt.
                        if not turn_result.dispatched:
                            current_turn -= 1
                        if (
                            server_conversation_tracker is not None
                            and not is_resumed_state
                            and not model_responses
                        ):
                            server_conversation_tracker.remember_initial_steer()
                        pending_input_admission_items = []
                        pending_server_items = None
                        if run_state is not None:
                            run_state._current_turn = current_turn
                            # Dispatch spends a turn. Only acceptance supersedes the expiry.
                            if renewal is None:
                                run_state._current_step = NextStepRunAgain()
                        continue
                    model_responses.append(turn_result.model_response)
                    input_before_turn_rewrite = original_input
                    original_input = turn_result.original_input
                    # For model input, use new_step_items (filtered on handoffs).
                    generated_items = turn_result.pre_step_items + turn_result.new_step_items
                    # Accumulate unfiltered items for observability.
                    turn_session_items = session_items_for_turn(turn_result)
                    session_items.extend(turn_session_items)
                    if run_state is not None and run_state.checkpoint_reason:
                        # The provider accepted another turn. Its output cannot inherit
                        # the previous pause, even if saving a new approval fails.
                        run_state._current_step = NextStepRunAgain()
                    # A cooperative agent tool still owns its approval and any unsettled outputs.
                    owner = _current_owner()
                    continuation = turn_result.continuation_step(
                        resuming=resuming_continuation
                        and (owner is None or owner.delegation is None),
                        with_session=session_persistence_enabled,
                    )
                    tool_input_guardrail_results.extend(turn_result.tool_input_guardrail_results)
                    tool_output_guardrail_results.extend(turn_result.tool_output_guardrail_results)
                    publish_history = (
                        continuation is None
                        and (owner is None or owner.delegation is None)
                        and (input_queue is not None)
                    )
                    # Publish final answers only after output guardrails and persistence succeed.
                    if publish_history and not isinstance(
                        turn_result.next_step, NextStepFinalOutput
                    ):
                        _record_turn(turn_result)
                    elif not publish_history and (
                        pending_input_admission_items
                        and run_state is not None
                        and continuation is None
                    ):
                        run_state._model_responses = list(model_responses)
                        run_state._last_processed_response = turn_result.processed_response
                        run_state._current_turn = current_turn
                        run_state._retain_history(
                            list(generated_items),
                            session_items,
                            pending_interruption=isinstance(
                                turn_result.next_step, NextStepInterruption
                            ),
                        )
                        run_state._mark_generated_items_merged_with_last_processed()
                    pending_input_admission_items = []
                    if run_state is not None and turn_result.nested_history_owned_items is not None:
                        run_state._nested_history_owned_session_item_refs = (
                            reconcile_nested_history_owned_session_item_refs(
                                session_items,
                                run_state._nested_history_owned_session_item_refs,
                                input_before_turn_rewrite,
                                turn_result.original_input,
                                turn_result.nested_history_owned_items,
                            )
                        )
                    if server_conversation_tracker is not None:
                        pending_server_items = list(turn_result.new_step_items)
                        server_conversation_tracker.track_server_items(turn_result.model_response)

                    pause_step = turn_result.pause_step
                    continuation_state = (
                        run_state
                        if isinstance(input, RunState) and continuation is not None
                        else None
                    )
                    if run_state is not None and continuation is not None:
                        if isinstance(turn_result.next_step, NextStepHandoff):
                            run_state._current_agent = turn_result.next_step.new_agent
                            run_state._original_input = copy_input_items(original_input)
                        _record_turn(turn_result, continuation)
                    items_to_save_turn = list(turn_session_items)
                    if pause_step is None:
                        if session_persistence_enabled:
                            output_call_ids = {
                                item.raw_item.get("call_id")
                                if isinstance(item.raw_item, dict)
                                else getattr(item.raw_item, "call_id", None)
                                for item in turn_result.new_step_items
                                if item.type == "tool_call_output_item"
                                and (
                                    item.raw_item.get("type")
                                    if isinstance(item.raw_item, dict)
                                    else getattr(item.raw_item, "type", None)
                                )
                                != "program_output"
                            }
                            # With no earlier items, a shared view already contains every call.
                            # Reading an earlier custom item can change the new batch.
                            calls_to_check = generated_items
                            if (
                                not turn_result.pre_step_items
                                and turn_result.session_step_items is None
                                and _is_plain_function_batch(turn_session_items)
                            ):
                                calls_to_check = []
                            for item in calls_to_check:
                                if item.type != "tool_call_item":
                                    continue
                                call_id = (
                                    item.raw_item.get("call_id")
                                    if isinstance(item.raw_item, dict)
                                    else getattr(item.raw_item, "call_id", None)
                                )
                                if (
                                    call_id in output_call_ids
                                    and item not in items_to_save_turn
                                    and not (
                                        run_state is not None
                                        and run_state._current_turn_persisted_item_count > 0
                                    )
                                ):
                                    items_to_save_turn.append(item)
                            if items_to_save_turn and not isinstance(
                                turn_result.next_step, NextStepFinalOutput
                            ):
                                logger.debug(
                                    "Persisting turn items (types=%s)",
                                    [item.type for item in items_to_save_turn],
                                )
                                if (
                                    is_resumed_state
                                    and run_state is not None
                                    and continuation_state is None
                                ):
                                    saved_count = await save_result_to_session(
                                        session,
                                        [],
                                        items_to_save_turn,
                                        None,
                                        response_id=turn_result.model_response.response_id,
                                        reasoning_item_id_policy=(
                                            run_state._reasoning_item_id_policy
                                        ),
                                        store=store_setting,
                                        wrapper=context_wrapper,
                                    )
                                    run_state._current_turn_persisted_item_count += saved_count
                                else:
                                    await save_result_to_session(
                                        session,
                                        [],
                                        items_to_save_turn,
                                        run_state,
                                        response_id=turn_result.model_response.response_id,
                                        store=store_setting,
                                        wrapper=context_wrapper,
                                        resumed_write_state=continuation_state,
                                    )

                    # After the first resumed turn, treat subsequent turns as fresh
                    # so counters and input saving behave normally.
                    is_resumed_state = False

                    try:
                        if isinstance(turn_result.next_step, NextStepFinalOutput):
                            if run_state is not None and _has_output_guardrails(
                                current_agent, run_config
                            ):
                                run_state._tool_output_guardrail_results = list(
                                    tool_output_guardrail_results
                                )
                            output_guardrail_result_start = len(output_guardrail_results)
                            try:
                                await run_output_guardrails(
                                    current_agent.output_guardrails
                                    + (run_config.output_guardrails or []),
                                    current_agent,
                                    turn_result.next_step.output,
                                    context_wrapper,
                                    output_guardrail_results,
                                )
                            except OutputGuardrailTripwireTriggered as exc:
                                if not _is_terminal_tool_output_response(
                                    turn_session_items,
                                    turn_result.processed_response,
                                    run_state,
                                ):
                                    raise
                                sanitized_results = _sanitize_blocked_output_guardrail_results(
                                    output_guardrail_results[output_guardrail_result_start:], exc
                                )
                                output_guardrail_results[output_guardrail_result_start:] = (
                                    sanitized_results
                                )
                                session_items = _blocked_output_failure_items(
                                    session_items,
                                    (),
                                    blocked_output_owner_starts,
                                )
                                blocked_message = _resolve_output_guardrail_blocked_message(
                                    exc,
                                    agent=current_agent,
                                    run_config=run_config,
                                    context_wrapper=context_wrapper,
                                )
                                if blocked_message != OUTPUT_GUARDRAIL_BLOCKED_TOOL_OUTPUT:
                                    sanitized_results = _sanitize_blocked_output_guardrail_results(
                                        sanitized_results,
                                        exc,
                                        blocked_message,
                                    )
                                    output_guardrail_results[output_guardrail_result_start:] = (
                                        sanitized_results
                                    )
                                retained_items = _retained_items_for_blocked_response(
                                    turn_session_items,
                                    turn_result.model_response,
                                    run_state,
                                    turn_result.processed_response,
                                    owner_starts=blocked_output_owner_starts,
                                    blocked_message=blocked_message,
                                )
                                list.extend(session_items, retained_items)
                                try:
                                    await save_final_turn_items_after_guardrails(
                                        session=session,
                                        run_state=run_state,
                                        session_persistence_enabled=(session_persistence_enabled),
                                        input_guardrail_results=(
                                            _attempt_input_guardrail_results()
                                        ),
                                        items=retained_items,
                                        response_id=turn_result.model_response.response_id,
                                        store=store_setting,
                                        wrapper=context_wrapper,
                                    )
                                except BaseException as persistence_error:
                                    raise _safe_redacted_persistence_error(
                                        persistence_error
                                    ) from None
                                raise
                            except (Exception, asyncio.CancelledError) as guardrail_error:
                                if not isinstance(
                                    guardrail_error, asyncio.CancelledError
                                ) or not _is_terminal_tool_output_response(
                                    turn_session_items,
                                    turn_result.processed_response,
                                    run_state,
                                ):
                                    final_turn_items = _final_turn_items_for_persistence(
                                        turn_session_items,
                                        turn_result.processed_response,
                                        run_state,
                                        current_agent,
                                        run_config,
                                    )
                                    await save_final_turn_items_after_guardrails(
                                        session=session,
                                        run_state=run_state,
                                        session_persistence_enabled=session_persistence_enabled,
                                        input_guardrail_results=(
                                            _attempt_input_guardrail_results()
                                        ),
                                        items=final_turn_items,
                                        response_id=turn_result.model_response.response_id,
                                        store=store_setting,
                                        wrapper=context_wrapper,
                                    )
                                raise

                            final_turn_items = _final_turn_items_for_persistence(
                                turn_session_items,
                                turn_result.processed_response,
                                run_state,
                                current_agent,
                                run_config,
                            )
                            if run_state is not None:
                                run_state._terminal_unrecoverable = True
                            await save_final_turn_items_after_guardrails(
                                session=session,
                                run_state=run_state,
                                session_persistence_enabled=session_persistence_enabled,
                                input_guardrail_results=_attempt_input_guardrail_results(),
                                items=final_turn_items,
                                response_id=turn_result.model_response.response_id,
                                store=store_setting,
                                wrapper=context_wrapper,
                            )
                            if run_state is not None:
                                run_state._terminal_unrecoverable = False

                            if publish_history:
                                _record_turn(turn_result)
                            if turn_result.next_step.accepts_followup:
                                prepared_followup = await _prepare_next_input(after_answer=True)
                                if prepared_followup is not None:
                                    continue

                            if session is None and run_state is not None:
                                # A detached completion has no Session to settle against
                                # and the run ends here, so the batch is discarded
                                # rather than left to invalidate the completed run's
                                # checkpoint. Only here, though: the guardrails and the
                                # final save above can raise, and a run that raises may
                                # still be retried or reattached, with the executed
                                # tool's call and output reachable only through it.
                                take_held_session_write(run_state)

                            # Ensure starting_input is not None and not RunState
                            final_output_result_input: str | list[TResponseInputItem] = (
                                normalized_starting_input
                            )
                            result = RunResult(
                                input=final_output_result_input,
                                new_items=session_items,
                                raw_responses=model_responses,
                                final_output=turn_result.next_step.output,
                                _last_agent=current_agent,
                                input_guardrail_results=input_guardrail_results,
                                output_guardrail_results=output_guardrail_results,
                                tool_input_guardrail_results=tool_input_guardrail_results,
                                tool_output_guardrail_results=tool_output_guardrail_results,
                                context_wrapper=context_wrapper,
                                interruptions=[],
                                _tool_use_tracker_snapshot=_tool_use_tracker_snapshot(),
                                max_turns=max_turns,
                            )
                            result._current_turn = current_turn
                            result._model_input_items = list(generated_items)
                            result._replay_from_model_input_items = list(generated_items) != list(
                                session_items
                            )
                            if run_state is not None:
                                result._current_turn_persisted_item_count = (
                                    run_state._current_turn_persisted_item_count
                                )
                            result._original_input = copy_input_items(original_input)
                            if run_state is not None:
                                run_state._current_step = None
                            return _finalize_result(result)
                        elif pause_step is not None:
                            processed_response_for_state = resolve_processed_response(
                                run_state=run_state,
                                processed_response=turn_result.processed_response,
                            )
                            if run_state is not None:
                                # Held writes need the current turn before registration.
                                run_state._current_turn = current_turn
                            if session_persistence_enabled and not input_guardrails_triggered(
                                _attempt_input_guardrail_results()
                            ):
                                # Persist session items but skip approval placeholders.
                                input_items_for_save_interruption: list[TResponseInputItem] = (
                                    session_input_items_for_persistence
                                    if session_input_items_for_persistence is not None
                                    else []
                                )
                                if run_state is not None and (
                                    _should_defer_interrupted_session_items(
                                        current_agent,
                                        run_config,
                                    )
                                ):
                                    # The gate withholds the interrupted response, not
                                    # the user's accepted input: any input still
                                    # unsaved (the sandbox runtime defers the pre-turn
                                    # save) persists here exactly as the non-deferred
                                    # arm would, so the held batch never carries the
                                    # Session's only copy of the input. Declaring the
                                    # response batch on the checkpoint lets a resume
                                    # settle it at a gate-legal exit instead of losing
                                    # it. This runner always builds a RunState, so the
                                    # narrowing never skips a real park.
                                    if input_items_for_save_interruption:
                                        await save_result_to_session(
                                            session,
                                            input_items_for_save_interruption,
                                            [],
                                            run_state,
                                            store=store_setting,
                                            wrapper=context_wrapper,
                                        )
                                    defer_interrupted_session_write(
                                        run_state,
                                        session,
                                        run_items=session_items_for_turn(turn_result),
                                        reasoning_item_id_policy=(
                                            run_state._reasoning_item_id_policy
                                        ),
                                        response_id=turn_result.model_response.response_id,
                                        store=store_setting,
                                    )
                                else:
                                    await save_result_to_session(
                                        session,
                                        input_items_for_save_interruption,
                                        session_items_for_turn(turn_result),
                                        run_state,
                                        response_id=turn_result.model_response.response_id,
                                        store=store_setting,
                                        wrapper=context_wrapper,
                                        resumed_write_state=continuation_state,
                                    )
                            elif session is None and run_state is not None:
                                # A fresh park during a detached resume cannot write,
                                # but a standing held declaration carries the session
                                # identity: the new parked call folds into it so the
                                # reattach does not settle its output orphaned.
                                extend_held_session_write(
                                    run_state,
                                    run_items=session_items_for_turn(turn_result),
                                    response_id=turn_result.model_response.response_id,
                                    store=store_setting,
                                    run_items_are_the_session_view=True,
                                    handoff_input_filtered=turn_result.handoff_input_filtered,
                                    reasoning_item_id_policy=(run_state._reasoning_item_id_policy),
                                )
                            # Do not expose an approval until its call is saved or held.
                            if run_state is not None and isinstance(
                                pause_step, NextStepInterruption
                            ):
                                update_run_state_for_interruption(
                                    run_state=run_state,
                                    model_responses=model_responses,
                                    processed_response=processed_response_for_state,
                                    generated_items=generated_items,
                                    session_items=session_items,
                                    current_turn=current_turn,
                                    next_step=pause_step,
                                )
                            # Ensure starting_input is not None and not RunState
                            interruption_result_input2: str | list[TResponseInputItem] = (
                                normalized_starting_input
                            )
                            result = build_interruption_result(
                                result_input=interruption_result_input2,
                                session_items=session_items,
                                model_responses=model_responses,
                                current_agent=current_agent,
                                input_guardrail_results=input_guardrail_results,
                                tool_input_guardrail_results=tool_input_guardrail_results,
                                tool_output_guardrail_results=tool_output_guardrail_results,
                                context_wrapper=context_wrapper,
                                pause_step=pause_step,
                                processed_response=processed_response_for_state,
                                tool_use_tracker=tool_use_tracker,
                                max_turns=max_turns,
                                current_turn=current_turn,
                                generated_items=generated_items,
                                run_state=run_state,
                                original_input=original_input,
                            )
                            return _finalize_result(result)
                        elif isinstance(turn_result.next_step, NextStepHandoff):
                            current_agent = cast(Agent[TContext], turn_result.next_step.new_agent)
                            if run_state is not None:
                                run_state._current_agent = current_agent
                                run_state._current_step = NextStepRunAgain()
                            # Next agent starts with the nested/filtered input.
                            # Assign without type annotation to avoid redefinition error
                            starting_input = turn_result.original_input
                            original_input = turn_result.original_input
                            current_span.finish(reset_current=True)
                            current_span = None
                            should_run_agent_start_hooks = True
                        elif isinstance(turn_result.next_step, NextStepRunAgain):
                            if run_state is not None:
                                run_state._current_step = turn_result.next_step
                            await save_turn_items_if_needed(
                                session=session,
                                run_state=run_state,
                                session_persistence_enabled=session_persistence_enabled,
                                input_guardrail_results=input_guardrail_results,
                                items=session_items_for_turn(turn_result),
                                response_id=turn_result.model_response.response_id,
                                store=store_setting,
                                wrapper=context_wrapper,
                            )
                            continue
                        else:
                            raise AgentsException(
                                f"Unknown next step type: {type(turn_result.next_step)}"
                            )
                    finally:
                        # execute_tools_and_side_effects returns a SingleStepResult that
                        # stores direct references to the `pre_step_items` and `new_step_items`
                        # lists it manages internally. Clear them here so the next turn does not
                        # hold on to items from previous turns and to avoid leaking agent refs.
                        turn_result.pre_step_items.clear()
                        turn_result.new_step_items.clear()
            except BaseException as exc:
                run_exception = exc
                if _is_error_data_redacted(exc):
                    _detach_data_redacted_error_traceback(exc)
                else:
                    attach_generic_agent_error(
                        current_span,
                        exc,
                        trace_include_sensitive_data=run_config.trace_include_sensitive_data,
                    )
                    if isinstance(exc, AgentsException):
                        _clear_data_redacted_error_traceback(exc)
                        public_tool_output_results = tool_output_guardrail_results
                        if (
                            run_state is not None
                            and isinstance(run_state._current_step, NextStepInterruption)
                            and run_state._last_processed_response is not None
                        ):
                            # Pending execution records belong only to the retry checkpoint.
                            processed = run_state._last_processed_response
                            public_tool_output_results = tool_output_guardrail_results[
                                : processed.tool_output_guardrail_result_start
                            ]
                        exc.run_data = RunErrorDetails(
                            input=original_input,
                            new_items=(
                                resumed_failure_items(run_state, current_agent, run_config)
                                if run_state is not None
                                and isinstance(run_state._current_step, NextStepInterruption)
                                else session_items
                            ),
                            raw_responses=model_responses,
                            last_agent=current_agent,
                            context_wrapper=context_wrapper,
                            input_guardrail_results=input_guardrail_results,
                            output_guardrail_results=output_guardrail_results,
                            tool_input_guardrail_results=tool_input_guardrail_results,
                            tool_output_guardrail_results=public_tool_output_results,
                        )
                raise
            finally:
                with _preserve_run_failure(run_exception is not None):
                    returning_result: RunResult | None = None
                    try:
                        await _join_owned_work(completed_result, state=run_state)
                        await _run_cleanup("protected", cleanup_models_after_run, tool_use_tracker)

                        async def enqueue_memory() -> None:
                            if _owner_cancelled():
                                return
                            memory_input = _sandbox_memory_input(
                                memory_input_items_for_persistence=memory_input_items_for_persistence,
                                original_user_input=original_user_input,
                                original_input=original_input,
                            )
                            if completed_result is not None:
                                await sandbox_runtime.enqueue_memory_result(
                                    completed_result,
                                    input_override=memory_input,
                                )
                            elif run_exception is not None:
                                current_step = getattr(run_state, "_current_step", None)
                                await sandbox_runtime.enqueue_memory_payload(
                                    input=memory_input,
                                    new_items=session_items,
                                    final_output=None,
                                    interruptions=approvals_from_step(current_step),
                                    terminal_metadata=terminal_metadata_for_exception(
                                        run_exception
                                    ),
                                )

                        try:
                            await _run_cleanup("persisting", enqueue_memory)
                        except Exception as error:
                            log_model_and_tool_action_warning(
                                logger, "Failed to enqueue sandbox memory after run", error
                            )
                        # An earlier teardown failure or cancellation takes precedence.
                        returning_result = completed_result if run_exception is None else None
                    finally:
                        # Release the sandbox and agent guard even if earlier cleanup is cancelled.
                        try:
                            await sandbox_runtime.cleanup(
                                completed_result,
                                failed=returning_result is None,
                                retained_state=isinstance(input, RunState),
                            )
                        except Exception as error:
                            if returning_result is not None and (
                                returning_result.interruptions
                                or returning_result.checkpoint_reason
                                or isinstance(error, _SandboxSnapshotConflictError)
                            ):
                                raise
                            log_tool_action_warning(
                                logger, "Failed to clean up sandbox resources after run", error
                            )
                        finally:
                            if completed_result is not None:
                                completed_result._sandbox_session = None
                            try:
                                await _run_cleanup(
                                    "protected",
                                    _dispose_run_computers,
                                    run_context=context_wrapper,
                                )
                            except Exception as error:
                                log_tool_action_warning(
                                    logger, "Failed to dispose computers after run", error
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

    def run_sync(
        self,
        starting_agent: Agent[TContext],
        input: str | list[TResponseInputItem] | RunState[TContext],
        **kwargs: Unpack[RunOptions[TContext]],
    ) -> RunResult:
        redacted_error: BaseException | None = None
        redacted_source: BaseException | None
        try:
            with _IndependentRunnerScope():
                return self._run_sync_impl(starting_agent, input, **kwargs)
        except BaseException as error:
            if _is_error_data_redacted(error):
                redacted_source = error
            else:
                redacted_source = _data_redacted_cancellation_source(error)
            if redacted_source is None:
                raise
            if isinstance(redacted_source, asyncio.CancelledError):
                redacted_error = _prepare_data_redacted_error(redacted_source)
            else:
                _detach_data_redacted_error_traceback(redacted_source)
                redacted_error = redacted_source

        redacted_source = None
        self = cast(Any, None)
        starting_agent = cast(Any, None)
        input = cast(Any, None)
        cast(dict[str, Any], kwargs).clear()
        assert redacted_error is not None
        _detach_data_redacted_error_traceback(redacted_error)
        _raise_data_redacted_error(redacted_error)

    def _run_sync_impl(
        self,
        starting_agent: Agent[TContext],
        input: str | list[TResponseInputItem] | RunState[TContext],
        **kwargs: Unpack[RunOptions[TContext]],
    ) -> RunResult:
        context = kwargs.get("context")
        max_turns = kwargs.get("max_turns", DEFAULT_MAX_TURNS)
        hooks = kwargs.get("hooks")
        run_config = kwargs.get("run_config")
        error_handlers = kwargs.get("error_handlers")
        previous_response_id = kwargs.get("previous_response_id")
        auto_previous_response_id = kwargs.get("auto_previous_response_id", False)
        conversation_id = kwargs.get("conversation_id")
        session = kwargs.get("session")

        # Python 3.14 stopped implicitly wiring up a default event loop
        # when synchronous code touches asyncio APIs for the first time.
        # Several of our synchronous entry points (for example the Redis/SQLAlchemy session helpers)
        # construct asyncio primitives like asyncio.Lock during __init__,
        # which binds them to whatever loop happens to be the thread's default at that moment.
        # To keep those locks usable we must ensure that run_sync reuses that same default loop
        # instead of hopping over to a brand-new asyncio.run() loop.
        try:
            already_running_loop = asyncio.get_running_loop()
        except RuntimeError:
            already_running_loop = None

        if already_running_loop is not None:
            # This method is only expected to run when no loop is already active.
            # (Each thread has its own default loop; concurrent sync runs should happen on
            # different threads. In a single thread use the async API to interleave work.)
            raise RuntimeError(
                "AgentRunner.run_sync() cannot be called when an event loop is already running."
            )

        with warnings.catch_warnings():
            # Older Python versions warn when looking up a loop from synchronous code.
            warnings.filterwarnings(
                "ignore", message="There is no current event loop$", category=DeprecationWarning
            )
            try:
                default_loop = asyncio.get_event_loop()
            except RuntimeError:
                default_loop = None

        if default_loop is None or default_loop.is_closed():
            default_loop = asyncio.new_event_loop()
            asyncio.set_event_loop(default_loop)

        # We intentionally leave the default loop open even if we had to create one above. Session
        # instances and other helpers stash loop-bound primitives between calls and expect to find
        # the same default loop every time run_sync is invoked on this thread.
        # Schedule the async run on the default loop so that we can manage cancellation explicitly.
        task = default_loop.create_task(
            self.run(
                starting_agent,
                input,
                session=session,
                context=context,
                max_turns=max_turns,
                hooks=hooks,
                run_config=run_config,
                error_handlers=error_handlers,
                previous_response_id=previous_response_id,
                auto_previous_response_id=auto_previous_response_id,
                conversation_id=conversation_id,
            )
        )

        try:
            # Drive the coroutine to completion, harvesting the final RunResult.
            return default_loop.run_until_complete(task)
        except BaseException as error:
            # If the sync caller aborts (KeyboardInterrupt, etc.), make sure the scheduled task
            # does not linger on the shared loop by cancelling it and waiting for completion.
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    default_loop.run_until_complete(task)
            if _is_error_data_redacted(error) or isinstance(error, ModelBehaviorError):
                _detach_data_redacted_error_traceback(error)
            raise
        finally:
            if not default_loop.is_closed():
                # The loop stays open for subsequent runs, but we still need to flush any pending
                # async generators so their cleanup code executes promptly.
                with contextlib.suppress(RuntimeError):
                    default_loop.run_until_complete(default_loop.shutdown_asyncgens())

    def run_streamed(
        self,
        starting_agent: Agent[TContext],
        input: str | list[TResponseInputItem] | RunState[TContext],
        **kwargs: Unpack[RunOptions[TContext]],
    ) -> RunResultStreaming:
        run_config, owns_model_provider = _normalize_run_config_for_runner(kwargs.get("run_config"))
        # Claim before preparing a resume, which can change the caller's RunState.
        with contextlib.ExitStack() as startup:
            configured_queue = run_config.input_queue
            input_queue: _RunInputBuffer | None
            if isinstance(configured_queue, RemoteRunInputQueue):
                try:
                    input_queue = configured_queue._bind()
                except UserError as error:
                    _mark_error_data_redacted(error)
                    _detach_data_redacted_error_traceback(error)
                    del configured_queue, run_config, kwargs, starting_agent, input
                    _raise_data_redacted_error(error)
            else:
                input_queue = configured_queue
            steer = startup.enter_context(_input_queue_scope(input_queue))
            streamed_result = self._run_streamed_impl(
                starting_agent, input, run_config, input_queue, steer, kwargs
            )
            if isinstance(input_queue, RemoteConsumer):
                input_queue.stream = streamed_result
            if steer is not None:
                # The task can be cancelled before entering its own try/finally.
                assert streamed_result.run_loop_task is not None
                queue_scope = startup.pop_all()
                streamed_result.run_loop_task.add_done_callback(lambda _: queue_scope.close())
        if owns_model_provider:
            model_provider = run_config.model_provider
            streamed_result._ensure_model_provider_cleanup_on_completion(
                lambda: _close_runner_owned_model_provider(model_provider)
            )
        streamed_result.ensure_sandbox_cleanup_on_completion()
        return streamed_result

    def _run_streamed_impl(
        self,
        starting_agent: Agent[TContext],
        input: str | list[TResponseInputItem] | RunState[TContext],
        run_config: RunConfig,
        input_queue: _RunInputBuffer | None,
        steer: asyncio.Future[None] | None,
        kwargs: RunOptions[TContext],
    ) -> RunResultStreaming:
        context = kwargs.get("context")
        max_turns = kwargs.get("max_turns", DEFAULT_MAX_TURNS)
        hooks = cast(RunHooks[TContext], validate_run_hooks(kwargs.get("hooks")))
        error_handlers = kwargs.get("error_handlers")
        previous_response_id = kwargs.get("previous_response_id")
        auto_previous_response_id = kwargs.get("auto_previous_response_id", False)
        conversation_id = kwargs.get("conversation_id")
        session = kwargs.get("session")

        # Synchronous setup can invoke application providers before the task starts.
        # Restore caller context before creating the independently masked background task.
        with (
            _IndependentRunnerScope(),
            TraceCtxManager(
                workflow_name=run_config.workflow_name,
                trace_id=run_config.trace_id,
                group_id=run_config.group_id,
                metadata=run_config.trace_metadata,
                tracing=run_config.tracing,
                disabled=True,
            )
            if run_config.tracing_disabled
            else contextlib.nullcontext(),
        ):
            if isinstance(input, RunState):
                input._validate_handoff_guardrails(run_config.run_handoff_input_guardrails)

            # Handle RunState input
            is_resumed_state = isinstance(input, RunState)
            run_state: RunState[TContext] | None = None
            resolved_reasoning_item_id_policy = run_config.reasoning_item_id_policy
            input_for_result: str | list[TResponseInputItem]

            if is_resumed_state:
                run_state = cast(RunState[TContext], input)
                (
                    conversation_id,
                    previous_response_id,
                    auto_previous_response_id,
                ) = resolve_resumed_conversation_settings(
                    run_state=run_state,
                    conversation_id=conversation_id,
                    previous_response_id=previous_response_id,
                    auto_previous_response_id=auto_previous_response_id,
                )
                validate_session_conversation_settings(
                    session,
                    run_config=run_config,
                    conversation_id=conversation_id,
                    previous_response_id=previous_response_id,
                    auto_previous_response_id=auto_previous_response_id,
                )
                logger.debug(
                    "Resuming from RunState in run_streaming()",
                    extra=build_resumed_stream_debug_extra(
                        run_state,
                        include_tool_output=not _debug.DONT_LOG_TOOL_DATA,
                    ),
                )
                # When resuming, use the original_input from state.
                # primeFromState will mark items as sent so prepareInput skips them
                raw_input_for_result = run_state._original_input
                if resolved_reasoning_item_id_policy is None:
                    resolved_reasoning_item_id_policy = run_state._reasoning_item_id_policy
                input_for_result = normalize_resumed_input(
                    raw_input_for_result,
                    reasoning_item_id_policy=resolved_reasoning_item_id_policy,
                    session_reasoning_ids=run_state._session_reasoning_item_ids,
                )
                (
                    input_for_result,
                    run_state._nested_history_owned_session_item_refs,
                ) = reconcile_nested_history_owned_input_after_rewrite(
                    raw_input_for_result,
                    input_for_result,
                    run_state._nested_history_owned_session_item_refs,
                )
                # A stream cancelled before startup still exposes its initial input for replay.
                streamed_input = (
                    input_for_result
                    if resolved_reasoning_item_id_policy == "omit"
                    and run_state._session_reasoning_item_ids
                    else raw_input_for_result
                )
                run_state._original_input = copy_input_items(input_for_result)
                # Use context from RunState if not provided, otherwise override it.
                context_wrapper = resolve_resumed_context(
                    run_state=run_state,
                    context=context,
                )
                context_wrapper._resolve_function_approval_owners(starting_agent)

                # Override max_turns with the state's max_turns to preserve it across resumption
                max_turns = run_state._max_turns

            else:
                # input is already str | list[TResponseInputItem] when not RunState
                # Reuse input_for_result variable from outer scope
                input_for_result = cast(str | list[TResponseInputItem], input)
                validate_session_conversation_settings(
                    session,
                    run_config=run_config,
                    conversation_id=conversation_id,
                    previous_response_id=previous_response_id,
                    auto_previous_response_id=auto_previous_response_id,
                )
                context_wrapper = ensure_context_wrapper(context)
                context_wrapper._resolve_function_approval_owners(starting_agent)
                set_agent_tool_state_scope(context_wrapper, uuid4().hex)
                streamed_input = input_for_result
                run_state = RunState(
                    context=context_wrapper,
                    original_input=copy_input_items(input_for_result),
                    starting_agent=starting_agent,
                    max_turns=max_turns,
                    conversation_id=conversation_id,
                    previous_response_id=previous_response_id,
                    auto_previous_response_id=auto_previous_response_id,
                )

            if run_state is not None:
                run_state._reasoning_item_id_policy = resolved_reasoning_item_id_policy
                run_state._requires_handoff_input_guardrails = (
                    run_config.run_handoff_input_guardrails
                )

            schema_agent = (
                run_state._current_agent
                if run_state is not None and run_state._current_agent is not None
                else starting_agent
            )
            settings_check = _validate_initial_session(
                session,
                conversation_id,
                schema_agent,
                run_config,
                input,
                kwargs.get("hooks") is not None,
            )
            validate_output_guardrails_with_server_managed_conversation(
                schema_agent,
                run_config,
                conversation_id=conversation_id,
                previous_response_id=previous_response_id,
                auto_previous_response_id=auto_previous_response_id,
            )

            if is_resumed_state and run_state is not None:
                (
                    run_state._conversation_id,
                    run_state._previous_response_id,
                    run_state._auto_previous_response_id,
                ) = conversation_id, previous_response_id, auto_previous_response_id

            (
                trace_workflow_name,
                trace_id,
                trace_group_id,
                trace_metadata,
                trace_config,
            ) = resolve_trace_settings(run_state=run_state, run_config=run_config)

            # Reuse an active trace unless this run opts out. Start and finish any new trace in
            # the background task, where the actual work happens.
            new_trace = create_trace_for_run(
                workflow_name=trace_workflow_name,
                trace_id=trace_id,
                group_id=trace_group_id,
                metadata=trace_metadata,
                tracing=trace_config,
                disabled=run_config.tracing_disabled,
                trace_state=run_state._trace_state if run_state is not None else None,
                reattach_resumed_trace=is_resumed_state,
            )
            if run_state is not None:
                run_state.set_trace(new_trace if new_trace is not None else get_current_trace())

            sandbox_runtime = SandboxRuntime(
                starting_agent=starting_agent,
                run_config=run_config,
                rollout_id=_sandbox_memory_rollout_id(
                    run_config=run_config,
                    conversation_id=conversation_id,
                    session=session,
                ),
                run_state=run_state,
            )

            sandbox_runtime.assert_agent_supported(schema_agent)
            output_schema = get_output_schema(schema_agent)

            streamed_result = RunResultStreaming(
                input=copy_input_items(streamed_input),
                # When resuming from RunState, use session_items from state.
                # primeFromState will mark items as sent so prepareInput skips them.
                # Copy it: the streamed loop appends to new_items, and the caller still
                # owns the state as a resumable snapshot.
                new_items=list(run_state._session_items) if run_state is not None else [],
                current_agent=schema_agent,
                raw_responses=run_state._model_responses if run_state is not None else [],
                final_output=None,
                is_complete=False,
                current_turn=run_state._current_turn if run_state is not None else 0,
                max_turns=max_turns,
                input_guardrail_results=(
                    list(run_state._input_guardrail_results) if run_state is not None else []
                ),
                output_guardrail_results=(
                    list(run_state._output_guardrail_results) if run_state is not None else []
                ),
                tool_input_guardrail_results=(
                    list(getattr(run_state, "_tool_input_guardrail_results", []))
                    if run_state is not None
                    else []
                ),
                tool_output_guardrail_results=(
                    list(run_state._tool_output_guardrail_results)[
                        : (
                            run_state._last_processed_response.tool_output_guardrail_result_start
                            if isinstance(run_state._current_step, NextStepInterruption)
                            and run_state._last_processed_response is not None
                            else None
                        )
                    ]
                    if run_state is not None
                    else []
                ),
                _current_agent_output_schema=output_schema,
                trace=new_trace,
                context_wrapper=context_wrapper,
                interruptions=[],
                # Preserve persisted-count from state to avoid re-saving items when resuming.
                # If a cross-SDK state omits the counter, fall back to len(generated_items)
                # to avoid duplication.
                _current_turn_persisted_item_count=(
                    run_state._current_turn_persisted_item_count if run_state is not None else 0
                ),
                # When resuming from RunState, preserve the original input from the state
                # This ensures originalInput in serialized state reflects the first turn's input
                _original_input=(
                    copy_input_items(run_state._original_input)
                    if run_state is not None and run_state._original_input is not None
                    else copy_input_items(streamed_input)
                ),
            )
            # A stream can be cancelled before its background task starts.
            streamed_result._initial_input_guardrails_pending = not is_resumed_state and bool(
                starting_agent.input_guardrails or run_config.input_guardrails
            )
            streamed_result._model_input_items = (
                list(run_state._generated_items) if run_state is not None else []
            )
            streamed_result._replay_from_model_input_items = (
                list(run_state._generated_items) != list(run_state._session_items)
                if run_state is not None
                else False
            )
            streamed_result._reasoning_item_id_policy = resolved_reasoning_item_id_policy
            if run_state is not None:
                streamed_result._trace_state = run_state._trace_state
            # Store run_state in streamed_result._state so it's accessible throughout streaming
            # Now that we create run_state for both fresh and resumed runs, always set it
            streamed_result._conversation_id = conversation_id
            streamed_result._previous_response_id = previous_response_id
            streamed_result._auto_previous_response_id = auto_previous_response_id
            streamed_result._state = run_state
            if run_state is not None:
                streamed_result._tool_use_tracker_snapshot = (
                    run_state.get_tool_use_tracker_snapshot()
                )
            if sandbox_runtime.enabled:
                sandbox_runtime.apply_result_metadata(streamed_result)

        # Kick off the actual agent loop in the background and return the streamed result object.
        @streamed_result._script_sessions.track()
        @_computer_run_scope(context_wrapper, stream=streamed_result)
        async def run_loop_impl() -> None:
            configuration_agent = (
                run_state._current_agent
                if run_state is not None and run_state._current_agent is not None
                else starting_agent
            )
            with (
                # Mask the inherited span in this task; the streaming loop owns the trace.
                custom_span(name="Agent run", disabled=True)
                if run_config.tracing_disabled
                else contextlib.nullcontext(),
                sandbox_runtime._session_manager.agent_tool_scope(),
                _session_history_scope(session, run_state),
                agent_tool_configuration_run(configuration_agent),
                input_guardrail_tool_gate_scope(
                    settings_check=settings_check, run_state=run_state, stream=streamed_result
                ),
                track_span_usage(),
                skill_selection_scope(),
                track_skill_deliveries(
                    disabled=run_config.tracing_disabled
                    or not include_task_and_turn_spans(run_config.tracing)
                ),
            ):
                await start_streaming(
                    starting_input=input_for_result,
                    streamed_result=streamed_result,
                    starting_agent=starting_agent,
                    max_turns=max_turns,
                    hooks=hooks,
                    context_wrapper=context_wrapper,
                    run_config=run_config,
                    error_handlers=error_handlers,
                    previous_response_id=previous_response_id,
                    auto_previous_response_id=auto_previous_response_id,
                    conversation_id=conversation_id,
                    session=session,
                    run_state=run_state,
                    trace_workflow_name=trace_workflow_name,
                    input_queue=input_queue,
                    steer=steer,
                    is_resumed_state=is_resumed_state,
                    sandbox_runtime=sandbox_runtime,
                )

        async def run_loop() -> None:
            try:
                async with _sibling_snapshot_cleanup(
                    run_state,
                    run_config,
                    succeeded=lambda: (
                        streamed_result._stored_exception is None
                        and streamed_result._cancel_mode != "immediate"
                    ),
                ):
                    await run_body()
            except BaseException as error:
                streamed_result._finalize_run_loop_failure(error)
                raise
            else:
                if (
                    isinstance(input_queue, RemoteConsumer)
                    and streamed_result._stored_exception is None
                ):
                    input_queue.transferred()
                streamed_result._finalize_run_loop_failure(None)

        # Keep the outer task frame inside the boundary so it cannot retain run payloads.
        run_body = _stream_loop(
            run_state if is_resumed_state else None, streamed_result, run_loop_impl
        )
        with _IndependentRunnerScope():
            coroutine = _await_data_redacted_error_boundary(run_loop)
            try:
                streamed_result.run_loop_task = asyncio.create_task(coroutine)
            except BaseException:
                coroutine.close()
                raise
        return streamed_result


DEFAULT_AGENT_RUNNER = AgentRunner()
