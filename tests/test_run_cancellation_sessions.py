from __future__ import annotations

import asyncio
import threading
from collections import ChainMap
from contextlib import suppress
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from openai.types.responses import ResponseCustomToolCall, ResponseOutputItem

from agents import (
    Agent,
    AgentHooks,
    AgentOutputSchema,
    ComputerProvider,
    ComputerTool,
    CustomTool,
    FunctionToolCustomDataContext,
    GuardrailFunctionOutput,
    InputGuardrail,
    InputGuardrailTripwireTriggered,
    ModelBehaviorError,
    ModelSettings,
    OpenAIResponsesCompactionSession,
    RunConfig,
    RunHooks,
    Runner,
    RunResult,
    RunResultStreaming,
    RunState,
    ShellTool,
    Tool,
    ToolGuardrailFunctionOutput,
    ToolTimeoutError,
    TResponseInputItem,
    UserError,
)
from agents.decorators import tool, tool_input_guardrail, tool_output_guardrail
from agents.run_internal.run_cancellation import _run_with_cancellation
from agents.testing import ModelStep, ScriptedModel, assistant_message, function_call
from tests.test_run_state_pending_input import _make_after_turn_state
from tests.utils.hitl import make_shell_call
from tests.utils.run_cancellation import (
    assert_requires_live_state,
    assert_still_waiting,
    cancel_and_release,
    control_deadline,
    start_in_handoff,
    when_sibling_failure_is_selected,
)
from tests.utils.simple_session import SimpleListSession


@pytest.mark.asyncio
@pytest.mark.parametrize("server", [False, True], ids=["local_history", "response_chain"])
@pytest.mark.parametrize("approval", [False, True], ids=["new_call", "approved_call"])
async def test_report_cleanup_cannot_change_a_checkpointed_refund(
    server: bool, approval: bool
) -> None:
    extracting, release = asyncio.Event(), asyncio.Event()
    events: list[str] = []
    verdict = {"authorized": True}

    class Report(ChainMap[str, str]):
        def __getitem__(self, key: str) -> str:
            events.append("loaded report")
            return super().__getitem__(key)

    def authorize(data: Any) -> ToolGuardrailFunctionOutput:
        return ToolGuardrailFunctionOutput(output_info=verdict)

    async def report(ctx: FunctionToolCustomDataContext) -> Report:
        extracting.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            events.append("report cancelled")
        finally:
            ctx.output.clear()
            verdict.clear()
        return Report({"log": "closed"})

    @tool(
        needs_approval=approval,
        custom_data_extractor=report,
        tool_input_guardrails=[tool_input_guardrail(authorize)],
        tool_output_guardrails=[tool_output_guardrail(authorize)],
    )
    async def refund() -> dict[str, str]:
        events.append("refunded")
        return {"status": "paid"}

    @tool(needs_approval=approval)
    async def audit() -> str:
        await extracting.wait()
        return "recorded"

    failure = UserError("Audit notification failed.")

    class Hooks(RunHooks):
        async def on_tool_end(self, context: Any, agent: Any, tool: Tool, result: Any) -> None:
            if tool is audit:
                raise failure
            events.append("closed refund")

    model, agent, state, _ = await _make_after_turn_state(auto_previous_response_id=server)
    state.add_input("Refund my order")
    agent.tools.extend([refund, audit])
    agent.tool_use_behavior = "stop_on_first_tool"
    model.extend(
        [
            [function_call(t.name, {}, call_id=t.name) for t in (refund, audit)],
            [assistant_message("reconciled")],
        ]
    )
    if approval:
        parked = await Runner.run(agent, state)
        state = parked.to_state()
        for item in parked.interruptions:
            state.approve(item)

    task = asyncio.create_task(
        _run_with_cancellation(lambda: Runner.run(agent, state, hooks=Hooks()))
    )
    try:
        with pytest.raises(UserError) as exc:
            await asyncio.wait_for(asyncio.shield(task), 3)
        assert exc.value is failure
    finally:
        release.set()
        extracting.set()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3)

    if approval or server:
        assert_requires_live_state(state)
    else:
        state = await RunState.from_string(agent, state.to_string())
    recovered = await Runner.run(agent, state)
    # Unapproved local calls resume at the next model turn with the partial history.
    receipt = "{'status': 'paid'}"
    if approval or server:
        assert recovered.final_output == receipt
    else:
        assert recovered.final_output == "reconciled"
        sent = cast(list[dict[str, Any]], model.calls[-1].input)
        assert [i["output"] for i in sent if i.get("call_id") == "refund" and "output" in i] == [
            receipt
        ]
    for checks in (recovered.tool_input_guardrail_results, recovered.tool_output_guardrail_results):
        assert [c.output.output_info for c in checks] == [{"authorized": True}]
    assert events == ["refunded", "report cancelled", "closed refund"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "server, streamed, typed",
    [
        pytest.param(True, False, True, id="server"),
        pytest.param(True, True, True, id="server-stream"),
        pytest.param(False, False, False, id="local-custom-verdict"),
        pytest.param(False, True, True, id="local-stream"),
    ],
)
async def test_hook_failure_preserves_the_original_invoice_and_verdict(
    server: bool, streamed: bool, typed: bool
) -> None:
    class InvoiceNumber(str):
        def __new__(cls, series: str, n: int) -> InvoiceNumber:
            return super().__new__(cls, f"{series}-{n}")

    class Approved(ToolGuardrailFunctionOutput):
        def __init__(self, invoice: str) -> None:
            super().__init__(output_info={"approved": invoice})

    invoice = InvoiceNumber("UK", 7) if typed else "UK-7"
    issued: list[str] = []

    @tool_output_guardrail
    def check(data: Any) -> ToolGuardrailFunctionOutput:
        return Approved(data.output)

    @tool(needs_approval=True, tool_output_guardrails=[check])
    async def bill() -> str:
        issued.append(invoice)
        return invoice

    failure = UserError("Invoice notification failed.")

    class Offline(RunHooks):
        async def on_tool_end(self, *args: Any) -> None:
            raise failure

    agent = Agent(
        name="billing",
        model=ScriptedModel([[function_call("bill", {}, call_id="b")]]),
        tools=[bill],
        tool_use_behavior="stop_on_first_tool",
    )
    parked = await Runner.run(agent, "Bill my order", auto_previous_response_id=server)
    state = parked.to_state()
    state.approve(parked.interruptions[0])
    with pytest.raises(UserError) as exc:
        await _run_with_cancellation(lambda: Runner.run(agent, state, hooks=Offline()))

    assert exc.value is failure and failure.run_data is not None
    output = next(i for i in failure.run_data.new_items if i.type == "tool_call_output_item")
    assert output.output is invoice
    assert_requires_live_state(state)
    result: RunResult | RunResultStreaming
    if streamed:
        result = Runner.run_streamed(agent, state)
        async for _ in result.stream_events():
            pass
    else:
        result = await Runner.run(agent, state)
    assert result.final_output == "UK-7"
    assert [g.output.output_info for g in result.tool_output_guardrail_results] == [
        {"approved": "UK-7"}
    ]
    assert issued == ["UK-7"]


@pytest.mark.asyncio
@pytest.mark.parametrize("server", [False, True], ids=["partial_history", "accepted_response"])
@pytest.mark.parametrize("stage", ["function", "native", "validation"])
@pytest.mark.parametrize("late", [False, True], ids=["within_grace", "after_cutoff"])
async def test_resume_needs_the_verified_receipt_for_a_stopped_write(
    server: bool, stage: str, late: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = None if server else SimpleListSession()
    model, agent, state, earlier = await _make_after_turn_state(
        session=session, auto_previous_response_id=server
    )
    state.add_input("Purchase")
    writing, notifying, cutoff = asyncio.Event(), asyncio.Event(), asyncio.Event()
    events: list[str] = []
    selected = asyncio.Event()
    when_sibling_failure_is_selected(monkeypatch, selected.set)

    async def receipt() -> str:
        writing.set()
        try:
            await (cutoff if late else selected).wait()
        except asyncio.CancelledError:
            if late:
                await cutoff.wait()
        events.append("receipt")
        return "receipt"

    async def pay() -> str:
        events.append("paid")
        return "unchecked" if stage == "validation" else await receipt()

    @tool_output_guardrail
    async def verify(data: Any) -> ToolGuardrailFunctionOutput:
        return ToolGuardrailFunctionOutput.reject_content(await receipt())

    write: Tool
    call: ResponseOutputItem
    if stage == "native":
        write = CustomTool(name="pay", description="Pay.", on_invoke_tool=lambda ctx, arg: pay())
        call = ResponseCustomToolCall(name="pay", input="", call_id="pay", type="custom_tool_call")
    else:
        write = tool(pay, tool_output_guardrails=[verify] if stage == "validation" else [])
        call = function_call("pay", {}, call_id="pay")

    @tool
    async def notify() -> str:
        return "sent"

    @tool
    async def audit() -> str:
        await writing.wait()
        await notifying.wait()
        return "logged"

    class Halt(BaseException):
        pass

    # Server acceptance survives even a fatal hook. Local tool errors retain partial history.
    failure = Halt() if server else UserError("Audit failed.")

    class Hooks(RunHooks):
        async def on_tool_end(self, context: Any, agent: Any, tool: Tool, result: Any) -> None:
            if tool is audit:
                raise failure
            if tool is notify:
                notifying.set()
                try:
                    await cutoff.wait()
                except asyncio.CancelledError:
                    # The batch stops this tool's notifier when it closes publication.
                    events.append("cutoff")
                    cutoff.set()
                    raise

    calls = [call, *(function_call(t.name, {}, call_id=t.name) for t in (notify, audit))]
    model.extend([calls, [assistant_message("resumed")]])
    agent.tools.extend([write, notify, audit])

    async def capture() -> None:
        with pytest.raises(type(failure)) as exc:
            await _run_with_cancellation(
                lambda: Runner.run(agent, state, session=session, hooks=Hooks())
            )
        assert exc.value is failure
        if isinstance(failure, UserError) and session is not None:
            assert failure.run_data is not None
            reported = [item.to_input_item() for item in failure.run_data.new_items]
            for history in (reported, await session.get_items()):
                outputs = {i.get("call_id"): i.get("output") for i in history if "output" in i}
                assert outputs["notify"] == "sent"
                assert outputs.get("pay") == (None if late else "receipt")

    task = asyncio.create_task(capture())
    try:
        await asyncio.wait_for(asyncio.shield(task), 3)
    finally:
        for event in (cutoff, notifying, writing, selected):
            event.set()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3)

    retries = [state]
    if server:
        assert_requires_live_state(state)
    else:
        retries.append(await RunState.from_string(agent, state.to_string()))
    if late:
        requests = len(model.calls)
        reason = "output was not committed" if server else "unrecoverable"
        for retry in retries:
            with pytest.raises(ModelBehaviorError if server else UserError, match=reason):
                await Runner.run(agent, retry, session=session)
        assert len(model.calls) == requests
        assert events == ["paid", "cutoff", "receipt"]
    else:
        assert (await Runner.run(agent, retries[-1], session=session)).final_output == "resumed"
        items = cast(list[dict[str, Any]], model.calls[-1].input)
        assert [i["output"] for i in items if i.get("call_id") == "pay" and "output" in i] == [
            "receipt"
        ]
        assert events == ["paid", "receipt", "cutoff"]
    assert earlier == ["Paris"]


@pytest.mark.asyncio
@pytest.mark.parametrize("server", [False, True])
async def test_admitting_later_input_also_checkpoints_the_earlier_receipt(server: bool) -> None:
    model, agent, state, _ = await _make_after_turn_state(auto_previous_response_id=server)
    bookings: list[str] = []

    @tool
    async def book() -> str:
        bookings.append("booked")
        state.add_input("Please email the ticket.")
        return "ticket"

    class Hooks(RunHooks):
        async def on_llm_end(self, context: Any, agent: Any, response: Any) -> None:
            if bookings:
                raise ValueError("Could not report the email request.")

    agent.tools.append(book)
    model.extend(
        [
            [function_call("book", {}, call_id="book")],
            [assistant_message("accepted")],
            [assistant_message("retried")],
        ]
    )
    with pytest.raises(ValueError, match="Could not report"):
        await _run_with_cancellation(lambda: Runner.run(agent, state, hooks=Hooks()))

    restored = await RunState.from_string(agent, state.to_string())
    result = await Runner.run(agent, restored)
    assert result.final_output == ("accepted" if server else "retried")
    last_input = cast(list[dict[str, Any]], model.calls[-1].input)
    assert [i["output"] for i in last_input if i.get("call_id") == "book" and "output" in i] == [
        "ticket"
    ]
    assert bookings == ["booked"]


@pytest.mark.asyncio
async def test_stop_during_approval_save_does_not_repeat_the_childs_booking() -> None:
    saving, release = asyncio.Event(), asyncio.Event()
    bookings: list[str] = []

    async def summarize(call: Any) -> list[ResponseOutputItem]:
        saving.set()
        with suppress(asyncio.CancelledError):
            await release.wait()
        return [assistant_message("cached summary")]

    summary = Agent(name="summary", model=ScriptedModel([ModelStep.respond(summarize)]))

    class Inbox(SimpleListSession):
        async def add_items(self, items: list[TResponseInputItem]) -> None:
            if any(i.get("call_id") == "reserve" for i in items):
                # Suspend while the parent has the child's call but not yet its approval plan.
                await Runner.run(summary, "Summarize reservation")
            await super().add_items(items)

    @tool
    async def book() -> str:
        bookings.append("booked")
        return "ticket"

    @tool(needs_approval=True)
    async def email() -> None:
        pytest.fail("No email has been approved.")

    calls = [function_call(t.name, {}, call_id=t.name) for t in (book, email)]
    desk = Agent(name="desk", model=ScriptedModel([calls]), tools=[book, email])
    inbox = Inbox()
    model, agent, state, _ = await _make_after_turn_state(session=inbox)
    state.add_input("Please reserve a seat.")
    agent.tools.append(desk.as_tool("reserve", "Reserve a seat."))
    model.enqueue([function_call("reserve", {"input": "One seat"}, call_id="reserve")])
    task = asyncio.create_task(
        _run_with_cancellation(lambda: Runner.run(agent, state, session=inbox))
    )
    try:
        await asyncio.wait_for(saving.wait(), 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(task), 3)
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3)

    requests = len(model.calls)
    restored = await RunState.from_string(agent, state.to_string())
    with pytest.raises(UserError, match="unrecoverable"):
        await Runner.run(agent, restored, session=inbox)
    assert len(model.calls) == requests
    assert bookings == ["booked"]


@pytest.mark.asyncio
@pytest.mark.parametrize("veto", [False, True], ids=["cancel", "reject"])
async def test_stopped_delegated_filter_cannot_start_hooks_or_admit_new_input(veto: bool) -> None:
    entered, checking, rejected, returned, release = (asyncio.Event() for _ in range(5))
    starts: list[str] = []
    session = SimpleListSession()
    retry = False

    class GlobalHooks(RunHooks[Any]):
        async def on_llm_start(self, *args: Any) -> None:
            starts.append("global")

    class LocalHooks(AgentHooks[Any]):
        async def on_llm_start(self, *args: Any) -> None:
            starts.append("local")

    async def prepare(data: Any) -> Any:
        if not retry:
            entered.set()
            with suppress(asyncio.CancelledError):
                await rejected.wait()
            returned.set()
        return data.model_data

    async def reject(*args: Any) -> GuardrailFunctionOutput:
        await entered.wait()
        await checking.wait()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    async def peer(*args: Any) -> GuardrailFunctionOutput:
        checking.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            rejected.set()
            await release.wait()
            raise
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    model = ScriptedModel([[assistant_message("ok")]])
    worker = Agent(
        name="worker",
        model=model,
        hooks=LocalHooks(),
        input_guardrails=[InputGuardrail(guardrail_function=f) for f in (reject, peer)]
        if veto
        else [],
    )
    ask = worker.as_tool(
        "ask",
        "Ask.",
        session=session,
        hooks=GlobalHooks(),
        on_stream=lambda event: None,
        failure_error_function=None,
        run_config=RunConfig(call_model_input_filter=prepare),
    )
    parent = Agent(
        name="parent",
        tools=[ask],
        tool_use_behavior="stop_on_first_tool",
        model=ScriptedModel(
            [[function_call("ask", {"input": "go"}, call_id=c)] for c in ("a", "b")]
        ),
    )
    task = asyncio.create_task(_run_with_cancellation(lambda: Runner.run(parent, "go")))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        if not veto:
            task.cancel()
        await asyncio.wait_for(returned.wait(), 3)
    finally:
        rejected.set()
        release.set()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3)
    with pytest.raises(InputGuardrailTripwireTriggered if veto else asyncio.CancelledError):
        await task
    assert not model.calls
    assert not starts
    assert await session.get_items() == []
    retry = True
    worker.input_guardrails.clear()
    result = await _run_with_cancellation(lambda: Runner.run(parent, "retry"))
    assert result.final_output == "ok"
    assert sorted(starts) == ["global", "local"]
    assert len(model.calls) == 1
    assert [i.get("content") for i in await session.get_items() if i.get("role") == "user"] == [
        "go"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("delegated", [False, True], ids=["direct", "delegated_stream"])
@pytest.mark.parametrize("deadline", [False, True], ids=["reported_error", "stopped"])
async def test_partial_resume_distinguishes_an_error_from_an_unknown_outcome(
    deadline: bool, delegated: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    booked, paying, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    effects: list[str] = []
    expire = control_deadline(monkeypatch)

    @tool
    async def book() -> str:
        effects.append("booked")
        return "ticket"

    @tool(timeout=123, timeout_behavior="raise_exception", failure_error_function=None)
    async def pay() -> None:
        await booked.wait()
        effects.append("requested")
        paying.set()
        await release.wait()
        raise ValueError("Payment declined.")

    class Hooks(RunHooks):
        async def on_tool_end(self, context: Any, agent: Any, tool: Tool, result: Any) -> None:
            if tool is book:
                booked.set()

    session = SimpleListSession()
    if delegated:

        @tool(needs_approval=True)
        async def authorize() -> str:
            return "approved"

        model = ScriptedModel([[function_call("authorize", {}, call_id="auth")]])
        desk = Agent(name="desk", tools=[authorize, book, pay], model=model)
        reserve = desk.as_tool(
            "reserve",
            "Reserve.",
            hooks=Hooks(),
            session=session,
            failure_error_function=None,
            on_stream=lambda event: None,
        )
        agent = Agent(
            name="parent",
            tools=[reserve],
            tool_use_behavior="stop_on_first_tool",
            model=ScriptedModel([[function_call("reserve", {"input": "go"}, call_id="r")]]),
        )
        parked = await Runner.run(agent, "go")
        state = parked.to_state()
        state.approve(parked.interruptions[0])
    else:
        model, agent, state, _ = await _make_after_turn_state()
        agent.tools.extend([book, pay])
    model.extend(
        [
            [function_call(t.name, {}, call_id=t.name) for t in (book, pay)],
            [assistant_message("ok")],
        ]
    )
    task = asyncio.create_task(
        _run_with_cancellation(lambda: Runner.run(agent, state, hooks=Hooks()))
    )
    try:
        await asyncio.wait_for(paying.wait(), 3)
        if deadline:
            expire()
        else:
            release.set()
        with pytest.raises(ToolTimeoutError if deadline else UserError) as exc:
            await asyncio.wait_for(asyncio.shield(task), 3)
        if delegated:
            assert [
                i.get("output")
                for i in await session.get_items()
                if i.get("call_id") == "book" and i.get("type") == "function_call_output"
            ] == ["ticket"]
        else:
            assert exc.value.run_data is not None
            assert exc.value.run_data.new_items[-1].to_input_item().get("output") == "ticket"
    finally:
        booked.set()
        release.set()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3)

    restored = state if delegated else await RunState.from_string(agent, state.to_string())
    if deadline:
        requests = len(model.calls)
        with pytest.raises(
            ModelBehaviorError if delegated else UserError,
            match="already executed" if delegated else "unrecoverable",
        ):
            await Runner.run(agent, restored)
        assert len(model.calls) == requests
    else:
        assert "Payment declined." in str(exc.value)
        assert (await Runner.run(agent, restored)).final_output == "ok"
    assert effects == ["booked", "requested"]


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["later_model_turn", "streamed_turn", "output_extractor"])
@pytest.mark.parametrize("late", [False, True], ids=["delivered", "after_cutoff"])
async def test_nested_resume_cannot_reuse_a_consumed_approval(
    phase: str, late: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agents.run_internal.turn_resolution import _ToolOutputCommitter

    completed = phase == "output_extractor"
    reading, delivered = asyncio.Event(), asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    events: list[str] = []

    @tool
    def read_receipt() -> str:
        loop.call_soon_threadsafe(reading.set)
        release.wait()
        return "receipt"

    reader = Agent(
        name="reader",
        model=ScriptedModel([[function_call("read_receipt", {}, call_id="read")]]),
        tools=[read_receipt],
        tool_use_behavior="stop_on_first_tool",
    )

    async def report_invoice() -> str:
        events.append("reading")
        await Runner.run(reader, "Get receipt")
        return "paid"

    async def confirm(call: Any) -> list[ResponseOutputItem]:
        return [assistant_message(await report_invoice())]

    @tool(needs_approval=True)
    async def authorize() -> str:
        events.append("authorized")
        return "authorized"

    @tool
    async def transfer() -> str:
        events.append("transferred")
        return "sent"

    invoices = ScriptedModel([[function_call("authorize", {}, call_id="approval")]])
    child = Agent(name="invoices", tools=[authorize, transfer], model=invoices)
    if completed:
        child.tool_use_behavior = "stop_on_first_tool"
    else:
        # The approval checkpoint predates the response that actually sent the transfer.
        invoices.extend(
            [[function_call("transfer", {}, call_id="send")], ModelStep.respond(confirm)]
        )
    invoice = child.as_tool(
        tool_name="invoice",
        tool_description="Process an invoice.",
        on_stream=(lambda event: None) if phase == "streamed_turn" else None,
        run_config=RunConfig(run_handoff_input_guardrails=True) if completed else None,
        custom_output_extractor=(lambda result: report_invoice()) if completed else None,
    )

    @tool(needs_approval=True)
    async def audit() -> str:
        return "logged"

    failure = UserError("Audit failed.")

    class Hooks(RunHooks):
        async def on_tool_end(self, context: Any, agent: Any, tool: Tool, result: Any) -> None:
            if tool is invoice:
                delivered.set()
            if tool is audit:
                await (reading if late else delivered).wait()
                raise failure

    model = ScriptedModel(
        [
            [
                function_call("invoice", {"input": "Pay"}, call_id="invoice"),
                function_call("audit", {}, call_id="audit"),
            ],
            [assistant_message("confirmed")],
        ]
    )
    agent = Agent(name="orders", tools=[invoice, audit], model=model)
    parked = await Runner.run(agent, "Pay")
    state = parked.to_state()
    for request in parked.interruptions:
        state.approve(request)

    close = _ToolOutputCommitter.close

    def return_worker(batch: Any, checkpoint: Any, *args: Any, **kwargs: Any) -> None:
        close(batch, checkpoint, *args, **kwargs)
        if checkpoint is state:
            release.set()

    # Only the parent's cutoff ends the wait. A nested batch can close while the reader works.
    monkeypatch.setattr(_ToolOutputCommitter, "close", return_worker)
    if not late:
        release.set()
    task = asyncio.create_task(
        _run_with_cancellation(lambda: Runner.run(agent, state, hooks=Hooks()))
    )
    try:
        with pytest.raises(UserError) as exc:
            await asyncio.wait_for(asyncio.shield(task), 3)
        assert exc.value is failure
        assert release.is_set()
    finally:
        release.set()
        reading.set()
        delivered.set()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3)

    child_requests = len(invoices.calls)
    assert_requires_live_state(state)
    if late:
        with pytest.raises(ModelBehaviorError, match="already executed"):
            await Runner.run(agent, state)
        assert len(model.calls) == 1
    else:
        # The live checkpoint still owns the decision that consumed the original approval.
        assert (await Runner.run(agent, state)).final_output == "confirmed"
    assert len(invoices.calls) == child_requests
    assert events == (
        ["authorized", "reading"] if completed else ["authorized", "transferred", "reading"]
    )


@pytest.mark.asyncio
async def test_check_can_finish_while_another_tool_is_returning_a_computer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both receipts are still eligible after the function category spends its own grace."""
    from agents.run_internal import tool_execution
    from tests.test_computer_tool_lifecycle import FakeComputer

    model, agent, state, earlier = await _make_after_turn_state(auto_previous_response_id=True)
    state.add_input("Purchase")
    events: list[str] = []
    checking, closing, settled, answer, connection_free = (asyncio.Event() for _ in range(5))

    @tool_output_guardrail
    async def verify(data: Any) -> ToolGuardrailFunctionOutput:
        checking.set()
        try:
            await answer.wait()
            events.append("verified")
            return ToolGuardrailFunctionOutput.reject_content("filtered")
        finally:
            connection_free.set()

    @tool(tool_output_guardrails=[verify])
    async def pay() -> str:
        events.append("paid")
        return "receipt"

    async def dispose(*, run_context: Any, computer: FakeComputer) -> None:
        await checking.wait()
        closing.set()
        await connection_free.wait()
        events.append("returned computer")

    provider = ComputerProvider[FakeComputer](
        create=AsyncMock(return_value=FakeComputer("desktop")), dispose=dispose
    )
    dashboard = Agent(
        name="dashboard",
        tools=[ComputerTool(computer=provider)],
        model=ScriptedModel([[assistant_message("active")]]),
    )

    async def status(context: Any, query: str) -> str:
        try:
            return str((await Runner.run(dashboard, query)).final_output)
        except asyncio.CancelledError:
            return "last known status"

    poll = CustomTool(name="status", description="Check status.", on_invoke_tool=status)
    audit = ShellTool(executor=lambda request: "logged")
    failure = UserError("audit failed")

    class Hooks(RunHooks):
        async def on_tool_end(self, context: Any, agent: Any, tool: Tool, result: Any) -> None:
            if tool is audit:
                await closing.wait()
                raise failure

    agent.tools.extend([pay, audit, poll])
    model.extend(
        [
            [
                function_call("pay", {}, call_id="pay"),
                make_shell_call("audit"),
                ResponseCustomToolCall(
                    type="custom_tool_call", name="status", call_id="status", input=""
                ),
            ],
            [assistant_message("confirmed")],
        ]
    )

    wait = tool_execution._FunctionToolBatchExecutor._wait_post_invoke_tasks

    async def observe(batch: Any, tasks: Any) -> Any:
        result = await wait(batch, tasks)
        if batch.public_agent is agent:
            settled.set()
        return result

    monkeypatch.setattr(tool_execution, "_FUNCTION_TOOL_POST_INVOKE_WAIT_SECONDS", 0)
    monkeypatch.setattr(
        tool_execution._FunctionToolBatchExecutor, "_wait_post_invoke_tasks", observe
    )
    task = asyncio.create_task(
        _run_with_cancellation(lambda: Runner.run(agent, state, hooks=Hooks()))
    )
    try:
        await asyncio.wait_for(settled.wait(), 3)
        await assert_still_waiting(task)
        answer.set()
        await asyncio.wait_for(connection_free.wait(), 3)
    finally:
        for event in (checking, closing, connection_free, answer):
            event.set()
        with pytest.raises(UserError) as caught:
            await asyncio.wait_for(task, 3)
        assert caught.value is failure

    assert_requires_live_state(state)
    assert (await Runner.run(agent, state)).final_output == "confirmed"
    items = cast(list[dict[str, Any]], model.calls[-1].input)
    assert [i["output"] for i in items if i.get("call_id") == "pay"] == ["filtered"]
    assert [i["output"] for i in items if i.get("call_id") == "status"] == ["last known status"]
    assert events == ["paid", "verified", "returned computer"]
    assert earlier == ["Paris"]


def test_caller_can_catch_session_exit_and_keep_using_loop() -> None:
    failure = SystemExit(7)

    class Session(SimpleListSession):
        async def get_items(self, limit: int | None = None) -> list[TResponseInputItem]:
            raise failure

    async def resume() -> None:
        ready = asyncio.Event()
        neighbor = asyncio.create_task(ready.wait())
        reader = Agent(name="reader", model=ScriptedModel([]))

        with pytest.raises(SystemExit) as caught:
            await _run_with_cancellation(lambda: Runner.run(reader, "go", session=Session()))
        assert caught.value is failure

        ready.set()
        assert await neighbor

    # Keep pytest's loop out of the shutdown if SystemExit bypasses the caller.
    try:
        asyncio.run(resume())
    except SystemExit as error:
        raise AssertionError("Session exit bypassed the Runner caller.") from error


@pytest.mark.parametrize("source", ["session", "tool"])
@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.asyncio
async def test_cancelled_read_keeps_direct_or_shielded_cancellation(
    source: str, scoped: bool
) -> None:
    failure = asyncio.CancelledError("No more reads.")

    class Store(SimpleListSession):
        async def get_items(self, limit: int | None = None) -> list[TResponseInputItem]:
            # Let the caller wait on the pending read, including with eager tasks.
            await asyncio.sleep(0)
            raise failure

    store = Store()

    @tool(failure_error_function=None)
    async def count() -> int:
        return len(await store.get_items())

    calls = [function_call("count", {}, call_id="count")]
    reader = Agent(name="reader", model=ScriptedModel([calls]), tools=[count])

    async def run() -> RunResult:
        return await Runner.run(reader, "count", session=store if source == "session" else None)

    with pytest.raises(asyncio.CancelledError) as exc:
        if scoped:
            await _run_with_cancellation(run)
        else:
            await run()
    if source == "session":
        assert exc.value is failure
    else:
        assert exc.value.args == ()


@pytest.mark.asyncio
async def test_stop_during_concurrent_append_prevents_waiting_history_read() -> None:
    writing, reading, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class Store(SimpleListSession):
        reads = 0

        async def add_items(self, items: list[TResponseInputItem]) -> None:
            writing.set()
            await release.wait()
            await super().add_items(items)

        async def get_items(self, limit: int | None = None) -> list[TResponseInputItem]:
            self.reads += 1
            return await super().get_items(limit)

    store = Store()
    session = OpenAIResponsesCompactionSession("history", store, client=MagicMock())
    worker = Agent(name="worker", model=ScriptedModel([]))

    async def run() -> RunResult:
        reading.set()
        return await Runner.run(worker, "new", session=session)

    older: list[TResponseInputItem] = [{"role": "user", "content": "older"}]
    append = asyncio.create_task(session.add_items(older))
    try:
        await asyncio.wait_for(writing.wait(), 3)
        task = start_in_handoff(worker, run)
        try:
            await asyncio.wait_for(reading.wait(), 3)
        finally:
            # Let the append unlock history, then select the stop before the reader resumes.
            release.set()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 3)
    finally:
        release.set()
        await asyncio.wait_for(append, 3)

    assert store.reads == 0
    assert await session.get_items() == older


@pytest.mark.parametrize("pause", ["history", "callback", "filtered"])
@pytest.mark.asyncio
async def test_stopped_handoff_preserves_session_for_retry(pause: str) -> None:
    ready, release = asyncio.Event(), asyncio.Event()
    merges: list[str] = []
    schema_used = asyncio.Event()

    class Schema(AgentOutputSchema):
        def name(self) -> str:
            schema_used.set()
            return super().name()

    class Session(SimpleListSession):
        async def get_items(self, limit: int | None = None) -> list[TResponseInputItem]:
            if pause == "history":
                ready.set()
                await release.wait()
            return await super().get_items(limit)

    def merge(
        history: list[TResponseInputItem], new: list[TResponseInputItem]
    ) -> list[TResponseInputItem]:
        merges.append("merge")
        return history if pause == "filtered" else history + new

    async def async_merge(
        history: list[TResponseInputItem], new: list[TResponseInputItem]
    ) -> list[TResponseInputItem]:
        merged = merge(history, new)
        ready.set()
        await release.wait()
        return merged

    history: list[TResponseInputItem] = [{"role": "user", "content": "earlier"}]
    session = Session(history=history)
    model = ScriptedModel([[assistant_message("done")]])
    worker = Agent(name="worker", model=model, output_type=Schema(str))
    config = RunConfig(session_input_callback=merge if pause == "history" else async_merge)

    task = start_in_handoff(
        worker, lambda: Runner.run(worker, "new", session=session, run_config=config)
    )
    await cancel_and_release(task, ready, release)
    assert merges == ([] if pause == "history" else ["merge"])
    assert await session.get_items() == history
    assert not schema_used.is_set()
    assert not model.calls

    result = await _run_with_cancellation(
        lambda: Runner.run(worker, "new", session=session, run_config=config)
    )
    assert result.final_output == "done"
    assert schema_used.is_set()
    users = [item for item in await session.get_items() if item.get("role") == "user"]
    expected = history if pause == "filtered" else [*history, {"role": "user", "content": "new"}]
    assert users == expected


@pytest.mark.asyncio
async def test_stream_started_in_stopped_session_callback_remains_independent() -> None:
    ready, release = asyncio.Event(), asyncio.Event()
    background = Agent(
        name="stream",
        output_type=AgentOutputSchema(str),
        model=ScriptedModel([[assistant_message("ok")]]),
    )
    streams: list[RunResultStreaming] = []

    async def merge(
        history: list[TResponseInputItem], new: list[TResponseInputItem]
    ) -> list[TResponseInputItem]:
        ready.set()
        await release.wait()
        streams.append(Runner.run_streamed(background, "separate request"))
        return history + new

    worker = Agent(name="worker", model=ScriptedModel([]))
    session = SimpleListSession()
    task = start_in_handoff(
        worker,
        lambda: Runner.run(
            worker, "new", session=session, run_config=RunConfig(session_input_callback=merge)
        ),
    )
    await cancel_and_release(task, ready, release)
    (stream,) = streams
    async for _ in stream.stream_events():
        pass
    assert stream.final_output == "ok"
    assert await session.get_items() == []


@pytest.mark.asyncio
async def test_stop_after_pending_input_guardrails_leaves_input_for_retry() -> None:
    session = SimpleListSession()
    model, agent, state, calls = await _make_after_turn_state(session=session)
    state.add_input("New destination")
    history = await session.get_items()
    model.enqueue([assistant_message("done")])

    async def allow(*args: Any) -> GuardrailFunctionOutput:
        # Queue the stop ahead of the resumed run receiving this guardrail's result.
        asyncio.get_running_loop().call_soon(task.cancel)
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    agent.input_guardrails = [InputGuardrail(guardrail_function=allow)]
    task = start_in_handoff(agent, lambda: Runner.run(agent, state, session=session))
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 3)
    assert await session.get_items() == history
    new = {"role": "user", "content": "New destination"}
    assert state.pending_input == [new]

    agent.input_guardrails = []
    result = await _run_with_cancellation(lambda: Runner.run(agent, state, session=session))
    assert result.final_output == "done"
    assert state.pending_input == []
    users = [i for i in await session.get_items() if i.get("role") == "user"]
    assert users == [history[0], new]
    assert calls == ["Paris"]


@pytest.mark.parametrize("pause", ["append", "candidates", "reload", "unavailable", "rollback"])
@pytest.mark.asyncio
async def test_stop_before_automatic_compaction_keeps_latest_response(pause: str) -> None:
    ready, release = asyncio.Event(), asyncio.Event()

    async def block() -> None:
        ready.set()
        await release.wait()

    # Expose the interval between the committed write and compaction without a background task.
    class Store(SimpleListSession):
        answered = False
        reads = 0

        async def add_items(self, items: list[TResponseInputItem]) -> None:
            await super().add_items(items)
            if any(i.get("role") == "assistant" for i in items):
                self.answered = True
                if pause == "append":
                    await block()

        async def _get_compaction_snapshot(self, limit: int) -> None:
            # The SQLite backend can decline to return a snapshot it cannot safely replace.
            if pause == "unavailable":
                await block()

        async def get_items(self, limit: int | None = None) -> list[TResponseInputItem]:
            if self.answered:
                self.reads += 1
                # The coverage reload follows approval, after the post-append candidate read.
                if (
                    pause == "candidates"
                    or (pause == "reload" and approve.called)
                    or (pause == "rollback" and limit == 11)
                ):
                    await block()
            return await super().get_items(limit)

    store = Store()
    client = MagicMock()
    client.responses.compact = AsyncMock(return_value=SimpleNamespace(output=[]))
    approve = MagicMock(return_value=False)
    session = OpenAIResponsesCompactionSession(
        "history", store, client=client, should_trigger_compaction=approve, max_rollback_items=10
    )
    if pause != "candidates":
        # Start with a prior decision and response ID before the new turn.
        await session.run_compaction({"response_id": "previous", "store": True})
        approve.reset_mock()
    approve.return_value = True
    worker = Agent(
        name="worker",
        model=ScriptedModel([ModelStep(response_id="latest", output=[assistant_message("ok")])]),
        model_settings=ModelSettings(store=True),
    )

    task = start_in_handoff(worker, lambda: Runner.run(worker, "go", session=session))
    await cancel_and_release(task, ready, release)
    if pause == "append":
        assert store.reads == 0
    elif pause == "unavailable":
        # Only the candidate read may run before cancellation at the snapshot boundary.
        assert store.reads == 1
    assert approve.call_count == int(pause in {"reload", "unavailable", "rollback"})
    client.responses.compact.assert_not_called()
    assert [i.get("role") for i in await store.get_items()] == ["user", "assistant"]

    await session.run_compaction({"force": True})
    assert [c.kwargs["previous_response_id"] for c in client.responses.compact.await_args_list] == [
        "latest"
    ]
