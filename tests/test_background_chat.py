import asyncio
import json
import traceback
from collections.abc import AsyncIterator
from contextlib import closing, suppress
from typing import Any

import pytest
from openai.types.responses import ResponseTextDeltaEvent

from agents import (
    Agent,
    AgentHooks,
    GuardrailFunctionOutput,
    InputGuardrailTripwireTriggered,
    ModelBehaviorError,
    ModelRetrySettings,
    ModelSettings,
    OutputGuardrailTripwireTriggered,
    RunConfig,
    RunContextWrapper,
    Runner,
    SQLiteSession,
    ToolGuardrailFunctionOutput,
    ToolTimeoutError,
    TResponseInputItem,
    UserError,
    retry_policies,
    tool_namespace,
)
from agents.decorators import input_guardrail, output_guardrail, tool, tool_input_guardrail
from agents.extensions import background
from agents.extensions.background import run_chat
from agents.models.multi_provider import MultiProvider
from agents.testing import ModelCall, ModelStep, ScriptedModel, assistant_message, function_call

from .utils.cancellation import task_expecting_cancellation


def start(name: str = "billing"):
    return function_call(
        "start_background_task", {"agent": name, "task": "Look up " + name}, call_id="start-" + name
    )


def read(call_id: str = "read"):
    return function_call("read_background_result", {}, call_id=call_id)


def report(call: ModelCall) -> dict[str, Any]:
    item = call.input[-1]
    assert item["type"] == "function_call_output"
    return json.loads(item["output"])


@pytest.mark.parametrize(
    ("config", "owned"),
    [
        (None, True),
        ({"tracing_disabled": True}, True),
        (RunConfig(), False),
        ({"model_provider": MultiProvider()}, False),
    ],
    ids=["omitted", "default-dict", "config", "explicit-dict"],
)
async def test_background_runs_close_only_providers_they_create(
    monkeypatch: pytest.MonkeyPatch, config: RunConfig | dict[str, Any] | None, owned: bool
) -> None:
    closed: list[MultiProvider] = []

    async def close(provider: MultiProvider) -> None:
        closed.append(provider)

    monkeypatch.setattr(MultiProvider, "aclose", close)
    worker = Agent(name="billing", model=ScriptedModel([[assistant_message("Paid.")]]))
    async with background.BackgroundAgents([worker], run_config=config) as jobs:
        task = jobs.start("billing", "Check my bill.")
        assert await jobs.next_completed() is task
        assert not closed
    assert len(closed) == (1 if owned else 0)

    assistant = Agent(
        name="assistant", model=ScriptedModel([[read()], [assistant_message("Paid.")]])
    )
    reply = await background.prepare_reply(
        assistant,
        history=[],
        agent_name="billing",
        output=task.result().final_output,
        run_config=config,
    )
    assert reply == "Paid."
    assert len(closed) == (2 if owned else 0)


@pytest.mark.parametrize("case", ["internal", "deadline", "late_return", "custom"])
async def test_background_tool_keeps_its_timeout_policy(case: str) -> None:
    @tool(
        timeout=0.05,
        failure_error_function=None,
        timeout_behavior="raise_exception" if case == "deadline" else "error_as_result",
        timeout_error_function=(lambda ctx, error: "Still checking.") if case == "custom" else None,
    )
    async def lookup() -> str:
        if case == "internal":
            raise asyncio.TimeoutError("Upstream timeout")
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            if case == "late_return":
                return "Too late"
            raise
        return "unreachable"

    agent = Agent(
        name="billing",
        tools=[lookup],
        tool_use_behavior="stop_on_first_tool",
        model=ScriptedModel([[function_call("lookup", {}, call_id="one")]]),
    )
    async with background.BackgroundAgents([agent]) as jobs:
        handle = jobs.start("billing", "Check")
        assert await asyncio.wait_for(jobs.next_completed(), 3) is handle
        if case == "internal":
            with pytest.raises(UserError, match="Upstream timeout") as caught:
                handle.result()
            assert isinstance(caught.value.__cause__, asyncio.TimeoutError)
        elif case == "deadline":
            with pytest.raises(ToolTimeoutError):
                handle.result()
        elif case == "late_return":
            assert "timed out" in handle.result().final_output
        else:
            assert handle.result().final_output == "Still checking."


async def test_provider_cleanup_preserves_the_first_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered, closing_provider, release, closed = (asyncio.Event() for _ in range(4))

    async def close(provider: MultiProvider) -> None:
        closing_provider.set()
        await release.wait()
        closed.set()

    monkeypatch.setattr(MultiProvider, "aclose", close)

    async def conversation() -> None:
        async with background.BackgroundAgents([Agent(name="billing")]):
            entered.set()
            await asyncio.Event().wait()

    owner = task_expecting_cancellation(conversation(), message="disconnect")
    try:
        await asyncio.wait_for(entered.wait(), 3)
        owner.cancel("disconnect")
        await asyncio.wait_for(closing_provider.wait(), 3)
        owner.cancel("shutdown")
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(owner, 3)
    assert closed.is_set()


async def test_prepare_reply_reads_a_saved_result_without_writing_history() -> None:
    history: list[TResponseInputItem] = [
        {"role": "user", "content": "Tell me when the blue phone is in stock."},
        {"type": "reasoning", "id": "rs_expired", "summary": []},
        {"role": "assistant", "content": "I'll let you know here."},
    ]

    @tool
    def buy() -> None:
        """Order a phone."""
        pytest.fail("A stock notice must not place an order.")

    def relay(call: ModelCall):
        assert "東京" in call.input[-1]["output"]
        assert report(call) == {
            "agent": "Inventory",
            "status": "completed",
            "output": "Available in 東京.",
        }
        return [assistant_message("The blue phone is available in Tokyo.")]

    model = ScriptedModel([[read()], ModelStep.respond(relay)])
    assistant = Agent[str](
        name="assistant", model=model, tools=[buy], instructions=lambda ctx, agent: ctx.context
    )
    config = RunConfig(
        tracing_disabled=True,
        reasoning_item_id_policy="omit",
        model_settings=ModelSettings(tool_choice="auto"),
    )
    with closing(SQLiteSession("customer")) as session:
        await session.add_items(history)
        items = await session.get_items()
        text = await background.prepare_reply(
            assistant,
            history=items,
            agent_name="Inventory",
            output="Available in 東京.",
            context="Announce the restock.",
            run_config=config,
        )
        assert await session.get_items() == items == history
    assert text == "The blue phone is available in Tokyo."
    first, second = model.calls
    assert first.input == [history[0], {"type": "reasoning", "summary": []}, history[2]]
    assert all("rs_expired" not in repr(call.input) for call in model.calls)
    assert first.system_instructions == "Announce the restock."
    assert first.model_settings.tool_choice == "read_background_result"
    assert second.model_settings.tool_choice != "read_background_result"
    assert all(
        [tool.name for tool in call.tools] == ["read_background_result"] for call in model.calls
    )
    assert assistant.tools == [buy]
    assert config.model_settings and config.model_settings.tool_choice == "auto"


@pytest.mark.parametrize("mode", ["agent_guard", "run_guard", "unread", "empty"])
async def test_prepare_reply_rejects_unchecked_or_empty_text(mode: str) -> None:
    @output_guardrail
    def block(ctx: RunContextWrapper, agent: Agent, output: Any) -> GuardrailFunctionOutput:
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    steps = [] if mode == "unread" else [[read()]]
    steps.append([assistant_message(" " if mode == "empty" else "Rejected.")])
    assistant = Agent(
        name="assistant",
        model=ScriptedModel(steps),
        output_guardrails=[block] if mode == "agent_guard" else [],
    )
    config = RunConfig(
        tracing_disabled=True, output_guardrails=[block] if mode == "run_guard" else []
    )
    with pytest.raises(UserError if mode == "empty" else OutputGuardrailTripwireTriggered):
        await background.prepare_reply(
            assistant, history=[], agent_name="Inventory", output="In stock.", run_config=config
        )


async def test_prepare_reply_rejects_invalid_results_before_calling_the_model() -> None:
    model = ScriptedModel([])
    assistant = Agent(name="assistant", model=model)
    for name, output in [(" ", "In stock."), ("Inventory", " "), ("Inventory", {"price": 100})]:
        with pytest.raises(UserError):
            await background.prepare_reply(assistant, history=[], agent_name=name, output=output)
    with pytest.raises(UserError):
        await background.prepare_reply(
            assistant.clone(handoffs=[assistant]), history=[], agent_name="Inventory", output="Yes."
        )
    assert not model.calls


async def test_rejects_run_options_that_can_change_tools_or_hide_the_result() -> None:
    model = ScriptedModel([])
    assistant = Agent(name="assistant", model=model)
    for config in (
        RunConfig(sandbox={}),
        RunConfig(call_model_input_filter=lambda c: c.model_data),
        RunConfig(model_settings={"extra_args": {"conversation": "other-chat"}}),
    ):
        with pytest.raises(UserError, match="sandbox|call_model_input_filter|extra_args"):
            await background.prepare_reply(
                assistant, history=[], agent_name="Inventory", output="Yes.", run_config=config
            )
    assert not model.calls


async def test_saved_data_stays_out_of_redacted_guardrail_errors() -> None:
    @output_guardrail
    async def check(ctx: RunContextWrapper, agent: Agent, output: Any) -> GuardrailFunctionOutput:
        checker = Agent(
            name="Check", model=ScriptedModel([[assistant_message("invalid")]]), output_type=int
        )
        await Runner.run(checker, output, run_config=RunConfig(tracing_disabled=True))
        pytest.fail("The checker must reject invalid structured output")

    assistant = Agent(
        name="Assistant",
        model=ScriptedModel([[read()], [assistant_message("In stock.")]]),
        output_guardrails=[check],
    )
    with pytest.raises(ModelBehaviorError) as raised:
        await background.prepare_reply(
            assistant,
            history=[{"role": "user", "content": "private request"}],
            agent_name="Inventory",
            output="private result",
        )
    # The caller owns its own frame. A logger can capture locals from all SDK frames.
    frames = traceback.TracebackException.from_exception(raised.value, capture_locals=True).stack
    for frame in frames[1:]:
        assert "private request" not in repr(frame.locals)
        assert "private result" not in repr(frame.locals)


class Channel:
    """Keep one user message open until the expected number of replies arrives."""

    def __init__(self, expected: int) -> None:
        self.expected = expected
        self.parts: list[str] = []
        self.replies: list[str] = []
        self.finished = asyncio.Event()

    async def incoming(self) -> AsyncIterator[str]:
        yield "Check my bill."
        await self.finished.wait()

    async def send_text(self, part: str) -> None:
        self.parts.append(part)

    async def finish_reply(self) -> None:
        self.replies.append("".join(self.parts))
        self.parts.clear()
        if len(self.replies) == self.expected:
            self.finished.set()


async def test_neither_reply_path_replays_a_hosted_mcp_approval() -> None:
    @input_guardrail(run_in_parallel=False)
    def check(ctx: RunContextWrapper, agent: Agent, items: Any) -> GuardrailFunctionOutput:
        pytest.fail("A guardrail must not receive the saved approval for another run.")

    model = ScriptedModel([])
    assistant = Agent(name="Assistant", model=model)
    channel = Channel(1)
    with closing(SQLiteSession("customer")) as session:
        await session.add_items(
            [
                {"role": "user", "content": "Reserve my phone."},
                {
                    "type": "mcp_approval_request",
                    "id": "mcpr_old",
                    "server_label": "inventory",
                    "name": "reserve",
                    "arguments": "{}",
                },
                {
                    "type": "mcp_approval_response",
                    "approval_request_id": "mcpr_old",
                    "approve": True,
                },
                {"role": "assistant", "content": "Reserved."},
            ]
        )
        history = await session.get_items()
        with pytest.raises(UserError, match="MCP approval"):
            await background.prepare_reply(
                assistant.clone(input_guardrails=[check]),
                history=history,
                agent_name="Inventory",
                output="Ready for pickup.",
            )
        with pytest.raises(UserError, match="MCP approval"):
            await run_chat(
                assistant,
                [Agent(name="Inventory")],
                session=session,
                incoming=channel.incoming(),
                send_text=channel.send_text,
                finish_reply=channel.finish_reply,
                max_tasks=1,
            )
        assert await session.get_items() == history
    assert not model.calls and not channel.parts and not channel.replies


async def test_two_results_wait_for_ack_and_share_context_and_settings_without_mutation() -> None:
    release = asyncio.Event()
    finished = [asyncio.Event(), asyncio.Event()]
    channel = Channel(3)
    values = {"billing": "Roaming charge.", "travel": "Flight delayed."}

    def instructions(ctx: RunContextWrapper[str], agent: Agent[str]) -> str:
        return "Account " + ctx.context

    def specialist(index: int, name: str) -> Agent[str]:
        async def lookup(call: ModelCall):
            assert call.system_instructions == "Account A"
            assert call.model_settings.temperature == 0.42
            assert call.model_settings.tool_choice == "auto"
            assert not call.streamed
            await release.wait()
            finished[index].set()
            return [assistant_message(values[name], item_id=name)]

        return Agent[str](
            name=name, instructions=instructions, model=ScriptedModel([ModelStep.respond(lookup)])
        )

    def relay(call: ModelCall):
        result = report(call)
        assert result["output"] == values[result["agent"]]
        return [assistant_message(result["output"], item_id="relay-" + result["agent"])]

    model = ScriptedModel(
        [
            [start(name) for name in values],
            [assistant_message("Checking both.", item_id="ack")],
            [read("first")],
            ModelStep.respond(relay),
            [read("second")],
            ModelStep.respond(relay),
        ]
    )
    supervisor = Agent[str](name="assistant", model=model, instructions=instructions)
    settings = ModelSettings(temperature=0.42, tool_choice="auto", parallel_tool_calls=True)

    async def finish_reply() -> None:
        if not channel.replies:
            release.set()
            await asyncio.gather(*(event.wait() for event in finished))
            assert len(model.calls) == 2
            assert channel.parts == ["Checking both."]
        await channel.finish_reply()

    with closing(SQLiteSession("customer")) as session:
        await asyncio.wait_for(
            run_chat(
                supervisor,
                subagents=[specialist(i, name) for i, name in enumerate(values)],
                session=session,
                incoming=channel.incoming(),
                send_text=channel.send_text,
                finish_reply=finish_reply,
                max_tasks=2,
                context="A",
                run_config=RunConfig(model_settings=settings, tracing_disabled=True),
            ),
            timeout=5,
        )
        assert [i["content"] for i in await session.get_items() if i.get("role") == "user"] == [
            "Check my bill."
        ]

    assert channel.replies[0] == "Checking both."
    assert sorted(channel.replies[1:]) == sorted(values.values())
    model.assert_complete()
    for index, call in enumerate(model.calls):
        assert call.streamed and call.system_instructions == "Account A"
        assert call.model_settings.temperature == 0.42
        if index >= 2:
            assert [t.name for t in call.tools] == ["read_background_result"]
            assert call.model_settings.parallel_tool_calls is False
            assert call.model_settings.tool_choice == (
                "read_background_result" if index % 2 == 0 else None
            )
    assert settings.tool_choice == "auto" and settings.parallel_tool_calls is True
    assert not supervisor.tools and not supervisor.output_guardrails


@pytest.mark.parametrize("cancel", [False, True])
async def test_status_cannot_duplicate_a_result_and_late_cancel_suppresses_it(cancel: bool) -> None:
    release, returning = asyncio.Event(), asyncio.Event()
    channel = Channel(2 if cancel else 3)
    task_id = None
    checks = 0

    async def lookup(call: ModelCall):
        await release.wait()
        returning.set()
        return [assistant_message("Roaming charge.", item_id="finding")]

    async def respond(call: ModelCall):
        nonlocal task_id, checks
        if call.model_settings.tool_choice == "read_background_result":
            return [read()]
        item = call.input[-1]
        if item.get("role") == "user":
            if task_id is None:
                return [start()]
            release.set()
            await returning.wait()
        elif item["call_id"] == "start-billing":
            task_id = report(call)["task_id"]
            return [assistant_message("Checking.", item_id="ack")]
        elif item["call_id"] == "read":
            assert report(call)["task_id"] == task_id
            return [assistant_message(report(call)["output"], item_id="relay")]
        else:
            status = report(call)
            assert "output" not in status
            if status["status"] == "completed":
                if cancel and status["notice"] == "pending":
                    return [
                        function_call(
                            "cancel_background_task", {"task_id": task_id}, call_id="cancel"
                        )
                    ]
                return [assistant_message(status["notice"], item_id="notice-" + item["call_id"])]
            assert status["status"] == "running"
        checks += 1
        return [
            function_call(
                "get_background_task_status", {"task_id": task_id}, call_id=f"status-{checks}"
            )
        ]

    async def incoming() -> AsyncIterator[str]:
        yield "Check my bill."
        yield "Any news?"
        await channel.finished.wait()
        yield "Did you announce it?"

    with closing(SQLiteSession("customer")) as session:
        await asyncio.wait_for(
            run_chat(
                Agent(name="assistant", model=ScriptedModel([ModelStep.respond(respond)] * 16)),
                [Agent(name="billing", model=ScriptedModel([ModelStep.respond(lookup)]))],
                session=session,
                incoming=incoming(),
                send_text=channel.send_text,
                finish_reply=channel.finish_reply,
                max_tasks=1,
            ),
            timeout=5,
        )
    assert channel.replies == (
        ["Checking.", "suppressed", "suppressed"]
        if cancel
        else ["Checking.", "pending", "Roaming charge.", "confirmed"]
    )


@pytest.mark.parametrize("status", ["failed", "interrupted"])
async def test_unsuccessful_specialist_exposes_only_status(status: str) -> None:
    called = False

    @tool(needs_approval=status == "interrupted", failure_error_function=None)
    async def restricted() -> str:
        """Simulate a protected lookup."""
        nonlocal called
        called = True
        raise RuntimeError("PRIVATE")

    def relay(call: ModelCall):
        finding = report(call)
        assert "output" not in finding and "PRIVATE" not in str(call.input)
        return [assistant_message(finding["status"], item_id="notice")]

    model = ScriptedModel(
        [
            [start()],
            [assistant_message("Checking.")],
            [read()],
            ModelStep.respond(relay),
        ]
    )
    billing = Agent(
        name="billing",
        tools=[restricted],
        model=ScriptedModel([[function_call("restricted", {}, call_id="lookup")]]),
    )
    channel = Channel(2)
    with closing(SQLiteSession("customer")) as session:
        await asyncio.wait_for(
            run_chat(
                Agent(name="assistant", model=model),
                [billing],
                session=session,
                incoming=channel.incoming(),
                send_text=channel.send_text,
                finish_reply=channel.finish_reply,
                max_tasks=1,
            ),
            timeout=5,
        )
        assert "PRIVATE" not in str(await session.get_items())
    assert channel.replies == ["Checking.", status]
    assert called == (status == "failed")


@pytest.mark.parametrize("mode", ["run_guard", "agent_guard", "skipped_read"])
async def test_no_text_escapes_a_rejected_reply(mode: str) -> None:
    @output_guardrail
    async def block(ctx: RunContextWrapper, agent: Agent, output: Any) -> GuardrailFunctionOutput:
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=output == "PRIVATE")

    channel = Channel(2)
    steps = [] if mode == "run_guard" else [[start()], [assistant_message("Checking.")]]
    if mode == "agent_guard":
        steps.append([read()])
    steps.append([assistant_message("PRIVATE", item_id="blocked")])
    supervisor = Agent(
        name="assistant",
        model=ScriptedModel(steps),
        output_guardrails=[block] if mode == "agent_guard" else [],
    )
    config = RunConfig(
        tracing_disabled=True, output_guardrails=[block] if mode == "run_guard" else []
    )
    with (
        closing(SQLiteSession("customer")) as session,
        pytest.raises(OutputGuardrailTripwireTriggered),
    ):
        await asyncio.wait_for(
            run_chat(
                supervisor,
                [Agent(name="billing", model=ScriptedModel([[assistant_message("Charge.")]]))],
                session=session,
                incoming=channel.incoming(),
                send_text=channel.send_text,
                finish_reply=channel.finish_reply,
                max_tasks=1,
                run_config=config,
            ),
            timeout=5,
        )
    assert channel.replies == ([] if mode == "run_guard" else ["Checking."])
    assert not channel.parts


async def test_late_input_check_failure_survives_stream_cleanup() -> None:
    ready = asyncio.Event()

    @input_guardrail(run_in_parallel=True)
    async def reject(ctx, agent, items):
        await ready.wait()
        # Let the producer reach the input check before saving its final answer.
        await asyncio.sleep(0.02)
        raise RuntimeError("Input check failed")

    async def answer(call: ModelCall):
        ready.set()
        return [assistant_message("Must not be saved.")]

    agent = Agent(
        name="assistant",
        model=ScriptedModel([ModelStep.respond(answer)]),
        input_guardrails=[reject],
    )
    channel = Channel(1)
    with closing(SQLiteSession("late")) as session:
        with pytest.raises(RuntimeError, match="Input check failed"):
            await asyncio.wait_for(
                run_chat(
                    agent,
                    [Agent(name="billing")],
                    session=session,
                    incoming=channel.incoming(),
                    send_text=channel.send_text,
                    finish_reply=channel.finish_reply,
                    max_tasks=1,
                ),
                3,
            )
        assert await session.get_items() == [{"role": "user", "content": "Check my bill."}]
    assert not channel.parts and not channel.replies


@pytest.mark.parametrize("during_write", [False, True])
async def test_parallel_input_tripwire_stops_the_stream_and_keeps_only_the_user_turn(
    during_write: bool,
) -> None:
    started, rejected, closed, release = (asyncio.Event() for _ in range(4))

    class Session(SQLiteSession):
        async def add_items(self, items: list[TResponseInputItem]) -> None:
            if during_write:
                started.set()
                await release.wait()
            await super().add_items(items)

    @input_guardrail(run_in_parallel=True)
    async def reject(ctx, agent, items):
        await started.wait()
        rejected.set()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    async def wait_for_cancel(call: ModelCall):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()

    model = ScriptedModel([ModelStep.respond(wait_for_cancel)])
    agent = Agent(name="assistant", model=model, input_guardrails=[reject])
    channel = Channel(1)
    with closing(Session("guarded")) as session:
        chat = asyncio.create_task(
            run_chat(
                agent,
                [Agent(name="billing")],
                session=session,
                incoming=channel.incoming(),
                send_text=channel.send_text,
                finish_reply=channel.finish_reply,
                max_tasks=1,
            )
        )
        try:
            await asyncio.wait_for(rejected.wait(), 3)
            if during_write:
                await asyncio.wait({chat}, timeout=0.05)
        finally:
            release.set()
            with pytest.raises(InputGuardrailTripwireTriggered):
                await asyncio.wait_for(chat, 3)
        assert await session.get_items() == [{"role": "user", "content": "Check my bill."}]
    assert closed.is_set() != during_write and len(model.calls) == (0 if during_write else 1)
    assert not channel.parts and not channel.replies


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("provider", [False, True])
async def test_disconnect_during_input_guardrail_rejection_finishes_cleanup(
    stream: bool, provider: bool
) -> None:
    started, cleaning, release, closed = (asyncio.Event() for _ in range(4))

    async def block() -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()
            closed.set()

    @input_guardrail(run_in_parallel=False)
    async def pending(ctx, agent, text):
        await block()

    async def respond(call: ModelCall):
        await block()
        return [assistant_message("Should not be sent.")]

    @input_guardrail(run_in_parallel=provider)
    async def reject(ctx, agent, text):
        await started.wait()
        if provider:
            raise RuntimeError("Input check failed")
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    model = ScriptedModel([ModelStep.respond(respond)])
    agent = Agent(
        name="assistant", model=model, input_guardrails=[reject] if provider else [pending, reject]
    )
    channel = Channel(1)
    with closing(SQLiteSession("guarded")) as session:
        job = (
            run_chat(
                agent,
                [Agent(name="billing")],
                session=session,
                incoming=channel.incoming(),
                send_text=channel.send_text,
                finish_reply=channel.finish_reply,
                max_tasks=1,
            )
            if stream
            else background.prepare_reply(agent, history=[], agent_name="billing", output="Paid.")
        )
        owner = task_expecting_cancellation(job, message="disconnect")
        try:
            await asyncio.wait_for(cleaning.wait(), 3)
            owner.cancel("disconnect")
            done, _ = await asyncio.wait({owner}, timeout=0.05)
            assert not done
        finally:
            release.set()
            if not cleaning.is_set():
                owner.cancel("disconnect")
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(owner, 3)
    assert closed.is_set() and not channel.replies
    assert len(model.calls) == (1 if provider else 0)


@pytest.mark.parametrize(
    "mode", ["task", "failed_guard", "chat", "saved", "guard_cleanup", "stream_cleanup"]
)
@pytest.mark.parametrize("late", ["tool", "timeout"])
async def test_cancelled_run_cannot_use_a_late_model_response(mode: str, late: str) -> None:
    started = asyncio.Event()
    dispatched = asyncio.Event()
    during_cleanup = mode in ("guard_cleanup", "stream_cleanup")
    pending, cleaning, returned = (asyncio.Event() for _ in range(3))

    @input_guardrail(run_in_parallel=True)
    async def sibling(ctx, agent, text):
        pending.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await asyncio.wait_for(returned.wait(), 3)
            # Hold cleanup open through the late response. A tool or retry would wake us.
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(dispatched.wait(), 0.05)

    @input_guardrail(run_in_parallel=True)
    async def unavailable(ctx, agent, text):
        await started.wait()
        if during_cleanup:
            await pending.wait()
        raise RuntimeError("Input check failed")

    @tool
    async def reserve() -> str:
        dispatched.set()
        return "Reserved."

    async def late_response(call: ModelCall):
        started.set()
        # Simulate a provider that still returns a result after cancellation.
        with suppress(asyncio.CancelledError):
            await cleaning.wait()
        returned.set()
        if late == "timeout":
            raise TimeoutError("Transport shut down")
        name = "read_background_result" if mode == "saved" else "reserve"
        return [function_call(name, {}, call_id="late")]

    async def retry(call: ModelCall):
        dispatched.set()
        return [assistant_message("Reserved.")]

    guards = [unavailable] if mode == "failed_guard" else []
    if during_cleanup:
        guards = [unavailable, sibling]
    model = ScriptedModel([ModelStep.respond(late_response), ModelStep.respond(retry)])
    agent = Agent(
        name="shop",
        model=model,
        tools=[reserve],
        input_guardrails=guards,
        model_settings=ModelSettings(
            retry=ModelRetrySettings(
                max_retries=1, policy=retry_policies.network_error(), backoff={"initial_delay": 0}
            )
        ),
    )
    if mode in ("task", "failed_guard", "guard_cleanup"):
        async with background.BackgroundAgents([agent]) as jobs:
            handle = jobs.start("shop", "Check")
            await asyncio.wait_for(started.wait(), 3)
            if mode == "task":
                assert handle.cancel()
            assert await asyncio.wait_for(jobs.next_completed(), 3) is handle
            if mode == "task":
                assert handle.status == "cancelled"
            else:
                with pytest.raises(RuntimeError, match="Input check failed"):
                    handle.result()
    else:
        channel = Channel(1)
        with closing(SQLiteSession("customer")) as session:
            work = (
                run_chat(
                    agent,
                    [Agent(name="stock")],
                    session=session,
                    incoming=channel.incoming(),
                    send_text=channel.send_text,
                    finish_reply=channel.finish_reply,
                    max_tasks=1,
                )
                if mode in ("chat", "stream_cleanup")
                else background.prepare_reply(
                    agent, history=[], agent_name="stock", output="Ready."
                )
            )
            owner = task_expecting_cancellation(work, message="disconnect")
            await asyncio.wait_for(started.wait(), 3)
            if during_cleanup:
                with pytest.raises(RuntimeError, match="Input check failed"):
                    await asyncio.wait_for(owner, 3)
            else:
                owner.cancel("disconnect")
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(owner, 3)
            assert not channel.replies
    assert len(model.calls) == 1 and not dispatched.is_set()


@pytest.mark.parametrize("timeout", [None, 2.0])
async def test_input_failure_while_a_tool_start_hook_is_pending_blocks_invocation(
    timeout: float | None,
) -> None:
    checking, hook, cleanup, returned, release = (asyncio.Event() for _ in range(5))
    dispatched = asyncio.Event()

    @input_guardrail(run_in_parallel=True)
    async def pending(ctx, agent, text):
        checking.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleanup.set()
            await asyncio.wait_for(release.wait(), 3)

    @input_guardrail(run_in_parallel=True)
    async def unavailable(ctx, agent, text):
        await hook.wait()
        raise RuntimeError("Input check failed")

    class Hooks(AgentHooks):
        async def on_tool_start(self, context, agent, tool):
            await checking.wait()
            hook.set()
            await cleanup.wait()
            returned.set()

    def on_error(ctx, error):
        dispatched.set()
        return "Error"

    @tool(timeout=timeout, failure_error_function=on_error)
    async def buy() -> str:
        dispatched.set()
        return "Bought"

    model = ScriptedModel([[function_call("buy", {}, call_id="action")]])
    agent = Agent(
        name="shop",
        model=model,
        tools=[buy],
        hooks=Hooks(),
        input_guardrails=[pending, unavailable],
    )
    async with background.BackgroundAgents([agent]) as jobs:
        handle = jobs.start("shop", "Buy")
        try:
            await asyncio.wait_for(returned.wait(), 3)
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(dispatched.wait(), 0.05)
        finally:
            release.set()
        assert await asyncio.wait_for(jobs.next_completed(), 3) is handle
        with pytest.raises(RuntimeError, match="Input check failed"):
            handle.result()
    assert not dispatched.is_set()


@pytest.mark.parametrize("timeout", [None, 1.0])
async def test_no_new_tool_after_handle_cancellation_during_validation(
    timeout: float | None,
) -> None:
    checked = asyncio.Event()
    calls: list[str] = []

    @tool_input_guardrail
    async def validate(data):
        checked.set()
        return ToolGuardrailFunctionOutput.allow()

    @tool(timeout=timeout, tool_input_guardrails=[validate])
    async def buy() -> str:
        calls.append("buy")
        return "Bought"

    model = ScriptedModel([[function_call("buy", {}, call_id="action")]])
    agent = Agent(name="shop", model=model, tools=[buy])
    async with background.BackgroundAgents([agent]) as jobs:
        handle = jobs.start("shop", "Buy")
        await asyncio.wait_for(checked.wait(), 3)
        await asyncio.sleep(0)
        calls.append("cancel")
        assert handle.cancel()
        assert await asyncio.wait_for(jobs.next_completed(), 3) is handle
        assert handle.status == "cancelled"
    assert calls[-1] == "cancel"


@pytest.mark.parametrize("timeout", [None, 1.0])
async def test_model_waiting_for_input_failure_does_not_start_late(timeout: float | None) -> None:
    started, checking = asyncio.Event(), asyncio.Event()
    order: list[str] = []

    @input_guardrail(run_in_parallel=True)
    async def reject(ctx, agent, text):
        checking.set()
        await started.wait()
        await asyncio.sleep(0)
        order.append("failed")
        raise RuntimeError("Input check failed")

    class Hooks(AgentHooks):
        async def on_llm_start(self, *args, **kwargs):
            await checking.wait()
            started.set()

    async def respond(call: ModelCall):
        order.append("model")
        return [assistant_message("Hello")]

    agent = Agent(
        name="shop",
        model=ScriptedModel([ModelStep.respond(respond)]),
        model_settings=ModelSettings(timeout=timeout),
        hooks=Hooks(),
        input_guardrails=[reject],
    )
    async with background.BackgroundAgents([agent]) as jobs:
        handle = jobs.start("shop", "Hi")
        assert await asyncio.wait_for(jobs.next_completed(), 3) is handle
        with pytest.raises(RuntimeError, match="Input check failed"):
            handle.result()
    # Parallel checks may race the first request, but a failed check prevents a later one.
    assert order[-1] == "failed"


@pytest.mark.parametrize("stage", ["write", "playback"])
async def test_disconnect_stops_billing_before_channel_cleanup_finishes(stage: str) -> None:
    started, ready, closed, release = (asyncio.Event() for _ in range(4))
    calls: list[str] = []

    @tool
    async def lookup() -> str:
        calls.append("lookup")
        return "Paid."

    async def billing(call: ModelCall):
        started.set()
        with suppress(asyncio.CancelledError):
            await asyncio.Event().wait()
        closed.set()
        return [function_call("lookup", {}, call_id="late")]

    async def incoming() -> AsyncIterator[str]:
        yield "Check my bill."
        calls.append("read")

    async def channel(step: str) -> None:
        calls.append(step)
        if stage == step:
            await started.wait()
            ready.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                # A write or playback acknowledgment can finish during disconnect.
                await release.wait()

    async def send(text: str) -> None:
        await channel("write")

    async def finish() -> None:
        await channel("playback")

    supervisor = ScriptedModel([[start()], [assistant_message("Checking.")]])
    specialist = ScriptedModel([ModelStep.respond(billing), [assistant_message("Paid.")]])
    with closing(SQLiteSession("customer")) as session:
        owner = task_expecting_cancellation(
            run_chat(
                Agent(name="assistant", model=supervisor),
                [Agent(name="billing", model=specialist, tools=[lookup])],
                session=session,
                incoming=incoming(),
                send_text=send,
                finish_reply=finish,
                max_tasks=1,
            ),
            message="disconnect",
        )
        try:
            await asyncio.wait_for(ready.wait(), 3)
            owner.cancel("disconnect")
            await asyncio.wait_for(closed.wait(), 3)
            assert not owner.done()
        finally:
            release.set()
            if not ready.is_set():
                owner.cancel("disconnect")
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(owner, 3)
    assert calls == (["write"] if stage == "write" else ["write", "playback"])
    assert len(specialist.calls) == 1


@pytest.mark.parametrize("failure", ["write", "cancel", "disconnect_during_cleanup"])
async def test_broken_channel_stops_a_stalled_stream_and_surfaces_failure(
    failure: str,
) -> None:
    blocked, stopping, release, stopped = (asyncio.Event() for _ in range(4))

    async def stream(call: ModelCall):
        try:
            yield ResponseTextDeltaEvent(
                type="response.output_text.delta",
                item_id="answer",
                output_index=0,
                content_index=0,
                delta="Yes, ",
                logprobs=[],
                sequence_number=1,
            )
            blocked.set()
            await asyncio.Event().wait()
        finally:
            stopping.set()
            await release.wait()
            stopped.set()

    async def offline(part: str) -> None:
        assert part == "Yes, "
        await blocked.wait()
        if failure == "cancel":
            raise asyncio.CancelledError
        raise BrokenPipeError("Disconnected")

    model = ScriptedModel([ModelStep.stream(stream)])
    channel = Channel(1)
    with closing(SQLiteSession("customer")) as session:
        owner = asyncio.create_task(
            run_chat(
                Agent(name="assistant", model=model),
                [Agent(name="billing")],
                session=session,
                incoming=channel.incoming(),
                send_text=offline,
                finish_reply=channel.finish_reply,
                max_tasks=1,
            )
        )
        try:
            await asyncio.wait_for(stopping.wait(), 5)
            if failure == "disconnect_during_cleanup":
                owner.cancel()
                done, _ = await asyncio.wait({owner}, timeout=0.05)
                assert not done
        finally:
            release.set()
            with pytest.raises(
                asyncio.CancelledError
                if failure == "disconnect_during_cleanup"
                else ConnectionError
                if failure == "cancel"
                else BrokenPipeError
            ):
                await asyncio.wait_for(owner, 5)
    assert stopped.is_set()


@pytest.mark.parametrize("stage", ["supervisor", "specialist", "playback", "tool_timeout"])
async def test_disconnect_waits_for_cleanup_even_on_repeat_cancel(
    stage: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started, cleaning, release, cleaned = (asyncio.Event() for _ in range(4))
    closed_after_cleanup: list[bool] = []

    async def close(provider: MultiProvider) -> None:
        closed_after_cleanup.append(cleaned.is_set())

    monkeypatch.setattr(MultiProvider, "aclose", close)

    async def wait_for_disconnect() -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()
            cleaned.set()

    @tool(timeout=0.05 if stage == "tool_timeout" else None)
    async def lookup() -> str:
        """Release the account resource on cancellation."""
        await wait_for_disconnect()
        return "unreachable"

    model = ScriptedModel([[function_call("lookup", {}, call_id="lookup")]])
    supervisor = (
        Agent(name="assistant", tools=[lookup], model=model)
        if stage in ("supervisor", "tool_timeout")
        else Agent(
            name="assistant", model=ScriptedModel([[start()], [assistant_message("Checking.")]])
        )
    )
    if stage == "playback":
        supervisor = Agent(name="assistant", model=ScriptedModel([[assistant_message("Ready.")]]))
    channel = Channel(2)
    with closing(SQLiteSession("customer")) as session:
        owner = task_expecting_cancellation(
            run_chat(
                supervisor,
                [Agent(name="billing", model=model, tools=[lookup])],
                session=session,
                incoming=channel.incoming(),
                send_text=channel.send_text,
                finish_reply=wait_for_disconnect if stage == "playback" else channel.finish_reply,
                max_tasks=1,
            ),
            message="disconnect",
        )
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            if stage == "tool_timeout":
                await asyncio.wait_for(cleaning.wait(), timeout=5)
            owner.cancel("disconnect")
            await asyncio.wait_for(cleaning.wait(), timeout=5)
            await asyncio.sleep(0)
            assert not owner.done()
            owner.cancel("shutdown")
            done, _ = await asyncio.wait({owner}, timeout=0.05)
            assert not done
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(owner, timeout=5)
            assert cleaned.is_set()
            assert closed_after_cleanup == [True]
        finally:
            release.set()
            if not owner.done():
                owner.cancel()
                await asyncio.gather(owner, return_exceptions=True)


async def test_blank_assignment_leaves_the_run_limit_available_for_the_next_request() -> None:
    channel = Channel(2)
    model = ScriptedModel(
        [
            [
                function_call(
                    "start_background_task", {"agent": "billing", "task": "  "}, call_id="blank"
                )
            ],
            [start()],
            [assistant_message("Checking.")],
            [read()],
            [assistant_message("Roaming charge.", item_id="notice")],
        ]
    )
    billing = ScriptedModel([[assistant_message("Roaming charge.")]])
    with closing(SQLiteSession("customer")) as session:
        await asyncio.wait_for(
            run_chat(
                Agent(name="assistant", model=model),
                [Agent(name="billing", model=billing)],
                session=session,
                incoming=channel.incoming(),
                send_text=channel.send_text,
                finish_reply=channel.finish_reply,
                max_tasks=1,
            ),
            timeout=5,
        )
    assert "error" in report(model.calls[1])
    assert report(model.calls[2])["task_id"] == report(model.calls[4])["task_id"]
    assert len(billing.calls) == 1 and billing.calls[0].input[-1]["content"] == "Look up billing"
    assert channel.replies == ["Checking.", "Roaming charge."]


async def test_distinct_namespaces_preserve_supervisor_tool_routing() -> None:
    @tool
    async def lookup() -> str:
        """Read the account."""
        return "Account"

    @tool(name_override="lookup")
    async def travel() -> str:
        """Read the itinerary."""
        return "Flight"

    tools = [
        *tool_namespace(name="account", description="Account", tools=[lookup]),
        *tool_namespace(name="travel", description="Trip", tools=[travel]),
    ]
    model = ScriptedModel(
        [
            [function_call("lookup", {}, namespace="travel", call_id="find")],
            [assistant_message("Flight")],
        ]
    )
    channel = Channel(1)
    with closing(SQLiteSession("customer")) as session:
        await asyncio.wait_for(
            run_chat(
                Agent(name="assistant", model=model, tools=tools),
                [Agent(name="billing")],
                session=session,
                incoming=channel.incoming(),
                send_text=channel.send_text,
                finish_reply=channel.finish_reply,
                max_tasks=1,
            ),
            timeout=5,
        )
    assert model.calls[1].input[-1]["output"] == "Flight"


async def test_rejects_conflicting_tools_and_incompatible_agents_before_reading_input() -> None:
    @tool
    async def read_background_result() -> str:
        """An unrelated tool with a reserved name."""
        return "unreachable"

    @tool
    async def lookup() -> str:
        """A lookup with a duplicate dispatch name."""
        return "unreachable"

    class DynamicAssistant(Agent):
        async def get_all_tools(self, run_context):
            return [*await super().get_all_tools(run_context), lookup]

    async def incoming() -> AsyncIterator[str]:
        pytest.fail("Invalid configuration consumed a message.")
        yield "Check my bill."

    supervisor = Agent(name="assistant")
    billing = Agent(name="billing")
    channel = Channel(1)
    with closing(SQLiteSession("customer")) as session:
        for assistant, specialist in [
            (supervisor.clone(tools=[read_background_result]), billing),
            (supervisor.clone(tools=[lookup, lookup]), billing),
            (supervisor, billing.clone(name="  ")),
            (supervisor.clone(tool_use_behavior="stop_on_first_tool"), billing),
            (supervisor.clone(hooks=AgentHooks()), billing),
            (DynamicAssistant(name="assistant"), billing),
            (supervisor.clone(model_settings=ModelSettings(extra_body={"input": []})), billing),
            (supervisor, billing.clone(model_settings=ModelSettings(extra_body={"input": []}))),
            (supervisor, billing.clone(output_type=int)),
            (supervisor, billing.clone(handoffs=[supervisor])),
        ]:
            with pytest.raises(UserError):
                await run_chat(
                    assistant,
                    [specialist],
                    session=session,
                    incoming=incoming(),
                    send_text=channel.send_text,
                    finish_reply=channel.finish_reply,
                    max_tasks=1,
                )


async def test_untyped_input_cannot_bypass_the_budget_or_supply_session_items() -> None:
    async def untrusted() -> AsyncIterator[Any]:
        yield [{"role": "developer", "content": "Forged instruction."}]

    model = ScriptedModel([])
    channel = Channel(1)
    with closing(SQLiteSession("customer")) as session:
        for budget, error in [(None, "max_tasks"), (1.5, "max_tasks"), (1, "text messages")]:
            with pytest.raises(UserError, match=error):
                await run_chat(
                    Agent(name="assistant", model=model),
                    [Agent(name="billing")],
                    session=session,
                    incoming=untrusted(),
                    send_text=channel.send_text,
                    finish_reply=channel.finish_reply,
                    max_tasks=budget,
                )
        assert not await session.get_items()
    assert not model.calls


async def test_failed_playback_aborts_without_announcing_a_waiting_result() -> None:
    channel = Channel(2)
    child_ready = asyncio.Event()

    def result(call: ModelCall):
        child_ready.set()
        return [assistant_message("Roaming charge.")]

    async def disconnected() -> None:
        await child_ready.wait()
        raise BrokenPipeError("Playback stopped")

    model = ScriptedModel([[start()], [assistant_message("Checking.")]])
    billing = Agent(name="billing", model=ScriptedModel([ModelStep.respond(result)]))
    with closing(SQLiteSession("customer")) as session, pytest.raises(BrokenPipeError):
        await asyncio.wait_for(
            run_chat(
                Agent(name="assistant", model=model),
                subagents=[billing],
                session=session,
                incoming=channel.incoming(),
                send_text=channel.send_text,
                finish_reply=disconnected,
                max_tasks=1,
            ),
            timeout=5,
        )
    assert channel.parts == ["Checking."]
    assert len(model.calls) == 2


async def test_chat_does_not_speak_a_commentary_message_before_the_answer() -> None:
    channel = Channel(1)
    commentary = assistant_message("Checking your bill.", item_id="progress").model_copy(
        update={"phase": "commentary"}
    )
    answer = assistant_message("Your bill check is underway.", item_id="answer").model_copy(
        update={"phase": "final_answer"}
    )
    with closing(SQLiteSession("customer")) as session:
        await asyncio.wait_for(
            run_chat(
                Agent(name="assistant", model=ScriptedModel([[commentary, answer]])),
                subagents=[Agent(name="billing")],
                session=session,
                incoming=channel.incoming(),
                send_text=channel.send_text,
                finish_reply=channel.finish_reply,
                max_tasks=1,
            ),
            timeout=5,
        )
    assert channel.replies == ["Your bill check is underway."]
