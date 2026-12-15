"""
Tool execution helpers for the run pipeline. This module hosts execution-time helpers,
approval plumbing, and payload coercion. Action classes live in tool_actions.py.
"""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import functools
import inspect
import json
from collections import deque
from collections.abc import Awaitable, Callable, Coroutine, Mapping, Sequence
from typing import TYPE_CHECKING, Any, Literal, TypeVar, cast

from openai.types.responses import ResponseFunctionToolCall
from openai.types.responses.response_input_item_param import (
    ComputerCallOutputAcknowledgedSafetyCheck,
)
from openai.types.responses.response_input_param import McpApprovalResponse

from .. import _debug
from .._function_tool_arguments import FunctionToolApproval
from .._tool_identity import (
    FunctionToolLookupKey,
    NamedToolLookupKey,
    build_function_tool_lookup_map,
    get_function_tool_lookup_key,
    get_function_tool_lookup_key_for_call,
    get_function_tool_lookup_key_for_tool,
    get_function_tool_trace_name,
    get_hosted_mcp_approval_request_identity,
    get_tool_approval_item_call_id,
    get_tool_call_namespace,
    get_tool_call_trace_name,
    has_mcp_approval_policy,
    is_deferred_top_level_function_tool,
    normalize_tool_call_for_function_tool,
    should_allow_bare_name_approval_alias,
    tool_trace_name,
)
from ..agent import Agent, _check_tool_enablement
from ..agent_tool_state import (
    consume_agent_tool_run_result,
    get_agent_tool_state_scope,
    peek_agent_tool_run_result,
)
from ..editor import ApplyPatchOperation, ApplyPatchResult
from ..exceptions import (
    AgentsException,
    InputGuardrailTripwireTriggered,
    ModelBehaviorError,
    ToolInputGuardrailTripwireTriggered,
    ToolOutputGuardrailTripwireTriggered,
    UserError,
    _detach_data_redacted_error_traceback,
    _is_error_data_redacted,
    _mark_error_data_redacted,
    _mark_tool_local_cancellation,
    _protect_checked_error,
    _raise_data_redacted_error,
)
from ..items import (
    ItemHelpers,
    MCPApprovalResponseItem,
    RunItem,
    RunItemBase,
    ToolApprovalItem,
    ToolCallOutputItem,
)
from ..logger import log_tool_action_error as _log_tool_action_error, logger
from ..model_settings import ModelSettings
from ..run_config import RunConfig, ToolErrorFormatterArgs
from ..run_context import RunContextWrapper
from ..tool import (
    ApplyPatchTool,
    ComputerTool,
    ComputerToolSafetyCheckData,
    FunctionTool,
    FunctionToolCustomDataContext,
    FunctionToolResult,
    ShellActionRequest,
    ShellCallData,
    ShellCallOutcome,
    ShellCommandOutput,
    Tool,
    ToolOrigin,
    _computer_tool_uses_run_scoped_initializer,
    _consume_function_tool_default_failure,
    _invoke_function_tool_with_metadata,
    _is_programmatic_tool_call,
    default_tool_error_function,
    get_function_tool_origin,
    maybe_invoke_function_tool_failure_error_function,
    resolve_computer,
    resolve_function_tool_failure_error_function,
)
from ..tool_context import ToolContext
from ..tool_guardrails import (
    ToolInputGuardrailData,
    ToolInputGuardrailResult,
    ToolOutputGuardrailData,
    ToolOutputGuardrailResult,
)
from ..tracing import Span, SpanError, function_span, get_current_trace
from ..tracing.provider import _function_tool_id_callback
from ..util import _coro, _error_tracing
from ..util._approvals import evaluate_function_tool_approval
from ..util._asyncio_tasks import _consume_future_exception, gather_with_cancel
from ..util._custom_data import maybe_extract_custom_data, merge_custom_data
from ..util._tool_errors import get_trace_tool_error
from ..util._types import MaybeAwaitable
from ._asyncio_progress import get_function_tool_task_progress_deadline
from .agent_bindings import AgentBindings, bind_public_agent
from .agent_tool_configuration import TurnFunction
from .approvals import append_approval_error_output
from .guardrails import (
    bind_run_checks,
    cancel_tools_on_input_guardrail_rejection,
    current_dispatch_check,
    get_input_guardrail_error,
    raise_if_input_guardrail_rejected,
    tool_cancellation_event,
)
from .items import (
    REJECTION_MESSAGE,
    extract_mcp_request_id,
    extract_mcp_request_id_from_run,
    function_rejection_item,
    function_tool_error_output,
)
from .run_steps import ToolRunFunction
from .tool_use_tracker import AgentToolUseTracker
from .turn_preparation import _CheckedInputFilter

if TYPE_CHECKING:
    from ..lifecycle import AgentHooks, RunHooks
    from .run_steps import (
        ToolRunApplyPatchCall,
        ToolRunComputerAction,
        ToolRunCustom,
        ToolRunFunction,
        ToolRunLocalShellCall,
        ToolRunShellCall,
    )

__all__ = [
    "maybe_reset_tool_choice",
    "initialize_computer_tools",
    "extract_tool_call_id",
    "coerce_shell_call",
    "parse_apply_patch_custom_input",
    "parse_apply_patch_function_args",
    "normalize_apply_patch_fallback_call",
    "extract_apply_patch_call_id",
    "coerce_apply_patch_operation",
    "coerce_apply_patch_operations",
    "normalize_apply_patch_result",
    "is_apply_patch_name",
    "normalize_shell_output",
    "serialize_shell_output",
    "resolve_exit_code",
    "render_shell_outputs",
    "truncate_shell_outputs",
    "normalize_max_output_length",
    "normalize_shell_output_entries",
    "format_shell_error",
    "get_trace_tool_error",
    "with_tool_function_span",
    "build_litellm_json_tool_call",
    "collect_manual_mcp_approvals",
    "index_approval_items_by_call_id",
    "resolve_approval_status",
    "resolve_approval_interruption",
    "resolve_approval_rejection_message",
    "function_needs_approval",
    "run_tool_end_hooks",
    "run_tool_start_hooks",
    "resolve_enabled_function_tools",
    "execute_function_tool_calls",
    "execute_custom_tool_calls",
    "execute_local_shell_calls",
    "execute_shell_calls",
    "execute_apply_patch_calls",
    "execute_computer_actions",
    "execute_approved_tools",
]

TToolSpanResult = TypeVar("TToolSpanResult")
_FUNCTION_TOOL_CANCELLED_DRAIN_SECONDS = 0.25
_FUNCTION_TOOL_CANCELLED_IMMEDIATE_STEP_LIMIT = 64
_FUNCTION_TOOL_POST_INVOKE_WAIT_SECONDS = 0.1


def record_pending_approval(config: RunConfig | None) -> None:
    if config is not None and isinstance(config.call_model_input_filter, _CheckedInputFilter):
        config.call_model_input_filter.on_pending_approval()


async def check_tool_callback(config: RunConfig | None, callback: object) -> None:
    """Recheck the turn before passing tool data to a policy or guardrail."""
    if config is not None and callable(callback):
        checked = config.call_model_input_filter
        if isinstance(checked, _CheckedInputFilter):
            await checked.before_dispatch()


async def run_tool_start_hooks(
    config: RunConfig,
    hooks: RunHooks[Any],
    agent_hooks: AgentHooks[Any] | None,
    context: RunContextWrapper[Any],
    agent: Agent[Any],
    tool: Tool,
) -> Callable[[], Awaitable[None]] | None:
    """Run both start hooks once. Return the dispatch check for subsequent driver calls."""
    checked = config.call_model_input_filter
    if isinstance(checked, _CheckedInputFilter):
        await checked.before_dispatch()
    await gather_with_cancel(
        hooks.on_tool_start(context, agent, tool),
        agent_hooks.on_tool_start(context, agent, tool)
        if agent_hooks is not None
        else _coro.noop_coroutine(),
    )
    if not isinstance(checked, _CheckedInputFilter):
        return None
    await checked.before_dispatch()
    return checked.before_dispatch


async def run_tool_end_hooks(
    config: RunConfig,
    hooks: RunHooks[Any],
    agent_hooks: AgentHooks[Any] | None,
    context: RunContextWrapper[Any],
    agent: Agent[Any],
    tool: Tool,
    result: object,
) -> None:
    """Check the turn again after a tool or metadata extractor has run."""
    checked = config.call_model_input_filter
    if isinstance(checked, _CheckedInputFilter):
        await checked.before_dispatch()
    await gather_with_cancel(
        hooks.on_tool_end(context, agent, tool, result),
        agent_hooks.on_tool_end(context, agent, tool, result)
        if agent_hooks is not None
        else _coro.noop_coroutine(),
    )


_FunctionToolFailureSource = Literal["direct", "cancelled_teardown", "post_invoke"]
_FunctionToolSettlementWaiter = Callable[
    [set[asyncio.Task[Any]], asyncio.AbstractEventLoop, float],
    Awaitable[bool],
]
_FunctionToolBackgroundExceptionMessage = Callable[[BaseException], str | None]


@dataclasses.dataclass(frozen=True)
class _FunctionToolFailure:
    """A function-tool failure with ordering metadata for arbitration."""

    error: BaseException
    order: int
    source: _FunctionToolFailureSource = "direct"


@dataclasses.dataclass(frozen=True)
class _ToolOutputGuardrailExecutionResult:
    """A tool output plus whether it was synthesized by a rejecting guardrail."""

    output: Any
    is_rejection: bool = False


@dataclasses.dataclass
class _FunctionToolTaskState:
    """Mutable execution state tracked for each function-tool task in a batch."""

    tool_run: ToolRunFunction
    order: int
    invoke_task: asyncio.Task[Any] | None = None
    in_post_invoke_phase: bool = False
    cancelled: asyncio.Event | None = None


def _background_cleanup_task_exception_message(exc: BaseException) -> str | None:
    """Return the loop-level message for late sibling-cleanup failures."""
    if isinstance(exc, asyncio.CancelledError):
        return None
    if isinstance(exc, Exception):
        return (
            "Background function tool task raised during cancellation cleanup after failure "
            "propagation."
        )
    return "Background function tool task raised a fatal exception."


def _background_post_invoke_task_exception_message(exc: BaseException) -> str | None:
    """Return the loop-level message for late post-invoke failures."""
    del exc
    return "Background function tool post-invoke task raised after failure propagation."


def _parent_cancelled_task_exception_message(exc: BaseException) -> str | None:
    """Return the loop-level message for detached tasks after parent cancellation."""
    if isinstance(exc, Exception):
        return None
    return "Background function tool task raised a fatal exception."


def _consume_function_tool_task_result(
    task: asyncio.Task[Any],
    *,
    message_for_exception: _FunctionToolBackgroundExceptionMessage,
) -> None:
    """Report background task failures according to the provided reporting policy."""
    if task.cancelled():
        return

    exc = task.exception()
    if exc is None:
        return

    message = message_for_exception(exc)
    if message is None:
        return

    task.get_loop().call_exception_handler(
        {
            "message": message,
            "exception": exc,
            "task": task,
        }
    )


def _get_function_tool_failure_priority(error: BaseException) -> int:
    """Return the precedence used to arbitrate concurrent function-tool failures."""
    if isinstance(error, asyncio.CancelledError):
        return 0
    if isinstance(error, Exception):
        return 1
    return 2


def _select_function_tool_failure(
    current_failure: _FunctionToolFailure | None,
    new_failure: _FunctionToolFailure | None,
) -> _FunctionToolFailure | None:
    """Keep the highest-priority failure, breaking ties by tool call order."""
    if current_failure is None:
        return new_failure
    if new_failure is None:
        return current_failure

    current_priority = _get_function_tool_failure_priority(current_failure.error)
    new_priority = _get_function_tool_failure_priority(new_failure.error)
    if new_priority > current_priority:
        return new_failure
    if new_priority == current_priority and new_failure.order < current_failure.order:
        return new_failure
    return current_failure


def _merge_late_function_tool_failure(
    current_failure: _FunctionToolFailure | None,
    late_failure: _FunctionToolFailure | None,
) -> _FunctionToolFailure | None:
    """Merge a late failure into the triggering failure without masking the root cause."""
    if current_failure is None:
        return late_failure
    if late_failure is None:
        return current_failure

    current_priority = _get_function_tool_failure_priority(current_failure.error)
    late_priority = _get_function_tool_failure_priority(late_failure.error)
    if late_priority > current_priority:
        return late_failure
    if late_priority < current_priority:
        return current_failure
    if late_failure.source == "post_invoke" and current_failure.source != "post_invoke":
        return late_failure
    return current_failure


def _attach_function_tool_task_result_callbacks(
    tasks: set[asyncio.Task[Any]],
    *,
    message_for_exception: _FunctionToolBackgroundExceptionMessage,
) -> None:
    """Attach a shared loop-level reporter to a set of background function-tool tasks."""
    callback = functools.partial(
        _consume_function_tool_task_result,
        message_for_exception=message_for_exception,
    )
    for task in tasks:
        task.add_done_callback(callback)


def _record_completed_function_tool_tasks(
    *,
    completed_tasks: Sequence[asyncio.Task[Any]],
    task_states: Mapping[asyncio.Task[Any], _FunctionToolTaskState],
    results_by_tool_run: dict[int, Any],
    failure_sources_by_task: Mapping[asyncio.Task[Any], _FunctionToolFailureSource] | None = None,
    ignore_cancelled_tasks: set[asyncio.Task[Any]] | None = None,
) -> _FunctionToolFailure | None:
    """Store finished task results and return the preferred failure, if any."""
    failure: _FunctionToolFailure | None = None
    ordered_done_tasks = sorted(completed_tasks, key=lambda task: task_states[task].order)
    ignored_tasks = ignore_cancelled_tasks or set()
    failure_sources = failure_sources_by_task or {}
    for task in ordered_done_tasks:
        task_state = task_states[task]
        tool_run = task_state.tool_run
        try:
            results_by_tool_run[id(tool_run)] = task.result()
        except BaseException as exc:
            if task in ignored_tasks and isinstance(exc, asyncio.CancelledError):
                continue
            failure = _select_function_tool_failure(
                failure,
                _FunctionToolFailure(
                    error=exc,
                    order=task_state.order,
                    source=failure_sources.get(task, "direct"),
                ),
            )
    return failure


def _collect_settled_function_tool_tasks(
    *,
    remaining_tasks: set[asyncio.Task[Any]],
    task_states: Mapping[asyncio.Task[Any], _FunctionToolTaskState],
    results_by_tool_run: dict[int, Any],
    failure_sources_by_task: Mapping[asyncio.Task[Any], _FunctionToolFailureSource] | None = None,
    ignore_cancelled_tasks: set[asyncio.Task[Any]] | None = None,
) -> tuple[_FunctionToolFailure | None, set[asyncio.Task[Any]]]:
    """Remove completed tasks from the pending set and record their outcomes."""
    settled_tasks = {task for task in remaining_tasks if task.done()}
    if not settled_tasks:
        return None, remaining_tasks

    new_failure = _record_completed_function_tool_tasks(
        completed_tasks=list(settled_tasks),
        task_states=task_states,
        results_by_tool_run=results_by_tool_run,
        failure_sources_by_task=failure_sources_by_task,
        ignore_cancelled_tasks=ignore_cancelled_tasks,
    )
    return new_failure, remaining_tasks - settled_tasks


async def _wait_for_cancelled_function_tool_task_progress(
    remaining_tasks: set[asyncio.Task[Any]],
    loop: asyncio.AbstractEventLoop,
    remaining_time: float,
    *,
    task_states: Mapping[asyncio.Task[Any], _FunctionToolTaskState],
) -> tuple[bool, bool]:
    """Wait until a cancelled sibling can make another self-driven step."""
    task_to_invoke_task = {
        tracked_task: task_state.invoke_task
        for tracked_task, task_state in task_states.items()
        if task_state.invoke_task is not None
    }
    progress_deadlines = {
        task: get_function_tool_task_progress_deadline(
            task=task,
            task_to_invoke_task=task_to_invoke_task,
            loop=loop,
        )
        for task in remaining_tasks
    }
    self_progressing_tasks = {
        task: deadline for task, deadline in progress_deadlines.items() if deadline is not None
    }
    if not self_progressing_tasks:
        return False, False

    now = loop.time()
    next_deadline = min(self_progressing_tasks.values())
    delay = max(0.0, next_deadline - now)
    if delay > 0:
        await asyncio.wait(
            set(self_progressing_tasks),
            timeout=min(delay, remaining_time),
            return_when=asyncio.FIRST_COMPLETED,
        )
        return True, False

    await asyncio.sleep(0)
    return True, True


async def _wait_for_function_tool_task_completion(
    remaining_tasks: set[asyncio.Task[Any]],
    _loop: asyncio.AbstractEventLoop,
    remaining_time: float,
) -> bool:
    """Wait briefly for a pending task to finish without forcing cancellation."""
    done_tasks, _ = await asyncio.wait(
        remaining_tasks,
        timeout=remaining_time,
        return_when=asyncio.FIRST_COMPLETED,
    )
    return bool(done_tasks)


async def _settle_pending_function_tool_tasks(
    *,
    pending_tasks: set[asyncio.Task[Any]],
    task_states: Mapping[asyncio.Task[Any], _FunctionToolTaskState],
    results_by_tool_run: dict[int, Any],
    timeout_seconds: float,
    wait_for_pending_tasks: _FunctionToolSettlementWaiter,
    failure_sources_by_task: Mapping[asyncio.Task[Any], _FunctionToolFailureSource] | None = None,
    ignore_cancelled_tasks: set[asyncio.Task[Any]] | None = None,
) -> tuple[_FunctionToolFailure | None, set[asyncio.Task[Any]]]:
    """Wait for pending tasks to settle within a bounded window and collect failures."""
    if not pending_tasks:
        return None, set()

    failure: _FunctionToolFailure | None = None
    remaining_tasks = set(pending_tasks)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_seconds

    while remaining_tasks:
        new_failure, remaining_tasks = _collect_settled_function_tool_tasks(
            remaining_tasks=remaining_tasks,
            task_states=task_states,
            results_by_tool_run=results_by_tool_run,
            failure_sources_by_task=failure_sources_by_task,
            ignore_cancelled_tasks=ignore_cancelled_tasks,
        )
        failure = _select_function_tool_failure(failure, new_failure)
        if failure is not None and not isinstance(failure.error, Exception):
            break

        remaining_time = deadline - loop.time()
        if not remaining_tasks or remaining_time <= 0:
            break

        should_continue = await wait_for_pending_tasks(remaining_tasks, loop, remaining_time)
        if not should_continue:
            break

    new_failure, remaining_tasks = _collect_settled_function_tool_tasks(
        remaining_tasks=remaining_tasks,
        task_states=task_states,
        results_by_tool_run=results_by_tool_run,
        failure_sources_by_task=failure_sources_by_task,
        ignore_cancelled_tasks=ignore_cancelled_tasks,
    )
    failure = _select_function_tool_failure(failure, new_failure)
    return failure, remaining_tasks


async def _drain_cancelled_function_tool_tasks(
    *,
    pending_tasks: set[asyncio.Task[Any]],
    task_states: Mapping[asyncio.Task[Any], _FunctionToolTaskState],
    results_by_tool_run: dict[int, Any],
    failure_sources_by_task: Mapping[asyncio.Task[Any], _FunctionToolFailureSource] | None = None,
    ignore_cancelled_tasks: set[asyncio.Task[Any]] | None = None,
) -> tuple[_FunctionToolFailure | None, set[asyncio.Task[Any]]]:
    """Drain cancelled siblings while they can continue making self-driven progress."""
    remaining_immediate_steps = _FUNCTION_TOOL_CANCELLED_IMMEDIATE_STEP_LIMIT

    async def _wait_for_progress(
        remaining: set[asyncio.Task[Any]],
        loop: asyncio.AbstractEventLoop,
        remaining_time: float,
    ) -> bool:
        nonlocal remaining_immediate_steps
        if remaining_immediate_steps <= 0:
            return False

        (
            should_continue,
            consumed_immediate_step,
        ) = await _wait_for_cancelled_function_tool_task_progress(
            remaining,
            loop,
            remaining_time,
            task_states=task_states,
        )
        if consumed_immediate_step:
            remaining_immediate_steps -= 1
        return should_continue

    return await _settle_pending_function_tool_tasks(
        pending_tasks=pending_tasks,
        task_states=task_states,
        results_by_tool_run=results_by_tool_run,
        timeout_seconds=_FUNCTION_TOOL_CANCELLED_DRAIN_SECONDS,
        wait_for_pending_tasks=_wait_for_progress,
        failure_sources_by_task=failure_sources_by_task,
        ignore_cancelled_tasks=ignore_cancelled_tasks,
    )


async def _wait_pending_function_tool_tasks_for_timeout(
    *,
    pending_tasks: set[asyncio.Task[Any]],
    task_states: Mapping[asyncio.Task[Any], _FunctionToolTaskState],
    results_by_tool_run: dict[int, Any],
    failure_sources_by_task: Mapping[asyncio.Task[Any], _FunctionToolFailureSource] | None = None,
    timeout_seconds: float,
) -> tuple[_FunctionToolFailure | None, set[asyncio.Task[Any]]]:
    """Wait briefly for post-invoke siblings so in-flight failures can still surface."""
    return await _settle_pending_function_tool_tasks(
        pending_tasks=pending_tasks,
        task_states=task_states,
        results_by_tool_run=results_by_tool_run,
        timeout_seconds=timeout_seconds,
        wait_for_pending_tasks=_wait_for_function_tool_task_completion,
        failure_sources_by_task=failure_sources_by_task,
    )


# --------------------------
# Public helpers
# --------------------------


def maybe_reset_tool_choice(
    agent: Agent[Any],
    tool_use_tracker: AgentToolUseTracker,
    model_settings: ModelSettings,
) -> ModelSettings:
    """Reset tool_choice if the agent was forced to pick a tool previously and should be reset."""
    if agent.reset_tool_choice is True and tool_use_tracker.has_used_tools(agent):
        return dataclasses.replace(model_settings, tool_choice=None)
    return model_settings


async def resolve_enabled_function_tools(
    agent: Agent[Any],
    context_wrapper: RunContextWrapper[Any],
    *,
    selected: Sequence[FunctionTool] = (),
) -> list[FunctionTool]:
    """Resolve enabled function tools without triggering MCP tool discovery."""

    function_tools = [tool for tool in agent.tools if isinstance(tool, FunctionTool)]
    if selected:
        # Check configured and discovered functions together, once per source.
        function_tools.extend(selected)
        function_tools = list({id(tool): tool for tool in function_tools}.values())
    if not function_tools:
        return []

    enabled_results = await _check_tool_enablement(agent, context_wrapper, function_tools)
    return [tool for tool, enabled in zip(function_tools, enabled_results, strict=False) if enabled]


async def initialize_computer_tools(
    *,
    tools: list[Tool],
    context_wrapper: RunContextWrapper[Any],
) -> list[Tool]:
    """Resolve computer tools and return run-local copies for model invocation."""
    computer_tools = [tool for tool in tools if isinstance(tool, ComputerTool)]
    if not computer_tools:
        return tools

    if (before_dispatch := current_dispatch_check()) is not None:
        await before_dispatch()
    run_scoped_tools = {
        tool for tool in computer_tools if _computer_tool_uses_run_scoped_initializer(tool)
    }

    resolved_computers = await gather_with_cancel(
        *(resolve_computer(tool=tool, run_context=context_wrapper) for tool in computer_tools)
    )
    resolved_by_tool = dict(zip(computer_tools, resolved_computers, strict=True))

    return [
        dataclasses.replace(tool, computer=resolved_by_tool[tool])
        if isinstance(tool, ComputerTool) and tool in run_scoped_tools
        else tool
        for tool in tools
    ]


def get_mapping_or_attr(target: Any, key: str) -> Any:
    """Allow mapping-or-attribute access so tool payloads can be dicts or objects."""
    if isinstance(target, Mapping):
        return target.get(key)
    return getattr(target, key, None)


def extract_tool_call_id(raw: Any) -> str | None:
    """Return a call ID from tool call payloads or approval items."""
    # OpenAI tool call payloads are documented to include a call_id/id so outputs can be matched.
    # See https://platform.openai.com/docs/guides/function-calling
    # We still guard against missing IDs to avoid hard failures on malformed or non-OpenAI inputs.
    if isinstance(raw, Mapping):
        candidate = raw.get("call_id") or raw.get("id")
        return candidate if isinstance(candidate, str) else None
    candidate = get_mapping_or_attr(raw, "call_id") or get_mapping_or_attr(raw, "id")
    return candidate if isinstance(candidate, str) else None


def extract_shell_call_id(tool_call: Any) -> str:
    """Ensure shell calls include a call_id before executing them."""
    value = get_mapping_or_attr(tool_call, "call_id")
    if not value:
        raise ModelBehaviorError("Shell call is missing call_id.")
    return str(value)


def coerce_shell_call(tool_call: Any) -> ShellCallData:
    """Normalize a shell call payload into ShellCallData for consistent execution."""
    call_id = extract_shell_call_id(tool_call)
    action_payload = get_mapping_or_attr(tool_call, "action")
    if action_payload is None:
        raise ModelBehaviorError("Shell call is missing an action payload.")

    commands_value = get_mapping_or_attr(action_payload, "commands")
    if isinstance(commands_value, str | bytes | bytearray) or not isinstance(
        commands_value, Sequence
    ):
        raise ModelBehaviorError(
            "Shell call action commands must be a sequence of command strings."
        )
    commands: list[str] = []
    for entry in commands_value:
        if entry is None:
            continue
        commands.append(str(entry))
    if not commands:
        raise ModelBehaviorError("Shell call action must include at least one command.")

    # Zero intentionally follows the same alias fallback as None because it has no portable
    # meaning across application-provided shell executors.
    timeout_value = None
    for candidate in (
        get_mapping_or_attr(action_payload, "timeout_ms"),
        get_mapping_or_attr(action_payload, "timeoutMs"),
        get_mapping_or_attr(action_payload, "timeout"),
    ):
        if candidate is None or (
            isinstance(candidate, int | float)
            and not isinstance(candidate, bool)
            and candidate == 0
        ):
            continue
        timeout_value = candidate
        break

    if timeout_value is None:
        timeout_ms = None
    elif isinstance(timeout_value, bool) or not isinstance(timeout_value, int) or timeout_value < 0:
        raise ModelBehaviorError(
            "Shell call action timeout must be a positive integer in milliseconds, zero, or None."
        )
    else:
        timeout_ms = timeout_value

    max_length_value = get_mapping_or_attr(action_payload, "max_output_length")
    if max_length_value is None:
        max_length_value = get_mapping_or_attr(action_payload, "maxOutputLength")
    max_output_length = int(max_length_value) if isinstance(max_length_value, int | float) else None

    action = ShellActionRequest(
        commands=commands,
        timeout_ms=timeout_ms,
        max_output_length=max_output_length,
    )

    status_value = get_mapping_or_attr(tool_call, "status")
    status_literal: Literal["in_progress", "completed"] | None = None
    if isinstance(status_value, str):
        lowered = status_value.lower()
        if lowered in {"in_progress", "completed"}:
            status_literal = cast(Literal["in_progress", "completed"], lowered)

    return ShellCallData(call_id=call_id, action=action, status=status_literal, raw=tool_call)


def _parse_apply_patch_json(payload: str, *, label: str) -> dict[str, Any]:
    """Parse apply_patch JSON payloads with consistent error messages."""
    try:
        parsed = json.loads(payload or "{}")
    except json.JSONDecodeError as exc:
        error = ModelBehaviorError(f"Invalid apply_patch {label} JSON: {exc}")
        if _debug.DONT_LOG_TOOL_DATA:
            _mark_error_data_redacted(error)
        raise error from exc
    if not isinstance(parsed, Mapping):
        error = ModelBehaviorError(f"Apply patch {label} must be a JSON object.")
        if _debug.DONT_LOG_TOOL_DATA:
            _mark_error_data_redacted(error)
        raise error
    return dict(parsed)


def parse_apply_patch_custom_input(input_json: str) -> dict[str, Any]:
    """Parse custom apply_patch tool input used by legacy hosted-tool rollouts."""
    parsed = _parse_apply_patch_json(input_json, label="input")
    if "operation" in parsed or "operations" in parsed:
        return parsed
    return {"operation": parsed}


def parse_apply_patch_function_args(arguments: str) -> dict[str, Any]:
    """Parse apply_patch function tool arguments from the model."""
    return _parse_apply_patch_json(arguments, label="arguments")


def normalize_apply_patch_fallback_call(tool_call: Any) -> dict[str, Any] | None:
    """Normalize supported custom/function apply_patch fallbacks into one pseudo-call."""
    call_type = get_mapping_or_attr(tool_call, "type")
    call_id = get_mapping_or_attr(tool_call, "call_id")
    if call_type == "custom_tool_call":
        parsed_operation = parse_apply_patch_custom_input(
            str(get_mapping_or_attr(tool_call, "input") or "")
        )
        pseudo_call = {
            "type": "apply_patch_call",
            **parsed_operation,
            "call_id": call_id,
        }
    elif call_type == "function_call":
        parsed_operation = parse_apply_patch_function_args(
            str(get_mapping_or_attr(tool_call, "arguments") or "")
        )
        pseudo_call = {
            "type": "apply_patch_call",
            "call_id": call_id,
            "operation": parsed_operation,
        }
    else:
        return None
    ItemHelpers.copy_tool_call_caller(tool_call, pseudo_call)
    return pseudo_call


def _get_apply_patch_call_id(tool_call: Any) -> str | None:
    value = get_mapping_or_attr(tool_call, "call_id")
    return str(value) if value else None


def extract_apply_patch_call_id(tool_call: Any) -> str:
    """Ensure apply_patch calls include a call_id for approvals and tracing."""
    call_id = _get_apply_patch_call_id(tool_call)
    if call_id is None:
        raise ModelBehaviorError("Apply patch call is missing call_id.")
    return call_id


def coerce_apply_patch_operation(
    tool_call: Any, *, context_wrapper: RunContextWrapper[Any]
) -> ApplyPatchOperation:
    """Normalize a single-operation tool payload for legacy callers."""
    operations = coerce_apply_patch_operations(tool_call, context_wrapper=context_wrapper)
    if len(operations) != 1:
        raise ModelBehaviorError(
            f"Apply patch call includes {len(operations)} operations; expected exactly one."
        )
    return operations[0]


def coerce_apply_patch_operations(
    tool_call: Any | None = None,
    *,
    context_wrapper: RunContextWrapper[Any],
) -> list[ApplyPatchOperation]:
    """Normalize apply_patch payloads into one or more editor operations."""
    call_id = _get_apply_patch_call_id(tool_call)
    raw_operations = get_mapping_or_attr(tool_call, "operations")
    if isinstance(raw_operations, list):
        operations = [
            _coerce_apply_patch_operation_payload(
                operation, context_wrapper=context_wrapper, call_id=call_id
            )
            for operation in raw_operations
        ]
        if not operations:
            raise ModelBehaviorError("Apply patch call includes no operations.")
        return operations

    raw_operation = get_mapping_or_attr(tool_call, "operation")
    if raw_operation is not None:
        return [
            _coerce_apply_patch_operation_payload(
                raw_operation, context_wrapper=context_wrapper, call_id=call_id
            )
        ]

    raise ModelBehaviorError("Apply patch call is missing an operation payload.")


def _coerce_apply_patch_operation_payload(
    raw_operation: Any, *, context_wrapper: RunContextWrapper[Any], call_id: str | None
) -> ApplyPatchOperation:
    """Normalize the tool payload into an ApplyPatchOperation the editor can consume."""
    if raw_operation is None:
        raise ModelBehaviorError("Apply patch call is missing an operation payload.")

    op_type_value = str(get_mapping_or_attr(raw_operation, "type"))
    if op_type_value not in {"create_file", "update_file", "delete_file"}:
        raise ModelBehaviorError(f"Unknown apply_patch operation: {op_type_value}")
    op_type_literal = cast(Literal["create_file", "update_file", "delete_file"], op_type_value)

    path = get_mapping_or_attr(raw_operation, "path")
    if not isinstance(path, str) or not path:
        raise ModelBehaviorError("Apply patch operation is missing a valid path.")

    diff_value = get_mapping_or_attr(raw_operation, "diff")
    if op_type_literal in {"create_file", "update_file"}:
        if not isinstance(diff_value, str) or not diff_value:
            raise ModelBehaviorError(
                f"Apply patch operation {op_type_literal} is missing the required diff payload."
            )
        diff: str | None = diff_value
    else:
        diff = None

    return ApplyPatchOperation(
        type=op_type_literal,
        path=str(path),
        diff=diff,
        ctx_wrapper=context_wrapper,
        move_to=_coerce_apply_patch_move_to(raw_operation),
        call_id=call_id,
    )


def _coerce_apply_patch_move_to(raw_operation: Any) -> str | None:
    move_to = get_mapping_or_attr(raw_operation, "move_to")
    if move_to is None:
        return None
    if not isinstance(move_to, str) or not move_to:
        raise ModelBehaviorError("Apply patch operation move_to must be a non-empty path.")
    return move_to


def normalize_apply_patch_result(
    result: ApplyPatchResult | Mapping[str, Any] | str | None,
) -> ApplyPatchResult | None:
    """Coerce editor return values into ApplyPatchResult for consistent handling."""
    if result is None:
        return None
    if isinstance(result, ApplyPatchResult):
        return result
    if isinstance(result, Mapping):
        status = result.get("status")
        output = result.get("output")
        normalized_status = status if status in {"completed", "failed"} else None
        normalized_output = str(output) if output is not None else None
        return ApplyPatchResult(status=normalized_status, output=normalized_output)
    if isinstance(result, str):
        return ApplyPatchResult(output=result)
    return ApplyPatchResult(output=str(result))


def is_apply_patch_name(name: str | None, tool: ApplyPatchTool | None) -> bool:
    """Allow flexible matching for apply_patch so existing names keep working."""
    if not name:
        return False
    candidate = name.strip().lower()
    if candidate.startswith("apply_patch"):
        return True
    if tool is not None and candidate == tool.name.strip().lower():
        return True
    return False


def normalize_shell_output(entry: ShellCommandOutput | Mapping[str, Any]) -> ShellCommandOutput:
    """Normalize shell output into ShellCommandOutput so downstream code sees a stable shape."""
    if isinstance(entry, ShellCommandOutput):
        return entry

    stdout = str(entry.get("stdout", "") or "")
    stderr = str(entry.get("stderr", "") or "")
    command_value = entry.get("command")
    provider_data_value = entry.get("provider_data")
    outcome_value = entry.get("outcome")

    outcome_type: Literal["exit", "timeout"] = "exit"
    exit_code_value: Any | None = None

    if isinstance(outcome_value, Mapping):
        type_value = outcome_value.get("type")
        if type_value == "timeout":
            outcome_type = "timeout"
        elif isinstance(type_value, str):
            outcome_type = "exit"
        exit_code_value = outcome_value.get("exit_code")
    else:
        status_str = str(entry.get("status", "completed") or "completed").lower()
        if status_str == "timeout":
            outcome_type = "timeout"
        if isinstance(outcome_value, str):
            if outcome_value == "failure":
                exit_code_value = 1
            elif outcome_value == "success":
                exit_code_value = 0
        if exit_code_value is None and "exit_code" in entry:
            exit_code_value = entry.get("exit_code")

    outcome = ShellCallOutcome(
        type=outcome_type,
        exit_code=_normalize_exit_code(exit_code_value),
    )

    return ShellCommandOutput(
        stdout=stdout,
        stderr=stderr,
        outcome=outcome,
        command=str(command_value) if command_value is not None else None,
        provider_data=cast(dict[str, Any], provider_data_value)
        if isinstance(provider_data_value, Mapping)
        else provider_data_value,
    )


def serialize_shell_output(output: ShellCommandOutput) -> dict[str, Any]:
    """Serialize ShellCommandOutput for persistence or cross-run transmission."""
    payload: dict[str, Any] = {
        "stdout": output.stdout,
        "stderr": output.stderr,
        "status": output.status,
        "outcome": {"type": output.outcome.type},
    }
    if output.outcome.type == "exit":
        payload["outcome"]["exit_code"] = output.outcome.exit_code
        if output.outcome.exit_code is not None:
            payload["exit_code"] = output.outcome.exit_code
    if output.command is not None:
        payload["command"] = output.command
    if output.provider_data:
        payload["provider_data"] = output.provider_data
    return payload


def resolve_exit_code(raw_exit_code: Any, outcome_status: str | None) -> int:
    """Fallback logic to produce an exit code when providers omit one."""
    normalized = _normalize_exit_code(raw_exit_code)
    if normalized is not None:
        return normalized

    normalized_status = (outcome_status or "").lower()
    if normalized_status == "success":
        return 0
    if normalized_status == "failure":
        return 1
    return 0


def render_shell_outputs(outputs: Sequence[ShellCommandOutput]) -> str:
    """Render shell outputs into human-readable text for tool responses."""
    if not outputs:
        return "(no output)"

    rendered_chunks: list[str] = []
    for result in outputs:
        chunk_lines: list[str] = []
        if result.command:
            chunk_lines.append(f"$ {result.command}")

        stdout = result.stdout.rstrip("\n")
        stderr = result.stderr.rstrip("\n")

        if stdout:
            chunk_lines.append(stdout)
        if stderr:
            if stdout:
                chunk_lines.append("")
            chunk_lines.append("stderr:")
            chunk_lines.append(stderr)

        if result.exit_code not in (None, 0):
            chunk_lines.append(f"exit code: {result.exit_code}")
        if result.status == "timeout":
            chunk_lines.append("status: timeout")

        chunk = "\n".join(chunk_lines).strip()
        rendered_chunks.append(chunk if chunk else "(no output)")

    return "\n\n".join(rendered_chunks)


def truncate_shell_outputs(
    outputs: Sequence[ShellCommandOutput], max_length: int
) -> list[ShellCommandOutput]:
    """Truncate shell output streams to a maximum combined length."""
    if max_length <= 0:
        return [
            ShellCommandOutput(
                stdout="",
                stderr="",
                outcome=output.outcome,
                command=output.command,
                provider_data=output.provider_data,
            )
            for output in outputs
        ]

    remaining = max_length
    truncated: list[ShellCommandOutput] = []
    for output in outputs:
        stdout = ""
        stderr = ""
        if remaining > 0 and output.stdout:
            stdout = output.stdout[:remaining]
            remaining -= len(stdout)
        if remaining > 0 and output.stderr:
            stderr = output.stderr[:remaining]
            remaining -= len(stderr)
        truncated.append(
            ShellCommandOutput(
                stdout=stdout,
                stderr=stderr,
                outcome=output.outcome,
                command=output.command,
                provider_data=output.provider_data,
            )
        )

    return truncated


def normalize_shell_output_entries(
    entries: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Normalize raw shell output entries into the model-facing payload."""
    structured_output: list[dict[str, Any]] = []
    for entry in entries:
        sanitized = dict(entry)
        status_value = sanitized.pop("status", None)
        sanitized.pop("provider_data", None)
        raw_exit_code = sanitized.pop("exit_code", None)
        sanitized.pop("command", None)
        outcome_value = sanitized.get("outcome")
        if isinstance(outcome_value, str):
            resolved_type = "exit"
            if status_value == "timeout":
                resolved_type = "timeout"
            outcome_payload: dict[str, Any] = {"type": resolved_type}
            if resolved_type == "exit":
                outcome_payload["exit_code"] = resolve_exit_code(raw_exit_code, outcome_value)
            sanitized["outcome"] = outcome_payload
        elif isinstance(outcome_value, dict):
            outcome_payload = dict(outcome_value)
            outcome_status = outcome_payload.pop("status", None)
            outcome_type = outcome_payload.get("type")
            if outcome_type != "timeout":
                status_str = outcome_status if isinstance(outcome_status, str) else None
                outcome_payload.setdefault(
                    "exit_code",
                    resolve_exit_code(raw_exit_code, status_str),
                )
            sanitized["outcome"] = outcome_payload
        structured_output.append(sanitized)
    return structured_output


def normalize_max_output_length(value: int | None) -> int | None:
    """Clamp negative max output lengths to zero while preserving None."""
    if value is None:
        return None
    return max(0, value)


def format_shell_error(error: Exception | BaseException | Any) -> str:
    """Best-effort stringify of shell errors to keep tool failures readable."""
    if isinstance(error, Exception):
        message = str(error)
        return message or error.__class__.__name__
    try:
        return str(error)
    except Exception:  # pragma: no cover - fallback only
        return repr(error)


def _tool_name_diagnostic_extra(tool_name: str) -> dict[str, object]:
    return {"tool_name": tool_name}


def log_tool_action_error(
    message: str,
    exc: Exception | BaseException,
    *,
    diagnostic_extra: Callable[[], Mapping[str, object]] | None = None,
) -> None:
    """Log a tool-action failure without leaking tool data.

    Tool exceptions can embed tool call arguments or output, so the exception is
    redacted by default (matching ``_debug.DONT_LOG_TOOL_DATA``). The full exception
    and traceback are logged only when tool-data logging is explicitly enabled.
    """
    _log_tool_action_error(
        logger,
        message,
        exc,
        stacklevel=4,
        diagnostic_extra=diagnostic_extra,
    )


async def with_tool_function_span(
    *,
    config: RunConfig,
    tool_name: str,
    fn: Callable[[Span[Any] | None], MaybeAwaitable[TToolSpanResult]],
) -> TToolSpanResult:
    """Execute a tool callback in a function span when tracing is active."""
    if config.tracing_disabled or get_current_trace() is None:
        result = fn(None)
        if inspect.isawaitable(result):
            return await result
        direct_result: object = result
        return cast(TToolSpanResult, direct_result)

    with function_span(tool_name) as span:
        try:
            result = fn(span)
            if inspect.isawaitable(result):
                return await result
        except asyncio.CancelledError:
            _mark_function_span_cancelled(span)
            raise
        span_result: object = result
        return cast(TToolSpanResult, span_result)


def _mark_function_span_cancelled(span: Span[Any]) -> None:
    """Record that a function span ended by cancellation, keeping any earlier error."""
    try:
        if span.error is None:
            span.set_error(SpanError(message="Function span cancelled", data=None))
    except Exception:
        # Tracing must not replace the cancellation being propagated.
        pass


def build_litellm_json_tool_call(output: ResponseFunctionToolCall) -> FunctionTool:
    """Wrap a JSON string result in a FunctionTool so LiteLLM can stream it."""

    async def on_invoke_tool(_ctx: ToolContext[Any], value: Any) -> Any:
        """Deserialize JSON strings so LiteLLM callers receive structured data."""
        if isinstance(value, str):
            return json.loads(value)
        return value

    return FunctionTool(
        name=output.name,
        description=output.name,
        params_json_schema={},
        on_invoke_tool=on_invoke_tool,
        strict_json_schema=True,
        is_enabled=True,
        _emit_tool_origin=False,
    )


async def resolve_approval_status(
    *,
    config: RunConfig | None = None,
    tool_name: str,
    call_id: str,
    raw_item: Any,
    agent: Agent[Any],
    context_wrapper: RunContextWrapper[Any],
    tool_namespace: str | None = None,
    tool_lookup_key: FunctionToolLookupKey | None = None,
    tool_origin: ToolOrigin | None = None,
    on_approval: Callable[[RunContextWrapper[Any], ToolApprovalItem], Any] | None = None,
) -> tuple[bool | None, ToolApprovalItem]:
    """Build approval item, run on_approval hook if needed, and return latest approval status."""
    approval_item = ToolApprovalItem(
        agent=agent,
        raw_item=raw_item,
        tool_name=tool_name,
        tool_namespace=tool_namespace,
        tool_origin=tool_origin,
        tool_lookup_key=tool_lookup_key,
    )
    approval_status = context_wrapper.get_approval_status(
        tool_name,
        call_id,
        tool_namespace=tool_namespace,
        existing_pending=approval_item,
        tool_lookup_key=tool_lookup_key,
        current_invocation=approval_item,
    )
    if approval_status is None and on_approval is not None:
        await check_tool_callback(config, on_approval)
        decision_result = on_approval(context_wrapper, approval_item)
        if inspect.isawaitable(decision_result):
            decision_result = await decision_result
        if isinstance(decision_result, Mapping):
            if decision_result.get("approve") is True:
                context_wrapper.approve_tool(approval_item)
            elif decision_result.get("approve") is False:
                reason = decision_result.get("reason")
                rejection_message = reason if isinstance(reason, str) and reason else None
                context_wrapper.reject_tool(
                    approval_item,
                    rejection_message=rejection_message,
                )
        approval_status = context_wrapper.get_approval_status(
            tool_name,
            call_id,
            tool_namespace=tool_namespace,
            existing_pending=approval_item,
            tool_lookup_key=tool_lookup_key,
            current_invocation=approval_item,
        )
    if approval_status is None:
        record_pending_approval(config)
    return approval_status, approval_item


def resolve_approval_interruption(
    approval_status: bool | None,
    approval_item: ToolApprovalItem,
    *,
    rejection_factory: Callable[[], RunItem],
) -> RunItem | ToolApprovalItem | None:
    """Return a rejection or pending approval item when approval is required."""
    if approval_status is False:
        return rejection_factory()
    if approval_status is not True:
        return approval_item
    return None


async def resolve_approval_rejection_message(
    *,
    context_wrapper: RunContextWrapper[Any],
    run_config: RunConfig,
    tool_type: Literal["function", "computer", "shell", "apply_patch", "custom"],
    tool_name: str,
    call_id: str,
    tool_call: Any | None = None,
    tool_namespace: str | None = None,
    tool_lookup_key: FunctionToolLookupKey | None = None,
    existing_pending: ToolApprovalItem | None = None,
) -> str:
    """Resolve model-visible output text for approval rejections."""
    explicit_message = context_wrapper.get_rejection_message(
        tool_name,
        call_id,
        tool_namespace=tool_namespace,
        tool_lookup_key=tool_lookup_key,
        existing_pending=existing_pending,
    )
    if explicit_message is not None:
        return explicit_message

    formatter = run_config.tool_error_formatter
    if formatter is None:
        return REJECTION_MESSAGE

    await check_tool_callback(run_config, formatter)
    if tool_call is not None:
        context_wrapper._mark_tool_invocation_executed(
            tool_call,
            tool_lookup_key=tool_lookup_key,
            tool_name=tool_name,
        )
    try:
        maybe_message = formatter(
            ToolErrorFormatterArgs(
                kind="approval_rejected",
                tool_type=tool_type,
                tool_name=tool_name,
                call_id=call_id,
                default_message=REJECTION_MESSAGE,
                run_context=context_wrapper,
            )
        )
        message = await maybe_message if inspect.isawaitable(maybe_message) else maybe_message
    except Exception as exc:
        log_tool_action_error(
            "Tool error formatter failed",
            exc,
            diagnostic_extra=functools.partial(_tool_name_diagnostic_extra, tool_name),
        )
        return REJECTION_MESSAGE

    if message is None:
        return REJECTION_MESSAGE

    if not isinstance(message, str):
        if _debug.DONT_LOG_TOOL_DATA:
            logger.error("Tool error formatter returned a non-string value")
        else:
            logger.error(
                "Tool error formatter returned non-string for %s: %s",
                tool_name,
                type(message).__name__,
            )
        return REJECTION_MESSAGE

    return message


async def function_needs_approval(
    function_tool: FunctionTool,
    context_wrapper: RunContextWrapper[Any],
    tool_call: ResponseFunctionToolCall,
) -> FunctionToolApproval:
    """Prepare and evaluate a single function invocation without executing it."""
    return await evaluate_function_tool_approval(
        function_tool, context_wrapper, tool_call.arguments, tool_call.call_id
    )


def _classify_hosted_mcp_pending_request(
    pending: ToolApprovalItem,
    current_request: Any,
) -> Literal["reuse_pending", "use_current", "use_current_with_pending_exact", "conflict"]:
    """Choose the safe identity source when reconciling pending and current requests."""
    pending_identity = get_hosted_mcp_approval_request_identity(pending)
    current_identity = get_hosted_mcp_approval_request_identity(current_request)
    if pending_identity is None or current_identity is None:
        return "conflict"
    if pending_identity.request_id is None or current_identity.request_id is None:
        return "conflict"
    if pending_identity.request_id != current_identity.request_id:
        return "conflict"
    if (
        pending_identity.server_label is not None
        and current_identity.server_label is not None
        and pending_identity.server_label != current_identity.server_label
    ):
        return "conflict"
    pending_tool_name = RunContextWrapper._resolve_hosted_mcp_tool_name(
        pending,
        pending_identity,
    )
    if (
        pending_tool_name is not None
        and current_identity.tool_name is not None
        and pending_tool_name != current_identity.tool_name
    ):
        return "conflict"
    if (
        current_identity.approval_identity is None
        and pending_identity.approval_identity is not None
    ):
        return "use_current"
    if (
        current_identity.approval_identity is not None
        and pending_identity.approval_identity is None
    ):
        return "use_current_with_pending_exact"
    return "reuse_pending"


def process_hosted_mcp_approvals(
    *,
    original_pre_step_items: Sequence[RunItem],
    mcp_approval_requests: Sequence[Any],
    context_wrapper: RunContextWrapper[Any],
    agent: Agent[Any],
    append_item: Callable[[RunItem], None],
) -> tuple[list[ToolApprovalItem], set[str]]:
    """Filter hosted MCP outputs and merge manual approvals so only coherent items remain."""
    hosted_mcp_approvals_by_id: dict[str, ToolApprovalItem] = {}
    for item in original_pre_step_items:
        if not isinstance(item, ToolApprovalItem):
            continue
        raw = item.raw_item
        if get_hosted_mcp_approval_request_identity(item) is None:
            continue
        request_id = extract_mcp_request_id(raw)
        if request_id:
            hosted_mcp_approvals_by_id[request_id] = item

    resumed_requests = [
        request
        for request in mcp_approval_requests
        if extract_mcp_request_id_from_run(request) in hosted_mcp_approvals_by_id
    ]
    responses, pending = collect_manual_mcp_approvals(
        agent=agent,
        requests=resumed_requests,
        context_wrapper=context_wrapper,
        existing_pending_by_call_id=hosted_mcp_approvals_by_id,
    )
    for item in responses:
        append_item(item)
    for item in pending:
        append_item(item)
    pending_ids = {
        request_id
        for item in pending
        if (request_id := extract_mcp_request_id(item.raw_item)) is not None
    }
    return pending, pending_ids


def collect_manual_mcp_approvals(
    *,
    agent: Agent[Any],
    requests: Sequence[Any],
    context_wrapper: RunContextWrapper[Any],
    existing_pending_by_call_id: Mapping[str, ToolApprovalItem] | None = None,
) -> tuple[list[MCPApprovalResponseItem], list[ToolApprovalItem]]:
    """Bridge hosted MCP approval requests with manual approvals to keep state consistent."""
    pending_lookup = existing_pending_by_call_id or {}
    approved: list[MCPApprovalResponseItem] = []
    pending: list[ToolApprovalItem] = []
    seen_request_ids: set[str] = set()

    for request in requests:
        request_item = get_mapping_or_attr(request, "request_item")
        request_id = extract_mcp_request_id_from_run(request)
        # The Responses API returns mcp_approval_request items with an id to correlate approvals.
        # See https://platform.openai.com/docs/guides/tools-connectors-mcp#approvals
        if request_id and request_id in seen_request_ids:
            continue
        if request_id:
            seen_request_ids.add(request_id)

        tool_name = RunContextWrapper._to_str_or_none(getattr(request_item, "name", None))
        tool_name = tool_name or get_mapping_or_attr(request, "mcp_tool").name

        current_approval_item = ToolApprovalItem(
            agent=agent,
            raw_item=request_item,
            tool_name=tool_name,
        )
        existing_pending = pending_lookup.get(request_id or "")
        if existing_pending is not None:
            context_wrapper._restore_pending_approval_binding(existing_pending)
        binding_status = context_wrapper._approved_tool_invocation_status(
            current_approval_item.raw_item
        )
        pending_resolution = (
            _classify_hosted_mcp_pending_request(existing_pending, request_item)
            if existing_pending is not None
            else "use_current"
        )
        identity_mismatch = pending_resolution == "conflict"
        if existing_pending is not None and pending_resolution == "reuse_pending":
            approval_item = existing_pending
        else:
            approval_item = current_approval_item
        allow_primary_legacy = (
            existing_pending is not None
            and not identity_mismatch
            and pending_resolution != "use_current_with_pending_exact"
        )
        approval_status, rejection_message = context_wrapper._resolve_hosted_mcp_approval_decision(
            approval_item,
            allow_legacy_exact=allow_primary_legacy,
        )
        if (
            approval_status is None
            and existing_pending is not None
            and pending_resolution == "use_current_with_pending_exact"
        ):
            approval_status, rejection_message = (
                context_wrapper._resolve_hosted_mcp_approval_decision(
                    existing_pending,
                    allow_legacy_exact=True,
                )
            )
        if approval_status is None and pending_resolution == "use_current_with_pending_exact":
            approval_status, rejection_message = (
                context_wrapper._resolve_hosted_mcp_approval_decision(
                    current_approval_item,
                    allow_legacy_exact=True,
                )
            )

        if approval_status is not None and binding_status is None:
            binding_status = context_wrapper._approved_tool_invocation_status(
                current_approval_item.raw_item
            )

        if binding_status is None:
            approval_item = current_approval_item

        if approval_status is not None and request_id:
            if binding_status is None:
                approval_status = None
            elif binding_status[1]:
                continue

        if approval_status is not None and request_id:
            approval_response_raw: McpApprovalResponse = {
                "type": "mcp_approval_response",
                "approval_request_id": request_id,
                "approve": approval_status,
            }
            if approval_status is False and rejection_message is not None:
                approval_response_raw["reason"] = rejection_message
            ItemHelpers.copy_tool_call_caller(request_item, approval_response_raw)
            approved.append(MCPApprovalResponseItem(raw_item=approval_response_raw, agent=agent))
            continue

        if approval_status is not None:
            continue

        pending.append(approval_item)

    return approved, pending


def index_approval_items_by_call_id(items: Sequence[RunItem]) -> dict[str, ToolApprovalItem]:
    """Build a mapping of tool call IDs to pending approval items."""
    approvals: dict[str, ToolApprovalItem] = {}
    for item in items:
        if not isinstance(item, ToolApprovalItem):
            continue
        call_id = get_tool_approval_item_call_id(item)
        if call_id:
            approvals[call_id] = item
    return approvals


def should_keep_hosted_mcp_item(
    item: RunItem,
    *,
    pending_hosted_mcp_approvals: Sequence[ToolApprovalItem],
    pending_hosted_mcp_approval_ids: set[str],
) -> bool:
    """Keep only hosted MCP approvals that match pending requests from the provider."""
    if not isinstance(item, ToolApprovalItem):
        return True
    if get_hosted_mcp_approval_request_identity(item) is None:
        return False
    request_id = extract_mcp_request_id(item.raw_item)
    return item in pending_hosted_mcp_approvals or (
        request_id is not None and request_id in pending_hosted_mcp_approval_ids
    )


def _uses_programmatic_output_schema(
    function_tool: FunctionTool,
    tool_call: Any,
) -> bool:
    """Return whether this call must satisfy its advertised program output schema."""
    return function_tool.output_json_schema is not None and _is_programmatic_tool_call(tool_call)


class _FunctionToolBatchExecutor:
    """Own the mutable state needed to execute and arbitrate a function-tool batch."""

    def __init__(
        self,
        *,
        bindings: AgentBindings[Any],
        tool_runs: list[ToolRunFunction],
        hooks: RunHooks[Any],
        context_wrapper: RunContextWrapper[Any],
        config: RunConfig,
        isolate_parallel_failures: bool | None,
        sibling_category_failure: asyncio.Event | None,
        admitted: asyncio.Event | None,
        on_tool_error_selected: Callable[[], None] | None,
        tool_output_committer: Callable[[RunItem], None] | None,
        tool_input_guardrail_results: list[ToolInputGuardrailResult] | None,
        tool_output_guardrail_results: list[ToolOutputGuardrailResult] | None,
    ) -> None:
        self.execution_agent = bindings.execution_agent
        self.public_agent = bindings.public_agent
        self.tool_runs = tool_runs
        self.hooks = hooks
        self.context_wrapper = context_wrapper
        self.config = config
        self.isolate_parallel_failures = (
            len(tool_runs) > 1 if isolate_parallel_failures is None else isolate_parallel_failures
        )
        self.sibling_category_failure = sibling_category_failure
        self.on_tool_error_selected = on_tool_error_selected
        self.tool_output_committer = tool_output_committer
        self.tool_input_guardrail_results = (
            tool_input_guardrail_results if tool_input_guardrail_results is not None else []
        )
        self.tool_output_guardrail_results = (
            tool_output_guardrail_results if tool_output_guardrail_results is not None else []
        )
        self.tool_state_scope_id = get_agent_tool_state_scope(context_wrapper)
        self.task_states: dict[asyncio.Task[Any], _FunctionToolTaskState] = {}
        self.teardown_cancelled_tasks: set[asyncio.Task[Any]] = set()
        self.results_by_tool_run: dict[int, Any] = {}
        self.schema_bypassed_tool_runs: set[int] = set()
        self.custom_data_by_tool_run: dict[int, dict[str, Any]] = {}
        self.output_items_by_tool_run: dict[int, ToolCallOutputItem] = {}
        self.pending_tasks: set[asyncio.Task[Any]] = set()
        self.propagating_failure: BaseException | None = None
        self.available_function_tools: list[FunctionTool] = []
        self.admitted = admitted
        self.max_function_tool_concurrency = (
            config.tool_execution.max_function_tool_concurrency
            if config.tool_execution is not None
            else None
        )

    async def execute(
        self,
    ) -> tuple[
        list[FunctionToolResult], list[ToolInputGuardrailResult], list[ToolOutputGuardrailResult]
    ]:
        with cancel_tools_on_input_guardrail_rejection(self._cancel_tools_for_input_rejection):
            return await self._execute()

    def _cancel_tools_for_input_rejection(self) -> None:
        cancellable_tasks, _ = self._partition_pending_tasks()
        self._cancel_tasks_once(cancellable_tasks)

    def _cancel_tasks_once(self, tasks: set[asyncio.Task[Any]]) -> None:
        """Keep overlapping teardown paths from interrupting a tool's cleanup."""
        for task in tasks:
            if not task.done() and task not in self.teardown_cancelled_tasks:
                self.teardown_cancelled_tasks.add(task)
                if (cancelled := self.task_states[task].cancelled) is not None:
                    cancelled.set()
                task.cancel()

    async def _execute(
        self,
    ) -> tuple[
        list[FunctionToolResult], list[ToolInputGuardrailResult], list[ToolOutputGuardrailResult]
    ]:
        checked = self.config.call_model_input_filter
        selections = []
        if isinstance(checked, _CheckedInputFilter):
            selections = [
                TurnFunction(self.public_agent, run.function_tool, self.context_wrapper, checked)
                for run in self.tool_runs
            ]
        self.available_function_tools = await resolve_enabled_function_tools(
            self.execution_agent,
            self.context_wrapper,
            selected=[selection.require_available() for selection in selections],
        )
        enabled_function_tool_ids = {id(tool) for tool in self.available_function_tools}
        configured_function_tool_ids = {
            id(tool) for tool in self.execution_agent.tools if isinstance(tool, FunctionTool)
        }
        for index, tool_run in enumerate(self.tool_runs):
            function_tool = (
                selections[index].require_available() if selections else tool_run.function_tool
            )
            function_tool_id = id(function_tool)
            if function_tool_id in enabled_function_tool_ids:
                continue
            if selections or function_tool_id in configured_function_tool_ids:
                raise ModelBehaviorError(
                    f"Tool {function_tool.name} is currently disabled for agent "
                    f"{self.public_agent.name}."
                )
            self.available_function_tools.append(function_tool)
            enabled_function_tool_ids.add(function_tool_id)
        if self.admitted is not None:
            self.admitted.set()
        pending_tool_runs = deque(enumerate(self.tool_runs))
        self._fill_tool_task_slots(pending_tool_runs)

        try:
            await self._drain_pending_tasks(pending_tool_runs)
        except BaseException as exc:
            if not isinstance(exc, (InputGuardrailTripwireTriggered, asyncio.CancelledError)) and (
                exc is not get_input_guardrail_error()
            ):
                raise
            if isinstance(exc, asyncio.CancelledError) and self.propagating_failure is exc:
                _mark_tool_local_cancellation(exc)
                raise
            if self.sibling_category_failure is not None and self.sibling_category_failure.is_set():
                await self._drain_pending_tasks_for_sibling_category_failure()
            else:
                self._cancel_pending_tasks_for_parent_cancellation()
            raise

        return (
            self._build_function_tool_results(),
            self.tool_input_guardrail_results,
            self.tool_output_guardrail_results,
        )

    def _fill_tool_task_slots(self, pending_tool_runs: deque[tuple[int, ToolRunFunction]]) -> None:
        raise_if_input_guardrail_rejected()
        max_concurrency = self.max_function_tool_concurrency
        available_slots = (
            len(pending_tool_runs)
            if max_concurrency is None
            else max_concurrency - len(self.pending_tasks)
        )
        while available_slots > 0 and pending_tool_runs:
            order, tool_run = pending_tool_runs.popleft()
            self._create_tool_task(tool_run, order)
            available_slots -= 1

    def _create_tool_task(self, tool_run: ToolRunFunction, order: int) -> None:
        # A policy can catch cancellation while completed siblings finish their checks.
        task_state = _FunctionToolTaskState(
            tool_run=tool_run, order=order, cancelled=tool_cancellation_event()
        )
        task = asyncio.create_task(
            bind_run_checks(self._run_single_tool, tool_cancelled=task_state.cancelled)(
                task_state=task_state,
                func_tool=tool_run.function_tool,
                tool_call=tool_run.tool_call,
            )
        )
        self.task_states[task] = task_state
        self.pending_tasks.add(task)

    async def _drain_pending_tasks(
        self,
        pending_tool_runs: deque[tuple[int, ToolRunFunction]],
    ) -> None:
        while self.pending_tasks:
            done_tasks, self.pending_tasks = await asyncio.wait(
                self.pending_tasks,
                return_when=asyncio.FIRST_COMPLETED,
            )
            completed_tasks = list(done_tasks)
            if self.teardown_cancelled_tasks:
                rejected_tasks = self.teardown_cancelled_tasks.intersection(completed_tasks)
                _attach_function_tool_task_result_callbacks(
                    rejected_tasks,
                    message_for_exception=_parent_cancelled_task_exception_message,
                )
                completed_tasks = [task for task in completed_tasks if task not in rejected_tasks]
            failure = _record_completed_function_tool_tasks(
                completed_tasks=completed_tasks,
                task_states=self.task_states,
                results_by_tool_run=self.results_by_tool_run,
            )
            if failure is not None:
                await self._raise_failure_after_draining_siblings(failure)
            raise_if_input_guardrail_rejected()
            self._fill_tool_task_slots(pending_tool_runs)

    async def _raise_failure_after_draining_siblings(
        self,
        failure: _FunctionToolFailure,
    ) -> None:
        if self.on_tool_error_selected is not None:
            self.on_tool_error_selected()
        cancellable_tasks, post_invoke_tasks = self._partition_pending_tasks()
        self._cancel_tasks_once(cancellable_tasks)

        late_failure, remaining_cancelled_tasks = await self._drain_cancelled_tasks(
            cancellable_tasks
        )
        post_invoke_failure, remaining_post_invoke_tasks = await self._wait_post_invoke_tasks(
            post_invoke_tasks
        )

        _attach_function_tool_task_result_callbacks(
            remaining_cancelled_tasks,
            message_for_exception=_background_cleanup_task_exception_message,
        )
        _attach_function_tool_task_result_callbacks(
            remaining_post_invoke_tasks,
            message_for_exception=_background_post_invoke_task_exception_message,
        )

        merged_failure = _merge_late_function_tool_failure(failure, late_failure)
        merged_failure = _merge_late_function_tool_failure(merged_failure, post_invoke_failure)
        assert merged_failure is not None
        self.pending_tasks = set()
        self.propagating_failure = merged_failure.error
        raise merged_failure.error

    def _partition_pending_tasks(self) -> tuple[set[asyncio.Task[Any]], set[asyncio.Task[Any]]]:
        cancellable_tasks = {
            task for task in self.pending_tasks if not self.task_states[task].in_post_invoke_phase
        }
        return cancellable_tasks, self.pending_tasks - cancellable_tasks

    async def _drain_cancelled_tasks(
        self,
        tasks: set[asyncio.Task[Any]],
    ) -> tuple[_FunctionToolFailure | None, set[asyncio.Task[Any]]]:
        late_failure_sources: dict[asyncio.Task[Any], _FunctionToolFailureSource] = dict.fromkeys(
            tasks,
            "cancelled_teardown",
        )
        return await _drain_cancelled_function_tool_tasks(
            pending_tasks=tasks,
            task_states=self.task_states,
            results_by_tool_run=self.results_by_tool_run,
            failure_sources_by_task=late_failure_sources,
            ignore_cancelled_tasks=tasks,
        )

    async def _wait_post_invoke_tasks(
        self,
        tasks: set[asyncio.Task[Any]],
    ) -> tuple[_FunctionToolFailure | None, set[asyncio.Task[Any]]]:
        post_invoke_failure_sources: dict[asyncio.Task[Any], _FunctionToolFailureSource] = (
            dict.fromkeys(tasks, "post_invoke")
        )
        return await _wait_pending_function_tool_tasks_for_timeout(
            pending_tasks=tasks,
            task_states=self.task_states,
            results_by_tool_run=self.results_by_tool_run,
            failure_sources_by_task=post_invoke_failure_sources,
            timeout_seconds=_FUNCTION_TOOL_POST_INVOKE_WAIT_SECONDS,
        )

    async def _drain_pending_tasks_for_sibling_category_failure(self) -> None:
        """Settle nested function tasks after another tool category fails."""
        cancellable_tasks, post_invoke_tasks = self._partition_pending_tasks()
        self._cancel_tasks_once(cancellable_tasks)

        try:
            _, remaining_cancelled_tasks = await self._drain_cancelled_tasks(cancellable_tasks)
            _, remaining_post_invoke_tasks = await self._wait_post_invoke_tasks(post_invoke_tasks)
        except BaseException:
            self._cancel_pending_tasks_for_parent_cancellation()
            self.pending_tasks = set()
            raise

        _attach_function_tool_task_result_callbacks(
            remaining_cancelled_tasks,
            message_for_exception=_background_cleanup_task_exception_message,
        )
        _attach_function_tool_task_result_callbacks(
            remaining_post_invoke_tasks,
            message_for_exception=_background_post_invoke_task_exception_message,
        )
        self.pending_tasks = set()

    def _cancel_pending_tasks_for_parent_cancellation(self) -> None:
        self._cancel_tasks_once(self.pending_tasks)
        _attach_function_tool_task_result_callbacks(
            self.pending_tasks,
            message_for_exception=_parent_cancelled_task_exception_message,
        )

    async def _run_single_tool(
        self,
        *,
        task_state: _FunctionToolTaskState,
        func_tool: FunctionTool,
        tool_call: ResponseFunctionToolCall,
    ) -> Any:
        raw_tool_call = tool_call
        outer_task = asyncio.current_task()
        task_state.in_post_invoke_phase = False

        tool_call = cast(
            ResponseFunctionToolCall,
            normalize_tool_call_for_function_tool(tool_call, func_tool),
        )
        trace_tool_name = (
            get_tool_call_trace_name(tool_call)
            or get_function_tool_trace_name(func_tool)
            or func_tool.name
        )
        span = function_span(trace_tool_name)
        notify = None if self.config.tracing_disabled else _function_tool_id_callback(span)
        with span as span_fn:
            if notify is not None and tool_call.call_id:
                notify(tool_call.call_id)
            tool_context_namespace = get_tool_call_namespace(raw_tool_call)
            if tool_context_namespace is None:
                tool_context_namespace = get_tool_call_namespace(tool_call)
            tool_context = ToolContext.from_agent_context(
                self.context_wrapper,
                tool_call.call_id,
                tool_call=raw_tool_call,
                tool_namespace=tool_context_namespace,
                agent=self.public_agent,
                run_config=self.config,
            )
            agent_hooks = self.public_agent.hooks
            if self.config.trace_include_sensitive_data:
                span_fn.span_data.input = tool_call.arguments

            try:
                approval_result = await self._maybe_execute_tool_approval(
                    func_tool=func_tool,
                    tool_call=tool_call,
                    raw_tool_call=raw_tool_call,
                    span_fn=span_fn,
                    tool_context=tool_context,
                    approval_evaluation=task_state.tool_run._approval_evaluation,
                )
                if approval_result is not None:
                    result = approval_result
                else:
                    result = await self._execute_single_tool_body(
                        outer_task=outer_task,
                        task_state=task_state,
                        func_tool=func_tool,
                        tool_call=tool_call,
                        tool_context=tool_context,
                        agent_hooks=agent_hooks,
                    )
            except asyncio.CancelledError:
                _mark_function_span_cancelled(span_fn)
                raise
            except Exception as e:
                # A checked dispatch can stop before calling the tool. Keep
                # a failed input guardrail out of tool errors and tool traces.
                if e is get_input_guardrail_error():
                    raise
                trace_error = get_trace_tool_error(
                    trace_include_sensitive_data=self.config.trace_include_sensitive_data,
                    error_message=str(e),
                )
                _error_tracing.attach_error_to_current_span(
                    SpanError(
                        message="Error running tool",
                        data={"tool_name": func_tool.name, "error": trace_error},
                    )
                )
                if isinstance(e, AgentsException):
                    raise
                error = UserError(f"Error running tool {func_tool.name}: {e}")
                if isinstance(self.config.call_model_input_filter, _CheckedInputFilter):
                    # An unhandled child error may also be retained by a retry policy.
                    if _is_error_data_redacted(e):
                        _detach_data_redacted_error_traceback(e)
                        _mark_error_data_redacted(error)
                        raise error from None
                    _protect_checked_error(e)
                raise error from e
            finally:
                tool_context._function_tool_arguments = None
                tool_context._function_tool_start = None
                task_state.tool_run._approval_evaluation = None

            if self.config.trace_include_sensitive_data:
                # Approval short-circuits return the FunctionToolResult wrapper rather than the
                # tool's own output, so read the output off it the way every other consumer of
                # this value does (see `_build_function_tool_results`).
                span_fn.span_data.output = (
                    result.output if isinstance(result, FunctionToolResult) else result
                )
            return result

    async def _maybe_execute_tool_approval(
        self,
        *,
        func_tool: FunctionTool,
        tool_call: ResponseFunctionToolCall,
        raw_tool_call: ResponseFunctionToolCall,
        span_fn: Span[Any],
        tool_context: ToolContext[Any],
        approval_evaluation: FunctionToolApproval | None,
    ) -> Any | None:
        tool_namespace = get_tool_call_namespace(raw_tool_call)
        if tool_namespace is None and is_deferred_top_level_function_tool(func_tool):
            tool_namespace = func_tool.name
        tool_lookup_key = get_function_tool_lookup_key_for_call(raw_tool_call)
        if is_deferred_top_level_function_tool(func_tool):
            tool_lookup_key = ("deferred_top_level", func_tool.name)
        current_approval_item = ToolApprovalItem(
            agent=self.public_agent,
            raw_item=raw_tool_call,
            tool_name=func_tool.name,
            tool_namespace=tool_namespace,
            tool_origin=get_function_tool_origin(func_tool),
            tool_lookup_key=tool_lookup_key,
            _allow_bare_name_alias=should_allow_bare_name_approval_alias(
                func_tool,
                self.available_function_tools,
            ),
        )
        if has_mcp_approval_policy(func_tool._mcp_tool_binding):
            self.context_wrapper._bind_mcp_request(current_approval_item)
        approval_status = self.context_wrapper.get_approval_status(
            func_tool.name,
            tool_call.call_id,
            tool_namespace=tool_namespace,
            tool_lookup_key=tool_lookup_key,
            current_invocation=current_approval_item,
        )
        if approval_evaluation is not None:
            approval_evaluation.check_invocation(func_tool, tool_call.arguments)
            if approval_status is not False:
                tool_context._function_tool_arguments = approval_evaluation.prepared
        if approval_status is None:
            if approval_evaluation is None:
                await check_tool_callback(self.config, func_tool.needs_approval)
            evaluation = approval_evaluation or await function_needs_approval(
                func_tool, self.context_wrapper, tool_call
            )
            evaluation.check_invocation(func_tool, tool_call.arguments)
            tool_context._function_tool_arguments = evaluation.prepared
            approval_status = self.context_wrapper.get_approval_status(
                func_tool.name,
                tool_call.call_id,
                tool_namespace=tool_namespace,
                tool_lookup_key=tool_lookup_key,
                current_invocation=current_approval_item,
            )
            if approval_status is None and evaluation.outcome == "invoke":
                return None

        if approval_status is None:
            if self._should_run_pre_approval_tool_input_guardrails():
                tool_context_namespace = get_tool_call_namespace(raw_tool_call)
                if tool_context_namespace is None:
                    tool_context_namespace = get_tool_call_namespace(tool_call)
                tool_context = ToolContext.from_agent_context(
                    self.context_wrapper,
                    tool_call.call_id,
                    tool_call=raw_tool_call,
                    tool_namespace=tool_context_namespace,
                    agent=self.public_agent,
                    run_config=self.config,
                )
                rejected_message = await _execute_tool_input_guardrails(
                    func_tool=func_tool,
                    tool_context=tool_context,
                    agent=self.public_agent,
                    tool_input_guardrail_results=self.tool_input_guardrail_results,
                )
                approval_status = self.context_wrapper.get_approval_status(
                    func_tool.name,
                    tool_call.call_id,
                    tool_namespace=tool_namespace,
                    tool_lookup_key=tool_lookup_key,
                    current_invocation=current_approval_item,
                )
                if approval_status is None and rejected_message is not None:
                    return FunctionToolResult(
                        tool=func_tool,
                        output=rejected_message,
                        run_item=function_rejection_item(
                            self.public_agent,
                            tool_call,
                            rejection_message=rejected_message,
                            output_json_schema=func_tool.output_json_schema,
                            scope_id=self.tool_state_scope_id,
                            tool_origin=get_function_tool_origin(func_tool),
                        ),
                    )

        if approval_status is None:
            record_pending_approval(self.config)
            return FunctionToolResult(
                tool=func_tool,
                output=None,
                run_item=current_approval_item,
            )

        if approval_status is not False:
            return None

        rejection_message = await resolve_approval_rejection_message(
            context_wrapper=self.context_wrapper,
            run_config=self.config,
            tool_call=tool_call,
            tool_type="function",
            tool_name=tool_trace_name(func_tool.name, tool_namespace) or func_tool.name,
            call_id=tool_call.call_id,
            tool_namespace=tool_namespace,
            tool_lookup_key=tool_lookup_key,
            existing_pending=current_approval_item,
        )
        span_fn.set_error(
            SpanError(
                # The rejection message is app-supplied text, so it reaches the exported span
                # under the same sensitive-data gate as the tool output above.
                message=_error_tracing.get_trace_error(
                    trace_include_sensitive_data=self.config.trace_include_sensitive_data,
                    error_message=rejection_message,
                    redacted_message="Tool execution rejected",
                ),
                data={
                    "tool_name": func_tool.name,
                    "error": (
                        f"Tool execution for {tool_call.call_id} was manually rejected by user."
                    ),
                },
            )
        )
        return FunctionToolResult(
            tool=func_tool,
            output=rejection_message,
            run_item=function_rejection_item(
                self.public_agent,
                tool_call,
                rejection_message=rejection_message,
                output_json_schema=func_tool.output_json_schema,
                scope_id=self.tool_state_scope_id,
                tool_origin=get_function_tool_origin(func_tool),
            ),
        )

    async def _execute_single_tool_body(
        self,
        *,
        outer_task: asyncio.Task[Any] | None,
        task_state: _FunctionToolTaskState,
        func_tool: FunctionTool,
        tool_call: ResponseFunctionToolCall,
        tool_context: ToolContext[Any],
        agent_hooks: Any,
    ) -> Any:
        pending_nested_result = peek_agent_tool_run_result(
            task_state.tool_run.tool_call,
            scope_id=self.tool_state_scope_id,
        )
        is_nested_continuation = bool(self._get_nested_tool_interruptions(pending_nested_result))
        if not is_nested_continuation:
            self.context_wrapper._mark_tool_invocation_executed(
                tool_call,
                tool_lookup_key=get_function_tool_lookup_key_for_tool(func_tool),
            )
            rejected_message = await _execute_tool_input_guardrails(
                func_tool=func_tool,
                tool_context=tool_context,
                agent=self.public_agent,
                tool_input_guardrail_results=self.tool_input_guardrail_results,
            )
            if rejected_message is not None:
                self.schema_bypassed_tool_runs.add(id(task_state.tool_run))
                return rejected_message

            await run_tool_start_hooks(
                self.config, self.hooks, agent_hooks, tool_context, self.public_agent, func_tool
            )

        raise_if_input_guardrail_rejected()
        invoke_task = asyncio.create_task(
            bind_run_checks(self._invoke_tool_and_run_post_invoke)(
                outer_task=outer_task,
                task_state=task_state,
                func_tool=func_tool,
                tool_call=tool_call,
                tool_context=tool_context,
                agent_hooks=agent_hooks,
            )
        )
        task_state.invoke_task = invoke_task
        return await self._await_invoke_task(outer_task=outer_task, invoke_task=invoke_task)

    def _should_run_pre_approval_tool_input_guardrails(self) -> bool:
        tool_execution = self.config.tool_execution
        if tool_execution is None:
            return False
        return tool_execution.pre_approval_tool_input_guardrails

    async def _invoke_tool_and_run_post_invoke(
        self,
        *,
        outer_task: asyncio.Task[Any] | None,
        task_state: _FunctionToolTaskState,
        func_tool: FunctionTool,
        tool_call: ResponseFunctionToolCall,
        tool_context: ToolContext[Any],
        agent_hooks: Any,
    ) -> Any:
        bypass_output_schema = False
        raise_if_input_guardrail_rejected()
        try:
            invocation_result = await _invoke_function_tool_with_metadata(
                function_tool=func_tool,
                run_context=self.context_wrapper,
                context=tool_context,
                arguments=tool_call.arguments,
            )
            real_result = invocation_result.output
            bypass_output_schema = invocation_result.is_sdk_generated_error
        except asyncio.CancelledError as e:
            start = tool_context._function_tool_start
            if outer_task in self.teardown_cancelled_tasks or (
                start is not None and start.start_blocked
            ):
                raise

            result = await maybe_invoke_function_tool_failure_error_function(
                function_tool=func_tool,
                context=tool_context,
                error=e,
            )
            if result is None:
                raise

            bypass_output_schema = _consume_function_tool_default_failure(
                tool_context
            ) and not _uses_programmatic_output_schema(func_tool, tool_call)

            include_error_detail = (
                self.config.trace_include_sensitive_data
                and resolve_function_tool_failure_error_function(func_tool, tool_context)
                is not default_tool_error_function
            )
            trace_error = get_trace_tool_error(
                trace_include_sensitive_data=include_error_detail,
                error_message=str(e) if include_error_detail else "",
            )
            _error_tracing.attach_error_to_current_span(
                SpanError(
                    message="Tool execution cancelled",
                    data={"tool_name": func_tool.name, "error": trace_error},
                )
            )
            real_result = result

        nested_run_result = peek_agent_tool_run_result(
            task_state.tool_run.tool_call,
            scope_id=self.tool_state_scope_id,
        )
        nested_interruptions = self._get_nested_tool_interruptions(nested_run_result)
        if nested_interruptions:
            return real_result

        task_state.in_post_invoke_phase = True
        output_guardrail_result = await _execute_tool_output_guardrails(
            func_tool=func_tool,
            tool_context=tool_context,
            agent=self.public_agent,
            real_result=real_result,
            tool_output_guardrail_results=self.tool_output_guardrail_results,
        )
        final_result = output_guardrail_result.output
        bypass_output_schema = bypass_output_schema or (output_guardrail_result.is_rejection)
        if bypass_output_schema:
            self.schema_bypassed_tool_runs.add(id(task_state.tool_run))
        provider_result = (
            function_tool_error_output(
                tool_call,
                final_result,
                output_json_schema=func_tool.output_json_schema,
            )
            if bypass_output_schema
            else final_result
        )
        adapter = None if bypass_output_schema else func_tool._output_type_adapter
        checked = self.config.call_model_input_filter
        if isinstance(checked, _CheckedInputFilter) and (
            adapter is not None or not isinstance(provider_result, str)
        ):
            await checked.before_dispatch()
        try:
            if adapter is not None:
                provider_result = ItemHelpers._validate_tool_output(provider_result, adapter)
                if isinstance(checked, _CheckedInputFilter):
                    # Pydantic may have run application validators again.
                    await checked.before_dispatch()
            raw_output_item = ItemHelpers._serialize_tool_output(
                tool_call,
                provider_result,
                output_json_schema=None if bypass_output_schema else func_tool.output_json_schema,
                output_type_adapter=adapter,
            )
        except (UserError, TypeError, ValueError) as error:
            if (
                not isinstance(checked, _CheckedInputFilter)
                or error is get_input_guardrail_error()
                or _is_error_data_redacted(error)
            ):
                raise
            safe = UserError("The SDK could not serialize the function tool output.")
            _mark_error_data_redacted(safe)
            _raise_data_redacted_error(safe)
        output_item: ToolCallOutputItem | None = None
        if not nested_interruptions:
            output_item = ToolCallOutputItem(
                output=final_result,
                raw_item=raw_output_item,
                agent=self.public_agent,
                tool_origin=get_function_tool_origin(func_tool),
            )
            self.output_items_by_tool_run[id(task_state.tool_run)] = output_item
            if self.tool_output_committer is not None:
                self.tool_output_committer(output_item)
        extractor = func_tool.custom_data_extractor
        extracted_custom_data = None
        if extractor is not None:
            await check_tool_callback(self.config, extractor)
            extracted_custom_data = await maybe_extract_custom_data(
                extractor,
                FunctionToolCustomDataContext(
                    tool_context=tool_context,
                    tool=func_tool,
                    output=final_result,
                    raw_item=copy.deepcopy(raw_output_item),
                ),
            )
        custom_data = merge_custom_data(tool_context._custom_data, extracted_custom_data)
        if custom_data:
            self.custom_data_by_tool_run[id(task_state.tool_run)] = custom_data
            if output_item is not None:
                output_item.custom_data = custom_data
        await run_tool_end_hooks(
            self.config,
            self.hooks,
            agent_hooks,
            tool_context,
            self.public_agent,
            func_tool,
            final_result,
        )
        return final_result

    async def _await_invoke_task(
        self,
        *,
        outer_task: asyncio.Task[Any] | None,
        invoke_task: asyncio.Task[Any],
    ) -> Any:
        try:
            return await asyncio.shield(invoke_task)
        except asyncio.CancelledError as cancel_exc:
            sibling_failure_cancelled = (
                outer_task is not None and outer_task in self.teardown_cancelled_tasks
            )
            if not invoke_task.done():
                invoke_task.cancel()
            if sibling_failure_cancelled:
                invoke_results = await asyncio.gather(invoke_task, return_exceptions=True)
                invoke_failure = invoke_results[0] if invoke_results else None
                # The guardrail owns its error. A tool observing it while cleaning
                # up must not replace its cause with the tool's cancellation.
                if (
                    isinstance(invoke_failure, BaseException)
                    and not isinstance(invoke_failure, asyncio.CancelledError)
                    and invoke_failure is not get_input_guardrail_error()
                ):
                    raise invoke_failure from cancel_exc
            elif invoke_task.done():
                if not invoke_task.cancelled():
                    invoke_failure = invoke_task.exception()
                    if isinstance(invoke_failure, BaseException) and not isinstance(
                        invoke_failure, Exception
                    ):
                        raise invoke_failure from cancel_exc
            else:
                invoke_task.add_done_callback(
                    functools.partial(
                        _consume_function_tool_task_result,
                        message_for_exception=_parent_cancelled_task_exception_message,
                    )
                )
            raise

    def _get_nested_tool_interruptions(
        self,
        nested_run_result: Any | None,
    ) -> list[ToolApprovalItem]:
        """Extract nested approval interruptions from an agent tool run result."""
        if nested_run_result is None or not hasattr(nested_run_result, "interruptions"):
            return []
        return cast(list[ToolApprovalItem], nested_run_result.interruptions)

    def _consume_nested_tool_run_result(
        self,
        tool_run: ToolRunFunction,
    ) -> tuple[Any | None, list[ToolApprovalItem]]:
        """Consume stored nested run state for a tool call and return its interruptions."""
        nested_run_result = consume_agent_tool_run_result(
            tool_run.tool_call,
            scope_id=self.tool_state_scope_id,
        )
        return nested_run_result, self._get_nested_tool_interruptions(nested_run_result)

    def _resolve_nested_tool_run_result(
        self,
        tool_run: ToolRunFunction,
    ) -> tuple[Any | None, list[ToolApprovalItem]]:
        """Load nested run state, preserving unresolved interruptions until they are handled."""
        nested_run_result = peek_agent_tool_run_result(
            tool_run.tool_call,
            scope_id=self.tool_state_scope_id,
        )
        nested_interruptions = self._get_nested_tool_interruptions(nested_run_result)
        if nested_run_result is None or not nested_interruptions:
            nested_run_result, nested_interruptions = self._consume_nested_tool_run_result(tool_run)
        return nested_run_result, nested_interruptions

    def _build_function_tool_results(self) -> list[FunctionToolResult]:
        function_tool_results: list[FunctionToolResult] = []
        for tool_run in self.tool_runs:
            result = self.results_by_tool_run[id(tool_run)]
            if isinstance(result, FunctionToolResult):
                nested_run_result, nested_interruptions = self._consume_nested_tool_run_result(
                    tool_run
                )
                if nested_run_result:
                    result.agent_run_result = nested_run_result
                    if nested_interruptions:
                        result.interruptions = nested_interruptions

                function_tool_results.append(result)
                continue

            nested_run_result, nested_interruptions = self._resolve_nested_tool_run_result(tool_run)
            bypass_output_schema = id(tool_run) in self.schema_bypassed_tool_runs

            run_item: RunItem | None
            if not nested_interruptions:
                run_item = self.output_items_by_tool_run.get(id(tool_run))
                if run_item is None:
                    provider_result = (
                        function_tool_error_output(
                            tool_run.tool_call,
                            result,
                            output_json_schema=tool_run.function_tool.output_json_schema,
                        )
                        if bypass_output_schema
                        else result
                    )
                    run_item = ToolCallOutputItem(
                        output=result,
                        raw_item=ItemHelpers.tool_call_output_item(
                            tool_run.tool_call,
                            provider_result,
                            output_json_schema=(
                                None
                                if bypass_output_schema
                                else tool_run.function_tool.output_json_schema
                            ),
                            output_type_adapter=(
                                None
                                if bypass_output_schema
                                else tool_run.function_tool._output_type_adapter
                            ),
                        ),
                        agent=self.public_agent,
                        tool_origin=get_function_tool_origin(tool_run.function_tool),
                        custom_data=self.custom_data_by_tool_run.get(id(tool_run)),
                    )
            else:
                # Skip tool output until nested interruptions are resolved.
                run_item = None

            function_tool_results.append(
                FunctionToolResult(
                    tool=tool_run.function_tool,
                    output=result,
                    run_item=run_item,
                    interruptions=nested_interruptions,
                    agent_run_result=nested_run_result,
                )
            )

        return function_tool_results


async def execute_function_tool_calls(
    *,
    bindings: AgentBindings[Any],
    tool_runs: list[ToolRunFunction],
    hooks: RunHooks[Any],
    context_wrapper: RunContextWrapper[Any],
    config: RunConfig,
    isolate_parallel_failures: bool | None = None,
    sibling_category_failure: asyncio.Event | None = None,
    admitted: asyncio.Event | None = None,
    on_tool_error_selected: Callable[[], None] | None = None,
    tool_output_committer: Callable[[RunItem], None] | None = None,
    tool_input_guardrail_results: list[ToolInputGuardrailResult] | None = None,
    tool_output_guardrail_results: list[ToolOutputGuardrailResult] | None = None,
) -> tuple[
    list[FunctionToolResult], list[ToolInputGuardrailResult], list[ToolOutputGuardrailResult]
]:
    """Execute function tool calls with approvals, guardrails, and hooks."""
    return await _FunctionToolBatchExecutor(
        bindings=bindings,
        tool_runs=tool_runs,
        hooks=hooks,
        context_wrapper=context_wrapper,
        config=config,
        isolate_parallel_failures=isolate_parallel_failures,
        sibling_category_failure=sibling_category_failure,
        admitted=admitted,
        on_tool_error_selected=on_tool_error_selected,
        tool_output_committer=tool_output_committer,
        tool_input_guardrail_results=tool_input_guardrail_results,
        tool_output_guardrail_results=tool_output_guardrail_results,
    ).execute()


async def run_native_tool_post_invoke(
    post_invoke: Callable[[], Coroutine[Any, Any, None]],
    sibling_category_failure: asyncio.Event | None,
) -> None:
    """Settle native output finalization on sibling failure without delaying parent cancellation."""
    if sibling_category_failure is None:
        await post_invoke()
        return

    cancelled = tool_cancellation_event()
    task = asyncio.create_task(
        bind_run_checks(
            post_invoke, tool_cancelled=cancelled, completed_category=sibling_category_failure
        )()
    )
    task.add_done_callback(_consume_future_exception)

    def cancel_finalization() -> None:
        if cancelled is not None:
            cancelled.set()
        task.cancel()

    try:
        # Invocation error conversion may consume cancellation before finalization starts.
        if sibling_category_failure.is_set():
            raise asyncio.CancelledError
        await asyncio.shield(task)
    except asyncio.CancelledError:
        if sibling_category_failure.is_set():
            try:
                _, pending = await asyncio.wait(
                    (task,), timeout=_FUNCTION_TOOL_POST_INVOKE_WAIT_SECONDS
                )
                if pending:
                    cancel_finalization()
                    # Bound cancellation cleanup too: application hooks may suppress cancellation.
                    await asyncio.wait((task,), timeout=_FUNCTION_TOOL_POST_INVOKE_WAIT_SECONDS)
            except BaseException:
                cancel_finalization()
                raise
        else:
            cancel_finalization()
        # Do not start the next native invocation after the category was cancelled.
        raise


async def execute_custom_tool_calls(
    *,
    public_agent: Agent[Any],
    calls: list[ToolRunCustom],
    context_wrapper: RunContextWrapper[Any],
    hooks: RunHooks[Any],
    config: RunConfig,
    tool_output_committer: Callable[[RunItem], None] | None = None,
    sibling_category_failure: asyncio.Event | None = None,
) -> list[RunItem]:
    """Run Responses custom tool calls serially and wrap outputs."""
    from .tool_actions import CustomToolAction

    results: list[RunItem] = []
    for call in calls:
        if sibling_category_failure is not None and sibling_category_failure.is_set():
            break
        results.append(
            await CustomToolAction.execute(
                agent=public_agent,
                call=call,
                hooks=hooks,
                context_wrapper=context_wrapper,
                config=config,
                tool_output_committer=tool_output_committer,
                sibling_category_failure=sibling_category_failure,
            )
        )
    return results


async def execute_local_shell_calls(
    *,
    public_agent: Agent[Any],
    calls: list[ToolRunLocalShellCall],
    context_wrapper: RunContextWrapper[Any],
    hooks: RunHooks[Any],
    config: RunConfig,
    tool_output_committer: Callable[[RunItem], None] | None = None,
    sibling_category_failure: asyncio.Event | None = None,
) -> list[RunItem]:
    """Run local shell tool calls serially and wrap outputs."""
    from .tool_actions import LocalShellAction

    results: list[RunItem] = []
    for call in calls:
        if sibling_category_failure is not None and sibling_category_failure.is_set():
            break
        results.append(
            await LocalShellAction.execute(
                agent=public_agent,
                call=call,
                hooks=hooks,
                context_wrapper=context_wrapper,
                config=config,
                tool_output_committer=tool_output_committer,
                sibling_category_failure=sibling_category_failure,
            )
        )
    return results


async def execute_shell_calls(
    *,
    public_agent: Agent[Any],
    calls: list[ToolRunShellCall],
    context_wrapper: RunContextWrapper[Any],
    hooks: RunHooks[Any],
    config: RunConfig,
    tool_output_committer: Callable[[RunItem], None] | None = None,
    sibling_category_failure: asyncio.Event | None = None,
) -> list[RunItem]:
    """Run shell tool calls serially and wrap outputs."""
    from .tool_actions import ShellAction

    results: list[RunItem] = []
    for call in calls:
        if sibling_category_failure is not None and sibling_category_failure.is_set():
            break
        results.append(
            await ShellAction.execute(
                agent=public_agent,
                call=call,
                hooks=hooks,
                context_wrapper=context_wrapper,
                config=config,
                tool_output_committer=tool_output_committer,
                sibling_category_failure=sibling_category_failure,
            )
        )
    return results


async def execute_apply_patch_calls(
    *,
    public_agent: Agent[Any],
    calls: list[ToolRunApplyPatchCall],
    context_wrapper: RunContextWrapper[Any],
    hooks: RunHooks[Any],
    config: RunConfig,
    tool_output_committer: Callable[[RunItem], None] | None = None,
    sibling_category_failure: asyncio.Event | None = None,
) -> list[RunItem]:
    """Run apply_patch tool calls serially and normalize outputs."""
    from .tool_actions import ApplyPatchAction

    results: list[RunItem] = []
    for call in calls:
        if sibling_category_failure is not None and sibling_category_failure.is_set():
            break
        results.append(
            await ApplyPatchAction.execute(
                agent=public_agent,
                call=call,
                hooks=hooks,
                context_wrapper=context_wrapper,
                config=config,
                tool_output_committer=tool_output_committer,
                sibling_category_failure=sibling_category_failure,
            )
        )
    return results


async def execute_computer_actions(
    *,
    public_agent: Agent[Any],
    actions: list[ToolRunComputerAction],
    hooks: RunHooks[Any],
    context_wrapper: RunContextWrapper[Any],
    config: RunConfig,
    tool_output_committer: Callable[[RunItem], None] | None = None,
    sibling_category_failure: asyncio.Event | None = None,
) -> list[RunItem]:
    """Run computer actions serially and emit screenshot outputs."""
    from .tool_actions import ComputerAction

    results: list[RunItem] = []
    for action in actions:
        if sibling_category_failure is not None and sibling_category_failure.is_set():
            break
        context_wrapper._mark_tool_invocation_executed(
            action.tool_call,
            tool_name=action.computer_tool.name,
        )
        acknowledged: list[ComputerCallOutputAcknowledgedSafetyCheck] | None = None
        if (
            action.tool_call.pending_safety_checks
            and action.computer_tool.on_safety_check is not None
        ):
            acknowledged = []
            for check in action.tool_call.pending_safety_checks:
                await check_tool_callback(config, action.computer_tool.on_safety_check)
                data = ComputerToolSafetyCheckData(
                    ctx_wrapper=context_wrapper,
                    agent=public_agent,
                    tool_call=action.tool_call,
                    safety_check=check,
                )
                maybe = action.computer_tool.on_safety_check(data)
                ack = await maybe if inspect.isawaitable(maybe) else maybe
                if ack:
                    acknowledged.append(
                        ComputerCallOutputAcknowledgedSafetyCheck(
                            id=check.id,
                            code=check.code,
                            message=check.message,
                        )
                    )
                else:
                    error = UserError("Computer tool safety check was not acknowledged")
                    if isinstance(config.call_model_input_filter, _CheckedInputFilter):
                        _mark_error_data_redacted(error)
                    raise error
        elif action.tool_call.pending_safety_checks:
            logger.warning(
                "Computer call has pending safety checks, but no on_safety_check handler is "
                "configured. The action will proceed without acknowledging the checks. "
                "Configure ComputerTool.on_safety_check to review or reject them."
            )

        results.append(
            await ComputerAction.execute(
                agent=public_agent,
                action=action,
                hooks=hooks,
                context_wrapper=context_wrapper,
                config=config,
                acknowledged_safety_checks=acknowledged,
                tool_output_committer=tool_output_committer,
                sibling_category_failure=sibling_category_failure,
            )
        )

    return results


async def execute_approved_tools(
    *,
    agent: Agent[Any],
    interruptions: list[Any],
    context_wrapper: RunContextWrapper[Any],
    generated_items: list[RunItem],
    run_config: RunConfig,
    hooks: RunHooks[Any],
    all_tools: list[Tool] | None = None,
) -> None:
    """Execute tools that have been approved after an interruption (HITL resume path)."""
    tool_runs: list[ToolRunFunction] = []
    tool_map: dict[NamedToolLookupKey, Tool] = cast(
        dict[NamedToolLookupKey, Tool],
        build_function_tool_lookup_map(
            [tool for tool in all_tools or [] if isinstance(tool, FunctionTool)]
        ),
    )
    for tool in all_tools or []:
        if isinstance(tool, FunctionTool):
            continue
        if hasattr(tool, "name"):
            tool_name = getattr(tool, "name", None)
            if isinstance(tool_name, str) and tool_name:
                tool_map[tool_name] = tool

    def _append_error(
        message: str,
        *,
        tool_call: Any,
        tool_name: str,
        call_id: str,
        tool_origin: ToolOrigin | None = None,
    ) -> None:
        append_approval_error_output(
            message=message,
            tool_call=tool_call,
            tool_name=tool_name,
            call_id=call_id,
            generated_items=generated_items,
            agent=agent,
            tool_origin=tool_origin,
        )

    async def _resolve_tool_run(
        interruption: Any,
    ) -> tuple[ResponseFunctionToolCall, FunctionTool, str, str] | None:
        tool_call = interruption.raw_item
        tool_name = interruption.name or RunContextWrapper._resolve_tool_name(interruption)
        tool_namespace = getattr(interruption, "tool_namespace", None)
        tool_lookup_key = getattr(
            interruption, "tool_lookup_key", None
        ) or get_function_tool_lookup_key(
            tool_name,
            tool_namespace,
        )
        approval_key = tool_lookup_key
        display_tool_name = tool_trace_name(tool_name, tool_namespace) or tool_name or "unknown"
        if not tool_name:
            _append_error(
                message="Tool approval item missing tool name.",
                tool_call=tool_call,
                tool_name="unknown",
                call_id="unknown",
            )
            return None

        call_id = extract_tool_call_id(tool_call)
        if not call_id:
            resolved_tool = tool_map.get(approval_key) if approval_key is not None else None
            if resolved_tool is None and tool_namespace is None:
                resolved_tool = tool_map.get(tool_name)
            _append_error(
                message="Tool approval item missing call ID.",
                tool_call=tool_call,
                tool_name=tool_name,
                call_id="unknown",
                tool_origin=(
                    get_function_tool_origin(resolved_tool)
                    if isinstance(resolved_tool, FunctionTool)
                    else None
                ),
            )
            return None

        resolved_tool = tool_map.get(approval_key) if approval_key is not None else None
        if resolved_tool is None and tool_namespace is None:
            resolved_tool = tool_map.get(tool_name)
        approval_status = context_wrapper.get_approval_status(
            tool_name,
            call_id,
            tool_namespace=tool_namespace,
            existing_pending=interruption,
            tool_lookup_key=tool_lookup_key,
        )
        if approval_status is False:
            message = REJECTION_MESSAGE
            if isinstance(resolved_tool, FunctionTool):
                message = await resolve_approval_rejection_message(
                    context_wrapper=context_wrapper,
                    run_config=run_config,
                    tool_call=tool_call,
                    tool_type="function",
                    tool_name=display_tool_name,
                    call_id=call_id,
                    tool_namespace=tool_namespace,
                    tool_lookup_key=tool_lookup_key,
                    existing_pending=interruption,
                )
            _append_error(
                message=message,
                tool_call=tool_call,
                tool_name=tool_name,
                call_id=call_id,
                tool_origin=(
                    get_function_tool_origin(resolved_tool)
                    if isinstance(resolved_tool, FunctionTool)
                    else None
                ),
            )
            return None

        if approval_status is not True:
            _append_error(
                message="Tool approval status unclear.",
                tool_call=tool_call,
                tool_name=tool_name,
                call_id=call_id,
                tool_origin=(
                    get_function_tool_origin(resolved_tool)
                    if isinstance(resolved_tool, FunctionTool)
                    else None
                ),
            )
            return None

        tool = resolved_tool
        if tool is None:
            _append_error(
                message=f"Tool '{display_tool_name}' not found.",
                tool_call=tool_call,
                tool_name=tool_name,
                call_id=call_id,
            )
            return None

        if not isinstance(tool, FunctionTool):
            _append_error(
                message=f"Tool '{display_tool_name}' is not a function tool.",
                tool_call=tool_call,
                tool_name=tool_name,
                call_id=call_id,
            )
            return None

        if not isinstance(tool_call, ResponseFunctionToolCall):
            _append_error(
                message=(
                    f"Tool '{tool_name}' approval item has invalid raw_item type for execution."
                ),
                tool_call=tool_call,
                tool_name=tool_name,
                call_id=call_id,
            )
            return None

        return tool_call, tool, tool_name, call_id

    for interruption in interruptions:
        resolved = await _resolve_tool_run(interruption)
        if resolved is None:
            continue
        tool_call, tool, tool_name, _ = resolved
        tool_runs.append(ToolRunFunction(function_tool=tool, tool_call=tool_call))

    if tool_runs:
        function_results, _, _ = await execute_function_tool_calls(
            bindings=bind_public_agent(agent),
            tool_runs=tool_runs,
            hooks=hooks,
            context_wrapper=context_wrapper,
            config=run_config,
        )
        for result in function_results:
            if isinstance(result.run_item, RunItemBase):
                generated_items.append(result.run_item)


# --------------------------
# Private helpers
# --------------------------


async def _execute_tool_input_guardrails(
    *,
    func_tool: FunctionTool,
    tool_context: ToolContext[Any],
    agent: Agent[Any],
    tool_input_guardrail_results: list[ToolInputGuardrailResult],
) -> str | None:
    """Execute input guardrails for a tool call and return a rejection message if any."""
    if not func_tool.tool_input_guardrails:
        return None

    for guardrail in func_tool.tool_input_guardrails:
        await check_tool_callback(tool_context.run_config, guardrail.run)
        gr_out = await guardrail.run(
            ToolInputGuardrailData(
                context=tool_context,
                agent=agent,
            )
        )

        tool_input_guardrail_results.append(
            ToolInputGuardrailResult(
                guardrail=guardrail,
                output=gr_out,
            )
        )

        if gr_out.behavior["type"] == "raise_exception":
            raise ToolInputGuardrailTripwireTriggered(guardrail=guardrail, output=gr_out)
        elif gr_out.behavior["type"] == "reject_content":
            return gr_out.behavior["message"]

    return None


async def _execute_tool_output_guardrails(
    *,
    func_tool: FunctionTool,
    tool_context: ToolContext[Any],
    agent: Agent[Any],
    real_result: Any,
    tool_output_guardrail_results: list[ToolOutputGuardrailResult],
) -> _ToolOutputGuardrailExecutionResult:
    """Execute output guardrails for a tool call and return the final result."""
    if not func_tool.tool_output_guardrails:
        return _ToolOutputGuardrailExecutionResult(real_result)

    final_result = real_result
    for output_guardrail in func_tool.tool_output_guardrails:
        await check_tool_callback(tool_context.run_config, output_guardrail.run)
        gr_out = await output_guardrail.run(
            ToolOutputGuardrailData(
                context=tool_context,
                agent=agent,
                output=real_result,
            )
        )

        tool_output_guardrail_results.append(
            ToolOutputGuardrailResult(
                guardrail=output_guardrail,
                output=gr_out,
            )
        )

        if gr_out.behavior["type"] == "raise_exception":
            raise ToolOutputGuardrailTripwireTriggered(guardrail=output_guardrail, output=gr_out)
        elif gr_out.behavior["type"] == "reject_content":
            return _ToolOutputGuardrailExecutionResult(
                gr_out.behavior["message"],
                is_rejection=True,
            )

    return _ToolOutputGuardrailExecutionResult(final_result)


def _normalize_exit_code(value: Any) -> int | None:
    """Convert arbitrary exit code types into an int if possible."""
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
