from __future__ import annotations

import abc
import json
import weakref
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Generic, Literal, TypeAlias, TypeVar, cast
from uuid import uuid4

import pydantic
from openai.types.responses import (
    Response,
    ResponseComputerToolCall,
    ResponseContentPartDoneEvent,
    ResponseCustomToolCall,
    ResponseFileSearchToolCall,
    ResponseFunctionShellToolCall,
    ResponseFunctionShellToolCallOutput,
    ResponseFunctionToolCall,
    ResponseFunctionWebSearch,
    ResponseInputItemParam,
    ResponseOutputItem,
    ResponseOutputItemAddedEvent,
    ResponseOutputItemDoneEvent,
    ResponseOutputMessage,
    ResponseOutputRefusal,
    ResponseOutputText,
    ResponseRefusalDoneEvent,
    ResponseStreamEvent,
    ResponseTextDoneEvent,
    ResponseToolSearchCall,
    ResponseToolSearchOutputItem,
)
from openai.types.responses.response_code_interpreter_tool_call import (
    ResponseCodeInterpreterToolCall,
)
from openai.types.responses.response_function_call_output_item_list_param import (
    ResponseFunctionCallOutputItemListParam,
    ResponseFunctionCallOutputItemParam,
)
from openai.types.responses.response_input_file_content_param import ResponseInputFileContentParam
from openai.types.responses.response_input_image_content_param import ResponseInputImageContentParam
from openai.types.responses.response_input_item_param import (
    ComputerCallOutput,
    FunctionCallOutput,
    LocalShellCallOutput,
    McpApprovalResponse,
)
from openai.types.responses.response_output_item import (
    ImageGenerationCall,
    LocalShellCall,
    LocalShellCallOutput as ResponseLocalShellCallOutput,
    McpApprovalRequest,
    McpCall,
    McpListTools,
    Program,
    ProgramOutput,
)
from openai.types.responses.response_reasoning_item import ResponseReasoningItem
from pydantic import BaseModel
from pydantic_core import from_json
from typing_extensions import assert_never

from . import _debug
from ._tool_identity import (
    FunctionToolLookupKey,
    get_function_tool_lookup_key,
    get_mapping_or_attr,
    tool_trace_name,
)
from ._tool_invocation import _fingerprint, is_tool_invocation_type, tool_invocation_identity
from .exceptions import AgentsException, ModelBehaviorError, UserError, _mark_error_data_redacted
from .logger import logger
from .models.fake_id import FAKE_RESPONSES_ID
from .tool import (
    ToolOrigin,
    ToolOutputFileContent,
    ToolOutputImage,
    ToolOutputText,
    ValidToolOutputPydanticModels,
    ValidToolOutputPydanticModelsTypeAdapter,
    _is_programmatic_tool_call,
)
from .usage import Usage
from .util._approvals import _reject_nonstandard_json_constant
from .util._json import _to_dump_compatible

if TYPE_CHECKING:
    from .agent import Agent

TResponse = Response
"""A type alias for the Response type from the OpenAI SDK."""

TResponseInputItem = ResponseInputItemParam
"""A type alias for the ResponseInputItemParam type from the OpenAI SDK."""

TResponseOutputItem = ResponseOutputItem
"""A type alias for the ResponseOutputItem type from the OpenAI SDK."""

TResponseStreamEvent = ResponseStreamEvent
"""A type alias for the ResponseStreamEvent type from the OpenAI SDK."""

T = TypeVar("T", bound=TResponseOutputItem | TResponseInputItem | dict[str, Any])
ToolSearchCallRawItem: TypeAlias = ResponseToolSearchCall | dict[str, Any]
ToolSearchOutputRawItem: TypeAlias = ResponseToolSearchOutputItem | dict[str, Any]

# Distinguish a missing dict entry from an explicit None value.
_MISSING_ATTR_SENTINEL = object()
_JSON_OUTPUT_ADAPTER: pydantic.TypeAdapter[Any] = pydantic.TypeAdapter(Any)


@dataclass
class RunItemBase(Generic[T], abc.ABC):
    agent: Agent[Any]
    """The agent whose run caused this item to be generated."""

    raw_item: T
    """The raw Responses item from the run. This will always be either an output item (i.e.
    `openai.types.responses.ResponseOutputItem` or an input item
    (i.e. `openai.types.responses.ResponseInputItemParam`).
    """

    _agent_ref: weakref.ReferenceType[Agent[Any]] | None = field(
        init=False,
        repr=False,
        default=None,
    )

    def __post_init__(self) -> None:
        # Store a weak reference so we can release the strong reference later if desired.
        self._agent_ref = weakref.ref(self.agent)

    def __getattribute__(self, name: str) -> Any:
        if name == "agent":
            return self._get_agent_via_weakref("agent", "_agent_ref")
        return super().__getattribute__(name)

    def release_agent(self) -> None:
        """Release the strong reference to the agent while keeping a weak reference."""
        if "agent" not in self.__dict__:
            return
        agent = self.__dict__["agent"]
        if agent is None:
            return
        self._agent_ref = weakref.ref(agent) if agent is not None else None
        # Set to None instead of deleting so dataclass repr/asdict keep working.
        self.__dict__["agent"] = None

    def _get_agent_via_weakref(self, attr_name: str, ref_name: str) -> Any:
        # Preserve the dataclass field so repr/asdict still read it, but lazily resolve the weakref
        # when the stored value is None (meaning release_agent already dropped the strong ref).
        # If the attribute was never overridden we fall back to the default descriptor chain.
        data = object.__getattribute__(self, "__dict__")
        value = data.get(attr_name, _MISSING_ATTR_SENTINEL)
        if value is _MISSING_ATTR_SENTINEL:
            return object.__getattribute__(self, attr_name)
        if value is not None:
            return value
        ref = object.__getattribute__(self, ref_name)
        if ref is not None:
            agent = ref()
            if agent is not None:
                return agent
        return None

    def to_input_item(self) -> TResponseInputItem:
        """Converts this item into an input item suitable for passing to the model."""
        return _output_item_to_input_item(self.raw_item)


@dataclass
class InputItem(RunItemBase[TResponseInputItem]):
    """Represents input admitted while resuming a run."""

    raw_item: TResponseInputItem
    """The normalized input item admitted before the next model call."""

    type: Literal["input_item"] = "input_item"

    input_id: str = field(default_factory=lambda: uuid4().hex)
    """A durable occurrence identifier used for exactly-once conversation tracking."""


@dataclass
class MessageOutputItem(RunItemBase[ResponseOutputMessage]):
    """Represents a message from the LLM."""

    raw_item: ResponseOutputMessage
    """The raw response output message."""

    type: Literal["message_output_item"] = "message_output_item"


@dataclass
class ToolSearchCallItem(RunItemBase[ToolSearchCallRawItem]):
    """Represents a Responses API tool search request emitted by the model."""

    raw_item: ToolSearchCallRawItem
    """The raw tool search call item, preserving partial dict snapshots when needed."""

    type: Literal["tool_search_call_item"] = "tool_search_call_item"

    def to_input_item(self) -> TResponseInputItem:
        """Convert the tool search call into a replayable Responses input item."""
        return _tool_search_item_to_input_item(self.raw_item)


@dataclass
class ToolSearchOutputItem(RunItemBase[ToolSearchOutputRawItem]):
    """Represents the output of a Responses API tool search."""

    raw_item: ToolSearchOutputRawItem
    """The raw tool search output item, preserving partial dict snapshots when needed."""

    type: Literal["tool_search_output_item"] = "tool_search_output_item"

    def to_input_item(self) -> TResponseInputItem:
        """Convert the tool search output into a replayable Responses input item."""
        return _tool_search_item_to_input_item(self.raw_item)


def _tool_search_item_to_input_item(
    raw_item: ToolSearchCallRawItem | ToolSearchOutputRawItem,
) -> TResponseInputItem:
    """Strip output-only tool_search fields before replaying items back to the API."""
    if isinstance(raw_item, dict):
        payload = dict(raw_item)
    elif isinstance(raw_item, BaseModel):
        payload = raw_item.model_dump(exclude_unset=True, by_alias=True)
    else:
        raise AgentsException(f"Unexpected raw item type: {type(raw_item)}")

    payload.pop("created_by", None)
    return cast(TResponseInputItem, payload)


def _output_item_to_input_item(raw_item: Any) -> TResponseInputItem:
    """Convert an output item into replayable input, stripping output-only metadata."""
    item_type = (
        raw_item.get("type") if isinstance(raw_item, dict) else getattr(raw_item, "type", None)
    )
    if item_type in {"tool_search_call", "tool_search_output"}:
        return _tool_search_item_to_input_item(raw_item)

    if isinstance(raw_item, dict):
        payload = dict(raw_item)
    elif isinstance(raw_item, BaseModel):
        payload = raw_item.model_dump(exclude_unset=True, by_alias=True)
    else:
        raise AgentsException(f"Unexpected raw item type: {type(raw_item)}")

    # ``created_by`` is server-assigned, output-only metadata that is absent from the Responses
    # input-item schema, so it must not be replayed back to the API. Several output item types
    # carry it (apply_patch/shell calls and tool-call outputs); the tool_search branch above
    # already drops it, so do the same for every other item type.
    payload.pop("created_by", None)
    if item_type == "shell_call_output":
        # ``shell_call_output.output`` is a list of content chunks that each carry their own
        # output-only ``created_by``. ``payload`` was only shallow-copied above, so rebuild the
        # list with fresh chunk copies to strip the nested field without mutating the caller's
        # original mapping. Mirrors the two-level stripping the runner already does in
        # ``turn_resolution``.
        chunks = payload.get("output")
        if isinstance(chunks, list):
            payload["output"] = [
                {key: value for key, value in chunk.items() if key != "created_by"}
                if isinstance(chunk, dict)
                else chunk
                for chunk in chunks
            ]
    return cast(TResponseInputItem, payload)


def _copy_tool_search_mapping(raw_item: Mapping[str, Any]) -> dict[str, Any]:
    copied = dict(raw_item)
    copied_type = copied.get("type")
    if isinstance(copied_type, str):
        copied["type"] = copied_type
    return copied


def coerce_tool_search_call_raw_item(raw_item: Any) -> ToolSearchCallRawItem:
    """Prefer the typed SDK tool_search call model while tolerating partial snapshots."""
    if isinstance(raw_item, ResponseToolSearchCall):
        return raw_item
    if isinstance(raw_item, Mapping):
        copied = _copy_tool_search_mapping(raw_item)
        if copied.get("type") != "tool_search_call":
            raise AgentsException(f"Unexpected tool search call item type: {copied.get('type')!r}")
        try:
            return ResponseToolSearchCall.model_validate(copied)
        except pydantic.ValidationError:
            return copied
    raise AgentsException(f"Unexpected tool search call item type: {type(raw_item)}")


def coerce_tool_search_output_raw_item(raw_item: Any) -> ToolSearchOutputRawItem:
    """Prefer the typed SDK tool_search output model while tolerating partial snapshots."""
    if isinstance(raw_item, ResponseToolSearchOutputItem):
        return raw_item
    if isinstance(raw_item, Mapping):
        copied = _copy_tool_search_mapping(raw_item)
        if copied.get("type") != "tool_search_output":
            raise AgentsException(
                f"Unexpected tool search output item type: {copied.get('type')!r}"
            )
        try:
            return ResponseToolSearchOutputItem.model_validate(copied)
        except pydantic.ValidationError:
            return copied
    raise AgentsException(f"Unexpected tool search output item type: {type(raw_item)}")


@dataclass
class HandoffCallItem(RunItemBase[ResponseFunctionToolCall]):
    """Represents a tool call for a handoff from one agent to another."""

    raw_item: ResponseFunctionToolCall
    """The raw response function tool call that represents the handoff."""

    type: Literal["handoff_call_item"] = "handoff_call_item"


@dataclass
class HandoffOutputItem(RunItemBase[TResponseInputItem]):
    """Represents the output of a handoff."""

    raw_item: TResponseInputItem
    """The raw input item that represents the handoff taking place."""

    source_agent: Agent[Any]
    """The agent that made the handoff."""

    target_agent: Agent[Any]
    """The agent that is being handed off to."""

    type: Literal["handoff_output_item"] = "handoff_output_item"

    _source_agent_ref: weakref.ReferenceType[Agent[Any]] | None = field(
        init=False,
        repr=False,
        default=None,
    )
    _target_agent_ref: weakref.ReferenceType[Agent[Any]] | None = field(
        init=False,
        repr=False,
        default=None,
    )

    def __post_init__(self) -> None:
        super().__post_init__()
        # Maintain weak references so downstream code can release the strong references when safe.
        self._source_agent_ref = weakref.ref(self.source_agent)
        self._target_agent_ref = weakref.ref(self.target_agent)

    def __getattribute__(self, name: str) -> Any:
        if name == "source_agent":
            # Provide lazy weakref access like the base `agent` field so HandoffOutputItem
            # callers keep seeing the original agent until GC occurs.
            return self._get_agent_via_weakref("source_agent", "_source_agent_ref")
        if name == "target_agent":
            # Same as above but for the target of the handoff.
            return self._get_agent_via_weakref("target_agent", "_target_agent_ref")
        return super().__getattribute__(name)

    def release_agent(self) -> None:
        super().release_agent()
        if "source_agent" in self.__dict__:
            source_agent = self.__dict__["source_agent"]
            if source_agent is not None:
                self._source_agent_ref = weakref.ref(source_agent)
            # Preserve dataclass fields for repr/asdict while dropping strong refs.
            self.__dict__["source_agent"] = None
        if "target_agent" in self.__dict__:
            target_agent = self.__dict__["target_agent"]
            if target_agent is not None:
                self._target_agent_ref = weakref.ref(target_agent)
            # Preserve dataclass fields for repr/asdict while dropping strong refs.
            self.__dict__["target_agent"] = None


ToolCallItemTypes: TypeAlias = (
    ResponseFunctionToolCall
    | ResponseComputerToolCall
    | ResponseFileSearchToolCall
    | ResponseFunctionWebSearch
    | McpCall
    | ResponseCodeInterpreterToolCall
    | ImageGenerationCall
    | LocalShellCall
    | Program
    | dict[str, Any]
)
"""A type that represents a tool call item."""


@dataclass
class ToolCallItem(RunItemBase[Any]):
    """Represents a tool call e.g. a function call or computer action call."""

    raw_item: ToolCallItemTypes
    """The raw tool call item."""

    type: Literal["tool_call_item"] = "tool_call_item"

    description: str | None = None
    """Optional tool description if known at item creation time."""

    title: str | None = None
    """Optional short display label if known at item creation time."""

    tool_origin: ToolOrigin | None = None
    """Optional metadata describing the source of a function-tool-backed item."""

    _resolved_tool_name: str | None = field(default=None, kw_only=True, repr=False)
    """SDK-resolved tool name when the provider payload does not carry one."""

    @property
    def tool_name(self) -> str | None:
        """Return the tool name from the raw item, if available."""
        if self._resolved_tool_name is not None:
            return self._resolved_tool_name
        if isinstance(self.raw_item, dict):
            return self.raw_item.get("name")
        return getattr(self.raw_item, "name", None)

    @property
    def call_id(self) -> str | None:
        """Return the call identifier from the raw item, if available."""
        if isinstance(self.raw_item, dict):
            return self.raw_item.get("call_id") or self.raw_item.get("id")
        return getattr(self.raw_item, "call_id", None) or getattr(self.raw_item, "id", None)


ToolCallOutputTypes: TypeAlias = (
    FunctionCallOutput
    | ComputerCallOutput
    | LocalShellCallOutput
    | ResponseFunctionShellToolCallOutput
    | ProgramOutput
    | dict[str, Any]
)


@dataclass
class ToolCallOutputItem(RunItemBase[Any]):
    """Represents the output of a tool call."""

    raw_item: ToolCallOutputTypes
    """The raw item from the model."""

    output: Any
    """The output of the tool call. This is whatever the tool call returned; the `raw_item`
    contains a string representation of the output.
    """

    type: Literal["tool_call_output_item"] = "tool_call_output_item"

    tool_origin: ToolOrigin | None = None
    """Optional metadata describing the source of a function-tool-backed item."""

    custom_data: dict[str, Any] | None = None
    """SDK-only custom data attached to this tool output.

    This data is not part of ``raw_item`` and is not sent back to the model when the output item is
    replayed as input. On a failed run, unfinished custom-data extraction may leave this unset.
    """

    @property
    def call_id(self) -> str | None:
        """Return the call identifier from the raw item, if available."""
        if isinstance(self.raw_item, dict):
            cid = self.raw_item.get("call_id") or self.raw_item.get("id")
            return str(cid) if cid is not None else None
        return getattr(self.raw_item, "call_id", None) or getattr(self.raw_item, "id", None)

    def to_input_item(self) -> TResponseInputItem:
        """Converts the tool output into an input item for the next model turn.

        Hosted tool outputs (e.g. shell/apply_patch) carry a `status` field for the SDK's
        book-keeping, but the Responses API does not yet accept that parameter. Strip it from the
        payload we send back to the model while keeping the original raw item intact.
        """

        if isinstance(self.raw_item, dict):
            payload = dict(self.raw_item)
            payload_type = payload.get("type")
            if payload_type == "shell_call_output":
                payload = dict(payload)
                payload.pop("status", None)
                payload.pop("shell_output", None)
                payload.pop("provider_data", None)
                outputs = payload.get("output")
                if isinstance(outputs, list):
                    for entry in outputs:
                        if not isinstance(entry, dict):
                            continue
                        outcome = entry.get("outcome")
                        if isinstance(outcome, dict):
                            if outcome.get("type") == "exit":
                                entry["outcome"] = outcome
            return _output_item_to_input_item(payload)

        return super().to_input_item()


@dataclass
class ReasoningItem(RunItemBase[ResponseReasoningItem]):
    """Represents a reasoning item."""

    raw_item: ResponseReasoningItem
    """The raw reasoning item."""

    type: Literal["reasoning_item"] = "reasoning_item"


@dataclass
class MCPListToolsItem(RunItemBase[McpListTools]):
    """Represents a call to an MCP server to list tools."""

    raw_item: McpListTools
    """The raw MCP list tools call."""

    type: Literal["mcp_list_tools_item"] = "mcp_list_tools_item"


@dataclass
class MCPApprovalRequestItem(RunItemBase[McpApprovalRequest]):
    """Represents a request for MCP approval."""

    raw_item: McpApprovalRequest
    """The raw MCP approval request."""

    type: Literal["mcp_approval_request_item"] = "mcp_approval_request_item"


@dataclass
class MCPApprovalResponseItem(RunItemBase[McpApprovalResponse]):
    """Represents a response to an MCP approval request."""

    raw_item: McpApprovalResponse
    """The raw MCP approval response."""

    type: Literal["mcp_approval_response_item"] = "mcp_approval_response_item"


@dataclass
class CompactionItem(RunItemBase[TResponseInputItem]):
    """Represents a compaction item from responses.compact."""

    type: Literal["compaction_item"] = "compaction_item"

    def to_input_item(self) -> TResponseInputItem:
        """Converts this item into an input item suitable for passing to the model."""
        return self.raw_item


# Union type for tool approval raw items - supports function tools, hosted tools, shell tools, etc.
ToolApprovalRawItem: TypeAlias = (
    ResponseFunctionToolCall
    | ResponseCustomToolCall
    | ResponseFunctionShellToolCall
    | McpCall
    | McpApprovalRequest
    | LocalShellCall
    | dict[str, Any]
)


@dataclass
class ToolApprovalItem(RunItemBase[Any]):
    """Tool call that requires approval before execution."""

    raw_item: ToolApprovalRawItem
    """Raw tool call awaiting approval (function, hosted, shell, etc.)."""

    tool_name: str | None = None
    """Tool name for approval tracking; falls back to raw_item.name when absent."""

    _allow_bare_name_alias: bool = field(default=False, kw_only=True, repr=False)
    """Whether permanent approval decisions should also be recorded under the bare tool name."""

    # Keep `type` ahead of `tool_namespace` to preserve the historical 4-argument positional
    # constructor shape: `(agent, raw_item, tool_name, type)`.
    type: Literal["tool_approval_item"] = "tool_approval_item"

    tool_namespace: str | None = None
    """Optional Responses API namespace for function-tool approvals."""

    tool_origin: ToolOrigin | None = None
    """Optional metadata describing where the approved tool call came from."""

    tool_lookup_key: FunctionToolLookupKey | None = field(
        default=None,
        kw_only=True,
        repr=False,
    )
    """Canonical function-tool lookup metadata when the approval targets a function tool."""

    _mcp_request_id: str | None = field(default=None, kw_only=True, repr=False)
    """Live request identity for per-call local MCP decisions, renewed on restore."""

    def __post_init__(self) -> None:
        """Populate tool_name from the raw item if not provided."""
        if self.tool_name is None:
            # Extract name from raw_item - handle different types
            if isinstance(self.raw_item, dict):
                self.tool_name = self.raw_item.get("name")
            elif hasattr(self.raw_item, "name"):
                self.tool_name = self.raw_item.name
            else:
                self.tool_name = None
        if self.tool_namespace is None:
            if isinstance(self.raw_item, dict):
                namespace = self.raw_item.get("namespace")
            else:
                namespace = getattr(self.raw_item, "namespace", None)
            self.tool_namespace = namespace if isinstance(namespace, str) else None
        if self.tool_lookup_key is None:
            if isinstance(self.raw_item, dict):
                raw_type = self.raw_item.get("type")
            else:
                raw_type = getattr(self.raw_item, "type", None)
            if (
                raw_type == "function_call"
                and self.tool_name is not None
                and (self.tool_namespace is None or self.tool_namespace != self.tool_name)
            ):
                self.tool_lookup_key = get_function_tool_lookup_key(
                    self.tool_name,
                    self.tool_namespace,
                )

    def __hash__(self) -> int:
        """Hash by object identity to keep distinct approvals separate."""
        return object.__hash__(self)

    def __eq__(self, other: object) -> bool:
        """Equality is based on object identity."""
        return self is other

    @property
    def name(self) -> str | None:
        """Return the tool name from tool_name or raw_item (backwards compatible)."""
        if self.tool_name:
            return self.tool_name
        if isinstance(self.raw_item, dict):
            candidate = self.raw_item.get("name") or self.raw_item.get("tool_name")
        else:
            candidate = getattr(self.raw_item, "name", None) or getattr(
                self.raw_item, "tool_name", None
            )
        return str(candidate) if candidate is not None else None

    @property
    def qualified_name(self) -> str | None:
        """Return a display-friendly tool name, collapsing synthetic deferred namespaces."""
        if self.tool_name is None:
            return None
        return tool_trace_name(self.tool_name, self.tool_namespace) or self.tool_name

    @property
    def arguments(self) -> str | None:
        """Return tool call arguments if present on the raw item."""
        candidate: Any | None = None
        if isinstance(self.raw_item, dict):
            candidate = self.raw_item.get("arguments")
            if candidate is None:
                candidate = self.raw_item.get("params") or self.raw_item.get("input")
        elif hasattr(self.raw_item, "arguments"):
            candidate = self.raw_item.arguments
        elif hasattr(self.raw_item, "params") or hasattr(self.raw_item, "input"):
            candidate = getattr(self.raw_item, "params", None) or getattr(
                self.raw_item, "input", None
            )
        if candidate is None:
            return None
        if isinstance(candidate, str):
            return candidate
        try:
            return json.dumps(candidate)
        except (TypeError, ValueError):
            return str(candidate)

    def _extract_call_id(self) -> str | None:
        """Return call identifier from the raw item."""
        if isinstance(self.raw_item, dict):
            return self.raw_item.get("call_id") or self.raw_item.get("id")
        return getattr(self.raw_item, "call_id", None) or getattr(self.raw_item, "id", None)

    @property
    def call_id(self) -> str | None:
        """Return call identifier from the raw item."""
        return self._extract_call_id()

    def to_input_item(self) -> TResponseInputItem:
        """ToolApprovalItem should never be sent as input; raise to surface misuse."""
        raise AgentsException(
            "ToolApprovalItem cannot be converted to an input item. "
            "These items should be filtered out before preparing input for the API."
        )


RunItem: TypeAlias = (
    InputItem
    | MessageOutputItem
    | ToolSearchCallItem
    | ToolSearchOutputItem
    | HandoffCallItem
    | HandoffOutputItem
    | ToolCallItem
    | ToolCallOutputItem
    | ReasoningItem
    | MCPListToolsItem
    | MCPApprovalRequestItem
    | MCPApprovalResponseItem
    | CompactionItem
    | ToolApprovalItem
)
"""An item generated by an agent."""


def _output_item_is_incomplete(item: ResponseOutputItem) -> bool:
    status = getattr(item, "status", None)
    if status in (None, "completed") or (
        isinstance(item, ProgramOutput) and status == "incomplete"
    ):
        return False
    # Direct WebSocket events can come from an unchecked client constructor.
    # Only some hosted tools and tool outputs allow a terminal failure.
    if status != "failed":
        return True
    field = type(item).model_fields.get("status")
    if field is None or field.annotation is None:
        return True
    try:
        pydantic.TypeAdapter(field.annotation).validate_python(status, strict=True)
    except pydantic.ValidationError:
        return True
    return False


# Most event families use the output item's type as their middle component.
_STREAM_ITEM_TYPES = {
    "code_interpreter_call_code": "code_interpreter_call",
    "custom_tool_call_input": "custom_tool_call",
    "function_call_arguments": "function_call",
    "mcp_call_arguments": "mcp_call",
    "output_text": "message",
    "reasoning_summary_part": "reasoning",
    "reasoning_summary_text": "reasoning",
    "reasoning_text": "reasoning",
    "refusal": "message",
    "shell_call_command": "shell_call",
    "shell_call_output_content": "shell_call_output",
}


def _stream_item_type(event: ResponseStreamEvent) -> str:
    family = event.type.split(".", 2)[1]
    if family == "content_part":
        family = getattr(getattr(event, "part", None), "type", "")
        if family not in ("output_text", "refusal", "reasoning_text"):
            return ""
    return _STREAM_ITEM_TYPES.get(family, family)


_TOOL_INPUT_FIELDS = {
    "action",
    "actions",
    "arguments",
    "custom",
    "input",
    "operation",
    "operations",
    "params",
}


def _tool_inputs(data: Mapping[str, Any]) -> set[str]:
    return {name for name in _TOOL_INPUT_FIELDS if data.get(name) is not None}


def _has_valid_tool_input(
    item: BaseModel, data: Mapping[str, Any], *, partial: bool = False
) -> bool:
    fields = _tool_inputs(data)
    return (
        (len(fields) == 1 or (partial and not fields))
        and fields.issubset(type(item).model_fields)
        and "arguments" not in (item.model_extra or {})
    )


def _stream_target(item: BaseModel, kind: str) -> dict[str, str]:
    """Keep supplied routing fields separate from partial arguments and item IDs."""
    if not (
        is_tool_invocation_type(kind)
        or kind.endswith(("_call", "_output"))
        or kind in ("program", "mcp_list_tools", "mcp_approval_response")
    ):
        # Bind concrete output items and their progress events, not response-level events.
        if getattr(item, "type", None) == kind or kind in ("message", "reasoning", "compaction"):
            return {"type": kind}
        return {}
    # The client stores fields outside its schema separately from declared fields.
    fields = (item.model_extra or {}) | vars(item)
    if is_tool_invocation_type(kind) and not _has_valid_tool_input(item, fields, partial=True):
        raise ValueError("Invalid streamed tool input.")
    target = {"type": kind, **_routing_fields(fields, kind)}
    if isinstance(item, (McpApprovalRequest, ResponseLocalShellCallOutput)):
        target["id"] = item.id
    if kind in ("apply_patch_call", "computer_call", "shell_call", "local_shell_call"):
        # A provisional operation can name a destination before its payload is complete.
        for field in ("operation", "action", "actions"):
            value = fields.get(field)
            if value is None:
                continue
            for index, action in enumerate(value if isinstance(value, list) else [value]):
                if isinstance(action, BaseModel):
                    action = (action.model_extra or {}) | vars(action)
                if isinstance(action, dict):
                    for key, data in _routing_fields(action, kind).items():
                        target[f"{field}.{index}.{key}"] = data
    return target


def _routing_fields(fields: Mapping[str, Any], kind: str) -> dict[str, str]:
    target: dict[str, str] = {}
    executable = is_tool_invocation_type(kind) and kind != "mcp_approval_request"
    environment = fields.get("environment") if executable else None
    environment_type = get_mapping_or_attr(environment, "type")
    if environment is not None and environment_type not in ("local", "container_reference"):
        raise ValueError("Invalid shell environment.")
    caller = fields.get("caller")
    caller_type = get_mapping_or_attr(caller, "type")
    if caller is not None and caller_type not in ("direct", "program"):
        raise ValueError("Invalid tool caller.")
    video = kind in ("video_metadata_call", "video_read_call")
    for key, value in (
        ("call_id", fields.get("call_id")),
        ("name", fields.get("name")),
        ("namespace", fields.get("namespace")),
        ("server_label", fields.get("server_label")),
        ("execution", fields.get("execution")),
        ("approval_request_id", fields.get("approval_request_id")),
        ("caller_id", fields.get("caller_id")),
        ("caller.type", caller_type),
        ("caller.caller_id", get_mapping_or_attr(caller, "caller_id")),
        ("environment.type", environment_type),
        ("environment.container_id", get_mapping_or_attr(environment, "container_id")),
        (
            "container_id",
            fields.get("container_id") if executable or kind == "code_interpreter_call" else None,
        ),
        ("file_id", fields.get("file_id") if video else None),
        ("video_id", fields.get("video_id") if video else None),
    ):
        if value is not None:
            if not isinstance(value, str):
                raise ValueError("Invalid tool target.")
            target[key] = value
    return target


def _stream_status(item: ResponseOutputItem, *, default: str | None = "completed") -> str | None:
    status = getattr(item, "status", None)
    if status is None and isinstance(item, (McpCall, McpListTools)) and item.error is not None:
        return "failed"
    return status or default


def _stream_call_identity(item: ResponseOutputItem) -> tuple[str, str, str] | str | None:
    if not is_tool_invocation_type(item.type):
        if item.type in ("message", "reasoning"):
            return None
        # Freeze replayable fields of hosted actions, results and compaction
        # items, ignoring transport metadata and optional IDs.
        fields = type(item).model_fields.keys() - {"id", "status"}
        if isinstance(item, McpCall):
            # Compare JSON arguments separately so formatting cannot invalidate fallback output.
            fields.discard("arguments")
        action = item.model_dump(include=fields, exclude_none=True, warnings=False)
        action["status"] = _stream_status(item)
        return _fingerprint(_output_item_to_input_item(action))
    # The invocation helper expects the singular action field for computer
    # calls. Retain its null default so the digest covers batched actions too.
    if isinstance(item, ResponseComputerToolCall):
        return tool_invocation_identity(item.model_dump(warnings=False))
    return tool_invocation_identity(item)


def _partial_arguments(arguments: str) -> bool:
    prefix = arguments.lstrip()
    if prefix and not prefix.startswith("{"):
        return False
    # Pydantic reports EOF before validating a short Unicode escape. Locate
    # the actual escape (ignoring literal backslashes) and test whether the
    # missing digits can finish a code unit or the low half of a surrogate pair.
    suffixes: tuple[str, ...] = ("",)
    if r"\u" in arguments[-5:]:
        try:
            json.loads(arguments)
        except json.JSONDecodeError as error:
            if error.msg == r"Invalid \uXXXX escape":
                digits = len(arguments) - error.pos - 1
                suffixes = ("0000"[digits:], "dc00"[digits:])
    for suffix in suffixes:
        try:
            from_json(arguments + suffix, allow_inf_nan=False)
        except ValueError as error:
            if str(error).startswith("EOF while parsing "):
                return True
    return False


def _stream_json(arguments: str) -> object:
    # Keep member order, duplicates and exact number tokens. JSON strings never decode as bytes.
    return json.loads(
        arguments,
        object_pairs_hook=tuple,
        parse_int=str.encode,
        parse_float=str.encode,
        parse_constant=_reject_nonstandard_json_constant,
    )


def _same_stream_arguments(announced: str, final: str, *, allow_repair: bool) -> bool:
    if announced == final:
        return True
    try:
        original = _stream_json(announced)
    except ValueError:
        return allow_repair and _partial_arguments(announced)
    try:
        return original == _stream_json(final)
    except (ValueError, RecursionError):
        return False


def _message_part(part: object) -> tuple[str, str] | None:
    # Annotations and log probabilities can arrive separately from the text.
    # The client can construct the first union member for an unknown type.
    if isinstance(part, ResponseTextDoneEvent) or (
        isinstance(part, ResponseOutputText) and part.type == "output_text"
    ):
        return "output_text", part.text
    if isinstance(part, ResponseRefusalDoneEvent) or (
        isinstance(part, ResponseOutputRefusal) and part.type == "refusal"
    ):
        return "refusal", part.refusal
    return None


def _text_layout(item: ResponseOutputMessage | ResponseReasoningItem) -> tuple[bool, int]:
    if isinstance(item, ResponseReasoningItem):
        return False, len(item.summary)
    return item.phase == "commentary", len(item.content)


def _public_part(item: ResponseOutputItem, position: int) -> tuple[str, str] | None:
    if isinstance(item, ResponseOutputMessage):
        return _message_part(item.content[position])
    if isinstance(item, ResponseReasoningItem):
        return "summary_text", item.summary[position].text
    return None


class _CheckedStreamOutput:
    """Keep completion evidence and fallback output local to one provider attempt."""

    def __init__(self) -> None:
        self.incomplete = False
        self._items: dict[int, ResponseOutputItem] = {}
        self._done: dict[int, ResponseOutputItem] = {}
        self._calls: dict[int, tuple[str, str, str] | str] = {}
        self._targets: dict[int, dict[str, str]] = {}
        self._text_layouts: dict[int, tuple[bool, int]] = {}
        self._parts: dict[tuple[int, int], tuple[str, str]] = {}
        self._completions: list[tuple[int, ResponseStreamEvent]] = []
        self._final_ids: dict[int, str] = {}
        self._fields: dict[tuple[int, str], str] = {}
        self._commands: dict[tuple[int, int], bool] = {}
        self._expected = 0
        self._invalid_fallback = False

    def _bind_id(self, index: int, item_id: object, *, terminal: bool = False) -> None:
        # Chat reuses a placeholder for multiple items. Bind real IDs by position.
        if item_id is None or item_id == FAKE_RESPONSES_ID:
            if terminal and index in self._final_ids:
                self.incomplete = True
            return
        if not isinstance(item_id, str) or self._final_ids.setdefault(index, item_id) != item_id:
            self.incomplete = True

    def _record(self, index: int, field: str, value: object) -> None:
        key = (index, field)
        if value is not None and (
            not isinstance(value, str) or self._fields.setdefault(key, value) != value
        ):
            self._invalid_fallback = True

    def _record_part(self, index: int, position: object, part: tuple[str, str] | None) -> None:
        if (
            type(position) is not int
            or position < 0
            or part is None
            or self._parts.setdefault((index, position), part) != part
        ):
            self.incomplete = True

    def _observe_command(self, index: int, event: ResponseStreamEvent) -> None:
        position = getattr(event, "command_index", None)
        if type(position) is not int or position < 0:
            self.incomplete = True
            return
        if self._commands.get((index, position)):
            self._invalid_fallback = True
            return
        self._commands[index, position] = event.type == "response.shell_call_command.done"

    def _record_target(
        self, index: int, target: dict[str, str], *, provisional: bool = False, final: bool = False
    ) -> None:
        if not target and index not in self._targets:
            return
        announced = self._targets.setdefault(index, {})
        for key, value in target.items():
            if provisional and key in ("name", "call_id") and not value:
                self._invalid_fallback = True
                continue
            if index in self._items and key not in announced:
                self.incomplete = True
            if announced.setdefault(key, value) != value:
                self.incomplete = True
        if final and target != announced:
            self.incomplete = True

    def _observe_item(self, index: int, item: ResponseOutputItem, *, done: bool = False) -> None:
        # A snapshot or an added item can already carry the final result.
        finished = done or _stream_status(item, default=None) in (
            "completed",
            "failed",
            "incomplete",
        )
        self._record_target(
            index, _stream_target(item, item.type), provisional=not finished, final=finished
        )
        if not finished:
            return
        self._bind_id(index, getattr(item, "id", None))
        if _output_item_is_incomplete(item) or (
            index in self._items and not self._same_item(index, item)
        ):
            self.incomplete = True
        call = _stream_call_identity(item)
        if call is None and is_tool_invocation_type(item.type):
            self.incomplete = True
            return
        if isinstance(item, (ResponseOutputMessage, ResponseReasoningItem)):
            layout = _text_layout(item)
            self._text_layouts[index] = layout
            for position in range(layout[1]):
                self._record_part(index, position, _public_part(item, position))
        self._items[index] = item
        if call is not None:
            # Only a populated terminal response can confirm repaired arguments.
            if index in self._calls and self._calls[index] != call:
                self._invalid_fallback = True
            self._calls[index] = call

    def observe(self, event: ResponseStreamEvent) -> ResponseStreamEvent:
        try:
            # A model can reuse a delta on its next pull or clear an item on close.
            # Keep what it yielded for validation, queued callbacks and dispatch.
            event = event.model_copy(deep=True)
            self._observe(event)
        except (AttributeError, IndexError, KeyError, TypeError, ValueError, RecursionError):
            # An unchecked socket frame or an unencodable nested argument
            # can fail here. Keep the terminal usage, never the exception.
            self.incomplete = True
        return event

    def _observe(self, event: ResponseStreamEvent) -> None:
        response = getattr(event, "response", None)
        if event.type in ("response.created", "response.queued", "response.in_progress"):
            # A provider can announce a call in a snapshot before individual items arrive.
            if not isinstance(response, Response):
                self.incomplete = True
                return
            # Even a provisional item occupies a slot when restoring an empty terminal.
            output = response.output or ()
            self._expected = max(self._expected, len(output))
            for position, snapshot_item in enumerate(output):
                self._observe_item(position, snapshot_item)
            return

        family, _, stage = event.type.rpartition(".")
        # A response-level completion has no individual output position.
        if not family.startswith("response."):
            return
        done = isinstance(event, ResponseOutputItemDoneEvent)
        item: ResponseOutputItem | None
        if isinstance(event, (ResponseOutputItemAddedEvent, ResponseOutputItemDoneEvent)):
            item = event.item
            kind: str = item.type
            target: dict[str, str] = {}
        else:
            item = None
            kind = _stream_item_type(event)
            target = _stream_target(event, kind)
        # A progress event fixes the item type, not its provisional ID or input.
        command = family == "response.shell_call_command" or (
            event.type == "response.shell_call_output_content.delta"
        )
        binds_target = item is not None or bool(target)
        # Item completions also arrive independently of output_item.done.
        # Audio and steering events have no output position.
        completion = (
            item is None
            and family not in ("response.audio", "response.audio.transcript", "response.steer")
            and stage in ("done", "completed", "failed")
        )
        if not (binds_target or completion or hasattr(event, "output_index")):
            return
        index = getattr(event, "output_index", None)
        if type(index) is not int or index < 0:
            if binds_target or completion:
                self.incomplete = True
            self._invalid_fallback = True
            return
        if command:
            # Retain one position per command, not the provisional text of every delta.
            self._observe_command(index, event)
        if completion:
            self._bind_id(index, getattr(event, "item_id", None))
            if event.type == "response.reasoning_summary_text.done":
                self._record_part(index, event.summary_index, ("summary_text", event.text))
            elif event.type == "response.reasoning_summary_part.done":
                if getattr(event, "status", None) == "incomplete":
                    self.incomplete = True
                self._record_part(index, event.summary_index, ("summary_text", event.part.text))
            else:
                part = _message_part(
                    event.part if isinstance(event, ResponseContentPartDoneEvent) else event
                )
                if part is not None:
                    self._record_part(index, getattr(event, "content_index", None), part)
                else:
                    self._completions.append((index, event))
        if item is not None:
            self._observe_item(index, item, done=done)
        elif binds_target:
            self._record_target(index, target)
        if index in self._done:
            self._invalid_fallback = True
            if done:
                self.incomplete = True
            return
        self._expected = max(self._expected, index + 1)
        self._record(index, "id", getattr(event, "item_id", None))
        self._record(index, "type", kind)
        if item is not None:
            self._record(index, "id", getattr(item, "id", None))
            if done:
                self._done[index] = item

    @staticmethod
    def _same_completion(
        event: ResponseStreamEvent, item: ResponseOutputItem, *, populated: bool
    ) -> bool:
        if item.type != _stream_item_type(event):
            return False
        if event.type.endswith((".completed", ".failed")):
            return _stream_status(item) == event.type.rsplit(".", 1)[1]
        if isinstance(item, ResponseReasoningItem):
            # Public summaries are checked by position. Private content can be omitted.
            return event.type in ("response.reasoning_text.done", "response.content_part.done")
        if event.type == "response.code_interpreter_call_code.done":
            return isinstance(item, ResponseCodeInterpreterToolCall) and item.code == event.code
        if event.type == "response.shell_call_output_content.done":
            start = event.command_index
            chunks = event.output
            return (
                isinstance(item, ResponseFunctionShellToolCallOutput)
                and type(start) is int
                and start >= 0
                and bool(chunks)
                and start + len(chunks) <= len(item.output)
                and all(
                    chunk.model_dump(exclude={"created_by"})
                    == item.output[start + offset].model_dump(exclude={"created_by"})
                    for offset, chunk in enumerate(chunks)
                )
            )
        if event.type == "response.shell_call_command.done":
            return (
                isinstance(item, ResponseFunctionShellToolCall)
                and item.action.commands[event.command_index] == event.command
            )
        if event.type == "response.custom_tool_call_input.done":
            return isinstance(item, ResponseCustomToolCall) and item.input == event.input
        if event.type == "response.mcp_call_arguments.done":
            return isinstance(item, McpCall) and _same_stream_arguments(
                event.arguments, item.arguments, allow_repair=False
            )
        if event.type != "response.function_call_arguments.done" or not isinstance(
            item, ResponseFunctionToolCall
        ):
            return False
        return _same_stream_arguments(event.arguments, item.arguments, allow_repair=populated)

    def _same_item(self, index: int, item: ResponseOutputItem) -> bool:
        previous = self._items[index]
        if previous.type != item.type:
            return False
        if isinstance(item, (ResponseOutputMessage, ResponseReasoningItem)):
            return self._text_layouts.get(index) == _text_layout(item)
        call = self._calls.get(index)
        if call is None:
            return True
        if isinstance(previous, McpCall) and isinstance(item, McpCall):
            if not _same_stream_arguments(previous.arguments, item.arguments, allow_repair=False):
                return False
        if isinstance(previous, (ResponseFunctionToolCall, McpApprovalRequest)) and isinstance(
            item, (ResponseFunctionToolCall, McpApprovalRequest)
        ):
            if not _same_stream_arguments(previous.arguments, item.arguments, allow_repair=True):
                return False
            if previous.arguments != item.arguments:
                item = item.model_copy(update={"arguments": previous.arguments})
        return _stream_call_identity(item) == call

    def finish(self, response: Response) -> None:
        if self.incomplete:
            return
        populated = bool(response.output)
        if not populated:
            self._restore_output(response)
            if self.incomplete:
                return
        try:
            # Extra terminal items are allowed. Check every completed position
            # so a shorter terminal cannot drop a refusal or action.
            for index, item in enumerate(response.output):
                self._bind_id(index, getattr(item, "id", None), terminal=True)
            if not populated:
                # A provisional ID can disambiguate fallback slots, but only
                # a completed input or item requires the final ID to be present.
                for (index, attribute), value in self._fields.items():
                    if attribute == "id":
                        self._bind_id(index, value)
            positions: dict[str, int] = {}
            for index, item_id in self._final_ids.items():
                first = positions.setdefault(item_id, index)
                # Only a populated response can repeat an approval. Preflight checks
                # the full invocation before sharing the decision across positions.
                if first != index and not (
                    populated
                    and isinstance(response.output[first], McpApprovalRequest)
                    and isinstance(response.output[index], McpApprovalRequest)
                ):
                    self.incomplete = True
                    return
            for index, announced in self._targets.items():
                # A trailing draft can disappear. Completed items and parts are checked below.
                if index >= len(response.output) and announced["type"] in ("message", "reasoning"):
                    continue
                item = response.output[index]
                target = _stream_target(item, item.type)
                if index in self._items and target != announced:
                    self.incomplete = True
                elif not announced.items() <= target.items():
                    self.incomplete = True
            for index, position in self._commands:
                item = response.output[index]
                if isinstance(item, ResponseFunctionShellToolCall):
                    count = len(item.action.commands)
                elif isinstance(item, ResponseFunctionShellToolCallOutput):
                    count = len(item.output)
                else:
                    self.incomplete = True
                    return
                if position >= count:
                    self.incomplete = True
            for (index, position), part in self._parts.items():
                if _public_part(response.output[index], position) != part:
                    self.incomplete = True
            if any(not self._same_item(i, response.output[i]) for i in self._items) or any(
                not self._same_completion(event, response.output[i], populated=populated)
                for i, event in self._completions
            ):
                self.incomplete = True
        except (AttributeError, IndexError, TypeError, ValueError, RecursionError):
            self.incomplete = True

    def _restore_output(self, response: Response) -> None:
        # Require one unambiguous completion per position before allocating by index.
        # Snapshots provide evidence, but only output_item.done can restore output.
        if (
            self._invalid_fallback
            or len(self._done) != self._expected
            or self._done.keys() != self._items.keys()
        ):
            self.incomplete = True
            return
        response.output = [self._done[i] for i in range(len(self._done))]


def _chat_output_for_replay(
    output: list[ResponseOutputItem], *, response_id: str | None, model: str | None = None
) -> list[ResponseOutputItem]:
    # Chat streams announce items in arrival order, but reasoning must precede
    # its assistant turn on replay. Match one synthetic response, not a flat
    # history. ModelResponse can have a normalized ID and no top-level model.
    if len(output) < 2 or response_id not in (None, FAKE_RESPONSES_ID):
        return output
    index = None
    origin = None
    seen_message = False
    for pos, item in enumerate(output):
        data = getattr(item, "provider_data", None)
        if (
            not isinstance(
                item, (ResponseReasoningItem, ResponseOutputMessage, ResponseFunctionToolCall)
            )
            or item.id != FAKE_RESPONSES_ID
            or not isinstance(data, dict)
        ):
            return output
        if model is None:
            model = data.get("model")
        if not model or data.get("model") != model:
            return output
        if (source := data.get("response_id")) is not None:
            if origin is not None and origin != source:
                return output
            origin = source
        if isinstance(item, ResponseOutputMessage):
            if seen_message:
                return output
            seen_message = True
        elif isinstance(item, ResponseReasoningItem):
            if pos == 0 or index is not None:
                return output
            index = pos
    if index is None:
        return output
    return [output[index], *output[:index], *output[index + 1 :]]


def _response_is_incomplete(response: Response) -> bool:
    # Responses can report a failure even when the optional status is absent.
    return (
        getattr(response, "status", None) not in (None, "completed")
        or getattr(response, "incomplete_details", None) is not None
        or getattr(response, "error", None) is not None
        or bool(getattr(response, "_provider_incomplete", False))
    )


@pydantic.dataclasses.dataclass
class ModelResponse:
    # Provider metadata for in-process consumers. Keep the serialized response schema unchanged.
    _provider_incomplete = False

    output: list[TResponseOutputItem]
    """A list of outputs (messages, tool calls, etc) generated by the model"""

    usage: Usage
    """The usage information for the response."""

    response_id: str | None
    """An ID for the response which can be used to refer to the response in subsequent calls to the
    model. Not supported by all model providers.
    If using OpenAI models via the Responses API, this is the `response_id` parameter, and it can
    be passed to `Runner.run`.
    """

    request_id: str | None = None
    """The transport request ID for this model call, if provided by the model SDK."""

    raw_usage: dict[str, Any] | None = None
    """A JSON-compatible snapshot of the provider usage payload, when preservation is enabled.

    The snapshot is captured only while the unnormalized provider payload is available, before the
    Agents SDK normalizes missing usage fields. It is ``None`` when preservation is disabled, no
    usage payload reaches the model adapter, or upstream normalization has already discarded
    field-presence information.
    """

    def _with_provider_status(
        self, response: Response | None = None, *, incomplete: bool = False
    ) -> ModelResponse:
        if incomplete or (response is not None and _response_is_incomplete(response)):
            self._provider_incomplete = True
        return self

    def to_input_items(self) -> list[TResponseInputItem]:
        """Convert the output into a list of input items suitable for passing to the model."""
        # Most output items can be replayed via a direct model_dump, but several types (tool
        # search, apply_patch/shell calls, and tool-call outputs) carry output-only metadata
        # such as `created_by` that is not part of the input schema, so they go through the
        # replay sanitizer that strips it before the items are sent back to the model.
        output = _chat_output_for_replay(self.output, response_id=self.response_id)
        return [_output_item_to_input_item(it) for it in output]


class ItemHelpers:
    @classmethod
    def extract_last_content(cls, message: TResponseOutputItem) -> str:
        """Extracts the last text content or refusal from a message."""
        if not isinstance(message, ResponseOutputMessage):
            return ""

        if not message.content:
            return ""
        last_content = message.content[-1]
        if isinstance(last_content, ResponseOutputText):
            # ``last_content.text`` is typed as ``str`` per the Responses API schema,
            # but provider gateways (e.g. LiteLLM) and ``model_construct`` paths during
            # streaming have been observed surfacing ``None``. Coerce so callers relying
            # on the ``-> str`` return type don't see a ``None``. Same rationale as
            # ``extract_text`` below.
            return last_content.text or ""
        elif isinstance(last_content, ResponseOutputRefusal):
            # Unlike output text, supported provider paths only create refusal parts after
            # receiving refusal text. A ``None`` value requires bypassing model validation
            # with ``model_construct``, so this intentionally does not mirror the fallback
            # above.
            return last_content.refusal
        else:
            raise ModelBehaviorError(f"Unexpected content type: {type(last_content)}")

    @classmethod
    def extract_last_text(cls, message: TResponseOutputItem) -> str | None:
        """Extracts the last text content from a message, if any. Ignores refusals."""
        if isinstance(message, ResponseOutputMessage):
            if not message.content:
                return None
            last_content = message.content[-1]
            if isinstance(last_content, ResponseOutputText):
                return last_content.text

        return None

    @classmethod
    def extract_text(cls, message: TResponseOutputItem) -> str | None:
        """Extracts all text content from a message, if any. Ignores refusals."""
        if not isinstance(message, ResponseOutputMessage):
            return None

        text = ""
        for content_item in message.content:
            if isinstance(content_item, ResponseOutputText):
                # ``content_item.text`` is typed as ``str`` per the Responses
                # API schema, but provider gateways (e.g. LiteLLM) and
                # ``model_construct`` paths during streaming have been
                # observed surfacing ``None``. Coerce so callers — including
                # the SDK's own ``execute_tools_and_side_effects`` — don't
                # crash with ``TypeError: can only concatenate str (not
                # "NoneType") to str``.
                text += content_item.text or ""

        return text or None

    @classmethod
    def extract_refusal(cls, message: TResponseOutputItem) -> str | None:
        """Extracts refusal content from a message, if any."""
        if not isinstance(message, ResponseOutputMessage):
            return None

        refusal = ""
        for content_item in message.content:
            if isinstance(content_item, ResponseOutputRefusal):
                refusal += content_item.refusal or ""

        return refusal or None

    @classmethod
    def input_to_new_input_list(
        cls, input: str | list[TResponseInputItem]
    ) -> list[TResponseInputItem]:
        """Converts a string or list of input items into a list of input items."""
        if isinstance(input, str):
            return [
                {
                    "content": input,
                    "role": "user",
                }
            ]
        return cast(list[TResponseInputItem], _to_dump_compatible(input))

    @classmethod
    def text_message_outputs(cls, items: list[RunItem]) -> str:
        """Concatenates all the text content from a list of message output items."""
        text = ""
        for item in items:
            if isinstance(item, MessageOutputItem):
                text += cls.text_message_output(item)
        return text

    @classmethod
    def text_message_output(cls, message: MessageOutputItem) -> str:
        """Extracts all the text content from a single message output item."""
        text = ""
        for item in message.raw_item.content:
            if isinstance(item, ResponseOutputText):
                text += item.text or ""
        return text

    @classmethod
    def tool_call_output_item(
        cls,
        tool_call: ResponseFunctionToolCall,
        output: Any,
        *,
        output_json_schema: dict[str, Any] | None = None,
        output_type_adapter: pydantic.TypeAdapter[Any] | None = None,
    ) -> FunctionCallOutput:
        """Creates a tool call output item from a tool call and its output.

        Accepts either plain values (stringified) or structured outputs using
        input_text/input_image/input_file shapes. Structured outputs may be
        provided as Pydantic models or dicts, or an iterable of such items.
        """

        if output_type_adapter is not None:
            output = cls._validate_tool_output(output, output_type_adapter)
        return cls._serialize_tool_output(
            tool_call,
            output,
            output_json_schema=output_json_schema,
            output_type_adapter=output_type_adapter,
        )

    @staticmethod
    def _validate_tool_output(output: Any, adapter: pydantic.TypeAdapter[Any]) -> Any:
        try:
            return (
                adapter.validate_json(output)
                if isinstance(output, str)
                else adapter.validate_python(output)
            )
        except pydantic.ValidationError as error:
            schema_error = UserError(
                "Function tool output does not match its declared output schema."
            )
            if _debug.DONT_LOG_TOOL_DATA:
                _mark_error_data_redacted(schema_error)
            raise schema_error from error

    @classmethod
    def _serialize_tool_output(
        cls,
        tool_call: ResponseFunctionToolCall,
        output: Any,
        *,
        output_json_schema: dict[str, Any] | None,
        output_type_adapter: pydantic.TypeAdapter[Any] | None,
    ) -> FunctionCallOutput:
        converted_output: str | ResponseFunctionCallOutputItemListParam
        if output_type_adapter is not None:
            dumped_output = output_type_adapter.dump_python(
                output,
                mode="json",
                by_alias=True,
            )
            if not isinstance(dumped_output, Mapping):
                schema_error = UserError("Function tool output schema requires a JSON object.")
                if _debug.DONT_LOG_TOOL_DATA:
                    _mark_error_data_redacted(schema_error)
                raise schema_error
            converted_output = json.dumps(
                dict(dumped_output),
                ensure_ascii=False,
                separators=(",", ":"),
            )
        elif output_json_schema is not None:
            if isinstance(output, str):
                try:
                    dumped_output = json.loads(output)
                except json.JSONDecodeError as error:
                    schema_error = UserError("Function tool output schema requires a JSON object.")
                    if _debug.DONT_LOG_TOOL_DATA:
                        _mark_error_data_redacted(schema_error)
                    raise schema_error from error
            else:
                dumped_output = _JSON_OUTPUT_ADAPTER.dump_python(output, mode="json")
            if not isinstance(dumped_output, Mapping):
                schema_error = UserError("Function tool output schema requires a JSON object.")
                if _debug.DONT_LOG_TOOL_DATA:
                    _mark_error_data_redacted(schema_error)
                raise schema_error
            converted_output = json.dumps(
                dict(dumped_output),
                ensure_ascii=False,
                separators=(",", ":"),
            )
        elif isinstance(output, str):
            converted_output = output
        elif _is_programmatic_tool_call(tool_call):
            structured_output = cls._convert_tool_output_as_structured(output)
            if structured_output is not None:
                converted_output = structured_output
            else:
                try:
                    converted_output = _JSON_OUTPUT_ADAPTER.dump_json(output).decode("utf-8")
                except Exception as error:
                    raise UserError(
                        "Programmatic function tool outputs must be strings, structured tool "
                        "outputs, or JSON-serializable values."
                    ) from error
        else:
            converted_output = cls._convert_tool_output(output)

        output_item: FunctionCallOutput = {
            "call_id": tool_call.call_id,
            "output": converted_output,
            "type": "function_call_output",
        }
        return cast(FunctionCallOutput, cls.copy_tool_call_caller(tool_call, output_item))

    @classmethod
    def copy_tool_call_caller(
        cls,
        tool_call: Any,
        output_item: Any,
    ) -> Any:
        """Copy a program caller relationship from a tool call to its output item."""
        caller = (
            tool_call.get("caller")
            if isinstance(tool_call, Mapping)
            else getattr(tool_call, "caller", None)
        )
        if caller is not None:
            model_dump = getattr(caller, "model_dump", None)
            output_item["caller"] = (
                model_dump(mode="json", exclude_none=True)
                if callable(model_dump)
                else _to_dump_compatible(caller)
            )
        return output_item

    @classmethod
    def _convert_tool_output(cls, output: Any) -> str | ResponseFunctionCallOutputItemListParam:
        """Converts a tool return value into an output acceptable by the Responses API."""

        structured_output = cls._convert_tool_output_as_structured(output)
        return structured_output if structured_output is not None else str(output)

    @classmethod
    def _convert_tool_output_as_structured(
        cls,
        output: Any,
    ) -> ResponseFunctionCallOutputItemListParam | None:
        """Convert known structured tool outputs without stringifying other values."""

        # If the output is either a single or list of the known structured output types, convert to
        # ResponseFunctionCallOutputItemListParam.
        if isinstance(output, list | tuple):
            parts: list[str | ValidToolOutputPydanticModels] = []
            for item in output:
                # Both ToolOutputText fields are already valid for these plain dictionaries.
                # Keep just the immutable text until the whole list qualifies.
                if type(item) is dict and len(item) == 2:
                    kind, text = item.get("type"), item.get("text")
                    if type(kind) is str and kind == "text" and type(text) is str:
                        parts.append(text)
                        continue
                structured = cls._maybe_get_output_as_structured_function_output(item)
                if structured is None:
                    return None
                parts.append(structured)

            if not parts:
                return None
            return [
                {"type": "input_text", "text": part}
                if isinstance(part, str)
                else cls._convert_single_tool_output_pydantic_model(part)
                for part in parts
            ]

        maybe_converted_output = cls._maybe_get_output_as_structured_function_output(output)
        if maybe_converted_output is not None:
            return [cls._convert_single_tool_output_pydantic_model(maybe_converted_output)]
        return None

    @classmethod
    def _maybe_get_output_as_structured_function_output(
        cls, output: Any
    ) -> ValidToolOutputPydanticModels | None:
        if isinstance(output, ValidToolOutputPydanticModels):
            return output
        elif isinstance(output, dict):
            # Require explicit 'type' field in dict to be considered a structured output
            if "type" not in output:
                return None
            try:
                return ValidToolOutputPydanticModelsTypeAdapter.validate_python(output)
            except pydantic.ValidationError:
                logger.debug("dict was not a valid tool output pydantic model")
                return None

        return None

    @classmethod
    def _convert_single_tool_output_pydantic_model(
        cls, output: ValidToolOutputPydanticModels
    ) -> ResponseFunctionCallOutputItemParam:
        if isinstance(output, ToolOutputText):
            return {"type": "input_text", "text": output.text}
        elif isinstance(output, ToolOutputImage):
            # Forward all provided optional fields so the Responses API receives
            # the correct identifiers and settings for the image resource.
            result: ResponseInputImageContentParam = {"type": "input_image"}
            if output.image_url is not None:
                result["image_url"] = output.image_url
            if output.file_id is not None:
                result["file_id"] = output.file_id
            if output.detail is not None:
                result["detail"] = output.detail
            return result
        elif isinstance(output, ToolOutputFileContent):
            # Forward all provided optional fields so the Responses API receives
            # the correct identifiers and metadata for the file resource.
            result_file: ResponseInputFileContentParam = {"type": "input_file"}
            if output.file_data is not None:
                result_file["file_data"] = output.file_data
            if output.file_url is not None:
                result_file["file_url"] = output.file_url
            if output.file_id is not None:
                result_file["file_id"] = output.file_id
            if output.filename is not None:
                result_file["filename"] = output.filename
            return result_file
        else:
            assert_never(output)
            raise ValueError(f"Unexpected tool output type: {output}")
