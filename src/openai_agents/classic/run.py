from __future__ import annotations

# Keep the original SDK imports available to callers of this module.
import asyncio
import contextlib
import warnings
from collections.abc import Awaitable as _Awaitable, Callable as _Callable
from typing import TYPE_CHECKING as TYPE_CHECKING, Any, cast
from uuid import uuid4

from typing_extensions import Unpack

from . import _debug
from .agent import Agent
from .agent_tool_state import set_agent_tool_state_scope
from .exceptions import (
    AgentsException as AgentsException,
    InputGuardrailTripwireTriggered as InputGuardrailTripwireTriggered,
    MaxTurnsExceeded as MaxTurnsExceeded,
    ModelBehaviorError,
    OutputGuardrailTripwireTriggered as OutputGuardrailTripwireTriggered,
    RunErrorDetails as RunErrorDetails,
    UserError as UserError,
    _await_data_redacted_error_boundary,
    _detach_data_redacted_error_traceback,
    _is_error_data_redacted,
    _prepare_data_redacted_error,
    _raise_data_redacted_error,
)
from .guardrail import (
    InputGuardrailResult as InputGuardrailResult,
    OutputGuardrailResult as OutputGuardrailResult,
)
from .items import (
    InputItem as InputItem,
    ItemHelpers as ItemHelpers,
    ModelResponse as ModelResponse,
    RunItem as RunItem,
    TResponseInputItem,
)
from .lifecycle import RunHooks
from .logger import (
    log_model_and_tool_action_warning as log_model_and_tool_action_warning,
    log_tool_action_warning as log_tool_action_warning,
    logger,
)
from .memory import Session
from .result import RunResult, RunResultStreaming, _NonstreamRunResult
from .run_config import (
    DEFAULT_MAX_TURNS,
    CallModelData,
    CallModelInputFilter,
    ModelInputData,
    OutputGuardrailBlockedMessageArgs,
    OutputGuardrailBlockedMessageFormatter,
    ReasoningItemIdPolicy,
    RunConfig,
    RunOptions,
    ToolErrorFormatter,
    ToolErrorFormatterArgs,
    ToolExecutionConfig,
    ToolNameCollisionPolicy as ToolNameCollisionPolicy,
    ToolNotFoundBehavior,
)
from .run_context import RunContextWrapper, TContext
from .run_error_handlers import RunErrorHandlers
from .run_internal.agent_bindings import bind_public_agent as bind_public_agent
from .run_internal.agent_runner_helpers import (
    append_model_response_if_new as append_model_response_if_new,
    attach_usage_to_span as attach_usage_to_span,
    build_interruption_result as build_interruption_result,
    build_resumed_stream_debug_extra,
    ensure_context_wrapper,
    finalize_conversation_tracking as finalize_conversation_tracking,
    get_unsent_tool_call_ids_for_interrupted_state,  # noqa: F401
    input_guardrails_triggered as input_guardrails_triggered,
    reject_unrecoverable_terminal_state as reject_unrecoverable_terminal_state,
    resolve_processed_response as resolve_processed_response,
    resolve_resumed_context,
    resolve_resumed_conversation_settings,
    resolve_trace_settings,
    save_final_turn_items_after_guardrails as save_final_turn_items_after_guardrails,
    save_turn_items_if_needed as save_turn_items_if_needed,
    should_cancel_parallel_model_task_on_input_guardrail_trip,
    snapshot_usage as snapshot_usage,
    update_run_state_for_interruption as update_run_state_for_interruption,
    usage_delta as usage_delta,
    validate_output_guardrails_with_server_managed_conversation,
    validate_session_conversation_settings,
)
from .run_internal.agent_tool_configuration import agent_tool_configuration_run
from .run_internal.approvals import approvals_from_step as approvals_from_step
from .run_internal.blocked_output import (
    OUTPUT_GUARDRAIL_BLOCKED_TOOL_OUTPUT as OUTPUT_GUARDRAIL_BLOCKED_TOOL_OUTPUT,
)
from .run_internal.error_handlers import (
    attach_generic_agent_error as attach_generic_agent_error,
    build_run_error_data as build_run_error_data,
    resolve_run_error_handler_result as resolve_run_error_handler_result,
)
from .run_internal.guardrails import input_guardrail_tool_gate_scope
from .run_internal.items import (
    copy_input_items,
    ensure_nested_history_run_item_occurrence_key as ensure_nested_history_run_item_occurrence_key,
    normalize_resumed_input,
    reconcile_nested_history_owned_input_after_rewrite,
)
from .run_internal.model_provider_lifecycle import (
    _close_runner_owned_model_provider,
    _normalize_run_config_for_runner,
)
from .run_internal.oai_conversation import (
    OpenAIServerConversationTracker as OpenAIServerConversationTracker,
)
from .run_internal.prompt_cache_key import PromptCacheKeyResolver as PromptCacheKeyResolver
from .run_internal.run_grouping import resolve_run_grouping_id
from .run_internal.run_loop import (
    _sandbox_memory_input as _sandbox_memory_input,
    cleanup_models_after_run as cleanup_models_after_run,
    finalize_max_turns_handler_output as finalize_max_turns_handler_output,
    get_output_schema,
    handoff_input_check as handoff_input_check,
    preserve_tool_task_cancellation as preserve_tool_task_cancellation,
    resolve_interrupted_turn as resolve_interrupted_turn,
    run_input_guardrails as run_input_guardrails,
    run_output_guardrails as run_output_guardrails,
    run_single_turn as run_single_turn,
    start_streaming,
    validate_run_hooks,
)
from .run_internal.run_steps import (
    NextStepFinalOutput as NextStepFinalOutput,
    NextStepHandoff as NextStepHandoff,
    NextStepInterruption,
    NextStepRunAgain as NextStepRunAgain,
    ProcessedResponse as ProcessedResponse,
    SingleStepResult as SingleStepResult,
)
from .run_internal.session_persistence import (
    admit_pending_input as admit_pending_input,
    commit_server_pending_input as commit_server_pending_input,
    defer_interrupted_session_write as defer_interrupted_session_write,
    discard_held_current_response as discard_held_current_response,
    extend_held_session_write as extend_held_session_write,
    persist_resumed_turn as persist_resumed_turn,
    persist_session_items_for_guardrail_trip as persist_session_items_for_guardrail_trip,
    prepare_input_with_session as prepare_input_with_session,
    reconcile_nested_history_owned_session_item_refs,  # noqa: F401
    resume_pending_session_write as resume_pending_session_write,
    resumed_failure_items as resumed_failure_items,
    resumed_response_store as resumed_response_store,
    resumed_turn_items as resumed_turn_items,
    save_result_to_session as save_result_to_session,
    session_items_for_turn as session_items_for_turn,
    take_held_session_write as take_held_session_write,
    update_run_state_after_resume as update_run_state_after_resume,
)
from .run_internal.tool_use_tracker import (
    AgentToolUseTracker as AgentToolUseTracker,
    hydrate_tool_use_tracker as hydrate_tool_use_tracker,
    serialize_tool_use_tracker as serialize_tool_use_tracker,
)
from .run_state import RunState
from .sandbox.memory.rollouts import (
    terminal_metadata_for_exception as terminal_metadata_for_exception,
)
from .sandbox.runtime import SandboxRuntime
from .tool import dispose_resolved_computers as dispose_resolved_computers
from .tool_guardrails import (
    ToolInputGuardrailResult as ToolInputGuardrailResult,
    ToolOutputGuardrailResult as ToolOutputGuardrailResult,
)
from .tracing import (
    Span as Span,
    SpanError as SpanError,
    agent_span as agent_span,
    custom_span,
    get_current_trace,
    task_span as task_span,
    turn_span as turn_span,
)
from .tracing.config import include_task_and_turn_spans as include_task_and_turn_spans
from .tracing.context import TraceCtxManager, create_trace_for_run
from .tracing.span_data import AgentSpanData as AgentSpanData, TaskSpanData as TaskSpanData

DEFAULT_AGENT_RUNNER: AgentRunner = None  # type: ignore
# the value is set at the end of the module

__all__ = [
    "AgentRunner",
    "Runner",
    "RunConfig",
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


def _data_redacted_sync_cancellation_source(error: BaseException) -> BaseException | None:
    """Return the marked task cancellation wrapped by Python 3.10, if any."""
    if not issubclass(type(error), asyncio.CancelledError):
        return None
    try:
        context = cast(Any, BaseException.__context__).__get__(error, type(error))
    except BaseException:
        return None
    if (
        context is not None
        and issubclass(type(context), asyncio.CancelledError)
        and _is_error_data_redacted(context)
    ):
        return cast(BaseException, context)
    return None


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

        The agent will run in a loop until a final output is generated. The loop runs like so:

          1. The agent is invoked with the given input.
          2. If there is a final output (i.e. the agent produces something of type
             `agent.output_type`), the loop terminates.
          3. If there's a handoff, we run the loop again, with the new agent.
          4. Else, we run tool calls (if any), and re-run the loop.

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
            A run result containing all the inputs, guardrail results and the output of
            the last agent. Agents may perform handoffs, so we don't know the specific
            type of the output.
        """

        runner = DEFAULT_AGENT_RUNNER
        redacted_error: BaseException | None = None
        try:
            return await runner.run(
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

        The agent will run in a loop until a final output is generated. The loop runs:

          1. The agent is invoked with the given input.
          2. If there is a final output (i.e. the agent produces something of type
             `agent.output_type`), the loop terminates.
          3. If there's a handoff, we run the loop again, with the new agent.
          4. Else, we run tool calls (if any), and re-run the loop.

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
            A run result containing all the inputs, guardrail results and the output of
            the last agent. Agents may perform handoffs, so we don't know the specific
            type of the output.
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

        The agent will run in a loop until a final output is generated. The loop runs like so:

          1. The agent is invoked with the given input.
          2. If there is a final output (i.e. the agent produces something of type
             `agent.output_type`), the loop terminates.
          3. If there's a handoff, we run the loop again, with the new agent.
          4. Else, we run tool calls (if any), and re-run the loop.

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
        # Mask caller tracing before any run-owned preparation or cleanup can execute.
        with contextlib.ExitStack() as trace_stack:
            try:
                try:
                    if isinstance(input, RunState):
                        input._validate_handoff_guardrails(run_config.run_handoff_input_guardrails)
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
                    configuration_agent = (
                        input._current_agent
                        if isinstance(input, RunState) and input._current_agent is not None
                        else starting_agent
                    )
                    with (
                        agent_tool_configuration_run(configuration_agent),
                        input_guardrail_tool_gate_scope(
                            should_cancel_parallel_model_task_on_input_guardrail_trip
                        ),
                    ):
                        return await self._run_impl(starting_agent, input, **kwargs)
                except BaseException as error:
                    if not _is_error_data_redacted(error):
                        raise
                    _detach_data_redacted_error_traceback(error)
                    redacted_error = error
            finally:
                if owns_model_provider:
                    await _close_runner_owned_model_provider(run_config.model_provider)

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
        **kwargs: Unpack[RunOptions[TContext]],
    ) -> RunResult:
        stream, drive = self._prepare_run(starting_agent, input, streaming=False, **kwargs)
        assert isinstance(stream, _NonstreamRunResult)
        await drive()
        if stream._stored_exception is not None:
            raise stream._stored_exception

        return stream._as_run_result(starting_agent)

    def run_sync(
        self,
        starting_agent: Agent[TContext],
        input: str | list[TResponseInputItem] | RunState[TContext],
        **kwargs: Unpack[RunOptions[TContext]],
    ) -> RunResult:
        redacted_error: BaseException | None = None
        redacted_source: BaseException | None
        try:
            return self._run_sync_impl(starting_agent, input, **kwargs)
        except BaseException as error:
            if _is_error_data_redacted(error):
                redacted_source = error
            else:
                redacted_source = _data_redacted_sync_cancellation_source(error)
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

        policy = asyncio.get_event_loop_policy()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            try:
                default_loop = policy.get_event_loop()
            except RuntimeError:
                default_loop = policy.new_event_loop()
                policy.set_event_loop(default_loop)

        if default_loop.is_closed():
            default_loop = policy.new_event_loop()
            policy.set_event_loop(default_loop)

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

    def _prepare_run(
        self,
        starting_agent: Agent[TContext],
        input: str | list[TResponseInputItem] | RunState[TContext],
        *,
        streaming: bool,
        **kwargs: Unpack[RunOptions[TContext]],
    ) -> tuple[RunResultStreaming, _Callable[[], _Awaitable[None]]]:
        context = kwargs.get("context")
        max_turns = kwargs.get("max_turns", DEFAULT_MAX_TURNS)
        hooks = cast(RunHooks[TContext], validate_run_hooks(kwargs.get("hooks")))
        run_config = kwargs.get("run_config")
        error_handlers = kwargs.get("error_handlers")
        previous_response_id = kwargs.get("previous_response_id")
        auto_previous_response_id = kwargs.get("auto_previous_response_id", False)
        conversation_id = kwargs.get("conversation_id")
        session = kwargs.get("session")

        run_config, owns_model_provider = _normalize_run_config_for_runner(run_config)

        if streaming and isinstance(input, RunState):
            input._validate_handoff_guardrails(run_config.run_handoff_input_guardrails)

        # Synchronous setup can invoke application providers before the task starts.
        # Restore caller context before creating the independently masked background task.
        with (
            TraceCtxManager(
                workflow_name=run_config.workflow_name,
                trace_id=run_config.trace_id,
                group_id=run_config.group_id,
                metadata=run_config.trace_metadata,
                tracing=run_config.tracing,
                disabled=True,
            )
            if run_config.tracing_disabled and streaming
            else contextlib.nullcontext()
        ):
            # Handle RunState input
            is_resumed_state = isinstance(input, RunState)
            run_state: RunState[TContext] | None = None
            input_for_result: str | list[TResponseInputItem]
            starting_input = input if not is_resumed_state else None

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
                starting_input = run_state._original_input

                if streaming:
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
                input_for_result = normalize_resumed_input(raw_input_for_result)
                (
                    input_for_result,
                    run_state._nested_history_owned_session_item_refs,
                ) = reconcile_nested_history_owned_input_after_rewrite(
                    raw_input_for_result,
                    input_for_result,
                    run_state._nested_history_owned_session_item_refs,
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
                run_state = RunState(
                    context=context_wrapper,
                    original_input=copy_input_items(input_for_result),
                    starting_agent=starting_agent,
                    max_turns=max_turns,
                    conversation_id=conversation_id,
                    previous_response_id=previous_response_id,
                    auto_previous_response_id=auto_previous_response_id,
                )

            resolved_reasoning_item_id_policy: ReasoningItemIdPolicy | None = (
                run_config.reasoning_item_id_policy
                if run_config.reasoning_item_id_policy is not None
                else run_state._reasoning_item_id_policy
            )
            run_state._reasoning_item_id_policy = resolved_reasoning_item_id_policy
            run_state._requires_handoff_input_guardrails = run_config.run_handoff_input_guardrails

            schema_agent = (
                run_state._current_agent if run_state._current_agent is not None else starting_agent
            )
            if streaming:
                validate_output_guardrails_with_server_managed_conversation(
                    schema_agent,
                    run_config,
                    conversation_id=conversation_id,
                    previous_response_id=previous_response_id,
                    auto_previous_response_id=auto_previous_response_id,
                )

            if streaming and is_resumed_state:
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
            new_trace = (
                None
                if not streaming
                else create_trace_for_run(
                    workflow_name=trace_workflow_name,
                    trace_id=trace_id,
                    group_id=trace_group_id,
                    metadata=trace_metadata,
                    tracing=trace_config,
                    disabled=run_config.tracing_disabled,
                    trace_state=run_state._trace_state,
                    reattach_resumed_trace=is_resumed_state,
                )
            )
            if streaming:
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

            if streaming:
                sandbox_runtime.assert_agent_supported(schema_agent)
            output_schema = get_output_schema(schema_agent) if streaming else None

            streamed_input: str | list[TResponseInputItem] = (
                starting_input
                if starting_input is not None and not isinstance(starting_input, RunState)
                else ""
            )
            result_type = RunResultStreaming if streaming else _NonstreamRunResult
            streamed_result = result_type(
                input=copy_input_items(streamed_input),
                # When resuming from RunState, use session_items from state.
                # primeFromState will mark items as sent so prepareInput skips them.
                # Copy it: the streamed loop appends to new_items, and the caller still
                # owns the state as a resumable snapshot.
                new_items=list(run_state._session_items),
                current_agent=schema_agent,
                raw_responses=(
                    run_state._model_responses if streaming else list(run_state._model_responses)
                ),
                final_output=None,
                is_complete=False,
                current_turn=run_state._current_turn,
                max_turns=max_turns,
                input_guardrail_results=list(run_state._input_guardrail_results),
                output_guardrail_results=list(run_state._output_guardrail_results),
                tool_input_guardrail_results=(
                    list(getattr(run_state, "_tool_input_guardrail_results", []))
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
                ),
                _current_agent_output_schema=output_schema,
                trace=new_trace,
                context_wrapper=context_wrapper,
                interruptions=[],
                # Preserve persisted-count from state to avoid re-saving items when resuming.
                _current_turn_persisted_item_count=run_state._current_turn_persisted_item_count,
                # When resuming from RunState, preserve the original input from the state
                # This ensures originalInput in serialized state reflects the first turn's input
                _original_input=(
                    copy_input_items(run_state._original_input)
                    if run_state._original_input is not None
                    else copy_input_items(streamed_input)
                ),
            )
            streamed_result._model_input_items = list(run_state._generated_items)
            streamed_result._replay_from_model_input_items = list(
                run_state._generated_items
            ) != list(run_state._session_items)
            streamed_result._reasoning_item_id_policy = resolved_reasoning_item_id_policy
            streamed_result._trace_state = run_state._trace_state
            streamed_result._conversation_id = conversation_id
            streamed_result._previous_response_id = previous_response_id
            streamed_result._auto_previous_response_id = auto_previous_response_id
            streamed_result._state = run_state
            streamed_result._tool_use_tracker_snapshot = run_state.get_tool_use_tracker_snapshot()
            if sandbox_runtime.enabled:
                sandbox_runtime.apply_result_metadata(streamed_result)

        # Streaming runs own a background task. A regular run stays in the calling task.
        async def run_loop() -> None:
            configuration_agent = (
                run_state._current_agent if run_state._current_agent is not None else starting_agent
            )
            with (
                # Mask the inherited span in this task; the streaming loop owns the trace.
                custom_span(name="Agent run", disabled=True)
                if run_config.tracing_disabled and streaming
                else contextlib.nullcontext(),
                contextlib.nullcontext()
                if not streaming
                else agent_tool_configuration_run(configuration_agent),
                contextlib.nullcontext() if not streaming else input_guardrail_tool_gate_scope(),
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
                    is_resumed_state=is_resumed_state,
                    sandbox_runtime=sandbox_runtime,
                )

        # Keep the outer task frame inside the boundary so it cannot retain run payloads.
        if streaming:
            streamed_result.run_loop_task = asyncio.create_task(
                _await_data_redacted_error_boundary(run_loop)
            )
        if owns_model_provider:
            model_provider = run_config.model_provider
            streamed_result._ensure_model_provider_cleanup_on_completion(
                lambda: _close_runner_owned_model_provider(model_provider)
            )
        if streaming and sandbox_runtime.enabled:
            streamed_result.ensure_sandbox_cleanup_on_completion()
        return streamed_result, run_loop

    def run_streamed(
        self,
        starting_agent: Agent[TContext],
        input: str | list[TResponseInputItem] | RunState[TContext],
        **kwargs: Unpack[RunOptions[TContext]],
    ) -> RunResultStreaming:
        result, _ = self._prepare_run(starting_agent, input, streaming=True, **kwargs)
        return result


DEFAULT_AGENT_RUNNER = AgentRunner()
