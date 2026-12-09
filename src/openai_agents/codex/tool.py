import inspect
import math
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING, Annotated, Any, Literal, TypeAlias, cast, get_type_hints, overload

import docstring_parser
from pydantic import Field, TypeAdapter, ValidationError
from pydantic.fields import FieldInfo
from typing_extensions import TypeAliasType, TypedDict

from openai_agents.codex._threads import run_sync

if TYPE_CHECKING:
    from openai_agents.classic.tool_guardrails import ToolGuardrailFunctionOutput

InputTransform: TypeAlias = Callable[[dict[str, Any]], dict[str, Any] | Awaitable[dict[str, Any]]]
OutputTransform: TypeAlias = Callable[[str], str | Awaitable[str]]
_GuardrailDecision = TypeAliasType(
    "_GuardrailDecision", "ToolGuardrailFunctionOutput | Awaitable[ToolGuardrailFunctionOutput]"
)
InputGuardrail: TypeAlias = Callable[[dict[str, Any]], _GuardrailDecision]
OutputGuardrail: TypeAlias = Callable[[str], _GuardrailDecision]


class _MCPReviewRevoked(Exception):
    """A correction stopped an approved MCP call before the transport sent it."""


class _InvalidToolArguments(Exception):
    """A decorated model invocation failed argument validation before dispatch."""


_BeforeCall: TypeAlias = Callable[[dict[str, Any]], Awaitable[None]]


@dataclass(frozen=True)
class _FunctionHandler:
    handler: Callable[[dict[str, Any]], Awaitable[str]]
    invoke: Callable[
        [dict[str, Any], Callable[[], None] | None, bool, _BeforeCall | None], Awaitable[str]
    ]


@dataclass(kw_only=True)
class FunctionTool:
    """Declaration of a function the model can ask the application to call."""

    name: str
    description: str
    parameters: dict[str, Any]
    """JSON Schema describing the function's arguments."""

    handler: Callable[[dict[str, Any]], str | Awaitable[str]] | None = None
    """Callback invoked on the calling event loop.

    Receives decoded arguments and returns text or an awaitable.
    Use @function_tool or asyncio.to_thread for blocking work.
    """

    needs_approval: bool = False
    """Ask the agent's approval handler before each invocation."""

    type: Literal["function"] = field(default="function", init=False)

    input_transform: InputTransform | None = None
    """Replace decoded arguments before approval and execution.

    Raising stops the turn with ToolError.
    To skip one call with feedback, use an input_guardrail.
    """

    output_transform: OutputTransform | None = None
    """Replace the handler's text before returning it to the engine.

    Raising stops the turn with ToolError. The handler has already run.
    """

    input_guardrail: InputGuardrail | None = None
    """Check a copy of the transformed arguments after approval, just before dispatch."""

    output_guardrail: OutputGuardrail | None = None
    """Check the transformed result before the engine sees it. Effects cannot be undone."""

    policy_timeout: float | None = None
    """Seconds for input checks and approval, and separately for output checks.

    Transforms and guardrails default to 30 seconds. A finite timeout also bounds
    approval when the tool has no other policies.
    Callbacks must not perform protected effects: timeouts discard late results
    but cannot stop synchronous threads or cancellation-resistant application code.
    Tool and turn policies share 32 concurrent evaluations and 32 synchronous
    workers per process. See `approval_revision` for the separate approval limits.
    A timed-out task or thread keeps its slot until it exits. If a required
    slot is unavailable, the check fails before dispatch.
    This policy does not redact native call history or model events.
    """

    defer_loading: bool = False
    """Omit the function definition from the initial model context.

    In Code Mode, the model can still find the function in ``ALL_TOOLS`` and call it.
    Only defer a function if the model has a way to discover it. Codex does not
    automatically show the definition when discovery is unavailable.
    """

    approval_revision: str | None = None
    """Non-secret version of an operation that can resume a pending approval.

    Set with needs_approval=True and SQLite turn checkpoints. Change it when
    the implementation, destination/account or policy semantics change. Resume
    requires the same declaration and revision plus a fresh app decision.
    Checkpointed approval handlers share a separate limit of 32 evaluations
    and 32 synchronous workers per process, including after a restart.
    When those slots are full, you can still deny a pending call.
    Return plain JSON values from the input transform if a later worker must
    be able to approve the call. If conversion changes a Python type, a later
    worker can only deny the call with `storage.deny_approval()`.
    """

    direct_only: bool = False
    """Allow direct model calls while excluding this function from Code Mode.

    Code Mode exposes this function in the ``direct_tools`` namespace. Its
    public name, handler, approvals and guardrails stay the same. This option
    cannot be combined with ``defer_loading=True``. In global direct mode,
    the function retains the ordinary function namespace.
    """

    def __post_init__(self) -> None:
        if self.direct_only and self.defer_loading:
            raise ValueError("direct_only cannot be combined with defer_loading")
        if self.approval_revision is not None and (
            not isinstance(self.approval_revision, str)
            or not self.approval_revision.strip()
            or not self.needs_approval
        ):
            raise ValueError("approval_revision requires nonblank text and needs_approval=True")
        if self.policy_timeout is not None and (
            not math.isfinite(self.policy_timeout) or self.policy_timeout <= 0
        ):
            raise ValueError("policy_timeout must be finite and greater than zero")

    @property
    def _has_policy(self) -> bool:
        return (
            self.input_transform is not None
            or self.output_transform is not None
            or self.input_guardrail is not None
            or self.output_guardrail is not None
            or self.policy_timeout is not None
        )

    def _mcp_review(self, guardian: bool) -> "_MCPHandler | None":
        binding = getattr(self.handler, "__self__", None)
        if isinstance(binding, _MCPHandler) and (
            binding.guardian is True or (guardian and binding.guardian is None)
        ):
            return binding
        return None

    def _handler_for_call(
        self,
        check: Callable[[], None] | None,
        *,
        recover_argument_errors: bool = False,
        before_call: _BeforeCall | None = None,
    ) -> Callable[[dict[str, Any]], str | Awaitable[str]]:
        """Bind this call's check without deciding where to schedule the handler."""
        handler = self.handler
        assert handler is not None
        binding = self._decorated_handler()
        if binding is not None:

            async def decorated(arguments: dict[str, Any]) -> str:
                return await binding.invoke(arguments, check, recover_argument_errors, before_call)

            return decorated
        if check is not None and (mcp := self._mcp_review(True)) is not None:
            # A serialized MCP transport can wait again after the Python handler starts.
            handler = partial(mcp.call, check=check)
        if before_call is not None:

            async def observed(arguments: dict[str, Any]) -> str:
                await before_call(arguments)
                if check is not None:
                    check()
                value = handler(arguments)
                return await value if inspect.isawaitable(value) else value

            return observed
        if check is None or inspect.iscoroutinefunction(handler):
            # The caller has already checked authority on the event loop.
            return handler

        def guarded(arguments: dict[str, Any]) -> str | Awaitable[str]:
            check()
            return handler(arguments)

        return guarded

    def _decorated_handler(self) -> _FunctionHandler | None:
        binding = getattr(self.handler, "_invoke_with_check", None)
        if isinstance(binding, _FunctionHandler) and binding.handler is self.handler:
            return binding
        return None


def _with_numeric_tuple_items(schema: dict[str, Any]) -> dict[str, Any]:
    """Give fixed numeric tuples an item type the native tool schema can represent."""
    schema = schema.copy()
    for key in ("properties", "$defs"):
        if isinstance(fields := schema.get(key), dict):
            schema[key] = {
                k: _with_numeric_tuple_items(v) if isinstance(v, dict) else v
                for k, v in fields.items()
            }
    for key in ("items", "additionalProperties"):
        if isinstance(child := schema.get(key), dict):
            schema[key] = _with_numeric_tuple_items(child)
    for key in ("anyOf", "oneOf", "allOf"):
        if isinstance(branches := schema.get(key), list):
            schema[key] = [
                _with_numeric_tuple_items(v) if isinstance(v, dict) else v for v in branches
            ]

    # The native schema defaults missing items to strings. Plain numbers replace
    # that type without growing the Code Mode signature or expanding references.
    prefix = schema.get("prefixItems")
    if (
        schema.get("type") == "array"
        and isinstance(prefix, list)
        and prefix
        and "items" not in schema
        and schema.get("minItems") == schema.get("maxItems") == len(prefix)
    ):
        for kind in ("integer", "number"):
            if all(isinstance(item, dict) and item.get("type") == kind for item in prefix):
                del schema["prefixItems"]
                schema["items"] = {"type": kind}
                break
    return schema


@dataclass(frozen=True, kw_only=True)
class _MCPHandler:
    """Keep discovery metadata and dispatch together, out of portable settings."""

    server: str
    tool: str
    description: str
    guardian: bool | None
    check_connection: Callable[[], None]
    validate: Callable[[dict[str, Any]], None]
    invoke: Callable[[dict[str, Any], Callable[[], None]], Awaitable[str]]

    async def call(
        self, arguments: dict[str, Any], *, check: Callable[[], None] | None = None
    ) -> str:
        self.validate(arguments)

        def dispatch_check() -> None:
            self.check_connection()
            if check is not None:
                check()

        return await self.invoke(arguments, dispatch_check)


class _MCPResultTool(FunctionTool):
    """A live MCP binding whose JSON result is an object in Code Mode."""


@dataclass(kw_only=True)
class WebSearchTool:
    """Declaration of the built-in web search tool."""

    type: Literal["web_search"] = field(default="web_search", init=False)


Tool: TypeAlias = FunctionTool | WebSearchTool

_Function: TypeAlias = Callable[..., Any]
_result_adapter: TypeAdapter[Any] = TypeAdapter(Any)


@overload
def function_tool(
    func: _Function,
    *,
    name_override: str | None = None,
    description_override: str | None = None,
    needs_approval: bool = False,
    input_transform: InputTransform | None = None,
    output_transform: OutputTransform | None = None,
    input_guardrail: InputGuardrail | None = None,
    output_guardrail: OutputGuardrail | None = None,
    policy_timeout: float | None = None,
    defer_loading: bool = False,
    approval_revision: str | None = None,
    direct_only: bool = False,
) -> FunctionTool: ...


@overload
def function_tool(
    *,
    name_override: str | None = None,
    description_override: str | None = None,
    needs_approval: bool = False,
    input_transform: InputTransform | None = None,
    output_transform: OutputTransform | None = None,
    input_guardrail: InputGuardrail | None = None,
    output_guardrail: OutputGuardrail | None = None,
    policy_timeout: float | None = None,
    defer_loading: bool = False,
    approval_revision: str | None = None,
    direct_only: bool = False,
) -> Callable[[_Function], FunctionTool]: ...


def function_tool(
    func: _Function | None = None,
    *,
    name_override: str | None = None,
    description_override: str | None = None,
    needs_approval: bool = False,
    input_transform: InputTransform | None = None,
    output_transform: OutputTransform | None = None,
    input_guardrail: InputGuardrail | None = None,
    output_guardrail: OutputGuardrail | None = None,
    policy_timeout: float | None = None,
    defer_loading: bool = False,
    approval_revision: str | None = None,
    direct_only: bool = False,
) -> FunctionTool | Callable[[_Function], FunctionTool]:
    """Turn a sync or async function into a tool using its signature and docstring.

    Guardrails can be synchronous or asynchronous. Return ``allow()`` to proceed,
    ``reject_content(message)`` to send feedback in place of the result, or
    ``raise_exception()`` to stop the turn with ``ToolError``. The input check runs
    after any required approval and can still veto the call. An output rejection
    preserves the call's effects and success status. ``PostToolUse`` sees the
    replacement text. Each guardrail runs after its transform. The SDK ignores ``output_info``.
    Supply the guardrails again when resuming.

    Example::

        from openai_agents.codex import ToolGuardrailFunctionOutput as Decision, function_tool

        def check_count(args):
            if args["count"] > 10:
                return Decision.reject_content("Request at most 10 items.")
            return Decision.allow()

        @function_tool(input_guardrail=check_count)
        def reserve(count: int) -> str:
            return f"Reserved {count} items."

    Set ``defer_loading=True`` to leave the definition out of the initial context.
    With Code Mode, the model can look it up in ``ALL_TOOLS``. Set
    ``direct_only=True`` to keep this function outside cells while other
    functions continue using Code Mode. The model calls it directly in the
    ``direct_tools`` namespace. It cannot also use ``defer_loading=True``.
    """

    def decorate(fn: _Function) -> FunctionTool:
        name = fn.__name__ if name_override is None else name_override
        doc = docstring_parser.parse(inspect.getdoc(fn) or "")
        description = description_override
        if description is None:
            separator = "\n\n" if doc.blank_after_short_description else "\n"
            description = separator.join(
                filter(None, (doc.short_description, doc.long_description))
            )

        descriptions = {p.arg_name.lstrip("*"): p.description for p in doc.params}
        signature = inspect.signature(fn)
        adapter, kwargs_name = _tool_arguments(fn, signature, descriptions)

        async def invoke_with_check(
            arguments: dict[str, Any],
            check: Callable[[], None] | None,
            recover_argument_errors: bool,
            before_call: _BeforeCall | None = None,
        ) -> str:
            try:
                validated = adapter.validate_python(arguments)
            except ValidationError:
                if not recover_argument_errors:
                    raise
                raise _InvalidToolArguments from None
            bound = inspect.BoundArguments(signature, OrderedDict(validated))
            # Expand **kwargs separately so Python catches duplicate keywords.
            extra = bound.arguments.pop(kwargs_name) if kwargs_name else {}
            if before_call is not None:
                await before_call(arguments)

            def invoke() -> Any:
                if check is not None:
                    check()
                return fn(*bound.args, **bound.kwargs, **extra)

            if inspect.iscoroutinefunction(fn):
                result = invoke()
            else:
                result = await run_sync(invoke, preserve_cancellation=True)
            if inspect.isawaitable(result):
                result = await result
            if isinstance(result, str):
                return result
            return _result_adapter.dump_json(result).decode()

        async def handler(arguments: dict[str, Any]) -> str:
            return await invoke_with_check(arguments, None, False)

        handler.__dict__["_invoke_with_check"] = _FunctionHandler(handler, invoke_with_check)

        return FunctionTool(
            name=name,
            description=description,
            parameters=adapter.json_schema(),
            handler=handler,
            needs_approval=needs_approval,
            input_transform=input_transform,
            output_transform=output_transform,
            input_guardrail=input_guardrail,
            output_guardrail=output_guardrail,
            policy_timeout=policy_timeout,
            defer_loading=defer_loading,
            approval_revision=approval_revision,
            direct_only=direct_only,
        )

    return decorate if func is None else decorate(func)


tool = function_tool
"""Deprecated. Import `function_tool` from `openai_agents.codex`."""


def _tool_arguments(
    fn: _Function, signature: inspect.Signature, descriptions: Mapping[str, str | None]
) -> tuple[TypeAdapter[dict[str, Any]], str | None]:
    hints = get_type_hints(fn, include_extras=True)
    fields: dict[str, Any] = {}
    kwargs_name = None
    for name, param in signature.parameters.items():
        annotation = hints.get(name, Any)
        if param.kind == inspect.Parameter.VAR_POSITIONAL:
            annotation = Annotated[cast(Any, list)[annotation], Field(default_factory=list)]
        elif param.kind == inspect.Parameter.VAR_KEYWORD:
            kwargs_name = name
            annotation = Annotated[cast(Any, dict)[str, annotation], Field(default_factory=dict)]
        elif param.default is not inspect.Parameter.empty:
            default = param.default
            field_info = default if isinstance(default, FieldInfo) else Field(default=default)
            annotation = Annotated[annotation, field_info]
        if descriptions.get(name):
            annotation = Annotated[annotation, Field(description=descriptions[name])]
        fields[name] = annotation
    # The functional TypedDict API accepts fields discovered at runtime.
    typed_dict = cast(Callable[..., type[dict[str, Any]]], TypedDict)
    return TypeAdapter(typed_dict(f"{fn.__name__}_args", fields, closed=True)), kwargs_name
