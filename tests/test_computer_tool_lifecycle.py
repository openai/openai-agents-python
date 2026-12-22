from __future__ import annotations

import asyncio
import logging
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from openai.types.responses import ResponseOutputMessage, ResponseOutputText
from openai.types.responses.response_computer_tool_call import (
    ActionScreenshot,
    ResponseComputerToolCall,
)
from openai.types.responses.response_input_param import ComputerCallOutput

import agents._debug as _debug
from agents import (
    Agent,
    ComputerProvider,
    ComputerTool,
    GuardrailFunctionOutput,
    InputGuardrail,
    RunConfig,
    RunContextWrapper,
    RunHooks,
    Runner,
    ToolCallOutputItem,
    TResponseInputItem,
    UserError,
    dispose_resolved_computers,
    resolve_computer,
)
from agents.computer import AsyncComputer, Button, Computer, Environment
from agents.decorators import tool as agent_tool
from agents.models.openai_responses import Converter
from agents.run import CallModelData, ModelInputData
from agents.testing import ModelCall, ModelStep, ScriptedModel, function_call
from agents.tool_context import ToolContext
from tests.memory.test_session_context_wrapper import ContextAwareSession, TenantContext
from tests.model_test_helpers import get_exact_output_stream_step


class FakeComputer(Computer):
    def __init__(self, label: str = "computer", dimensions: tuple[int, int] = (1, 1)) -> None:
        self.label = label
        self._dimensions = dimensions

    @property
    def environment(self) -> Environment:
        return "mac"

    @property
    def dimensions(self) -> tuple[int, int]:
        return self._dimensions

    def screenshot(self) -> str:
        return "img"

    def click(self, x: int, y: int, button: Button) -> None:
        return None

    def double_click(self, x: int, y: int) -> None:
        return None

    def scroll(self, x: int, y: int, scroll_x: int, scroll_y: int) -> None:
        return None

    def type(self, text: str) -> None:
        return None

    def wait(self) -> None:
        return None

    def move(self, x: int, y: int) -> None:
        return None

    def keypress(self, keys: list[str]) -> None:
        return None

    def drag(self, path: list[tuple[int, int]]) -> None:
        return None


@pytest.mark.asyncio
@pytest.mark.parametrize("redacted", [True, False])
async def test_dispose_computer_failure_respects_tool_data_policy(
    monkeypatch, caplog, redacted: bool
) -> None:
    monkeypatch.setattr(_debug, "DONT_LOG_TOOL_DATA", redacted)

    async def dispose(**_kwargs: Any) -> None:
        raise RuntimeError("SECRET_COMPUTER_DISPOSE_FAILURE")

    tool = ComputerTool(
        computer=ComputerProvider[FakeComputer](
            create=AsyncMock(return_value=FakeComputer()),
            dispose=dispose,
        )
    )
    ctx = RunContextWrapper(context=None)
    await resolve_computer(tool=tool, run_context=ctx)

    with caplog.at_level(logging.WARNING, logger="openai.agents"):
        await dispose_resolved_computers(run_context=ctx)

    assert "Failed to dispose computer for run context" in caplog.text
    assert ("SECRET_COMPUTER_DISPOSE_FAILURE" not in caplog.text) is redacted


def _make_message(text: str) -> ResponseOutputMessage:
    return ResponseOutputMessage(
        id="msg-1",
        content=[ResponseOutputText(annotations=[], text=text, type="output_text")],
        role="assistant",
        status="completed",
        type="message",
    )


def _screenshot_call() -> ResponseComputerToolCall:
    return ResponseComputerToolCall(
        id="computer-call",
        type="computer_call",
        action=ActionScreenshot(type="screenshot"),
        call_id="computer-call",
        pending_safety_checks=[],
        status="completed",
    )


def test_fake_computer_implements_interface() -> None:
    computer = FakeComputer("iface")

    computer.screenshot()
    computer.click(0, 0, "left")
    computer.double_click(0, 0)
    computer.scroll(0, 0, 1, 1)
    computer.type("hello")
    computer.wait()
    computer.move(1, 1)
    computer.keypress(["enter"])
    computer.drag([(0, 0), (1, 1)])


@pytest.mark.asyncio
async def test_resolve_computer_per_run_context() -> None:
    counter = 0

    async def create_computer(*_: Any, **__: Any) -> FakeComputer:
        nonlocal counter
        counter += 1
        return FakeComputer(label=f"computer-{counter}")

    tool = ComputerTool(computer=create_computer)
    ctx_a = RunContextWrapper(context=None)
    ctx_b = RunContextWrapper(context=None)

    comp_a1 = await resolve_computer(tool=tool, run_context=ctx_a)
    comp_a2 = await resolve_computer(tool=tool, run_context=ctx_a)
    comp_b1 = await resolve_computer(tool=tool, run_context=ctx_b)

    assert comp_a1 is comp_a2
    assert comp_a1 is not comp_b1
    assert tool.computer is comp_b1
    assert counter == 2

    await dispose_resolved_computers(run_context=ctx_a)
    comp_a3 = await resolve_computer(tool=tool, run_context=ctx_a)

    assert comp_a3 is not comp_a1
    assert counter == 3
    await dispose_resolved_computers(run_context=ctx_b)
    await dispose_resolved_computers(run_context=ctx_a)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "cancel_waiter", "cancel_creator", "failure"])
async def test_concurrent_computer_resolution(outcome: str) -> None:
    ctx = RunContextWrapper(context=None)
    creating = asyncio.Event()
    waiting = asyncio.Event()
    release = asyncio.Event()
    attempts = 0
    disposed: list[FakeComputer] = []

    async def create(*, run_context: RunContextWrapper[Any]) -> FakeComputer:
        nonlocal attempts
        attempts += 1
        creating.set()
        await release.wait()
        if outcome == "failure" and attempts == 1:
            raise RuntimeError("creation failed")
        return FakeComputer()

    def dispose(*, run_context: RunContextWrapper[Any], computer: FakeComputer) -> None:
        disposed.append(computer)

    tool = ComputerTool(computer=ComputerProvider(create=create, dispose=dispose))

    async def wait_for_computer() -> Computer | AsyncComputer:
        waiting.set()
        return await resolve_computer(tool=tool, run_context=ctx)

    creator = asyncio.create_task(resolve_computer(tool=tool, run_context=ctx))
    await creating.wait()
    waiter = asyncio.create_task(wait_for_computer())
    try:
        await waiting.wait()
        assert attempts == 1
        if outcome == "cancel_waiter":
            waiter.cancel()
        elif outcome == "cancel_creator":
            creator.cancel()
    finally:
        release.set()
        await asyncio.gather(creator, waiter, return_exceptions=True)

    if outcome == "failure":
        with pytest.raises(RuntimeError, match="creation failed"):
            creator.result()
    elif outcome == "cancel_creator":
        assert creator.cancelled()
    elif outcome == "cancel_waiter":
        assert waiter.cancelled()
    else:
        assert creator.result() is waiter.result()

    computer = creator.result() if waiter.cancelled() else waiter.result()
    assert await resolve_computer(tool=tool, run_context=ctx) is computer
    assert attempts == (2 if outcome in ("failure", "cancel_creator") else 1)
    await dispose_resolved_computers(run_context=ctx)
    await dispose_resolved_computers(run_context=ctx)
    assert disposed == [computer]


@pytest.mark.asyncio
async def test_computer_provider_cannot_wait_on_its_own_initialization() -> None:
    ctx = RunContextWrapper(context=None)

    async def create(*, run_context: RunContextWrapper[Any]) -> FakeComputer:
        nonlocal called
        if not called:
            called = True
            # A delegated call would otherwise wait for the provider that is awaiting it.
            await asyncio.create_task(resolve_computer(tool=tool, run_context=run_context))
        return FakeComputer()

    called = False
    tool = ComputerTool(computer=create)
    with pytest.raises(UserError, match="own initialization"):
        await asyncio.wait_for(resolve_computer(tool=tool, run_context=ctx), timeout=5)
    assert isinstance(await resolve_computer(tool=tool, run_context=ctx), FakeComputer)
    await dispose_resolved_computers(run_context=ctx)


@pytest.mark.asyncio
async def test_runner_disposes_computer_after_run() -> None:
    created = FakeComputer("created")
    create = AsyncMock(return_value=created)
    dispose = AsyncMock()

    tool = ComputerTool(computer=ComputerProvider[FakeComputer](create=create, dispose=dispose))
    model = ScriptedModel(steps=[[_make_message("done")]])
    agent = Agent(name="ComputerAgent", model=model, tools=[tool])

    result = await Runner.run(agent, "hello")

    assert result.final_output == "done"
    create.assert_awaited_once()
    dispose.assert_awaited_once()
    dispose.assert_awaited_with(run_context=result.context_wrapper, computer=created)
    resolved_tool = cast(ComputerTool[Any], model.calls[-1].tools[0])
    assert resolved_tool is not tool
    assert resolved_tool.computer is created


@pytest.mark.asyncio
async def test_runner_preserves_concrete_computer_tool_identity_for_hooks() -> None:
    class IdentityHooks(RunHooks[Any]):
        def __init__(self) -> None:
            self.started: list[Any] = []
            self.ended: list[Any] = []

        async def on_tool_start(
            self, context: RunContextWrapper[Any], agent: Agent[Any], tool: Any
        ) -> None:
            self.started.append(tool)

        async def on_tool_end(
            self,
            context: RunContextWrapper[Any],
            agent: Agent[Any],
            tool: Any,
            result: object,
        ) -> None:
            self.ended.append(tool)

    tool = ComputerTool(computer=FakeComputer("concrete"))
    model = ScriptedModel([[_screenshot_call()], [_make_message("done")]])
    agent = Agent(name="ComputerAgent", model=model, tools=[tool])
    hooks = IdentityHooks()

    result = await Runner.run(agent, "hello", hooks=hooks)

    assert result.final_output == "done"
    assert bool(model.calls)
    assert model.calls[0].tools[0] is tool
    assert hooks.started == [tool]
    assert hooks.ended == [tool]


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True], ids=["run", "run_streamed"])
async def test_call_model_input_filter_preserves_computer_screenshot(streamed: bool) -> None:
    original = "data:image/png;base64,img"
    replacement = "data:image/png;base64,filtered"

    def redact(data: CallModelData[Any]) -> ModelInputData:
        for item in data.model_data.input:
            if item.get("type") == "computer_call_output":
                cast(ComputerCallOutput, item)["output"]["image_url"] = replacement
        return data.model_data

    def screenshot(items: list[TResponseInputItem]) -> str | None:
        (item,) = [item for item in items if item.get("type") == "computer_call_output"]
        return cast(ComputerCallOutput, item)["output"].get("image_url")

    call = _screenshot_call()
    model = ScriptedModel(
        [get_exact_output_stream_step([call]) if streamed else [call], [_make_message("done")]]
    )
    agent = Agent(name="ComputerAgent", model=model, tools=[ComputerTool(computer=FakeComputer())])
    config = RunConfig(call_model_input_filter=redact)
    if streamed:
        result = Runner.run_streamed(agent, "Take a screenshot.", run_config=config)
        async for _ in result.stream_events():
            pass
    else:
        result = await Runner.run(agent, "Take a screenshot.", run_config=config)

    assert screenshot(model.calls[-1].input) == replacement
    (recorded,) = [item for item in result.new_items if isinstance(item, ToolCallOutputItem)]
    assert cast(ComputerCallOutput, recorded.raw_item)["output"].get("image_url") == original
    assert screenshot(result.to_input_list()) == original
    replay = result.to_input_list(mode="normalized")
    assert screenshot(replay) == original

    model.enqueue([_make_message("follow-up")])
    await Runner.run(agent, [*replay, {"role": "user", "content": "Describe the screenshot."}])
    assert screenshot(model.calls[-1].input) == original


@pytest.mark.asyncio
async def test_concurrent_runs_keep_computer_provider_instances_isolated() -> None:
    created: list[FakeComputer] = []
    disposed: list[FakeComputer] = []

    async def create(*_: Any, **__: Any) -> FakeComputer:
        computer = FakeComputer(
            label=f"computer-{len(created) + 1}",
            dimensions=(1001 + len(created), 700),
        )
        created.append(computer)
        return computer

    async def dispose(*_: Any, computer: FakeComputer, **__: Any) -> None:
        disposed.append(computer)

    entered_model = [asyncio.Event(), asyncio.Event()]
    release_model = [asyncio.Event(), asyncio.Event()]
    serialized_widths: list[int] = []

    class GatedSerializationModel(ScriptedModel):
        def __init__(self) -> None:
            super().__init__(steps=[[_make_message("done")]])
            self.enqueue([_make_message("done")])
            self.call_count = 0

        async def get_response(
            self,
            system_instructions,
            input,
            model_settings,
            tools,
            output_schema,
            handoffs,
            tracing,
            *,
            previous_response_id,
            conversation_id,
            prompt,
        ):
            call_index = self.call_count
            self.call_count += 1
            entered_model[call_index].set()
            await release_model[call_index].wait()

            converted = Converter.convert_tools(
                tools=tools,
                handoffs=handoffs,
                model="computer-use-preview",
            )
            serialized_tool = cast(dict[str, Any], converted.tools[0])
            serialized_widths.append(cast(int, serialized_tool["display_width"]))

            return await super().get_response(
                system_instructions,
                input,
                model_settings,
                tools,
                output_schema,
                handoffs,
                tracing,
                previous_response_id=previous_response_id,
                conversation_id=conversation_id,
                prompt=prompt,
            )

    tool = ComputerTool(computer=ComputerProvider[FakeComputer](create=create, dispose=dispose))
    agent = Agent(name="ComputerAgent", model=GatedSerializationModel(), tools=[tool])
    run_config = RunConfig(tracing_disabled=True)

    task_a = asyncio.create_task(Runner.run(agent, "run-a", run_config=run_config))
    await entered_model[0].wait()
    task_b = asyncio.create_task(Runner.run(agent, "run-b", run_config=run_config))
    await entered_model[1].wait()

    release_model[0].set()
    result_a = await task_a
    release_model[1].set()
    result_b = await task_b

    assert result_a.final_output == "done"
    assert result_b.final_output == "done"
    assert serialized_widths == [1001, 1002]
    assert [computer.label for computer in created] == ["computer-1", "computer-2"]
    assert disposed == created


@pytest.mark.asyncio
@pytest.mark.parametrize("same_tool", [False, True])
@pytest.mark.parametrize("streamed", [False, True])
async def test_run_cannot_dispose_another_runs_computer_on_shared_context(
    same_tool: bool, streamed: bool
) -> None:
    context = RunContextWrapper(context=None)
    created: list[FakeComputer] = []
    disposed: list[FakeComputer] = []
    screenshots: list[FakeComputer] = []
    ready = asyncio.Event()
    resume = asyncio.Event()

    class Screen(FakeComputer):
        def screenshot(self) -> str:
            assert self not in disposed
            screenshots.append(self)
            return super().screenshot()

    def create(*, run_context: RunContextWrapper[Any]) -> FakeComputer:
        assert run_context is context
        created.append(Screen())
        return created[-1]

    def dispose(*, run_context: RunContextWrapper[Any], computer: FakeComputer) -> None:
        disposed.append(computer)

    async def take_screenshot(_call: ModelCall) -> list[ResponseComputerToolCall]:
        ready.set()
        await resume.wait()
        return [_screenshot_call()]

    tool = ComputerTool(computer=ComputerProvider(create=create, dispose=dispose))
    model = ScriptedModel([ModelStep.respond(take_screenshot), [_make_message("done")]])
    first = Agent(name="first", model=model, tools=[tool])
    other = Agent(
        name="other",
        model=ScriptedModel([[_make_message("other")]]),
        tools=[tool] if same_tool else [],
    )
    task = asyncio.create_task(Runner.run(first, "go", context=context))
    try:
        await asyncio.wait_for(ready.wait(), timeout=5)
        if streamed:
            stream = Runner.run_streamed(other, "go", context=context)
            async for _ in stream.stream_events():
                pass
            assert stream.final_output == "other"
        else:
            assert (await Runner.run(other, "go", context=context)).final_output == "other"
        assert len(created) == (2 if same_tool else 1)
        assert disposed == created[1:]
    finally:
        resume.set()
        result = await task

    assert result.final_output == "done"
    assert result.context_wrapper is context
    assert screenshots == [created[0]]
    assert disposed == created[1:] + [created[0]]


@pytest.mark.asyncio
async def test_pending_computer_is_shared_only_within_its_run() -> None:
    context = RunContextWrapper(context=None)
    creating = asyncio.Event()
    release = asyncio.Event()
    created: list[FakeComputer] = []
    disposed: list[FakeComputer] = []
    inspected: list[Computer | AsyncComputer] = []

    async def create(*, run_context: RunContextWrapper[Any]) -> FakeComputer:
        computer = FakeComputer()
        created.append(computer)
        if len(created) == 1:
            creating.set()
            await release.wait()
        return computer

    def dispose(*, run_context: RunContextWrapper[Any], computer: FakeComputer) -> None:
        disposed.append(computer)

    tool = ComputerTool(computer=ComputerProvider(create=create, dispose=dispose))

    async def inspect_screen(
        ctx: RunContextWrapper[Any], agent: Agent[Any], input: Any
    ) -> GuardrailFunctionOutput:
        inspected.append(await resolve_computer(tool=tool, run_context=ctx))
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    model = ScriptedModel([[_make_message("second")], [_make_message("first")]])
    agent = Agent(
        name="computer",
        model=model,
        tools=[tool],
        input_guardrails=[InputGuardrail(inspect_screen)],
    )
    stream = Runner.run_streamed(agent, "first", context=context)
    try:
        await asyncio.wait_for(creating.wait(), timeout=5)
        result = await asyncio.wait_for(Runner.run(agent, "second", context=context), timeout=5)
        assert result.final_output == "second"
        assert len(created) == 2
        assert disposed == inspected == [created[1]]
    finally:
        release.set()
        async for _ in stream.stream_events():
            pass

    assert stream.final_output == "first"
    assert inspected == disposed == [created[1], created[0]]
    assert [cast(ComputerTool[Any], call.tools[0]).computer for call in model.calls] == inspected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "streamed,fail_read,cancel_during_disposal",
    [
        (False, False, False),
        (True, False, False),
        (False, True, False),
        (True, True, False),
        (True, True, True),
    ],
)
async def test_computer_resolved_during_session_read(
    streamed: bool, fail_read: bool, cancel_during_disposal: bool
) -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    disposed: list[FakeComputer] = []

    async def close(*, run_context: RunContextWrapper[Any], computer: FakeComputer) -> None:
        if cancel_during_disposal:
            started.set()
            await release.wait()
        disposed.append(computer)

    create = AsyncMock(side_effect=lambda **kwargs: FakeComputer())
    dispose = AsyncMock(side_effect=close)
    tool = ComputerTool(computer=ComputerProvider[FakeComputer](create=create, dispose=dispose))

    class BrowserSession(ContextAwareSession):
        async def get_items(
            self, limit: int | None = None, *, wrapper: RunContextWrapper[Any] | None = None
        ) -> list[TResponseInputItem]:
            assert wrapper is not None
            self.screen = await resolve_computer(tool=tool, run_context=wrapper)
            if fail_read:
                raise RuntimeError("history unavailable")
            return []

    model = ScriptedModel([[_make_message("done")]])
    agent = Agent(name="browser", model=model, tools=[tool])
    context = RunContextWrapper(context=TenantContext("tenant"))
    session = BrowserSession()

    async def run() -> None:
        if streamed:
            result = Runner.run_streamed(agent, "go", context=context, session=session)
            if cancel_during_disposal:
                try:
                    await asyncio.wait_for(started.wait(), timeout=2)
                    result.cancel()
                finally:
                    release.set()
            async for _ in result.stream_events():
                pass
        else:
            await Runner.run(agent, "go", context=context, session=session)

    if fail_read:
        with pytest.raises(RuntimeError, match="history unavailable"):
            await run()
        assert not model.calls
    else:
        await run()
        assert cast(ComputerTool[Any], model.calls[0].tools[0]).computer is session.screen
    create.assert_awaited_once()
    dispose.assert_awaited_once_with(run_context=context, computer=session.screen)
    assert disposed == [session.screen]


def _preview_width(tool: ComputerTool[Any]) -> int:
    payload = Converter.convert_tools(tools=[tool], handoffs=[], model="computer-use-preview")
    return cast(int, cast(dict[str, Any], payload.tools[0])["display_width"])


@pytest.mark.asyncio
@pytest.mark.parametrize("run_owned", [True, False])
async def test_manual_preview_uses_the_computer_selected_by_the_function_tool(
    run_owned: bool,
) -> None:
    parent = RunContextWrapper(context=None)
    owned = FakeComputer(dimensions=(1024, 768))
    manual = FakeComputer(dimensions=(800, 600))
    replacement = FakeComputer(dimensions=(900, 600))
    dispose = AsyncMock()
    screen = ComputerTool(
        computer=ComputerProvider[FakeComputer](
            create=AsyncMock(
                side_effect=[owned, manual, replacement] if run_owned else [manual, replacement]
            ),
            dispose=dispose,
        )
    )

    def check_fallback() -> None:
        if run_owned:
            assert _preview_width(screen) == 1024
        else:
            with pytest.raises(UserError, match="not initialized"):
                _preview_width(screen)

    @agent_tool(failure_error_function=None)
    async def inspect_screen(ctx: ToolContext[Any]) -> str:
        assert await resolve_computer(tool=screen, run_context=ctx) is manual
        try:
            assert _preview_width(screen) == 800
            if run_owned:
                assert await resolve_computer(tool=screen, run_context=parent) is owned
                assert _preview_width(screen) == 1024
                assert await resolve_computer(tool=screen, run_context=ctx) is manual
                assert _preview_width(screen) == 800
        finally:
            await dispose_resolved_computers(run_context=ctx)
        dispose.assert_awaited_once_with(run_context=ctx, computer=manual)
        check_fallback()

        async def reacquire() -> None:
            assert await resolve_computer(tool=screen, run_context=ctx) is replacement
            assert _preview_width(screen) == 900

        # A sibling can reuse the wrapper without reviving this task's released selection.
        try:
            await asyncio.create_task(reacquire())
            check_fallback()
        finally:
            await dispose_resolved_computers(run_context=ctx)
        dispose.assert_awaited_with(run_context=ctx, computer=replacement)
        return "ok"

    model = ScriptedModel(
        [[function_call("inspect_screen", {}, call_id="inspect")], [_make_message("done")]]
    )
    agent = Agent(
        name="browser",
        model=model,
        tools=[screen, inspect_screen] if run_owned else [inspect_screen],
    )
    result = await Runner.run(agent, "go", context=parent)
    assert result.final_output == "done"
    assert dispose.await_count == (3 if run_owned else 2)
    if run_owned:
        dispose.assert_awaited_with(run_context=parent, computer=owned)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "start_before_cleanup,competing_caller", [(False, False), (True, False), (True, True)]
)
async def test_hook_task_resolving_after_run_is_released_by_caller(
    start_before_cleanup: bool,
    competing_caller: bool,
) -> None:
    wrapper = RunContextWrapper(context=None)
    started = asyncio.Event()
    finish = asyncio.Event()
    device = FakeComputer()
    standalone = FakeComputer()
    dispose = AsyncMock()

    async def create(*, run_context: RunContextWrapper[Any]) -> FakeComputer:
        if started.is_set():
            return standalone
        started.set()
        await finish.wait()
        return device

    tool = ComputerTool(computer=ComputerProvider(create=create, dispose=dispose))

    class BackgroundHooks(RunHooks[Any]):
        task: asyncio.Task[Computer | AsyncComputer]

        async def on_llm_end(
            self, context: RunContextWrapper[Any], agent: Agent[Any], response: Any
        ) -> None:
            assert context is wrapper

            async def acquire() -> Computer | AsyncComputer:
                if not start_before_cleanup:
                    await finish.wait()
                return await resolve_computer(tool=tool, run_context=context)

            self.task = asyncio.create_task(acquire())
            if start_before_cleanup:
                await started.wait()

    hooks = BackgroundHooks()
    agent = Agent(name="browser", model=ScriptedModel([[_make_message("done")]]))
    await Runner.run(agent, "go", context=wrapper, hooks=hooks)
    if competing_caller:
        assert await resolve_computer(tool=tool, run_context=wrapper) is standalone
    finish.set()
    expected = standalone if competing_caller else device
    assert await hooks.task is expected
    if competing_caller:
        dispose.assert_awaited_once_with(run_context=wrapper, computer=device)
    else:
        dispose.assert_not_awaited()
    assert await resolve_computer(tool=tool, run_context=wrapper) is expected
    await dispose_resolved_computers(run_context=wrapper)
    await dispose_resolved_computers(run_context=wrapper)
    assert dispose.await_count == (2 if competing_caller else 1)
    dispose.assert_awaited_with(run_context=wrapper, computer=expected)


@pytest.mark.asyncio
async def test_runner_leaves_standalone_computer_with_its_caller() -> None:
    context = RunContextWrapper(context=None)
    standalone = FakeComputer(dimensions=(800, 600))
    owned = FakeComputer(dimensions=(1024, 768))
    dispose = AsyncMock()
    provider = ComputerProvider[FakeComputer](
        create=AsyncMock(side_effect=[standalone, owned]), dispose=dispose
    )
    tool = ComputerTool(computer=provider)
    model = ScriptedModel([[_make_message("done")]])

    async def inspect_screen(
        ctx: RunContextWrapper[Any], agent: Agent[Any], input: Any
    ) -> GuardrailFunctionOutput:
        assert await resolve_computer(tool=tool, run_context=ctx) is owned
        assert _preview_width(tool) == 1024
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    agent = Agent(
        name="computer",
        model=model,
        tools=[tool],
        input_guardrails=[InputGuardrail(inspect_screen, run_in_parallel=False)],
    )

    assert await resolve_computer(tool=tool, run_context=context) is standalone
    try:
        await Runner.run(agent, "go", context=context)
        assert cast(ComputerTool[Any], model.calls[0].tools[0]).computer is owned
        dispose.assert_awaited_once_with(run_context=context, computer=owned)
        assert tool.computer is standalone
        assert _preview_width(tool) == 800
        assert await resolve_computer(tool=tool, run_context=context) is standalone
    finally:
        await dispose_resolved_computers(run_context=context)
    dispose.assert_awaited_with(run_context=context, computer=standalone)
    assert tool.computer is provider


@pytest.mark.asyncio
async def test_resolve_computer_with_create_attribute_returns_instance() -> None:
    """A Computer subclass with a callable `create` attribute is not a provider."""

    class ComputerWithCreate(FakeComputer):
        def create(self, *args: Any, **kwargs: Any) -> str:
            return "user-helper"

    computer = ComputerWithCreate("with-create")
    tool = ComputerTool(computer=computer)
    ctx = RunContextWrapper(context=None)

    resolved = await resolve_computer(tool=tool, run_context=ctx)

    assert resolved is computer
    await dispose_resolved_computers(run_context=ctx)


@pytest.mark.asyncio
async def test_streamed_run_disposes_computer_after_completion() -> None:
    created = FakeComputer("streaming")
    create = AsyncMock(return_value=created)
    dispose = AsyncMock()

    tool = ComputerTool(computer=ComputerProvider[FakeComputer](create=create, dispose=dispose))
    model = ScriptedModel(steps=[[_make_message("done")]])
    agent = Agent(name="ComputerAgent", model=model, tools=[tool])

    streamed_result = Runner.run_streamed(agent, "hello")
    async for _ in streamed_result.stream_events():
        pass

    assert streamed_result.final_output == "done"
    create.assert_awaited_once()
    dispose.assert_awaited_once()
    dispose.assert_awaited_with(run_context=streamed_result.context_wrapper, computer=created)
    resolved_tool = cast(ComputerTool[Any], model.calls[-1].tools[0])
    assert resolved_tool is not tool
    assert resolved_tool.computer is created


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("fail_prompt", [False, True])
async def test_start_hook_replaces_computer_before_initialization(
    streamed: bool, fail_prompt: bool
) -> None:
    old_create = AsyncMock(return_value=FakeComputer("old"))
    old_dispose = AsyncMock()
    new_create = AsyncMock(return_value=FakeComputer("new"))
    new_dispose = AsyncMock()
    old_tool = ComputerTool(computer=ComputerProvider(create=old_create, dispose=old_dispose))
    new_tool = ComputerTool(computer=ComputerProvider(create=new_create, dispose=new_dispose))

    class ReplaceComputerHooks(RunHooks):
        async def on_agent_start(self, context, agent) -> None:
            await asyncio.sleep(0)
            agent.tools = [new_tool]

    async def instructions(context, agent) -> str:
        if fail_prompt:
            raise RuntimeError("prompt failed")
        return "Use the computer."

    model = ScriptedModel(steps=[[_make_message("done")]])
    agent = Agent(name="computer", model=model, tools=[old_tool], instructions=instructions)

    async def run() -> None:
        if streamed:
            result = Runner.run_streamed(agent, "go", hooks=ReplaceComputerHooks())
            async for _ in result.stream_events():
                pass
        else:
            result = await Runner.run(agent, "go", hooks=ReplaceComputerHooks())
        assert result.final_output == "done"

    if fail_prompt:
        with pytest.raises(RuntimeError, match="prompt failed"):
            await run()
        assert model.calls == ()
    else:
        await run()
        assert len(model.calls[0].tools) == 1
        assert isinstance(model.calls[0].tools[0], ComputerTool)
        assert model.calls[0].tools[0].computer is new_create.return_value
    old_create.assert_not_awaited()
    old_dispose.assert_not_awaited()
    new_create.assert_awaited_once()
    new_dispose.assert_awaited_once()
