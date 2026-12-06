import inspect
import math
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal, TypeAlias, cast, get_type_hints, overload

import docstring_parser
from pydantic import Field, TypeAdapter, ValidationError
from pydantic.fields import FieldInfo
from typing_extensions import TypedDict

from openai_agents.codex._threads import run_sync
from openai_agents.codex.tool_guardrails import ToolGuardrail, _guardrail_dispatch

InputTransform: TypeAlias = Callable[[dict[str, Any]], dict[str, Any] | Awaitable[dict[str, Any]]]
OutputTransform: TypeAlias = Callable[[str], str | Awaitable[str]]


class _InvalidToolArguments(Exception):
    """A decorated model invocation failed argument validation before dispatch."""


@dataclass(frozen=True)
class _FunctionHandler:
    handler: Callable[[dict[str, Any]], Awaitable[str]]
    invoke: Callable[[dict[str, Any], Callable[[], None] | None, bool, bool], Awaitable[str]]
    prepare: Callable[[dict[str, Any]], dict[str, Any]]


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
    To reject one call and continue, set needs_approval=True and return False from
    the agent's approval handler.
    """

    output_transform: OutputTransform | None = None
    """Replace the handler's text before returning it to the engine.

    Raising stops the turn with ToolError. The handler has already run.
    """

    policy_timeout: float | None = None
    """Seconds for input transformation plus approval, and separately for output transformation.

    Transformations default to 30 seconds. With no transformations, None preserves
    existing behavior; a finite timeout also enables bounded approval alone.
    Typed guardrails use the same default bound. Input checks share the approval
    deadline; output checks and output transformation share a separate deadline.
    Callbacks must not perform protected effects: timeouts discard late results
    but cannot stop synchronous threads or cancellation-resistant application code.
    Each process allows 32 concurrent evaluations and 32 synchronous workers.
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

    input_guardrails: tuple[ToolGuardrail, ...] = ()
    """Check final arguments at Agent/Session dispatch.

    Return allow, reject with feedback, or tripwire. Calling handler directly is
    trusted application code and bypasses the Agent/Session policy pipeline.
    """

    output_guardrails: tuple[ToolGuardrail, ...] = ()
    """Check completed output before forwarding. Rejection cannot undo the call."""

    guardrails_before_approval: bool = False
    """Also run input checks before review, then always recheck at dispatch.

    Pre-approval checks and approval receive transformed wire arguments. For tools
    requiring approval, decorated validation and defaults run only after approval,
    before the dispatch check.
    """

    def __post_init__(self) -> None:
        if self.policy_timeout is not None and (
            not math.isfinite(self.policy_timeout) or self.policy_timeout <= 0
        ):
            raise ValueError("policy_timeout must be finite and greater than zero")

    def _handler_for_call(
        self,
        check: Callable[[], None] | None,
        *,
        recover_argument_errors: bool = False,
        arguments_prepared: bool = False,
    ) -> Callable[[dict[str, Any]], str | Awaitable[str]]:
        """Bind this call's check without deciding where to schedule the handler."""
        handler = self.handler
        assert handler is not None
        binding = self._decorated_handler()
        if binding is not None:

            async def decorated(arguments: dict[str, Any]) -> str:
                return await binding.invoke(
                    arguments, check, recover_argument_errors, arguments_prepared
                )

            return decorated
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


class _LocalMCPTool(FunctionTool):
    """An application-owned MCP call with an internal dispatch boundary."""


class _MCPResultTool(_LocalMCPTool):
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
    policy_timeout: float | None = None,
    defer_loading: bool = False,
    input_guardrails: tuple[ToolGuardrail, ...] = (),
    output_guardrails: tuple[ToolGuardrail, ...] = (),
    guardrails_before_approval: bool = False,
) -> FunctionTool: ...


@overload
def function_tool(
    *,
    name_override: str | None = None,
    description_override: str | None = None,
    needs_approval: bool = False,
    input_transform: InputTransform | None = None,
    output_transform: OutputTransform | None = None,
    policy_timeout: float | None = None,
    defer_loading: bool = False,
    input_guardrails: tuple[ToolGuardrail, ...] = (),
    output_guardrails: tuple[ToolGuardrail, ...] = (),
    guardrails_before_approval: bool = False,
) -> Callable[[_Function], FunctionTool]: ...


def function_tool(
    func: _Function | None = None,
    *,
    name_override: str | None = None,
    description_override: str | None = None,
    needs_approval: bool = False,
    input_transform: InputTransform | None = None,
    output_transform: OutputTransform | None = None,
    policy_timeout: float | None = None,
    defer_loading: bool = False,
    input_guardrails: tuple[ToolGuardrail, ...] = (),
    output_guardrails: tuple[ToolGuardrail, ...] = (),
    guardrails_before_approval: bool = False,
) -> FunctionTool | Callable[[_Function], FunctionTool]:
    """Turn a sync or async function into a tool using its signature and docstring.

    Set ``defer_loading=True`` to leave the definition out of the initial context.
    With Code Mode, the model can look it up in ``ALL_TOOLS``.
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
            arguments_prepared: bool = False,
        ) -> str:
            try:
                # Guarded calls reuse the one prepared invocation value.
                validated = arguments if arguments_prepared else adapter.validate_python(arguments)
            except ValidationError:
                if not recover_argument_errors:
                    raise
                raise _InvalidToolArguments from None
            bound = inspect.BoundArguments(signature, OrderedDict(validated))
            # Expand **kwargs separately so Python catches duplicate keywords.
            extra = bound.arguments.pop(kwargs_name) if kwargs_name else {}

            dispatch = _guardrail_dispatch.get()
            # Only this invocation may use the captured dispatch, including across worker waits.
            _guardrail_dispatch.set(None)
            asynchronous = inspect.iscoroutinefunction(fn)
            if dispatch is not None and asynchronous:
                await dispatch.before(validated)

            def invoke() -> Any:
                if dispatch is not None and not asynchronous:
                    dispatch.before_sync(validated)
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
            # Direct application calls do not inherit a surrounding SDK dispatch.
            token = _guardrail_dispatch.set(None)
            try:
                return await invoke_with_check(arguments, None, False)
            finally:
                _guardrail_dispatch.reset(token)

        handler.__dict__["_invoke_with_check"] = _FunctionHandler(
            handler, invoke_with_check, adapter.validate_python
        )

        return FunctionTool(
            name=name,
            description=description,
            parameters=adapter.json_schema(),
            handler=handler,
            needs_approval=needs_approval,
            input_transform=input_transform,
            output_transform=output_transform,
            policy_timeout=policy_timeout,
            defer_loading=defer_loading,
            input_guardrails=input_guardrails,
            output_guardrails=output_guardrails,
            guardrails_before_approval=guardrails_before_approval,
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
