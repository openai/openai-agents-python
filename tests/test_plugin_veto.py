from __future__ import annotations

import asyncio
import sys
import traceback
from concurrent.futures import Future
from dataclasses import dataclass, field
from typing import Any, Literal

import pytest
from anyio.from_thread import start_blocking_portal
from openai.types.responses import ResponseCustomToolCall
from pydantic import BaseModel

from agents import (
    Agent,
    AgentHookContext,
    AgentHooks,
    CustomTool,
    GuardrailFunctionOutput,
    Handoff,
    RunConfig,
    RunContextWrapper,
    RunHooks,
    Runner,
    RunResult,
    RunResultStreaming,
    handoff,
)
from agents.decorators import input_guardrail, output_guardrail, tool
from agents.items import TResponseOutputItem
from agents.plugins import (
    Plugin,
    PluginContext,
    PluginDecision,
    PluginDeniedError,
    PluginError,
    PluginEvent,
    PluginHandoff,
    VetoDecision,
)
from agents.run_internal.plugin_scope import dispatch_origin
from agents.testing import ModelCall, ModelStep, ScriptedModel, assistant_message, function_call
from agents.tool_context import ToolContext

from .test_responses import get_refusal_message
from .utils.hitl import consume_stream


async def _finish(agent: Agent, streamed: bool, **options: Any) -> RunResult | RunResultStreaming:
    request = "Prepare the report"
    if streamed:
        result = Runner.run_streamed(agent, request, **options)
        await consume_stream(result)
        return result
    return await Runner.run(agent, request, **options)


@dataclass
class Order:
    on_hold: bool = True
    sent: list[object] = field(default_factory=list)
    completed: list[object] = field(default_factory=list)


class Mailer(AgentHooks[Order]):
    async def on_end(self, context: AgentHookContext[Order], agent: Agent, output: object) -> None:
        context.context.sent.append(output)


class Bookkeeper(RunHooks[Order]):
    async def on_agent_end(
        self, context: AgentHookContext[Order], agent: Agent, output: object
    ) -> None:
        context.context.completed.append(output)


@pytest.mark.parametrize("on_hold", [False, True], ids=["printer-outage", "held-before-outage"])
@pytest.mark.parametrize("remote", [False, True], ids=["local-desk", "concurrent-review"])
async def test_reprint_fee_requires_an_outage_on_a_released_order(
    on_hold: bool, remote: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    fees: list[int] = []
    reviewing: Future[None] = Future()
    decision_ready: Future[None] = Future()
    report = '{"input":"Print the report."}'
    outage = "Could not close the printer."

    async def release(ctx: PluginContext[Order], output: object) -> VetoDecision:
        reviewing.set_result(None)
        await asyncio.wait_for(asyncio.wrap_future(decision_ready), 5)
        return PluginDecision.DENY if ctx.context.on_hold else None

    desk = Agent[Order](
        name="Desk",
        plugins=[Plugin(name="shop.print_review", version="1", before_output=release)],
        model=ScriptedModel([[assistant_message("Report ready for collection.")]]),
    ).as_tool("desk", "Prepare a report.")

    async def print_report(ctx: ToolContext[Order], text: str) -> None:
        decision_ready.set_result(None)
        try:
            await desk.on_invoke_tool(ctx, report)
        finally:
            raise ConnectionError(outage)

    async def send_to_print_room(ctx: ToolContext[Order], text: str) -> None:
        job = print_room.start_task_soon(desk.on_invoke_tool, ctx, report)
        await asyncio.wait_for(asyncio.wrap_future(reviewing), 5)
        ticket = dispatch_origin(ctx)
        assert ticket is not None
        close = ticket.close

        # Schedule the desk's decision just before the shop retires this ticket.
        def settle() -> None:
            decision_ready.set_result(None)
            failure = job.exception(timeout=5)
            if on_hold:
                assert isinstance(failure, PluginDeniedError)
            else:
                assert failure is None
            close()

        monkeypatch.setattr(ticket, "close", settle)
        raise ConnectionError(outage)

    @tool
    def post() -> str:
        fees.append(6)
        return "Courier booked."

    def arrange_delivery(call: ModelCall) -> list[TResponseOutputItem]:
        assert call.input[-1]["output"] == outage
        return [function_call("post", {}, call_id="delivery")]

    request = ResponseCustomToolCall(
        type="custom_tool_call", name="printer", call_id="print", input="Print this report"
    )
    model = ScriptedModel([[request], ModelStep.respond(arrange_delivery)])
    printer = CustomTool(
        "printer", "Print a report.", send_to_print_room if remote else print_report
    )
    shop = Agent[Order](
        name="Shop",
        tools=[printer, post],
        model=model,
        tool_use_behavior={"stop_at_tool_names": ["post"]},
        hooks=Mailer(),
    )
    order = Order(on_hold=on_hold)
    with start_blocking_portal() as print_room:
        checkout = Runner.run(shop, "Post my report if the printer is down.", context=order)
        if on_hold:
            with pytest.raises(PluginDeniedError, match=r"shop\.print_review 1 .*before_output"):
                await checkout
            assert not fees and not order.sent
            assert len(model.calls) == 1
        else:
            await checkout
            assert fees == [6]
            assert order.sent == ["Courier booked."]
        assert reviewing.result(timeout=0) is None


@pytest.mark.parametrize("streamed", [False, True])
async def test_veto_precedes_transfer_and_supplier_error_handler(streamed: bool) -> None:
    transfers: list[Order] = []
    failures: list[Exception] = []
    destinations: list[str] = []

    @input_guardrail
    def guard(ctx: RunContextWrapper[Order], agent: Agent, request: Any) -> GuardrailFunctionOutput:
        destinations.append(agent.name)
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    dest_model = ScriptedModel([[assistant_message("Received")]])
    dest = Agent[Order](name="Local finance", model=dest_model, input_guardrails=[guard])

    async def transfer(ctx: RunContextWrapper[Order], args: str) -> Agent[Order]:
        transfers.append(ctx.context)
        return dest

    def recover(ctx: RunContextWrapper[Any], error: Exception) -> str:
        failures.append(error)
        return "Try again."

    seen: list[tuple[str, str, str]] = []

    def check(ctx: PluginContext[Order], selected: PluginHandoff) -> VetoDecision:
        seen.append((ctx.agent_name, selected.tool_name, selected.agent_name))
        return PluginDecision.DENY if ctx.context.on_hold else None

    route = Handoff(
        agent_name="Finance",
        tool_name="refer",
        tool_description="Select a regional finance team",
        input_json_schema={"type": "object", "properties": {}, "additionalProperties": False},
        on_invoke_handoff=transfer,
        failure_error_function=recover,
    )
    supplier = Agent[Order](
        name="Shop",
        handoffs=[route],
        model=ScriptedModel([[function_call("refer", {}, call_id=i)] for i in ("a", "b")]),
    )
    events: list[PluginEvent] = []
    config = RunConfig(
        plugins=[Plugin(name="routing", version="1", before_handoff=check)],
        run_handoff_input_guardrails=True,
        on_plugin_event=events.append,
    )

    with pytest.raises(PluginDeniedError, match="routing.*before_handoff"):
        await _finish(supplier, streamed, context=Order(), run_config=config)
    assert not transfers and not dest_model.calls and not failures and not destinations

    released = Order(on_hold=False)
    result = await _finish(supplier, streamed, context=released, run_config=config)
    assert result.final_output == "Received"
    assert transfers == [released] and len(dest_model.calls) == 1 and not failures
    assert seen == [("Shop", "refer", "Finance"), ("Shop", "refer", "Finance")]
    assert destinations == ["Local finance"]
    assert [(e.plugin_name, e.plugin_version, e.hook, e.turn, e.action) for e in events] == [
        ("routing", "1", "before_handoff", 1, "denied"),
        ("routing", "1", "before_handoff", 1, "started"),
    ]


class Report(BaseModel):
    recipients: list[str]


async def test_only_the_audited_preview_can_enter_the_reports_desk() -> None:
    postage: list[str] = []

    def buy_postage(ctx: RunContextWrapper[None], report: Report) -> None:
        postage.extend(report.recipients)

    reports = Agent[None](
        name="Reports",
        model=ScriptedModel([[assistant_message("Preview")], [assistant_message("Mailed")]]),
    )
    preview = handoff(reports, tool_name_override="preview")
    printer = Agent[None](
        name="Printer",
        handoffs=[preview],
        model=ScriptedModel([[function_call("preview", {}, call_id="free")]]),
    )
    mail = handoff(reports, tool_name_override="preview", input_type=Report, on_handoff=buy_postage)
    post_office = Agent[None](
        name="Post Office",
        handoffs=[mail],
        model=ScriptedModel(
            [
                [function_call("preview", {"recipients": ["Mailbox 7"]}, call_id=i)]
                for i in ("blocked", "sent")
            ]
        ),
    )

    def preview_only(ctx: PluginContext[None], route: PluginHandoff) -> VetoDecision:
        return None if route.matches(preview) else PluginDecision.DENY

    config = RunConfig(
        plugins=[Plugin(name="preview_only", version="1", before_handoff=preview_only)]
    )
    free = await Runner.run(printer, "Show me a draft.", run_config=config)
    assert free.final_output == "Preview"
    with pytest.raises(PluginDeniedError):
        await Runner.run(post_office, "Mail me a draft.", run_config=config)
    assert postage == []

    paid = await Runner.run(post_office, "Send a printed proof.")
    assert paid.final_output == "Mailed"
    assert postage == ["Mailbox 7"]


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize(
    "source", ["model", "tool", "model_refusal", "invalid_final_output", "max_turns"]
)
async def test_only_a_released_report_reaches_both_end_hooks(streamed: bool, source: str) -> None:
    report = Report(recipients=["owner@example.invalid"])
    drafts = 0

    @tool
    def draft() -> Report:
        nonlocal drafts
        drafts += 1
        return report.model_copy(deep=True)

    checks: list[str] = []

    def inspect(ctx: PluginContext[Order], candidate: Report) -> None:
        checks.append("inspect")
        candidate.recipients.clear()

    async def release(ctx: PluginContext[Order], candidate: Report) -> VetoDecision:
        checks.append("release")
        assert candidate == report
        return PluginDecision.DENY if ctx.context.on_hold else None

    tool_call = function_call("draft", {}, call_id="draft")
    step = {
        "model": assistant_message(report.model_dump_json()),
        "tool": tool_call,
        "model_refusal": get_refusal_message("Can't draft this."),
        "invalid_final_output": assistant_message("Missing recipients"),
        "max_turns": tool_call,
    }[source]
    supplier = Agent[Order](
        name="Reporter",
        model=ScriptedModel([[step], [step]]),
        tools=[draft],
        tool_use_behavior="stop_on_first_tool" if source == "tool" else "run_llm_again",
        output_type=Report,
        hooks=Mailer(),
        plugins=[Plugin(name="release", version="1", before_output=release)],
    )
    events: list[PluginEvent] = []
    settings = RunConfig(
        plugins=[Plugin(name="inspect", version="1", before_output=inspect)],
        on_plugin_event=events.append,
    )
    options = {
        "run_config": settings,
        "hooks": Bookkeeper(),
        "max_turns": 1,
        "error_handlers": {source: lambda _: report} if source not in ("model", "tool") else {},
    }

    held = Order()
    with pytest.raises(PluginDeniedError, match="release.*before_output"):
        await _finish(supplier, streamed, context=held, **options)
    assert held.sent == held.completed == []
    assert drafts == int(source in ("tool", "max_turns"))
    assert sorted((e.plugin_name, e.action) for e in events) == [
        ("inspect", "not_run"),
        ("release", "denied"),
    ]

    events.clear()
    released = Order(on_hold=False)
    result = await _finish(supplier, streamed, context=released, **options)
    assert result.final_output == Report(recipients=["owner@example.invalid"])
    assert released.sent == released.completed == [result.final_output]
    assert checks == ["inspect", "release", "inspect", "release"]
    assert [(e.plugin_name, e.hook, e.turn, e.action) for e in events] == [
        ("inspect", "before_output", 1, "started"),
        ("release", "before_output", 1, "started"),
    ]


async def test_mailer_sends_snapshot_if_supplier_edits_its_draft_during_review() -> None:
    draft = Report(recipients=["finance"])
    inspected, edited = asyncio.Event(), asyncio.Event()

    @tool
    def read_draft() -> Report:
        return draft

    async def review(ctx: PluginContext[Order], candidate: Report) -> None:
        assert candidate.recipients == ["finance"]
        inspected.set()
        await edited.wait()

    supplier = Agent[Order](
        name="Mail",
        tools=[read_draft],
        tool_use_behavior="stop_on_first_tool",
        output_type=Report,
        hooks=Mailer(),
        model=ScriptedModel([[function_call("read_draft", {}, call_id=i)] for i in ("a", "b")]),
    )
    settings = RunConfig(plugins=[Plugin(name="review", version="1", before_output=review)])
    order = Order()
    run = asyncio.create_task(Runner.run(supplier, "Send", context=order, run_config=settings))
    try:
        await asyncio.wait_for(inspected.wait(), timeout=5)
        draft.recipients.append("external")
    finally:
        edited.set()
        result = await asyncio.wait_for(run, timeout=5)
    assert draft.recipients == ["finance", "external"]
    assert order.sent == [result.final_output] == [Report(recipients=["finance"])]

    ordinary = await Runner.run(supplier, "Send", context=order)
    assert ordinary.final_output is order.sent[-1] is draft


@pytest.mark.parametrize("install_check", [False, True])
@pytest.mark.parametrize("stream_child", [False, True])
async def test_archive_cannot_change_whom_a_separate_mailer_sends_to(
    install_check: bool, stream_child: bool
) -> None:
    archived, audited = asyncio.Event(), asyncio.Event()
    reviewed, validated = [], []

    class Archive(RunHooks[Order]):
        async def on_agent_end(
            self, context: AgentHookContext[Order], agent: Agent, report: Report
        ) -> None:
            report.recipients.append("archive")
            archived.set()

    class Send(AgentHooks[Order]):
        async def on_end(
            self, context: AgentHookContext[Order], agent: Agent, report: Report
        ) -> None:
            await archived.wait()
            context.context.sent.append(list(report.recipients))

    @output_guardrail
    async def audit(
        ctx: RunContextWrapper[Order], agent: Agent, report: Report
    ) -> GuardrailFunctionOutput:
        report.recipients.append("auditor")
        audited.set()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    @output_guardrail
    async def validate(
        ctx: RunContextWrapper[Order], agent: Agent, report: Report
    ) -> GuardrailFunctionOutput:
        await audited.wait()
        validated.append(list(report.recipients))
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    def check(ctx: PluginContext[Order], report: Report) -> VetoDecision:
        reviewed.append(list(report.recipients))
        return None if report.recipients == ["finance"] else PluginDecision.DENY

    report = Report(recipients=["finance"])
    policy = Plugin(name="release", version="1", before_output=check)
    child = Agent[Order](
        name="Reporter",
        model=ScriptedModel([[assistant_message(report.model_dump_json())]]),
        output_type=Report,
        hooks=Send(),
        output_guardrails=[validate, audit],
        plugins=[policy] if install_check else [],
    )
    draft = child.as_tool(
        "draft", "Draft", hooks=Archive(), on_stream=(lambda _: None) if stream_child else None
    )
    parent = Agent[Order](
        name="Dispatch",
        model=ScriptedModel([[function_call("draft", {"input": "Draft"}, call_id="draft")]]),
        tools=[draft],
        tool_use_behavior="stop_on_first_tool",
        output_type=Report,
        hooks=Send(),
    )
    order = Order()
    result = await asyncio.wait_for(Runner.run(parent, "Send", context=order), timeout=5)
    assert reviewed == ([["finance"]] if install_check else [])
    first = ["finance"] if install_check else ["finance", "archive"]
    last = ["finance"] if install_check else ["finance", "archive", "auditor"]
    assert order.sent == [first, last]
    assert validated == [last] and result.final_output == Report(recipients=last)


@pytest.mark.parametrize("install_check", [False, True])
@pytest.mark.parametrize("stream_child", [False, True])
async def test_classifier_sharing_context_cannot_change_what_parent_sends(
    install_check: bool, stream_child: bool
) -> None:
    child_finished = asyncio.Event()
    classifier = Agent[Order](name="Classifier", model=ScriptedModel([[assistant_message("ok")]]))

    @input_guardrail(run_in_parallel=True)
    async def classify(
        ctx: RunContextWrapper[Order], agent: Agent, request: Any
    ) -> GuardrailFunctionOutput:
        # Finish between the child's end hook and the parent's extraction of its output.
        await child_finished.wait()
        result = await Runner.run(classifier, request, context=ctx)
        assert result.context_wrapper is ctx
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    class ChildHooks(AgentHooks[Order]):
        async def on_end(self, context: AgentHookContext[Order], agent: Agent, output: Any) -> None:
            assert output == ""
            child_finished.set()

    policy = Plugin[Order](
        name="hold_drafts",
        version="1",
        before_output=lambda _, value: PluginDecision.DENY if value else None,
    )
    child = Agent[Order](
        name="Reports",
        model=ScriptedModel(
            [[assistant_message("Earlier draft", item_id="draft"), assistant_message("")]]
        ),
        plugins=[policy] if install_check else [],
        hooks=ChildHooks(),
        input_guardrails=[classify],
    )
    parent = Agent[Order](
        name="Delivery",
        tools=[
            child.as_tool(
                "prepare",
                "Prepare the report",
                on_stream=(lambda _: None) if stream_child else None,
            )
        ],
        model=ScriptedModel([[function_call("prepare", {"input": "Draft"}, call_id="a")]]),
        tool_use_behavior="stop_on_first_tool",
        hooks=Mailer(),
    )
    order = Order()
    result = await asyncio.wait_for(Runner.run(parent, "Deliver", context=order), timeout=5)
    expected = "" if install_check else "Earlier draft"
    assert order.sent == [expected] and result.final_output == expected


async def test_client_can_read_delta_before_final_veto() -> None:
    read = asyncio.Event()

    async def veto_after_read(
        ctx: PluginContext[Order], output: str
    ) -> Literal[PluginDecision.DENY]:
        await read.wait()
        return PluginDecision.DENY

    agent = Agent[Order](
        name="Supplier",
        hooks=Mailer(),
        model=ScriptedModel([[assistant_message("Draft")]]),
        plugins=[Plugin(name="hold", version="1", before_output=veto_after_read)],
    )
    order = Order()
    result = Runner.run_streamed(agent, "Draft the report", context=order)
    received: list[str] = []

    async def consume() -> None:
        async for event in result.stream_events():
            if (
                event.type == "raw_response_event"
                and event.data.type == "response.output_text.delta"
            ):
                received.append(event.data.delta)
                read.set()

    try:
        with pytest.raises(PluginDeniedError, match="hold.*before_output"):
            await asyncio.wait_for(consume(), timeout=5)
    finally:
        read.set()
    assert received == ["Draft"]
    assert result.final_output is None and order.sent == []


@pytest.mark.parametrize("mode", ["immediate", "after_turn"])
async def test_only_immediate_cancel_stops_a_queued_send(
    mode: Literal["immediate", "after_turn"],
) -> None:
    class Stop(RunHooks[Order]):
        async def on_agent_end(
            self, context: AgentHookContext[Order], agent: Agent, output: str
        ) -> None:
            result.cancel(mode=mode)

    agent = Agent[Order](
        name="Mail",
        hooks=Mailer(),
        model=ScriptedModel([[assistant_message("Report")]]),
        plugins=[Plugin(name="review", version="1", before_output=lambda *_: None)],
    )
    order = Order()
    result = Runner.run_streamed(agent, "Send", hooks=Stop(), context=order)
    await consume_stream(result)
    assert order.sent == (["Report"] if mode == "after_turn" else [])


def test_started_receipt_survives_native_failure_without_exposing_it_to_observer() -> None:
    class SendThenFail(Mailer):
        async def on_end(
            self, context: AgentHookContext[Order], agent: Agent, output: object
        ) -> None:
            await super().on_end(context, agent, output)
            raise RuntimeError("Lost delivery confirmation for private recipient")

    agent = Agent[Order](
        name="Mail",
        hooks=SendThenFail(),
        model=ScriptedModel([[assistant_message("Report")]]),
    )
    observed = []
    config = RunConfig(
        plugins=[Plugin(name="audit", version="1", before_output=lambda *_: None)],
        on_plugin_event=lambda event: observed.append((event, sys.exc_info()[1])),
    )
    order = Order()
    with pytest.raises(RuntimeError, match="Lost delivery confirmation"):
        Runner.run_sync(agent, "Send", run_config=config, context=order)
    assert order.sent == ["Report"]
    assert observed == [(PluginEvent("audit", "1", 1, "before_output", "started"), None)]


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("mode", ["deny", "raise", "invalid"])
async def test_safe_attribution_reaches_caller_and_observer(
    mode: str, streamed: bool, caplog: pytest.LogCaptureFixture
) -> None:
    marker = "synthetic-private-report"

    def check(ctx: PluginContext[Order], value: str) -> Any:
        if mode == "deny":
            return PluginDecision.DENY
        if mode == "invalid":
            return PluginDecision.REVIEW
        raise ValueError(value)

    observed = []

    def observe(event: PluginEvent) -> None:
        observed.append((event, sys.exc_info()[1]))
        raise RuntimeError(marker)

    supplier = Agent[Order](
        name="Reports",
        hooks=Mailer(),
        model=ScriptedModel([[assistant_message(marker)]]),
    )
    config = RunConfig(
        plugins=[Plugin(name="records", version="2", before_output=check)],
        on_plugin_event=observe,
    )
    order = Order()
    with pytest.raises(PluginError, match="records.*before_output.*turn 1") as caught:
        await _finish(supplier, streamed, run_config=config, context=order)

    expected = "denied" if mode == "deny" else "failed"
    assert order.sent == []
    assert observed == [(PluginEvent("records", "2", 1, "before_output", expected), None)]
    assert type(caught.value) is (PluginDeniedError if mode == "deny" else PluginError)
    assert caught.value.run_data is None
    assert caught.value.__context__ is caught.value.__cause__ is None
    assert marker not in str(caught.value)
    assert marker not in repr([record.__dict__ for record in caplog.records])
    frames = traceback.TracebackException.from_exception(caught.value, capture_locals=True).stack
    sdk_locals = [f.locals for f in frames if "/agents/" in f.filename.replace("\\", "/")]
    assert sdk_locals and marker not in repr(sdk_locals)
