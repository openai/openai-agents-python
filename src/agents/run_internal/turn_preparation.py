from __future__ import annotations

import inspect
from copy import deepcopy
from typing import Any

from openai.types.responses.response_prompt_param import ResponsePromptParam

from ..agent import Agent
from ..agent_output import AgentOutputSchema, AgentOutputSchemaBase
from ..exceptions import PluginConflictError, UserError
from ..handoffs import Handoff, handoff
from ..items import ItemHelpers, TResponseInputItem
from ..lifecycle import AgentHooksBase, RunHooks, RunHooksBase
from ..model_settings import ModelSettings
from ..models.default_models import get_default_model_settings
from ..models.interface import Model
from ..plugins import ModelPatch, PluginContext
from ..run_config import CallModelData, ModelInputData, RunConfig
from ..run_context import RunContextWrapper, TContext
from ..tool import Tool
from ..tracing import SpanError
from ..util import _error_tracing
from ..util._asyncio_tasks import gather_with_cancel
from .plugin_scope import plugin_failure
from .plugin_tool_wrappers import validate_tool_wrappers
from .plugins import (
    InstalledPlugin,
    active_plugins,
    check_plugin_dispatch,
    invoke_hook,
    report_event,
)
from .run_cancellation import _raise_if_stopped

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


async def _read_model_patch(
    entry: InstalledPlugin, ctx: PluginContext[TContext], prepared: ModelInputData
) -> ModelPatch | None:
    callback = entry.plugin.before_model
    if callback is None:
        return None

    async def read(ctx: PluginContext[TContext], request: ModelInputData) -> ModelPatch | None:
        value = callback(ctx, deepcopy(request))
        patch = await value if inspect.isawaitable(value) else value
        if not isinstance(patch, ModelPatch):
            return patch
        # Read publisher fields and iterators inside the callback's error boundary.
        items = patch.input
        return ModelPatch(
            instructions=patch.instructions,
            append_instructions=patch.append_instructions,
            input=ItemHelpers.input_to_new_input_list(items) if items is not None else None,
        )

    def validate(patch: ModelPatch | None) -> None:
        if patch is not None and type(patch) is not ModelPatch:
            report_event(entry, ctx, "before_model", "failed")
            raise plugin_failure(
                f"{entry.label} must return a ModelPatch or None from before_model."
            )

    return await invoke_hook(entry, ctx, "before_model", read, prepared, accept=validate)


async def _apply_model_patches(
    agent: Agent[TContext],
    wrapper: RunContextWrapper[TContext],
    prepared: ModelInputData,
    *,
    guarded_server_history: bool,
) -> ModelInputData:
    owners: dict[str, InstalledPlugin] = {}
    edits: list[tuple[InstalledPlugin, PluginContext[TContext]]] = []
    additions: list[str] = []
    instructions, items = prepared.instructions, prepared.input
    for entry, ctx in active_plugins(agent, wrapper):
        patch = await _read_model_patch(entry, ctx, prepared)
        if patch is None:
            continue

        for name in ("instructions", "input"):
            if getattr(patch, name) is None:
                continue
            if previous := owners.get(name):
                remedy = "Keep one replacement for this field."
                if name == "instructions":
                    remedy += " Use append_instructions to add an instruction."
                raise plugin_failure(
                    f"{previous.label} and {entry.label} both replace {name} "
                    f"in before_model on turn {ctx.turn}. {remedy}",
                    PluginConflictError,
                )
            owners[name] = entry

        if patch.instructions is not None:
            instructions = patch.instructions
        if patch.input is not None:
            if guarded_server_history:
                raise plugin_failure(
                    f"{entry.label} replaces input that a later handoff guardrail "
                    "cannot reconstruct from server history. Use local history for this edit."
                )
            items = patch.input
        if patch.append_instructions:
            additions.append(patch.append_instructions)
        if patch.instructions is not None or patch.input is not None or patch.append_instructions:
            edits.append((entry, ctx))

    if not edits:
        return prepared
    if additions:
        if instructions:
            additions.insert(0, instructions)
        instructions = "\n".join(additions)
    for entry, ctx in edits:
        report_event(entry, ctx, "before_model", "patched")
        check_plugin_dispatch()
    return ModelInputData(input=items, instructions=instructions)


async def maybe_filter_model_input(
    *,
    agent: Agent[TContext],
    run_config: RunConfig,
    context_wrapper: RunContextWrapper[TContext],
    input_items: list[TResponseInputItem],
    system_instructions: str | None,
    server_managed: bool = False,
) -> ModelInputData:
    """Prepare one logical request before entering the provider retry loop."""
    model_input = await _apply_model_patches(
        agent,
        context_wrapper,
        ModelInputData(input=input_items, instructions=system_instructions),
        guarded_server_history=server_managed and run_config.run_handoff_input_guardrails,
    )

    if run_config.call_model_input_filter is None:
        return model_input

    try:
        model_input.input = model_input.input.copy()
        filter_payload: CallModelData[TContext] = CallModelData(
            model_data=model_input,
            agent=agent,
            context=context_wrapper.context,
        )
        _raise_if_stopped()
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
        _raise_if_stopped()
        res = attr(context_wrapper, agent)
        if inspect.isawaitable(res):
            return bool(await res)
        return bool(res)

    results = await gather_with_cancel(*(check_handoff_enabled(h) for h in handoffs))
    enabled: list[Handoff] = [h for h, ok in zip(handoffs, results, strict=False) if ok]
    return enabled


async def get_all_tools(agent: Agent[Any], context_wrapper: RunContextWrapper[Any]) -> list[Tool]:
    """Fetch all tools available to the agent."""
    _raise_if_stopped()
    tools = await agent.get_all_tools(context_wrapper)
    validate_tool_wrappers(agent, context_wrapper, tools)
    return tools


def get_output_schema(agent: Agent[Any]) -> AgentOutputSchemaBase | None:
    """Return the resolved output schema for the agent, if any."""
    if agent.output_type is None or agent.output_type is str:
        return None
    _raise_if_stopped()
    if isinstance(agent.output_type, AgentOutputSchemaBase):
        return agent.output_type

    return AgentOutputSchema(agent.output_type)


def get_model(agent: Agent[Any], run_config: RunConfig) -> Model:
    """Resolve the model instance for this run."""
    _raise_if_stopped()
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


def get_model_settings(
    agent: Agent[Any],
    run_config: RunConfig,
    model: Model,
    *,
    prepared_overrides: ModelSettings | None = None,
    prompt: ResponsePromptParam | None = None,
    has_tools: bool = False,
) -> ModelSettings:
    """Resolve model settings, keeping implicit defaults aligned with the resolved model name."""
    settings = agent.model_settings
    if agent._uses_implicit_model_settings():
        settings = _model_settings_for_resolved_name(agent, run_config, model)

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
