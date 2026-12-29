from __future__ import annotations

from collections.abc import Mapping
from contextvars import ContextVar
from typing import Any

from openai import AsyncOpenAI
from openai.types.chat.chat_completion_token_logprob import ChatCompletionTokenLogprob
from openai.types.completion_usage import CompletionUsage
from openai.types.responses import ResponseFunctionToolCall, ResponseOutputItem
from openai.types.responses.response_output_text import (
    Annotation as ResponseOutputTextAnnotation,
    AnnotationURLCitation,
    Logprob,
    LogprobTopLogprob,
)
from openai.types.responses.response_text_delta_event import (
    Logprob as DeltaLogprob,
    LogprobTopLogprob as DeltaTopLogprob,
)
from pydantic import ValidationError

from ..logger import log_model_action_debug, logger
from ..model_settings import ModelSettings
from ..version import __version__
from .openai_client_utils import is_global_openai_client, is_official_openai_client


def _mapping_or_attr(source: Any, name: str) -> Any:
    """Read a field from a value that is either a typed object or a plain mapping."""
    if isinstance(source, Mapping):
        return source.get(name)
    return getattr(source, name, None)


# Older streams stored per-chunk IDs, so differing IDs alone cannot identify a new response.
_CHAT_COMPLETIONS_BEFORE_MESSAGE = "chat_completions_before_message"


def _mark_leading_tool_calls(items: list[ResponseOutputItem]) -> None:
    """Record which calls precede assistant text or refusal in the completed replay order."""
    for item in items:
        if item.type == "message":
            break
        if isinstance(item, ResponseFunctionToolCall):
            metadata = dict(getattr(item, "provider_data", None) or {})
            metadata[_CHAT_COMPLETIONS_BEFORE_MESSAGE] = True
            item.provider_data = metadata  # type: ignore[attr-defined]


_USER_AGENT = f"Agents/Python {__version__}"
HEADERS = {"User-Agent": _USER_AGENT}

HEADERS_OVERRIDE: ContextVar[dict[str, str] | None] = ContextVar(
    "openai_chatcompletions_headers_override", default=None
)


class ChatCmplHelpers:
    @staticmethod
    def tools_require_non_reasoning_mode(model: str, has_tools: bool) -> bool:
        """Check whether OpenAI Chat Completions requires non-reasoning mode for tools."""
        return has_tools and model in {"gpt-6-sol", "gpt-6-luna"}

    @staticmethod
    def get_total_tokens(usage: CompletionUsage) -> int:
        # The OpenAI client parses both an omitted total and an explicit null as None.
        if usage.total_tokens is not None:
            return usage.total_tokens
        fields = getattr(usage, "model_fields_set", None)
        if (
            fields is not None
            and "total_tokens" not in fields
            and isinstance(usage.prompt_tokens, int)
            and isinstance(usage.completion_tokens, int)
        ):
            return usage.prompt_tokens + usage.completion_tokens
        return 0

    @classmethod
    def is_openai(cls, client: AsyncOpenAI) -> bool:
        return is_official_openai_client(client)

    @classmethod
    def get_store_param(cls, client: AsyncOpenAI, model_settings: ModelSettings) -> bool | None:
        # Omit the storage default on regional hosts. Non-US regions do not allow store=True.
        default_store = True if is_global_openai_client(client) else None
        return model_settings.store if model_settings.store is not None else default_store

    @classmethod
    def get_stream_options_param(
        cls, client: AsyncOpenAI, model_settings: ModelSettings, stream: bool
    ) -> dict[str, bool] | None:
        if not stream:
            return None

        if model_settings.include_usage is not None:
            return {"include_usage": model_settings.include_usage}
        if not cls.is_openai(client):
            return None
        # Regional clients already accept explicit stream_options through extra_args.
        # Preserve the existing duplicate argument check on the global endpoint.
        if "stream_options" in (model_settings.extra_args or {}) and not is_global_openai_client(
            client
        ):
            return None
        return {"include_usage": True}

    @classmethod
    def convert_logprobs_for_output_text(
        cls, logprobs: list[ChatCompletionTokenLogprob] | None
    ) -> list[Logprob] | None:
        if not logprobs:
            return None

        converted: list[Logprob] = []
        for token_logprob in logprobs:
            converted.append(
                Logprob(
                    token=token_logprob.token,
                    logprob=token_logprob.logprob,
                    bytes=token_logprob.bytes or [],
                    top_logprobs=[
                        LogprobTopLogprob(
                            token=top_logprob.token,
                            logprob=top_logprob.logprob,
                            bytes=top_logprob.bytes or [],
                        )
                        for top_logprob in token_logprob.top_logprobs
                    ],
                )
            )
        return converted

    @classmethod
    def convert_logprobs_for_text_delta(
        cls, logprobs: list[ChatCompletionTokenLogprob] | None
    ) -> list[DeltaLogprob] | None:
        if not logprobs:
            return None

        converted: list[DeltaLogprob] = []
        for token_logprob in logprobs:
            converted.append(
                DeltaLogprob(
                    token=token_logprob.token,
                    logprob=token_logprob.logprob,
                    top_logprobs=[
                        DeltaTopLogprob(
                            token=top_logprob.token,
                            logprob=top_logprob.logprob,
                        )
                        for top_logprob in token_logprob.top_logprobs
                    ]
                    or None,
                )
            )
        return converted

    @classmethod
    def convert_url_citations(cls, raw_annotations: Any) -> list[ResponseOutputTextAnnotation]:
        """Convert Chat Completions url citations into output text annotations."""
        # Providers report annotations as typed objects or as raw payloads, so validate
        # rather than assume the declared shape.
        if not isinstance(raw_annotations, list | tuple):
            return []

        annotations: list[ResponseOutputTextAnnotation] = []
        for annotation in raw_annotations:
            url_citation = _mapping_or_attr(annotation, "url_citation")
            if _mapping_or_attr(annotation, "type") != "url_citation" or url_citation is None:
                continue
            try:
                annotations.append(
                    AnnotationURLCitation.model_validate(
                        {
                            "type": "url_citation",
                            "start_index": _mapping_or_attr(url_citation, "start_index"),
                            "end_index": _mapping_or_attr(url_citation, "end_index"),
                            "url": _mapping_or_attr(url_citation, "url"),
                            "title": _mapping_or_attr(url_citation, "title"),
                        }
                    )
                )
            except ValidationError as exc:
                # A provider that reports an incomplete citation should not fail the turn.
                log_model_action_debug(logger, "Skipping malformed url citation", exc)
        return annotations

    @staticmethod
    def content_filter_refusal(
        finish_reason: str | None, *, recognize_extended_content_filter: bool
    ) -> str | None:
        """Return safe refusal text for a recognized content-filter finish reason."""
        generic = "Response withheld by the provider's content filter."
        if finish_reason == "content_filter":
            return generic
        if not recognize_extended_content_filter or not isinstance(finish_reason, str):
            return None
        if not finish_reason.startswith("content_filter:"):
            return None

        # Refusals can reach exceptions, traces, and history. Only echo known block codes.
        reason = finish_reason.removeprefix("content_filter:").strip()
        if reason in {
            "SAFETY",
            "RECITATION",
            "LANGUAGE",
            "OTHER",
            "BLOCKLIST",
            "PROHIBITED_CONTENT",
            "SPII",
            "IMAGE_SAFETY",
            "IMAGE_PROHIBITED_CONTENT",
            "IMAGE_RECITATION",
            "IMAGE_OTHER",
        }:
            return f"Response withheld by the provider's content filter ({reason})."
        return generic

    @classmethod
    def clean_gemini_tool_call_id(cls, tool_call_id: str, model: str | None = None) -> str:
        """Clean up litellm's __thought__ suffix from Gemini tool call IDs.

        LiteLLM adds a "__thought__" suffix to Gemini tool call IDs to track thought
        signatures. This suffix is redundant since we can get thought_signature from
        provider_specific_fields, and this hack causes validation errors when cross-model
        passing to other models.

        See: https://github.com/BerriAI/litellm/pull/16895

        Args:
            tool_call_id: The tool call ID to clean.
            model: The model name (used to check if it's a Gemini model).

        Returns:
            The cleaned tool call ID with "__thought__" suffix removed if present.
        """
        if model and "gemini" in model.lower() and "__thought__" in tool_call_id:
            return tool_call_id.split("__thought__")[0]
        return tool_call_id
