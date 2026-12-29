from __future__ import annotations

import asyncio
import dataclasses
import inspect
import json
from collections.abc import AsyncIterator, Sequence
from contextlib import AbstractContextManager, nullcontext, suppress as _suppress
from contextvars import ContextVar as _ContextVar
from functools import partial
from itertools import count
from typing import Any, Literal, cast
from weakref import ReferenceType, WeakValueDictionary

from pydantic import BaseModel
from typing_extensions import assert_never

from .. import _debug
from .._function_tool_arguments import FunctionToolApproval
from .._tool_identity import (
    FunctionToolLookupKey,
    MCPToolBinding,
    get_function_tool_lookup_key,
    get_function_tool_lookup_key_for_tool,
    get_function_tool_namespace,
    has_mcp_approval_policy,
    is_same_mcp_server,
    normalize_mcp_arguments,
)
from .._tool_invocation import tool_invocation_identity
from ..agent import Agent
from ..exceptions import (
    ModelBehaviorError,
    ToolInputGuardrailTripwireTriggered,
    ToolOutputGuardrailTripwireTriggered,
    UserError,
    _clear_data_redacted_error_traceback,
    _detach_data_redacted_error_traceback,
    _is_error_data_redacted,
    _mark_error_data_redacted,
    _raise_data_redacted_error,
)
from ..guardrail import OutputGuardrail
from ..handoffs import Handoff
from ..items import ToolApprovalItem
from ..logger import (
    log_model_action_error,
    log_model_and_tool_action_error,
    log_model_and_tool_action_warning,
    log_tool_action_error,
    logger,
)
from ..run_config import ToolErrorFormatterArgs
from ..run_context import RunContextWrapper, TContext
from ..skills._selection import SkillSelections, skill_selection_scope
from ..tool import DEFAULT_APPROVAL_REJECTION_MESSAGE, FunctionTool, Tool, invoke_function_tool
from ..tool_context import ToolContext
from ..tool_guardrails import ToolInputGuardrailData, ToolOutputGuardrailData
from ..util._approvals import evaluate_function_tool_approval
from ..util._asyncio_tasks import gather_with_cancel
from ._tool_filtering import apply_settings_overrides, filter_enabled_tools
from ._tool_validation import validate_realtime_tool_names
from .agent import RealtimeAgent
from .config import RealtimeRunConfig, RealtimeSessionModelSettings, RealtimeUserInput
from .events import (
    RealtimeAgentEndEvent,
    RealtimeAgentStartEvent,
    RealtimeAudio,
    RealtimeAudioEnd,
    RealtimeAudioInterrupted,
    RealtimeError,
    RealtimeEventInfo,
    RealtimeGuardrailTripped,
    RealtimeHandoffEvent,
    RealtimeHistoryAdded,
    RealtimeHistoryUpdated,
    RealtimeInputAudioTimeoutTriggered,
    RealtimeRawModelEvent,
    RealtimeSessionEvent,
    RealtimeToolApprovalRequired,
    RealtimeToolEnd,
    RealtimeToolStart,
)
from .handoffs import collect_enabled_handoffs, filter_enabled_handoffs
from .items import (
    AssistantAudio,
    AssistantMessageItem,
    AssistantText,
    InputAudio,
    InputImage,
    InputText,
    RealtimeItem,
    UserMessageItem,
)
from .model import (
    _DELIVERY_SCOPES,
    RealtimeModel,
    RealtimeModelConfig,
    RealtimeModelListener,
    _blocking_delivery,
    _DeliveryScope,
)
from .model_events import (
    RealtimeModelEndOfStreamEvent,
    RealtimeModelEvent,
    RealtimeModelInputAudioTranscriptionCompletedEvent,
    RealtimeModelOutputTextDeltaEvent,
    RealtimeModelToolCallEvent,
    RealtimeModelUsageEvent,
)
from .model_inputs import (
    RealtimeModelSendAudio,
    RealtimeModelSendInterrupt,
    RealtimeModelSendSessionUpdate,
    RealtimeModelSendToolOutput,
    RealtimeModelSendUserInput,
    _SkillToolOutput,
)
from .openai_realtime import (
    _LISTENER_SCOPES,
    _NATIVE_CONNECT_SCOPE,
    OpenAIRealtimeWebSocketModel,
    _AudioBuffer,
    _check_native_connection_available,
    _native_connection_active,
    _raise_audio_stop,
)

REJECTION_MESSAGE = DEFAULT_APPROVAL_REJECTION_MESSAGE


class _RealtimeSessionClosedSentinel:
    pass


@dataclasses.dataclass(frozen=True, slots=True)
class _QueuedAudio:
    """Keep both charges until the last queued view is read."""

    event: RealtimeRawModelEvent | RealtimeAudio
    size: int
    overhead: int


def _audio_event_overhead(*identifiers: object) -> int:
    # Reserve up to four bytes per character without making encoded copies of large IDs.
    size = sum(
        len(value) * (1 if value.isascii() else 4)
        for value in identifiers
        if isinstance(value, str)
    )
    return max(_AudioBuffer.MIN_PAYLOAD_OVERHEAD, size)


class _CustomModelOwners(dict[object, Literal["pending", "connected", "closing", "exclusive"]]):
    """Track custom attempts in admission order without retaining their sessions."""

    def connected(self, token: object) -> None:
        # A queued connect can succeed even if the previous close raised after
        # releasing the transport. A retry must not close the new connection.
        for previous, state in list(self.items()):
            if state in ("closing", "exclusive"):
                del self[previous]
        self[token] = "connected"

    def claim_rollback(self, token: object) -> bool:
        # Broadcasts can start work on a waiting listener. Only the first attempt
        # can roll back while all later attempts are still pending.
        if next(iter(self)) is not token or any(
            other is not token and state != "pending" for other, state in self.items()
        ):
            return False
        self[token] = "exclusive"
        return True


_LIVE_SESSION_OWNERS: WeakValueDictionary[int, _CustomModelOwners] = WeakValueDictionary()

# A failed close can outlive its session. Keep the reservations for the lifetime
# of the custom model, even when it is unhashable.
_CUSTOM_MODEL_OWNERS: dict[int, tuple[ReferenceType[RealtimeModel], _CustomModelOwners]] = {}


def _custom_model_owners(model: RealtimeModel) -> _CustomModelOwners | None:
    key = id(model)
    current = _CUSTOM_MODEL_OWNERS.get(key)
    if current is not None and current[0]() is model:
        return current[1]

    def discard(ref: ReferenceType[RealtimeModel]) -> None:
        entry = _CUSTOM_MODEL_OWNERS.get(key)
        if entry is not None and entry[0] is ref:
            del _CUSTOM_MODEL_OWNERS[key]

    try:
        model_ref = ReferenceType(model, discard)
    except TypeError:
        # A slotted interface-only implementation may not support weak references.
        return None
    owners = _CustomModelOwners()
    _CUSTOM_MODEL_OWNERS[key] = (model_ref, owners)
    return owners


_REALTIME_SESSION_CLOSED_SENTINEL = _RealtimeSessionClosedSentinel()
_CONNECT_SCOPES: _ContextVar[tuple[object, ...]] = _ContextVar(
    "realtime_connect_scopes", default=()
)
_BACKGROUND_TASK_CANCEL_GRACE_SECONDS = 1.0


def _guardrail_diagnostic_extra(guardrail: Any) -> dict[str, object]:
    try:
        name = guardrail.get_name()
        if (
            getattr(guardrail.get_name, "__func__", None) is not OutputGuardrail.get_name
            or guardrail.name
            or hasattr(guardrail.guardrail_function, "__name__")
        ):
            return {"guardrail_name": name}
    except Exception:
        pass
    try:
        guardrail_type = type(guardrail.guardrail_function)
        type_name = f"{guardrail_type.__module__}.{guardrail_type.__qualname__}"
    except Exception:
        type_name = "unknown"
    return {"guardrail_type": type_name}


def _serialize_tool_output(output: Any) -> str:
    """Serialize structured tool outputs to JSON when possible."""
    if isinstance(output, str):
        return output
    if isinstance(output, BaseModel):
        try:
            output = output.model_dump(mode="json")
        except Exception:
            try:
                output = output.model_dump()
            except Exception:
                return str(output)
    elif dataclasses.is_dataclass(output) and not isinstance(output, type):
        try:
            output = dataclasses.asdict(output)
        except Exception:
            return str(output)
    try:
        return json.dumps(output, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(output)


def _received_call_identity(event: RealtimeModelToolCallEvent) -> tuple[str, str, str] | None:
    return tool_invocation_identity(
        {
            "type": "function_call",
            "name": event.name,
            "call_id": event.call_id,
            "arguments": event.arguments,
        }
    )


@dataclasses.dataclass(frozen=True)
class _AgentUpdate:
    order: int
    snapshot: _RealtimeDispatchSnapshot
    event: RealtimeModelSendSessionUpdate


@dataclasses.dataclass
class _PendingToolOutput:
    tool_call: RealtimeModelToolCallEvent
    output: str
    start_response: bool
    tool_end_event: RealtimeToolEnd | None = None
    handoff: tuple[RealtimeAgent[Any], _AgentUpdate] | None = None
    handoff_order: int | None = None
    sending: bool = False
    skill_owner: _RealtimeDispatchSnapshot | None = None


@dataclasses.dataclass
class _OutOfBandText:
    agent: RealtimeAgent[Any]
    transcripts: dict[str, str] = dataclasses.field(default_factory=dict)
    run_counts: dict[str, int] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass(frozen=True)
class _PendingOutputGuardrail:
    text: str
    response_id: str
    agent_snapshot: RealtimeAgent[Any] | None
    output_response_generation: int | None
    is_audio_output: bool


@dataclasses.dataclass(frozen=True)
class _RealtimeDispatchSnapshot:
    agent: RealtimeAgent[Any]
    tools: tuple[Tool, ...]
    handoffs: tuple[Handoff[Any, RealtimeAgent[Any]], ...]
    settings: RealtimeSessionModelSettings | None = None
    superseded: bool = False
    selections: SkillSelections = dataclasses.field(
        default_factory=SkillSelections, compare=False, repr=False
    )


@dataclasses.dataclass(frozen=True)
class _ToolInvocationRoute:
    lookup_key: FunctionToolLookupKey | None
    role: str | None
    mcp_binding: MCPToolBinding | None
    mcp_server_ref: ReferenceType[object] | None


@dataclasses.dataclass
class _PendingToolCall:
    tool_call: RealtimeModelToolCallEvent
    agent: RealtimeAgent[Any]
    dispatch_snapshot: _RealtimeDispatchSnapshot
    function_tool: FunctionTool
    approval_item: ToolApprovalItem


class _PendingToolOutputSendError(RuntimeError):
    def __init__(self, call_id: str, cause: BaseException) -> None:
        super().__init__(str(cause))
        self.call_id = call_id


class RealtimeSession(RealtimeModelListener):
    """A connection to a realtime model. It streams events from the model to you, and allows you to
    send messages and audio to the model.

    When sessions share a custom model without audio limits, the model controls
    concurrent connections. If `connect()` fails or is cancelled while another
    session still owns or is releasing the connection, the model must undo any
    partial acquisition before propagating the error. The SDK cannot tell whether
    the transport has changed hands and will not close it on behalf of the waiter.

    Example:
        ```python
        runner = RealtimeRunner(agent)
        async with await runner.run() as session:
            # Send messages
            await session.send_message("Hello")
            await session.send_audio(audio_bytes)

            # Stream events
            async for event in session:
                if event.type == "audio":
                    # Handle audio event
                    pass
        ```
    """

    def __init__(
        self,
        model: RealtimeModel,
        agent: RealtimeAgent,
        context: TContext | None,
        model_config: RealtimeModelConfig | None = None,
        run_config: RealtimeRunConfig | None = None,
    ) -> None:
        """Initialize the session.

        Args:
            model: The model to use.
            agent: The current agent.
            context: The context object.
            model_config: Model configuration.
            run_config: Runtime configuration including guardrails.
        """
        limit = run_config.get("max_buffered_audio_bytes") if run_config else None
        if limit is not None and (
            isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0
        ):
            del self, model, agent, context, model_config, run_config, limit
            error = ValueError("max_buffered_audio_bytes must be a positive integer or None.")
            _mark_error_data_redacted(error)
            _raise_data_redacted_error(error)
        self._model = model
        # Proxies and virtual subclasses implement only the public model interface.
        self._native_model = (
            cast(OpenAIRealtimeWebSocketModel, model)
            if OpenAIRealtimeWebSocketModel in type(model).__mro__
            else None
        )
        self._custom_owners = _custom_model_owners(model) if self._native_model is None else None
        if limit is not None and self._native_model is None and self._custom_owners is None:
            del self, model, agent, context, model_config, run_config, limit
            error = ValueError(
                "max_buffered_audio_bytes requires a custom model that supports weak references."
            )
            _mark_error_data_redacted(error)
            _raise_data_redacted_error(error)
        if self._native_model is None and self._custom_owners is None:
            # Slotted adapters still need to distinguish a failed peer from a sole owner.
            self._custom_owners = _LIVE_SESSION_OWNERS.setdefault(id(model), _CustomModelOwners())
        self._reservation = object()
        self._current_agent = agent
        self._agent_update_order = count(1)
        self._committed_agent_update = 0
        # A semaphore reserves the slot for the next waiter before that task resumes.
        self._agent_update_slot = asyncio.Semaphore(1)
        self._pending_dispatch: asyncio.Future[_RealtimeDispatchSnapshot | None] | None = None
        self._response_admission = asyncio.Lock()
        self._waiting_tool_calls: dict[str, RealtimeModelToolCallEvent] = {}
        self._deferred_outputs: list[asyncio.Task[None]] | None = None
        self._context_wrapper = RunContextWrapper(context)
        self._event_info = RealtimeEventInfo(context=self._context_wrapper)
        self._history: list[RealtimeItem] = []
        self._model_config = model_config or {}
        self._run_config = run_config or {}
        initial_model_settings = self._model_config.get("initial_model_settings")
        run_config_settings = self._run_config.get("model_settings")
        self._base_model_settings: RealtimeSessionModelSettings = {
            **(run_config_settings or {}),
            **(initial_model_settings or {}),
        }
        self._audio_buffer = _AudioBuffer(limit) if limit is not None else None
        self._listening = False
        # None preserves the historical pre-entry behavior of custom models.
        self._owns_transport: bool | None = None
        self._event_queue: asyncio.Queue[
            RealtimeSessionEvent | _QueuedAudio | _RealtimeSessionClosedSentinel
        ] = asyncio.Queue()
        self._event_iterator_waiters = 0
        self._closing = False
        self._closed = False
        self._model_stream_ended = False
        self._connect_task: asyncio.Task[None] | None = None
        self._connect_scope: object | None = None
        self._cleanup_task: asyncio.Task[None] | None = None
        self._stored_exception: BaseException | None = None
        self._pending_tool_calls: dict[str, _PendingToolCall] = {}
        self._tool_invocation_routes: dict[str, _ToolInvocationRoute] = {}
        self._active_tool_invocations: dict[str, tuple[str, str, str]] = {}
        self._pending_tool_outputs: dict[str, _PendingToolOutput] = {}
        self._current_dispatch_snapshot: _RealtimeDispatchSnapshot | None = None

        # Guardrails state tracking
        self._interrupted_response_ids: set[str] = set()
        self._item_transcripts: dict[str, str] = {}  # item_id -> accumulated transcript
        self._item_guardrail_run_counts: dict[str, int] = {}  # item_id -> run count
        self._out_of_band_text: dict[str, _OutOfBandText] = {}
        self._pending_output_guardrails: dict[str, _PendingOutputGuardrail] = {}
        self._latest_output_response_generation = 0
        self._active_output_response_generation: int | None = None
        self._active_output_response_id: str | None = None
        self._active_output_response_agent: RealtimeAgent[Any] | None = None
        self._response_dispatch: _RealtimeDispatchSnapshot | None = None
        self._debounce_text_length = self._run_config.get("guardrails_settings", {}).get(
            "debounce_text_length", 100
        )

        self._guardrail_tasks: set[asyncio.Task[Any]] = set()
        self._guardrail_tasks_by_response_id: dict[str, set[asyncio.Task[Any]]] = {}
        self._responses_awaiting_guardrail_cleanup: set[str] = set()
        self._tool_call_tasks: set[asyncio.Task[Any]] = set()
        self._async_tool_calls: bool = bool(self._run_config.get("async_tool_calls", True))

    @property
    def _audio_overflow(self) -> bool:
        return self._audio_buffer is not None and self._audio_buffer.terminal == "overflow"

    @property
    def model(self) -> RealtimeModel:
        """Access the underlying model for adding listeners or other direct interaction."""
        return self._model

    async def __aenter__(self) -> RealtimeSession:
        """Start the session by connecting to the model. After this, you will be able to stream
        events from the model and send messages and audio to the model.
        """
        if self._closing or self._closed:
            raise UserError("Realtime session is closed.")
        model_config = self._model_config.copy()
        previous_dispatch_snapshot = self._current_dispatch_snapshot
        initial_agent = self._current_agent
        initial_model_settings = await self._get_updated_model_settings_from_agent(
            starting_settings=self._model_config.get("initial_model_settings", None),
            agent=initial_agent,
        )
        if self._closing or self._closed:
            raise UserError("Realtime session closed during entry.")
        if self._connect_task is not None:
            raise UserError("Realtime session is already connecting.")
        model_config["initial_model_settings"] = initial_model_settings
        initial_dispatch_snapshot = self._dispatch_snapshot_from_settings(
            initial_agent,
            initial_model_settings,
        )

        # Credential callbacks can start nested sessions or shield a child close().
        # Keep enclosing attempts visible to those tasks without retaining sessions.
        self._connect_scope = object()
        admission_error: AssertionError | None = None
        try:

            async def connect_model() -> None:
                # Eager factories can execute user callbacks before create_task returns.
                self._connect_task = asyncio.current_task()
                token = _CONNECT_SCOPES.set((*_CONNECT_SCOPES.get(), self._connect_scope))
                registration_attempted = False
                owners = self._custom_owners
                try:
                    if self._audio_buffer is not None and self._closing:
                        return
                    # Check and register without suspending before connect starts.
                    if self._native_model is not None:
                        _check_native_connection_available(self._native_model, model_config)
                        # Registration itself can start another session before native connect.
                        self._native_model._session_connect_scope = self._connect_scope
                    elif owners is not None and (
                        self._reservation in owners or self._another_session_owns_model()
                    ):
                        # A failed custom close can still deliver calls from the old conversation.
                        busy = AssertionError("Already connected")
                        _mark_error_data_redacted(busy)
                        _raise_data_redacted_error(busy)
                    if self._audio_buffer is not None and self._audio_buffer.terminal is not None:
                        # A clean retry must not revive commands from a failed attempt.
                        self._audio_buffer = _AudioBuffer(self._audio_buffer.limit)
                    # A custom model can accept an update during settings resolution or
                    # while this task is queued. Reuse that submission without rerunning callbacks.
                    current = self._current_dispatch_snapshot
                    if current is previous_dispatch_snapshot:
                        self._current_dispatch_snapshot = initial_dispatch_snapshot
                    elif current is not None and current.settings is not None:
                        model_config["initial_model_settings"] = current.settings.copy()
                    if owners is not None:
                        owners[self._reservation] = (
                            "exclusive" if self._audio_buffer is not None else "pending"
                        )
                    # Custom registration can install a listener and then fail during delivery.
                    registration_attempted = True
                    self._listening = True
                    self._owns_transport = None
                    self._model.add_listener(self)
                    # Let scheduled cleanup remove the listener if registration delivered audio.
                    if self._audio_buffer is not None and self._closing:
                        return
                    self._owns_transport = True
                    if self._audio_buffer is not None:
                        self._audio_buffer.request_close = self._start_cleanup
                        if self._native_model is not None:
                            self._native_model._session_audio_budget = self._audio_buffer
                    # A subclass can delegate connect to a child task.
                    attempt = _NATIVE_CONNECT_SCOPE.set(self._connect_scope)
                    try:
                        await self._model.connect(model_config)
                        if owners is not None and self._audio_buffer is None:
                            owners.connected(self._reservation)
                    finally:
                        _NATIVE_CONNECT_SCOPE.reset(attempt)
                except BaseException as error:
                    # A session refused during a limited connection never acquired the model.
                    # Its caller may run close() after another session has connected.
                    if (
                        not self._listening
                        and isinstance(error, AssertionError)
                        and (self._audio_buffer is not None or _is_error_data_redacted(error))
                    ):
                        self._owns_transport = False
                    if registration_attempted:
                        # Once shutdown starts, cleanup owns the listener. A cancelled
                        # connection must still settle ownership before cleanup resumes.
                        if not self._closing:
                            if self._audio_buffer is not None:
                                self._audio_buffer.terminal = "closed"
                            try:
                                self._model.remove_listener(self)
                            except (Exception, asyncio.CancelledError):
                                # Retry removal during cleanup without masking the setup failure.
                                pass
                            else:
                                self._listening = False

                        cleanup_needed = bool(
                            self._closing
                            or self._listening
                            or self._tool_call_tasks
                            or self._guardrail_tasks
                        )
                        if self._owns_transport is not True:
                            self._owns_transport = False
                        elif (
                            self._audio_buffer is None
                            and not cleanup_needed
                            and (owners is None or len(owners) == 1)
                        ):
                            # A lone failed attempt can retry. With peers, even an idle
                            # attempt may need to release a transport for a waiter.
                            self._owns_transport = None
                        elif owners is not None:
                            self._owns_transport = owners.claim_rollback(self._reservation)
                        elif self._native_model is not None and not self._closing:
                            self._owns_transport = _native_connection_active(self._native_model)

                        if self._audio_buffer is not None and not self._owns_transport:
                            self._audio_buffer.request_close = None
                        if (
                            cleanup_needed
                            or self._owns_transport
                            or (self._owns_transport is False and not self._event_queue.empty())
                        ):
                            self._start_cleanup()
                    raise
                finally:
                    # Cleanup can unregister the listener while cancelling connect.
                    # It must still own the transport until close succeeds.
                    if (
                        registration_attempted
                        and owners is not None
                        and self._owns_transport is not True
                    ):
                        owners.pop(self._reservation, None)
                    if (
                        self._native_model is not None
                        and self._native_model._session_connect_scope is self._connect_scope
                    ):
                        self._native_model._session_connect_scope = None
                    _CONNECT_SCOPES.reset(token)

            self._connect_task = asyncio.create_task(connect_model())
            # Waiter cancellation is distinct from the model's own outcome below.
            await asyncio.wait((self._connect_task,))
        except asyncio.CancelledError:
            # Preserve retries when cancellation stops connect before acquisition.
            connect_task = self._connect_task
            assert connect_task is not None
            if not connect_task.done():
                connect_task.cancel()
            while not connect_task.done():
                try:
                    await asyncio.wait((connect_task,))
                except asyncio.CancelledError:
                    # Await connect outcome despite more cancellation; re-raise the original below.
                    pass
            if not connect_task.cancelled() and connect_task.exception() is None:
                # Failed context entry has no __aexit__; finish the shared close first.
                close_task = asyncio.create_task(self.close())
                while not close_task.done():
                    try:
                        await asyncio.wait((close_task,))
                    except asyncio.CancelledError:
                        # Finish cleanup despite further cancellation; re-raise the original below.
                        pass
                self._consume_task_result(close_task)
            raise
        else:
            # Cleanup can cancel connect when audio arrives before entry finishes.
            if not self._audio_overflow:
                try:
                    self._connect_task.result()
                except AssertionError as error:
                    if not _is_error_data_redacted(error):
                        raise
                    admission_error = error
        finally:
            if self._connect_task is not None and self._connect_task.done():
                self._consume_task_result(self._connect_task)
            self._connect_scope = None
            self._connect_task = None

        if self._audio_overflow or admission_error is not None:
            if self._audio_overflow:
                await self.close()
            # Capturing traceback locals must not record credentials or instructions.
            stored_exception = (
                admission_error if admission_error is not None else self._stored_exception
            )
            del self, model_config, initial_model_settings
            del initial_dispatch_snapshot, previous_dispatch_snapshot, initial_agent
            if stored_exception is None:
                _raise_audio_stop("overflow")
            if _is_error_data_redacted(stored_exception):
                _detach_data_redacted_error_traceback(stored_exception)
                _raise_data_redacted_error(stored_exception)
            raise stored_exception

        if self._closing or self._closed:
            raise UserError("Realtime session closed during entry.")

        # Emit initial history update
        await self._put_event(
            RealtimeHistoryUpdated(
                history=self._history,
                info=self._event_info,
            )
        )

        return self

    async def enter(self) -> RealtimeSession:
        """Enter the async context manager. We strongly recommend using the async context manager
        pattern instead of this method. If you use this, you need to manually call `close()` when
        you are done.
        """
        try:
            return await self.__aenter__()
        except Exception as error:
            if _is_error_data_redacted(error):
                del self
            raise

    async def __aexit__(self, _exc_type: Any, _exc_val: Any, _exc_tb: Any) -> None:
        """End the session."""
        await self.close()

    async def __aiter__(self) -> AsyncIterator[RealtimeSessionEvent]:
        """Iterate over events from the session."""
        while True:
            if self._audio_overflow:
                # Transport shutdown may still be in progress. Report the error now.
                if self._stored_exception is None:
                    self = cast(Any, None)
                    _raise_audio_stop("overflow")
            elif (
                self._closing or self._closed or self._model_stream_ended
            ) and self._event_queue.empty():
                return

            # Check if there's a stored exception to raise
            if self._stored_exception is not None:
                if not self._audio_overflow:
                    await self.close()
                stored_exception = self._stored_exception
                if isinstance(stored_exception, Exception) and _is_error_data_redacted(
                    stored_exception
                ):
                    _detach_data_redacted_error_traceback(stored_exception)
                    overflow = self._audio_overflow
                    self = cast(Any, None)
                    if overflow:
                        _raise_data_redacted_error(stored_exception)
                raise stored_exception

            self._event_iterator_waiters += 1
            try:
                event = await self._event_queue.get()
            finally:
                self._event_iterator_waiters -= 1
            if event is _REALTIME_SESSION_CLOSED_SENTINEL:
                if self._audio_overflow:
                    continue
                if self._event_iterator_waiters:
                    # A resumed consumer may get here before an already-woken queue reader.
                    self._event_queue.put_nowait(event)
                return
            if isinstance(event, _QueuedAudio):
                assert self._audio_buffer is not None
                self._audio_buffer.queued -= event.size
                self._audio_buffer.queued_overhead -= event.overhead
                event = event.event
            yield cast(RealtimeSessionEvent, event)
            # Release the previous event before an error can capture it in this frame.
            del event

    async def close(self) -> None:
        """Close the session.

        If a custom transport fails to close, retry before starting a replacement.
        When either session limits audio, the new session cannot enter until
        the custom model confirms release by returning from close successfully.
        """
        if self._closed:
            self._wake_event_iterators()
            return

        cleanup_task = self._cleanup_task
        current_task = asyncio.current_task()
        if (
            self._audio_buffer is not None
            and self._native_model is not None
            and self._audio_buffer.in_transport_callback(self._native_model)
        ):
            # The transport waits for this listener. Only request the shared close.
            self._start_cleanup()
            return
        if cleanup_task is not None and (
            self._connect_scope in _CONNECT_SCOPES.get()
            or current_task in self._guardrail_tasks
            or current_task in self._tool_call_tasks
        ):
            # Cleanup is already waiting for this tracked task, so waiting here would form a cycle.
            raise asyncio.CancelledError

        await asyncio.shield(cleanup_task or self._start_cleanup())

    def _start_cleanup(self) -> asyncio.Task[None]:
        if self._cleanup_task is not None:
            return self._cleanup_task
        self._closing = True
        if self._audio_buffer is not None and not self._audio_overflow:
            # A listener can close before we see the frame that would overflow.
            self._audio_buffer.terminal = "closed"
        if self._pending_dispatch is not None and not self._pending_dispatch.done():
            self._pending_dispatch.set_result(None)
        # Event delivery has stopped, even if transport cleanup must later be retried.
        self._wake_event_iterators()
        task = asyncio.create_task(self._cleanup(), name="agents-realtime-session-cleanup")
        self._cleanup_task = task
        task.add_done_callback(self._on_cleanup_task_done)
        return task

    def _another_session_owns_model(self) -> bool:
        if self._native_model is not None:
            scope = self._native_model._session_connect_scope
            if scope is not None and scope is not self._connect_scope:
                return True
            active = self._native_model._session_audio_budget
            return (
                active is not None
                and active is not self._audio_buffer
                and active.request_close is not None
            )
        if self._custom_owners is None:
            return False
        # Unlimited sessions normally delegate serialization to the model. An exclusive
        # rollback must finish before another session registers.
        return any(
            token is not self._reservation
            and (state == "exclusive" or self._audio_buffer is not None)
            for token, state in self._custom_owners.items()
        )

    @property
    def _send_stopped(self) -> bool:
        if self._closing or self._owns_transport is False or self._another_session_owns_model():
            return True
        budget = self._audio_buffer
        if budget is None:
            return False
        return budget.terminal is not None or (
            self._native_model is not None
            and self._native_model._session_audio_budget is not budget
        )

    def _check_can_send(self) -> None:
        if self._send_stopped:
            reason = self._audio_buffer.terminal if self._audio_buffer is not None else None
            del self
            _raise_audio_stop(reason)

    async def send_message(self, message: RealtimeUserInput) -> None:
        """Send a message to the model."""
        try:
            self._check_can_send()
            await self._model.send_event(RealtimeModelSendUserInput(user_input=message))
        finally:
            if self._send_stopped:
                del self, message

    async def send_audio(self, audio: bytes, *, commit: bool = False) -> None:
        """Send a raw audio chunk to the model."""
        try:
            self._check_can_send()
            await self._model.send_event(RealtimeModelSendAudio(audio=audio, commit=commit))
        finally:
            if self._send_stopped:
                del self, audio, commit

    async def interrupt(self) -> None:
        """Interrupt model generation and audio playback without cancelling running tools."""
        try:
            self._check_can_send()
            await self._model.send_event(RealtimeModelSendInterrupt(force_response_cancel=True))
        finally:
            if self._send_stopped:
                del self

    async def update_agent(self, agent: RealtimeAgent) -> None:
        """Switch the active agent after the model accepts the settings submission.

        Independent readers wait for the submission in progress at receipt.
        Callbacks blocking the sender use the previously committed agent.
        An inline tool or listener that blocks the submission cannot update this session
        reentrantly. Such calls raise UserError. Independent updates wait for their turn.
        If a settings submission fails or is cancelled with an unknown outcome,
        the session closes. Start a new session before continuing.
        """
        attempt = self._audio_buffer
        update = None
        try:
            self._check_can_send()
            self._check_reentrant_agent_update()
            update = await self._prepare_agent_update(agent, next(self._agent_update_order))
            if attempt is not self._audio_buffer:
                _raise_audio_stop("closed")
            self._check_can_send()
            self._check_reentrant_agent_update()
            await self._submit_agent_update(update)
        finally:
            if self._send_stopped or attempt is not self._audio_buffer:
                del self, agent, attempt, update

    def _blocks_agent_update(self) -> bool:
        # A child reader inherits context even when the sender never waits for it.
        return self._agent_update_slot.locked() and any(
            scope.model is self._model
            and (scope.sender is None or scope.sender is asyncio.current_task())
            for scope in _DELIVERY_SCOPES.get()
        )

    def _inline_tool_delivery(self) -> AbstractContextManager[None]:
        # The SDK awaits child tasks during filtering, timed execution and handoff preparation.
        if self._blocks_agent_update():
            return _blocking_delivery(_DeliveryScope(self._model))
        return nullcontext()

    def _check_reentrant_agent_update(self) -> None:
        if self._blocks_agent_update():
            raise UserError(
                "Cannot await update_agent() from an inline tool or listener during an agent "
                "update on this session. Request the update after the callback returns."
            )

    async def _prepare_agent_update(self, agent: RealtimeAgent[Any], order: int) -> _AgentUpdate:
        settings = await self._get_updated_model_settings_from_agent(
            starting_settings=None, agent=agent
        )
        return _AgentUpdate(
            order,
            self._dispatch_snapshot_from_settings(agent, settings),
            RealtimeModelSendSessionUpdate(session_settings=settings),
        )

    async def _submit_agent_update(
        self, update: _AgentUpdate, output: _PendingToolOutput | None = None
    ) -> None:
        # Resolve settings concurrently, but publish the exact submitted snapshot in send order.
        deferred: list[asyncio.Task[None]] = []
        async with self._agent_update_slot:
            # Finish admitting responses from the settled submission before the next
            # sender can deliver inline events. Release this lock before sending.
            async with self._response_admission:
                if self._closing or self._closed:
                    return
                if self._send_stopped:
                    del self, update, output
                    _raise_audio_stop("closed")
                if update.order <= self._committed_agent_update:
                    return
                self._deferred_outputs = deferred
                scope = _DeliveryScope(self._model, update.event, sender=asyncio.current_task())
                pending = self._pending_dispatch = asyncio.get_running_loop().create_future()
            try:
                with _blocking_delivery(scope):
                    await self._model.send_event(update.event)
            except BaseException:
                # Stop dispatch before releasing the slot. Cleanup may need to cancel
                # this very handoff or listener, so it must not be awaited here.
                if not scope.update_unsent and not self._closing and not self._closed:
                    if output is not None:
                        # A model-initiated handoff has no update_agent caller to notify.
                        self._put_event_nowait(
                            RealtimeError(
                                info=self._event_info,
                                error={
                                    "message": "Handoff settings write failed. Closing session."
                                },
                            )
                        )
                    self._start_cleanup()
                raise
            else:
                if not pending.done():
                    pending.set_result(update.snapshot)
            finally:
                if not pending.done():
                    pending.set_result(None)
                self._pending_dispatch = None
                self._deferred_outputs = None
            if self._closing or self._closed:
                return
            self._current_agent = update.snapshot.agent
            self._current_dispatch_snapshot = update.snapshot
            self._committed_agent_update = update.order
            if output is not None and output.handoff is not None:
                source, _ = output.handoff
                output.handoff = None
                self._put_event_nowait(
                    RealtimeHandoffEvent(
                        from_agent=source, to_agent=update.snapshot.agent, info=self._event_info
                    )
                )
        if deferred:
            await asyncio.gather(
                *(asyncio.shield(task) for task in deferred), return_exceptions=True
            )

    def _text_response_mode(
        self, response_id: str | None
    ) -> Literal["standalone", "parallel"] | None:
        if response_id is not None and isinstance(self._model, OpenAIRealtimeWebSocketModel):
            return self._model._out_of_band_text_mode(response_id)
        return None

    async def _admit_model_event(
        self, event: RealtimeModelEvent
    ) -> _RealtimeDispatchSnapshot | None:
        """Bind a new call or response to the submission pending at receipt."""
        pending = self._pending_dispatch
        blocking = pending is not None and self._blocks_agent_update()
        if event.type in ("turn_started", "output_text_delta", "transcript_delta", "turn_ended"):
            # A later delta or end can arrive after settlement but before the start resumes.
            # Callbacks awaited by the sender must not wait behind its independent reader.
            agent = self._current_agent
            origin = self._current_dispatch_snapshot
            async with nullcontext() if blocking else self._response_admission:
                if event.type == "turn_ended" or self._closing or self._closed:
                    return None
                text_mode = self._text_response_mode(event.response_id)
                if text_mode is not None:
                    # Bind on the first delta if a raw listener prevented turn_started delivery.
                    if event.response_id in self._out_of_band_text:
                        return None
                elif self._active_output_response_generation is not None:
                    if event.type != "turn_started":
                        if self._active_output_response_id is None:
                            self._active_output_response_id = event.response_id
                        return None
                    if (
                        event.response_id is not None
                        and event.response_id == self._active_output_response_id
                    ):
                        return None

                # Supersede older guardrail feedback immediately, even during a settings write.
                if text_mode != "parallel":
                    self._latest_output_response_generation += 1
                generation = self._latest_output_response_generation
                if pending is not None and not blocking:
                    committed = await asyncio.shield(pending)
                    if self._closing or self._closed:
                        return None
                    if committed is not None:
                        agent = committed.agent
                        origin = committed
                if text_mode is not None and event.response_id is not None:
                    self._out_of_band_text[event.response_id] = _OutOfBandText(agent)
                    if text_mode == "parallel":
                        return None
                self._response_dispatch = origin
                self._active_output_response_generation = generation
                self._active_output_response_id = event.response_id
                self._active_output_response_agent = agent
                return None
        if event.type != "function_call" or pending is None or blocking:
            return None

        self._waiting_tool_calls[event.call_id] = event
        try:
            return await asyncio.shield(pending)
        finally:
            self._waiting_tool_calls.pop(event.call_id, None)

    async def on_event(self, event: RealtimeModelEvent) -> None:
        if self._closing or self._closed:
            return

        origin = self._response_dispatch
        response_id = self._active_output_response_id
        if not await self._put_event(RealtimeRawModelEvent(data=event, info=self._event_info)):
            return
        if self._closing or self._closed:
            return

        agent_snapshot = self._current_agent
        dispatch_snapshot = self._current_dispatch_snapshot
        update_order = None
        if event.type == "function_call":
            waiting = self._waiting_tool_calls.get(event.call_id)
            if waiting is not None:
                # A replay cannot overtake the first receipt while its route is unresolved.
                if _received_call_identity(waiting) != _received_call_identity(event):
                    raise ModelBehaviorError(
                        "Model reused a Realtime tool call ID for a different invocation. "
                        "Use a unique call ID for each tool invocation."
                    )
                return
            update_order = next(self._agent_update_order)

        committed = await self._admit_model_event(event)
        if self._closing or self._closed:
            return
        if committed is not None:
            agent_snapshot = committed.agent
            dispatch_snapshot = committed
            del committed

        if event.type == "error":
            await self._put_event(RealtimeError(info=self._event_info, error=event.error))
        elif event.type == "function_call":
            if dispatch_snapshot is not None and dispatch_snapshot.agent is not agent_snapshot:
                dispatch_snapshot = None
            # Plain streams without turn events retain their original receipt semantics.
            # Once turns are tracked, even a plain replacement must match the active response.
            stale = origin is not None and origin is not dispatch_snapshot
            if event.response_id is not None:
                require_turn = bool(
                    self._latest_output_response_generation
                    or agent_snapshot._skill_plan.skills
                    or agent_snapshot.mcp_servers
                    or agent_snapshot._skill_plan.plugins.count
                )
                if require_turn and event.response_id != response_id:
                    stale = True
                if isinstance(
                    self._model, OpenAIRealtimeWebSocketModel
                ) and not self._model._accepts_tool_response(
                    event.response_id, require_turn=require_turn
                ):
                    stale = True
            # Keep ordinary reservation, retry and completion semantics for a refused call.
            if dispatch_snapshot is not None and stale:
                dispatch_snapshot = dataclasses.replace(dispatch_snapshot, superseded=True)
            if self._async_tool_calls:
                self._enqueue_tool_call_task(
                    event, agent_snapshot, dispatch_snapshot, update_order=update_order
                )
            else:
                handle_kwargs: dict[str, Any] = {
                    "agent_snapshot": agent_snapshot,
                    "update_order": update_order,
                }
                if dispatch_snapshot is not None:
                    handle_kwargs["dispatch_snapshot"] = dispatch_snapshot
                redacted_error: ModelBehaviorError | None = None
                try:
                    with self._inline_tool_delivery():
                        await self._handle_tool_call(event, **handle_kwargs)
                except ModelBehaviorError as error:
                    if not _is_error_data_redacted(error):
                        raise
                    _detach_data_redacted_error_traceback(error)
                    redacted_error = error

                if redacted_error is not None:
                    self = cast(Any, None)
                    event = cast(Any, None)
                    agent_snapshot = cast(Any, None)
                    dispatch_snapshot = cast(Any, None)
                    handle_kwargs = {}
                    _raise_data_redacted_error(redacted_error)
        elif event.type == "audio":
            if event.response_id not in self._interrupted_response_ids:
                await self._put_event(
                    RealtimeAudio(
                        info=self._event_info,
                        audio=event,
                        item_id=event.item_id,
                        content_index=event.content_index,
                    )
                )
        elif event.type == "audio_interrupted":
            await self._put_event(
                RealtimeAudioInterrupted(
                    info=self._event_info, item_id=event.item_id, content_index=event.content_index
                )
            )
        elif event.type == "audio_done":
            await self._put_event(
                RealtimeAudioEnd(
                    info=self._event_info, item_id=event.item_id, content_index=event.content_index
                )
            )
        elif event.type == "input_audio_transcription_completed":
            prev_len = len(self._history)
            self._history = RealtimeSession._get_new_history(self._history, event)
            # If a new user item was appended (no existing item),
            # emit history_added for incremental UIs.
            if len(self._history) > prev_len and len(self._history) > 0:
                new_item = self._history[-1]
                await self._put_event(RealtimeHistoryAdded(info=self._event_info, item=new_item))
            else:
                await self._put_event(
                    RealtimeHistoryUpdated(info=self._event_info, history=self._history)
                )
        elif event.type == "input_audio_timeout_triggered":
            await self._put_event(
                RealtimeInputAudioTimeoutTriggered(
                    info=self._event_info,
                )
            )
        elif event.type == "transcript_delta":
            item_id = event.item_id
            self._record_output_guardrail_delta(
                item_id,
                event.delta,
                event.response_id,
                agent_snapshot=self._active_output_response_agent,
                output_response_generation=self._active_output_response_generation,
                is_audio_output=True,
            )
            self._history = self._get_new_history(
                self._history,
                AssistantMessageItem(
                    item_id=item_id,
                    content=[AssistantAudio(transcript=self._item_transcripts[item_id])],
                ),
            )
        elif event.type == "output_text_delta":
            assert isinstance(event, RealtimeModelOutputTextDeltaEvent)
            self._record_output_guardrail_delta(
                event.item_id,
                event.delta,
                event.response_id,
                agent_snapshot=self._active_output_response_agent,
                output_response_generation=self._active_output_response_generation,
                is_audio_output=False,
            )
        elif event.type == "item_updated":
            is_new = not any(item.item_id == event.item.item_id for item in self._history)

            # Preserve previously known transcripts when updating existing items.
            # This prevents transcripts from disappearing when an item is later
            # retrieved without transcript fields populated.
            incoming_item = event.item
            existing_item = next(
                (i for i in self._history if i.item_id == incoming_item.item_id), None
            )

            if (
                existing_item is not None
                and existing_item.type == "message"
                and incoming_item.type == "message"
            ):
                try:
                    # Merge transcripts for matching content indices
                    existing_content = existing_item.content
                    new_content = []
                    for idx, entry in enumerate(incoming_item.content):
                        # Only attempt to preserve for audio-like content
                        if entry.type in ("audio", "input_audio"):
                            # Use tuple form when checking against multiple classes.
                            assert isinstance(entry, InputAudio | AssistantAudio)
                            # Determine if transcript is missing/empty on the incoming entry
                            entry_transcript = entry.transcript
                            if not entry_transcript:
                                preserved: str | None = None
                                # First prefer any transcript from the existing history item
                                if idx < len(existing_content):
                                    this_content = existing_content[idx]
                                    if isinstance(this_content, AssistantAudio) or isinstance(
                                        this_content, InputAudio
                                    ):
                                        preserved = this_content.transcript

                                # If still missing and this is an assistant item, fall back to
                                # accumulated transcript deltas tracked during the turn.
                                if not preserved and incoming_item.role == "assistant":
                                    preserved = self._item_transcripts.get(incoming_item.item_id)

                                if preserved:
                                    entry = entry.model_copy(update={"transcript": preserved})

                        new_content.append(entry)

                    if new_content:
                        incoming_item = incoming_item.model_copy(update={"content": new_content})
                except Exception as exc:
                    log_model_action_error(logger, "Error merging transcripts", exc)
                    pass

            self._history = self._get_new_history(self._history, incoming_item)
            if is_new:
                new_item = next(
                    item for item in self._history if item.item_id == event.item.item_id
                )
                await self._put_event(RealtimeHistoryAdded(info=self._event_info, item=new_item))
            else:
                await self._put_event(
                    RealtimeHistoryUpdated(info=self._event_info, history=self._history)
                )
        elif event.type == "item_deleted":
            deleted_id = event.item_id
            self._history = [item for item in self._history if item.item_id != deleted_id]
            await self._put_event(
                RealtimeHistoryUpdated(info=self._event_info, history=self._history)
            )
        elif event.type == "connection_status":
            pass
        elif event.type == "end_of_stream":
            assert isinstance(event, RealtimeModelEndOfStreamEvent)
            self._model_stream_ended = True
            self._wake_event_iterators()
        elif event.type == "turn_started":
            if self._text_response_mode(event.response_id) == "parallel":
                return
            await self._put_event(
                RealtimeAgentStartEvent(
                    agent=self._active_output_response_agent or agent_snapshot,
                    info=self._event_info,
                )
            )
        elif event.type == "usage":
            assert isinstance(event, RealtimeModelUsageEvent)
            self._context_wrapper.usage.add(event.usage)
        elif event.type == "turn_ended":
            response_id = event.response_id or self._active_output_response_id
            if response_id is not None:
                # Schedule unchecked output before retiring response audio or clearing turn state.
                for item_id, pending in list(self._pending_output_guardrails.items()):
                    if pending.response_id == response_id:
                        del self._pending_output_guardrails[item_id]
                        self._enqueue_guardrail_task(
                            pending.text,
                            pending.response_id,
                            agent_snapshot=pending.agent_snapshot,
                            output_response_generation=pending.output_response_generation,
                            is_audio_output=pending.is_audio_output,
                        )
                self._out_of_band_text.pop(response_id, None)
                self._finish_response_guardrail_lifecycle(response_id)

            is_active_response_ended = (
                event.response_id is None or event.response_id == self._active_output_response_id
            )
            if is_active_response_ended:
                # A handoff inside the response has already moved _current_agent to the
                # new agent, so the agent that produced this turn is the one captured at
                # turn_started, the same snapshot the output guardrails use.
                ended_agent = self._active_output_response_agent or agent_snapshot

                # Clear guardrail state for next turn.
                self._item_transcripts.clear()
                self._item_guardrail_run_counts.clear()
                self._active_output_response_generation = None
                self._active_output_response_id = None
                self._active_output_response_agent = None
                self._response_dispatch = None

                await self._put_event(
                    RealtimeAgentEndEvent(
                        agent=ended_agent,
                        info=self._event_info,
                    )
                )
        elif event.type == "exception":
            # Store the exception to be raised in __aiter__
            self._stored_exception = event.exception
        elif event.type == "other":
            pass
        elif event.type == "raw_server_event":
            pass
        else:
            assert_never(event)

    async def _put_event(self, event: RealtimeSessionEvent) -> bool:
        """Put an event into the queue."""
        if self._closing or self._closed:
            return False
        budget = self._audio_buffer
        if budget is not None and isinstance(event, (RealtimeRawModelEvent, RealtimeAudio)):
            queued = self._queued_audio(event)
            if queued is not None and (
                budget.queued + queued.size > budget.limit
                or budget.queued_overhead + queued.overhead > budget.overhead_limit
            ):
                # Waiting for space here would also block interrupts on the WebSocket.
                budget.terminal = "overflow"
                while not self._event_queue.empty():
                    self._event_queue.get_nowait()
                budget.queued = 0
                budget.queued_overhead = 0
                # The transport may need to cancel the current listener to close.
                self._start_cleanup()
                return False
            if queued is not None:
                budget.queued += queued.size
                budget.queued_overhead += queued.overhead
                self._event_queue.put_nowait(queued)
                return True
        await self._event_queue.put(event)
        return True

    def _queued_audio(self, event: RealtimeRawModelEvent | RealtimeAudio) -> _QueuedAudio | None:
        if isinstance(event, RealtimeAudio):
            audio = event.audio
        elif event.data.type == "audio":
            # Playback normally holds the same bytes and IDs until the next queue entry.
            audio = event.data
            if audio.response_id not in self._interrupted_response_ids:
                return None
        elif event.data.type == "raw_server_event":
            data = event.data.data
            if isinstance(data, dict) and data.get("type") == "response.output_audio.delta":
                delta = data.get("delta")
                if isinstance(delta, str):
                    return _QueuedAudio(
                        event,
                        max(1, len(delta)),
                        _audio_event_overhead(
                            data.get("event_id"), data.get("item_id"), data.get("response_id")
                        ),
                    )
            return None
        else:
            return None
        return _QueuedAudio(
            event, max(1, len(audio.data)), _audio_event_overhead(audio.item_id, audio.response_id)
        )

    def _put_event_nowait(self, event: RealtimeSessionEvent) -> bool:
        """Put an event into the unbounded queue from a synchronous callback."""
        if self._closing or self._closed:
            return False
        self._event_queue.put_nowait(event)
        return True

    async def _function_needs_approval(
        self, function_tool: FunctionTool, tool_call: RealtimeModelToolCallEvent
    ) -> FunctionToolApproval:
        return await evaluate_function_tool_approval(
            function_tool,
            self._context_wrapper,
            tool_call.arguments,
            tool_call.call_id,
            strict=False,
        )

    def _build_tool_approval_item(
        self,
        tool: FunctionTool,
        tool_call: RealtimeModelToolCallEvent,
        agent: RealtimeAgent,
        *,
        tool_lookup_key: FunctionToolLookupKey | None = None,
    ) -> ToolApprovalItem:
        """Create a ToolApprovalItem for approval tracking."""
        if tool_lookup_key is None:
            tool_lookup_key = get_function_tool_lookup_key_for_tool(tool)
        tool_namespace = get_function_tool_namespace(tool)
        raw_item = {
            "type": "function_call",
            "name": tool.name,
            "call_id": tool_call.call_id,
            "arguments": tool_call.arguments,
        }
        if tool_namespace is not None:
            raw_item["namespace"] = tool_namespace
        return ToolApprovalItem(
            agent=cast(Any, agent),
            raw_item=raw_item,
            tool_name=tool.name,
            tool_namespace=tool_namespace,
            tool_lookup_key=tool_lookup_key,
        )

    async def _maybe_request_tool_approval(
        self,
        tool_call: RealtimeModelToolCallEvent,
        *,
        function_tool: FunctionTool,
        agent: RealtimeAgent,
        dispatch_snapshot: _RealtimeDispatchSnapshot,
        tool_context: ToolContext[Any],
    ) -> bool | None | _PendingToolOutput:
        """Return approval status, pending output for guardrail rejection, or None when awaiting."""
        tool_lookup_key = get_function_tool_lookup_key_for_tool(function_tool)
        approval_item = self._build_tool_approval_item(
            function_tool,
            tool_call,
            agent,
            tool_lookup_key=tool_lookup_key,
        )
        if has_mcp_approval_policy(function_tool._mcp_tool_binding):
            self._context_wrapper._bind_mcp_request(approval_item)
        approval_status = self._context_wrapper.get_approval_status(
            function_tool.name,
            tool_call.call_id,
            existing_pending=approval_item,
            tool_lookup_key=tool_lookup_key,
        )
        if approval_status is None:
            evaluation = await self._function_needs_approval(function_tool, tool_call)
            evaluation.check_invocation(function_tool, tool_call.arguments)
            tool_context._function_tool_arguments = evaluation.prepared
            if self._closing or self._closed:
                return None
            approval_status = self._context_wrapper.get_approval_status(
                function_tool.name,
                tool_call.call_id,
                existing_pending=approval_item,
                tool_lookup_key=tool_lookup_key,
            )
            if approval_status is None and evaluation.outcome == "invoke":
                return True

        if approval_status is True:
            return True
        if approval_status is False:
            return False

        if self._pre_approval_tool_input_guardrails_enabled():
            rejected_message = await self._run_tool_input_guardrails(
                tool=function_tool,
                tool_call=tool_call,
                agent=agent,
            )
            if self._closing or self._closed:
                return None
            approval_status = self._context_wrapper.get_approval_status(
                function_tool.name,
                tool_call.call_id,
                existing_pending=approval_item,
                tool_lookup_key=tool_lookup_key,
            )
            if approval_status is True:
                return True
            if approval_status is False:
                return False
            if rejected_message is not None:
                return self._build_realtime_tool_output(
                    tool=function_tool,
                    tool_call=tool_call,
                    agent=agent,
                    output=rejected_message,
                )

        if self._closing or self._closed:
            return None

        self._pending_tool_calls[tool_call.call_id] = _PendingToolCall(
            tool_call=tool_call,
            agent=agent,
            dispatch_snapshot=dispatch_snapshot,
            function_tool=function_tool,
            approval_item=approval_item,
        )
        await self._put_event(
            RealtimeToolApprovalRequired(
                agent=agent,
                tool=function_tool,
                call_id=tool_call.call_id,
                arguments=tool_call.arguments,
                info=self._event_info,
            )
        )
        return None

    def _pre_approval_tool_input_guardrails_enabled(self) -> bool:
        return (
            self._run_config.get("tool_execution", {}).get(
                "pre_approval_tool_input_guardrails", False
            )
            is True
        )

    async def _run_tool_input_guardrails(
        self,
        *,
        tool: FunctionTool,
        tool_call: RealtimeModelToolCallEvent,
        agent: RealtimeAgent,
    ) -> str | None:
        """Run function tool input guardrails and return rejection output when blocked."""
        guardrails = tool.tool_input_guardrails
        if isinstance(guardrails, str | bytes) or not isinstance(guardrails, Sequence):
            return None
        if not guardrails:
            return None

        tool_context = ToolContext.from_agent_context(
            self._context_wrapper,
            tool_name=tool_call.name,
            tool_call_id=tool_call.call_id,
            tool_arguments=tool_call.arguments,
            agent=agent,
        )
        for guardrail in guardrails:
            gr_out = await guardrail.run(
                ToolInputGuardrailData(context=tool_context, agent=cast(Agent[Any], agent))
            )
            if gr_out.behavior["type"] == "raise_exception":
                raise ToolInputGuardrailTripwireTriggered(guardrail=guardrail, output=gr_out)
            if gr_out.behavior["type"] == "reject_content":
                return gr_out.behavior["message"]
        return None

    async def _run_tool_output_guardrails(
        self,
        *,
        tool: FunctionTool,
        tool_context: ToolContext[Any],
        agent: RealtimeAgent,
        output: Any,
    ) -> Any:
        """Check the result before caching or publishing a function tool output."""
        guardrails = tool.tool_output_guardrails
        if not guardrails:
            return output
        for guardrail in guardrails:
            gr_out = await guardrail.run(
                ToolOutputGuardrailData(
                    context=tool_context, agent=cast(Agent[Any], agent), output=output
                )
            )
            if gr_out.behavior["type"] == "raise_exception":
                raise ToolOutputGuardrailTripwireTriggered(guardrail=guardrail, output=gr_out)
            if gr_out.behavior["type"] == "reject_content":
                return gr_out.behavior["message"]
        return output

    def _build_realtime_tool_output(
        self,
        *,
        tool: FunctionTool,
        tool_call: RealtimeModelToolCallEvent,
        agent: RealtimeAgent,
        output: str,
    ) -> _PendingToolOutput:
        return _PendingToolOutput(
            tool_call=tool_call,
            output=output,
            start_response=True,
            tool_end_event=RealtimeToolEnd(
                info=self._event_info,
                tool=tool,
                output=output,
                agent=agent,
                arguments=tool_call.arguments,
                call_id=tool_call.call_id,
            ),
        )

    async def _send_tool_rejection(
        self,
        event: RealtimeModelToolCallEvent,
        *,
        tool: FunctionTool,
        agent: RealtimeAgent,
    ) -> None:
        """Send a rejection response back to the model and emit an end event."""
        approval_item = self._build_tool_approval_item(tool, event, agent)
        rejection_message = await self._resolve_approval_rejection_message(
            tool=tool,
            call_id=event.call_id,
            tool_call=approval_item.raw_item,
            approval_item=approval_item,
        )
        await self._send_tool_output_completion(
            _PendingToolOutput(
                tool_call=event,
                output=rejection_message,
                start_response=True,
                tool_end_event=RealtimeToolEnd(
                    info=self._event_info,
                    tool=tool,
                    output=rejection_message,
                    agent=agent,
                    arguments=event.arguments,
                    call_id=event.call_id,
                ),
            )
        )

    async def _send_tool_output_completion(self, pending_output: _PendingToolOutput) -> None:
        if self._closing or self._closed:
            return

        call_id = pending_output.tool_call.call_id
        if pending_output.sending:
            return
        self._pending_tool_outputs[call_id] = pending_output
        pending_output.sending = True
        if (
            (pending_output.handoff is not None or pending_output.skill_owner is not None)
            and not self._async_tool_calls
            and self._blocks_agent_update()
        ):
            # The sender may be awaiting this listener. Only defer the competing send.
            task = asyncio.create_task(self._complete_pending_output(pending_output))
            if self._deferred_outputs is not None:
                self._deferred_outputs.append(task)
            self._tool_call_tasks.add(task)
            task.add_done_callback(self._on_tool_call_task_done)
            return
        await self._complete_pending_output(pending_output)

    async def _complete_pending_output(self, pending_output: _PendingToolOutput) -> None:
        call_id = pending_output.tool_call.call_id
        try:
            output_sent = await self._send_pending_tool_output(pending_output)
        except Exception as exc:
            if self._closing or self._closed:
                self._pending_tool_outputs.pop(call_id, None)
                return
            raise _PendingToolOutputSendError(call_id, exc) from exc
        finally:
            pending_output.sending = False
        if not output_sent:
            self._pending_tool_outputs.pop(call_id, None)
            return
        self._context_wrapper._mark_tool_call_completed(
            {"type": "function_call_output", "call_id": call_id},
        )
        self._pending_tool_outputs.pop(call_id, None)
        if pending_output.tool_end_event is not None:
            self._put_event_nowait(pending_output.tool_end_event)

    async def _send_pending_tool_output(self, pending_output: _PendingToolOutput) -> bool:
        if self._closing or self._closed:
            return False
        if pending_output.handoff is not None:
            update = pending_output.handoff[1]
            pending_output.handoff_order = update.order
            await self._submit_agent_update(update, pending_output)
        # A nested handoff or an intervening update before replay can supersede this output.
        if (
            pending_output.handoff_order is not None
            and pending_output.handoff_order < self._committed_agent_update
        ):
            pending_output.handoff = None
            pending_output.output = "Handoff superseded by a newer agent update."
            pending_output.start_response = False
        if self._closing or self._closed:
            return False
        event = RealtimeModelSendToolOutput(
            tool_call=pending_output.tool_call,
            output=pending_output.output,
            start_response=pending_output.start_response,
        )
        if owner := pending_output.skill_owner:

            def response_gate() -> bool | asyncio.Future[_RealtimeDispatchSnapshot | None]:
                if self._closing or self._closed or self._current_dispatch_snapshot is not owner:
                    return False
                return self._pending_dispatch if self._pending_dispatch is not None else True

            # An unsent update leaves the original reader eligible. A retry or a newer
            # submission can change the owner while this call waits for settlement.
            decision = response_gate()
            while not isinstance(decision, bool):
                await asyncio.shield(decision)
                decision = response_gate()
            if not decision:
                if self._closing or self._closed:
                    return False
                pending_output.tool_end_event = None
                event.output = "Skill lookup superseded by an agent update."
                event.start_response = False
            elif isinstance(self._model, OpenAIRealtimeWebSocketModel):
                event = _SkillToolOutput(
                    event.tool_call, event.output, event.start_response, response_gate
                )
        await self._model.send_event(event)
        return True

    async def _resolve_approval_rejection_message(
        self,
        *,
        tool: FunctionTool,
        call_id: str,
        tool_call: Any | None = None,
        approval_item: ToolApprovalItem | None = None,
    ) -> str:
        """Resolve model-visible output text for approval rejections."""
        explicit_message = self._context_wrapper.get_rejection_message(
            tool.name,
            call_id,
            tool_lookup_key=get_function_tool_lookup_key_for_tool(tool),
            existing_pending=approval_item,
        )
        if explicit_message is not None:
            return explicit_message

        formatter = self._run_config.get("tool_error_formatter")
        if formatter is None:
            return REJECTION_MESSAGE

        if tool_call is not None:
            self._context_wrapper._mark_tool_invocation_executed(
                tool_call,
                tool_lookup_key=get_function_tool_lookup_key_for_tool(tool),
            )
        try:
            maybe_message = formatter(
                ToolErrorFormatterArgs(
                    kind="approval_rejected",
                    tool_type="function",
                    tool_name=tool.name,
                    call_id=call_id,
                    default_message=REJECTION_MESSAGE,
                    run_context=self._context_wrapper,
                )
            )
            message = await maybe_message if inspect.isawaitable(maybe_message) else maybe_message
        except Exception as exc:
            log_tool_action_error(logger, "Tool error formatter failed", exc)
            return REJECTION_MESSAGE

        if message is None:
            return REJECTION_MESSAGE

        if not isinstance(message, str):
            if _debug.DONT_LOG_TOOL_DATA:
                logger.error("Tool error formatter returned a non-string value")
            else:
                logger.error(
                    "Tool error formatter returned non-string for %s: %s",
                    tool.name,
                    type(message).__name__,
                )
            return REJECTION_MESSAGE

        return message

    async def approve_tool_call(self, call_id: str, *, always: bool = False) -> None:
        """Approve a pending tool call and resume execution."""
        if self._closing or self._closed or self._model_stream_ended:
            return

        pending = self._pending_tool_calls.get(call_id)
        if pending is not None and always and pending.approval_item._mcp_request_id is not None:
            raise UserError("Local MCP tool policies require a per-call decision.")
        pending = self._pending_tool_calls.pop(call_id, None)
        if pending is None:
            return

        pending_identity = tool_invocation_identity(
            pending.approval_item.raw_item,
            tool_lookup_key=pending.approval_item.tool_lookup_key,
        )
        if pending_identity is None:
            raise ModelBehaviorError("Realtime tool calls require a canonical invocation identity.")
        if not self._begin_tool_call(
            call_id,
            pending_identity,
            from_pending_approval=True,
        ):
            return

        try:
            self._context_wrapper.approve_tool(pending.approval_item, always_approve=always)

            if self._async_tool_calls:
                self._enqueue_tool_call_task(
                    pending.tool_call,
                    pending.agent,
                    pending.dispatch_snapshot,
                    from_pending_approval=True,
                    call_id_reserved=True,
                )
            else:
                with self._inline_tool_delivery():
                    await self._handle_tool_call(
                        pending.tool_call,
                        agent_snapshot=pending.agent,
                        dispatch_snapshot=pending.dispatch_snapshot,
                        from_pending_approval=True,
                        call_id_reserved=True,
                    )
        except Exception:
            if call_id in self._active_tool_invocations:
                self._finish_tool_call(call_id, mark_completed=False)
            raise

    async def reject_tool_call(
        self,
        call_id: str,
        *,
        always: bool = False,
        rejection_message: str | None = None,
    ) -> None:
        """Reject a pending tool call and notify the model."""
        if self._closing or self._closed:
            return

        pending = self._pending_tool_calls.get(call_id)
        if pending is not None and always and pending.approval_item._mcp_request_id is not None:
            raise UserError("Local MCP tool policies require a per-call decision.")
        pending = self._pending_tool_calls.pop(call_id, None)
        if pending is None:
            return

        pending_identity = tool_invocation_identity(
            pending.approval_item.raw_item,
            tool_lookup_key=pending.approval_item.tool_lookup_key,
        )
        if pending_identity is None:
            raise ModelBehaviorError("Realtime tool calls require a canonical invocation identity.")
        if not self._begin_tool_call(
            call_id,
            pending_identity,
            from_pending_approval=True,
        ):
            return

        mark_completed = False
        try:
            self._context_wrapper.reject_tool(
                pending.approval_item,
                always_reject=always,
                rejection_message=rejection_message,
            )
            await self._send_tool_rejection(
                pending.tool_call,
                tool=pending.function_tool,
                agent=pending.agent,
            )
            mark_completed = True
        finally:
            self._finish_tool_call(call_id, mark_completed=mark_completed)

    async def _handle_tool_call(
        self,
        event: RealtimeModelToolCallEvent,
        *,
        agent_snapshot: RealtimeAgent | None = None,
        dispatch_snapshot: _RealtimeDispatchSnapshot | None = None,
        from_pending_approval: bool = False,
        call_id_reserved: bool = False,
        update_order: int | None = None,
    ) -> None:
        """Handle a tool call event."""
        if update_order is None:
            update_order = next(self._agent_update_order)
        mark_completed = False
        agent = dispatch_snapshot.agent if dispatch_snapshot is not None else agent_snapshot
        agent = agent if agent is not None else self._current_agent
        recorded_route = self._tool_invocation_routes.get(event.call_id)
        recorded_role = recorded_route.role if recorded_route is not None else None
        if (
            recorded_route is not None
            and recorded_route.lookup_key is not None
            and recorded_route.lookup_key[-1] != event.name
        ):
            raise ModelBehaviorError(
                "Model reused a Realtime tool call ID for a different invocation. "
                "Use a unique call ID for each tool invocation."
            )
        dispatch_role = self._resolve_tool_dispatch_role(
            event.name,
            agent=agent,
            dispatch_snapshot=dispatch_snapshot,
        )
        if (
            recorded_route is not None
            and dispatch_role is not None
            and recorded_role != dispatch_role
        ):
            raise ModelBehaviorError(
                "Model reused a Realtime tool call ID for a different invocation. "
                "Use a unique call ID for each tool invocation."
            )
        identity_role = (
            recorded_role if dispatch_role is None and recorded_route is not None else dispatch_role
        )
        current_raw_item = {
            "type": "function_call",
            "name": event.name,
            "call_id": event.call_id,
            # Redelivery must match the arguments bound when the route was first resolved.
            "arguments": normalize_mcp_arguments(recorded_route.mcp_server_ref, event.arguments)
            if recorded_route is not None
            else event.arguments,
        }
        current_lookup_key = (
            recorded_route.lookup_key
            if recorded_route is not None
            else get_function_tool_lookup_key(event.name, None)
        )
        current_identity = tool_invocation_identity(
            current_raw_item,
            tool_lookup_key=current_lookup_key,
            invocation_role="handoff" if identity_role == "handoff" else None,
        )
        if current_identity is None:
            raise ModelBehaviorError("Realtime tool calls require a non-empty string call ID.")
        active_identity = self._active_tool_invocations.get(event.call_id)
        if active_identity is not None and active_identity != current_identity:
            raise ModelBehaviorError(
                "Model reused a Realtime tool call ID for a different invocation. "
                "Use a unique call ID for each tool invocation."
            )
        invocation_status = self._context_wrapper._tool_invocation_status(
            current_raw_item,
            tool_lookup_key=current_lookup_key,
            invocation_role="handoff" if identity_role == "handoff" else None,
        )
        if invocation_status is None:
            raise ModelBehaviorError("Realtime tool calls require a non-empty string call ID.")

        pending_output = self._pending_tool_outputs.get(event.call_id)
        has_pending_output = pending_output is not None
        is_duplicate_call = (
            active_identity is not None
            or event.call_id in self._pending_tool_calls
            or invocation_status[1]
        )
        if not call_id_reserved:
            if is_duplicate_call:
                return
            if invocation_status[2] and not invocation_status[1] and not has_pending_output:
                raise ModelBehaviorError(
                    "A Realtime tool call already executed, but its output was not committed. "
                    "Start a new call instead of retrying the invocation."
                )
        if not call_id_reserved and not self._begin_tool_call(
            event.call_id,
            current_identity,
            from_pending_approval=from_pending_approval,
        ):
            return

        tool_context: ToolContext[Any] | None = None
        keep_reserved_until_close = False
        try:
            if pending_output is not None:
                await self._send_tool_output_completion(pending_output)
                mark_completed = True
                return

            snapshot = await self._resolve_dispatch_snapshot(agent, dispatch_snapshot)
            if snapshot.superseded:
                await self._send_tool_output_completion(
                    _PendingToolOutput(
                        tool_call=event,
                        output="Tool call superseded by an agent update.",
                        start_response=False,
                    )
                )
                mark_completed = True
                return
            snapshot = await self._filter_enabled_dispatch_snapshot(snapshot)
            if self._closing or self._closed:
                return
            tools = snapshot.tools
            handoffs = snapshot.handoffs
            validate_realtime_tool_names(tools, handoffs)
            function_map = {tool.name: tool for tool in tools if isinstance(tool, FunctionTool)}
            handoff_map = {handoff.tool_name: handoff for handoff in handoffs}

            if event.name in function_map:
                func_tool = function_map[event.name]
                arguments = normalize_mcp_arguments(func_tool._mcp_server_ref, event.arguments)
                if arguments != event.arguments:
                    event = dataclasses.replace(event, arguments=arguments)
                approval_item = self._build_tool_approval_item(func_tool, event, agent)
                self._bind_resolved_tool_invocation(
                    event.call_id,
                    approval_item.raw_item,
                    preliminary_identity=current_identity,
                    tool_lookup_key=approval_item.tool_lookup_key,
                    route_role="function",
                    function_tool=func_tool,
                )
                tool_context = ToolContext.from_agent_context(
                    self._context_wrapper,
                    tool_name=event.name,
                    tool_call_id=event.call_id,
                    tool_arguments=event.arguments,
                    agent=agent,
                )
                approval_status = await self._maybe_request_tool_approval(
                    event,
                    function_tool=func_tool,
                    agent=agent,
                    dispatch_snapshot=snapshot,
                    tool_context=tool_context,
                )
                if self._closing or self._closed:
                    return
                if isinstance(approval_status, _PendingToolOutput):
                    await self._send_tool_output_completion(approval_status)
                    mark_completed = True
                    return
                if approval_status is False:
                    await self._send_tool_rejection(event, tool=func_tool, agent=agent)
                    mark_completed = True
                    return
                if approval_status is None:
                    return

                # Guardrails can yield while the shared approval changes, even on redelivery.
                used_per_call_approval = self._context_wrapper._has_per_call_approval(
                    approval_item, event.call_id
                )
                self._context_wrapper._mark_tool_invocation_executed(
                    approval_item.raw_item,
                    tool_lookup_key=approval_item.tool_lookup_key,
                )
                rejected_message = await self._run_tool_input_guardrails(
                    tool=func_tool,
                    tool_call=event,
                    agent=agent,
                )
                if self._closing or self._closed:
                    return
                if rejected_message is not None:
                    await self._send_tool_output_completion(
                        self._build_realtime_tool_output(
                            tool=func_tool,
                            tool_call=event,
                            agent=agent,
                            output=rejected_message,
                        )
                    )
                    mark_completed = True
                    return

                if self._model_stream_ended and used_per_call_approval:
                    # A queued duplicate must still see the reservation when no output will follow.
                    keep_reserved_until_close = True
                    return

                await self._put_event(
                    RealtimeToolStart(
                        info=self._event_info,
                        tool=func_tool,
                        agent=agent,
                        arguments=event.arguments,
                        call_id=event.call_id,
                    )
                )
                if self._closing or self._closed:
                    return

                # A late read can finish after update_agent() has committed a different catalog.
                with skill_selection_scope(snapshot.selections):
                    result = await invoke_function_tool(
                        function_tool=func_tool,
                        context=tool_context,
                        arguments=event.arguments,
                    )
                if self._closing or self._closed:
                    return

                result = await self._run_tool_output_guardrails(
                    tool=func_tool,
                    tool_context=tool_context,
                    agent=agent,
                    output=result,
                )
                if self._closing or self._closed:
                    return

                await self._send_tool_output_completion(
                    _PendingToolOutput(
                        tool_call=event,
                        output=_serialize_tool_output(result),
                        skill_owner=dispatch_snapshot
                        if agent._is_skill_reader(func_tool) is True
                        else None,
                        start_response=True,
                        tool_end_event=RealtimeToolEnd(
                            info=self._event_info,
                            tool=func_tool,
                            output=result,
                            agent=agent,
                            arguments=event.arguments,
                            call_id=event.call_id,
                        ),
                    )
                )
                mark_completed = True
            elif event.name in handoff_map:
                handoff = handoff_map[event.name]
                self._bind_resolved_tool_invocation(
                    event.call_id,
                    current_raw_item,
                    preliminary_identity=current_identity,
                    tool_lookup_key=get_function_tool_lookup_key(event.name, None),
                    route_role="handoff",
                )
                tool_context = ToolContext.from_agent_context(
                    self._context_wrapper,
                    tool_name=event.name,
                    tool_call_id=event.call_id,
                    tool_arguments=event.arguments,
                    agent=agent,
                )

                # Execute the handoff to get the new agent
                self._context_wrapper._mark_tool_invocation_executed(
                    current_raw_item,
                    tool_lookup_key=get_function_tool_lookup_key(event.name, None),
                    invocation_role="handoff",
                )
                result = await handoff.on_invoke_handoff(self._context_wrapper, event.arguments)
                if self._closing or self._closed:
                    return
                if not isinstance(result, RealtimeAgent):
                    raise UserError(
                        f"Handoff {handoff.tool_name} returned invalid result: {type(result)}"
                    )

                update = await self._prepare_agent_update(result, update_order)
                if self._closing or self._closed:
                    return
                await self._send_tool_output_completion(
                    _PendingToolOutput(
                        tool_call=event,
                        output=handoff.get_transfer_message(result),
                        start_response=True,
                        handoff=(agent, update),
                    )
                )
                mark_completed = True
            else:
                fallback_role = "handoff" if identity_role == "handoff" else None
                self._bind_resolved_tool_invocation(
                    event.call_id,
                    current_raw_item,
                    preliminary_identity=current_identity,
                    tool_lookup_key=get_function_tool_lookup_key(event.name, None),
                    route_role=fallback_role,
                )
                error_message = f"Tool {event.name} not found"
                await self._send_tool_output_completion(
                    _PendingToolOutput(
                        tool_call=event,
                        output=error_message,
                        start_response=False,
                    )
                )
                mark_completed = True
                await self._put_event(
                    RealtimeError(
                        info=self._event_info,
                        error={"message": error_message},
                    )
                )
        finally:
            if tool_context is not None:
                tool_context._function_tool_arguments = None
            if not keep_reserved_until_close:
                self._finish_tool_call(event.call_id, mark_completed=mark_completed)

    def _begin_tool_call(
        self,
        call_id: str,
        identity: tuple[str, str, str],
        *,
        from_pending_approval: bool,
    ) -> bool:
        if self._closing or self._closed:
            return False
        active_identity = self._active_tool_invocations.get(call_id)
        if active_identity is not None:
            if active_identity != identity:
                raise ModelBehaviorError(
                    "Model reused a Realtime tool call ID for a different invocation. "
                    "Use a unique call ID for each tool invocation."
                )
            return False
        if not from_pending_approval and call_id in self._pending_tool_calls:
            return False
        self._active_tool_invocations[call_id] = identity
        return True

    def _bind_resolved_tool_invocation(
        self,
        call_id: str,
        raw_item: Any,
        *,
        preliminary_identity: tuple[str, str, str],
        tool_lookup_key: FunctionToolLookupKey | None,
        route_role: str | None,
        function_tool: FunctionTool | None = None,
    ) -> None:
        """Atomically replace a provisional Realtime identity with its resolved identity."""
        # A failed post-approval filter may be followed by redelivery after an agent update.
        previous = self._tool_invocation_routes.get(call_id)
        route = _ToolInvocationRoute(
            tool_lookup_key,
            route_role,
            function_tool._mcp_tool_binding if function_tool is not None else None,
            function_tool._mcp_server_ref if function_tool is not None else None,
        )
        if (
            previous is not None
            and has_mcp_approval_policy(previous.mcp_binding)
            and (
                previous.mcp_binding != route.mcp_binding
                or not is_same_mcp_server(previous.mcp_server_ref, route.mcp_server_ref)
            )
        ):
            raise UserError(
                "Cannot retry a local MCP tool call with a different recipient binding."
            )
        resolved_identity = tool_invocation_identity(
            raw_item,
            tool_lookup_key=tool_lookup_key,
            invocation_role="handoff" if route_role == "handoff" else None,
        )
        if resolved_identity is None:
            raise ModelBehaviorError("Realtime tool calls require a canonical invocation identity.")
        # A retry already has a resolved identity, even if a filter failed after approval.
        if (
            previous is not None
            and (previous.mcp_binding is not None or route.mcp_binding is not None)
            and resolved_identity != preliminary_identity
        ):
            raise UserError("Cannot retry a local MCP tool call with different arguments.")

        active_identity = self._active_tool_invocations.get(call_id)
        if active_identity not in {None, preliminary_identity, resolved_identity}:
            raise ModelBehaviorError(
                "Model reused a Realtime tool call ID for a different invocation. "
                "Use a unique call ID for each tool invocation."
            )
        self._context_wrapper._rebind_tool_invocation(
            raw_item,
            previous_identity=preliminary_identity,
            tool_lookup_key=tool_lookup_key,
            invocation_role="handoff" if route_role == "handoff" else None,
        )
        if active_identity is not None:
            self._active_tool_invocations[call_id] = resolved_identity
        self._tool_invocation_routes[call_id] = route

    def _resolve_tool_dispatch_role(
        self,
        tool_name: str,
        *,
        agent: RealtimeAgent[Any],
        dispatch_snapshot: _RealtimeDispatchSnapshot | None,
    ) -> str | None:
        """Return the known dispatch role without invoking dynamic tool resolvers."""
        snapshot = dispatch_snapshot
        if snapshot is None and self._current_dispatch_snapshot is not None:
            if self._current_dispatch_snapshot.agent is agent:
                snapshot = self._current_dispatch_snapshot

        tools: Sequence[Any]
        handoffs: Sequence[Any]
        if snapshot is not None:
            tools = snapshot.tools
            handoffs = snapshot.handoffs
        else:
            raw_tools = getattr(agent, "tools", ())
            raw_handoffs = getattr(agent, "handoffs", ())
            tools = raw_tools if isinstance(raw_tools, Sequence) else ()
            handoffs = raw_handoffs if isinstance(raw_handoffs, Sequence) else ()

        if any(
            (isinstance(handoff, Handoff) and handoff.tool_name == tool_name)
            or (
                isinstance(handoff, RealtimeAgent)
                and Handoff.default_tool_name(handoff) == tool_name
            )
            for handoff in handoffs
        ):
            return "handoff"
        if any(isinstance(tool, FunctionTool) and tool.name == tool_name for tool in tools):
            return "function"
        return None

    def _finish_tool_call(self, call_id: str, *, mark_completed: bool) -> None:
        self._active_tool_invocations.pop(call_id, None)

    @classmethod
    def _get_new_history(
        cls,
        old_history: list[RealtimeItem],
        event: RealtimeModelInputAudioTranscriptionCompletedEvent | RealtimeItem,
    ) -> list[RealtimeItem]:
        if isinstance(event, RealtimeModelInputAudioTranscriptionCompletedEvent):
            new_history: list[RealtimeItem] = []
            existing_item_found = False
            for item in old_history:
                if item.item_id == event.item_id and item.type == "message" and item.role == "user":
                    content: list[InputText | InputAudio] = []
                    for entry in item.content:
                        if entry.type == "input_audio":
                            copied_entry = entry.model_copy(update={"transcript": event.transcript})
                            content.append(copied_entry)
                        else:
                            content.append(entry)  # type: ignore
                    new_history.append(
                        item.model_copy(update={"content": content, "status": "completed"})
                    )
                    existing_item_found = True
                else:
                    new_history.append(item)

            if existing_item_found is False:
                new_history.append(
                    UserMessageItem(
                        item_id=event.item_id, content=[InputText(text=event.transcript)]
                    )
                )
            return new_history

        # TODO (rm) Add support for audio storage config

        # If the item already exists, update it
        existing_index = next(
            (i for i, item in enumerate(old_history) if item.item_id == event.item_id), None
        )
        if existing_index is not None:
            new_history = old_history.copy()
            if event.type != "message":
                # Tool calls reuse a single item for the call and its output, so the transport
                # re-sends the same item_id with status "completed" once the output is known.
                # Only message items carry content worth merging, so replace anything else.
                new_history[existing_index] = event
            elif event.content is not None and len(event.content) > 0:
                existing_item = old_history[existing_index]
                if existing_item.type == "message":
                    # Merge content preserving existing transcript/text when incoming entry is empty
                    if event.role == "assistant" and existing_item.role == "assistant":
                        assistant_existing_content = existing_item.content
                        assistant_incoming = event.content
                        assistant_new_content: list[AssistantText | AssistantAudio] = []
                        for idx, ac in enumerate(assistant_incoming):
                            if idx >= len(assistant_existing_content):
                                assistant_new_content.append(ac)
                                continue
                            assistant_current = assistant_existing_content[idx]
                            if ac.type == "audio":
                                if ac.transcript is None:
                                    assistant_new_content.append(assistant_current)
                                else:
                                    assistant_new_content.append(ac)
                            else:  # text
                                cur_text = (
                                    assistant_current.text
                                    if isinstance(assistant_current, AssistantText)
                                    else None
                                )
                                if cur_text is not None and ac.text is None:
                                    assistant_new_content.append(assistant_current)
                                else:
                                    assistant_new_content.append(ac)
                        updated_assistant = event.model_copy(
                            update={"content": assistant_new_content}
                        )
                        new_history[existing_index] = updated_assistant
                    elif event.role == "user" and existing_item.role == "user":
                        user_existing_content = existing_item.content
                        user_incoming = event.content

                        # Start from incoming content (prefer latest fields)
                        user_new_content: list[InputText | InputAudio | InputImage] = list(
                            user_incoming
                        )

                        # Merge by type with special handling for images and transcripts
                        def _image_url_str(val: object) -> str | None:
                            if isinstance(val, InputImage):
                                return val.image_url or None
                            return None

                        # 1) Preserve any existing images that are missing from the incoming payload
                        incoming_image_urls: set[str] = set()
                        for part in user_incoming:
                            if isinstance(part, InputImage):
                                u = _image_url_str(part)
                                if u:
                                    incoming_image_urls.add(u)

                        missing_images: list[InputImage] = []
                        for part in user_existing_content:
                            if isinstance(part, InputImage):
                                u = _image_url_str(part)
                                if u and u not in incoming_image_urls:
                                    missing_images.append(part)

                        # Insert missing images at the beginning to keep them visible and stable
                        if missing_images:
                            user_new_content = missing_images + user_new_content

                        # 2) For text/audio entries, preserve existing when incoming entry is empty
                        merged: list[InputText | InputAudio | InputImage] = []
                        for idx, uc in enumerate(user_new_content):
                            if uc.type == "input_audio":
                                # Attempt to preserve transcript if empty
                                transcript = getattr(uc, "transcript", None)
                                if transcript is None and idx < len(user_existing_content):
                                    prev = user_existing_content[idx]
                                    if isinstance(prev, InputAudio) and prev.transcript is not None:
                                        uc = uc.model_copy(update={"transcript": prev.transcript})
                                merged.append(uc)
                            elif uc.type == "input_text":
                                text = getattr(uc, "text", None)
                                if (text is None or text == "") and idx < len(
                                    user_existing_content
                                ):
                                    prev = user_existing_content[idx]
                                    if isinstance(prev, InputText) and prev.text:
                                        uc = uc.model_copy(update={"text": prev.text})
                                merged.append(uc)
                            else:
                                merged.append(uc)

                        updated_user = event.model_copy(update={"content": merged})
                        new_history[existing_index] = updated_user
                    elif event.role == "system" and existing_item.role == "system":
                        system_existing_content = existing_item.content
                        system_incoming = event.content
                        # Prefer existing non-empty text when incoming is empty
                        system_new_content: list[InputText] = []
                        for idx, sc in enumerate(system_incoming):
                            if idx >= len(system_existing_content):
                                system_new_content.append(sc)
                                continue
                            system_current = system_existing_content[idx]
                            cur_text = system_current.text
                            if cur_text is not None and sc.text is None:
                                system_new_content.append(system_current)
                            else:
                                system_new_content.append(sc)
                        updated_system = event.model_copy(update={"content": system_new_content})
                        new_history[existing_index] = updated_system
                    else:
                        # Role changed or mismatched; just replace
                        new_history[existing_index] = event
                else:
                    # If the existing item is not a message, just replace it.
                    new_history[existing_index] = event
            return new_history

        # Otherwise, insert it after the previous_item_id if that is set
        elif event.previous_item_id:
            # Insert the new item after the previous item
            previous_index = next(
                (i for i, item in enumerate(old_history) if item.item_id == event.previous_item_id),
                None,
            )
            if previous_index is not None:
                new_history = old_history.copy()
                new_history.insert(previous_index + 1, event)
                return new_history

        # Otherwise, add it to the end
        return old_history + [event]

    async def _run_output_guardrails(
        self,
        text: str,
        response_id: str,
        *,
        agent_snapshot: RealtimeAgent[Any] | None = None,
        output_response_generation: int | None = None,
        is_audio_output: bool = True,
    ) -> bool:
        """Run output guardrails on the given text. Returns True if any guardrail was triggered."""
        if self._closing or self._closed:
            return False

        source_agent = agent_snapshot if agent_snapshot is not None else self._current_agent
        combined_guardrails = source_agent.output_guardrails + self._run_config.get(
            "output_guardrails", []
        )
        seen_ids: set[int] = set()
        output_guardrails = []
        for guardrail in combined_guardrails:
            guardrail_id = id(guardrail)
            if guardrail_id not in seen_ids:
                output_guardrails.append(guardrail)
                seen_ids.add(guardrail_id)

        # If we've already interrupted this response, skip
        if not output_guardrails or response_id in self._interrupted_response_ids:
            return False

        triggered_results = []

        for guardrail in output_guardrails:
            try:
                result = await guardrail.run(
                    # TODO (rm) Remove this cast, it's wrong
                    self._context_wrapper,
                    cast(Agent[Any], source_agent),
                    text,
                )
                if self._closing or self._closed:
                    return False
                if result.output.tripwire_triggered:
                    triggered_results.append(result)
            except Exception as exc:
                log_model_and_tool_action_warning(
                    logger,
                    "Output guardrail raised an exception; skipping it",
                    exc,
                    diagnostic_extra=partial(_guardrail_diagnostic_extra, guardrail),
                )
                continue

        if triggered_results:
            # Double-check: bail if already interrupted for this response
            if response_id in self._interrupted_response_ids or self._closing or self._closed:
                return False

            # Mark as interrupted immediately (before any awaits) to minimize race window
            self._interrupted_response_ids.add(response_id)

            # Emit guardrail tripped event
            if not await self._put_event(
                RealtimeGuardrailTripped(
                    guardrail_results=triggered_results,
                    message=text,
                    info=self._event_info,
                )
            ):
                return False

            # Interrupt the model
            if self._closing or self._closed:
                return False
            # A parallel text check can cancel its response without changing the voice turn.
            if not is_audio_output and self._text_response_mode(response_id) == "parallel":
                await self._model.send_event(
                    RealtimeModelSendInterrupt(response_id=response_id, cancel_response_only=True)
                )
                return True
            if not is_audio_output and output_response_generation is None:
                # The parallel response ended while its check was running.
                return True
            if output_response_generation is None:
                await self._model.send_event(RealtimeModelSendInterrupt(force_response_cancel=True))
            else:
                if output_response_generation != self._latest_output_response_generation:
                    if is_audio_output:
                        await self._model.send_event(
                            RealtimeModelSendInterrupt(
                                response_id=response_id,
                                playback_only=True,
                            )
                        )
                    return True
                if output_response_generation == self._active_output_response_generation:
                    await self._model.send_event(
                        RealtimeModelSendInterrupt(
                            force_response_cancel=True,
                            response_id=response_id,
                            cancel_response_only=not is_audio_output,
                        )
                    )
                elif is_audio_output:
                    await self._model.send_event(
                        RealtimeModelSendInterrupt(
                            response_id=response_id,
                            playback_only=True,
                        )
                    )

            # Send guardrail triggered message
            if self._closing or self._closed:
                return False
            if (
                output_response_generation is not None
                and output_response_generation != self._latest_output_response_generation
            ):
                return True
            guardrail_names = [result.guardrail.get_name() for result in triggered_results]
            feedback_event = RealtimeModelSendUserInput(
                user_input=f"guardrail triggered: {', '.join(guardrail_names)}"
            )
            if output_response_generation is None:
                await self._model.send_event(feedback_event)
            else:
                await self._model.send_event_if(
                    feedback_event,
                    lambda: output_response_generation == self._latest_output_response_generation,
                )

            return True

        return False

    def _record_output_guardrail_delta(
        self,
        item_id: str,
        delta: str,
        response_id: str,
        *,
        agent_snapshot: RealtimeAgent[Any] | None = None,
        output_response_generation: int | None = None,
        is_audio_output: bool = True,
    ) -> None:
        transcripts = self._item_transcripts
        run_counts = self._item_guardrail_run_counts
        if not is_audio_output and (side := self._out_of_band_text.get(response_id)):
            transcripts = side.transcripts
            run_counts = side.run_counts
            agent_snapshot = side.agent
            # A delayed parallel text check must not inherit the voice turn generation.
            if self._text_response_mode(response_id) == "parallel":
                output_response_generation = None
        if item_id not in transcripts:
            transcripts[item_id] = ""
            run_counts[item_id] = 0

        transcripts[item_id] += delta
        current_length = len(transcripts[item_id])
        threshold = self._debounce_text_length
        next_run_threshold = (run_counts[item_id] + 1) * threshold

        if current_length >= next_run_threshold:
            self._pending_output_guardrails.pop(item_id, None)
            crossed_thresholds = current_length // threshold if threshold > 0 else 1
            run_counts[item_id] = max(run_counts[item_id] + 1, crossed_thresholds)
            self._enqueue_guardrail_task(
                transcripts[item_id],
                response_id,
                agent_snapshot=agent_snapshot,
                output_response_generation=output_response_generation,
                is_audio_output=is_audio_output,
            )
        elif delta:
            self._pending_output_guardrails[item_id] = _PendingOutputGuardrail(
                text=transcripts[item_id],
                response_id=response_id,
                agent_snapshot=agent_snapshot,
                output_response_generation=output_response_generation,
                is_audio_output=is_audio_output,
            )

    def _enqueue_guardrail_task(
        self,
        text: str,
        response_id: str,
        *,
        agent_snapshot: RealtimeAgent[Any] | None = None,
        output_response_generation: int | None = None,
        is_audio_output: bool = True,
    ) -> None:
        # Runs the guardrails in a separate task to avoid blocking the main loop
        if self._closing or self._closed:
            return

        task = asyncio.create_task(
            self._run_output_guardrails(
                text,
                response_id,
                agent_snapshot=agent_snapshot,
                output_response_generation=output_response_generation,
                is_audio_output=is_audio_output,
            )
        )
        self._guardrail_tasks.add(task)
        self._guardrail_tasks_by_response_id.setdefault(response_id, set()).add(task)

        # Add callback to remove completed tasks and handle exceptions
        task.add_done_callback(partial(self._on_guardrail_task_done, response_id=response_id))

    def _on_guardrail_task_done(self, task: asyncio.Task[Any], *, response_id: str) -> None:
        """Handle completion of a guardrail task."""
        # Remove from tracking set
        self._guardrail_tasks.discard(task)
        response_tasks = self._guardrail_tasks_by_response_id.get(response_id)
        if response_tasks is not None:
            response_tasks.discard(task)
            if not response_tasks:
                self._guardrail_tasks_by_response_id.pop(response_id, None)

        should_retire_response_audio = (
            response_id in self._responses_awaiting_guardrail_cleanup
            and response_id not in self._guardrail_tasks_by_response_id
        )
        if should_retire_response_audio:
            self._responses_awaiting_guardrail_cleanup.discard(response_id)

        if self._closing or self._closed:
            self._consume_task_result(task)
            return

        if should_retire_response_audio:
            self._retire_response_audio(response_id)

        # Check for exceptions and propagate as events
        if not task.cancelled():
            exception = task.exception()
            if exception is not None:
                # Create an exception event instead of raising
                self._put_event_nowait(
                    RealtimeError(
                        info=self._event_info,
                        error={"message": f"Guardrail task failed: {str(exception)}"},
                    )
                )

    def _finish_response_guardrail_lifecycle(self, response_id: str) -> None:
        if response_id in self._guardrail_tasks_by_response_id:
            self._responses_awaiting_guardrail_cleanup.add(response_id)
            return
        self._retire_response_audio(response_id)

    def _retire_response_audio(self, response_id: str) -> None:
        try:
            self._model._retire_response_audio(response_id)
        except Exception as exception:
            self._put_event_nowait(
                RealtimeError(
                    info=self._event_info,
                    error={"message": f"Response audio cleanup failed: {exception}"},
                )
            )
        finally:
            self._interrupted_response_ids.discard(response_id)

    def _enqueue_tool_call_task(
        self,
        event: RealtimeModelToolCallEvent,
        agent_snapshot: RealtimeAgent,
        dispatch_snapshot: _RealtimeDispatchSnapshot | None = None,
        *,
        from_pending_approval: bool = False,
        call_id_reserved: bool = False,
        update_order: int | None = None,
    ) -> None:
        """Run tool calls in the background to avoid blocking realtime transport."""
        if self._closing or self._closed:
            if call_id_reserved:
                self._finish_tool_call(event.call_id, mark_completed=False)
            return

        handle_kwargs: dict[str, Any] = {"agent_snapshot": agent_snapshot}
        if dispatch_snapshot is not None:
            handle_kwargs["dispatch_snapshot"] = dispatch_snapshot
        if from_pending_approval:
            handle_kwargs["from_pending_approval"] = True
        if call_id_reserved:
            handle_kwargs["call_id_reserved"] = True

        # Reserve handoff order before the background task can be delayed.
        handle_kwargs["update_order"] = (
            update_order if update_order is not None else next(self._agent_update_order)
        )
        # The listener does not await background tool execution.
        token = _DELIVERY_SCOPES.set(())
        try:
            task = asyncio.create_task(self._handle_tool_call(event, **handle_kwargs))
        finally:
            _DELIVERY_SCOPES.reset(token)
        self._tool_call_tasks.add(task)
        task.add_done_callback(self._on_tool_call_task_done)

    def _on_tool_call_task_done(self, task: asyncio.Task[Any]) -> None:
        self._tool_call_tasks.discard(task)

        if task.cancelled():
            return

        exception = task.exception()
        if isinstance(exception, ModelBehaviorError):
            _clear_data_redacted_error_traceback(exception)

        if self._closing or self._closed:
            return

        if exception is None:
            return

        if isinstance(exception, _PendingToolOutputSendError):
            guidance = "Check what ran and whether the result arrived before starting over."
            if _debug.DONT_LOG_TOOL_DATA:
                logger.warning("Realtime tool output delivery unconfirmed. %s", guidance)
            else:
                logger.warning(
                    "Realtime tool output delivery unconfirmed for call %s. %s",
                    exception.call_id,
                    guidance,
                    exc_info=exception,
                )
            self._put_event_nowait(
                RealtimeError(
                    info=self._event_info,
                    error={"message": f"Could not confirm tool output delivery. {guidance}"},
                )
            )
            return

        # A function tool can propagate an exception containing a child agent's model data.
        log_model_and_tool_action_error(logger, "Realtime tool call task failed", exception)

        if self._stored_exception is None:
            self._stored_exception = exception

        self._put_event_nowait(
            RealtimeError(
                info=self._event_info,
                error={"message": "Tool call task failed"},
            )
        )

    @staticmethod
    def _consume_task_result(task: asyncio.Task[Any]) -> None:
        if not task.cancelled():
            task.exception()

    def _on_cleanup_task_done(self, task: asyncio.Task[None]) -> None:
        if self._cleanup_task is task:
            self._cleanup_task = None
        self._consume_task_result(task)

    async def _cancel_background_tasks(self) -> None:
        tracked_tasks = self._guardrail_tasks | self._tool_call_tasks
        if not tracked_tasks:
            return

        for task in tracked_tasks:
            if not task.done():
                task.cancel()

        done, pending = await asyncio.wait(
            tracked_tasks,
            timeout=_BACKGROUND_TASK_CANCEL_GRACE_SECONDS,
        )

        self._guardrail_tasks.difference_update(done)
        self._tool_call_tasks.difference_update(done)
        for task in done:
            self._consume_task_result(task)

        if pending:
            self._warn_on_cleanup(
                "Realtime session cleanup timed out with %d background task(s) still stopping.",
                len(pending),
            )

    def _warn_on_cleanup(self, message: str, *args: object) -> None:
        # A failing log handler must not replace the terminal error or prevent close.
        if self._audio_overflow:
            with _suppress(Exception):
                logger.warning(message, *args)
        else:
            logger.warning(message, *args)

    def _wake_event_iterators(self) -> None:
        for _ in range(self._event_iterator_waiters):
            self._event_queue.put_nowait(_REALTIME_SESSION_CLOSED_SENTINEL)

    def _clear_response_bookkeeping(self) -> None:
        self._interrupted_response_ids.clear()
        self._active_output_response_generation = None
        self._active_output_response_id = None
        self._active_output_response_agent = None
        self._response_dispatch = None
        self._item_transcripts.clear()
        self._item_guardrail_run_counts.clear()
        self._out_of_band_text.clear()
        self._pending_output_guardrails.clear()
        self._guardrail_tasks_by_response_id.clear()
        self._responses_awaiting_guardrail_cleanup.clear()

    def _can_close_transport(self) -> bool:
        if self._owns_transport is None:
            return self._audio_buffer is None and not self._custom_owners
        if self._custom_owners is not None:
            return self._reservation in self._custom_owners
        return self._owns_transport

    def _release_transport(self) -> None:
        self._owns_transport = False
        if self._audio_buffer is not None:
            self._audio_buffer.request_close = None
        if self._custom_owners is not None:
            self._custom_owners.pop(self._reservation, None)

    async def _cleanup(self) -> None:
        """Clean up all resources and mark session as closed."""
        if self._closed:
            self._wake_event_iterators()
            return

        if self._audio_buffer is not None:
            # This task owns shutdown even when a listener requested it. Eager
            # tasks must finish registering before cleanup checks task ownership.
            _LISTENER_SCOPES.set(())
            await asyncio.sleep(0)

        listener_error: BaseException | None = None
        if self._listening or (
            self._audio_buffer is None
            and self._owns_transport is None
            and not self._another_session_owns_model()
        ):
            try:
                self._model.remove_listener(self)
            except (Exception, asyncio.CancelledError) as error:
                if self._audio_buffer is None and not (
                    self._native_model is None and self._owns_transport
                ):
                    raise
                if self._audio_overflow:
                    self._warn_on_cleanup(
                        "Failed to remove Realtime listener after audio buffer overflow."
                    )
                else:
                    # A custom transport may need to close before it can remove the listener.
                    listener_error = error
            else:
                self._listening = False

        # A failed listener removal must not strand a pending connection.
        connect_task = self._connect_task
        if connect_task is not None and not connect_task.done():
            connect_task.cancel()
            await asyncio.gather(connect_task, return_exceptions=True)
        await self._cancel_background_tasks()
        self._clear_response_bookkeeping()

        if self._can_close_transport() and not self._another_session_owns_model():
            # Unlimited sessions can close before entry or after a failed connect.
            # Keep conflicting entries out until the transport confirms release.
            if self._custom_owners is not None:
                if self._custom_owners.get(self._reservation) == "connected":
                    self._custom_owners[self._reservation] = "closing"
                else:
                    self._custom_owners.setdefault(self._reservation, "exclusive")
                self._owns_transport = True
            try:
                await self._model.close()
            except (Exception, asyncio.CancelledError):
                # Native teardown can raise after releasing the socket.
                if self._native_model is not None and not _native_connection_active(
                    self._native_model
                ):
                    self._release_transport()
                if not self._audio_overflow:
                    raise
                self._warn_on_cleanup(
                    "Failed to close Realtime transport after audio buffer overflow."
                )
                if self._owns_transport is not False:
                    return
            else:
                self._release_transport()

        # Clear pending approval tracking
        self._pending_tool_calls.clear()
        self._tool_invocation_routes.clear()
        self._pending_tool_outputs.clear()
        self._active_tool_invocations.clear()

        # Listener removal can be retried independently once the transport is gone.
        self._closed = not self._listening
        self._wake_event_iterators()
        if listener_error is not None:
            raise listener_error

    def _dispatch_snapshot_from_settings(
        self,
        agent: RealtimeAgent[Any],
        settings: RealtimeSessionModelSettings,
    ) -> _RealtimeDispatchSnapshot:
        return _RealtimeDispatchSnapshot(
            agent=agent,
            settings=settings.copy(),
            tools=tuple(settings.get("tools", [])),
            handoffs=tuple(
                cast(list[Handoff[Any, RealtimeAgent[Any]]], settings.get("handoffs", []))
            ),
        )

    async def _resolve_dispatch_snapshot(
        self,
        agent: RealtimeAgent[Any],
        dispatch_snapshot: _RealtimeDispatchSnapshot | None,
    ) -> _RealtimeDispatchSnapshot:
        if dispatch_snapshot is not None:
            return dispatch_snapshot

        if (
            self._current_dispatch_snapshot is not None
            and self._current_dispatch_snapshot.agent is agent
        ):
            return self._current_dispatch_snapshot

        tools, handoffs = await gather_with_cancel(
            agent.get_all_tools(self._context_wrapper),
            self._get_handoffs(agent, self._context_wrapper),
        )
        return _RealtimeDispatchSnapshot(agent=agent, tools=tuple(tools), handoffs=tuple(handoffs))

    async def _filter_enabled_dispatch_snapshot(
        self,
        snapshot: _RealtimeDispatchSnapshot,
    ) -> _RealtimeDispatchSnapshot:
        tools, handoffs = await gather_with_cancel(
            filter_enabled_tools(snapshot.tools, self._context_wrapper, snapshot.agent),
            filter_enabled_handoffs(snapshot.handoffs, self._context_wrapper, snapshot.agent),
        )
        return _RealtimeDispatchSnapshot(
            agent=snapshot.agent,
            selections=snapshot.selections,
            tools=tuple(tools),
            handoffs=tuple(cast(list[Handoff[Any, RealtimeAgent[Any]]], handoffs)),
        )

    async def _get_updated_model_settings_from_agent(
        self,
        starting_settings: RealtimeSessionModelSettings | None,
        agent: RealtimeAgent,
    ) -> RealtimeSessionModelSettings:
        # Start with the merged base settings from run and model configuration.
        updated_settings = self._base_model_settings.copy()

        if agent.prompt is not None:
            updated_settings["prompt"] = agent.prompt

        instructions, tools, handoffs = await gather_with_cancel(
            agent.get_system_prompt(self._context_wrapper),
            agent.get_all_tools(self._context_wrapper),
            self._get_handoffs(agent, self._context_wrapper),
        )
        updated_settings["instructions"] = instructions or ""
        updated_settings["tools"] = tools or []
        updated_settings["handoffs"] = handoffs or []

        # Apply starting settings (from model config) next
        if starting_settings:
            await apply_settings_overrides(
                updated_settings, starting_settings, self._context_wrapper, agent
            )
        validate_realtime_tool_names(
            updated_settings.get("tools", []),
            updated_settings.get("handoffs", []),
        )

        disable_tracing = self._run_config.get("tracing_disabled", False)
        if disable_tracing:
            updated_settings["tracing"] = None

        return updated_settings

    @classmethod
    async def _get_handoffs(
        cls, agent: RealtimeAgent[Any], context_wrapper: RunContextWrapper[Any]
    ) -> list[Handoff[Any, RealtimeAgent[Any]]]:
        return await collect_enabled_handoffs(agent, context_wrapper)
