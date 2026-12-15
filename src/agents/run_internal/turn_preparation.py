from __future__ import annotations

import inspect
from collections.abc import Sequence
from typing import Any

from openai.types.responses.response_prompt_param import ResponsePromptParam

from .._tool_identity import resolve_tool_name_collisions
from ..agent import Agent
from ..agent_output import AgentOutputSchema, AgentOutputSchemaBase
from ..exceptions import UserError
from ..handoffs import Handoff, handoff
from ..items import InputItem, ProviderItem, RunItem, TResponseInputItem
from ..lifecycle import AgentHooksBase, RunHooks, RunHooksBase
from ..model_settings import ModelSettings
from ..models._plugins import bundled_plugin, run_plugin_for
from ..models.default_models import get_default_model_settings
from ..models.interface import Model
from ..run_config import CallModelData, ModelInputData, RunConfig, _current_input_queue
from ..run_context import RunContextWrapper, TContext
from ..tool import Tool
from ..tracing import SpanError
from ..util import _error_tracing
from ..util._asyncio_tasks import gather_with_cancel
from .agent_bindings import AgentBindings, _PreparedAdapter
from .tool_use_tracker import AgentToolUseTracker

__all__ = [
    "validate_run_hooks",
    "maybe_filter_model_input",
    "get_output_schema",
    "get_handoffs",
    "get_all_tools",
    "get_model",
    "get_model_settings",
]


def validate_run_hooks(
    hooks: RunHooksBase[Any, Agent[Any]] | AgentHooksBase[Any, Agent[Any]] | Any | None,
) -> RunHooks[Any]:
    """Normalize hooks input and enforce RunHooks type."""
    if hooks is None:
        return RunHooks[Any]()
    input_hook_type = type(hooks).__name__
    if isinstance(hooks, AgentHooksBase):
        raise TypeError(
            "Run hooks must be instances of RunHooks. "
            f"Received agent-scoped hooks ({input_hook_type}). "
            "Attach AgentHooks to an Agent via Agent(..., hooks=...)."
        )
    if not isinstance(hooks, RunHooksBase):
        raise TypeError(f"Run hooks must be instances of RunHooks. Received {input_hook_type}.")
    return hooks


async def maybe_filter_model_input(
    *,
    agent: Agent[TContext],
    run_config: RunConfig,
    context_wrapper: RunContextWrapper[TContext],
    input_items: list[TResponseInputItem],
    system_instructions: str | None,
) -> ModelInputData:
    """Apply optional call_model_input_filter to modify model input."""
    effective_instructions = system_instructions
    effective_input: list[TResponseInputItem] = input_items

    if run_config.call_model_input_filter is None:
        return ModelInputData(input=effective_input, instructions=effective_instructions)

    try:
        model_input = ModelInputData(
            input=effective_input.copy(),
            instructions=effective_instructions,
        )
        filter_payload: CallModelData[TContext] = CallModelData(
            model_data=model_input,
            agent=agent,
            context=context_wrapper.context,
        )
        maybe_updated = run_config.call_model_input_filter(filter_payload)
        updated = await maybe_updated if inspect.isawaitable(maybe_updated) else maybe_updated
        if not isinstance(updated, ModelInputData):
            raise UserError("call_model_input_filter must return a ModelInputData instance")
        return updated
    except Exception as e:
        _error_tracing.attach_error_to_current_span(
            SpanError(
                message="Error in call_model_input_filter",
                data={
                    "error": _error_tracing.get_trace_error(
                        trace_include_sensitive_data=run_config.trace_include_sensitive_data,
                        error_message=str(e),
                    )
                },
            )
        )
        raise


async def get_handoffs(agent: Agent[Any], context_wrapper: RunContextWrapper[Any]) -> list[Handoff]:
    """Return enabled handoffs for the agent."""
    handoffs = []
    for handoff_item in agent.handoffs:
        if isinstance(handoff_item, Handoff):
            handoffs.append(handoff_item)
        elif isinstance(handoff_item, Agent):
            handoffs.append(handoff(handoff_item))

    async def check_handoff_enabled(handoff_obj: Handoff) -> bool:
        attr = handoff_obj.is_enabled
        if isinstance(attr, bool):
            return attr
        res = attr(context_wrapper, agent)
        if inspect.isawaitable(res):
            return bool(await res)
        return bool(res)

    results = await gather_with_cancel(*(check_handoff_enabled(h) for h in handoffs))
    enabled: list[Handoff] = [h for h, ok in zip(handoffs, results, strict=False) if ok]
    return enabled


async def get_all_tools(agent: Agent[Any], context_wrapper: RunContextWrapper[Any]) -> list[Tool]:
    """Fetch all tools available to the agent."""
    return await agent.get_all_tools(context_wrapper)


def resolve_turn_tools(
    bindings: AgentBindings[Any],
    run_config: RunConfig,
    tools: list[Tool],
    handoffs: list[Handoff],
) -> tuple[list[Tool], list[Handoff]]:
    """Check run-local tools against enabled handoffs before resolving name collisions."""
    defaults = bindings.base_settings
    plugin = run_plugin_for(defaults, run_config.model_settings)
    if plugin is not None:
        settings = defaults.resolve(bindings.model_settings_overrides).resolve(
            run_config.model_settings
        )
        wake_events = [run_config.wake_event] if run_config.wake_event is not None else []
        if (queue := _current_input_queue.get()) is not None and queue._available is not None:
            wake_events.append(queue._available)
        tools = plugin.prepare_tools(
            tools, settings, wake_events, [item.tool_name for item in handoffs]
        )
    return resolve_tool_name_collisions(
        tools, handoffs, collision_policy=run_config.tool_name_collision_policy
    )


def get_output_schema(agent: Agent[Any]) -> AgentOutputSchemaBase | None:
    """Return the resolved output schema for the agent, if any."""
    if agent.output_type is None or agent.output_type is str:
        return None
    elif isinstance(agent.output_type, AgentOutputSchemaBase):
        return agent.output_type

    return AgentOutputSchema(agent.output_type)


def get_model(agent: Agent[Any], run_config: RunConfig) -> Model:
    """Resolve the model instance for this run."""
    if isinstance(run_config.model, Model):
        return run_config.model
    elif isinstance(run_config.model, str):
        return run_config.model_provider.get_model(run_config.model)
    elif isinstance(agent.model, Model):
        return agent.model

    return run_config.model_provider.get_model(agent.model)


def _model_settings_for_resolved_name(
    agent: Agent[Any], run_config: RunConfig, model: Model
) -> ModelSettings:
    selection = run_config.model if run_config.model is not None else agent.model
    if isinstance(selection, Model):
        return ModelSettings()
    if isinstance(selection, str) and "/" not in selection:
        return get_default_model_settings(selection)
    defaults = model.get_default_model_settings()
    if defaults is not None:
        return defaults
    if isinstance(selection, str):
        return get_default_model_settings(selection)
    return agent.model_settings


def needs_adapter_defaults(agent: Agent[Any], run_config: RunConfig) -> bool:
    """Only a provider-selected model can supply implicit execution settings."""
    selection = run_config.model if run_config.model is not None else agent.model
    return (selection is None or isinstance(selection, str) and "/" in selection) and (
        agent._uses_implicit_model_settings()
    )


def plugin_needs_adapter_defaults(agent: Agent[Any], run_config: RunConfig) -> bool:
    return needs_adapter_defaults(agent, run_config) and (
        bundled_plugin.enabled(None, run_config.model_settings) is None
    )


def prepare_adapter_defaults(
    bindings: AgentBindings[TContext],
    run_config: RunConfig,
    tracker: AgentToolUseTracker,
    *,
    allow_lookup: bool = True,
    require_adapter: bool = False,
) -> Model | None:
    """Reuse an unconsumed selection unless a hook changed its source."""
    agent = bindings.public_agent
    name = run_config.model if run_config.model is not None else agent.model
    provider = run_config.model_provider
    selected = bindings.turn_model.adapter
    if (
        selected is not None
        and selected.agent is agent
        and selected.provider is provider
        and not isinstance(name, Model)
        and selected.name == name
    ):
        return selected.model
    bindings.turn_model.adapter = None
    if isinstance(name, Model):
        return name
    if not allow_lookup or (not require_adapter and not needs_adapter_defaults(agent, run_config)):
        return None
    model = provider.get_model(name)
    tracker.record_model(model)
    defaults = (
        _model_settings_for_resolved_name(agent, run_config, model)
        if agent._uses_implicit_model_settings()
        else agent.model_settings
    )
    bindings.turn_model.adapter = _PreparedAdapter(agent, provider, name, model, defaults)
    return model


def has_provider_history(
    original_input: str | Sequence[TResponseInputItem],
    history: Sequence[RunItem] = (),
) -> bool:
    """Replayed provider data may need a continuation after start hooks run."""
    return any(
        isinstance(item, ProviderItem)
        or (isinstance(item, InputItem) and bundled_plugin.is_replay_input(item.raw_item))
        for item in reversed(history)
    ) or (
        not isinstance(original_input, str)
        and any(bundled_plugin.is_replay_input(item) for item in original_input)
    )


def get_model_settings(
    agent: Agent[Any],
    run_config: RunConfig,
    model: Model,
    *,
    prepared_overrides: ModelSettings | None = None,
    model_defaults: ModelSettings | None = None,
    prompt: ResponsePromptParam | None = None,
    has_tools: bool = False,
) -> ModelSettings:
    """Resolve model settings, keeping implicit defaults aligned with the resolved model name."""
    settings = agent.model_settings
    if agent._uses_implicit_model_settings():
        settings = model_defaults or _model_settings_for_resolved_name(agent, run_config, model)

    implicit_fields = agent._implicit_request_fields()
    for override in (prepared_overrides, run_config.model_settings):
        if override is not None:
            settings = settings.resolve(override)
            implicit_fields = {name for name in implicit_fields if getattr(override, name) is None}
    implicit_fields = {name for name in implicit_fields if getattr(settings, name) is not None}
    if not implicit_fields:
        return settings
    return model._get_request_settings(
        settings, prompt=prompt, has_tools=has_tools, implicit_fields=implicit_fields
    )
