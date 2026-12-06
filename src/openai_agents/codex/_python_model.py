"""Adapt the established Model contract to alpha's in-process transport."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import replace
from typing import Any

from openai.types.shared import Reasoning

from openai_agents.classic.items import ModelResponse
from openai_agents.classic.model_settings import ModelSettings
from openai_agents.classic.models._response_terminal import require_completed_response
from openai_agents.classic.models._retry_runtime import (
    provider_managed_retries_disabled,
    websocket_pre_event_retries_disabled,
)
from openai_agents.classic.models.interface import Model, ModelTracing
from openai_agents.classic.run_internal.model_retry import (
    _await_model_attempt,
    _close_async_iterator_quietly,
)
from openai_agents.classic.tool import FunctionTool
from openai_agents.classic.usage import Usage
from openai_agents.codex.errors import RunError
from openai_agents.codex.provider import ClassicProvider, ModelRoute


async def _no_dispatch(*_args: object) -> None:
    raise RuntimeError("Only the session may invoke this function")


def _tool_specs(specs: list[dict[str, Any]]) -> list[FunctionTool]:
    return [
        FunctionTool(
            name=spec["name"],
            description=spec["description"],
            params_json_schema=spec["inputSchema"],
            strict_json_schema=False,
            on_invoke_tool=_no_dispatch,
        )
        for spec in specs
    ]


class _UnsupportedSettings(RunError):
    """Only SDK-defined field names may leave the provider task."""

    def __init__(self, fields: list[str]) -> None:
        super().__init__("Unsupported model settings", code="unsupported_model")
        self.fields = tuple(fields)


def _check_transport(
    provider: ClassicProvider,
    model: Model,
    grant: ModelRoute,
    settings: ModelSettings,
    *,
    has_tools: bool,
) -> None:
    """Stop before a built-in adapter can quietly omit a requested setting."""
    from openai_agents.classic.models.openai_chatcompletions import OpenAIChatCompletionsModel
    from openai_agents.classic.models.openai_responses import OpenAIResponsesModel

    effort = getattr(settings.reasoning, "effort", None)
    if (
        effort is None
        and isinstance(model, OpenAIChatCompletionsModel)
        and model._tools_require_non_reasoning_mode(has_tools)
    ):
        # The adapter adds this value to the outgoing request when tools are present.
        effort = "none"
    unsupported = grant._unsupported(
        effort=effort,
        summary=getattr(settings.reasoning, "summary", None),
        verbosity=settings.verbosity,
        tier=(settings.extra_args or {}).get("service_tier"),
    )
    if grant.reasoning_efforts is None and getattr(settings.reasoning, "effort", None) in (
        "ultra",
        "persistent",
    ):
        unsupported.append("reasoning.effort")
    if isinstance(model, (OpenAIChatCompletionsModel, OpenAIResponsesModel)):
        if model.model != (grant.expected_adapter_model or grant.name):
            unsupported.append("model")
    adapter = model._provider_adapter()
    if adapter is not None:
        if adapter[1] != (grant.expected_adapter_model or grant.name):
            unsupported.append("model")
        if settings.prompt_cache_options is not None:
            unsupported.append("prompt_cache_options")
        if adapter[0] == "chat_completions":
            unsupported.extend(
                key
                for key in ("verbosity", "prompt_cache_retention")
                if getattr(settings, key) is not None
            )
    if (
        grant.supports_reasoning_summary is False
        and getattr(settings.reasoning, "generate_summary", None) is not None
    ):
        unsupported.append("reasoning.generate_summary")
    if isinstance(model, OpenAIResponsesModel) or (adapter and adapter[0] == "responses"):
        unsupported.extend(
            key
            for key in ("frequency_penalty", "presence_penalty", "include_usage")
            if getattr(settings, key) is not None
        )
    elif isinstance(model, OpenAIChatCompletionsModel) or adapter:
        unsupported.extend(
            key for key in ("response_include", "truncation") if getattr(settings, key) is not None
        )
        if not provider.stream and settings.include_usage is not None:
            unsupported.append("include_usage")
        unsupported.extend(
            f"reasoning.{key}"
            for key in ("mode", "context", "summary", "generate_summary")
            if getattr(settings.reasoning, key, None) is not None
        )
    if unsupported:
        raise _UnsupportedSettings(list(dict.fromkeys(unsupported)))


def _check_settings(provider: ClassicProvider, settings: ModelSettings) -> None:
    if settings.store or settings.context_management:
        raise RunError("Provider history requires a separate grant", code="unsupported_storage")
    if settings.retry is not None and settings.retry.max_retries:
        raise RunError("Python route retries are unavailable", code="unsupported_model")
    # Standard settings own these values. Extras must never replace them, even
    # when an application allows the same spelling with different punctuation.
    reserved = {
        "input",
        "instructions",
        "metadata",
        "clientmetadata",
        "messages",
        "model",
        "tools",
        "toolchoice",
        "paralleltoolcalls",
        "store",
        "conversation",
        "previousresponseid",
        "prompt",
        "stream",
        "background",
        "text",
        "responseformat",
        "contextmanagement",
        "truncation",
        "authorization",
        "proxyauthorization",
        "apikey",
        "apibase",
        "customllmprovider",
        "fallbacks",
        "numretries",
        "xapikey",
        "openaiorganization",
        "openaiproject",
        "host",
        "cookie",
        "baseurl",
        "url",
        "maxretries",
        "timeout",
        "extraargs",
        "extrabody",
        "extraheaders",
        "extraquery",
        "temperature",
        "topp",
        "presencepenalty",
        "frequencypenalty",
        "toplogprobs",
        "promptcacheretention",
        "promptcacheoptions",
        "verbosity",
        "servicetier",
        "reasoning",
        "reasoningeffort",
        "include",
        "streamoptions",
        "maxoutputtokens",
        "maxtokens",
        "maxcompletiontokens",
        "n",
        "functions",
        "functioncall",
        "modalities",
    }
    for name, extras in (
        ("extra_args", settings.extra_args),
        ("extra_body", settings.extra_body),
        ("extra_query", settings.extra_query),
        ("extra_headers", settings.extra_headers),
    ):
        if extras is None:
            continue
        if not isinstance(extras, Mapping):
            raise RunError("Unapproved or conflicting provider option", code="invalid_input")
        for key, value in extras.items():
            if key not in provider.allowed_extras:
                raise RunError("Unapproved or conflicting provider option", code="invalid_input")
            # ModelSettings has no service-tier field. Only this spelling and
            # channel reach the per-model capability check in _check_transport.
            if name == "extra_args" and key == "service_tier":
                if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", value):
                    raise RunError("Invalid service tier", code="invalid_input")
            elif key.lower().replace("_", "").replace("-", "") in reserved:
                raise RunError("Unapproved or conflicting provider option", code="invalid_input")


def _preference_layer(settings: ModelSettings, values: dict[str, Any]) -> ModelSettings:
    effort = values.get("reasoning_effort")
    summary = values.get("reasoning_summary")
    if summary or effort:
        # The installed HTTP client may predate a provider's declared effort
        # levels. These values come from the agent or the verified catalog.
        # Keep the other reasoning fields when just one preference changes.
        changes = {}
        if effort is not None:
            changes["effort"] = effort
        if summary is not None:
            changes["summary"] = summary
        settings = replace(
            settings, reasoning=(settings.reasoning or Reasoning()).model_copy(update=changes)
        )
    return settings


def _prepare(
    provider: ClassicProvider, model: Model, grant: ModelRoute, params: dict[str, Any], step: int
) -> ModelSettings:
    settings = deepcopy(model.get_default_model_settings() or ModelSettings())
    adapter = model._provider_adapter()
    if grant.supports_verbosity is False or (adapter and adapter[0] == "chat_completions"):
        settings = replace(settings, verbosity=None)
    if (
        grant.reasoning_efforts is not None
        and settings.reasoning is not None
        and (settings.reasoning.effort not in grant.reasoning_efforts)
    ):
        settings = replace(
            settings, reasoning=settings.reasoning.model_copy(update={"effort": None})
        )
    if grant.default_reasoning_effort is not None:
        settings = _preference_layer(settings, {"reasoning_effort": grant.default_reasoning_effort})
    settings = settings.resolve(deepcopy(provider.model_settings))
    settings = _preference_layer(settings, params)
    if provider.reset_tool_choice and step > 1 and settings.tool_choice != "none":
        settings = replace(settings, tool_choice=None)
    _check_settings(provider, settings)
    # Check the fully resolved settings before any request or protected input leaves the SDK.
    _check_transport(provider, model, grant, settings, has_tools=bool(params.get("dynamic_tools")))
    return replace(settings, store=False)


async def _generate(
    provider: ClassicProvider,
    model: Model,
    settings: ModelSettings,
    instructions: str | None,
    history: list[dict[str, Any]],
    tools: list[FunctionTool],
    delta: Any,
) -> ModelResponse:
    args: dict[str, Any] = {
        "system_instructions": instructions,
        "input": deepcopy(history),
        "model_settings": settings,
        "tools": tools,
        "output_schema": None,
        "handoffs": [],
        "tracing": ModelTracing.DISABLED,
        "previous_response_id": None,
        "conversation_id": None,
        "prompt": None,
    }

    loop = asyncio.get_running_loop()
    deadline = loop.time() + settings.timeout if settings.timeout is not None else None

    def check_deadline() -> None:
        if deadline is not None and loop.time() >= deadline:
            raise asyncio.TimeoutError

    async def generate() -> ModelResponse:
        with provider_managed_retries_disabled(True), websocket_pre_event_retries_disabled(True):
            if not provider.stream:
                return await model.get_response(**args)
            terminal = None
            events = model.stream_response(**args)
            try:
                async for event in events:
                    check_deadline()
                    if terminal is not None:
                        raise RunError(
                            "Events followed the final response", code="invalid_response"
                        )
                    if event.type == "response.output_text.delta":
                        delta(event.item_id, event.delta)
                    elif event.type == "response.completed":
                        terminal = event.response
                    elif event.type in ("response.failed", "response.incomplete", "error"):
                        raise RunError("The model did not complete", code="incomplete_response")
            finally:
                await _close_async_iterator_quietly(events)
            if terminal is None:
                raise RunError("Missing complete model response", code="incomplete_response")
            require_completed_response(terminal)
            usage = terminal.usage
            return ModelResponse(
                output=terminal.output,
                response_id=terminal.id,
                usage=Usage()
                if usage is None
                else Usage(
                    requests=1,
                    input_tokens=usage.input_tokens,
                    output_tokens=usage.output_tokens,
                    input_tokens_details=usage.input_tokens_details,
                    output_tokens_details=usage.output_tokens_details,
                    total_tokens=usage.total_tokens,
                ),
            )

    response = await _await_model_attempt(generate(), settings.timeout)
    check_deadline()
    return response
