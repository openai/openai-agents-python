"""Compose installed plugins at the runner's existing filters, hooks and tool boundaries."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Literal

from .._run_state_agent_identity import _iter_agent_graph
from ..agent import Agent
from ..exceptions import UserError
from ..items import ItemHelpers, ModelResponse, TResponseInputItem
from ..lifecycle import RunHooks
from ..models.interface import Model
from ..plugins import ModelAttempt, ModelCall, ModelPatch, Plugin, PluginChange, ToolCall
from ..run_config import ModelInputData, RunConfig
from ..run_context import AgentHookContext, RunContextWrapper
from ..tool import FunctionTool, Tool
from ..usage import Usage
from .run_cancellation import _raise_if_stopped


def uses_plugins(agent: Agent[Any], config: RunConfig) -> bool:
    """Start cancellation tracking at the root, even for a child-only installation."""
    if config.plugins:
        return True
    for current in _iter_agent_graph(agent):
        for tool in current.tools:
            if isinstance(tool, FunctionTool) and tool._resolve_agent_tool_run_config is not None:
                child = tool._resolve_agent_tool_run_config(None)
                if child is not None and child.plugins:
                    return True
    return False


async def apply_model_plugins(
    config: RunConfig,
    agent_name: str,
    turn: int,
    context: Any,
    instructions: str | None,
    items: list[TResponseInputItem],
) -> ModelInputData:
    """Collect patches against the same baseline. Don't report partial, conflicting writes."""
    result = ModelInputData(input=items, instructions=instructions)
    changes: dict[str, PluginChange] = {}

    def record(writer: Plugin, field: Literal["instructions", "input"]) -> None:
        if previous := changes.get(field):
            raise UserError(
                f"Plugin conflict on {field} at turn {turn}: {previous.plugin}@{previous.version} "
                f"and {writer.name}@{writer.version}. Configure only one writer for this field."
            )
        changes[field] = PluginChange(writer.name, writer.version, field, turn, agent_name)

    for plugin in config.plugins:
        if plugin.before_model is None:
            continue
        _raise_if_stopped()
        request = ModelCall(
            agent_name, turn, context, instructions, ItemHelpers.input_to_new_input_list(items)
        )
        proposal = plugin.before_model(request)
        patch = await proposal if inspect.isawaitable(proposal) else proposal
        _raise_if_stopped()
        if patch is None:
            continue
        if not isinstance(patch, ModelPatch):
            raise UserError(f"{plugin.name}.before_model must return a ModelPatch or None.")
        if patch.instructions is not None:
            record(plugin, "instructions")
            result.instructions = patch.instructions
        if patch.input is not None:
            record(plugin, "input")
            # The app filter can edit nested items; a plugin may reuse a template across runs.
            result.input = ItemHelpers.input_to_new_input_list(patch.input)

    if config.on_plugin_change is not None:
        for change in changes.values():
            _raise_if_stopped()
            config.on_plugin_change(change)
    return result


def model_for_attempt(
    plugins: Sequence[Plugin],
    model: Model,
    report_stream_usage: Callable[[Usage], None] | None = None,
) -> Model:
    """Decorate only the invocation. Provider identity and cleanup stay with the runner."""
    for plugin in plugins:
        if plugin.wrap_model is not None:
            _raise_if_stopped()
            wrapped = plugin.wrap_model(ModelAttempt(model, report_stream_usage))
            _raise_if_stopped()
            return wrapped
    return model


async def wrap_tool(
    plugins: Sequence[Plugin],
    call: ToolCall,
    invoke: Callable[[], Awaitable[Any]],
) -> Any:
    """Wrap only the handler. Keep timeout, approvals and guardrails under runner control."""
    owner = asyncio.current_task()
    chain = iter(plugins)

    async def dispatch() -> Any:
        _raise_if_stopped()
        plugin = next(chain, None)
        if plugin is None or plugin.wrap_tool is None:
            return await invoke()
        available = True

        async def call_next() -> Any:
            nonlocal available
            if not available or asyncio.current_task() is not owner:
                raise UserError(
                    f"{plugin.name} must await call_next() directly, at most once, "
                    "before returning from wrap_tool."
                )
            available = False
            return await dispatch()

        try:
            return await plugin.wrap_tool(call, call_next)
        finally:
            available = False

    return await dispatch()


def compose_hooks(app: RunHooks[Any], plugins: Sequence[Plugin]) -> RunHooks[Any]:
    observers = [p.create_hooks() for p in plugins if p.create_hooks is not None]
    return _PluginHooks([app, *observers]) if observers else app


class _PluginHooks(RunHooks[Any]):
    """Forward existing lifecycle events without redispatching agent-scoped hooks."""

    def __init__(self, hooks: list[RunHooks[Any]]):
        self.hooks = hooks

    async def on_agent_start(self, context: AgentHookContext[Any], agent: Agent[Any]) -> None:
        for hook in self.hooks:
            _raise_if_stopped()
            await hook.on_agent_start(context, agent)
            _raise_if_stopped()

    async def on_agent_end(
        self, context: AgentHookContext[Any], agent: Agent[Any], output: Any
    ) -> None:
        for hook in self.hooks:
            await hook.on_agent_end(context, agent, output)

    async def on_llm_start(
        self,
        context: RunContextWrapper[Any],
        agent: Agent[Any],
        system_prompt: str | None,
        input_items: list[TResponseInputItem],
    ) -> None:
        for index, hook in enumerate(self.hooks):
            _raise_if_stopped()
            # The app sees the live request. Each observer gets a detached copy.
            items = input_items if index == 0 else ItemHelpers.input_to_new_input_list(input_items)
            await hook.on_llm_start(context, agent, system_prompt, items)
            _raise_if_stopped()

    async def on_llm_end(
        self, context: RunContextWrapper[Any], agent: Agent[Any], response: ModelResponse
    ) -> None:
        for hook in self.hooks:
            await hook.on_llm_end(context, agent, response)

    async def on_tool_start(
        self, context: RunContextWrapper[Any], agent: Agent[Any], tool: Tool
    ) -> None:
        for hook in self.hooks:
            _raise_if_stopped()
            await hook.on_tool_start(context, agent, tool)

    async def on_tool_end(
        self, context: RunContextWrapper[Any], agent: Agent[Any], tool: Tool, result: object
    ) -> None:
        for hook in self.hooks:
            await hook.on_tool_end(context, agent, tool, result)

    async def on_handoff(
        self, context: RunContextWrapper[Any], from_agent: Agent[Any], to_agent: Agent[Any]
    ) -> None:
        for hook in self.hooks:
            _raise_if_stopped()
            await hook.on_handoff(context, from_agent, to_agent)
