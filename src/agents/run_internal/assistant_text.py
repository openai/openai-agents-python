"""Build one filtered assistant reply for the runner and the public stream."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import TYPE_CHECKING

from openai.types.responses import (
    Response,
    ResponseCompletedEvent,
    ResponseOutputMessage,
    ResponseOutputRefusal,
    ResponseOutputText,
    ResponseRefusalDeltaEvent,
    ResponseTextDeltaEvent,
    ResponseUsage,
)

from ..exceptions import (
    InputGuardrailTripwireTriggered,
    ModelBehaviorError,
    ModelTimeoutError,
    _copy_data_redacted_process_control_error,
    _is_error_data_redacted,
    _mark_error_data_redacted,
)
from ..items import ItemHelpers, TResponseOutputItem, TResponseStreamEvent
from ..plugins import PluginError
from ..usage import Usage, _usage_without_extensions
from .plugins import PluginRun

if TYPE_CHECKING:
    from ..result import RunResultStreaming


def safe_model_error(exc: Exception) -> Exception:
    """Keep provider payloads out of retry policy callbacks and terminal exceptions."""
    if isinstance(exc, ModelTimeoutError):
        return ModelTimeoutError(exc.timeout_seconds)
    error = ModelBehaviorError(
        "Model call failed before a safe response.completed event could be delivered."
    )
    if isinstance(exc, ModelBehaviorError) and exc._terminal_usage is not None:
        error._terminal_usage = _usage_without_extensions(exc._terminal_usage)
    return error


@contextmanager
def protect_model_data(result: RunResultStreaming | None = None) -> Iterator[None]:
    """Detach rejected provider frames before returning a failure to the app."""
    from .guardrails import input_guardrail_rejection

    try:
        yield
    except BaseException as exc:
        if _is_error_data_redacted(exc):
            raise
        control = _copy_data_redacted_process_control_error(exc)
        if control is not None:
            error: BaseException = control
        elif isinstance(exc, InputGuardrailTripwireTriggered) and (
            (
                result is not None
                and exc.guardrail_result is result._triggered_input_guardrail_result
            )
            or exc.guardrail_result is input_guardrail_rejection()
        ):
            error = (
                result._input_guardrail_tripwire(exc.guardrail_result)
                if result is not None
                else InputGuardrailTripwireTriggered(exc.guardrail_result)
            )
        elif isinstance(exc, Exception):
            failure = result._run_loop_failure if result is not None else None
            error = safe_model_error(exc)
            if result is not None and failure is not None and failure[0] is exc:
                result._record_run_loop_failure(error, failure[1])
        else:
            raise
    else:
        return
    _mark_error_data_redacted(error)
    raise error


def _filter(value: str, plugins: PluginRun) -> str:
    for plugin in plugins.assistant_filters:
        plugins.check_active()
        callback = plugin.filter_assistant_text
        assert callback is not None
        try:
            result = callback(value)
            if type(result) is str and result:
                value = result
                continue
        except BaseException as exc:
            control = _copy_data_redacted_process_control_error(exc)
        else:
            control = None
        plugins.check_active()
        # Do not chain a callback exception that may quote the original message.
        if control is not None:
            raise control
        error = PluginError(f"{plugin.name}@{plugin.version} failed to filter assistant text")
        _mark_error_data_redacted(error)
        raise error
    return value


def filter_output(
    output: list[TResponseOutputItem], plugins: PluginRun
) -> list[TResponseOutputItem]:
    """Use the same complete strings the runner will parse or raise as a refusal."""
    safe: list[TResponseOutputItem] = []
    for item in output:
        if not isinstance(item, ResponseOutputMessage):
            safe.append(item)
            continue
        # A provider can repeat the original text in annotations, parsed output,
        # logprobs and extensions. Build clean parts instead of patching a copy.
        content: list[ResponseOutputText | ResponseOutputRefusal] = []
        text = ItemHelpers.extract_text(item)
        refusal = ItemHelpers.extract_refusal(item)
        if text:
            content.append(
                ResponseOutputText(type="output_text", annotations=[], text=_filter(text, plugins))
            )
        if refusal:
            content.append(ResponseOutputRefusal(type="refusal", refusal=_filter(refusal, plugins)))
        safe.append(
            ResponseOutputMessage(
                type="message",
                id=item.id,
                role="assistant",
                status=item.status,
                phase=item.phase,
                content=content,
            )
        )
    return safe


def filtered_events(
    response: Response, output: list[TResponseOutputItem], usage: Usage
) -> Iterator[TResponseStreamEvent]:
    """Expose only projections of committed output, never the provider's raw events."""
    sequence = 0
    for index, item in enumerate(output):
        if not isinstance(item, ResponseOutputMessage):
            continue
        for part_index, part in enumerate(item.content):
            if isinstance(part, ResponseOutputText):
                yield ResponseTextDeltaEvent(
                    type="response.output_text.delta",
                    delta=part.text,
                    logprobs=[],
                    content_index=part_index,
                    output_index=index,
                    item_id=item.id,
                    sequence_number=sequence,
                )
            else:
                yield ResponseRefusalDeltaEvent(
                    type="response.refusal.delta",
                    delta=part.refusal,
                    content_index=part_index,
                    output_index=index,
                    item_id=item.id,
                    sequence_number=sequence,
                )
            sequence += 1

    # Some model adapters don't assign a response ID. Preserve that distinction
    # and omit provider extras, including alternate copies of the original reply.
    yield ResponseCompletedEvent(
        type="response.completed",
        sequence_number=sequence,
        response=Response.model_construct(
            id=response.id,
            created_at=response.created_at,
            model=response.model,
            object="response",
            status=response.status,
            output=output,
            parallel_tool_calls=response.parallel_tool_calls,
            tools=response.tools,
            tool_choice=response.tool_choice,
            usage=ResponseUsage(
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                total_tokens=usage.total_tokens,
                input_tokens_details=usage.input_tokens_details,
                output_tokens_details=usage.output_tokens_details,
            )
            if response.usage is not None
            else None,
        ),
    )


@asynccontextmanager
async def protect_stream_errors(result: RunResultStreaming) -> AsyncIterator[None]:
    with protect_model_data(result):
        yield
