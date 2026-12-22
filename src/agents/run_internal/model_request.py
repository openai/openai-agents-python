"""Issue a completed model request for either form of Runner."""

from __future__ import annotations

from collections.abc import AsyncGenerator, AsyncIterator, Callable, Mapping
from contextlib import closing, nullcontext
from typing import TYPE_CHECKING

from typing_extensions import TypedDict

from ..exceptions import InputGuardrailTripwireTriggered
from ..models._response_events import events_for_response
from ..tool import HostedMCPTool, ProgrammaticToolCallingTool
from ..tracing.model_tracing import get_model_tracing_impl
from .model_retry import (
    RewindCallable,
    _ModelAttemptSkipped,
    get_response_with_retry,
    record_failed_attempt_usage_on_error,
    stream_response_with_retry,
)
from .run_cancellation import _in_run_scope, _run_with_cancellation

if TYPE_CHECKING:
    from openai.types.responses.response_prompt_param import ResponsePromptParam

    from ..agent_output import AgentOutputSchemaBase
    from ..handoffs import Handoff
    from ..items import ModelResponse, TResponseInputItem, TResponseStreamEvent
    from ..model_settings import ModelSettings
    from ..models.interface import Model
    from ..result import RunResultStreaming
    from ..run_config import RunConfig
    from ..tool import Tool
    from ..usage import Usage
    from .plugin_response import ProtectedReply


class ModelRequest(TypedDict):
    system_instructions: str | None
    input: list[TResponseInputItem]
    model_settings: ModelSettings
    tools: list[Tool]
    output_schema: AgentOutputSchemaBase | None
    handoffs: list[Handoff]
    previous_response_id: str | None
    conversation_id: str | None
    prompt: ResponsePromptParam | None


def has_hosted_mcp(request: ModelRequest) -> bool:
    # A forwarded approval can trigger remote work even without a tool definition on this turn.
    return any(isinstance(tool, HostedMCPTool) for tool in request["tools"]) or any(
        isinstance(item, Mapping) and item.get("type") == "mcp_approval_response"
        for item in request["input"]
    )


async def get_completed_response(
    model: Model,
    request: ModelRequest,
    config: RunConfig,
    run_usage: Usage,
    rewind: RewindCallable,
    protection: ProtectedReply | None,
    before_attempt: Callable[[], None] | None = None,
) -> ModelResponse:
    async def attempt() -> ModelResponse:
        if before_attempt is not None:
            before_attempt()
        if protection is not None:
            return await protection.capture.get_response()
        tracing = get_model_tracing_impl(
            config.tracing_disabled, config.trace_include_sensitive_data
        )
        return await model.get_response(**request, tracing=tracing)

    async def complete() -> ModelResponse:
        settings = request["model_settings"]
        response = await get_response_with_retry(
            get_response=attempt,
            rewind=rewind,
            retry_settings=settings.retry,
            reported_usage=reported,
            get_retry_advice=model.get_retry_advice,
            previous_response_id=request["previous_response_id"],
            conversation_id=request["conversation_id"],
            timeout=settings.timeout,
            has_hosted_mcp=has_hosted_mcp(request),
            replay_unsafe_request=any(
                isinstance(tool, ProgrammaticToolCallingTool) for tool in request["tools"]
            ),
        )
        if protection is not None:
            # Account for the whole request, including retries, even on a veto.
            reported.clear()
            reported[1] = response.usage
            response.output = await protection.release()
        return response

    with (
        closing(protection) if protection else nullcontext(),
        record_failed_attempt_usage_on_error(run_usage) as reported,
    ):
        if protection is not None and not _in_run_scope():
            # A provider can consume cancellation or raise a close error. Give the
            # caller an owner outside the provider to stop further Runner attempts.
            return await _run_with_cancellation(complete)
        return await complete()


def get_response_stream(
    model: Model,
    request: ModelRequest,
    config: RunConfig,
    result: RunResultStreaming,
    rewind: RewindCallable,
    protection: ProtectedReply | None,
    failed_retry_attempts: list[int],
    reported_usage: dict[int, Usage],
) -> AsyncGenerator[TResponseStreamEvent, None]:
    def check_tripwire() -> None:
        tripwire = result._triggered_input_guardrail_result
        if tripwire is not None:
            raise _ModelAttemptSkipped(result._input_guardrail_tripwire(tripwire))

    if protection is not None:

        async def approved_events() -> AsyncGenerator[TResponseStreamEvent, None]:
            try:
                response = await get_completed_response(
                    model,
                    request,
                    config,
                    result.context_wrapper.usage,
                    rewind,
                    protection,
                    check_tripwire,
                )
            except InputGuardrailTripwireTriggered:
                raise  # check_tripwire already recorded the guardrail stage.
            except Exception as exc:
                result._record_run_loop_failure(exc, "model")
                raise
            reported_usage[1] = response.usage
            for event in events_for_response(
                response.output,
                response.usage,
                response_id=response.response_id,
                request_id=response.request_id,
                model=protection.capture.model_name,
            ):
                yield event

        return approved_events()

    settings = request["model_settings"]

    def attempt() -> AsyncIterator[TResponseStreamEvent]:
        check_tripwire()
        # Preserve the positional call used by existing streaming adapters.
        return model.stream_response(
            request["system_instructions"],
            request["input"],
            settings,
            request["tools"],
            request["output_schema"],
            request["handoffs"],
            get_model_tracing_impl(config.tracing_disabled, config.trace_include_sensitive_data),
            previous_response_id=request["previous_response_id"],
            conversation_id=request["conversation_id"],
            prompt=request["prompt"],
        )

    return stream_response_with_retry(
        get_stream=attempt,
        rewind=rewind,
        retry_settings=settings.retry,
        get_retry_advice=model.get_retry_advice,
        previous_response_id=request["previous_response_id"],
        conversation_id=request["conversation_id"],
        timeout=settings.timeout,
        failed_retry_attempts_out=failed_retry_attempts,
        reported_usage=reported_usage,
        on_failure=lambda error: result._record_run_loop_failure(error, "model"),
        has_hosted_mcp=has_hosted_mcp(request),
        replay_unsafe_request=any(
            isinstance(tool, ProgrammaticToolCallingTool) for tool in request["tools"]
        ),
    )
