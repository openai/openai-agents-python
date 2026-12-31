from __future__ import annotations

import copy
from collections.abc import Mapping
from dataclasses import fields, replace
from typing import TYPE_CHECKING, Annotated, Any, Literal, TypeAlias, cast

from openai import Omit as _Omit
from openai._types import Body, Query
from openai.types.responses import ResponseIncludable
from openai.types.responses.response_create_params import ContextManagement, PromptCacheOptions
from openai.types.shared import Reasoning
from pydantic import Field, FiniteFloat, GetCoreSchemaHandler, TypeAdapter
from pydantic.dataclasses import dataclass
from pydantic_core import core_schema

from ._config_coercion import _declared_dataclass_type, coerce_dataclass_config
from .retry import (
    ModelRetryBackoffInput,
    ModelRetryBackoffSettings,
    ModelRetrySettings,
    _coerce_backoff_settings,
)


class _BuiltinReasoning:
    """Represent one reasoning object shared by the v0.30.0 helper and its overlays."""

    uncertain = False


class _GeneratedPromptCacheKey(str):
    """Identify a runner-generated key until the adapter knows the request destination."""


class _OmitTypeAnnotation:
    @classmethod
    def __get_pydantic_core_schema__(
        cls,
        _source_type: Any,
        _handler: GetCoreSchemaHandler,
    ) -> core_schema.CoreSchema:
        def validate_from_none(value: None) -> _Omit:
            return _Omit()

        from_none_schema = core_schema.chain_schema(
            [
                core_schema.none_schema(),
                core_schema.no_info_plain_validator_function(validate_from_none),
            ]
        )
        return core_schema.json_or_python_schema(
            json_schema=from_none_schema,
            python_schema=core_schema.union_schema(
                [
                    # check if it's an instance first before doing any further work
                    core_schema.is_instance_schema(_Omit),
                    from_none_schema,
                ]
            ),
            serialization=core_schema.plain_serializer_function_ser_schema(lambda instance: None),
        )


@dataclass
class MCPToolChoice:
    server_label: str
    name: str


Omit = Annotated[_Omit, _OmitTypeAnnotation]
Headers: TypeAlias = Mapping[str, str | Omit]
ToolChoice: TypeAlias = Literal["auto", "required", "none"] | str | MCPToolChoice | None

_TRACEABLE_MODEL_SETTING_FIELDS = (
    "temperature",
    "top_p",
    "frequency_penalty",
    "presence_penalty",
    "tool_choice",
    "parallel_tool_calls",
    "truncation",
    "max_tokens",
    "reasoning",
    "verbosity",
    "metadata",
    "store",
    "prompt_cache_retention",
    "include_usage",
    "response_include",
    "top_logprobs",
    "retry",
    "context_management",
    "prompt_cache_options",
    "timeout",
)


@dataclass
class ModelSettings:
    """Settings to use when calling an LLM.

    This class holds optional model configuration parameters (e.g. temperature,
    top_p, penalties, truncation, etc.).

    Not all models/providers support all of these parameters, so please check the API documentation
    for the specific model and provider you are using.
    """

    temperature: float | None = None
    """The temperature to use when calling the model."""

    top_p: float | None = None
    """The top_p to use when calling the model."""

    frequency_penalty: float | None = None
    """The frequency penalty to use when calling the model."""

    presence_penalty: float | None = None
    """The presence penalty to use when calling the model."""

    tool_choice: ToolChoice | None = None
    """The tool choice to use when calling the model."""

    parallel_tool_calls: bool | None = None
    """Controls whether the model can make multiple parallel tool calls in a single turn.
    If not provided (i.e., set to None), this behavior defers to the underlying
    model provider's default. For most current providers (e.g., OpenAI), this typically
    means parallel tool calls are enabled (True).
    Set to True to explicitly enable parallel tool calls, or False to restrict the
    model to at most one tool call per turn.
    """

    truncation: Literal["auto", "disabled"] | None = None
    """The truncation strategy to use when calling the model.
    See [Responses API documentation](https://platform.openai.com/docs/api-reference/responses/create#responses_create-truncation)
    for more details.
    """

    max_tokens: int | None = None
    """The maximum number of output tokens to generate."""

    reasoning: Reasoning | None = None
    """Configuration options for
    [reasoning models](https://platform.openai.com/docs/guides/reasoning).
    """

    verbosity: Literal["low", "medium", "high"] | None = None
    """Constrains the verbosity of the model's response.
    """

    metadata: dict[str, str] | None = None
    """Metadata to include with the model response call."""

    store: bool | None = None
    """Whether to store the generated model response for later retrieval.
    For Responses API: automatically enabled when not specified.
    For Chat Completions, the SDK defaults to True only on https://api.openai.com.
    When unset, the SDK omits this parameter on regional and third-party endpoints."""

    prompt_cache_retention: Literal["in_memory", "24h"] | None = None
    """The retention policy for the prompt cache. Set to `24h` to enable extended
    prompt caching, which keeps cached prefixes active for longer, up to a maximum
    of 24 hours.
    [Learn more](https://platform.openai.com/docs/guides/prompt-caching#prompt-cache-retention)."""

    include_usage: bool | None = None
    """Whether to include usage chunk.
    Only available for Chat Completions API."""

    # TODO: revisit ResponseIncludable | str if ResponseIncludable covers more cases
    # We've added str to support missing ones like
    # "web_search_call.action.sources" etc.
    response_include: list[ResponseIncludable | str] | None = None
    """Additional output data to include in the model response.
    [include parameter](https://platform.openai.com/docs/api-reference/responses/create#responses-create-include)"""

    top_logprobs: int | None = None
    """Number of top tokens to return logprobs for. Setting this will
    automatically include ``"message.output_text.logprobs"`` in the response."""

    extra_query: Query | None = None
    """Additional query fields to provide with the request.
    Defaults to None if not provided."""

    extra_body: Body | None = None
    """Additional body fields to provide with the request.
    Defaults to None if not provided."""

    extra_headers: Headers | None = None
    """Additional headers to provide with the request.
    Defaults to None if not provided."""

    extra_args: dict[str, Any] | None = None
    """Arbitrary keyword arguments to pass to the model API call.
    These will be passed directly to the underlying model provider's API.
    Use with caution as not all models support all parameters."""

    retry: ModelRetrySettings | None = None
    """Opt-in runner-managed retry settings for model calls."""

    context_management: list[ContextManagement] | None = None
    """Context management entries for OpenAI Responses API requests.

    For example, use ``[{"type": "compaction", "compact_threshold": 200000}]``
    to enable server-side compaction when the rendered context crosses a token threshold.
    """

    prompt_cache_options: PromptCacheOptions | None = None
    """Prompt-cache configuration for OpenAI API requests.

    Use ``{"mode": "explicit", "ttl": "30m"}`` with content-part cache breakpoints to
    control which prompt prefixes are eligible for caching.
    """

    preserve_raw_usage: bool | None = None
    """Whether to preserve the provider usage payload on completed model responses.

    When enabled and the model adapter still has the unnormalized provider payload,
    ``ModelResponse.raw_usage`` contains a JSON-compatible snapshot captured before the Agents
    SDK normalizes missing usage fields. It remains ``None`` when usage is absent or upstream
    normalization has already discarded field-presence information. This setting does not request
    usage from the provider; use ``include_usage`` separately when a streaming provider requires it.
    """

    timeout: Annotated[FiniteFloat, Field(gt=0)] | None = None
    """Maximum duration in seconds for each model-call attempt.

    The timeout is enforced cooperatively through normal asyncio cancellation. It bounds the
    complete model attempt, including transport waits, but does not replace provider-specific
    phase timeout configuration or bound the full run, tool calls, or retry backoff.
    """

    if TYPE_CHECKING:

        def __init__(
            self,
            temperature: float | None = None,
            top_p: float | None = None,
            frequency_penalty: float | None = None,
            presence_penalty: float | None = None,
            tool_choice: ToolChoice | dict[str, Any] = None,
            parallel_tool_calls: bool | None = None,
            truncation: Literal["auto", "disabled"] | None = None,
            max_tokens: int | None = None,
            reasoning: Reasoning | dict[str, Any] | None = None,
            verbosity: Literal["low", "medium", "high"] | None = None,
            metadata: dict[str, str] | None = None,
            store: bool | None = None,
            prompt_cache_retention: Literal["in_memory", "24h"] | None = None,
            include_usage: bool | None = None,
            response_include: list[ResponseIncludable | str] | None = None,
            top_logprobs: int | None = None,
            extra_query: Query | None = None,
            extra_body: Body | None = None,
            extra_headers: Headers | None = None,
            extra_args: dict[str, Any] | None = None,
            retry: ModelRetrySettings | dict[str, Any] | None = None,
            context_management: list[ContextManagement] | None = None,
            prompt_cache_options: PromptCacheOptions | None = None,
            preserve_raw_usage: bool | None = None,
            timeout: Annotated[FiniteFloat, Field(gt=0)] | None = None,
        ) -> None: ...

    def __setattr__(self, name: str, value: Any) -> None:
        object.__setattr__(self, name, value)
        # Remember explicit assignments on SDK-created settings, including same-value assignments.
        assigned = self.__dict__.get("_agent_assigned_fields")
        if assigned is not None and name in self.__dataclass_fields__:
            self.__dict__["_agent_assigned_fields"] = assigned | {name}

    def _mark_builtin_model_defaults(self, source: _BuiltinReasoning | None = None) -> None:
        # Checkpoint identity tracks the source independently of implicit request settings.
        self.__dict__["_agent_builtin_model_defaults"] = (
            source if source is not None else _BuiltinReasoning()
        )
        self.__dict__["_agent_assigned_fields"] = frozenset()

    def _builtin_reasoning_source(self) -> _BuiltinReasoning | None:
        if "reasoning" in self.__dict__.get("_agent_assigned_fields", ()):
            return None
        return self.__dict__.get("_agent_builtin_model_defaults")

    def _resolve_for_run(self, override: ModelSettings | dict[str, Any] | None) -> ModelSettings:
        # A temporary request overlay cannot change the ownership of the configured agents.
        if isinstance(override, ModelSettings) and override._builtin_reasoning_source() is not None:
            override = copy.copy(override)
            override.__dict__.pop("_agent_builtin_model_defaults")
        return self.resolve(override)

    def resolve(self, override: ModelSettings | dict[str, Any] | None) -> ModelSettings:
        """Produce a new ModelSettings by overlaying any non-None values from the
        override on top of this instance."""
        if override is None:
            return self

        override_fields = set(override) if isinstance(override, dict) else None
        override = _coerce_model_settings(
            override,
            parameter_name="ModelSettings override",
            model_settings_type=type(self),
        )
        changes = {
            field.name: getattr(override, field.name)
            for field in fields(self)
            if (override_fields is None or field.name in override_fields)
            and getattr(override, field.name, None) is not None
        }

        # Handle extra_args merging specially - merge dictionaries instead of replacing.
        if (override_fields is None or "extra_args" in override_fields) and (
            self.extra_args is not None or override.extra_args is not None
        ):
            merged_args = {}
            if self.extra_args:
                merged_args.update(self.extra_args)
            if override.extra_args:
                merged_args.update(override.extra_args)
            changes["extra_args"] = merged_args if merged_args else None

        if (override_fields is None or "retry" in override_fields) and (
            self.retry is not None or override.retry is not None
        ):
            changes["retry"] = _merge_retry_settings(self.retry, override.retry)

        resolved = replace(self, **changes)
        # The v0.30.0 helper supplied a non-None effort even when today's override omits it.
        source = override._builtin_reasoning_source()
        if "reasoning" not in changes:
            if source is None:
                source = self._builtin_reasoning_source()
            elif resolved.reasoning is not None:
                # Keep today's values and the v0.30.0 separation from the mutable base.
                resolved.reasoning = resolved.reasoning.model_copy(deep=True)
                # A nested edit could have changed every alias of the old override.
                source.uncertain = True
        if source is not None:
            resolved._mark_builtin_model_defaults(source)
        return resolved

    def to_json_dict(self) -> dict[str, Any]:
        adapter: TypeAdapter[ModelSettings] = TypeAdapter(ModelSettings)
        return cast(dict[str, Any], adapter.dump_python(self, mode="json"))

    def to_traceable_dict(self) -> dict[str, Any]:
        """Serialize settings for tracing without provider-specific request extras."""
        adapter: TypeAdapter[ModelSettings] = TypeAdapter(ModelSettings)
        payload = cast(
            dict[str, Any],
            adapter.dump_python(self, mode="json", include=set(_TRACEABLE_MODEL_SETTING_FIELDS)),
        )
        return {key: payload[key] for key in _TRACEABLE_MODEL_SETTING_FIELDS if key in payload}


def _coerce_model_settings(
    value: ModelSettings | dict[str, Any],
    *,
    parameter_name: str,
    model_settings_type: type[ModelSettings] = ModelSettings,
    inherited_model_settings: ModelSettings | None = None,
) -> ModelSettings:
    """Normalize SDK-owned model settings without changing existing typed instances."""
    del inherited_model_settings
    if isinstance(value, ModelSettings):
        return value
    if not isinstance(value, dict):
        raise TypeError(
            f"{parameter_name} must be a ModelSettings instance or a dict, "
            f"got {type(value).__name__}"
        )

    field_names = {model_field.name for model_field in fields(model_settings_type)}
    unknown_fields = sorted(str(name) for name in value if name not in field_names)
    if unknown_fields:
        raise TypeError(f"Unknown model settings: {', '.join(unknown_fields)}")

    _validate_first_party_model_settings(value)
    return coerce_dataclass_config(value, model_settings_type, parameter_name=parameter_name)


def _declared_model_settings_type(
    owner_type: type[Any],
    field_name: str,
) -> type[ModelSettings]:
    return _declared_dataclass_type(owner_type, field_name, ModelSettings)


def _validate_first_party_model_settings(value: dict[str, Any]) -> None:
    """Reject SDK-owned structured-setting typos while preserving OpenAI model extras."""

    def validate_fields(payload: object, names: set[str], path: str) -> None:
        if not isinstance(payload, Mapping):
            return
        unknown_fields = sorted(str(name) for name in payload if name not in names)
        if unknown_fields:
            raise TypeError(f"Unknown model settings in {path}: {', '.join(unknown_fields)}")

    validate_fields(
        value.get("tool_choice"),
        {model_field.name for model_field in fields(MCPToolChoice)},
        "tool_choice",
    )
    retry = value.get("retry")
    validate_fields(
        retry,
        {model_field.name for model_field in fields(ModelRetrySettings)},
        "retry",
    )
    if isinstance(retry, Mapping):
        validate_fields(
            retry.get("backoff"),
            {model_field.name for model_field in fields(ModelRetryBackoffSettings)},
            "retry.backoff",
        )

    context_management = value.get("context_management")
    if isinstance(context_management, list | tuple):
        for index, item in enumerate(context_management):
            validate_fields(
                item,
                set(ContextManagement.__annotations__),
                f"context_management[{index}]",
            )

    validate_fields(
        value.get("prompt_cache_options"),
        set(PromptCacheOptions.__annotations__),
        "prompt_cache_options",
    )


def _merge_retry_settings(
    inherited: ModelRetrySettings | None,
    override: ModelRetrySettings | None,
) -> ModelRetrySettings | None:
    if inherited is None:
        return override
    if override is None:
        return inherited

    merged_backoff = _merge_backoff_settings(inherited.backoff, override.backoff)
    retry_changes = {
        field.name: getattr(override, field.name)
        for field in fields(inherited)
        if field.name != "backoff" and getattr(override, field.name) is not None
    }
    return replace(inherited, **retry_changes, backoff=merged_backoff)


def _merge_backoff_settings(
    inherited: ModelRetryBackoffInput | None,
    override: ModelRetryBackoffInput | None,
) -> ModelRetryBackoffSettings | None:
    inherited = _coerce_backoff_settings(inherited)
    override = _coerce_backoff_settings(override)
    if inherited is None:
        return override
    if override is None:
        return inherited

    changes = {
        field.name: getattr(override, field.name)
        for field in fields(inherited)
        if getattr(override, field.name) is not None
    }
    return replace(inherited, **changes)
