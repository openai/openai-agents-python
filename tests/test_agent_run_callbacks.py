from __future__ import annotations

import asyncio
import logging
from typing import Any, Literal

import pytest
from openai.types.responses import (
    Response,
    ResponseApplyPatchToolCall,
    ResponseCompletedEvent,
    ResponseFailedEvent,
)
from openai.types.responses.response_output_item import LocalShellCall
from openai.types.responses.response_usage import (
    InputTokensDetails,
    InputTokensDetailsCacheWriteTokensDetails,
    OutputTokensDetails,
    ResponseUsage,
)

from agents import (
    Agent,
    ApplyPatchTool,
    ComputerProvider,
    ComputerTool,
    LocalShellTool,
    ModelBehaviorError,
    ModelResponse,
    ModelRetrySettings,
    ModelSettings,
    RetryDecision,
    RunConfig,
    RunContextWrapper,
    RunHooks,
    RunInputQueue,
    Runner,
    RunResultStreaming,
    RunState,
    ShellTool,
    add_trace_processor,
    agent_span,
    function_tool,
    get_trace_processors,
    set_trace_processors,
    set_tracing_disabled,
    trace,
)
from agents.lifecycle import AgentHooks
from agents.logger import logger
from agents.models._response_terminal import response_terminal_failure_error
from agents.testing import ModelStep, ScriptedModel, assistant_message, function_call
from agents.tracing import Span, setup as tracing_setup
from agents.tracing.provider import DefaultTraceProvider
from agents.tracing.span_data import AgentSpanData
from agents.usage import Usage

from .model_test_helpers import get_exact_output_stream_step, get_response_obj
from .test_apply_patch_tool import RecordingEditor
from .test_computer_tool_lifecycle import FakeComputer
from .test_responses import get_handoff_tool_call
from .testing_processor import SpanProcessorForTests
from .utils.hitl import make_shell_call

MODES = ["run", "run_sync", "run_streamed"]


class CountingProcessor(SpanProcessorForTests):
    """Keeps per-agent counts the way an opted-in processor would."""

    def __init__(self) -> None:
        super().__init__()
        self.counts: dict[str, dict[str, Any]] = {}
        self.events: list[tuple[str, str]] = []
        self.uncounted: list[str] = []

    def _bump(self, span: Span[AgentSpanData], key: str, event: str) -> None:
        self.events.append((event, span.span_data.name))
        if span.span_id not in self.counts:
            self.uncounted.append(event)
            return
        self.counts[span.span_id][key] += 1

    def on_agent_run_start(self, span: Span[AgentSpanData]) -> None:
        self.events.append(("agent_run_start", span.span_data.name))
        self.counts[span.span_id] = {
            "name": span.span_data.name,
            "model_calls": 0,
            "model_responses": 0,
            "local_tools": 0,
            "usage": Usage(),
        }

    def on_model_call_start(self, span: Span[AgentSpanData]) -> None:
        self._bump(span, "model_calls", "model_call_start")

    def on_model_call_end(self, span: Span[AgentSpanData], usage: Usage) -> None:
        self._bump(span, "model_responses", "model_call_end")
        if span.span_id in self.counts:
            self.counts[span.span_id]["usage"].add(usage)

    def on_local_tool_start(self, span: Span[AgentSpanData]) -> None:
        self._bump(span, "local_tools", "local_tool_start")

    def agent_spans(self) -> list[Span[Any]]:
        return [s for s in self.get_ordered_spans() if s.span_data.type == "agent"]


class FailingProcessor(SpanProcessorForTests):
    def on_agent_run_start(self, span: Span[AgentSpanData]) -> None:
        raise RuntimeError("boom")

    def on_model_call_start(self, span: Span[AgentSpanData]) -> None:
        raise RuntimeError("boom")

    def on_model_call_end(self, span: Span[AgentSpanData], usage: Usage) -> None:
        # A cancelled export belongs to the processor, even during model failure.
        export: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        export.cancel()
        export.result()


@pytest.fixture
def processors(monkeypatch: pytest.MonkeyPatch) -> tuple[CountingProcessor, SpanProcessorForTests]:
    counting = CountingProcessor()
    ordinary = SpanProcessorForTests()
    provider = DefaultTraceProvider()
    provider.set_processors([FailingProcessor(), counting, ordinary])
    monkeypatch.setattr(tracing_setup, "GLOBAL_TRACE_PROVIDER", provider)
    return counting, ordinary


def _run(mode: str, agent: Agent[Any], input: str | RunState[Any], **kwargs: Any) -> Any:
    if mode == "run_sync":
        return Runner.run_sync(agent, input, **kwargs)

    async def go() -> Any:
        if mode == "run_streamed":
            result = Runner.run_streamed(agent, input, **kwargs)
            async for _ in result.stream_events():
                pass
            return result
        return await Runner.run(agent, input, **kwargs)

    return asyncio.run(go())


@pytest.mark.parametrize("mode", MODES)
def test_steer_at_model_start_keeps_the_first_turn(
    mode: str, processors: tuple[CountingProcessor, SpanProcessorForTests]
) -> None:
    updates = RunInputQueue()

    class CorrectOnce(SpanProcessorForTests):
        corrected = False

        def on_model_call_start(self, span: Span[AgentSpanData]) -> None:
            if not self.corrected:
                self.corrected = True
                updates.steer("correction")

    add_trace_processor(CorrectOnce())
    model = ScriptedModel([[assistant_message("corrected")]])
    agent = Agent(name="editor", model=model)
    result = _run(mode, agent, "draft", run_config=RunConfig(input_queue=updates), max_turns=1)

    assert result.final_output == "corrected"
    assert len(model.calls) == result.context_wrapper.usage.requests == 1
    assert model.calls[0].input == [
        {"role": "user", "content": "draft"},
        {"role": "user", "content": "correction"},
    ]
    assert not updates.pending_input
    assert not result.to_state().has_remaining_turns


async def _cancel_at_model_start(
    agent: Agent[Any], input: str | RunState[Any]
) -> RunResultStreaming:
    class Cancel(SpanProcessorForTests):
        def on_model_call_start(self, span: Span[AgentSpanData]) -> None:
            result.cancel()

    original = get_trace_processors()
    add_trace_processor(Cancel())
    try:
        result = Runner.run_streamed(agent, input)
        async for _ in result.stream_events():
            pass
        return result
    finally:
        set_trace_processors(list(original))


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout", [None, 10.0])
async def test_cancel_at_model_start_skips_dispatch(
    processors: tuple[CountingProcessor, SpanProcessorForTests], timeout: float | None
) -> None:
    device = FakeComputer()
    disposed: list[FakeComputer] = []

    async def dispose(*, run_context: RunContextWrapper[Any], computer: FakeComputer) -> None:
        # A pending task cancellation can interrupt the first suspension during cleanup.
        await asyncio.sleep(0)
        disposed.append(computer)

    provider = ComputerProvider(create=lambda **_: device, dispose=dispose)
    model = ScriptedModel([[assistant_message("unexpected")]])
    agent = Agent(
        name="worker",
        model=model,
        model_settings=ModelSettings(timeout=timeout),
        tools=[ComputerTool(computer=provider)],
    )
    result = await _cancel_at_model_start(agent, "start")

    assert not model.calls
    assert disposed == [device]
    assert result.current_turn == result.context_wrapper.usage.requests == 0
    assert processors[0].events == [("agent_run_start", "worker"), ("model_call_start", "worker")]


@pytest.mark.asyncio
@pytest.mark.parametrize("conversation_id", [None, "conv_test"])
async def test_cancel_at_model_start_preserves_approved_output_and_input(
    processors: tuple[CountingProcessor, SpanProcessorForTests], conversation_id: str | None
) -> None:
    calls: list[str] = []

    @function_tool(needs_approval=True)
    def lookup() -> str:
        calls.append("lookup")
        return "ok"

    model = ScriptedModel(
        [[function_call("lookup", {}, call_id="c1")], [assistant_message("done")]]
    )
    agent = Agent(name="worker", model=model, tools=[lookup])
    first = await Runner.run(agent, "start", max_turns=2, conversation_id=conversation_id)
    state = first.to_state()
    state.approve(first.interruptions[0])
    state.add_input("deliver once")
    pending = state.pending_input

    result = await _cancel_at_model_start(agent, state)

    assert calls == ["lookup"]
    assert len(model.calls) == result.current_turn == 1
    snapshot = result.to_state()
    for saved in (state, snapshot):
        assert saved.has_remaining_turns
        assert saved.pending_input == (pending if conversation_id else [])
    restored = await RunState.from_string(agent, snapshot.to_string())
    final = await Runner.run(agent, restored)
    assert final.final_output == "done"
    assert len(model.calls) == 2
    assert calls == ["lookup"]
    sent = model.calls[-1].input
    assert sent.count(pending[0]) == 1
    assert [
        (item["call_id"], item["output"])
        for item in sent
        if item.get("type") == "function_call_output"
    ] == [("c1", "ok")]
    assert restored.pending_input == []


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["shell", "patch"])
@pytest.mark.parametrize("mode", ["immediate", "after_turn"])
async def test_cancel_at_local_tool_start(
    processors: tuple[CountingProcessor, SpanProcessorForTests],
    kind: str,
    mode: Literal["immediate", "after_turn"],
) -> None:
    class Cancel(SpanProcessorForTests):
        def on_local_tool_start(self, span: Span[AgentSpanData]) -> None:
            result.cancel(mode=mode)

    add_trace_processor(Cancel())
    requests: list[Any] = []
    editor = RecordingEditor()

    def execute(request: Any) -> str:
        requests.append(request)
        return "ok"

    call = (
        make_shell_call("c1")
        if kind == "shell"
        else ResponseApplyPatchToolCall(
            type="apply_patch_call",
            id="patch",
            call_id="c1",
            status="completed",
            operation={"type": "delete_file", "path": "fixture.txt"},
        )
    )
    model = ScriptedModel([get_exact_output_stream_step([call])])
    agent = Agent(
        name="worker",
        model=model,
        tools=[ShellTool(executor=execute), ApplyPatchTool(editor=editor)],
    )
    result = Runner.run_streamed(agent, "start")
    async for _ in result.stream_events():
        pass

    assert processors[0].events.count(("local_tool_start", "worker")) == 1
    assert len(requests) + len(editor.operations) == (1 if mode == "after_turn" else 0)
    assert len(model.calls) == 1


def _usage(requests: int, input_tokens: int, output_tokens: int) -> Usage:
    return Usage(
        requests=requests,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=input_tokens + output_tokens,
    )


class UsageRecorder(SpanProcessorForTests):
    def __init__(self) -> None:
        super().__init__()
        self.received: list[Usage] = []

    def on_model_call_end(self, span: Span[AgentSpanData], usage: Usage) -> None:
        self.received.append(usage)


def _two_request_usage() -> Usage:
    usage = Usage()
    usage.add(
        Usage(
            requests=1,
            input_tokens=10,
            output_tokens=5,
            total_tokens=15,
            input_tokens_details=InputTokensDetails(
                cached_tokens=2,
                cache_write_tokens=4,
                cache_write_tokens_details=InputTokensDetailsCacheWriteTokensDetails(
                    ttl_30m_tokens=1, ttl_12h_tokens=3
                ),
            ),
            output_tokens_details=OutputTokensDetails(reasoning_tokens=2),
        )
    )
    usage.add(_usage(1, 4, 1))
    return usage


@pytest.mark.parametrize("mode", MODES)
def test_processor_cannot_change_response_or_other_processors_usage(
    mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    hook_totals: list[int] = []

    class MutatingProcessor(UsageRecorder):
        def on_model_call_end(self, span: Span[AgentSpanData], usage: Usage) -> None:
            usage.total_tokens = 99
            usage.input_tokens_details.cached_tokens = 99
            usage.output_tokens_details.reasoning_tokens = 99
            entry = usage.request_usage_entries[0]
            entry.total_tokens = 99
            entry.output_tokens_details.reasoning_tokens = 99
            split = entry.input_tokens_details.cache_write_tokens_details
            if split is not None:
                split.ttl_30m_tokens = 99
            usage.request_usage_entries.clear()
            super().on_model_call_end(span, usage)

    class Hooks(AgentHooks[Any]):
        async def on_llm_end(
            self, context: RunContextWrapper[Any], agent: Agent[Any], response: ModelResponse
        ) -> None:
            hook_totals.append(response.usage.total_tokens)

    provider = DefaultTraceProvider()
    mutator, observer = MutatingProcessor(), UsageRecorder()
    provider.set_processors([mutator, observer])
    monkeypatch.setattr(tracing_setup, "GLOBAL_TRACE_PROVIDER", provider)
    step = ModelStep(output=[assistant_message("done")], usage=_two_request_usage())
    agent = Agent(name="test", model=ScriptedModel([step]), hooks=Hooks())
    result = _run(mode, agent, "hello")

    (changed,) = mutator.received
    assert changed.total_tokens == 99 and not changed.request_usage_entries
    assert observer.received == [_two_request_usage()]
    assert hook_totals == [20]
    assert result.raw_responses[0].usage == _two_request_usage()
    assert result.context_wrapper.usage == _two_request_usage()


@pytest.mark.parametrize("with_breakdown", [True, False])
def test_model_call_end_only_exposes_usage_counters(
    monkeypatch: pytest.MonkeyPatch, with_breakdown: bool
) -> None:
    recorder = UsageRecorder()
    provider = DefaultTraceProvider()
    provider.set_processors([recorder])
    monkeypatch.setattr(tracing_setup, "GLOBAL_TRACE_PROVIDER", provider)

    usage = _two_request_usage() if with_breakdown else _usage(1, 10, 5)
    extra = {"provider_note": "synthetic"}
    for counts in (usage, *usage.request_usage_entries):
        details = counts.input_tokens_details
        split = details.cache_write_tokens_details
        if split is not None:
            details.cache_write_tokens_details = split.model_copy(update=extra)
        counts.input_tokens_details = details.model_copy(update=extra)
        counts.output_tokens_details = counts.output_tokens_details.model_copy(update=extra)

    step = ModelStep(output=[assistant_message("done")], usage=usage)
    result = Runner.run_sync(
        Agent(name="test", model=ScriptedModel([step])),
        "hello",
        run_config=RunConfig(trace_include_sensitive_data=False),
    )

    assert result.raw_responses[0].usage == usage
    expected = _two_request_usage() if with_breakdown else _usage(1, 10, 5)
    assert recorder.received == [expected]


@pytest.mark.parametrize("mode", MODES)
def test_aborted_llm_start_does_not_count_as_a_model_call(
    mode: str, processors: tuple[CountingProcessor, SpanProcessorForTests]
) -> None:
    class StopBeforeCall(RunHooks[Any]):
        async def on_llm_start(self, *args: Any, **kwargs: Any) -> None:
            raise RuntimeError("Stopped before model dispatch")

    counting, _ = processors
    model = ScriptedModel([[assistant_message("unused")]])
    with pytest.raises(RuntimeError, match="Stopped before model dispatch"):
        _run(mode, Agent(name="stopped", model=model), "hello", hooks=StopBeforeCall())

    assert not model.calls
    assert counting.events == [("agent_run_start", "stopped")]


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("success", [True, False], ids=["success", "failure"])
def test_retries_count_once_and_include_reported_usage(
    mode: str, success: bool, processors: tuple[CountingProcessor, SpanProcessorForTests]
) -> None:
    counting, _ = processors
    first = get_response_obj([], usage=_usage(1, 10, 2))
    model = ScriptedModel([response_terminal_failure_error("response.failed", first)])
    last = _usage(1, 20, 1)
    if success:
        model.enqueue(ModelStep(output=[assistant_message("ok")], usage=last))
    elif mode == "run_streamed":
        model.enqueue(
            ModelStep.stream(
                [
                    ResponseFailedEvent(
                        type="response.failed",
                        response=get_response_obj([], usage=last),
                        sequence_number=0,
                    )
                ]
            )
        )
    else:
        model.enqueue(
            response_terminal_failure_error("response.failed", get_response_obj([], usage=last))
        )

    agent = Agent(
        name="retry",
        model=model,
        model_settings=ModelSettings(
            retry=ModelRetrySettings(
                max_retries=1,
                policy=lambda _: RetryDecision(retry=True, delay=0),
            )
        ),
    )
    if success:
        result = _run(mode, agent, "hello")
        assert result.final_output == "ok"
    else:
        with pytest.raises(ModelBehaviorError, match="response.failed"):
            _run(mode, agent, "hello")

    assert len(model.calls) == 2
    assert counting.events == [
        ("agent_run_start", "retry"),
        ("model_call_start", "retry"),
        ("model_call_end", "retry"),
    ]
    usage = counting.counts[counting.agent_spans()[0].span_id]["usage"]
    assert (usage.requests, usage.input_tokens, usage.output_tokens, usage.total_tokens) == (
        2,
        30,
        3,
        33,
    )
    assert [entry.total_tokens for entry in usage.request_usage_entries] == [12, 21]


@pytest.mark.parametrize("mode", MODES)
def test_counts_model_calls_tools_and_usage_per_agent(
    mode: str, processors: tuple[CountingProcessor, SpanProcessorForTests]
) -> None:
    counting, _ = processors

    @function_tool
    def lookup() -> str:
        return "SECRET-RESULT"

    target = Agent(
        name="target",
        model=ScriptedModel([ModelStep(output=[assistant_message("done")], usage=_usage(1, 5, 1))]),
    )
    agent = Agent(
        name="triage",
        tools=[lookup],
        handoffs=[target],
        model=ScriptedModel(
            [
                ModelStep(
                    output=[function_call("lookup", {"q": "SECRET-ARG"}, call_id="c1")],
                    usage=_usage(1, 10, 2),
                ),
                ModelStep(output=[get_handoff_tool_call(target)], usage=_usage(1, 20, 3)),
            ]
        ),
    )

    result = _run(mode, agent, "SECRET-PROMPT")

    assert result.final_output == "done"
    assert counting.uncounted == []
    spans = counting.agent_spans()
    assert [s.span_data.name for s in spans] == ["triage", "target"]
    triage, handed_off = (counting.counts[s.span_id] for s in spans)
    assert (triage["model_calls"], triage["model_responses"], triage["local_tools"]) == (2, 2, 1)
    assert triage["usage"].input_tokens == 30
    assert triage["usage"].output_tokens == 5
    assert (handed_off["model_calls"], handed_off["local_tools"]) == (1, 0)
    assert handed_off["usage"].input_tokens == 5
    assert counting.events[0] == ("agent_run_start", "triage")
    assert counting.events.index(("agent_run_start", "target")) > counting.events.index(
        ("model_call_end", "triage")
    )
    # The callbacks carry the span and usage only, never prompts, arguments or results.
    assert "SECRET" not in repr(counting.events)


@pytest.mark.parametrize("mode", MODES)
def test_agent_with_no_calls_reports_zero(
    mode: str, processors: tuple[CountingProcessor, SpanProcessorForTests]
) -> None:
    counting, _ = processors
    agent = Agent(name="quiet", model=ScriptedModel([[assistant_message("hi")]]))

    _run(mode, agent, "hello")

    (span,) = counting.agent_spans()
    counts = counting.counts[span.span_id]
    assert counts["local_tools"] == 0
    assert counts["model_calls"] == 1


def _shell_step(shell_call: LocalShellCall) -> ModelStep:
    # Automatic streaming does not cover local shell calls, so give the stream explicitly.
    response = Response(
        id="resp-shell",
        created_at=0,
        model="scripted-model",
        object="response",
        output=[shell_call],
        tool_choice="none",
        tools=[],
        parallel_tool_calls=False,
        usage=ResponseUsage(
            input_tokens=0,
            output_tokens=0,
            total_tokens=0,
            input_tokens_details=InputTokensDetails(cached_tokens=0, cache_write_tokens=0),
            output_tokens_details=OutputTokensDetails(reasoning_tokens=0),
        ),
    )
    completed = ResponseCompletedEvent(
        type="response.completed", response=response, sequence_number=0
    )
    return ModelStep.stream([completed], output=[shell_call])


@pytest.mark.parametrize("mode", MODES)
def test_local_shell_call_counts_as_a_local_tool(
    mode: str, processors: tuple[CountingProcessor, SpanProcessorForTests]
) -> None:
    counting, _ = processors
    executed: list[Any] = []

    def executor(request: Any) -> str:
        executed.append(request)
        return "ok"

    shell_call = LocalShellCall(
        id="local_1",
        call_id="call_local_1",
        type="local_shell_call",
        action={"type": "exec", "command": ["echo", "test"], "env": {}},  # type: ignore[arg-type]
        status="in_progress",
    )
    agent = Agent(
        name="shell",
        tools=[LocalShellTool(executor=executor)],
        model=ScriptedModel([_shell_step(shell_call), [assistant_message("done")]]),
    )

    _run(mode, agent, "run it")

    assert len(executed) == 1
    (span,) = counting.agent_spans()
    assert counting.counts[span.span_id]["local_tools"] == 1
    assert counting.uncounted == []


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("behavior", ["run_llm_again", "stop_on_first_tool"])
def test_resumed_approved_tool_runs_after_agent_run_start(
    mode: str, behavior: str, processors: tuple[CountingProcessor, SpanProcessorForTests]
) -> None:
    counting, _ = processors
    agent_starts: list[str] = []

    class Hooks(AgentHooks[Any]):
        async def on_start(self, context: Any, agent: Agent[Any]) -> None:
            agent_starts.append(agent.name)

    @function_tool(needs_approval=True)
    def approved_tool() -> str:
        return "tool result"

    agent = Agent(
        name="approval agent",
        tools=[approved_tool],
        hooks=Hooks(),
        model=ScriptedModel(
            [[function_call("approved_tool", {}, call_id="c1")], [assistant_message("done")]]
        ),
        tool_use_behavior=behavior,  # type: ignore[arg-type]
    )

    first = _run(mode, agent, "run the tool")
    assert len(first.interruptions) == 1
    state = first.to_state()
    state.approve(first.interruptions[0])
    counting.events.clear()
    agent_starts.clear()
    first_span_ids = set(counting.counts)

    result = _run(mode, agent, state)

    assert result.final_output == ("tool result" if behavior == "stop_on_first_tool" else "done")
    assert counting.uncounted == []
    assert counting.events[:2] == [
        ("agent_run_start", "approval agent"),
        ("local_tool_start", "approval agent"),
    ]
    (resumed_id,) = set(counting.counts) - first_span_ids
    resumed = counting.counts[resumed_id]
    assert resumed["local_tools"] == 1
    if behavior == "stop_on_first_tool":
        # The agent start hook never runs here, but the counts still start at zero.
        assert agent_starts == []
        assert resumed["model_calls"] == 0
        assert resumed["usage"].requests == 0
    else:
        assert resumed["model_calls"] == 1


def test_manual_agent_span_leaves_counts_unset(
    processors: tuple[CountingProcessor, SpanProcessorForTests],
) -> None:
    counting, _ = processors
    agent = Agent(name="inner", model=ScriptedModel([[assistant_message("done")]]))

    with trace("manual"):
        with agent_span(name="manual") as manual:
            Runner.run_sync(agent, "hello")

    assert manual.span_id not in counting.counts
    spans = counting.agent_spans()
    assert {s.span_data.name for s in spans} == {"manual", "inner"}
    assert all(name == "inner" for _, name in counting.events)


@pytest.mark.parametrize("mode", MODES)
def test_disabled_tracing_skips_the_callbacks(
    mode: str, processors: tuple[CountingProcessor, SpanProcessorForTests]
) -> None:
    counting, _ = processors

    @function_tool
    def lookup() -> str:
        return "ok"

    agent = Agent(
        name="untraced",
        tools=[lookup],
        model=ScriptedModel(
            [[function_call("lookup", {}, call_id="c1")], [assistant_message("done")]]
        ),
    )

    result = _run(mode, agent, "go", run_config=RunConfig(tracing_disabled=True))

    assert result.final_output == "done"
    assert counting.events == []
    assert counting.counts == {}


def test_failing_processor_does_not_stop_the_run(
    processors: tuple[CountingProcessor, SpanProcessorForTests], caplog: pytest.LogCaptureFixture
) -> None:
    counting, _ = processors
    agent = Agent(name="ok", model=ScriptedModel([[assistant_message("done")]]))

    assert Runner.run_sync(agent, "hello").final_output == "done"

    assert "Error in trace processor during on_agent_run_start" in caplog.text
    assert "Error in trace processor during on_model_call_start" in caplog.text
    assert "Error in trace processor during on_model_call_end" in caplog.text
    (span,) = counting.agent_spans()
    assert counting.counts[span.span_id]["model_calls"] == 1


@pytest.mark.parametrize("mode", MODES)
def test_disabling_tracing_mid_run_stops_new_callbacks(
    mode: str, processors: tuple[CountingProcessor, SpanProcessorForTests]
) -> None:
    class DisableTracing(RunHooks[Any]):
        async def on_llm_start(self, *args: Any, **kwargs: Any) -> None:
            set_tracing_disabled(True)

    @function_tool
    def lookup() -> str:
        return "ok"

    counting, _ = processors
    agent = Agent(
        name="first",
        tools=[lookup],
        model=ScriptedModel(
            [[function_call("lookup", {}, call_id="c1")], [assistant_message("done")]]
        ),
    )
    try:
        result = _run(mode, agent, "go", hooks=DisableTracing())
        assert result.final_output == "done"
        assert counting.events == [("agent_run_start", "first")]
    finally:
        set_tracing_disabled(False)

    next_agent = Agent(name="next", model=ScriptedModel([[assistant_message("done")]]))
    _run(mode, next_agent, "go")
    assert counting.events[-1] == ("model_call_end", "next")


def test_processor_and_logging_failures_do_not_interrupt_usage_delivery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class BrokenObserver(SpanProcessorForTests):
        def on_model_call_end(self, span: Span[AgentSpanData], usage: Usage) -> None:
            raise RuntimeError("processor unavailable")

    class BrokenHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            raise OSError("log unavailable")

    observer = UsageRecorder()
    provider = DefaultTraceProvider()
    provider.set_processors([BrokenObserver(), observer])
    monkeypatch.setattr(tracing_setup, "GLOBAL_TRACE_PROVIDER", provider)
    agent = Agent(name="test", model=ScriptedModel([[assistant_message("done")]]))
    handler = BrokenHandler(level=logging.ERROR)
    logger.addHandler(handler)
    try:
        result = Runner.run_sync(agent, "go")
    finally:
        logger.removeHandler(handler)
    assert result.final_output == "done"
    assert observer.received == [result.context_wrapper.usage]
