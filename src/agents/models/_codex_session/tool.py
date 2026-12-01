import asyncio
import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal, TypeAlias, cast, get_type_hints, overload

from pydantic import Field, TypeAdapter
from pydantic.fields import FieldInfo
from typing_extensions import TypedDict


@dataclass(kw_only=True)
class FunctionTool:
    """Declaration of a function the model can ask the application to call."""

    name: str
    description: str
    parameters: dict[str, Any]
    """JSON Schema describing the function's arguments."""

    handler: Callable[[dict[str, Any]], str | Awaitable[str]] | None = None
    """Application callback that receives the decoded arguments and returns text."""

    needs_approval: bool = False
    """Ask the agent's approval handler before each invocation."""

    type: Literal["function"] = field(default="function", init=False)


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
) -> FunctionTool: ...


@overload
def function_tool(
    *,
    name_override: str | None = None,
    description_override: str | None = None,
    needs_approval: bool = False,
) -> Callable[[_Function], FunctionTool]: ...


def function_tool(
    func: _Function | None = None,
    *,
    name_override: str | None = None,
    description_override: str | None = None,
    needs_approval: bool = False,
) -> FunctionTool | Callable[[_Function], FunctionTool]:
    """Turn a sync or async function into a tool using its signature and docstring."""

    def decorate(fn: _Function) -> FunctionTool:
        try:
            import docstring_parser
        except ModuleNotFoundError as exc:
            if exc.name != "docstring_parser":
                raise
            raise ModuleNotFoundError(
                "Install docstring-parser for private function tools with "
                '`uv pip install "docstring-parser>=0.16"`.',
                name=exc.name,
            ) from exc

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

        async def handler(arguments: dict[str, Any]) -> str:
            values: Any = adapter.validate_python(arguments)
            bound = inspect.BoundArguments(signature, values)
            # Expand **kwargs separately so Python catches duplicate keywords.
            extra = bound.arguments.pop(kwargs_name) if kwargs_name else {}
            if inspect.iscoroutinefunction(fn):
                result = fn(*bound.args, **bound.kwargs, **extra)
            else:
                result = await asyncio.to_thread(fn, *bound.args, **bound.kwargs, **extra)
            if inspect.isawaitable(result):
                result = await result
            if isinstance(result, str):
                return result
            return _result_adapter.dump_json(result).decode()

        return FunctionTool(
            name=name,
            description=description,
            parameters=adapter.json_schema(),
            handler=handler,
            needs_approval=needs_approval,
        )

    return decorate if func is None else decorate(func)


tool = function_tool


def _tool_arguments(
    fn: _Function, signature: inspect.Signature, descriptions: dict[str, str | None]
) -> tuple[TypeAdapter[dict[str, Any]], str | None]:
    hints = get_type_hints(fn, include_extras=True)
    fields: dict[str, Any] = {}
    kwargs_name = None
    for name, param in signature.parameters.items():
        annotation = hints.get(name, Any)
        if param.kind == inspect.Parameter.VAR_POSITIONAL:
            annotation = Annotated[list[annotation], Field(default_factory=list)]  # type: ignore[valid-type]
        elif param.kind == inspect.Parameter.VAR_KEYWORD:
            kwargs_name = name
            annotation = Annotated[dict[str, annotation], Field(default_factory=dict)]  # type: ignore[valid-type]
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
