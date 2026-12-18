from __future__ import annotations

from typing import Any, cast

import pytest

from agents import (
    Agent,
    RunConfig,
    Runner,
    ToolCallOutputItem,
    ToolOutputText,
    TResponseInputItem,
    UserError,
)
from agents.decorators import tool
from agents.run import CallModelData, ModelInputData
from agents.testing import ScriptedModel, assistant_message, function_call

from .test_responses import get_text_input_item, get_text_message
from .testing_processor import fetch_span_errors

SENSITIVE_ERROR_MESSAGE = "sensitive-filter-error"


@pytest.mark.asyncio
async def test_call_model_input_filter_sync_non_streamed() -> None:
    model = ScriptedModel()
    agent = Agent(name="test", model=model)

    # Prepare model output
    model.enqueue([get_text_message("ok")])

    def filter_fn(data: CallModelData[Any]) -> ModelInputData:
        mi = data.model_data
        new_input = list(mi.input) + [get_text_input_item("added-sync")]
        return ModelInputData(input=new_input, instructions="filtered-sync")

    await Runner.run(
        agent,
        input="start",
        run_config=RunConfig(call_model_input_filter=filter_fn),
    )

    assert model.calls[-1].system_instructions == "filtered-sync"
    assert isinstance(model.calls[-1].input, list)
    assert len(model.calls[-1].input) == 2
    assert model.calls[-1].input[-1]["content"] == "added-sync"


@pytest.mark.asyncio
async def test_call_model_input_filter_async_streamed() -> None:
    model = ScriptedModel()
    agent = Agent(name="test", model=model)

    # Prepare model output
    model.enqueue([get_text_message("ok")])

    async def filter_fn(data: CallModelData[Any]) -> ModelInputData:
        mi = data.model_data
        new_input = list(mi.input) + [get_text_input_item("added-async")]
        return ModelInputData(input=new_input, instructions="filtered-async")

    result = Runner.run_streamed(
        agent,
        input="start",
        run_config=RunConfig(call_model_input_filter=filter_fn),
    )
    async for _ in result.stream_events():
        pass

    assert model.calls[-1].system_instructions == "filtered-async"
    assert isinstance(model.calls[-1].input, list)
    assert len(model.calls[-1].input) == 2
    assert model.calls[-1].input[-1]["content"] == "added-async"


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True], ids=["run", "run_streamed"])
async def test_call_model_input_filter_preserves_structured_tool_output(streamed: bool) -> None:
    full_report = "Checked invoice totals and found two rounding differences."
    short_report = "Two rounding differences."

    @tool
    def inspect_invoice() -> list[ToolOutputText]:
        """Return the invoice findings."""
        return [ToolOutputText(text=full_report)]

    def shorten_report(data: CallModelData[Any]) -> ModelInputData:
        for item in data.model_data.input:
            if item.get("type") == "function_call_output":
                blocks = cast(list[dict[str, str]], item["output"])
                blocks[0]["text"] = short_report
        return data.model_data

    def report_text(items: list[TResponseInputItem]) -> str:
        (output,) = [item["output"] for item in items if item.get("type") == "function_call_output"]
        return cast(list[dict[str, str]], output)[0]["text"]

    model = ScriptedModel(
        [[function_call("inspect_invoice", {}, call_id="invoice")], [assistant_message("Done.")]]
    )
    agent = Agent(name="Bookkeeper", model=model, tools=[inspect_invoice])
    config = RunConfig(call_model_input_filter=shorten_report)
    if streamed:
        result = Runner.run_streamed(agent, "Inspect the invoice.", run_config=config)
        async for _ in result.stream_events():
            pass
    else:
        result = await Runner.run(agent, "Inspect the invoice.", run_config=config)

    assert result.final_output == "Done."
    assert report_text(cast(list[TResponseInputItem], model.calls[-1].input)) == short_report
    (recorded,) = [item for item in result.new_items if isinstance(item, ToolCallOutputItem)]
    assert report_text([cast(TResponseInputItem, recorded.raw_item)]) == full_report

    model.enqueue([assistant_message("Follow-up.")])
    replay = result.to_input_list(mode="normalized")
    assert report_text(result.to_input_list()) == full_report
    await Runner.run(agent, [*replay, get_text_input_item("What did you check?")])
    assert report_text(cast(list[TResponseInputItem], model.calls[-1].input)) == full_report


@pytest.mark.asyncio
async def test_call_model_input_filter_invalid_return_type_raises() -> None:
    model = ScriptedModel()
    agent = Agent(name="test", model=model)

    def invalid_filter(_data: CallModelData[Any]):
        return "bad"

    with pytest.raises(UserError):
        await Runner.run(
            agent,
            input="start",
            run_config=RunConfig(call_model_input_filter=invalid_filter),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("trace_include_sensitive_data", "expected_error"),
    [
        (False, "Error details are redacted."),
        (True, SENSITIVE_ERROR_MESSAGE),
    ],
)
async def test_call_model_input_filter_error_respects_sensitive_data_setting(
    trace_include_sensitive_data: bool,
    expected_error: str,
) -> None:
    def filter_fn(_data: CallModelData[Any]) -> ModelInputData:
        raise ValueError(SENSITIVE_ERROR_MESSAGE)

    with pytest.raises(ValueError, match=SENSITIVE_ERROR_MESSAGE):
        await Runner.run(
            Agent(name="test", model=ScriptedModel(emit_traces=False)),
            input="start",
            run_config=RunConfig(
                call_model_input_filter=filter_fn,
                trace_include_sensitive_data=trace_include_sensitive_data,
            ),
        )

    assert fetch_span_errors("turn") == [
        {
            "message": "Error in call_model_input_filter",
            "data": {"error": expected_error},
        }
    ]


@pytest.mark.asyncio
async def test_call_model_input_filter_prefers_latest_duplicate_outputs_non_streamed() -> None:
    model = ScriptedModel()
    agent = Agent(name="test", model=model)
    model.enqueue([get_text_message("ok")])

    duplicate_old = cast(
        TResponseInputItem,
        {
            "type": "function_call_output",
            "call_id": "dup-call",
            "output": "old-value",
        },
    )
    duplicate_new = cast(
        TResponseInputItem,
        {
            "type": "function_call_output",
            "call_id": "dup-call",
            "output": "new-value",
        },
    )

    def filter_fn(data: CallModelData[Any]) -> ModelInputData:
        return ModelInputData(
            input=[duplicate_old, duplicate_new] + list(data.model_data.input),
            instructions=data.model_data.instructions,
        )

    await Runner.run(
        agent,
        input="start",
        run_config=RunConfig(call_model_input_filter=filter_fn),
    )

    outputs = [
        item
        for item in model.calls[-1].input
        if item.get("type") == "function_call_output" and item.get("call_id") == "dup-call"
    ]
    assert len(outputs) == 1
    assert outputs[0]["output"] == "new-value"


@pytest.mark.asyncio
async def test_call_model_input_filter_prefers_latest_duplicate_outputs_streamed() -> None:
    model = ScriptedModel()
    agent = Agent(name="test", model=model)
    model.enqueue([get_text_message("ok")])

    duplicate_old = cast(
        TResponseInputItem,
        {
            "type": "function_call_output",
            "call_id": "dup-call-stream",
            "output": "old-value",
        },
    )
    duplicate_new = cast(
        TResponseInputItem,
        {
            "type": "function_call_output",
            "call_id": "dup-call-stream",
            "output": "new-value",
        },
    )

    async def filter_fn(data: CallModelData[Any]) -> ModelInputData:
        return ModelInputData(
            input=[duplicate_old, duplicate_new] + list(data.model_data.input),
            instructions=data.model_data.instructions,
        )

    result = Runner.run_streamed(
        agent,
        input="start",
        run_config=RunConfig(call_model_input_filter=filter_fn),
    )
    async for _ in result.stream_events():
        pass

    outputs = [
        item
        for item in model.calls[-1].input
        if item.get("type") == "function_call_output" and item.get("call_id") == "dup-call-stream"
    ]
    assert len(outputs) == 1
    assert outputs[0]["output"] == "new-value"


def _duplicate_tool_call_input() -> list[TResponseInputItem]:
    return [
        cast(
            TResponseInputItem,
            {
                "type": "function_call",
                "call_id": "ordered-call",
                "name": "tool_ordered",
                "arguments": "{}",
            },
        ),
        cast(
            TResponseInputItem,
            {"type": "function_call_output", "call_id": "ordered-call", "output": "result"},
        ),
        cast(
            TResponseInputItem,
            {
                "type": "function_call",
                "call_id": "ordered-call",
                "name": "tool_ordered",
                "arguments": "{}",
            },
        ),
    ]


def _duplicate_tool_output_input() -> list[TResponseInputItem]:
    return [
        cast(
            TResponseInputItem,
            {"type": "function_call_output", "call_id": "ordered-output", "output": "old"},
        ),
        cast(
            TResponseInputItem,
            {
                "type": "function_call",
                "call_id": "ordered-output",
                "name": "tool_ordered",
                "arguments": "{}",
            },
        ),
        cast(
            TResponseInputItem,
            {"type": "function_call_output", "call_id": "ordered-output", "output": "new"},
        ),
    ]


def _duplicate_reasoning_input() -> list[TResponseInputItem]:
    return [
        cast(
            TResponseInputItem,
            {
                "type": "reasoning",
                "id": "ordered-reasoning",
                "summary": [{"type": "summary_text", "text": "old"}],
            },
        ),
        cast(
            TResponseInputItem,
            {
                "type": "function_call",
                "call_id": "reasoning-call",
                "name": "tool_ordered",
                "arguments": "{}",
            },
        ),
        cast(
            TResponseInputItem,
            {
                "type": "reasoning",
                "id": "ordered-reasoning",
                "summary": [{"type": "summary_text", "text": "new"}],
            },
        ),
    ]


def _sent_item_types(sent_input: Any) -> list[str | None]:
    return [
        cast(dict[str, Any], item).get("type")
        for item in sent_input
        if isinstance(item, dict) and item.get("type") is not None
    ]


@pytest.mark.asyncio
async def test_call_model_input_filter_keeps_duplicate_item_order_non_streamed() -> None:
    model = ScriptedModel()
    agent = Agent(name="test", model=model)
    model.enqueue([get_text_message("ok")])

    def filter_fn(data: CallModelData[Any]) -> ModelInputData:
        return ModelInputData(
            input=list(data.model_data.input) + _duplicate_tool_call_input(),
            instructions=data.model_data.instructions,
        )

    await Runner.run(
        agent,
        input="start",
        run_config=RunConfig(call_model_input_filter=filter_fn),
    )

    # Collapsing the repeated call must not move it behind its output; the Responses API
    # rejects a function_call_output whose function_call has not been sent yet.
    assert _sent_item_types(model.calls[-1].input) == [
        "function_call",
        "function_call_output",
    ]


@pytest.mark.asyncio
async def test_call_model_input_filter_keeps_duplicate_item_order_streamed() -> None:
    model = ScriptedModel()
    agent = Agent(name="test", model=model)
    model.enqueue([get_text_message("ok")])

    async def filter_fn(data: CallModelData[Any]) -> ModelInputData:
        return ModelInputData(
            input=list(data.model_data.input) + _duplicate_tool_call_input(),
            instructions=data.model_data.instructions,
        )

    result = Runner.run_streamed(
        agent,
        input="start",
        run_config=RunConfig(call_model_input_filter=filter_fn),
    )
    async for _ in result.stream_events():
        pass

    assert _sent_item_types(model.calls[-1].input) == [
        "function_call",
        "function_call_output",
    ]


@pytest.mark.asyncio
async def test_call_model_input_filter_keeps_duplicate_output_order_non_streamed() -> None:
    model = ScriptedModel()
    agent = Agent(name="test", model=model)
    model.enqueue([get_text_message("ok")])

    def filter_fn(data: CallModelData[Any]) -> ModelInputData:
        return ModelInputData(
            input=list(data.model_data.input) + _duplicate_tool_output_input(),
            instructions=data.model_data.instructions,
        )

    await Runner.run(
        agent,
        input="start",
        run_config=RunConfig(call_model_input_filter=filter_fn),
    )

    assert _sent_item_types(model.calls[-1].input) == [
        "function_call",
        "function_call_output",
    ]
    assert model.calls[-1].input[-1]["output"] == "new"


@pytest.mark.asyncio
async def test_call_model_input_filter_keeps_duplicate_output_order_streamed() -> None:
    model = ScriptedModel()
    agent = Agent(name="test", model=model)
    model.enqueue([get_text_message("ok")])

    async def filter_fn(data: CallModelData[Any]) -> ModelInputData:
        return ModelInputData(
            input=list(data.model_data.input) + _duplicate_tool_output_input(),
            instructions=data.model_data.instructions,
        )

    result = Runner.run_streamed(
        agent,
        input="start",
        run_config=RunConfig(call_model_input_filter=filter_fn),
    )
    async for _ in result.stream_events():
        pass

    assert _sent_item_types(model.calls[-1].input) == [
        "function_call",
        "function_call_output",
    ]
    assert model.calls[-1].input[-1]["output"] == "new"


@pytest.mark.asyncio
async def test_call_model_input_filter_keeps_reasoning_before_required_follower() -> None:
    model = ScriptedModel()
    agent = Agent(name="test", model=model)
    model.enqueue([get_text_message("ok")])

    def filter_fn(data: CallModelData[Any]) -> ModelInputData:
        return ModelInputData(
            input=list(data.model_data.input) + _duplicate_reasoning_input(),
            instructions=data.model_data.instructions,
        )

    await Runner.run(
        agent,
        input="start",
        run_config=RunConfig(call_model_input_filter=filter_fn),
    )

    assert _sent_item_types(model.calls[-1].input) == [
        "reasoning",
        "function_call",
    ]
    reasoning_items = [item for item in model.calls[-1].input if item.get("type") == "reasoning"]
    assert len(reasoning_items) == 1
    assert reasoning_items[0]["summary"] == [{"type": "summary_text", "text": "new"}]
