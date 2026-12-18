"""Native output finalization is owned by the already-invoked tool on sibling failure."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from openai.types.responses import ResponseApplyPatchToolCall, ResponseCustomToolCall
from openai.types.responses.response_computer_tool_call import (
    ActionScreenshot,
    PendingSafetyCheck,
    ResponseComputerToolCall,
)
from openai.types.responses.response_output_item import (
    LocalShellCall,
    LocalShellCallAction,
    McpApprovalRequest,
)

from agents import (
    Agent,
    ApplyPatchTool,
    ComputerTool,
    CustomTool,
    HostedMCPTool,
    LocalShellTool,
    RunConfig,
    RunHooks,
    Runner,
    RunState,
    ShellTool,
    SQLiteSession,
    UserError,
)
from agents.decorators import tool
from agents.editor import ApplyPatchOperation, ApplyPatchResult
from agents.run_internal import tool_planning
from agents.run_internal.run_cancellation import _run_with_cancellation
from agents.sandbox.capabilities.tools import SandboxApplyPatchEditor, SandboxApplyPatchTool
from agents.testing import (
    ModelStep,
    ScriptedModel,
    assistant_message,
    function_call,
    scripted_sandbox_session,
)
from agents.tool_context import ToolContext

from .model_test_helpers import get_exact_output_stream_step
from .test_computer_tool_lifecycle import FakeComputer
from .test_tool_custom_data import RecordingEditor
from .utils.hitl import make_shell_call
from .utils.run_cancellation import after_tool_category_failure


def _native_tool(kind, extractor, effects):
    def execute(*_args):
        effects.append(kind)
        return "completed"

    if kind == "custom":
        native = CustomTool(
            name="native",
            description="Synthetic native tool",
            on_invoke_tool=execute,
            custom_data_extractor=extractor,
        )
        call = ResponseCustomToolCall(
            type="custom_tool_call", name="native", call_id="native", input="synthetic"
        )
    elif kind == "computer":

        class Computer(FakeComputer):
            def screenshot(self):
                return execute()

        native = ComputerTool(computer=Computer(), custom_data_extractor=extractor)
        call = ResponseComputerToolCall(
            id="native",
            type="computer_call",
            action=ActionScreenshot(type="screenshot"),
            call_id="native",
            pending_safety_checks=[],
            status="completed",
        )
    elif kind == "patch":

        class Editor(RecordingEditor):
            def update_file(self, operation):
                execute()
                return super().update_file(operation)

        native = ApplyPatchTool(editor=Editor(), custom_data_extractor=extractor)
        call = ResponseApplyPatchToolCall(
            type="apply_patch_call",
            id="native",
            call_id="native",
            status="completed",
            operation={"type": "update_file", "path": "synthetic.txt", "diff": "-a\n+b\n"},
        )
    elif kind == "shell":
        native = ShellTool(executor=execute)
        call = make_shell_call("native")
    else:
        native = LocalShellTool(executor=execute)
        call = LocalShellCall(
            id="native",
            type="local_shell_call",
            call_id="native",
            status="completed",
            action=LocalShellCallAction(type="exec", command=["synthetic"], env={}),
        )
    return native, call


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize(
    "kind,phase,hook_raises",
    [
        ("computer", "extractor", False),
        ("custom", "extractor", False),
        ("patch", "extractor", False),
        ("custom", "hook", False),
        ("shell", "hook", False),
        ("local_shell", "hook", False),
        ("custom", "hook", True),
    ],
)
async def test_native_finalization_survives_sibling_failure(
    monkeypatch, streaming, kind, phase, hook_raises
):
    entered = asyncio.Event()
    release = asyncio.Event()
    category_failed = asyncio.Event()
    finalized = asyncio.Event()
    effects: list[str] = []
    after_tool_category_failure(monkeypatch, category_failed.set)

    async def extract(_context):
        if phase == "extractor":
            entered.set()
            await release.wait()
        return {"finalized": True}

    native, call = _native_tool(kind, extract, effects)

    @tool(failure_error_function=None)
    async def failed_tool() -> str:
        await entered.wait()
        raise ValueError("synthetic sibling failure")

    class Hooks(RunHooks):
        async def on_tool_end(self, context, agent, tool, result):
            if tool is native:
                if phase == "hook":
                    entered.set()
                    await release.wait()
                finalized.set()
                if hook_raises:
                    raise ValueError("synthetic native end-hook failure")

    calls = [call, function_call("failed_tool", {}, call_id="failed")]
    agent = Agent(
        name="native-agent",
        model=ScriptedModel([get_exact_output_stream_step(calls) if streaming else calls]),
        tools=[native, failed_tool],
    )
    session = SQLiteSession("native")
    streamed = None
    output_events: list[Any] = []

    async def run():
        nonlocal streamed
        if streaming:
            streamed = Runner.run_streamed(agent, "go", session=session, hooks=Hooks())
            async for event in streamed.stream_events():
                if (
                    event.type == "run_item_stream_event"
                    and event.item.type == "tool_call_output_item"
                ):
                    output_events.append(event.item)
        else:
            await Runner.run(agent, "go", session=session, hooks=Hooks())

    task = asyncio.create_task(run())
    try:
        await asyncio.wait_for(category_failed.wait(), timeout=5)
        assert effects == [kind]
        assert not finalized.is_set()
        release.set()
        with pytest.raises(UserError, match="synthetic sibling failure") as caught:
            await task
        assert finalized.is_set()
        assert caught.value.run_data is not None
        items = caught.value.run_data.new_items
        assert len(items) == 2
        assert items[0].type == "tool_call_item"
        assert items[1].type == "tool_call_output_item"
        if kind in {"computer", "custom", "patch"}:
            assert items[1].custom_data == {"finalized": True}
        assert [i.get("call_id") for i in await session.get_items()] == [None, "native", "native"]
        if streamed is not None:
            assert len(output_events) == 1
            assert output_events[0].custom_data == items[1].custom_data
            state = await RunState.from_json(agent, streamed.to_state().to_json())
            assert state._generated_items[-1].custom_data == items[1].custom_data
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["parent_cancel", "drain_timeout"])
async def test_native_finalization_preserves_output_without_delaying_parent(monkeypatch, stop):
    from agents.run_internal import tool_execution

    entered = asyncio.Event()
    release = asyncio.Event()
    exited = asyncio.Event()
    effects: list[str] = []

    async def extract(_context):
        entered.set()
        try:
            await release.wait()
            return {"finalized": True}
        finally:
            exited.set()

    native, call = _native_tool("custom", extract, effects)

    @tool(failure_error_function=None)
    async def sibling() -> str:
        await entered.wait()
        if stop == "parent_cancel":
            await release.wait()
        raise ValueError("synthetic sibling failure")

    # This test exercises the bound, rather than spending the production drain budget.
    monkeypatch.setattr(tool_execution, "_FUNCTION_TOOL_POST_INVOKE_WAIT_SECONDS", 0.001)
    agent = Agent(
        name="native-agent",
        model=ScriptedModel([[call, function_call("sibling", {}, call_id="sibling")]]),
        tools=[native, sibling],
    )
    session = SQLiteSession("native-stop")
    task = asyncio.create_task(Runner.run(agent, "go", session=session))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        if stop == "parent_cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=5)
            await asyncio.wait_for(exited.wait(), timeout=5)
        else:
            with pytest.raises(UserError, match="synthetic sibling failure") as caught:
                await asyncio.wait_for(task, timeout=5)
            assert exited.is_set()
            assert not release.is_set()
            assert caught.value.run_data is not None
            assert caught.value.run_data.new_items[-1].raw_item["output"] == "completed"
            assert caught.value.run_data.new_items[-1].custom_data is None
        assert effects == ["custom"]
        saved = await session.get_items()
        if stop == "parent_cancel":
            assert [item.get("role") for item in saved] == ["user"]
        else:
            assert saved[-1]["output"] == "completed"
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.wait_for(exited.wait(), timeout=5)
        session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", ["pass", "reject", "error", "cancelled_child"])
@pytest.mark.parametrize("kind", ["custom", "function"])
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("tool_cancel", [False, True])
async def test_input_verdict_during_tool_drain_preserves_selected_tool_error(
    monkeypatch, verdict, kind, streaming, tool_cancel
):
    from agents import GuardrailFunctionOutput, input_guardrail
    from agents.run_internal.tool_execution import _FunctionToolBatchExecutor

    entered = asyncio.Event()
    category_failed = asyncio.Event()
    release = asyncio.Event()
    effects: list[str] = []
    after_tool_category_failure(monkeypatch, category_failed.set)

    async def extract(_context):
        entered.set()
        await release.wait()
        return {"finalized": True}

    @tool
    async def completed() -> str:
        effects.append("function")
        return "completed"

    class Hooks(RunHooks):
        async def on_tool_end(self, context, agent, tool, result):
            if tool is completed:
                await extract(None)

    if kind == "function":
        original_drain = _FunctionToolBatchExecutor._raise_failure_after_draining_siblings

        async def observe_function_drain(self, failure):
            category_failed.set()
            return await original_drain(self, failure)

        monkeypatch.setattr(
            _FunctionToolBatchExecutor,
            "_raise_failure_after_draining_siblings",
            observe_function_drain,
        )
        native, call = completed, function_call("completed", {}, call_id="native")
    else:
        native, call = _native_tool("custom", extract, effects)

    @tool(failure_error_function=None)
    async def fail() -> str:
        await entered.wait()
        if tool_cancel:
            raise asyncio.CancelledError("primary tool cancellation")
        raise ValueError("primary tool failure")

    @input_guardrail
    async def input_verdict(context, agent, input):
        await category_failed.wait()
        release.set()
        if verdict == "error":
            raise ValueError("late input failure")
        if verdict == "cancelled_child":
            check = asyncio.create_task(asyncio.sleep(0))
            check.cancel()
            await check
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=verdict == "reject")

    calls = [call, function_call("fail", {}, call_id="fail")]
    agent = Agent(
        name="native-agent",
        tools=[native, fail],
        model=ScriptedModel([get_exact_output_stream_step(calls) if streaming else calls]),
        input_guardrails=[input_verdict],
    )
    session = SQLiteSession("verdict-during-drain")
    result = None
    try:
        expected_error = asyncio.CancelledError if tool_cancel else UserError
        with pytest.raises(expected_error):
            if streaming:
                result = Runner.run_streamed(agent, "go", session=session, hooks=Hooks())
                async for _ in result.stream_events():
                    pass
            else:
                await Runner.run(agent, "go", session=session, hooks=Hooks())
        assert effects == [kind]
        assert len(await session.get_items()) == (3 if verdict == "pass" else 1)
        if result is not None:
            assert len(result.new_items) == (2 if verdict == "pass" else 0)
            if verdict == "pass" and kind == "custom":
                assert result.new_items[-1].custom_data == {"finalized": True}
    finally:
        release.set()
        session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_approved_native_output_survives_custom_data_failure(streaming):
    effects: list[str] = []

    async def extract(_context):
        raise ValueError("synthetic extractor failure")

    native, call = _native_tool("custom", extract, effects)
    native.needs_approval = True
    agent = Agent(
        name="approved-native",
        tools=[native],
        model=ScriptedModel([[call], [assistant_message("done")]]),
    )
    session = SQLiteSession("approved-native-extractor-failure")
    try:
        interrupted = await Runner.run(agent, "go", session=session)
        state = interrupted.to_state()
        state.approve(interrupted.interruptions[0])
        with pytest.raises(ValueError, match="synthetic extractor failure"):
            if streaming:
                result = Runner.run_streamed(agent, state, session=session)
                async for _ in result.stream_events():
                    pass
            else:
                await Runner.run(agent, state, session=session)
        assert effects == ["custom"]
        outputs = [item for item in state._generated_items if item.type == "tool_call_output_item"]
        assert len(outputs) == 1
        assert outputs[0].output == "completed"
        # Recovery keeps the invocation checkpoint, not the live metadata-finalization flag.
        serialized = state.to_json()
        assert "_custom_data_pending" not in json.dumps(serialized)
        restored = await RunState.from_json(agent, serialized)
        resumed = await Runner.run(agent, restored, session=session)
        assert resumed.final_output == "done"
        assert effects == ["custom"]
        saved_outputs = [
            item
            for item in await session.get_items()
            if item.get("type") == "custom_tool_call_output"
        ]
        assert len(saved_outputs) == 1
    finally:
        session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("reject_input", [False, True])
@pytest.mark.parametrize("cleanup_error", [False, True])
@pytest.mark.parametrize("kind", ["custom", "local_shell"])
async def test_selected_function_failure_stops_queued_native_invocations(
    monkeypatch, streaming, reject_input, cleanup_error, kind
):
    from agents import GuardrailFunctionOutput, input_guardrail
    from agents.run_internal import tool_execution

    function_finalizing = asyncio.Event()
    release_function = asyncio.Event()
    function_finalized = asyncio.Event()
    native_started = asyncio.Event()
    release_native = asyncio.Event()
    native_settled = asyncio.Event()
    native_cancelled = asyncio.Event()
    selected = asyncio.Event()
    verdict_returned = asyncio.Event()
    effects: list[str] = []
    original_drain = (
        tool_execution._FunctionToolBatchExecutor._raise_failure_after_draining_siblings
    )

    async def observe_selection(self, failure):
        selected.set()
        return await original_drain(self, failure)

    monkeypatch.setattr(
        tool_execution._FunctionToolBatchExecutor,
        "_raise_failure_after_draining_siblings",
        observe_selection,
    )
    # Event-driven assertions must finish before the production cleanup deadline.
    monkeypatch.setattr(tool_execution, "_FUNCTION_TOOL_POST_INVOKE_WAIT_SECONDS", 5)

    @tool
    async def completed() -> str:
        return "completed output"

    @tool(failure_error_function=None)
    async def fail() -> str:
        await function_finalizing.wait()
        await native_started.wait()
        raise ValueError("selected function failure")

    class Hooks(RunHooks):
        async def on_tool_end(self, context, agent, tool, result):
            if tool is completed:
                function_finalizing.set()
                await release_function.wait()
                function_finalized.set()

    async def invoke(context, value):
        effects.append(value)
        if value == "first":
            native_started.set()
            try:
                await release_native.wait()
            except asyncio.CancelledError:
                native_cancelled.set()
                if cleanup_error:
                    raise RuntimeError("native cleanup failed") from None
                raise
        return "native output"

    executor_name = "execute_custom_tool_calls" if kind == "custom" else "execute_local_shell_calls"
    original_execute = getattr(tool_planning, executor_name)

    async def observe_native_completion(**kwargs):
        try:
            return await original_execute(**kwargs)
        finally:
            native_settled.set()

    monkeypatch.setattr(tool_planning, executor_name, observe_native_completion)
    if kind == "custom":
        native = CustomTool(name="native", description="Synthetic tool", on_invoke_tool=invoke)
        native_calls = [
            ResponseCustomToolCall(
                type="custom_tool_call", name="native", call_id=value, input=value
            )
            for value in ("first", "queued")
        ]
    else:

        async def execute_shell(request):
            return await invoke(request.ctx_wrapper, request.data.call_id)

        native = LocalShellTool(executor=execute_shell)
        native_calls = [
            LocalShellCall(
                id=value,
                type="local_shell_call",
                call_id=value,
                status="completed",
                action=LocalShellCallAction(type="exec", command=["synthetic"], env={}),
            )
            for value in ("first", "queued")
        ]

    @input_guardrail
    async def verdict(context, agent, input):
        await selected.wait()
        verdict_returned.set()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=reject_input)

    calls = [
        function_call("completed", {}, call_id="completed"),
        function_call("fail", {}, call_id="failed"),
        *native_calls,
    ]
    agent = Agent(
        name="cancel-queued-native",
        model=ScriptedModel([get_exact_output_stream_step(calls) if streaming else calls]),
        tools=[completed, fail, native],
        input_guardrails=[verdict],
    )
    session = SQLiteSession("cancel-queued-native")
    streamed = None

    async def run():
        nonlocal streamed
        if streaming:
            streamed = Runner.run_streamed(agent, "go", hooks=Hooks(), session=session)
            async for _ in streamed.stream_events():
                pass
        else:
            await Runner.run(agent, "go", hooks=Hooks(), session=session)

    task = asyncio.create_task(run())
    try:
        await asyncio.wait_for(verdict_returned.wait(), 2)
        release_native.set()
        await asyncio.wait_for(native_settled.wait(), 2)
        assert native_cancelled.is_set()
        assert effects == ["first"]
        assert not function_finalized.is_set()
        release_function.set()
        with pytest.raises(UserError, match="selected function failure") as caught:
            await asyncio.wait_for(task, 2)
        assert function_finalized.is_set()
        assert caught.value.run_data is not None
        outputs = [
            item for item in caught.value.run_data.new_items if item.type == "tool_call_output_item"
        ]
        if reject_input:
            assert outputs == []
        else:
            assert outputs[0].output == "completed output"
            assert len(outputs) == (2 if cleanup_error and kind == "custom" else 1)
        assert len(await session.get_items()) == (1 if reject_input else 1 + 2 * len(outputs))
        if streamed is not None and reject_input:
            assert streamed.new_items == []
    finally:
        release_native.set()
        release_function.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_parent_cancellation_after_function_failure_cancels_pending_finalization(
    monkeypatch, streaming
):
    from agents.run_internal import tool_execution

    entered = asyncio.Event()
    selected = asyncio.Event()
    release = asyncio.Event()
    cancelled = asyncio.Event()
    original_drain = (
        tool_execution._FunctionToolBatchExecutor._raise_failure_after_draining_siblings
    )

    async def observe_selection(self, failure):
        selected.set()
        return await original_drain(self, failure)

    monkeypatch.setattr(
        tool_execution._FunctionToolBatchExecutor,
        "_raise_failure_after_draining_siblings",
        observe_selection,
    )
    # A parent cancellation must not wait for this sibling-finalization budget.
    monkeypatch.setattr(tool_execution, "_FUNCTION_TOOL_POST_INVOKE_WAIT_SECONDS", 5)

    @tool
    async def completed() -> str:
        return "completed"

    @tool(failure_error_function=None)
    async def fail() -> str:
        await entered.wait()
        raise ValueError("selected function failure")

    class Hooks(RunHooks):
        async def on_tool_end(self, context, agent, tool, result):
            if tool is completed:
                entered.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    cancelled.set()
                    raise

    calls = [
        function_call("completed", {}, call_id="completed"),
        function_call("fail", {}, call_id="failed"),
    ]
    agent = Agent(name="parent-cancel", tools=[completed, fail], model=ScriptedModel([calls]))

    async def run():
        if streaming:
            result = Runner.run_streamed(agent, "go", hooks=Hooks())
            async for _ in result.stream_events():
                pass
        else:
            await Runner.run(agent, "go", hooks=Hooks())

    task = asyncio.create_task(run())
    try:
        await asyncio.wait_for(selected.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
        await asyncio.wait_for(cancelled.wait(), 2)
        assert not release.is_set()
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_converted_native_cancellation_bounds_late_finalization(streaming):
    started = asyncio.Event()
    finalizing = asyncio.Event()
    finalized_cancelled = asyncio.Event()
    release = asyncio.Event()
    effects: list[str] = []

    async def invoke(context, value):
        effects.append(value)
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            raise RuntimeError("native cleanup failed") from None
        return "native output"

    native = CustomTool(name="native", description="Synthetic tool", on_invoke_tool=invoke)

    @tool(failure_error_function=None)
    async def fail() -> str:
        await started.wait()
        raise ValueError("selected function failure")

    class Hooks(RunHooks):
        async def on_tool_end(self, context, agent, tool, result):
            if tool is native:
                finalizing.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    finalized_cancelled.set()
                    raise

    calls = [
        ResponseCustomToolCall(type="custom_tool_call", name="native", call_id=value, input=value)
        for value in ("first", "queued")
    ]
    calls.append(function_call("fail", {}, call_id="failed"))
    agent = Agent(
        name="bounded-native-finalization",
        tools=[native, fail],
        model=ScriptedModel([get_exact_output_stream_step(calls) if streaming else calls]),
    )

    async def run():
        if streaming:
            result = Runner.run_streamed(agent, "go", hooks=Hooks())
            async for _ in result.stream_events():
                pass
        else:
            await Runner.run(agent, "go", hooks=Hooks())

    task = asyncio.create_task(run())
    try:
        await asyncio.wait_for(finalizing.wait(), 2)
        with pytest.raises(UserError, match="selected function failure"):
            await asyncio.wait_for(task, 2)
        assert finalized_cancelled.is_set()
        assert effects == ["first"]
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_pending_native_invocation_cleanup_is_bounded(streaming):
    started = asyncio.Event()
    cleanup_entered = asyncio.Event()
    cleanup_cancelled = asyncio.Event()
    release = asyncio.Event()
    effects: list[str] = []

    async def invoke(context, value):
        effects.append(value)
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            cleanup_entered.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cleanup_cancelled.set()
                raise
        return "native output"

    native = CustomTool(name="native", description="Synthetic tool", on_invoke_tool=invoke)

    @tool(failure_error_function=None)
    async def fail() -> str:
        await started.wait()
        raise ValueError("selected function failure")

    calls = [
        ResponseCustomToolCall(type="custom_tool_call", name="native", call_id=value, input=value)
        for value in ("first", "queued")
    ]
    calls.append(function_call("fail", {}, call_id="failed"))
    agent = Agent(
        name="bounded-native-cleanup",
        tools=[native, fail],
        model=ScriptedModel([get_exact_output_stream_step(calls) if streaming else calls]),
    )

    async def run():
        if streaming:
            result = Runner.run_streamed(agent, "go")
            async for _ in result.stream_events():
                pass
        else:
            await Runner.run(agent, "go")

    task = asyncio.create_task(run())
    try:
        await asyncio.wait_for(cleanup_entered.wait(), 2)
        with pytest.raises(UserError, match="selected function failure"):
            await asyncio.wait_for(task, 2)
        assert cleanup_cancelled.is_set()
        assert effects == ["first"]
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("already_releasing", [False, True])
@pytest.mark.parametrize("extract", [False, True])
async def test_scoped_native_teardown_joins_both_hook_and_runner(already_releasing, extract):
    from agents.sandbox import Manifest, SandboxAgent
    from tests.sandbox._runtime_fakes import _FakeClient, _FakeSession, _sandbox_run_config
    from tests.utils.run_cancellation import assert_still_waiting

    hook_started = asyncio.Event()
    hook_closing, hook_closed = asyncio.Event(), asyncio.Event()
    releasing = asyncio.Event()
    ready = releasing if already_releasing else asyncio.Event()
    release = asyncio.Event()
    effects: list[str] = []

    # Observe the hook finalizer and the provider shutdown across category teardown.
    class Session(_FakeSession):
        async def shutdown(self):
            releasing.set()
            await release.wait()
            await super().shutdown()

    client = _FakeClient(Session(Manifest()))

    async def hold(call):
        ready.set()
        await release.wait()
        raise AssertionError("The stopped model must not resume.")

    worker = SandboxAgent(
        name="worker",
        model=ScriptedModel(
            [[assistant_message("ok")]] if already_releasing else [ModelStep.respond(hold)]
        ),
    )

    async def run_worker():
        await Runner.run(worker, "go", run_config=_sandbox_run_config(client))
        effects.append("continued")

    async def invoke(context, value):
        if not extract:
            await run_worker()
        return "done"

    async def extract_data(context):
        await run_worker()
        return {"validated": True}

    native = CustomTool(
        name="native",
        description="Synthetic tool",
        on_invoke_tool=invoke,
        custom_data_extractor=extract_data if extract else None,
    )
    shell, shell_call = _native_tool("shell", None, effects)

    class Hooks(RunHooks):
        async def on_tool_start(self, context, agent, tool):
            if tool is shell:
                hook_started.set()
                try:
                    await release.wait()
                finally:
                    hook_closing.set()
                    await release.wait()
                    hook_closed.set()

    @tool(failure_error_function=None)
    async def fail() -> str:
        await hook_started.wait()
        await ready.wait()
        raise ValueError("selected function failure")

    calls = [
        shell_call,
        ResponseCustomToolCall(
            type="custom_tool_call", name="native", call_id="custom", input="go"
        ),
        function_call("fail", {}, call_id="failed"),
    ]
    agent = Agent(name="outer", tools=[native, shell, fail], model=ScriptedModel([calls]))
    task = asyncio.create_task(
        _run_with_cancellation(lambda: Runner.run(agent, "go", hooks=Hooks()))
    )
    try:
        await asyncio.wait_for(releasing.wait(), 3)
        await asyncio.wait_for(hook_closing.wait(), 3)
        await assert_still_waiting(task)
        assert client.delete_calls == 0
    finally:
        release.set()
        with pytest.raises(UserError, match="selected function failure"):
            await asyncio.wait_for(task, 3)
    assert effects == []
    assert hook_closed.is_set()
    assert client.inner_session.stop_calls == client.inner_session.shutdown_calls == 1
    assert client.delete_calls == client.inner_session.close_dependency_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("fatal", [False, True])
async def test_failed_batch_stops_accepting_receipts_before_joining_notifier_and_lease(
    fatal: bool,
) -> None:
    from agents import GuardrailFunctionOutput, ToolGuardrailFunctionOutput
    from agents.decorators import input_guardrail, tool_output_guardrail
    from tests.utils.run_cancellation import assert_still_waiting

    notifying, writing, leased = asyncio.Event(), asyncio.Event(), asyncio.Event()
    closing, returned, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    checked: list[str] = []
    released: list[str] = []

    @tool_output_guardrail
    def check(data: Any) -> ToolGuardrailFunctionOutput:
        checked.append(data.output)
        return ToolGuardrailFunctionOutput.reject_content("filtered")

    @tool(tool_output_guardrails=[check])
    async def save() -> str:
        return "receipt"

    class Hooks(RunHooks):
        async def on_tool_end(self, context: Any, agent: Any, tool: Any, result: Any) -> None:
            if tool is save:
                notifying.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    closing.set()
                    await release.wait()
                    released.append("notifier")
                    raise

    @tool(tool_output_guardrails=[check])
    async def export() -> str:
        writing.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            # This receipt arrives after the notifier received its stop at cutoff.
            await closing.wait()
        returned.set()
        return "late receipt"

    async def use_lease(context: Any, value: str) -> str:
        leased.set()
        try:
            await release.wait()
            return "done"
        finally:
            await release.wait()
            released.append("lease")

    class Halt(BaseException):
        pass

    failure = Halt() if fatal else ValueError("audit failed")

    @input_guardrail
    async def reconcile(*args: Any) -> GuardrailFunctionOutput:
        try:
            await returned.wait()
        except asyncio.CancelledError:
            # Finish accounting for the export before leaving the turn.
            await returned.wait()
            raise
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    @tool(failure_error_function=None)
    async def audit() -> str:
        await notifying.wait()
        await writing.wait()
        await leased.wait()
        raise failure

    native = CustomTool(name="lease", description="Use a lease.", on_invoke_tool=use_lease)
    calls = [
        *(function_call(t.name, {}, call_id=t.name) for t in (save, export, audit)),
        ResponseCustomToolCall(name="lease", input="go", call_id="lease", type="custom_tool_call"),
    ]
    agent = Agent(
        name="parent",
        model=ScriptedModel([calls]),
        tools=[native, save, export, audit],
        input_guardrails=[reconcile],
    )
    session = SQLiteSession("history")
    try:
        task = asyncio.create_task(
            _run_with_cancellation(lambda: Runner.run(agent, "go", hooks=Hooks(), session=session))
        )
        try:
            await asyncio.wait_for(returned.wait(), 3)
            await assert_still_waiting(task)
        finally:
            closing.set()
            release.set()
            with pytest.raises(Halt if fatal else UserError) as exc:
                await asyncio.wait_for(task, 3)

        assert sorted(released) == ["lease", "notifier"]
        assert checked == ["receipt"]
        _, *saved = await session.get_items()
        if fatal:
            assert exc.value is failure and saved == []
        else:
            assert isinstance(exc.value, UserError) and exc.value.__cause__ is failure
            assert exc.value.run_data is not None
            call, output = (item.to_input_item() for item in exc.value.run_data.new_items)
            assert call == calls[0].model_dump(exclude_unset=True)
            assert output == {
                "type": "function_call_output",
                "call_id": "save",
                "output": "filtered",
            }
            assert saved == [call, output]
    finally:
        session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["custom", "shell", "patch"])
async def test_stop_after_approval_policy_prevents_new_request(kind: str) -> None:
    entered = asyncio.Event()
    release = asyncio.Event()
    effects: list[str] = []

    async def policy(*args: Any) -> bool:
        entered.set()
        await release.wait()
        return True

    def request(context: Any, item: Any) -> dict[str, bool]:
        effects.append("requested")
        return {"approve": True}

    native, call = _native_tool(kind, None, effects)
    native.needs_approval = policy
    native.on_approval = request
    agent = Agent(name="worker", tools=[native], model=ScriptedModel([[call]]))
    task = asyncio.create_task(_run_with_cancellation(lambda: Runner.run(agent, "go")))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
    finally:
        release.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert effects == []

    agent.model = ScriptedModel([[call], [assistant_message("ok")]])
    assert (await _run_with_cancellation(lambda: Runner.run(agent, "go"))).final_output == "ok"
    assert effects == ["requested", kind]


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["policy", "approved", "next_request", "computer"])
async def test_stop_blocks_the_next_approval_or_start_hook(stage: str) -> None:
    entered = asyncio.Event()
    release = asyncio.Event()
    effects: list[str] = []

    async def pause() -> None:
        entered.set()
        await release.wait()

    async def policy(*args: Any) -> bool:
        effects.append("policy")
        if stage == "policy":
            await pause()
            return False
        return True

    async def approve(context: Any, item: Any) -> Any:
        await pause()
        return {"approve": True} if stage == "approved" else None

    async def acknowledge(data: Any) -> bool:
        effects.append("check")
        await pause()
        return True

    class Hooks(RunHooks[Any]):
        async def on_tool_start(self, context: Any, agent: Any, tool: Any) -> None:
            effects.append("start")

    if stage == "computer":
        native, call = _native_tool("computer", None, effects)
        native.on_safety_check = acknowledge
        call.pending_safety_checks = [
            PendingSafetyCheck(id=name, code=name, message="synthetic")
            for name in ("first", "second")
        ]
    else:
        native, call = _native_tool("custom", None, effects)
        native.needs_approval = policy
        native.on_approval = approve
    calls = [call]
    if stage == "next_request":
        calls.append(call.model_copy(update={"call_id": "second"}))
    agent = Agent(name="worker", tools=[native], model=ScriptedModel([calls]))
    task = asyncio.create_task(
        _run_with_cancellation(lambda: Runner.run(agent, "go", hooks=Hooks()))
    )
    try:
        await asyncio.wait_for(entered.wait(), 3)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
    finally:
        release.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert effects == (["check"] if stage == "computer" else ["policy"])


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["policy", "edit", "background"])
async def test_stop_between_sandbox_patch_operations(stage: str) -> None:
    entered = asyncio.Event()
    release = asyncio.Event()
    paths: list[str] = []

    async def record(operation: ApplyPatchOperation) -> None:
        paths.append(operation.path)
        entered.set()
        await release.wait()

    async def policy(ctx: Any, operation: ApplyPatchOperation, call_id: str) -> bool:
        await record(operation)
        return False

    # Suspend the editor at the first applied operation without touching the host filesystem.
    class Editor(SandboxApplyPatchEditor):
        async def create_file(self, operation: ApplyPatchOperation) -> ApplyPatchResult:
            await record(operation)
            return ApplyPatchResult(status="completed")

    session = scripted_sandbox_session()
    patch = SandboxApplyPatchTool(
        session=session, needs_approval=policy if stage == "policy" else False
    )
    patch.editor = Editor(session)
    call = ResponseCustomToolCall(
        type="custom_tool_call",
        name=patch.name,
        call_id="patch",
        input=(
            "*** Begin Patch\n"
            "*** Add File: first.txt\n+first\n"
            "*** Add File: second.txt\n+second\n"
            "*** End Patch\n"
        ),
    )
    agent = Agent(name="worker", tools=[patch], model=ScriptedModel([[call]]))
    background: list[asyncio.Task[Any]] = []

    async def invoke() -> None:
        ctx = ToolContext(
            context=None, tool_name=patch.name, tool_call_id="outside", tool_arguments=call.input
        )
        await patch.on_invoke_tool(ctx, call.input)

    async def run() -> None:
        if stage == "background":
            background.append(asyncio.create_task(invoke()))
            await asyncio.Event().wait()
        else:
            await Runner.run(agent, "go")

    task = asyncio.create_task(_run_with_cancellation(run))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
    finally:
        release.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    if background:
        await asyncio.wait_for(background[0], 3)
    assert paths == (["first.txt", "second.txt"] if background else ["first.txt"])


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", [True, False])
async def test_hosted_approval_checks_stop_before_dispatch(stop: bool) -> None:
    effects: list[str] = []

    def request(item: Any) -> Any:
        effects.append("requested")
        return {"approve": True}

    def format_missing(args: Any) -> str:
        # The approval task is queued after formatting and can run before turn teardown.
        effects.append("formatted")
        if stop:
            task.cancel()
        return "missing"

    hosted = HostedMCPTool(
        tool_config={
            "type": "mcp",
            "server_label": "synthetic",
            "server_url": "https://example.com",
            "require_approval": "always",
        },
        on_approval_request=request,
    )
    approval = McpApprovalRequest(
        id="approval",
        type="mcp_approval_request",
        server_label="synthetic",
        arguments="{}",
        name="synthetic",
    )
    calls = [function_call("missing", {}, call_id="missing"), approval]
    agent = Agent(
        name="worker", tools=[hosted], model=ScriptedModel([calls, [assistant_message("ok")]])
    )
    config = RunConfig(
        tool_not_found_behavior="return_error_to_model", tool_error_formatter=format_missing
    )
    task = asyncio.create_task(
        _run_with_cancellation(lambda: Runner.run(agent, "go", run_config=config))
    )
    if stop:
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
        assert effects == ["formatted"]
    else:
        assert (await asyncio.wait_for(task, 3)).final_output == "ok"
        assert effects == ["formatted", "requested"]


@pytest.mark.asyncio
async def test_scoped_stop_during_approval_suppresses_rejection_formatter() -> None:
    entered = asyncio.Event()
    release = asyncio.Event()
    effects: list[str] = []

    async def reject(context, item):
        entered.set()
        await release.wait()
        return {"approve": False}

    def format_rejection(args):
        effects.append("formatted")
        return "rejected"

    native, call = _native_tool("custom", None, effects)
    native.needs_approval = True
    native.on_approval = reject
    agent = Agent(name="worker", tools=[native], model=ScriptedModel([[call]]))
    config = RunConfig(tool_error_formatter=format_rejection)
    task = asyncio.create_task(
        _run_with_cancellation(lambda: Runner.run(agent, "go", run_config=config))
    )
    try:
        await asyncio.wait_for(entered.wait(), 3)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
    finally:
        release.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert effects == []


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["custom", "computer", "patch", "shell", "local_shell"])
async def test_scoped_stop_at_native_tool_start_prevents_execution(kind: str) -> None:
    writes: list[str] = []
    native, call = _native_tool(kind, None, writes)
    agent = Agent(name="worker", tools=[native], model=ScriptedModel([[call]]))

    class Hooks(RunHooks[Any]):
        async def on_tool_start(self, context, agent, tool):
            # Stop the owner as the hooks finish, before the tool category receives cancellation.
            loop = asyncio.get_running_loop()
            loop.call_soon(lambda: loop.call_soon(run_task.cancel))

    run_task = asyncio.create_task(
        _run_with_cancellation(lambda: Runner.run(agent, "go", hooks=Hooks()))
    )
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(run_task, 3)
    assert writes == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind,delegated,pause",
    [
        ("custom", False, "hook"),
        ("computer", False, "hook"),
        ("patch", False, "hook"),
        ("shell", False, "hook"),
        ("local_shell", False, "hook"),
        ("custom", True, "hook"),
        ("custom", True, "approval"),
    ],
)
async def test_input_rejection_prevents_native_dispatch(
    kind: str, delegated: bool, pause: str
) -> None:
    from agents import GuardrailFunctionOutput, InputGuardrailTripwireTriggered
    from agents.decorators import input_guardrail
    from tests.utils.run_cancellation import assert_still_waiting

    starting, checking, rejected, resumed, release = (asyncio.Event() for _ in range(5))
    writes: list[str] = []
    native, call = _native_tool(kind, None, writes)

    async def wait_for_rejection(*args: Any) -> bool:
        starting.set()
        await rejected.wait()
        resumed.set()
        return False

    if pause == "approval":
        native.needs_approval = wait_for_rejection

    class Hooks(RunHooks[Any]):
        async def on_tool_start(self, context, agent, tool):
            if pause == "hook":
                await wait_for_rejection()
            else:
                writes.append("late start")

        async def on_tool_end(self, *args: Any) -> None:
            writes.append("reported an unexecuted tool")

    @input_guardrail
    async def reject(*args: Any) -> GuardrailFunctionOutput:
        await checking.wait()
        await starting.wait()
        return GuardrailFunctionOutput(output_info="declined", tripwire_triggered=True)

    @input_guardrail
    async def check(*args: Any) -> GuardrailFunctionOutput:
        checking.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            # The rejection is known, but the guardrail group cannot return it yet.
            rejected.set()
            await release.wait()
            raise
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    agent = Agent(
        name="worker",
        tools=[native],
        model=ScriptedModel([get_exact_output_stream_step([call]) if delegated else [call]]),
        input_guardrails=[reject, check],
    )
    if delegated:
        child = agent.as_tool(
            "work",
            "Work.",
            failure_error_function=None,
            on_stream=lambda event: None,
            hooks=Hooks(),
        )
        agent = Agent(
            name="parent",
            tools=[child],
            model=ScriptedModel([[function_call("work", {"input": "go"}, call_id="work")]]),
        )
    task = asyncio.create_task(
        _run_with_cancellation(
            lambda: Runner.run(agent, "go", hooks=None if delegated else Hooks())
        )
    )
    try:
        await asyncio.wait_for(resumed.wait(), 3)
        await assert_still_waiting(task)
    finally:
        release.set()
        with pytest.raises(InputGuardrailTripwireTriggered) as exc:
            await asyncio.wait_for(task, 3)
    assert exc.value.guardrail_result.guardrail is reject
    assert writes == []


@pytest.mark.asyncio
async def test_rejected_turn_cannot_admit_metadata_on_later_category_failure() -> None:
    from agents import GuardrailFunctionOutput
    from agents.decorators import input_guardrail
    from tests.utils.run_cancellation import assert_still_waiting

    writing, rejected, offered, release = (asyncio.Event() for _ in range(4))
    events: list[str] = []

    @input_guardrail
    async def reject(*args: Any) -> GuardrailFunctionOutput:
        await writing.wait()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    @input_guardrail
    async def check(*args: Any) -> GuardrailFunctionOutput:
        try:
            await release.wait()
        except asyncio.CancelledError:
            events.append("rejected")
            rejected.set()
            await release.wait()
            raise
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    failure = UserError("audit failed")

    async def audit(context: Any) -> None:
        await rejected.wait()
        events.append("failed")
        raise failure

    async def write(context: Any, value: str) -> str:
        writing.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            events.append("offered")
            offered.set()
        return "receipt"

    writer, save = _native_tool("custom", lambda ctx: events.append("metadata"), [])
    writer.on_invoke_tool = write
    computer, call = _native_tool("computer", audit, [])
    call.call_id = "audit"
    agent = Agent(
        name="worker",
        tools=[computer, writer],
        model=ScriptedModel([[call, save]]),
        input_guardrails=[reject, check],
    )
    task = asyncio.create_task(_run_with_cancellation(lambda: Runner.run(agent, "go")))
    try:
        await asyncio.wait_for(offered.wait(), 3)
        await assert_still_waiting(task)
    finally:
        rejected.set()
        release.set()
        with pytest.raises(UserError) as exc:
            await asyncio.wait_for(task, 3)
    assert exc.value is failure and failure.run_data is not None
    assert failure.run_data.new_items == []
    assert events == ["rejected", "failed", "offered"]


@pytest.mark.asyncio
async def test_scoped_stop_prevents_queued_native_metadata_extraction() -> None:
    effects: list[str] = []

    def write(context: Any, value: str) -> str:
        effects.append("write")
        # Finalization is queued before the native category sees the stop.
        task.cancel()
        return "written"

    def extract(data: Any) -> dict[str, str]:
        effects.append("metadata")
        return {"status": "written"}

    native = CustomTool(
        name="write", description="Write", on_invoke_tool=write, custom_data_extractor=extract
    )
    call = ResponseCustomToolCall(type="custom_tool_call", name="write", call_id="w", input="go")
    agent = Agent(name="worker", tools=[native], model=ScriptedModel([[call]]))
    task = asyncio.create_task(_run_with_cancellation(lambda: Runner.run(agent, "go")))
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 3)
    assert effects == ["write"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["function", "timed_function", "timed_agent", "nested_function"])
async def test_scoped_shell_failure_stops_queued_function_before_first_write(kind: str) -> None:
    hook_ready = asyncio.Event()
    shell_ready = asyncio.Event()
    release_hook = asyncio.Event()
    release_shell = asyncio.Event()
    writes: list[str] = []

    def record_write() -> str:
        writes.append("started")
        return "ok"

    if kind == "timed_agent":
        child = Agent(name="child", model=ScriptedModel([[assistant_message("ok")]]))
        write = child.as_tool("write", "Write", input_builder=lambda _: record_write())
        write.timeout_seconds = 10
    else:

        @tool(timeout=10 if kind == "timed_function" else None)
        async def write(input: str) -> str:
            return record_write()

    class Hooks(RunHooks[Any]):
        async def on_tool_start(self, context, agent, tool):
            if tool is write:
                hook_ready.set()
                await release_hook.wait()

    async def fail(request):
        shell_ready.set()
        await release_shell.wait()
        if kind in ("timed_function", "timed_agent"):
            # Let the timed wrapper queue its separate callback before the category failure.
            await asyncio.sleep(0)
        raise RuntimeError("shell failed")

    target = write
    if kind == "nested_function":
        child = Agent(
            name="child",
            tools=[write],
            model=ScriptedModel(
                [
                    [function_call("write", {"input": "go"}, call_id="inner")],
                    [function_call("write", {"input": "go"}, call_id="inner_retry")],
                    [assistant_message("ok")],
                ]
            ),
        )
        target = child.as_tool("delegate", "Delegate", hooks=Hooks())

    shell, call = _native_tool("local_shell", None, writes)
    shell.executor = fail
    agent = Agent(
        name="worker",
        tools=[target, shell],
        model=ScriptedModel(
            [
                [function_call(target.name, {"input": "go"}, call_id="first"), call],
                [function_call(target.name, {"input": "go"}, call_id="retry")],
                [assistant_message("done")],
            ]
        ),
    )
    task = asyncio.create_task(
        _run_with_cancellation(lambda: Runner.run(agent, "go", hooks=Hooks()))
    )
    try:
        await asyncio.wait_for(asyncio.gather(hook_ready.wait(), shell_ready.wait()), 3)
        release_hook.set()
        release_shell.set()
        with pytest.raises(RuntimeError, match="shell failed"):
            await asyncio.wait_for(task, 3)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert writes == []

    result = await _run_with_cancellation(lambda: Runner.run(agent, "retry"))
    assert result.final_output == "done"
    assert writes == ["started"]
