import asyncio
import json
import traceback
from collections.abc import AsyncIterator
from contextlib import closing
from contextvars import ContextVar
from typing import Any

import pytest
from openai.types.responses import ResponseOutputItemAddedEvent, ResponseTextDeltaEvent

from agents import (
    Agent,
    AgentHooks,
    GuardrailFunctionOutput,
    ModelBehaviorError,
    ModelSettings,
    OutputGuardrailTripwireTriggered,
    RunConfig,
    RunContextWrapper,
    Runner,
    RunResultStreaming,
    SQLiteSession,
    StreamEvent,
    UserError,
    tool_namespace,
)
from agents.decorators import output_guardrail, tool
from agents.extensions.background import run_chat
from agents.models.multi_provider import MultiProvider
from agents.testing import ModelCall, ModelStep, ScriptedModel, assistant_message, function_call
from agents.tracing import custom_span, get_current_span, get_current_trace, trace
from examples.agent_patterns.background_agents import chat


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

    def completed(call: ModelCall):
        assert not closed
        return [assistant_message(report(call)["output"], item_id="paid")]

    channel = Channel(2)
    assistant = Agent(
        name="assistant",
        model=ScriptedModel(
            [[start()], [assistant_message("Checking.")], [read()], ModelStep.respond(completed)]
        ),
    )
    with closing(SQLiteSession("customer")) as session:
        await channel.run(assistant, [worker], session, run_config=config)
    assert channel.replies == ["Checking.", "Paid."]
    assert len(closed) == int(owned)


async def test_rejects_run_options_that_can_change_tools_or_hide_the_result() -> None:
    model = ScriptedModel([])
    assistant = Agent(name="assistant", model=model)
    for config in (
        RunConfig(sandbox={}),
        RunConfig(model_settings={"timeout": 1}),
        RunConfig(call_model_input_filter=lambda c: c.model_data),
        RunConfig(model_settings={"extra_args": {"conversation": "other-chat"}}),
    ):
        channel = Channel(1)
        with (
            closing(SQLiteSession("customer")) as session,
            pytest.raises(UserError, match="sandbox|call_model_input_filter|extra_args|timeout"),
        ):
            await run_chat(
                assistant,
                [Agent(name="billing")],
                session=session,
                incoming=channel.incoming(),
                send_text=channel.send_text,
                finish_reply=channel.finish_reply,
                run_config=config,
                max_tasks=1,
            )
    assert not model.calls


@pytest.mark.parametrize("selection", [None, "custom/billing"])
async def test_custom_model_defaults_cannot_inject_an_sdk_deadline(selection: str | None) -> None:
    class TimedModel(ScriptedModel):
        def get_default_model_settings(self) -> ModelSettings:
            return ModelSettings(timeout=1)

    class Provider(MultiProvider):
        def get_model(self, model_name: str | None) -> TimedModel:
            return timed

    timed = TimedModel([[assistant_message("Paid.")]])
    provider = Provider()
    channel = Channel(2)
    model = ScriptedModel(
        [
            [start()],
            [assistant_message("Checking.")],
            [read()],
            [assistant_message("Paid.", item_id="paid")],
        ]
    )
    billing = Agent(name="billing", model=selection)
    with closing(SQLiteSession("customer")) as session:

        async def run(agent: Agent) -> None:
            await run_chat(
                Agent(name="assistant", model=model),
                [agent],
                session=session,
                incoming=channel.incoming(),
                send_text=channel.send_text,
                finish_reply=channel.finish_reply,
                run_config={"model_provider": provider, "tracing_disabled": True},
                max_tasks=1,
            )

        try:
            with pytest.raises(UserError, match="model_settings"):
                await run(billing)
            assert not model.calls and not timed.calls
            await asyncio.wait_for(run(billing.clone(model_settings=ModelSettings())), timeout=5)
            assert timed.calls[0].model_settings.timeout is None
            assert channel.replies == ["Checking.", "Paid."]
        finally:
            await provider.aclose()


async def test_task_data_stays_out_of_redacted_guardrail_errors() -> None:
    @output_guardrail
    async def check(ctx: RunContextWrapper, agent: Agent, output: Any) -> GuardrailFunctionOutput:
        if output == "Checking.":
            return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)
        checker = Agent(
            name="Check", model=ScriptedModel([[assistant_message("invalid")]]), output_type=int
        )
        await Runner.run(checker, output, run_config=RunConfig(tracing_disabled=True))
        pytest.fail("The checker must reject invalid structured output")

    assistant = Agent(
        name="Assistant",
        model=ScriptedModel(
            [
                [start()],
                [assistant_message("Checking.")],
                [read()],
                [assistant_message("private result", item_id="result")],
            ]
        ),
        output_guardrails=[check],
    )
    channel = Channel(2)
    worker = Agent(name="billing", model=ScriptedModel([[assistant_message("private result")]]))
    with closing(SQLiteSession("customer")) as session, pytest.raises(ModelBehaviorError) as raised:
        await session.add_items([{"role": "user", "content": "private request"}])
        await run_chat(
            assistant,
            [worker],
            session=session,
            incoming=channel.incoming(),
            send_text=channel.send_text,
            finish_reply=channel.finish_reply,
            max_tasks=1,
        )
    assert channel.replies == ["Checking."]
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

    async def run(
        self,
        supervisor: Agent,
        subagents: list[Agent],
        session: SQLiteSession,
        *,
        run_config: RunConfig | dict[str, Any] | None = None,
    ) -> None:
        await asyncio.wait_for(
            run_chat(
                supervisor,
                subagents,
                session=session,
                incoming=self.incoming(),
                send_text=self.send_text,
                finish_reply=self.finish_reply,
                max_tasks=1,
                run_config=run_config,
            ),
            timeout=5,
        )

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


async def test_chat_rejects_hosted_mcp_approvals_in_history() -> None:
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
    parent = ContextVar("parent", default=False)
    parent.set(True)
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
            assert not parent.get()
            assert [i["content"] for i in call.input] == ["Look up " + name]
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


@pytest.mark.parametrize("finished", [False, True], ids=["running", "ready"])
async def test_cancelled_result_cannot_displace_a_new_task_for_the_same_agent(
    finished: bool,
) -> None:
    release = asyncio.Event()
    entered = asyncio.Event()
    old_done = asyncio.Event()
    replacement_started = asyncio.Event()
    channel = Channel(3)

    async def lookup(call: ModelCall):
        worker = asyncio.current_task()
        assert worker is not None
        worker.add_done_callback(lambda _: old_done.set())
        entered.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            # Simulate a remote lookup finishing after the replacement starts.
            await asyncio.wait_for(replacement_started.wait(), timeout=3)
        return [assistant_message("Obsolete.")]

    async def new_lookup(call: ModelCall):
        replacement_started.set()
        await asyncio.wait_for(old_done.wait(), timeout=3)
        return [assistant_message("Paid.")]

    async def replace(call: ModelCall):
        await entered.wait()
        if finished:
            release.set()
            await old_done.wait()
        return [
            function_call(
                "start_background_task",
                {"agent": "billing", "task": "Duplicate."},
                call_id="duplicate",
            )
        ]

    async def incoming() -> AsyncIterator[str]:
        yield "Check my bill."
        yield "Cancel that and check last year's bill instead."
        await channel.finished.wait()

    model = ScriptedModel(
        [
            [start()],
            [assistant_message("Checking.")],
            ModelStep.respond(replace),
            [function_call("cancel_background_task", {"agent": "billing"}, call_id="cancel")],
            [
                function_call(
                    "start_background_task",
                    {"agent": "billing", "task": "Last year's bill."},
                    call_id="replace",
                )
            ],
            [assistant_message("Checking last year.", item_id="replacement")],
            [read()],
            [assistant_message("Paid.", item_id="result")],
        ]
    )
    billing = ScriptedModel([ModelStep.respond(lookup), ModelStep.respond(new_lookup)])
    with closing(SQLiteSession("customer")) as session:
        await asyncio.wait_for(
            run_chat(
                Agent(name="assistant", model=model),
                [Agent(name="billing", model=billing)],
                session=session,
                incoming=incoming(),
                send_text=channel.send_text,
                finish_reply=channel.finish_reply,
                max_tasks=2,
            ),
            timeout=5,
        )
        assert "Obsolete" not in str(await session.get_items())
    assert old_done.is_set()
    assert "pending" in report(model.calls[3])["error"]
    assert report(model.calls[4]) == {"status": "suppressed"}
    assert report(model.calls[5]) == {"agent": "billing", "status": "running"}
    assert report(model.calls[7])["output"] == "Paid."
    assert channel.replies == ["Checking.", "Checking last year.", "Paid."]
    billing.assert_complete()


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
        await channel.run(Agent(name="assistant", model=model), [billing], session)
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
        await channel.run(
            supervisor,
            [Agent(name="billing", model=ScriptedModel([[assistant_message("Charge.")]]))],
            session,
            run_config=config,
        )
    assert channel.replies == ([] if mode == "run_guard" else ["Checking."])
    assert not channel.parts


@pytest.mark.parametrize("cancel_write", [False, True])
async def test_broken_channel_stops_a_stalled_stream_and_surfaces_failure(
    cancel_write: bool,
) -> None:
    blocked, stopped = asyncio.Event(), asyncio.Event()

    async def stream(call: ModelCall):
        try:
            yield ResponseOutputItemAddedEvent(
                type="response.output_item.added",
                item=assistant_message("", item_id="answer").model_copy(
                    update={"phase": "final_answer"}
                ),
                output_index=0,
                sequence_number=0,
            )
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
            stopped.set()

    async def offline(part: str) -> None:
        assert part == "Yes, "
        await blocked.wait()
        if cancel_write:
            raise asyncio.CancelledError
        raise BrokenPipeError("Disconnected")

    model = ScriptedModel([ModelStep.stream(stream)])
    channel = Channel(1)
    with (
        closing(SQLiteSession("customer")) as session,
        pytest.raises(ConnectionError if cancel_write else BrokenPipeError),
    ):
        await asyncio.wait_for(
            run_chat(
                Agent(name="assistant", model=model),
                [Agent(name="billing")],
                session=session,
                incoming=channel.incoming(),
                send_text=offline,
                finish_reply=channel.finish_reply,
                max_tasks=1,
            ),
            timeout=5,
        )
    assert stopped.is_set()


@pytest.mark.parametrize("foreground", [True, False], ids=["supervisor", "specialist"])
async def test_disconnect_waits_for_function_tool_cleanup_even_on_repeat_cancel(
    foreground: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started, cleaning, release, cleaned = (asyncio.Event() for _ in range(4))
    closed_after_cleanup: list[bool] = []

    async def close(provider: MultiProvider) -> None:
        closed_after_cleanup.append(cleaned.is_set())

    monkeypatch.setattr(MultiProvider, "aclose", close)

    @tool
    async def lookup() -> str:
        """Release the account resource on cancellation."""
        started.set()
        try:
            await asyncio.Event().wait()
            return "unreachable"
        finally:
            cleaning.set()
            await release.wait()
            cleaned.set()

    model = ScriptedModel([[function_call("lookup", {}, call_id="lookup")]])
    supervisor = (
        Agent(name="assistant", tools=[lookup], model=model)
        if foreground
        else Agent(
            name="assistant", model=ScriptedModel([[start()], [assistant_message("Checking.")]])
        )
    )
    channel = Channel(2)
    with closing(SQLiteSession("customer")) as session:
        owner = asyncio.create_task(
            run_chat(
                supervisor,
                [Agent(name="billing", model=model, tools=[lookup])],
                session=session,
                incoming=channel.incoming(),
                send_text=channel.send_text,
                finish_reply=channel.finish_reply,
                max_tasks=1,
            )
        )
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            owner.cancel()
            await asyncio.wait_for(cleaning.wait(), timeout=5)
            assert not owner.done()
            owner.cancel()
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
        await channel.run(
            Agent(name="assistant", model=model), [Agent(name="billing", model=billing)], session
        )
    assert "error" in report(model.calls[1])
    assert report(model.calls[2])["agent"] == report(model.calls[4])["agent"] == "billing"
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
        await channel.run(
            Agent(name="assistant", model=model, tools=tools), [Agent(name="billing")], session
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

    @tool
    def blocking() -> str:
        """A synchronous read may outlive the session."""
        return "unreachable"

    @tool(timeout=1)
    async def timed() -> str:
        """A tool deadline could interrupt disconnect cleanup."""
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
            (supervisor, billing.clone(tools=[lookup, lookup])),
            (supervisor, billing.clone(tools=[timed])),
            (supervisor, billing.clone(tools=[blocking])),
            (supervisor.clone(tools=[blocking]), billing),
            (supervisor, billing.clone(model_settings=ModelSettings(timeout=1))),
            (supervisor.clone(model_settings=ModelSettings(timeout=1)), billing),
            (supervisor.clone(tools=[timed]), billing),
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
        for budget, error in [
            (None, "max_tasks"),
            (True, "max_tasks"),
            (0, "max_tasks"),
            (1.5, "max_tasks"),
            (1, "text messages"),
        ]:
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


@pytest.mark.parametrize("cancel", [True, False])
async def test_failed_playback_aborts_without_announcing_a_waiting_result(cancel: bool) -> None:
    channel = Channel(2)
    child_ready, closed = asyncio.Event(), asyncio.Event()

    async def incoming() -> AsyncIterator[str]:
        try:
            yield "Check billing."
        finally:
            # Give the ready task time to notice the disconnect before cleanup ends.
            await asyncio.sleep(0.01)
            closed.set()

    def result(call: ModelCall):
        worker = asyncio.current_task()
        assert worker is not None
        worker.add_done_callback(lambda _: child_ready.set())
        return [assistant_message("Roaming charge.")]

    async def disconnected() -> None:
        await child_ready.wait()
        if cancel:
            raise asyncio.CancelledError
        raise BrokenPipeError("Playback stopped")

    model = ScriptedModel([[start()], [assistant_message("Checking.")]])
    billing = Agent(name="billing", model=ScriptedModel([ModelStep.respond(result)]))
    with (
        closing(SQLiteSession("customer")) as session,
        pytest.raises(ConnectionError if cancel else BrokenPipeError),
    ):
        await asyncio.wait_for(
            run_chat(
                Agent(name="assistant", model=model),
                subagents=[billing],
                session=session,
                incoming=incoming(),
                send_text=channel.send_text,
                finish_reply=disconnected,
                max_tasks=1,
            ),
            timeout=5,
        )
    assert channel.parts == ["Checking."]
    assert len(model.calls) == 2
    assert closed.is_set()


async def test_chat_does_not_speak_a_commentary_message_before_the_answer() -> None:
    channel = Channel(1)
    commentary = assistant_message("Checking your bill.", item_id="progress").model_copy(
        update={"phase": "commentary"}
    )
    answer = assistant_message("Your bill check is underway.", item_id="answer").model_copy(
        update={"phase": "final_answer"}
    )
    with closing(SQLiteSession("customer")) as session:
        await channel.run(
            Agent(name="assistant", model=ScriptedModel([[commentary, answer]])),
            [Agent(name="billing")],
            session,
        )
    assert channel.replies == ["Your bill check is underway."]


async def test_streamed_chat_announces_after_the_active_reply_without_another_user_turn(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with closing(SQLiteSession("demo")) as session:
        await asyncio.wait_for(chat(session), timeout=5)
        items = await session.get_items()

    assert capsys.readouterr().out.splitlines() == [
        "I'll check your bill.",
        "Yes, you can upgrade your phone.",
        "Your bill went from $80 to $92 because of a $12 roaming charge.",
    ]
    assert [item["content"] for item in items if item.get("role") == "user"] == [
        "Why is my bill higher than two years ago?",
        "Can I upgrade my phone?",
    ]
    outputs = [item for item in items if item.get("type") == "function_call_output"]
    assert [item["call_id"] for item in outputs] == ["start", "upgrade", "read"]
    receipt = json.loads(outputs[0]["output"])
    finding = json.loads(outputs[2]["output"])
    assert receipt == {"agent": "billing", "status": "running"}
    assert finding["agent"] == "billing" and "task_id" not in finding
    assert finding["output"].endswith("a $12 roaming charge.")


async def test_unknown_agents_and_rejected_starts_do_not_run_or_spend_the_budget() -> None:
    channel = Channel(2)
    model = ScriptedModel(
        [
            [start("missing")],
            [start()],
            [start("travel")],
            [assistant_message("Checking.")],
            [read()],
            [assistant_message("Paid.", item_id="result")],
        ]
    )
    travel = ScriptedModel([])
    billing = ScriptedModel([[assistant_message("Paid.")]])
    with closing(SQLiteSession("customer")) as session:
        await channel.run(
            Agent(name="assistant", model=model),
            [Agent(name="billing", model=billing), Agent(name="travel", model=travel)],
            session,
        )
    assert "registered" in report(model.calls[1])["error"]
    assert "limit" in report(model.calls[3])["error"]
    assert not travel.calls
    assert channel.replies == ["Checking.", "Paid."]
    billing.assert_complete()


async def test_repeated_disconnect_waits_for_playback_cleanup() -> None:
    channel = Channel(1)
    playing, closing_player, release, closed = (asyncio.Event() for _ in range(4))

    async def play() -> None:
        playing.set()
        try:
            await asyncio.Event().wait()
        finally:
            closing_player.set()
            await release.wait()
            closed.set()

    model = ScriptedModel([[assistant_message("Hello.")]])
    with closing(SQLiteSession("customer")) as session:
        chat_task = asyncio.create_task(
            run_chat(
                Agent(name="assistant", model=model),
                [Agent(name="billing")],
                session=session,
                incoming=channel.incoming(),
                send_text=channel.send_text,
                finish_reply=play,
                max_tasks=1,
            )
        )
        await asyncio.wait_for(playing.wait(), timeout=5)
        chat_task.cancel()
        await asyncio.wait_for(closing_player.wait(), timeout=5)
        chat_task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(chat_task, timeout=5)
        assert closed.is_set()


@pytest.mark.parametrize("input_error", [True, False])
async def test_guardrail_failure_survives_concurrent_input_close(
    input_error: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    channel = Channel(2)
    stream = RunResultStreaming.stream_events

    async def events(reply: RunResultStreaming) -> AsyncIterator[StreamEvent]:
        try:
            async for event in stream(reply):
                yield event
        except OutputGuardrailTripwireTriggered:
            # Wake the input iterator exactly when the runner reports failure.
            channel.finished.set()
            raise

    monkeypatch.setattr(RunResultStreaming, "stream_events", events)

    async def incoming() -> AsyncIterator[str]:
        yield "Check my bill."
        try:
            await channel.finished.wait()
        finally:
            if input_error:
                raise OSError("Input closed.")

    # The supervisor skips the required read on the automatic turn.
    model = ScriptedModel(
        [
            [start()],
            [assistant_message("Checking.")],
            [assistant_message("Guess.", item_id="guess")],
        ]
    )
    billing = ScriptedModel([[assistant_message("Paid.")]])
    with (
        closing(SQLiteSession("customer")) as session,
        pytest.raises(OutputGuardrailTripwireTriggered),
    ):
        await asyncio.wait_for(
            run_chat(
                Agent(name="assistant", model=model),
                [Agent(name="billing", model=billing)],
                session=session,
                incoming=incoming(),
                send_text=channel.send_text,
                finish_reply=channel.finish_reply,
                max_tasks=1,
            ),
            timeout=5,
        )
    assert channel.replies == ["Checking."]


@pytest.mark.parametrize("incoming_end", ["eof", "error", "message"])
async def test_input_settles_without_masking_failed_automatic_playback(incoming_end: str) -> None:
    channel = Channel(2)
    ending, closed = asyncio.Event(), asyncio.Event()

    async def incoming() -> AsyncIterator[str]:
        try:
            yield "Check billing."
            await ending.wait()
            if incoming_end == "message":
                yield "Any news?"
            elif incoming_end == "error":
                raise OSError("Input closed.")
        finally:
            if incoming_end == "message":
                await asyncio.sleep(0.01)
            closed.set()

    async def play() -> None:
        if channel.replies:
            ending.set()
            raise BrokenPipeError("Playback failed.")
        await channel.finish_reply()

    model = ScriptedModel(
        [
            [start()],
            [assistant_message("Checking.")],
            [read()],
            [assistant_message("Paid.", item_id="paid")],
        ]
    )
    billing = ScriptedModel([[assistant_message("Paid.")]])
    with (
        closing(SQLiteSession("customer")) as session,
        pytest.raises(BrokenPipeError, match="Playback failed"),
    ):
        await asyncio.wait_for(
            run_chat(
                Agent(name="assistant", model=model),
                [Agent(name="billing", model=billing)],
                session=session,
                incoming=incoming(),
                send_text=channel.send_text,
                finish_reply=play,
                max_tasks=1,
            ),
            timeout=5,
        )
    assert closed.is_set()
    model.assert_complete()


@pytest.mark.parametrize("disabled_trace", [True, False], ids=["trace", "span"])
async def test_specialist_respects_the_trace_at_chat_entry(disabled_trace: bool) -> None:
    channel = Channel(2)
    traces = []

    def lookup(call: ModelCall):
        span = get_current_span()
        assert span is not None
        traces.append((get_current_trace(), span.export()))
        return [assistant_message("Paid.")]

    model = ScriptedModel(
        [
            [start()],
            [assistant_message("Checking.")],
            [read()],
            [assistant_message("Paid.", item_id="paid")],
        ]
    )
    with (
        closing(SQLiteSession("customer")) as session,
        trace("Account", disabled=disabled_trace) as outer,
        custom_span("Case", disabled=not disabled_trace),
    ):
        await channel.run(
            Agent(name="assistant", model=model),
            [
                Agent(
                    name="billing",
                    model=ScriptedModel([ModelStep.respond(lookup)], emit_traces=True),
                )
            ],
            session,
            run_config=RunConfig(tracing_disabled=False),
        )
        assert get_current_trace() is outer
    assert traces == [(outer, None)]
    assert channel.replies == ["Checking.", "Paid."]


async def test_unphased_tool_turn_is_not_part_of_the_answer() -> None:
    channel = Channel(2)
    model = ScriptedModel(
        [
            [assistant_message("Let me check.", item_id="aside"), start()],
            [assistant_message("Checking.")],
            [read()],
            [assistant_message("Paid.", item_id="paid")],
        ]
    )
    billing = ScriptedModel([[assistant_message("Paid.")]])
    with closing(SQLiteSession("customer")) as session:
        await channel.run(
            Agent(name="assistant", model=model), [Agent(name="billing", model=billing)], session
        )
    assert channel.replies == ["Checking.", "Paid."]


@pytest.mark.parametrize("close_error", [OSError, asyncio.CancelledError])
async def test_failed_playback_closes_input_and_preserves_delivery_error(
    close_error: type[BaseException],
) -> None:
    channel = Channel(1)
    closed = asyncio.Event()
    subscription = ContextVar("subscription", default=False)

    class Messages:
        def __aiter__(self) -> AsyncIterator[str]:
            token = subscription.set(True)

            async def incoming() -> AsyncIterator[str]:
                try:
                    yield "Hello."
                finally:
                    subscription.reset(token)
                    closed.set()
                    raise close_error("Input closed.")

            return incoming()

    async def play() -> None:
        raise BrokenPipeError("Playback failed.")

    messages = Messages()
    model = ScriptedModel([[assistant_message("Hi.")]])
    with closing(SQLiteSession("customer")) as session, pytest.raises(BrokenPipeError):
        await run_chat(
            Agent(name="assistant", model=model),
            [Agent(name="billing")],
            session=session,
            incoming=messages,
            send_text=channel.send_text,
            finish_reply=play,
            max_tasks=1,
        )
    assert closed.is_set()
    assert not subscription.get()
