from __future__ import annotations

import inspect
from typing import Any

from openai.types.responses.response_prompt_param import ResponsePromptParam

from ..agent import Agent
from ..agent_output import AgentOutputSchema, AgentOutputSchemaBase
from ..exceptions import UserError
from ..handoffs import Handoff, handoff
from ..items import ModelResponse, TResponseInputItem
from ..lifecycle import AgentHooksBase, RunHooks, RunHooksBase
from ..model_settings import ModelSettings
from ..models.default_models import get_default_model_settings
from ..models.interface import Model
from ..plugins import _check_plugin_tools
from ..run_config import CallModelData, ModelInputData, RunConfig
from ..run_context import RunContextWrapper, TContext
from ..tool import Tool
from ..tracing import SpanError
from ..util import _coro, _error_tracing
from ..util._asyncio_tasks import gather_with_cancel
from .agent_tool_configuration import check_tool_enabled
from .plugins import active_plugin_check, prepare_model_input
from .run_cancellation import _callback_admission, _guarded_callback, _raise_if_stopped

__all__ = [
    "validate_run_hooks",
    "maybe_filter_model_input",
    "run_llm_end_hooks",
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
    server_managed: bool = False,
) -> ModelInputData:
    """Apply optional call_model_input_filter to modify model input."""
    prepared = await prepare_model_input(
        agent,
        context_wrapper,
        ModelInputData(input=input_items, instructions=system_instructions),
        server_managed=server_managed,
        guarded_handoffs=run_config.run_handoff_input_guardrails,
    )

    if run_config.call_model_input_filter is None:
        return prepared

    check = active_plugin_check(agent)
    try:
        model_input = ModelInputData(
            input=prepared.input.copy(),
            instructions=prepared.instructions,
        )
        filter_payload: CallModelData[TContext] = CallModelData(
            model_data=model_input,
            agent=agent,
            context=context_wrapper.context,
        )
        with _callback_admission(check):
            _raise_if_stopped()
            maybe_updated = run_config.call_model_input_filter(filter_payload)
            updated = await maybe_updated if inspect.isawaitable(maybe_updated) else maybe_updated
            if not isinstance(updated, ModelInputData):
                raise UserError("call_model_input_filter must return a ModelInputData instance")
            return updated
    except Exception as e:
        # A live input verdict is not an exception raised by the app's filter.
        if check is not None:
            check()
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


async def run_llm_end_hooks(
    agent: Agent[TContext],
    hooks: RunHooks[TContext],
    context_wrapper: RunContextWrapper[TContext],
    response: ModelResponse,
) -> None:
    """Notify both observers after accepting a response, including on resume."""
    check = active_plugin_check(agent)
    await gather_with_cancel(
        _guarded_callback(check, agent.hooks.on_llm_end)(context_wrapper, agent, response)
        if agent.hooks is not None
        else _coro.noop_coroutine(),
        _guarded_callback(check, hooks.on_llm_end)(context_wrapper, agent, response),
    )


async def get_handoffs(agent: Agent[Any], context_wrapper: RunContextWrapper[Any]) -> list[Handoff]:
    """Return enabled handoffs for the agent."""
    handoffs = []
    for handoff_item in agent.handoffs:
        if isinstance(handoff_item, Handoff):
            handoffs.append(handoff_item)
        elif isinstance(handoff_item, Agent):
            handoffs.append(handoff(handoff_item))

    check = active_plugin_check(agent)
    results = await gather_with_cancel(
        *(check_tool_enabled(h, context_wrapper, agent, check) for h in handoffs)
    )
    enabled: list[Handoff] = [h for h, ok in zip(handoffs, results, strict=False) if ok]
    if enabled and agent.plugins:
        _check_plugin_tools(agent.plugins, handoff_names=(h.tool_name for h in enabled))
    return enabled


async def get_all_tools(agent: Agent[Any], context_wrapper: RunContextWrapper[Any]) -> list[Tool]:
    """Fetch all tools available to the agent."""
    _raise_if_stopped()
    return await agent.get_all_tools(context_wrapper)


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
