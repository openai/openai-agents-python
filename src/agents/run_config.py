from __future__ import annotations

import asyncio
import inspect
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import PurePath
from typing import TYPE_CHECKING, Any, Generic, Literal

from pydantic import TypeAdapter
from typing_extensions import NotRequired, TypedDict

from ._config_coercion import (
    _declared_dataclass_type,
    coerce_dataclass_config,
    coerce_pydantic_config,
)
from .exceptions import UserError
from .guardrail import InputGuardrail, OutputGuardrail
from .handoffs import HandoffHistoryMapper, HandoffInputFilter
from .items import TResponseInputItem
from .lifecycle import RunHooks
from .memory import Session, SessionInputCallback, SessionSettings
from .memory.session_settings import (
    _coerce_session_settings,
    _declared_session_settings_type,
)
from .model_settings import ModelSettings, _coerce_model_settings, _declared_model_settings_type
from .models.interface import Model, ModelProvider
from .models.multi_provider import MultiProvider
from .run_context import TContext
from .run_error_handlers import RunErrorHandlers
from .tracing import TracingConfig
from .util._types import MaybeAwaitable

if TYPE_CHECKING:
    from .agent import Agent
    from .run_context import RunContextWrapper
    from .sandbox.manifest import Manifest
    from .sandbox.session.base_sandbox_session import BaseSandboxSession
    from .sandbox.session.sandbox_client import BaseSandboxClient
    from .sandbox.session.sandbox_session_state import SandboxSessionState
    from .sandbox.snapshot import SnapshotBase, SnapshotSpec


DEFAULT_MAX_TURNS = 10
DEFAULT_MAX_MANIFEST_ENTRY_CONCURRENCY = 4
DEFAULT_MAX_LOCAL_DIR_FILE_CONCURRENCY = 4
DEFAULT_MAX_ARCHIVE_INPUT_BYTES = 1024 * 1024 * 1024
DEFAULT_MAX_ARCHIVE_EXTRACTED_BYTES = 4 * 1024 * 1024 * 1024
DEFAULT_MAX_ARCHIVE_MEMBERS = 100_000


def _default_trace_include_sensitive_data() -> bool:
    """Return the default for trace_include_sensitive_data based on environment."""
    val = os.getenv("OPENAI_AGENTS_TRACE_INCLUDE_SENSITIVE_DATA", "true")
    return val.strip().lower() in ("1", "true", "yes", "on")


@dataclass
class ModelInputData:
    """Container for the data that will be sent to the model."""

    input: list[TResponseInputItem]
    instructions: str | None


@dataclass
class CallModelData(Generic[TContext]):
    """Data passed to `RunConfig.call_model_input_filter` prior to model call."""

    model_data: ModelInputData
    agent: Agent[TContext]
    context: TContext | None


CallModelInputFilter = Callable[[CallModelData[Any]], MaybeAwaitable[ModelInputData]]
ReasoningItemIdPolicy = Literal["preserve", "omit"]
ToolNotFoundBehavior = Literal["raise_error", "return_error_to_model"]
ToolNameCollisionPolicy = Literal["warn", "error"]


@dataclass
class ToolErrorFormatterArgs(Generic[TContext]):
    """Data passed to ``RunConfig.tool_error_formatter`` callbacks."""

    kind: Literal["approval_rejected", "tool_not_found", "tool_exception"]
    """The category of tool error being formatted."""

    tool_type: Literal["function", "computer", "shell", "apply_patch", "custom"]
    """The tool runtime that produced the error."""

    tool_name: str
    """The name of the tool that produced the error."""

    call_id: str
    """The unique tool call identifier."""

    default_message: str
    """The SDK default message for this error kind."""

    run_context: RunContextWrapper[TContext]
    """The active run context for the current execution."""

    error: Exception | None = None
    """The original exception for ``tool_exception``; otherwise ``None``.

    This exception can contain sensitive data. Return only application-approved details;
    the SDK does not include the original exception in handled-error traces for this policy.
    """


ToolErrorFormatter = Callable[[ToolErrorFormatterArgs[Any]], MaybeAwaitable[str | None]]


@dataclass
class OutputGuardrailBlockedMessageArgs(Generic[TContext]):
    """Data passed to output guardrail blocked-message formatters."""

    default_message: str
    """The SDK default data-free placeholder."""

    guardrail_name: str
    """The name of the output guardrail that triggered the tripwire."""

    agent: Agent[Any]
    """The agent whose final output was rejected."""

    run_context: RunContextWrapper[TContext]
    """The active run context wrapper."""


# Keep this formatter synchronous. It runs after a terminal tool output is rejected but before
# every replay and persistence owner is rebuilt with the data-free replacement. Awaiting
# application code at that boundary can leave the rejected output reachable through cancellation
# traceback locals or partially sanitized state. Async support therefore requires a redesign of
# the redaction boundary, not merely awaiting the formatter result here.
OutputGuardrailBlockedMessageFormatter = Callable[
    [OutputGuardrailBlockedMessageArgs[Any]], str | None
]


@dataclass
class ToolExecutionConfig:
    """Grouped SDK-side execution settings for local tool calls."""

    max_function_tool_concurrency: int | None = None
    """Maximum number of local function tool calls to execute concurrently.

    Set to `None` to preserve the default behavior, which starts all function tool calls
    emitted in a turn. This does not change provider-side `parallel_tool_calls` behavior.
    """

    pre_approval_tool_input_guardrails: bool = False
    """Run function tool input guardrails before emitting a pending approval interruption.

    The same guardrails still run again immediately before tool execution after approval.
    """

    def __post_init__(self) -> None:
        if self.max_function_tool_concurrency is not None and (
            self.max_function_tool_concurrency < 1
        ):
            raise ValueError("tool_execution.max_function_tool_concurrency must be at least 1")
        if not isinstance(self.pre_approval_tool_input_guardrails, bool):
            raise ValueError("tool_execution.pre_approval_tool_input_guardrails must be a bool")


@dataclass
class SandboxConcurrencyLimits:
    """Concurrency limits for sandbox materialization work."""

    manifest_entries: int | None = DEFAULT_MAX_MANIFEST_ENTRY_CONCURRENCY
    """Maximum number of manifest entries to materialize concurrently per sandbox session.

    Set to `None` to disable this manifest entry limit.
    """

    local_dir_files: int | None = DEFAULT_MAX_LOCAL_DIR_FILE_CONCURRENCY
    """Maximum number of files to copy concurrently for each local_dir manifest entry.

    Set to `None` to disable this per-local-dir file copy limit.
    """

    def validate(self) -> None:
        if self.manifest_entries is not None and self.manifest_entries < 1:
            raise ValueError("concurrency_limits.manifest_entries must be at least 1")
        if self.local_dir_files is not None and self.local_dir_files < 1:
            raise ValueError("concurrency_limits.local_dir_files must be at least 1")


@dataclass
class SandboxArchiveLimits:
    """Resource limits for sandbox archive extraction."""

    max_input_bytes: int | None = DEFAULT_MAX_ARCHIVE_INPUT_BYTES
    """Maximum archive input bytes accepted by `BaseSandboxSession.extract()`.

    Set to `None` to disable this input-size limit.
    """

    max_extracted_bytes: int | None = DEFAULT_MAX_ARCHIVE_EXTRACTED_BYTES
    """Maximum declared bytes that an archive may extract.

    Set to `None` to disable this extracted-size limit.
    """

    max_members: int | None = DEFAULT_MAX_ARCHIVE_MEMBERS
    """Maximum number of extractable archive members.

    Set to `None` to disable this member-count limit.
    """

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        if self.max_input_bytes is not None and self.max_input_bytes < 1:
            raise ValueError("archive_limits.max_input_bytes must be at least 1")
        if self.max_extracted_bytes is not None and self.max_extracted_bytes < 1:
            raise ValueError("archive_limits.max_extracted_bytes must be at least 1")
        if self.max_members is not None and self.max_members < 1:
            raise ValueError("archive_limits.max_members must be at least 1")


@dataclass
class SandboxRunConfig:
    """Grouped sandbox runtime configuration for `Runner`."""

    client: BaseSandboxClient[Any] | None = None
    """Sandbox client used to create or resume sandbox sessions."""

    options: Any | None = None
    """Sandbox-client-specific options used when creating a fresh session."""

    session: BaseSandboxSession | None = None
    """Live sandbox session override for the current process."""

    session_state: SandboxSessionState | None = None
    """Explicit sandbox session state to resume from when not using `RunState` payloads."""

    manifest: Manifest | None = None
    """Optional sandbox manifest override for fresh session creation.

    Dictionary inputs cannot authorize local host sources or extra path grants. Configure
    these on a trusted `Manifest` instance after validating the host paths in application code.
    """

    snapshot: SnapshotSpec | SnapshotBase | None = None
    """Optional sandbox snapshot used for fresh session creation."""

    concurrency_limits: SandboxConcurrencyLimits = field(default_factory=SandboxConcurrencyLimits)
    """Concurrency limits for sandbox materialization work."""

    archive_limits: SandboxArchiveLimits | None = None
    """Resource limits for sandbox archive extraction.

    Set to `None` to preserve the default behavior with no SDK archive resource limits.
    Use `SandboxArchiveLimits()` to enable SDK defaults.
    """

    cwd: str | PurePath | None = None
    """Optional model-facing working directory relative to the sandbox workspace root.

    Relative paths used by the built-in `exec_command`, `view_image`, and `apply_patch` tools
    resolve from this directory. Custom path-bearing capabilities must apply their bound
    `SandboxWorkspaceScope` explicitly. The directory must exist and be accessible to the
    configured sandbox user when the runner validates `cwd`; for a fresh session, the runner
    materializes the manifest before that validation.
    This setting changes relative-path resolution only. It does not confine the run to `cwd`,
    prevent access to other paths allowed by the shared session's workspace policy, change
    `Manifest.root`, or change direct `BaseSandboxSession` path behavior.
    """

    if TYPE_CHECKING:

        def __init__(
            self,
            client: BaseSandboxClient[Any] | None = None,
            options: Any | None = None,
            session: BaseSandboxSession | None = None,
            session_state: SandboxSessionState | None = None,
            manifest: Manifest | dict[str, Any] | None = None,
            snapshot: SnapshotSpec | SnapshotBase | dict[str, Any] | None = None,
            concurrency_limits: SandboxConcurrencyLimits | dict[str, Any] = ...,
            archive_limits: SandboxArchiveLimits | dict[str, Any] | None = None,
            cwd: str | PurePath | None = None,
        ) -> None: ...

    def __post_init__(self) -> None:
        if self.cwd is not None:
            from .sandbox.workspace_paths import normalize_sandbox_cwd

            self.cwd = normalize_sandbox_cwd(self.cwd).as_posix()
        if isinstance(self.manifest, dict):
            from .sandbox.manifest import _coerce_manifest

            self.manifest = _coerce_manifest(self.manifest, parameter_name="sandbox.manifest")
        if isinstance(self.snapshot, dict):
            from .sandbox.snapshot import SnapshotBase, SnapshotSpecUnion

            if "id" in self.snapshot:
                self.snapshot = SnapshotBase.parse(self.snapshot)
            else:
                self.snapshot = TypeAdapter(SnapshotSpecUnion).validate_python(self.snapshot)
        if isinstance(self.options, dict) and self.client is not None:
            from .sandbox.session.sandbox_client import BaseSandboxClientOptions

            options_type = BaseSandboxClientOptions._options_class_for_type(self.client.backend_id)
            if options_type is not None:
                options = self.options
                explicit_type = options.get("type")
                if explicit_type is not None and explicit_type != self.client.backend_id:
                    raise ValueError(
                        f"sandbox.options type `{explicit_type}` does not match selected "
                        f"sandbox client backend `{self.client.backend_id}`"
                    )
                if "type" not in options:
                    options = {
                        **options,
                        "type": options_type.model_fields["type"].default,
                    }
                self.options = coerce_pydantic_config(
                    options,
                    options_type,
                    parameter_name="sandbox.options",
                )
            elif self.client.backend_id == "blaxel":
                from .extensions.sandbox.blaxel.sandbox import (
                    BlaxelSandboxClient,
                    BlaxelSandboxClientOptions,
                )

                if isinstance(self.client, BlaxelSandboxClient):
                    self.options = coerce_dataclass_config(
                        self.options,
                        BlaxelSandboxClientOptions,
                        parameter_name="sandbox.options",
                    )
        self.concurrency_limits = coerce_dataclass_config(
            self.concurrency_limits,
            _declared_dataclass_type(
                type(self),
                "concurrency_limits",
                SandboxConcurrencyLimits,
            ),
            parameter_name="sandbox.concurrency_limits",
        )
        if self.archive_limits is not None:
            self.archive_limits = coerce_dataclass_config(
                self.archive_limits,
                _declared_dataclass_type(
                    type(self),
                    "archive_limits",
                    SandboxArchiveLimits,
                ),
                parameter_name="sandbox.archive_limits",
            )


class RunInputQueue:
    """Collect live user messages for one active run on the current event loop.

    Pass the queue as ``RunConfig(input_queue=updates)``. Call ``updates.add_input(text)``
    from another task or a stream handler to queue a follow-up after the initial request.
    Call ``updates.steer(text)`` to interrupt an open request when safe. The runner checks
    new messages with input guardrails before including them in the next request.

    The queue holds up to 64 messages and 64 KiB of UTF-8 text in total. Both methods
    raise ``UserError`` before queuing or interrupting if a limit would be exceeded.
    Live messages awaiting a model response still count while the run is active.
    Limit each sender's rate and message size before forwarding untrusted input.

    A queued message can start another turn after the agent answers. End hooks and
    output guardrails can run more than once. Wait for ``Runner.run()`` to return or
    finish consuming ``result.stream_events()`` before you publish ``result.final_output``
    or close resources the run still needs.

    A local Session write that has started settles before cancellation so a saved
    message doesn't return to the queue. Configure timeouts on the Session client.
    Approvals, explicit stops and turn limits still apply. Unconsumed messages stay
    in this queue. Pass it again on resume or call ``updates.take_pending_input()``
    after the run stops to recover the messages. The queue is local to this process.
    ``RunState`` does not save it, and nested agent tools do not inherit it.

    The runner raises ``UserError`` if a raw request would replace a queued
    message or a tool decision. Remove the ``input`` override for Responses
    or the ``messages`` override for Chat Completions before you retry.
    """

    def __init__(self) -> None:
        self._messages: list[str] = []
        self._steering: asyncio.Future[None] | None = None
        self._in_flight: list[tuple[str, TResponseInputItem]] = []
        self._saved = 0

    def add_input(self, text: str) -> None:
        """Queue a user message without interrupting inference or tool execution."""
        if not isinstance(text, str):
            raise TypeError("Live input must be a string")
        pending = self._messages + [message for message, _ in self._in_flight]
        byte_limit = 64 * 1024
        if (
            len(pending) >= 64
            or len(text) > byte_limit
            or len(text.encode()) + sum(len(message.encode()) for message in pending) > byte_limit
        ):
            raise UserError(
                "Live input is limited to 64 pending messages and 64 KiB of UTF-8 text."
            )
        self._messages.append(text)

    def steer(self, text: str) -> None:
        """Interrupt a replay-safe model request and queue text for the next turn.

        The runner drops unread output and restarts from accepted history. Already
        delivered stream events remain visible. Dispatched requests count toward the
        turn limit and may incur charges even without a reported token count.

        Once the runner accepts a response, its hooks and tools can finish. Steering
        also queues the text without interrupting when replay could repeat remote work,
        including hosted tools, mutable conversations, unstored response chains, saved
        prompts and raw request overrides. Use ``add_input()`` if your provider does
        other work that the runner cannot safely repeat.
        """
        self.add_input(text)
        if self._steering is not None:
            self._steering.set_result(None)
            # Only the request that was in flight should observe this signal.
            self._steering = asyncio.get_running_loop().create_future()

    @property
    def pending_input(self) -> list[str]:
        """Return a copy of the messages the runner has yet to take."""
        return list(self._messages)

    def take_pending_input(self) -> list[str]:
        """Remove and return all queued messages in the order they arrived.

        If an active run owns the queue, this raises ``UserError`` without removing messages.

        If an input guardrail rejects a follow-up, ``state.clear_pending_input()`` does
        not remove it from the queue. After the run stops, call ``updates.take_pending_input()``.
        Use ``updates.add_input(text)`` to queue the replacement and any messages you
        want to keep before resuming with the same queue.

        If steering interrupted the first request in a stored response chain,
        ``state.pending_input`` may contain the original task. Keep it there when
        you replace the rejected message. The runner can't restore a hosted tool
        approval this way. Review the action again before you authorize it.

        To transfer messages to a paused ``RunState`` instead, call ``state.add_input(text)``
        for each returned string. Keep the list until you save the state.
        """
        if self._steering is not None:
            raise UserError("Cannot take pending input while an active run owns the queue")
        messages = self._messages
        self._messages = []
        return messages


@contextmanager
def _input_queue_scope(
    queue: RunInputQueue | None, *, recover: bool = False
) -> Iterator[asyncio.Future[None] | None]:
    """Claim the queue and give the first request its steering signal."""
    if queue is None:
        yield None
        return
    if queue._steering is not None:
        raise UserError("A RunInputQueue can belong to only one active run")
    queue._steering = asyncio.get_running_loop().create_future()
    try:
        yield queue._steering
    finally:
        if recover:
            # A fresh, failed run has no caller-owned state. Leave saved input in the Session.
            queue._messages[:0] = [text for text, _ in queue._in_flight[queue._saved :]]
        queue._in_flight.clear()
        queue._saved = 0
        queue._steering = None


@dataclass
class RunConfig:
    """Configures settings for the entire agent run."""

    model: str | Model | None = None
    """The model to use for the entire agent run. If set, will override the model set on every
    agent. The model_provider passed in below must be able to resolve this model name.
    """

    model_provider: ModelProvider = field(default_factory=MultiProvider)
    """The model provider to use when looking up string model names. Defaults to OpenAI."""

    model_settings: ModelSettings | None = None
    """Configure global model settings. Any non-null values will override the agent-specific model
    settings. Accepts a ``ModelSettings`` instance or a dictionary containing its fields.
    """

    handoff_input_filter: HandoffInputFilter | None = None
    """A global input filter to apply to all handoffs. If `Handoff.input_filter` is set, then that
    will take precedence. The input filter allows you to edit the inputs that are sent to the new
    agent. See the documentation in `Handoff.input_filter` for more details. Server-managed
    conversations (`conversation_id`, `previous_response_id`, or `auto_previous_response_id`)
    do not support handoff input filters.
    """

    nest_handoff_history: bool = False
    """Opt-in beta: compact prior run history into ordered assistant summary segments while
    preserving lossless message items in their original positions. This is disabled by default
    while we stabilize nested handoffs; set to True to enable the compacted transcript behavior.
    Nesting does not redact sensitive data: tool arguments and outputs can remain in summary text.
    An explicit `Handoff.input_filter` or `RunConfig.handoff_input_filter` replaces automatic
    nesting, even when this setting is True. To filter and nest history, the custom filter must
    call `agents.handoffs.nest_handoff_history` itself. Sanitize `input_history`,
    `pre_handoff_items`, and `new_items` before that call, or sanitize its returned `input_history`.
    The helper ignores an existing `input_items` override when building nested history.
    Server-managed conversations
    (`conversation_id`, `previous_response_id`, or `auto_previous_response_id`) automatically
    disable this behavior with a warning.
    """

    handoff_history_mapper: HandoffHistoryMapper | None = None
    """Optional function that receives the normalized transcript (history + handoff items) and
    returns the input history that should be passed to the next agent. When left as `None`, the
    runner uses ordered summary segments around lossless message items. When supplied, the
    function's return value is used as the exact input history. This function only runs when
    `nest_handoff_history` is True.
    """

    input_guardrails: list[InputGuardrail[Any]] | None = None
    """Guardrails for the initial input and each batch of pending messages from
    ``RunState`` or ``RunInputQueue``. Before sending a batch to the model, the runner
    waits for these guardrails and the current agent's input guardrails to pass.
    """

    output_guardrails: list[OutputGuardrail[Any]] | None = None
    """Guardrails that check each answer after ``RunHooks.on_agent_end`` and
    ``AgentHooks.on_end``. With live input, the runner can check several answers in
    one run. On success, ``result.final_output`` contains only the last answer.
    """

    tracing_disabled: bool = False
    """Whether tracing is disabled for the agent run. If disabled, we will not trace the agent run.
    """

    tracing: TracingConfig | None = None
    """Tracing configuration for this run."""

    trace_include_sensitive_data: bool = field(
        default_factory=_default_trace_include_sensitive_data
    )
    """Whether we include potentially sensitive data (for example: inputs/outputs of tool calls or
    LLM generations) in traces. If False, we'll still create spans for these events, but the
    sensitive data will not be included.
    """

    workflow_name: str = "Agent workflow"
    """The name of the run, used for tracing. Should be a logical name for the run, like
    "Code generation workflow" or "Customer support agent".
    """

    trace_id: str | None = None
    """A custom trace ID to use for tracing. If not provided, we will generate a new trace ID."""

    group_id: str | None = None
    """
    A grouping identifier to use for tracing, to link multiple traces from the same conversation
    or process. For example, you might use a chat thread ID.
    """

    trace_metadata: dict[str, Any] | None = None
    """
    An optional dictionary of additional metadata to include with the trace.
    """

    session_input_callback: SessionInputCallback | None = None
    """Defines how to handle session history when new input is provided.
    - `None` (default): The new input is appended to the session history.
    - `SessionInputCallback`: A custom function that receives the history and new input, and
      returns the desired combined list of items.
    """

    call_model_input_filter: CallModelInputFilter | None = None
    """
    Optional callback that is invoked immediately before calling the model. It receives the current
    agent, context and the model input (instructions and input items), and must return a possibly
    modified `ModelInputData` to use for the model call.

    This allows you to edit the input sent to the model e.g. to stay within a token limit.
    For example, you can use this to add a system prompt to the input.
    """

    tool_error_formatter: ToolErrorFormatter | None = None
    """Optional callback that formats tool error messages returned to the model.

    Returning ``None`` falls back to the SDK default message.

    For ordinary function-tool exceptions, this callback applies only when the tool uses
    the implicit default failure handler. Explicit per-tool handlers, including ``None``
    (propagate errors), take precedence. Tools created by ``Agent.as_tool()`` and local MCP
    factories retain their existing ``failure_error_function`` policies; this callback
    does not format their exceptions. Timeouts, cancellation, and schema-backed
    program-call failures retain their existing policies. A callback failure falls back
    to the default message. Returned messages may enter model input, history, and traces;
    return only application-approved details.
    """

    session_settings: SessionSettings | None = None
    """Configure session settings. Any non-null values will override the session's default
    settings. Used to control session behavior like the number of items to retrieve.
    """

    reasoning_item_id_policy: ReasoningItemIdPolicy | None = None
    """Controls how reasoning items are converted to next-turn model input.

    - ``None`` / ``"preserve"`` keeps reasoning item IDs as-is.
    - ``"omit"`` strips reasoning item IDs from model input built by the runner.
    """

    sandbox: SandboxRunConfig | None = None
    """Optional sandbox runtime configuration for `SandboxAgent` execution."""

    tool_execution: ToolExecutionConfig | None = None
    """Optional SDK-side execution settings for local tool calls."""

    tool_not_found_behavior: ToolNotFoundBehavior = "raise_error"
    """Controls unresolved function tool calls emitted by the model.

    - ``"raise_error"`` preserves the default behavior and raises ``ModelBehaviorError``.
    - ``"return_error_to_model"`` returns a model-visible ``function_call_output`` error and lets
      the run continue.
    """

    tool_name_collision_policy: ToolNameCollisionPolicy = "warn"
    """Controls collisions between function tool and handoff names.

    - ``"warn"`` logs an actionable warning and exposes only the current dispatch winner.
    - ``"error"`` raises ``UserError`` before the model is called.

    Existing strict validation for namespaced and deferred-loading tools is unchanged.
    """

    output_guardrail_blocked_message: str | OutputGuardrailBlockedMessageFormatter | None = None
    """Customize the data-free placeholder retained for terminal tool output rejected by an
    output guardrail.

    Pass a non-empty string or a synchronous formatter that receives safe run metadata. Returning
    ``None`` or an invalid value, or raising from the formatter, uses the SDK default. The rejected
    output and guardrail ``output_info`` are never passed to the formatter.
    """

    run_handoff_input_guardrails: bool = False
    """Run the destination agent's input guardrails before its first model call after each handoff.

    These checks block even when a guardrail normally runs in parallel. With local history,
    they see the destination's input after handoff and model input filters. With a fresh
    ``auto_previous_response_id=True`` chain, they also see earlier items from this run,
    including tool results already sent to the server. A handoff alone does not trigger
    run-level input guardrails. Source tools, handoff callbacks, and destination setup
    may already have run.

    A guarded handoff raises ``UserError`` before the destination's first model call if it
    uses ``conversation_id``, starts with a ``previous_response_id``, or resumes server-managed
    history. A checkpoint cannot establish where a response chain began. Use local history
    for guarded handoffs across pauses. The runner also refuses server item references,
    request overrides of history or input, and server chains where a context rewrite changed
    the initial input or deduplication discarded a different version of an item.
    It does not fetch server history. The check covers SDK
    input items, not additional context a custom model may supply.

    Pass the same configuration from the start and on every resume. RunState records only
    that this option is required. If you resume without enabling it, the runner raises
    ``UserError`` before continuing. Retry the same state with the option enabled.
    For a nested agent tool, the parent may run setup to resolve the active tool before
    checking its configuration and dispatching the approved batch.
    Combining this option with server-managed history and ``call_model_input_filter``
    raises ``UserError`` before execution. Treat lifecycle hooks as observers. A checkpoint
    taken during a guarded transfer, before the first destination response succeeds, cannot
    be resumed.
    """

    input_guardrail_input_format: Literal["preserve", "input_items"] | None = None
    """Choose the input format for initial agent and run-level input guardrails.

    - ``None`` (default) preserves strings in non-streaming runs and wraps them in a list
      containing a user message in streaming runs.
    - ``"preserve"`` passes prepared strings through in both modes.
    - ``"input_items"`` wraps prepared strings in a list containing a user message in both modes.

    Prepared lists, including input combined with session history, remain lists. This option
    does not change model input, result input, or checks after a handoff or on resume.
    """

    input_queue: RunInputQueue | None = None
    """Optional queue for live user messages. Pass one queue per active run."""

    if TYPE_CHECKING:

        def __init__(
            self,
            model: str | Model | None = None,
            model_provider: ModelProvider = ...,
            model_settings: ModelSettings | dict[str, Any] | None = None,
            handoff_input_filter: HandoffInputFilter | None = None,
            nest_handoff_history: bool = False,
            handoff_history_mapper: HandoffHistoryMapper | None = None,
            input_guardrails: list[InputGuardrail[Any]] | None = None,
            output_guardrails: list[OutputGuardrail[Any]] | None = None,
            tracing_disabled: bool = False,
            tracing: TracingConfig | None = None,
            trace_include_sensitive_data: bool = ...,
            workflow_name: str = "Agent workflow",
            trace_id: str | None = None,
            group_id: str | None = None,
            trace_metadata: dict[str, Any] | None = None,
            session_input_callback: SessionInputCallback | None = None,
            call_model_input_filter: CallModelInputFilter | None = None,
            tool_error_formatter: ToolErrorFormatter | None = None,
            session_settings: SessionSettings | dict[str, Any] | None = None,
            reasoning_item_id_policy: ReasoningItemIdPolicy | None = None,
            sandbox: SandboxRunConfig | dict[str, Any] | None = None,
            tool_execution: ToolExecutionConfig | dict[str, Any] | None = None,
            tool_not_found_behavior: ToolNotFoundBehavior = "raise_error",
            tool_name_collision_policy: ToolNameCollisionPolicy = "warn",
            output_guardrail_blocked_message: (
                str | OutputGuardrailBlockedMessageFormatter | None
            ) = None,
            run_handoff_input_guardrails: bool = False,
            input_guardrail_input_format: Literal["preserve", "input_items"] | None = None,
            input_queue: RunInputQueue | None = None,
        ) -> None: ...

    def __post_init__(self) -> None:
        if self.input_guardrail_input_format not in (None, "preserve", "input_items"):
            raise ValueError(
                "input_guardrail_input_format must be 'preserve', 'input_items', or None"
            )
        if self.input_queue is not None and not isinstance(self.input_queue, RunInputQueue):
            raise TypeError("input_queue must be a RunInputQueue or None")
        if not isinstance(self.run_handoff_input_guardrails, bool):
            raise ValueError("run_handoff_input_guardrails must be a bool")
        if self.tool_name_collision_policy not in ("warn", "error"):
            raise ValueError("tool_name_collision_policy must be either 'warn' or 'error'")
        blocked_message = self.output_guardrail_blocked_message
        if type(blocked_message) is str:
            if not blocked_message:
                raise ValueError("output_guardrail_blocked_message must be non-empty")
        elif isinstance(blocked_message, str):
            raise TypeError(
                "output_guardrail_blocked_message must be a built-in string, callable, or None"
            )
        elif blocked_message is not None and not callable(blocked_message):
            raise TypeError("output_guardrail_blocked_message must be a string, callable, or None")
        elif inspect.iscoroutinefunction(blocked_message):
            raise TypeError("output_guardrail_blocked_message formatter must be synchronous")
        if self.model_settings is not None:
            self.model_settings = _coerce_model_settings(
                self.model_settings,
                parameter_name="RunConfig model_settings",
                model_settings_type=_declared_model_settings_type(type(self), "model_settings"),
            )
        if self.session_settings is not None:
            self.session_settings = _coerce_session_settings(
                self.session_settings,
                settings_type=_declared_session_settings_type(type(self), "session_settings"),
            )
        if self.sandbox is not None:
            self.sandbox = coerce_dataclass_config(
                self.sandbox,
                _declared_dataclass_type(type(self), "sandbox", SandboxRunConfig),
                parameter_name="run_config.sandbox",
            )
        if self.tool_execution is not None:
            self.tool_execution = coerce_dataclass_config(
                self.tool_execution,
                _declared_dataclass_type(
                    type(self),
                    "tool_execution",
                    ToolExecutionConfig,
                ),
                parameter_name="run_config.tool_execution",
            )


class RunOptions(TypedDict, Generic[TContext]):
    """Arguments for ``AgentRunner`` methods."""

    context: NotRequired[TContext | None]
    """The context for the run."""

    max_turns: NotRequired[int | None]
    """The maximum number of turns to run for. Set to ``None`` to disable the limit."""

    hooks: NotRequired[RunHooks[TContext] | None]
    """Lifecycle hooks for the run."""

    run_config: NotRequired[RunConfig | dict[str, Any] | None]
    """Run configuration."""

    previous_response_id: NotRequired[str | None]
    """The ID of the previous response, if any."""

    auto_previous_response_id: NotRequired[bool]
    """Enable automatic response chaining for the first turn."""

    conversation_id: NotRequired[str | None]
    """The ID of the stored conversation, if any."""

    session: NotRequired[Session | None]
    """The session for the run."""

    error_handlers: NotRequired[RunErrorHandlers[TContext] | None]
    """Error handlers keyed by error kind."""


def _coerce_run_config(value: RunConfig | dict[str, Any]) -> RunConfig:
    """Normalize run configuration dictionaries at public runner boundaries."""
    return coerce_dataclass_config(value, RunConfig, parameter_name="run_config")


__all__ = [
    "DEFAULT_MAX_TURNS",
    "ToolNameCollisionPolicy",
    "CallModelData",
    "CallModelInputFilter",
    "ModelInputData",
    "OutputGuardrailBlockedMessageArgs",
    "OutputGuardrailBlockedMessageFormatter",
    "ReasoningItemIdPolicy",
    "RunConfig",
    "RunInputQueue",
    "RunOptions",
    "SandboxArchiveLimits",
    "SandboxConcurrencyLimits",
    "SandboxRunConfig",
    "ToolExecutionConfig",
    "ToolErrorFormatter",
    "ToolErrorFormatterArgs",
    "_default_trace_include_sensitive_data",
]
