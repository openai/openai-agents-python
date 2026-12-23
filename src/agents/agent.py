from __future__ import annotations

import asyncio
import contextvars
import copy
import dataclasses
import inspect
import warnings
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import wraps
from typing import TYPE_CHECKING, Any, Generic, Literal, TypeAlias, TypeVar, cast

from openai import NOT_GIVEN, NotGiven
from openai.types.responses.response_prompt_param import ResponsePromptParam
from pydantic import BaseModel, TypeAdapter, ValidationError
from typing_extensions import NotRequired, TypedDict

from . import _debug
from ._config_coercion import coerce_dataclass_config
from ._tool_identity import get_tool_approval_item_call_id
from .agent_output import AgentOutputSchemaBase
from .agent_tool_input import (
    AgentAsToolInput,
    StructuredToolInputBuilder,
    build_structured_input_schema_info,
    resolve_agent_tool_input,
)
from .agent_tool_state import (
    _nested_decision_state,
    get_agent_tool_resume_state,
    get_agent_tool_state_scope,
    peek_agent_tool_run_result,
    record_agent_tool_resume_state,
    record_agent_tool_run_result,
    set_agent_tool_state_scope,
)
from .components import Plugin, Skill
from .components.internal.component_plan import ComponentPlan
from .components.internal.component_resolver import resolve_components
from .components.internal.contributions import AgentComponent as _AgentComponent
from .exceptions import ModelBehaviorError, UserError, _AgentToolCheckpointError
from .guardrail import InputGuardrail, OutputGuardrail
from .handoffs import Handoff
from .logger import log_model_and_tool_action_error, logger
from .mcp import MCPToolApprovalPolicy, MCPUtil
from .model_settings import ModelSettings, _coerce_model_settings, _declared_model_settings_type
from .models.default_models import (
    get_default_model_settings,
)
from .models.interface import Model
from .prompts import DynamicPromptFunction, Prompt, PromptUtil
from .run_context import RunContextWrapper, TContext
from .run_internal.run_cancellation import _agent_tool_run, _raise_if_stopped, _require_tool_output
from .strict_schema import ensure_strict_json_schema
from .tool import (
    FunctionTool,
    FunctionToolResult,
    Tool,
    ToolErrorFunction,
    ToolOrigin,
    ToolOriginType,
    _build_handled_function_tool_error_handler,
    _build_wrapped_function_tool,
    _log_function_tool_invocation,
    _parse_function_tool_json_input,
    default_tool_error_function,
    prune_orphaned_tool_search_tools,
)
from .tool_context import ToolContext
from .util import _transforms
from .util._asyncio_tasks import gather_with_cancel, run_producer_consumer
from .util._types import MaybeAwaitable

if TYPE_CHECKING:
    from openai.types.responses.response_function_tool_call import ResponseFunctionToolCall

    from .lifecycle import AgentHooks, RunHooks
    from .mcp import MCPServer
    from .memory.session import Session
    from .result import RunResult, RunResultStreaming
    from .run import RunConfig
    from .run_config import RunOptions
    from .run_state import RunState
    from .stream_events import StreamEvent


class _AgentToolStreamOverflow(UserError):
    """The agent tool callback queue exceeded its configured backlog limit."""


@dataclass
class ToolsToFinalOutputResult:
    is_final_output: bool
    """Whether this is the final output. If False, the LLM will run again and receive the tool call
    output.
    """

    final_output: Any | None = None
    """The final output. Can be None if `is_final_output` is False, otherwise must match the
    `output_type` of the agent.
    """


ToolsToFinalOutputFunction: TypeAlias = Callable[
    [RunContextWrapper[TContext], list[FunctionToolResult]],
    MaybeAwaitable[ToolsToFinalOutputResult],
]
"""A function that takes a run context and a list of tool results, and returns a
`ToolsToFinalOutputResult`.
"""


_mcp_handoff_snapshot: contextvars.ContextVar[
    tuple[object, tuple[Handoff[Any, Any], ...]] | None
] = contextvars.ContextVar("mcp_handoff_snapshot", default=None)


def _validate_codex_tool_name_collisions(tools: list[Tool]) -> None:
    codex_tool_names = {
        tool.name
        for tool in tools
        if isinstance(tool, FunctionTool) and bool(getattr(tool, "_is_codex_tool", False))
    }
    if not codex_tool_names:
        return

    name_counts: dict[str, int] = {}
    for tool in tools:
        tool_name = getattr(tool, "name", None)
        if isinstance(tool_name, str) and tool_name:
            name_counts[tool_name] = name_counts.get(tool_name, 0) + 1

    duplicate_codex_names = sorted(
        name for name in codex_tool_names if name_counts.get(name, 0) > 1
    )
    if duplicate_codex_names:
        raise UserError(
            "Duplicate Codex tool names found: "
            + ", ".join(duplicate_codex_names)
            + ". Provide a unique codex_tool(name=...) per tool instance."
        )


class AgentToolStreamEvent(TypedDict):
    """Streaming event emitted when an agent is invoked as a tool."""

    event: StreamEvent
    """The streaming event from the nested agent run."""

    agent: Agent[Any]
    """The nested agent emitting the event."""

    tool_call: ResponseFunctionToolCall | None
    """The originating tool call, if available."""


class StopAtTools(TypedDict):
    stop_at_tool_names: list[str]
    """A list of tool names, any of which will stop the agent from running further."""


# TODO: Keep composition experimental until multiple apps validate replacement and conflicts.
# Verify lifecycle and resume behavior and review the public API before promoting components=.
# Keep the resolver and decide how to migrate settings and handle mixed declarations.
class ExperimentalAgentConfig(TypedDict, total=False):
    """Opt-in agent settings whose contracts may change."""

    components: Sequence[_AgentComponent]


def _snapshot_experimental_config(
    config: ExperimentalAgentConfig | None,
) -> ExperimentalAgentConfig | None:
    if config is None:
        return None
    if not isinstance(config, dict):
        raise TypeError("Agent experimental must be a dictionary.")
    if any(key != "components" for key in config):
        raise UserError("Unknown experimental setting. Only 'components' is supported.")
    if "components" not in config:
        return {}
    items = config["components"]
    if not isinstance(items, Sequence) or isinstance(items, (str, bytes)):
        raise TypeError("Agent experimental.components must be a sequence.")
    return {"components": tuple(items)}


class MCPConfig(TypedDict):
    """Configuration for MCP servers."""

    convert_schemas_to_strict: NotRequired[bool]
    """If True, we will attempt to convert the MCP schemas to strict-mode schemas. This is a
    best-effort conversion, so some schemas may not be convertible. Defaults to False.
    """

    failure_error_function: NotRequired[ToolErrorFunction | None]
    """Optional function to convert MCP tool failures into model-visible messages. If explicitly
    set to None, tool errors will be raised instead. If unset, defaults to
    default_tool_error_function.
    """

    include_server_in_tool_names: NotRequired[bool]
    """If True, local MCP tools are exposed with server-prefixed public names to avoid name
    collisions across multiple MCP servers. Defaults to False.
    """

    tool_needs_approval: NotRequired[MCPToolApprovalPolicy]
    """Ask before each local MCP call when True, or supply a sync or async callback that
    returns True to ask. The callback receives the run context, configured server and a copy
    of the original tool, including its unprefixed name. Only trust annotations from trusted
    servers. Server-level require_approval still applies and takes precedence when it asks.
    Omit this option or use False to keep the server policy alone.

    For example, use lambda ctx, server, tool: server is not booking or tool.name != "dates".
    Approve or reject one call at a time. Upgrade all workers before enabling this option
    (RunState schema 1.27). Restore with the same policies, accounts and servers. After
    loading a snapshot, approve pending calls again and resume directly with that state.
    Direct server calls bypass this policy. Custom servers must check their own tool listing.
    """


def _initial_model_settings_for_model(model: str | Model | None) -> ModelSettings:
    if model is None:
        return get_default_model_settings()
    if isinstance(model, str):
        return get_default_model_settings(model)
    return ModelSettings()


@wraps(get_default_model_settings)
def _default_agent_model_settings(model: str | None = None) -> ModelSettings:
    """Preserve the default factory's value and signature while recording SDK-owned defaults."""
    settings = get_default_model_settings(model)
    settings.__dict__["_agent_default_settings"] = True
    return settings


@dataclass
class AgentBase(Generic[TContext]):
    """Base class for `Agent` and `RealtimeAgent`."""

    name: str
    """The name of the agent."""

    handoff_description: str | None = None
    """A description of the agent. This is used when the agent is used as a handoff, so that an
    LLM knows what it does and when to invoke it.
    """

    tools: list[Tool] = field(default_factory=list)
    """A list of tools that the agent can use."""

    mcp_servers: list[MCPServer] = field(default_factory=list)
    """A list of [Model Context Protocol](https://modelcontextprotocol.io/) servers that
    the agent can use. Every time the agent runs, it will include tools from these servers in the
    list of available tools.

    NOTE: You are expected to manage the lifecycle of these servers. Specifically, you must call
    `server.connect()` before passing it to the agent, and `server.cleanup()` when the server is no
    longer needed. Consider using `MCPServerManager` from `agents.mcp` to keep connect/cleanup
    in the same task.
    """

    mcp_config: MCPConfig = field(default_factory=lambda: MCPConfig())
    """Configuration for MCP servers."""

    skills: Sequence[Skill] = field(default=(), kw_only=True)
    """Direct Markdown skills. Use clone(skills=...) to change the snapshot."""

    plugins: Sequence[Plugin] = field(default=(), kw_only=True)
    """Explicit, trusted packages. Use clone(plugins=...) to replace the snapshot."""

    def __setattr__(self, name: str, value: Any) -> None:
        if name in ("skills", "plugins") or (name == "experimental" and isinstance(self, Agent)):
            if name in self.__dict__:
                raise AttributeError(f"Use agent.clone({name}=...) to replace {name}.")
            if name == "experimental":
                value = _snapshot_experimental_config(value)
            else:
                if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
                    raise TypeError(f"Agent {name} must be a sequence.")
                config_type = Skill if name == "skills" else Plugin
                value = tuple(
                    coerce_dataclass_config(item, config_type, parameter_name=f"{name}[]")
                    for item in value
                )
        if name == "tools":
            from .run_internal.agent_tool_configuration import assign_agent_tools

            assign_agent_tools(self, value)
        else:
            object.__setattr__(self, name, value)

    def _check_skill_access(self) -> None:
        """Recheck the current grant when publishing a previously prepared catalog or body."""
        if binding := self._component_plan.skills:
            binding.check_access()

    def _all_skills(self) -> tuple[Skill, ...]:
        return (*self.skills, *(skill for plugin in self.plugins for skill in plugin.skills))

    def _all_mcp_servers(self) -> list[MCPServer]:
        if not self.plugins:
            return self.mcp_servers
        servers = list(self.mcp_servers)
        for plugin in self.plugins:
            for server in plugin.servers:
                if not any(server is current for current in servers):
                    servers.append(server)
        return servers

    def __post_init__(self) -> None:
        components = (
            self.experimental.get("components", ())
            if isinstance(self, Agent) and self.experimental
            else ()
        )
        self._component_plan: ComponentPlan = resolve_components(
            skills=self._all_skills(),
            components=components,
            plugins=self.plugins,
            allow_runtime=isinstance(self, Agent),
            allow_local=type(self) is Agent,
        )
        self._validate_component_bindings()

    def _validate_component_bindings(self) -> None:
        self._component_plan.check_tools(self.tools)
        if self._component_plan.skills:
            self._component_plan.check_handoffs(
                item.tool_name
                for item in getattr(self, "handoffs", ())
                if isinstance(item, Handoff) and item.is_enabled is True
            )

    def _local_tools(self, snapshot: Sequence[Tool] | None = None) -> Sequence[Tool]:
        configured = self.tools if snapshot is None else snapshot
        binding = self._component_plan.skills
        if binding is None:
            return configured
        self._component_plan.check_tools(configured)
        return (*configured, *binding.tools)

    async def _get_mcp_tool_reserved_names(
        self, run_context: RunContextWrapper[TContext]
    ) -> set[str]:
        reserved_tool_names = {
            tool.name for tool in self._local_tools() if isinstance(tool, FunctionTool)
        }

        snapshot = _mcp_handoff_snapshot.get()
        if snapshot is not None and snapshot[0] is self:
            reserved_tool_names.update(handoff.tool_name for handoff in snapshot[1])
            return reserved_tool_names

        async def _check_handoff_enabled(handoff_obj: Handoff[Any, Any]) -> bool:
            attr = handoff_obj.is_enabled
            if isinstance(attr, bool):
                return attr
            _raise_if_stopped()
            from ._public_agent import get_public_agent

            res = attr(run_context, get_public_agent(self))
            if inspect.isawaitable(res):
                return bool(await res)
            return bool(res)

        for handoff_item in getattr(self, "handoffs", ()):
            if isinstance(handoff_item, Handoff):
                if await _check_handoff_enabled(handoff_item):
                    reserved_tool_names.add(handoff_item.tool_name)
            elif isinstance(handoff_item, AgentBase):
                reserved_tool_names.add(Handoff.default_tool_name(handoff_item))
        return reserved_tool_names

    @contextmanager
    def _use_mcp_handoff_snapshot(
        self,
        enabled_handoffs: Sequence[Handoff[Any, Any]],
    ) -> Iterator[None]:
        """Keep MCP reserved-name generation on one enabled-handoff snapshot."""
        token = _mcp_handoff_snapshot.set((self, tuple(enabled_handoffs)))
        try:
            yield
        finally:
            _mcp_handoff_snapshot.reset(token)

    async def get_mcp_tools(self, run_context: RunContextWrapper[TContext]) -> list[Tool]:
        """Fetches the available tools from the MCP servers."""
        from ._public_agent import get_public_agent

        convert_schemas_to_strict = self.mcp_config.get("convert_schemas_to_strict", False)
        failure_error_function = self.mcp_config.get(
            "failure_error_function", default_tool_error_function
        )
        include_server_in_tool_names = self.mcp_config.get("include_server_in_tool_names", False)
        reserved_tool_names = (
            await self._get_mcp_tool_reserved_names(run_context)
            if include_server_in_tool_names
            else None
        )
        public_agent = get_public_agent(self)
        return await MCPUtil.get_all_function_tools(
            public_agent._all_mcp_servers(),
            convert_schemas_to_strict,
            run_context,
            public_agent,
            failure_error_function=failure_error_function,
            include_server_in_tool_names=include_server_in_tool_names,
            reserved_tool_names=reserved_tool_names,
        )

    async def get_all_tools(self, run_context: RunContextWrapper[TContext]) -> list[Tool]:
        """All agent tools, including MCP tools and function tools."""
        from ._public_agent import get_public_agent
        from .run_internal.agent_tool_configuration import (
            register_agent_tool_configuration,
            snapshot_agent_tools,
        )

        _raise_if_stopped()
        register_agent_tool_configuration(get_public_agent(self))
        tools = self._local_tools(snapshot_agent_tools(self))
        mcp_tools = await self.get_mcp_tools(run_context)

        async def _check_tool_enabled(tool: Tool) -> bool:
            if not isinstance(tool, FunctionTool):
                return True

            attr = tool.is_enabled
            if isinstance(attr, bool):
                return attr
            _raise_if_stopped()
            res = attr(run_context, get_public_agent(self))
            if inspect.isawaitable(res):
                return bool(await res)
            return bool(res)

        results = await gather_with_cancel(*(_check_tool_enabled(t) for t in tools))
        enabled: list[Tool] = [
            MCPUtil._apply_agent_approval_policy(t, get_public_agent(self))
            for t, ok in zip(tools, results, strict=False)
            if ok
        ]
        all_tools: list[Tool] = prune_orphaned_tool_search_tools([*mcp_tools, *enabled])
        if self._component_plan.skills:
            self._component_plan.check_tools(mcp_tools)
        _validate_codex_tool_name_collisions(all_tools)
        snapshot_agent_tools(get_public_agent(self))
        return all_tools


_AgentType = TypeVar("_AgentType", bound=AgentBase[Any])


def _append_component_fields(cls: type[_AgentType]) -> type[_AgentType]:
    # Dataclasses reorder inherited keyword-only arguments only in __init__.
    # Keep the released fields() and astuple() prefix on each subclass too.
    fields = cls.__dataclass_fields__
    for name in ("skills", "plugins", "experimental"):
        if name in fields:
            fields[name] = fields.pop(name)
    return cls


@_append_component_fields
@dataclass
class Agent(AgentBase, Generic[TContext]):
    """An agent is an AI model configured with instructions, tools, guardrails, handoffs and more.

    We strongly recommend passing `instructions`, which is the "system prompt" for the agent. In
    addition, you can pass `handoff_description`, which is a human-readable description of the
    agent, used when the agent is used inside tools/handoffs.

    Agents are generic on the context type. The context is a (mutable) object you create. It is
    passed to tool functions, handoffs, guardrails, etc.

    See `AgentBase` for base parameters that are shared with `RealtimeAgent`s.
    """

    instructions: (
        str
        | Callable[
            [RunContextWrapper[TContext], Agent[TContext]],
            MaybeAwaitable[str],
        ]
        | None
    ) = None
    """The instructions for the agent. Will be used as the "system prompt" when this agent is
    invoked. Describes what the agent should do, and how it responds.

    Can either be a string, or a function that dynamically generates instructions for the agent. If
    you provide a function, it will be called with the context and the agent instance. It must
    return a string.
    """

    prompt: Prompt | DynamicPromptFunction | None = None
    """A saved prompt reference or a function that returns one, for providers that support it.

    OpenAI's Responses API rejects `prompt` with `saved_prompts_deprecated`.
    To [migrate](https://developers.openai.com/api/docs/guides/prompting/migrate-from-prompt-object),
    remove `prompt` and fill in the template variables in code. Set trusted `instructions`,
    `model`, `tools` and `model_settings` on the agent. Pass the input to `Runner.run()`,
    preserving message roles and order.
    """

    handoffs: list[Agent[Any] | Handoff[TContext, Any]] = field(default_factory=list)
    """Handoffs are sub-agents that the agent can delegate to. You can provide a list of handoffs,
    and the agent can choose to delegate to them if relevant. Allows for separation of concerns and
    modularity.
    """

    model: str | Model | None = None
    """The model implementation to use when invoking the LLM.

    By default, if not set, the agent will use the default model configured in
    `agents.models.get_default_model()` (currently "gpt-5.6-luna").
    """

    model_settings: ModelSettings = field(default_factory=_default_agent_model_settings)
    """Configures model-specific tuning parameters (e.g. temperature, top_p).

    Accepts a ``ModelSettings`` instance or a dictionary containing its fields.
    """

    input_guardrails: list[InputGuardrail[TContext]] = field(default_factory=list)
    """Checks on initial or newly staged input. By default, a handoff skips these checks.
    Set ``RunConfig.run_handoff_input_guardrails`` to check the destination's input before
    its first model call after each handoff.
    """

    output_guardrails: list[OutputGuardrail[TContext]] = field(default_factory=list)
    """A list of checks that run on the final output of the agent, after generating a response.
    Runs only if the agent produces a final output.
    """

    output_type: type[Any] | AgentOutputSchemaBase | None = None
    """The type of the output object. If not provided, the output will be `str`. In most cases,
    you should pass a regular Python type (e.g. a dataclass, Pydantic model, TypedDict, etc).
    You can customize this in two ways:
    1. If you want non-strict schemas, pass `AgentOutputSchema(MyClass, strict_json_schema=False)`.
    2. If you want to use a custom JSON schema (i.e. without using the SDK's automatic schema)
       creation, subclass and pass an `AgentOutputSchemaBase` subclass.
    """

    hooks: AgentHooks[TContext] | None = None
    """A class that receives callbacks on various lifecycle events for this agent.
    """

    tool_use_behavior: (
        Literal["run_llm_again", "stop_on_first_tool"] | StopAtTools | ToolsToFinalOutputFunction
    ) = "run_llm_again"
    """
    This lets you configure how tool use is handled.
    - "run_llm_again": The default behavior. Tools are run, and then the LLM receives the results
        and gets to respond.
    - "stop_on_first_tool": The output from the first tool call is treated as the final result.
        In other words, it isn’t sent back to the LLM for further processing but is used directly
        as the final output.
    - A StopAtTools object: The agent will stop running if any of the tools listed in
        `stop_at_tool_names` is called.
        The final output will be the output of the first matching tool call.
        The LLM does not process the result of the tool call.
    - A function: If you pass a function, it will be called with the run context and the list of
      tool results. It must return a `ToolsToFinalOutputResult`, which determines whether the tool
      calls result in a final output.

      NOTE: This configuration is specific to FunctionTools. Hosted tools, such as file search,
      web search, etc. are always processed by the LLM.
    """

    reset_tool_choice: bool = True
    """Whether to reset the tool choice to the default value after a tool has been called. Defaults
    to True. This ensures that the agent doesn't enter an infinite loop of tool usage."""

    experimental: ExperimentalAgentConfig | None = field(default=None, kw_only=True)
    """Optional experimental settings. Use clone(experimental=...) to replace the snapshot."""

    if TYPE_CHECKING:

        def __init__(
            self,
            name: str,
            handoff_description: str | None = None,
            tools: list[Tool] = ...,
            mcp_servers: list[MCPServer] = ...,
            mcp_config: MCPConfig = ...,
            instructions: (
                str
                | Callable[
                    [RunContextWrapper[TContext], Agent[TContext]],
                    MaybeAwaitable[str],
                ]
                | None
            ) = None,
            prompt: Prompt | DynamicPromptFunction | None = None,
            handoffs: list[Agent[Any] | Handoff[TContext, Any]] = ...,
            model: str | Model | None = None,
            model_settings: ModelSettings | dict[str, Any] = ...,
            input_guardrails: list[InputGuardrail[TContext]] = ...,
            output_guardrails: list[OutputGuardrail[TContext]] = ...,
            output_type: type[Any] | AgentOutputSchemaBase | None = None,
            hooks: AgentHooks[TContext] | None = None,
            tool_use_behavior: (
                Literal["run_llm_again", "stop_on_first_tool"]
                | StopAtTools
                | ToolsToFinalOutputFunction
            ) = "run_llm_again",
            reset_tool_choice: bool = True,
            *,
            skills: Sequence[Skill | dict[str, Any]] = (),
            plugins: Sequence[Plugin | dict[str, Any]] = (),
            experimental: ExperimentalAgentConfig | None = None,
        ) -> None: ...

    def __post_init__(self):
        from typing import get_origin

        if not isinstance(self.name, str):
            raise TypeError(f"Agent name must be a string, got {type(self.name).__name__}")

        if self.handoff_description is not None and not isinstance(self.handoff_description, str):
            raise TypeError(
                f"Agent handoff_description must be a string or None, "
                f"got {type(self.handoff_description).__name__}"
            )

        if not isinstance(self.tools, list):
            raise TypeError(f"Agent tools must be a list, got {type(self.tools).__name__}")

        if not isinstance(self.mcp_servers, list):
            raise TypeError(
                f"Agent mcp_servers must be a list, got {type(self.mcp_servers).__name__}"
            )

        if not isinstance(self.mcp_config, dict):
            raise TypeError(
                f"Agent mcp_config must be a dict, got {type(self.mcp_config).__name__}"
            )

        if (
            self.instructions is not None
            and not isinstance(self.instructions, str)
            and not callable(self.instructions)
        ):
            raise TypeError(
                f"Agent instructions must be a string, callable, or None, "
                f"got {type(self.instructions).__name__}"
            )

        if (
            self.prompt is not None
            and not callable(self.prompt)
            and not hasattr(self.prompt, "get")
        ):
            raise TypeError(
                f"Agent prompt must be a Prompt, DynamicPromptFunction, or None, "
                f"got {type(self.prompt).__name__}"
            )

        if not isinstance(self.handoffs, list):
            raise TypeError(f"Agent handoffs must be a list, got {type(self.handoffs).__name__}")

        if self.model is not None and not isinstance(self.model, str):
            from .models.interface import Model

            if not isinstance(self.model, Model):
                raise TypeError(
                    f"Agent model must be a string, Model, or None, got {type(self.model).__name__}"
                )

        self.model_settings = _coerce_model_settings(
            self.model_settings,
            parameter_name="Agent model_settings",
            model_settings_type=_declared_model_settings_type(type(self), "model_settings"),
        )
        settings_omitted = self.model_settings.__dict__.get("_agent_default_settings") is True
        if settings_omitted:
            self.model_settings = _initial_model_settings_for_model(self.model)
            self.model_settings.__dict__["_agent_assigned_fields"] = frozenset()
        # Keep caller assignment and in-place edits from being treated as implicit defaults.
        self._implicit_model_settings: tuple[ModelSettings, ModelSettings] | None = (
            (self.model_settings, copy.deepcopy(self.model_settings)) if settings_omitted else None
        )

        if not isinstance(self.input_guardrails, list):
            raise TypeError(
                f"Agent input_guardrails must be a list, got {type(self.input_guardrails).__name__}"
            )

        if not isinstance(self.output_guardrails, list):
            raise TypeError(
                f"Agent output_guardrails must be a list, "
                f"got {type(self.output_guardrails).__name__}"
            )

        if self.output_type is not None:
            from .agent_output import AgentOutputSchemaBase

            if not (
                isinstance(self.output_type, type | AgentOutputSchemaBase)
                or get_origin(self.output_type) is not None
            ):
                raise TypeError(
                    f"Agent output_type must be a type, AgentOutputSchemaBase, or None, "
                    f"got {type(self.output_type).__name__}"
                )

        if self.hooks is not None:
            from .lifecycle import AgentHooksBase

            if not isinstance(self.hooks, AgentHooksBase):
                raise TypeError(
                    f"Agent hooks must be an AgentHooks instance or None, "
                    f"got {type(self.hooks).__name__}"
                )

        if (
            not (
                isinstance(self.tool_use_behavior, str)
                and self.tool_use_behavior in ["run_llm_again", "stop_on_first_tool"]
            )
            and not isinstance(self.tool_use_behavior, dict)
            and not callable(self.tool_use_behavior)
        ):
            raise TypeError(
                f"Agent tool_use_behavior must be 'run_llm_again', 'stop_on_first_tool', "
                f"StopAtTools dict, or callable, got {type(self.tool_use_behavior).__name__}"
            )

        if not isinstance(self.reset_tool_choice, bool):
            raise TypeError(
                f"Agent reset_tool_choice must be a boolean, "
                f"got {type(self.reset_tool_choice).__name__}"
            )

        super().__post_init__()
        if (
            self._component_plan.skills
            and self._component_plan.skills.tools
            and self.tool_use_behavior == "stop_on_first_tool"
        ):
            warnings.warn(
                "With stop_on_first_tool, a skill list or procedure may become the final answer "
                "before the model can use it. Use run_llm_again to apply the skill or "
                "stop_at_tool_names to finish only on selected tools.",
                UserWarning,
                stacklevel=3,
            )

    def clone(
        self, *, experimental: ExperimentalAgentConfig | None | NotGiven = NOT_GIVEN, **kwargs: Any
    ) -> Agent[TContext]:
        """Make a copy of the agent, with the given arguments changed.
        Omit `experimental` to retain the settings, supply a replacement dictionary, or
        pass `experimental=None` to clear them. Direct skills default to Full discovery.

        Notes:
            - Uses `dataclasses.replace`, which performs a **shallow copy** and never copies a
              list attribute such as `tools`, `handoffs`, `mcp_servers`, `input_guardrails`, or
              `output_guardrails`. Each of those attributes is whatever the merged arguments hold.
            - An attribute you do not pass arrives as the original agent's own list, so both
              agents hold that one list and its entries. Appending through either agent, for
              example `cloned.tools.append(extra_tool)`, therefore also changes the other.
            - An attribute you do pass is used exactly as given, so it shares a list or an entry
              with the original agent only where you reused one. `agent.clone(tools=agent.tools)`
              still shares that list, while `agent.clone(tools=[other_tool])` shares nothing.
            - To give the clone a list that no other agent holds, pass a new one, for example
              `agent.clone(tools=[*agent.tools, extra_tool])`. The entries copied into it remain
              the same objects the original agent holds.
        Example:
            ```python
            new_agent = agent.clone(instructions="New instructions")
            ```
        """
        if not isinstance(experimental, NotGiven):
            kwargs["experimental"] = experimental
        inherit_implicit_settings = (
            "model_settings" not in kwargs and self._uses_implicit_model_settings()
        )
        if inherit_implicit_settings and "model" in kwargs:
            kwargs["model_settings"] = _initial_model_settings_for_model(kwargs["model"])
        if "model_settings" in kwargs:
            kwargs["model_settings"] = _coerce_model_settings(
                kwargs["model_settings"],
                parameter_name="Agent model_settings",
                model_settings_type=type(self.model_settings),
                inherited_model_settings=self.model_settings,
            )
        cloned = dataclasses.replace(self, **kwargs)
        if inherit_implicit_settings:
            cloned.model_settings.__dict__["_agent_assigned_fields"] = frozenset()
            cloned._implicit_model_settings = (
                cloned.model_settings,
                copy.deepcopy(cloned.model_settings),
            )
        elif "model_settings" not in kwargs:
            # A shallow clone shares the settings and their original defaults.
            cloned._implicit_model_settings = self._implicit_model_settings
        return cloned

    def _implicit_request_fields(self) -> set[str]:
        defaults = self._implicit_model_settings
        if defaults is None or self.model_settings is not defaults[0]:
            return set()

        assigned = self.model_settings.__dict__["_agent_assigned_fields"]
        return {
            name
            for name in ("reasoning", "verbosity")
            if name not in assigned
            and getattr(self.model_settings, name) == getattr(defaults[1], name)
        }

    def _uses_implicit_model_settings(self) -> bool:
        defaults = self._implicit_model_settings
        return (
            defaults is not None
            and self.model_settings is defaults[0]
            and not self.model_settings.__dict__["_agent_assigned_fields"]
            and self.model_settings == defaults[1]
        )

    def as_tool(
        self,
        tool_name: str | None,
        tool_description: str | None,
        custom_output_extractor: (
            Callable[[RunResult | RunResultStreaming], Awaitable[str]] | None
        ) = None,
        is_enabled: bool
        | Callable[[RunContextWrapper[Any], AgentBase[Any]], MaybeAwaitable[bool]] = True,
        on_stream: Callable[[AgentToolStreamEvent], MaybeAwaitable[None]] | None = None,
        run_config: RunConfig | dict[str, Any] | None = None,
        max_turns: int | None = None,
        hooks: RunHooks[TContext] | None = None,
        previous_response_id: str | None = None,
        conversation_id: str | None = None,
        session: Session | None = None,
        failure_error_function: ToolErrorFunction | None = default_tool_error_function,
        needs_approval: bool
        | Callable[[RunContextWrapper[Any], dict[str, Any], str], Awaitable[bool]] = False,
        parameters: type[Any] | None = None,
        input_builder: StructuredToolInputBuilder | None = None,
        include_input_schema: bool = False,
        on_stream_max_pending_events: int | None = 1024,
    ) -> FunctionTool:
        """Transform this agent into a tool, callable by other agents.

        This is different from handoffs in two ways:
        1. In handoffs, the new agent receives the conversation history. In this tool, the new agent
           receives generated input.
        2. In handoffs, the new agent takes over the conversation. In this tool, the new agent is
           called as a tool, and the conversation is continued by the original agent.

        An agent tool cannot return a reasoning checkpoint to its caller. Run agents that
        use persistent reasoning at the top level. To replace a child's native reasoning deadline,
        pass ``run_config=RunConfig(model_settings=ModelSettings(reasoning={}))``.
        If a handoff callback chooses the destination, the runner can check that agent only
        after the callback returns. Make the callback safe to retry.

        Args:
            tool_name: The name of the tool. If not provided, the agent's name will be used.
            tool_description: The description of the tool, which should indicate what it does and
                when to use it.
            custom_output_extractor: A function that extracts the output from the agent. If not
                provided, the final output is used. When output guardrails ran, empty final
                outputs are preserved; otherwise, empty final outputs fall back to the latest
                nonempty message or tool output from the nested run. Nested run results expose
                `agent_tool_invocation` metadata when this agent is invoked via `as_tool()`.
            is_enabled: Whether the tool is enabled. Can be a bool or a callable that takes the run
                context and agent and returns whether the tool is enabled. Disabled tools are hidden
                from the LLM at runtime.
            on_stream: Optional callback (sync or async) to receive streaming events from the nested
                agent run. The callback receives an `AgentToolStreamEvent` containing the nested
                agent, the originating tool call (when available), and each stream event. When
                provided, the nested agent is executed in streaming mode.
            on_stream_max_pending_events: Maximum number of events waiting for `on_stream`,
                excluding the event currently being handled. Defaults to 1024. Use a positive
                integer to change the limit or None to allow an unlimited backlog. If the queue
                remains full after giving the handler an opportunity to run, the nested run and
                callback dispatch are cancelled and the tool fails through `failure_error_function`.
                This limits pending event count, not event sizes or total run memory. Has no effect
                when `on_stream` is not provided.
            failure_error_function: If provided, generate an error message when the tool (agent) run
                fails. The message is sent to the LLM. If None, the exception is raised instead.
            needs_approval: Bool or callable to decide if this agent tool should pause for approval.
            parameters: Structured input type for the tool arguments (dataclass or Pydantic model).
            input_builder: Optional function to build the nested agent input from structured data.
            include_input_schema: Whether to include the full JSON schema in structured input.
        """

        if on_stream is not None and not callable(on_stream):
            raise UserError(
                "on_stream must be callable or None. Pass run configuration with run_config=... "
                "instead of as the fifth positional argument."
            )

        if on_stream_max_pending_events is not None and on_stream_max_pending_events <= 0:
            raise UserError("on_stream_max_pending_events must be a positive integer or None")

        if run_config is not None:
            from .run_config import _coerce_run_config

            run_config = _coerce_run_config(run_config)

        def resolve_run_config(parent: RunConfig | None) -> RunConfig | None:
            return run_config if run_config is not None else parent

        def _is_supported_parameters(value: Any) -> bool:
            if not isinstance(value, type):
                return False
            if dataclasses.is_dataclass(value):
                return True
            return issubclass(value, BaseModel)

        tool_name_resolved = tool_name or _transforms.transform_string_function_style(self.name)
        tool_description_resolved = tool_description or ""
        has_custom_parameters = parameters is not None
        include_schema = bool(include_input_schema and has_custom_parameters)
        should_capture_tool_input = bool(
            has_custom_parameters or include_schema or input_builder is not None
        )

        params_adapter: TypeAdapter[Any]
        if parameters is None:
            params_adapter = TypeAdapter(AgentAsToolInput)
            params_schema = ensure_strict_json_schema(params_adapter.json_schema())
        else:
            if not _is_supported_parameters(parameters):
                raise TypeError("Agent tool parameters must be a dataclass or Pydantic model type.")
            params_adapter = TypeAdapter(parameters)
            params_schema = ensure_strict_json_schema(params_adapter.json_schema())

        schema_info = build_structured_input_schema_info(
            params_schema,
            include_json_schema=include_schema,
        )

        def _normalize_tool_input(parsed: Any, tool_name: str) -> Any:
            # Prefer JSON mode so structured params (datetime/UUID/Decimal, etc.) serialize cleanly.
            try:
                return params_adapter.dump_python(parsed, mode="json")
            except Exception as exc:
                raise ModelBehaviorError(
                    f"Failed to serialize structured tool input for {tool_name}: {exc}"
                ) from exc

        async def _run_agent_impl(context: ToolContext, input_json: str) -> Any:
            from .models._persistent_reasoning import validate_agent_tool
            from .result import RunResultBase
            from .run import DEFAULT_MAX_TURNS, Runner
            from .run_internal.guardrails import agent_tool_run_scope
            from .tool_context import ToolContext

            tool_name = (
                context.tool_name if isinstance(context, ToolContext) else tool_name_resolved
            )
            json_data = _parse_function_tool_json_input(
                tool_name=tool_name,
                input_json=input_json,
            )
            _log_function_tool_invocation(tool_name=tool_name, input_json=input_json)

            base_message = f"Invalid JSON input for tool {tool_name}"
            validation_failed = False
            try:
                parsed_params = params_adapter.validate_python(json_data)
            except ValidationError as exc:
                if not _debug.DONT_LOG_TOOL_DATA:
                    raise ModelBehaviorError(f"{base_message}: {exc}") from exc
                validation_failed = True

            if validation_failed:
                raise ModelBehaviorError(base_message)

            resolved_run_config = resolve_run_config(
                context.run_config if isinstance(context, ToolContext) else None
            )

            def child_settings() -> ModelSettings:
                overrides = resolved_run_config.model_settings if resolved_run_config else None
                return self.model_settings.resolve(overrides)

            validate_agent_tool(child_settings())
            params_data = _normalize_tool_input(parsed_params, tool_name)
            resolved_input = await resolve_agent_tool_input(
                params=params_data,
                schema_info=schema_info if should_capture_tool_input else None,
                input_builder=input_builder,
            )
            if not isinstance(resolved_input, str) and not isinstance(resolved_input, list):
                raise ModelBehaviorError("Agent tool called with invalid input")

            # The parent can attach a queue while the input builder runs.
            if (
                run_config is None
                and resolved_run_config is not None
                and resolved_run_config.input_queue is not None
            ):
                resolved_run_config = dataclasses.replace(resolved_run_config, input_queue=None)

            resolved_max_turns = max_turns if max_turns is not None else DEFAULT_MAX_TURNS
            tool_state_scope_id = get_agent_tool_state_scope(context)
            if isinstance(context, ToolContext):
                # Use a fresh ToolContext to avoid sharing approval state with parent runs.
                nested_context = ToolContext(
                    context=context.context,
                    usage=context.usage,
                    tool_name=context.tool_name,
                    tool_call_id=context.tool_call_id,
                    tool_arguments=context.tool_arguments,
                    tool_call=context.tool_call,
                    tool_namespace=context.tool_namespace,
                    agent=context.agent,
                    run_config=resolved_run_config,
                )
                set_agent_tool_state_scope(nested_context, tool_state_scope_id)
                if should_capture_tool_input:
                    nested_context.tool_input = params_data
            elif isinstance(context, RunContextWrapper):
                if should_capture_tool_input:
                    nested_context = RunContextWrapper(context=context.context)
                    set_agent_tool_state_scope(nested_context, tool_state_scope_id)
                    nested_context.tool_input = params_data
                else:
                    nested_context = context.context
            else:
                if should_capture_tool_input:
                    nested_context = RunContextWrapper(context=context)
                    set_agent_tool_state_scope(nested_context, tool_state_scope_id)
                    nested_context.tool_input = params_data
                else:
                    nested_context = context
            run_result: RunResult | RunResultStreaming | None = None
            resume_state: RunState | None = None
            should_record_run_result = True

            def _nested_approvals_status(
                pending_run_result: RunResult | RunResultStreaming,
            ) -> Literal["approved", "pending", "rejected"]:
                interruptions = pending_run_result.interruptions
                nested_state = _nested_decision_state(pending_run_result)
                has_pending = False
                has_decision = False
                for interruption in interruptions:
                    find_nested_owner = getattr(
                        nested_state,
                        "_find_nested_approval_state",
                        None,
                    )
                    nested_owner = (
                        find_nested_owner(interruption) if callable(find_nested_owner) else None
                    )
                    decision_state, decision_item = nested_owner or (nested_state, interruption)
                    nested_decision_context = getattr(decision_state, "_context", None)
                    call_id = get_tool_approval_item_call_id(decision_item)
                    if not call_id:
                        has_pending = True
                        continue
                    tool_namespace = RunContextWrapper._resolve_tool_namespace(decision_item)
                    status = (
                        nested_decision_context.get_approval_status(
                            decision_item.tool_name or "",
                            call_id,
                            tool_namespace=tool_namespace,
                            existing_pending=decision_item,
                        )
                        if nested_decision_context is not None
                        else None
                    )
                    if (
                        status is None
                        and nested_decision_context is not None
                        and context._allow_legacy_approval_binding_reconstruction
                    ):
                        status = context.get_approval_status(
                            decision_item.tool_name or "",
                            call_id,
                            tool_namespace=tool_namespace,
                            existing_pending=decision_item,
                        )
                        if status is not None:
                            legacy_namespace = RunContextWrapper._resolve_tool_namespace(
                                decision_item
                            )
                            legacy_tool_name = RunContextWrapper._resolve_tool_name(decision_item)
                            legacy_qualified_key = (
                                f"{legacy_namespace}.{legacy_tool_name}"
                                if legacy_namespace is not None
                                else legacy_tool_name
                            )
                            approval_keys = (
                                RunContextWrapper._resolve_approval_key(decision_item),
                                *RunContextWrapper._resolve_approval_keys(decision_item),
                                legacy_qualified_key,
                            )
                            approval_record = next(
                                (
                                    context._approvals[key]
                                    for key in approval_keys
                                    if key in context._approvals
                                ),
                                None,
                            )
                            if status:
                                RunContextWrapper.approve_tool(
                                    nested_decision_context,
                                    decision_item,
                                    always_approve=bool(
                                        approval_record and approval_record.default_decision is True
                                    ),
                                )
                            else:
                                RunContextWrapper.reject_tool(
                                    nested_decision_context,
                                    decision_item,
                                    always_reject=bool(
                                        approval_record
                                        and approval_record.default_decision is False
                                    ),
                                    rejection_message=context.get_rejection_message(
                                        decision_item.tool_name or "",
                                        call_id,
                                        tool_namespace=tool_namespace,
                                        existing_pending=decision_item,
                                    ),
                                )
                    if status is False:
                        return "rejected"
                    if status is True:
                        has_decision = True
                    if status is None:
                        has_pending = True
                if has_decision:
                    return "approved"
                if has_pending:
                    return "pending"
                return "approved"

            if isinstance(context, ToolContext) and context.tool_call is not None:
                pending_run_result = peek_agent_tool_run_result(
                    context.tool_call,
                    scope_id=tool_state_scope_id,
                )
                pending_resume_state = get_agent_tool_resume_state(pending_run_result)
                if pending_resume_state is not None:
                    resume_state = pending_resume_state
                elif pending_run_result and getattr(pending_run_result, "interruptions", None):
                    resolved_pending_result = cast(
                        "RunResult | RunResultStreaming",
                        pending_run_result,
                    )
                    status = _nested_approvals_status(resolved_pending_result)
                    if status == "pending":
                        run_result = resolved_pending_result
                        should_record_run_result = False
                    elif status in ("approved", "rejected"):
                        resume_state = _nested_decision_state(resolved_pending_result)
                        record_agent_tool_resume_state(
                            context.tool_call,
                            resume_state,
                            scope_id=tool_state_scope_id,
                            approval_items=resolved_pending_result.interruptions,
                        )

                # A cached nested Agent.as_tool() resume reuses resume_state without
                # going through the branch above, so rebind usage on both paths: nested
                # post-resume model turns must accrue on the current outer ToolContext,
                # not on the detached copy _copy_for_run_state now isolates.
                if resume_state is not None and resume_state._context is not None:
                    resume_state._context.usage = context.usage

            if run_result is None:
                if input_builder is not None and resume_state is None:
                    # A fresh run can save the builder's input before its first model call.
                    validate_agent_tool(child_settings(), resolved_input)
                child = cast(Agent[Any], self)
                child_input = resume_state if resume_state is not None else resolved_input
                # Resolve the application context on resume without losing nested approvals.
                options: RunOptions[Any] = {
                    "context": nested_context,
                    "run_config": resolved_run_config,
                    "max_turns": resolved_max_turns,
                    "hooks": hooks,
                    "previous_response_id": None
                    if resume_state is not None
                    else previous_response_id,
                    "conversation_id": None if resume_state is not None else conversation_id,
                    "session": session,
                }
                if on_stream is not None:
                    stream_handler = on_stream
                    with _agent_tool_run(context), agent_tool_run_scope(validate_agent_tool):
                        run_result_streaming = Runner.run_streamed(
                            starting_agent=child, input=child_input, **options
                        )
                    # Keep callbacks decoupled from event consumption within a bounded backlog.
                    # Reserve one extra slot for completion, including on failure/cancellation.
                    event_queue: asyncio.Queue[AgentToolStreamEvent | None] = asyncio.Queue(
                        maxsize=on_stream_max_pending_events + 1
                        if on_stream_max_pending_events is not None
                        else 0
                    )
                    stream_events = cast(
                        AsyncGenerator["StreamEvent", None], run_result_streaming.stream_events()
                    )

                    async def _run_handler(payload: AgentToolStreamEvent) -> None:
                        """Execute the user callback while capturing exceptions."""
                        try:
                            maybe_result = stream_handler(payload)
                            if inspect.isawaitable(maybe_result):
                                await maybe_result
                        except Exception as exc:

                            def diagnostic_extra() -> dict[str, object]:
                                return {"agent_name": self.name}

                            log_model_and_tool_action_error(
                                logger,
                                "Error while handling an agent tool on_stream event",
                                exc,
                                diagnostic_extra=diagnostic_extra,
                            )

                    async def dispatch_stream_events() -> None:
                        while True:
                            payload = await event_queue.get()
                            is_sentinel = payload is None  # None marks the end of the stream.
                            try:
                                if payload is not None:
                                    _raise_if_stopped()
                                    await _run_handler(payload)
                            finally:
                                event_queue.task_done()

                            if is_sentinel:
                                break

                    async def enqueue_stream_events() -> None:
                        from .stream_events import AgentUpdatedStreamEvent

                        current_agent = run_result_streaming.current_agent
                        try:
                            async for event in stream_events:
                                if isinstance(event, AgentUpdatedStreamEvent):
                                    current_agent = event.new_agent

                                payload: AgentToolStreamEvent = {
                                    "event": event,
                                    "agent": current_agent,
                                    "tool_call": context.tool_call,
                                }
                                if (
                                    on_stream_max_pending_events is not None
                                    and event_queue.qsize() >= on_stream_max_pending_events
                                ):
                                    # A burst of ready events must let a ready callback catch up.
                                    await asyncio.sleep(0)
                                    if event_queue.qsize() >= on_stream_max_pending_events:
                                        raise _AgentToolStreamOverflow(
                                            "Agent tool on_stream backlog exceeded "
                                            "on_stream_max_pending_events="
                                            f"{on_stream_max_pending_events}. "
                                            "Use a faster handler, increase the limit, "
                                            "or set it to None."
                                        )
                                event_queue.put_nowait(payload)
                        finally:
                            event_queue.put_nowait(None)

                    try:
                        await run_producer_consumer(
                            enqueue_stream_events(),
                            dispatch_stream_events(),
                            fail_fast_exceptions=(_AgentToolStreamOverflow,),
                            # Stop upstream work before awaiting callback cancellation cleanup.
                            on_failure=lambda: run_result_streaming.cancel(),
                        )
                    except BaseException:
                        # Cancellation can interrupt the producer between iterator advances.
                        # Explicitly close the iterator after its owning task has stopped.
                        try:
                            await stream_events.aclose()
                        except BaseException as close_error:
                            # Cleanup cancellation must not replace the primary failure either.
                            log_model_and_tool_action_error(
                                logger,
                                "Error while closing an agent tool stream after failure",
                                close_error,
                            )
                        raise
                    run_result = run_result_streaming
                else:
                    with _agent_tool_run(context), agent_tool_run_scope(validate_agent_tool):
                        run_result = await Runner.run(
                            starting_agent=child, input=child_input, **options
                        )
            assert run_result is not None
            _require_tool_output()
            if getattr(run_result, "checkpoint_reason", None) is not None:
                raise _AgentToolCheckpointError(
                    "An agent tool paused at a model checkpoint. Run it as a top-level agent "
                    "to save and resume its RunState."
                )

            # Store the run result by tool call identity so nested interruptions can be read later.
            interruptions = getattr(run_result, "interruptions", None)
            if isinstance(context, ToolContext) and context.tool_call is not None and interruptions:
                if should_record_run_result:
                    record_agent_tool_run_result(
                        context.tool_call,
                        run_result,
                        scope_id=tool_state_scope_id,
                    )
                return run_result.final_output

            if custom_output_extractor is not None:
                _raise_if_stopped()
                if resume_state is not None and isinstance(run_result, RunResultBase):
                    run_result._restore_agent_tool_invocation(nested_context)
                return await custom_output_extractor(run_result)

            if run_result.final_output is not None and (
                not isinstance(run_result.final_output, str) or run_result.final_output != ""
            ):
                return run_result.final_output

            from .items import ItemHelpers, MessageOutputItem, ToolCallOutputItem

            # Output guardrails validated the final output, not intermediate run items.
            if run_result.output_guardrail_results:
                return run_result.final_output

            for item in reversed(run_result.new_items):
                if isinstance(item, MessageOutputItem):
                    text_output = ItemHelpers.text_message_output(item)
                    if text_output:
                        return text_output

                if (
                    isinstance(item, ToolCallOutputItem)
                    and isinstance(item.output, str)
                    and item.output
                ):
                    return item.output

            return run_result.final_output

        run_agent_tool = _build_wrapped_function_tool(
            name=tool_name_resolved,
            description=tool_description_resolved,
            params_json_schema=params_schema,
            invoke_tool_impl=_run_agent_impl,
            on_handled_error=_build_handled_function_tool_error_handler(
                span_message="Error running tool (non-fatal)",
                span_message_for_json_decode_error="Error running tool",
                log_label="Tool",
            ),
            failure_error_function=failure_error_function,
            strict_json_schema=True,
            is_enabled=is_enabled,
            needs_approval=needs_approval,
            tool_origin=ToolOrigin(
                type=ToolOriginType.AGENT_AS_TOOL,
                agent_name=self.name,
                agent_tool_name=tool_name_resolved,
            ),
        )
        run_agent_tool._is_agent_tool = True
        if not tool_name:
            run_agent_tool._agent_tool_default_identity = (self.name, tool_name_resolved)
        run_agent_tool._agent_instance = self
        run_agent_tool._resolve_agent_tool_run_config = resolve_run_config

        return run_agent_tool

    async def get_system_prompt(self, run_context: RunContextWrapper[TContext]) -> str | None:
        prompt = await self._resolve_instructions(run_context)
        if self._component_plan.sandbox_tools is not None:
            # The sandbox places the listing before its capability and workspace sections.
            return prompt
        return await self._component_plan.append_instructions(prompt)

    async def _resolve_instructions(self, run_context: RunContextWrapper[TContext]) -> str | None:
        if isinstance(self.instructions, str):
            return self.instructions
        elif callable(self.instructions):
            _raise_if_stopped()
            sig = inspect.signature(self.instructions)
            params = list(sig.parameters.values())

            # Enforce exactly 2 parameters
            if len(params) != 2:
                raise TypeError(
                    f"'instructions' callable must accept exactly 2 arguments (context, agent), "
                    f"but got {len(params)}: {[p.name for p in params]}"
                )

            # Call once, then await if needed. Callable instances with async
            # ``__call__`` are not coroutine functions, so checking
            # ``iscoroutinefunction(self.instructions)`` would skip the await.
            result = self.instructions(run_context, self)
            if inspect.isawaitable(result):
                return await result
            return result

        elif self.instructions is not None:
            logger.error(
                "Instructions must be a string or a callable function, got %s",
                type(self.instructions).__name__,
            )

        return None

    async def get_prompt(
        self, run_context: RunContextWrapper[TContext]
    ) -> ResponsePromptParam | None:
        """Get the prompt for the agent."""
        from ._public_agent import get_public_agent

        return await PromptUtil.to_model_input(
            self.prompt,
            run_context,
            get_public_agent(self),
        )
