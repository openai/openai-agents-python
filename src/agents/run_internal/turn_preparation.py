from __future__ import annotations

import inspect
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from openai.types.responses.response_prompt_param import ResponsePromptParam

from .._public_agent import get_public_agent
from ..agent import Agent
from ..agent_output import AgentOutputSchema, AgentOutputSchemaBase
from ..exceptions import UserError
from ..handoffs import Handoff, handoff
from ..items import TResponseInputItem
from ..lifecycle import AgentHooksBase, RunHooks, RunHooksBase
from ..model_settings import ModelSettings
from ..models.default_models import get_default_model_settings
from ..models.interface import Model, ModelProvider
from ..run_config import CallModelData, ModelInputData, RunConfig
from ..run_context import RunContextWrapper, TContext
from ..tool import Tool
from ..tracing import SpanError
from ..util import _error_tracing
from ..util._asyncio_tasks import gather_with_cancel
from .agent_bindings import AgentBindings
from .run_cancellation import _raise_if_stopped
from .tool_use_tracker import AgentToolUseTracker

__all__ = [
    "validate_run_hooks",
    "maybe_filter_model_input",
    "get_output_schema",
    "get_handoffs",
    "get_all_tools",
    "get_model",
    "get_model_selection",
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
        res = attr(context_wrapper, get_public_agent(agent))
        if inspect.isawaitable(res):
            return bool(await res)
        return bool(res)

    results = await gather_with_cancel(*(check_handoff_enabled(h) for h in handoffs))
    enabled: list[Handoff] = [h for h, ok in zip(handoffs, results, strict=False) if ok]
    agent._skill_plan.check_handoffs(h.tool_name for h in enabled)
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


def get_model_selection(agent: Agent[Any], run_config: RunConfig) -> Model | str | None:
    """Return the configured model instance or provider lookup name."""
    return run_config.model if run_config.model is not None else agent.model


def get_model(agent: Agent[Any], run_config: RunConfig) -> Model:
    """Resolve the model instance for this run."""
    _raise_if_stopped()
    selection = get_model_selection(agent, run_config)
    if isinstance(selection, Model):
        return selection
    return run_config.model_provider.get_model(selection)


@dataclass(repr=False)
class RenewalWorker:
    """Keep the adapter checked before an approved action for the next turn only."""

    bindings: AgentBindings[Any]
    config: RunConfig
    tracker: AgentToolUseTracker
    resolved: tuple[Model | str | None, ModelProvider, Model] | None = None

    def matches(self, agent: Agent[Any], config: RunConfig) -> bool:
        if self.resolved is None or agent is not self.bindings.execution_agent:
            return False
        previous, provider, _ = self.resolved
        selection = get_model_selection(agent, config)
        if isinstance(previous, Model):
            return selection is previous
        return provider is config.model_provider and (
            previous is selection or (isinstance(selection, str) and previous == selection)
        )

    def validate(self, items: Sequence[TResponseInputItem]) -> None:
        agent = self.bindings.execution_agent
        if self.resolved is None:
            selection = get_model_selection(agent, self.config)
            provider = self.config.model_provider
            model = get_model(agent, self.config)
            self.tracker.record_model(model)
            self.resolved = selection, provider, model
        if not self.matches(agent, self.config):
            raise UserError("Persistent reasoning model selection changed before tool execution.")
        model = self.resolved[2]
        # Custom models own their checkpoint semantics and need not have a native deadline.
        if reject := getattr(type(model), "_reject_persistent_reasoning", None):
            reject(self.bindings.public_agent.model_settings, items)
        elif require := getattr(type(model), "_require_deadline", None):
            settings = get_model_settings(
                self.bindings.public_agent,
                self.config,
                model,
                prepared_overrides=self.bindings.model_settings_overrides,
            )
            require(settings, items=items)


def _model_settings_for_resolved_name(
    agent: Agent[Any], run_config: RunConfig, model: Model
) -> ModelSettings:
    selection = get_model_selection(agent, run_config)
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
            settings = settings._resolve_for_run(override)
            implicit_fields = {name for name in implicit_fields if getattr(override, name) is None}
    if get_model_selection(agent, run_config) is not None:
        implicit_fields = {name for name in implicit_fields if getattr(settings, name) is not None}
    elif settings.reasoning is None:
        # The default model may need an effort for sampling set on either the agent or the run.
        implicit_fields.add("reasoning")
    if not implicit_fields:
        return settings
    return model._get_request_settings(
        settings, prompt=prompt, has_tools=has_tools, implicit_fields=implicit_fields
    )
