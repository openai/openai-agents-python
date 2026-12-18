"""Deliver confirmed results on retry after a scoped run stops."""

from __future__ import annotations

import asyncio
import dataclasses
from contextvars import ContextVar
from typing import Any

import httpx2
import pytest
from openai import AsyncOpenAI
from openai.types.responses import ResponseOutputItem
from openai.types.responses.response_output_item import (
    LocalShellCall,
    LocalShellCallAction,
    McpApprovalRequest,
)

from agents import (
    Agent,
    GuardrailFunctionOutput,
    HandoffInputData,
    HostedMCPTool,
    InputGuardrailTripwireTriggered,
    LocalShellTool,
    ModelBehaviorError,
    OpenAIChatCompletionsModel,
    OutputGuardrailTripwireTriggered,
    RunConfig,
    Runner,
    RunResult,
    RunState,
    ShellTool,
    Tool,
    UserError,
    handoff,
)
from agents.agent import ToolsToFinalOutputResult
from agents.decorators import input_guardrail, output_guardrail, tool, tool_output_guardrail
from agents.lifecycle import RunHooks
from agents.run_internal.run_cancellation import _run_with_cancellation
from agents.testing import ModelStep, ScriptedModel, assistant_message, function_call
from agents.tool import (
    MCPToolApprovalFunctionResult,
    MCPToolApprovalRequest,
    ShellCommandOutput,
    ShellOnApprovalFunctionResult,
    ShellResult,
)
from agents.tool_guardrails import ToolGuardrailFunctionOutput

from .deferred_session_writes.helpers import _FailingResumeSession
from .test_run_state_pending_input import _make_after_turn_state
from .utils.hitl import make_shell_call
from .utils.run_cancellation import (
    ConfirmationDesk,
    assert_requires_live_state,
    cancel_and_release,
    stop_after_server_accepts,
)
from .utils.simple_session import SimpleListSession


def _hotel(request: ResponseOutputItem, actions: list[str]) -> tuple[ScriptedModel, Agent[None]]:
    @tool(needs_approval=True)
    async def pay() -> str:
        actions.append("paid")
        return "receipt"

    model = ScriptedModel(
        [
            [function_call("pay", {}, call_id="deposit"), request],
            [assistant_message("Booked")],
        ]
    )
    return model, Agent(name="hotel", model=model, tools=[pay])


@pytest.mark.asyncio
async def test_accepted_reply_with_no_local_work_keeps_the_released_format() -> None:
    model, desk, state, _ = await _make_after_turn_state(auto_previous_response_id=True)
    model.enqueue([assistant_message("Gate 3")])
    state.add_input("Where is my gate?")
    await stop_after_server_accepts(desk, state)

    requests = len(model.calls)
    assert state.to_json()["$schemaVersion"] == "1.26"
    restored = await RunState.from_string(desk, state.to_string())
    assert (await Runner.run(desk, restored)).final_output == "Gate 3"
    assert len(model.calls) == requests


@pytest.mark.asyncio
@pytest.mark.parametrize("callback", [False, True], ids=["user", "callback"])
async def test_room_upgrade_decision_is_delivered_once(callback: bool) -> None:
    actions: list[str] = []
    session, confirmation = SimpleListSession(), ConfirmationDesk()
    upgrade = McpApprovalRequest(
        name="upgrade",
        id="offer",
        type="mcp_approval_request",
        server_label="hotel",
        arguments="{}",
    )

    def decline(request: MCPToolApprovalRequest) -> MCPToolApprovalFunctionResult:
        actions.append("declined")
        return {"approve": False, "reason": "over budget"}

    model, concierge = _hotel(upgrade, actions)
    concierge.tools.append(
        HostedMCPTool(
            tool_config={
                "type": "mcp",
                "server_label": "hotel",
                "server_url": "https://example.com",
                "require_approval": "always",
            },
            on_approval_request=decline if callback else None,
        )
    )
    concierge.tool_use_behavior = confirmation.confirm_and_continue
    parked = await Runner.run(concierge, "Pay the deposit", session=session)
    state = parked.to_state()
    for request in parked.interruptions:
        if request.tool_name == "pay":
            state.approve(request)
        else:
            state.reject(request, rejection_message="over budget")

    await confirmation.interrupt(lambda: Runner.run(concierge, state, session=session))
    assert_requires_live_state(state)
    result = Runner.run_streamed(concierge, state, session=session)
    emitted = [
        e.item.to_input_item()
        async for e in result.stream_events()
        if e.type == "run_item_stream_event"
    ]
    assert result.final_output == "Booked"
    assert actions == (["paid", "declined"] if callback else ["paid"])
    next_input = model.calls[-1].input
    assert isinstance(next_input, list)
    for items in (
        emitted,
        result.to_input_list(),
        result.to_input_list(mode="normalized"),
        await session.get_items(),
        next_input,
    ):
        (decision,) = [i for i in items if i.get("type") == "mcp_approval_response"]
        assert decision.get("approval_request_id") == "offer"
        assert decision.get("approve") is False
        assert decision.get("reason") == "over budget"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("waiting_for", "retry_from"),
    [(None, "input"), (None, "stream"), ("seat", "input"), ("passenger check", "input")],
    ids=["confirmed on input", "confirmed on stream", "filter", "guardrail"],
)
async def test_transfer_needs_the_destinations_prepared_input(
    waiting_for: str | None, retry_from: str
) -> None:
    actions: list[str] = []
    confirmation, session = ConfirmationDesk(), _FailingResumeSession()
    config = RunConfig(run_handoff_input_guardrails=True)

    @input_guardrail
    def check(ctx: Any, agent: Any, value: Any) -> GuardrailFunctionOutput:
        actions.append("checked")
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    target_model = ScriptedModel([[assistant_message("Your shuttle is here")]])
    driver: Agent[None] = Agent(
        name="driver",
        model=target_model,
        input_guardrails=[check] if waiting_for == "passenger check" else [],
        tool_use_behavior="stop_on_first_tool",
    )

    def dispatch(ctx: Any) -> None:
        actions.append("dispatched")

    async def assign(data: HandoffInputData) -> HandoffInputData:
        await confirmation.lookup()
        return dataclasses.replace(data, input_history="Pick up seat 7.")

    class Notify(RunHooks[None]):
        async def on_tool_end(self, *args: Any) -> None:
            if waiting_for is None:
                await confirmation.lookup()

        async def on_handoff(self, context: Any, from_agent: Any, to_agent: Any) -> None:
            if waiting_for is None:
                raise UserError("Station offline")
            if waiting_for != "seat":
                await confirmation.lookup()

    transfer = handoff(
        driver, on_handoff=dispatch, input_filter=assign if waiting_for == "seat" else None
    )
    _, concierge = _hotel(function_call(transfer.tool_name, {}, call_id="ride"), actions)
    concierge.handoffs.append(transfer)
    parked = await Runner.run(concierge, "Call a shuttle", session=session, run_config=config)
    state = parked.to_state()
    state.approve(parked.interruptions[0])

    async def retry() -> RunResult:
        return await Runner.run(
            concierge, state, session=session, hooks=Notify(), run_config=config
        )

    await confirmation.interrupt(retry)
    if waiting_for is not None:
        with pytest.raises(UserError, match="unrecoverable"):
            await retry()
        assert actions == ["paid", "dispatched"]
        assert not target_model.calls
    else:
        assert actions == ["paid"]
        assert_requires_live_state(state)
        resume = Runner.run_streamed(
            concierge, state, session=session, hooks=Notify(), run_config=config
        )
        with pytest.raises(UserError, match="Station offline"):
            async for _ in resume.stream_events():
                pass
        assert actions == ["paid", "dispatched"]
        if retry_from == "stream":
            state = resume.to_state()
        assert_requires_live_state(state)

        # Lose the acknowledgement after the Session has received the transfer.
        session.failure = "after"
        with pytest.raises(RuntimeError, match="session append failed"):
            await retry()
        result = await retry()
        assert result.last_agent is driver
        assert result.final_output == "Your shuttle is here"
        assert len(target_model.calls) == 1
        assert actions == ["paid", "dispatched"]
        for items in (result.to_input_list(), await session.get_items()):
            assert [i.get("call_id") for i in items if i.get("type") == "function_call_output"] == [
                "deposit",
                "ride",
            ]


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
async def test_prepared_transfer_honors_destination_checks_enabled_on_retry(streamed: bool) -> None:
    actions: list[str] = []

    @input_guardrail
    def check(ctx: Any, agent: Any, value: Any) -> GuardrailFunctionOutput:
        actions.append("checked")
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    class Offline(RunHooks[None]):
        async def on_handoff(self, context: Any, from_agent: Any, to_agent: Any) -> None:
            actions.append("notified")
            raise UserError("Station offline")

    target_model = ScriptedModel([[assistant_message("Your shuttle is here")]])
    driver = Agent(name="driver", model=target_model, input_guardrails=[check])
    transfer = handoff(driver, on_handoff=lambda ctx: actions.append("dispatched"))
    _, hotel = _hotel(function_call(transfer.tool_name, {}, call_id="ride"), actions)
    hotel.handoffs.append(transfer)
    parked = await Runner.run(hotel, "Call a shuttle")
    state = parked.to_state()
    state.approve(parked.interruptions[0])
    with pytest.raises(UserError, match="Station offline"):
        await _run_with_cancellation(lambda: Runner.run(hotel, state, hooks=Offline()))

    config = RunConfig(run_handoff_input_guardrails=True)
    with pytest.raises(InputGuardrailTripwireTriggered) as exc:
        if streamed:
            async for _ in Runner.run_streamed(hotel, state, run_config=config).stream_events():
                pass
        else:
            await Runner.run(hotel, state, run_config=config)
    assert exc.value.guardrail_result.guardrail is check
    assert not target_model.calls
    assert actions == ["paid", "dispatched", "notified", "checked"]


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
async def test_first_accepted_transfer_survives_failed_notification(streamed: bool) -> None:
    actions: list[str] = []
    target_model = ScriptedModel([[assistant_message("Your shuttle is here")]])
    driver = Agent(name="driver", model=target_model)

    def dispatch(ctx: Any) -> None:
        actions.append("dispatched")

    class Offline(RunHooks[Any]):
        async def on_handoff(self, context: Any, from_agent: Any, to_agent: Any) -> None:
            actions.append("notified")
            raise UserError("Station offline")

    model, hotel, state, _ = await _make_after_turn_state(auto_previous_response_id=True)
    state.add_input("Send a shuttle")
    transfer = handoff(driver, on_handoff=dispatch)
    hotel.handoffs.append(transfer)
    model.enqueue([function_call(transfer.tool_name, {}, call_id="ride")])
    with pytest.raises(UserError, match="Station offline"):
        await _run_with_cancellation(lambda: Runner.run(hotel, state, hooks=Offline()))
    assert not target_model.calls
    assert_requires_live_state(state)

    if streamed:
        result = Runner.run_streamed(hotel, state)
        async for _ in result.stream_events():
            pass
    else:
        result = await Runner.run(hotel, state)
    assert result.final_output == "Your shuttle is here"
    assert len(target_model.calls) == 1
    assert actions == ["dispatched", "notified"]
    for history in (result.to_input_list(), target_model.calls[0].input):
        assert (
            sum(
                item.get("type") == "function_call_output" and item.get("call_id") == "ride"
                for item in history
            )
            == 1
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("printed", [False, True], ids=["queued", "received"])
async def test_a_queued_local_shell_print_cannot_be_skipped_on_retry(printed: bool) -> None:
    jobs: list[str] = []
    confirmation = ConfirmationDesk()

    def print_receipt(request: Any) -> str:
        jobs.append("printed")
        return "copy"

    @tool
    async def bill() -> str:
        jobs.append("billed")
        return "paid"

    class Printer(RunHooks[None]):
        async def on_llm_end(self, context: Any, agent: Any, response: Any) -> None:
            if not printed:
                await confirmation.lookup()

    model, agent, state, _ = await _make_after_turn_state(auto_previous_response_id=True)
    agent.tools.extend([LocalShellTool(executor=print_receipt), bill])
    agent.tool_use_behavior = confirmation.confirm_and_continue
    state.add_input("Bill me and print a copy")
    print_job = LocalShellCall(
        id="job",
        type="local_shell_call",
        call_id="print",
        status="completed",
        action=LocalShellCallAction(type="exec", command=["print-receipt"], env={}),
    )
    model.extend(
        [[print_job, function_call("bill", {}, call_id="bill")], [assistant_message("Sent")]]
    )
    await confirmation.interrupt(lambda: Runner.run(agent, state, hooks=Printer()))
    if printed:
        result = await Runner.run(agent, state)
        assert result.final_output == "Sent"
        (receipt,) = [
            i for i in result.to_input_list() if i.get("type") == "local_shell_call_output"
        ]
        assert receipt.get("output") == "copy"
        assert sorted(jobs) == ["billed", "printed"]
    else:
        calls = len(model.calls)
        with pytest.raises(ModelBehaviorError, match="unanswered LocalShellTool call"):
            await Runner.run(agent, state)
        assert len(model.calls) == calls
        assert not jobs


@pytest.mark.asyncio
@pytest.mark.parametrize("resume", ["fresh", "failed before dispatch", "awaiting operator"])
async def test_received_server_tool_result_is_no_longer_blocked(resume: str) -> None:
    fail_before_dispatch = resume != "fresh"
    actions: list[str] = []
    notifying, release = asyncio.Event(), asyncio.Event()
    receipts = {"bill"} if fail_before_dispatch else {"bill", "shell"}

    @tool_output_guardrail
    def verify(data: Any) -> ToolGuardrailFunctionOutput:
        return ToolGuardrailFunctionOutput.reject_content("paid")

    @tool(tool_output_guardrails=[verify])
    async def bill() -> str:
        actions.append("billed")
        return "account number"

    async def approve(*args: Any) -> ShellOnApprovalFunctionResult:
        actions.append("approved")
        return {"approve": True}

    async def execute(request: Any) -> ShellResult:
        actions.append("printed")
        return ShellResult([ShellCommandOutput(stdout="page number 7")])

    class Printer(RunHooks[Any]):
        async def on_llm_end(self, *args: Any) -> None:
            if fail_before_dispatch:
                raise UserError("Printer warming up")

        async def on_tool_end(self, ctx: Any, agent: Any, tool: Tool, result: Any) -> None:
            receipts.discard(tool.name)
            if not receipts:
                notifying.set()
            await release.wait()

    model, agent, state, _ = await _make_after_turn_state(auto_previous_response_id=True)
    agent.tools.extend(
        [bill, ShellTool(executor=execute, needs_approval=True, on_approval=approve)]
    )
    state.add_input("Print my receipt")
    model.extend(
        [
            [function_call("bill", {}, call_id="b"), make_shell_call("print")],
            [assistant_message("Printed")],
        ]
    )

    async def attempt() -> RunResult:
        return await Runner.run(agent, state, hooks=Printer())

    if fail_before_dispatch:
        with pytest.raises(UserError, match="warming up"):
            await _run_with_cancellation(attempt)
        assert not actions
        assert_requires_live_state(state)

    task = asyncio.create_task(_run_with_cancellation(attempt))
    await cancel_and_release(task, notifying, release)
    if resume == "awaiting operator":
        assert_requires_live_state(state)
        returned = Runner.run_streamed(agent, state)
        async for _ in returned.stream_events():
            pass
        assert [r.tool_name for r in returned.interruptions] == ["shell"]
        saved = returned.to_state().to_json()
        assert state.to_json()["$schemaVersion"] == saved["$schemaVersion"] == "1.26"
        state = await RunState.from_json(agent, saved)
    (request,) = state.get_interruptions()
    assert state.get_blocked_tool_approval_call_id(request) is None
    if fail_before_dispatch:
        # On an interrupted turn the shell planner asks the user directly.
        assert actions == ["billed"]
        state.approve(request)
    else:
        assert "approved" in actions

    result = Runner.run_streamed(agent, state)
    outputs = [
        event.item.call_id
        async for event in result.stream_events()
        if event.type == "run_item_stream_event" and event.item.type == "tool_call_output_item"
    ]
    expected = ["print"] if resume == "awaiting operator" else ["b", "print"]
    assert len(outputs) == len(expected) and set(outputs) == set(expected)
    assert result.final_output == "Printed"
    assert sorted(actions) == ([] if fail_before_dispatch else ["approved"]) + ["billed", "printed"]
    history: list[Any] = result.to_input_list()
    call, receipt = [i for i in history if i.get("call_id") == "print"]
    assert call["type"] == "shell_call" and receipt["type"] == "shell_call_output"
    assert receipt["output"][0]["stdout"] == "page number 7"
    charge, paid = [i for i in history if i.get("call_id") == "b"]
    assert charge["type"] == "function_call" and paid["type"] == "function_call_output"
    assert paid["output"] == "paid"
    delta: Any = model.calls[-1].input
    assert len(delta) == 2 and paid in delta and receipt in delta


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("deny", [False, True], ids=["publish", "withhold"])
async def test_interrupted_receipt_reaches_public_history_only_after_final_check(
    deny: bool,
) -> None:
    from .models.test_openai_chatcompletions import _minimal_chat_completion

    confirming, release = asyncio.Event(), asyncio.Event()
    checking, decide = asyncio.Event(), asyncio.Event()
    actions: list[str] = []

    @tool
    def book() -> str:
        actions.append("booked")
        return "seat 7"

    @output_guardrail
    async def check(*args: Any) -> GuardrailFunctionOutput:
        checking.set()
        await decide.wait()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=deny)

    attempts = 0

    async def confirm(ctx: Any, results: Any) -> ToolsToFinalOutputResult:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            confirming.set()
            await release.wait()
        if attempts == 2:
            raise UserError("Clerk offline")
        return ToolsToFinalOutputResult(is_final_output=True, final_output=results[0].output)

    # Chat Completions accepts local output guardrails and ignores continuation IDs.
    # Use the real adapter so the response passes through SDK conversation tracking.
    def respond(request: httpx2.Request) -> httpx2.Response:
        actions.append("requested")
        data = _minimal_chat_completion("ticket draft").model_dump(mode="json")
        choice = data["choices"][0]
        choice["finish_reason"] = "tool_calls"
        choice["message"]["tool_calls"] = [
            {"type": "function", "id": "b", "function": {"name": "book", "arguments": "{}"}}
        ]
        return httpx2.Response(200, json=data)

    def assert_withheld(history: object) -> None:
        assert "ticket draft" not in str(history) and "seat 7" not in str(history)

    _, agent, state, _ = await _make_after_turn_state(auto_previous_response_id=True)
    async with AsyncOpenAI(
        api_key="test", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond))
    ) as client:
        agent.model = OpenAIChatCompletionsModel("test", client)
        agent.tools.append(book)
        agent.output_guardrails = [check]
        agent.tool_use_behavior = confirm
        state.add_input("Book my ticket")
        task = asyncio.create_task(_run_with_cancellation(lambda: Runner.run(agent, state)))
        await cancel_and_release(task, confirming, release)

        assert_requires_live_state(state)
        with pytest.raises(UserError, match="Clerk offline") as error:
            await Runner.run(agent, state)
        assert error.value.run_data is not None
        assert_withheld([i.to_input_item() for i in error.value.run_data.new_items])

        assert_requires_live_state(state)
        result = Runner.run_streamed(agent, state)
        delivered: list[Any] = []

        async def consume() -> None:
            async for event in result.stream_events():
                if event.type == "run_item_stream_event":
                    delivered.append(event.item.to_input_item())

        stream = asyncio.create_task(consume())
        try:
            await asyncio.wait_for(checking.wait(), 3)
            assert not delivered
            assert_withheld(result.to_input_list())
            assert_withheld(result.to_input_list(mode="normalized"))
        finally:
            decide.set()
            if deny:
                with pytest.raises(OutputGuardrailTripwireTriggered):
                    await asyncio.wait_for(stream, 3)
            else:
                await asyncio.wait_for(stream, 3)

    assert actions == ["requested", "booked"]
    assert "recorded:Paris" in str(result.to_input_list())
    if deny:
        assert_withheld(result.to_input_list())
        assert_withheld(result.to_input_list(mode="normalized"))
        assert_withheld(delivered)
        assert_withheld(state.to_string())
    else:
        assert result.final_output == "seat 7"
        assert [i["type"] for i in delivered] == [
            "message",
            "function_call",
            "function_call_output",
        ]
        assert delivered[-1]["output"] == "seat 7"
        assert result.to_input_list()[-3:] == delivered


@pytest.mark.asyncio
@pytest.mark.parametrize("recover", [False, True], ids=["ordinary approval", "resumed response"])
async def test_the_driver_can_answer_from_cache_after_a_handoff(recover: bool) -> None:
    language = ContextVar("language", default="English")
    last_map = ContextVar("last_map", default="No map")
    looking, release = asyncio.Event(), asyncio.Event()
    actions: list[str] = []

    class PassengerSession(SimpleListSession):
        async def get_items(self, limit: int | None = None) -> list[Any]:
            # The passenger's session restores their language for the rest of the ride.
            language.set("Italian")
            return await super().get_items(limit)

    async def dispatch(ctx: Any) -> None:
        desk = Agent(name="desk", model=ScriptedModel([[assistant_message("Confirmed")]]))
        await Runner.run(desk, "Check the booking", session=PassengerSession())

    async def directions(call: Any) -> list[ResponseOutputItem]:
        looking.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            actions.append("read map")
        last_map.set(f"Map in {language.get()}")
        return [assistant_message(last_map.get())]

    model = ScriptedModel([ModelStep.respond(directions)])
    driver: Agent[None] = Agent(name="driver", model=model)
    transfer = handoff(driver, on_handoff=dispatch)
    _, hotel = _hotel(function_call(transfer.tool_name, {}, call_id="ride"), actions)
    hotel.handoffs.append(transfer)
    state = (await Runner.run(hotel, "Ride for two")).to_state()
    (request,) = state.get_interruptions()
    state.approve(request)

    if recover:

        class Printer(RunHooks[None]):
            async def on_tool_end(self, *args: Any) -> None:
                raise UserError("Printer offline")

        with pytest.raises(UserError, match="Printer offline"):
            await _run_with_cancellation(lambda: Runner.run(hotel, state, hooks=Printer()))
        assert_requires_live_state(state)
    else:
        state = await RunState.from_json(hotel, state.to_json())

    async def concierge() -> tuple[str, tuple[str, str]]:
        result = await Runner.run(hotel, state)
        return result.final_output_as(str), (language.get(), last_map.get())

    trip = asyncio.create_task(concierge())
    try:
        # The ride is in a new response. Cancelling this ordinary run reaches the driver.
        await asyncio.wait_for(looking.wait(), 3)
        trip.cancel()
        answer, caller_preferences = await asyncio.wait_for(asyncio.shield(trip), 3)
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(trip, return_exceptions=True), 3)
    assert answer == "Map in Italian"
    assert actions == ["paid", "read map"]
    assert caller_preferences == (("English", "No map") if recover else ("Italian", answer))
