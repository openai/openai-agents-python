"""RunState class for serializing and resuming agent runs with human-in-the-loop support."""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import hashlib
import json
import math
from collections import Counter, deque
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from functools import cache
from typing import TYPE_CHECKING, Annotated, Any, Generic, Literal, cast, get_args
from uuid import uuid4

from openai.types.responses import (
    ResponseComputerToolCall,
    ResponseCustomToolCall,
    ResponseFunctionToolCall,
    ResponseOutputMessage,
    ResponseOutputRefusal,
    ResponseOutputText,
    ResponseReasoningItem,
)
from openai.types.responses.response_input_param import (
    ComputerCallOutput,
    FunctionCallOutput,
    LocalShellCallOutput,
    McpApprovalResponse,
)
from openai.types.responses.response_output_item import (
    LocalShellCall,
    McpApprovalRequest,
    McpListTools,
    Program,
    ProgramOutput,
)
from pydantic import BaseModel, StringConstraints, TypeAdapter, ValidationError
from typing_extensions import NotRequired, TypedDict, TypeVar

from ._run_state_agent_identity import (
    _agent_identity_groups,
    _build_agent_identity_keys_by_id,
    _build_agent_identity_map,
    _build_agent_map,
    _get_ambiguous_agent_ids,
    _HandoffPath,
    _has_ambiguous_agent_owners,
    _has_legacy_hook_identity_ambiguity,
    _has_unsafe_declared_handoffs,
    _iter_agent_graph,
    _model_order_groups,
    _restore_handoff_identities,
    _skill_owner_routes,
    _unresolved_skill_owner,
)
from ._tool_identity import (
    FunctionToolLookupKey,
    MCPOmissions,
    MCPToolBinding,
    NamedToolLookupKey,
    build_function_tool_lookup_map,
    deserialize_function_tool_lookup_key,
    get_function_tool_lookup_key,
    get_function_tool_lookup_key_for_call,
    get_function_tool_lookup_key_for_tool,
    get_function_tool_namespace,
    get_function_tool_qualified_name,
    get_mapping_or_attr,
    get_tool_approval_item_call_id,
    has_mcp_approval_policy,
    serialize_function_tool_lookup_key,
)
from ._tool_invocation import (
    tool_invocation_call_id,
    tool_invocation_identity,
    tool_invocation_identity_and_scope,
    tool_output_identity,
)
from .agent import Agent
from .agent_tool_state import _approval_owner_state, _nested_decision_state
from .exceptions import (
    ModelBehaviorError,
    UserError,
    _detach_source_exception_traceback,
    _HandoffGuardrailConfigError,
    _mark_error_data_redacted,
    _prepare_data_redacted_error,
    _raise_data_redacted_error,
)
from .guardrail import (
    GuardrailFunctionOutput,
    InputGuardrail,
    InputGuardrailResult,
    OutputGuardrail,
    OutputGuardrailResult,
)
from .handoffs import Handoff, handoff as create_handoff
from .items import (
    CompactionItem,
    HandoffCallItem,
    HandoffOutputItem,
    InputItem,
    ItemHelpers,
    MCPApprovalRequestItem,
    MCPApprovalResponseItem,
    MCPListToolsItem,
    MessageOutputItem,
    ModelResponse,
    ProviderItem,
    ReasoningItem,
    RunItem,
    ToolApprovalItem,
    ToolApprovalRawItem,
    ToolCallItem,
    ToolCallOutputItem,
    ToolSearchCallItem,
    ToolSearchOutputItem,
    TResponseInputItem,
    coerce_tool_search_call_raw_item,
    coerce_tool_search_output_raw_item,
)
from .logger import (
    log_model_and_tool_action_warning,
    log_model_and_tool_data_warning,
    logger,
)
from .mcp.util import _get_tool_approval_policy
from .models._persistent_reasoning import is_replay_output, is_timing_input, restore_output
from .models.fake_id import FAKE_RESPONSES_ID, normalize_response_id
from .run_context import RunContextWrapper, _ApprovalRecord, _FunctionToolApprovalKey
from .run_internal.items import (
    NestedHistoryOwnedItemRef,
    ReasoningItemIdPolicy,
    digest_input_item,
    ensure_nested_history_run_item_occurrence_key,
    nested_history_run_item_occurrence_key,
    reasoning_item_ids,
    run_item_to_input_item,
)
from .run_internal.run_cancellation import _record_retained_history
from .run_internal.tool_caller import (
    ensure_programmatic_tool_call_parent,
    ensure_tool_caller_allowed,
)
from .tool import (
    ApplyPatchTool,
    ComputerTool,
    CustomTool,
    FunctionTool,
    HostedMCPTool,
    LocalShellTool,
    ProgrammaticToolCallingTool,
    ShellTool,
    ToolCaller,
    ToolOrigin,
    ToolOriginType,
)
from .tool_guardrails import (
    AllowBehavior,
    RaiseExceptionBehavior,
    RejectContentBehavior,
    ToolGuardrailFunctionOutput,
    ToolInputGuardrail,
    ToolInputGuardrailResult,
    ToolOutputGuardrail,
    ToolOutputGuardrailResult,
)
from .tracing.traces import Trace, TraceState
from .usage import deserialize_usage, serialize_usage
from .util._json import _to_dump_compatible

if TYPE_CHECKING:
    from .guardrail import InputGuardrailResult, OutputGuardrailResult
    from .items import ModelResponse, RunItem
    from .run_context import _ToolInvocationRecord
    from .run_internal.run_steps import (
        NextStepInterruption,
        NextStepRunAgain,
        ProcessedResponse,
        ToolRunFunction,
    )

TContext = TypeVar("TContext", default=Any)
TAgent = TypeVar("TAgent", bound="Agent[Any]", default="Agent[Any]")
TAction = TypeVar("TAction")
ContextOverride = Mapping[str, Any] | RunContextWrapper[Any]
ContextSerializer = Callable[[Any], Mapping[str, Any]]
ContextDeserializer = Callable[[Mapping[str, Any]], Any]
RunStateValidationError = UserError | ValueError
RunStateValidationErrorType = type[UserError] | type[ValueError]
RunStateValidationErrorFactory = Callable[
    [str, RunStateValidationErrorType], RunStateValidationError
]


class _UnresolvedComponentOwner(UserError):
    """An enclosing checkpoint must preserve this refusal even in best-effort mode."""


class _HeldCurrentResponse(TypedDict):
    """The current logical turn's suffix within an ordered withheld batch."""

    turn: int
    start: int


class _SessionCompactionModelExchange(TypedDict):
    """Digests of one successful model exchange and its resolved replay policy."""

    item_digests: list[str]
    reasoning_item_id_policy: Literal["preserve", "omit"] | None


class _PendingSessionWrite(TypedDict):
    """One canonical resumed-output append awaiting acknowledgement.

    ``held`` marks a batch the interruption park withheld because the agent's output
    guardrails had not approved the turn yet. A held batch was never offered to the
    Session, so ``before`` stays ``None`` until a gate-legal exit starts settling it;
    from that point it is an ordinary pending write and the digest reconciliation
    recovers a half-acknowledged append. Absent or ``False`` keeps the released
    meaning: an append already approved for eager settlement on resume entry.

    ``response_id`` records the model response the withheld batch belongs to, and
    ``store`` the store setting that response was produced under, so the settle runs
    the same compaction bookkeeping the ordinary persistence path would have run for
    it instead of appending behind its back.

    ``reasoning_item_id_policy`` records how the batch's items were converted, so a
    detached re-park folds new items under the same conversion: a Conversations-origin
    batch preserves server reasoning ids even when the resuming run's own policy would
    omit them, and an id stripped at registration cannot be restored at the settle.

    ``current_response`` identifies the suffix owned by the current logical turn.
    Filtering or reconstructing that response must not alter earlier held history.
    The boundary survives rejected approvals and serialized retries.
    """

    session_id: str
    items: list[TResponseInputItem]
    before: list[str] | None
    persisted_count: int
    held: NotRequired[bool]
    # Once acknowledged, only compaction remains; its replacement can change the history.
    append_acknowledged: NotRequired[bool]
    # Pin the predecessor until acknowledgement, then the appended row across all branches.
    compaction_tail_id: NotRequired[int]
    compaction_model_exchange: NotRequired[_SessionCompactionModelExchange]
    # Compaction inputs for the batch this checkpoint is settling, so a later, separate
    # resume_pending_session_write() call (not the original save_result_to_session() call)
    # can still apply the same post-write Responses compaction decision. Optional so a
    # RunState serialized before these fields existed degrades to "skip compaction" on
    # read instead of raising KeyError.
    response_id: NotRequired[str | None]
    store: NotRequired[bool | None]
    has_local_tool_outputs: NotRequired[bool]
    reasoning_item_id_policy: NotRequired[ReasoningItemIdPolicy | None]
    current_response: NotRequired[_HeldCurrentResponse]


def _default_run_state_validation_error(
    message: str,
    error_type: RunStateValidationErrorType,
) -> RunStateValidationError:
    return error_type(message)


def _uses_local_mcp_approval(agent: Agent[Any]) -> bool:
    return _get_tool_approval_policy(agent) is not False or any(
        isinstance(tool, FunctionTool) and has_mcp_approval_policy(tool._mcp_tool_binding)
        for tool in agent.tools
    )


# RunState schema policy.
# 1. Keep schema versions shipped in releases readable.
# 2. Unreleased schema versions may be renumbered or squashed before release when their
#    intermediate snapshots are intentionally unsupported.
# 3. Use the oldest supported writer that preserves this run and its nested runs.
# 4. Forward compatibility is intentionally fail-fast (older SDKs reject newer or unsupported
#    versions).
# The released 1.0 alpha line already reads 1.23 and 1.24 with different meanings.
CURRENT_SCHEMA_VERSION = "1.26"
MCP_APPROVAL_SCHEMA_VERSION = "1.27"
RESPONSE_METADATA_SCHEMA_VERSION = "1.28"
PROVIDER_ITEMS_SCHEMA_VERSION = "1.29"
SKILL_CATALOG_SCHEMA_VERSION = "1.30"
RENEWAL_SCHEMA_VERSION = "1.31"
_AMBIGUOUS_AGENT_OWNERS = (
    "RunState cannot distinguish same-name agents with hooks, skills, or ambiguous model "
    "defaults. Use unique agent names before starting a persistable run."
)
_AMBIGUOUS_HANDOFF_DESTINATION = (
    "Cannot resume an ambiguous handoff destination. "
    "Use unique agent names before starting a persistable run."
)
_AMBIGUOUS_DECLARED_HANDOFF = (
    "Cannot identify the owner of an interrupted run with declared handoff targets. "
    "Use unique names for newly reachable agents and preserve existing agent IDs."
)
_AMBIGUOUS_MCP_REJECTION = (
    "Cannot preserve a local MCP rejection for indistinguishable agents. "
    "Use unique agent names before starting a persistable run."
)
_INVALID_SIBLING_STORAGE = "Invalid sandbox checkpoint storage."
_MISSING_HOSTED_MCP_SERVER = (
    "Cannot restore a pending hosted MCP approval. "
    "Provide a HostedMCPTool with the original server_label."
)
_PROGRAMMATIC_TOOL_CALLING_MIN_SCHEMA_VERSION = "1.13"
_HOSTED_MCP_APPROVALS_MIN_SCHEMA_VERSION = "1.14"
_CURRENT_RESPONSE_OWNERSHIP_MIN_SCHEMA_VERSION = "1.17"
_PENDING_WRITE_COMPACTION_MIN_SCHEMA_VERSION = "1.18"
_HELD_PENDING_SESSION_WRITE_MIN_SCHEMA_VERSION = "1.19"
_TOOL_OUTPUT_GUARDRAIL_BOUNDARY_MIN_SCHEMA_VERSION = "1.20"
# Keep this mapping in chronological order. Every schema bump must add a one-line summary here.
SCHEMA_VERSION_SUMMARIES: dict[str, str] = {
    "1.0": "Initial RunState snapshot format for HITL pause/resume flows.",
    "1.1": "Same payload as 1.0, but introduces explicit backward-read support policy.",
    "1.2": "Persists reasoning_item_id_policy for resumed and streamed follow-up turns.",
    "1.3": "Updates resumed trace semantics to reattach traces without duplicate starts.",
    "1.4": "Stores request_id alongside each serialized model response.",
    "1.5": "Renumbered unreleased baseline for tool-search snapshots and richer tool metadata.",
    "1.6": "Persists explicit approval rejection messages across resume flows.",
    "1.7": (
        "Persists duplicate-name agent identities across agent-owned state "
        "and sandbox resume state."
    ),
    "1.8": "Persists SDK-generated prompt cache keys across resume flows.",
    "1.9": "Persists pending custom tool calls and tool origin metadata across resume flows.",
    "1.10": "Allows serialized RunState snapshots to disable max_turns with null.",
    "1.11": "Persists SDK-only custom data on tool output items across resume flows.",
    "1.12": "Persists input cache-write token usage across resume flows.",
    "1.13": (
        "Persists programmatic tool calling and nested handoff history ownership across resume "
        "flows."
    ),
    "1.14": "Scopes hosted MCP approvals and restored requests by server label.",
    "1.15": (
        "Persists canonical tool invocation identity plus sanitized mount authority and trusted "
        "rebind metadata, durable pending input, and resumable next-model-call state."
    ),
    "1.16": (
        "Persists Docker network-isolation state and lets an exact call approval decision "
        "override a sticky decision for the same tool."
    ),
    "1.17": (
        "Persists Docker container labels and current-response generated-item ownership across "
        "resume flows, including pending resumed Session writes and terminal-unrecoverable runs."
    ),
    "1.18": (
        "Binds restored local MCP calls to their configured server and original tool name, "
        "preserves independent apply_patch approval scopes, and binds function-tool approval "
        "decisions to their owning agent, and retains compaction metadata for pending "
        "Session writes, including acknowledgement and model-exchange evidence for "
        "compaction retry, and records named Vercel sandboxes alongside exact execution IDs."
    ),
    "1.19": (
        "Persists the interrupted turn's withheld Session write as a held pending write, "
        "with the conversion policy its items were registered under and the current-response "
        "boundary, so an approval resume can settle it under the output-guardrail gate."
    ),
    "1.20": (
        "Persists the pending tool output guardrail result boundary so a resumed run withholds "
        "current-response diagnostics until its terminal guardrails complete."
    ),
    "1.21": "Makes duplicate-agent identity independent of mutable hook instance state.",
    "1.22": "Records current-response ownership for approvals propagated from nested agent tools.",
    "1.25": "Requires the handoff input guardrail opt-in again when resuming a protected run.",
    "1.26": "Preserves exact tool decisions independently of the default for undecided calls.",
    "1.27": "Requires local MCP approval policies and binds calls to discovered tool definitions.",
    "1.28": "Records MCP omissions, accepted tool results and pending compaction row IDs.",
    "1.29": "Saves provider items, effort, checkpoints, turn decisions and unpublished approvals.",
    "1.30": "Binds versioned and same-name skill owners to their original catalog.",
    "1.31": "Preserves deadline renewals, session reasoning IDs, and shared sibling sandbox forks.",
}
SUPPORTED_SCHEMA_VERSIONS = frozenset(SCHEMA_VERSION_SUMMARIES)

if CURRENT_SCHEMA_VERSION not in SCHEMA_VERSION_SUMMARIES:
    raise AssertionError(
        "CURRENT_SCHEMA_VERSION must have a matching entry in SCHEMA_VERSION_SUMMARIES."
    )

_missing_schema_version_summaries = [
    version for version, summary in SCHEMA_VERSION_SUMMARIES.items() if not summary.strip()
]
if _missing_schema_version_summaries:
    raise AssertionError(
        "Every supported RunState schema version must have a non-empty summary. "
        f"Missing summaries: {', '.join(_missing_schema_version_summaries)}"
    )


class _LocalShellCallOutputPayload(TypedDict):
    """SDK-produced local-shell output shape stored in released RunState snapshots."""

    type: Literal["local_shell_call_output"]
    call_id: Annotated[str, StringConstraints(strict=True, min_length=1)]
    output: Annotated[str, StringConstraints(strict=True)]


_FUNCTION_OUTPUT_ADAPTER: TypeAdapter[FunctionCallOutput] = TypeAdapter(FunctionCallOutput)
_COMPUTER_OUTPUT_ADAPTER: TypeAdapter[ComputerCallOutput] = TypeAdapter(ComputerCallOutput)
_LOCAL_SHELL_OUTPUT_ADAPTER: TypeAdapter[_LocalShellCallOutputPayload] = TypeAdapter(
    _LocalShellCallOutputPayload
)
_TOOL_CALL_OUTPUT_UNION_ADAPTER: TypeAdapter[
    FunctionCallOutput | ComputerCallOutput | LocalShellCallOutput
] = TypeAdapter(FunctionCallOutput | ComputerCallOutput | LocalShellCallOutput)
_MCP_APPROVAL_RESPONSE_ADAPTER: TypeAdapter[McpApprovalResponse] = TypeAdapter(McpApprovalResponse)
_LOCAL_SHELL_CALL_ADAPTER: TypeAdapter[LocalShellCall] = TypeAdapter(LocalShellCall)
_TOOL_APPROVAL_MODEL_TYPES: tuple[type[BaseModel], ...] = tuple(
    raw_item_type
    for raw_item_type in get_args(ToolApprovalRawItem)
    if isinstance(raw_item_type, type) and issubclass(raw_item_type, BaseModel)
)
_TOOL_APPROVAL_MODEL_ADAPTERS: tuple[tuple[type[BaseModel], TypeAdapter[Any]], ...] = tuple(
    (model_type, TypeAdapter(model_type)) for model_type in _TOOL_APPROVAL_MODEL_TYPES
)
_UNSAFE_PYDANTIC_SUBTYPE_HOOKS = frozenset({"__getattr__", "__getattribute__"})
_PYDANTIC_PUBLIC_COPY_INSTANCE_ATTRIBUTES = frozenset(
    {"__dict__", "__pydantic_extra__", "__pydantic_fields_set__"}
)
_MISSING_CONTEXT_SENTINEL = object()
_ALLOWED_MISSING_MESSAGE_FIELDS = frozenset({"status"})


@cache
def _response_input_adapter() -> TypeAdapter[TResponseInputItem]:
    """Build the large input union only when restoring a handoff or compaction item."""
    return TypeAdapter(TResponseInputItem)


def _deserialize_tool_origin(data: Any) -> ToolOrigin | None:
    """Best-effort deserialization for optional tool origin metadata."""
    return ToolOrigin.from_json_dict(data)


def _static_type_mro(value: Any) -> tuple[type[Any], ...]:
    """Return an instance's real MRO without consulting instance attributes."""
    return cast(tuple[type[Any], ...], type.__getattribute__(type(value), "__mro__"))


def _declared_model_type_from_annotation(
    annotation: Any,
    value_mro: tuple[type[Any], ...],
) -> type[BaseModel] | None:
    """Resolve a nested model from trusted Pydantic field annotation identities."""
    pending = [annotation]
    visited: set[int] = set()
    while pending:
        candidate = pending.pop()
        candidate_id = id(candidate)
        if candidate_id in visited:
            continue
        visited.add(candidate_id)
        if isinstance(candidate, type):
            candidate_mro = type.__getattribute__(candidate, "__mro__")
            if BaseModel in candidate_mro and candidate in value_mro:
                return cast(type[BaseModel], candidate)
        pending.extend(get_args(candidate))
    return None


def _copy_json_compatible_value(value: Any, active_container_ids: set[int]) -> Any:
    """Copy bounded JSON-shaped data without invoking container or model hooks."""
    if value is None or type(value) is bool:
        return value
    value_mro = _static_type_mro(value)
    if str in value_mro:
        return str.__str__(value)
    if int in value_mro:
        return int.__int__(value)
    if float in value_mro:
        copied_float = float.__float__(value)
        if not math.isfinite(copied_float):
            raise TypeError("Non-finite number in tool approval payload")
        return copied_float
    value_id = id(value)
    if value_id in active_container_ids:
        raise TypeError("Cyclic tool approval payload")
    if dict in value_mro:
        active_container_ids.add(value_id)
        try:
            copied_dict: dict[str, Any] = {}
            for key, item in dict.items(value):
                if str not in _static_type_mro(key):
                    raise TypeError("Non-string key in tool approval payload")
                normalized_key = str.__str__(key)
                if normalized_key in copied_dict:
                    raise TypeError("Colliding key in tool approval payload")
                copied_dict[normalized_key] = _copy_json_compatible_value(
                    item,
                    active_container_ids,
                )
            return copied_dict
        finally:
            active_container_ids.remove(value_id)
    if list in value_mro:
        active_container_ids.add(value_id)
        try:
            return [
                _copy_json_compatible_value(item, active_container_ids)
                for item in list.__iter__(value)
            ]
        finally:
            active_container_ids.remove(value_id)
    if tuple in value_mro:
        active_container_ids.add(value_id)
        try:
            return [
                _copy_json_compatible_value(item, active_container_ids)
                for item in tuple.__iter__(value)
            ]
        finally:
            active_container_ids.remove(value_id)
    raise TypeError("Unsupported value in tool approval payload")


def _copy_pydantic_value(
    value: Any,
    active_container_ids: set[int],
    *,
    allow_models: bool,
    declared_model_type: type[BaseModel] | None = None,
    declared_annotation: Any = None,
) -> Any:
    """Copy a Pydantic value before public serialization can traverse untrusted data."""
    if value is None or type(value) is bool:
        return value
    value_mro = _static_type_mro(value)
    if str in value_mro:
        return str.__str__(value)
    if int in value_mro:
        return int.__int__(value)
    if float in value_mro:
        copied_float = float.__float__(value)
        if not math.isfinite(copied_float):
            raise TypeError("Non-finite number in tool approval payload")
        return copied_float

    value_id = id(value)
    if value_id in active_container_ids:
        raise TypeError("Cyclic tool approval payload")

    if BaseModel in value_mro:
        if not allow_models:
            raise TypeError("Unsupported model in tool approval metadata")
        if declared_model_type is None:
            declared_model_type = _declared_model_type_from_annotation(
                declared_annotation,
                value_mro,
            )
        if declared_model_type is None or declared_model_type not in value_mro:
            raise TypeError("Unsupported model in tool approval payload")
        trusted_model_mro = frozenset(type.__getattribute__(declared_model_type, "__mro__"))
        for subtype in value_mro:
            if subtype in trusted_model_mro:
                continue
            subtype_namespace = type.__getattribute__(subtype, "__dict__")
            if _UNSAFE_PYDANTIC_SUBTYPE_HOOKS & subtype_namespace.keys():
                raise TypeError("Unsupported model hooks in tool approval payload")
        for attribute_name in _PYDANTIC_PUBLIC_COPY_INSTANCE_ATTRIBUTES:
            for attribute_owner in value_mro:
                owner_namespace = type.__getattribute__(attribute_owner, "__dict__")
                if attribute_name not in owner_namespace:
                    continue
                if attribute_owner not in trusted_model_mro:
                    raise TypeError("Unsupported model storage hooks in tool approval payload")
                break
        active_container_ids.add(value_id)
        try:
            declared_fields = declared_model_type.model_fields
            model_storage = object.__getattribute__(value, "__dict__")
            if type(model_storage) is not dict:
                raise TypeError("Unsupported tool approval model storage")
            model_extra = BaseModel.model_extra.__get__(value, BaseModel)
            copied_extra: dict[str, Any] = {}
            if model_extra is not None:
                if type(model_extra) is not dict:
                    raise TypeError("Unsupported tool approval model extras")
                seen_extra_names = set(declared_fields)
                for extra_name, extra_value in dict.items(model_extra):
                    if str not in _static_type_mro(extra_name):
                        raise TypeError("Non-string key in tool approval model extras")
                    normalized_name = str.__str__(extra_name)
                    if normalized_name in seen_extra_names:
                        raise TypeError("Colliding key in tool approval model extras")
                    seen_extra_names.add(normalized_name)
                    copied_extra[normalized_name] = _copy_pydantic_value(
                        extra_value,
                        active_container_ids,
                        allow_models=False,
                    )

            copied_fields: dict[str, Any] = {}
            for field_name, field_value in dict.items(model_storage):
                if str not in _static_type_mro(field_name):
                    raise TypeError("Non-string field name in tool approval payload")
                normalized_field_name = str.__str__(field_name)
                if normalized_field_name not in declared_fields:
                    continue
                if normalized_field_name in copied_fields:
                    raise TypeError("Colliding field name in tool approval payload")
                copied_fields[normalized_field_name] = _copy_pydantic_value(
                    field_value,
                    active_container_ids,
                    allow_models=True,
                    declared_annotation=declared_fields[normalized_field_name].annotation,
                )

            source_fields_set = BaseModel.model_fields_set.__get__(value, BaseModel)
            if type(source_fields_set) is not set:
                raise TypeError("Unsupported tool approval model fields set")
            copied_fields_set: set[str] = set()
            allowed_fields_set = set(declared_fields) | set(copied_extra)
            for field_name in set.__iter__(source_fields_set):
                if str not in _static_type_mro(field_name):
                    raise TypeError("Non-string field name in tool approval fields set")
                normalized_field_name = str.__str__(field_name)
                if normalized_field_name in copied_fields_set:
                    raise TypeError("Colliding field name in tool approval fields set")
                if normalized_field_name in allowed_fields_set:
                    copied_fields_set.add(normalized_field_name)

            # The OpenAI override expects wire aliases; these copied keys are field names.
            copied_model = cast(Any, BaseModel.model_construct).__func__(
                declared_model_type,
                _fields_set=set(copied_fields_set),
                **copied_fields,
                **copied_extra,
            )
            constructed_fields_set = BaseModel.model_fields_set.__get__(
                copied_model,
                BaseModel,
            )
            set.clear(constructed_fields_set)
            set.update(constructed_fields_set, copied_fields_set)
            return copied_model
        finally:
            active_container_ids.remove(value_id)

    if dict in value_mro:
        active_container_ids.add(value_id)
        try:
            copied_dict: dict[str, Any] = {}
            seen_names: set[str] = set()
            for key, item in dict.items(value):
                if str not in _static_type_mro(key):
                    raise TypeError("Non-string key in tool approval payload")
                normalized_key = str.__str__(key)
                if normalized_key in seen_names:
                    raise TypeError("Colliding key in tool approval payload")
                seen_names.add(normalized_key)
                copied_dict[normalized_key] = _copy_pydantic_value(
                    item,
                    active_container_ids,
                    allow_models=allow_models,
                    declared_annotation=declared_annotation,
                )
            return copied_dict
        finally:
            active_container_ids.remove(value_id)

    if list in value_mro:
        active_container_ids.add(value_id)
        try:
            return [
                _copy_pydantic_value(
                    item,
                    active_container_ids,
                    allow_models=allow_models,
                    declared_annotation=declared_annotation,
                )
                for item in list.__iter__(value)
            ]
        finally:
            active_container_ids.remove(value_id)

    if tuple in value_mro:
        active_container_ids.add(value_id)
        try:
            return [
                _copy_pydantic_value(
                    item,
                    active_container_ids,
                    allow_models=allow_models,
                    declared_annotation=declared_annotation,
                )
                for item in tuple.__iter__(value)
            ]
        finally:
            active_container_ids.remove(value_id)

    raise TypeError("Unsupported value in tool approval payload")


def _merge_realized_declared_values(
    explicit: Any,
    realized: Any,
    baseline: Any,
) -> Any:
    """Keep realized declared values that differ from base-model defaults."""
    if type(explicit) is dict and type(realized) is dict and type(baseline) is dict:
        merged = dict(explicit)
        for key, realized_value in dict.items(realized):
            if key not in baseline:
                continue
            baseline_value = baseline[key]
            if key in explicit:
                merged[key] = _merge_realized_declared_values(
                    explicit[key],
                    realized_value,
                    baseline_value,
                )
            elif realized_value != baseline_value:
                merged[key] = realized_value
        return merged
    if (
        type(explicit) is list
        and type(realized) is list
        and type(baseline) is list
        and len(explicit) == len(realized) == len(baseline)
    ):
        return [
            _merge_realized_declared_values(explicit_item, realized_item, baseline_item)
            for explicit_item, realized_item, baseline_item in zip(
                explicit,
                realized,
                baseline,
                strict=True,
            )
        ]
    return realized if realized != baseline else explicit


def _validate_declared_payload(
    model_adapter: TypeAdapter[Any],
    explicit: dict[str, Any],
    realized: dict[str, Any],
) -> Any:
    """Validate a declared payload after filling only missing required values."""
    while True:
        try:
            # Approval snapshots are dumped with Python field names, including aliased fields.
            return model_adapter.validate_python(explicit, by_name=True)
        except ValidationError as error:
            filled_missing_value = False
            for detail in error.errors(
                include_url=False,
                include_context=False,
                include_input=False,
            ):
                if detail.get("type") != "missing":
                    continue
                location = detail.get("loc")
                if not isinstance(location, tuple) or not location:
                    continue
                explicit_parent: Any = explicit
                realized_parent: Any = realized
                for part in location[:-1]:
                    if (
                        type(part) is str
                        and type(explicit_parent) is dict
                        and type(realized_parent) is dict
                        and part in explicit_parent
                        and part in realized_parent
                    ):
                        explicit_parent = explicit_parent[part]
                        realized_parent = realized_parent[part]
                    elif (
                        type(part) is int
                        and type(explicit_parent) is list
                        and type(realized_parent) is list
                        and 0 <= part < len(explicit_parent)
                        and part < len(realized_parent)
                    ):
                        explicit_parent = explicit_parent[part]
                        realized_parent = realized_parent[part]
                    else:
                        break
                else:
                    missing_part = location[-1]
                    if (
                        type(missing_part) is str
                        and type(explicit_parent) is dict
                        and type(realized_parent) is dict
                        and missing_part not in explicit_parent
                        and missing_part in realized_parent
                    ):
                        explicit_parent[missing_part] = realized_parent[missing_part]
                        filled_missing_value = True
            if not filled_missing_value:
                raise


def _restore_pydantic_fields_set(value: Any, source: Any) -> None:
    """Restore declared field-set semantics after public Pydantic validation."""
    value_mro = _static_type_mro(value)
    source_mro = _static_type_mro(source)
    if BaseModel in value_mro and BaseModel in source_mro:
        value_fields_set = BaseModel.model_fields_set.__get__(value, BaseModel)
        source_fields_set = BaseModel.model_fields_set.__get__(source, BaseModel)
        set.clear(value_fields_set)
        set.update(value_fields_set, source_fields_set)

        source_values: dict[str, Any] = {}
        for field_name, field_value in BaseModel.__iter__(source):
            if str in _static_type_mro(field_name):
                source_values[str.__str__(field_name)] = field_value
        for field_name, field_value in BaseModel.__iter__(value):
            if str not in _static_type_mro(field_name):
                continue
            source_value = source_values.get(str.__str__(field_name), _MISSING_CONTEXT_SENTINEL)
            if source_value is not _MISSING_CONTEXT_SENTINEL:
                _restore_pydantic_fields_set(field_value, source_value)
        return

    if list in value_mro and list in source_mro:
        for item, source_item in zip(
            list.__iter__(value),
            list.__iter__(source),
            strict=False,
        ):
            _restore_pydantic_fields_set(item, source_item)
        return

    if tuple in value_mro and tuple in source_mro:
        for item, source_item in zip(
            tuple.__iter__(value),
            tuple.__iter__(source),
            strict=False,
        ):
            _restore_pydantic_fields_set(item, source_item)
        return

    if dict in value_mro and dict in source_mro:
        for key, item in dict.items(value):
            if str not in _static_type_mro(key):
                continue
            source_item = dict.get(
                source,
                str.__str__(key),
                _MISSING_CONTEXT_SENTINEL,
            )
            if source_item is not _MISSING_CONTEXT_SENTINEL:
                _restore_pydantic_fields_set(item, source_item)


def _copy_tool_approval_raw_item(raw_item: Any) -> Any:
    """Copy a supported approval raw item through public Pydantic APIs."""
    active_container_ids: set[int] = set()
    raw_item_mro = _static_type_mro(raw_item)
    for model_type, model_adapter in _TOOL_APPROVAL_MODEL_ADAPTERS:
        if model_type not in raw_item_mro:
            continue
        copied_raw_item = _copy_pydantic_value(
            raw_item,
            active_container_ids,
            allow_models=True,
            declared_model_type=model_type,
        )
        explicit = model_adapter.dump_python(
            copied_raw_item,
            mode="json",
            round_trip=True,
            exclude_unset=True,
            warnings="error",
            serialize_as_any=False,
            by_alias=False,
        )
        copied_explicit = _copy_json_compatible_value(explicit, active_container_ids)
        if type(copied_explicit) is not dict:
            raise TypeError("Unsupported serialized tool approval payload")
        realized = model_adapter.dump_python(
            copied_raw_item,
            mode="json",
            round_trip=True,
            exclude_unset=False,
            warnings="error",
            serialize_as_any=False,
            by_alias=False,
        )
        copied_realized = _copy_json_compatible_value(realized, active_container_ids)
        if type(copied_realized) is not dict:
            raise TypeError("Unsupported serialized tool approval payload")
        baseline_model = _validate_declared_payload(
            model_adapter,
            copied_explicit,
            copied_realized,
        )
        baseline = model_adapter.dump_python(
            baseline_model,
            mode="json",
            round_trip=True,
            exclude_unset=False,
            warnings="error",
            serialize_as_any=False,
            by_alias=False,
        )
        copied_baseline = _copy_json_compatible_value(baseline, active_container_ids)
        merged = _merge_realized_declared_values(
            copied_explicit,
            copied_realized,
            copied_baseline,
        )
        validated_model = model_adapter.validate_python(merged, by_name=True)
        _restore_pydantic_fields_set(validated_model, copied_raw_item)
        return validated_model
    if dict in raw_item_mro:
        return _copy_json_compatible_value(raw_item, active_container_ids)
    raise TypeError("Unsupported tool approval raw item")


def _tool_results_may_end_run(
    agent: Agent[Any],
    functions: Sequence[ToolRunFunction],
    interruptions: Sequence[ToolApprovalItem] = (),
) -> bool:
    behavior = agent.tool_use_behavior
    if not isinstance(behavior, dict):
        return behavior == "stop_on_first_tool" or callable(behavior)

    # Completed siblings also participate in the resumed turn's final-output decision.
    stop_names = set(behavior.get("stop_at_tool_names", []))
    return any(
        item.tool_name in stop_names for item in interruptions if item.tool_name is not None
    ) or any(
        run.function_tool.name in stop_names or run.function_tool.qualified_name in stop_names
        for run in functions
    )


@dataclass(frozen=True)
class _NestedApprovalOwner:
    """Identify a leaf approval and its immediate child publisher."""

    state: RunState[Any, Agent[Any]]
    item: ToolApprovalItem
    child_result: object
    enclosing_call_id: str


@dataclass
class RunState(Generic[TContext, TAgent]):
    """Serializable snapshot of an agent run, including context, usage, and interruptions.

    ``RunState`` is the durable pause/resume boundary for human-in-the-loop flows. It stores
    enough information to continue an interrupted run, including model responses, generated
    items, approval state, and optional server-managed conversation identifiers.

    Saves use schema 1.26 by default. Local MCP approval policies require at least 1.27.
    Strict MCP argument omissions, tool delivery records and pending compaction row IDs
    require at least 1.28. Without delivery records, older snapshots can resend hosted
    MCP approvals or status-only patch results. Provider items, saved effort updates,
    checkpoints, turn decisions and approvals awaiting their first Session save require 1.29.
    Pinned skill catalogs require schema 1.30.
    Deadline renewals, session reasoning IDs and shared sibling sandbox forks require 1.31.
    Use a worker that supports the highest version needed by this run or any nested run.
    Restoring a pending local MCP approval requires a fresh decision. Use unique agent
    names so that the SDK can preserve rejections across restoration.
    This SDK also reads schemas 1.0 through 1.22 and 1.25. It does not read the preview
    schemas 1.23 and 1.24.

    Older SDKs such as 0.26.1 cannot read 1.26. Before the first 1.26 save, drain workers
    that cannot read it or route 1.26 snapshots to compatible workers. Keep compatible
    workers available for pending snapshots, even during a rollback.

    A failed Session append after resumed tool work that continues to another model call remains
    pending across serialization.
    Resume with the original Session backend and session ID, with exclusive access to that history.
    Runner reconciles the exact pending batch before the next model call without rerunning the tool.
    Changed or ambiguous history requires application repair. Independently restored snapshots must
    not be resumed concurrently against the same Session.

    Context serialization is intentionally conservative:

    - Mapping contexts round-trip directly.
    - Custom contexts may require a serializer and deserializer.
    - When no safe serializer is available, the snapshot is still written but emits warnings and
      records metadata describing what is required to rebuild the original context type.
    """

    _current_turn: int = 0
    """Current turn number in the conversation."""

    _current_agent: TAgent | None = None
    """The agent currently handling the conversation."""

    _starting_agent: TAgent | None = field(default=None, repr=False)
    """The root agent used to derive stable duplicate-name identities during resume."""

    _original_input: str | list[Any] = field(default_factory=list)
    """Original user input prior to any processing."""

    _model_responses: list[ModelResponse] = field(default_factory=list)
    """Responses from the model so far."""

    _context: RunContextWrapper[TContext] | None = None
    """Run context tracking approvals, usage, and other metadata."""

    _generated_items: list[RunItem] = field(default_factory=list)
    """Items used to build model input when resuming; may be filtered by handoffs."""

    _session_items: list[RunItem] = field(default_factory=list)
    """Full, unfiltered run items for session history."""

    _pending_input: list[TResponseInputItem] = field(default_factory=list)
    """Input staged for admission immediately before the next resumed model call."""

    _nested_history_owned_session_item_refs: list[NestedHistoryOwnedItemRef] = field(
        default_factory=list
    )
    """Session-item occurrences also present verbatim in SDK-default nested input history."""

    _max_turns: int | None = 10
    """Maximum allowed turns before forcing termination, or ``None`` for no limit."""

    _conversation_id: str | None = None
    """Conversation identifier for server-managed conversation tracking."""

    _previous_response_id: str | None = None
    """Response identifier of the last server-managed response."""

    _auto_previous_response_id: bool = False
    """Whether the previous response id should be automatically tracked."""

    _generated_prompt_cache_key: str | None = None
    """SDK-generated prompt cache key to preserve across resume flows."""

    _session_reasoning_item_ids: frozenset[str] = frozenset()
    """Reasoning IDs inherited from client-managed session history."""

    _reasoning_item_id_policy: Literal["preserve", "omit"] | None = None
    """How reasoning item IDs are represented in next-turn model input."""

    _input_guardrail_results: list[InputGuardrailResult] = field(default_factory=list)
    """Results from input guardrails applied to the run."""

    _output_guardrail_results: list[OutputGuardrailResult] = field(default_factory=list)
    """Results from output guardrails applied to the run."""

    _tool_input_guardrail_results: list[ToolInputGuardrailResult] = field(default_factory=list)
    """Results from tool input guardrails applied during the run."""

    _tool_output_guardrail_results: list[ToolOutputGuardrailResult] = field(default_factory=list)
    """Results from tool output guardrails applied during the run."""

    _current_step: NextStepInterruption | NextStepRunAgain | None = None
    """Current resumable step, or ``None`` when the state is terminal."""

    _last_processed_response: ProcessedResponse | None = None
    """The last processed model response. This is needed for resuming from interruptions."""

    _generated_items_last_processed_marker: str | None = field(default=None, repr=False)
    """Tracks whether _generated_items already include the current last_processed_response."""

    _current_turn_persisted_item_count: int = 0
    """Tracks how many items from this turn were already written to the session."""

    _tool_use_tracker_snapshot: dict[str, list[str]] = field(default_factory=dict)
    """Serialized snapshot of the AgentToolUseTracker (agent name -> tools used)."""

    _trace_state: TraceState | None = field(default=None, repr=False)
    """Serialized trace metadata for resuming tracing context."""

    _agent_tool_state_scope_id: str | None = field(default=None, repr=False)
    """Private scope id used to isolate agent-tool pending state per RunState instance."""

    _sandbox: dict[str, Any] | None = field(default=None, repr=False)
    """Serialized sandbox resume payload for sandbox-aware runs."""

    _schema_version: str = field(default=CURRENT_SCHEMA_VERSION, repr=False)
    """Schema version the snapshot was loaded from for schema-gated resume compatibility."""

    # A live resume must not publish a summary after the run lost its history.
    # This process-local observation is not part of the serialized checkpoint.
    _session_history_stale: bool = field(default=False, init=False, repr=False, compare=False)
    _pending_session_write: _PendingSessionWrite | None = field(default=None, repr=False)
    """Canonical Session append that must settle before another model call."""

    _session_write_in_progress: bool = field(default=False, repr=False)
    """Live ownership guard; independent serialized copies require caller serialization."""

    _requires_handoff_input_guardrails: bool = field(default=False, repr=False)
    """The caller must supply the handoff guardrail opt-in again on resume."""

    # A snapshot taken before the destination has passed its check cannot skip it on resume.
    _handoff_guardrails_pending: bool = field(default=False, repr=False)

    _terminal_unrecoverable: bool = field(default=False, repr=False)
    """Set once a final output, its guardrails, and its terminal hooks have all completed.

    It closes the state for the window where the run owns an accepted result that no resume can
    reproduce, and it is cleared only once that turn is fully persisted.
    """

    def __init__(
        self,
        context: RunContextWrapper[TContext],
        original_input: str | list[Any],
        starting_agent: TAgent,
        max_turns: int | None = 10,
        *,
        conversation_id: str | None = None,
        previous_response_id: str | None = None,
        auto_previous_response_id: bool = False,
    ):
        """Initialize a new RunState."""
        self._context = context
        self._original_input = _clone_original_input(original_input)
        self._starting_agent = starting_agent
        self._current_agent = starting_agent
        self._max_turns = max_turns
        self._conversation_id = conversation_id
        self._previous_response_id = previous_response_id
        self._auto_previous_response_id = auto_previous_response_id
        self._generated_prompt_cache_key = None
        self._reasoning_item_id_policy = None
        self._model_responses = []
        self._generated_items = []
        self._session_items = []
        self._pending_input = []
        self._nested_history_owned_session_item_refs = []
        self._input_guardrail_results = []
        self._output_guardrail_results = []
        self._tool_input_guardrail_results = []
        self._tool_output_guardrail_results = []
        self._current_step = None
        self._current_turn = 0
        self._last_processed_response = None
        self._generated_items_last_processed_marker = None
        self._current_turn_persisted_item_count = 0
        self._tool_use_tracker_snapshot = {}
        self._trace_state = None
        self._sandbox = None
        self._schema_version = CURRENT_SCHEMA_VERSION
        self._pending_session_write = None
        self._session_write_in_progress = False
        self._terminal_unrecoverable = False
        from .agent_tool_state import get_agent_tool_state_scope

        self._agent_tool_state_scope_id = get_agent_tool_state_scope(context)

    def _copy_for_result_checkpoint(self) -> RunState[TContext, TAgent]:
        """Copy SDK-owned decision state when nesting this checkpoint in a result snapshot."""
        copied = copy.copy(self)
        copied._pending_session_write = copy.deepcopy(self._pending_session_write)
        copied._session_write_in_progress = False
        if self._context is None:
            return copied
        copied._context = self._context._copy_for_run_state()
        from .agent_tool_state import (
            _checkpoint_for_parent,
            _interruptions_for_checkpoint,
            get_agent_tool_state_scope,
            peek_agent_tool_run_result,
            record_agent_tool_resume_state,
        )

        copied._agent_tool_state_scope_id = get_agent_tool_state_scope(copied._context)
        if self._last_processed_response is None:
            return copied

        for function_run in self._last_processed_response.functions:
            pending_result = peek_agent_tool_run_result(
                function_run.tool_call,
                scope_id=self._agent_tool_state_scope_id,
            )
            interruptions = _interruptions_for_checkpoint(pending_result)
            if interruptions is None or pending_result is None:
                continue
            nested_state = _checkpoint_for_parent(pending_result, detach=True)
            if nested_state is None or nested_state is self:
                continue
            record_agent_tool_resume_state(
                function_run.tool_call,
                nested_state,
                scope_id=copied._agent_tool_state_scope_id,
                approval_items=interruptions,
            )
        return copied

    @property
    def checkpoint_reason(self) -> str | None:
        """Return the provider's reason for pausing before the next model call, if any."""
        from .run_internal.run_steps import NextStepRunAgain

        if isinstance(self._current_step, NextStepRunAgain):
            return self._current_step.checkpoint_reason
        return None

    @property
    def has_remaining_turns(self) -> bool:
        """Return whether the turn limit allows another model call."""
        return self._max_turns is None or self._current_turn < self._max_turns

    @property
    def pending_input(self) -> list[TResponseInputItem]:
        """Return a copy of input currently staged for the next resumed model call."""
        return copy.deepcopy(self._pending_input)

    def add_input(self, input: str | list[TResponseInputItem]) -> None:
        """Stage input for admission immediately before the next resumed model call.

        If a function tool awaits approval and the same response includes a pending
        handoff, you can stage input even with `stop_on_first_tool`. After a successful
        handoff, the runner prepares the message for the receiving agent.
        Staging input does not approve the tool call or change its arguments.

        String input is normalized to a user message. Multiple calls preserve insertion order.
        The input remains pending until its guardrails and conversation ownership boundary accept
        it. Terminal states reject new input before mutating the state.
        """
        from .run_internal.run_steps import NextStepInterruption, NextStepRunAgain

        if not isinstance(self._current_step, NextStepInterruption | NextStepRunAgain):
            raise UserError("Cannot add input to a terminal RunState")
        if not self.has_remaining_turns:
            raise UserError("Cannot add input to a RunState with no remaining model turns")
        if isinstance(self._current_step, NextStepInterruption):
            if self._current_step.response_accepted:
                raise UserError(
                    "Cannot add input while an accepted model response is awaiting local processing"
                )
            if self._current_agent is None:
                raise UserError("Cannot add input to a RunState without a current agent")
            response = self._last_processed_response
            if (
                _tool_results_may_end_run(
                    self._current_agent,
                    response.functions if response is not None else (),
                    self._current_step.interruptions,
                )
                and not self._has_pending_handoff()
            ):
                raise UserError(
                    "Cannot add input to an interrupted RunState whose tool result may end the run"
                )

        normalized = ItemHelpers.input_to_new_input_list(input)
        self._pending_input.extend(copy.deepcopy(normalized))

    def _has_pending_handoff(self) -> bool:
        """An open transfer takes precedence over finalizing a tool result on resume."""
        response = self._last_processed_response
        return bool(response and response.handoffs and self._can_resume_before_handoff())

    def _can_resume_before_handoff(self) -> bool:
        """Check the current turn without registering calls or changing child approvals."""
        from .agent_tool_state import has_pending_agent_tool_run, peek_agent_tool_run_result
        from .run_internal.run_steps import NextStepRunAgain
        from .run_internal.tool_execution import extract_tool_call_id

        if self._terminal_unrecoverable or self._handoff_guardrails_pending:
            return False
        # An active child can already be past approval and waiting for its next model call.
        if isinstance(self._current_step, NextStepRunAgain):
            return True
        response = self._last_processed_response
        if self._current_step is None or response is None or self._context is None:
            return False

        # A callback can fail after dispatch but before it publishes an output. Resume
        # refuses to replay any such call, including a hosted approval or the handoff itself.
        records = self._context._tool_invocations
        blocked = {
            call_id
            for call in response._queued_calls()
            if (call_id := extract_tool_call_id(call)) is not None
            and (record := records.get(call_id)) is not None
            and record.executed
            and not record.completed
        }
        # An agent tool can continue from its own checkpoint instead of running again.
        for run in response.functions:
            if run.tool_call.call_id not in blocked:
                continue
            pending = peek_agent_tool_run_result(
                run.tool_call, scope_id=self._agent_tool_state_scope_id
            )
            if not has_pending_agent_tool_run(pending):
                return False
            child = _existing_child_state(pending)
            if child is None or not child._can_resume_before_handoff():
                return False
            blocked.remove(run.tool_call.call_id)
        if blocked:
            return False

        # The runner chooses one handoff and ignores the rest. It can publish that choice
        # before a hook or filter fails, leaving the original interruption in place.
        call_ids = {run.tool_call.call_id for run in response.handoffs}
        return not any(
            isinstance(item, HandoffOutputItem) and extract_tool_call_id(item.raw_item) in call_ids
            for item in self._generated_items
        )

    def clear_pending_input(self) -> None:
        """Remove all input staged for the next resumed model call."""
        self._pending_input = []

    def get_interruptions(self) -> list[ToolApprovalItem]:
        """Return detached copies of pending interruptions for the current step."""
        # Import at runtime to avoid circular import
        from .run_internal.approvals import approvals_from_step
        from .run_internal.run_steps import NextStepInterruption

        if self._current_step is None or not isinstance(self._current_step, NextStepInterruption):
            return []
        copy_error: UserError | None = None
        try:
            interruptions: list[ToolApprovalItem] = []
            for item in approvals_from_step(self._current_step):
                copied_raw_item = _copy_tool_approval_raw_item(item.raw_item)
                interruptions.append(
                    dataclasses.replace(
                        item,
                        agent=item.agent,
                        raw_item=copied_raw_item,
                    )
                )
        except Exception as error:
            _detach_source_exception_traceback(error)
            copy_error = UserError(
                "Cannot safely copy pending tool approvals. Ensure each interruption uses a "
                "supported tool call or contains only JSON-compatible mapping data."
            )
        if copy_error is not None:
            _mark_error_data_redacted(copy_error)
            self = cast(Any, None)
            item = cast(Any, None)
            copied_raw_item = None
            interruptions = []
            _raise_data_redacted_error(copy_error)
        return interruptions

    def get_blocked_tool_approval_call_id(self, approval_item: ToolApprovalItem) -> str | None:
        """Return the current run's call ID when a pending approval cannot run again.

        A blocked approval has an invocation marked as executed without a committed output.
        The marker can precede hooks and input guardrails, so it does not prove that the tool
        body ran, that an external operation succeeded, or that no side effects occurred.
        Check the external outcome before retrying or starting a new run.

        For a nested ``Agent.as_tool()`` approval, return the enclosing agent-tool call ID in
        this state, even when the approval belongs to a deeper child. For a local approval,
        return its own call ID. Return ``None`` for an unblocked pending approval; this does
        not guarantee that approving or rejecting it will finish the run.

        This method only reads the current state. It does not approve, reject, execute, or
        resolve the call. Raise ``UserError`` if the item is no longer pending or its owner
        cannot be identified uniquely. Pass an item from ``get_interruptions()``.
        """
        current_item = self._find_current_approval_item(approval_item)
        if current_item is None:
            raise UserError("Cannot inspect tool: the item is not a current pending approval")
        owner = self._find_nested_approval_owner(current_item, read_only=True)
        state, item = (owner.state, owner.item) if owner is not None else (self, current_item)
        found = state._inspect_approval(item, strict=True)
        if found is None:
            return None
        call_id, record = found
        if not record.executed or record.completed:
            return None
        return owner.enclosing_call_id if owner is not None else call_id

    def _inspect_approval(
        self, item: ToolApprovalItem, *, strict: bool = False
    ) -> tuple[str, _ToolInvocationRecord] | None:
        identity = tool_invocation_identity_and_scope(
            item.raw_item,
            tool_lookup_key=item.tool_lookup_key,
            tool_name=item.tool_name,
        )
        if identity is None or self._context is None:
            if not strict:
                return None
            raise UserError("Cannot inspect tool: the pending approval has no invocation identity")
        invocation_type, call_id, approval_scope, fingerprint = identity
        record = self._context._tool_invocations.get(call_id)
        if record is None:
            return None
        if (record.invocation_type, record.approval_scope, record.fingerprint) != (
            invocation_type,
            approval_scope,
            fingerprint,
        ):
            if not strict:
                return None
            raise UserError("Cannot inspect tool: the pending approval invocation is ambiguous")
        return call_id, record

    def _approval_has_receipt(
        self, item: ToolApprovalItem, *, owner: _NestedApprovalOwner | None
    ) -> bool:
        issuer, request = (self, item) if owner is None else (owner.state, owner.item)
        if issuer._unsettled_response() is None or request.agent is not issuer._current_agent:
            return False
        found = issuer._inspect_approval(request)
        return found is not None and found[1].completed

    @staticmethod
    def _approval_items_match(
        candidate: ToolApprovalItem,
        approval_item: ToolApprovalItem,
        *,
        approval_is_authoritative: bool = False,
    ) -> bool | None:
        """Compare approval identity, returning None when an owner is unsafe to distinguish."""
        if candidate is approval_item:
            return True
        candidate_agent = candidate.agent
        approval_agent = approval_item.agent
        if (
            candidate_agent is not None
            and approval_agent is not None
            and candidate_agent is not approval_agent
        ):
            return False
        try:
            approval_raw_item = _copy_tool_approval_raw_item(approval_item.raw_item)
        except Exception:
            return None if approval_is_authoritative else False
        try:
            candidate_raw_item = _copy_tool_approval_raw_item(candidate.raw_item)
        except Exception:
            return None
        candidate_identity = tool_invocation_identity(
            candidate_raw_item,
            tool_lookup_key=candidate.tool_lookup_key,
            tool_name=candidate.tool_name,
        )
        approval_identity = tool_invocation_identity(
            approval_raw_item,
            tool_lookup_key=approval_item.tool_lookup_key,
            tool_name=approval_item.tool_name,
        )
        return candidate_identity is not None and candidate_identity == approval_identity

    def _find_current_approval_item(
        self,
        approval_item: ToolApprovalItem,
        *,
        approval_is_authoritative: bool | None = None,
    ) -> ToolApprovalItem | None:
        """Resolve a detached approval snapshot to current authoritative pending state."""
        from .run_internal.run_steps import NextStepInterruption

        if not isinstance(self._current_step, NextStepInterruption):
            return None
        if approval_is_authoritative is None:
            approval_is_authoritative = any(
                candidate is approval_item for candidate in self._current_step.interruptions
            )
        canonical_matches: list[ToolApprovalItem] = []
        has_indeterminate_candidate = False
        for candidate in self._current_step.interruptions:
            if candidate is approval_item:
                canonical_matches.append(candidate)
                continue
            match = self._approval_items_match(
                candidate,
                approval_item,
                approval_is_authoritative=approval_is_authoritative,
            )
            if match is None:
                has_indeterminate_candidate = True
            elif match:
                canonical_matches.append(candidate)
        if has_indeterminate_candidate or len(canonical_matches) > 1:
            raise UserError(
                "Cannot apply approval because multiple current pending approvals contain the "
                "same tool invocation identity, or because it belongs to both the current run "
                "and a nested agent-tool run. Use unique call IDs."
            )
        current = canonical_matches[0] if canonical_matches else None
        if current is not None and current._mcp_request_id != approval_item._mcp_request_id:
            raise UserError("Use the local MCP approval request issued by this run.")
        return current

    def _validate_handoff_guardrails(self, enabled: bool) -> None:
        if self._requires_handoff_input_guardrails and not enabled:
            raise _HandoffGuardrailConfigError(
                "This RunState requires RunConfig(run_handoff_input_guardrails=True). "
                "Pass the original configuration and retry."
            )

    def _retry_step_open(self) -> bool:
        from .run_internal.run_steps import NextStepInterruption

        return (
            isinstance(self._current_step, NextStepInterruption)
            and not self._terminal_unrecoverable
            and not self._handoff_guardrails_pending
        )

    def _unsettled_response(self) -> ProcessedResponse | None:
        """Return the failed plan that still governs the next retry, if any."""
        response = self._last_processed_response
        if (
            response is not None
            and response._pending_publication is not None
            and self._retry_step_open()
        ):
            return response
        return None

    def _owes_response_work(self) -> bool:
        """Does this caller still need to settle work from a failed scoped response?"""
        if self._unsettled_response() is not None:
            return True
        return self._retry_step_open() and any(
            child._owes_response_work() for child in self._child_checkpoints(active_only=True)
        )

    def _requires_live_response(self) -> bool:
        """A direct refusal can survive a save if there is no other work to preserve."""
        from .run_internal.blocked_output import _current_response_boundary

        response = self._unsettled_response()
        if response is None:
            return False
        if (
            self._context is None
            or self._current_agent is None
            or response._prepared_transfer is not None
        ):
            return True

        # Resume checks the restored actions before dispatch. A call in history alone
        # may have no serialized action, for example a missing tool's formatter.
        records = self._context._tool_invocations
        blocked = any(
            (key := tool_invocation_call_id(raw_item)) is not None
            and key[1] is not None
            and (record := records.get(key[1])) is not None
            and record.invocation_type == key[0]
            and record.executed
            and not record.completed
            for raw_item in _checkpoint_invocations(response, self._current_agent)
        )
        # A child with a pending approval can still finish an executed call.
        if not blocked or any(self._child_checkpoints(active_only=True)):
            return True

        # A sibling's verified answer can still be missing from the public history.
        boundary = _current_response_boundary((), response, self)
        start = boundary.session_output_start
        if start is None or boundary.generated_output_start is None:
            return True
        return any(
            isinstance(item, boundary.receipt_types)
            for item in boundary.pending_items(self._generated_items, self._session_items[start:])
        )

    def _has_checkpoint_requirement(self, *, include_unsettled: bool) -> bool:
        return (
            self._requires_handoff_input_guardrails
            or (include_unsettled and self._requires_live_response())
            or any(
                child._has_checkpoint_requirement(include_unsettled=include_unsettled)
                for child in self._child_checkpoints(active_only=False)
            )
        )

    def _child_checkpoints(self, *, active_only: bool) -> Iterator[RunState]:
        """Inspect retries without detaching a result. Include retired records when saving."""
        from .agent_tool_state import has_pending_agent_tool_run, peek_agent_tool_run_result

        for call in getattr(self._last_processed_response, "functions", ()):
            pending = peek_agent_tool_run_result(
                call.tool_call, scope_id=self._agent_tool_state_scope_id
            )
            if pending is None or (active_only and not has_pending_agent_tool_run(pending)):
                continue
            child = _existing_child_state(pending)
            if not active_only and child is None and pending.interruptions:
                child = pending.to_state()
            if isinstance(child, RunState):
                yield child

    def _find_nested_approval_state(
        self,
        approval_item: ToolApprovalItem,
    ) -> tuple[RunState[Any, Agent[Any]], ToolApprovalItem] | None:
        """Find the nested agent-tool state that owns an approval interruption."""
        owner = self._find_nested_approval_owner(approval_item)
        return (owner.state, owner.item) if owner is not None else None

    def _find_nested_approval_owner(
        self,
        approval_item: ToolApprovalItem,
        *,
        read_only: bool = False,
        _nested_candidates_cache: dict[int, tuple[RunState[Any, Any], list[_NestedApprovalOwner]]]
        | None = None,
    ) -> _NestedApprovalOwner | None:
        """Find the leaf approval and the immediate child result that published it."""
        if self._last_processed_response is None:
            return None

        from .agent_tool_state import peek_agent_tool_run_result
        from .run_internal.run_steps import NextStepInterruption

        if _nested_candidates_cache is None:
            _nested_candidates_cache = {}
        cached = _nested_candidates_cache.get(id(self))
        if cached is not None:
            nested_candidates = cached[1]
        else:
            nested_candidates = []
            for function_run in self._last_processed_response.functions:
                pending_result = peek_agent_tool_run_result(
                    function_run.tool_call,
                    scope_id=self._agent_tool_state_scope_id,
                )
                interruptions = getattr(pending_result, "interruptions", None)
                to_state = getattr(pending_result, "to_state", None)
                if not isinstance(interruptions, list) or not callable(to_state):
                    continue
                if read_only:
                    if not interruptions:
                        continue
                    nested_state = _existing_child_state(pending_result)
                    if not isinstance(nested_state, RunState):
                        raise UserError(
                            "Cannot inspect tool: the nested pending state is unavailable"
                        )
                else:
                    nested_state = _nested_decision_state(pending_result)
                if not isinstance(nested_state, RunState) or nested_state is self:
                    continue
                for candidate in interruptions:
                    if not isinstance(candidate, ToolApprovalItem):
                        continue
                    recursive_owner = nested_state._find_nested_approval_owner(
                        candidate,
                        read_only=read_only,
                        _nested_candidates_cache=_nested_candidates_cache,
                    )
                    leaf_state = (
                        recursive_owner.state if recursive_owner is not None else nested_state
                    )
                    leaf_item = recursive_owner.item if recursive_owner is not None else candidate
                    nested_candidates.append(
                        _NestedApprovalOwner(
                            leaf_state, leaf_item, pending_result, function_run.tool_call.call_id
                        )
                    )

            # Retain the state with the candidates so its object ID cannot be reused.
            _nested_candidates_cache[id(self)] = (self, nested_candidates)

        current_candidates = (
            self._current_step.interruptions
            if isinstance(self._current_step, NextStepInterruption)
            else []
        )
        approval_is_authoritative = any(
            candidate is approval_item for candidate in current_candidates
        ) or any(owner.item is approval_item for owner in nested_candidates)
        current_approval_item = self._find_current_approval_item(
            approval_item,
            approval_is_authoritative=approval_is_authoritative,
        )
        canonical_matches: list[_NestedApprovalOwner] = []
        has_indeterminate_candidate = False
        for owner in nested_candidates:
            if owner.item is approval_item:
                canonical_matches.append(owner)
                continue
            match = self._approval_items_match(
                owner.item,
                approval_item,
                approval_is_authoritative=approval_is_authoritative,
            )
            if match is None:
                has_indeterminate_candidate = True
            elif match:
                canonical_matches.append(owner)

        if has_indeterminate_candidate:
            raise UserError(
                "Cannot apply approval because one or more nested agent-tool approvals cannot be "
                "safely distinguished. Use JSON-compatible approval payloads and unique call IDs."
            )

        identity_item = current_approval_item or approval_item
        approval_identity = tool_invocation_identity_and_scope(
            identity_item.raw_item,
            tool_lookup_key=identity_item.tool_lookup_key,
            tool_name=identity_item.tool_name,
        )
        current_state_owns_approval = False
        if approval_identity is not None and self._context is not None:
            invocation_type, call_id, approval_scope, fingerprint = approval_identity
            current_record = self._context._tool_invocations.get(call_id)
            current_state_owns_approval = current_record is not None and (
                not current_record.completed
                and current_record.invocation_type == invocation_type
                and current_record.approval_scope == approval_scope
                and current_record.fingerprint == fingerprint
            )
            current_response_identities = [
                *(
                    tool_invocation_identity_and_scope(
                        run.tool_call,
                        tool_lookup_key=get_function_tool_lookup_key_for_tool(run.function_tool),
                    )
                    for run in self._last_processed_response.functions
                ),
                *(
                    tool_invocation_identity_and_scope(
                        run.tool_call,
                        invocation_role="handoff",
                    )
                    for run in self._last_processed_response.handoffs
                ),
                *(
                    tool_invocation_identity_and_scope(
                        run.tool_call,
                        tool_name=run.computer_tool.name,
                    )
                    for run in self._last_processed_response.computer_actions
                ),
                *(
                    tool_invocation_identity_and_scope(
                        run.tool_call,
                        tool_name=run.custom_tool.name,
                    )
                    for run in self._last_processed_response.custom_tool_calls
                ),
                *(
                    tool_invocation_identity_and_scope(
                        run.tool_call,
                        tool_name=run.local_shell_tool.name,
                    )
                    for run in self._last_processed_response.local_shell_calls
                ),
                *(
                    tool_invocation_identity_and_scope(
                        run.tool_call,
                        tool_name=run.shell_tool.name,
                    )
                    for run in self._last_processed_response.shell_calls
                ),
                *(
                    tool_invocation_identity_and_scope(
                        run.tool_call,
                        tool_name=run.apply_patch_tool.name,
                    )
                    for run in self._last_processed_response.apply_patch_calls
                ),
                *(
                    tool_invocation_identity_and_scope(
                        run.tool_call,
                        tool_name=run.tool_name,
                    )
                    for run in self._last_processed_response.function_tools_not_found
                ),
                *(
                    tool_invocation_identity_and_scope(run.request_item)
                    for run in self._last_processed_response.mcp_approval_requests
                ),
            ]
            current_state_owns_approval = (
                current_state_owns_approval and approval_identity in current_response_identities
            )

        if current_state_owns_approval and canonical_matches:
            raise UserError(
                "Cannot apply approval because the same tool invocation identity belongs to both "
                "the current run and a nested agent-tool run. Use distinct call IDs."
            )
        if len(canonical_matches) == 1:
            return canonical_matches[0]
        if len(canonical_matches) > 1:
            raise UserError(
                "Cannot apply approval because multiple nested agent-tool runs contain the same "
                "tool invocation identity. Use unique call IDs within nested runs."
            )
        return None

    def approve(self, approval_item: ToolApprovalItem, always_approve: bool = False) -> None:
        """Approve a tool call and rerun with this state to continue.

        For function tools, ``always_approve`` applies only to the approval item's agent.
        """
        if self._context is None:
            raise UserError("Cannot approve tool: RunState has no context")
        nested_approval = self._find_nested_approval_state(approval_item)
        if nested_approval is not None:
            nested_state, nested_item = nested_approval
            nested_state.approve(nested_item, always_approve=always_approve)
            return
        self._context.approve_tool(
            self._find_current_approval_item(approval_item) or approval_item,
            always_approve=always_approve,
        )

    def reject(
        self,
        approval_item: ToolApprovalItem,
        always_reject: bool = False,
        *,
        rejection_message: str | None = None,
    ) -> None:
        """Reject a tool call and rerun with this state to continue.

        For function tools, ``always_reject`` applies only to the approval item's agent.
        When ``rejection_message`` is provided, that exact text is sent back to the model when the
        run resumes. Otherwise the run-level tool error formatter or the SDK default message is
        used.
        """
        if self._context is None:
            raise UserError("Cannot reject tool: RunState has no context")
        nested_approval = self._find_nested_approval_state(approval_item)
        if nested_approval is not None:
            nested_state, nested_item = nested_approval
            nested_state.reject(
                nested_item,
                always_reject=always_reject,
                rejection_message=rejection_message,
            )
            return
        self._context.reject_tool(
            self._find_current_approval_item(approval_item) or approval_item,
            always_reject=always_reject,
            rejection_message=rejection_message,
        )

    @staticmethod
    def _serialize_approval_record(record: _ApprovalRecord) -> dict[str, Any]:
        decision: dict[str, Any] = {
            "approved": list(record.approved),
            "rejected": list(record.rejected),
        }
        if record.default_decision is not None:
            decision["default_decision"] = record.default_decision
        if record.rejection_messages:
            decision["rejection_messages"] = dict(record.rejection_messages)
        if record.sticky_rejection_message is not None:
            decision["sticky_rejection_message"] = record.sticky_rejection_message
        if record.sticky_scope is not None:
            decision["sticky_scope"] = record.sticky_scope
        return decision

    def _serialize_approvals(self) -> dict[str, dict[str, Any]]:
        """Serialize legacy and non-function approval records."""
        if self._context is None:
            return {}
        return {
            key: self._serialize_approval_record(record)
            for key, record in self._context._approvals.items()
            if isinstance(key, str) and not isinstance(key, _FunctionToolApprovalKey)
        }

    def _serialize_function_tool_approvals(
        self, agent_identity_keys_by_id: Mapping[int, str] | None
    ) -> list[dict[str, Any]]:
        """Serialize agent-owned decisions using the same identities as pending items."""
        if self._context is None:
            return []
        serialized: list[dict[str, Any]] = []
        ambiguous_owners = (
            _get_ambiguous_agent_ids(cast(Agent[Any], self._starting_agent))
            if self._starting_agent is not None
            else set()
        )
        for key, record in self._context._approvals.items():
            if not isinstance(key, _FunctionToolApprovalKey):
                continue
            owner = key.agent
            if (
                agent_identity_keys_by_id is None
                or id(owner) not in agent_identity_keys_by_id
                or id(owner) in ambiguous_owners
            ):
                # A shared wrapper can also contain pending denials from unrelated runs.
                response = self._last_processed_response
                if response is not None and any(
                    has_mcp_approval_policy(response.mcp_tool_bindings.get(call_id))
                    and self._context._is_pending_mcp_request(call_id)
                    for call_id in record.rejected
                ):
                    raise UserError(_AMBIGUOUS_MCP_REJECTION)
                # Only uniquely identifiable owners in this graph can carry
                # approval authority into a checkpoint.
                continue
            serialized.append(
                {
                    "agent": _serialize_agent_reference(owner, agent_identity_keys_by_id),
                    "tool_key": key.tool_key,
                    "decision": self._serialize_approval_record(record),
                }
            )
        return serialized

    def _serialize_tool_invocations(self) -> dict[str, dict[str, Any]]:
        """Serialize the run-owned canonical tool invocation ledger."""
        if self._context is None:
            return {}
        return {
            call_id: {
                "type": invocation.invocation_type,
                "approval_scope": invocation.approval_scope,
                "fingerprint": invocation.fingerprint,
                "executed": invocation.executed,
                "completed": invocation.completed,
            }
            for call_id, invocation in self._context._tool_invocations.items()
        }

    def _serialize_hosted_mcp_approvals(self) -> list[dict[str, Any]]:
        """Serialize hosted MCP approvals with explicit typed identities."""
        if self._context is None:
            return []
        serialized: list[dict[str, Any]] = []
        hosted_records = (
            (identity, record)
            for identity, record in self._context._approvals.items()
            if isinstance(identity, tuple)
        )
        for identity, record in sorted(hosted_records):
            if identity[0] == "hosted_mcp":
                identity_data = {
                    "type": "server_tool",
                    "server_label": identity[1],
                    "tool_name": identity[2],
                }
            elif identity[0] == "hosted_mcp_call":
                identity_data = {
                    "type": "request",
                    "request_id": identity[1],
                }
            else:
                identity_data = {
                    "type": "query",
                    "tool_name": identity[1],
                    "request_id": identity[2],
                }
            decision = self._serialize_approval_record(record)
            serialized.append({"identity": identity_data, "decision": decision})
        return serialized

    def _serialize_model_responses(self) -> list[dict[str, Any]]:
        """Serialize model responses."""
        responses: list[dict[str, Any]] = []
        for resp in self._model_responses:
            response: dict[str, Any] = {
                "usage": serialize_usage(resp.usage),
                # Provider records use wire keys such as text.format.schema, not schema_.
                "output": [
                    item.model_dump(exclude_unset=True, by_alias=True)
                    if is_replay_output(item)
                    else _serialize_raw_item_value(item)
                    for item in resp._ordered_output()
                ],
                "response_id": resp.response_id,
                "request_id": resp.request_id,
                **(
                    {"accepted_tool_result_digests": list(resp._accepted_tool_result_digests)}
                    if resp._accepted_tool_result_digests
                    else {}
                ),
                **(
                    {
                        "omitted_mcp_arguments": {
                            str(index): copy.deepcopy(paths)
                            for index, paths in resp._omitted_mcp_arguments.items()
                        }
                    }
                    if resp._omitted_mcp_arguments
                    else {}
                ),
            }
            if resp._updated_effort is not None:
                response["updated_effort"] = resp._updated_effort
            if resp.end_turn is not None:
                response["end_turn"] = resp.end_turn
            if resp.checkpoint_reason is not None:
                response["checkpoint_reason"] = resp.checkpoint_reason
            responses.append(response)
        return responses

    def _serialize_input(self, input: str | list[Any]) -> str | list[Any]:
        """Normalize input into the shape expected by Responses API."""
        if not isinstance(input, list):
            return input

        normalized_items = []
        for item in input:
            normalized_item = _serialize_raw_item_value(item)
            if isinstance(normalized_item, dict):
                normalized_item = dict(normalized_item)
                role = normalized_item.get("role")
                if role == "assistant":
                    content = normalized_item.get("content")
                    if isinstance(content, str):
                        normalized_item["content"] = [{"type": "output_text", "text": content}]
                    if "status" not in normalized_item:
                        normalized_item["status"] = "completed"
            normalized_items.append(normalized_item)
        return normalized_items

    def _serialize_original_input(self) -> str | list[Any]:
        """Normalize original input into the shape expected by Responses API."""
        return self._serialize_input(self._original_input)

    def _generated_session_item_indexes(
        self,
        generated_items: Sequence[RunItem],
    ) -> list[int | None]:
        """Map generated occurrences to the same live occurrences in session history."""
        session_indexes_by_identity: dict[int, deque[int]] = {}
        session_indexes_by_occurrence_key: dict[str, deque[int]] = {}
        for index, session_item in enumerate(self._session_items):
            session_indexes_by_identity.setdefault(id(session_item), deque()).append(index)
            occurrence_key = nested_history_run_item_occurrence_key(session_item)
            if occurrence_key is not None:
                session_indexes_by_occurrence_key.setdefault(occurrence_key, deque()).append(index)

        used_session_indexes: set[int] = set()
        indexes: list[int | None] = []

        def _take_unused(candidates: deque[int] | None) -> int | None:
            while candidates:
                candidate = candidates.popleft()
                if candidate not in used_session_indexes:
                    return candidate
            return None

        for generated_item in generated_items:
            session_index = _take_unused(
                session_indexes_by_identity.get(id(generated_item)),
            )
            if session_index is None:
                occurrence_key = nested_history_run_item_occurrence_key(generated_item)
                if occurrence_key is not None:
                    session_index = _take_unused(
                        session_indexes_by_occurrence_key.get(occurrence_key),
                    )
            if session_index is not None:
                used_session_indexes.add(session_index)
            indexes.append(session_index)
        return indexes

    def _has_nested_approval_owner(self, item: ToolApprovalItem) -> bool:
        """A child-owned interruption does not need an occurrence in the parent history."""
        try:
            return self._find_nested_approval_state(item) is not None
        except UserError:
            # Ambiguous approvals cannot establish ownership for a guarded resume.
            return False

    def _current_response_generated_item_ownership(
        self,
        generated_items: Sequence[RunItem],
    ) -> dict[str, Any] | None:
        """Record the response range and approval occurrences from live item identities."""
        from .run_internal.run_steps import NextStepInterruption

        if self._last_processed_response is None:
            return None
        if not isinstance(self._current_step, NextStepInterruption):
            return None

        processed_items = self._last_processed_response.new_items
        interruptions = self._current_step.interruptions
        if not processed_items or not interruptions or len(processed_items) > len(generated_items):
            return None

        candidate_starts = [
            start
            for start in range(len(generated_items) - len(processed_items) + 1)
            if all(
                generated_items[start + offset] is item
                for offset, item in enumerate(processed_items)
            )
        ]
        if len(candidate_starts) != 1:
            return None

        start = candidate_starts[0]
        indexes_by_identity: dict[int, list[int]] = {}
        for index in range(start + len(processed_items), len(generated_items)):
            indexes_by_identity.setdefault(id(generated_items[index]), []).append(index)
        interruption_indexes: list[int | None] = []
        for item in interruptions:
            indexes = indexes_by_identity.pop(id(item), [])
            if not indexes and self._has_nested_approval_owner(item):
                interruption_indexes.append(None)
            elif len(indexes) == 1:
                interruption_indexes.append(indexes[0])
            else:
                return None
        return {"start": start, "end": len(generated_items), "interruptions": interruption_indexes}

    def _serialize_context_payload(
        self,
        *,
        context_serializer: ContextSerializer | None = None,
        strict_context: bool = False,
    ) -> tuple[dict[str, Any] | None, dict[str, Any]]:
        """Validate and serialize the stored run context.

        The returned metadata captures how the context was serialized so restore-time code can
        decide whether a deserializer or override is required. This lets RunState remain durable
        for simple mapping contexts without silently pretending that richer custom objects can be
        reconstructed automatically.
        """
        if self._context is None:
            return None, _build_context_meta(
                None,
                serialized_via="none",
                requires_deserializer=False,
                omitted=False,
            )

        raw_context_payload = self._context.context
        if raw_context_payload is None:
            return None, _build_context_meta(
                raw_context_payload,
                serialized_via="none",
                requires_deserializer=False,
                omitted=False,
            )

        if isinstance(raw_context_payload, Mapping):
            return (
                dict(raw_context_payload),
                _build_context_meta(
                    raw_context_payload,
                    serialized_via="mapping",
                    requires_deserializer=False,
                    omitted=False,
                ),
            )

        if strict_context and context_serializer is None:
            # Avoid silently dropping non-mapping context data when strict mode is requested.
            raise UserError(
                "RunState serialization requires context to be a mapping when strict_context "
                "is True. Provide context_serializer to serialize custom contexts."
            )

        if context_serializer is not None:
            try:
                serialized = context_serializer(raw_context_payload)
            except Exception as exc:
                raise UserError(
                    "Context serializer failed while serializing RunState context."
                ) from exc
            if not isinstance(serialized, Mapping):
                raise UserError("Context serializer must return a mapping.")
            return (
                dict(serialized),
                _build_context_meta(
                    raw_context_payload,
                    serialized_via="context_serializer",
                    requires_deserializer=True,
                    omitted=False,
                ),
            )

        if hasattr(raw_context_payload, "model_dump"):
            if isinstance(raw_context_payload, BaseModel):
                try:
                    # Checkpoints need current defaults and in-place changes as well as assignments.
                    serialized = raw_context_payload.model_dump(mode="json")
                except ValueError as exc:
                    raise UserError(
                        "RunState could not serialize the Pydantic context to JSON. "
                        "Provide context_serializer to serialize or exclude unsupported fields."
                    ) from exc
            else:
                try:
                    serialized = raw_context_payload.model_dump(exclude_unset=True)
                except TypeError:
                    serialized = raw_context_payload.model_dump()
            if not isinstance(serialized, Mapping):
                raise UserError("RunState context model_dump must return a mapping.")
            # We can persist the data, but the original type is lost unless the caller rebuilds it.
            logger.warning(
                "RunState context was serialized from a Pydantic model. "
                "Provide context_deserializer or context_override to restore the original type."
            )
            return (
                dict(serialized),
                _build_context_meta(
                    raw_context_payload,
                    serialized_via="model_dump",
                    requires_deserializer=True,
                    omitted=False,
                ),
            )

        if dataclasses.is_dataclass(raw_context_payload):
            try:
                serialized = dataclasses.asdict(cast(Any, raw_context_payload))
                # Copyable dataclass fields are not necessarily JSON serializable.
                json.dumps(serialized)
            except (TypeError, ValueError):
                pass  # Use the same omission fallback as other unsupported contexts.
            else:
                # Dataclass instances become dicts, so restoring the type needs a deserializer.
                logger.warning(
                    "RunState context was serialized from a dataclass. "
                    "Provide context_deserializer or context_override to restore the original type."
                )
                return (
                    serialized,
                    _build_context_meta(
                        raw_context_payload,
                        serialized_via="asdict",
                        requires_deserializer=True,
                        omitted=False,
                    ),
                )

        # Fall back to an empty dict so the run state remains serializable, but
        # explicitly warn because the original context will be unavailable on restore.
        logger.warning(
            "RunState context of type %s is not serializable; storing empty context. "
            "Provide context_serializer to preserve it.",
            type(raw_context_payload).__name__,
        )
        return (
            {},
            _build_context_meta(
                raw_context_payload,
                serialized_via="omitted",
                requires_deserializer=True,
                omitted=True,
            ),
        )

    def _serialize_tool_input(self, tool_input: Any) -> Any:
        """Normalize tool input for JSON serialization."""
        if tool_input is None:
            return None

        if dataclasses.is_dataclass(tool_input):
            return dataclasses.asdict(cast(Any, tool_input))

        if hasattr(tool_input, "model_dump"):
            try:
                serialized = tool_input.model_dump(exclude_unset=True)
            except TypeError:
                serialized = tool_input.model_dump()
            return _to_dump_compatible(serialized)

        return _to_dump_compatible(tool_input)

    def _current_generated_items_merge_marker(self) -> str | None:
        """Return a marker for the processed response already reflected in _generated_items."""
        if self._last_processed_response is None or not self._last_processed_response.new_items:
            return None

        latest_response_id = (
            self._model_responses[-1].response_id if self._model_responses else None
        )
        agent_identity_keys_by_id = (
            _build_agent_identity_keys_by_id(cast(Agent[Any], self._starting_agent))
            if self._starting_agent is not None
            else None
        )
        serialized_items = [
            self._serialize_item(item, agent_identity_keys_by_id=agent_identity_keys_by_id)
            for item in self._last_processed_response.new_items
        ]
        return json.dumps(
            {
                "current_turn": self._current_turn,
                "last_response_id": latest_response_id,
                "new_items": serialized_items,
            },
            sort_keys=True,
            default=str,
        )

    def _retain_history(
        self,
        generated_items: list[RunItem],
        session_items: Sequence[RunItem] | None,
        *,
        pending_interruption: bool = False,
    ) -> None:
        """Retain the model and session histories, including any call still awaiting its plan."""
        self._generated_items = generated_items
        if session_items is not None:
            self._session_items = list(session_items)
        _record_retained_history(self, pending_interruption=pending_interruption)

    def _mark_generated_items_merged_with_last_processed(self) -> None:
        """Remember that _generated_items already include the current processed response."""
        self._generated_items_last_processed_marker = self._current_generated_items_merge_marker()

    def _clear_generated_items_last_processed_marker(self) -> None:
        """Forget any prior merge marker after _generated_items is replaced."""
        self._generated_items_last_processed_marker = None

    def _merge_generated_items_with_processed(self) -> list[RunItem]:
        """Merge persisted and newly processed items without duplication."""
        generated_items = list(self._generated_items)
        if self._last_processed_response is None or not self._last_processed_response.new_items:
            return generated_items

        if getattr(self._current_step, "response_accepted", False):
            # Until local processing succeeds, the accepted response owns its items.
            # Recovery publishes them once, ahead of any newly executed tool results.
            return generated_items

        if self._last_processed_response._pending_publication is not None:
            from .run_internal.blocked_output import _identity_sequence_start

            if (
                _identity_sequence_start(generated_items, self._last_processed_response.new_items)
                is not None
            ):
                return generated_items

        current_merge_marker = self._current_generated_items_merge_marker()
        if (
            current_merge_marker is not None
            and self._generated_items_last_processed_marker == current_merge_marker
        ):
            return generated_items

        seen_id_types: set[tuple[str, str]] = set()
        seen_call_ids: set[str] = set()
        seen_call_id_types: set[tuple[str, str]] = set()

        def _id_type_call(item: Any) -> tuple[str | None, str | None, str | None]:
            item_id = None
            item_type = None
            call_id = None
            if hasattr(item, "raw_item"):
                raw = item.raw_item
                if isinstance(raw, dict):
                    item_id = raw.get("id")
                    item_type = raw.get("type")
                    call_id = raw.get("call_id")
                else:
                    item_id = _get_attr(raw, "id")
                    item_type = _get_attr(raw, "type")
                    call_id = _get_attr(raw, "call_id")
            if item_id is None and hasattr(item, "id"):
                item_id = _get_attr(item, "id")
            if item_type is None and hasattr(item, "type"):
                item_type = _get_attr(item, "type")
            return item_id, item_type, call_id

        for existing in generated_items:
            item_id, item_type, call_id = _id_type_call(existing)
            if item_id and item_type:
                seen_id_types.add((item_id, item_type))
            if call_id and item_type:
                seen_call_id_types.add((call_id, item_type))
            elif call_id:
                seen_call_ids.add(call_id)

        for new_item in self._last_processed_response.new_items:
            item_id, item_type, call_id = _id_type_call(new_item)
            if call_id and item_type:
                if (call_id, item_type) in seen_call_id_types:
                    continue
            elif call_id and call_id in seen_call_ids:
                continue
            if item_id and item_type and (item_id, item_type) in seen_id_types:
                continue
            if item_id and item_type:
                seen_id_types.add((item_id, item_type))
            if call_id and item_type:
                seen_call_id_types.add((call_id, item_type))
            elif call_id:
                seen_call_ids.add(call_id)
            generated_items.append(new_item)

        if current_merge_marker is not None:
            self._generated_items_last_processed_marker = current_merge_marker
        return generated_items

    def to_json(
        self,
        *,
        context_serializer: ContextSerializer | None = None,
        strict_context: bool = False,
        include_tracing_api_key: bool = False,
    ) -> dict[str, Any]:
        """Serializes the run state to a JSON-compatible dictionary.

        Saves use 1.26 unless a feature needs a newer reader. Local MCP approval policies
        need 1.27. Strict MCP omissions, tool delivery records and pending compaction
        row IDs need 1.28. Provider items, saved effort updates, checkpoints, turn
        decisions and approvals awaiting their first Session save need 1.29.
        Pinned skill catalogs require schema 1.30.
        Deadline renewals, session reasoning IDs and shared sibling sandbox forks require 1.31.
        No format records who must finish a failed opt-in response or what
        results that response still owes. If the state needs that information,
        keep the in-memory RunState for retry or inspection.

        Args:
            context_serializer: Optional function to serialize non-mapping context values.
            strict_context: When True, require mapping contexts or a context_serializer.
            include_tracing_api_key: When True, include the tracing API key in the trace payload.

        Returns:
            A dictionary representation of the run state.

        Raises:
            UserError: If required state (agent, context) is missing, same-name agents
                cannot be distinguished, a skill or plugin owner cannot be identified, or saving
                would lose information needed to finish an interrupted response. For
                indistinguishable agents, use unique names before starting the run.
        """
        if self._requires_live_response():
            raise UserError(
                "Saving this RunState would lose information needed to finish the interrupted "
                "response. Keep the in-memory state for retry or inspection. Starting a new "
                "run may repeat completed tool calls."
            )

        if self._current_agent is None:
            raise UserError("Cannot serialize RunState: No current agent")
        if self._context is None:
            raise UserError("Cannot serialize RunState: No context")

        if self._starting_agent is not None and _has_ambiguous_agent_owners(
            _agent_identity_groups(self._starting_agent)
        ):
            raise UserError(_AMBIGUOUS_AGENT_OWNERS)

        from .run_internal.run_steps import NextStepInterruption

        agents = (
            _build_agent_identity_map(cast(Agent[Any], self._starting_agent))
            if self._starting_agent is not None
            else {}
        )
        if (
            self._starting_agent is not None
            and isinstance(self._current_step, NextStepInterruption)
            and _has_unsafe_declared_handoffs(self._starting_agent, agents)
        ):
            raise _UnresolvedComponentOwner(_AMBIGUOUS_DECLARED_HANDOFF)
        if self._starting_agent is not None and _unresolved_skill_owner(
            self._starting_agent, self._current_agent, agents
        ):
            raise _UnresolvedComponentOwner(
                "RunState cannot identify the active skill or plugin owner in the agent graph. "
                "Use declared targets with unique names before starting a persistable run."
            )
        agent_identity_keys_by_id = {id(agent): key for key, agent in agents.items()}
        # An unlisted target falls back to its name, but its decisions are omitted.
        # A shared wrapper may still carry a decision for the agent that owns that key.
        if (
            isinstance(self._current_step, NextStepInterruption)
            and self._current_agent.name in agents
            and id(self._current_agent) not in agent_identity_keys_by_id
        ):
            raise _UnresolvedComponentOwner(
                "Cannot save an ambiguous handoff destination. Include the actual target "
                "in the starting agent graph with a unique name before starting the run."
            )

        approvals_dict = self._serialize_approvals()
        tool_invocations = self._serialize_tool_invocations()
        hosted_mcp_approvals = self._serialize_hosted_mcp_approvals()
        model_responses = self._serialize_model_responses()
        original_input_serialized = self._serialize_original_input()
        context_payload, context_meta = self._serialize_context_payload(
            context_serializer=context_serializer,
            strict_context=strict_context,
        )

        context_entry: dict[str, Any] = {
            "usage": serialize_usage(self._context.usage),
            "approvals": approvals_dict,
            "tool_invocations": tool_invocations,
            "context": context_payload,
            # Preserve metadata so deserialization can warn when context types were erased.
            "context_meta": context_meta,
        }
        tool_input = self._serialize_tool_input(self._context.tool_input)
        if tool_input is not None:
            context_entry["tool_input"] = tool_input
        if hosted_mcp_approvals:
            context_entry["hosted_mcp_approvals"] = hosted_mcp_approvals

        function_tool_approvals = self._serialize_function_tool_approvals(agent_identity_keys_by_id)
        if function_tool_approvals:
            context_entry["function_tool_approvals"] = function_tool_approvals
        current_agent_entry = _serialize_agent_reference(
            cast(Agent[Any], self._current_agent),
            agent_identity_keys_by_id=agent_identity_keys_by_id,
        )
        generated_items = self._merge_generated_items_with_processed()

        result = {
            "$schemaVersion": CURRENT_SCHEMA_VERSION,
            "current_turn": self._current_turn,
            "current_agent": current_agent_entry,
            "original_input": original_input_serialized,
            "pending_input": self._serialize_input(self.pending_input),
            "model_responses": model_responses,
            "context": context_entry,
            "tool_use_tracker": copy.deepcopy(self._tool_use_tracker_snapshot),
            "max_turns": self._max_turns,
            "no_active_agent_run": True,
            "input_guardrail_results": _serialize_guardrail_results(
                self._input_guardrail_results,
                agent_identity_keys_by_id=agent_identity_keys_by_id,
            ),
            "output_guardrail_results": _serialize_guardrail_results(
                self._output_guardrail_results,
                agent_identity_keys_by_id=agent_identity_keys_by_id,
            ),
            "tool_input_guardrail_results": _serialize_tool_guardrail_results(
                self._tool_input_guardrail_results, type_label="tool_input"
            ),
            "tool_output_guardrail_results": _serialize_tool_guardrail_results(
                self._tool_output_guardrail_results, type_label="tool_output"
            ),
            "conversation_id": self._conversation_id,
            "previous_response_id": self._previous_response_id,
            "auto_previous_response_id": self._auto_previous_response_id,
            "generated_prompt_cache_key": self._generated_prompt_cache_key,
            "reasoning_item_id_policy": self._reasoning_item_id_policy,
            "nested_history_owned_session_item_refs": [
                {
                    "index": item_ref.session_index,
                    "digest": item_ref.digest,
                    "input_index": item_ref.input_index,
                }
                for item_ref in self._nested_history_owned_session_item_refs
            ],
            "generated_session_item_indexes": self._generated_session_item_indexes(generated_items),
        }

        current_response_generated_item_ownership = self._current_response_generated_item_ownership(
            generated_items
        )
        if current_response_generated_item_ownership is not None:
            result["current_response_generated_item_ownership"] = (
                current_response_generated_item_ownership
            )

        result["generated_items"] = [
            self._serialize_item(item, agent_identity_keys_by_id=agent_identity_keys_by_id)
            for item in generated_items
        ]
        result["session_items"] = [
            self._serialize_item(item, agent_identity_keys_by_id=agent_identity_keys_by_id)
            for item in list(self._session_items)
        ]
        result["current_step"] = self._serialize_current_step()
        result["last_model_response"] = _serialize_last_model_response(model_responses)
        result["last_processed_response"] = (
            self._serialize_processed_response(
                self._last_processed_response,
                agent_identity_keys_by_id=agent_identity_keys_by_id,
                context_serializer=context_serializer,
                strict_context=strict_context,
                include_tracing_api_key=include_tracing_api_key,
            )
            if self._last_processed_response is not None
            else None
        )
        policy_agents = [key for key, agent in agents.items() if _uses_local_mcp_approval(agent)]
        if (
            self._last_processed_response
            and not _uses_local_mcp_approval(self._current_agent)
            # A handoff can leave the previous agent's completed response on the state.
            and any(
                has_mcp_approval_policy(binding)
                and (
                    not policy_agents
                    or (record := self._context._tool_invocations.get(call_id)) is None
                    or not record.completed
                )
                for call_id, binding in self._last_processed_response.mcp_tool_bindings.items()
            )
        ):
            raise UserError("Restore the original local MCP approval policy before saving.")
        # Older writers could save timing input before checkpoint support. Label
        # new snapshots for safe replay even when that input is the only provider data.
        has_provider_items = _has_provider_items(result) or any(
            is_timing_input(item) for item in _run_state_raw_items(result)
        )
        result["current_turn_persisted_item_count"] = self._current_turn_persisted_item_count
        if self._pending_session_write is not None:
            result["pending_session_write"] = copy.deepcopy(self._pending_session_write)
        if self._session_reasoning_item_ids:
            # A handoff can replace or remove the original session history.
            retained = self._session_reasoning_item_ids.intersection(
                reasoning_item_ids(original_input_serialized)
            )
            if retained:
                result["session_reasoning_item_ids"] = sorted(retained)
        pin = _skill_pin(agents)
        has_catalog = pin is not None or any(
            "skill_catalog_digest" in child for child in _nested_run_states(result)
        )
        if (
            has_catalog
            or _has_sibling_forks(result)
            or "session_reasoning_item_ids" in result
            or has_provider_items
            or policy_agents
            or any("mcp_approval_agents" in child for child in _nested_run_states(result))
        ):
            result["mcp_approval_agents"] = policy_agents

        if has_catalog:
            result["skill_catalog_digest"] = pin

        # The outer snapshot must require a reader that understands all nested runs.
        if _requires_schema_1_31(result):
            result["$schemaVersion"] = RENEWAL_SCHEMA_VERSION
        elif has_catalog:
            result["$schemaVersion"] = SKILL_CATALOG_SCHEMA_VERSION
        elif has_provider_items:
            result["$schemaVersion"] = PROVIDER_ITEMS_SCHEMA_VERSION
        elif _has_response_metadata(result):
            result["$schemaVersion"] = RESPONSE_METADATA_SCHEMA_VERSION
        elif "mcp_approval_agents" in result:
            result["$schemaVersion"] = MCP_APPROVAL_SCHEMA_VERSION
        if self._requires_handoff_input_guardrails:
            result["requires_handoff_input_guardrails"] = True
        if self._terminal_unrecoverable or self._handoff_guardrails_pending:
            result["terminal_unrecoverable"] = True
        result["trace"] = self._serialize_trace_data(
            include_tracing_api_key=include_tracing_api_key
        )
        if self._sandbox is not None:
            from .sandbox._mount_security import (
                _raise_invalid_run_state_sandbox_envelope,
                sanitize_run_state_sandbox_mount_authority,
            )

            if not isinstance(self._sandbox, Mapping):
                self._sandbox = None
                _raise_invalid_run_state_sandbox_envelope()

            sanitized_sandbox, _redacted = sanitize_run_state_sandbox_mount_authority(self._sandbox)
            result["sandbox"] = sanitized_sandbox

        return result

    def _serialize_processed_response(
        self,
        processed_response: ProcessedResponse,
        *,
        agent_identity_keys_by_id: Mapping[int, str] | None = None,
        context_serializer: ContextSerializer | None = None,
        strict_context: bool = False,
        include_tracing_api_key: bool = False,
    ) -> dict[str, Any]:
        """Serialize a ProcessedResponse to JSON format.

        Args:
            processed_response: The ProcessedResponse to serialize.

        Returns:
            A dictionary representation of the ProcessedResponse.
        """

        action_groups = _serialize_tool_action_groups(processed_response)
        _serialize_pending_nested_agent_tool_runs(
            parent_state=self,
            function_entries=action_groups.get("functions", []),
            function_runs=processed_response.functions,
            agent_identity_keys_by_id=agent_identity_keys_by_id,
            scope_id=self._agent_tool_state_scope_id,
            context_serializer=context_serializer,
            strict_context=strict_context,
            include_tracing_api_key=include_tracing_api_key,
        )

        interruptions_data = [
            _serialize_tool_approval_interruption(
                interruption,
                include_tool_name=True,
                agent_identity_keys_by_id=agent_identity_keys_by_id,
            )
            for interruption in processed_response.interruptions
            if isinstance(interruption, ToolApprovalItem)
        ]

        result: dict[str, Any] = {
            "new_items": [
                self._serialize_item(item, agent_identity_keys_by_id=agent_identity_keys_by_id)
                for item in processed_response.new_items
            ],
            "tools_used": processed_response.tools_used,
            **action_groups,
            "interruptions": interruptions_data,
            "mcp_tool_bindings": {
                call_id: list(binding)
                for call_id, binding in processed_response.mcp_tool_bindings.items()
            },
        }
        if processed_response.skill_script_selections:
            result["skill_script_selections"] = dict(processed_response.skill_script_selections)
        if processed_response.tool_output_guardrail_result_start is not None:
            result["tool_output_guardrail_result_start"] = (
                processed_response.tool_output_guardrail_result_start
            )
        return result

    def _serialize_current_step(self) -> dict[str, Any] | None:
        """Serialize the current resumable step."""
        # Import at runtime to avoid circular import
        from .run_internal.run_steps import NextStepInterruption, NextStepRunAgain

        agent_identity_keys_by_id = (
            _build_agent_identity_keys_by_id(cast(Agent[Any], self._starting_agent))
            if self._starting_agent is not None
            else None
        )

        if isinstance(self._current_step, NextStepRunAgain):
            step = {"type": "next_step_run_again"}
            if self._current_step.checkpoint_reason is not None:
                step["checkpoint_reason"] = self._current_step.checkpoint_reason
            if self._current_step.renewal_input_id is not None:
                step["renewal_input_id"] = self._current_step.renewal_input_id
            return step

        if self._current_step is None or not isinstance(self._current_step, NextStepInterruption):
            return None

        interruptions_data = [
            _serialize_tool_approval_interruption(
                item,
                include_tool_name=item.tool_name is not None,
                agent_identity_keys_by_id=agent_identity_keys_by_id,
            )
            for item in self._current_step.interruptions
            if isinstance(item, ToolApprovalItem)
        ]

        interruption_step: dict[str, Any] = {
            "type": "next_step_interruption",
            "data": {
                "interruptions": interruptions_data,
                "response_accepted": self._current_step.response_accepted,
                "llm_end_hooks_started": self._current_step.llm_end_hooks_started,
            },
        }
        if self._current_step.awaiting_session_write:
            interruption_step["awaiting_session_write"] = True
        return interruption_step

    def _serialize_item(
        self,
        item: RunItem,
        *,
        agent_identity_keys_by_id: Mapping[int, str] | None = None,
    ) -> dict[str, Any]:
        """Serialize a run item to JSON-compatible dict."""
        raw_item_dict: Any = _serialize_raw_item_value(item.raw_item)

        result: dict[str, Any] = {
            "type": item.type,
            "raw_item": raw_item_dict,
            "agent": _serialize_agent_reference(
                item.agent,
                agent_identity_keys_by_id=agent_identity_keys_by_id,
            ),
        }

        if isinstance(item, InputItem):
            result["input_id"] = item.input_id
            result["raw_item"] = copy.deepcopy(raw_item_dict)

        # Add additional fields based on item type
        if hasattr(item, "output"):
            try:
                serialized_output = _ensure_json_compatible(_serialize_output_value(item.output))
            except Exception:
                serialized_output = str(item.output)
            result["output"] = serialized_output
        if hasattr(item, "source_agent"):
            result["source_agent"] = _serialize_agent_reference(
                item.source_agent,
                agent_identity_keys_by_id=agent_identity_keys_by_id,
            )
        if hasattr(item, "target_agent"):
            result["target_agent"] = _serialize_agent_reference(
                item.target_agent,
                agent_identity_keys_by_id=agent_identity_keys_by_id,
            )
        if hasattr(item, "tool_name") and item.tool_name is not None:
            result["tool_name"] = item.tool_name
        if hasattr(item, "tool_namespace") and item.tool_namespace is not None:
            result["tool_namespace"] = item.tool_namespace
        tool_lookup_key = serialize_function_tool_lookup_key(getattr(item, "tool_lookup_key", None))
        if tool_lookup_key is not None:
            result["tool_lookup_key"] = tool_lookup_key
        if getattr(item, "_allow_bare_name_alias", False):
            result["allow_bare_name_alias"] = True
        if hasattr(item, "description") and item.description is not None:
            result["description"] = item.description
        if hasattr(item, "title") and item.title is not None:
            result["title"] = item.title
        tool_origin = getattr(item, "tool_origin", None)
        if isinstance(tool_origin, ToolOrigin):
            result["tool_origin"] = tool_origin.to_json_dict()
        custom_data = getattr(item, "custom_data", None)
        if isinstance(custom_data, dict) and custom_data:
            result["custom_data"] = _ensure_json_compatible(custom_data)

        return result

    def _lookup_function_name(self, call_id: str) -> str:
        """Attempt to find the function name for the provided call_id."""
        if not call_id:
            return ""

        def _extract_name(raw: Any) -> str | None:
            if isinstance(raw, dict):
                candidate_call_id = cast(str | None, raw.get("call_id"))
                if candidate_call_id == call_id:
                    name_value = raw.get("name", "")
                    return str(name_value) if name_value else ""
            else:
                candidate_call_id = cast(str | None, _get_attr(raw, "call_id"))
                if candidate_call_id == call_id:
                    name_value = _get_attr(raw, "name", "")
                    return str(name_value) if name_value else ""
            return None

        # Search generated items first
        for run_item in self._generated_items:
            if run_item.type != "tool_call_item":
                continue
            name = _extract_name(run_item.raw_item)
            if name is not None:
                return name

        # Inspect last processed response
        if self._last_processed_response is not None:
            for run_item in self._last_processed_response.new_items:
                if run_item.type != "tool_call_item":
                    continue
                name = _extract_name(run_item.raw_item)
                if name is not None:
                    return name

        # Finally, inspect the original input list where the function call originated
        if isinstance(self._original_input, list):
            for input_item in self._original_input:
                if not isinstance(input_item, dict):
                    continue
                if input_item.get("type") != "function_call":
                    continue
                item_call_id = cast(str | None, input_item.get("call_id"))
                if item_call_id == call_id:
                    name_value = input_item.get("name", "")
                    return str(name_value) if name_value else ""

        return ""

    def to_string(
        self,
        *,
        context_serializer: ContextSerializer | None = None,
        strict_context: bool = False,
        include_tracing_api_key: bool = False,
    ) -> str:
        """Serializes the run state to a JSON string.

        Args:
            include_tracing_api_key: When True, include the tracing API key in the trace payload.

        Returns:
            JSON string representation of the run state.
        """
        return json.dumps(
            self.to_json(
                context_serializer=context_serializer,
                strict_context=strict_context,
                include_tracing_api_key=include_tracing_api_key,
            ),
            indent=2,
        )

    def set_trace(self, trace: Trace | None) -> None:
        """Capture trace metadata for serialization/resumption."""
        self._trace_state = TraceState.from_trace(trace)

    def _serialize_trace_data(self, *, include_tracing_api_key: bool) -> dict[str, Any] | None:
        if self._trace_state is None:
            return None
        return self._trace_state.to_json(include_tracing_api_key=include_tracing_api_key)

    def set_tool_use_tracker_snapshot(self, snapshot: Mapping[str, Sequence[str]] | None) -> None:
        """Store a copy of the serialized tool-use tracker data."""
        if not snapshot:
            self._tool_use_tracker_snapshot = {}
            return

        normalized: dict[str, list[str]] = {}
        for agent_name, tools in snapshot.items():
            if not isinstance(agent_name, str):
                continue
            normalized[agent_name] = [tool for tool in tools if isinstance(tool, str)]
        self._tool_use_tracker_snapshot = normalized

    def set_reasoning_item_id_policy(self, policy: Literal["preserve", "omit"] | None) -> None:
        """Store how reasoning item IDs should appear in next-turn model input."""
        self._reasoning_item_id_policy = policy

    def get_tool_use_tracker_snapshot(self) -> dict[str, list[str]]:
        """Return a defensive copy of the tool-use tracker snapshot."""
        return {
            agent_name: list(tool_names)
            for agent_name, tool_names in self._tool_use_tracker_snapshot.items()
        }

    @staticmethod
    async def from_string(
        initial_agent: Agent[Any],
        state_string: str,
        *,
        context_override: ContextOverride | None = None,
        context_deserializer: ContextDeserializer | None = None,
        strict_context: bool = False,
    ) -> RunState[Any, Agent[Any]]:
        """Deserializes a run state from a JSON string.

        This method is used to deserialize a run state from a string that was serialized using
        the `to_string()` method.

        Only deserialize state from trusted storage or after the application verifies the
        integrity and ownership of the complete snapshot. Serialized state includes tool
        approvals and pending tool calls; this method does not authenticate that state.
        Do not pass client-supplied state directly to this method. Keep the snapshot on the
        server and apply authorized approval decisions to that server-owned state instead.
        Neither `context_override` nor `strict_context` verifies snapshot integrity.

        Hook instance attributes do not identify agents in schema 1.21 or later.
        Same-name agents that cannot be distinguished without those attributes are
        rejected. Older snapshots are rejected if hook state could have changed
        their identity ordering. Keep fixed handoff destinations unchanged. When model
        settings can reorder namesakes, restoring approvals or resuming the next model
        turn requires enough recorded handoff evidence to identify one destination.
        Multiple possible destinations or a custom callback can prevent restoration
        even with the original graph.
        If your application can independently verify that an earlier custom handoff always
        selected one particular agent, you can supply a fixed `handoff()` to that agent with
        the same tool name in the restore graph. Do this only if fixed routing is also valid
        for future turns. A saved name alone cannot establish which agent was selected.
        When a run is ready for its next model call, restoration
        also rejects a handoff destination distinguishable only by graph traversal order.
        Use unique names before starting new persistable runs. Renaming agents
        does not repair an ambiguous existing checkpoint.

        Executing pending local MCP calls requires recipient bindings written by schema 1.18
        or later.
        Keep the application's MCP server configuration and ordering unchanged when resuming.
        Bindings detect changes in tool-list routing, not transport settings or credentials.
        Start a new run to replace a pending MCP call with a local function or handoff.
        Start a new run to execute an MCP call if an older snapshot lacks these bindings.

        Args:
            initial_agent: The initial agent (used to build agent map for resolution).
            state_string: The JSON string to deserialize.
            context_override: Optional context mapping or RunContextWrapper to use instead of the
                serialized context.
            context_deserializer: Optional function to rebuild non-mapping context values.
            strict_context: When True, require a deserializer or override for non-mapping contexts.

        Returns:
            A reconstructed RunState instance.

        Raises:
            UserError: If the string is invalid JSON or has incompatible schema version.
        """
        parse_error: BaseException | None = None
        try:
            state_json = json.loads(state_string)
        except json.JSONDecodeError as error:
            state_string = "<redacted>"
            _detach_source_exception_traceback(error)
            parse_error = UserError("Failed to parse run state JSON")
        except BaseException as error:
            state_string = "<redacted>"
            prepared_error = _prepare_data_redacted_error(error)
            if type(prepared_error) in {asyncio.CancelledError, KeyboardInterrupt, SystemExit}:
                parse_error = prepared_error
            else:
                parse_error = UserError("Failed to parse run state JSON")

        state_string = "<redacted>"
        if parse_error is not None:
            _mark_error_data_redacted(parse_error)
            initial_agent = cast(Any, None)
            context_override = None
            context_deserializer = None
            _raise_data_redacted_error(parse_error)

        safe_error: BaseException | None = None
        try:
            return await RunState.from_json(
                initial_agent=initial_agent,
                state_json=state_json,
                context_override=context_override,
                context_deserializer=context_deserializer,
                strict_context=strict_context,
            )
        except BaseException as error:
            trusted_error_message = _known_run_state_error_message(error)
            safe_error = _prepare_data_redacted_error(
                error,
                trusted_error_message=trusted_error_message,
            )

        state_json = cast(Any, None)
        initial_agent = cast(Any, None)
        context_override = None
        context_deserializer = None
        assert safe_error is not None
        _raise_data_redacted_error(safe_error)

    @staticmethod
    async def from_json(
        initial_agent: Agent[Any],
        state_json: dict[str, Any],
        *,
        context_override: ContextOverride | None = None,
        context_deserializer: ContextDeserializer | None = None,
        strict_context: bool = False,
    ) -> RunState[Any, Agent[Any]]:
        """Deserializes a run state from a JSON dictionary.

        This method is used to deserialize a run state from a dict that was created using
        the `to_json()` method.

        Only deserialize state from trusted storage or after the application verifies the
        integrity and ownership of the complete snapshot. Serialized state includes tool
        approvals and pending tool calls; this method does not authenticate that state.
        Do not pass client-supplied state directly to this method. Keep the snapshot on the
        server and apply authorized approval decisions to that server-owned state instead.
        Neither `context_override` nor `strict_context` verifies snapshot integrity.

        Hook instance attributes do not identify agents in schema 1.21 or later.
        Same-name agents that cannot be distinguished without those attributes are
        rejected. Older snapshots are rejected if hook state could have changed
        their identity ordering. Keep fixed handoff destinations unchanged. When model
        settings can reorder namesakes, restoring approvals or resuming the next model
        turn requires enough recorded handoff evidence to identify one destination.
        Multiple possible destinations or a custom callback can prevent restoration
        even with the original graph.
        If your application can independently verify that an earlier custom handoff always
        selected one particular agent, you can supply a fixed `handoff()` to that agent with
        the same tool name in the restore graph. Do this only if fixed routing is also valid
        for future turns. A saved name alone cannot establish which agent was selected.
        When a run is ready for its next model call, restoration
        also rejects a handoff destination distinguishable only by graph traversal order.
        Use unique names before starting new persistable runs. Renaming agents
        does not repair an ambiguous existing checkpoint.

        Executing pending local MCP calls requires recipient bindings written by schema 1.18
        or later.
        Keep the application's MCP server configuration and ordering unchanged when resuming.
        Bindings detect changes in tool-list routing, not transport settings or credentials.
        Start a new run to replace a pending MCP call with a local function or handoff.
        Start a new run to execute an MCP call if an older snapshot lacks these bindings.

        Args:
            initial_agent: The initial agent (used to build agent map for resolution).
            state_json: The JSON dictionary to deserialize.
            context_override: Optional context mapping or RunContextWrapper to use instead of the
                serialized context.
            context_deserializer: Optional function to rebuild non-mapping context values.
            strict_context: When True, require a deserializer or override for non-mapping contexts.

        Returns:
            A reconstructed RunState instance.

        Raises:
            UserError: If the dict has incompatible schema version.
        """
        restore_error: BaseException | None = None
        trusted_validation_errors: list[tuple[BaseException, str]] = []

        def validation_error_factory(
            message: str,
            error_type: RunStateValidationErrorType,
        ) -> RunStateValidationError:
            error = error_type(message)
            trusted_validation_errors.append((error, message))
            return error

        try:
            if not isinstance(state_json, dict):
                state_json = cast(Any, None)
                raise validation_error_factory("Run state JSON must be an object", UserError)

            _validate_run_state_json_value(state_json)

            _validate_saved_run_state_versions(state_json, validation_error_factory)
            from .sandbox._mount_security import sanitize_run_state_sandbox_mount_authority

            if "sandbox" in state_json:
                if not isinstance(state_json["sandbox"], Mapping):
                    state_json["sandbox"] = {}
                    raise validation_error_factory(
                        "RunState sandbox resume state has an invalid envelope",
                        ValueError,
                    )
                # Avoid retaining the payload in traceback locals after clearing state_json.
                state_json["sandbox"], _redacted = sanitize_run_state_sandbox_mount_authority(
                    state_json["sandbox"],
                    validation_error_factory=lambda message: cast(
                        ValueError,
                        validation_error_factory(message, ValueError),
                    ),
                )

            return await _build_run_state_from_json(
                initial_agent=initial_agent,
                state_json=state_json,
                context_override=context_override,
                context_deserializer=context_deserializer,
                strict_context=strict_context,
                validation_error_factory=validation_error_factory,
            )
        except BaseException as error:
            trusted_error_message = _trusted_run_state_validation_message(
                error,
                trusted_validation_errors,
            )
            restore_error = _prepare_data_redacted_error(
                error,
                trusted_error_message=trusted_error_message,
            )
            trusted_validation_errors.clear()

        state_json = cast(Any, None)
        initial_agent = cast(Any, None)
        context_override = None
        context_deserializer = None
        assert restore_error is not None
        _raise_data_redacted_error(restore_error)


# --------------------------
# Private helpers
# --------------------------


def _validate_run_state_json_value(value: object) -> None:
    """Validate the exact built-in JSON tree without invoking caller-defined protocols."""
    if type(value) is dict:
        for key, item in dict.items(cast(dict[object, object], value)):
            if type(key) is not str:
                raise TypeError("Run state JSON contains an unsupported value")
            _validate_run_state_json_value(item)
        return
    if type(value) is list:
        for item in list.__iter__(cast(list[object], value)):
            _validate_run_state_json_value(item)
        return
    if type(value) in {str, int, float, bool, type(None)}:
        return
    raise TypeError("Run state JSON contains an unsupported value")


def _get_attr(obj: Any, attr: str, default: Any = None) -> Any:
    """Return attribute value if present, otherwise the provided default."""
    return getattr(obj, attr, default)


def _describe_context_type(value: Any) -> str:
    """Summarize a context object for serialization metadata."""
    if value is None:
        return "none"
    if isinstance(value, Mapping):
        return "mapping"
    if hasattr(value, "model_dump"):
        return "pydantic"
    if dataclasses.is_dataclass(value):
        return "dataclass"
    return "custom"


def _context_class_path(value: Any) -> str | None:
    """Return module and qualname for debugging purposes."""
    if value is None:
        return None
    cls = value.__class__
    module = getattr(cls, "__module__", "")
    qualname = getattr(cls, "__qualname__", "")
    if not module or not qualname:
        return None
    return f"{module}:{qualname}"


def _build_context_meta(
    original_context: Any,
    *,
    serialized_via: str,
    requires_deserializer: bool,
    omitted: bool,
) -> dict[str, Any]:
    """Capture context serialization metadata for debugging and recovery hints."""
    original_type = _describe_context_type(original_context)
    meta: dict[str, Any] = {
        "original_type": original_type,
        "serialized_via": serialized_via,
        "requires_deserializer": requires_deserializer,
        "omitted": omitted,
    }
    class_path = _context_class_path(original_context)
    if class_path and original_type not in {"mapping", "none"}:
        # Store the class path for reference only; never auto-import it for safety.
        meta["class_path"] = class_path
    return meta


def _context_meta_requires_deserializer(context_meta: Mapping[str, Any] | None) -> bool:
    """Return True when metadata indicates a non-mapping context needs help to restore."""
    if not isinstance(context_meta, Mapping):
        return False
    if context_meta.get("omitted"):
        return True
    return bool(context_meta.get("requires_deserializer"))


def _context_meta_warning_message(context_meta: Mapping[str, Any] | None) -> str:
    """Build a warning message describing context deserialization requirements."""
    if not isinstance(context_meta, Mapping):
        return (
            "RunState context was serialized from a custom type; provide context_deserializer "
            "or context_override to restore it."
        )
    if context_meta.get("omitted"):
        return (
            "RunState context was omitted during serialization; provide context_override "
            "to supply it."
        )
    return (
        "RunState context requires explicit restoration; provide context_deserializer or "
        "context_override to restore it."
    )


def _transform_field_names(
    data: dict[str, Any] | list[Any] | Any, field_map: Mapping[str, str]
) -> Any:
    """Recursively remap field names using the provided mapping."""
    if isinstance(data, dict):
        transformed: dict[str, Any] = {}
        for key, value in data.items():
            mapped_key = field_map.get(key, key)
            if isinstance(value, dict | list):
                transformed[mapped_key] = _transform_field_names(value, field_map)
            else:
                transformed[mapped_key] = value
        return transformed

    if isinstance(data, list):
        return [
            _transform_field_names(item, field_map) if isinstance(item, dict | list) else item
            for item in data
        ]

    return data


def _serialize_raw_item_value(raw_item: Any) -> Any:
    """Return a serializable representation of a raw item."""
    if hasattr(raw_item, "model_dump"):
        return raw_item.model_dump(exclude_unset=True)
    if isinstance(raw_item, dict):
        return dict(raw_item)
    return raw_item


def _serialize_agent_reference(
    agent: Agent[Any],
    agent_identity_keys_by_id: Mapping[int, str] | None = None,
) -> dict[str, Any]:
    """Serialize an agent reference with an optional duplicate-name identity key."""
    entry: dict[str, Any] = {"name": agent.name}
    if agent_identity_keys_by_id is not None:
        identity = agent_identity_keys_by_id.get(id(agent))
        if identity is not None and identity != agent.name:
            entry["identity"] = identity
    return entry


def _ensure_json_compatible(value: Any) -> Any:
    try:
        return json.loads(json.dumps(value, default=str))
    except Exception:
        return str(value)


def _serialize_output_value(value: Any) -> Any:
    """Convert an output value, including containers of models, to plain data.

    ``_ensure_json_compatible`` stringifies anything ``json.dumps`` cannot handle, so
    Pydantic models and dataclasses nested in containers would otherwise degrade to
    their reprs instead of structured data. Sets and models nested inside dataclass
    instances intentionally keep the previous behavior and degrade through
    ``_ensure_json_compatible``'s string fallback.
    """
    if hasattr(value, "model_dump"):
        # ``output`` is the tool's actual return value, not a wire item, so keep fields
        # left at their defaults. ``exclude_unset`` would drop them and make the restored
        # ``.output`` disagree with the full model-facing ``raw_item``. Stay in Python
        # mode and let ``_ensure_json_compatible`` handle JSON conversion afterwards:
        # ``mode="json"`` raises on values like non-UTF-8 bytes, which would trip the
        # fallback and replace the whole structured output with an opaque string
        # instead of a dict.
        return value.model_dump()
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return dataclasses.asdict(value)
    if isinstance(value, dict):
        return {key: _serialize_output_value(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_serialize_output_value(item) for item in value]
    return value


def _serialize_tool_call_data(tool_call: Any) -> Any:
    """Convert a tool call to a serializable dictionary."""
    return _serialize_raw_item_value(tool_call)


def _serialize_tool_metadata(
    tool: Any,
    *,
    include_description: bool = False,
    include_params_schema: bool = False,
) -> dict[str, Any]:
    """Build a dictionary of tool metadata for serialization."""
    metadata: dict[str, Any] = {"name": tool.name if hasattr(tool, "name") else None}
    namespace = get_function_tool_namespace(tool)
    if namespace is not None:
        metadata["namespace"] = namespace
    qualified_name = get_function_tool_qualified_name(tool)
    if qualified_name is not None and qualified_name != metadata["name"]:
        metadata["qualifiedName"] = qualified_name
    lookup_key = serialize_function_tool_lookup_key(get_function_tool_lookup_key_for_tool(tool))
    if lookup_key is not None:
        metadata["lookupKey"] = lookup_key
    if include_description and hasattr(tool, "description"):
        metadata["description"] = tool.description
    if include_params_schema and hasattr(tool, "params_json_schema"):
        metadata["paramsJsonSchema"] = tool.params_json_schema
    return metadata


def _serialize_tool_actions(
    actions: Sequence[Any],
    *,
    tool_attr: str,
    wrapper_key: str,
    include_description: bool = False,
    include_params_schema: bool = False,
) -> list[dict[str, Any]]:
    """Serialize tool action runs that share the same structure."""
    from .run_internal.run_steps import ToolRunApplyPatchCall, ToolRunShellCall

    serialized_actions = []
    for action in actions:
        tool = getattr(action, tool_attr)
        tool_dict = _serialize_tool_metadata(
            tool,
            include_description=include_description,
            include_params_schema=include_params_schema,
        )
        if isinstance(action, (ToolRunShellCall, ToolRunApplyPatchCall)):
            # Restore by the name captured for approval even if the application renamed the tool.
            tool_dict["name"] = action._binding.name
        serialized_actions.append(
            {
                "tool_call": _serialize_tool_call_data(action.tool_call),
                wrapper_key: tool_dict,
            }
        )
    return serialized_actions


def _serialize_handoffs(handoffs: Sequence[Any]) -> list[dict[str, Any]]:
    """Serialize handoff tool calls."""
    serialized_handoffs = []
    for handoff in handoffs:
        handoff_target = handoff.handoff
        handoff_name = _get_attr(handoff_target, "tool_name") or _get_attr(handoff_target, "name")
        serialized_handoffs.append(
            {
                "tool_call": _serialize_tool_call_data(handoff.tool_call),
                "handoff": {"tool_name": handoff_name},
            }
        )
    return serialized_handoffs


def _serialize_mcp_approval_requests(requests: Sequence[Any]) -> list[dict[str, Any]]:
    """Serialize MCP approval requests in a consistent format."""
    serialized_requests = []
    for request in requests:
        request_item_dict = _serialize_raw_item_value(request.request_item)
        serialized_requests.append(
            {
                "request_item": {"raw_item": request_item_dict},
                "mcp_tool": {
                    "name": "hosted_mcp",
                    "server_label": request.request_item.server_label,
                },
            }
        )
    return serialized_requests


def _serialize_tool_approval_interruption(
    interruption: ToolApprovalItem,
    *,
    include_tool_name: bool,
    agent_identity_keys_by_id: Mapping[int, str] | None = None,
) -> dict[str, Any]:
    """Serialize a ToolApprovalItem interruption."""
    interruption_dict: dict[str, Any] = {
        "type": "tool_approval_item",
        "raw_item": _serialize_raw_item_value(interruption.raw_item),
        "agent": _serialize_agent_reference(
            interruption.agent,
            agent_identity_keys_by_id=agent_identity_keys_by_id,
        ),
    }
    if include_tool_name and interruption.tool_name is not None:
        interruption_dict["tool_name"] = interruption.tool_name
    if interruption.tool_namespace is not None:
        interruption_dict["tool_namespace"] = interruption.tool_namespace
    if interruption.tool_origin is not None:
        interruption_dict["tool_origin"] = interruption.tool_origin.to_json_dict()
    tool_lookup_key = serialize_function_tool_lookup_key(
        getattr(interruption, "tool_lookup_key", None)
    )
    if tool_lookup_key is not None:
        interruption_dict["tool_lookup_key"] = tool_lookup_key
    if interruption._allow_bare_name_alias:
        interruption_dict["allow_bare_name_alias"] = True
    return interruption_dict


def _tool_action_specs(
    processed_response: ProcessedResponse,
) -> list[tuple[str, list[Any], str, str, bool, bool]]:
    # Key, actions, tool attribute, wrapper key, description and parameters flags.
    return [
        (
            "functions",
            processed_response.functions,
            "function_tool",
            "tool",
            True,
            True,
        ),
        (
            "computer_actions",
            processed_response.computer_actions,
            "computer_tool",
            "computer",
            True,
            False,
        ),
        (
            "custom_tool_actions",
            processed_response.custom_tool_calls,
            "custom_tool",
            "custom_tool",
            True,
            False,
        ),
        (
            "local_shell_actions",
            processed_response.local_shell_calls,
            "local_shell_tool",
            "local_shell",
            True,
            False,
        ),
        (
            "shell_actions",
            processed_response.shell_calls,
            "shell_tool",
            "shell",
            True,
            False,
        ),
        (
            "apply_patch_actions",
            processed_response.apply_patch_calls,
            "apply_patch_tool",
            "apply_patch",
            True,
            False,
        ),
    ]


def _checkpoint_invocations(response: ProcessedResponse, agent: Agent[Any]) -> Iterator[Any]:
    """Yield the calls whose actions the checkpoint can restore for preflight."""
    from .sandbox.sandbox_agent import SandboxAgent

    # Handoffs are restored from agent.handoffs independently of tool discovery.
    for handoff in response.handoffs:
        yield handoff.tool_call

    # Only SDK discovery guarantees that the restored catalog includes fixed tools.
    discover = type(agent).get_all_tools
    if discover is not Agent.get_all_tools and discover is not SandboxAgent.get_all_tools:
        return

    # Restore resolves actions before a sandbox supplies its tools. Discovery and
    # conditional enablement can also omit a tool on that one lookup.
    tools = agent._local_tools()
    fixed_functions = {
        get_function_tool_lookup_key_for_tool(tool)
        for tool in tools
        if isinstance(tool, FunctionTool) and tool.is_enabled is True
    }
    for _, actions, tool_attr, *_ in _tool_action_specs(response):
        for action in actions:
            tool = getattr(action, tool_attr)
            if isinstance(tool, FunctionTool):
                # Prefetched MCP tools can have a distinct approval wrapper.
                if get_function_tool_lookup_key_for_tool(tool) not in fixed_functions:
                    continue
            elif not any(tool is configured for configured in tools):
                continue
            yield action.tool_call
    for request in response.mcp_approval_requests:
        if any(request.mcp_tool is configured for configured in tools):
            yield request.request_item


def _serialize_tool_action_groups(
    processed_response: ProcessedResponse,
) -> dict[str, list[dict[str, Any]]]:
    """Serialize tool-related action groups using a shared spec."""
    serialized: dict[str, list[dict[str, Any]]] = {
        key: _serialize_tool_actions(
            actions,
            tool_attr=tool_attr,
            wrapper_key=wrapper_key,
            include_description=include_description,
            include_params_schema=include_params_schema,
        )
        for (
            key,
            actions,
            tool_attr,
            wrapper_key,
            include_description,
            include_params_schema,
        ) in _tool_action_specs(processed_response)
    }
    serialized["handoffs"] = _serialize_handoffs(processed_response.handoffs)
    serialized["mcp_approval_requests"] = _serialize_mcp_approval_requests(
        processed_response.mcp_approval_requests
    )
    return serialized


def _validate_nested_checkpoint(functions: Sequence[ToolRunFunction], scope_id: str | None) -> None:
    """Check live resumes before copying any sibling or assigning new checkpoint scopes."""
    from .agent_tool_state import (
        _approval_owner_state,
        agent_tool_resume_has_mcp_approval,
        has_pending_agent_tool_run,
        peek_agent_tool_run_result,
    )

    for call in functions:
        pending = peek_agent_tool_run_result(call.tool_call, scope_id=scope_id)
        live = _approval_owner_state(pending, read_only=True)
        if not isinstance(live, RunState):
            continue
        # A detached checkpoint cannot represent these requirements without an interruption.
        if not live.get_interruptions():
            reason = None
            if live._has_checkpoint_requirement(include_unsettled=False):
                reason = "with handoff input guardrails"
                recovery = "Retry the original in-memory state with the required configuration."
            elif agent_tool_resume_has_mcp_approval(pending):
                reason = "after local MCP approval"
                recovery = "Retry the original in-memory state."
            if reason is not None:
                if not has_pending_agent_tool_run(pending):
                    recovery = (
                        "The child can no longer resume. The original parent state can continue "
                        "only if it already contains the child's result."
                    )
                raise UserError(f"Cannot save an interrupted nested resume {reason}. {recovery}")
        if live._last_processed_response is not None:
            _validate_nested_checkpoint(
                live._last_processed_response.functions, live._agent_tool_state_scope_id
            )


def _retirement_source(state: RunState[Any, Any], tool: FunctionTool) -> Agent[Any] | None:
    """Find the previous response owner without invoking tool discovery on a handoff."""
    root = state._starting_agent
    if root is None or tool.is_enabled is not True:
        return None
    sources = [agent for agent in _iter_agent_graph(root) if any(t is tool for t in agent.tools)]
    if len(sources) != 1:
        return None
    ambiguous = _get_ambiguous_agent_ids(root)
    if id(sources[0]) in ambiguous or id(tool._agent_instance) in ambiguous:
        return None
    return sources[0]


def _serialize_pending_nested_agent_tool_runs(
    *,
    parent_state: RunState[Any, Any],
    function_entries: Sequence[dict[str, Any]],
    function_runs: Sequence[Any],
    agent_identity_keys_by_id: Mapping[int, str] | None = None,
    scope_id: str | None = None,
    context_serializer: ContextSerializer | None = None,
    strict_context: bool = False,
    include_tracing_api_key: bool = False,
) -> None:
    """Attach serialized nested run state for pending agent-as-tool interruptions."""
    if not function_entries or not function_runs:
        return

    from .agent_tool_state import (
        _checkpoint_for_parent,
        _interruptions_for_checkpoint,
        peek_agent_tool_run_result,
    )

    _validate_nested_checkpoint(function_runs, scope_id)
    for entry, function_run in zip(function_entries, function_runs, strict=False):
        if receipt := getattr(function_run, "_sibling_fork", None):
            # A completed producer has no nested RunState to identify its workspace owner.
            agent = function_run.function_tool._agent_instance
            owner = (agent_identity_keys_by_id or {}).get(id(agent))
            if receipt.get("storage") == "retired":
                source = _retirement_source(parent_state, function_run.function_tool)
                source_key = (agent_identity_keys_by_id or {}).get(id(source))
                if owner is not None and source_key is not None:
                    entry["sibling_fork"] = dict(receipt, owner=owner, source=source_key)
            elif owner is not None:
                entry["sibling_fork"] = dict(receipt, owner=owner)
            else:
                raise _UnresolvedComponentOwner("Cannot identify the nested sandbox agent tool.")
        tool_call = getattr(function_run, "tool_call", None)
        if not isinstance(tool_call, ResponseFunctionToolCall):
            continue

        pending_run_result = peek_agent_tool_run_result(tool_call, scope_id=scope_id)
        if pending_run_result is None:
            continue

        interruptions = _interruptions_for_checkpoint(pending_run_result)
        if interruptions is None:
            continue

        protected = any(
            isinstance(item, ToolApprovalItem) and item._mcp_request_id is not None
            for item in interruptions
        )
        try:
            nested_state = _checkpoint_for_parent(pending_run_result, detach=False)
        except Exception:
            if strict_context or protected:
                raise
            logger.warning(
                "Failed to capture nested agent run state for tool call %s.",
                tool_call.call_id,
            )
            continue

        if not isinstance(nested_state, RunState):
            continue
        if nested_state is parent_state:
            # Defensive guard against accidental self-referential serialization loops.
            continue

        try:
            entry["agent_run_state"] = nested_state.to_json(
                context_serializer=context_serializer,
                strict_context=strict_context,
                include_tracing_api_key=include_tracing_api_key,
            )
        except _UnresolvedComponentOwner:
            raise
        except Exception:
            if (
                strict_context
                or protected
                or nested_state._has_checkpoint_requirement(include_unsettled=True)
                or any(
                    _uses_local_mcp_approval(agent)
                    for agent in _iter_agent_graph(cast(Agent[Any], nested_state._starting_agent))
                )
            ):
                raise
            logger.warning(
                "Failed to serialize nested agent run state for tool call %s.",
                tool_call.call_id,
            )


def _existing_child_state(pending: object) -> RunState | None:
    if isinstance(pending, _SerializedAgentToolRunResult):
        return pending._state
    return _approval_owner_state(pending, read_only=True)


class _SerializedAgentToolRunResult:
    """Minimal run-result wrapper used to restore nested agent-as-tool resumptions."""

    def __init__(self, state: RunState[Any, Agent[Any]]) -> None:
        self._state = state
        self.interruptions = list(state.get_interruptions())
        self.final_output = None

    def to_state(self) -> RunState[Any, Agent[Any]]:
        return self._state


@dataclass(frozen=True)
class _DeserializedFunctionAction:
    """Keep a function action with its normalized nested run state, if present."""

    action: ToolRunFunction
    nested_agent_run_state_data: Mapping[str, Any] | None


def _serialize_guardrail_payload(value: Any) -> Any:
    """Preserve structured payloads without losing best-effort serialization."""
    try:
        value = _serialize_output_value(value)
    except Exception:
        # Retain the original payload for the existing JSON/string fallback.
        pass
    return _ensure_json_compatible(value)


def _serialize_guardrail_results(
    results: Sequence[InputGuardrailResult | OutputGuardrailResult],
    *,
    agent_identity_keys_by_id: Mapping[int, str] | None = None,
) -> list[dict[str, Any]]:
    """Serialize guardrail results for persistence."""
    serialized: list[dict[str, Any]] = []
    for result in results:
        entry = {
            "guardrail": {
                "type": "output" if isinstance(result, OutputGuardrailResult) else "input",
                "name": result.guardrail.name,
            },
            "output": {
                "tripwireTriggered": result.output.tripwire_triggered,
                "outputInfo": _serialize_guardrail_payload(result.output.output_info),
            },
        }
        if isinstance(result, OutputGuardrailResult):
            entry["agentOutput"] = _serialize_guardrail_payload(result.agent_output)
            entry["agent"] = _serialize_agent_reference(
                result.agent,
                agent_identity_keys_by_id=agent_identity_keys_by_id,
            )
        serialized.append(entry)
    return serialized


def _serialize_tool_guardrail_results(
    results: Sequence[ToolInputGuardrailResult | ToolOutputGuardrailResult],
    *,
    type_label: Literal["tool_input", "tool_output"],
) -> list[dict[str, Any]]:
    """Serialize tool guardrail results for persistence."""
    serialized: list[dict[str, Any]] = []
    for result in results:
        guardrail_name = (
            result.guardrail.get_name()
            if hasattr(result.guardrail, "get_name")
            else getattr(result.guardrail, "name", None)
        )
        serialized.append(
            {
                "guardrail": {"type": type_label, "name": guardrail_name},
                "output": {
                    "outputInfo": _serialize_guardrail_payload(result.output.output_info),
                    "behavior": result.output.behavior,
                },
            }
        )
    return serialized


def _serialize_last_model_response(model_responses: list[dict[str, Any]]) -> Any:
    """Return the last serialized model response, if any."""
    if not model_responses:
        return None
    return model_responses[-1]


def _build_named_tool_map(
    tools: Sequence[Any], tool_type: type[Any]
) -> dict[NamedToolLookupKey, Any]:
    """Build a name-indexed map for tools of a given type."""
    if tool_type is FunctionTool:
        return cast(
            dict[NamedToolLookupKey, Any],
            build_function_tool_lookup_map(
                [tool for tool in tools if isinstance(tool, FunctionTool)]
            ),
        )

    tool_map: dict[NamedToolLookupKey, Any] = {}
    for tool in tools:
        if not isinstance(tool, tool_type) or not hasattr(tool, "name"):
            continue
        tool_name = getattr(tool, "name", None)
        if not isinstance(tool_name, str) or not tool_name:
            continue
        tool_map[tool_name] = tool
        if tool_type is ComputerTool:
            # Persisted runs may contain either the released preview name or the GA alias from
            # newer branches. Mirror both so either payload restores against the local tool.
            if tool_name == "computer":
                tool_map["computer_use_preview"] = tool
            elif tool_name == "computer_use_preview":
                tool_map["computer"] = tool
    return tool_map


def _build_hosted_mcp_tool_map(tools: Sequence[Any]) -> dict[str, HostedMCPTool]:
    """Build a server-label-indexed map for hosted MCP tools."""
    tool_map: dict[str, HostedMCPTool] = {}
    for tool in tools:
        if not isinstance(tool, HostedMCPTool):
            continue
        server_label = tool.tool_config.get("server_label")
        if isinstance(server_label, str) and server_label:
            tool_map[server_label] = tool
    return tool_map


def _build_handoffs_map(current_agent: Agent[Any]) -> dict[str, Handoff[Any, Agent[Any]]]:
    """Map handoff tool names to their definitions for quick lookup."""
    handoffs_map: dict[str, Handoff[Any, Agent[Any]]] = {}
    if not hasattr(current_agent, "handoffs"):
        return handoffs_map

    for handoff_item in current_agent.handoffs:
        if isinstance(handoff_item, Agent):
            handoff_item = create_handoff(handoff_item)
        elif not isinstance(handoff_item, Handoff):
            continue
        handoff_name = getattr(handoff_item, "tool_name", None) or getattr(
            handoff_item, "name", None
        )
        if handoff_name:
            handoffs_map[handoff_name] = handoff_item
    return handoffs_map


def _restore_nested_approval_owners(
    state: RunState[Any],
    current_agent: Agent[Any],
    interruptions: list[ToolApprovalItem],
    groups: list[set[int]],
) -> bool:
    """Rebuild propagated questions from the independently restored child checkpoints."""
    group_by_agent = {peer: index for index, group in enumerate(groups) for peer in group}

    def question(item: ToolApprovalItem) -> tuple[int, tuple[str, str, str]] | None:
        group_id = group_by_agent.get(id(item.agent))
        if group_id is None:
            return None
        identity = tool_invocation_identity(
            item.raw_item, tool_lookup_key=item.tool_lookup_key, tool_name=item.tool_name
        )
        return (group_id, identity) if identity is not None else None

    positions: dict[tuple[int, tuple[str, str, str]], deque[int]] = {}
    for index, item in enumerate(interruptions):
        if item.agent is current_agent or id(item.agent) not in group_by_agent:
            continue
        key = question(item)
        if key is None:
            return False
        positions.setdefault(key, deque()).append(index)
    if not positions:
        return True

    # Call IDs are local to each child. Restore the complete set in outer call
    # order, retaining each child's own request even when the leaf calls coincide.
    for child in state._child_checkpoints(active_only=False):
        for candidate in child.get_interruptions():
            key = question(candidate)
            if key is None or key not in positions:
                continue
            indexes = positions[key]
            if not indexes:
                return False
            interruptions[indexes.popleft()] = candidate
    return not any(positions.values())


def _wrapper_state(context: RunContextWrapper[Any]) -> tuple[Any, ...]:
    """Capture the SDK fields that a successful nested restore would replace."""
    from .agent_tool_state import get_agent_tool_state_scope

    return (
        get_agent_tool_state_scope(context),
        id(context.tool_input),
        context.usage,
        {key: vars(record) for key, record in context._approvals.items()},
        {key: vars(invocation) for key, invocation in context._tool_invocations.items()},
        context._restored_unbound_approval_call_ids,
        context._allow_legacy_approval_binding_reconstruction,
    )


_StagedContexts = dict[RunContextWrapper[Any], tuple[RunContextWrapper[Any], tuple[Any, ...]]]


def _publish_restored_contexts(state: RunState[Any], staged: _StagedContexts) -> None:
    """Publish only reachable checkpoints after all nested owner checks succeed."""
    from .agent_tool_state import set_agent_tool_state_scope

    context = state._context
    if context is not None and context in staged:
        original, before = staged[context]
        # Tool discovery can suspend. Keep this checkpoint independent if another
        # run has used the supplied wrapper in the meantime.
        if _wrapper_state(original) == before:
            context._share_tool_state_with(original)
            original.usage = context.usage
            original.tool_input = context.tool_input
            set_agent_tool_state_scope(original, state._agent_tool_state_scope_id)
            state._context = original
    for child in state._child_checkpoints(active_only=False):
        _publish_restored_contexts(child, staged)


async def _restore_pending_nested_agent_tool_runs(
    *,
    current_agent: Agent[Any],
    function_actions: Sequence[_DeserializedFunctionAction],
    scope_id: str | None = None,
    context_deserializer: ContextDeserializer | None = None,
    staged_contexts: _StagedContexts | None = None,
    strict_context: bool = False,
    validation_error_factory: RunStateValidationErrorFactory = _default_run_state_validation_error,
) -> None:
    """Rehydrate nested agent-as-tool run state into the ephemeral tool-call cache."""
    if not function_actions:
        return

    from .agent_tool_state import drop_agent_tool_run_result, record_agent_tool_run_result

    for function_action in function_actions:
        nested_state_data = function_action.nested_agent_run_state_data
        if nested_state_data is None:
            continue

        tool_call = function_action.action.tool_call
        if not isinstance(tool_call, ResponseFunctionToolCall):
            continue

        # A nested run serializes agent references relative to the agent tool's own agent,
        # so that agent must also be the root when the references are resolved again.
        nested_root_agent = function_action.action.function_tool._agent_instance
        if not isinstance(nested_root_agent, Agent):
            nested_root_agent = current_agent

        try:
            nested_state = await _build_run_state_from_json(
                initial_agent=nested_root_agent,
                state_json=dict(nested_state_data),
                context_deserializer=context_deserializer,
                staged_contexts=staged_contexts,
                strict_context=strict_context,
                validation_error_factory=validation_error_factory,
            )
        except Exception as error:
            # A lost child approval cannot be recovered by resuming the parent alone.
            if (
                strict_context
                or _known_run_state_error_message(error)
                in (_MISSING_HOSTED_MCP_SERVER, _AMBIGUOUS_HANDOFF_DESTINATION)
                or any(_protected_run_states(nested_state_data))
            ):
                raise
            logger.warning(
                "Failed to deserialize nested agent run state for tool call %s.",
                tool_call.call_id,
            )
            continue

        pending_result = _SerializedAgentToolRunResult(nested_state)
        if not pending_result.interruptions:
            continue

        # Replace any stale cache entry with the same signature so resumed runs do not read
        # older pending interruptions after consuming this restored entry.
        drop_agent_tool_run_result(tool_call, scope_id=scope_id)
        record_agent_tool_run_result(tool_call, cast(Any, pending_result), scope_id=scope_id)


async def _deserialize_processed_response(
    processed_response_data: dict[str, Any],
    current_agent: Agent[Any],
    context: RunContextWrapper[Any],
    agent_map: dict[str, Agent[Any]],
    *,
    agent_identity_map: Mapping[str, Agent[Any]] | None = None,
    advanced_turn: bool = False,
    scope_id: str | None = None,
    context_deserializer: ContextDeserializer | None = None,
    staged_contexts: _StagedContexts | None = None,
    strict_context: bool = False,
    program_call_ids: Collection[str] = (),
    completed_program_call_ids: Collection[str] = (),
    validation_error_factory: RunStateValidationErrorFactory = _default_run_state_validation_error,
) -> ProcessedResponse:
    """Deserialize a ProcessedResponse from JSON data.

    Args:
        processed_response_data: Serialized ProcessedResponse dictionary.
        current_agent: The current agent (used to get tools and handoffs).
        context: The run context wrapper.
        agent_map: Map of agent names to agents.

    Returns:
        A reconstructed ProcessedResponse instance.
    """
    new_items = _deserialize_items(
        processed_response_data.get("new_items", []),
        agent_map,
        agent_identity_map=agent_identity_map,
        validation_error_factory=validation_error_factory,
    )

    saved_bindings = processed_response_data.get("mcp_tool_bindings", {})
    mcp_tool_bindings = {
        call_id: cast(MCPToolBinding, tuple(binding))
        for call_id, binding in saved_bindings.items()
        if isinstance(binding, list)
    }
    # Restore reservations before discovery can yield, even for accepted responses
    # that were saved before the first interruption.
    for call_id, binding in mcp_tool_bindings.items():
        record = context._tool_invocations.get(call_id)
        if has_mcp_approval_policy(binding) and record is not None and not record.completed:
            record.reserve_mcp_request()

    if hasattr(current_agent, "get_all_tools"):
        all_tools = await current_agent.get_all_tools(context)
    else:
        all_tools = []

    tools_map = _build_named_tool_map(all_tools, FunctionTool)
    computer_tools_map = _build_named_tool_map(all_tools, ComputerTool)
    custom_tools_map = _build_named_tool_map(all_tools, CustomTool)
    local_shell_tools_map = _build_named_tool_map(all_tools, LocalShellTool)
    shell_tools_map = _build_named_tool_map(all_tools, ShellTool)
    apply_patch_tools_map = _build_named_tool_map(all_tools, ApplyPatchTool)
    mcp_tools_map = _build_hosted_mcp_tool_map(all_tools)
    handoffs_map = _build_handoffs_map(current_agent)
    programmatic_tool_present = any(
        isinstance(tool, ProgrammaticToolCallingTool) for tool in all_tools
    )

    from .run_internal.run_steps import (
        ProcessedResponse,
        ToolRunApplyPatchCall,
        ToolRunComputerAction,
        ToolRunCustom,
        ToolRunFunction,
        ToolRunHandoff,
        ToolRunLocalShellCall,
        ToolRunMCPApprovalRequest,
        ToolRunShellCall,
    )

    def _ensure_restored_tool_call_allowed(
        *,
        tool_call: Any,
        allowed_callers: Sequence[ToolCaller] | None,
        tool_name: str,
    ) -> None:
        ensure_programmatic_tool_call_parent(
            tool_call=tool_call,
            programmatic_tool_present=programmatic_tool_present,
            program_call_ids=program_call_ids,
            completed_program_call_ids=completed_program_call_ids,
            agent_name=current_agent.name,
        )
        ensure_tool_caller_allowed(
            tool_call=tool_call,
            allowed_callers=allowed_callers,
            tool_name=tool_name,
            agent_name=current_agent.name,
        )

    def _deserialize_actions(
        entries: list[dict[str, Any]],
        *,
        tool_key: str,
        tool_map: Mapping[NamedToolLookupKey, Any],
        call_parser: Callable[[dict[str, Any]], Any],
        action_factory: Callable[[Any, Any], TAction],
        name_resolver: Callable[[Mapping[str, Any]], NamedToolLookupKey | None] | None = None,
    ) -> list[TAction]:
        """Deserialize tool actions with shared structure."""
        deserialized: list[TAction] = []
        for entry in entries or []:
            tool_container = entry.get(tool_key, {}) if isinstance(entry, Mapping) else {}
            if name_resolver is not None:
                tool_name = name_resolver(entry)
            else:
                if isinstance(tool_container, Mapping):
                    tool_name = tool_container.get("name")
                else:
                    tool_name = None
            tool = tool_map.get(tool_name) if tool_name else None
            if (
                tool is None
                and name_resolver is None
                and isinstance(tool_container, Mapping)
                and not isinstance(tool_container.get("namespace"), str)
            ):
                bare_name = tool_container.get("name")
                if isinstance(bare_name, str):
                    bare_lookup_key = get_function_tool_lookup_key(bare_name)
                    if bare_lookup_key is not None:
                        tool = tool_map.get(bare_lookup_key)
            if tool is None:
                continue

            tool_call_data_raw = entry.get("tool_call", {}) if isinstance(entry, Mapping) else {}
            tool_call_data = (
                dict(tool_call_data_raw) if isinstance(tool_call_data_raw, Mapping) else {}
            )
            try:
                tool_call = call_parser(tool_call_data)
            except Exception:
                continue
            if isinstance(tool, Handoff):
                permission_tool_name = getattr(tool, "tool_name", getattr(tool, "name", "handoff"))
            else:
                permission_tool_name = getattr(tool, "name", str(tool_name))
            _ensure_restored_tool_call_allowed(
                tool_call=tool_call,
                allowed_callers=getattr(tool, "allowed_callers", None),
                tool_name=permission_tool_name,
            )
            deserialized.append(action_factory(tool_call, tool))
        return deserialized

    def _parse_with_adapter(adapter: TypeAdapter[Any], data: dict[str, Any]) -> Any:
        try:
            return adapter.validate_python(data)
        except ValidationError:
            return data

    def _parse_apply_patch_call(data: dict[str, Any]) -> Any:
        try:
            return ResponseFunctionToolCall.model_validate(data, by_name=True)
        except Exception:
            return data

    def _deserialize_action_groups() -> tuple[
        dict[str, list[Any]], list[_DeserializedFunctionAction]
    ]:
        def _resolve_handoff_tool_name(data: Mapping[str, Any]) -> NamedToolLookupKey | None:
            handoff_data = data.get("handoff", {})
            if not isinstance(handoff_data, Mapping):
                return None
            tool_name = handoff_data.get("tool_name")
            return cast(
                NamedToolLookupKey | None, tool_name if isinstance(tool_name, str) else None
            )

        def _resolve_function_tool_name(data: Mapping[str, Any]) -> FunctionToolLookupKey | None:
            tool_data = data.get("tool", {})
            if isinstance(tool_data, Mapping):
                lookup_key = deserialize_function_tool_lookup_key(tool_data.get("lookupKey"))
                if lookup_key is not None:
                    return lookup_key

            tool_call_data = data.get("tool_call", {})
            if isinstance(tool_call_data, Mapping):
                lookup_key = get_function_tool_lookup_key(
                    cast(str | None, tool_call_data.get("name")),
                    cast(str | None, tool_call_data.get("namespace")),
                )
                if lookup_key is not None:
                    return lookup_key

            if not isinstance(tool_data, Mapping):
                return None
            return get_function_tool_lookup_key(
                cast(str | None, tool_data.get("name")),
                cast(str | None, tool_data.get("namespace")),
            )

        def _deserialize_function_actions() -> list[_DeserializedFunctionAction]:
            """Deserialize function actions and normalize their optional nested run state."""
            deserialized: list[_DeserializedFunctionAction] = []
            for entry in processed_response_data.get("functions", []):
                if not isinstance(entry, Mapping):
                    continue
                tool_name = _resolve_function_tool_name(entry)
                function_tool = tools_map.get(tool_name) if tool_name else None
                has_fork = "sibling_fork" in entry
                raw_receipt = entry.get("sibling_fork")
                receipt = raw_receipt if isinstance(raw_receipt, Mapping) else {}
                owner = receipt.get("owner")
                # Durable and legacy checkpoints omit storage. Only explicit markers
                # can identify a temporary copy or a pending cleanup.
                storage = receipt.get("storage")
                if "storage" in receipt and storage not in ("temporary", "retired"):
                    raise validation_error_factory(_INVALID_SIBLING_STORAGE, UserError)
                optional = storage == "retired"
                if advanced_turn and optional:
                    # The delegate owns the next model call. Only the original static wrapper
                    # can supply the storage binding for the previous response.
                    source_key = receipt.get("source")
                    source = (
                        agent_identity_map.get(source_key)
                        if agent_identity_map is not None and isinstance(source_key, str)
                        else None
                    )
                    matches = [
                        candidate
                        for candidate in (source.tools if source is not None else ())
                        if isinstance(candidate, FunctionTool)
                        and candidate.is_enabled is True
                        and get_function_tool_lookup_key_for_tool(candidate) == tool_name
                    ]
                    function_tool = matches[0] if len(matches) == 1 else None
                if function_tool is None or (
                    has_fork
                    and (
                        not function_tool._is_agent_tool
                        or not isinstance(owner, str)
                        or agent_identity_map is None
                        or agent_identity_map.get(owner) is not function_tool._agent_instance
                    )
                ):
                    # A retired copy no longer supplies a checkpoint or competes for publication.
                    if (has_fork and not optional) or any(
                        _protected_run_states(entry.get("agent_run_state"))
                    ):
                        raise validation_error_factory(
                            "Cannot restore a protected nested agent tool. Provide the matching "
                            "tool on the parent when loading the state, or retry the original "
                            "in-memory state.",
                            UserError,
                        )
                    continue

                tool_call_data_raw = entry.get("tool_call", {})
                tool_call_data = (
                    dict(tool_call_data_raw) if isinstance(tool_call_data_raw, Mapping) else {}
                )
                try:
                    # RunState stores Python field names, including alias-only provider fields.
                    tool_call = ResponseFunctionToolCall.model_validate(
                        tool_call_data, by_name=True
                    )
                except Exception:
                    if has_fork or any(_protected_run_states(entry.get("agent_run_state"))):
                        raise
                    continue
                _ensure_restored_tool_call_allowed(
                    tool_call=tool_call,
                    allowed_callers=function_tool.allowed_callers,
                    tool_name=(
                        get_function_tool_qualified_name(function_tool) or function_tool.name
                    ),
                )

                nested_state_data = entry.get("agent_run_state")
                deserialized.append(
                    _DeserializedFunctionAction(
                        action=ToolRunFunction(
                            tool_call=tool_call,
                            function_tool=function_tool,
                            _sibling_fork=dict(entry.get("sibling_fork", {})),
                        ),
                        nested_agent_run_state_data=(
                            nested_state_data if isinstance(nested_state_data, Mapping) else None
                        ),
                    )
                )
            return deserialized

        action_specs: list[
            tuple[
                str,
                str,
                Mapping[Any, Any],
                Callable[[dict[str, Any]], Any],
                Callable[[Any, Any], Any],
                Callable[[Mapping[str, Any]], NamedToolLookupKey | None] | None,
            ]
        ] = [
            (
                "handoffs",
                "handoff",
                handoffs_map,
                lambda data: ResponseFunctionToolCall.model_validate(data, by_name=True),
                lambda tool_call, handoff: ToolRunHandoff(tool_call=tool_call, handoff=handoff),
                _resolve_handoff_tool_name,
            ),
            (
                "computer_actions",
                "computer",
                computer_tools_map,
                lambda data: ResponseComputerToolCall(**data),
                lambda tool_call, computer_tool: ToolRunComputerAction(
                    tool_call=tool_call, computer_tool=computer_tool
                ),
                None,
            ),
            (
                "custom_tool_actions",
                "custom_tool",
                custom_tools_map,
                lambda data: ResponseCustomToolCall(**data),
                lambda tool_call, custom_tool: ToolRunCustom(
                    tool_call=tool_call, custom_tool=custom_tool
                ),
                None,
            ),
            (
                "local_shell_actions",
                "local_shell",
                local_shell_tools_map,
                lambda data: _parse_with_adapter(_LOCAL_SHELL_CALL_ADAPTER, data),
                lambda tool_call, local_shell_tool: ToolRunLocalShellCall(
                    tool_call=tool_call, local_shell_tool=local_shell_tool
                ),
                None,
            ),
            (
                "shell_actions",
                "shell",
                shell_tools_map,
                lambda data: _parse_with_adapter(_LOCAL_SHELL_CALL_ADAPTER, data),
                lambda tool_call, shell_tool: ToolRunShellCall(
                    tool_call=tool_call, shell_tool=shell_tool
                ),
                None,
            ),
            (
                "apply_patch_actions",
                "apply_patch",
                apply_patch_tools_map,
                _parse_apply_patch_call,
                lambda tool_call, apply_patch_tool: ToolRunApplyPatchCall(
                    tool_call=tool_call, apply_patch_tool=apply_patch_tool
                ),
                None,
            ),
        ]

        function_actions = _deserialize_function_actions()
        action_groups: dict[str, list[Any]] = {
            "functions": [function_action.action for function_action in function_actions]
        }
        for (
            key,
            tool_key,
            tool_map,
            call_parser,
            action_factory,
            name_resolver,
        ) in action_specs:
            action_groups[key] = _deserialize_actions(
                processed_response_data.get(key, []),
                tool_key=tool_key,
                tool_map=tool_map,
                call_parser=call_parser,
                action_factory=action_factory,
                name_resolver=name_resolver,
            )
        return action_groups, function_actions

    action_groups, function_actions = _deserialize_action_groups()
    handoffs = action_groups["handoffs"]
    functions = action_groups["functions"]
    computer_actions = action_groups["computer_actions"]
    custom_tool_actions = action_groups["custom_tool_actions"]
    local_shell_actions = action_groups["local_shell_actions"]
    shell_actions = action_groups["shell_actions"]
    apply_patch_actions = action_groups["apply_patch_actions"]

    await _restore_pending_nested_agent_tool_runs(
        current_agent=current_agent,
        function_actions=function_actions,
        scope_id=scope_id,
        context_deserializer=context_deserializer,
        staged_contexts=staged_contexts,
        strict_context=strict_context,
        validation_error_factory=validation_error_factory,
    )

    mcp_approval_requests: list[ToolRunMCPApprovalRequest] = []
    for request_data in processed_response_data.get("mcp_approval_requests", []):
        request_item_data = request_data.get("request_item", {})
        raw_item_data = (
            request_item_data.get("raw_item", {}) if isinstance(request_item_data, Mapping) else {}
        )
        request_item_adapter: TypeAdapter[McpApprovalRequest] = TypeAdapter(McpApprovalRequest)
        request_item = request_item_adapter.validate_python(raw_item_data)

        mcp_tool_data = request_data.get("mcp_tool", {})
        if not mcp_tool_data:
            continue

        mcp_tool = mcp_tools_map.get(request_item.server_label)

        if mcp_tool is not None:
            _ensure_restored_tool_call_allowed(
                tool_call=request_item,
                allowed_callers=mcp_tool.tool_config.get("allowed_callers"),
                tool_name=mcp_tool.name,
            )
            mcp_approval_requests.append(
                ToolRunMCPApprovalRequest(
                    request_item=request_item,
                    mcp_tool=mcp_tool,
                )
            )

    interruptions: list[ToolApprovalItem] = []
    for interruption_data in processed_response_data.get("interruptions", []):
        approval_item = _deserialize_tool_approval_item(
            interruption_data,
            agent_map=agent_map,
            agent_identity_map=agent_identity_map,
            fallback_agent=current_agent,
            validation_error_factory=validation_error_factory,
        )
        if approval_item is not None:
            interruptions.append(approval_item)

    guardrail_start = processed_response_data.get("tool_output_guardrail_result_start")
    if guardrail_start is not None and (type(guardrail_start) is not int or guardrail_start < 0):
        raise validation_error_factory("Invalid tool output guardrail result boundary", UserError)

    selections = processed_response_data.get("skill_script_selections", {})
    if not isinstance(selections, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in selections.items()
    ):
        raise UserError("Invalid skill script selections.")
    return ProcessedResponse(
        skill_script_selections=selections,
        new_items=new_items,
        handoffs=handoffs,
        functions=functions,
        computer_actions=computer_actions,
        custom_tool_calls=custom_tool_actions,
        local_shell_calls=local_shell_actions,
        shell_calls=shell_actions,
        apply_patch_calls=apply_patch_actions,
        tools_used=processed_response_data.get("tools_used", []),
        mcp_approval_requests=mcp_approval_requests,
        interruptions=interruptions,
        mcp_tool_bindings=mcp_tool_bindings,
        tool_output_guardrail_result_start=guardrail_start,
    )


def _deserialize_tool_call_raw_item(normalized_raw_item: Mapping[str, Any]) -> Any:
    """Deserialize a tool call raw item when possible, falling back to the original mapping."""
    if not isinstance(normalized_raw_item, Mapping):
        return normalized_raw_item

    tool_type = normalized_raw_item.get("type")

    if tool_type == "function_call":
        try:
            return ResponseFunctionToolCall.model_validate(normalized_raw_item, by_name=True)
        except Exception:
            return normalized_raw_item

    if tool_type == "program":
        try:
            return Program(**normalized_raw_item)
        except Exception:
            return normalized_raw_item

    if tool_type in {"shell_call", "apply_patch_call", "hosted_tool_call", "local_shell_call"}:
        return normalized_raw_item

    try:
        return ResponseFunctionToolCall.model_validate(normalized_raw_item, by_name=True)
    except Exception:
        return normalized_raw_item


def _can_construct_statusless_message(exc: ValidationError) -> bool:
    errors = exc.errors()
    if not errors:
        return False

    for error in errors:
        location = error.get("loc")
        field = str(location[0]) if isinstance(location, tuple) and location else None
        if error.get("type") == "missing" and field in _ALLOWED_MISSING_MESSAGE_FIELDS:
            continue
        if (
            error.get("type") == "literal_error"
            and field == "status"
            and error.get("input") is None
        ):
            continue
        return False
    return True


def _deserialize_message_content_part(value: object) -> object:
    if not isinstance(value, Mapping):
        return value

    part_type = value.get("type")
    if part_type == "output_text":
        return ResponseOutputText.model_construct(**dict(value))
    if part_type == "refusal":
        return ResponseOutputRefusal.model_construct(**dict(value))
    return dict(value)


def _deserialize_message_output_item(payload: Mapping[str, Any]) -> ResponseOutputMessage:
    if payload.get("role") == "assistant" and isinstance(payload.get("content"), str):
        normalized_payload = dict(payload)
        normalized_payload["content"] = [
            ResponseOutputText.model_construct(
                type="output_text",
                text=cast(str, payload["content"]),
            )
        ]
        normalized_payload.setdefault("status", "completed")
        return ResponseOutputMessage.model_construct(**normalized_payload)

    try:
        return ResponseOutputMessage(**payload)
    except ValidationError as exc:
        if not _can_construct_statusless_message(exc):
            raise

    content = payload.get("content")
    normalized_content = (
        [_deserialize_message_content_part(part) for part in content]
        if isinstance(content, list)
        else content
    )
    normalized_payload = dict(payload)
    normalized_payload["content"] = normalized_content
    return ResponseOutputMessage.model_construct(**normalized_payload)


def _resolve_agent_from_data(
    agent_data: Any,
    agent_map: Mapping[str, Agent[Any]],
    agent_identity_map: Mapping[str, Agent[Any]] | None = None,
    fallback_agent: Agent[Any] | None = None,
    validation_error_factory: RunStateValidationErrorFactory = _default_run_state_validation_error,
) -> Agent[Any] | None:
    """Resolve an agent from serialized data with an optional fallback."""
    agent_name = None
    agent_identity = None
    if isinstance(agent_data, Mapping):
        agent_identity = agent_data.get("identity")
        agent_name = agent_data.get("name")
    elif isinstance(agent_data, str):
        agent_name = agent_data

    if isinstance(agent_identity, str) and agent_identity_map is not None:
        resolved = agent_identity_map.get(agent_identity)
        if resolved is not None:
            return resolved
        raise validation_error_factory(
            "Run state references an agent identity that is not present in the restored graph",
            UserError,
        )

    if agent_name:
        if agent_identity_map is not None:
            resolved = agent_identity_map.get(agent_name)
            if resolved is not None:
                return resolved
        resolved = agent_map.get(agent_name)
        return resolved if resolved is not None else fallback_agent
    return fallback_agent


def _deserialize_tool_approval_raw_item(normalized_raw_item: Any) -> Any:
    """Deserialize a tool approval raw item, preferring function calls when possible."""
    if not isinstance(normalized_raw_item, Mapping):
        return normalized_raw_item

    return _deserialize_tool_call_raw_item(dict(normalized_raw_item))


def _deserialize_tool_approval_item(
    item_data: Mapping[str, Any],
    *,
    agent_map: Mapping[str, Agent[Any]],
    agent_identity_map: Mapping[str, Agent[Any]] | None = None,
    fallback_agent: Agent[Any] | None = None,
    pre_normalized_raw_item: Any | None = None,
    validation_error_factory: RunStateValidationErrorFactory = _default_run_state_validation_error,
) -> ToolApprovalItem | None:
    """Deserialize a ToolApprovalItem from serialized data."""
    agent = _resolve_agent_from_data(
        item_data.get("agent"),
        agent_map,
        agent_identity_map,
        fallback_agent,
        validation_error_factory=validation_error_factory,
    )
    if agent is None:
        return None

    raw_item_data: Any = pre_normalized_raw_item
    if raw_item_data is None:
        raw_item_data = item_data.get("raw_item") or item_data.get("rawItem") or {}
        if isinstance(raw_item_data, Mapping):
            raw_item_data = dict(raw_item_data)

    tool_name = item_data.get("tool_name")
    tool_namespace = item_data.get("tool_namespace")
    tool_origin = _deserialize_tool_origin(item_data.get("tool_origin"))
    tool_lookup_key = deserialize_function_tool_lookup_key(item_data.get("tool_lookup_key"))
    allow_bare_name_alias = item_data.get("allow_bare_name_alias") is True
    raw_item = _deserialize_tool_approval_raw_item(raw_item_data)
    return ToolApprovalItem(
        agent=agent,
        raw_item=raw_item,
        tool_name=tool_name,
        tool_namespace=tool_namespace,
        tool_origin=tool_origin,
        tool_lookup_key=tool_lookup_key,
        _allow_bare_name_alias=allow_bare_name_alias,
    )


def _deserialize_tool_call_output_raw_item(
    raw_item: Mapping[str, Any],
) -> (
    FunctionCallOutput
    | ComputerCallOutput
    | LocalShellCallOutput
    | ProgramOutput
    | dict[str, Any]
    | None
):
    """Deserialize a tool call output raw item, preserving program output mappings."""
    if not isinstance(raw_item, Mapping):
        return cast(
            FunctionCallOutput | ComputerCallOutput | LocalShellCallOutput | dict[str, Any],
            raw_item,
        )

    normalized_raw_item = dict(raw_item)
    output_type = normalized_raw_item.get("type")

    if output_type == "function_call_output":
        return _FUNCTION_OUTPUT_ADAPTER.validate_python(normalized_raw_item)
    if output_type == "computer_call_output":
        # ComputerCallOutput declares acknowledged_safety_checks as an Iterable, so pydantic
        # validation wraps it in a lazy one-shot iterator. Convert it back to plain data so
        # the restored state stays JSON-serializable and the acknowledged safety-check
        # record survives repeated reads.
        return cast(
            ComputerCallOutput,
            _to_dump_compatible(_COMPUTER_OUTPUT_ADAPTER.validate_python(normalized_raw_item)),
        )
    if output_type == "program_output":
        try:
            return ProgramOutput(**normalized_raw_item)
        except Exception:
            return normalized_raw_item
    if output_type == "local_shell_call_output":
        _LOCAL_SHELL_OUTPUT_ADAPTER.validate_python(normalized_raw_item)
        return normalized_raw_item
    if output_type in {
        "shell_call_output",
        "apply_patch_call_output",
        "custom_tool_call_output",
    }:
        return normalized_raw_item

    try:
        return cast(
            FunctionCallOutput | ComputerCallOutput | LocalShellCallOutput | dict[str, Any],
            _TOOL_CALL_OUTPUT_UNION_ADAPTER.validate_python(normalized_raw_item),
        )
    except ValidationError:
        return None


def _parse_guardrail_entry(
    entry: Any, *, expected_type: Literal["input", "output"]
) -> tuple[str, GuardrailFunctionOutput, dict[str, Any]] | None:
    entry_dict = entry if isinstance(entry, dict) else {}
    guardrail_info_raw = entry_dict.get("guardrail", {})
    guardrail_info = guardrail_info_raw if isinstance(guardrail_info_raw, dict) else {}
    guardrail_type = guardrail_info.get("type")
    if guardrail_type and guardrail_type != expected_type:
        return None
    name = guardrail_info.get("name") or f"deserialized_{expected_type}_guardrail"
    output_data_raw = entry_dict.get("output", {})
    output_data = output_data_raw if isinstance(output_data_raw, dict) else {}
    guardrail_output = GuardrailFunctionOutput(
        output_info=output_data.get("outputInfo"),
        tripwire_triggered=bool(output_data.get("tripwireTriggered")),
    )
    return name, guardrail_output, entry_dict


def _raw_item_uses_programmatic_tool_calling(value: Any) -> bool:
    """Return whether a known raw run item uses the programmatic calling protocol."""
    if not isinstance(value, Mapping):
        return False
    if value.get("type") in {"program", "program_output"}:
        return True
    caller = value.get("caller")
    return (
        isinstance(caller, Mapping)
        and caller.get("type") == "program"
        and isinstance(caller.get("caller_id"), str)
    )


def _run_state_raw_items(state_json: Mapping[str, Any]) -> list[Any]:
    """Collect raw items from durable RunState locations."""
    raw_items: list[Any] = []

    original_input = state_json.get("original_input")
    if isinstance(original_input, list):
        raw_items.extend(original_input)

    pending_input = state_json.get("pending_input")
    if isinstance(pending_input, list):
        raw_items.extend(pending_input)

    for response_key in ("model_responses", "last_model_response"):
        responses = state_json.get(response_key)
        if isinstance(responses, Mapping):
            responses = [responses]
        if not isinstance(responses, list):
            continue
        for response in responses:
            if isinstance(response, Mapping) and isinstance(response.get("output"), list):
                raw_items.extend(response["output"])

    for item_list_key in ("generated_items", "session_items"):
        items = state_json.get(item_list_key)
        if not isinstance(items, list):
            continue
        raw_items.extend(item.get("raw_item") for item in items if isinstance(item, Mapping))

    processed_response = state_json.get("last_processed_response")
    if isinstance(processed_response, Mapping):
        for item_list_key in ("new_items", "interruptions"):
            items = processed_response.get(item_list_key)
            if isinstance(items, list):
                raw_items.extend(
                    item.get("raw_item") for item in items if isinstance(item, Mapping)
                )
        for action_key in (
            "functions",
            "computer_actions",
            "custom_tool_actions",
            "local_shell_actions",
            "shell_actions",
            "apply_patch_actions",
            "handoffs",
        ):
            actions = processed_response.get(action_key)
            if isinstance(actions, list):
                raw_items.extend(
                    action.get("tool_call") for action in actions if isinstance(action, Mapping)
                )

    current_step = state_json.get("current_step")
    if isinstance(current_step, Mapping):
        step_data = current_step.get("data")
        if isinstance(step_data, Mapping) and isinstance(step_data.get("interruptions"), list):
            raw_items.extend(
                item.get("raw_item")
                for item in step_data["interruptions"]
                if isinstance(item, Mapping)
            )

    return raw_items


def _run_state_uses_programmatic_tool_calling(state_json: Mapping[str, Any]) -> bool:
    """Inspect only durable run-item locations for programmatic calling data."""
    return any(
        _raw_item_uses_programmatic_tool_calling(item) for item in _run_state_raw_items(state_json)
    )


def _run_state_program_call_ids(
    state_json: Mapping[str, Any],
) -> tuple[set[str], set[str]]:
    """Return all and completed program call IDs from durable RunState items."""
    program_call_ids: set[str] = set()
    completed_program_call_ids: set[str] = set()
    server_manages_conversation = bool(
        state_json.get("conversation_id")
        or state_json.get("previous_response_id")
        or state_json.get("auto_previous_response_id")
    )
    for item in _run_state_raw_items(state_json):
        if not isinstance(item, Mapping):
            continue
        call_id = item.get("call_id")
        if not isinstance(call_id, str) or not call_id:
            call_id = None
        if item.get("type") == "program" and call_id is not None:
            program_call_ids.add(call_id)
        elif item.get("type") == "program_output" and call_id is not None:
            if server_manages_conversation:
                program_call_ids.add(call_id)
            if item.get("status") == "completed":
                completed_program_call_ids.add(call_id)
        if server_manages_conversation:
            caller = item.get("caller")
            if isinstance(caller, Mapping):
                caller_id = caller.get("caller_id")
                if caller.get("type") == "program" and isinstance(caller_id, str) and caller_id:
                    program_call_ids.add(caller_id)
    return program_call_ids, completed_program_call_ids


def _parse_tool_guardrail_entry(
    entry: Any, *, expected_type: Literal["tool_input", "tool_output"]
) -> tuple[str, ToolGuardrailFunctionOutput] | None:
    entry_dict = entry if isinstance(entry, dict) else {}
    guardrail_info_raw = entry_dict.get("guardrail", {})
    guardrail_info = guardrail_info_raw if isinstance(guardrail_info_raw, dict) else {}
    guardrail_type = guardrail_info.get("type")
    if guardrail_type and guardrail_type != expected_type:
        return None
    name = guardrail_info.get("name") or f"deserialized_{expected_type}_guardrail"
    output_data_raw = entry_dict.get("output", {})
    output_data = output_data_raw if isinstance(output_data_raw, dict) else {}
    behavior_data = output_data.get("behavior")
    behavior: RejectContentBehavior | RaiseExceptionBehavior | AllowBehavior
    if isinstance(behavior_data, dict) and "type" in behavior_data:
        behavior = cast(
            RejectContentBehavior | RaiseExceptionBehavior | AllowBehavior,
            behavior_data,
        )
    else:
        behavior = AllowBehavior(type="allow")
    output_info = output_data.get("outputInfo")
    guardrail_output = ToolGuardrailFunctionOutput(
        output_info=output_info,
        behavior=behavior,
    )
    return name, guardrail_output


def _deserialize_input_guardrail_results(
    results_data: list[dict[str, Any]],
) -> list[InputGuardrailResult]:
    """Rehydrate input guardrail results from serialized data."""
    deserialized: list[InputGuardrailResult] = []
    for entry in results_data or []:
        parsed = _parse_guardrail_entry(entry, expected_type="input")
        if not parsed:
            continue
        name, guardrail_output, _ = parsed

        def _input_guardrail_fn(
            context: RunContextWrapper[Any],
            agent: Agent[Any],
            input: Any,
            *,
            _output: GuardrailFunctionOutput = guardrail_output,
        ) -> GuardrailFunctionOutput:
            return _output

        guardrail = InputGuardrail(guardrail_function=_input_guardrail_fn, name=name)
        deserialized.append(InputGuardrailResult(guardrail=guardrail, output=guardrail_output))
    return deserialized


def _deserialize_output_guardrail_results(
    results_data: list[dict[str, Any]],
    *,
    agent_map: dict[str, Agent[Any]],
    agent_identity_map: Mapping[str, Agent[Any]] | None = None,
    fallback_agent: Agent[Any],
    validation_error_factory: RunStateValidationErrorFactory = _default_run_state_validation_error,
) -> list[OutputGuardrailResult]:
    """Rehydrate output guardrail results from serialized data."""
    deserialized: list[OutputGuardrailResult] = []
    for entry in results_data or []:
        parsed = _parse_guardrail_entry(entry, expected_type="output")
        if not parsed:
            continue
        name, guardrail_output, entry_dict = parsed
        agent_output = entry_dict.get("agentOutput")
        agent_data = entry_dict.get("agent")
        resolved_agent = _resolve_agent_from_data(
            agent_data,
            agent_map,
            agent_identity_map,
            fallback_agent,
            validation_error_factory=validation_error_factory,
        )
        if resolved_agent is None:
            resolved_agent = fallback_agent

        def _output_guardrail_fn(
            context: RunContextWrapper[Any],
            agent_param: Agent[Any],
            agent_output_param: Any,
            *,
            _output: GuardrailFunctionOutput = guardrail_output,
        ) -> GuardrailFunctionOutput:
            return _output

        guardrail = OutputGuardrail(guardrail_function=_output_guardrail_fn, name=name)
        deserialized.append(
            OutputGuardrailResult(
                guardrail=guardrail,
                agent_output=agent_output,
                agent=resolved_agent,
                output=guardrail_output,
            )
        )
    return deserialized


def _deserialize_tool_input_guardrail_results(
    results_data: list[dict[str, Any]],
) -> list[ToolInputGuardrailResult]:
    """Rehydrate tool input guardrail results from serialized data."""
    deserialized: list[ToolInputGuardrailResult] = []
    for entry in results_data or []:
        parsed = _parse_tool_guardrail_entry(entry, expected_type="tool_input")
        if not parsed:
            continue
        name, guardrail_output = parsed

        def _tool_input_guardrail_fn(
            data: Any,
            *,
            _output: ToolGuardrailFunctionOutput = guardrail_output,
        ) -> ToolGuardrailFunctionOutput:
            return _output

        guardrail: ToolInputGuardrail[Any] = ToolInputGuardrail(
            guardrail_function=_tool_input_guardrail_fn, name=name
        )
        deserialized.append(ToolInputGuardrailResult(guardrail=guardrail, output=guardrail_output))
    return deserialized


def _deserialize_tool_output_guardrail_results(
    results_data: list[dict[str, Any]],
) -> list[ToolOutputGuardrailResult]:
    """Rehydrate tool output guardrail results from serialized data."""
    deserialized: list[ToolOutputGuardrailResult] = []
    for entry in results_data or []:
        parsed = _parse_tool_guardrail_entry(entry, expected_type="tool_output")
        if not parsed:
            continue
        name, guardrail_output = parsed

        def _tool_output_guardrail_fn(
            data: Any,
            *,
            _output: ToolGuardrailFunctionOutput = guardrail_output,
        ) -> ToolGuardrailFunctionOutput:
            return _output

        guardrail: ToolOutputGuardrail[Any] = ToolOutputGuardrail(
            guardrail_function=_tool_output_guardrail_fn, name=name
        )
        deserialized.append(ToolOutputGuardrailResult(guardrail=guardrail, output=guardrail_output))
    return deserialized


def _skill_pin(
    agents: Mapping[str, Agent[Any]],
    *,
    validation_error_factory: RunStateValidationErrorFactory = _default_run_state_validation_error,
) -> str | None:
    # Bind every policy, including local documents. Duplicate owners also need route identity.
    counts = Counter(agent.name for agent in agents.values())
    names = {
        agent.name
        for agent in agents.values()
        if counts[agent.name] > 1 and agent._skill_plan.skills
    }
    owners = {key for key, agent in agents.items() if agent.name in names}
    routes = _skill_owner_routes(agents, owners) if owners else []
    if routes is None:
        raise validation_error_factory(
            "RunState cannot distinguish routes to skill owners. Use unique agent names.",
            UserError,
        )
    # Bind the import route and source without serializing private paths or documents.
    snapshots = sorted(
        (key, entry.skill._pin, entry.origin.name if entry.origin else "")
        for key, agent in agents.items()
        for entry in agent._skill_plan.registrations
    )
    packages = sorted(
        (key, *revision)
        for key, agent in agents.items()
        for revision in agent._skill_plan.plugins.revisions
    )
    if not snapshots and not packages:
        return None
    choices = sorted(
        (key, [s._pin for s in binding.selected])
        for key, agent in agents.items()
        if (binding := agent._skill_plan.skills) and binding.selected
    )
    payload = [snapshots, packages, routes, choices]
    resources = sorted(
        (key, sorted(binding.resource_pins))
        for key, agent in agents.items()
        if (binding := agent._skill_plan.skills) and binding.resource_pins
    )
    if resources:
        payload.append(["resources", resources])
    scripts = sorted(
        (key, script.script_id)
        for key, agent in agents.items()
        if (binding := agent._skill_plan.skills)
        for script in binding.scripts
    )
    if scripts:
        payload.append(scripts)
    return hashlib.sha256(json.dumps(payload).encode()).hexdigest()


def _has_response_metadata(saved: Mapping[str, Any]) -> bool:
    pending = saved.get("pending_session_write")
    if isinstance(pending, Mapping) and "compaction_tail_id" in pending:
        return True
    responses = saved.get("model_responses")
    return (
        isinstance(responses, list)
        and any(
            isinstance(response, Mapping)
            and ("omitted_mcp_arguments" in response or "accepted_tool_result_digests" in response)
            for response in responses
        )
    ) or any(
        child.get("$schemaVersion") == RESPONSE_METADATA_SCHEMA_VERSION
        for child in _nested_run_states(saved)
    )


def _protected_run_states(data: object) -> Iterator[Mapping[str, Any]]:
    for saved in _saved_run_states(data):
        if (
            "requires_handoff_input_guardrails" in saved
            or "mcp_approval_agents" in saved
            or saved.get("$schemaVersion")
            in (
                RESPONSE_METADATA_SCHEMA_VERSION,
                SKILL_CATALOG_SCHEMA_VERSION,
                RENEWAL_SCHEMA_VERSION,
            )
        ):
            yield saved


def _saved_run_states(data: object) -> Iterator[Mapping[str, Any]]:
    if not isinstance(data, Mapping):
        return
    yield data
    for child in _nested_run_states(data):
        yield from _saved_run_states(child)


def _nested_run_states(data: Mapping[str, Any]) -> Iterator[Mapping[str, Any]]:
    processed = data.get("last_processed_response")
    if isinstance(processed, Mapping) and isinstance(processed.get("functions"), list):
        for entry in processed["functions"]:
            if isinstance(entry, Mapping):
                child = entry.get("agent_run_state")
                if isinstance(child, Mapping):
                    yield child


def _approval_defaults(data: Mapping[str, Any]) -> Iterator[object]:
    context = data.get("context")
    if not isinstance(context, Mapping):
        return
    approvals = context.get("approvals")
    if isinstance(approvals, Mapping):
        for record in approvals.values():
            if isinstance(record, Mapping) and "default_decision" in record:
                yield record["default_decision"]
    for key in ("hosted_mcp_approvals", "function_tool_approvals"):
        entries = context.get(key)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            decision = entry.get("decision") if isinstance(entry, Mapping) else None
            if isinstance(decision, Mapping) and "default_decision" in decision:
                yield decision["default_decision"]


def _has_sibling_forks(saved: Mapping[str, Any]) -> bool:
    processed = saved.get("last_processed_response")
    return (
        isinstance(processed, Mapping)
        and isinstance(processed.get("functions"), list)
        and any(
            isinstance(entry, Mapping) and "sibling_fork" in entry
            for entry in processed["functions"]
        )
    )


def _requires_schema_1_31(saved: Mapping[str, Any]) -> bool:
    step = saved.get("current_step")
    return (
        "session_reasoning_item_ids" in saved
        or _has_sibling_forks(saved)
        or (isinstance(step, Mapping) and "renewal_input_id" in step)
        or any(
            child.get("$schemaVersion") == RENEWAL_SCHEMA_VERSION
            for child in _nested_run_states(saved)
        )
    )


def _has_provider_items(saved: Mapping[str, Any]) -> bool:
    """Identify output and resume metadata that require a 1.29 reader."""
    # A reader must reject the parent before attempting best-effort child restoration.
    if any(
        child.get("$schemaVersion") in (PROVIDER_ITEMS_SCHEMA_VERSION, RENEWAL_SCHEMA_VERSION)
        for child in _nested_run_states(saved)
    ):
        return True
    step = saved.get("current_step")
    if isinstance(step, Mapping) and (
        "checkpoint_reason" in step or "awaiting_session_write" in step
    ):
        return True
    responses = saved.get("model_responses")
    if isinstance(responses, list):
        for response in responses:
            if not isinstance(response, Mapping):
                continue
            if (
                "updated_effort" in response
                or "end_turn" in response
                or "checkpoint_reason" in response
            ):
                return True
            # A handoff filter can leave provider records only in the raw response.
            output = response.get("output")
            if isinstance(output, list) and any(
                isinstance(item, Mapping)
                and (item.get("type") == "configuration_update" or is_timing_input(item))
                for item in output
            ):
                return True
    processed = saved.get("last_processed_response")
    collections = [saved.get("generated_items"), saved.get("session_items")]
    if isinstance(processed, Mapping):
        collections.append(processed.get("new_items"))
    return any(
        isinstance(item, Mapping) and item.get("type") == "provider_item"
        for items in collections
        if isinstance(items, list)
        for item in items
    )


def _validate_saved_run_state_versions(
    state_json: Mapping[str, Any], validation_error_factory: RunStateValidationErrorFactory
) -> None:
    # Check these fields before best-effort child restoration, outside the redacted error frame.
    for saved in _saved_run_states(state_json):
        has_guardrail_marker = "requires_handoff_input_guardrails" in saved
        defaults = list(_approval_defaults(saved))
        has_provider_items = _has_provider_items(saved)
        has_mcp_policy = "mcp_approval_agents" in saved
        processed = saved.get("last_processed_response")
        bindings = processed.get("mcp_tool_bindings") if isinstance(processed, Mapping) else None
        version = saved.get("$schemaVersion")
        has_response_metadata = _has_response_metadata(saved)
        has_pin = "skill_catalog_digest" in saved
        if (
            version != RENEWAL_SCHEMA_VERSION
            and (version == SKILL_CATALOG_SCHEMA_VERSION) != has_pin
        ) or (
            not has_pin
            and any("skill_catalog_digest" in child for child in _nested_run_states(saved))
        ):
            raise validation_error_factory("Invalid skill catalog schema version.", UserError)
        # Provider, skill and renewal snapshots can also carry response metadata.
        if (
            version
            not in (
                PROVIDER_ITEMS_SCHEMA_VERSION,
                SKILL_CATALOG_SCHEMA_VERSION,
                RENEWAL_SCHEMA_VERSION,
            )
            and (version == RESPONSE_METADATA_SCHEMA_VERSION) != has_response_metadata
        ):
            raise validation_error_factory("Invalid response metadata schema version.", UserError)
        requires_policy_list = version in (
            MCP_APPROVAL_SCHEMA_VERSION,
            PROVIDER_ITEMS_SCHEMA_VERSION,
            SKILL_CATALOG_SCHEMA_VERSION,
            RENEWAL_SCHEMA_VERSION,
        )
        if (
            version != RESPONSE_METADATA_SCHEMA_VERSION and requires_policy_list != has_mcp_policy
        ) or (
            not has_mcp_policy
            and (
                (
                    isinstance(bindings, Mapping)
                    and any(
                        isinstance(binding, list) and len(binding) == 4
                        for binding in bindings.values()
                    )
                )
                or any("mcp_approval_agents" in child for child in _nested_run_states(saved))
            )
        ):
            raise validation_error_factory("Invalid local MCP approval schema version.", UserError)
        if (
            saved is not state_json
            and not has_pin
            and not has_response_metadata
            and "session_reasoning_item_ids" not in saved
            and not has_guardrail_marker
            and not defaults
            and not has_mcp_policy
            and not has_provider_items
        ):
            continue
        version = _validate_run_state_schema_version(
            saved, validation_error_factory=validation_error_factory
        )
        schema = tuple(int(part) for part in version.split("."))
        if has_guardrail_marker and (
            schema < (1, 25) or saved["requires_handoff_input_guardrails"] is not True
        ):
            raise validation_error_factory(
                "Run state handoff input guardrail marker is invalid", UserError
            )
        if _requires_schema_1_31(saved) and schema < (1, 31):
            raise validation_error_factory(
                "Renewals, reasoning IDs and sibling forks require schema 1.31 or later.",
                UserError,
            )
        if has_provider_items and schema < (1, 29):
            raise validation_error_factory(
                "Run state provider items require schema 1.29 or later.", UserError
            )
        if defaults and schema < (1, 26):
            raise validation_error_factory(
                "Run state approval default requires schema 1.26 or later.", UserError
            )
        if any(not isinstance(default, bool) for default in defaults):
            raise validation_error_factory(
                "Run state approval default must be a boolean.", UserError
            )


def _validate_run_state_schema_version(
    state_json: Mapping[str, Any],
    *,
    validation_error_factory: RunStateValidationErrorFactory = _default_run_state_validation_error,
) -> str:
    schema_version = state_json.get("$schemaVersion")
    if not schema_version:
        raise validation_error_factory("Run state is missing schema version", UserError)
    if not isinstance(schema_version, str):
        raise validation_error_factory("Run state schema version has an invalid type", UserError)
    if schema_version not in SUPPORTED_SCHEMA_VERSIONS:
        supported_versions = ", ".join(sorted(SUPPORTED_SCHEMA_VERSIONS))
        raise validation_error_factory(
            "Run state schema version is not supported. "
            f"Supported versions are: {supported_versions}. "
            f"The latest supported version is {RENEWAL_SCHEMA_VERSION}.",
            UserError,
        )
    return schema_version


def _restore_handoff_history(state: RunState[Any, Any], path: _HandoffPath) -> None:
    """Recover sender references lost when a handoff filter deep-copied history."""

    records = state._context._tool_invocations if state._context is not None else {}

    def item_key(raw: Any) -> tuple[str, str] | None:
        invocation = tool_invocation_call_id(raw)
        if invocation is not None:
            kind, call_id = invocation
            if not call_id:
                return None
            # A provider call may be normalized before dispatch, such as apply_patch.
            record = records.get(call_id)
            return (record.invocation_type if record else kind), call_id
        kind = get_mapping_or_attr(raw, "type")
        item_id = get_mapping_or_attr(raw, "id")
        if isinstance(kind, str) and isinstance(item_id, str) and item_id:
            return kind, item_id
        return None

    # The executed path identifies the sender independently of item IDs. An ID
    # reused by different namesakes cannot establish which one owns a copy.
    senders: dict[tuple[str, str, str], Agent[Any] | None] = {}

    def record_sender(sender: Agent[Any], key: tuple[str, str]) -> None:
        ref = (sender.name, *key)
        if senders.setdefault(ref, sender) is not sender:
            senders[ref] = None

    for response, sender in zip(state._model_responses, path.response_agents, strict=True):
        for raw in response._ordered_output():
            key = item_key(raw)
            if key is not None:
                record_sender(sender, key)
                # A filter can replace a real message ID with the SDK placeholder.
                # A placeholder can only identify the sole same-name message sender.
                if key[0] == "message":
                    record_sender(sender, ("message", FAKE_RESPONSES_ID))

    for history in (state._generated_items, state._session_items):
        for item in history:
            if isinstance(item, HandoffOutputItem):
                transfer_id = item.raw_item.get("call_id")
                edge = path.transfers.get(transfer_id) if isinstance(transfer_id, str) else None
                if edge:
                    item.agent = item.source_agent = edge[0]
                    item.target_agent = edge[1]
                continue
            if isinstance(item, (InputItem, ToolApprovalItem, MCPApprovalResponseItem)):
                continue

            # Model-produced outputs have their own item identity. Local results
            # belong to the response that requested the tool.
            key = item_key(item.raw_item)
            if isinstance(item, ToolCallOutputItem) and (
                key is None or (item.agent.name, *key) not in senders
            ):
                key = tool_output_identity(item.raw_item)
            if key is not None:
                owner = senders.get((item.agent.name, *key))
                if owner is not None:
                    item.agent = owner


async def _build_run_state_from_json(
    initial_agent: Agent[Any],
    state_json: dict[str, Any],
    context_override: ContextOverride | None = None,
    context_deserializer: ContextDeserializer | None = None,
    strict_context: bool = False,
    validation_error_factory: RunStateValidationErrorFactory = _default_run_state_validation_error,
    *,
    staged_contexts: _StagedContexts | None = None,
) -> RunState[Any, Agent[Any]]:
    """Shared helper to rebuild RunState from JSON payload.

    Context restoration follows this precedence order:

    1. ``context_override`` when supplied.
    2. ``context_deserializer`` applied to serialized mapping data.
    3. Direct mapping restore for contexts that were serialized as plain mappings.

    When the snapshot metadata indicates that the original context type could not round-trip
    safely, this function warns or raises (in ``strict_context`` mode) rather than silently
    claiming that the rebuilt mapping is equivalent to the original object.
    """
    schema_version = _validate_run_state_schema_version(
        state_json,
        validation_error_factory=validation_error_factory,
    )
    schema_major, schema_minor = (int(part) for part in schema_version.split(".", maxsplit=1))
    programmatic_major, programmatic_minor = (
        int(part) for part in _PROGRAMMATIC_TOOL_CALLING_MIN_SCHEMA_VERSION.split(".", maxsplit=1)
    )
    if (schema_major, schema_minor) < (
        programmatic_major,
        programmatic_minor,
    ) and _run_state_uses_programmatic_tool_calling(state_json):
        raise validation_error_factory(
            "Run state contains Programmatic Tool Calling data but uses schema version "
            f"{schema_version}. Programmatic Tool Calling requires schema version "
            f"{_PROGRAMMATIC_TOOL_CALLING_MIN_SCHEMA_VERSION} or later.",
            UserError,
        )

    if (schema_major, schema_minor) < (1, 21) and _has_legacy_hook_identity_ambiguity(
        initial_agent
    ):
        raise validation_error_factory(
            "Cannot safely restore legacy duplicate-agent identities with hooks. "
            "Start a new run with unique agent names; the saved hook ordering is unavailable.",
            UserError,
        )

    groups = _agent_identity_groups(initial_agent)
    if _has_ambiguous_agent_owners(groups):
        raise validation_error_factory(_AMBIGUOUS_AGENT_OWNERS, UserError)

    agent_identity_map = _build_agent_identity_map(initial_agent)
    if any(
        isinstance(step := saved.get("current_step"), Mapping)
        and step.get("type") == "next_step_interruption"
        for saved in _saved_run_states(state_json)
    ) and _has_unsafe_declared_handoffs(initial_agent, agent_identity_map):
        raise validation_error_factory(_AMBIGUOUS_DECLARED_HANDOFF, UserError)
    if _skill_pin(
        agent_identity_map, validation_error_factory=validation_error_factory
    ) != state_json.get("skill_catalog_digest"):
        raise validation_error_factory("Restore the original pinned skill catalog.", UserError)
    agent_map = _build_agent_map(initial_agent)
    tracker = state_json.get("tool_use_tracker", {})
    sandbox_data = state_json.get("sandbox")
    sandbox = dict(sandbox_data) if isinstance(sandbox_data, Mapping) else None
    current_step_data = state_json.get("current_step")
    handoff_path: _HandoffPath | None = None
    model_groups = _model_order_groups(groups)
    if model_groups and (
        (
            current_step_data
            and current_step_data.get("type") in ("next_step_interruption", "next_step_run_again")
        )
        or state_json["context"].get("function_tool_approvals")
    ):
        restored_owners = _restore_handoff_identities(
            initial_agent, agent_identity_map, state_json, model_groups
        )
        if restored_owners is None:
            raise validation_error_factory(_AMBIGUOUS_HANDOFF_DESTINATION, UserError)
        renamed, handoff_path = restored_owners
        # The tracker and sandbox manager both look up saved state by live graph keys.
        if renamed:
            tracker = {renamed.get(key, key): tools for key, tools in tracker.items()}
            if sandbox is not None:
                if isinstance(key := sandbox.get("current_agent_key"), str):
                    sandbox["current_agent_key"] = renamed.get(key, key)
                if isinstance(sessions := sandbox.get("sessions_by_agent"), Mapping):
                    sandbox["sessions_by_agent"] = {
                        renamed.get(key, key): entry for key, entry in sessions.items()
                    }

    required_policies = state_json.get("mcp_approval_agents", [])
    if not isinstance(required_policies, list) or any(
        not isinstance(key, str)
        or key not in agent_identity_map
        or not _uses_local_mcp_approval(agent_identity_map[key])
        for key in required_policies
    ):
        raise validation_error_factory("Restore the original local MCP approval policy.", UserError)

    current_agent_data = state_json["current_agent"]
    current_agent = _resolve_agent_from_data(
        current_agent_data,
        agent_map,
        agent_identity_map=agent_identity_map,
        validation_error_factory=validation_error_factory,
    )
    if current_agent is None:
        raise validation_error_factory("Run state agent not found in agent map", UserError)

    # A completed handoff resumes directly on this agent, even when a filter removed
    # the transfer items. A traversal ordinal cannot identify it on another worker.
    if (
        current_step_data
        and current_step_data.get("type") == "next_step_run_again"
        and current_agent is not initial_agent
        and id(current_agent) in _get_ambiguous_agent_ids(initial_agent)
    ):
        raise validation_error_factory(_AMBIGUOUS_HANDOFF_DESTINATION, UserError)

    context_data = state_json["context"]
    usage = deserialize_usage(context_data.get("usage", {}))

    serialized_context: Any = context_data.get("context", _MISSING_CONTEXT_SENTINEL)
    if serialized_context is _MISSING_CONTEXT_SENTINEL:
        serialized_context = {}
    context_meta_raw = context_data.get("context_meta")
    context_meta = context_meta_raw if isinstance(context_meta_raw, Mapping) else None

    # If context was originally a custom type and no override/deserializer is supplied,
    # surface the risk of losing behavior/state during restore.
    if (
        context_override is None
        and context_deserializer is None
        and _context_meta_requires_deserializer(context_meta)
    ):
        warning_message = _context_meta_warning_message(context_meta)
        if strict_context:
            raise validation_error_factory(warning_message, UserError)
        logger.warning(warning_message)

    publish_contexts = (
        staged_contexts is None
        and bool(groups)
        and (isinstance(context_override, RunContextWrapper) or context_deserializer is not None)
        and any(_nested_run_states(state_json))
    )
    if publish_contexts:
        staged_contexts = {}
    supplied: RunContextWrapper[Any] | None = None
    if isinstance(context_override, RunContextWrapper):
        if type(context_override) is not RunContextWrapper:
            raise validation_error_factory(
                "RunState restoration does not support RunContextWrapper subclasses; "
                "provide the custom context value directly or wrap it in RunContextWrapper.",
                UserError,
            )
        context = supplied = context_override
    elif context_override is not None:
        context = RunContextWrapper(context=context_override)
    elif serialized_context is None:
        context = RunContextWrapper(context=None)
    elif context_deserializer is not None:
        if not isinstance(serialized_context, Mapping):
            raise validation_error_factory(
                "Serialized run state context must be a mapping to use context_deserializer.",
                UserError,
            )
        try:
            rebuilt_context = context_deserializer(dict(serialized_context))
        except Exception as exc:
            raise validation_error_factory(
                "Context deserializer failed while rebuilding RunState context.",
                UserError,
            ) from exc
        if isinstance(rebuilt_context, RunContextWrapper):
            if type(rebuilt_context) is not RunContextWrapper:
                raise validation_error_factory(
                    "RunState restoration does not support RunContextWrapper subclasses; "
                    "provide the custom context value directly or wrap it in RunContextWrapper.",
                    UserError,
                )
            context = supplied = rebuilt_context
        else:
            context = RunContextWrapper(context=rebuilt_context)
    elif isinstance(serialized_context, Mapping):
        context = RunContextWrapper(context=serialized_context)
    else:
        raise validation_error_factory(
            "Serialized run state context must be a mapping. Please provide one.",
            UserError,
        )
    if any(
        not record.completed
        and (record.mcp_request_id is not None or "mcp_approval_agents" in state_json)
        for record in context._tool_invocations.values()
    ):
        # Restoring must not overwrite a live request on a shared wrapper.
        context = RunContextWrapper(
            context=context.context, turn_input=context.turn_input, tool_input=context.tool_input
        )
    elif staged_contexts is not None and supplied is not None:
        # Rebuilding replaces the SDK-owned fields below. Preserve the application context.
        context = copy.copy(supplied)
        staged_contexts[context] = supplied, copy.deepcopy(_wrapper_state(supplied))
    context.usage = usage
    context._restored_unbound_approval_call_ids = set()
    context._allow_legacy_approval_binding_reconstruction = (schema_major, schema_minor) < (1, 15)
    context._rebuild_approvals(context_data.get("approvals", {}))
    if (schema_major, schema_minor) >= (1, 15):
        context._rebuild_tool_invocations(
            context_data.get("tool_invocations", {}),
            validation_error_factory=lambda message: cast(
                UserError,
                validation_error_factory(message, UserError),
            ),
        )
    else:
        context._tool_invocations = {}
    hosted_mcp_major, hosted_mcp_minor = (
        int(part) for part in _HOSTED_MCP_APPROVALS_MIN_SCHEMA_VERSION.split(".", maxsplit=1)
    )
    if (schema_major, schema_minor) >= (hosted_mcp_major, hosted_mcp_minor):
        context._rebuild_hosted_mcp_approvals(context_data.get("hosted_mcp_approvals", []))
    function_tool_approvals = context_data.get("function_tool_approvals", [])
    if function_tool_approvals and (schema_major, schema_minor) < (1, 18):
        raise validation_error_factory(
            "Agent-owned function approvals require RunState schema 1.18.", UserError
        )
    if not isinstance(function_tool_approvals, list):
        raise validation_error_factory(
            "RunState function_tool_approvals must be a list.", UserError
        )
    ambiguous_rejections: set[str] = set()
    ambiguous_approval_owners = (
        _get_ambiguous_agent_ids(initial_agent) if function_tool_approvals else set()
    )
    for entry in function_tool_approvals:
        if (
            not isinstance(entry, Mapping)
            or not isinstance(entry.get("tool_key"), str)
            or not isinstance(entry.get("decision"), Mapping)
        ):
            raise validation_error_factory(
                "Invalid agent-owned function approval record.", UserError
            )
        owner = _resolve_agent_from_data(
            entry.get("agent"),
            agent_map,
            agent_identity_map,
            validation_error_factory=validation_error_factory,
        )
        if owner is None:
            raise validation_error_factory(
                "Function approval owner is absent from the restored graph.", UserError
            )
        # Traversal-derived suffixes cannot authorize indistinguishable owners.
        if id(owner) in ambiguous_approval_owners:
            if "mcp_approval_agents" in state_json:
                ambiguous_rejections.update(
                    context._restore_approval_record(entry["decision"]).rejected
                )
            continue
        key = _FunctionToolApprovalKey(owner, entry["tool_key"])
        context._approvals[key] = context._restore_approval_record(entry["decision"])
    if (schema_major, schema_minor) >= (1, 15):
        context._mark_restored_unbound_approval_call_ids()
    serialized_tool_input = context_data.get("tool_input")
    if (
        context_override is None
        and serialized_tool_input is not None
        and context.tool_input is None
    ):
        context.tool_input = serialized_tool_input

    original_input_raw = state_json["original_input"]
    if isinstance(original_input_raw, list):
        normalized_original_input = []
        for item in original_input_raw:
            if not isinstance(item, Mapping):
                normalized_original_input.append(item)
                continue
            item_dict = dict(item)
            normalized_original_input.append(item_dict)
    else:
        normalized_original_input = original_input_raw

    state = RunState(
        context=context,
        original_input=normalized_original_input,
        starting_agent=current_agent,
        max_turns=state_json["max_turns"],
        conversation_id=state_json.get("conversation_id"),
        previous_response_id=state_json.get("previous_response_id"),
        auto_previous_response_id=bool(state_json.get("auto_previous_response_id", False)),
    )
    state._starting_agent = initial_agent
    state._schema_version = schema_version
    state._requires_handoff_input_guardrails = state_json.get(
        "requires_handoff_input_guardrails", False
    )
    from .agent_tool_state import set_agent_tool_state_scope

    state._agent_tool_state_scope_id = uuid4().hex
    set_agent_tool_state_scope(context, state._agent_tool_state_scope_id)

    state._current_turn = state_json["current_turn"]
    pending_input_raw = state_json.get("pending_input", [])
    if not isinstance(pending_input_raw, list):
        raise validation_error_factory("Run state pending_input must be a list", UserError)
    state._pending_input = cast(
        list[TResponseInputItem],
        [
            copy.deepcopy(dict(item) if isinstance(item, Mapping) else item)
            for item in pending_input_raw
        ],
    )
    state._model_responses = _deserialize_model_responses(state_json.get("model_responses", []))
    if state._previous_response_id == FAKE_RESPONSES_ID:
        # Older streamed runs could overwrite the chain with the placeholder before saving.
        state._previous_response_id = next(
            (r.response_id for r in reversed(state._model_responses) if r.response_id is not None),
            None,
        )
    serialized_generated_items = state_json.get("generated_items", [])
    state._generated_items, generated_source_indexes = _deserialize_items_with_source_indexes(
        serialized_generated_items,
        agent_map,
        agent_identity_map=agent_identity_map,
        validation_error_factory=validation_error_factory,
    )

    last_processed_response_data = state_json.get("last_processed_response")
    if last_processed_response_data and state._context is not None:
        if last_processed_response_data.get("tool_output_guardrail_result_start") is not None and (
            schema_major,
            schema_minor,
        ) < tuple(
            int(part)
            for part in _TOOL_OUTPUT_GUARDRAIL_BOUNDARY_MIN_SCHEMA_VERSION.split(".", maxsplit=1)
        ):
            raise validation_error_factory(
                "Run state tool output guardrail result boundary requires schema 1.20.", UserError
            )
        program_call_ids, completed_program_call_ids = _run_state_program_call_ids(state_json)
        state._last_processed_response = await _deserialize_processed_response(
            last_processed_response_data,
            current_agent,
            state._context,
            agent_map,
            agent_identity_map=agent_identity_map,
            advanced_turn=bool(
                current_step_data and current_step_data.get("type") == "next_step_run_again"
            ),
            scope_id=state._agent_tool_state_scope_id,
            context_deserializer=context_deserializer,
            staged_contexts=staged_contexts,
            strict_context=strict_context,
            program_call_ids=program_call_ids,
            completed_program_call_ids=completed_program_call_ids,
            validation_error_factory=validation_error_factory,
        )
    else:
        state._last_processed_response = None

    if any(context._is_pending_mcp_request(call_id) for call_id in ambiguous_rejections):
        raise validation_error_factory(_AMBIGUOUS_MCP_REJECTION, UserError)

    if "session_items" in state_json:
        serialized_session_items = state_json.get("session_items", [])
        state._session_items, session_source_indexes = _deserialize_items_with_source_indexes(
            serialized_session_items,
            agent_map,
            agent_identity_map=agent_identity_map,
            validation_error_factory=validation_error_factory,
        )
    else:
        serialized_session_items = []
        state._session_items = state._merge_generated_items_with_processed()
        session_source_indexes = list(range(len(state._session_items)))
    if handoff_path and handoff_path.transfers:
        _restore_handoff_history(state, handoff_path)

    restored_session_indexes = {
        source_index: restored_index
        for restored_index, source_index in enumerate(session_source_indexes)
    }

    generated_session_indexes = state_json.get("generated_session_item_indexes")
    if generated_session_indexes is not None:
        mapping_is_valid = not (
            not isinstance(serialized_generated_items, list)
            or not isinstance(serialized_session_items, list)
            or not isinstance(generated_session_indexes, list)
            or len(generated_session_indexes) != len(serialized_generated_items)
        )
        used_session_indexes: set[int] = set()
        if mapping_is_valid:
            for session_index_value in generated_session_indexes:
                if session_index_value is None:
                    continue
                if (
                    type(session_index_value) is not int
                    or session_index_value < 0
                    or session_index_value >= len(serialized_session_items)
                    or session_index_value in used_session_indexes
                ):
                    mapping_is_valid = False
                    break
                used_session_indexes.add(session_index_value)

        if not mapping_is_valid:
            logger.warning("Ignoring invalid generated_session_item_indexes in serialized RunState")
        else:
            for restored_generated_index, generated_source_index in enumerate(
                generated_source_indexes
            ):
                session_source_index = generated_session_indexes[generated_source_index]
                if session_source_index is None:
                    continue
                restored_session_index = restored_session_indexes.get(session_source_index)
                if restored_session_index is None:
                    continue
                if (
                    serialized_generated_items[generated_source_index]
                    != serialized_session_items[session_source_index]
                ):
                    logger.warning(
                        "Ignoring mismatched generated/session occurrence in serialized RunState"
                    )
                    continue
                state._generated_items[restored_generated_index] = state._session_items[
                    restored_session_index
                ]

    nested_history_refs_json = state_json.get("nested_history_owned_session_item_refs", [])
    if not isinstance(nested_history_refs_json, list):
        raise validation_error_factory(
            "Run state nested_history_owned_session_item_refs must be a list of objects",
            UserError,
        )
    nested_history_refs: list[NestedHistoryOwnedItemRef] = []
    for item_ref in nested_history_refs_json:
        if (
            not isinstance(item_ref, Mapping)
            or type(item_ref.get("index")) is not int
            or cast(int, item_ref["index"]) < 0
            or not isinstance(item_ref.get("digest"), str)
            or len(cast(str, item_ref["digest"])) != 64
            or type(item_ref.get("input_index")) is not int
            or cast(int, item_ref["input_index"]) < 0
        ):
            raise validation_error_factory(
                "Run state nested_history_owned_session_item_refs entries must contain a "
                "non-negative integer index and input_index, and 64-character digest",
                UserError,
            )
        session_source_index = cast(int, item_ref["index"])
        input_index = cast(int, item_ref["input_index"])
        digest = cast(str, item_ref["digest"])
        if "session_items" in state_json and session_source_index >= len(serialized_session_items):
            raise validation_error_factory(
                "Run state nested history ownership references a missing session item",
                UserError,
            )
        session_index = restored_session_indexes.get(session_source_index)
        if session_index is None:
            logger.warning(
                "Ignoring nested history ownership for skipped session item at index %s",
                session_source_index,
            )
            continue
        if not isinstance(state._original_input, list) or input_index >= len(state._original_input):
            raise validation_error_factory(
                "Run state nested history ownership references a missing input item",
                UserError,
            )

        run_item = state._session_items[session_index]
        run_input_item = run_item_to_input_item(run_item)
        if run_input_item is None or digest_input_item(run_input_item) != digest:
            raise validation_error_factory(
                "Run state nested history ownership session digest does not match",
                UserError,
            )
        ensure_nested_history_run_item_occurrence_key(run_item)
        input_item = cast(TResponseInputItem, state._original_input[input_index])
        if digest_input_item(input_item) != digest:
            raise validation_error_factory(
                "Run state nested history ownership input digest does not match",
                UserError,
            )
        nested_history_refs.append(
            NestedHistoryOwnedItemRef(
                session_index=session_index,
                digest=digest,
                input_index=input_index,
                run_item=run_item,
                input_item=input_item,
            )
        )
    state._nested_history_owned_session_item_refs = nested_history_refs

    state._mark_generated_items_merged_with_last_processed()

    state._input_guardrail_results = _deserialize_input_guardrail_results(
        state_json.get("input_guardrail_results", [])
    )
    state._output_guardrail_results = _deserialize_output_guardrail_results(
        state_json.get("output_guardrail_results", []),
        agent_map=agent_map,
        agent_identity_map=agent_identity_map,
        fallback_agent=current_agent,
        validation_error_factory=validation_error_factory,
    )
    state._tool_input_guardrail_results = _deserialize_tool_input_guardrail_results(
        state_json.get("tool_input_guardrail_results", [])
    )
    serialized_tool_output_results = state_json.get("tool_output_guardrail_results", []) or []
    state._tool_output_guardrail_results = _deserialize_tool_output_guardrail_results(
        serialized_tool_output_results
    )
    if state._last_processed_response is not None:
        result_start = state._last_processed_response.tool_output_guardrail_result_start
        if result_start is not None and (
            result_start > len(state._tool_output_guardrail_results)
            or len(state._tool_output_guardrail_results) != len(serialized_tool_output_results)
        ):
            # Dropping a serialized entry shifts every following result's boundary.
            raise validation_error_factory(
                "Invalid tool output guardrail result boundary", UserError
            )

    if current_step_data and current_step_data.get("type") == "next_step_run_again":
        from .run_internal.run_steps import NextStepRunAgain

        # The last response can still describe a checkpoint the caller already resumed.
        state._current_step = NextStepRunAgain(
            checkpoint_reason=current_step_data.get("checkpoint_reason"),
            renewal_input_id=current_step_data.get("renewal_input_id"),
        )
    elif current_step_data and current_step_data.get("type") == "next_step_interruption":
        interruptions: list[ToolApprovalItem] = []
        interruptions_data = current_step_data.get("data", {}).get(
            "interruptions", current_step_data.get("interruptions", [])
        )
        for item_data in interruptions_data:
            approval_item = _deserialize_tool_approval_item(
                item_data,
                agent_map=agent_map,
                agent_identity_map=agent_identity_map,
                validation_error_factory=validation_error_factory,
            )
            if approval_item is not None:
                interruptions.append(approval_item)

        if model_groups and not _restore_nested_approval_owners(
            state, current_agent, interruptions, model_groups
        ):
            raise validation_error_factory(_AMBIGUOUS_HANDOFF_DESTINATION, UserError)

        from .run_internal.run_steps import NextStepInterruption

        state._current_step = NextStepInterruption(
            interruptions=[item for item in interruptions if isinstance(item, ToolApprovalItem)],
            response_accepted=bool(
                current_step_data.get("data", {}).get("response_accepted", False)
            ),
            llm_end_hooks_started=bool(
                current_step_data.get("data", {}).get("llm_end_hooks_started", True)
            ),
            awaiting_session_write=current_step_data.get("awaiting_session_write") is True,
        )
        _restore_current_response_item_identities(
            state,
            serialized_generated_items=serialized_generated_items,
            generated_source_indexes=generated_source_indexes,
            last_processed_response_data=last_processed_response_data,
            current_step_data=current_step_data,
            allow_nested_ownership=(schema_major, schema_minor) >= (1, 22),
            current_response_generated_item_ownership=(
                state_json.get("current_response_generated_item_ownership")
                if (schema_major, schema_minor)
                >= tuple(
                    int(part)
                    for part in _CURRENT_RESPONSE_OWNERSHIP_MIN_SCHEMA_VERSION.split(
                        ".", maxsplit=1
                    )
                )
                else None
            ),
        )
        if state._current_step.response_accepted:
            state._clear_generated_items_last_processed_marker()
        for approval_item in state._current_step.interruptions:
            context._mark_restored_unbound_pending_approval(approval_item)
            if "mcp_approval_agents" in state_json and state._last_processed_response:
                call_id = get_tool_approval_item_call_id(approval_item)
                binding = state._last_processed_response.mcp_tool_bindings.get(call_id or "")
                if approval_item.agent is current_agent and has_mcp_approval_policy(binding):
                    context._bind_mcp_request(approval_item)
                else:
                    nested = state._find_nested_approval_state(approval_item)
                    if nested is not None:
                        approval_item._mcp_request_id = nested[1]._mcp_request_id

    state._current_turn_persisted_item_count = state_json.get(
        "current_turn_persisted_item_count", 0
    )
    pending_write = state_json.get("pending_session_write")
    if pending_write is not None:
        from .run_internal.run_steps import NextStepInterruption, NextStepRunAgain

        # Released readers validate this object by exact key set, so every key is gated
        # to the version that introduced it and a payload keeps exactly the keys its own
        # label defined. 1.17 defined the four base keys. 1.18 (v0.23.0) added the
        # compaction metadata. The held keys arrived after that release, so writing them
        # under the 1.18 label would emit checkpoints the released reader rejects; they
        # require 1.19, while a 1.18 payload with compaction metadata keeps loading.
        def _at_least(minimum: str) -> bool:
            return (schema_major, schema_minor) >= tuple(
                int(part) for part in minimum.split(".", maxsplit=1)
            )

        base_keys = {"session_id", "items", "before", "persisted_count"}
        compaction_keys = (
            {
                "response_id",
                "store",
                "has_local_tool_outputs",
                "append_acknowledged",
                "compaction_tail_id",
                "compaction_model_exchange",
            }
            if _at_least(_PENDING_WRITE_COMPACTION_MIN_SCHEMA_VERSION)
            else set()
        )
        held_keys = (
            {"held", "reasoning_item_id_policy", "current_response"}
            if _at_least(_HELD_PENDING_SESSION_WRITE_MIN_SCHEMA_VERSION)
            else set()
        )
        compaction_exchange = (
            pending_write.get("compaction_model_exchange")
            if isinstance(pending_write, dict)
            else None
        )
        if (
            (schema_major, schema_minor) < (1, 17)
            or not isinstance(state._current_step, NextStepRunAgain | NextStepInterruption)
            or not isinstance(pending_write, dict)
            or set(pending_write) - compaction_keys - held_keys != base_keys
            or ("held" in pending_write and type(pending_write["held"]) is not bool)
            or (pending_write.get("held") is True and pending_write.get("before") is not None)
            or (pending_write.get("held") is True and "current_response" not in pending_write)
            or (
                "reasoning_item_id_policy" in pending_write
                and pending_write["reasoning_item_id_policy"] not in (None, "preserve", "omit")
            )
            or (
                "current_response" in pending_write
                and (
                    not isinstance(pending_write["current_response"], dict)
                    or set(pending_write["current_response"]) != {"turn", "start"}
                    or type(pending_write["current_response"]["turn"]) is not int
                    or not 0 <= pending_write["current_response"]["turn"] <= state._current_turn
                    or type(pending_write["current_response"]["start"]) is not int
                    or not isinstance(pending_write.get("items"), list)
                    or not 0
                    <= pending_write["current_response"]["start"]
                    <= len(pending_write["items"])
                )
            )
            # These keys describe the withheld batch, so they are meaningless on an
            # ordinary pending write and are refused there rather than restored as
            # state nothing consumes.
            or (
                not pending_write.get("held")
                and (
                    "reasoning_item_id_policy" in pending_write
                    or "current_response" in pending_write
                )
            )
            or not isinstance(pending_write.get("session_id"), str)
            or not isinstance(pending_write.get("items"), list)
            or not pending_write["items"]
            or not all(isinstance(item, dict) for item in pending_write["items"])
            or (
                pending_write.get("before") is not None
                and (
                    not isinstance(pending_write["before"], list)
                    or not all(isinstance(item, str) for item in pending_write["before"])
                )
            )
            or type(pending_write.get("persisted_count")) is not int
            or pending_write["persisted_count"] < 0
            or (
                "response_id" in pending_write
                and pending_write["response_id"] is not None
                and not isinstance(pending_write["response_id"], str)
            )
            or (
                "store" in pending_write
                and pending_write["store"] is not None
                and not isinstance(pending_write["store"], bool)
            )
            or (
                "append_acknowledged" in pending_write
                and not isinstance(pending_write["append_acknowledged"], bool)
            )
            or (
                pending_write.get("append_acknowledged") is True and pending_write["before"] is None
            )
            or (
                "compaction_tail_id" in pending_write
                and (
                    type(pending_write["compaction_tail_id"]) is not int
                    or pending_write["compaction_tail_id"] < 0
                    or (
                        pending_write.get("append_acknowledged")
                        and not pending_write["compaction_tail_id"]
                    )
                )
            )
            or (
                "compaction_model_exchange" in pending_write
                and (
                    not isinstance(compaction_exchange, dict)
                    or set(compaction_exchange) != {"item_digests", "reasoning_item_id_policy"}
                    or not isinstance(compaction_exchange["item_digests"], list)
                    or not all(
                        isinstance(digest, str) for digest in compaction_exchange["item_digests"]
                    )
                    or compaction_exchange["reasoning_item_id_policy"]
                    not in (None, "preserve", "omit")
                )
            )
            or (
                "has_local_tool_outputs" in pending_write
                and not isinstance(pending_write["has_local_tool_outputs"], bool)
            )
        ):
            raise validation_error_factory("Run state pending Session write is invalid", UserError)
        state._pending_session_write = copy.deepcopy(cast(_PendingSessionWrite, pending_write))
        if state._pending_session_write.get("response_id") == FAKE_RESPONSES_ID:
            state._pending_session_write["response_id"] = None
    terminal_unrecoverable = state_json.get("terminal_unrecoverable")
    if terminal_unrecoverable is not None:
        # An older label never wrote this marker, so honoring one would let a snapshot claim a
        # resume boundary the schema it declares does not have.
        if (schema_major, schema_minor) < (1, 17) or terminal_unrecoverable is not True:
            raise validation_error_factory("Run state terminal marker is invalid", UserError)
        state._terminal_unrecoverable = True
    if "session_reasoning_item_ids" in state_json:
        session_ids = state_json["session_reasoning_item_ids"]
        if (
            not isinstance(session_ids, list)
            or not all(isinstance(value, str) for value in session_ids)
            or not reasoning_item_ids(state._original_input).issuperset(session_ids)
        ):
            raise validation_error_factory("Invalid session reasoning item IDs.", UserError)
        state._session_reasoning_item_ids = frozenset(session_ids)

    serialized_policy = state_json.get("reasoning_item_id_policy")
    if serialized_policy in {"preserve", "omit"}:
        state._reasoning_item_id_policy = cast(Literal["preserve", "omit"], serialized_policy)
    else:
        state._reasoning_item_id_policy = None
    serialized_prompt_cache_key = state_json.get("generated_prompt_cache_key")
    state._generated_prompt_cache_key = (
        serialized_prompt_cache_key if isinstance(serialized_prompt_cache_key, str) else None
    )
    state.set_tool_use_tracker_snapshot(tracker)
    trace_data = state_json.get("trace")
    if isinstance(trace_data, Mapping):
        state._trace_state = TraceState.from_json(trace_data)
    else:
        state._trace_state = None
    state._sandbox = sandbox

    _validate_completed_tool_invocations(
        state,
        reconstruct_legacy=(schema_major, schema_minor) < (1, 15),
        validation_error_factory=validation_error_factory,
    )

    # A partially resolved turn retains completed requests alongside pending ones.
    # Check bindings only after validating completion records and reconstructing legacy ones.
    response = state._last_processed_response
    if response is not None and state._retry_step_open():
        bound_ids = {run.request_item.id for run in response.mcp_approval_requests}
        for item in response.new_items:
            if not isinstance(item, MCPApprovalRequestItem) or item.raw_item.id in bound_ids:
                continue
            record = context._tool_invocations.get(item.raw_item.id)
            if record is None or not record.completed:
                raise validation_error_factory(_MISSING_HOSTED_MCP_SERVER, UserError)

    if publish_contexts and staged_contexts:
        _publish_restored_contexts(state, staged_contexts)
    return state


def _deserialize_mcp_omissions(value: Any) -> MCPOmissions:
    if not isinstance(value, dict):
        raise UserError("Invalid MCP argument omission paths.")
    return {
        key: None if child is None else _deserialize_mcp_omissions(child)
        for key, child in value.items()
    }


def _apply_mcp_omissions(value: Any, omitted: MCPOmissions) -> None:
    if isinstance(value, dict):
        for name, branch in omitted.items():
            if name not in value:
                continue
            if branch is None:
                if value[name] is None:
                    del value[name]
            else:
                _apply_mcp_omissions(value[name], branch)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            branch = omitted.get(str(index))
            if branch:
                _apply_mcp_omissions(item, branch)


def _reconcile_mcp_arguments(
    call: ResponseFunctionToolCall, paths: MCPOmissions
) -> ResponseFunctionToolCall:
    # Only compare historical nulls against completed work. Never edit replay or dispatch data.
    try:
        arguments = json.loads(call.arguments)
        _apply_mcp_omissions(arguments, paths)
        return call.model_copy(update={"arguments": json.dumps(arguments)})
    except (TypeError, ValueError, RecursionError):
        return call


def _validate_completed_tool_invocations(
    state: RunState[Any, Agent[Any]],
    *,
    reconstruct_legacy: bool = False,
    validation_error_factory: RunStateValidationErrorFactory = _default_run_state_validation_error,
) -> None:
    """Reconcile invocation bindings with restored calls and outputs."""
    if state._context is None:
        return
    from .run_internal.tool_execution import (
        is_apply_patch_name,
        normalize_apply_patch_fallback_call,
    )

    completed_records = {
        call_id: record
        for call_id, record in state._context._tool_invocations.items()
        if record.completed
    }
    starting_agent = state._starting_agent
    assert starting_agent is not None
    apply_patch_tools = [
        tool
        for agent in _iter_agent_graph(starting_agent)
        for tool in agent.tools
        if isinstance(tool, ApplyPatchTool)
    ]
    legacy_native_tool_names: dict[str, set[str]] = {}
    if reconstruct_legacy:
        native_tool_types = (
            (ComputerTool, "computer_call"),
            (CustomTool, "custom_tool_call"),
            (LocalShellTool, "local_shell_call"),
            (ShellTool, "shell_call"),
            (ApplyPatchTool, "apply_patch_call"),
        )
        for agent in _iter_agent_graph(starting_agent):
            for tool in agent.tools:
                for tool_type, invocation_type in native_tool_types:
                    if isinstance(tool, tool_type):
                        legacy_native_tool_names.setdefault(invocation_type, set()).add(tool.name)
                        break
    resolved_tool_names_by_call_id: dict[str, str] = {}

    def collect_resolved_tool_name(raw_item: Any, tool_name: Any) -> None:
        call_identity = tool_invocation_call_id(raw_item)
        if isinstance(tool_name, str) and tool_name and call_identity is not None:
            _, call_id = call_identity
            if call_id is not None:
                resolved_tool_names_by_call_id.setdefault(call_id, tool_name)

    for run_item in state._generated_items:
        collect_resolved_tool_name(run_item.raw_item, getattr(run_item, "tool_name", None))
    for run_item in state._session_items:
        collect_resolved_tool_name(run_item.raw_item, getattr(run_item, "tool_name", None))
    if state._last_processed_response is not None:
        for run_item in state._last_processed_response.new_items:
            collect_resolved_tool_name(run_item.raw_item, getattr(run_item, "tool_name", None))
        for computer_run in state._last_processed_response.computer_actions:
            collect_resolved_tool_name(computer_run.tool_call, computer_run.computer_tool.name)
        for custom_run in state._last_processed_response.custom_tool_calls:
            collect_resolved_tool_name(custom_run.tool_call, custom_run.custom_tool.name)
        for local_shell_run in state._last_processed_response.local_shell_calls:
            collect_resolved_tool_name(
                local_shell_run.tool_call,
                local_shell_run.local_shell_tool.name,
            )
        for shell_run in state._last_processed_response.shell_calls:
            collect_resolved_tool_name(shell_run.tool_call, shell_run.shell_tool.name)
        for apply_patch_run in state._last_processed_response.apply_patch_calls:
            collect_resolved_tool_name(
                apply_patch_run.tool_call,
                apply_patch_run.apply_patch_tool.name,
            )
        for missing_run in state._last_processed_response.function_tools_not_found:
            collect_resolved_tool_name(missing_run.tool_call, missing_run.tool_name)

    restored_call_occurrences: list[
        dict[
            tuple[str, str, str],
            tuple[Any, FunctionToolLookupKey | None, str | None, str | None],
        ]
    ] = []
    restored_outputs: dict[tuple[str, str], Any] = {}
    uncanonical_call_ids: set[str] = set()

    def record_raw_item(
        raw_item: Any,
        *,
        tool_lookup_key: FunctionToolLookupKey | None = None,
        tool_name: str | None = None,
        invocation_role: str | None = None,
        allow_handoff_alternative: bool = False,
    ) -> None:
        output_identity = tool_output_identity(raw_item)
        if output_identity is not None:
            restored_outputs.setdefault(output_identity, raw_item)

        occurrence: dict[
            tuple[str, str, str],
            tuple[Any, FunctionToolLookupKey | None, str | None, str | None],
        ] = {}

        call_identity = tool_invocation_call_id(raw_item)
        if tool_name is None:
            if call_identity is not None and call_identity[1] is not None:
                tool_name = resolved_tool_names_by_call_id.get(call_identity[1])
                if tool_name is None:
                    candidate_names = legacy_native_tool_names.get(call_identity[0], set())
                    if len(candidate_names) == 1:
                        tool_name = next(iter(candidate_names))

        def add_identity(role: str | None) -> None:
            identity = tool_invocation_identity(
                raw_item,
                tool_lookup_key=tool_lookup_key,
                tool_name=tool_name,
                invocation_role=role,
            )
            if identity is not None:
                occurrence.setdefault(identity, (raw_item, tool_lookup_key, tool_name, role))

        add_identity(invocation_role)
        if allow_handoff_alternative and invocation_role is None:
            add_identity("handoff")
        raw_name = getattr(raw_item, "name", None)
        if isinstance(raw_item, Mapping):
            raw_name = raw_item.get("name")
        if any(is_apply_patch_name(raw_name, tool) for tool in apply_patch_tools):
            try:
                fallback_call = normalize_apply_patch_fallback_call(raw_item)
            except ModelBehaviorError:
                fallback_call = None
            if fallback_call is not None:
                fallback_identity = tool_invocation_identity(
                    fallback_call,
                    tool_name=tool_name,
                )
                if fallback_identity is not None:
                    occurrence.setdefault(
                        fallback_identity,
                        (fallback_call, None, tool_name, None),
                    )
        if occurrence:
            restored_call_occurrences.append(occurrence)
        elif call_identity is not None and call_identity[1] is not None:
            uncanonical_call_ids.add(call_identity[1])

    # A handoff can leave the original MCP call only in session history.
    mcp_calls: dict[str, ToolCallItem] = {}

    def record_run_item(run_item: RunItem) -> None:
        if (
            isinstance(run_item, ToolCallItem)
            and isinstance(run_item.raw_item, ResponseFunctionToolCall)
            and run_item.raw_item.call_id in completed_records
            and run_item.tool_origin is not None
            and run_item.tool_origin.type == ToolOriginType.MCP
        ):
            mcp_calls.setdefault(run_item.raw_item.call_id, run_item)
        record_raw_item(
            run_item.raw_item,
            tool_lookup_key=getattr(run_item, "tool_lookup_key", None),
            tool_name=getattr(run_item, "tool_name", None),
            invocation_role="handoff" if isinstance(run_item, HandoffCallItem) else None,
        )

    for run_item in state._generated_items:
        record_run_item(run_item)
    for run_item in state._session_items:
        record_run_item(run_item)
    if state._last_processed_response is not None:
        for run_item in state._last_processed_response.new_items:
            record_run_item(run_item)
    responses_for_invocation_validation = state._model_responses
    if (
        state._last_processed_response is None
        and getattr(state._current_step, "response_accepted", False)
        and responses_for_invocation_validation
    ):
        # A server-accepted response is checkpointed before fallible local processing. Its raw
        # invocations remain durable for diagnostics, but they are not registered runtime work
        # unless response processing succeeds.
        responses_for_invocation_validation = responses_for_invocation_validation[:-1]
    for response in responses_for_invocation_validation:
        for index, raw_item in enumerate(response._ordered_output()):
            paths = response._omitted_mcp_arguments.get(index)
            if (
                paths
                and isinstance(raw_item, ResponseFunctionToolCall)
                and raw_item.call_id in mcp_calls
            ):
                item = mcp_calls[raw_item.call_id]
                if get_function_tool_lookup_key_for_call(
                    raw_item
                ) == get_function_tool_lookup_key_for_call(item.raw_item):
                    raw_item = _reconcile_mcp_arguments(raw_item, paths)
            record_raw_item(raw_item, allow_handoff_alternative=True)
    if isinstance(state._original_input, list):
        for raw_item in state._original_input:
            record_raw_item(raw_item, allow_handoff_alternative=True)

    occurrences_by_call_id: dict[
        str,
        list[
            dict[
                tuple[str, str, str],
                tuple[Any, FunctionToolLookupKey | None, str | None, str | None],
            ]
        ],
    ] = {}
    for occurrence in restored_call_occurrences:
        call_ids = {call_id for _, call_id, _ in occurrence}
        if len(call_ids) == 1:
            occurrences_by_call_id.setdefault(next(iter(call_ids)), []).append(occurrence)

    if reconstruct_legacy:
        output_call_ids = {call_id for _, call_id in restored_outputs}
        for call_id, occurrences in occurrences_by_call_id.items():
            if call_id in state._context._tool_invocations or call_id in uncanonical_call_ids:
                continue
            if call_id not in output_call_ids:
                continue
            common_identities = set(occurrences[0])
            for occurrence in occurrences[1:]:
                common_identities.intersection_update(occurrence)
            completed_identities = [
                identity
                for identity in common_identities
                if (identity[0], call_id) in restored_outputs
            ]
            if completed_identities:
                identity = next(
                    (
                        candidate
                        for candidate in completed_identities
                        if occurrences[0][candidate][3] is None
                    ),
                    completed_identities[0],
                )
                details = next(
                    occurrence[identity] for occurrence in occurrences if identity in occurrence
                )
            else:
                identity, details = next(
                    candidate for occurrence in occurrences for candidate in occurrence.items()
                )
            raw_item, tool_lookup_key, tool_name, invocation_role = details
            invocation_type, _, _ = identity
            status = state._context._tool_invocation_status(
                raw_item,
                tool_lookup_key=tool_lookup_key,
                tool_name=tool_name,
                invocation_role=invocation_role,
            )
            if status is not None:
                if completed_identities:
                    state._context._mark_tool_call_completed(
                        restored_outputs[(invocation_type, call_id)]
                    )
                else:
                    state._context._mark_tool_invocation_executed(
                        raw_item,
                        tool_lookup_key=tool_lookup_key,
                        tool_name=tool_name,
                        invocation_role=invocation_role,
                    )

        interruptions = getattr(state._current_step, "interruptions", ())
        for approval_item in interruptions:
            if isinstance(approval_item, ToolApprovalItem):
                try:
                    state._context._restore_pending_approval_binding(approval_item)
                except ModelBehaviorError:
                    pending_call_id = state._context._resolve_call_id(approval_item)
                    if pending_call_id is not None:
                        state._context._restored_unbound_approval_call_ids.add(pending_call_id)

        state._context._mark_restored_unbound_approval_call_ids()

    state._context._restored_unbound_approval_call_ids.update(
        {
            call_id
            for call_id in occurrences_by_call_id
            if call_id not in state._context._tool_invocations
        }
        | uncanonical_call_ids
    )

    for call_id, record in completed_records.items():
        expected_call = (record.invocation_type, call_id, record.fingerprint)
        expected_output = (record.invocation_type, call_id)
        occurrences = occurrences_by_call_id.get(call_id, [])
        if (
            not occurrences
            or call_id in uncanonical_call_ids
            or any(expected_call not in occurrence for occurrence in occurrences)
            or expected_output not in restored_outputs
        ):
            raise validation_error_factory(
                "RunState completed tool invocation does not match a restored tool call "
                "and output.",
                UserError,
            )


def _deserialize_model_responses(responses_data: list[dict[str, Any]]) -> list[ModelResponse]:
    """Deserialize model responses from JSON data.

    Args:
        responses_data: List of serialized model response dictionaries.

    Returns:
        List of ModelResponse instances.
    """

    result = []
    for resp_data in responses_data:
        usage = deserialize_usage(resp_data.get("usage", {}))

        output: list[Any] = []
        for item in resp_data["output"]:
            if not isinstance(item, Mapping):
                output.append(item)
            elif item.get("type") == "message":
                output.append(_deserialize_message_output_item(item))
            elif item.get("type") in {"program", "function_call"}:
                output.append(_deserialize_tool_call_raw_item(item))
            elif item.get("type") == "program_output":
                output.append(_deserialize_tool_call_output_raw_item(item))
            else:
                output.append(item)

        response_id = normalize_response_id(resp_data.get("response_id"))
        request_id = resp_data.get("request_id")

        has_program_output = any(
            isinstance(item, Mapping) and item.get("type") in {"program", "program_output"}
            for item in output
        )
        model_response = ModelResponse._from_provider_output(
            usage=usage,
            output=output,
            restored_program_output=has_program_output,
            response_id=response_id,
            request_id=request_id,
            checkpoint_reason=resp_data.get("checkpoint_reason"),
            end_turn=resp_data.get("end_turn"),
        )
        if "updated_effort" in resp_data:
            effort = resp_data["updated_effort"]
            if not isinstance(effort, str) or not effort:
                raise UserError("Invalid saved reasoning effort.")
            model_response._updated_effort = effort
        digests = resp_data.get("accepted_tool_result_digests", [])
        if not isinstance(digests, list) or not all(
            isinstance(value, str)
            and len(value) == 64
            and all(c in "0123456789abcdef" for c in value)
            for value in digests
        ):
            raise UserError("Invalid accepted tool result digests.")
        model_response._accepted_tool_result_digests = tuple(digests)
        omissions = resp_data.get("omitted_mcp_arguments", {})
        if not isinstance(omissions, dict):
            raise UserError("Invalid MCP argument omission paths.")
        for index, call in enumerate(output):
            if str(index) in omissions and isinstance(call, ResponseFunctionToolCall):
                model_response._omitted_mcp_arguments[index] = _deserialize_mcp_omissions(
                    omissions[str(index)]
                )
        result.append(model_response)

    return result


def _deserialize_items(
    items_data: list[dict[str, Any]],
    agent_map: dict[str, Agent[Any]],
    *,
    agent_identity_map: Mapping[str, Agent[Any]] | None = None,
    validation_error_factory: RunStateValidationErrorFactory = _default_run_state_validation_error,
) -> list[RunItem]:
    """Deserialize run items from JSON data.

    Args:
        items_data: List of serialized run item dictionaries.
        agent_map: Map of agent names to agent instances.

    Returns:
        List of RunItem instances.
    """

    result: list[RunItem] = []

    def _capture_diagnostic_args(*values: object) -> Callable[[], tuple[object, ...]]:
        def diagnostic_args() -> tuple[object, ...]:
            return values

        return diagnostic_args

    def _capture_diagnostic_extra(**values: object) -> Callable[[], Mapping[str, object]]:
        def diagnostic_extra() -> Mapping[str, object]:
            return values

        return diagnostic_extra

    def _resolve_agent_info(
        item_data: Mapping[str, Any], item_type: str
    ) -> tuple[Agent[Any] | None, str | None]:
        """Resolve agent from serialized data."""
        candidate_name: str | None = None
        fields = ["agent"]
        if item_type == "handoff_output_item":
            fields.extend(["source_agent", "target_agent"])

        for agent_field in fields:
            raw_agent = item_data.get(agent_field)
            if isinstance(raw_agent, Mapping):
                candidate_name = raw_agent.get("name") or candidate_name
            elif isinstance(raw_agent, str):
                candidate_name = raw_agent

            agent_candidate = _resolve_agent_from_data(
                raw_agent,
                agent_map,
                agent_identity_map,
                validation_error_factory=validation_error_factory,
            )
            if agent_candidate is not None:
                return agent_candidate, agent_candidate.name

        return None, candidate_name

    for item_data in items_data:
        item_type = item_data.get("type")
        if not item_type:
            logger.warning("Item missing type field, skipping")
            continue

        agent, agent_name = _resolve_agent_info(item_data, item_type)
        if agent is None:
            if agent_name:
                log_model_and_tool_data_warning(
                    logger,
                    "Agent not found, skipping item",
                    diagnostic_message="Agent %s not found, skipping item",
                    diagnostic_args=_capture_diagnostic_args(agent_name),
                )
            else:
                log_model_and_tool_data_warning(
                    logger,
                    "Item missing agent field, skipping",
                    diagnostic_message="Item missing agent field, skipping: %s",
                    diagnostic_args=_capture_diagnostic_args(item_type),
                )
            continue

        raw_item_data = item_data["raw_item"]
        normalized_raw_item = (
            dict(raw_item_data) if isinstance(raw_item_data, Mapping) else raw_item_data
        )

        try:
            if item_type == "input_item":
                normalized_raw_item = copy.deepcopy(normalized_raw_item)
                input_id = item_data.get("input_id")
                if isinstance(input_id, str):
                    input_item = InputItem(
                        agent=agent,
                        raw_item=cast(TResponseInputItem, normalized_raw_item),
                        input_id=input_id,
                    )
                else:
                    input_item = InputItem(
                        agent=agent,
                        raw_item=cast(TResponseInputItem, normalized_raw_item),
                    )
                result.append(input_item)

            elif item_type == "message_output_item":
                raw_item_msg = _deserialize_message_output_item(normalized_raw_item)
                result.append(MessageOutputItem(agent=agent, raw_item=raw_item_msg))

            elif item_type == "tool_search_call_item":
                raw_item_tool_search_call = coerce_tool_search_call_raw_item(normalized_raw_item)
                result.append(ToolSearchCallItem(agent=agent, raw_item=raw_item_tool_search_call))

            elif item_type == "tool_search_output_item":
                raw_item_tool_search_output = coerce_tool_search_output_raw_item(
                    normalized_raw_item
                )
                result.append(
                    ToolSearchOutputItem(agent=agent, raw_item=raw_item_tool_search_output)
                )

            elif item_type == "tool_call_item":
                # Tool call items can be function calls, shell calls, apply_patch calls,
                # MCP calls, etc. Check the type field to determine which type to deserialize as
                raw_item_tool = _deserialize_tool_call_raw_item(normalized_raw_item)
                # Preserve display metadata if it was stored with the item.
                description = item_data.get("description")
                title = item_data.get("title")
                tool_origin = _deserialize_tool_origin(item_data.get("tool_origin"))
                result.append(
                    ToolCallItem(
                        agent=agent,
                        raw_item=raw_item_tool,
                        description=description,
                        title=title,
                        tool_origin=tool_origin,
                        _resolved_tool_name=(
                            item_data.get("tool_name")
                            if isinstance(item_data.get("tool_name"), str)
                            else None
                        ),
                    )
                )

            elif item_type == "tool_call_output_item":
                # For tool call outputs, validate and convert the raw dict
                # Try to determine the type based on the dict structure
                raw_item_output = _deserialize_tool_call_output_raw_item(normalized_raw_item)
                if raw_item_output is None:
                    continue
                stored_custom_data = item_data.get("custom_data")
                custom_data = (
                    stored_custom_data
                    if isinstance(stored_custom_data, dict) and stored_custom_data
                    else None
                )
                result.append(
                    ToolCallOutputItem(
                        agent=agent,
                        raw_item=raw_item_output,
                        output=item_data.get("output", ""),
                        tool_origin=_deserialize_tool_origin(item_data.get("tool_origin")),
                        custom_data=custom_data,
                    )
                )

            elif item_type == "provider_item":
                result.append(
                    ProviderItem(agent=agent, raw_item=restore_output(normalized_raw_item))
                )
            elif item_type == "reasoning_item":
                raw_item_reason = ResponseReasoningItem(**normalized_raw_item)
                result.append(ReasoningItem(agent=agent, raw_item=raw_item_reason))

            elif item_type == "handoff_call_item":
                raw_item_handoff = ResponseFunctionToolCall.model_validate(
                    normalized_raw_item, by_name=True
                )
                result.append(HandoffCallItem(agent=agent, raw_item=raw_item_handoff))

            elif item_type == "handoff_output_item":
                source_agent = _resolve_agent_from_data(
                    item_data.get("source_agent"),
                    agent_map,
                    agent_identity_map,
                    validation_error_factory=validation_error_factory,
                )
                target_agent = _resolve_agent_from_data(
                    item_data.get("target_agent"),
                    agent_map,
                    agent_identity_map,
                    validation_error_factory=validation_error_factory,
                )

                # If we cannot resolve both agents, skip this item gracefully
                if source_agent is None or target_agent is None:
                    source_name = item_data.get("source_agent")
                    target_name = item_data.get("target_agent")
                    log_model_and_tool_data_warning(
                        logger,
                        "Skipping handoff output item: could not resolve agents",
                        diagnostic_message=(
                            "Skipping handoff_output_item: could not resolve agents "
                            "(source=%s, target=%s)."
                        ),
                        diagnostic_args=_capture_diagnostic_args(source_name, target_name),
                    )
                    continue

                # For handoff output items, we need to validate the raw_item
                # as a TResponseInputItem (which is a union type)
                # If validation fails, use the raw dict as-is (for test compatibility)
                try:
                    raw_item_handoff_output = _response_input_adapter().validate_python(
                        normalized_raw_item
                    )
                except ValidationError:
                    # If validation fails, use the raw dict as-is
                    # This allows tests to use mock data that doesn't match
                    # the exact TResponseInputItem union types
                    raw_item_handoff_output = normalized_raw_item  # type: ignore[assignment]
                result.append(
                    HandoffOutputItem(
                        agent=agent,
                        raw_item=raw_item_handoff_output,
                        source_agent=source_agent,
                        target_agent=target_agent,
                    )
                )

            elif item_type == "compaction_item":
                try:
                    raw_item_compaction = _response_input_adapter().validate_python(
                        normalized_raw_item
                    )
                except ValidationError:
                    raw_item_compaction = normalized_raw_item  # type: ignore[assignment]
                result.append(CompactionItem(agent=agent, raw_item=raw_item_compaction))

            elif item_type == "mcp_list_tools_item":
                raw_item_mcp_list = McpListTools(**normalized_raw_item)
                result.append(MCPListToolsItem(agent=agent, raw_item=raw_item_mcp_list))

            elif item_type == "mcp_approval_request_item":
                raw_item_mcp_req = McpApprovalRequest(**normalized_raw_item)
                result.append(MCPApprovalRequestItem(agent=agent, raw_item=raw_item_mcp_req))

            elif item_type == "mcp_approval_response_item":
                # Validate and convert the raw dict to McpApprovalResponse
                raw_item_mcp_response = _MCP_APPROVAL_RESPONSE_ADAPTER.validate_python(
                    normalized_raw_item
                )
                caller = normalized_raw_item.get("caller")
                if caller is not None:
                    cast(dict[str, Any], raw_item_mcp_response)["caller"] = caller
                result.append(MCPApprovalResponseItem(agent=agent, raw_item=raw_item_mcp_response))

            elif item_type == "tool_approval_item":
                approval_item = _deserialize_tool_approval_item(
                    item_data,
                    agent_map=agent_map,
                    agent_identity_map=agent_identity_map,
                    fallback_agent=agent,
                    pre_normalized_raw_item=normalized_raw_item,
                    validation_error_factory=validation_error_factory,
                )
                if approval_item is not None:
                    result.append(approval_item)

        except UserError:
            raise
        except Exception as e:
            log_model_and_tool_action_warning(
                logger,
                "Failed to deserialize item",
                e,
                diagnostic_extra=_capture_diagnostic_extra(item_type=item_type),
            )
            continue

    return result


def _deserialize_items_with_source_indexes(
    items_data: list[dict[str, Any]],
    agent_map: dict[str, Agent[Any]],
    *,
    agent_identity_map: Mapping[str, Agent[Any]] | None = None,
    validation_error_factory: RunStateValidationErrorFactory = _default_run_state_validation_error,
) -> tuple[list[RunItem], list[int]]:
    """Deserialize items while retaining indexes of source entries that survived."""
    items: list[RunItem] = []
    source_indexes: list[int] = []
    for source_index, item_data in enumerate(items_data):
        deserialized = _deserialize_items(
            [item_data],
            agent_map,
            agent_identity_map=agent_identity_map,
            validation_error_factory=validation_error_factory,
        )
        items.extend(deserialized)
        source_indexes.extend([source_index] * len(deserialized))
    return items, source_indexes


def _restore_current_response_item_identities(
    state: RunState[Any],
    *,
    serialized_generated_items: Any,
    generated_source_indexes: Sequence[int],
    last_processed_response_data: Any,
    current_step_data: Mapping[str, Any],
    allow_nested_ownership: bool,
    current_response_generated_item_ownership: Any,
) -> None:
    """Relink one response from explicit generated-item ownership after deserialization."""
    from .run_internal.run_steps import NextStepInterruption

    processed_response = state._last_processed_response
    if processed_response is None:
        return
    current_step = state._current_step
    if not isinstance(current_step, NextStepInterruption):
        return
    if not isinstance(serialized_generated_items, list):
        return
    if not isinstance(last_processed_response_data, Mapping):
        return

    serialized_processed_items = last_processed_response_data.get("new_items")
    if not isinstance(serialized_processed_items, list) or not serialized_processed_items:
        return
    if len(processed_response.new_items) != len(serialized_processed_items):
        return
    current_step_payload = current_step_data.get("data")
    if not isinstance(current_step_payload, Mapping):
        return
    serialized_interruptions = current_step_payload.get("interruptions")
    if not isinstance(serialized_interruptions, list) or not serialized_interruptions:
        return
    if len(current_step.interruptions) != len(serialized_interruptions):
        return
    ownership = current_response_generated_item_ownership
    if not isinstance(ownership, Mapping):
        return
    source_start = ownership.get("start")
    source_end = ownership.get("end")
    interruption_indexes = ownership.get("interruptions")
    if type(source_start) is not int or type(source_end) is not int:
        return
    if source_start < 0 or source_end != len(serialized_generated_items):
        return
    processed_end = source_start + len(serialized_processed_items)
    # Handoff filters can clear prior items without resetting the model turn count.
    if processed_end > source_end:
        return
    if not isinstance(interruption_indexes, list):
        return
    if len(interruption_indexes) != len(serialized_interruptions):
        return
    if serialized_generated_items[source_start:processed_end] != serialized_processed_items:
        return
    seen_indexes: set[int] = set()
    for index, approval, serialized in zip(
        interruption_indexes, current_step.interruptions, serialized_interruptions, strict=True
    ):
        if index is None:
            if not allow_nested_ownership or not state._has_nested_approval_owner(approval):
                return
        elif (
            type(index) is not int
            or not processed_end <= index < source_end
            or index in seen_indexes
            or serialized_generated_items[index] != serialized
        ):
            return
        else:
            seen_indexes.add(index)

    restored_indexes_by_source: dict[int, list[int]] = {}
    for restored_index, source_index in enumerate(generated_source_indexes):
        restored_indexes_by_source.setdefault(source_index, []).append(restored_index)

    restored_current_response_items: list[RunItem] = []
    for source_index in range(source_start, source_end):
        restored_indexes = restored_indexes_by_source.get(source_index)
        if restored_indexes is None or len(restored_indexes) != 1:
            return
        restored_current_response_items.append(state._generated_items[restored_indexes[0]])

    processed_item_count = len(serialized_processed_items)
    restored_processed_items = restored_current_response_items[:processed_item_count]
    restored_interruptions = [
        approval if index is None else restored_current_response_items[index - source_start]
        for index, approval in zip(interruption_indexes, current_step.interruptions, strict=True)
    ]
    if not all(isinstance(item, ToolApprovalItem) for item in restored_interruptions):
        return

    # A callback can fail after a local output is committed to execution history,
    # before that output reaches public history. All other current-response items
    # must still be the same terminal suffix in both histories.
    session_item_ids = {id(item) for item in state._session_items}
    public_current_response_items: list[RunItem] = []
    for index, item in enumerate(restored_current_response_items):
        if id(item) in session_item_ids:
            public_current_response_items.append(item)
        elif index < processed_item_count or not isinstance(item, ToolCallOutputItem):
            return
    session_start = len(state._session_items) - len(public_current_response_items)
    if session_start < 0 or any(
        generated_item is not session_item
        for generated_item, session_item in zip(
            public_current_response_items,
            state._session_items[session_start:],
            strict=True,
        )
    ):
        return

    processed_response.new_items = restored_processed_items
    current_step.interruptions = cast(list[ToolApprovalItem], restored_interruptions)


def _clone_original_input(original_input: str | list[Any]) -> str | list[Any]:
    """Return a deep copy of the original input so later mutations don't leak into saved state."""
    if isinstance(original_input, str):
        return original_input
    return copy.deepcopy(original_input)


_TRUSTED_RUN_STATE_ERROR_MESSAGES = frozenset(
    {
        _AMBIGUOUS_AGENT_OWNERS,
        _AMBIGUOUS_HANDOFF_DESTINATION,
        _AMBIGUOUS_MCP_REJECTION,
        _INVALID_SIBLING_STORAGE,
        _MISSING_HOSTED_MCP_SERVER,
        _AMBIGUOUS_DECLARED_HANDOFF,
        "Invalid skill catalog schema version.",
        "RunState cannot distinguish routes to skill owners. Use unique agent names.",
        "Restore the original pinned skill catalog.",
        "Skill access denied.",
        "Invalid local MCP approval schema version.",
        "Invalid response metadata schema version.",
        "Restore the original local MCP approval policy.",
        "Run state JSON must be an object",
        "Run state is missing schema version",
        "Run state handoff input guardrail marker is invalid",
        "Run state approval default requires schema 1.26 or later.",
        "Run state provider items require schema 1.29 or later.",
        "Renewals, reasoning IDs and sibling forks require schema 1.31 or later.",
        "Run state approval default must be a boolean.",
        "Cannot restore a protected nested agent tool. Provide the matching "
        "tool on the parent when loading the state, or retry the original in-memory state.",
        "Run state schema version has an invalid type",
        (
            "Run state schema version is not supported. "
            f"Supported versions are: {', '.join(sorted(SUPPORTED_SCHEMA_VERSIONS))}. "
            f"The latest supported version is {RENEWAL_SCHEMA_VERSION}."
        ),
        "Run state agent not found in agent map",
        (
            "Cannot safely restore legacy duplicate-agent identities with hooks. "
            "Start a new run with unique agent names; the saved hook ordering is unavailable."
        ),
        "Invalid session reasoning item IDs.",
        "Run state pending_input must be a list",
        "Run state pending Session write is invalid",
        "Invalid tool output guardrail result boundary",
        "Run state tool output guardrail result boundary requires schema 1.20.",
        "Run state terminal marker is invalid",
        "Run state references an agent identity that is not present in the restored graph",
        "Function approval owner is absent from the restored graph.",
        (
            "RunState context was serialized from a custom type; provide context_deserializer "
            "or context_override to restore it."
        ),
        (
            "RunState context was omitted during serialization; provide context_override "
            "to supply it."
        ),
        (
            "RunState context requires explicit restoration; provide context_deserializer or "
            "context_override to restore it."
        ),
        "Serialized run state context must be a mapping to use context_deserializer.",
        (
            "RunState restoration does not support RunContextWrapper subclasses; "
            "provide the custom context value directly or wrap it in RunContextWrapper."
        ),
        "Context deserializer failed while rebuilding RunState context.",
        "Serialized run state context must be a mapping. Please provide one.",
        "Run state nested_history_owned_session_item_refs must be a list of objects",
        (
            "Run state nested_history_owned_session_item_refs entries must contain a "
            "non-negative integer index and input_index, and 64-character digest"
        ),
        "Run state nested history ownership references a missing session item",
        "Run state nested history ownership references a missing input item",
        "Run state nested history ownership session digest does not match",
        "Run state nested history ownership input digest does not match",
        "RunState tool_invocations must be a mapping.",
        "RunState tool_invocations contains an invalid call ID.",
        "RunState tool invocation must be a mapping.",
        "RunState tool invocation contains invalid lifecycle data.",
        "Hosted MCP approval decisions require a non-empty request id.",
        (
            "Persistent hosted MCP approval decisions require a non-empty server_label "
            "and tool name."
        ),
        "RunState completed tool invocation does not match a restored tool call and output.",
        "RunState sandbox resume state contains an invalid manifest",
        "RunState sandbox resume state has an invalid envelope",
        *(
            "Run state contains Programmatic Tool Calling data but uses schema version "
            f"{schema_version}. Programmatic Tool Calling requires schema version "
            f"{_PROGRAMMATIC_TOOL_CALLING_MIN_SCHEMA_VERSION} or later."
            for schema_version in SUPPORTED_SCHEMA_VERSIONS
        ),
    }
)


def _known_run_state_error_message(error: BaseException) -> str | None:
    if type(error) not in {UserError, ValueError}:
        return None
    try:
        args = cast(Any, BaseException.args).__get__(error, type(error))
    except BaseException:
        return None
    if type(args) is not tuple or len(args) != 1 or type(args[0]) is not str:
        return None
    message = args[0]
    return message if message in _TRUSTED_RUN_STATE_ERROR_MESSAGES else None


def _trusted_run_state_validation_message(
    error: BaseException,
    trusted_validation_errors: Sequence[tuple[BaseException, str]],
) -> str | None:
    message = _known_run_state_error_message(error)
    if message is None:
        return None
    return next(
        (
            trusted_message
            for trusted_error, trusted_message in trusted_validation_errors
            if trusted_error is error and trusted_message == message
        ),
        None,
    )
