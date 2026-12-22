from __future__ import annotations

import ast
import asyncio
import contextlib
import copy
import functools
import inspect
import json
import math
import typing
import weakref
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AbstractContextManager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import Enum
from types import FunctionType, UnionType
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    Concatenate,
    Generic,
    Literal,
    ParamSpecArgs,
    ParamSpecKwargs,
    Protocol,
    TypeVar,
    Union,
    cast,
    get_args,
    get_origin,
    get_type_hints,
    overload,
)

from openai.types.responses import CustomToolParam
from openai.types.responses.file_search_tool_param import Filters, RankingOptions
from openai.types.responses.response_computer_tool_call import (
    PendingSafetyCheck,
    ResponseComputerToolCall,
)
from openai.types.responses.response_output_item import LocalShellCall, McpApprovalRequest
from openai.types.responses.tool_param import (
    CodeInterpreter,
    ImageGeneration,
    ImageGenerationInputImageMask as _ImageGenerationInputImageMask,
    Mcp,
)
from openai.types.responses.web_search_tool import Filters as WebSearchToolFilters
from openai.types.responses.web_search_tool_param import UserLocation
from pydantic import BaseModel, TypeAdapter, ValidationError, model_validator
from typing_extensions import (
    NotRequired,
    ParamSpec,
    Required,
    Self,
    TypeAliasType,
    TypedDict,
)

from . import _debug
from ._config_coercion import coerce_pydantic_config
from ._function_tool_arguments import (
    PreparedFunctionArguments,
    arguments_unchanged,
    can_prepare_without_user_code,
    prepare_strict_json_values as _prepare_strict_json_values,
)
from ._tool_identity import (
    MCPToolBinding,
    get_explicit_function_tool_namespace,
    tool_qualified_name,
    validate_function_tool_fallback_name,
    validate_function_tool_lookup_configuration,
    validate_function_tool_namespace_shape,
)
from .computer import AsyncComputer, Computer
from .editor import ApplyPatchEditor, ApplyPatchOperation
from .exceptions import (
    BaseExceptionGroup,
    MCPToolCancellationError,
    ModelBehaviorError,
    ToolTimeoutError,
    UserError,
    _detach_data_redacted_error_traceback,
    _HandoffGuardrailConfigError,
    _mark_error_data_redacted,
    _reraise_plugin_error,
    _unhandled_plugin_error,
)
from .function_schema import (
    DocstringStyle,
    _build_function_schema,
    function_schema as function_schema,
    generate_func_documentation,
)
from .logger import log_tool_action_warning, logger
from .run_context import RunContextWrapper
from .run_internal.issued_calls import DecorationId, dispatch_origin
from .run_internal.plugin_scope import record_returned_plugin_error
from .run_internal.run_cancellation import (
    _await_timed_tool,
    _create_callback_task,
    _current_owner,
    _in_run_scope,
    _invoke_agent_tool,
    _invoke_tool_callback,
    _raise_if_stopped,
    _recovery_stopped,
    _release_all,
    _require_tool_output,
    _run_cleanup,
)
from .strict_schema import _copy_json_schema, ensure_strict_json_schema
from .tool_context import ToolContext
from .tool_guardrails import ToolInputGuardrail, ToolOutputGuardrail
from .tracing import SpanError
from .util import _error_tracing
from .util._asyncio_tasks import run_sync_tool
from .util._tool_errors import get_trace_tool_error
from .util._types import MaybeAwaitable

if TYPE_CHECKING:
    from mcp.types import ToolAnnotations
    from typing_extensions import dataclass_transform

    from .agent import Agent, AgentBase
    from .items import RunItem, ToolApprovalItem
    from .result import RunResultStreaming
    from .run_config import RunConfig, ToolErrorFormatter, ToolErrorFormatterArgs
    from .run_internal.plugin_tool_wrappers import ToolWrappers

    _GrantedInvocation = tuple[ToolContext[Any], ToolWrappers]


ToolParams = ParamSpec("ToolParams")
ToolCaller = Literal["direct", "programmatic"]
_TOOL_CALLERS: tuple[ToolCaller, ...] = ("direct", "programmatic")

ToolFunctionWithoutContext = Callable[ToolParams, Any]
ToolFunctionWithContext = Callable[Concatenate[RunContextWrapper[Any], ToolParams], Any]
ToolFunctionWithToolContext = Callable[Concatenate[ToolContext, ToolParams], Any]

ToolFunction = (
    ToolFunctionWithoutContext[ToolParams]
    | ToolFunctionWithContext[ToolParams]
    | ToolFunctionWithToolContext[ToolParams]
)


@dataclass(frozen=True)
class FunctionToolCustomDataContext:
    """Context passed to function-tool custom data extractors."""

    tool_context: ToolContext[Any]
    """The tool invocation context."""

    tool: FunctionTool
    """The function tool that was invoked."""

    output: Any
    """The model-visible tool output."""

    raw_item: Mapping[str, Any]
    """The raw tool output item that will be replayed to the model."""


@dataclass(frozen=True)
class CustomToolCustomDataContext:
    """Context passed to custom-tool custom data extractors."""

    tool_context: ToolContext[Any]
    """The tool invocation context."""

    tool: CustomTool
    """The custom tool that was invoked."""

    input: str
    """The raw model-provided custom tool input."""

    output: str
    """The model-visible custom tool output."""

    raw_item: Mapping[str, Any]
    """The raw custom tool output item that will be replayed to the model."""


@dataclass(frozen=True)
class ComputerToolCustomDataContext:
    """Context passed to computer-tool custom data extractors."""

    run_context: RunContextWrapper[Any]
    """The current run context."""

    tool: ComputerTool[Any]
    """The computer tool that was invoked."""

    tool_call: ResponseComputerToolCall
    """The computer tool call produced by the model."""

    output: str
    """The screenshot data URL returned to the model."""

    raw_item: Any
    """The raw computer call output item that will be replayed to the model."""


@dataclass(frozen=True)
class ApplyPatchToolCustomDataContext:
    """Context passed to apply-patch custom data extractors."""

    run_context: RunContextWrapper[Any]
    """The current run context."""

    tool: ApplyPatchTool
    """The apply_patch tool that was invoked."""

    operations: list[ApplyPatchOperation]
    """The patch operations requested by the model."""

    output: str
    """The model-visible apply_patch output."""

    status: Literal["completed", "failed"]
    """The serialized apply_patch output status."""

    raw_item: Mapping[str, Any]
    """The raw apply_patch output item that will be replayed to the model."""


FunctionToolCustomDataExtractor = Callable[
    [FunctionToolCustomDataContext],
    MaybeAwaitable[Mapping[str, Any] | None],
]
CustomToolCustomDataExtractor = Callable[
    [CustomToolCustomDataContext],
    MaybeAwaitable[Mapping[str, Any] | None],
]
ComputerToolCustomDataExtractor = Callable[
    [ComputerToolCustomDataContext],
    MaybeAwaitable[Mapping[str, Any] | None],
]
ApplyPatchToolCustomDataExtractor = Callable[
    [ApplyPatchToolCustomDataContext],
    MaybeAwaitable[Mapping[str, Any] | None],
]

DEFAULT_APPROVAL_REJECTION_MESSAGE = "Tool execution was not approved."
ToolTimeoutBehavior = Literal["error_as_result", "raise_exception"]
ToolErrorFunction = Callable[[RunContextWrapper[Any], Exception], MaybeAwaitable[str]]
CustomToolExecutor = Callable[[ToolContext[Any], str], MaybeAwaitable[Any]]
CustomToolApprovalFunction = Callable[[RunContextWrapper[Any], str, str], MaybeAwaitable[bool]]
_SYNC_FUNCTION_TOOL_MARKER = "__agents_sync_function_tool__"
_FUNCTION_TOOL_WRAPPED_CALLABLE_MARKER = "__agents_function_tool_wrapped_callable__"
_MISSING_FUNCTION_TOOL_WRAPPED_CALLABLE = object()
_UNSET_FAILURE_ERROR_FUNCTION = object()


class ToolOutputText(BaseModel):
    """Represents a tool output that should be sent to the model as text."""

    type: Literal["text"] = "text"
    text: str


class ToolOutputTextDict(TypedDict, total=False):
    """TypedDict variant for text tool outputs."""

    type: Literal["text"]
    text: str


class ToolOutputImage(BaseModel):
    """Represents a tool output that should be sent to the model as an image.

    You can provide either an `image_url` (URL or data URL) or a `file_id` for previously uploaded
    content. The optional `detail` can control vision detail.
    """

    type: Literal["image"] = "image"
    image_url: str | None = None
    file_id: str | None = None
    detail: Literal["low", "high", "auto"] | None = None

    @model_validator(mode="after")
    def check_at_least_one_required_field(self) -> ToolOutputImage:
        """Validate that at least one of image_url or file_id is provided."""
        if self.image_url is None and self.file_id is None:
            raise ValueError("At least one of image_url or file_id must be provided")
        return self


class ToolOutputImageDict(TypedDict, total=False):
    """TypedDict variant for image tool outputs."""

    type: Literal["image"]
    image_url: NotRequired[str]
    file_id: NotRequired[str]
    detail: NotRequired[Literal["low", "high", "auto"]]


class ToolOutputFileContent(BaseModel):
    """Represents a tool output that should be sent to the model as a file.

    Provide one of `file_data` (base64), `file_url`, or `file_id`. You may also
    provide an optional `filename` when using `file_data` to hint file name.
    """

    type: Literal["file"] = "file"
    file_data: str | None = None
    file_url: str | None = None
    file_id: str | None = None
    filename: str | None = None

    @model_validator(mode="after")
    def check_at_least_one_required_field(self) -> ToolOutputFileContent:
        """Validate that at least one of file_data, file_url, or file_id is provided."""
        if self.file_data is None and self.file_url is None and self.file_id is None:
            raise ValueError("At least one of file_data, file_url, or file_id must be provided")
        return self


class ToolOutputFileContentDict(TypedDict, total=False):
    """TypedDict variant for file content tool outputs."""

    type: Literal["file"]
    file_data: NotRequired[str]
    file_url: NotRequired[str]
    file_id: NotRequired[str]
    filename: NotRequired[str]


ValidToolOutputPydanticModels = ToolOutputText | ToolOutputImage | ToolOutputFileContent
ValidToolOutputPydanticModelsTypeAdapter: TypeAdapter[ValidToolOutputPydanticModels] = TypeAdapter(
    ValidToolOutputPydanticModels
)


class ToolOriginType(str, Enum):
    """Enumerates the runtime source of a function-tool-backed run item."""

    FUNCTION = "function"
    MCP = "mcp"
    AGENT_AS_TOOL = "agent_as_tool"


@dataclass(frozen=True)
class ToolOrigin:
    """Serializable metadata describing where a function-tool-backed item came from."""

    type: ToolOriginType
    mcp_server_name: str | None = None
    agent_name: str | None = None
    agent_tool_name: str | None = None

    def to_json_dict(self) -> dict[str, str]:
        """Convert the metadata to a JSON-compatible dict."""
        result: dict[str, str] = {"type": self.type.value}
        if self.mcp_server_name is not None:
            result["mcp_server_name"] = self.mcp_server_name
        if self.agent_name is not None:
            result["agent_name"] = self.agent_name
        if self.agent_tool_name is not None:
            result["agent_tool_name"] = self.agent_tool_name
        return result

    @classmethod
    def from_json_dict(cls, data: Any) -> ToolOrigin | None:
        """Deserialize tool origin metadata from JSON-compatible data."""
        if not isinstance(data, Mapping):
            return None

        raw_type = data.get("type")
        if not isinstance(raw_type, str):
            return None

        try:
            origin_type = ToolOriginType(raw_type)
        except ValueError:
            return None

        def _optional_string(key: str) -> str | None:
            value = data.get(key)
            return value if isinstance(value, str) else None

        return cls(
            type=origin_type,
            mcp_server_name=_optional_string("mcp_server_name"),
            agent_name=_optional_string("agent_name"),
            agent_tool_name=_optional_string("agent_tool_name"),
        )


ComputerLike = Computer | AsyncComputer
ComputerT = TypeVar("ComputerT", bound=ComputerLike)
ComputerT_co = TypeVar("ComputerT_co", bound=ComputerLike, covariant=True)
ComputerT_contra = TypeVar("ComputerT_contra", bound=ComputerLike, contravariant=True)


class ComputerCreate(Protocol[ComputerT_co]):
    """Initializes a computer for the current run context."""

    def __call__(self, *, run_context: RunContextWrapper[Any]) -> MaybeAwaitable[ComputerT_co]: ...


class ComputerDispose(Protocol[ComputerT_contra]):
    """Cleans up a computer initialized for a run context."""

    def __call__(
        self,
        *,
        run_context: RunContextWrapper[Any],
        computer: ComputerT_contra,
    ) -> MaybeAwaitable[None]: ...


@dataclass
class ComputerProvider(Generic[ComputerT]):
    """Configures create/dispose hooks for per-run computer lifecycle management."""

    create: ComputerCreate[ComputerT]
    dispose: ComputerDispose[ComputerT] | None = None


ComputerConfig = ComputerLike | ComputerCreate[Any] | ComputerProvider[Any]


@dataclass
class FunctionToolResult:
    tool: FunctionTool
    """The tool that was run."""

    output: Any
    """The output of the tool."""

    run_item: RunItem | None
    """The run item that was produced as a result of the tool call.

    This can be None when the tool run is interrupted and no output item should be emitted yet.
    """

    interruptions: list[ToolApprovalItem] = field(default_factory=list)
    """Interruptions from nested agent runs (for agent-as-tool)."""

    agent_run_result: Any = None  # RunResult | None, but avoid circular import
    """Nested agent run result (for agent-as-tool)."""


class _FunctionToolWrappedCallableDescriptor:
    """Expose decorator callable metadata on instances without affecting class inspection."""

    @overload
    def __get__(
        self,
        instance: None,
        owner: type[FunctionTool],
    ) -> _FunctionToolWrappedCallableDescriptor: ...

    @overload
    def __get__(
        self,
        instance: FunctionTool,
        owner: type[FunctionTool] | None = None,
    ) -> ToolFunction[...]: ...

    def __get__(
        self,
        instance: FunctionTool | None,
        owner: type[FunctionTool] | None = None,
    ) -> ToolFunction[...] | _FunctionToolWrappedCallableDescriptor:
        """Return the callable passed to `function_tool`.

        Calling this callable directly bypasses the function-tool runtime pipeline, including JSON
        schema validation, context injection, guardrails, timeouts, failure handling, and tracing.

        Raises:
            AttributeError: If accessed on the class, if the tool was not created by
                `function_tool`, or if its invoker was replaced.
        """
        if instance is None:
            raise AttributeError("FunctionTool classes have no wrapped Python callable")
        if not isinstance(instance.on_invoke_tool, _FailureHandlingFunctionToolInvoker):
            raise AttributeError("FunctionTool has no wrapped Python callable")
        wrapped_callable = instance.on_invoke_tool._get_wrapped_callable()
        if wrapped_callable is _MISSING_FUNCTION_TOOL_WRAPPED_CALLABLE:
            raise AttributeError("FunctionTool has no wrapped Python callable")
        return cast("ToolFunction[...]", wrapped_callable)

    def __set__(self, instance: FunctionTool, value: object) -> None:
        """Reject replacement so wrapper metadata cannot diverge from runtime invocation."""
        raise AttributeError("FunctionTool.__wrapped__ is read-only")


@dataclass(eq=False)
class _InvokerReference:
    """The inner invoker a supplier may forward to after it wraps the tool."""

    handler_id: DecorationId

    def __deepcopy__(self, memo: dict[int, Any]) -> _InvokerReference:
        return _InvokerReference(self.handler_id)


@dataclass
class _InvokerBinding:
    reference: _InvokerReference

    def __deepcopy__(self, memo: dict[int, Any]) -> _InvokerBinding:
        # If the SDK invoker itself is copied, its FunctionTool needs a new
        # binding. An opaque vendor callback alone can still call the original.
        reference = copy.deepcopy(self.reference, memo)
        reference.handler_id = reference.handler_id.rebind()
        return _InvokerBinding(reference)


@dataclass
class FunctionTool:
    """A tool that wraps a function. In most cases, you should use  the `function_tool` helpers to
    create a FunctionTool, as they let you easily wrap a Python function.
    """

    name: str
    """The name of the tool, as shown to the LLM. Generally the name of the function."""

    description: str
    """A description of the tool, as shown to the LLM."""

    params_json_schema: dict[str, Any]
    """The JSON schema for the tool's parameters."""

    on_invoke_tool: Callable[[ToolContext[Any], str], Awaitable[Any]]
    """A function that invokes the tool with the given context and parameters. The params passed
    are:
    1. The tool run context.
    2. The arguments from the LLM, as a JSON string.

    You must return one of the structured tool output types (e.g. ToolOutputText, ToolOutputImage,
    ToolOutputFileContent) or a string representation of the tool output, or a list of them,
    or something we can call `str()` on.
    In case of errors, you can either raise an Exception (which will cause the run to fail) or
    return a string error message (which will be sent back to the LLM).

    To forward to a decorated tool's original invoker, await it inside this callback.
    With plugins installed or an outstanding plugin review, using this context to call
    the invoker before dispatch or after the invocation ends raises PluginError.
    """

    strict_json_schema: bool = True
    """Whether the JSON schema is in strict mode. We **strongly** recommend setting this to True,
    as it increases the likelihood of correct JSON input."""

    is_enabled: bool | Callable[[RunContextWrapper[Any], AgentBase], MaybeAwaitable[bool]] = True
    """Whether the tool is enabled. Either a bool or a Callable that takes the run context and agent
    and returns whether the tool is enabled. You can use this to dynamically enable/disable a tool
    based on your context/state."""

    # Keep guardrail fields before needs_approval to preserve v0.7.0 positional
    # constructor compatibility for public FunctionTool callers.
    # Tool-specific guardrails.
    tool_input_guardrails: list[ToolInputGuardrail[Any]] | None = None
    """Optional list of input guardrails to run before invoking this tool."""

    tool_output_guardrails: list[ToolOutputGuardrail[Any]] | None = None
    """Optional list of output guardrails to run after invoking this tool."""

    needs_approval: (
        bool | Callable[[RunContextWrapper[Any], dict[str, Any], str], Awaitable[bool]]
    ) = False
    """Whether the tool needs approval before execution. If True, the run will be interrupted
    and the tool call will need to be approved using RunState.approve() or rejected using
    RunState.reject() before continuing. Can be a bool (always/never needs approval) or a
    function that takes (run_context, tool_parameters, call_id) and returns whether this
    specific call needs approval. For decorated Python tools, callable policies receive raw
    parsed arguments only when validation preserves their values, types, and dictionary order.
    Defaults, transformations, or arguments that cannot be inspected require manual approval.
    Application models, custom validators, and custom default factories require manual approval
    before validation runs. Invalid arguments also require manual approval; validation errors
    follow the tool's failure policy only after approval, without invoking its body."""

    # Keep timeout fields after needs_approval to preserve positional constructor compatibility.
    timeout_seconds: float | None = None
    """Optional timeout (seconds) for each tool invocation."""

    timeout_behavior: ToolTimeoutBehavior = "error_as_result"
    """How to handle timeout events.

    - "error_as_result": return a model-visible timeout error string.
    - "raise_exception": raise a ToolTimeoutError and fail the run.
    """

    timeout_error_function: ToolErrorFunction | None = None
    """Optional formatter for timeout errors when timeout_behavior is "error_as_result"."""

    defer_loading: bool = False
    """Whether the Responses API should hide this tool definition until tool search loads it."""

    custom_data_extractor: FunctionToolCustomDataExtractor | None = field(
        default=None,
        kw_only=True,
    )
    """Optional callback that attaches SDK-only custom data to the tool output item."""

    allowed_callers: list[ToolCaller] | None = field(default=None, kw_only=True)
    """Callers that may invoke this tool on OpenAI Responses models."""

    output_json_schema: dict[str, Any] | None = field(default=None, kw_only=True)
    """Optional JSON Schema describing this tool's output for programmatic callers."""

    _output_type_adapter: TypeAdapter[Any] | None = field(
        default=None,
        kw_only=True,
        repr=False,
    )
    """Internal adapter used to validate and JSON-serialize typed function outputs."""

    _failure_error_function: ToolErrorFunction | None = field(
        default=None,
        kw_only=True,
        repr=False,
    )
    """Internal error formatter metadata used for synthetic tool-failure outputs."""

    _use_default_failure_error_function: bool = field(
        default=True,
        kw_only=True,
        repr=False,
    )
    """Whether runtime-generated tool failures should use the default formatter."""

    _is_agent_tool: bool = field(default=False, kw_only=True, repr=False)
    """Internal flag indicating if this tool is an agent-as-tool."""

    _agent_tool_default_identity: tuple[str, str] | None = field(
        default=None, kw_only=True, repr=False
    )
    """The source agent name and derived tool name when the default was used."""

    _is_codex_tool: bool = field(default=False, kw_only=True, repr=False)
    """Internal flag indicating if this tool is a Codex tool wrapper."""

    _resolve_agent_tool_run_config: Callable[[RunConfig | None], RunConfig | None] | None = field(
        default=None, kw_only=True, repr=False
    )
    _agent_instance: Any = field(default=None, kw_only=True, repr=False)
    """Internal reference to the agent instance if this is an agent-as-tool."""

    _tool_namespace: str | None = field(default=None, kw_only=True, repr=False)
    """Internal namespace metadata used to group function tools for the Responses API."""

    _tool_namespace_description: str | None = field(default=None, kw_only=True, repr=False)
    """Internal namespace description used when serializing grouped function tools."""

    _mcp_title: str | None = field(default=None, kw_only=True, repr=False)
    """Internal MCP display title used for ToolCallItem metadata."""

    _tool_origin: ToolOrigin | None = field(default=None, kw_only=True, repr=False)
    """Internal scalar metadata describing the origin of function-tool-backed items."""

    _emit_tool_origin: bool = field(default=True, kw_only=True, repr=False)
    """Whether runtime item generation should emit tool origin metadata for this tool."""

    _mcp_tool_binding: MCPToolBinding | None = field(default=None, kw_only=True, repr=False)
    """Original MCP server name, raw tool name, server position and optional approval digest."""

    _mcp_server_ref: weakref.ReferenceType[object] | None = field(
        default=None, kw_only=True, repr=False, compare=False
    )
    """Live recipient of a policy-bound tool, separate from the serialized binding."""

    _mcp_annotations: ToolAnnotations | None = field(default=None, kw_only=True, repr=False)

    # Identify the inner invoker without retaining a callback the supplier may replace.
    _inner_invoker: _InvokerReference | None = field(
        default=None, kw_only=True, repr=False, compare=False
    )

    @property
    def _handler_id(self) -> DecorationId | None:
        return self._inner_invoker.handler_id if self._inner_invoker is not None else None

    @property
    def mcp_annotations(self) -> ToolAnnotations | None:
        """Return a copy of the MCP annotations captured when this tool was converted.

        Returns None for non-MCP tools and MCP tools without annotations. The value uses
        the installed MCP SDK's ToolAnnotations type and attribute names. Omitted hints
        remain omitted; callers must apply MCP defaults when interpreting them.

        These are server-provided hints, not proof of side effects, successful execution,
        or safe retries. Trust decisions belong to the application. This runtime metadata
        is not included in tool origin serialization.
        """
        return copy.deepcopy(self._mcp_annotations)

    @property
    def qualified_name(self) -> str:
        """Return the public qualified name used to identify this function tool."""
        return (
            tool_qualified_name(self.name, get_explicit_function_tool_namespace(self)) or self.name
        )

    __wrapped__ = _FunctionToolWrappedCallableDescriptor()

    def __post_init__(self):
        self.allowed_callers = _normalize_tool_allowed_callers(
            self.allowed_callers,
            tool_name=self.qualified_name,
        )
        if self.output_json_schema is not None:
            self.output_json_schema = _normalize_function_tool_output_json_schema(
                self.output_json_schema
            )
        bind_to_function_tool = getattr(self.on_invoke_tool, "__agents_bind_function_tool__", None)
        if callable(bind_to_function_tool):
            self.on_invoke_tool = bind_to_function_tool(self)
        if isinstance(self.on_invoke_tool, _FailureHandlingFunctionToolInvoker):
            binding = self.on_invoke_tool.binding
            self._inner_invoker = binding.reference if binding is not None else None
        if self.strict_json_schema:
            self.params_json_schema = ensure_strict_json_schema(
                _copy_json_schema(self.params_json_schema)
            )
        _validate_function_tool_timeout_config(self)

    def __copy__(self) -> FunctionTool:
        # Rebuild the instance state directly instead of re-running the constructor, so
        # FunctionTool subclasses that define their own __init__ signature stay copyable.
        copied_tool = object.__new__(type(self))
        copied_tool.__dict__.update(self.__dict__)
        # A subclass may pass one of its own bound methods as the invoker, e.g.
        # on_invoke_tool=self._invoke. Copying the __dict__ carries that binding over
        # unchanged, so the copy would run against the original instance's state.
        invoker = copied_tool.__dict__.get("on_invoke_tool")
        if inspect.ismethod(invoker) and getattr(invoker, "__self__", None) is self:
            copied_tool.on_invoke_tool = invoker.__func__.__get__(copied_tool, type(copied_tool))
        # Reapply FunctionTool normalization without rerunning subclass lifecycle hooks.
        FunctionTool.__post_init__(copied_tool)
        return copied_tool


class _FailureHandlingFunctionToolInvoker:
    """Internal callable that rebinds wrapper error handling for copied FunctionTools."""

    def __init__(
        self,
        invoke_tool_impl: Callable[[ToolContext[Any], str], Awaitable[Any]],
        on_handled_error: Callable[[FunctionTool, Exception, str, ToolContext[Any]], None],
        *,
        function_tool: FunctionTool | None = None,
        handler_id: DecorationId | None = None,
    ) -> None:
        self._invoke_tool_impl = invoke_tool_impl
        self._on_handled_error = on_handled_error
        self._function_tool = function_tool
        if (
            handler_id is None
            and self._get_wrapped_callable() is not _MISSING_FUNCTION_TOOL_WRAPPED_CALLABLE
        ):
            handler_id = DecorationId(object())
        self.binding = (
            _InvokerBinding(_InvokerReference(handler_id)) if handler_id is not None else None
        )

    @property
    def handler_id(self) -> DecorationId | None:
        return self.binding.reference.handler_id if self.binding is not None else None

    def _get_wrapped_callable(self) -> object:
        """Return wrapped-callable metadata from the invocation implementation, if present."""
        return getattr(
            self._invoke_tool_impl,
            _FUNCTION_TOOL_WRAPPED_CALLABLE_MARKER,
            _MISSING_FUNCTION_TOOL_WRAPPED_CALLABLE,
        )

    def __agents_bind_function_tool__(
        self, function_tool: FunctionTool
    ) -> _FailureHandlingFunctionToolInvoker:
        if self._function_tool is function_tool:
            return self
        bound_invoker = _FailureHandlingFunctionToolInvoker(
            self._invoke_tool_impl,
            self._on_handled_error,
            function_tool=function_tool,
            handler_id=self.handler_id.rebind() if self.handler_id is not None else None,
        )
        if getattr(self, _SYNC_FUNCTION_TOOL_MARKER, False):
            setattr(bound_invoker, _SYNC_FUNCTION_TOOL_MARKER, True)
        return bound_invoker

    def prepare_arguments(self, input: str, tool_name: str) -> PreparedFunctionArguments | None:
        prepare = getattr(self._invoke_tool_impl, "__agents_prepare_arguments__", None)
        return prepare(input, tool_name) if prepare is not None else None

    async def __call__(self, ctx: ToolContext[Any], input: str) -> Any:
        _raise_if_stopped()
        origin = dispatch_origin(ctx)
        if origin is not None:
            origin.check_failure()
        try:
            if (
                self.handler_id is not None
                and origin is not None
                and (grant := origin.check_handler(self.handler_id))
            ):
                # Only the decorator's implementation accepts this third argument.
                invoke = cast(
                    "Callable[[ToolContext[Any], str, _GrantedInvocation], Awaitable[Any]]",
                    self._invoke_tool_impl,
                )
                return await invoke(ctx, input, grant)
            return await self._invoke_tool_impl(ctx, input)
        except _HandoffGuardrailConfigError:
            # Only the application can correct a nested resume's configuration.
            raise
        except (Exception, BaseExceptionGroup) as e:
            if (
                origin is not None
                and self._function_tool is not None
                and self._function_tool._is_agent_tool
                and _unhandled_plugin_error(e) is not None
            ):
                # A replacement can return a refused install from another worker.
                # This invoker still has the SDK context that issued the order.
                record_returned_plugin_error(origin)
            if not issubclass(type(e), Exception):
                raise
            assert self._function_tool is not None
            result = await maybe_invoke_function_tool_failure_error_function(
                function_tool=self._function_tool,
                context=ctx,
                error=e,
            )
            if result is None:
                raise

            self._on_handled_error(self._function_tool, cast(Exception, e), input, ctx)
            return result


@dataclass(frozen=True, eq=False, repr=False)
class _AgentToolInvoker:
    """Keep the declaration with the callable Runner will actually invoke."""

    agent: Agent[Any]
    config: RunConfig | None
    invoke: Callable[[_AgentToolInvoker, ToolContext[Any], str], Awaitable[Any]]

    def __call__(self, ctx: ToolContext[Any], arguments: str) -> Awaitable[Any]:
        return self.invoke(self, ctx, arguments)

    def __deepcopy__(self, memo: dict[int, Any]) -> _AgentToolInvoker:
        # Agent.as_tool copies have always referred to the original Agent and settings.
        return self

    def settings(self, parent: RunConfig | None) -> RunConfig | None:
        return self.config if self.config is not None else parent


def _declared_delegate_config(tool: FunctionTool, agent: Agent[Any]) -> RunConfig | None:
    callback = tool.on_invoke_tool
    if type(callback) is _FailureHandlingFunctionToolInvoker:
        impl = callback._invoke_tool_impl
        if type(impl) is _AgentToolInvoker and impl.agent is agent:
            return impl.config
    return None


def with_function_tool_failure_error_handler(
    invoke_tool_impl: Callable[[ToolContext[Any], str], Awaitable[Any]],
    on_handled_error: Callable[[FunctionTool, Exception, str], None],
) -> Callable[[ToolContext[Any], str], Awaitable[Any]]:
    """Wrap a tool invoker so copied FunctionTools resolve failure policy against themselves."""

    def _on_handled_error_with_context(
        function_tool: FunctionTool,
        error: Exception,
        input_json: str,
        _context: ToolContext[Any],
    ) -> None:
        on_handled_error(function_tool, error, input_json)

    return _with_context_function_tool_failure_error_handler(
        invoke_tool_impl,
        _on_handled_error_with_context,
    )


def _with_context_function_tool_failure_error_handler(
    invoke_tool_impl: Callable[[ToolContext[Any], str], Awaitable[Any]],
    on_handled_error: Callable[[FunctionTool, Exception, str, ToolContext[Any]], None],
) -> Callable[[ToolContext[Any], str], Awaitable[Any]]:
    """Wrap a tool invoker with context-aware handled-error reporting."""
    return _FailureHandlingFunctionToolInvoker(invoke_tool_impl, on_handled_error)


def _build_wrapped_function_tool(
    *,
    name: str,
    description: str,
    params_json_schema: dict[str, Any],
    invoke_tool_impl: Callable[[ToolContext[Any], str], Awaitable[Any]],
    on_handled_error: Callable[[FunctionTool, Exception, str, ToolContext[Any]], None],
    failure_error_function: ToolErrorFunction | None | object = _UNSET_FAILURE_ERROR_FUNCTION,
    strict_json_schema: bool = True,
    is_enabled: bool | Callable[[RunContextWrapper[Any], AgentBase], MaybeAwaitable[bool]] = True,
    tool_input_guardrails: list[ToolInputGuardrail[Any]] | None = None,
    tool_output_guardrails: list[ToolOutputGuardrail[Any]] | None = None,
    needs_approval: (
        bool | Callable[[RunContextWrapper[Any], dict[str, Any], str], Awaitable[bool]]
    ) = False,
    timeout_seconds: float | None = None,
    timeout_behavior: ToolTimeoutBehavior = "error_as_result",
    timeout_error_function: ToolErrorFunction | None = None,
    defer_loading: bool = False,
    custom_data_extractor: FunctionToolCustomDataExtractor | None = None,
    allowed_callers: list[ToolCaller] | None = None,
    output_json_schema: dict[str, Any] | None = None,
    output_type_adapter: TypeAdapter[Any] | None = None,
    sync_invoker: bool = False,
    mcp_title: str | None = None,
    tool_origin: ToolOrigin | None = None,
) -> FunctionTool:
    """Create a FunctionTool with copied-tool-aware failure handling bound in one place."""
    on_invoke_tool = _with_context_function_tool_failure_error_handler(
        invoke_tool_impl,
        on_handled_error,
    )
    if sync_invoker:
        setattr(on_invoke_tool, _SYNC_FUNCTION_TOOL_MARKER, True)

    return set_function_tool_failure_error_function(
        FunctionTool(
            name=name,
            description=description,
            params_json_schema=params_json_schema,
            on_invoke_tool=on_invoke_tool,
            strict_json_schema=strict_json_schema,
            is_enabled=is_enabled,
            tool_input_guardrails=tool_input_guardrails,
            tool_output_guardrails=tool_output_guardrails,
            needs_approval=needs_approval,
            timeout_seconds=timeout_seconds,
            timeout_behavior=timeout_behavior,
            timeout_error_function=timeout_error_function,
            defer_loading=defer_loading,
            custom_data_extractor=custom_data_extractor,
            allowed_callers=allowed_callers,
            output_json_schema=output_json_schema,
            _output_type_adapter=output_type_adapter,
            _mcp_title=mcp_title,
            _tool_origin=tool_origin,
        ),
        failure_error_function,
    )


def get_function_tool_origin(function_tool: FunctionTool) -> ToolOrigin | None:
    """Return scalar origin metadata for a function tool."""
    if not function_tool._emit_tool_origin:
        return None
    return (
        function_tool._tool_origin
        if function_tool._tool_origin is not None
        else ToolOrigin(type=ToolOriginType.FUNCTION)
    )


@dataclass
class FileSearchTool:
    """A hosted tool that lets the LLM search through a vector store. Currently only supported with
    OpenAI models, using the Responses API.
    """

    vector_store_ids: list[str]
    """The IDs of the vector stores to search."""

    max_num_results: int | None = None
    """The maximum number of results to return, from 1 through 50. None or zero uses the
    provider default.
    """

    include_search_results: bool = False
    """Whether to include the search results in the output produced by the LLM."""

    ranking_options: RankingOptions | None = None
    """Ranking options for search."""

    filters: Filters | None = None
    """A filter to apply based on file attributes."""

    @property
    def name(self):
        return "file_search"


class WebSearchToolImageSettings(TypedDict, total=False):
    """Image result settings for `WebSearchTool` when `search_content_types` includes `"image"`."""

    max_results: int
    """The number of image results to return."""

    caption: bool
    """Whether to include a short caption with each image when one is available."""


@dataclass
class WebSearchTool:
    """A hosted tool that lets the LLM search the web. Currently only supported with OpenAI models,
    using the Responses API.
    """

    user_location: UserLocation | None = None
    """Optional location for the search. Lets you customize results to be relevant to a location."""

    filters: WebSearchToolFilters | None = None
    """A filter to apply based on file attributes."""

    search_context_size: Literal["low", "medium", "high"] = "medium"
    """The amount of context to use for the search."""

    external_web_access: bool | None = None
    """Whether the web search tool may fetch live internet content.

    When omitted, the API default is used. Set to `False` to request cached or
    indexed-only behavior where supported.
    """

    search_content_types: list[Literal["text", "image"]] | None = None
    """The kinds of results the search may return.

    When omitted, the API default (text only) is used. Include `"image"` to
    receive image results. Use `image_settings` to customize those results.
    """

    image_settings: WebSearchToolImageSettings | None = None
    """Settings for image results when `search_content_types` includes `"image"`."""

    if TYPE_CHECKING:

        def __init__(
            self,
            user_location: UserLocation | None = None,
            filters: WebSearchToolFilters | dict[str, Any] | None = None,
            search_context_size: Literal["low", "medium", "high"] = "medium",
            external_web_access: bool | None = None,
            search_content_types: list[Literal["text", "image"]] | None = None,
            image_settings: WebSearchToolImageSettings | None = None,
        ) -> None: ...

    def __post_init__(self) -> None:
        if isinstance(self.filters, dict):
            self.filters = coerce_pydantic_config(
                self.filters, WebSearchToolFilters, parameter_name="web search filters"
            )

    @property
    def name(self):
        return "web_search"


@dataclass(eq=False)
class ComputerTool(Generic[ComputerT]):
    """A local computer harness exposed through the Responses API computer tool."""

    computer: ComputerT | ComputerCreate[ComputerT] | ComputerProvider[ComputerT]
    """The computer implementation, or a factory that produces a computer per run."""

    on_safety_check: Callable[[ComputerToolSafetyCheckData], MaybeAwaitable[bool]] | None = None
    """Optional callback invoked for each pending safety check before computer actions execute.

    Return True to acknowledge a check or False to raise UserError before execution.
    If omitted, pending checks remain unacknowledged and execution continues with a warning.
    The callback runs only when the model reports pending checks, not for every action.
    """

    custom_data_extractor: ComputerToolCustomDataExtractor | None = field(
        default=None,
        kw_only=True,
    )
    """Optional callback that attaches SDK-only custom data to the tool output item."""

    def __post_init__(self) -> None:
        _store_computer_initializer(self)

    @property
    def name(self):
        # Keep the released preview-era runtime name for hooks and persisted
        # RunState compatibility. The Responses serializer selects the actual
        # wire tool type separately.
        return "computer_use_preview"

    @property
    def trace_name(self):
        # Tracing should display the GA tool alias even while runtime names preserve compatibility.
        return "computer"


@dataclass
class _ResolvedComputer:
    computer: ComputerLike
    dispose: ComputerDispose[ComputerLike] | None = None


_ComputerCache = dict[ComputerTool[Any], _ResolvedComputer | asyncio.Event]


@dataclass
class _ComputerRun:
    context: weakref.ReferenceType[RunContextWrapper[Any]]
    computers: _ComputerCache = field(default_factory=dict)
    closed: bool = False


# Tasks share the run lifetime but may select different computers for manual preview requests.
_manual_computers: ContextVar[
    dict[
        ComputerTool[Any],
        tuple[
            weakref.ReferenceType[RunContextWrapper[Any]], weakref.ReferenceType[_ResolvedComputer]
        ],
    ]
    | None
] = ContextVar("manual_computers", default=None)
_computer_run: ContextVar[_ComputerRun | None] = ContextVar("computer_run", default=None)
_computer_initializations: ContextVar[tuple[asyncio.Event, ...]] = ContextVar(
    "computer_initializations", default=()
)
_computer_initializer_map: weakref.WeakKeyDictionary[ComputerTool[Any], ComputerConfig] = (
    weakref.WeakKeyDictionary()
)
_standalone_computers: weakref.WeakKeyDictionary[RunContextWrapper[Any], _ComputerCache] = (
    weakref.WeakKeyDictionary()
)


@contextlib.asynccontextmanager
async def _computer_run_scope(
    run_context: RunContextWrapper[Any], *, stream: RunResultStreaming | None = None
) -> AsyncIterator[None]:
    """Share computer initialization across tasks in one run, even when runs reuse a wrapper."""
    run = _ComputerRun(weakref.ref(run_context))
    token = _computer_run.set(run)
    manual_token = _manual_computers.set(None)
    if stream is not None:
        stream._computer_run = run
    try:
        yield
    except BaseException:
        # Session preparation can acquire a computer before the normal turn cleanup is installed.
        if not run.closed and run.computers:
            try:
                await _run_cleanup("protected", _dispose_run_computers, run_context=run_context)
            except asyncio.CancelledError:
                # Preserve the original preparation failure.
                pass
        raise
    finally:
        run.closed = True
        if stream is not None:
            stream._computer_run = None
        _manual_computers.reset(manual_token)
        _computer_run.reset(token)


def _active_computer_run() -> _ComputerRun | None:
    run = _computer_run.get()
    return run if run is not None and not run.closed else None


def _computer_cache_for(run_context: RunContextWrapper[Any]) -> tuple[_ComputerCache, bool]:
    run = _active_computer_run()
    if run is not None and run.context() is run_context:
        return run.computers, False
    # Standalone resolution also binds the original tool for manual request serialization.
    return _standalone_computers.setdefault(run_context, {}), True


def _select_computer(
    tool: ComputerTool[Any], run_context: RunContextWrapper[Any], resolved: _ResolvedComputer
) -> ComputerLike:
    run = _active_computer_run()
    selected = _manual_computers.get()
    if run is not None and (run.context() is not run_context or (selected and tool in selected)):
        # A callback may resolve the same tool with its own ToolContext. Keep that selection
        # local to the task without moving the device out of its owner's cache.
        manual = selected.copy() if selected else {}
        if run.context() is run_context:
            manual.pop(tool, None)
        else:
            manual[tool] = weakref.ref(run_context), weakref.ref(resolved)
        _manual_computers.set(manual)
    return resolved.computer


def _computer_for_serialization(tool: ComputerTool[Any]) -> ComputerConfig:
    run = _active_computer_run()
    if run is not None:
        selected = (_manual_computers.get() or {}).get(tool)
        if selected is not None:
            # A later acquisition on the same wrapper belongs to the caller that selected it.
            context, entry = selected[0](), selected[1]()
            if (
                context is not None
                and entry is not None
                and _standalone_computers.get(context, {}).get(tool) is entry
            ):
                return entry.computer
        if isinstance(resolved := run.computers.get(tool), _ResolvedComputer):
            return resolved.computer
        # The original tool may now be bound to another task's standalone computer.
        if selected is not None and (initializer := _get_computer_initializer(tool)) is not None:
            return initializer
    return tool.computer


async def resolve_computer(
    *, tool: ComputerTool[Any], run_context: RunContextWrapper[Any]
) -> ComputerLike:
    """Resolve a computer once per tool in the current run.

    Standalone calls and acquisitions completed after run cleanup starts share a cache per wrapper.
    The caller must release these computers with dispose_resolved_computers.
    """
    while True:
        cache, standalone = _computer_cache_for(run_context)
        cached = cache.get(tool)
        if not isinstance(cached, asyncio.Event):
            break
        if cached in _computer_initializations.get():
            raise UserError("A computer provider cannot wait on its own initialization.")
        await cached.wait()

    if cached is not None:
        return _select_computer(tool, run_context, cached)

    initializer_config = _get_computer_initializer(tool)
    lifecycle: ComputerProvider[Any] | None = (
        cast(ComputerProvider[Any], initializer_config)
        if _is_computer_provider(initializer_config)
        else None
    )
    initializer: ComputerCreate[Any] | None = None
    disposer: ComputerDispose[Any] | None = lifecycle.dispose if lifecycle is not None else None

    if lifecycle is not None:
        initializer = lifecycle.create
    elif callable(initializer_config):
        initializer = initializer_config
    elif _is_computer_provider(tool.computer):
        lifecycle_provider = cast(ComputerProvider[Any], tool.computer)
        initializer = lifecycle_provider.create
        disposer = lifecycle_provider.dispose

    if initializer is not None:
        _raise_if_stopped()
        pending = asyncio.Event()
        cache[tool] = pending
        token = _computer_initializations.set((*_computer_initializations.get(), pending))
        try:
            computer_candidate = initializer(run_context=run_context)
            computer = (
                await computer_candidate
                if inspect.isawaitable(computer_candidate)
                else computer_candidate
            )
        finally:
            _computer_initializations.reset(token)
            del cache[tool]
            # Waiters recheck the cache after this task publishes the result or exits on failure.
            pending.set()
    else:
        computer = cast(ComputerLike, tool.computer)

    if not isinstance(computer, Computer | AsyncComputer):
        raise UserError("The computer tool did not provide a computer instance.")

    resolved = _ResolvedComputer(computer=computer, dispose=disposer)
    if not standalone and _active_computer_run() is None:
        # A hook task can finish creating a device after its run has released its resources.
        cache, standalone = _computer_cache_for(run_context)
        if tool in cache:
            # Preserve a standalone acquisition that already owns this slot.
            await _dispose_computer_cache(run_context, {tool: resolved}, standalone=False)
            return await resolve_computer(tool=tool, run_context=run_context)
    cache[tool] = resolved
    if standalone:
        tool.computer = computer
    return _select_computer(tool, run_context, resolved)


async def dispose_resolved_computers(*, run_context: RunContextWrapper[Any]) -> None:
    """Release computers for this run, or standalone resolutions for the wrapper outside a run."""
    cache, standalone = _computer_cache_for(run_context)
    await _dispose_computer_cache(run_context, cache, standalone=standalone)


async def _dispose_run_computers(*, run_context: RunContextWrapper[Any]) -> None:
    run = _active_computer_run()
    if run is not None:
        # Close admission in every inherited task before awaiting any provider callbacks.
        run.closed = True
        await _dispose_computer_cache(run_context, run.computers, standalone=False)


async def _dispose_computer_cache(
    run_context: RunContextWrapper[Any], cache: _ComputerCache, *, standalone: bool
) -> None:
    disposers: list[tuple[ComputerDispose[ComputerLike], ComputerLike]] = []
    for tool, resolved in list(cache.items()):
        if isinstance(resolved, asyncio.Event):
            continue
        del cache[tool]
        if standalone:
            initializer = _get_computer_initializer(tool)
            if initializer is not None:
                tool.computer = initializer
        if resolved.dispose is not None:
            disposers.append((resolved.dispose, resolved.computer))

    async def release(resource: tuple[ComputerDispose[ComputerLike], ComputerLike]) -> None:
        dispose, computer = resource
        try:
            result = dispose(run_context=run_context, computer=computer)
            if inspect.isawaitable(result):
                await result
        except Exception as exc:
            log_tool_action_warning(logger, "Failed to dispose computer for run context", exc)

    await _release_all(disposers, release)


@dataclass
class ComputerToolSafetyCheckData:
    """Information about a computer tool safety check."""

    ctx_wrapper: RunContextWrapper[Any]
    """The run context."""

    agent: Agent[Any]
    """The agent performing the computer action."""

    tool_call: ResponseComputerToolCall
    """The computer tool call."""

    safety_check: PendingSafetyCheck
    """The pending safety check to acknowledge."""


@dataclass
class MCPToolApprovalRequest:
    """A request to approve a tool call."""

    ctx_wrapper: RunContextWrapper[Any]
    """The run context."""

    data: McpApprovalRequest
    """The data from the MCP tool approval request."""


class MCPToolApprovalFunctionResult(TypedDict):
    """The result of an MCP tool approval function."""

    approve: bool
    """Whether to approve the tool call."""

    reason: NotRequired[str]
    """An optional reason, if rejected."""


MCPToolApprovalFunction = Callable[
    [MCPToolApprovalRequest], MaybeAwaitable[MCPToolApprovalFunctionResult]
]
"""A function that approves or rejects a tool call."""


ShellApprovalFunction = Callable[
    [RunContextWrapper[Any], "ShellActionRequest", str], MaybeAwaitable[bool]
]
"""A function that determines whether a shell action requires approval.
Takes (run_context, action, call_id) and returns whether approval is needed.
"""


class ShellOnApprovalFunctionResult(TypedDict):
    """The result of a shell tool on_approval callback."""

    approve: bool
    """Whether to approve the tool call."""

    reason: NotRequired[str]
    """An optional reason, if rejected."""


ShellOnApprovalFunction = Callable[
    [RunContextWrapper[Any], "ToolApprovalItem"], MaybeAwaitable[ShellOnApprovalFunctionResult]
]
"""A function that auto-approves or rejects a shell tool call when approval is needed.
Takes (run_context, approval_item) and returns approval decision.
"""


ApplyPatchApprovalFunction = Callable[
    [RunContextWrapper[Any], ApplyPatchOperation, str], MaybeAwaitable[bool]
]
"""A function that determines whether an apply_patch operation requires approval.
Takes (run_context, operation, call_id) and returns whether approval is needed.
"""


class ApplyPatchOnApprovalFunctionResult(TypedDict):
    """The result of an apply_patch tool on_approval callback."""

    approve: bool
    """Whether to approve the tool call."""

    reason: NotRequired[str]
    """An optional reason, if rejected."""


ApplyPatchOnApprovalFunction = Callable[
    [RunContextWrapper[Any], "ToolApprovalItem"], MaybeAwaitable[ApplyPatchOnApprovalFunctionResult]
]
"""A function that auto-approves or rejects an apply_patch tool call when approval is needed.
Takes (run_context, approval_item) and returns approval decision.
"""


class CustomToolOnApprovalFunctionResult(TypedDict):
    """The result of a custom tool on_approval callback."""

    approve: bool
    """Whether to approve the tool call."""

    reason: NotRequired[str]
    """An optional reason, if rejected."""


CustomToolOnApprovalFunction = Callable[
    [RunContextWrapper[Any], "ToolApprovalItem"], MaybeAwaitable[CustomToolOnApprovalFunctionResult]
]
"""A function that auto-approves or rejects a custom tool call when approval is needed.
Takes (run_context, approval_item) and returns approval decision.
"""


@dataclass
class HostedMCPTool:
    """A tool that allows the LLM to use a remote MCP server. The LLM will automatically list and
    call tools, without requiring a round trip back to your code.
    If you want to run MCP servers locally via stdio, in a VPC or other non-publicly-accessible
    environment, or you just prefer to run tool calls locally, then you can instead use the servers
    in `agents.mcp` and pass `Agent(mcp_servers=[...])` to the agent."""

    tool_config: Mcp
    """The MCP tool config, which includes the server URL and other settings."""

    on_approval_request: MCPToolApprovalFunction | None = None
    """An optional function that will be called if approval is requested for an MCP tool. If not
    provided, you will need to manually add approvals/rejections to the input and call
    `Runner.run(...)` again."""

    def __post_init__(self) -> None:
        tool_config = dict(self.tool_config)
        allowed_callers = tool_config.get("allowed_callers")
        if allowed_callers is not None:
            tool_config["allowed_callers"] = _normalize_tool_allowed_callers(
                allowed_callers,
                tool_name=f"hosted MCP server `{tool_config.get('server_label', 'unknown')}`",
            )
        self.tool_config = cast(Mcp, tool_config)

    @property
    def name(self):
        return "hosted_mcp"


@dataclass
class CodeInterpreterTool:
    """A tool that allows the LLM to execute code in a sandboxed environment."""

    tool_config: CodeInterpreter
    """The tool config, which includes the container and other settings."""

    def __post_init__(self) -> None:
        tool_config = dict(self.tool_config)
        allowed_callers = tool_config.get("allowed_callers")
        if allowed_callers is not None:
            tool_config["allowed_callers"] = _normalize_tool_allowed_callers(
                allowed_callers,
                tool_name="code_interpreter",
            )
        self.tool_config = cast(CodeInterpreter, tool_config)

    @property
    def name(self):
        return "code_interpreter"


class ImageGenerationToolConfig(TypedDict, total=False):
    """Responses image generation settings, including current model and quality options."""

    type: Required[Literal["image_generation"]]
    action: Literal["generate", "edit", "auto"]
    background: Literal["transparent", "opaque", "auto"]
    input_fidelity: Literal["high", "low"] | None
    input_image_mask: _ImageGenerationInputImageMask
    model: str
    moderation: Literal["auto", "low"]
    output_compression: int
    output_format: Literal["png", "webp", "jpeg"]
    partial_images: int
    quality: Literal["low", "medium", "high", "xhigh", "max", "auto"]
    size: str


if not TYPE_CHECKING:
    _image_generation_dataclass = dataclass
else:
    _ImageGenerationToolT = TypeVar("_ImageGenerationToolT")

    @dataclass_transform()
    def _image_generation_dataclass(
        cls: type[_ImageGenerationToolT],
    ) -> type[_ImageGenerationToolT]:
        # Keep required fields from losing descriptor access typing in mypy.
        return cls

    class _ImageGenerationToolConfigField(Protocol):
        """Describe widened reads and upstream-compatible assignments for type checkers."""

        def __get__(
            self,
            instance: ImageGenerationTool | None,
            owner: type[ImageGenerationTool] | None = None,
        ) -> ImageGenerationToolConfig: ...

        def __set__(
            self, instance: ImageGenerationTool, value: ImageGenerationToolConfig | ImageGeneration
        ) -> None: ...


@_image_generation_dataclass
class ImageGenerationTool:
    """A tool that allows the LLM to generate images."""

    # Keep the public field first for static documentation and runtime schema generators.
    if not TYPE_CHECKING:
        tool_config: ImageGenerationToolConfig
        """Responses API image generation settings, including `type="image_generation"`.

        Accepts `ImageGenerationToolConfig`, the OpenAI SDK's typed config, or an inline
        dictionary with known image options. Use `ImageGenerationToolConfig` to annotate
        reusable configurations. Reads and indexed mutations use this widened type.
        For example, set `model="gpt-image-2.5-sunburst"` or
        `model="gpt-image-2.5-flare"` with `quality="xhigh"` or `quality="max"`.
        Settings are forwarded unchanged; the API validates model-specific support.
        """
    else:
        tool_config: _ImageGenerationToolConfigField

    if TYPE_CHECKING:

        def __init__(self, tool_config: ImageGenerationToolConfig | ImageGeneration) -> None: ...

    @property
    def name(self):
        return "image_generation"


@dataclass
class LocalShellCommandRequest:
    """A request to execute a command on a shell."""

    ctx_wrapper: RunContextWrapper[Any]
    """The run context."""

    data: LocalShellCall
    """The data from the local shell tool call."""


LocalShellExecutor = Callable[[LocalShellCommandRequest], MaybeAwaitable[str]]
"""A function that executes a command on a shell."""


@dataclass
class LocalShellTool:
    """A tool that allows the LLM to execute commands on a shell.

    For more details, see:
    https://platform.openai.com/docs/guides/tools-local-shell
    """

    executor: LocalShellExecutor
    """A function that executes a command on a shell."""

    @property
    def name(self):
        return "local_shell"


class ShellToolLocalSkill(TypedDict):
    """Skill metadata for local shell environments."""

    description: str
    name: str
    path: str


class ShellToolSkillReference(TypedDict):
    """Reference to a hosted shell skill."""

    type: Literal["skill_reference"]
    skill_id: str
    version: NotRequired[str]


class ShellToolInlineSkillSource(TypedDict):
    """Inline skill source payload."""

    data: str
    media_type: Literal["application/zip"]
    type: Literal["base64"]


class ShellToolInlineSkill(TypedDict):
    """Inline hosted shell skill bundle."""

    description: str
    name: str
    source: ShellToolInlineSkillSource
    type: Literal["inline"]


ShellToolContainerSkill = ShellToolSkillReference | ShellToolInlineSkill
"""Container skill configuration."""


class ShellToolContainerNetworkPolicyDomainSecret(TypedDict):
    """A secret bound to a single domain in allowlist mode."""

    domain: str
    name: str
    value: str


class ShellToolContainerNetworkPolicyAllowlist(TypedDict):
    """Allowlist network policy for hosted containers."""

    allowed_domains: list[str]
    type: Literal["allowlist"]
    domain_secrets: NotRequired[list[ShellToolContainerNetworkPolicyDomainSecret]]


class ShellToolContainerNetworkPolicyDisabled(TypedDict):
    """Disabled network policy for hosted containers."""

    type: Literal["disabled"]


ShellToolContainerNetworkPolicy = (
    ShellToolContainerNetworkPolicyAllowlist | ShellToolContainerNetworkPolicyDisabled
)
"""Network policy configuration for hosted shell containers."""


class ShellToolLocalEnvironment(TypedDict):
    """Local shell execution environment."""

    type: Literal["local"]
    skills: NotRequired[list[ShellToolLocalSkill]]


class ShellToolContainerAutoEnvironment(TypedDict):
    """Auto-provisioned hosted container environment."""

    type: Literal["container_auto"]
    file_ids: NotRequired[list[str]]
    memory_limit: NotRequired[Literal["1g", "4g", "16g", "64g"] | None]
    network_policy: NotRequired[ShellToolContainerNetworkPolicy]
    skills: NotRequired[list[ShellToolContainerSkill]]


class ShellToolContainerReferenceEnvironment(TypedDict):
    """Reference to an existing hosted container."""

    type: Literal["container_reference"]
    container_id: str


ShellToolHostedEnvironment = (
    ShellToolContainerAutoEnvironment | ShellToolContainerReferenceEnvironment
)
"""Hosted shell environment variants."""

ShellToolEnvironment = ShellToolLocalEnvironment | ShellToolHostedEnvironment
"""All supported shell environments."""


@dataclass
class ShellCallOutcome:
    """Describes the terminal condition of a shell command."""

    type: Literal["exit", "timeout"]
    exit_code: int | None = None


@dataclass
class ShellCommandOutput:
    """Structured output for a single shell command execution."""

    stdout: str = ""
    stderr: str = ""
    outcome: ShellCallOutcome = field(default_factory=lambda: ShellCallOutcome(type="exit"))
    command: str | None = None
    provider_data: dict[str, Any] | None = None

    @property
    def exit_code(self) -> int | None:
        return self.outcome.exit_code

    @property
    def status(self) -> Literal["completed", "timeout"]:
        return "timeout" if self.outcome.type == "timeout" else "completed"


@dataclass
class ShellResult:
    """Result returned by a shell executor."""

    output: list[ShellCommandOutput]
    max_output_length: int | None = None
    provider_data: dict[str, Any] | None = None


@dataclass
class ShellActionRequest:
    """Action payload for a next-generation shell call."""

    commands: list[str]
    timeout_ms: int | None = None
    max_output_length: int | None = None


@dataclass
class ShellCallData:
    """Normalized shell call data provided to shell executors."""

    call_id: str
    action: ShellActionRequest
    status: Literal["in_progress", "completed"] | None = None
    raw: Any | None = None


@dataclass
class ShellCommandRequest:
    """A request to execute a modern shell call."""

    ctx_wrapper: RunContextWrapper[Any]
    data: ShellCallData


ShellExecutor = Callable[[ShellCommandRequest], MaybeAwaitable[str | ShellResult]]
"""Executes a shell command sequence and returns either text or structured output."""


def _normalize_shell_tool_environment(
    environment: ShellToolEnvironment | None,
) -> ShellToolEnvironment:
    """Normalize shell environment into a predictable mapping shape."""
    if environment is None:
        return {"type": "local"}
    if not isinstance(environment, Mapping):
        raise UserError("ShellTool environment must be a mapping.")

    normalized = dict(environment)
    if "type" not in normalized:
        normalized["type"] = "local"
    return cast(ShellToolEnvironment, normalized)


@dataclass
class ShellTool:
    """Next-generation shell tool. LocalShellTool will be deprecated in favor of this."""

    executor: ShellExecutor | None = None
    name: str = "shell"
    needs_approval: bool | ShellApprovalFunction = False
    """Whether the shell tool needs approval before execution. If True, the run will be interrupted
    and the tool call will need to be approved using RunState.approve() or rejected using
    RunState.reject() before continuing. Can be a bool (always/never needs approval) or a
    function that takes (run_context, action, call_id) and returns whether this specific call
    needs approval.
    """
    on_approval: ShellOnApprovalFunction | None = None
    """Optional handler to auto-approve or reject when approval is required.
    If provided, it will be invoked immediately when an approval is needed.
    """
    environment: ShellToolEnvironment | None = None
    """Execution environment for shell commands.

    If omitted, local mode is used.
    """

    allowed_callers: list[ToolCaller] | None = field(default=None, kw_only=True)
    """Callers that may invoke this tool on OpenAI Responses models."""

    def __post_init__(self) -> None:
        """Validate shell tool configuration and normalize environment fields."""
        self.allowed_callers = _normalize_tool_allowed_callers(
            self.allowed_callers,
            tool_name=self.name,
        )
        normalized_environment = _normalize_shell_tool_environment(self.environment)
        self.environment = normalized_environment

        environment_type = normalized_environment["type"]
        if environment_type == "local":
            if self.executor is None:
                raise UserError("ShellTool with local environment requires an executor.")
            return

        if self.executor is not None:
            raise UserError("ShellTool with hosted environment does not accept an executor.")
        if self.needs_approval is not False or self.on_approval is not None:
            raise UserError(
                "ShellTool with hosted environment does not support needs_approval or on_approval."
            )
        self.needs_approval = False
        self.on_approval = None

    @property
    def type(self) -> str:
        return "shell"


@dataclass
class ApplyPatchTool:
    """Hosted apply_patch tool. Lets the model request file mutations via unified diffs."""

    editor: ApplyPatchEditor
    name: str = "apply_patch"
    needs_approval: bool | ApplyPatchApprovalFunction = False
    """Whether the apply_patch tool needs approval before execution. If True, the run will be
    interrupted and the tool call will need to be approved using RunState.approve() or rejected
    using RunState.reject() before continuing. Can be a bool (always/never needs approval) or a
    function that takes (run_context, operation, call_id) and returns whether this specific call
    needs approval.
    """
    on_approval: ApplyPatchOnApprovalFunction | None = None
    """Optional handler to auto-approve or reject when approval is required.
    If provided, it will be invoked immediately when an approval is needed.
    """

    custom_data_extractor: ApplyPatchToolCustomDataExtractor | None = field(
        default=None,
        kw_only=True,
    )
    """Optional callback that attaches SDK-only custom data to the tool output item."""

    allowed_callers: list[ToolCaller] | None = field(default=None, kw_only=True)
    """Callers that may invoke this tool on OpenAI Responses models."""

    def __post_init__(self) -> None:
        self.allowed_callers = _normalize_tool_allowed_callers(
            self.allowed_callers,
            tool_name=self.name,
        )

    @property
    def type(self) -> str:
        return "apply_patch"


@dataclass
class CustomTool:
    """A Responses custom tool that uses one raw string input instead of JSON arguments."""

    name: str
    description: str
    on_invoke_tool: CustomToolExecutor
    format: object | None = None
    needs_approval: bool | CustomToolApprovalFunction = False
    """Whether the raw custom tool call needs approval before execution."""
    on_approval: CustomToolOnApprovalFunction | None = None
    """Optional handler to auto-approve or reject when approval is required."""
    defer_loading: bool = False
    custom_data_extractor: CustomToolCustomDataExtractor | None = field(
        default=None,
        kw_only=True,
    )
    """Optional callback that attaches SDK-only custom data to the tool output item."""

    allowed_callers: list[ToolCaller] | None = field(default=None, kw_only=True)
    """Callers that may invoke this tool on OpenAI Responses models."""

    tool_config: CustomToolParam = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self.allowed_callers = _normalize_tool_allowed_callers(
            self.allowed_callers,
            tool_name=self.name,
        )
        tool_config: CustomToolParam = {
            "type": "custom",
            "name": self.name,
            "description": self.description,
        }
        if self.format is not None:
            tool_config["format"] = self.format  # type: ignore[typeddict-item]
        if self.defer_loading:
            tool_config["defer_loading"] = True
        if self.allowed_callers is not None:
            tool_config["allowed_callers"] = self.allowed_callers
        self.tool_config = tool_config

    def runtime_needs_approval(self) -> bool | CustomToolApprovalFunction:
        """Return the callable/bool approval setting used by runtime execution."""
        return self.needs_approval

    def runtime_on_approval(self) -> CustomToolOnApprovalFunction | None:
        """Return the approval callback used by runtime execution."""
        return self.on_approval

    @property
    def type(self) -> str:
        return "custom"


@dataclass
class ToolSearchTool:
    """A hosted Responses API tool that lets the model search deferred tools by namespace.

    `execution="client"` is supported for manual Responses orchestration, but the standard
    OpenAI Agents runner does not auto-execute client tool search calls.
    """

    description: str | None = None
    execution: Literal["server", "client"] | None = None
    parameters: object | None = None

    @property
    def name(self) -> str:
        return "tool_search"


@dataclass
class ProgrammaticToolCallingTool:
    """A hosted Responses tool that lets generated JavaScript orchestrate other tools."""

    @property
    def name(self) -> str:
        return "programmatic_tool_calling"


Tool = (
    FunctionTool
    | FileSearchTool
    | WebSearchTool
    | ComputerTool[Any]
    | HostedMCPTool
    | CustomTool
    | ShellTool
    | ApplyPatchTool
    | LocalShellTool
    | ImageGenerationTool
    | CodeInterpreterTool
    | ToolSearchTool
    | ProgrammaticToolCallingTool
)
"""A tool that can be used in an agent."""


def tool_namespace(
    *,
    name: str,
    description: str | None,
    tools: list[FunctionTool],
) -> list[FunctionTool]:
    """Attach namespace metadata to function tools for OpenAI Responses tool search."""
    if not isinstance(name, str) or not name.strip():
        raise UserError("tool_namespace() requires a non-empty namespace name.")
    if not isinstance(description, str) or not description.strip():
        raise UserError("tool_namespace() requires a non-empty description.")
    if any(not isinstance(tool, FunctionTool) for tool in tools):
        raise UserError("tool_namespace() only supports FunctionTool instances.")

    namespace_name = name.strip()
    normalized_description = description.strip()
    namespaced_tools: list[FunctionTool] = []
    for tool in tools:
        validate_function_tool_namespace_shape(tool.name, namespace_name)
        namespaced_tool = copy.copy(tool)
        namespaced_tool._tool_namespace = namespace_name
        namespaced_tool._tool_namespace_description = normalized_description
        namespaced_tools.append(namespaced_tool)
    return namespaced_tools


def get_function_tool_responses_only_features(tool: FunctionTool) -> tuple[str, ...]:
    """Return Responses-only features used by a function tool."""
    features: list[str] = []
    if get_explicit_function_tool_namespace(tool) is not None:
        features.append("tool_namespace()")
    if tool.defer_loading:
        features.append("defer_loading=True")
    if tool.allowed_callers is not None:
        features.append("allowed_callers")
    if tool.output_json_schema is not None:
        features.append("output_json_schema")
    return tuple(features)


def ensure_function_tool_supports_responses_only_features(
    tool: FunctionTool,
    *,
    backend_name: str,
) -> None:
    """Reject Responses-only function-tool features on unsupported backends."""
    unsupported_features = get_function_tool_responses_only_features(tool)
    if not unsupported_features:
        return

    tool_name = tool.qualified_name
    raise UserError(
        "The following function-tool features are only supported with OpenAI Responses "
        f"models: {', '.join(unsupported_features)}. "
        f"Tool `{tool_name}` cannot be used with {backend_name}."
    )


def ensure_tool_choice_supports_backend(
    tool_choice: Literal["auto", "required", "none"] | str | Any | None,
    *,
    backend_name: str,
) -> None:
    """Backend-specific converters should validate reserved tool choices."""
    if tool_choice == "programmatic_tool_calling":
        raise UserError(
            "tool_choice='programmatic_tool_calling' is only supported with OpenAI Responses "
            f"models and cannot be used with {backend_name}."
        )


def is_responses_tool_search_surface(tool: Tool) -> bool:
    """Return True when a tool can be exposed through hosted Responses tool search."""
    if isinstance(tool, FunctionTool):
        return tool.defer_loading or get_explicit_function_tool_namespace(tool) is not None
    if isinstance(tool, HostedMCPTool):
        return bool(tool.tool_config.get("defer_loading"))
    return False


def has_responses_tool_search_surface(tools: list[Tool]) -> bool:
    """Return True when tool search has at least one eligible searchable surface."""
    return any(is_responses_tool_search_surface(tool) for tool in tools)


def is_required_tool_search_surface(tool: Tool) -> bool:
    """Return True when a tool requires ToolSearchTool() to stay reachable."""
    if isinstance(tool, FunctionTool):
        return tool.defer_loading
    if isinstance(tool, HostedMCPTool):
        return bool(tool.tool_config.get("defer_loading"))
    return False


def has_required_tool_search_surface(tools: list[Tool]) -> bool:
    """Return True when any enabled surface requires ToolSearchTool()."""
    return any(is_required_tool_search_surface(tool) for tool in tools)


def validate_responses_tool_search_configuration(
    tools: list[Tool],
    *,
    allow_opaque_search_surface: bool = False,
) -> None:
    """Validate the Responses-only tool_search and defer-loading contract."""
    tool_search_tools = [tool for tool in tools if isinstance(tool, ToolSearchTool)]
    tool_search_count = len(tool_search_tools)
    has_tool_search = tool_search_count > 0
    has_tool_search_surface = has_responses_tool_search_surface(tools)
    has_required_tool_search = has_required_tool_search_surface(tools)

    if tool_search_count > 1:
        raise UserError("Only one ToolSearchTool() is allowed when using OpenAI Responses models.")
    validate_function_tool_lookup_configuration(tools)
    if has_required_tool_search and not has_tool_search:
        raise UserError(
            "Deferred-loading Responses tools require ToolSearchTool() when using OpenAI "
            "Responses models."
        )
    if has_tool_search and not has_tool_search_surface and not allow_opaque_search_surface:
        raise UserError(
            "ToolSearchTool() requires at least one searchable Responses surface: a "
            "tool_namespace(...) function tool, a deferred-loading function tool "
            "(`function_tool(..., defer_loading=True)`), or a deferred-loading hosted MCP "
            "server (`HostedMCPTool(tool_config={..., 'defer_loading': True})`)."
        )


def _get_tool_allowed_callers(tool: Tool) -> list[ToolCaller] | None:
    """Return the caller permissions advertised by a Programmatic Tool Calling eligible tool."""
    if isinstance(tool, FunctionTool | CustomTool | ShellTool | ApplyPatchTool):
        return tool.allowed_callers
    if isinstance(tool, HostedMCPTool | CodeInterpreterTool):
        return tool.tool_config.get("allowed_callers")
    return None


def _get_tool_display_name(tool: Tool) -> str:
    """Return an actionable display name for Programmatic Tool Calling errors."""
    if isinstance(tool, FunctionTool):
        return tool.qualified_name
    if isinstance(tool, HostedMCPTool):
        return f"hosted MCP server `{tool.tool_config.get('server_label', 'unknown')}`"
    return getattr(tool, "name", type(tool).__name__)


def validate_responses_programmatic_tool_calling_configuration(
    tools: list[Tool],
    *,
    tool_choice: Literal["auto", "required", "none"] | str | Any | None = None,
    allow_opaque_tool_search_surface: bool = False,
) -> None:
    """Validate the complete Responses Programmatic Tool Calling configuration."""
    programmatic_tools = [tool for tool in tools if isinstance(tool, ProgrammaticToolCallingTool)]
    if len(programmatic_tools) > 1:
        raise UserError(
            "Only one ProgrammaticToolCallingTool() is allowed when using OpenAI Responses models."
        )

    has_programmatic_tool = bool(programmatic_tools)
    if tool_choice == "programmatic_tool_calling" and not has_programmatic_tool:
        raise UserError(
            "tool_choice='programmatic_tool_calling' requires ProgrammaticToolCallingTool() "
            "when using OpenAI Responses models."
        )

    eligible_tools: list[Tool] = []
    for tool in tools:
        allowed_callers = _get_tool_allowed_callers(tool)
        if allowed_callers is None or "programmatic" not in allowed_callers:
            continue
        eligible_tools.append(tool)
        if "direct" not in allowed_callers and not has_programmatic_tool:
            raise UserError(
                f"Tool `{_get_tool_display_name(tool)}` only allows programmatic callers and "
                "requires ProgrammaticToolCallingTool() when using OpenAI Responses models."
            )

    has_tool_search = any(isinstance(tool, ToolSearchTool) for tool in tools)
    if (
        has_programmatic_tool
        and not eligible_tools
        and not has_tool_search
        and not allow_opaque_tool_search_surface
    ):
        raise UserError(
            "ProgrammaticToolCallingTool() requires at least one tool whose allowed_callers "
            "includes 'programmatic', a ToolSearchTool(), or an opaque prompt-managed tool "
            "surface."
        )


def prune_orphaned_tool_search_tools(tools: list[Tool]) -> list[Tool]:
    """Preserve explicit ToolSearchTool entries until request conversion validates them.

    Whether a tool_search definition is valid can depend on prompt-managed surfaces that are
    only known during request conversion, so pruning here hides misconfiguration instead of
    surfacing a clear error.
    """
    return tools


def _extract_json_decode_error(error: BaseException) -> json.JSONDecodeError | None:
    current: BaseException | None = error
    while current is not None:
        if isinstance(current, json.JSONDecodeError):
            return current
        current = current.__cause__ or current.__context__
    return None


def _extract_tool_argument_json_error(error: Exception) -> json.JSONDecodeError | None:
    if not isinstance(error, ModelBehaviorError):
        return None
    if not str(error).startswith("Invalid JSON input for tool"):
        return None
    return _extract_json_decode_error(error)


def _build_handled_function_tool_error_handler(
    *,
    span_message: str,
    log_label: str,
    span_message_for_json_decode_error: str | None = None,
    include_input_json_in_logs: bool = True,
    include_tool_name_in_log_messages: bool = True,
) -> Callable[[FunctionTool, Exception, str, ToolContext[Any]], None]:
    """Create a consistent handled-error reporter for wrapped FunctionTools."""

    def _on_handled_error(
        function_tool: FunctionTool,
        error: Exception,
        input_json: str,
        context: ToolContext[Any],
    ) -> None:
        trace_include_sensitive_data = (
            context.run_config is None or context.run_config.trace_include_sensitive_data
        ) and resolve_function_tool_failure_error_function(
            function_tool, context
        ) is not default_tool_error_function
        json_decode_error = (
            _extract_tool_argument_json_error(error) if trace_include_sensitive_data else None
        )
        if json_decode_error is not None and span_message_for_json_decode_error is not None:
            resolved_span_message = span_message_for_json_decode_error
            span_error_detail = str(json_decode_error)
        else:
            resolved_span_message = span_message
            span_error_detail = str(error) if trace_include_sensitive_data else ""
        trace_error = get_trace_tool_error(
            trace_include_sensitive_data=trace_include_sensitive_data,
            error_message=span_error_detail,
        )

        _error_tracing.attach_error_to_current_span(
            SpanError(
                message=resolved_span_message,
                data={
                    "tool_name": function_tool.name,
                    "error": trace_error,
                },
            )
        )

        with contextlib.suppress(Exception):
            if _debug.DONT_LOG_TOOL_DATA:
                logger.debug("%s failed", log_label)
                return

            log_prefix = (
                f"{log_label} {function_tool.name}"
                if include_tool_name_in_log_messages
                else log_label
            )
            if include_input_json_in_logs:
                logger.error("%s failed: %s %s", log_prefix, input_json, error, exc_info=error)
            else:
                logger.error("%s failed: %s", log_prefix, error, exc_info=error)

    return _on_handled_error


def _parse_function_tool_json_input(*, tool_name: str, input_json: str) -> dict[str, Any]:
    """Decode raw tool arguments with consistent diagnostics."""
    json_decode_error: Exception | None = None
    try:
        parsed = json.loads(input_json) if input_json else {}
    except Exception as exc:
        json_decode_error = exc

    if json_decode_error is not None:
        base_message = f"Invalid JSON input for tool {tool_name}"
        if _debug.DONT_LOG_TOOL_DATA:
            logger.debug(base_message)
            # Raise outside the ``except`` block so the JSONDecodeError, which
            # carries the raw payload in ``.doc``, is not attached as the
            # ``__context__`` of the redacted ModelBehaviorError.
            error = ModelBehaviorError(base_message)
            _mark_error_data_redacted(error)
            raise error
        detailed_message = f"{base_message}: {input_json}"
        logger.debug(detailed_message)
        raise ModelBehaviorError(detailed_message) from json_decode_error

    if not isinstance(parsed, dict):
        error = ModelBehaviorError(
            f"Invalid JSON input for tool {tool_name}: expected a JSON object"
        )
        if _debug.DONT_LOG_TOOL_DATA:
            _mark_error_data_redacted(error)
        raise error

    return parsed


def _log_function_tool_invocation(*, tool_name: str, input_json: str) -> None:
    """Log the start of a tool invocation with the current redaction policy."""
    if _debug.DONT_LOG_TOOL_DATA:
        logger.debug("Invoking tool %s", tool_name)
    else:
        logger.debug("Invoking tool %s with input %s", tool_name, input_json)


def default_tool_error_function(ctx: RunContextWrapper[Any], error: Exception) -> str:
    """Return a fixed error response without exposing the exception to the model.

    Provide a custom ``failure_error_function`` to return application-approved error details.
    """
    return "An error occurred while running the tool."


_FUNCTION_TOOL_TIMEOUT_BEHAVIORS: tuple[ToolTimeoutBehavior, ...] = (
    "error_as_result",
    "raise_exception",
)


def default_tool_timeout_error_message(*, tool_name: str, timeout_seconds: float) -> str:
    """Build the default message returned to the model when a tool times out."""
    return f"Tool '{tool_name}' timed out after {timeout_seconds:g} seconds."


def set_function_tool_failure_error_function(
    function_tool: FunctionTool,
    failure_error_function: ToolErrorFunction | None | object = _UNSET_FAILURE_ERROR_FUNCTION,
) -> FunctionTool:
    """Store internal failure formatter config for tool wrappers and runtime fallbacks."""
    function_tool._use_default_failure_error_function = (
        failure_error_function is _UNSET_FAILURE_ERROR_FUNCTION
    )
    function_tool._failure_error_function = (
        None
        if failure_error_function is _UNSET_FAILURE_ERROR_FUNCTION
        else cast(ToolErrorFunction | None, failure_error_function)
    )
    return function_tool


def resolve_function_tool_failure_error_function(
    function_tool: FunctionTool,
    context: RunContextWrapper[Any] | None = None,
) -> ToolErrorFunction | None:
    """Return the configured tool failure formatter for runtime-generated error handling."""
    if function_tool._use_default_failure_error_function:
        if function_tool.output_json_schema is not None and _is_programmatic_tool_context(context):
            return None
        return default_tool_error_function
    return function_tool._failure_error_function


_DEFAULT_FAILURE_HANDLED_ATTR = "_function_tool_default_failure_handled"


def _is_programmatic_tool_context(context: RunContextWrapper[Any] | None) -> bool:
    """Return whether a tool context belongs to a hosted program call."""
    if not isinstance(context, ToolContext) or context.tool_call is None:
        return False
    return _is_programmatic_tool_call(context.tool_call)


def _is_programmatic_tool_call(tool_call: Any) -> bool:
    """Return whether a tool call was produced by a hosted program."""
    caller = (
        tool_call.get("caller")
        if isinstance(tool_call, Mapping)
        else getattr(tool_call, "caller", None)
    )
    caller_type = (
        caller.get("type") if isinstance(caller, Mapping) else getattr(caller, "type", None)
    )
    return caller_type == "program"


def _consume_function_tool_default_failure(context: ToolContext[Any]) -> bool:
    """Consume whether the default formatter produced the latest invocation result."""
    was_handled = bool(getattr(context, _DEFAULT_FAILURE_HANDLED_ATTR, False))
    setattr(context, _DEFAULT_FAILURE_HANDLED_ATTR, False)
    return was_handled


class _FunctionToolCancelledError(Exception):
    """Adapter that preserves the public ToolErrorFunction Exception contract on cancellation."""

    cancelled_error: asyncio.CancelledError

    def __init__(self, cancelled_error: asyncio.CancelledError):
        self.cancelled_error = cancelled_error
        message = str(cancelled_error) or "Tool execution cancelled."
        super().__init__(message)


def _coerce_tool_error_for_failure_error_function(error: BaseException) -> Exception:
    """Convert runtime failures into the public Exception contract expected by tool formatters."""
    if isinstance(error, Exception):
        return error
    if isinstance(error, asyncio.CancelledError):
        return _FunctionToolCancelledError(error)
    return Exception(str(error) or error.__class__.__name__)


async def _invoke_tool_error_formatter(
    formatter: ToolErrorFormatter,
    args: ToolErrorFormatterArgs[Any],
    *,
    log_failure: Callable[[Exception], None],
) -> str | None:
    try:
        message = formatter(args)
        return await message if inspect.isawaitable(message) else message
    except Exception as error:
        _reraise_plugin_error(error)
        log_failure(error)
        return None


async def maybe_invoke_function_tool_failure_error_function(
    *,
    function_tool: FunctionTool,
    context: RunContextWrapper[Any],
    error: BaseException,
) -> str | None:
    """Invoke the configured failure formatter, if one exists."""
    _reraise_plugin_error(error)
    if (origin := dispatch_origin(context)) is not None:
        origin.check_failure()
    failure_error_function = resolve_function_tool_failure_error_function(function_tool, context)
    if failure_error_function is None:
        return None

    if function_tool._is_agent_tool and (owner := _current_owner()) is not None:
        await owner.drain_children()
    # A ready tool may fail before its waiter delivers a selected stop.
    if _recovery_stopped():
        return None

    if origin is not None:
        origin.check_recovery()
    if _in_run_scope():
        _detach_data_redacted_error_traceback(error)
    formatter_error = _coerce_tool_error_for_failure_error_function(error)
    result = failure_error_function(context, formatter_error)
    if inspect.isawaitable(result):
        result = await result
    if function_tool._use_default_failure_error_function and isinstance(context, ToolContext):
        setattr(context, _DEFAULT_FAILURE_HANDLED_ATTR, True)
        if (
            isinstance(error, Exception)
            and not isinstance(error, MCPToolCancellationError)
            and context.run_config is not None
            and context.run_config.tool_error_formatter is not None
        ):
            # Keep the default failure policy identity: approving model feedback must not
            # opt the original exception into handled-error traces.
            from .run_config import ToolErrorFormatterArgs

            message = await _invoke_tool_error_formatter(
                context.run_config.tool_error_formatter,
                ToolErrorFormatterArgs(
                    kind="tool_exception",
                    tool_type="function",
                    tool_name=context.qualified_tool_name,
                    call_id=context.tool_call_id,
                    default_message=result,
                    run_context=context,
                    error=error,
                ),
                log_failure=lambda exc: log_tool_action_warning(
                    logger, "Tool error formatter failed", exc
                ),
            )
            if isinstance(message, str):
                return message
            if message is not None:
                logger.warning("Tool error formatter returned a non-string value")
    return result


def _annotation_expr_name(expr: ast.expr) -> str | None:
    """Return the unqualified type name for a string annotation expression node."""
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        return expr.attr
    return None


def _string_annotation_mentions_context_type(annotation: str, *, type_name: str) -> bool:
    """Return True when a string annotation structurally references the given context type."""
    try:
        expression = ast.parse(annotation, mode="eval").body
    except SyntaxError:
        return False

    return _annotation_expr_mentions_context_type(expression, type_name=type_name)


def _annotation_expr_mentions_context_type(expr: ast.expr, *, type_name: str) -> bool:
    """Return True when an annotation expression structurally references the given context type."""
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return _string_annotation_mentions_context_type(expr.value, type_name=type_name)

    if _annotation_expr_name(expr) == type_name:
        return True

    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.BitOr):
        return _annotation_expr_mentions_context_type(
            expr.left, type_name=type_name
        ) or _annotation_expr_mentions_context_type(expr.right, type_name=type_name)

    if isinstance(expr, ast.Subscript):
        wrapper_name = _annotation_expr_name(expr.value)
        args = expr.slice.elts if isinstance(expr.slice, ast.Tuple) else (expr.slice,)

        if wrapper_name == "Annotated":
            return bool(args) and _annotation_expr_mentions_context_type(
                args[0], type_name=type_name
            )

        if wrapper_name in {"Optional", "Union"}:
            return any(
                _annotation_expr_mentions_context_type(arg, type_name=type_name) for arg in args
            )

        return _annotation_expr_mentions_context_type(expr.value, type_name=type_name)

    return False


def _annotation_mentions_context_type(annotation: Any, *, context_type: type[Any]) -> bool:
    """Return True when an annotation structurally references the given context type."""
    if annotation is inspect.Signature.empty:
        return False

    if isinstance(annotation, str):
        return _string_annotation_mentions_context_type(annotation, type_name=context_type.__name__)

    origin = get_origin(annotation)

    if annotation is context_type or origin is context_type:
        return True

    if origin is Annotated:
        args = get_args(annotation)
        return bool(args) and _annotation_mentions_context_type(args[0], context_type=context_type)

    if origin in (Union, UnionType):
        return any(
            _annotation_mentions_context_type(arg, context_type=context_type)
            for arg in get_args(annotation)
        )

    return False


def _get_function_tool_invoke_context(
    function_tool: FunctionTool,
    context: ToolContext[Any],
) -> ToolContext[Any] | RunContextWrapper[Any]:
    """Choose the runtime context object to pass into a function tool wrapper.

    Third-party wrappers may declare a narrower `RunContextWrapper` contract and then serialize
    that object downstream. In those cases, passing the richer `ToolContext` can leak runtime-only
    metadata such as agents or run config into incompatible serializers. When the wrapper
    explicitly declares `RunContextWrapper`, preserve only the base context state.
    """
    try:
        parameters = tuple(inspect.signature(function_tool.on_invoke_tool).parameters.values())
    except (TypeError, ValueError):
        return context

    if not parameters:
        return context

    context_annotation = parameters[0].annotation
    try:
        resolved_annotations = get_type_hints(function_tool.on_invoke_tool, include_extras=True)
    except Exception:
        pass
    else:
        context_annotation = resolved_annotations.get(parameters[0].name, context_annotation)

    if _annotation_mentions_context_type(context_annotation, context_type=ToolContext):
        return context
    if _annotation_mentions_context_type(context_annotation, context_type=RunContextWrapper):
        return context._fork_with_tool_input(context.tool_input)
    return context


async def invoke_function_tool(
    *,
    function_tool: FunctionTool,
    context: ToolContext[Any],
    arguments: str,
) -> Any:
    """Invoke a function tool, enforcing timeout configuration when provided."""
    invocation_result = await _invoke_function_tool_with_metadata(
        function_tool=function_tool,
        context=context,
        arguments=arguments,
    )
    return invocation_result.output


@dataclass(frozen=True)
class _FunctionToolInvocationResult:
    """A function tool result with metadata for SDK-generated error outputs."""

    output: Any
    is_sdk_generated_error: bool = False


async def _invoke_function_tool_with_metadata(
    *,
    function_tool: FunctionTool,
    context: ToolContext[Any],
    arguments: str,
    producer: AbstractContextManager[None] | None = None,
    on_timed_return: Callable[[], None] | None = None,
    on_entry: Callable[[], None] | None = None,
    before_invoke: Callable[[str], None] | None = None,
) -> _FunctionToolInvocationResult:
    """Invoke a function tool and identify default SDK-generated timeout outputs."""
    _consume_function_tool_default_failure(context)
    invoke_context = _get_function_tool_invoke_context(function_tool, context)
    timeout_seconds = function_tool.timeout_seconds

    def invoke() -> Awaitable[Any]:
        invoker = function_tool.on_invoke_tool
        if before_invoke is not None:
            before_invoke(arguments)
        return _invoke_tool_callback(on_entry, invoker, cast(Any, invoke_context), arguments)

    scoped = _in_run_scope()

    async def invoke_scoped() -> Any:
        with producer if producer is not None else nullcontext():
            _raise_if_stopped()
            if function_tool._is_agent_tool:
                result = await _invoke_agent_tool(invoke)
            else:
                result = await invoke()
        # Tell the batch it has a result before yielding to a failing sibling.
        if timeout_seconds is not None and on_timed_return is not None:
            on_timed_return()
        return result

    if timeout_seconds is None:
        output = await (invoke_scoped() if scoped else invoke())
        return _FunctionToolInvocationResult(
            output,
            is_sdk_generated_error=_consume_function_tool_default_failure(context),
        )

    tool_task = (
        _create_callback_task(invoke_scoped()) if scoped else asyncio.ensure_future(invoke())
    )
    try:
        if scoped:
            output = await _await_timed_tool(tool_task, timeout_seconds)
        else:
            output = await asyncio.wait_for(tool_task, timeout=timeout_seconds)
        return _FunctionToolInvocationResult(
            output,
            is_sdk_generated_error=_consume_function_tool_default_failure(context),
        )
    except asyncio.TimeoutError as exc:
        if tool_task.done() and not tool_task.cancelled():
            tool_exception = tool_task.exception()
            if tool_exception is None:
                return _FunctionToolInvocationResult(
                    tool_task.result(),
                    is_sdk_generated_error=_consume_function_tool_default_failure(context),
                )
            raise tool_exception from None

        # The parent can stop while the expired tool finishes releasing its resources.
        _raise_if_stopped()

        timeout_error = ToolTimeoutError(
            tool_name=function_tool.name,
            timeout_seconds=timeout_seconds,
        )
        if function_tool.timeout_behavior == "raise_exception":
            raise timeout_error from exc

        if (origin := dispatch_origin(context)) is not None:
            origin.check_recovery()
        timeout_error_function = function_tool.timeout_error_function
        if timeout_error_function is None:
            return _FunctionToolInvocationResult(
                default_tool_timeout_error_message(
                    tool_name=function_tool.name,
                    timeout_seconds=timeout_seconds,
                ),
                is_sdk_generated_error=True,
            )

        timeout_result = timeout_error_function(context, timeout_error)
        if inspect.isawaitable(timeout_result):
            timeout_result = await timeout_result
        return _FunctionToolInvocationResult(timeout_result)


def _json_schema_is_object(schema: dict[str, Any]) -> bool:
    """Return whether a JSON Schema resolves to an object at its root."""
    current: Any = schema
    seen_refs: set[str] = set()
    while isinstance(current, dict):
        # JSON Schema allows a one-element type array; treat ["object"] like "object" so
        # OpenAPI/MCP-style output schemas match the params and strict-schema paths.
        typ = current.get("type")
        if typ == "object" or typ == ["object"]:
            return True
        ref = current.get("$ref")
        if not isinstance(ref, str) or not ref.startswith("#/") or ref in seen_refs:
            return False
        seen_refs.add(ref)
        current = schema
        for part in ref[2:].split("/"):
            if not isinstance(current, dict):
                return False
            current = current.get(part.replace("~1", "/").replace("~0", "~"))
    return False


def _build_function_tool_output_type(
    output_type: Any,
) -> tuple[dict[str, Any], TypeAdapter[Any]]:
    """Build a strict object schema and runtime adapter for a function output type."""
    try:
        output_type_adapter: TypeAdapter[Any] = TypeAdapter(output_type)
        output_json_schema = output_type_adapter.json_schema(mode="serialization")
        if not _json_schema_is_object(output_json_schema):
            raise UserError("the generated JSON Schema is not an object schema")
        output_json_schema = ensure_strict_json_schema(_copy_json_schema(output_json_schema))
    except Exception as error:
        raise UserError(
            "Function tool output_type must define a strict JSON object schema. "
            "Use a Pydantic model, TypedDict, or dataclass, or provide output_json_schema "
            "directly."
        ) from error
    return output_json_schema, output_type_adapter


def _unwrap_annotated_type(annotation: Any) -> Any:
    """Return the underlying type while ignoring Annotated metadata."""
    while get_origin(annotation) is Annotated:
        args = get_args(annotation)
        if not args:
            break
        annotation = args[0]
    return annotation


def _resolve_function_tool_output(
    *,
    return_annotation: Any,
    allowed_callers: list[ToolCaller] | None,
    output_type: Any | None,
    output_json_schema: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, TypeAdapter[Any] | None]:
    """Resolve explicit or inferred structured output configuration for a function tool."""
    if output_type is not None and output_json_schema is not None:
        raise UserError("output_type and output_json_schema cannot both be provided.")

    if output_type is not None:
        return _build_function_tool_output_type(output_type)

    if output_json_schema is not None:
        return _copy_json_schema(output_json_schema), None

    if allowed_callers is None or "programmatic" not in allowed_callers:
        return None, None

    plain_return_annotation = _unwrap_annotated_type(return_annotation)
    if (
        plain_return_annotation is inspect.Signature.empty
        or plain_return_annotation is Any
        or plain_return_annotation is None
        or plain_return_annotation is str
        or plain_return_annotation is type(None)
    ):
        return None, None

    try:
        return _build_function_tool_output_type(return_annotation)
    except UserError as error:
        raise UserError(
            "A programmatic function tool return annotation must define a strict JSON object "
            "schema. Use a Pydantic model, TypedDict, or dataclass; annotate the return as "
            "str or Any for an untyped result; or provide output_type or output_json_schema."
        ) from error


def _validate_function_tool_output(
    *,
    tool_name: str,
    output: Any,
    output_type_adapter: TypeAdapter[Any] | None,
) -> Any:
    """Validate a typed function output before it reaches hooks or serialization."""
    if output_type_adapter is None:
        return output
    _raise_if_stopped(settling_tool=True)
    base_message = (
        f"Function tool {tool_name} returned an output that does not match its declared output type"
    )
    try:
        return output_type_adapter.validate_python(output)
    except ValidationError as error:
        if not _debug.DONT_LOG_TOOL_DATA:
            raise UserError(f"{base_message}: {error}") from error
    # Tool-data redaction is enabled: the ValidationError repr embeds the raw output value. Drop
    # the payload-bearing ``output`` local and raise outside the ``except`` block so the value
    # cannot be recovered from this frame's traceback locals, and the ValidationError is not
    # attached as the redacted error's ``__cause__``/``__context__`` (mirroring the tool argument
    # validation path above).
    output = None
    output_error = UserError(base_message)
    _mark_error_data_redacted(output_error)
    raise output_error


def _validate_function_tool_callable_annotations(
    signature: inspect.Signature,
    type_hints: dict[str, Any],
) -> None:
    """Reject unsupported callable object annotations before tool invocation."""
    native_self = getattr(typing, "Self", Self)
    native_alias_type = getattr(typing, "TypeAliasType", TypeAliasType)
    alias_types = (TypeAliasType, native_alias_type)
    generic_types = (TypeVar, ParamSpec, ParamSpecArgs, ParamSpecKwargs)

    def contains_specialized_annotation(annotation: Any) -> bool:
        origin = get_origin(annotation)
        if (
            isinstance(annotation, (*generic_types, *alias_types))
            or isinstance(origin, (*generic_types, *alias_types))
            or annotation in (Self, native_self)
        ):
            return True
        return any(contains_specialized_annotation(arg) for arg in get_args(annotation))

    contract_annotations = [
        type_hints.get(name, parameter.annotation)
        for name, parameter in signature.parameters.items()
    ]
    contract_annotations.append(type_hints.get("return", signature.return_annotation))
    if any(
        annotation is not inspect.Signature.empty and contains_specialized_annotation(annotation)
        for annotation in contract_annotations
    ):
        raise UserError(
            "Unsupported generic or aliased callable object annotations: use an explicit wrapper "
            "function with concrete parameter and return annotations."
        )

    for index, (name, parameter) in enumerate(signature.parameters.items()):
        annotation = type_hints.get(name, parameter.annotation)
        if annotation is inspect.Signature.empty:
            continue
        plain_annotation = _unwrap_annotated_type(annotation)
        origin = get_origin(plain_annotation) or plain_annotation
        if origin is not RunContextWrapper and origin is not ToolContext:
            continue
        if index == 0 and parameter.kind in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
        ):
            continue
        raise UserError(
            "Unsupported callable object context parameter: RunContextWrapper or ToolContext "
            "must be the first positional parameter. Use an explicit wrapper function."
        )


def _normalize_function_tool_callable(
    func: ToolFunction[...],
    docstring_style: DocstringStyle | None,
    name_override: str | None,
    use_docstring_info: bool,
) -> tuple[ToolFunction[...], str | None]:
    """Adapt one plain callable instance to the existing function-tool pipeline."""
    if isinstance(func, functools.partial):
        raise UserError(
            "Unsupported callable object: function_tool does not infer functools.partial "
            "contracts. Use an explicit wrapper function."
        )
    if inspect.isroutine(func) or inspect.isclass(func):
        return func, None

    try:
        instance_vars = vars(func)
    except TypeError:
        instance_vars = {}
    missing = object()
    if (
        inspect.getattr_static(func, "__wrapped__", missing) is not missing
        or inspect.getattr_static(func, "__signature__", missing) is not missing
        or "__annotations__" in instance_vars
        or "__annotate__" in instance_vars
    ):
        raise UserError(
            "Unsupported callable wrapper: function_tool only infers plain callable instances. "
            "Use an explicit wrapper function."
        )

    call_owner = next(
        (owner for owner in type(func).__mro__ if "__call__" in owner.__dict__),
        None,
    )
    if call_owner is None:
        raise UserError("Unsupported callable object: no inspectable __call__ method was found.")
    call_descriptor = call_owner.__dict__["__call__"]
    if getattr(call_owner, "__type_params__", ()) or getattr(call_owner, "__parameters__", ()):
        raise UserError(
            "Unsupported generic callable object: use an explicit wrapper function with concrete "
            "parameter and return annotations."
        )
    if (
        not isinstance(call_descriptor, FunctionType)
        or hasattr(call_descriptor, "__wrapped__")
        or hasattr(call_descriptor, "__signature__")
    ):
        raise UserError(
            "Unsupported callable object: function_tool supports instances with a plain "
            "__call__ method. Use an explicit wrapper function for partials, decorated methods, "
            "built-in callables, or custom descriptors."
        )

    call_method = cast(Callable[..., Any], call_descriptor.__get__(func, type(func)))
    signature = inspect.signature(call_method)
    globalns = dict(getattr(call_method, "__globals__", {}))
    localns = dict(vars(call_owner))
    localns[call_owner.__name__] = call_owner
    try:
        type_hints = get_type_hints(
            call_method,
            globalns=globalns,
            localns=localns,
            include_extras=True,
        )
    except (NameError, TypeError) as error:
        raise UserError(
            "Unsupported callable object annotations: use an explicit wrapper function with "
            "annotations resolvable from its module."
        ) from error

    _validate_function_tool_callable_annotations(signature, type_hints)

    if inspect.iscoroutinefunction(call_method):

        async def async_adapter(*args: Any, **kwargs: Any) -> Any:
            return await call_method(*args, **kwargs)

        adapter: Callable[..., Any] = async_adapter
    else:

        def sync_adapter(*args: Any, **kwargs: Any) -> Any:
            return call_method(*args, **kwargs)

        adapter = sync_adapter

    adapter_metadata = cast(Any, adapter)
    fallback_name = type(func).__name__
    adapter_metadata.__name__ = (
        fallback_name if name_override else validate_function_tool_fallback_name(fallback_name)
    )
    adapter_metadata.__annotations__ = {
        name: annotation
        for name, annotation in type_hints.items()
        if name == "return" or name in signature.parameters
    }
    adapter_metadata.__signature__ = signature
    if not use_docstring_info:
        adapter_metadata.__doc__ = None
        class_description = None
    else:
        class_doc = inspect.getdoc(type(func))
        call_doc = inspect.cleandoc(call_descriptor.__doc__) if call_descriptor.__doc__ else None
        adapter_metadata.__doc__ = call_doc or class_doc
        class_description = (
            generate_func_documentation(type(func), docstring_style).description
            if class_doc and call_doc
            else None
        )
    return cast("ToolFunction[...]", adapter), class_description


@overload
def function_tool(
    func: ToolFunction[...],
    *,
    name_override: str | None = None,
    description_override: str | None = None,
    docstring_style: DocstringStyle | None = None,
    use_docstring_info: bool = True,
    failure_error_function: ToolErrorFunction | None = None,
    strict_mode: bool = True,
    is_enabled: bool | Callable[[RunContextWrapper[Any], AgentBase], MaybeAwaitable[bool]] = True,
    needs_approval: bool
    | Callable[[RunContextWrapper[Any], dict[str, Any], str], Awaitable[bool]] = False,
    tool_input_guardrails: list[ToolInputGuardrail[Any]] | None = None,
    tool_output_guardrails: list[ToolOutputGuardrail[Any]] | None = None,
    timeout: float | None = None,
    timeout_behavior: ToolTimeoutBehavior = "error_as_result",
    timeout_error_function: ToolErrorFunction | None = None,
    defer_loading: bool = False,
    custom_data_extractor: FunctionToolCustomDataExtractor | None = None,
    allowed_callers: list[ToolCaller] | None = None,
    output_type: Any | None = None,
    output_json_schema: dict[str, Any] | None = None,
) -> FunctionTool:
    """Overload for usage as @function_tool (no parentheses)."""
    ...


@overload
def function_tool(
    *,
    name_override: str | None = None,
    description_override: str | None = None,
    docstring_style: DocstringStyle | None = None,
    use_docstring_info: bool = True,
    failure_error_function: ToolErrorFunction | None = None,
    strict_mode: bool = True,
    is_enabled: bool | Callable[[RunContextWrapper[Any], AgentBase], MaybeAwaitable[bool]] = True,
    needs_approval: bool
    | Callable[[RunContextWrapper[Any], dict[str, Any], str], Awaitable[bool]] = False,
    tool_input_guardrails: list[ToolInputGuardrail[Any]] | None = None,
    tool_output_guardrails: list[ToolOutputGuardrail[Any]] | None = None,
    timeout: float | None = None,
    timeout_behavior: ToolTimeoutBehavior = "error_as_result",
    timeout_error_function: ToolErrorFunction | None = None,
    defer_loading: bool = False,
    custom_data_extractor: FunctionToolCustomDataExtractor | None = None,
    allowed_callers: list[ToolCaller] | None = None,
    output_type: Any | None = None,
    output_json_schema: dict[str, Any] | None = None,
) -> Callable[[ToolFunction[...]], FunctionTool]:
    """Overload for usage as @function_tool(...)."""
    ...


def function_tool(
    func: ToolFunction[...] | None = None,
    *,
    name_override: str | None = None,
    description_override: str | None = None,
    docstring_style: DocstringStyle | None = None,
    use_docstring_info: bool = True,
    failure_error_function: ToolErrorFunction | None | object = _UNSET_FAILURE_ERROR_FUNCTION,
    strict_mode: bool = True,
    is_enabled: bool | Callable[[RunContextWrapper[Any], AgentBase], MaybeAwaitable[bool]] = True,
    needs_approval: bool
    | Callable[[RunContextWrapper[Any], dict[str, Any], str], Awaitable[bool]] = False,
    tool_input_guardrails: list[ToolInputGuardrail[Any]] | None = None,
    tool_output_guardrails: list[ToolOutputGuardrail[Any]] | None = None,
    timeout: float | None = None,
    timeout_behavior: ToolTimeoutBehavior = "error_as_result",
    timeout_error_function: ToolErrorFunction | None = None,
    defer_loading: bool = False,
    custom_data_extractor: FunctionToolCustomDataExtractor | None = None,
    allowed_callers: list[ToolCaller] | None = None,
    output_type: Any | None = None,
    output_json_schema: dict[str, Any] | None = None,
) -> FunctionTool | Callable[[ToolFunction[...]], FunctionTool]:
    """
    Decorator to create a FunctionTool from a function. By default, we will:
    1. Parse the function signature to create a JSON schema for the tool's parameters.
    2. Use the function's docstring to populate the tool's description.
    3. Use the function's docstring to populate argument descriptions.
    The docstring style is detected automatically, but you can override it.

    If the function takes a `RunContextWrapper` as the first argument, it *must* match the
    context type of the agent that uses the tool.

    Args:
        func: The function to wrap.
        name_override: If provided, use this name for the tool instead of the function's name.
        description_override: If provided, use this description for the tool instead of the
            function's docstring.
        docstring_style: If provided, use this style for the tool's docstring. If not provided,
            we will attempt to auto-detect the style.
        use_docstring_info: If True, use the function's docstring to populate the tool's
            description and argument descriptions.
        failure_error_function: If provided, use this function to generate an error message when
            the tool call fails. The error message is sent to the LLM. If you pass None, then no
            error message will be sent and instead an Exception will be raised.
        strict_mode: Whether to enable strict mode for the tool's JSON schema. We *strongly*
            recommend setting this to True, as it increases the likelihood of correct JSON input.
            If False, it allows non-strict JSON schemas. For example, if a parameter has a default
            value, it will be optional, additional properties are allowed, etc. See here for more:
            https://platform.openai.com/docs/guides/structured-outputs?api-mode=responses#supported-schemas
        is_enabled: Whether the tool is enabled. Can be a bool or a callable that takes the run
            context and agent and returns whether the tool is enabled. Disabled tools are hidden
            from the LLM at runtime.
        needs_approval: Whether the tool needs approval before execution. If True, the run will
            be interrupted and the tool call will need to be approved using RunState.approve() or
            rejected using RunState.reject() before continuing. Can be a bool (always/never needs
            approval) or a function that takes (run_context, tool_parameters, call_id) and returns
            whether this specific call needs approval.
        tool_input_guardrails: Optional list of guardrails to run before invoking the tool.
        tool_output_guardrails: Optional list of guardrails to run after the tool returns.
        timeout: Optional timeout in seconds for each tool call.
        timeout_behavior: Timeout handling mode. "error_as_result" returns a model-visible message,
            while "raise_exception" raises ToolTimeoutError and fails the run.
        timeout_error_function: Optional formatter used for timeout messages when
            timeout_behavior="error_as_result".
        defer_loading: Whether to hide this tool definition until Responses API tool search
            explicitly loads it.
        custom_data_extractor: Optional callback that returns SDK-only custom data to attach to
            the emitted ``ToolCallOutputItem``. The returned mapping is not sent to the model.
        allowed_callers: Callers that may invoke the tool on OpenAI Responses models. Include
            ``"programmatic"`` to allow generated programs to call it.
        output_type: Optional Python output type used to generate and validate a strict output
            schema. For programmatic tools this is inferred from a structured return annotation
            when omitted. Use this override when the callable has no usable return annotation.
        output_json_schema: Optional JSON Schema describing the tool's output for programmatic
            callers. This low-level escape hatch is mutually exclusive with ``output_type``.
    """

    def _create_function_tool(the_func: ToolFunction[...]) -> FunctionTool:
        original_callable = the_func
        the_func, callable_description = _normalize_function_tool_callable(
            the_func,
            docstring_style,
            name_override,
            use_docstring_info,
        )
        is_sync_function_tool = not inspect.iscoroutinefunction(the_func)
        schema = _build_function_schema(
            func=the_func,
            name_override=name_override,
            description_override=description_override
            or (callable_description if use_docstring_info else None),
            docstring_style=docstring_style,
            use_docstring_info=use_docstring_info,
            strict_json_schema=strict_mode,
            validators={
                "_prepare_strict_json_values": model_validator(mode="before")(
                    _prepare_strict_json_values
                )
            },
        )
        resolved_output_json_schema, output_type_adapter = _resolve_function_tool_output(
            return_annotation=schema.return_annotation,
            allowed_callers=allowed_callers,
            output_type=output_type,
            output_json_schema=output_json_schema,
        )

        def _prepare_arguments(
            input: str, tool_name: str, *, inspect_approval: bool = False
        ) -> PreparedFunctionArguments:
            json_data = _parse_function_tool_json_input(tool_name=tool_name, input_json=input)
            # Keep mutable policy input separate from prepared execution values.
            validation_input = copy.deepcopy(json_data) if inspect_approval else json_data
            base_message = f"Invalid JSON input for tool {tool_name}"
            validation_failed = False
            try:
                parsed = (
                    schema.params_pydantic_model(**validation_input)
                    if validation_input
                    else schema.params_pydantic_model()
                )
            except ValidationError as e:
                if not _debug.DONT_LOG_TOOL_DATA:
                    raise ModelBehaviorError(f"{base_message}: {e}") from e
                validation_failed = True

            if validation_failed:
                error = ModelBehaviorError(base_message)
                _mark_error_data_redacted(error)
                raise error

            args, kwargs_dict = schema.to_call_args(parsed)
            return PreparedFunctionArguments(
                owner=_prepare_arguments,
                arguments=input,
                args=args,
                kwargs=kwargs_dict,
                unchanged=inspect_approval and arguments_unchanged(parsed, json_data),
            )

        async def _on_invoke_tool_impl(
            ctx: ToolContext[Any],
            input: str,
            grant: _GrantedInvocation | None = None,
        ) -> Any:
            # Consume the SDK's prepared arguments once. Keep the supplier's
            # view of the call, including any tool input it set for this visit.
            issued = ctx
            wrappers = None
            if grant is not None:
                issued, wrappers = grant
                if not isinstance(ctx, ToolContext):
                    ctx = ToolContext.from_agent_context(
                        ctx,
                        issued.tool_call_id,
                        tool_call=issued.tool_call,
                        tool_namespace=issued.tool_namespace,
                        agent=issued.agent,
                        run_config=issued.run_config,
                    )
            tool_name = ctx.tool_name
            prepared = issued._function_tool_arguments
            issued._function_tool_arguments = None
            if prepared is None:
                prepared = _prepare_arguments(input, tool_name)
            elif prepared.owner is not _prepare_arguments or prepared.arguments != input:
                raise UserError("Prepared function arguments do not match this invocation.")
            _log_function_tool_invocation(tool_name=tool_name, input_json=input)
            args, kwargs_dict = prepared.args, prepared.kwargs

            if not _debug.DONT_LOG_TOOL_DATA:
                logger.debug("Tool call args: %s, kwargs: %s", args, kwargs_dict)

            if wrappers is not None:
                handler_args = [ctx, *args] if schema.takes_context else args
                body = functools.partial(the_func, *handler_args, **kwargs_dict)
                result = await wrappers.invoke(input, body, sync=is_sync_function_tool)
            elif not is_sync_function_tool:
                if schema.takes_context:
                    result = await the_func(ctx, *args, **kwargs_dict)
                else:
                    result = await the_func(*args, **kwargs_dict)
            else:
                if schema.takes_context:
                    result = await run_sync_tool(the_func, ctx, *args, **kwargs_dict)
                else:
                    result = await run_sync_tool(the_func, *args, **kwargs_dict)

            _require_tool_output()
            try:
                result = _validate_function_tool_output(
                    tool_name=tool_name,
                    output=result,
                    output_type_adapter=output_type_adapter,
                )
            except UserError:
                # Output validation failed. Drop the payload-bearing local so a redacted error
                # cannot leak the raw output through this frame's traceback locals.
                result = None
                raise

            if _debug.DONT_LOG_TOOL_DATA:
                logger.debug("Tool %s completed.", tool_name)
            else:
                logger.debug("Tool %s returned %s", tool_name, result)

            return result

        def _prepare_for_approval(input: str, tool_name: str) -> PreparedFunctionArguments:
            if not can_prepare_without_user_code(schema.params_pydantic_model):
                return PreparedFunctionArguments(
                    owner=_prepare_arguments, arguments=input, args=[], kwargs={}
                )
            try:
                return _prepare_arguments(input, tool_name, inspect_approval=True)
            except Exception:
                # Failed inspection cannot authorize the invocation's error handler.
                # Revalidate through the ordinary invocation path after approval.
                return PreparedFunctionArguments(
                    owner=_prepare_arguments, arguments=input, args=[], kwargs={}
                )

        cast(Any, _on_invoke_tool_impl).__agents_prepare_arguments__ = _prepare_for_approval
        setattr(
            _on_invoke_tool_impl,
            _FUNCTION_TOOL_WRAPPED_CALLABLE_MARKER,
            original_callable,
        )
        function_tool = _build_wrapped_function_tool(
            name=schema.name,
            description=schema.description or "",
            params_json_schema=schema.params_json_schema,
            invoke_tool_impl=_on_invoke_tool_impl,
            on_handled_error=_build_handled_function_tool_error_handler(
                span_message="Error running tool (non-fatal)",
                span_message_for_json_decode_error="Error running tool",
                log_label="Tool",
            ),
            failure_error_function=failure_error_function,
            strict_json_schema=strict_mode,
            is_enabled=is_enabled,
            needs_approval=needs_approval,
            tool_input_guardrails=tool_input_guardrails,
            tool_output_guardrails=tool_output_guardrails,
            timeout_seconds=timeout,
            timeout_behavior=timeout_behavior,
            timeout_error_function=timeout_error_function,
            defer_loading=defer_loading,
            custom_data_extractor=custom_data_extractor,
            allowed_callers=allowed_callers,
            output_json_schema=resolved_output_json_schema,
            output_type_adapter=output_type_adapter,
            sync_invoker=is_sync_function_tool,
        )
        return function_tool

    # If func is actually a callable, we were used as @function_tool with no parentheses
    if callable(func):
        return _create_function_tool(func)

    # Otherwise, we were used as @function_tool(...), so return a decorator
    def decorator(real_func: ToolFunction[...]) -> FunctionTool:
        return _create_function_tool(real_func)

    return decorator


# --------------------------
# Private helpers
# --------------------------


def _normalize_tool_allowed_callers(
    allowed_callers: Any,
    *,
    tool_name: str,
) -> list[ToolCaller] | None:
    """Validate and copy the caller permission list for an eligible Responses tool."""
    if allowed_callers is None:
        return None
    if not isinstance(allowed_callers, list) or not allowed_callers:
        raise UserError(
            f"Tool `{tool_name}` allowed_callers must be a non-empty list containing "
            "'direct', 'programmatic', or both."
        )

    normalized: list[ToolCaller] = []
    for caller in allowed_callers:
        if caller not in _TOOL_CALLERS:
            raise UserError(
                f"Tool `{tool_name}` allowed_callers contains unsupported caller {caller!r}. "
                "Expected 'direct' or 'programmatic'."
            )
        normalized_caller = cast(ToolCaller, caller)
        if normalized_caller in normalized:
            raise UserError(
                f"Tool `{tool_name}` allowed_callers contains duplicate caller "
                f"{normalized_caller!r}."
            )
        normalized.append(normalized_caller)
    return normalized


def _normalize_function_tool_output_json_schema(
    output_json_schema: dict[str, Any],
) -> dict[str, Any]:
    """Copy and normalize a declared function output schema as a strict object schema."""
    if not isinstance(output_json_schema, dict) or not _json_schema_is_object(output_json_schema):
        raise UserError("Function tool output_json_schema must define a JSON object schema.")
    copied_schema = _copy_json_schema(output_json_schema)
    try:
        return ensure_strict_json_schema(copied_schema)
    except Exception as error:
        raise UserError(
            "Function tool output_json_schema must define a strict JSON object schema."
        ) from error


def _is_computer_provider(candidate: object) -> bool:
    if isinstance(candidate, ComputerProvider):
        return True
    if isinstance(candidate, Computer | AsyncComputer):
        # A resolved computer instance is never a provider, even if a subclass
        # happens to expose a callable `create` attribute.
        return False
    return hasattr(candidate, "create") and callable(candidate.create)


def _validate_function_tool_timeout_config(tool: FunctionTool) -> None:
    timeout_seconds = tool.timeout_seconds
    if timeout_seconds is not None:
        if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, int | float):
            raise TypeError(
                "FunctionTool timeout_seconds must be a positive number in seconds or None."
            )
        timeout_seconds = float(timeout_seconds)
        if not math.isfinite(timeout_seconds):
            raise ValueError("FunctionTool timeout_seconds must be a finite number.")
        if timeout_seconds <= 0:
            raise ValueError("FunctionTool timeout_seconds must be greater than 0.")
        if getattr(tool.on_invoke_tool, _SYNC_FUNCTION_TOOL_MARKER, False):
            raise ValueError(
                "FunctionTool timeout_seconds is only supported for async @function_tool handlers."
            )
        tool.timeout_seconds = timeout_seconds

    if tool.timeout_behavior not in _FUNCTION_TOOL_TIMEOUT_BEHAVIORS:
        raise ValueError(
            "FunctionTool timeout_behavior must be one of: "
            + ", ".join(_FUNCTION_TOOL_TIMEOUT_BEHAVIORS)
        )

    if tool.timeout_error_function is not None and not callable(tool.timeout_error_function):
        raise TypeError("FunctionTool timeout_error_function must be callable or None.")


def _store_computer_initializer(tool: ComputerTool[Any]) -> None:
    config = tool.computer
    if callable(config) or _is_computer_provider(config):
        _computer_initializer_map[tool] = config


def _get_computer_initializer(tool: ComputerTool[Any]) -> ComputerConfig | None:
    if tool in _computer_initializer_map:
        return _computer_initializer_map[tool]

    if callable(tool.computer) or _is_computer_provider(tool.computer):
        return tool.computer

    return None


def _computer_tool_uses_run_scoped_initializer(tool: ComputerTool[Any]) -> bool:
    """Return whether the tool creates a computer for each run context."""
    return _get_computer_initializer(tool) is not None
