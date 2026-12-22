"""Fetch a completed response before provider diagnostics or retry callbacks can see it."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from itertools import count
from typing import TYPE_CHECKING, Any

from .._response_parts import project_output
from ..exceptions import (
    ModelBehaviorError,
    _copy_data_redacted_process_control_error,
    _raise_data_redacted_error,
)
from ..items import ModelResponse, TResponseOutputItem
from ..models.interface import ModelTracing
from ..models.openai_responses import OpenAIResponsesModel, _is_openai_omitted_value
from ..retry import ModelRetryAdviceRequest
from ..tracing import SpanError, response_span
from ..usage import _numeric_usage, model_usage_to_span_usage
from .items import _PROGRAM_OWNED_HOSTED_ITEM_TYPES, _TOOL_CALL_TO_OUTPUT_TYPE
from .model_request import ModelRequest, has_hosted_mcp
from .model_retry import _RedactedModelFailure
from .plugin_scope import plugin_failure

if TYPE_CHECKING:
    from ..testing.model import ScriptedModel
    from ..tracing import ResponseSpanData, Span

_WITHHELD = "Runner withheld the reply because the model did not finish a valid response."
_TOOL_ITEMS = frozenset(
    {
        *_TOOL_CALL_TO_OUTPUT_TYPE,
        *_TOOL_CALL_TO_OUTPUT_TYPE.values(),
        *_PROGRAM_OWNED_HOSTED_ITEM_TYPES,
    }
)


def _check_overrides(options: Mapping[str, object]) -> None:
    for key in ("conversation", "previous_response_id", "context_management"):
        value = options.get(key)
        if value is not None and not _is_openai_omitted_value(value):
            raise plugin_failure(f"Protected replies require local replay. Remove {key}.")
    for key in ("stream", "background", "stream_options"):
        value = options.get(key)
        if value is not None and value is not False and not _is_openai_omitted_value(value):
            raise plugin_failure(f"Protected replies require a completed response. Remove {key}.")


class ReplyCapture:
    """Return only IDs and usage to the retrier. Hold output privately until release."""

    def __init__(
        self,
        model: OpenAIResponsesModel | ScriptedModel,
        request: ModelRequest,
        *,
        tracing_disabled: bool,
    ) -> None:
        self.model = model
        self.request = request
        self.tracing_disabled = tracing_disabled
        self.output: list[TResponseOutputItem] | None = None
        self.model_name = "scripted-model"
        self._attempts = count(1)
        self._http_request: dict[str, Any] = {}
        if isinstance(model, OpenAIResponsesModel):
            self.model_name = model.model
            _check_overrides(request["model_settings"].extra_args or {})
            options = model._build_response_create_kwargs(**request, stream=False)
            _check_overrides(options)
            if options.get("extra_body") is not None:
                options["extra_body"] = deepcopy(options["extra_body"])
                _check_overrides(options["extra_body"])
            self._http_request = options

    async def get_response(self) -> ModelResponse:
        self.output = None
        with response_span(disabled=self.tracing_disabled) as span:
            outcome: ModelResponse | BaseException
            try:
                outcome = await self._read(span, next(self._attempts))
            except BaseException as exc:
                # Includes cancellation and failures during retry classification.
                control = _copy_data_redacted_process_control_error(exc)
                outcome = control if control is not None else _RedactedModelFailure(_WITHHELD)
            if isinstance(outcome, ModelResponse):
                return outcome
            self.output = None
            span.set_error(SpanError(message="Protected model request failed.", data=None))
        # The private frame has returned. Raising here cannot attach its locals.
        _raise_data_redacted_error(outcome)

    async def _read(
        self, span: Span[ResponseSpanData], attempt: int
    ) -> ModelResponse | _RedactedModelFailure:
        model = self.model
        usage = None
        response_id: str | None
        try:
            if isinstance(model, OpenAIResponsesModel):
                raw = await model._request_response(self._http_request)
                usage = _numeric_usage(getattr(raw, "usage", None))
                if (
                    raw.object != "response"
                    or raw.status not in (None, "completed")
                    or raw.incomplete_details is not None
                    or raw.error is not None
                ):
                    raise ModelBehaviorError(_WITHHELD)
                output, response_id, request_id = (
                    raw.output,
                    raw.id,
                    getattr(raw, "_request_id", None),
                )
            else:
                call = model._record_call(
                    **self.request, tracing=ModelTracing.DISABLED, streamed=False
                )
                scripted = await model._complete(call, private=True)
                usage = _numeric_usage(scripted.usage)
                output, response_id, request_id = (
                    scripted.output,
                    scripted.response_id,
                    scripted.request_id,
                )

            receipt = ModelResponse([], usage, response_id, request_id)
            try:
                self.output = project_output(output, tool_types=_TOOL_ITEMS)
            except (AttributeError, KeyError, TypeError, ValueError):
                failure = _RedactedModelFailure(
                    "Runner withheld an invalid or unsupported response item. "
                    "Check which output types your model returns."
                )
                failure._terminal_usage = usage
                return failure
            return receipt
        except Exception as exc:
            if isinstance(exc, ModelBehaviorError) and exc._terminal_usage is not None:
                usage = _numeric_usage(exc._terminal_usage)
            if not isinstance(model, OpenAIResponsesModel):
                from ..testing.model import _StreamOnlyStep

                if isinstance(exc, _StreamOnlyStep):
                    return _RedactedModelFailure(_StreamOnlyStep.message)
            failure = _RedactedModelFailure(_WITHHELD)
            request = ModelRetryAdviceRequest(
                exc, attempt, False, has_hosted_mcp=has_hosted_mcp(self.request)
            )
            failure.classify(request, model.get_retry_advice(request))
            failure._terminal_usage = usage
            return failure
        finally:
            if usage is not None:
                span.span_data.usage = model_usage_to_span_usage(usage)
