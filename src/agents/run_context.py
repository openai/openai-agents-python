from __future__ import annotations

import copy
import json
import weakref
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Annotated, Any, Generic
from uuid import uuid4

from pydantic import (
    Field,
    GetCoreSchemaHandler,
    ModelWrapValidatorHandler,
    TypeAdapter,
    model_serializer,
    model_validator,
)
from pydantic.dataclasses import dataclass as pydantic_dataclass
from pydantic_core import PydanticSerializationUnexpectedValue, core_schema
from typing_extensions import Self, TypeVar

from ._tool_identity import (
    FunctionToolLookupKey,
    HostedMCPApprovalKey,
    HostedMCPApprovalRequestIdentity,
    get_function_tool_approval_keys,
    get_function_tool_lookup_key,
    get_hosted_mcp_approval_request_identity,
    is_reserved_synthetic_tool_namespace,
    tool_qualified_name,
)
from ._tool_invocation import (
    is_mcp_approval_invocation,
    is_tool_invocation_digest,
    is_tool_invocation_type,
    tool_invocation_approval_scope,
    tool_invocation_call_id,
    tool_invocation_identity,
    tool_invocation_identity_and_scope,
    tool_output_identity,
)
from .exceptions import ModelBehaviorError, UserError
from .usage import Usage

if TYPE_CHECKING:
    from .items import ToolApprovalItem, TResponseInputItem
else:
    # Keep runtime annotations resolvable for TypeAdapter users (e.g., Temporal's
    # Pydantic data converter) without importing items.py and introducing cycles.
    ToolApprovalItem = Any
    TResponseInputItem = Any

TContext = TypeVar("TContext", default=Any)


# Only public inspection consults this view. Execution and context
# converters read the isolated wrapper's own records.
_discovery_queries: ContextVar[Mapping[int, RunContextWrapper[Any]] | None] = ContextVar(
    "discovery_queries", default=None
)


class _FunctionToolApprovalKey(str):
    """An owner-bound key that transports approval state without an agent graph."""

    _agent_ref: weakref.ReferenceType[Any] | None
    tool_key: str
    owner_token: str
    _PREFIX = "__agents_function_approval__:"

    def __new__(cls, agent: Any, tool_key: str) -> _FunctionToolApprovalKey:
        identity = getattr(agent, "_function_approval_identity", None)
        if identity is None or identity[0]() is not agent:
            # A weak identity witness also detects a shallow-copied agent cache.
            identity = (weakref.ref(agent), uuid4().hex)
            agent._function_approval_identity = identity
        value = cls._PREFIX + json.dumps([identity[1], tool_key], separators=(",", ":"))
        key = super().__new__(cls, value)
        key._agent_ref = identity[0]
        key.tool_key = tool_key
        key.owner_token = identity[1]
        return key

    @property
    def agent(self) -> Any:
        return self._agent_ref() if self._agent_ref is not None else None

    def __hash__(self) -> int:
        return hash((_FunctionToolApprovalKey, self.owner_token, self.tool_key))

    def __eq__(self, other: object) -> bool:
        if self is other:
            return True
        if not isinstance(other, _FunctionToolApprovalKey):
            return False
        if self.owner_token != other.owner_token or self.tool_key != other.tool_key:
            return False
        if self._agent_ref is None or other._agent_ref is None:
            return self._agent_ref is None and other._agent_ref is None
        owner = self.agent
        return owner is not None and owner is other.agent

    def __ne__(self, other: object) -> bool:
        return not self == other

    def __deepcopy__(self, memo: dict[int, Any]) -> _FunctionToolApprovalKey:
        # A checkpoint copies decisions, not the application-owned agent graph.
        return self

    @classmethod
    def _from_serialized(cls, value: str) -> _FunctionToolApprovalKey:
        if not value.startswith(cls._PREFIX):
            raise ValueError("Not a function approval key")
        identity = json.loads(value[len(cls._PREFIX) :])
        if (
            not isinstance(identity, list)
            or len(identity) != 2
            or not isinstance(identity[0], str)
            or not isinstance(identity[1], str)
        ):
            raise ValueError("Invalid function approval key")
        key = str.__new__(cls, value)
        # A transported token can reattach only to its original live owner.
        # Names and tool signatures cannot authorize a different capability.
        key._agent_ref = None
        key.tool_key = identity[1]
        key.owner_token = identity[0]
        return key

    @staticmethod
    def _serialize(value: Any) -> str:
        if not isinstance(value, _FunctionToolApprovalKey):
            # Let the approval-key union select its native/hosted MCP branch.
            raise PydanticSerializationUnexpectedValue("Not a function approval key")
        return str(value)

    @classmethod
    def __get_pydantic_core_schema__(
        cls, source_type: Any, handler: GetCoreSchemaHandler
    ) -> core_schema.CoreSchema:
        return core_schema.union_schema(
            [
                core_schema.is_instance_schema(cls),
                core_schema.no_info_after_validator_function(
                    cls._from_serialized, core_schema.str_schema()
                ),
            ],
            serialization=core_schema.plain_serializer_function_ser_schema(cls._serialize),
        )


_ApprovalKey = Annotated[
    _FunctionToolApprovalKey | str | HostedMCPApprovalKey, Field(union_mode="left_to_right")
]


@dataclass(eq=False)
class _ToolInvocationRecord:
    """Tracks the canonical identity and lifecycle of one provider tool call ID."""

    invocation_type: str
    approval_scope: str
    fingerprint: str
    executed: bool = False
    completed: bool = False
    mcp_protected: bool = False

    def __post_init__(self) -> None:
        # Context converters carry the reservation, never the live request identity.
        self.mcp_request_id: str | None = uuid4().hex if self.mcp_protected else None

    def reserve_mcp_request(self) -> str:
        if self.mcp_request_id is None:
            self.mcp_protected = True
            self.mcp_request_id = uuid4().hex
        return self.mcp_request_id


def _normalize_approval_record(value: Mapping[str, Any]) -> Mapping[str, Any]:
    """Convert older boolean defaults while preserving the remaining per-call decisions."""
    approved = value.get("approved")
    rejected = value.get("rejected")
    if not isinstance(approved, bool) and not isinstance(rejected, bool):
        return value
    record = dict(value)
    if isinstance(approved, bool):
        record["approved"] = []
    if isinstance(rejected, bool):
        record["rejected"] = []
    if approved is True:
        record["default_decision"] = True
    elif rejected is True:
        record["default_decision"] = False
    return record


# Temporal calls pydantic_core.to_json without a type adapter. Register the
# serializer on the record itself so this path also filters live approvals.
@pydantic_dataclass(eq=False)
class _ApprovalRecord:
    """Exact call decisions and an optional default for undecided calls."""

    approved: list[str] = field(default_factory=list)
    rejected: list[str] = field(default_factory=list)
    rejection_messages: dict[str, str] = field(default_factory=dict)
    sticky_rejection_message: str | None = None
    sticky_scope: str | None = None
    default_decision: bool | None = None

    def __post_init__(self) -> None:
        # Only dataclass fields are transported by Pydantic and Temporal.
        self.live_mcp_grants: set[str] = set()
        self.live_memory_requests: dict[str, str] = {}
        self.live_memory_session: tuple[str, str | None] | None = None
        # A reused wrapper can outlive its RunState. Keep the approved
        # registration and invoker without retaining the worker graph.
        self.live_memory_grant: (
            tuple[weakref.ReferenceType[Any], weakref.ReferenceType[Any]] | str | None
        ) = None

    @model_serializer(mode="wrap")
    def _serialize_decisions(self, handler: Any) -> Any:
        # A generic context converter has no agent graph or pending requests
        # to validate the live witnesses. Only RunState can transfer these grants.
        if not self.has_live_memory_decision:
            return handler(self)
        saved = copy.copy(self)
        saved.approved = [key for key in self.approved if key not in self.live_memory_requests]
        if self.default_decision is True:
            saved.default_decision = None
            saved.sticky_scope = None
        return handler(saved)

    @property
    def has_live_memory_decision(self) -> bool:
        return self.live_memory_grant is not None or bool(self.live_memory_requests)

    @model_validator(mode="before")
    @classmethod
    def _read_legacy_default(cls, value: Any) -> Any:
        # Context converters also restore these records outside RunState.
        return _normalize_approval_record(value) if isinstance(value, Mapping) else value


@dataclass(eq=False)
class RunContextWrapper(Generic[TContext]):
    """This wraps the context object that you passed to `Runner.run()`. It also contains
    information about the usage of the agent run so far.

    NOTE: Contexts are not passed to the LLM. They're a way to pass dependencies and data to code
    you implement, like tool functions, callbacks, hooks, etc.
    """

    context: TContext
    """The context object (or None), passed by you to `Runner.run()`"""

    usage: Usage = field(default_factory=Usage)
    """The usage of the agent run so far. For streamed responses, the usage will be stale until the
    last chunk of the stream is processed.
    """

    turn_input: list[TResponseInputItem] = field(default_factory=list)
    _approvals: dict[_ApprovalKey, _ApprovalRecord] = field(default_factory=dict)
    _tool_invocations: dict[str, _ToolInvocationRecord] = field(
        default_factory=dict,
        init=False,
        repr=False,
    )
    tool_input: Any | None = None
    """Structured input for the current agent tool run, when available."""
    _allow_legacy_approval_binding_reconstruction: bool = field(
        default=False,
        init=False,
        repr=False,
    )
    _restored_unbound_approval_call_ids: set[str] = field(
        default_factory=set,
        init=False,
        repr=False,
    )

    @model_validator(mode="wrap")
    @classmethod
    def _restore_converted_tool_state(
        cls, value: Any, handler: ModelWrapValidatorHandler[Self]
    ) -> Self:
        restored = handler(value)
        # Pydantic dumps init=False dataclass fields but does not validate them
        # back into the instance. Preserve the invocation and resume checks that
        # must accompany transported approval decisions without adding public
        # constructor parameters.
        if isinstance(value, dict):
            if "_tool_invocations" in value:
                restored._tool_invocations = TypeAdapter(
                    dict[str, _ToolInvocationRecord]
                ).validate_python(value["_tool_invocations"])
            if "_allow_legacy_approval_binding_reconstruction" in value:
                restored._allow_legacy_approval_binding_reconstruction = TypeAdapter(
                    bool
                ).validate_python(value["_allow_legacy_approval_binding_reconstruction"])
            if "_restored_unbound_approval_call_ids" in value:
                restored._restored_unbound_approval_call_ids = TypeAdapter(
                    set[str]
                ).validate_python(value["_restored_unbound_approval_call_ids"])
        return restored

    def _resolve_function_approval_owners(self, starting_agent: Any) -> None:
        """Reattach transported decisions only to their original live agents.

        Generic context converters cannot prove ownership for cloned, recreated,
        or cross-process agents. Those agents require fresh approval decisions.
        """
        detached = [
            key
            for key in self._approvals
            if isinstance(key, _FunctionToolApprovalKey) and key._agent_ref is None
        ]
        if not detached:
            return
        from ._public_agent import get_public_agent
        from ._run_state_agent_identity import _iter_agent_graph

        configured: dict[str, Any] = {}
        for agent in _iter_agent_graph(starting_agent):
            owner = get_public_agent(agent)
            identity = getattr(owner, "_function_approval_identity", None)
            if identity is not None and identity[0]() is owner:
                configured[identity[1]] = owner
        for key in detached:
            resolved_owner = configured.get(key.owner_token)
            # Keep unresolved records dormant for later runs with their owner.
            # They cannot match owner-bound execution or enter this checkpoint.
            if resolved_owner is None:
                continue
            record = self._approvals.pop(key)
            resolved = _FunctionToolApprovalKey(resolved_owner, key.tool_key)
            # A fresh live decision takes precedence over transported state.
            self._approvals.setdefault(resolved, record)

    def _share_tool_state_with(self, target: RunContextWrapper[Any]) -> None:
        """Share tool approval and invocation state with a derived context wrapper."""
        target._approvals = self._approvals
        target._tool_invocations = self._tool_invocations
        target._allow_legacy_approval_binding_reconstruction = (
            self._allow_legacy_approval_binding_reconstruction
        )
        target._restored_unbound_approval_call_ids = self._restored_unbound_approval_call_ids

    def _copy_for_run_state(self) -> RunContextWrapper[TContext]:
        """Copy SDK-owned tool state for an independently resumable checkpoint."""
        copied = copy.copy(self)
        # Usage accrues in place through Usage.add, which also extends
        # request_usage_entries, so a shared instance would let one resumed
        # checkpoint's tokens land on every other checkpoint and on the result
        # the checkpoints came from.
        copied.usage = copy.deepcopy(self.usage)
        copied._approvals = copy.deepcopy(self._approvals)
        copied._tool_invocations = copy.deepcopy(self._tool_invocations)
        copied._restored_unbound_approval_call_ids = set(self._restored_unbound_approval_call_ids)
        from .agent_tool_state import set_agent_tool_state_scope

        set_agent_tool_state_scope(copied, uuid4().hex)
        return copied

    @staticmethod
    def _to_str_or_none(value: Any) -> str | None:
        if isinstance(value, str):
            return value
        if value is not None:
            try:
                return str(value)
            except Exception:
                return None
        return None

    @staticmethod
    def _resolve_tool_name(approval_item: ToolApprovalItem) -> str:
        raw = approval_item.raw_item
        if approval_item.tool_name:
            return approval_item.tool_name
        candidate: Any | None
        if isinstance(raw, dict):
            candidate = raw.get("name") or raw.get("type")
        else:
            candidate = getattr(raw, "name", None) or getattr(raw, "type", None)
        return RunContextWrapper._to_str_or_none(candidate) or "unknown_tool"

    @staticmethod
    def _resolve_tool_namespace(approval_item: ToolApprovalItem) -> str | None:
        raw = approval_item.raw_item
        if isinstance(approval_item.tool_namespace, str) and approval_item.tool_namespace:
            return approval_item.tool_namespace
        if isinstance(raw, dict):
            candidate = raw.get("namespace")
        else:
            candidate = getattr(raw, "namespace", None)
        return RunContextWrapper._to_str_or_none(candidate)

    @staticmethod
    def _resolve_approval_key(approval_item: ToolApprovalItem) -> str:
        tool_name = RunContextWrapper._resolve_tool_name(approval_item)
        tool_namespace = RunContextWrapper._resolve_tool_namespace(approval_item)
        lookup_key = RunContextWrapper._resolve_tool_lookup_key(approval_item)
        approval_keys = get_function_tool_approval_keys(
            tool_name=tool_name,
            tool_namespace=tool_namespace,
            tool_lookup_key=lookup_key,
            prefer_legacy_same_name_namespace=lookup_key is None,
        )
        if approval_keys:
            return approval_keys[-1]
        return tool_qualified_name(tool_name, tool_namespace) or tool_name or "unknown_tool"

    @staticmethod
    def _resolve_approval_keys(approval_item: ToolApprovalItem) -> tuple[str, ...]:
        """Return all approval keys that should mirror this approval record."""
        lookup_key = RunContextWrapper._resolve_tool_lookup_key(approval_item)
        return get_function_tool_approval_keys(
            tool_name=RunContextWrapper._resolve_tool_name(approval_item),
            tool_namespace=RunContextWrapper._resolve_tool_namespace(approval_item),
            allow_bare_name_alias=getattr(approval_item, "_allow_bare_name_alias", False),
            tool_lookup_key=lookup_key,
            prefer_legacy_same_name_namespace=lookup_key is None,
        )

    @staticmethod
    def _resolve_tool_lookup_key(approval_item: ToolApprovalItem) -> FunctionToolLookupKey | None:
        candidate = getattr(approval_item, "tool_lookup_key", None)
        if isinstance(candidate, tuple):
            return candidate

        raw = approval_item.raw_item
        if isinstance(raw, dict):
            raw_type = raw.get("type")
        else:
            raw_type = getattr(raw, "type", None)
        if raw_type != "function_call":
            return None

        tool_name = RunContextWrapper._resolve_tool_name(approval_item)
        tool_namespace = RunContextWrapper._resolve_tool_namespace(approval_item)
        if is_reserved_synthetic_tool_namespace(tool_name, tool_namespace):
            return None
        return get_function_tool_lookup_key(tool_name, tool_namespace)

    @staticmethod
    def _resolve_call_id(approval_item: ToolApprovalItem) -> str | None:
        hosted_request = get_hosted_mcp_approval_request_identity(approval_item)
        if hosted_request is not None:
            return hosted_request.request_id

        raw = approval_item.raw_item
        if isinstance(raw, dict):
            raw_type = raw.get("type")
            provider_data = raw.get("provider_data")
            if (
                isinstance(provider_data, dict)
                and provider_data.get("type") == "mcp_approval_request"
            ):
                candidate = provider_data.get("id")
                if isinstance(candidate, str):
                    return candidate
            candidate = raw.get("id") if raw_type == "mcp_approval_request" else raw.get("call_id")
            if candidate is None and raw_type is None:
                candidate = raw.get("id")
        else:
            raw_type = getattr(raw, "type", None)
            provider_data = getattr(raw, "provider_data", None)
            if (
                isinstance(provider_data, dict)
                and provider_data.get("type") == "mcp_approval_request"
            ):
                candidate = provider_data.get("id")
                if isinstance(candidate, str):
                    return candidate
            candidate = (
                getattr(raw, "id", None)
                if raw_type == "mcp_approval_request"
                else getattr(raw, "call_id", None)
            )
            if candidate is None and raw_type is None:
                candidate = getattr(raw, "id", None)
        return RunContextWrapper._to_str_or_none(candidate)

    @staticmethod
    def _approval_keys_for_scope(
        approval_key: _ApprovalKey, approval_scope: str | None
    ) -> tuple[_ApprovalKey, ...]:
        if approval_key == "apply_patch" and approval_scope is not None:
            return (f"apply_patch:{approval_scope}", approval_key)
        return (approval_key,)

    @staticmethod
    def _function_approval_key(
        tool_key: str, approval_item: ToolApprovalItem | None
    ) -> _FunctionToolApprovalKey | None:
        if approval_item is None:
            return None
        identity = tool_invocation_call_id(approval_item.raw_item)
        if identity is None or identity[0] != "function_call":
            return None
        from ._public_agent import get_public_agent

        return _FunctionToolApprovalKey(get_public_agent(approval_item.agent), tool_key)

    def _approval_records_for_key(
        self,
        tool_key: str,
        approval_item: ToolApprovalItem | None = None,
        *,
        call_id: str | None = None,
        approval_scope: str | None = None,
    ) -> tuple[_ApprovalRecord, ...]:
        """Resolve an owner-bound execution query or an unambiguous name-only query."""
        scoped_key = self._function_approval_key(tool_key, approval_item)
        records: list[_ApprovalRecord] = []
        if scoped_key is not None:
            scoped_record = self._approvals.get(scoped_key)
            if scoped_record is not None:
                records.append(scoped_record)
        elif approval_item is None:
            scoped_records = [
                record
                for key, record in self._approvals.items()
                if isinstance(key, _FunctionToolApprovalKey) and key.tool_key == tool_key
            ]
            # An exact call can identify its owner even when sticky defaults cannot.
            if len(scoped_records) > 1 and call_id is not None:
                scoped_records = [
                    record
                    for record in scoped_records
                    if self._get_per_call_approval_status_for_record(record, call_id) is not None
                ]
            if len(scoped_records) == 1:
                records.extend(scoped_records)
        legacy = (
            self._get_approval_record_for_key(tool_key, call_id, approval_scope=approval_scope)
            if scoped_key is None and call_id is not None
            else self._approvals.get(tool_key)
        )
        if legacy is not None:
            if scoped_key is not None:
                # Old snapshots have no trustworthy owner for a sticky function grant.
                # Retain only actual per-call decisions; never infer an owner on first use.
                legacy = copy.copy(legacy)
                legacy.default_decision = None
                legacy.sticky_scope = None
                legacy.sticky_rejection_message = None
            records.append(legacy)
            # A pre-1.18 function decision can be in the legacy record while
            # a newly selected default belongs to the scoped record.
            if call_id is not None and len(records) > 1:
                records.sort(
                    key=lambda record: (
                        self._get_per_call_approval_status_for_record(record, call_id) is None
                    )
                )
        if approval_item is None and call_id is not None and self._is_pending_mcp_request(call_id):
            # Name-only inspection cannot attribute another agent's default to this request.
            return tuple(
                record
                for record in records
                if self._get_per_call_approval_status_for_record(record, call_id) is not None
            )
        return tuple(records)

    def _get_or_create_approval_entry(
        self,
        approval_key: _ApprovalKey,
        *,
        approval_scope: str | None = None,
    ) -> _ApprovalRecord:
        approval_entry = self._approvals.get(approval_key)
        scoped_key = self._approval_keys_for_scope(approval_key, approval_scope)[0]
        if scoped_key != approval_key:
            other_scope = approval_entry is not None and (
                (
                    approval_entry.sticky_scope is not None
                    and approval_entry.sticky_scope != approval_scope
                )
                or any(
                    invocation.approval_scope != approval_scope
                    for decisions in (
                        approval_entry.approved,
                        approval_entry.rejected,
                        approval_entry.live_mcp_grants,
                    )
                    for call_id in decisions
                    if (invocation := self._tool_invocations.get(call_id)) is not None
                )
            )
            if scoped_key in self._approvals or other_scope:
                approval_key = scoped_key
                approval_entry = self._approvals.get(approval_key)
        if approval_entry is None:
            approval_entry = _ApprovalRecord()
            self._approvals[approval_key] = approval_entry
        return approval_entry

    def _approved_tool_invocation_status(
        self,
        raw_item: Any,
        *,
        tool_lookup_key: FunctionToolLookupKey | None = None,
        tool_name: str | None = None,
        invocation_role: str | None = None,
        approval_item: ToolApprovalItem | None = None,
    ) -> tuple[tuple[str, str], bool, bool] | None:
        """Validate an invocation and return status when an approval decision applies."""
        status = self._tool_invocation_status(
            raw_item,
            tool_lookup_key=tool_lookup_key,
            tool_name=tool_name,
            invocation_role=invocation_role,
        )
        if status is None:
            return None
        identity = tool_invocation_identity_and_scope(
            raw_item,
            tool_lookup_key=tool_lookup_key,
            tool_name=tool_name,
            invocation_role=invocation_role,
        )
        if identity is None:
            return None
        _, call_id, approval_scope, _ = identity
        sticky_approval_keys = self._matching_sticky_approval_keys(
            raw_item,
            tool_lookup_key=tool_lookup_key,
            tool_name=tool_name,
            approval_scope=approval_scope,
            approval_item=approval_item,
        )
        has_per_call_decision = any(
            self._get_per_call_approval_status_for_record(record, call_id) is not None
            for record in self._approvals.values()
        )
        if not has_per_call_decision and not sticky_approval_keys:
            return None
        return status

    def _tool_invocation_status(
        self,
        raw_item: Any,
        *,
        tool_lookup_key: FunctionToolLookupKey | None = None,
        tool_name: str | None = None,
        invocation_role: str | None = None,
        fresh_function_mcp_policy: bool | None = None,
    ) -> tuple[tuple[str, str], bool, bool] | None:
        """Validate and register one canonical invocation for a provider call ID."""
        call_identity = tool_invocation_call_id(raw_item)
        call_id = call_identity[1] if call_identity is not None else None
        is_restored_unbound = (
            call_id is not None and call_id in self._restored_unbound_approval_call_ids
        )
        identity = tool_invocation_identity_and_scope(
            raw_item,
            tool_lookup_key=tool_lookup_key,
            tool_name=tool_name,
            invocation_role=invocation_role,
        )
        if identity is None:
            if is_mcp_approval_invocation(raw_item):
                return None
            if call_id is not None and call_id in self._tool_invocations:
                raise ModelBehaviorError(
                    "Model reused a tool call ID for a different invocation. "
                    "Use a unique call ID for each tool invocation."
                )
            return None
        invocation_type, call_id, approval_scope, fingerprint = identity
        record = self._tool_invocations.get(call_id)
        if record is None:
            if is_restored_unbound:
                return None
            record = _ToolInvocationRecord(
                invocation_type=invocation_type,
                approval_scope=approval_scope,
                fingerprint=fingerprint,
                mcp_protected=fresh_function_mcp_policy is True,
            )
            self._tool_invocations[call_id] = record
        elif (
            record.invocation_type != invocation_type
            or record.approval_scope != approval_scope
            or record.fingerprint != fingerprint
        ):
            raise ModelBehaviorError(
                "Model reused a tool call ID for a different invocation. "
                "Use a unique call ID for each tool invocation."
            )
        elif (
            fresh_function_mcp_policy is not None
            and not record.completed
            and (fresh_function_mcp_policy or record.mcp_request_id is not None)
        ):
            raise UserError("Local MCP approvals require a fresh tool call ID.")
        if is_restored_unbound:
            return None
        return ((invocation_type, call_id), record.completed, record.executed)

    def _rebind_tool_invocation(
        self,
        raw_item: Any,
        *,
        previous_identity: tuple[str, str, str],
        tool_lookup_key: FunctionToolLookupKey | None = None,
        tool_name: str | None = None,
        invocation_role: str | None = None,
    ) -> tuple[tuple[str, str], bool, bool] | None:
        """Replace an unresolved invocation identity before execution begins."""
        identity = tool_invocation_identity_and_scope(
            raw_item,
            tool_lookup_key=tool_lookup_key,
            tool_name=tool_name,
            invocation_role=invocation_role,
        )
        if identity is None:
            return None
        invocation_type, call_id, approval_scope, fingerprint = identity
        record = self._tool_invocations.get(call_id)
        resolved_identity = (invocation_type, approval_scope, fingerprint)
        if record is None:
            return self._tool_invocation_status(
                raw_item,
                tool_lookup_key=tool_lookup_key,
                tool_name=tool_name,
                invocation_role=invocation_role,
            )
        current_identity = (
            record.invocation_type,
            record.approval_scope,
            record.fingerprint,
        )
        if current_identity == resolved_identity:
            return ((invocation_type, call_id), record.completed, record.executed)
        matches_previous = (
            record.invocation_type == previous_identity[0]
            and call_id == previous_identity[1]
            and record.fingerprint == previous_identity[2]
        )
        if not matches_previous or record.executed or record.completed:
            raise ModelBehaviorError(
                "Model reused a tool call ID for a different invocation. "
                "Use a unique call ID for each tool invocation."
            )
        record.invocation_type = invocation_type
        record.approval_scope = approval_scope
        record.fingerprint = fingerprint
        return ((invocation_type, call_id), False, False)

    def _matching_sticky_approval_keys(
        self,
        raw_item: Any,
        *,
        tool_lookup_key: FunctionToolLookupKey | None,
        tool_name: str | None = None,
        approval_scope: str,
        approval_item: ToolApprovalItem | None = None,
    ) -> frozenset[_ApprovalKey]:
        """Return sticky approval keys that independently authorize this tool identity."""
        if isinstance(raw_item, Mapping):
            mapping = raw_item
        else:
            model_dump = getattr(raw_item, "model_dump", None)
            dumped = (
                model_dump(exclude_none=True, exclude_unset=True) if callable(model_dump) else None
            )
            mapping = dumped if isinstance(dumped, Mapping) else {}
        provider_data = mapping.get("provider_data")
        if (
            mapping.get("type") == "hosted_tool_call"
            and isinstance(provider_data, Mapping)
            and provider_data.get("type") == "mcp_approval_request"
        ):
            merged = dict(mapping)
            merged.update(provider_data)
            mapping = merged

        invocation_type = mapping.get("type")
        if not isinstance(invocation_type, str):
            return frozenset()
        tool_name = tool_name or self._to_str_or_none(mapping.get("name"))
        tool_namespace = self._to_str_or_none(mapping.get("namespace"))
        if invocation_type == "function_call":
            approval_keys: tuple[_ApprovalKey, ...] = get_function_tool_approval_keys(
                tool_name=tool_name,
                tool_namespace=tool_namespace,
                tool_lookup_key=tool_lookup_key,
                include_legacy_deferred_key=True,
            )
        elif invocation_type == "mcp_approval_request":
            server_label = self._to_str_or_none(mapping.get("server_label"))
            approval_keys = (
                (("hosted_mcp", server_label, tool_name),)
                if server_label is not None and tool_name is not None
                else ()
            )
        else:
            if tool_name is None:
                tool_name = {
                    "apply_patch_call": "apply_patch",
                    "computer_call": "computer",
                    "local_shell_call": "local_shell",
                    "shell_call": "shell",
                }.get(invocation_type)
            approval_keys = (tool_name,) if tool_name else ()

        matching_keys: set[_ApprovalKey] = set()
        for approval_key in approval_keys:
            if invocation_type == "function_call":
                if not isinstance(approval_key, str):
                    continue
                scoped_key = self._function_approval_key(approval_key, approval_item)
                if scoped_key is None:
                    continue
                approval_key = scoped_key
            for candidate_key in self._approval_keys_for_scope(approval_key, approval_scope):
                record = self._approvals.get(candidate_key)
                if (
                    record is not None
                    and record.default_decision is not None
                    and record.sticky_scope == approval_scope
                ):
                    matching_keys.add(candidate_key)
        return frozenset(matching_keys)

    def _mark_tool_call_completed(
        self,
        raw_item: Any,
    ) -> None:
        """Mark a canonical invocation completed when its output is committed."""
        identity = tool_output_identity(raw_item)
        if identity is None:
            return
        invocation_type, call_id = identity
        record = self._tool_invocations.get(call_id)
        if record is None or record.invocation_type != invocation_type:
            return
        record.executed = True
        record.completed = True

    def _mark_tool_invocation_executed(
        self,
        raw_item: Any,
        *,
        tool_lookup_key: FunctionToolLookupKey | None = None,
        tool_name: str | None = None,
        invocation_role: str | None = None,
    ) -> None:
        """Mark an invocation executed before the first user-code side effect."""
        status = self._tool_invocation_status(
            raw_item,
            tool_lookup_key=tool_lookup_key,
            tool_name=tool_name,
            invocation_role=invocation_role,
        )
        if status is None:
            return
        _, call_id = status[0]
        self._tool_invocations[call_id].executed = True

    def _restore_pending_approval_binding(self, approval_item: ToolApprovalItem) -> None:
        """Rebuild a missing binding from a serialized pending approval item."""
        if not self._allow_legacy_approval_binding_reconstruction:
            return
        approval_keys: list[str | HostedMCPApprovalKey] = list(
            self._resolve_approval_keys(approval_item)
        )
        hosted_request = get_hosted_mcp_approval_request_identity(approval_item)
        if hosted_request is not None and hosted_request.request_id is not None:
            hosted_key: HostedMCPApprovalKey = (
                hosted_request.approval_identity
                if hosted_request.approval_identity is not None
                else ("hosted_mcp_call", hosted_request.request_id)
            )
            approval_keys.append(hosted_key)
        scope_identity = tool_invocation_approval_scope(
            approval_item.raw_item,
            tool_lookup_key=approval_item.tool_lookup_key,
            tool_name=approval_item.tool_name,
        )
        if scope_identity is not None:
            _, approval_scope = scope_identity
            for approval_key in approval_keys:
                record = self._approvals.get(approval_key)
                if record is not None and record.default_decision is not None:
                    record.sticky_scope = record.sticky_scope or approval_scope
        call_id = self._resolve_call_id(approval_item)
        if call_id is None:
            return
        identity = tool_invocation_identity_and_scope(
            approval_item.raw_item,
            tool_lookup_key=approval_item.tool_lookup_key,
            tool_name=approval_item.tool_name,
        )
        if identity is None:
            self._restored_unbound_approval_call_ids.add(call_id)
            return
        has_matching_decision = False
        for approval_key in approval_keys:
            record = self._approvals.get(approval_key)
            if record is None:
                continue
            has_per_call_decision = (
                self._get_per_call_approval_status_for_record(record, call_id) is not None
            )
            has_sticky_decision = (
                record.sticky_scope == approval_scope
                and self._get_approval_status_for_record(record, call_id) is not None
            )
            has_matching_decision = (
                has_matching_decision or has_per_call_decision or has_sticky_decision
            )
        if has_matching_decision:
            self._tool_invocation_status(
                approval_item.raw_item,
                tool_lookup_key=approval_item.tool_lookup_key,
                tool_name=approval_item.tool_name,
            )

    def _mark_restored_unbound_pending_approval(
        self,
        approval_item: ToolApprovalItem,
    ) -> None:
        """Remember a current-schema pending call whose sticky binding was not restored."""
        if self._allow_legacy_approval_binding_reconstruction:
            return
        call_id = self._resolve_call_id(approval_item)
        if call_id is None:
            return
        identity = tool_invocation_identity_and_scope(
            approval_item.raw_item,
            tool_lookup_key=approval_item.tool_lookup_key,
            tool_name=approval_item.tool_name,
        )
        if identity is None:
            self._restored_unbound_approval_call_ids.add(call_id)
            return
        invocation_type, identity_call_id, approval_scope, fingerprint = identity
        if identity_call_id != call_id:
            self._restored_unbound_approval_call_ids.add(call_id)
            return
        sticky_keys = self._matching_sticky_approval_keys(
            approval_item.raw_item,
            tool_lookup_key=approval_item.tool_lookup_key,
            tool_name=approval_item.tool_name,
            approval_scope=approval_scope,
            approval_item=approval_item,
        )
        has_per_call_decision = any(
            self._get_per_call_approval_status_for_record(record, call_id) is not None
            for record in self._approvals.values()
        )
        if sticky_keys or has_per_call_decision:
            restored_binding = self._tool_invocations.get(call_id)
            if restored_binding is None or (
                restored_binding.invocation_type != invocation_type
                or restored_binding.approval_scope != approval_scope
                or restored_binding.fingerprint != fingerprint
            ):
                self._restored_unbound_approval_call_ids.add(call_id)

    @contextmanager
    def _inspect_approvals_from(self, source: RunContextWrapper[Any]) -> Iterator[None]:
        """Provide the normal lookup to discovery without copying grants into its wrapper."""
        view = {id(self): source}
        token = _discovery_queries.set(view)
        try:
            yield
        finally:
            # A callback can spawn a task which inherits this context.
            view.clear()
            _discovery_queries.reset(token)

    @contextmanager
    def _inspect_live_approvals(self) -> Iterator[None]:
        """Keep enablement checks consistent after reissuing saved requests.

        An enablement callback may still refer to an original interruption.
        Only inspection can match that invocation without the new live token.
        """
        view = _discovery_queries.get()
        if (view and id(self) in view) or not any(
            record.has_live_memory_decision for record in self._approvals.values()
        ):
            yield
            return
        with self._inspect_approvals_from(self):
            yield

    def _for_execution(self) -> RunContextWrapper[TContext]:
        """Detach nested runs from the discovery callback's inspection view."""
        view = _discovery_queries.get()
        return self._copy_for_run_state() if view and id(self) in view else self

    def is_tool_approved(self, tool_name: str, call_id: str) -> bool | None:
        """Return True/False/None for the given tool call."""
        view = _discovery_queries.get()
        if view is not None and (source := view.get(id(self))) is not None and source is not self:
            return source.is_tool_approved(tool_name, call_id)
        hosted_query_record = self._approvals.get(("hosted_mcp_query", tool_name, call_id))
        hosted_query_status = self._get_per_call_approval_status_for_record(
            hosted_query_record,
            call_id,
        )
        if hosted_query_status is not None:
            return hosted_query_status
        for record in self._approval_records_for_key(tool_name, call_id=call_id):
            status = self._get_approval_status_for_record(record, call_id)
            if status is not None:
                return status
        return None

    def _get_approval_status_for_key(
        self, approval_key: str, call_id: str, *, approval_scope: str | None = None
    ) -> bool | None:
        """Return True/False/None for a concrete approval key and tool call."""
        approval_entry = self._get_approval_record_for_key(
            approval_key, call_id, approval_scope=approval_scope
        )
        return self._get_approval_status_for_record(approval_entry, call_id)

    def _get_approval_record_for_key(
        self, approval_key: str, call_id: str, *, approval_scope: str | None = None
    ) -> _ApprovalRecord | None:
        if approval_scope is None:
            invocation = self._tool_invocations.get(call_id)
            approval_scope = invocation.approval_scope if invocation is not None else None
        for scoped_key in self._approval_keys_for_scope(approval_key, approval_scope):
            record = self._approvals.get(scoped_key)
            if record is None or self._get_approval_status_for_record(record, call_id) is None:
                continue
            if self._get_per_call_approval_status_for_record(record, call_id) is not None:
                return record
            if (
                approval_scope is None
                or record.sticky_scope == approval_scope
                or (
                    record.sticky_scope is None
                    and self._allow_legacy_approval_binding_reconstruction
                )
            ):
                return record
        return None

    def _get_approval_status_for_record(
        self,
        approval_entry: _ApprovalRecord | None,
        call_id: str,
    ) -> bool | None:
        """Return True/False/None for an approval record and tool call."""
        if approval_entry is None:
            return None

        exact = self._get_per_call_approval_status_for_record(approval_entry, call_id)
        status = exact if exact is not None else approval_entry.default_decision
        # Inspection and dispatch honor denials but require a live grant for protected calls.
        if (
            status
            and call_id not in approval_entry.live_mcp_grants
            and self._is_pending_mcp_request(call_id)
        ):
            return None
        return status

    def _get_per_call_approval_status_for_key(
        self,
        approval_key: str,
        call_id: str,
    ) -> bool | None:
        """Return only exact-call decisions, ignoring sticky values on the same key."""
        approval_entry = self._approvals.get(approval_key)
        return self._get_per_call_approval_status_for_record(approval_entry, call_id)

    @staticmethod
    def _get_per_call_approval_status_for_record(
        approval_entry: _ApprovalRecord | None,
        call_id: str,
    ) -> bool | None:
        """Return only an exact-call decision from an approval record."""
        if approval_entry is None:
            return None
        if call_id in approval_entry.approved or call_id in approval_entry.live_mcp_grants:
            return True
        if call_id in approval_entry.rejected:
            return False
        return None

    @staticmethod
    def _get_rejection_message_for_key(record: _ApprovalRecord, call_id: str) -> str | None:
        if call_id in record.approved or call_id in record.live_mcp_grants:
            return None
        if call_id in record.rejected:
            return record.rejection_messages.get(call_id)
        if record.default_decision is False:
            return record.rejection_messages.get(call_id, record.sticky_rejection_message)
        return None

    @staticmethod
    def _restore_approval_ids(value: Any) -> list[str]:
        if isinstance(value, list):
            return [item for item in value if isinstance(item, str)]
        return []

    @staticmethod
    def _resolve_hosted_mcp_tool_name(
        approval_item: ToolApprovalItem,
        hosted_request: HostedMCPApprovalRequestIdentity,
    ) -> str | None:
        """Resolve a hosted MCP tool name, including persisted legacy item metadata."""
        if hosted_request.tool_name is not None:
            return hosted_request.tool_name
        persisted_tool_name = getattr(approval_item, "tool_name", None)
        if isinstance(persisted_tool_name, str) and persisted_tool_name:
            return persisted_tool_name
        return None

    def _resolve_hosted_mcp_approval_record(
        self,
        approval_item: ToolApprovalItem,
        *,
        allow_legacy_exact: bool,
    ) -> tuple[_ApprovalRecord | None, str | None, bool]:
        """Resolve the authoritative hosted MCP record and whether it is exact-call-only."""
        hosted_request = get_hosted_mcp_approval_request_identity(approval_item)
        if hosted_request is None or hosted_request.request_id is None:
            return None, None, True

        request_id = hosted_request.request_id
        hosted_identity = hosted_request.approval_identity
        current = self._approvals.get(hosted_identity or ("hosted_mcp_call", request_id))
        if (
            allow_legacy_exact
            and self._get_per_call_approval_status_for_record(current, request_id) is None
        ):
            legacy_key = self._resolve_hosted_mcp_tool_name(approval_item, hosted_request)
            legacy = self._approvals.get(legacy_key) if legacy_key is not None else None
            if self._get_per_call_approval_status_for_record(legacy, request_id) is not None:
                return legacy, request_id, True
        return current, request_id, hosted_identity is None

    def _resolve_hosted_mcp_approval_decision(
        self,
        approval_item: ToolApprovalItem,
        *,
        allow_legacy_exact: bool = True,
    ) -> tuple[bool | None, str | None]:
        """Return a hosted MCP decision and its rejection message from one record."""
        approval_record, request_id, exact_call_only = self._resolve_hosted_mcp_approval_record(
            approval_item,
            allow_legacy_exact=allow_legacy_exact,
        )
        if approval_record is None or request_id is None:
            return None, None

        if exact_call_only:
            status = self._get_per_call_approval_status_for_record(approval_record, request_id)
        else:
            status = self._get_approval_status_for_record(approval_record, request_id)
            if (
                status is not None
                and approval_record.sticky_scope is None
                and self._allow_legacy_approval_binding_reconstruction
            ):
                scope_identity = tool_invocation_approval_scope(
                    approval_item.raw_item,
                    tool_lookup_key=approval_item.tool_lookup_key,
                    tool_name=approval_item.tool_name,
                )
                if scope_identity is not None:
                    approval_record.sticky_scope = scope_identity[1]
        return status, self._get_rejection_message_for_key(approval_record, request_id)

    def get_rejection_message(
        self,
        tool_name: str,
        call_id: str,
        *,
        tool_namespace: str | None = None,
        existing_pending: ToolApprovalItem | None = None,
        tool_lookup_key: FunctionToolLookupKey | None = None,
    ) -> str | None:
        """Return a stored rejection message for a tool call if one exists."""
        # An exact approval may supersede a standing rejection. Both public
        # inspection methods must see the same decisions during discovery.
        view = _discovery_queries.get()
        if view is not None and (source := view.get(id(self))) is not None and source is not self:
            return source.get_rejection_message(
                tool_name,
                call_id,
                tool_namespace=tool_namespace,
                existing_pending=existing_pending,
                tool_lookup_key=tool_lookup_key,
            )
        if existing_pending is not None:
            hosted_request = get_hosted_mcp_approval_request_identity(existing_pending)
            if hosted_request is not None:
                _, rejection_message = self._resolve_hosted_mcp_approval_decision(existing_pending)
                return rejection_message

        hosted_query_record = self._approvals.get(("hosted_mcp_query", tool_name, call_id))
        hosted_query_status = self._get_per_call_approval_status_for_record(
            hosted_query_record,
            call_id,
        )
        if hosted_query_status is not None:
            assert hosted_query_record is not None
            return self._get_rejection_message_for_key(hosted_query_record, call_id)

        candidates: list[str] = []
        explicit_namespace = (
            tool_namespace if isinstance(tool_namespace, str) and tool_namespace else None
        )
        pending_namespace = (
            self._resolve_tool_namespace(existing_pending) if existing_pending is not None else None
        )
        pending_key = (
            self._resolve_approval_key(existing_pending) if existing_pending is not None else None
        )
        pending_tool_name = (
            self._resolve_tool_name(existing_pending) if existing_pending is not None else None
        )
        pending_keys = (
            list(self._resolve_approval_keys(existing_pending))
            if existing_pending is not None
            else []
        )

        if existing_pending is not None and pending_key is not None:
            candidates.append(pending_key)
        explicit_keys = (
            list(
                get_function_tool_approval_keys(
                    tool_name=tool_name,
                    tool_namespace=explicit_namespace,
                    tool_lookup_key=tool_lookup_key,
                    include_legacy_deferred_key=True,
                )
            )
            if explicit_namespace is not None or tool_lookup_key is not None
            else []
        )
        for explicit_key in explicit_keys:
            if explicit_key not in candidates:
                candidates.append(explicit_key)
        if not explicit_keys and pending_namespace and pending_key is not None:
            if pending_key not in candidates:
                candidates.append(pending_key)
        if (
            explicit_namespace is None
            and tool_lookup_key is None
            and existing_pending is None
            and tool_name not in candidates
        ):
            candidates.append(tool_name)
        if existing_pending is not None:
            for pending_candidate in pending_keys:
                if pending_candidate not in candidates:
                    candidates.append(pending_candidate)
            if (
                pending_namespace is None
                and pending_tool_name is not None
                and pending_tool_name not in candidates
            ):
                candidates.append(pending_tool_name)

        for candidate in candidates:
            for record in self._approval_records_for_key(
                candidate, existing_pending, call_id=call_id
            ):
                if self._get_approval_status_for_record(record, call_id) is not None:
                    return self._get_rejection_message_for_key(record, call_id)
        return None

    def _is_pending_mcp_request(self, call_id: str) -> bool:
        record = self._tool_invocations.get(call_id)
        return record is not None and record.mcp_request_id is not None and not record.completed

    def _bind_mcp_request(self, item: ToolApprovalItem) -> None:
        """Bind a local MCP request to this invocation, including detached item copies."""
        status = self._tool_invocation_status(
            item.raw_item, tool_lookup_key=item.tool_lookup_key, tool_name=item.tool_name
        )
        if status is None:
            raise UserError("Local MCP approval requires a bound tool invocation.")
        record = self._tool_invocations[status[0][1]]
        item._mcp_request_id = record.reserve_mcp_request()

    def _apply_approval_decision(
        self,
        approval_item: ToolApprovalItem,
        *,
        always: bool,
        approve: bool,
        rejection_message: str | None = None,
    ) -> None:
        """Record an approval or rejection decision."""
        hosted_request = get_hosted_mcp_approval_request_identity(approval_item)
        if hosted_request is not None:
            call_id = hosted_request.request_id
            if call_id is None:
                raise UserError("Hosted MCP approval decisions require a non-empty request id.")
            hosted_identity = hosted_request.approval_identity
            if always and hosted_identity is None:
                raise UserError(
                    "Persistent hosted MCP approval decisions require a non-empty server_label "
                    "and tool name."
                )
        else:
            call_id = self._resolve_call_id(approval_item)
            hosted_identity = None

        pending = self._tool_invocations.get(call_id) if call_id else None
        request_id = pending.mcp_request_id if pending is not None else None
        if approval_item._mcp_request_id != request_id:
            raise UserError("Use the local MCP approval request issued by this run.")
        if request_id is not None and always:
            raise UserError("Local MCP tool policies require a per-call decision.")

        call_identity = tool_invocation_call_id(approval_item.raw_item)
        if call_identity is not None and call_identity[1] is None:
            raise ModelBehaviorError(
                "Approval decisions require a non-empty call ID for recognized tool invocations."
            )

        raw_item = approval_item.raw_item
        if isinstance(raw_item, Mapping):
            raw_call_id = raw_item.get("call_id") if "call_id" in raw_item else raw_item.get("id")
        else:
            raw_call_id = (
                getattr(raw_item, "call_id", None)
                if hasattr(raw_item, "call_id")
                else getattr(raw_item, "id", None)
            )
        if raw_call_id == "" and not always:
            raise ModelBehaviorError("Per-call approval decisions require a non-empty call ID.")
        invocation = (
            None
            if call_id is None
            else tool_invocation_identity_and_scope(
                approval_item.raw_item,
                tool_lookup_key=approval_item.tool_lookup_key,
                tool_name=approval_item.tool_name,
            )
        )
        if call_id is not None and invocation is None:
            raise ModelBehaviorError("Approval decisions require a canonical invocation identity.")
        if call_id is None and raw_call_id is not None:
            raise ModelBehaviorError("Approval decisions require a canonical invocation identity.")
        scope_identity = tool_invocation_approval_scope(
            approval_item.raw_item,
            tool_lookup_key=approval_item.tool_lookup_key,
            tool_name=approval_item.tool_name,
        )
        if invocation is not None:
            assert call_id is not None
            if invocation[1] != call_id:
                raise ModelBehaviorError(
                    "Approval decision call ID does not match its canonical invocation ID."
                )
            was_restored_unbound = call_id in self._restored_unbound_approval_call_ids
            if was_restored_unbound:
                self._restored_unbound_approval_call_ids.remove(call_id)
            try:
                self._tool_invocation_status(
                    approval_item.raw_item,
                    tool_lookup_key=approval_item.tool_lookup_key,
                    tool_name=approval_item.tool_name,
                )
            finally:
                if was_restored_unbound:
                    self._restored_unbound_approval_call_ids.add(call_id)
        approval_entries: tuple[tuple[_ApprovalRecord, bool], ...]
        if hosted_request is not None:
            approval_keys: tuple[str, ...] = ()
            assert call_id is not None
            hosted_key: HostedMCPApprovalKey
            if hosted_identity is None:
                hosted_key = ("hosted_mcp_call", call_id)
            else:
                hosted_key = hosted_identity
            approval_entries = ((self._get_or_create_approval_entry(hosted_key), always),)
            hosted_tool_name = self._resolve_hosted_mcp_tool_name(
                approval_item,
                hosted_request,
            )
            if hosted_tool_name is not None:
                # Preserve exact name-based lookup without adding an authorization source.
                approval_entries += (
                    (
                        self._get_or_create_approval_entry(
                            ("hosted_mcp_query", hosted_tool_name, call_id)
                        ),
                        False,
                    ),
                )
        else:
            approval_keys = self._resolve_approval_keys(approval_item) or ("unknown_tool",)
            exact_approval_key = self._resolve_approval_key(approval_item)
            decision_keys = (exact_approval_key,) if call_id is None else approval_keys
            approval_entries = tuple(
                (
                    self._get_or_create_approval_entry(
                        self._function_approval_key(approval_key, approval_item) or approval_key,
                        approval_scope=scope_identity[1] if scope_identity is not None else None,
                    ),
                    always and approval_key == exact_approval_key,
                )
                for approval_key in decision_keys
            )

        for approval_entry, entry_is_sticky in approval_entries:
            if entry_is_sticky or call_id is None:
                approval_entry.sticky_scope = (
                    scope_identity[1] if scope_identity is not None else None
                )
                approval_entry.live_memory_grant = (
                    getattr(approval_item, "_memory_grant", None) if approve else None
                )
                approval_entry.live_memory_session = (
                    getattr(approval_item, "_memory_session", None) if approve else None
                )
                approval_entry.default_decision = approve
                approval_entry.sticky_rejection_message = rejection_message
            if call_id is None:
                continue

            # A persistent decision also decides this call, even if the default changes later.
            request = getattr(approval_item, "_memory_request", None)
            if approve and request is not None:
                approval_entry.live_memory_requests[call_id] = request
            else:
                approval_entry.live_memory_requests.pop(call_id, None)
            opposite = approval_entry.rejected if approve else approval_entry.approved
            if call_id in opposite:
                opposite.remove(call_id)
            if request_id is not None and approve:
                approval_entry.live_mcp_grants.add(call_id)
            else:
                approval_entry.live_mcp_grants.discard(call_id)
                target = approval_entry.approved if approve else approval_entry.rejected
                if call_id not in target:
                    target.append(call_id)
            if rejection_message is not None:
                approval_entry.rejection_messages[call_id] = rejection_message
            else:
                approval_entry.rejection_messages.pop(call_id, None)

        if invocation is not None:
            assert call_id is not None
            self._restored_unbound_approval_call_ids.discard(call_id)

    def approve_tool(self, approval_item: ToolApprovalItem, always_approve: bool = False) -> None:
        """Approve a tool call, optionally for future calls.

        Permanent function-tool decisions apply only to the approval item's agent.
        """
        self._apply_approval_decision(
            approval_item,
            always=always_approve,
            approve=True,
        )

    def reject_tool(
        self,
        approval_item: ToolApprovalItem,
        always_reject: bool = False,
        rejection_message: str | None = None,
    ) -> None:
        """Reject a tool call, optionally for future calls.

        Permanent function-tool decisions apply only to the approval item's agent.
        """
        self._apply_approval_decision(
            approval_item,
            always=always_reject,
            approve=False,
            rejection_message=rejection_message,
        )

    def get_approval_status(
        self,
        tool_name: str,
        call_id: str,
        *,
        tool_namespace: str | None = None,
        existing_pending: ToolApprovalItem | None = None,
        tool_lookup_key: FunctionToolLookupKey | None = None,
        current_invocation: ToolApprovalItem | None = None,
    ) -> bool | None:
        """Resolve an execution decision using its current or pending invocation.

        Agent-owned function decisions require an invocation carrying the agent. Use
        ``is_tool_approved`` for name-only inspection of an unambiguous function decision.
        """
        view = _discovery_queries.get()
        source = view.get(id(self)) if view is not None else None
        # Reconstructing bindings while inspecting a pending sibling must
        # change neither the checkpoint nor the callback's own records.
        context = source._copy_for_run_state() if source is not None else self
        return context._resolve_approval_status(
            tool_name,
            call_id,
            tool_namespace=tool_namespace,
            existing_pending=existing_pending,
            tool_lookup_key=tool_lookup_key,
            current_invocation=current_invocation,
            inspecting=source is not None,
        )

    def _resolve_approval_status(
        self,
        tool_name: str,
        call_id: str,
        *,
        tool_namespace: str | None,
        existing_pending: ToolApprovalItem | None,
        tool_lookup_key: FunctionToolLookupKey | None,
        current_invocation: ToolApprovalItem | None,
        inspecting: bool,
    ) -> bool | None:
        if not isinstance(call_id, str) or not call_id:
            raise ModelBehaviorError("Approval-gated tool calls require a non-empty call ID.")
        if existing_pending is not None:
            self._restore_pending_approval_binding(existing_pending)
            pending_identity = tool_invocation_identity(
                existing_pending.raw_item,
                tool_lookup_key=existing_pending.tool_lookup_key,
                tool_name=existing_pending.tool_name,
            )
            if pending_identity is None:
                pending_call_id = self._resolve_call_id(existing_pending)
                if pending_call_id is not None and (
                    current_invocation is None or pending_call_id not in self._tool_invocations
                ):
                    self._restored_unbound_approval_call_ids.add(pending_call_id)
                if current_invocation is None:
                    return None
            hosted_request = get_hosted_mcp_approval_request_identity(existing_pending)
            if hosted_request is not None:
                hosted_status, _ = self._resolve_hosted_mcp_approval_decision(existing_pending)
                if hosted_status is None:
                    return None
                effective_invocation = (
                    current_invocation if current_invocation is not None else existing_pending
                )
                binding_status = self._approved_tool_invocation_status(
                    effective_invocation.raw_item,
                    tool_lookup_key=effective_invocation.tool_lookup_key,
                    tool_name=effective_invocation.tool_name,
                    approval_item=effective_invocation,
                )
                return hosted_status if binding_status is not None else None

        candidates: list[str] = []
        explicit_namespace = (
            tool_namespace if isinstance(tool_namespace, str) and tool_namespace else None
        )
        pending_namespace = (
            self._resolve_tool_namespace(existing_pending) if existing_pending is not None else None
        )
        pending_key = (
            self._resolve_approval_key(existing_pending) if existing_pending is not None else None
        )
        pending_tool_name = (
            self._resolve_tool_name(existing_pending) if existing_pending is not None else None
        )
        pending_keys = (
            list(self._resolve_approval_keys(existing_pending))
            if existing_pending is not None
            else []
        )

        if existing_pending is not None and pending_key is not None:
            candidates.append(pending_key)
        explicit_keys = (
            list(
                get_function_tool_approval_keys(
                    tool_name=tool_name,
                    tool_namespace=explicit_namespace,
                    tool_lookup_key=tool_lookup_key,
                    include_legacy_deferred_key=True,
                )
            )
            if explicit_namespace is not None or tool_lookup_key is not None
            else []
        )
        for explicit_key in explicit_keys:
            if explicit_key not in candidates:
                candidates.append(explicit_key)
        if not explicit_keys and pending_namespace and pending_key is not None:
            if pending_key not in candidates:
                candidates.append(pending_key)
        if (
            explicit_namespace is None
            and tool_lookup_key is None
            and existing_pending is None
            and tool_name not in candidates
        ):
            candidates.append(tool_name)
        if existing_pending is not None:
            for pending_candidate in pending_keys:
                if pending_candidate not in candidates:
                    candidates.append(pending_candidate)
            if (
                pending_namespace is None
                and pending_tool_name is not None
                and pending_tool_name not in candidates
            ):
                candidates.append(pending_tool_name)

        selected_invocation = (
            current_invocation if current_invocation is not None else existing_pending
        )
        if selected_invocation is not None and call_id in self._tool_invocations:
            # Changing the approval owner must not bypass invocation reuse validation.
            self._tool_invocation_status(
                selected_invocation.raw_item,
                tool_lookup_key=selected_invocation.tool_lookup_key,
                tool_name=selected_invocation.tool_name,
            )
        scope_identity = (
            tool_invocation_approval_scope(
                selected_invocation.raw_item,
                tool_lookup_key=selected_invocation.tool_lookup_key,
                tool_name=selected_invocation.tool_name,
            )
            if selected_invocation is not None
            else None
        )
        status: bool | None = None
        matched_record: _ApprovalRecord | None = None
        for candidate in candidates:
            # Runtime name-only queries (such as native operation callbacks) must not
            # borrow an agent-owned function decision from the inspection API.
            records = (
                self._approval_records_for_key(
                    candidate,
                    selected_invocation,
                    call_id=call_id,
                    approval_scope=scope_identity[1] if scope_identity is not None else None,
                )
                if selected_invocation is not None
                else (self._get_approval_record_for_key(candidate, call_id),)
            )
            for record in records:
                status = self._get_approval_status_for_record(record, call_id)
                if status is not None:
                    matched_record = record
                    break
            if status is not None:
                break
        if status is None or matched_record is None or selected_invocation is None:
            return status
        # A shared context can receive a decision while an approval
        # predicate or guardrail awaits. Verify the actual decision here.
        pending = existing_pending or selected_invocation
        request = getattr(pending, "_memory_request", None)
        # A saved request gets its live token only after discovery has
        # resolved the recipients. Inspection still matches the canonical
        # owner, key and invocation. Execution always checks the live token.
        if (
            not inspecting
            and status is True
            and (request is not None or matched_record.has_live_memory_decision)
        ):
            if self._get_per_call_approval_status_for_record(matched_record, call_id) is True:
                if matched_record.live_memory_requests.get(call_id) != request:
                    return None
            elif request is not None or matched_record.live_memory_grant is not None:
                grant = matched_record.live_memory_grant
                current = getattr(pending, "_memory_grant", None)
                # A reused context can receive a decision from a protected
                # graph after discovery in a run with only one worker.
                memory_selection = getattr(pending, "_memory_candidate", None)
                candidate_action = None
                if memory_selection is not None:
                    from .run_state import _selected_memory_grant

                    candidate_action, inventory = memory_selection
                    current = _selected_memory_grant(
                        candidate_action.function_tool, pending.agent, inventory
                    )
                if isinstance(grant, tuple) and isinstance(current, tuple):
                    from .run_state import _same_live_memory_grant

                    if not _same_live_memory_grant(grant, current):
                        return None
                elif not isinstance(grant, str) or grant != current:
                    return None
                if candidate_action is not None:
                    candidate_action._approved_invoker = (
                        candidate_action.function_tool.on_invoke_tool
                    )
            # A delegate can inherit a session from the current Runner.
            # Grants can arrive while a callback is running. Compare the
            # session chosen before discovery with the one in the grant.
            session = getattr(current_invocation, "_memory_session", None)
            if session is not None and matched_record.default_decision is True:
                if matched_record.live_memory_session is None:
                    matched_record.live_memory_session = session
                elif (
                    matched_record.live_memory_session != session
                    and self._get_per_call_approval_status_for_record(matched_record, call_id)
                    is not True
                ):
                    return None
        if matched_record.default_decision is not None:
            if (
                matched_record.sticky_scope is None
                and self._allow_legacy_approval_binding_reconstruction
            ):
                scope_identity = tool_invocation_approval_scope(
                    selected_invocation.raw_item,
                    tool_lookup_key=selected_invocation.tool_lookup_key,
                    tool_name=selected_invocation.tool_name,
                )
                if scope_identity is not None:
                    matched_record.sticky_scope = scope_identity[1]
            binding_status = self._approved_tool_invocation_status(
                selected_invocation.raw_item,
                tool_lookup_key=selected_invocation.tool_lookup_key,
                tool_name=selected_invocation.tool_name,
                approval_item=selected_invocation,
            )
            return status if binding_status is not None else None
        if current_invocation is not None:
            current_identity = tool_invocation_identity(
                current_invocation.raw_item,
                tool_lookup_key=current_invocation.tool_lookup_key,
                tool_name=current_invocation.tool_name,
            )
            if current_identity is None:
                self._approved_tool_invocation_status(
                    current_invocation.raw_item,
                    tool_lookup_key=current_invocation.tool_lookup_key,
                    tool_name=current_invocation.tool_name,
                )
                return None
        binding_status = self._approved_tool_invocation_status(
            selected_invocation.raw_item,
            tool_lookup_key=selected_invocation.tool_lookup_key,
            tool_name=selected_invocation.tool_name,
            approval_item=selected_invocation,
        )
        if binding_status is None:
            current_identity = tool_invocation_identity(
                selected_invocation.raw_item,
                tool_lookup_key=selected_invocation.tool_lookup_key,
                tool_name=selected_invocation.tool_name,
            )
            if current_identity is not None:
                return None
            if existing_pending is not None:
                pending_identity = tool_invocation_identity(
                    existing_pending.raw_item,
                    tool_lookup_key=existing_pending.tool_lookup_key,
                    tool_name=existing_pending.tool_name,
                )
                if pending_identity is None and is_mcp_approval_invocation(
                    existing_pending.raw_item
                ):
                    return None
            return status
        return status

    def _rebuild_approvals(self, approvals: Any) -> None:
        """Restore approvals from serialized state."""
        self._approvals = {}
        if not isinstance(approvals, Mapping):
            return
        for tool_name, record_dict in approvals.items():
            if not isinstance(tool_name, str) or not isinstance(record_dict, dict):
                continue
            self._approvals[tool_name] = self._restore_approval_record(record_dict)

    @classmethod
    def _restore_approval_record(cls, record_dict: Mapping[str, Any]) -> _ApprovalRecord:
        record = _ApprovalRecord()
        record_dict = _normalize_approval_record(record_dict)
        record.approved = cls._restore_approval_ids(record_dict.get("approved"))
        record.rejected = cls._restore_approval_ids(record_dict.get("rejected"))
        default = record_dict.get("default_decision")
        if isinstance(default, bool):
            record.default_decision = default
        rejection_messages = record_dict.get("rejection_messages", {})
        if isinstance(rejection_messages, dict):
            record.rejection_messages = {
                str(call_id): message
                for call_id, message in rejection_messages.items()
                if isinstance(message, str)
            }
        sticky_rejection_message = record_dict.get("sticky_rejection_message")
        if isinstance(sticky_rejection_message, str):
            record.sticky_rejection_message = sticky_rejection_message
        sticky_scope = record_dict.get("sticky_scope")
        if isinstance(sticky_scope, str):
            record.sticky_scope = sticky_scope
        return record

    def _rebuild_tool_invocations(
        self,
        invocations: Any,
        *,
        validation_error_factory: Callable[[str], UserError] = UserError,
    ) -> None:
        """Restore the current-schema canonical tool invocation ledger."""
        self._tool_invocations = {}
        if not isinstance(invocations, Mapping):
            raise validation_error_factory("RunState tool_invocations must be a mapping.")
        for call_id, serialized_invocation in invocations.items():
            if not isinstance(call_id, str) or not call_id:
                raise validation_error_factory(
                    "RunState tool_invocations contains an invalid call ID."
                )
            if not isinstance(serialized_invocation, Mapping):
                raise validation_error_factory("RunState tool invocation must be a mapping.")
            invocation_type = serialized_invocation.get("type")
            approval_scope = serialized_invocation.get("approval_scope")
            fingerprint = serialized_invocation.get("fingerprint")
            executed = serialized_invocation.get("executed")
            completed = serialized_invocation.get("completed")
            if (
                not is_tool_invocation_type(invocation_type)
                or not is_tool_invocation_digest(approval_scope)
                or not is_tool_invocation_digest(fingerprint)
                or not isinstance(executed, bool)
                or not isinstance(completed, bool)
                or (completed and not executed)
            ):
                raise validation_error_factory(
                    "RunState tool invocation contains invalid lifecycle data."
                )
            self._tool_invocations[call_id] = _ToolInvocationRecord(
                invocation_type=invocation_type,
                approval_scope=approval_scope,
                fingerprint=fingerprint,
                executed=executed,
                completed=completed,
            )

    def _mark_restored_unbound_approval_call_ids(self) -> None:
        """Require reapproval for restored per-call decisions without a ledger binding."""
        for record in self._approvals.values():
            for decision in (record.approved, record.rejected):
                self._restored_unbound_approval_call_ids.update(
                    call_id for call_id in decision if call_id not in self._tool_invocations
                )

    def _rebuild_hosted_mcp_approvals(self, approvals: Any) -> None:
        """Restore typed hosted MCP approval records from serialized state."""
        if not isinstance(approvals, list):
            return
        for entry in approvals:
            if not isinstance(entry, Mapping):
                continue
            identity = entry.get("identity")
            decision = entry.get("decision")
            if not isinstance(identity, Mapping) or not isinstance(decision, Mapping):
                continue
            identity_type = identity.get("type")
            if identity_type == "server_tool":
                server_label = identity.get("server_label")
                tool_name = identity.get("tool_name")
                if not isinstance(server_label, str) or not server_label:
                    continue
                if not isinstance(tool_name, str) or not tool_name:
                    continue
                key: HostedMCPApprovalKey = ("hosted_mcp", server_label, tool_name)
            elif identity_type == "request":
                request_id = identity.get("request_id")
                if not isinstance(request_id, str) or not request_id:
                    continue
                key = ("hosted_mcp_call", request_id)
            elif identity_type == "query":
                tool_name = identity.get("tool_name")
                request_id = identity.get("request_id")
                if not isinstance(tool_name, str) or not tool_name:
                    continue
                if not isinstance(request_id, str) or not request_id:
                    continue
                key = ("hosted_mcp_query", tool_name, request_id)
            else:
                continue
            self._approvals[key] = self._restore_approval_record(decision)

    def _fork_with_tool_input(self, tool_input: Any) -> RunContextWrapper[TContext]:
        """Create a child context that shares approvals and usage with tool input set."""
        fork = RunContextWrapper(context=self.context)
        fork.usage = self.usage
        self._share_tool_state_with(fork)
        fork.turn_input = self.turn_input
        fork.tool_input = tool_input
        return fork

    def _fork_without_tool_input(self) -> RunContextWrapper[TContext]:
        """Create a child context that shares approvals and usage without tool input."""
        fork = RunContextWrapper(context=self.context)
        fork.usage = self.usage
        self._share_tool_state_with(fork)
        fork.turn_input = self.turn_input
        return fork


@dataclass(eq=False)
class AgentHookContext(RunContextWrapper[TContext]):
    """Context passed to agent hooks (on_start, on_end)."""
