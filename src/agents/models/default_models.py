import os
import re
from collections.abc import Mapping
from dataclasses import replace
from typing import Literal

from openai import NotGiven, Omit
from openai.types.shared.reasoning import Reasoning

from agents.model_settings import ModelSettings

OPENAI_DEFAULT_MODEL_ENV_VARIABLE_NAME = "OPENAI_DEFAULT_MODEL"

GPT5DefaultReasoningEffort = Literal["none", "low", "medium"]

_GPT_5_CHAT_MODELS = {
    "gpt-5-chat-latest",
    "gpt-5.1-chat-latest",
    "gpt-5.2-chat-latest",
    "gpt-5.3-chat-latest",
}

# Match a major version of at least five, an optional minor version, and a model-name boundary.
_GPT_5_OR_NEWER_MODEL_PATTERN = re.compile(r"gpt-0*(?:[5-9]|[1-9][0-9]+)(?:\.[0-9]+)?(?:-|\Z)")

_DEFAULT_REASONING_EFFORT_PATTERNS: tuple[
    tuple[re.Pattern[str], GPT5DefaultReasoningEffort],
    ...,
] = (
    (re.compile(r"^gpt-6-astra$"), "low"),
    # Some GPT-5 built-in tools do not support minimal effort.
    (re.compile(r"^gpt-5(?:-\d{4}-\d{2}-\d{2})?$"), "low"),
    (re.compile(r"^gpt-5\.1(?:-\d{4}-\d{2}-\d{2})?$"), "none"),
    (re.compile(r"^gpt-5\.2(?:-\d{4}-\d{2}-\d{2})?$"), "none"),
    (re.compile(r"^gpt-5\.2-pro(?:-\d{4}-\d{2}-\d{2})?$"), "medium"),
    (re.compile(r"^gpt-5\.2-codex$"), "low"),
    (re.compile(r"^gpt-5\.3-codex$"), "none"),
    (re.compile(r"^gpt-5\.4(?:-\d{4}-\d{2}-\d{2})?$"), "none"),
    (re.compile(r"^gpt-5\.4-pro(?:-\d{4}-\d{2}-\d{2})?$"), "medium"),
    (re.compile(r"^gpt-5\.4-mini(?:-\d{4}-\d{2}-\d{2})?$"), "none"),
    (re.compile(r"^gpt-5\.4-nano(?:-\d{4}-\d{2}-\d{2})?$"), "none"),
    (re.compile(r"^gpt-5\.5(?:-\d{4}-\d{2}-\d{2})?$"), "none"),
    (re.compile(r"^gpt-5\.6(?:-\d{4}-\d{2}-\d{2})?$"), "none"),
    (re.compile(r"^gpt-5\.6-sol(?:-\d{4}-\d{2}-\d{2})?$"), "none"),
    (re.compile(r"^gpt-5\.6-terra(?:-\d{4}-\d{2}-\d{2})?$"), "none"),
    (re.compile(r"^gpt-5\.6-luna(?:-\d{4}-\d{2}-\d{2})?$"), "none"),
)


def _get_default_reasoning_effort(model_name: str) -> GPT5DefaultReasoningEffort | None:
    for pattern, effort in _DEFAULT_REASONING_EFFORT_PATTERNS:
        if pattern.fullmatch(model_name):
            return effort
    return None


def gpt_5_reasoning_settings_required(model_name: str) -> bool:
    """
    Returns True if the model name is a GPT-5 model and reasoning settings are required.
    """
    return model_name.startswith("gpt-5") and model_name not in _GPT_5_CHAT_MODELS


def is_gpt_5_default() -> bool:
    """Return whether the default model uses the GPT-5-specific reasoning settings."""
    return gpt_5_reasoning_settings_required(get_default_model())


def get_default_model() -> str:
    """
    Returns the default model name.
    """
    return _resolve_default_model()[0]


def _resolve_default_model() -> tuple[str, bool]:
    """Return the model name and whether the SDK supplied it."""
    configured = os.getenv(OPENAI_DEFAULT_MODEL_ENV_VARIABLE_NAME)
    if configured is None:
        return "gpt-6-luna", True
    return configured.lower(), False


def get_default_model_settings(model: str | None = None) -> ModelSettings:
    """Return low verbosity and any known reasoning effort for GPT-5 and newer reasoning models."""
    model_name, builtin = _resolve_default_model() if model is None else (model, False)
    if model_name in _GPT_5_CHAT_MODELS or not _GPT_5_OR_NEWER_MODEL_PATTERN.match(model_name):
        return ModelSettings()
    effort = _get_default_reasoning_effort(model_name)
    settings = ModelSettings(
        reasoning=Reasoning(effort=effort) if effort is not None else None,
        verbosity="low",
    )
    if builtin:
        settings._mark_builtin_model_defaults()
    return settings


def _has_sampling(fields: Mapping[str, object], *, responses: bool | None = None) -> bool:
    for name in ("temperature", "top_p", "top_logprobs"):
        value = fields.get(name)
        if value is not None and not isinstance(value, (NotGiven, Omit)):
            return True
    if responses is not True and fields.get("logprobs") is True:
        return True
    include = fields.get("include")
    return (
        responses is not False
        and isinstance(include, (list, tuple))
        and "message.output_text.logprobs" in include
    )


def _sampling_requires_non_reasoning_mode(
    model: str | None,
    settings: ModelSettings,
    *,
    responses: bool = False,
    openai_transport: Literal["http", "websocket"] | None = None,
) -> bool:
    if model != "gpt-6-luna":
        return False

    args = settings.extra_args or {}
    fields: dict[str, object] = {
        "temperature": settings.temperature,
        "top_p": settings.top_p,
        "top_logprobs": settings.top_logprobs,
    }
    if responses:
        fields["include"] = settings.response_include

    if openai_transport is None:
        # Third-party adapters pass separate arguments to their providers, which own the merge.
        return _has_sampling(fields) or any(
            _has_sampling(extra)
            for extra in (args, settings.extra_body, args.get("extra_body"))
            if isinstance(extra, Mapping)
        )

    fields.update(args)
    # A typed top_logprobs also requests logprobs even if the body clears the count.
    if settings.top_logprobs is not None:
        if responses:
            fields["top_logprobs"] = settings.top_logprobs
            fields["include"] = ["message.output_text.logprobs"]
        else:
            fields.setdefault("logprobs", True)

    # Both transports ignore NotGiven. Only HTTP deletes existing keys for Omit.
    if isinstance(settings.extra_body, Mapping):
        for name, value in settings.extra_body.items():
            if isinstance(value, NotGiven) or (
                openai_transport == "websocket" and isinstance(value, Omit)
            ):
                continue
            fields[name] = value
    return fields.get("model", model) == model and _has_sampling(fields, responses=responses)


def _resolve_model_defaults(
    settings: ModelSettings,
    implicit_fields: set[str],
    *,
    model: str | None = None,
    responses: bool = False,
    openai_transport: Literal["http", "websocket"] | None = None,
    omit_reasoning: bool = False,
    omit_verbosity: bool = False,
) -> ModelSettings:
    reasoning = settings.reasoning
    if "reasoning" in implicit_fields:
        if omit_reasoning:
            reasoning = None
        elif _sampling_requires_non_reasoning_mode(
            model, settings, responses=responses, openai_transport=openai_transport
        ):
            reasoning = Reasoning(effort="none")
    level = None if omit_verbosity and "verbosity" in implicit_fields else settings.verbosity
    if reasoning is settings.reasoning and level == settings.verbosity:
        return settings
    return replace(settings, reasoning=reasoning, verbosity=level)
