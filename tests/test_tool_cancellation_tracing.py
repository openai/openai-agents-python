"""Cancellation marks the function span without describing the tool's outcome."""

from __future__ import annotations

import asyncio
import sys
from typing import Any

import pytest
from openai.types.responses import ResponseCustomToolCall

from agents import Agent, CustomTool, FunctionTool, RunConfig, Runner
from agents.decorators import tool
from agents.items import TResponseOutputItem
from agents.testing import ScriptedModel, function_call
from agents.tracing import Span, get_current_span

from .model_test_helpers import get_exact_output_stream_step
from .testing_processor import SPAN_PROCESSOR_TESTING


@pytest.mark.asyncio
@pytest.mark.parametrize("custom", [False, True], ids=["function", "custom"])
@pytest.mark.parametrize(
    ("streaming", "existing_error"),
    [(False, None), (True, None), (False, {"message": "Earlier error", "data": None})],
    ids=["run", "stream", "earlier-error"],
)
async def test_function_span_cancellation(
    monkeypatch: pytest.MonkeyPatch, custom: bool, streaming: bool, existing_error: Any
) -> None:
    started, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
    ended = {name: asyncio.Event() for name in ("active", "completed")}
    snapshots: list[dict[str, Any]] = []
    original = SPAN_PROCESSOR_TESTING.on_span_end

    def on_span_end(span: Span[Any]) -> None:
        original(span)
        snapshot = span.export()
        assert snapshot is not None
        snapshots.append(snapshot)
        if span.span_data.type == "function":
            ended[span.span_data.name].set()

    monkeypatch.setattr(SPAN_PROCESSOR_TESTING, "on_span_end", on_span_end)

    async def active(value: str) -> str:
        if existing_error is not None:
            span = get_current_span()
            assert span is not None
            span.set_error(existing_error)
        started.set()
        try:
            await release.wait()
            return value
        finally:
            finished.set()

    @tool
    async def completed() -> None:
        return None

    active_tool: CustomTool | FunctionTool
    active_call: TResponseOutputItem
    if custom:
        active_tool = CustomTool(
            name="active",
            description="Wait for release",
            on_invoke_tool=lambda _, value: active(value),
        )
        active_call = ResponseCustomToolCall(
            type="custom_tool_call", name="active", call_id="active", input="private-input"
        )
        expected_input = "private-input"
    else:
        active_tool = tool(active)
        active_call = function_call("active", {"value": "private-input"}, call_id="active")
        expected_input = '{"value":"private-input"}'

    calls = [active_call, function_call("completed", {}, call_id="completed")]
    model = ScriptedModel([get_exact_output_stream_step(calls) if custom and streaming else calls])
    agent = Agent(name="cancellation", tools=[active_tool, completed], model=model)
    config = RunConfig(trace_include_sensitive_data=not streaming)
    result = Runner.run_streamed(agent, "go", run_config=config) if streaming else None

    async def run() -> None:
        if result is None:
            await Runner.run(agent, "go", run_config=config)
        else:
            async for _ in result.stream_events():
                pass

    task = asyncio.create_task(run())
    try:
        await asyncio.wait_for(started.wait(), 2)
        await asyncio.wait_for(ended["completed"].wait(), 2)
        if result is None:
            task.cancel("private-cancellation")
            with pytest.raises(asyncio.CancelledError) as caught:
                await asyncio.wait_for(task, 2)
            # Cancellation messages propagate to awaiters starting in Python 3.11.
            if sys.version_info >= (3, 11):
                assert caught.value.args == ("private-cancellation",)
        else:
            result.cancel(mode="immediate")
            await asyncio.wait_for(task, 2)
            assert result.is_complete
        await asyncio.wait_for(ended["active"].wait(), 2)

        function_spans = [s for s in snapshots if s["span_data"]["type"] == "function"]
        assert len(function_spans) == 2
        functions = {s["span_data"]["name"]: s for s in function_spans}
        assert set(functions) == {"active", "completed"}
        active_span, completed_span = functions["active"], functions["completed"]
        assert active_span["error"] == (
            existing_error or {"message": "Function span cancelled", "data": None}
        )
        assert completed_span["error"] is None
        assert active_span["id"] != completed_span["id"]
        assert active_span["parent_id"] == completed_span["parent_id"]
        assert active_span["span_data"]["output"] is completed_span["span_data"]["output"] is None
        assert active_span["span_data"]["input"] == (None if streaming else expected_input)
        assert all(s["error"] is None for s in snapshots if s["span_data"]["type"] != "function")
    finally:
        release.set()
        if result is not None:
            result.cancel(mode="immediate")
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if result is not None and result.run_loop_task is not None:
            await asyncio.gather(result.run_loop_task, return_exceptions=True)
        if started.is_set():
            await asyncio.wait_for(finished.wait(), 2)
            await asyncio.wait_for(ended["active"].wait(), 2)
