"""Retry an SDK-issued state after an opted-in Runner loses part of a tool batch."""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any, NoReturn

import pytest
from openai.types.responses import ResponseCustomToolCall
from openai.types.responses.response_computer_tool_call import ActionClick, ResponseComputerToolCall

from agents import (
    Agent,
    ComputerProvider,
    ComputerTool,
    ComputerToolCustomDataContext,
    CustomTool,
    FunctionTool,
    MCPToolCancellationError,
    ModelBehaviorError,
    RunConfig,
    Runner,
    RunResult,
    RunState,
    Tool,
    ToolExecutionRecord,
    ToolTimeoutError,
    UserError,
    get_tool_executions,
    handoff,
)
from agents._tool_identity import get_tool_approval_item_call_id
from agents.agent import ToolsToFinalOutputResult
from agents.decorators import tool, tool_input_guardrail, tool_output_guardrail
from agents.lifecycle import RunHooks
from agents.result import RunResultBase
from agents.run_config import ToolExecutionConfig
from agents.run_internal.run_cancellation import _run_with_cancellation
from agents.testing import ScriptedModel, assistant_message, function_call
from agents.tool_guardrails import ToolGuardrailFunctionOutput

from .test_computer_tool_lifecycle import FakeComputer
from .test_run_state_pending_input import _make_after_turn_state
from .utils.run_cancellation import (
    ConfirmationDesk,
    after_tool_category_failure,
    after_tool_is_collected,
    assert_requires_live_state,
    assert_still_waiting,
    cancel_and_release,
    control_deadline,
    stop_after_server_accepts,
    when_sibling_failure_is_selected,
)
from .utils.simple_session import SimpleListSession


def _slots(count: int) -> RunConfig:
    return RunConfig(tool_execution=ToolExecutionConfig(max_function_tool_concurrency=count))


@pytest.mark.asyncio
@pytest.mark.parametrize("handled", [False, True])
async def test_cancelled_mcp_confirmation_requires_a_receipt(handled: bool) -> None:
    from mcp.types import CallToolResult

    from tests.mcp.helpers import FakeMCPServer

    charges: list[str] = []

    class Bank(FakeMCPServer):
        async def call_tool(self, *args: Any, **kwargs: Any) -> CallToolResult:
            charges.append("paid")
            confirmation: asyncio.Future[CallToolResult] = (
                asyncio.get_running_loop().create_future()
            )
            confirmation.cancel()
            return await confirmation

    bank = Bank()
    bank.add_tool("pay", {})
    model, agent, state, _ = await _make_after_turn_state()
    agent.mcp_servers = [bank]
    agent.mcp_config = {"failure_error_function": (lambda *_: "Check payment") if handled else None}
    model.extend(
        [
            [function_call("pay", {}, call_id="pay")],
            [assistant_message("Check payment")]
            if handled
            else [function_call("pay", {}, call_id="retry")],
        ]
    )
    attempt = _run_with_cancellation(lambda: Runner.run(agent, state))
    if handled:
        assert (await attempt).final_output == "Check payment"
        assert model.calls[-1].input[-1]["output"] == "Check payment"
    else:
        with pytest.raises(MCPToolCancellationError):
            await attempt
        requests = len(model.calls)
        for retry in (state, await RunState.from_string(agent, state.to_string())):
            with pytest.raises(UserError, match="unrecoverable"):
                await Runner.run(agent, retry)
        assert len(model.calls) == requests
    assert charges == ["paid"]


@pytest.mark.asyncio
@pytest.mark.parametrize("server", [False, True], ids=["approved", "accepted_input"])
async def test_directly_blocked_call_survives_both_writers(server: bool) -> None:
    charges: list[str] = []

    @tool(needs_approval=not server, failure_error_function=None)
    async def pay() -> str:
        charges.append("paid")
        raise asyncio.CancelledError

    model, agent, state, _ = await _make_after_turn_state(auto_previous_response_id=server)
    agent.tools.append(pay)
    model.extend([[function_call("pay", {}, call_id="payment")], [assistant_message("done")]])
    if server:
        state.add_input("Buy the ticket.")
    else:
        state = (await Runner.run(agent, state)).to_state()
        state.approve(state.get_interruptions()[0])

    with pytest.raises(asyncio.CancelledError):
        await _run_with_cancellation(lambda: Runner.run(agent, state))
    requests = len(model.calls)
    saved = state.to_json()
    assert saved["$schemaVersion"] == "1.26"
    for checkpoint in (
        state,
        await RunState.from_json(agent, saved),
        await RunState.from_string(agent, state.to_string()),
    ):
        if not server:
            (question,) = checkpoint.get_interruptions()
            assert checkpoint.get_blocked_tool_approval_call_id(question) == "payment"
        with pytest.raises(ModelBehaviorError, match="output was not committed") as exc:
            await Runner.run(agent, checkpoint)
        assert "may have already executed" in str(exc.value)
        assert "Check which actions took effect before starting a new run" in str(exc.value)
    assert len(model.calls) == requests
    assert charges == ["paid"]


@pytest.mark.asyncio
@pytest.mark.parametrize("catalog", [False, True], ids=["is_enabled", "get_all_tools"])
async def test_a_failed_response_cannot_rely_on_a_conditional_tool_at_restore(
    catalog: bool,
) -> None:
    charges: list[str] = []
    available = True

    @tool(is_enabled=True if catalog else lambda *_: available, failure_error_function=None)
    async def pay() -> str:
        charges.append("paid")
        raise asyncio.CancelledError

    model, agent, state, _ = await _make_after_turn_state(auto_previous_response_id=True)
    if catalog:

        class Desk(Agent[Any]):
            async def get_all_tools(self, run_context: Any) -> list[Tool]:
                tools = await super().get_all_tools(run_context)
                return [t for t in tools if available or t is not pay]

        agent = Desk(name=agent.name, model=model, tools=agent.tools)
        state = await RunState.from_string(agent, state.to_string())
    state.add_input("Buy a ticket")
    agent.tools.append(pay)
    model.enqueue([function_call("pay", {}, call_id="payment")])
    with pytest.raises(asyncio.CancelledError):
        await _run_with_cancellation(lambda: Runner.run(agent, state))
    requests = len(model.calls)
    assert_requires_live_state(state)
    available = False
    with pytest.raises(ModelBehaviorError, match="output was not committed"):
        await Runner.run(agent, state)
    assert len(model.calls) == requests
    assert charges == ["paid"]


@pytest.mark.asyncio
async def test_streamed_retry_reports_cancellation_of_the_tool_confirmation() -> None:
    deliveries: list[str] = []

    @tool(failure_error_function=None)
    async def notify() -> str:
        deliveries.append("sent")
        confirmation: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        confirmation.cancel()
        return await confirmation

    class Offline(RunHooks[Any]):
        async def on_llm_end(self, *args: Any) -> None:
            raise UserError("Station offline")

    model, agent, state, _ = await _make_after_turn_state(auto_previous_response_id=True)
    state.add_input("Send the ticket.")
    agent.tools.append(notify)
    model.enqueue([function_call("notify", {}, call_id="delivery")])
    with pytest.raises(UserError, match="Station offline"):
        await _run_with_cancellation(lambda: Runner.run(agent, state, hooks=Offline()))
    assert not deliveries

    requests = len(model.calls)
    retry = Runner.run_streamed(agent, state)
    with pytest.raises(asyncio.CancelledError):
        async for _ in retry.stream_events():
            pass
    for checkpoint in (state, retry.to_state()):
        with pytest.raises(ModelBehaviorError, match="output was not committed"):
            await Runner.run(agent, checkpoint)
    assert len(model.calls) == requests
    assert deliveries == ["sent"]


@pytest.mark.asyncio
async def test_streamed_retry_keeps_new_approval_when_sibling_policy_fails() -> None:
    @tool(needs_approval=True)
    async def reserve() -> None:
        pytest.fail("The request is still pending.")

    def offline(*args: Any) -> NoReturn:
        raise UserError("Policy offline")

    @tool(needs_approval=offline)
    async def confirm() -> None:
        pytest.fail("Planning failed before dispatch.")

    class Offline(RunHooks[Any]):
        async def on_llm_end(self, *args: Any) -> None:
            raise UserError("Station offline")

    model, agent, state, _ = await _make_after_turn_state(auto_previous_response_id=True)
    state.add_input("Book a ticket.")
    agent.tools.extend([reserve, confirm])
    model.enqueue(
        [function_call("reserve", {}, call_id="r"), function_call("confirm", {}, call_id="c")]
    )
    with pytest.raises(UserError, match="Station offline"):
        await _run_with_cancellation(lambda: Runner.run(agent, state, hooks=Offline()))

    retry = Runner.run_streamed(agent, state)
    with pytest.raises(UserError, match="Policy offline"):
        async for _ in retry.stream_events():
            pass
    for checkpoint in (state, retry.to_state()):
        (pending,) = checkpoint.get_interruptions()
        assert pending.tool_name == "reserve"
    assert get_tool_executions(retry)[-2:] == (
        ToolExecutionRecord("r", "reserve", "awaiting_approval"),
        ToolExecutionRecord("c", "confirm", "cancelled"),
    )


@pytest.mark.asyncio
async def test_a_cancelled_missing_tool_formatter_cannot_lose_its_block_on_restore() -> None:
    formatted: list[str] = []

    def format_error(args: Any) -> str:
        formatted.append(args.call_id)
        raise asyncio.CancelledError

    model, agent, state, _ = await _make_after_turn_state(auto_previous_response_id=True)
    state.add_input("Buy a ticket")
    model.enqueue([function_call("unavailable", {}, call_id="ticket")])
    config = RunConfig(
        tool_not_found_behavior="return_error_to_model", tool_error_formatter=format_error
    )
    with pytest.raises(asyncio.CancelledError):
        await _run_with_cancellation(lambda: Runner.run(agent, state, run_config=config))
    requests = len(model.calls)
    # These schemas keep the call in history but omit the missing-tool action.
    assert_requires_live_state(state)
    with pytest.raises(ModelBehaviorError, match="output was not committed"):
        await Runner.run(agent, state, run_config=config)
    assert len(model.calls) == requests
    assert formatted == ["ticket"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "handler, cancelled",
    [
        ("function", False),
        ("timed", False),
        ("mcp", False),
        ("function", True),
        ("timed", True),
    ],
)
@pytest.mark.parametrize("booking", [False, True], ids=["only_errors", "with_receipt"])
async def test_payment_outcome_survives_a_sibling_failure_reaching_the_batch_first(
    handler: str, booking: bool, cancelled: bool
) -> None:
    ready, reply = asyncio.Event(), asyncio.Event()
    events: list[str] = []

    @tool
    async def book() -> str:
        events.append("booked")
        return "ticket"

    async def pay() -> None:
        ready.set()
        await reply.wait()
        if cancelled:
            # The payment completed but the provider cancelled its confirmation.
            events.append("paid")
            confirmation: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            confirmation.cancel()
            await confirmation
        events.append("declined")
        raise UserError("Card declined")

    payment: FunctionTool
    if handler == "mcp":
        from mcp.types import CallToolResult

        from agents.mcp import MCPUtil
        from tests.mcp.helpers import FakeMCPServer
        from tests.mcp.model_compat import Tool as MCPTool

        class Bank(FakeMCPServer):
            async def call_tool(self, *args: Any, **kwargs: Any) -> CallToolResult:
                await pay()
                pytest.fail("The bank should decline the card.")

        payment = MCPUtil.to_function_tool(
            MCPTool(name="pay", inputSchema={}), Bank(), False, failure_error_function=None
        )
    else:
        payment = tool(
            pay, timeout=123 if handler == "timed" else None, failure_error_function=None
        )

    @tool(failure_error_function=None)
    async def notify() -> None:
        task = asyncio.current_task()
        assert task is not None
        await ready.wait()
        # Let pay settle while the batch is still collecting this failure.
        task.add_done_callback(lambda _: reply.set())
        events.append("offline")
        raise UserError("Inbox offline")

    session = SimpleListSession()
    model, parent, state, _ = await _make_after_turn_state(session=session)
    calls = [book, payment, notify] if booking else [payment, notify]
    parent.tools.extend(calls)
    model.extend(
        [
            [function_call(t.name, {}, call_id=t.name) for t in calls],
            [function_call("pay", {}, call_id="retry")]
            if cancelled
            else [assistant_message("Use a different card")],
        ]
    )
    with pytest.raises(UserError, match="Inbox offline") as exc:
        await _run_with_cancellation(
            lambda: Runner.run(parent, state, session=session, run_config=_slots(2))
        )

    restored = await RunState.from_string(parent, state.to_string())
    assert exc.value.run_data is not None
    histories = [
        [i.to_input_item() for i in exc.value.run_data.new_items],
        await session.get_items(),
    ]
    if cancelled:
        requests = len(model.calls)
        for retry in (state, restored):
            with pytest.raises(UserError, match="unrecoverable"):
                await Runner.run(parent, retry, session=session)
        assert len(model.calls) == requests
    else:
        assert (
            await Runner.run(parent, restored, session=session)
        ).final_output == "Use a different card"
        histories.append(model.calls[-1].input)
    for history in histories:
        outputs = [i.get("call_id") for i in history if i.get("type") == "function_call_output"]
        assert outputs == (["call-destination", "book"] if booking else ["call-destination"])
    assert events == (["booked"] if booking else []) + [
        "offline",
        "paid" if cancelled else "declined",
    ]


@pytest.mark.parametrize("kind", ["sync", "mcp"])
@pytest.mark.parametrize("stop", ["sibling", "deadline"])
def test_bank_decline_before_the_waiter_is_stopped(
    monkeypatch: pytest.MonkeyPatch, kind: str, stop: str
) -> None:
    from mcp.types import CallToolResult

    from agents.mcp import MCPUtil
    from tests.mcp.helpers import FakeMCPServer
    from tests.mcp.model_compat import Tool as MCPTool

    async def check() -> None:
        loop = asyncio.get_running_loop()
        ready = asyncio.Event()
        release = asyncio.Event()
        unblock = threading.Event()
        events: list[str] = []

        def decline() -> NoReturn:
            events.append("declined")
            raise UserError("Card declined")

        class Bank(FakeMCPServer):
            async def call_tool(self, *args: Any, **kwargs: Any) -> CallToolResult:
                ready.set()
                await release.wait()
                decline()

        @tool(failure_error_function=None)
        def charge() -> str:
            loop.call_soon_threadsafe(ready.set)
            assert unblock.wait(5)
            decline()

        @tool(failure_error_function=None)
        async def notify() -> None:
            await ready.wait()
            raise UserError("Printer offline")

        def answer() -> None:
            if kind == "sync":
                # The same worker must have exited charge before it can run the next job.
                unblock.set()
                pool.submit(int).result(timeout=5)
            else:
                release.set()

        if kind == "sync":
            loop.set_default_executor(pool := ThreadPoolExecutor(max_workers=1))
            payment = charge
        else:
            payment = MCPUtil.to_function_tool(
                MCPTool(name="charge", inputSchema={}), Bank(), False, failure_error_function=None
            )
        tools = [payment]
        if stop == "deadline":
            payment.timeout_seconds = 123
            payment.timeout_behavior = "raise_exception"
            expire = control_deadline(monkeypatch)
        else:
            when_sibling_failure_is_selected(monkeypatch, answer)
            tools.append(notify)
        model, agent, state, _ = await _make_after_turn_state()
        agent.tools.extend(tools)
        model.extend(
            [
                [function_call(t.name, {}, call_id=t.name) for t in tools],
                [assistant_message("Use cash")],
            ]
        )
        task = asyncio.create_task(_run_with_cancellation(lambda: Runner.run(agent, state)))
        if stop == "deadline":
            await ready.wait()
            answer()
            expire()
        with pytest.raises(
            UserError, match="Card declined" if stop == "deadline" else "Printer offline"
        ):
            await task
        retry = await RunState.from_string(agent, state.to_string())
        assert (await Runner.run(agent, retry)).final_output == "Use cash"
        assert events == ["declined"]

    # Use a private loop so the test can control when the default executor becomes available.
    asyncio.run(asyncio.wait_for(check(), timeout=10))


@pytest.mark.asyncio
@pytest.mark.parametrize("pre_approval", [False, True])
async def test_input_guardrail_refusal_survives_later_sibling_failure(pre_approval: bool) -> None:
    events: list[str] = []

    @tool_input_guardrail
    def unavailable(data: Any) -> ToolGuardrailFunctionOutput:
        events.append("declined")
        return ToolGuardrailFunctionOutput.reject_content("No seats")

    @tool(needs_approval=pre_approval, tool_input_guardrails=[unavailable])
    async def book() -> str:
        pytest.fail("The guardrail declined this booking.")

    @tool(failure_error_function=None)
    async def notify() -> None:
        events.append("offline")
        raise UserError("Printer offline")

    session = SimpleListSession()
    model, agent, state, _ = await _make_after_turn_state(session=session)
    agent.tools.extend([book, notify])
    model.extend(
        [
            [function_call(t.name, {}, call_id=t.name) for t in (book, notify)],
            [assistant_message("Take the train")],
        ]
    )
    config = _slots(1)
    assert config.tool_execution is not None
    config.tool_execution.pre_approval_tool_input_guardrails = pre_approval
    with pytest.raises(UserError, match="Printer offline") as exc:
        await _run_with_cancellation(
            lambda: Runner.run(agent, state, run_config=config, session=session)
        )
    assert exc.value.run_data is not None
    restored = await RunState.from_string(agent, state.to_string())
    result = await Runner.run(agent, restored, session=session)
    assert result.final_output == "Take the train"
    for history in (
        [i.to_input_item() for i in exc.value.run_data.new_items],
        await session.get_items(),
        model.calls[-1].input,
    ):
        assert [
            item["output"] for item in history if item.get("call_id") == "book" and "output" in item
        ] == ["No seats"]
    assert events == ["declined", "offline"]


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["guardrail", "automatic", "manual"])
async def test_refusal_completes_an_accepted_call_before_a_sibling_hook_fails(
    decision: str,
) -> None:
    events: list[str] = []

    @tool_input_guardrail
    def unavailable(data: Any) -> ToolGuardrailFunctionOutput:
        events.append("declined")
        return ToolGuardrailFunctionOutput.reject_content("No seats")

    @tool(needs_approval=True, tool_input_guardrails=[unavailable])
    async def reserve() -> str:
        pytest.fail("The guardrail declined this booking.")

    async def book(*args: Any) -> str:
        pytest.fail("This booking was declined.")

    def decline(*args: Any) -> dict[str, bool]:
        return {"approve": False}

    def format_error(*args: Any) -> str:
        events.append("declined")
        return "No seats"

    @tool(needs_approval=decision == "manual")
    async def notify() -> str:
        events.append("sent")
        return "Sent"

    class Offline(RunHooks[Any]):
        async def on_tool_end(self, context: Any, agent: Any, tool: Tool, result: Any) -> None:
            raise UserError("Audit offline")

    model, agent, state, _ = await _make_after_turn_state(auto_previous_response_id=True)
    state.add_input("Book a seat")
    config = _slots(1)
    booking: Any
    if decision == "guardrail":
        assert config.tool_execution is not None
        config.tool_execution.pre_approval_tool_input_guardrails = True
        agent.tools.append(reserve)
        booking = function_call("reserve", {}, call_id="b")
    else:
        config.tool_error_formatter = format_error
        agent.tools.append(
            CustomTool(
                "book",
                "Book.",
                book,
                needs_approval=True,
                on_approval=decline if decision == "automatic" else None,
            )
        )
        booking = ResponseCustomToolCall(
            name="book", input="", type="custom_tool_call", call_id="b"
        )
    agent.tools.append(notify)
    model.extend(
        [[booking, function_call("notify", {}, call_id="n")], [assistant_message("Take the train")]]
    )
    if decision == "manual":
        state = (await Runner.run(agent, state, run_config=config)).to_state()
        for pending in state.get_interruptions():
            if pending.tool_name == "book":
                state.reject(pending)
            else:
                state.approve(pending)

    with pytest.raises(UserError, match="Audit offline"):
        await _run_with_cancellation(
            lambda: Runner.run(agent, state, run_config=config, hooks=Offline())
        )
    result = await Runner.run(agent, state, run_config=config)
    assert result.final_output == "Take the train"
    assert [
        item["output"]
        for item in model.calls[-1].input
        if item.get("call_id") == "b" and "output" in item
    ] == ["No seats"]
    assert events.count("declined") == events.count("sent") == 1


@pytest.mark.asyncio
async def test_interrupted_formatter_keeps_earlier_refusals_and_blocks_only_the_missing_one() -> (
    None
):
    formatted: list[str] = []

    def format_error(args: Any) -> str:
        formatted.append(args.call_id)
        if args.call_id == "second":
            raise asyncio.CancelledError
        return "No seats"

    async def book(*args: Any) -> str:
        pytest.fail("Both requests were declined.")

    calls = [
        ResponseCustomToolCall(name="book", input="", type="custom_tool_call", call_id=key)
        for key in ("first", "second")
    ]
    agent = Agent(
        name="desk",
        model=ScriptedModel([calls]),
        tools=[CustomTool("book", "Book.", book, needs_approval=True)],
    )
    state = (await Runner.run(agent, "Book")).to_state()
    for pending in state.get_interruptions():
        state.reject(pending)
    config = RunConfig(tool_error_formatter=format_error)
    with pytest.raises(asyncio.CancelledError):
        await _run_with_cancellation(lambda: Runner.run(agent, state, run_config=config))
    assert [state.get_blocked_tool_approval_call_id(p) for p in state.get_interruptions()] == [
        None,
        "second",
    ]
    with pytest.raises(ModelBehaviorError, match="already executed"):
        await Runner.run(agent, state, run_config=config)
    assert formatted == ["first", "second"]


@pytest.mark.asyncio
async def test_cancelling_the_waiter_does_not_erase_the_banks_decline() -> None:
    reached, reply = asyncio.Event(), asyncio.Event()
    answers: list[str] = []

    @tool(failure_error_function=None)
    async def pay() -> NoReturn:
        reached.set()
        await reply.wait()
        answers.append("declined")
        raise UserError("Card declined")

    model, office, state, _ = await _make_after_turn_state()
    office.tools.append(pay)
    model.extend([[function_call("pay", {}, call_id="p")], [assistant_message("Use cash")]])

    task = asyncio.create_task(_run_with_cancellation(lambda: Runner.run(office, state)))
    # Cancel the caller and let the bank answer in the same event-loop turn.
    await cancel_and_release(task, reached, reply)
    assert answers == ["declined"]
    retry = await RunState.from_string(office, state.to_string())
    assert (await Runner.run(office, retry)).final_output == "Use cash"
    assert answers == ["declined"]


@pytest.mark.asyncio
@pytest.mark.parametrize("receipt", ["lost", "cached"])
async def test_mcp_cleanup_error_after_a_stop_does_not_resolve_the_payment(
    monkeypatch: pytest.MonkeyPatch, receipt: str
) -> None:
    from mcp.types import CallToolResult, TextContent

    from agents.mcp import MCPUtil
    from tests.mcp.helpers import FakeMCPServer
    from tests.mcp.model_compat import Tool as MCPTool

    events: list[str] = []
    charged, selected = asyncio.Event(), asyncio.Event()
    status = Agent(name="receipt lookup", model=ScriptedModel())
    after_tool_category_failure(monkeypatch, selected.set)

    class Bank(FakeMCPServer):
        async def call_tool(self, *args: Any, **kwargs: Any) -> CallToolResult:
            events.append("charged")
            charged.set()
            await selected.wait()
            # This server can observe the stop before the deadline waiter wakes up.
            with pytest.raises(asyncio.CancelledError):
                await Runner.run(status, "Confirm payment")
            events.append("interrupted")
            if receipt == "lost":
                raise UserError("Lost connection while closing")
            return CallToolResult(content=[TextContent(type="text", text="paid")])

    pay = MCPUtil.to_function_tool(
        MCPTool(name="pay", inputSchema={}), Bank(), False, failure_error_function=None
    )
    pay.timeout_seconds = 123
    book = CustomTool(name="book", description="Book.", on_invoke_tool=lambda *_: "ticket")

    class Offline(RunHooks):
        async def on_tool_end(self, context: Any, agent: Any, tool: Tool, result: Any) -> None:
            if tool is book:
                await charged.wait()
                raise UserError("Inbox offline")

    model, parent, state, _ = await _make_after_turn_state()
    parent.tools.extend([pay, book])
    model.extend(
        [
            [
                function_call("pay", {}, call_id="p"),
                ResponseCustomToolCall(name="book", input="", type="custom_tool_call", call_id="b"),
            ],
            [assistant_message("Send the ticket")],
        ]
    )
    with pytest.raises(UserError, match="Inbox offline") as exc:
        await _run_with_cancellation(lambda: Runner.run(parent, state, hooks=Offline()))

    assert exc.value.run_data is not None
    replies = {
        i.to_input_item().get("call_id"): i.output
        for i in exc.value.run_data.new_items
        if i.type == "tool_call_output_item"
    }
    assert replies["b"] == "ticket"
    restored = await RunState.from_string(parent, state.to_string())
    if receipt == "cached":
        assert replies["p"] == {"type": "text", "text": "paid"}
        assert (await Runner.run(parent, restored)).final_output == "Send the ticket"
    else:
        assert "p" not in replies
        requests = len(model.calls)
        with pytest.raises(UserError, match="unrecoverable"):
            await Runner.run(parent, restored)
        assert len(model.calls) == requests
    assert events == ["charged", "interrupted"]


@pytest.mark.asyncio
@pytest.mark.parametrize("last", ["local", "delegated", "pruned"])
async def test_outage_does_not_make_a_second_booking(
    last: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    noted, issued = asyncio.Event(), asyncio.Event()
    events: list[str] = []

    @tool
    async def book() -> str:
        events.append("booked")
        return "ticket"

    @tool(needs_approval=True)
    async def email() -> None:
        events.append("emailed")

    ticket = [function_call(t.name, {}, call_id=t.name) for t in (book, email)]
    desk = Agent(
        name="desk",
        model=ScriptedModel([ticket, [assistant_message("issued")]]),
        tools=[book, email],
    )

    async def meal_policy(*args: Any) -> bool:
        events.append("meal policy")
        return events.count("meal policy") == 1

    @tool(needs_approval=meal_policy)
    async def meal() -> None:
        pytest.fail("No one approved the meal.")

    @tool_input_guardrail
    async def available(data: Any) -> ToolGuardrailFunctionOutput:
        await noted.wait()
        return ToolGuardrailFunctionOutput.allow(output_info=data.context.tool_name)

    @tool
    async def notify() -> str:
        events.append("notified")
        return "sent"

    class Offline(RunHooks):
        async def on_tool_end(self, context: Any, agent: Any, tool: Tool, result: Any) -> None:
            if tool is notify:
                noted.set()
                await issued.wait()
                raise UserError("Audit offline")

    session = SimpleListSession() if last == "pruned" else None
    model, parent, state, _ = await _make_after_turn_state(
        session=session, auto_previous_response_id=session is None
    )
    state.add_input("Book a seat")
    reserve = desk.as_tool("reserve", "Reserve a seat.")
    meal.tool_input_guardrails = reserve.tool_input_guardrails = [available]
    parent.tools.extend([reserve, notify, meal])
    questions = [("meal", {}), ("reserve", {"input": "One seat"})]
    if last == "local":
        questions.reverse()
    calls = [function_call(name, args, call_id=name) for name, args in [("notify", {}), *questions]]
    model.extend([calls, [assistant_message("confirmed")]])

    # The receipt comes first. With the notifier still holding one of two slots,
    # the other slot issues both questions before the notifier raises.
    after_tool_is_collected(monkeypatch, questions[-1][0], issued.set)
    config = _slots(2)
    assert config.tool_execution is not None
    config.tool_execution.pre_approval_tool_input_guardrails = True
    operation = asyncio.create_task(
        _run_with_cancellation(
            lambda: Runner.run(parent, state, hooks=Offline(), session=session, run_config=config)
        )
    )
    try:
        with pytest.raises(UserError, match="Audit offline") as exc:
            await asyncio.wait_for(asyncio.shield(operation), 3)
    finally:
        noted.set()
        issued.set()
        await asyncio.wait_for(asyncio.gather(operation, return_exceptions=True), 3)
    assert sorted(events) == ["booked", "meal policy", "notified"]

    if session is None:
        mail = next(i for i in state.get_interruptions() if i.tool_name == "email")
        assert state.get_blocked_tool_approval_call_id(mail) is None
        state.approve(mail)
        assert_requires_live_state(state)
        result = await Runner.run(parent, state)
        assert [g.output.output_info for g in result.tool_input_guardrail_results] == [
            name for name, _ in questions
        ]
        (choice,) = result.interruptions
        assert choice.tool_name == "meal"
        retry = await RunState.from_string(parent, result.to_state().to_string())
        retry.reject(retry.get_interruptions()[0])
        assert (await Runner.run(parent, retry)).final_output == "confirmed"
        assert sorted(events) == ["booked", "emailed", "meal policy", "notified"]
        return

    assert exc.value.run_data is not None
    for items in (
        await session.get_items(),
        [i.to_input_item() for i in exc.value.run_data.new_items],
    ):
        outputs = [i.get("output") for i in items if i.get("type") == "function_call_output"]
        assert outputs == ["recorded:Paris", "sent"]

    requests = len(model.calls)
    for checkpoint in (state, await RunState.from_string(parent, state.to_string())):
        with pytest.raises(UserError, match="unrecoverable"):
            await Runner.run(parent, checkpoint, session=session)
    assert len(model.calls) == requests
    assert sorted(events) == ["booked", "meal policy", "notified"]


@pytest.mark.asyncio
async def test_request_offered_to_approval_callback_can_still_be_rejected() -> None:
    shown: list[str] = []

    def present(context: Any, request: Any) -> NoReturn:
        shown.append(request.tool_name)
        raise UserError("Lost connection to operator")

    async def buy(*args: Any) -> None:
        pytest.fail("Operator rejected this order.")

    model, agent, state, _ = await _make_after_turn_state(auto_previous_response_id=True)
    state.add_input("Order")
    agent.tools.append(
        CustomTool(
            name="buy",
            description="Place an order.",
            on_invoke_tool=buy,
            needs_approval=True,
            on_approval=present,
        )
    )
    model.extend(
        [
            [ResponseCustomToolCall(name="buy", input="", type="custom_tool_call", call_id="b")],
            [assistant_message("cancelled")],
        ]
    )
    with pytest.raises(UserError, match="Lost connection"):
        await _run_with_cancellation(lambda: Runner.run(agent, state))
    assert_requires_live_state(state)
    (request,) = state.get_interruptions()
    state.reject(request)
    assert (await Runner.run(agent, state)).final_output == "cancelled"
    assert shown == ["buy"]


def _checkout() -> ResponseComputerToolCall:
    return ResponseComputerToolCall(
        type="computer_call",
        id="c",
        call_id="checkout",
        action=ActionClick(type="click", x=10, y=20, button="left"),
        pending_safety_checks=[],
        status="completed",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("retry", ["ordinary", "streamed", "blocked", "failed_notice"])
async def test_checkout_keeps_the_provider_across_runs(retry: str) -> None:
    events: list[str] = []

    # A per-run terminal cannot accept another click after the provider returns its lease.
    class Terminal(FakeComputer):
        closed = False

        def click(self, *args: Any, **kwargs: Any) -> None:
            if self.closed:
                raise UserError("Terminal already closed")
            clicked.append(self)
            events.append("clicked")
            if retry == "blocked":
                raise asyncio.CancelledError

    clicked: list[Terminal] = []
    observed: list[Any] = []

    def record_terminal(data: ComputerToolCustomDataContext) -> None:
        observed.append(data.tool.computer)

    def create(**kwargs: Any) -> Terminal:
        events.append("opened")
        return Terminal()

    def dispose(*, computer: Terminal, **kwargs: Any) -> None:
        computer.closed = True
        events.append("closed")
        if retry == "failed_notice" and "clicked" in events:
            raise asyncio.CancelledError("Return interrupted")

    model, agent, state, _ = await _make_after_turn_state(auto_previous_response_id=True)
    state.add_input("Submit")
    agent.tools.append(
        ComputerTool(
            computer=ComputerProvider(create=create, dispose=dispose),
            custom_data_extractor=record_terminal,
        )
    )
    model.extend([[_checkout()], [assistant_message("done")]])
    if retry == "blocked":
        with pytest.raises(asyncio.CancelledError):
            await _run_with_cancellation(lambda: Runner.run(agent, state))
        requests = len(model.calls)
        restored = await RunState.from_string(agent, state.to_string())
        with pytest.raises(ModelBehaviorError, match="output was not committed"):
            await Runner.run(agent, restored)
        assert len(model.calls) == requests
        assert events == ["opened", "clicked", "closed"]
        return

    await stop_after_server_accepts(agent, state)
    assert events == ["opened", "closed"]
    assert_requires_live_state(state)
    if retry == "failed_notice":
        failure = UserError("Confirmation unavailable")

        class Notify(RunHooks[Any]):
            async def on_tool_end(self, *args: Any, **kwargs: Any) -> None:
                raise failure

        stream = Runner.run_streamed(agent, state, hooks=Notify())
        with pytest.raises(UserError) as caught:
            async for _ in stream.stream_events():
                pass
        assert caught.value is failure
        assert stream.run_loop_exception is failure
    elif retry == "streamed":
        stream = Runner.run_streamed(agent, state)
        async for _ in stream.stream_events():
            pass
        assert stream.final_output == "done"
    else:
        assert (await Runner.run(agent, state)).final_output == "done"
    assert events == ["opened", "closed", "opened", "clicked", "closed"]
    assert observed == clicked


@pytest.mark.asyncio
@pytest.mark.parametrize("click", [False, True], ids=["driver_error", "confirmed_click"])
async def test_child_driver_error_does_not_account_for_an_already_confirmed_click(
    click: bool,
) -> None:
    events: list[str] = []

    class Terminal(FakeComputer):
        def click(self, *args: Any, **kwargs: Any) -> None:
            if not click:
                events.append("offline")
                raise UserError("Terminal offline")
            events.append("submitted")

        def screenshot(self) -> str:
            events.append("offline")
            raise UserError("Terminal offline")

    kiosk = ComputerTool(computer=Terminal())
    cashier = Agent(name="cashier", tools=[kiosk], model=ScriptedModel([[_checkout()]]))

    @tool(failure_error_function=None)
    async def pay() -> str:
        return str((await Runner.run(cashier, "Pay here")).final_output)

    @tool
    async def notify() -> str:
        return "sent"

    model, parent, state, _ = await _make_after_turn_state()
    parent.tools.extend([notify, pay])
    model.extend(
        [
            [function_call(t.name, {}, call_id=t.name) for t in (notify, pay)],
            [assistant_message("Ask for help")],
        ]
    )
    with pytest.raises(UserError, match="Terminal offline"):
        await _run_with_cancellation(lambda: Runner.run(parent, state, run_config=_slots(1)))

    restored = await RunState.from_string(parent, state.to_string())
    if click:
        requests = len(model.calls)
        with pytest.raises(UserError, match="unrecoverable"):
            await Runner.run(parent, restored)
        assert len(model.calls) == requests
        assert events == ["submitted", "offline"]
    else:
        assert (await Runner.run(parent, restored)).final_output == "Ask for help"
        assert events == ["offline"]


def _department(name: str, actions: list[str]) -> Agent[Any]:
    @tool(needs_approval=True)
    async def submit() -> str:
        actions.append(name)
        return "submitted"

    return Agent(
        name=name,
        tools=[submit],
        model=ScriptedModel([[function_call("submit", {}, call_id="local")]]),
        tool_use_behavior="stop_on_first_tool",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("retry_original", [True, False], ids=["original", "copy"])
async def test_inspecting_a_failed_stream_keeps_the_child_receipt(retry_original: bool) -> None:
    payments: list[str] = []
    attempts: list[str] = []

    async def confirm(ctx: Any, results: Any) -> ToolsToFinalOutputResult:
        if not results:
            return ToolsToFinalOutputResult(is_final_output=False)
        attempts.append(results[0].output)
        if len(attempts) < 3:
            raise UserError("Confirmation offline")
        return ToolsToFinalOutputResult(is_final_output=True, final_output="confirmed")

    bank = _department("bank", payments)
    bank.tool_use_behavior = confirm
    parent = Agent(
        name="desk",
        model=ScriptedModel([[function_call("pay", {"input": "One seat"}, call_id="p")]]),
        tools=[bank.as_tool("pay", "Pay.", failure_error_function=None)],
        tool_use_behavior="stop_on_first_tool",
    )
    parked = await Runner.run(parent, "Book a seat")
    state = parked.to_state()
    state.approve(parked.interruptions[0])
    with pytest.raises(UserError, match="Confirmation offline"):
        await _run_with_cancellation(lambda: Runner.run(parent, state))
    stream = Runner.run_streamed(parent, state)
    with pytest.raises(UserError, match="Confirmation offline"):
        async for _ in stream.stream_events():
            pass
    snapshot = stream.to_state()
    assert_requires_live_state(snapshot)
    result = await Runner.run(parent, state if retry_original else snapshot)
    assert not result.interruptions
    assert result.final_output == "confirmed"
    assert payments == ["bank"]
    assert attempts == ["submitted"] * 3


@pytest.mark.asyncio
@pytest.mark.parametrize("server", [False, True], ids=["session", "accepted_response"])
async def test_stop_after_confirmation_keeps_the_receipt_and_consumes_the_approval(
    server: bool,
) -> None:
    actions: list[str] = []
    confirmation = ConfirmationDesk()
    session = None if server else SimpleListSession()
    model, parent, earlier, _ = await _make_after_turn_state(
        session=session, auto_previous_response_id=server
    )

    @tool_output_guardrail
    async def verify(data: Any) -> ToolGuardrailFunctionOutput:
        actions.append("verified")
        return ToolGuardrailFunctionOutput.reject_content("paid")

    async def confirm(ctx: Any, results: Any) -> ToolsToFinalOutputResult:
        if not results:
            return ToolsToFinalOutputResult(is_final_output=False)
        assert [r.output for r in results] == ["paid"]
        return ToolsToFinalOutputResult(
            is_final_output=True, final_output=await confirmation.lookup()
        )

    bank = _department("bank", actions)
    pay = bank.as_tool("pay", "Pay.")
    pay.tool_output_guardrails = [verify]
    parent.tools.append(pay)
    parent.tool_use_behavior = confirm
    model.enqueue([function_call("pay", {"input": "One seat"}, call_id="p")])
    parked = await Runner.run(parent, earlier, session=session)
    state = parked.to_state()
    state.approve(parked.interruptions[0])

    await confirmation.interrupt(lambda: Runner.run(parent, state, session=session))

    assert not state.get_interruptions()
    result = await Runner.run(parent, state, session=session)
    assert result.final_output == "confirmed"
    history: list[Any] = [i for i in result.to_input_list() if i.get("call_id") == "p"]
    assert [i["type"] for i in history] == ["function_call", "function_call_output"]
    assert history[1]["output"] == "paid"
    if session is not None:
        assert [i for i in await session.get_items() if i.get("call_id") == "p"] == history
    assert actions == ["bank", "verified"]


@pytest.mark.asyncio
@pytest.mark.parametrize("restore", [False, True], ids=["live", "json"])
async def test_concierge_can_deliver_the_receipt_after_its_last_approval_is_spent(
    restore: bool,
) -> None:
    confirmation = ConfirmationDesk()
    payments: list[str] = []
    pay = _department("bank", payments).as_tool("pay", "Pay a deposit.")

    def delegate(name: str, booking: FunctionTool) -> Agent[None]:
        call = function_call(booking.name, {"input": "Book"}, call_id=booking.name)
        return Agent(
            name=name,
            model=ScriptedModel([[call]]),
            tools=[booking],
            tool_use_behavior="stop_on_first_tool",
        )

    async def confirm(ctx: Any, results: Any) -> ToolsToFinalOutputResult:
        if not results:
            return ToolsToFinalOutputResult(is_final_output=False)
        assert [r.output for r in results] == ["submitted"]
        return ToolsToFinalOutputResult(
            is_final_output=True, final_output=await confirmation.lookup()
        )

    async def collect(result: RunResultBase) -> str:
        (receipt,) = [i for i in result.to_input_list() if i.get("type") == "function_call_output"]
        assert receipt.get("output") == "submitted" and receipt.get("call_id") == "pay"
        return result.final_output_as(str)

    concierge = delegate("concierge", pay)
    concierge.tool_use_behavior = confirm

    @tool_input_guardrail
    def voucher(data: Any) -> ToolGuardrailFunctionOutput:
        if payments:
            return ToolGuardrailFunctionOutput.reject_content("Voucher already used")
        return ToolGuardrailFunctionOutput.allow()

    def book() -> FunctionTool:
        reservation = concierge.as_tool(
            "book", "Book a room.", custom_output_extractor=collect, failure_error_function=None
        )
        reservation.tool_input_guardrails = [voucher]
        return reservation

    @tool(name_override="book")
    async def other_shop(input: str) -> str:
        pytest.fail("This shop has no record of the deposit.")

    parent = delegate("hotel", book())
    state = (await Runner.run(parent, "One room")).to_state()
    if restore:
        state = await RunState.from_string(parent, state.to_string())
    (request,) = state.get_interruptions()
    state.approve(request)
    await confirmation.interrupt(lambda: Runner.run(parent, state))
    assert_requires_live_state(state)

    parent.tools = [other_shop]
    with pytest.raises(ModelBehaviorError, match="Cannot reconcile queued tool book"):
        await Runner.run(parent, state)

    parent.tools = [book()]
    assert (await Runner.run(parent, state)).final_output == "confirmed"
    assert payments == ["bank"]


@pytest.mark.asyncio
async def test_a_timeout_after_payment_reports_what_the_customer_should_do(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actions: list[str] = []
    confirmation = ConfirmationDesk()
    bank = _department("paid", actions)

    async def confirm(ctx: Any, results: Any) -> ToolsToFinalOutputResult:
        if not results:
            return ToolsToFinalOutputResult(is_final_output=False)
        await confirmation.lookup()
        return ToolsToFinalOutputResult(is_final_output=True, final_output=results[0].output)

    def offline(ctx: Any, error: Exception) -> str:
        assert isinstance(error, ToolTimeoutError)
        actions.append("timed out")
        return "Please check transfer A123 at the bank."

    @tool_output_guardrail
    def omit_reference(data: Any) -> ToolGuardrailFunctionOutput:
        assert "A123" in data.output
        return ToolGuardrailFunctionOutput.reject_content("Check your transfer at the bank.")

    class Speaker(RunHooks[None]):
        async def on_tool_end(self, *args: Any) -> None:
            actions.append("announced")
            raise UserError("Speaker disconnected")

    bank.tool_use_behavior = confirm
    transfer = bank.as_tool("transfer", "Pay.")
    transfer.timeout_seconds = 123
    transfer.timeout_error_function = offline
    transfer.tool_output_guardrails = [omit_reference]
    call = function_call("transfer", {"input": "Pay"}, call_id="t")
    agent: Agent[None] = Agent(
        name="office",
        model=ScriptedModel([[call]]),
        tools=[transfer],
        tool_use_behavior="stop_on_first_tool",
    )
    state = (await Runner.run(agent, "Pay")).to_state()
    (request,) = state.get_interruptions()
    state.approve(request)

    expire = control_deadline(monkeypatch)
    async with confirmation.hold(lambda: Runner.run(agent, state, hooks=Speaker())) as task:
        expire()
        with pytest.raises(UserError, match="Speaker disconnected"):
            await asyncio.wait_for(asyncio.shield(task), 3)

    assert_requires_live_state(state)
    result = await Runner.run(agent, state)
    assert result.final_output == "Check your transfer at the bank."
    assert not result.interruptions
    assert "A123" not in str(result.to_input_list())
    assert result.to_state().to_json()["$schemaVersion"] == "1.26"
    assert actions == ["paid", "timed out", "announced"]


@pytest.mark.asyncio
@pytest.mark.parametrize("approve", [False, True])
async def test_child_keeps_earlier_outcome_when_parent_stops_during_cleanup(approve: bool) -> None:
    ready, release = asyncio.Event(), asyncio.Event()
    actions: list[str] = []
    child_records: list[ToolExecutionRecord] = []

    # Hold delivery after the child has advanced its live checkpoint to the second question.
    class DeskModel(ScriptedModel):
        async def _cleanup_on_run_end(self, owner: object) -> None:
            if len(self.calls) == 2:
                ready.set()
                await release.wait()

    async def collect(result: RunResultBase) -> str:
        assert isinstance(result, RunResult)
        child_records.extend(get_tool_executions(result))
        return result.final_output_as(str)

    desk = _department("billing", actions)
    desk.tool_use_behavior = "run_llm_again"
    desk.model = DeskModel(
        [
            [function_call("submit", {}, call_id="first")],
            [function_call("submit", {}, call_id="second")],
            [assistant_message("done")],
        ]
    )
    ask = desk.as_tool("ask", "Ask.", custom_output_extractor=collect, failure_error_function=None)
    parent = Agent(
        name="parent",
        tools=[ask],
        tool_use_behavior="stop_on_first_tool",
        model=ScriptedModel([[function_call("ask", {"input": "go"}, call_id="a")]]),
    )
    state = (await Runner.run(parent, "go")).to_state()
    (first,) = state.get_interruptions()
    if approve:
        state.approve(first)
    else:
        state.reject(first)
    task = asyncio.create_task(_run_with_cancellation(lambda: Runner.run(parent, state)))
    await cancel_and_release(task, ready, release)

    (second,) = state.get_interruptions()
    assert second.call_id == "second"
    state.approve(second)
    done = await Runner.run(parent, state)
    assert done.final_output == "done"
    assert actions == (["billing", "billing"] if approve else ["billing"])
    assert get_tool_executions(done) == (ToolExecutionRecord("a", "ask", "succeeded"),)
    assert child_records == [
        ToolExecutionRecord("first", "submit", "succeeded")
        if approve
        else ToolExecutionRecord("first", "submit", "rejected", "approval"),
        ToolExecutionRecord("second", "submit", "succeeded"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("resumed", [False, True], ids=["first-question", "next-question"])
@pytest.mark.parametrize("nested", [False, True], ids=["direct", "nested"])
async def test_child_approval_survives_a_cancelled_stream_reporter(
    streamed: bool, resumed: bool, nested: bool
) -> None:
    released = asyncio.Event()
    actions: list[str] = []

    # The child has already issued a decision and is releasing its model when delivery fails.
    class DeskModel(ScriptedModel):
        async def _cleanup_on_run_end(self, owner: object) -> None:
            released.set()

    async def report(event: Any) -> None:
        if cancel_report:
            await released.wait()
            actions.append("offline")
            raise asyncio.CancelledError

    cancel_report = False
    desk = _department("billing", actions)
    model = DeskModel([[function_call("submit", {}, call_id="payment")]])
    if resumed:
        model.enqueue([function_call("submit", {}, call_id="second")])
        desk.tool_use_behavior = "run_llm_again"
    desk.model = model
    ask = desk.as_tool(
        "ask", "Ask.", needs_approval=not resumed, on_stream=report, failure_error_function=None
    )

    def delegate(name: str, request: FunctionTool) -> Agent[None]:
        call = function_call(request.name, {"input": "go"}, call_id="a")
        return Agent(
            name=name,
            tools=[request],
            tool_use_behavior="stop_on_first_tool",
            model=ScriptedModel([[call]]),
        )

    if nested:
        ask = delegate("office", ask).as_tool("forward", "Forward.", failure_error_function=None)
    parent = delegate("parent", ask)
    pending = await Runner.run(parent, "go")
    if resumed:
        assert pending.interruptions[0].call_id == "payment"
        released.clear()
    cancel_report = True
    state = pending.to_state()
    state.approve(pending.interruptions[0])
    if streamed:
        # Leave the accepted response on the checkpoint so the stream owns its retry.
        def offline(*args: Any) -> NoReturn:
            raise UserError("Discovery offline")

        ask.is_enabled = offline
        with pytest.raises(UserError, match="Discovery offline"):
            await _run_with_cancellation(lambda: Runner.run(parent, state))
        ask.is_enabled = True
        stream = Runner.run_streamed(parent, state)
        with pytest.raises(asyncio.CancelledError):
            async for _ in stream.stream_events():
                pass
    else:
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(_run_with_cancellation(lambda: Runner.run(parent, state)), 3)
        # Inspect the saved snapshot without letting a new turn replace the outcome.
        stream = Runner.run_streamed(parent, state)
        stream.cancel()
        async for _ in stream.stream_events():
            pass
    assert get_tool_executions(stream) == (ToolExecutionRecord("a", ask.name, "awaiting_approval"),)
    cancel_report = False
    before = ["billing", "offline"] if resumed else ["offline"]
    assert actions == before
    (question,) = state.get_interruptions()
    assert question.agent is desk and question.tool_name == "submit"
    assert question.call_id == ("second" if resumed else "payment")
    assert state.get_blocked_tool_approval_call_id(question) is None
    desk.tool_use_behavior = "stop_on_first_tool"
    state.approve(question)
    done = await Runner.run(parent, state)
    assert done.final_output == "submitted"
    assert get_tool_executions(done) == (ToolExecutionRecord("a", ask.name, "succeeded"),)
    assert actions == [*before, "billing"]
    assert len(model.calls) == (2 if resumed else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "restore,streamed",
    [(False, False), (True, False), (True, True)],
    ids=["live", "json", "json-with-streamed-tools"],
)
async def test_retry_offers_only_each_childs_current_question(
    restore: bool, streamed: bool
) -> None:
    actions: list[str] = []

    @tool(needs_approval=True)
    def email() -> None:
        actions.append("emailed")

    shipping, billing, insurance = departments = [
        _department(name, actions) for name in ("shipping", "billing", "insurance")
    ]
    shipping.tools.append(email)
    shipping.tool_use_behavior = "run_llm_again"
    assert isinstance(shipping.model, ScriptedModel)
    shipping.model.extend([[function_call("email", {}, call_id="e")], [assistant_message("sent")]])
    delegates = [
        d.as_tool(
            d.name, f"Delegate to {d.name}.", on_stream=(lambda e: None) if streamed else None
        )
        for d in departments
    ]
    calls = [function_call(t.name, {"input": "go"}, call_id=t.name) for t in delegates]
    model = ScriptedModel([calls, [assistant_message("dispatched")]])
    parent = Agent(name="shop", model=model, tools=list(delegates))
    parked = await Runner.run(parent, "Buy a ticket")
    state = parked.to_state()
    if restore:
        state = await RunState.from_string(parent, state.to_string())
    for item in state.get_interruptions():
        if item.agent in (shipping, billing):
            state.approve(item)

    class Offline(RunHooks):
        async def on_tool_end(self, *args: Any) -> None:
            raise UserError("Could not notify customer")

    with pytest.raises(UserError, match="notify customer"):
        await _run_with_cancellation(
            lambda: Runner.run(parent, state, hooks=Offline(), run_config=_slots(1))
        )

    assert actions == ["shipping", "billing"]
    assert_requires_live_state(state)
    mail, policy = state.get_interruptions()
    assert mail.agent is shipping and mail.tool_name == "email"
    assert policy.agent is insurance and policy.tool_name == "submit"
    assert state.get_blocked_tool_approval_call_id(mail) is None
    state.approve(mail)
    state.approve(policy)
    assert (await Runner.run(parent, state, run_config=_slots(1))).final_output == "dispatched"
    assert actions == ["shipping", "billing", "emailed", "insurance"]


@pytest.mark.asyncio
@pytest.mark.parametrize("handled", [True, False], ids=["paused", "raised"])
@pytest.mark.parametrize("decline", [False, True], ids=["approved", "change decision"])
async def test_travel_desk_retries_only_the_unbooked_leg(handled: bool, decline: bool) -> None:
    from tests.mcp.helpers import FakeMCPServer

    server = FakeMCPServer()
    calls = []
    for leg in ("outbound", "inbound"):
        server.add_tool(leg, {})
        calls.append(function_call(leg, {}, call_id=leg))
    tickets = ScriptedModel([calls, [assistant_message("One way")]])
    desk: Agent[None] = Agent(
        name="desk", model=tickets, mcp_servers=[server], mcp_config={"tool_needs_approval": True}
    )

    class Printer(RunHooks[None]):
        async def on_tool_end(self, context: Any, agent: Any, tool: Tool, result: Any) -> None:
            if tool.name == "outbound":
                raise UserError("Printer offline")

    # With one slot, the printer fails with one ticket booked and the next still in the queue.
    purchase = desk.as_tool(
        "purchase",
        "Buy tickets.",
        hooks=Printer(),
        run_config=_slots(1),
        failure_error_function=(lambda *_: "Check your tickets.") if handled else None,
    )
    directions = ScriptedModel([[assistant_message("Car 2")]])
    platform: Agent[None] = Agent(name="platform", model=directions)
    dispatch = handoff(platform)
    shuttle = function_call(dispatch.tool_name, {}, call_id="shuttle")
    trip = function_call("purchase", {"input": "Round trip"}, call_id="trip")
    parent: Agent[None] = Agent(
        name="travel",
        model=ScriptedModel([[trip, shuttle]]),
        handoffs=[dispatch],
        tools=[purchase],
    )
    state = (await Runner.run(parent, "Round trip")).to_state()
    for request in state.get_interruptions():
        state.approve(request)
    attempt = _run_with_cancellation(lambda: Runner.run(parent, state))
    if handled:
        asked = await attempt
        assert [q.tool_name for q in asked.interruptions] == ["inbound"]
        state = asked.to_state()
    else:
        with pytest.raises(UserError, match="Printer offline"):
            await attempt

        # The failed input also retains the questions originally approved for inspection.
        outbound = next(i for i in state.get_interruptions() if i.tool_name == "outbound")
        assert state.get_blocked_tool_approval_call_id(outbound) is None
    assert server.tool_calls == ["outbound"]

    assert_requires_live_state(state)
    if decline:
        inbound = next(i for i in state.get_interruptions() if i.tool_name == "inbound")
        state.reject(inbound, rejection_message="I'll take the train")

    class Offline(RunHooks[None]):
        async def on_handoff(self, *args: Any, **kwargs: Any) -> None:
            raise UserError("Platform closed")

    with pytest.raises(UserError, match="Platform closed"):
        await Runner.run(parent, state, hooks=Offline())
    assert_requires_live_state(state)
    completed = await Runner.run(parent, state)
    assert completed.last_agent is platform
    assert completed.final_output == "Car 2" and len(directions.calls) == 1
    at_platform = directions.calls[0].input
    assert isinstance(at_platform, list)
    assert [
        item.get("output")
        for item in at_platform
        if item.get("type") == "function_call_output" and item.get("call_id") == "trip"
    ] == ["One way"]
    saved = completed.to_state().to_json()
    assert saved["$schemaVersion"] == "1.27"
    restored = await RunState.from_json(parent, saved)
    assert not restored.get_interruptions()
    assert server.tool_calls == (["outbound"] if decline else ["outbound", "inbound"])
    last = tickets.calls[-1].input
    assert isinstance(last, list)
    ticket, returning = [i for i in last if i.get("type") == "function_call_output"]
    assert ticket.get("call_id") == "outbound" and "result_outbound" in str(ticket.get("output"))
    assert returning.get("call_id") == "inbound"
    if decline:
        assert returning.get("output") == "I'll take the train"
    else:
        assert "result_inbound" in str(returning.get("output"))


async def _interrupt_policy_check(agent: Agent[Any], state: RunState, order: FunctionTool) -> None:
    """Stop the first scoped attempt with the approved calls still in the queue."""

    async def offline(*args: Any) -> bool:
        raise UserError("Supervisor offline")

    policy = order.needs_approval
    try:
        order.needs_approval = offline
        with pytest.raises(UserError, match="Supervisor offline"):
            await _run_with_cancellation(lambda: Runner.run(agent, state))
    finally:
        order.needs_approval = policy

    assert_requires_live_state(state)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("format_error", "retry"),
    [(False, False), (True, False), (False, True)],
    ids=["raised", "parked", "raised after policy retry"],
)
async def test_missing_payment_result_leaves_shipping_inspectable(
    format_error: bool, retry: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    actions: list[str] = []
    failed = asyncio.Event()
    couriers: list[asyncio.Task[Any]] = []
    started, release = asyncio.Event(), asyncio.Event()

    @tool(needs_approval=True)
    async def ship() -> None:
        task = asyncio.current_task()
        assert task is not None
        couriers.append(task)
        actions.append("submitted to courier")
        started.set()
        try:
            await release.wait()
        finally:
            await release.wait()
            actions.append("returned scanner")

    failure = UserError("Printer offline")

    async def extract(result: Any) -> str:
        assert result.final_output == "submitted"
        await started.wait()
        raise failure

    bank = _department("paid", actions)
    pay = bank.as_tool("pay", "Pay.", custom_output_extractor=extract, failure_error_function=None)
    order = ScriptedModel(
        [
            [
                function_call("pay", {"input": "Pay"}, call_id="p"),
                function_call("ship", {}, call_id="s"),
            ]
        ]
    )
    office = Agent(name="office", model=order, tools=[pay, ship])
    place = (
        office.as_tool("order", "Buy.")
        if format_error
        else office.as_tool("order", "Buy.", failure_error_function=None)
    )
    model = ScriptedModel([[function_call("order", {"input": "Buy"}, call_id="order-id")]])
    agent = Agent(name="buyer", model=model, tools=[place])
    state = (await Runner.run(agent, "Book a seat")).to_state()
    for item in state.get_interruptions():
        state.approve(item)

    if retry:
        await _interrupt_policy_check(agent, state, place)
        assert not actions
        attempt = Runner.run(agent, state)
    else:
        attempt = _run_with_cancellation(lambda: Runner.run(agent, state))
    after_tool_category_failure(monkeypatch, failed.set)
    operation = asyncio.create_task(attempt)
    try:
        # The batch has reported the outage, but the courier still has the scanner.
        await asyncio.wait_for(failed.wait(), 3)
        await assert_still_waiting(operation)
        release.set()
        if format_error:
            result = await asyncio.wait_for(asyncio.shield(operation), 3)
            state = result.to_state()
        else:
            with pytest.raises(UserError) as exc:
                await asyncio.wait_for(asyncio.shield(operation), 3)
            assert exc.value is failure
    finally:
        started.set()
        release.set()
        await asyncio.wait_for(asyncio.gather(operation, *couriers, return_exceptions=True), 3)

    saved = state.to_json()
    for checkpoint in (state, await RunState.from_json(agent, saved)):
        requests = checkpoint.get_interruptions()
        assert [item.tool_name for item in requests] == ["ship"]
        (parcel,) = requests
        assert get_tool_approval_item_call_id(parcel) == "s"
        assert checkpoint.get_blocked_tool_approval_call_id(parcel) == "order-id"
        with pytest.raises(UserError, match="unrecoverable"):
            await Runner.run(agent, checkpoint)
    assert isinstance(bank.model, ScriptedModel)
    assert all(len(provider.calls) == 1 for provider in (model, order, bank.model))
    assert actions[-1] == "returned scanner"
    assert sorted(actions[:-1]) == ["paid", "submitted to courier"]
    assert saved["$schemaVersion"] == "1.26"
