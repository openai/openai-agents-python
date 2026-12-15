from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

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
from ..run_config import CallModelData, ModelInputData, RunConfig
from ..run_context import RunContextWrapper, TContext
from ..tool import Tool
from ..tracing import SpanError
from ..util import _error_tracing
from ..util._asyncio_tasks import gather_with_cancel

if TYPE_CHECKING:
    from openai.types.responses import ResponseOutputMessage

    from ..models._run_context import _CheckedModelError, _ModelResponseCheck
    from ..result import RunResult, RunResultStreaming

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


@dataclass
class _CheckedInputFilter:
    """Carry a result check through inherited Agent.as_tool runs."""

    apply: Callable[[CallModelData[Any]], Awaitable[ModelInputData]]
    check_agent_tool_result: Callable[[RunResult | RunResultStreaming], None]
    before_dispatch: Callable[[], Awaitable[None]]
    before_worker: Callable[[], None]
    check_tool_error: Callable[[BaseException], None]
    on_pending_approval: Callable[[], None]
    check_final_message: Callable[[ResponseOutputMessage], None]
    on_renewal_failure: Callable[[str], None] | None = field(default=None, kw_only=True)
    original_tool_owner: Callable[[object, Tool], Agent[Any] | None] | None = field(
        default=None, kw_only=True
    )

    def __call__(self, call: CallModelData[Any]) -> Awaitable[ModelInputData]:
        return self.apply(call)


@dataclass
class _CheckedModelInput(ModelInputData):
    """Prepare an opt-in request and validate it at each dispatch."""

    prepare_settings: Callable[[Model, ModelSettings, list[Tool]], ModelSettings]
    before_attempt: Callable[
        [list[TResponseInputItem], ModelSettings], Awaitable[_ModelResponseCheck]
    ]
    check_response: Callable[[ModelResponse, list[Tool]], Awaitable[None]]
    reject_incomplete: Callable[[object], _CheckedModelError]


def _has_opaque_history(items: list[TResponseInputItem], settings: ModelSettings) -> bool:
    """Check for input overrides or server references outside the prepared history."""
    extra_args = settings.extra_args or {}
    overrides = (extra_args, settings.extra_body, extra_args.get("extra_body"))
    history_keys = {"conversation", "previous_response_id", "input", "messages"}
    if any(isinstance(body, Mapping) and not history_keys.isdisjoint(body) for body in overrides):
        return True
    # An item reference can omit its type. Its ID names content held on the server.
    return any(
        isinstance(item, Mapping)
        and (
            item.get("type") == "item_reference"
            or (item.get("type") is None and "id" in item and "role" not in item)
        )
        for item in items
    )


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
