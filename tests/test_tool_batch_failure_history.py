"""Completed side effects survive a sibling failure within the same model turn."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from contextlib import asynccontextmanager
from typing import Any, cast

import pytest
from openai.types.responses import (
    ResponseCustomToolCall,
    ResponseFunctionToolCall,
    ResponseReasoningItem,
)
from openai.types.responses.response_function_tool_call import CallerProgram
from openai.types.responses.response_output_item import Program

from agents import (
    Agent,
    AgentsException,
    CustomTool,
    FunctionTool,
    GuardrailFunctionOutput,
    InputGuardrailTripwireTriggered,
    ModelSettings,
    ProgrammaticToolCallingTool,
    RunHooks,
    Runner,
    RunState,
    SQLiteSession,
    ToolGuardrailFunctionOutput,
    ToolInputGuardrailTripwireTriggered,
    ToolOutputGuardrailTripwireTriggered,
    ToolOutputText,
    ToolsToFinalOutputResult,
    UserError,
    input_guardrail,
    output_guardrail,
    tool_input_guardrail,
    tool_output_guardrail,
)
from agents.decorators import tool
from agents.exceptions import BaseExceptionGroup
from agents.testing import ScriptedModel, assistant_message, function_call

from .model_test_helpers import get_exact_output_stream_step


def _task_cancel_args(reason: str) -> tuple[str, ...]:
    # Python 3.10 drops the message when a cancelled task exposes its result.
    return (reason,) if sys.version_info >= (3, 11) else ()


async def _assert_task_cancelled(task: asyncio.Task[Any], reason: str) -> None:
    with pytest.raises(asyncio.CancelledError) as caught:
        await asyncio.wait_for(task, 5)
    assert caught.value.args == _task_cancel_args(reason)


async def _run_checking_cancellation(agent, session, hooks, expected_args):
    try:
        await Runner.run(agent, "go", session=session, hooks=hooks)
    except asyncio.CancelledError as exc:
        # Check the direct caller's exception before it crosses the task boundary.
        assert exc.args == expected_args
        raise


def _shape(items: list[Any]) -> list[str]:
    return [
        f"{item['type']}:{item['call_id']}"
        if "call_id" in item
        else item.get("type", item.get("role", "?"))
        for item in items
    ]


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
@pytest.mark.parametrize("cancel", ["run", "timeout", "consumer", "immediate"])
async def test_cancelled_batch_replays_only_checked_pairs_in_model_order(tmp_path, cancel):
    responses = []
    b_checked = asyncio.Event()
    a_checked = asyncio.Event()
    checking_x = asyncio.Event()
    late_allow = asyncio.Event()
    release = asyncio.Event()

    @tool_output_guardrail
    async def check(data):
        if data.context.tool_call_id == "x":
            await a_checked.wait()
            checking_x.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                # The hook's live response can still change while cancelled children drain.
                responses[0].output[0].id = "changed-reasoning"
                responses[0].output[1].call_id = "changed-call"
                late_allow.set()
        if data.context.tool_call_id == "b":
            return ToolGuardrailFunctionOutput.reject_content("withheld")
        return ToolGuardrailFunctionOutput.allow()

    @tool(tool_output_guardrails=[check])
    async def write(key: str) -> str:
        if key == "a":
            await b_checked.wait()
        return f"raw {key}"

    class Hooks(RunHooks):
        async def on_llm_end(self, context, agent, response):
            responses.append(response)

        async def on_tool_end(self, context, agent, tool, result):
            if context.tool_call_id == "b":
                b_checked.set()
            elif context.tool_call_id == "a":
                # The public response remains mutable after the tool has run.
                responses[0].output[1].arguments = '{"key": "x"}'
                a_checked.set()

    calls = []
    for key in ("a", "x", "b"):
        calls.append(ResponseReasoningItem(id=f"rs_{key}", type="reasoning", summary=[]))
        calls.append(function_call("write", {"key": key}, call_id=key))
    model = ScriptedModel([calls, [assistant_message("done")]])
    agent = Agent(name="support", model=model, tools=[write])
    db = tmp_path / "history.db"
    session = SQLiteSession("cancel", db)
    stream = None
    outputs = []
    streamed_calls = {}
    streamed_reasoning = []
    if cancel in ("consumer", "immediate"):
        stream = Runner.run_streamed(agent, "go", session=session, hooks=Hooks())

        async def consume():
            async for event in stream.stream_events():
                if event.type != "run_item_stream_event":
                    continue
                if event.item.type == "tool_call_output_item":
                    outputs.append(event.item.to_input_item())
                elif event.item.type == "tool_call_item":
                    streamed_calls[event.item.raw_item.call_id] = event.item
                elif event.item.type == "reasoning_item":
                    streamed_reasoning.append(event.item)

        task = asyncio.create_task(consume())
    else:
        task = asyncio.create_task(Runner.run(agent, "go", session=session, hooks=Hooks()))
    try:
        await asyncio.wait_for(checking_x.wait(), 5)
        # Public event wrappers can be edited after the sibling results are checked.
        if cancel == "consumer":
            pending = streamed_calls["x"]
            pending.raw_item = pending.raw_item.model_copy(deep=True)
        if cancel == "immediate":
            assert stream is not None
            a, b = streamed_calls["a"], streamed_calls["b"]
            a.raw_item, b.raw_item = b.raw_item, a.raw_item
            first, pending_reasoning = streamed_reasoning[:2]
            first.raw_item, pending_reasoning.raw_item = pending_reasoning.raw_item, first.raw_item
            stream.cancel(mode="immediate")
            await asyncio.wait_for(task, 5)
        elif cancel == "timeout":
            # Expire the caller's timeout only after the checked siblings have finished.
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(task, 0)
        else:
            task.cancel("caller")
            await _assert_task_cancelled(task, "caller")
        if stream is not None:
            assert stream.run_loop_task is not None
            await asyncio.wait_for(asyncio.gather(stream.run_loop_task, return_exceptions=True), 5)
            assert outputs == []
            assert _shape(stream.to_input_list()) == ["user"]
        await asyncio.wait_for(late_allow.wait(), 5)
        session.close()
        session = SQLiteSession("cancel", db)
        history = await session.get_items()
        assert _shape(history) == [
            "user",
            "reasoning",
            "function_call:a",
            "reasoning",
            "function_call:b",
            "function_call_output:a",
            "function_call_output:b",
        ]
        assert [item["id"] for item in history if item.get("type") == "reasoning"] == [
            "rs_a",
            "rs_b",
        ]
        assert [
            json.loads(item["arguments"]) for item in history if item.get("type") == "function_call"
        ] == [{"key": "a"}, {"key": "b"}]
        assert [
            item["output"] for item in history if item.get("type") == "function_call_output"
        ] == ["raw a", "withheld"]
        await Runner.run(agent, "continue", session=session)
        assert model.last_call is not None
        assert model.last_call.input == [*history, {"role": "user", "content": "continue"}]
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if stream is not None and stream.run_loop_task is not None:
            await asyncio.gather(stream.run_loop_task, return_exceptions=True)
        session.close()


@asynccontextmanager
async def _cancel_run_on_exit(agent, session, hooks, streaming):
    """Run until the test reaches its checkpoint, then cancel and settle the public runner."""
    stream = None
    if streaming:
        stream = Runner.run_streamed(agent, "go", session=session, hooks=hooks)

        async def drain():
            async for _ in stream.stream_events():
                pass

        task = asyncio.create_task(drain())
    else:
        task = asyncio.create_task(Runner.run(agent, "go", session=session, hooks=hooks))
    try:
        yield
        if stream is not None:
            stream.cancel()
            await asyncio.wait_for(task, 5)
        else:
            task.cancel("caller")
            await _assert_task_cancelled(task, "caller")
    finally:
        if not task.done():
            if stream is not None:
                stream.cancel()
            else:
                task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("shared", [False, True])
async def test_cancelled_batch_keeps_first_validated_occurrence(tmp_path, streaming, shared):
    responses = []
    checked = set()
    ready = asyncio.Event()
    pending = asyncio.Event()
    effects = []

    @tool
    async def write(key: str) -> str:
        effects.append(key)
        if key == "x":
            pending.set()
            await asyncio.Future()
        return key

    class Hooks(RunHooks):
        async def on_llm_end(self, context, agent, response):
            responses.append(response)

        async def on_tool_end(self, context, agent, tool, result):
            checked.add(context.tool_call_id)
            if {"a", "b"} <= checked:
                ready.set()

    def call(key):
        return function_call("write", {"key": key}, call_id=key)

    a = call("a")
    current = []
    for key in ("old", "a", "b", "x"):
        current.append(ResponseReasoningItem(id=f"rs_{key}", type="reasoning", summary=[]))
        current.append(a if key == "a" else call(key))
    # A duplicate can be a new object or the very same call. Only the first "a" ran.
    current.extend(
        [
            ResponseReasoningItem(id="rs_duplicate", type="reasoning", summary=[]),
            a if shared else call("a"),
        ]
    )
    model = ScriptedModel([[call("old")], current, [assistant_message("done")]])
    agent = Agent(name="support", model=model, tools=[write])
    db = tmp_path / "history.db"
    session = SQLiteSession("cancel", db)
    try:
        async with _cancel_run_on_exit(agent, session, Hooks(), streaming):
            await asyncio.wait_for(asyncio.gather(ready.wait(), pending.wait()), 5)
            # The first call is already saved. A late edit cannot make a new call a duplicate.
            old = responses[0].output[0]
            old.call_id = "a"
            old.arguments = call("a").arguments

        session.close()
        session = SQLiteSession("cancel", db)
        history = await session.get_items()
        assert _shape(history) == [
            "user",
            "function_call:old",
            "function_call_output:old",
            "reasoning",
            "function_call:a",
            "reasoning",
            "function_call:b",
            "function_call_output:a",
            "function_call_output:b",
        ]
        assert [i["id"] for i in history if i.get("type") == "reasoning"] == ["rs_a", "rs_b"]
        assert sorted(effects) == ["a", "b", "old", "x"]
        await Runner.run(agent, "continue", session=session)
        assert model.last_call is not None
        assert model.last_call.input == [*history, {"role": "user", "content": "continue"}]
    finally:
        session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("shared", [False, True])
async def test_cancelled_mixed_batch_stays_excluded_with_duplicate_native_calls(
    tmp_path, streaming, shared
):
    checked = asyncio.Event()
    pending = asyncio.Event()
    effects = []

    @tool
    async def write() -> str:
        effects.append("write")
        return "done"

    async def native(context, value):
        effects.append("native")
        pending.set()
        await asyncio.Future()

    class Hooks(RunHooks):
        async def on_tool_end(self, context, agent, tool, result):
            if tool.name == "write":
                checked.set()

    n = ResponseCustomToolCall(type="custom_tool_call", name="native", call_id="n", input="text")
    calls = [function_call("write", {}, call_id="a"), n, n if shared else n.model_copy(deep=True)]
    model = ScriptedModel(
        [
            get_exact_output_stream_step(calls) if streaming else calls,
            [assistant_message("done")],
        ]
    )
    agent = Agent(
        name="support",
        model=model,
        tools=[
            write,
            CustomTool(name="native", description="synthetic", on_invoke_tool=native),
        ],
    )
    db = tmp_path / "mixed.db"
    session = SQLiteSession("cancel", db)
    try:
        async with _cancel_run_on_exit(agent, session, Hooks(), streaming):
            await asyncio.wait_for(asyncio.gather(checked.wait(), pending.wait()), 5)

        session.close()
        session = SQLiteSession("cancel", db)
        history = await session.get_items()
        assert sorted(effects) == ["native", "write"]
        assert _shape(history) == ["user"]
        await Runner.run(agent, "continue", session=session)
        assert model.last_call is not None
        assert model.last_call.input == [*history, {"role": "user", "content": "continue"}]
    finally:
        session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_cancelled_batch_keeps_only_matching_program_children(tmp_path, streaming):
    parent = CallerProgram(type="program", caller_id="p")
    checked = set()
    ready = asyncio.Event()
    pending = asyncio.Event()

    def child(key):
        item = function_call("write", {"key": key}, call_id=key)
        item.caller = parent.model_copy()
        return item

    class Hooks(RunHooks):
        async def on_tool_start(self, context, agent, tool):
            if context.tool_call_id in ("direct", "restored"):
                context.tool_call.caller = None

        async def on_tool_end(self, context, agent, tool, result):
            checked.add(context.tool_call_id)
            if {"ok", "direct", "restored", "relabeled"} <= checked:
                ready.set()

    async def write(context, arguments):
        key = context.tool_call_id
        if key == "x":
            pending.set()
            await asyncio.Future()
        if key == "restored":
            context.tool_call.caller = parent.model_copy()
        if key == "relabeled":
            context.tool_call.caller.caller_id = "other"
        return key

    program = Program(id="prog", type="program", call_id="p", code="write()", fingerprint="test")
    first = [program, child("old")]
    current = [child(k) for k in ("ok", "direct", "restored", "relabeled", "x")]
    model = ScriptedModel(
        [
            get_exact_output_stream_step(first) if streaming else first,
            current,
            [assistant_message("done")],
        ]
    )
    write_tool = FunctionTool(
        name="write",
        description="write",
        params_json_schema={"type": "object"},
        on_invoke_tool=write,
        allowed_callers=["direct", "programmatic"],
    )
    agent = Agent(name="support", model=model, tools=[ProgrammaticToolCallingTool(), write_tool])
    db = tmp_path / "history.db"
    session = SQLiteSession("cancel", db)
    try:
        async with _cancel_run_on_exit(agent, session, Hooks(), streaming):
            await asyncio.wait_for(asyncio.gather(ready.wait(), pending.wait()), 5)
        session.close()
        session = SQLiteSession("cancel", db)
        saved = await session.get_items()
        assert _shape(saved) == [
            "user",
            "program:p",
            "function_call:old",
            "function_call_output:old",
            "function_call:ok",
            "function_call_output:ok",
        ]
        assert all(item["caller"] == parent.model_dump() for item in saved[2:])
        # The ordinary reader prunes the unfinished program as a unit. No orphan output.
        await Runner.run(agent, "next", session=session)
        assert model.last_call is not None
        assert model.last_call.input == [saved[0], {"role": "user", "content": "next"}]
    finally:
        session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "batch",
    [
        "accepted",
        "timed",
        "input_guarded",
        "lone",
        "terminal_guarded",
        "changed_args",
        "changed_id",
    ],
)
async def test_cancel_from_tool_cleanup_preserves_caller_outcome(batch):
    admitted = asyncio.Event()
    checked = asyncio.Event()
    blocked = asyncio.Event()
    second_cancel = asyncio.Event()

    @input_guardrail
    async def admit(context, agent, value):
        admitted.set()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    @output_guardrail
    async def check_output(context, agent, value):
        pytest.fail("The batch has not produced a final output.")

    responses = []
    seen = []

    async def write(context, arguments):
        key = json.loads(arguments)["key"]
        seen.append(key)
        if key == "a" and batch == "changed_id":
            responses[0].output[0].call_id = "x"
        if key == "x":
            if batch != "lone":
                await checked.wait()
            if batch == "input_guarded":
                await admitted.wait()
            blocked.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                assert task.cancel("second")
                second_cancel.set()
                raise
        return key

    class Hooks(RunHooks):
        async def on_llm_end(self, context, agent, response):
            responses.append(response)

        async def on_tool_start(self, context, agent, tool):
            if context.tool_call_id == "a" and batch == "changed_args":
                responses[0].output[0].arguments = '{"key":"other"}'

        async def on_tool_end(self, context, agent, tool, result):
            if batch == "changed_args":
                responses[0].output[0].arguments = original_arguments
            if batch == "changed_id":
                responses[0].output[0].call_id = "a"
            checked.set()

    keys = ("x",) if batch == "lone" else ("a", "x")
    calls = [function_call("write", {"key": k}, call_id=k) for k in keys]
    original_arguments = calls[0].arguments
    agent = Agent(
        name="support",
        model=ScriptedModel([calls]),
        tools=[
            FunctionTool(
                name="write",
                description="write",
                params_json_schema={
                    "type": "object",
                    "properties": {"key": {"type": "string"}},
                    "required": ["key"],
                    "additionalProperties": False,
                },
                on_invoke_tool=write,
                timeout_seconds=30 if batch == "timed" else None,
            )
        ],
        input_guardrails=[admit] if batch == "input_guarded" else [],
        output_guardrails=[check_output] if batch == "terminal_guarded" else [],
        tool_use_behavior="stop_on_first_tool" if batch == "terminal_guarded" else "run_llm_again",
    )
    session = SQLiteSession("cancel-cleanup")
    no_pair = batch in ("lone", "terminal_guarded", "changed_args", "changed_id")
    expected_args = _task_cancel_args("second") if no_pair else ("caller",)
    task = asyncio.create_task(_run_checking_cancellation(agent, session, Hooks(), expected_args))
    try:
        await asyncio.wait_for(blocked.wait(), 5)
        task.cancel("caller")
        await _assert_task_cancelled(task, "second" if no_pair else "caller")
        assert second_cancel.is_set()
        if batch == "changed_args":
            assert "other" in seen
        if no_pair:
            # Without a recoverable pair, a second cancellation keeps its existing behavior.
            assert _shape(await session.get_items()) == ["user"]
        else:
            assert _shape(await session.get_items()) == [
                "user",
                "function_call:a",
                "function_call_output:a",
            ]
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize(
    ("target", "field", "changed"),
    [
        ("context", "call_id", "other-id"),
        ("context", "name", "other-name"),
        ("context", "namespace", "other-namespace"),
        ("context", "arguments", '{"key":"other"}'),
        ("raw", "id", "other-item"),
        ("raw", "call_id", "other-id"),
        ("raw", "name", "other-name"),
        ("raw", "namespace", "other-namespace"),
        ("raw", "arguments", '{"key":"other"}'),
        ("raw", "status", "completed"),
    ],
)
async def test_cancelled_batch_matches_dispatch(streaming, target, field, changed):
    checked = asyncio.Event()
    calls = []
    seen = []

    class ById(ResponseFunctionToolCall):
        def __eq__(self, other):
            return isinstance(other, ResponseFunctionToolCall) and self.id == other.id

    class Hooks(RunHooks):
        async def on_llm_end(self, context, agent, response):
            call = response.output[0]
            calls.append((call, getattr(call, field, None)))
            if target == "context" and field == "call_id":
                call.call_id = changed

        async def on_tool_start(self, context, agent, tool):
            if context.tool_call_id != "a":
                return
            if target == "raw":
                context.tool_call = context.tool_call.model_copy(update={field: changed})
            elif field != "call_id":
                setattr(calls[0][0], field, changed)
                setattr(context, "tool_" + field, changed)

        async def on_tool_end(self, context, agent, tool, result):
            checked.set()

    def write(context, arguments):
        if context.tool_call_id == "x":
            return asyncio.Future()
        if target == "raw":
            seen.append(getattr(context.tool_call, field))
        elif field == "arguments":
            seen.append(arguments)
        else:
            seen.append(getattr(context, "tool_" + field))
        # Restore the public call after observing the actual handoff.
        call, original = calls[0]
        setattr(call, field, original)
        return asyncio.sleep(0, result="done")

    first = function_call("write", {"key": "a"}, call_id="a")
    if target == "raw":
        first = ById(**first.model_dump(exclude_unset=True, by_alias=True))
    model = ScriptedModel(
        [[first, function_call("write", {"key": "x"}, call_id="x")], [assistant_message("done")]]
    )
    agent = Agent(
        name="support",
        model=model,
        tools=[
            FunctionTool(
                name="write",
                description="write",
                params_json_schema={
                    "type": "object",
                    "properties": {"key": {"type": "string"}},
                    "required": ["key"],
                    "additionalProperties": False,
                },
                on_invoke_tool=write,
            )
        ],
    )
    session = SQLiteSession("cancel-dispatch")
    try:
        async with _cancel_run_on_exit(agent, session, Hooks(), streaming):
            await asyncio.wait_for(checked.wait(), 5)
        assert seen == [changed]
        saved = await session.get_items()
        assert _shape(saved) == (
            ["user", "function_call:a", "function_call_output:a"] if field == "status" else ["user"]
        )
        await Runner.run(agent, "next", session=session)
        assert model.last_call is not None
        assert model.last_call.input == [*saved, {"role": "user", "content": "next"}]
    finally:
        session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_cancelled_batch_snapshot_failure_drains_sibling(streaming):
    armed, checked, started, stopped, release = (asyncio.Event() for _ in range(5))
    effects = []

    class Call(ResponseFunctionToolCall):
        def model_dump(self, **kwargs):
            if armed.is_set():
                raise GeneratorExit("snapshot")
            return super().model_dump(**kwargs)

    @tool
    async def write(key: str) -> str:
        if key == "x":
            started.set()
            try:
                await release.wait()
                effects.append(key)
            finally:
                stopped.set()
        return key

    class Hooks(RunHooks):
        async def on_tool_end(self, context, agent, tool, result):
            checked.set()

    first = function_call("write", {"key": "a"}, call_id="a")
    call = Call(**first.model_dump(exclude_unset=True, by_alias=True))
    model = ScriptedModel([[call, function_call("write", {"key": "x"}, call_id="x")]])
    agent = Agent(name="support", model=model, tools=[write])
    session = SQLiteSession("snapshot")
    try:
        if streaming:
            stream = Runner.run_streamed(agent, "go", session=session, hooks=Hooks())

            async def drain():
                async for _ in stream.stream_events():
                    pass

            task = asyncio.create_task(drain())
        else:
            task = asyncio.create_task(Runner.run(agent, "go", session=session, hooks=Hooks()))
        await asyncio.wait_for(asyncio.gather(checked.wait(), started.wait()), 5)
        armed.set()
        if streaming:
            stream.cancel(mode="immediate")
        else:
            task.cancel("caller")
        with pytest.raises(GeneratorExit, match="snapshot"):
            await asyncio.wait_for(task, 5)
        assert stopped.is_set()
        release.set()
        assert effects == []
        assert _shape(await session.get_items()) == ["user"]
    finally:
        armed.clear()
        release.set()
        await asyncio.wait_for(stopped.wait(), 5)
        session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "save"),
    [
        ("run", "slow"),
        ("consumer", "slow"),
        ("run", "cancel"),
        ("run", "group"),
        ("stream", "group"),
        ("run", "exit"),
        ("run", "unknown"),
        ("run", "committed"),
        ("run", "interrupt"),
        ("guarded", "interrupt"),
    ],
)
async def test_cancelled_batch_settles_one_session_write(mode, save):
    checked = asyncio.Event()
    saving = asyncio.Event()
    release = asyncio.Event()
    attempts = []

    class BrokenHandler(logging.Handler):
        def emit(self, record):
            raise OSError("logging unavailable")

    class HybridCancellation(asyncio.CancelledError, Exception):
        pass

    class Session(SQLiteSession):
        async def add_items(self, items):
            if any(item.get("type") == "function_call_output" for item in items):
                attempts.append(_shape(items))
                saving.set()
                await release.wait()
                if save == "cancel":
                    raise asyncio.CancelledError("session")
                if save in ("group", "exit", "unknown"):
                    cause = {
                        "group": OSError("save"),
                        "exit": GeneratorExit(),
                        "unknown": BaseException(),
                    }[save]
                    raise BaseExceptionGroup(
                        "session",
                        [
                            cause,
                            BaseExceptionGroup(
                                "drain", [asyncio.CancelledError(), HybridCancellation()]
                            ),
                        ],
                    )
                await super().add_items(items)
                if save == "committed":
                    raise OSError("acknowledgement lost")
                return
            await super().add_items(items)

    @tool
    async def write(key: str) -> str:
        if key == "x":
            await asyncio.Future()
        return key

    class Hooks(RunHooks):
        async def on_tool_end(self, context, agent, tool, result):
            checked.set()

    @input_guardrail
    async def admit(context, agent, value):
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    agent = Agent(
        name="support",
        model=ScriptedModel([[function_call("write", {"key": k}, call_id=k) for k in ("a", "x")]]),
        tools=[write],
        input_guardrails=[admit] if mode == "guarded" else [],
    )
    session = Session("cancel-save")
    logger = logging.getLogger("openai.agents")
    handler = BrokenHandler(logging.WARNING)
    stream = None

    async def drain():
        assert stream is not None
        async for _ in stream.stream_events():
            pass

    if mode in ("consumer", "stream"):
        stream = Runner.run_streamed(agent, "go", session=session, hooks=Hooks())
        task = asyncio.create_task(drain())
    else:
        task = asyncio.create_task(_run_checking_cancellation(agent, session, Hooks(), ("caller",)))
    try:
        await asyncio.wait_for(checked.wait(), 5)
        if mode == "stream":
            assert stream is not None
            stream.cancel(mode="immediate")
        else:
            task.cancel("caller")
        await asyncio.wait_for(saving.wait(), 5)
        if mode == "consumer":
            # A cancelled queue consumer can return before the producer finishes saving.
            await _assert_task_cancelled(task, "caller")
        else:
            assert not task.done()
        assert _shape(await session.get_items()) == ["user"]
        if save == "group":
            logger.addHandler(handler)
        if save == "interrupt":
            task.cancel("second")
        release.set()
        if mode == "consumer":
            await asyncio.wait_for(drain(), 5)
        elif mode == "stream":
            await asyncio.wait_for(task, 5)
        elif save in ("exit", "unknown"):
            with pytest.raises(BaseExceptionGroup, match="session"):
                await asyncio.wait_for(task, 5)
        else:
            await _assert_task_cancelled(task, "caller")
        pair = ["function_call:a", "function_call_output:a"]
        assert attempts == [pair]
        assert _shape(await session.get_items()) == (
            ["user"]
            if save in ("cancel", "interrupt", "group", "exit", "unknown")
            else ["user", *pair]
        )
    finally:
        logger.removeHandler(handler)
        handler.close()
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if stream is not None and stream.run_loop_task is not None:
            await asyncio.gather(stream.run_loop_task, return_exceptions=True)
        session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_cancelled_batch_uses_turn_settings_without_resolving_again(streaming):
    responses = []
    checked = asyncio.Event()
    started = asyncio.Event()

    class Settings(ModelSettings):
        def resolve(self, override):
            if started.is_set():
                raise RuntimeError("Do not resolve settings again during cancellation")
            return super().resolve(override)

    @tool
    async def write(key: str) -> str:
        if key == "x":
            await checked.wait()
            started.set()
            try:
                await asyncio.Future()
            finally:
                responses[0].response_id = "changed-response"
        return key

    class Hooks(RunHooks):
        async def on_llm_end(self, context, agent, response):
            responses.append(response)

        async def on_agent_start(self, context, agent):
            agent.model_settings.store = False

        async def on_tool_end(self, context, agent, tool, result):
            agent.model_settings.store = True
            checked.set()

    model = ScriptedModel([[function_call("write", {"key": k}, call_id=k) for k in ("a", "x")]])
    agent = Agent(
        name="support",
        model=model,
        model_settings=Settings(store=True),
        tools=[write],
    )
    deferred = []

    class Session(SQLiteSession):
        async def run_compaction(self, args):
            pytest.fail("Compaction must be deferred for local tool outputs")

        async def _defer_compaction(self, response_id, *, store):
            deferred.append((response_id, store))

    session = Session("cancel-settings")
    try:
        async with _cancel_run_on_exit(agent, session, Hooks(), streaming):
            await asyncio.wait_for(started.wait(), 5)
        assert model.last_call is not None
        assert model.last_call.model_settings.store is False
        assert deferred == [("resp-789", False)]
        assert _shape(await session.get_items()) == [
            "user",
            "function_call:a",
            "function_call_output:a",
        ]
    finally:
        session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_cancelled_batch_cannot_reverse_an_input_rejection(tmp_path, streaming):
    checked = asyncio.Event()
    pending = asyncio.Event()
    rejected = asyncio.Event()
    verdict = GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    @input_guardrail
    async def admission(context, agent, value):
        await checked.wait()
        await pending.wait()
        return verdict

    @tool
    async def write(key: str) -> str:
        if key == "x":
            pending.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                # The tripwire has already fired and caused this tool's cancellation.
                rejected.set()
                verdict.tripwire_triggered = False
                if stream is not None:
                    stream.cancel()
                else:
                    task.cancel("caller")
                raise
        return key

    class Hooks(RunHooks):
        async def on_tool_end(self, context, agent, tool, result):
            checked.set()

    model = ScriptedModel(
        [
            [function_call("write", {"key": k}, call_id=k) for k in ("a", "x")],
            [assistant_message("done")],
        ]
    )
    agent = Agent(name="support", model=model, tools=[write], input_guardrails=[admission])
    db = tmp_path / "rejected.db"
    session = SQLiteSession("cancel", db)
    stream = None
    try:
        if streaming:
            stream = Runner.run_streamed(agent, "go", session=session, hooks=Hooks())

            async def drain():
                async for _ in stream.stream_events():
                    pass

            task = asyncio.create_task(drain())
            await asyncio.wait_for(task, 5)
        else:
            task = asyncio.create_task(Runner.run(agent, "go", session=session, hooks=Hooks()))
            await _assert_task_cancelled(task, "caller")
        assert rejected.is_set()
        session.close()
        session = SQLiteSession("cancel", db)
        history = await session.get_items()
        assert _shape(history) == ["user"]
        await Runner.run(Agent(name="next", model=model), "continue", session=session)
        assert model.last_call is not None
        assert model.last_call.input == [*history, {"role": "user", "content": "continue"}]
    finally:
        if stream is not None:
            stream.cancel()
            if stream.run_loop_task is not None:
                await asyncio.gather(stream.run_loop_task, return_exceptions=True)
        session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("gate", ["input_pending", "terminal", "nonterminal"])
async def test_cancelled_batch_respects_agent_guardrails(gate):
    checked = asyncio.Event()
    blocked = asyncio.Event()
    release = asyncio.Event()

    @input_guardrail
    async def admission(context, agent, value):
        if gate == "input_pending":
            await release.wait()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    @output_guardrail
    async def terminal_check(context, agent, value):
        pytest.fail("The batch has not produced a final output.")

    @tool
    async def write(key: str) -> str:
        if key == "x":
            await checked.wait()
            blocked.set()
            await release.wait()
        return key

    class Hooks(RunHooks):
        async def on_tool_end(self, context, agent, tool, result):
            if context.tool_call_id == "a":
                checked.set()

    agent = Agent(
        name="support",
        model=ScriptedModel([[function_call("write", {"key": k}, call_id=k) for k in ("a", "x")]]),
        tools=[write],
        input_guardrails=[admission],
        output_guardrails=[terminal_check],
        tool_use_behavior="stop_on_first_tool" if gate == "terminal" else "run_llm_again",
    )
    session = SQLiteSession("cancel-guarded")
    task = asyncio.create_task(Runner.run(agent, "go", session=session, hooks=Hooks()))
    try:
        await asyncio.wait_for(blocked.wait(), 5)
        task.cancel("caller")
        if gate == "nonterminal":
            # Let X return in the same loop iteration as the parent's cancellation request.
            release.set()
        await _assert_task_cancelled(task, "caller")
        expected = ["function_call:a", "function_call_output:a"] if gate == "nonterminal" else []
        assert _shape(await session.get_items()) == ["user", *expected]
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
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
async def test_streamed_partial_history_waits_for_input_verdict(monkeypatch, verdict: str):
    from agents.run_internal import run_loop

    finished = asyncio.Event()
    release_verdict = asyncio.Event()
    waiting_for_verdict = asyncio.Event()
    effects: list[str] = []
    original_wait = run_loop.input_guardrail_tripwire_triggered_for_stream

    async def observe_verdict_wait(*args, **kwargs):
        # Control the ordering at the existing verdict wait; all assertions below
        # exercise the public run result and Session, not the helper's call shape.
        waiting_for_verdict.set()
        return await original_wait(*args, **kwargs)

    monkeypatch.setattr(
        run_loop, "input_guardrail_tripwire_triggered_for_stream", observe_verdict_wait
    )

    @input_guardrail
    async def delayed_verdict(context, agent, input):
        await release_verdict.wait()
        if verdict == "error":
            raise ValueError("synthetic input verdict failure")
        return GuardrailFunctionOutput(
            output_info="checked", tripwire_triggered=verdict == "reject"
        )

    @tool
    async def completed_tool() -> str:
        effects.append("done")
        return "completed"

    @tool(failure_error_function=None)
    async def failed_tool() -> str:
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
    result = Runner.run_streamed(agent, "go", session=session, hooks=Hooks())

    async def consume():
        async for _ in result.stream_events():
            pass

    consumer = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(waiting_for_verdict.wait(), timeout=5)
        assert effects == ["done"]
        assert result.new_items == []
        assert _shape(await session.get_items()) == ["user"]
        assert result.run_loop_task is not None
        if verdict == "cancel":
            result.run_loop_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await result.run_loop_task
            assert result._input_guardrails_task is not None
            assert result._input_guardrails_task.cancelled()
        else:
            release_verdict.set()
            with pytest.raises(UserError, match="synthetic sibling failure"):
                await result.run_loop_task
            with pytest.raises(UserError, match="synthetic sibling failure"):
                await consumer
        expected = ["function_call:done", "function_call_output:done"] if verdict == "pass" else []
        assert _shape(result.to_input_list()) == ["user", *expected]
        assert _shape(await session.get_items()) == ["user", *expected]
        state = result.to_state()
        assert _shape([item.to_input_item() for item in state._generated_items]) == expected
    finally:
        release_verdict.set()
        if result.run_loop_task is not None and not result.run_loop_task.done():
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
@pytest.mark.parametrize(
    "verdict", ["pass", "reject", "error", "cancel", "cancel_at_verdict", "tool_cancel"]
)
async def test_nonstreamed_partial_history_waits_for_input_verdict(monkeypatch, verdict):
    completed = asyncio.Event()
    release = asyncio.Event()
    waiting = asyncio.Event()
    guardrail_exited = asyncio.Event()
    original_wait = asyncio.wait

    async def observe_wait(tasks, *args, **kwargs):
        if len(tasks) == 1 and any(
            isinstance(task, asyncio.Task) and task.get_coro().__name__ == "run_input_guardrails"
            for task in tasks
        ):
            waiting.set()
        return await original_wait(tasks, *args, **kwargs)

    monkeypatch.setattr(asyncio, "wait", observe_wait)

    @input_guardrail
    async def delayed(context, agent, input):
        try:
            await release.wait()
            if verdict == "error":
                raise ValueError("synthetic verdict failure")
            return GuardrailFunctionOutput(
                output_info="checked", tripwire_triggered=verdict == "reject"
            )
        finally:
            guardrail_exited.set()

    @tool
    async def done() -> str:
        return "completed"

    @tool(failure_error_function=None)
    async def fail() -> str:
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
    run_task = asyncio.create_task(Runner.run(agent, "go", session=session, hooks=Hooks()))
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
                verdict_task = next(
                    task
                    for task in asyncio.all_tasks()
                    if task.get_coro().__name__ == "run_input_guardrails"
                )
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
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("wrapped", [False, True])
async def test_cyclic_completed_output_preserves_selected_failure_and_history(streaming, wrapped):
    completed = asyncio.Event()
    value: dict[str, Any] = {"status": ["created"]}
    tool_output = (value,) if wrapped else value
    value["children"] = [{"parent": tool_output}]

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
            if streaming:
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
        assert copied_value["children"][0]["parent"] is snapshot
        value["status"].append("late mutation")
        assert copied_value["status"] == ["created"]
        assert _shape(await session.get_items()) == [
            "user",
            "function_call:ticket",
            "function_call_output:ticket",
        ]
    finally:
        session.close()
