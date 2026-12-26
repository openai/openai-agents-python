"""Completed side effects survive a sibling failure within the same model turn."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any, cast

import pytest
from openai.types.responses import ResponseCustomToolCall, ResponseOutputItem, ResponseReasoningItem

from agents import (
    Agent,
    AgentsException,
    CustomTool,
    GuardrailFunctionOutput,
    InputGuardrailTripwireTriggered,
    ModelSettings,
    RunHooks,
    Runner,
    RunResultStreaming,
    RunState,
    Session,
    SQLiteSession,
    Tool,
    ToolExecutionRecord,
    ToolGuardrailFunctionOutput,
    ToolInputGuardrailTripwireTriggered,
    ToolOutputGuardrailTripwireTriggered,
    ToolOutputText,
    ToolsToFinalOutputResult,
    UserError,
    get_tool_executions,
    input_guardrail,
    tool_input_guardrail,
    tool_output_guardrail,
)
from agents.decorators import tool
from agents.run_internal.run_cancellation import _run_with_cancellation
from agents.testing import ModelCall, ModelStep, ScriptedModel, assistant_message, function_call
from tests.testing_processor import fetch_ordered_spans
from tests.utils.run_cancellation import (
    after_tool_is_collected,
    assert_requires_live_state,
    assert_still_waiting,
    when_sibling_failure_is_selected,
)
from tests.utils.simple_session import SimpleListSession


def _shape(items: list[Any]) -> list[str]:
    return [
        f"{item['type']}:{item['call_id']}"
        if "call_id" in item
        else item.get("type", item.get("role", "?"))
        for item in items
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "native,first,close_fails,expected",
    [
        (False, "refusal", False, InputGuardrailTripwireTriggered),
        (True, "refusal", False, InputGuardrailTripwireTriggered),
        (False, "cancellation", False, asyncio.CancelledError),
        (True, "cancellation", False, asyncio.CancelledError),
        # Only failures in the same category compete on error priority.
        (False, "refusal", True, UserError),
        (True, "refusal", True, InputGuardrailTripwireTriggered),
    ],
)
async def test_notification_cancellation_preserves_an_earlier_input_verdict(
    monkeypatch: pytest.MonkeyPatch,
    native: bool,
    first: str,
    close_fails: bool,
    expected: type[BaseException],
) -> None:
    notifying, leased, selected = asyncio.Event(), asyncio.Event(), asyncio.Event()
    refused, returned, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()
    failure = UserError("could not return lease")

    async def send(data: Any) -> None:
        notifying.set()
        await (refused if first == "refusal" else leased).wait()
        raise asyncio.CancelledError("subscriber left")

    async def after_both_decisions() -> None:
        await selected.wait()
        await refused.wait()

    async def release(data: Any) -> None:
        leased.set()
        try:
            await after_both_decisions()
        except asyncio.CancelledError:
            await after_both_decisions()
        returned.set()
        if close_fails:
            raise failure

    async def notify() -> str:
        return "sent"

    notifier: Tool
    call: ResponseOutputItem
    if native:
        notifier = CustomTool(
            name="notify",
            description="Notify subscribers.",
            on_invoke_tool=lambda ctx, text: notify(),
            custom_data_extractor=send,
        )
        call = ResponseCustomToolCall(
            type="custom_tool_call", name="notify", call_id="notify", input=""
        )
    else:
        notifier = tool(notify, custom_data_extractor=send)
        call = function_call("notify", {}, call_id="notify")

    @tool(custom_data_extractor=release)
    async def export() -> str:
        return "exported"

    @input_guardrail
    async def reject(*args: Any) -> GuardrailFunctionOutput:
        await notifying.wait()
        await leased.wait()
        if first == "cancellation":
            await selected.wait()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    @input_guardrail
    async def reconcile(*args: Any) -> GuardrailFunctionOutput:
        try:
            await finish.wait()
        finally:
            refused.set()
            await returned.wait()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    when_sibling_failure_is_selected(monkeypatch, selected.set)
    agent = Agent(
        name="exporter",
        model=ScriptedModel([[call, function_call("export", {}, call_id="export")]]),
        tools=[notifier, export],
        input_guardrails=[reject, reconcile],
    )
    run = asyncio.create_task(_run_with_cancellation(lambda: Runner.run(agent, "go")))
    try:
        with pytest.raises(expected) as caught:
            await asyncio.wait_for(asyncio.shield(run), 3)
        assert returned.is_set()
        if expected is UserError:
            assert caught.value is failure
        assert [
            s.error
            for s in fetch_ordered_spans()
            if s.span_data.type == "function" and s.span_data.name == "notify"
        ] == [{"message": "Function span cancelled", "data": None}]
    finally:
        for event in (notifying, leased, selected, refused, returned, finish):
            event.set()
        await asyncio.wait_for(asyncio.gather(run, return_exceptions=True), 3)


@pytest.mark.asyncio
@pytest.mark.parametrize("paused", ["producer", "delegate", "judge"])
async def test_approved_write_can_resume_after_sibling_failure(
    paused: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    busy, selected = asyncio.Event(), asyncio.Event()
    notified, collected = asyncio.Event(), asyncio.Event()
    effects: list[str] = []

    async def classify(call: ModelCall) -> ModelStep:
        busy.set()
        await collected.wait()
        return ModelStep(output=[assistant_message("filtered")])

    judge = Agent(name="judge", model=ScriptedModel([ModelStep.respond(classify)]))
    receipt = "private receipt"

    @tool_output_guardrail
    async def check(data: Any) -> ToolGuardrailFunctionOutput:
        assert data.output == receipt
        if paused == "judge":
            verdict = await Runner.run(judge, "classify")
            return ToolGuardrailFunctionOutput.reject_content(verdict.final_output)
        return ToolGuardrailFunctionOutput.reject_content("filtered")

    async def receive(value: str) -> str:
        busy.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            # Receive the rest of the receipt over several turns of the drain.
            received = ""
            for character in value:
                await asyncio.sleep(0)
                received += character
            return received
        raise AssertionError("Expected the audit to fail.")

    @tool
    async def save() -> str:
        effects.append("saved")
        return await receive(receipt) if paused == "producer" else receipt

    call = function_call(save.name, {}, call_id="save")
    writer = save
    if paused == "delegate":
        worker = Agent(
            name="writer", tools=[save], model=ScriptedModel([[call], [assistant_message(receipt)]])
        )
        writer = worker.as_tool(
            "delegate",
            "Save a receipt.",
            custom_output_extractor=lambda result: receive(result.final_output),
        )
        call = function_call(writer.name, {"input": "save"}, call_id="delegate")
    writer.needs_approval = True
    writer.timeout_seconds = 123
    writer.tool_output_guardrails = [check]

    @tool(needs_approval=True)
    async def audit() -> str:
        await busy.wait()
        if paused == "judge":
            await notified.wait()
        effects.append("audited")
        return "logged"

    @tool(needs_approval=True)
    async def notify() -> str:
        return "sent"

    failure = UserError("could not publish audit")

    class Hooks(RunHooks):
        async def on_tool_end(self, context: Any, agent: Any, tool: Any, result: Any) -> None:
            if tool.name == "audit":
                raise failure
            if tool.name == "notify":
                notified.set()
                await selected.wait()
                raise asyncio.CancelledError("subscriber left")

    when_sibling_failure_is_selected(monkeypatch, selected.set)
    calls = [call, function_call(audit.name, {}, call_id="audit")]
    tools = [writer, audit]
    if paused == "judge":
        # The verdict arrives after a notification cancels itself during settlement.
        after_tool_is_collected(monkeypatch, notify.name, collected.set)
        calls.append(function_call(notify.name, {}, call_id="notify"))
        tools.append(notify)

    agent = Agent(
        name="parent",
        tools=list(tools),
        model=ScriptedModel([calls]),
        tool_use_behavior="stop_on_first_tool",
    )
    result = await Runner.run(agent, "go")
    state = result.to_state()
    for request in result.interruptions:
        state.approve(request)

    run = asyncio.create_task(
        _run_with_cancellation(lambda: Runner.run(agent, state, hooks=Hooks()))
    )
    try:
        with pytest.raises(UserError) as exc:
            await asyncio.wait_for(asyncio.shield(run), 3)
    finally:
        for event in (busy, collected, notified, selected):
            event.set()
        await asyncio.wait_for(asyncio.gather(run, return_exceptions=True), 3)
    assert exc.value is failure
    assert_requires_live_state(state)
    assert (await Runner.run(agent, state)).final_output == "filtered"
    assert effects == ["saved", "audited"]


def _streaming_parent(
    child: Agent[Any], session: Session, hooks: RunHooks[Any] | None = None
) -> Agent[Any]:
    ask = child.as_tool(
        "ask",
        "Ask.",
        on_stream=lambda event: None,
        session=session,
        hooks=hooks,
        failure_error_function=None,
    )
    return Agent(
        name="parent",
        tools=[ask],
        model=ScriptedModel([[function_call("ask", {"input": "go"}, call_id="a")]]),
    )


@pytest.mark.asyncio
async def test_delegated_stream_veto_interrupts_validation_and_waits_for_cleanup() -> None:
    checking, interrupted, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    effects: list[str] = []

    @tool_output_guardrail
    async def check(data: Any) -> ToolGuardrailFunctionOutput:
        checking.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            interrupted.set()
            await release.wait()
            effects.append("closed")
            raise
        return ToolGuardrailFunctionOutput.allow()

    @tool(tool_output_guardrails=[check])
    async def save() -> str:
        effects.append("saved")
        return "receipt"

    @input_guardrail
    async def reject(*args: Any) -> GuardrailFunctionOutput:
        await checking.wait()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    child = Agent(
        name="child",
        tools=[save],
        input_guardrails=[reject],
        model=ScriptedModel([[function_call("save", {}, call_id="s")]]),
    )
    session = SimpleListSession()
    parent = _streaming_parent(child, session)
    task = asyncio.create_task(_run_with_cancellation(lambda: Runner.run(parent, "go")))
    try:
        await asyncio.wait_for(interrupted.wait(), 3)
        await assert_still_waiting(task)
    finally:
        checking.set()
        release.set()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3)
    with pytest.raises(InputGuardrailTripwireTriggered) as exc:
        await task
    assert exc.value.guardrail_result.guardrail is reject
    assert effects == ["saved", "closed"]
    assert not [item for item in await session.get_items() if item.get("call_id") == "s"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "verdict,delegated", [("pass", True), ("reject", True), ("cancel", False), ("cancel", True)]
)
async def test_verdict_after_the_function_category_has_left(
    monkeypatch: pytest.MonkeyPatch, verdict: str, delegated: bool
) -> None:
    from agents.run_internal import tool_execution

    from .model_test_helpers import get_exact_output_stream_step
    from .test_native_tool_failure_history import _native_tool

    reading, leased, settled, release, closed = (asyncio.Event() for _ in range(5))
    events: list[str] = []

    def observe_category() -> None:
        # A native tool can still be draining after the function category stops waiting.
        category = asyncio.current_task()
        assert category is not None
        category.add_done_callback(lambda _: settled.set())

    monkeypatch.setattr(tool_execution, "_FUNCTION_TOOL_POST_INVOKE_WAIT_SECONDS", 0)
    when_sibling_failure_is_selected(monkeypatch, observe_category)

    async def read(call: ModelCall) -> ModelStep:
        reading.set()
        await release.wait()
        events.append("reviewed")
        return ModelStep(output=[assistant_message("filtered")])

    judge = Agent(name="judge", model=ScriptedModel([ModelStep.respond(read)]))

    @tool_output_guardrail
    async def check(data: Any) -> ToolGuardrailFunctionOutput:
        try:
            result = await Runner.run(judge, data.output)
            return ToolGuardrailFunctionOutput.reject_content(result.final_output)
        finally:
            events.append("closed")
            closed.set()

    @tool(tool_output_guardrails=[check])
    async def save() -> str:
        events.append("saved")
        return "receipt"

    async def borrow(context: Any, value: str) -> None:
        leased.set()
        try:
            await release.wait()
        finally:
            await closed.wait()
            events.append("returned")

    async def audit(context: Any) -> None:
        await leased.wait()
        await reading.wait()
        raise UserError("audit interrupted")

    @input_guardrail
    async def review(*args: Any) -> GuardrailFunctionOutput:
        await settled.wait()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=verdict == "reject")

    file, file_call = _native_tool("custom", None, [])
    file.on_invoke_tool = borrow
    computer, audit_call = _native_tool("computer", audit, [])
    audit_call.call_id = "audit"
    calls = [audit_call, file_call, function_call("save", {}, call_id="s")]
    child = Agent(
        name="worker",
        tools=[computer, file, save],
        input_guardrails=[review],
        model=ScriptedModel([get_exact_output_stream_step(calls) if delegated else calls]),
    )
    session = SimpleListSession()
    parent = _streaming_parent(child, session) if delegated else child
    task = asyncio.create_task(
        _run_with_cancellation(
            lambda: Runner.run(parent, "go", session=None if delegated else session)
        )
    )
    try:
        await asyncio.wait_for(settled.wait(), 3)
        if verdict == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(task), 3)
        else:
            if verdict == "pass":
                await assert_still_waiting(task)
                release.set()
            with pytest.raises(UserError, match="audit interrupted"):
                await asyncio.wait_for(asyncio.shield(task), 3)
    finally:
        settled.set()
        release.set()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3)
    expected = ["reviewed"] if verdict == "pass" else []
    assert events == ["saved", *expected, "closed", "returned"]
    outputs = [
        item.get("output") for item in await session.get_items() if item.get("call_id") == "s"
    ]
    assert outputs == ([None, "filtered"] if verdict == "pass" else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", ["pass", "reject_judge", "reject_check", "reject_first"])
async def test_input_verdict_settles_receipt_while_resource_is_still_leased(
    monkeypatch: pytest.MonkeyPatch, verdict: str
) -> None:
    from .test_native_tool_failure_history import _native_tool

    issuing, leased, selected = asyncio.Event(), asyncio.Event(), asyncio.Event()
    checking, checked, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    effects: list[str] = []
    failure_after_refusal = verdict == "reject_first"
    refused, auditing, returning = asyncio.Event(), asyncio.Event(), asyncio.Event()
    failure = UserError("audit failed")

    async def audit(context: Any) -> None:
        auditing.set()
        await (refused if failure_after_refusal else issuing).wait()
        await leased.wait()
        raise failure

    async def close_file(context: Any, value: str) -> str:
        leased.set()
        try:
            await release.wait()
            return "closed"
        finally:
            returning.set()
            # The receipt check still has the file open.
            await checked.wait()
            effects.append("file closed")

    async def verify() -> str:
        checking.set()
        if verdict != "pass":
            await release.wait()
        return "filtered"

    async def classify(call: ModelCall) -> ModelStep:
        return ModelStep(output=[assistant_message(await verify())])

    judge = Agent(name="judge", model=ScriptedModel([ModelStep.respond(classify)]))

    @input_guardrail
    async def review(*args: Any) -> GuardrailFunctionOutput:
        await checking.wait()
        await auditing.wait()
        await leased.wait()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=verdict != "pass")

    @input_guardrail
    async def hold_until_native_exit(*args: Any) -> GuardrailFunctionOutput:
        try:
            await release.wait()
            return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)
        finally:
            refused.set()
            # Keep the input checks draining while the model turn settles the audit failure.
            await returning.wait()

    @tool_output_guardrail
    async def check(data: Any) -> ToolGuardrailFunctionOutput:
        try:
            if verdict in {"reject_check", "reject_first"}:
                result = await verify()
            else:
                result = (await Runner.run(judge, data.output)).final_output
            effects.append("validated")
            return ToolGuardrailFunctionOutput.reject_content(result)
        except asyncio.CancelledError:
            effects.append("check interrupted")
            raise
        finally:
            checked.set()

    @tool(tool_output_guardrails=[check])
    async def save() -> str:
        issuing.set()
        if not failure_after_refusal:
            with pytest.raises(asyncio.CancelledError):
                await selected.wait()
                # The soft stop reaches this SDK call before the tool's waiter has resumed.
                await Runner.run(Agent(name="prepare", model=ScriptedModel([])), "prepare")
        effects.append("returned receipt")
        return "receipt"

    when_sibling_failure_is_selected(monkeypatch, selected.set)
    computer, audit_call = _native_tool("computer", audit, [])
    audit_call.call_id = "audit"
    file, file_call = _native_tool("custom", None, [])
    file.on_invoke_tool = close_file
    calls = [audit_call, file_call, function_call("save", {}, call_id="save")]
    agent = Agent(
        name="worker",
        tools=[computer, file, save],
        model=ScriptedModel([calls]),
        input_guardrails=[review, hold_until_native_exit] if failure_after_refusal else [review],
    )
    session = SQLiteSession("history")
    try:
        task = asyncio.create_task(
            _run_with_cancellation(lambda: Runner.run(agent, "go", session=session))
        )
        try:
            with pytest.raises(UserError) as exc:
                await asyncio.wait_for(asyncio.shield(task), 3)
        finally:
            for event in (leased, auditing, refused, returning):
                event.set()
            checking.set()
            checked.set()
            release.set()
            selected.set()
            await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3)

        assert exc.value is failure and failure.run_data is not None
        passed = verdict == "pass"
        assert effects == [
            "returned receipt",
            "validated" if passed else "check interrupted",
            "file closed",
        ]
        items = [item.to_input_item() for item in failure.run_data.new_items]
        receipt = [item for item in items if item.get("call_id") == "save"]
        if passed:
            assert _shape(receipt) == ["function_call:save", "function_call_output:save"]
            assert receipt[-1].get("output") == "filtered"
        else:
            assert not receipt
        assert [
            item for item in await session.get_items() if item.get("call_id") == "save"
        ] == receipt
    finally:
        session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("worker", ["timed", "thread"])
async def test_completed_receipt_is_filtered_and_saved_on_sibling_failure(
    worker: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = asyncio.get_running_loop()
    ready: asyncio.Future[Callable[[], None]] = loop.create_future()
    effects: list[str] = []

    @tool_output_guardrail
    async def sanitize(data: Any) -> ToolGuardrailFunctionOutput:
        if worker == "timed":
            judge = Agent(name="judge", model=ScriptedModel([[assistant_message("checked")]]))
            effects.append((await Runner.run(judge, "Classify")).final_output)
        else:
            effects.append("checked")
        return ToolGuardrailFunctionOutput.reject_content("filtered")

    def save() -> str:
        effects.append("saved")
        return "private receipt"

    async def timed_save() -> str:
        release = asyncio.Event()
        ready.set_result(release.set)
        await release.wait()
        return save()

    run_in_executor = loop.run_in_executor

    def hold_response(*args: Any) -> asyncio.Future[Any]:
        monkeypatch.setattr(loop, "run_in_executor", run_in_executor)
        response = loop.create_future()

        def hold(job: asyncio.Future[Any]) -> None:
            result = job.result()
            ready.set_result(lambda: response.set_result(result))

        run_in_executor(*args).add_done_callback(hold)
        return response

    class Hooks(RunHooks):
        async def on_tool_start(self, context: Any, agent: Any, tool: Any) -> None:
            if worker == "thread" and tool.name == "save":
                monkeypatch.setattr(loop, "run_in_executor", hold_response)

    failure = ValueError("sibling failed")

    @tool(failure_error_function=None)
    async def fail() -> str:
        publish = await ready
        task = asyncio.current_task()
        assert task is not None
        if worker == "timed":
            # Finish the child while the batch is waking up to observe this failure.
            task.add_done_callback(lambda _: loop.call_soon(publish))
        raise failure

    if worker == "thread":
        # Deliver the worker's result just before selection, while its caller is still asleep.
        when_sibling_failure_is_selected(monkeypatch, lambda: ready.result()())

    write = tool(
        timed_save if worker == "timed" else save,
        name_override="save",
        timeout=123 if worker == "timed" else None,
        tool_output_guardrails=[sanitize],
    )
    calls = [function_call(t.name, {}, call_id=t.name) for t in (write, fail)]
    agent = Agent(name="parent", tools=[write, fail], model=ScriptedModel([calls]))
    session = SQLiteSession("test")
    try:
        with pytest.raises(UserError) as exc:
            await asyncio.wait_for(
                _run_with_cancellation(
                    lambda: Runner.run(agent, "go", session=session, hooks=Hooks())
                ),
                3,
            )

        assert exc.value.__cause__ is failure
        assert effects == ["saved", "checked"]
        assert exc.value.run_data is not None
        items = [item.to_input_item() for item in exc.value.run_data.new_items]
        assert _shape(items) == ["function_call:save", "function_call_output:save"]
        assert items[-1].get("output") == "filtered"
        _, *saved = await session.get_items()
        assert saved == items
    finally:
        session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("failure", ["input", "output", "handler", "hook"])
async def test_completed_sibling_survives_tool_batch_failure(failure: str, streaming: bool):
    finished = asyncio.Event()
    effects: list[str] = []

    @tool_input_guardrail
    async def allow_input(data):
        return ToolGuardrailFunctionOutput.allow(output_info="input accepted")

    @tool_output_guardrail
    async def allow_output(data):
        return ToolGuardrailFunctionOutput.allow(output_info="output accepted")

    @tool(tool_input_guardrails=[allow_input], tool_output_guardrails=[allow_output])
    async def create_ticket() -> str:
        effects.append("ticket")
        return "ticket T-1"

    @tool_input_guardrail
    async def reject_input(data):
        await finished.wait()
        return ToolGuardrailFunctionOutput.raise_exception(output_info="blocked")

    @tool_output_guardrail
    async def reject_output(data):
        return ToolGuardrailFunctionOutput.raise_exception(output_info="blocked")

    @tool(
        failure_error_function=None,
        tool_input_guardrails=[reject_input] if failure == "input" else [],
        tool_output_guardrails=[reject_output] if failure == "output" else [],
    )
    async def send_email() -> str:
        await finished.wait()
        if failure == "handler":
            raise ValueError("synthetic tool failure")
        return "email sent"

    class Hooks(RunHooks):
        async def on_tool_end(self, context, agent, tool, result):
            if tool.name == "create_ticket":
                finished.set()
            elif failure == "hook":
                raise ValueError("synthetic hook failure")

    model = ScriptedModel(
        [
            [
                ResponseReasoningItem(id="rs_before", type="reasoning", summary=[]),
                function_call("send_email", {}, call_id="email"),
                ResponseReasoningItem(id="rs_ticket", type="reasoning", summary=[]),
                function_call("create_ticket", {}, call_id="ticket"),
                ResponseReasoningItem(id="rs_after", type="reasoning", summary=[]),
            ],
            [assistant_message("done")],
        ]
    )
    agent = Agent(
        name="support",
        model=model,
        tools=[send_email, create_ticket],
        model_settings=ModelSettings(tool_choice="required"),
    )
    session = SQLiteSession("test")
    expected_error = {
        "input": ToolInputGuardrailTripwireTriggered,
        "output": ToolOutputGuardrailTripwireTriggered,
        "handler": UserError,
        "hook": UserError,
    }[failure]
    result = None
    output_events = []
    try:
        with pytest.raises(expected_error) as caught:
            if streaming:
                result = Runner.run_streamed(agent, "go", session=session, hooks=Hooks())
                async for event in result.stream_events():
                    if (
                        event.type == "run_item_stream_event"
                        and event.item.type == "tool_call_output_item"
                    ):
                        output_events.append(event.item.to_input_item())
            else:
                await Runner.run(agent, "go", session=session, hooks=Hooks())
        assert effects == ["ticket"]
        expected = []
        if failure == "hook":
            # An end hook runs after the output has passed its tool guardrails.
            expected += ["reasoning", "function_call:email"]
        expected += ["reasoning", "function_call:ticket"]
        if failure == "hook":
            expected += ["function_call_output:email"]
        expected += ["function_call_output:ticket"]
        assert isinstance(caught.value, AgentsException)
        assert caught.value.run_data is not None
        if result is not None:
            expected_email = {
                "input": ToolExecutionRecord("email", "send_email", "rejected", "input_guardrail"),
                "output": ToolExecutionRecord(
                    "email", "send_email", "rejected", "output_guardrail"
                ),
                "handler": ToolExecutionRecord("email", "send_email", "failed"),
                "hook": ToolExecutionRecord("email", "send_email", "succeeded"),
            }[failure]
            assert get_tool_executions(result) == (
                expected_email,
                ToolExecutionRecord("ticket", "create_ticket", "succeeded"),
            )
        assert any(
            decision.output.output_info == "input accepted"
            for decision in caught.value.run_data.tool_input_guardrail_results
        )
        assert any(
            decision.output.output_info == "output accepted"
            for decision in caught.value.run_data.tool_output_guardrail_results
        )
        assert _shape([i.to_input_item() for i in caught.value.run_data.new_items]) == expected
        history = await session.get_items()
        assert _shape(history) == ["user", *expected]
        expected_reasoning = ["rs_before", "rs_ticket"] if failure == "hook" else ["rs_ticket"]
        assert [
            item["id"] for item in history if item.get("type") == "reasoning"
        ] == expected_reasoning
        assert history[-1]["output"] == "ticket T-1"
        if result is not None:
            assert _shape(output_events) == [
                item for item in expected if item.startswith("function_call_output:")
            ]
            assert _shape(result.to_input_list()) == ["user", *expected]
            state = await RunState.from_json(agent, result.to_state().to_json())
            assert any(
                decision.output.output_info == "output accepted"
                for decision in state._tool_output_guardrail_results
            )
            replay_model = ScriptedModel([[assistant_message("resumed")]])
            agent.model = replay_model
            await Runner.run(agent, state)
            assert replay_model.last_call is not None
            assert replay_model.last_call.model_settings.tool_choice is None
            assert _shape(replay_model.last_call.input) == ["user", *expected]
            assert [
                item["id"]
                for item in replay_model.last_call.input
                if item.get("type") == "reasoning"
            ] == expected_reasoning
            assert effects == ["ticket"]
            agent.model = model
        await Runner.run(agent, "finish", session=session)
        assert model.last_call is not None
        assert _shape(model.last_call.input) == ["user", *expected, "user"]
        assert [
            item["id"] for item in model.last_call.input if item.get("type") == "reasoning"
        ] == expected_reasoning
        assert effects == ["ticket"]
    finally:
        session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_input_guardrail_rejection_does_not_publish_partial_tools(streaming: bool):
    completed = asyncio.Event()
    blocked = asyncio.Event()
    result = None

    @tool
    async def completed_tool() -> str:
        return "speculative output"

    @tool(failure_error_function=None)
    async def failed_tool() -> str:
        await blocked.wait()
        if streaming:
            assert result is not None
            assert result._input_guardrails_task is not None
            await result._input_guardrails_task
        raise ValueError("synthetic failure")

    class Hooks(RunHooks):
        async def on_tool_end(self, context, agent, tool, result):
            completed.set()

    @input_guardrail
    async def reject(context, agent, input):
        await completed.wait()
        blocked.set()
        return GuardrailFunctionOutput(output_info="blocked", tripwire_triggered=True)

    agent = Agent(
        name="support",
        model=ScriptedModel(
            [
                [
                    function_call("completed_tool", {}, call_id="done"),
                    function_call("failed_tool", {}, call_id="failed"),
                ]
            ]
        ),
        tools=[completed_tool, failed_tool],
        input_guardrails=[reject],
    )
    session = SQLiteSession("test")
    try:
        with pytest.raises((InputGuardrailTripwireTriggered, UserError)):
            if streaming:
                result = Runner.run_streamed(agent, "go", session=session, hooks=Hooks())
                # Let the failure settle before the consumer reacts to the tripwire.
                assert result.run_loop_task is not None
                with pytest.raises(UserError):
                    await result.run_loop_task
                async for _ in result.stream_events():
                    pass
            else:
                await Runner.run(agent, "go", session=session, hooks=Hooks())
        assert _shape(await session.get_items()) == ["user"]
        if result is not None:
            assert result.new_items == []
            assert result._model_input_items == []
            assert _shape(result.to_input_list()) == ["user"]
            state = result.to_state()
            assert state._generated_items == []
            assert state._session_items == []
    finally:
        session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_session_save_failure_preserves_primary_tool_error(streaming: bool):
    class FailingSession(SQLiteSession):
        async def add_items(self, items):
            if any(item.get("type") == "function_call_output" for item in items):
                raise RuntimeError("synthetic session failure")
            await super().add_items(items)

    finished = asyncio.Event()

    @tool
    async def completed_tool() -> str:
        return "completed"

    @tool_input_guardrail
    async def reject(data):
        await finished.wait()
        return ToolGuardrailFunctionOutput.raise_exception(output_info="blocked")

    @tool(tool_input_guardrails=[reject])
    async def blocked_tool() -> str:
        raise AssertionError("blocked tool must not execute")

    class Hooks(RunHooks):
        async def on_tool_end(self, context, agent, tool, result):
            finished.set()

    agent = Agent(
        name="support",
        model=ScriptedModel(
            [
                [
                    function_call("completed_tool", {}, call_id="done"),
                    function_call("blocked_tool", {}, call_id="blocked"),
                ]
            ]
        ),
        tools=[completed_tool, blocked_tool],
    )
    session = FailingSession("test")
    try:
        with pytest.raises(ToolInputGuardrailTripwireTriggered) as caught:
            if streaming:
                result = Runner.run_streamed(agent, "go", session=session, hooks=Hooks())
                async for _ in result.stream_events():
                    pass
            else:
                await Runner.run(agent, "go", session=session, hooks=Hooks())
        assert caught.value.run_data is not None
        assert _shape([item.to_input_item() for item in caught.value.run_data.new_items]) == [
            "function_call:done",
            "function_call_output:done",
        ]
        assert _shape(await session.get_items()) == ["user"]
    finally:
        session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("write_failure", [None, "before_append", "after_append"])
async def test_resumed_failure_keeps_accepted_history_and_reconciles_session(
    streaming: bool, write_failure: str | None
):
    class FailingSession(SQLiteSession):
        fail_once = write_failure

        async def add_items(self, items):
            failure = self.fail_once
            if failure and any(item.get("call_id") == "done" for item in items):
                self.fail_once = None
                if failure == "after_append":
                    await super().add_items(items)
                raise RuntimeError("synthetic append failure")
            await super().add_items(items)

    finished = asyncio.Event()
    effects: list[str] = []
    admissions: list[str] = []

    @input_guardrail
    async def admit(context, agent, input):
        admissions.append("admitted")
        return GuardrailFunctionOutput(output_info="safe", tripwire_triggered=False)

    @tool(needs_approval=True)
    async def approved_tool() -> str:
        effects.append("approved")
        return "approved"

    @tool_output_guardrail
    async def accept_output(data):
        return ToolGuardrailFunctionOutput.allow(output_info="accepted side effect")

    @tool(tool_output_guardrails=[accept_output])
    async def completed_tool() -> str:
        effects.append("done")
        return "completed"

    @tool(failure_error_function=None)
    async def failed_tool() -> str:
        await finished.wait()
        raise ValueError("synthetic sibling failure")

    class Hooks(RunHooks):
        async def on_tool_end(self, context, agent, tool, result):
            if tool.name == "completed_tool":
                finished.set()

    model = ScriptedModel(
        [
            [function_call("approved_tool", {}, call_id="approved")],
            [
                function_call("completed_tool", {}, call_id="done"),
                function_call("failed_tool", {}, call_id="failed"),
            ],
            [assistant_message("resumed")],
        ]
    )
    agent = Agent(
        name="support",
        model=model,
        tools=[approved_tool, completed_tool, failed_tool],
        input_guardrails=[admit],
        model_settings=ModelSettings(tool_choice="required"),
    )
    session = FailingSession("resume")
    try:
        interrupted = await Runner.run(agent, "go", session=session)
        state = interrupted.to_state()
        state.approve(interrupted.interruptions[0])
        stream_result = None
        with pytest.raises(UserError, match="synthetic sibling failure") as caught:
            if streaming:
                stream_result = Runner.run_streamed(agent, state, session=session, hooks=Hooks())
                async for _ in stream_result.stream_events():
                    pass
            else:
                await Runner.run(agent, state, session=session, hooks=Hooks())
        expected = [
            "function_call:approved",
            "function_call_output:approved",
            "function_call:done",
            "function_call_output:done",
        ]
        assert admissions == ["admitted"]
        assert caught.value.run_data is not None
        assert (
            _shape(
                [
                    item.to_input_item()
                    for item in caught.value.run_data.new_items
                    if item.type != "tool_approval_item"
                ]
            )
            == expected
        )
        assert (
            _shape(
                [
                    item.to_input_item()
                    for item in state._generated_items
                    if item.type != "tool_approval_item"
                ]
            )
            == expected
        )
        assert len(state._model_responses) == 2
        assert state._current_turn == 2
        assert [r.output.output_info for r in state._tool_output_guardrail_results] == [
            "accepted side effect"
        ]
        assert (state._pending_session_write is not None) == (write_failure is not None)
        if stream_result is not None:
            state = stream_result.to_state()
            assert (state._pending_session_write is not None) == (write_failure is not None)
        state = await RunState.from_json(agent, state.to_json())
        resumed = await Runner.run(agent, state, session=session)
        assert resumed.final_output == "resumed"
        assert model.last_call is not None
        assert _shape(model.last_call.input) == ["user", *expected]
        assert model.last_call.model_settings.tool_choice is None
        assert _shape(await session.get_items()) == ["user", *expected, "message"]
        assert effects == ["approved", "done"]
        assert admissions == ["admitted"]
        assert state._pending_session_write is None
    finally:
        session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", ["pass", "reject", "error", "cancel"])
@pytest.mark.parametrize("delegated", [False, True], ids=["direct", "agent_tool"])
async def test_streamed_partial_history_waits_for_input_verdict(
    monkeypatch: pytest.MonkeyPatch, verdict: str, delegated: bool
) -> None:
    from agents.run_internal import run_loop

    judging = asyncio.Event()
    finished = asyncio.Event()
    release_verdict = asyncio.Event()
    waiting_for_verdict: asyncio.Future[RunResultStreaming] = (
        asyncio.get_running_loop().create_future()
    )
    effects: list[str] = []
    original_wait = run_loop.input_guardrail_tripwire_triggered_for_stream

    async def observe_verdict_wait(stream: RunResultStreaming, *args: Any, **kwargs: Any):
        # Observe the verdict wait so both callers see the same late decision.
        if not waiting_for_verdict.done():
            waiting_for_verdict.set_result(stream)
        return await original_wait(stream, *args, **kwargs)

    monkeypatch.setattr(
        run_loop, "input_guardrail_tripwire_triggered_for_stream", observe_verdict_wait
    )

    async def decide(call: ModelCall) -> ModelStep:
        judging.set()
        await release_verdict.wait()
        effects.append("reviewed")
        return ModelStep(output=[assistant_message(verdict)])

    judge = Agent(name="judge", model=ScriptedModel([ModelStep.respond(decide)]))

    @input_guardrail
    async def delayed_verdict(context, agent, input):
        decision = (await Runner.run(judge, input)).final_output
        if decision == "error":
            raise ValueError("synthetic input verdict failure")
        return GuardrailFunctionOutput(
            output_info="checked", tripwire_triggered=decision == "reject"
        )

    @tool
    async def completed_tool() -> str:
        effects.append("done")
        return "completed"

    @tool(failure_error_function=None)
    async def failed_tool() -> str:
        await judging.wait()
        await finished.wait()
        raise ValueError("synthetic sibling failure")

    class Hooks(RunHooks):
        async def on_tool_end(self, context, agent, tool, result):
            finished.set()

    agent = Agent(
        name="support",
        model=ScriptedModel(
            [
                [
                    function_call("completed_tool", {}, call_id="done"),
                    function_call("failed_tool", {}, call_id="failed"),
                ]
            ]
        ),
        tools=[completed_tool, failed_tool],
        input_guardrails=[delayed_verdict],
    )
    session = SQLiteSession("delayed")

    async def consume():
        if delegated:
            parent = _streaming_parent(agent, session, Hooks())
            return await _run_with_cancellation(lambda: Runner.run(parent, "go"))
        stream = Runner.run_streamed(agent, "go", session=session, hooks=Hooks())
        async for _ in stream.stream_events():
            pass

    consumer = asyncio.create_task(consume())
    result = None
    try:
        result = await asyncio.wait_for(waiting_for_verdict, timeout=5)
        assert effects == ["done"]
        assert result.new_items == []
        assert _shape(await session.get_items()) == ["user"]
        assert result.run_loop_task is not None
        if verdict == "cancel":
            target = consumer if delegated else result.run_loop_task
            target.cancel()
            with pytest.raises(asyncio.CancelledError):
                await target
            assert result._input_guardrails_task is not None
            assert result._input_guardrails_task.cancelled()
        else:
            release_verdict.set()
            with pytest.raises(UserError, match="synthetic sibling failure"):
                await result.run_loop_task
            with pytest.raises(UserError, match="synthetic sibling failure"):
                await consumer
        assert effects == (["done"] if verdict == "cancel" else ["done", "reviewed"])
        expected = ["function_call:done", "function_call_output:done"] if verdict == "pass" else []
        assert _shape(result.to_input_list()) == ["user", *expected]
        assert _shape(await session.get_items()) == ["user", *expected]
        state = result.to_state()
        assert _shape([item.to_input_item() for item in state._generated_items]) == expected
    finally:
        release_verdict.set()
        if (
            result is not None
            and result.run_loop_task is not None
            and not result.run_loop_task.done()
        ):
            result.run_loop_task.cancel()
            await asyncio.gather(result.run_loop_task, return_exceptions=True)
        if not consumer.done():
            consumer.cancel()
        await asyncio.gather(consumer, return_exceptions=True)
        session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("kind", ["function", "native"])
@pytest.mark.parametrize("approved", [False, True])
async def test_partial_history_freezes_accepted_output_before_metadata(streaming, kind, approved):
    from .model_test_helpers import get_exact_output_stream_step
    from .test_native_tool_failure_history import _native_tool

    extracting = asyncio.Event()
    release = asyncio.Event()
    settled = asyncio.Event()
    effects = []

    async def extract(context):
        extracting.set()
        try:
            # Deliberately finish after cancellation and failed-run publication.
            while not release.is_set():
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    # Exercise a callback that outlives cancellation and publication.
                    pass
            context.raw_item["output"] = "extractor-local mutation"
            if kind == "function":
                context.output["ticket"]["status"] = "mutated after publication"
            return {"ticket": "T-1"}
        finally:
            settled.set()

    @tool_output_guardrail
    async def record_output(data):
        return ToolGuardrailFunctionOutput.allow(output_info=data.output)

    @tool(
        custom_data_extractor=extract,
        needs_approval=approved,
        tool_output_guardrails=[record_output],
    )
    async def create_ticket() -> dict[str, Any]:
        effects.append("ticket")
        return {"ticket": {"status": "created"}}

    @tool(failure_error_function=None, needs_approval=approved)
    async def fail() -> str:
        await extracting.wait()
        raise ValueError("synthetic sibling failure")

    if kind == "native":
        completed_tool, completed_call = _native_tool("custom", extract, effects)
        completed_tool.needs_approval = approved
        expected_output = "completed"
    else:
        completed_tool = create_ticket
        completed_call = function_call("create_ticket", {}, call_id="ticket")
        expected_output = "{'ticket': {'status': 'created'}}"
    calls = [completed_call, function_call("fail", {}, call_id="fail")]
    model = ScriptedModel(
        [
            get_exact_output_stream_step(calls) if streaming and not approved else calls,
            [assistant_message("done")],
        ]
    )
    agent = Agent(name="metadata", model=model, tools=[completed_tool, fail])
    session = SQLiteSession("pending-metadata")
    result = None
    state = None
    outputs = []
    run_input = "go"
    try:
        if approved:
            interrupted = await Runner.run(agent, run_input, session=session)
            state = interrupted.to_state()
            for item in interrupted.interruptions:
                state.approve(item)
            run_input = state
        with pytest.raises((UserError, ValueError), match="synthetic sibling failure") as caught:
            if streaming:
                result = Runner.run_streamed(agent, run_input, session=session)
                async for event in result.stream_events():
                    if (
                        event.type == "run_item_stream_event"
                        and event.item.type == "tool_call_output_item"
                    ):
                        outputs.append(event.item)
            else:
                await Runner.run(agent, run_input, session=session)
        assert len(effects) == 1
        assert not settled.is_set()
        if state is not None:
            items = state._generated_items
            if isinstance(caught.value, AgentsException):
                assert caught.value.run_data is not None
                assert any(
                    item.type == "tool_call_output_item" for item in caught.value.run_data.new_items
                )
            if result is not None:
                assert any(item.type == "tool_call_output_item" for item in result.new_items)
        else:
            assert caught.value.run_data is not None
            items = caught.value.run_data.new_items
        accepted = [item for item in items if item.type == "tool_call_output_item"]
        assert len(accepted) == 1
        assert accepted[0].raw_item["output"] == expected_output
        assert accepted[0].custom_data is None
        if kind == "function":
            assert accepted[0].output == {"ticket": {"status": "created"}}
        if not approved:
            saved = await session.get_items()
            assert saved[-1]["output"] == expected_output
            if result is not None:
                assert len(outputs) == 1
                state = result.to_state()
        serialized = state.to_json() if state is not None else None
        if kind == "function":
            if result is not None:
                assert get_tool_executions(result) == (
                    ToolExecutionRecord("ticket", "create_ticket", "succeeded"),
                    ToolExecutionRecord("fail", "fail", "failed"),
                )
            guardrail_results = (
                state._tool_output_guardrail_results
                if state is not None
                else cast(Any, caught.value.run_data).tool_output_guardrail_results
            )
            assert guardrail_results[0].guardrail is record_output
        release.set()
        await asyncio.wait_for(settled.wait(), 2)
        # Let the extractor's owner perform its assignment after extract() returns.
        await asyncio.sleep(0)
        assert accepted[0].custom_data is None
        if kind == "function":
            assert accepted[0].output == {"ticket": {"status": "created"}}
        assert accepted[0].raw_item["output"] == expected_output
        if kind == "function":
            assert guardrail_results[0].output.output_info == {"ticket": {"status": "created"}}
        if state is not None:
            assert state.to_json() == serialized
            restored = await RunState.from_json(agent, serialized)
            restored_output = next(
                item for item in restored._generated_items if item.type == "tool_call_output_item"
            )
            assert restored_output.custom_data is None
            if kind == "function":
                assert restored_output.output == {"ticket": {"status": "created"}}
        if not approved:
            assert await session.get_items() == saved
            if outputs:
                assert outputs[0].custom_data is None
            continuation = await Runner.run(agent, "continue", session=session)
            assert continuation.final_output == "done"
            assert len(effects) == 1
    finally:
        release.set()
        if extracting.is_set():
            await asyncio.wait_for(settled.wait(), 2)
        session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("scoped", [False, True], ids=["ordinary", "opt-in"])
@pytest.mark.parametrize(
    "verdict", ["pass", "reject", "error", "cancel", "cancel_at_verdict", "tool_cancel"]
)
async def test_nonstreamed_partial_history_waits_for_input_verdict(monkeypatch, verdict, scoped):
    from agents import run as runner_module

    completed = asyncio.Event()
    release = asyncio.Event()
    waiting = asyncio.Event()
    guardrail_exited = asyncio.Event()
    judging = asyncio.Event()
    decisions: list[str] = []
    effects: list[str] = []
    verdict_task: asyncio.Task[Any] | None = None
    track = runner_module.track_input_guardrail_task

    def track_verdict(task: asyncio.Task[Any]) -> None:
        nonlocal verdict_task
        verdict_task = task
        track(task)

    monkeypatch.setattr(runner_module, "track_input_guardrail_task", track_verdict)
    original_wait = asyncio.wait

    async def observe_wait(tasks, *args, **kwargs):
        if len(tasks) == 1 and verdict_task in tasks:
            waiting.set()
        return await original_wait(tasks, *args, **kwargs)

    monkeypatch.setattr(asyncio, "wait", observe_wait)

    async def decide(call):
        judging.set()
        await release.wait()
        return ModelStep(output=[assistant_message(verdict)])

    judge = Agent(name="judge", model=ScriptedModel([ModelStep.respond(decide)]))

    @input_guardrail
    async def delayed(context, agent, input):
        try:
            decision = (await Runner.run(judge, input)).final_output
            decisions.append(decision)
            if decision == "error":
                raise ValueError("synthetic verdict failure")
            return GuardrailFunctionOutput(
                output_info="checked", tripwire_triggered=decision == "reject"
            )
        finally:
            guardrail_exited.set()

    @tool
    async def done() -> str:
        effects.append("published")
        return "completed"

    @tool(failure_error_function=None)
    async def fail() -> str:
        await judging.wait()
        await completed.wait()
        if verdict == "tool_cancel":
            raise asyncio.CancelledError("synthetic sibling failure")
        raise ValueError("synthetic sibling failure")

    class Hooks(RunHooks):
        async def on_tool_end(self, context, agent, tool, result):
            completed.set()

    agent = Agent(
        name="admission",
        tools=[done, fail],
        input_guardrails=[delayed],
        model=ScriptedModel(
            [[function_call("done", {}, call_id="done"), function_call("fail", {}, call_id="fail")]]
        ),
    )
    session = SQLiteSession("nonstreamed-delayed-verdict")

    async def run():
        return await Runner.run(agent, "go", session=session, hooks=Hooks())

    run_task = asyncio.create_task(_run_with_cancellation(run) if scoped else run())
    waiting_task = asyncio.create_task(waiting.wait())
    try:
        await original_wait(
            (run_task, waiting_task), timeout=5, return_when=asyncio.FIRST_COMPLETED
        )
        assert waiting.is_set()
        assert not run_task.done()
        assert _shape(await session.get_items()) == ["user"]
        if verdict in ("cancel", "cancel_at_verdict"):
            if verdict == "cancel_at_verdict":
                assert verdict_task is not None
                verdict_task.add_done_callback(lambda _: run_task.cancel())
                release.set()
            else:
                run_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await run_task
        else:
            release.set()
            error_type = asyncio.CancelledError if verdict == "tool_cancel" else UserError
            with pytest.raises(
                error_type, match=None if verdict == "tool_cancel" else "synthetic sibling failure"
            ) as caught:
                await run_task
            expected = (
                ["function_call:done", "function_call_output:done"]
                if verdict in ("pass", "tool_cancel")
                else []
            )
            if isinstance(caught.value, UserError):
                assert caught.value.run_data is not None
                assert (
                    _shape([item.to_input_item() for item in caught.value.run_data.new_items])
                    == expected
                )
        assert guardrail_exited.is_set()
        assert decisions == ([] if verdict == "cancel" else [verdict])
        assert effects == ["published"]
        expected = (
            ["function_call:done", "function_call_output:done"]
            if verdict in ("pass", "tool_cancel")
            else []
        )
        assert _shape(await session.get_items()) == ["user", *expected]
    finally:
        release.set()
        for task in (run_task, waiting_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(run_task, waiting_task, return_exceptions=True)
        session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("guarded_terminal", [False, True])
async def test_approved_failure_diagnostics_preserve_retry_boundary(streaming, guarded_terminal):
    from agents import output_guardrail

    completed = asyncio.Event()
    effects = []
    failures = 0

    @tool(needs_approval=True)
    async def create_ticket() -> str:
        effects.append("ticket")
        return "ticket T-1"

    @tool(needs_approval=True)
    async def flaky() -> str:
        await completed.wait()
        return "done"

    class Hooks(RunHooks):
        async def on_tool_end(self, context, agent, tool, result):
            nonlocal failures
            if tool.name == "create_ticket":
                completed.set()
            else:
                failures += 1
                raise ValueError("post-output hook failure")

    @output_guardrail
    async def accept(context, agent, output):
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    model = ScriptedModel(
        [
            [
                function_call("create_ticket", {}, call_id="ticket"),
                function_call("flaky", {}, call_id="flaky"),
            ],
            [assistant_message("finished")],
        ]
    )
    agent = Agent(
        name="approved",
        model=model,
        tools=[create_ticket, flaky],
        tool_use_behavior="stop_on_first_tool" if guarded_terminal else "run_llm_again",
        output_guardrails=[accept] if guarded_terminal else [],
    )
    session = SQLiteSession("approved-failure-diagnostics")
    try:
        parked = await Runner.run(agent, "go", session=session)
        state = parked.to_state()
        for interruption in parked.interruptions:
            state.approve(interruption)
        with pytest.raises(UserError) as caught:
            if streaming:
                result = Runner.run_streamed(agent, state, session=session, hooks=Hooks())
                async for _ in result.stream_events():
                    pass
            else:
                await Runner.run(agent, state, session=session, hooks=Hooks())
        assert caught.value.run_data is not None
        public_outputs = [
            i for i in caught.value.run_data.new_items if i.type == "tool_call_output_item"
        ]
        assert len(public_outputs) == (0 if guarded_terminal else 2)
        if streaming:
            state = result.to_state()
        restored = await RunState.from_json(agent, state.to_json())
        retried = await Runner.run(agent, restored, session=session, hooks=Hooks())
        assert retried.final_output == ("ticket T-1" if guarded_terminal else "finished")
        assert effects == ["ticket"]
        assert failures == 1
        saved_outputs = [
            i for i in await session.get_items() if i.get("type") == "function_call_output"
        ]
        assert [i["call_id"] for i in saved_outputs] == ["ticket", "flaky"]
    finally:
        session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("failure", ["tool_hook", "agent_hook", "sibling"])
async def test_fresh_guarded_terminal_failure_keeps_output_private(streaming, failure):
    from agents import output_guardrail

    completed = asyncio.Event()
    guardrail_outputs = []

    @tool
    async def guarded() -> str:
        return "synthetic guarded output"

    @tool(failure_error_function=None)
    async def sibling() -> str:
        await completed.wait()
        raise ValueError("synthetic failure")

    @output_guardrail
    async def reject(context, agent, output):
        guardrail_outputs.append(output)
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    class Hooks(RunHooks):
        async def on_tool_end(self, context, agent, tool, result):
            if tool.name == "guarded":
                completed.set()
                if failure == "tool_hook":
                    raise UserError("synthetic failure")

        async def on_agent_end(self, context, agent, output):
            if failure == "agent_hook":
                raise UserError("synthetic failure")

    calls = [function_call("guarded", {}, call_id="guarded")]
    if failure == "sibling":
        calls.append(function_call("sibling", {}, call_id="sibling"))
    agent = Agent(
        name="guarded-terminal",
        model=ScriptedModel([calls]),
        tools=[guarded, sibling],
        tool_use_behavior="stop_on_first_tool",
        output_guardrails=[reject],
    )
    session = SQLiteSession("fresh-guarded-failure")
    try:
        with pytest.raises(UserError, match="synthetic failure") as caught:
            if streaming:
                result = Runner.run_streamed(agent, "go", session=session, hooks=Hooks())
                async for event in result.stream_events():
                    if event.type == "run_item_stream_event":
                        assert event.item.type != "tool_call_output_item"
            else:
                await Runner.run(agent, "go", session=session, hooks=Hooks())
        assert guardrail_outputs == []
        assert caught.value.run_data is not None
        assert caught.value.run_data.new_items == []
        assert _shape(await session.get_items()) == ["user"]
        if streaming:
            assert result.new_items == []
            assert result.to_state()._generated_items == []
    finally:
        session.close()


@pytest.mark.asyncio
async def test_selected_tool_error_survives_completed_task_guardrail_race(monkeypatch):
    import agents.run_internal.tool_execution as execution

    selected = asyncio.Event()
    entered = asyncio.Event()
    release = asyncio.Event()
    original_drain = execution._FunctionToolBatchExecutor._raise_failure_after_draining_siblings
    original_gather = asyncio.gather
    observed_completed = False

    async def observe_selection(self, failure):
        selected.set()
        return await original_drain(self, failure)

    def delayed_delivery(*tasks, **kwargs):
        names = {t.get_coro().__name__ for t in tasks if isinstance(t, asyncio.Task)}
        if names == {"run_input_guardrails", "preserve_tool_task_cancellation"}:

            async def deliver_after_completion():
                nonlocal observed_completed
                try:
                    return await original_gather(*tasks, **kwargs)
                except ValueError:
                    # Hold delivery of the guardrail error until sibling teardown
                    # finishes, reproducing a scheduler delay at the Runner boundary.
                    await original_gather(*tasks, return_exceptions=True)
                    observed_completed = all(t.done() for t in tasks)
                    raise

            return asyncio.create_task(deliver_after_completion())
        return original_gather(*tasks, **kwargs)

    monkeypatch.setattr(
        execution._FunctionToolBatchExecutor,
        "_raise_failure_after_draining_siblings",
        observe_selection,
    )
    monkeypatch.setattr(asyncio, "gather", delayed_delivery)

    @tool
    async def completed() -> str:
        return "done"

    @tool(failure_error_function=None)
    async def fail() -> str:
        await entered.wait()
        raise ValueError("primary tool failure")

    class Hooks(RunHooks):
        async def on_tool_end(self, context, agent, tool, result):
            entered.set()
            await release.wait()

    @input_guardrail
    async def late_error(context, agent, input):
        await selected.wait()
        release.set()
        raise ValueError("secondary guardrail failure")

    agent = Agent(
        name="race",
        tools=[completed, fail],
        input_guardrails=[late_error],
        model=ScriptedModel(
            [
                [
                    function_call("completed", {}, call_id="done"),
                    function_call("fail", {}, call_id="fail"),
                ]
            ]
        ),
    )
    with pytest.raises(UserError, match="primary tool failure"):
        await Runner.run(agent, "go", hooks=Hooks())
    assert observed_completed


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("wrapped", [False, True])
async def test_failure_snapshot_preserves_opaque_output_identity(streaming, wrapped):
    class ApplicationValue:
        def __deepcopy__(self, memo):
            raise AssertionError("Opaque application output must not be deep-copied")

    value = ApplicationValue()
    tool_output = {"opaque": value, "status": ["created"]} if wrapped else value

    @tool
    async def completed() -> Any:
        return tool_output

    class Hooks(RunHooks):
        async def on_tool_end(self, context, agent, tool, result):
            raise UserError("synthetic end-hook failure")

    agent = Agent(
        name="opaque",
        tools=[completed],
        model=ScriptedModel([[function_call("completed", {}, call_id="opaque")]]),
    )
    with pytest.raises(UserError, match="synthetic end-hook failure") as caught:
        if streaming:
            result = Runner.run_streamed(agent, "go", hooks=Hooks())
            async for _ in result.stream_events():
                pass
        else:
            await Runner.run(agent, "go", hooks=Hooks())
    assert caught.value.run_data is not None
    output = next(i for i in caught.value.run_data.new_items if i.type == "tool_call_output_item")
    if wrapped:
        tool_output["status"].append("late mutation")
        assert output.output["status"] == ["created"]
        assert output.output["opaque"] is value
    else:
        assert output.output is value


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_approved_mutable_snapshot_recovery_uses_publication_value(streaming):
    extracting = asyncio.Event()
    release = asyncio.Event()
    settled = asyncio.Event()
    effects = []

    async def extract(context):
        extracting.set()
        try:
            while not release.is_set():
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    # Model a finalizer that finishes after the bounded failure drain.
                    pass
            context.output["ticket"]["status"] = "late mutation"
        finally:
            settled.set()

    @tool(needs_approval=True, custom_data_extractor=extract)
    async def create_ticket() -> dict[str, Any]:
        effects.append("ticket")
        return {"ticket": {"status": "created"}}

    @tool(needs_approval=True)
    async def audit() -> str:
        await extracting.wait()
        effects.append("audit")
        return "recorded"

    class Hooks(RunHooks):
        async def on_tool_end(self, context, agent, tool, result):
            if tool.name == "audit":
                raise UserError("synthetic post-output failure")

    agent = Agent(
        name="approval",
        tools=[create_ticket, audit],
        tool_use_behavior="stop_on_first_tool",
        model=ScriptedModel(
            [
                [
                    function_call("create_ticket", {}, call_id="ticket"),
                    function_call("audit", {}, call_id="audit"),
                ]
            ]
        ),
    )
    session = SQLiteSession("mutable-recovery")
    try:
        parked = await Runner.run(agent, "go", session=session)
        state = parked.to_state()
        for item in parked.interruptions:
            state.approve(item)
        with pytest.raises(UserError, match="synthetic post-output failure"):
            if streaming:
                result = Runner.run_streamed(agent, state, session=session, hooks=Hooks())
                async for _ in result.stream_events():
                    pass
            else:
                await Runner.run(agent, state, session=session, hooks=Hooks())
        if streaming:
            state = result.to_state()
        serialized = state.to_json()
        release.set()
        await asyncio.wait_for(settled.wait(), 2)
        await asyncio.sleep(0)
        assert state.to_json() == serialized
        restored = await RunState.from_json(agent, serialized)
        recovered = await Runner.run(agent, restored, session=session)
        assert recovered.final_output == "{'ticket': {'status': 'created'}}"
        assert effects == ["ticket", "audit"]
    finally:
        release.set()
        if extracting.is_set():
            await asyncio.wait_for(settled.wait(), 2)
        session.close()


@pytest.mark.asyncio
async def test_nonstreamed_tool_failure_without_output_cancels_pending_input_guardrail():
    guardrail_started = asyncio.Event()
    guardrail_cancelled = asyncio.Event()
    release = asyncio.Event()

    @input_guardrail
    async def slow_check(context, agent, input):
        guardrail_started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            guardrail_cancelled.set()
            raise
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    @tool(failure_error_function=None)
    async def fail() -> str:
        await guardrail_started.wait()
        raise ValueError("primary tool failure without output")

    agent = Agent(
        name="no-partial-history",
        tools=[fail],
        input_guardrails=[slow_check],
        model=ScriptedModel([[function_call("fail", {}, call_id="failed")]]),
    )
    session = SQLiteSession("no-partial-history")
    task = asyncio.create_task(Runner.run(agent, "go", session=session))
    try:
        with pytest.raises(UserError, match="primary tool failure without output") as caught:
            await asyncio.wait_for(task, timeout=2)
        assert guardrail_cancelled.is_set()
        assert caught.value.run_data is not None
        assert caught.value.run_data.new_items == []
        assert _shape(await session.get_items()) == ["user"]
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("shape", ["single", "list", "tuple"])
async def test_approved_live_snapshot_preserves_structured_output_type(streaming, shape):
    output = ToolOutputText(text="ticket created")
    effects = []

    @tool(needs_approval=True)
    async def create_ticket() -> Any:
        effects.append("ticket")
        return output if shape == "single" else [output] if shape == "list" else (output,)

    async def finish(context, results):
        recovered_output = results[0].output
        if shape != "single":
            assert type(recovered_output) is (list if shape == "list" else tuple)
            recovered_output = recovered_output[0]
        return ToolsToFinalOutputResult(is_final_output=True, final_output=recovered_output.text)

    class Hooks(RunHooks):
        async def on_tool_end(self, context, agent, tool, result):
            raise UserError("synthetic end-hook failure")

    agent = Agent(
        name="typed-recovery",
        tools=[create_ticket],
        tool_use_behavior=finish,
        model=ScriptedModel([[function_call("create_ticket", {}, call_id="ticket")]]),
    )
    session = SQLiteSession("typed-recovery")
    try:
        parked = await Runner.run(agent, "go", session=session)
        state = parked.to_state()
        state.approve(parked.interruptions[0])
        with pytest.raises(UserError, match="synthetic end-hook failure"):
            if streaming:
                result = Runner.run_streamed(agent, state, session=session, hooks=Hooks())
                async for _ in result.stream_events():
                    pass
            else:
                await Runner.run(agent, state, session=session, hooks=Hooks())
        serialized = state.to_json()
        # Retry the same Python state without passing through JSON serialization.
        output.text = "late mutation"
        assert state.to_json() == serialized
        recovered = await Runner.run(agent, state, session=session)
        assert recovered.final_output == "ticket created"
        assert effects == ["ticket"]
    finally:
        session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("runner", ["streamed", "nonstreamed", "scoped"])
@pytest.mark.parametrize("wrapped", [False, True])
async def test_cyclic_completed_output_preserves_selected_failure_and_history(runner, wrapped):
    completed = asyncio.Event()
    value: dict[str, Any] = {"status": ["created"]}
    tool_output = (value,) if wrapped else value
    # The additional scoped checkpoint must handle depths the SDK can serialize.
    depth = 310 if runner == "scoped" else 1
    node = value
    for _ in range(depth):
        child: dict[str, Any] = {}
        node["children"] = [child]
        node = child
    node["parent"] = tool_output

    @tool
    async def create_ticket() -> Any:
        return tool_output

    @tool(failure_error_function=None)
    async def fail() -> str:
        await completed.wait()
        raise ValueError("selected sibling failure")

    class Hooks(RunHooks):
        async def on_tool_end(self, context, agent, tool, result):
            if tool.name == "create_ticket":
                completed.set()

    agent = Agent(
        name="cyclic-result",
        tools=[create_ticket, fail],
        model=ScriptedModel(
            [
                [
                    function_call("create_ticket", {}, call_id="ticket"),
                    function_call("fail", {}, call_id="fail"),
                ]
            ]
        ),
    )
    session = SQLiteSession("cyclic-result")
    try:
        with pytest.raises(UserError, match="selected sibling failure") as caught:
            if runner == "scoped":
                await _run_with_cancellation(
                    lambda: Runner.run(agent, "go", session=session, hooks=Hooks())
                )
            elif runner == "streamed":
                result = Runner.run_streamed(agent, "go", session=session, hooks=Hooks())
                async for _ in result.stream_events():
                    pass
            else:
                await Runner.run(agent, "go", session=session, hooks=Hooks())
        assert caught.value.run_data is not None
        output = next(
            i for i in caught.value.run_data.new_items if i.type == "tool_call_output_item"
        )
        snapshot = output.output
        assert snapshot is not tool_output
        copied_value = snapshot[0] if wrapped else snapshot
        node = copied_value
        for _ in range(depth):
            node = node["children"][0]
        assert node["parent"] is snapshot
        value["status"].append("late mutation")
        assert copied_value["status"] == ["created"]
        assert _shape(await session.get_items()) == [
            "user",
            "function_call:ticket",
            "function_call_output:ticket",
        ]
    finally:
        session.close()
