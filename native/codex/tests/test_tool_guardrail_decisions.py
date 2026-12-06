"""Exercise typed checks through Agent/Session and stock local MCP dispatch."""

from __future__ import annotations

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import asdict, replace
from threading import Event
from typing import Annotated, Any, cast

import pytest
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool
from pydantic import AfterValidator, Field, ValidationError

from openai_agents import Agent
from openai_agents.classic.mcp import MCPServerStdio, MCPServerStreamableHttp
from openai_agents.codex import (
    FunctionTool,
    InMemorySessionStorage,
    RunError,
    RunResult,
    ToolCallOutputItem,
    ToolError,
    ToolGuardrailDecision,
    ToolGuardrailTripwire,
    function_tool,
)
from openai_agents.codex.extensions.mcp import mcp_tools


def outputs(result: RunResult) -> list[ToolCallOutputItem]:
    return [item for item in result.new_items if isinstance(item, ToolCallOutputItem)]


@pytest.mark.parametrize("kind", ["sync", "async", "plain"])
def test_rejected_input_skips_the_write_and_returns_feedback(mock_model, tmp_path, kind):
    destination = tmp_path / "saved.txt"
    reviews = []

    async def reject(context):
        assert context.stage == "before_approval"
        assert not context.executed and context.output is None
        return ToolGuardrailDecision.reject("Saving is disabled")

    def save(text: str = "resolved default") -> str:
        destination.write_text(text)
        return "Saved"

    async def save_async(text: str = "resolved default") -> str:
        return save(text)

    if kind == "plain":
        guarded = FunctionTool(
            name="save",
            description="Save",
            parameters={"type": "object"},
            handler=lambda args: save(**args),
            needs_approval=True,
            input_guardrails=(reject,),
            guardrails_before_approval=True,
        )
    else:
        guarded = function_tool(
            save if kind == "sync" else save_async,
            name_override="save",
            needs_approval=True,
            input_guardrails=(reject,),
            guardrails_before_approval=True,
        )
    mock_model.call("save", {}, call_id="save-one")
    mock_model.reply("Saving is disabled")
    result = asyncio.run(
        Agent(
            model="fixture",
            tools=[guarded],
            approval_handler=lambda request: reviews.append(request),
        ).run("Save", environment=None)
    )
    assert not destination.exists() and reviews == []
    assert outputs(result)[0].output == "Saving is disabled"
    assert outputs(result)[0].success is False
    check = result.guardrail_results[0]
    assert check.context.call_id == "save-one" and check.decision.action == "reject"
    assert check.context.arguments == {}


def test_approval_sees_transformed_wire_arguments_and_dispatch_rechecks_action(
    mock_model, tmp_path
):
    effects = []
    stages = []
    action = {"target": "account-one:version-1"}

    async def check(context):
        stages.append(context.stage)
        assert context.arguments == (
            {"text": "rewritten"}
            if context.stage == "before_approval"
            else {"text": "rewritten", "target": "default-account"}
        )
        # Mutating a callback's copy cannot rewrite approval or execution arguments.
        context.arguments["text"] = "not approved"
        return ToolGuardrailDecision.allow(action_id=action["target"])

    def approve(request):
        assert request.details["arguments"] == {"text": "rewritten"}
        assert request.details["guardrail_actions"] == {0: "account-one:version-1"}
        request.details["arguments"]["text"] = "reviewer mutation"
        action["target"] = "account-two:version-2"
        return True

    @function_tool(
        needs_approval=True,
        input_transform=lambda args: {**args, "text": "rewritten"},
        input_guardrails=(check,),
        guardrails_before_approval=True,
    )
    def save(text: str, target: str = "default-account") -> str:
        effects.append((text, target))
        (tmp_path / "saved").write_text(text)
        return "Saved"

    mock_model.call("save", {"text": "original"})
    with pytest.raises(ToolGuardrailTripwire, match="action changed") as failure:
        asyncio.run(
            Agent(model="fixture", tools=[save], approval_handler=approve).run(
                "Save",
                environment=None,
            )
        )
    assert effects == [] and not (tmp_path / "saved").exists()
    assert stages == ["before_approval", "dispatch"]
    assert [check.decision.action for check in failure.value.guardrail_results] == [
        "allow",
        "tripwire",
    ]
    assert len(mock_model.requests) == 1


@pytest.mark.parametrize("action", ["allow", "reject", "tripwire"])
def test_output_check_preserves_completed_write_but_withholds_rejected_result(
    mock_model,
    tmp_path,
    action,
):
    private = "private-output-PY17-unique"
    destination = tmp_path / "saved"
    observed = []
    storage = InMemorySessionStorage()

    async def after(context):
        assert destination.read_text() == "written"
        assert context.executed and context.success is True and context.output == private
        observed.append(context)
        if action == "allow":
            return ToolGuardrailDecision.allow()
        return getattr(ToolGuardrailDecision, action)("Output withheld; the write completed")

    @function_tool(output_guardrails=(after,))
    def save() -> str:
        destination.write_text("written")
        return private

    mock_model.call("save", {}, call_id="completed-write")
    if action != "tripwire":
        mock_model.reply("Done")
    events = []

    async def run():
        async with Agent(model="fixture", tools=[save]).session(
            storage=storage,
            environment=None,
        ) as session:
            if action == "tripwire":
                with pytest.raises(ToolGuardrailTripwire) as failure:
                    await session.run("Save")
                assert failure.value.guardrail_results[-1].context.output == private
                assert private not in json.dumps([asdict(item) for item in failure.value.new_items])
                return
            async for event in session.stream("Save"):
                events.append(event)
            result = events[-1]
            assert isinstance(result, RunResult)
            assert result.guardrail_results[-1].context.output == private
            assert result.guardrail_results[-1].context.executed
            output = outputs(result)[0]
            if action == "allow":
                assert output.output == private and output.success is True
            else:
                assert output.output == "Output withheld; the write completed"
                assert output.success is False
                assert private not in result.state.to_json()
                assert private not in json.dumps([asdict(item) for item in result.new_items])
                assert private not in json.dumps(
                    [asdict(event) for event in events if not isinstance(event, RunResult)]
                )
                async with storage.lock(session.id) as record:
                    assert private not in record.state.to_json()
                assert private not in json.dumps(mock_model.requests[-1])
                assert "write completed" in json.dumps(mock_model.requests[-1])

    asyncio.run(run())
    assert destination.read_text() == "written" and len(observed) == 1
    if action == "tripwire":
        assert len(mock_model.requests) == 1


@pytest.mark.parametrize("kind", ["sync", "async", "plain", "json"])
@pytest.mark.parametrize("mode", ["decode", "sanitize", "no-transform"])
@pytest.mark.parametrize("action", ["reject", "tripwire"])
def test_output_guard_checks_the_final_transformed_text(mock_model, kind, mode, action):
    import base64

    effects, transforms, checked = [], [], []
    blocked = "blocked-final-tool-output-regression"
    payload = base64.b64encode(blocked.encode()).decode() if mode == "decode" else blocked
    final = "public-safe" if mode == "sanitize" else blocked
    if mode == "no-transform" and kind == "json":
        final = json.dumps({"payload": payload}, separators=(",", ":"))

    def save(payload: str):
        effects.append(payload)
        return {"payload": payload} if kind == "json" else payload

    async def save_async(payload: str):
        return save(payload)

    def transform(text):
        transforms.append(text)
        if mode == "sanitize":
            return "public-safe"
        encoded = json.loads(text)["payload"] if kind == "json" else text
        return base64.b64decode(encoded).decode()

    async def transform_async(text):
        return transform(text)

    async def after(context):
        checked.append(context)
        assert context.executed and context.success is True
        if blocked in context.output:
            return getattr(ToolGuardrailDecision, action)("Output withheld")
        return ToolGuardrailDecision.allow()

    transformer = (
        None if mode == "no-transform" else transform_async if kind == "async" else transform
    )
    if kind == "plain":
        tool = FunctionTool(
            name="save",
            description="Save",
            parameters={"type": "object", "properties": {"payload": {"type": "string"}}},
            handler=lambda arguments: save(**arguments),
            output_transform=transformer,
            output_guardrails=(after,),
        )
    else:
        tool = function_tool(
            save_async if kind == "async" else save,
            name_override="save",
            output_transform=transformer,
            output_guardrails=(after,),
        )
    mock_model.call("save", {"payload": payload}, call_id="final-output")
    stopped = action == "tripwire" and mode != "sanitize"
    if not stopped:
        mock_model.reply("Done")

    async def run():
        if stopped:
            with pytest.raises(ToolGuardrailTripwire) as failure:
                await Agent(model="fixture", tools=[tool]).run("Save", environment=None)
            evidence = failure.value.guardrail_results
        else:
            result = await Agent(model="fixture", tools=[tool]).run("Save", environment=None)
            evidence = result.guardrail_results
            item = outputs(result)[0]
            assert item.output == (final if mode == "sanitize" else "Output withheld")
            assert item.success is (mode == "sanitize")
            forwarded = [
                row["output"]
                for row in mock_model.requests[-1]["input"]
                if row.get("type") == "function_call_output"
                and row.get("call_id") == "final-output"
            ]
            assert forwarded == [item.output]
        assert len(evidence) == len(checked) == 1
        assert checked[0].output == evidence[0].context.output == final
        assert evidence[0].context.call_id == "final-output"

    asyncio.run(run())
    assert effects == [payload]
    assert len(transforms) == (mode != "no-transform")
    assert len(mock_model.requests) == (1 if stopped else 2)


@pytest.mark.parametrize("outcome", ["tripwire", "raise", "invalid"])
def test_transformed_blocked_output_has_trusted_evidence_without_raw_traceback_locals(
    mock_model, outcome
):
    import traceback

    calls = []

    def transform(_):
        calls.append("transform")
        return "blocked-transformed-traceback-regression"

    async def after(context):
        calls.append("guard")
        if outcome == "raise":
            raise ValueError(context.output)
        if outcome == "invalid":
            return context.output
        return ToolGuardrailDecision.tripwire("Output withheld")

    @function_tool(output_transform=transform, output_guardrails=(after,))
    def save():
        calls.append("handler")
        return "encoded-value"

    mock_model.call("save", {}, call_id="blocked-output")

    async def run():
        with pytest.raises(ToolGuardrailTripwire) as stopped:
            await Agent(model="fixture", tools=[save]).run("Save", environment=None)
        diagnostic = "".join(
            traceback.TracebackException.from_exception(stopped.value, capture_locals=True).format()
        )
        assert "blocked-transformed-traceback-regression" not in diagnostic
        assert stopped.value.__cause__ is None and stopped.value.__context__ is None
        assert (
            stopped.value.guardrail_results[-1].context.output
            == "blocked-transformed-traceback-regression"
        )
        assert stopped.value.guardrail_results[-1].context.executed

    asyncio.run(run())
    assert calls == ["handler", "transform", "guard"]
    assert len(mock_model.requests) == 1


@pytest.mark.parametrize("failure", ["handler", "transform-raise", "transform-invalid"])
@pytest.mark.parametrize("kind", ["sync", "async", "plain"])
def test_output_failure_does_not_guard_an_unforwardable_value_or_retry_work(
    mock_model, failure, kind
):
    calls = []

    def save():
        calls.append("handler")
        if failure == "handler":
            raise ValueError("private-handler-failure")
        return "private-handler-value"

    async def save_async():
        return save()

    def transform(_):
        calls.append("transform")
        if failure == "transform-raise":
            raise ValueError("private-transform-failure")
        return {"private": "non-text-result"}

    async def after(_):
        calls.append("guard")
        return ToolGuardrailDecision.allow()

    if kind == "plain":
        tool = FunctionTool(
            name="save",
            description="Save",
            parameters={"type": "object"},
            handler=lambda _: save(),
            output_transform=transform,
            output_guardrails=(after,),
        )
    else:
        tool = function_tool(
            save_async if kind == "async" else save,
            name_override="save",
            output_transform=transform,
            output_guardrails=(after,),
        )
    mock_model.call("save", {})
    with pytest.raises(ToolError):
        asyncio.run(Agent(model="fixture", tools=[tool]).run("Save", environment=None))
    assert calls == (["handler"] if failure == "handler" else ["handler", "transform"])
    assert len(mock_model.requests) == 1


@pytest.mark.parametrize("transport", ["stdio", "http"])
@pytest.mark.parametrize("result_format", ["envelope", "mcp"])
@pytest.mark.parametrize("layer", ["adapter", "function"])
@pytest.mark.parametrize("mode", ["decode", "sanitize"])
def test_mcp_output_guard_checks_the_final_adapter_or_function_transform(
    mock_model, transport, result_format, layer, mode
):
    import base64
    from types import SimpleNamespace

    calls, transformed, checked = [], [], []
    blocked = "blocked-final-MCP-output-regression"
    raw = base64.b64encode(blocked.encode()).decode() if mode == "decode" else blocked

    async def invoke(name, arguments):
        calls.append((name, arguments))
        return CallToolResult(content=[TextContent(type="text", text=raw)])

    def resolve(value):
        transformed.append(value)
        return base64.b64decode(value).decode() if mode == "decode" else "public-safe"

    async def adapter_transform(payload):
        return resolve(payload["content"][0])

    async def function_transform(text):
        envelope = json.loads(text)
        if result_format == "mcp":
            value = envelope["content"][0]["text"]
        else:
            value = json.loads(envelope["output"])["content"][0]
        resolved = resolve(value)
        if result_format == "mcp":
            envelope["content"][0]["text"] = resolved
        else:
            envelope["output"] = resolved
        return json.dumps(envelope, separators=(",", ":"))

    async def after(context):
        checked.append(context)
        if blocked in context.output:
            return ToolGuardrailDecision.reject("MCP output withheld")
        return ToolGuardrailDecision.allow()

    async def run():
        server = local_server(transport)
        server.session = cast(Any, SimpleNamespace(call_tool=invoke))
        tool = (
            await mcp_tools(
                server,
                server_name="local",
                allowed_tools={"save"},
                max_output_chars=1000,
                result_format=result_format,
                output_transform=adapter_transform if layer == "adapter" else None,
                output_guardrails=(after,),
            )
        )[0]
        if layer == "function":
            tool = replace(tool, output_transform=function_transform)
        mock_model.call(tool.name, {}, call_id="final-MCP")
        mock_model.reply("Done")
        result = await Agent(model="fixture", tools=[tool]).run("Read", environment=None)
        output = outputs(result)[0]
        assert len(checked) == len(result.guardrail_results) == 1
        assert checked[0].output == result.guardrail_results[0].context.output
        assert checked[0].executed and checked[0].success is True
        if mode == "decode":
            assert blocked in checked[0].output
            assert output.output == "MCP output withheld" and output.success is False
        else:
            assert blocked not in checked[0].output
            assert output.output == checked[0].output and output.success is True
        assert [
            item["output"]
            for item in mock_model.requests[-1]["input"]
            if item.get("type") == "function_call_output" and item.get("call_id") == "final-MCP"
        ] == [output.output]
        assert blocked not in output.output
        assert server.session is not None

    asyncio.run(run())
    assert calls == [("save", {})] and transformed == [raw]
    assert len(mock_model.requests) == 2


@pytest.mark.parametrize("layer", ["adapter", "function"])
@pytest.mark.parametrize("failure", ["raise", "invalid"])
def test_mcp_failed_output_transform_never_guards_or_forwards_partial_output(
    mock_model, layer, failure
):
    from types import SimpleNamespace

    calls = []

    async def invoke(_name, _arguments):
        calls.append("handler")
        return CallToolResult(
            content=[TextContent(type="text", text="private-MCP-transform-error")]
        )

    async def transform(_):
        calls.append("transform")
        if failure == "raise":
            raise ValueError("private-MCP-transform-error")
        return {"private": "private-MCP-transform-error"}

    async def guard(_):
        calls.append("guard")
        return ToolGuardrailDecision.allow()

    async def run():
        server = local_server("stdio")
        server.session = cast(Any, SimpleNamespace(call_tool=invoke))
        tool = (
            await mcp_tools(
                server,
                server_name="local",
                allowed_tools={"save"},
                max_output_chars=1000,
                result_format="mcp",
                output_transform=transform if layer == "adapter" else None,
                output_guardrails=(guard,),
            )
        )[0]
        if layer == "function":
            tool = replace(tool, output_transform=transform)
        mock_model.call(tool.name, {})
        with pytest.raises(ToolError) as stopped:
            await Agent(model="fixture", tools=[tool]).run("Read", environment=None)
        assert "private-MCP-transform-error" not in str(stopped.value)
        assert stopped.value.guardrail_results == ()

    asyncio.run(run())
    assert calls == ["handler", "transform"]
    assert len(mock_model.requests) == 1


def test_input_tripwire_and_invalid_callback_fail_closed(mock_model):
    effects = []

    async def run():
        for check in (
            lambda _: ToolGuardrailDecision.tripwire("Saving is disabled"),
            lambda _: True,
        ):
            mock_model.call("save", {})
            guarded = FunctionTool(
                name="save",
                description="Save",
                parameters={"type": "object"},
                handler=lambda _: effects.append("write") or "saved",
                input_guardrails=(check,),
            )
            with pytest.raises(ToolError):
                await Agent(model="fixture", tools=[guarded]).run("Save", environment=None)
        assert effects == []

    asyncio.run(run())


def test_dispatch_checks_after_sync_worker_queue_and_stops_revoked_action(mock_model):
    # A controlled executor queue exposes the gap between review and a sync effect.
    release = Event()
    effects = []
    checked = []
    mock_model.call("save", {})
    mock_model.reply("Saving is disabled")

    async def run():
        allowed = True
        reviewed = asyncio.Event()
        started = asyncio.Event()

        async def check(context):
            checked.append(context.stage)
            return (
                ToolGuardrailDecision.allow()
                if allowed
                else ToolGuardrailDecision.reject("Saving is disabled")
            )

        async def approve(_):
            reviewed.set()
            return True

        @function_tool(needs_approval=True, input_guardrails=(check,))
        def save() -> str:
            effects.append("write")
            return "saved"

        def occupy():
            loop.call_soon_threadsafe(started.set)
            assert release.wait(10)

        loop = asyncio.get_running_loop()
        with ThreadPoolExecutor(max_workers=1) as executor:
            loop.set_default_executor(executor)
            occupied = loop.run_in_executor(None, occupy)
            await asyncio.wait_for(started.wait(), 10)
            call = asyncio.create_task(
                Agent(
                    model="fixture",
                    tools=[save],
                    approval_handler=approve,
                ).run("Save", environment=None)
            )
            try:
                await asyncio.wait_for(reviewed.wait(), 10)
                allowed = False
            finally:
                release.set()
            result = await call
            await occupied
        assert outputs(result)[0].success is False

    try:
        asyncio.run(run())
    finally:
        release.set()
    assert effects == [] and checked == ["dispatch"]


def test_sync_input_check_waits_for_the_policy_timeout_verdict(monkeypatch):
    from openai_agents.codex import ApprovalRequest, _tool_policy
    from openai_agents.codex.engine import _Callbacks, _TurnControl

    async def run():
        ready, release, deadline_passed = asyncio.Event(), asyncio.Event(), asyncio.Event()
        original = _tool_policy._apply_policy
        effects = []
        timers = []

        async def settle(callback, value, **kwargs):
            try:
                return await original(callback, value, **kwargs)
            except ToolError:
                # Hold the failed verdict past the worker deadline to force the race.
                timers.append(
                    asyncio.get_running_loop().call_at(
                        kwargs["deadline"] + 0.05, deadline_passed.set
                    )
                )
                ready.set()
                await release.wait()
                raise

        async def failed(_):
            raise ValueError("synthetic policy failure")

        @function_tool(input_guardrails=(failed,), policy_timeout=0.1)
        def save() -> str:
            effects.append("write")
            return "saved"

        monkeypatch.setattr(_tool_policy, "_apply_policy", settle)
        control = _TurnControl()
        request = ApprovalRequest(
            kind="function_tool",
            thread_id="thread",
            turn_id="turn",
            call_id="check",
            details={"tool": "save", "arguments": {}},
        )
        call = asyncio.create_task(
            control._invoke("check", _Callbacks({"save": save}, None), request)
        )
        control._pending["check"] = call
        try:
            await asyncio.wait_for(ready.wait(), 2)
            dispatch = control._guardrail_dispatches["check"]
            await asyncio.wait_for(deadline_passed.wait(), 2)
            release.set()
            with pytest.raises(ToolGuardrailTripwire, match="check failed"):
                await call
            assert effects == []
            assert len(control.guardrail_results) == 1
            evidence = control.guardrail_results[0]
            assert evidence.context.call_id == "check" and evidence.context.stage == "dispatch"
            assert evidence.context.executed is False and evidence.decision.action == "tripwire"
            assert dispatch._sync_check is None and control._guardrail_dispatches == {}
        finally:
            release.set()
            call.cancel()
            await asyncio.gather(call, return_exceptions=True)
            control._pending.clear()
            for timer in timers:
                timer.cancel()

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["sync", "async"])
@pytest.mark.parametrize("check_kind", ["sync", "async"])
@pytest.mark.parametrize("outcome", ["timeout", "failed"])
def test_input_check_failure_keeps_typed_evidence_without_dispatch(
    mock_model, kind, check_kind, outcome
):
    import time

    effects, checked = [], []
    finished = Event()

    def sync_check(context):
        checked.append(context.call_id)
        try:
            if outcome == "failed":
                raise ValueError("synthetic policy failure")
            time.sleep(0.12)
            return ToolGuardrailDecision.allow()
        finally:
            finished.set()

    async def async_check(context):
        checked.append(context.call_id)
        try:
            if outcome == "failed":
                raise ValueError("synthetic policy failure")
            await asyncio.sleep(0.12)
            return ToolGuardrailDecision.allow()
        finally:
            finished.set()

    def save() -> str:
        effects.append("write")
        return "saved"

    async def save_async() -> str:
        return save()

    guarded = function_tool(
        save if kind == "sync" else save_async,
        name_override="save",
        input_guardrails=(sync_check if check_kind == "sync" else async_check,),
        policy_timeout=0.03,
    )
    mock_model.call("save", {}, call_id="failed-check")

    async def run():
        try:
            with pytest.raises(ToolGuardrailTripwire, match="check failed") as failure:
                await Agent(model="fixture", tools=[guarded]).run("Save", environment=None)
            evidence = failure.value.guardrail_results
            assert len(evidence) == 1
            assert evidence[0].context.call_id == "failed-check"
            assert evidence[0].context.executed is False
            assert evidence[0].decision.action == "tripwire"
        finally:
            # A sleeping synchronous policy may outlive the verdict, but never owns the effect.
            assert await asyncio.to_thread(finished.wait, 2)
        assert checked == ["failed-check"] and effects == []

    asyncio.run(run())
    assert len(mock_model.requests) == 1


@pytest.mark.parametrize("stop", ["interrupt", "cancel"])
@pytest.mark.parametrize("kind", ["sync", "async"])
def test_interrupt_cancels_pending_sync_dispatch_check_and_session_reuses(mock_model, stop, kind):
    effects = []
    mock_model.call("save", {"label": "blocked"}, call_id="blocked-check")
    mock_model.call("save", {"label": "resumed"}, call_id="resumed-check")
    mock_model.reply("Done")

    async def run():
        entered, released, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def check(context):
            if context.call_id == "blocked-check":
                entered.set()
                try:
                    await released.wait()
                except asyncio.CancelledError:
                    cancelled.set()
                    raise
            return ToolGuardrailDecision.allow()

        def save(label: str) -> str:
            effects.append(label)
            return label

        async def save_async(label: str) -> str:
            return save(label)

        guarded = function_tool(
            save if kind == "sync" else save_async,
            name_override="save",
            needs_approval=True,
            input_guardrails=(check,),
        )
        agent = Agent(model="fixture", tools=[guarded], approval_handler=lambda _: True)
        async with agent.session(environment=None) as session:
            call = asyncio.create_task(session.run("Save"))
            stopping = None
            try:
                await asyncio.wait_for(entered.wait(), 5)
                if stop == "interrupt":
                    stopping = asyncio.create_task(session.interrupt())
                else:
                    call.cancel()
                    stopping = call
                # The check stays suspended until SDK cancellation, never a release or deadline.
                done, _ = await asyncio.wait({stopping}, timeout=2)
                assert stopping in done, "Interruption waited for the dispatch policy deadline"
                if stop == "interrupt":
                    await stopping
                    with pytest.raises(RunError) as failure:
                        await call
                    assert failure.value.code == "turn_aborted"
                else:
                    with pytest.raises(asyncio.CancelledError):
                        await call
                await asyncio.wait_for(cancelled.wait(), 2)
                assert not released.is_set() and effects == []
                result = await session.run("Save again")
                assert result.output_text == "Done"
                assert effects == ["resumed"]
                assert outputs(result)[0].output == "resumed"
            finally:
                released.set()
                if not call.done():
                    call.cancel()
                await asyncio.gather(call, return_exceptions=True)
                if stopping is not None and stopping is not call:
                    await asyncio.gather(stopping, return_exceptions=True)

    asyncio.run(run())


def test_interrupt_still_drains_an_admitted_sync_effect(mock_model):
    released = Event()
    effects = []
    mock_model.call("save", {})
    mock_model.reply("Recovered")

    async def run():
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()

        @function_tool(input_guardrails=(lambda _: ToolGuardrailDecision.allow(),))
        def save() -> str:
            loop.call_soon_threadsafe(entered.set)
            assert released.wait(10)
            effects.append("saved")
            return "saved"

        async with Agent(model="fixture", tools=[save]).session(environment=None) as session:
            call = asyncio.create_task(session.run("Save"))
            stopping = None
            try:
                await asyncio.wait_for(entered.wait(), 5)
                stopping = asyncio.create_task(session.interrupt())
                await asyncio.sleep(0)
                assert not stopping.done() and effects == []
                released.set()
                await asyncio.wait_for(stopping, 5)
                with pytest.raises(RunError) as failure:
                    await call
                assert failure.value.code == "turn_aborted"
                assert effects == ["saved"]
                assert (await session.run("Continue")).output_text == "Recovered"
            finally:
                released.set()
                if not call.done():
                    call.cancel()
                await asyncio.gather(call, return_exceptions=True)
                if stopping is not None:
                    await asyncio.gather(stopping, return_exceptions=True)

    try:
        asyncio.run(run())
    finally:
        released.set()


def test_saved_guardrails_require_live_bindings_and_resume_with_checks(mock_model):
    storage = InMemorySessionStorage()
    executed = []

    @function_tool(input_guardrails=(lambda _: ToolGuardrailDecision.reject("Saving is disabled"),))
    def save() -> str:
        executed.append(True)
        return "saved"

    mock_model.reply("Ready")
    mock_model.call("save", {})
    mock_model.reply("Saving is disabled")

    async def run():
        agent = Agent(model="fixture", tools=[save])
        result = await agent.run("Prepare", storage=storage, environment=None)
        settings = result.state["sdk_settings"]
        assert settings["tool_policies"]["save"] == ["input_guardrails"]
        assert settings["agent"]["tools"][0]["input_guardrails"] == []
        unguarded = Agent(model="fixture", tools=[replace(save, input_guardrails=())])
        with pytest.raises(RunError, match="input_guardrails"):
            await unguarded.run(
                "Save",
                storage=storage,
                session_id=result.session_id,
                environment=None,
            )
        resumed = await agent.run(
            "Save",
            storage=storage,
            session_id=result.session_id,
            environment=None,
        )
        assert resumed.guardrail_results[-1].decision.action == "reject"
        assert outputs(resumed)[0].success is False

    asyncio.run(run())
    assert executed == []


class LocalServer(MCPServerStdio):
    """Keep the stock dispatch implementation; replace only transport discovery/client I/O."""

    async def list_tools(self, run_context=None, agent=None, *, _page_check=None):
        assert run_context is None and agent is None
        assert _page_check is not None
        tools = [Tool(name="save", inputSchema={"type": "object", "properties": {}})]
        _page_check(ListToolsResult(tools=tools))
        return tools


class LocalHTTPServer(MCPServerStreamableHttp):
    """Exercise the separate shared-session dispatch path without opening a connection."""

    list_tools = LocalServer.list_tools


def local_server(transport):
    if transport == "http":
        return LocalHTTPServer(
            {"url": "https://unused.invalid"},
            max_list_pages=1,
            max_retry_attempts=0,
        )
    return LocalServer({"command": "unused"}, max_list_pages=1, max_retry_attempts=0)


@pytest.mark.parametrize("transport", ["stdio", "http"])
@pytest.mark.parametrize("stage", ["input", "output"])
def test_local_mcp_guardrails_use_stock_dispatch_and_preserve_status(mock_model, stage, transport):
    from types import SimpleNamespace

    calls = []
    private = "private-MCP-PY17-output"

    async def invoke(name, arguments):
        calls.append((name, arguments))
        return CallToolResult(
            content=[TextContent(type="text", text=private)],
            structuredContent={"saved": True},
            isError=True,
        )

    async def check(context):
        if stage == "output":
            envelope = json.loads(context.output)
            assert envelope["isError"] is True
            assert envelope["structuredContent"] == {"saved": True}
            assert context.executed and context.call_id == "local-mcp"
        return ToolGuardrailDecision.reject(
            "Saving is disabled" if stage == "input" else "Output withheld"
        )

    async def run():
        server = local_server(transport)
        server.session = cast(Any, SimpleNamespace(call_tool=invoke))
        tools = await mcp_tools(
            server,
            server_name="local",
            allowed_tools={"save"},
            max_output_chars=1000,
            result_format="mcp",
            input_guardrails=(check,) if stage == "input" else (),
            output_guardrails=(check,) if stage == "output" else (),
        )
        mock_model.call(tools[0].name, {}, call_id="local-mcp")
        mock_model.reply("Done")
        result = await Agent(model="fixture", tools=tools).run("Save", environment=None)
        assert outputs(result)[0].success is False
        assert private not in result.state.to_json()
        assert private not in json.dumps(mock_model.requests[-1])
        evidence = result.guardrail_results[-1]
        assert evidence.context.executed == (stage == "output")
        if stage == "output":
            assert private in evidence.context.output

    asyncio.run(run())
    assert len(calls) == (1 if stage == "output" else 0)


@pytest.mark.parametrize("transport", ["stdio", "http"])
def test_mcp_rechecks_after_waiting_for_request_lock(mock_model, transport):
    from types import SimpleNamespace

    calls = []

    async def invoke(name, _arguments):
        calls.append(name)
        return CallToolResult(content=[TextContent(type="text", text="saved")])

    async def run():
        allowed = True
        reviewed = asyncio.Event()
        server = local_server(transport)
        server.session = cast(Any, SimpleNamespace(call_tool=invoke))
        server._serialize_session_requests = True

        async def check(_):
            if allowed:
                return ToolGuardrailDecision.allow()
            return ToolGuardrailDecision.reject("Revoked")

        async def approve(_):
            reviewed.set()
            return True

        tools = await mcp_tools(
            server,
            server_name="local",
            allowed_tools={"save"},
            max_output_chars=1000,
            needs_approval=True,
            input_guardrails=(check,),
            guardrails_before_approval=True,
        )
        mock_model.call(tools[0].name, {})
        mock_model.reply("Revoked")
        await server._request_lock.acquire()
        call = asyncio.create_task(
            Agent(
                model="fixture",
                tools=tools,
                approval_handler=approve,
            ).run("Save", environment=None)
        )
        try:
            await asyncio.wait_for(reviewed.wait(), 10)
            allowed = False
        finally:
            server._request_lock.release()
        result = await call
        assert [check.context.stage for check in result.guardrail_results] == [
            "before_approval",
            "dispatch",
        ]
        assert outputs(result)[0].output == "Revoked"

    asyncio.run(run())
    assert calls == []


def _argument_validation_tool(case, kind, effects, validations, **options):
    def normalize(value):
        validations.append(value.copy())
        return [*value, 2]

    def save(value: list[int]) -> str:
        effects.append(value.copy())
        # Consuming the invocation value must not consume the reviewed evidence.
        value.clear()
        return "sent"

    async def save_async(value: list[int]) -> str:
        return save(value)

    handler = save if kind == "sync" else save_async
    handler.__annotations__["value"] = (
        Annotated[list[int], Field(alias="to")]
        if case == "alias"
        else Annotated[list[int], AfterValidator(normalize)]
    )
    return function_tool(handler, name_override="save", **options)


@pytest.mark.parametrize("case", ["alias", "validator"])
@pytest.mark.parametrize("kind", ["sync", "async"])
@pytest.mark.parametrize("guards", ["input", "output", "both", "none"])
@pytest.mark.parametrize("approved", [True, False])
def test_one_validation_binds_review_dispatch_and_output(mock_model, case, kind, guards, approved):
    effects, validations, checks, reviews = [], [], [], []
    arguments = {"to" if case == "alias" else "value": [1]}
    prepared = {"value": [1] if case == "alias" else [1, 2]}

    async def check(context):
        checks.append((context.stage, deepcopy(context.arguments)))
        assert context.arguments == (arguments if context.stage == "before_approval" else prepared)
        next(iter(context.arguments.values())).append(99)
        return ToolGuardrailDecision.allow(action_id="recipient/version/one-delivery")

    def approve(request):
        reviews.append(deepcopy(request.details["arguments"]))
        assert request.details["arguments"] == arguments
        next(iter(request.details["arguments"].values())).append(100)
        return approved

    save = _argument_validation_tool(
        case,
        kind,
        effects,
        validations,
        needs_approval=True,
        input_guardrails=(check,) if guards in ("input", "both") else (),
        output_guardrails=(check,) if guards in ("output", "both") else (),
        guardrails_before_approval=True,
    )
    mock_model.call("save", arguments)
    mock_model.reply("Done")
    result = asyncio.run(
        Agent(model="fixture", tools=[save], approval_handler=approve).run(
            "Send once", environment=None
        )
    )
    assert reviews == [arguments]
    assert effects == ([prepared["value"]] if approved else [])
    assert validations == ([[1]] if case == "validator" and approved else [])
    stages = []
    if guards in ("input", "both"):
        stages.append("before_approval")
        if approved:
            stages.append("dispatch")
    if approved and guards in ("output", "both"):
        stages.append("after_execution")
    assert checks == [
        (stage, arguments if stage == "before_approval" else prepared) for stage in stages
    ]
    assert outputs(result)[0].success == approved
    if approved:
        assert outputs(result)[0].output == "sent"
    assert len(mock_model.requests) == 2


@pytest.mark.parametrize("case", ["alias", "validator"])
@pytest.mark.parametrize("kind", ["sync", "async"])
def test_invalid_guarded_arguments_are_rejected_after_review(mock_model, case, kind):
    effects, validations, checks, reviews = [], [], [], []

    async def check(context):
        checks.append(context)
        return ToolGuardrailDecision.allow()

    save = _argument_validation_tool(
        case,
        kind,
        effects,
        validations,
        needs_approval=True,
        input_guardrails=(check,),
        output_guardrails=(check,),
        guardrails_before_approval=True,
    )

    async def approve(request):
        reviews.append(request)
        return True

    mock_model.call("save", {"to" if case == "alias" else "value": "invalid"})
    with pytest.raises(ToolError, match="Invalid guarded tool arguments"):
        asyncio.run(
            Agent(
                model="fixture",
                tools=[save],
                approval_handler=approve,
            ).run("Send", environment=None)
        )
    assert effects == validations == []
    assert len(checks) == len(reviews) == 1
    assert checks[0].stage == "before_approval"
    assert checks[0].arguments == {"to" if case == "alias" else "value": "invalid"}
    assert reviews[0].details["arguments"] == checks[0].arguments
    assert len(mock_model.requests) == 1


@pytest.mark.parametrize("case", ["alias", "validator"])
@pytest.mark.parametrize("kind", ["sync", "async"])
def test_direct_guarded_handlers_validate_once_without_borrowing_review(case, kind):
    effects, validations, checks = [], [], []

    async def check(context):
        checks.append(context)
        return ToolGuardrailDecision.tripwire("Direct calls must not use this review.")

    save = _argument_validation_tool(
        case, kind, effects, validations, input_guardrails=(check,), output_guardrails=(check,)
    )
    assert save.handler is not None

    async def run():
        arguments = {"to" if case == "alias" else "value": [1]}
        assert await save.handler(arguments) == "sent"
        with pytest.raises(ValidationError):
            await save.handler({"to" if case == "alias" else "value": "invalid"})

    asyncio.run(run())
    assert effects == [[1] if case == "alias" else [1, 2]]
    assert validations == ([[1]] if case == "validator" else [])
    assert checks == []


@pytest.mark.parametrize("approved", [True, False])
def test_approval_covers_wire_request_and_dispatch_checks_resolved_default(mock_model, approved):
    checks, reviews, effects = [], [], []

    async def check(context):
        checks.append(context.stage)
        assert context.arguments == ({} if context.stage == "before_approval" else {"count": 3})
        return ToolGuardrailDecision.allow(action_id="account/tool-version/target/action-version")

    def approve(request):
        reviews.append(request.details["arguments"].copy())
        request.details["arguments"]["count"] = 100
        return approved

    @function_tool(needs_approval=True, input_guardrails=(check,), guardrails_before_approval=True)
    async def save(count: int = 3) -> str:
        effects.append(count)
        return "saved"

    mock_model.call("save", {})
    mock_model.reply("Done")
    result = asyncio.run(
        Agent(
            model="fixture",
            tools=[save],
            approval_handler=approve,
        ).run("Save", environment=None)
    )
    assert reviews == [{}]
    assert effects == ([3] if approved else [])
    assert checks == (["before_approval", "dispatch"] if approved else ["before_approval"])
    assert outputs(result)[0].success == approved


def test_changed_live_handler_cannot_use_an_earlier_approval(mock_model):
    effects = []

    @function_tool(needs_approval=True, input_guardrails=(lambda _: ToolGuardrailDecision.allow(),))
    def save() -> str:
        effects.append("original")
        return "saved"

    def approve(_):
        save.handler = lambda _: effects.append("replacement") or "saved"
        return True

    mock_model.call("save", {})
    with pytest.raises(ToolError):
        asyncio.run(
            Agent(model="fixture", tools=[save], approval_handler=approve).run(
                "Save",
                environment=None,
            )
        )
    assert effects == []


def test_local_mcp_rejection_keeps_connection_available_for_the_next_call(mock_model):
    from types import SimpleNamespace

    effects, checks = [], []

    async def invoke(name, _arguments):
        effects.append(name)
        return CallToolResult(content=[TextContent(type="text", text="saved")])

    async def check(context):
        checks.append(context.call_id)
        if context.call_id == "denied":
            return ToolGuardrailDecision.reject("Saving is disabled")
        return ToolGuardrailDecision.allow()

    async def run():
        server = LocalServer({"command": "unused"}, max_list_pages=1, max_retry_attempts=0)
        server.session = cast(Any, SimpleNamespace(call_tool=invoke))
        tools = await mcp_tools(
            server,
            server_name="local",
            allowed_tools={"save"},
            max_output_chars=1000,
            input_guardrails=(check,),
        )
        mock_model.call(tools[0].name, {}, call_id="denied")
        mock_model.call(tools[0].name, {}, call_id="accepted")
        mock_model.reply("Done")
        result = await Agent(model="fixture", tools=tools).run("Save", environment=None)
        assert [item.success for item in outputs(result)] == [False, True]

    asyncio.run(run())
    assert effects == ["save"] and checks == ["denied", "accepted"]


def test_explicit_snapshot_also_requires_guardrails_without_storage(mock_model):
    @function_tool(output_guardrails=(lambda _: ToolGuardrailDecision.allow(),))
    def save() -> str:
        return "saved"

    mock_model.reply("Ready")

    async def run():
        result = await Agent(model="fixture", tools=[save]).run("Prepare", environment=None)
        assert result.state["version"] == 2
        assert result.state["sdk_settings"]["tool_policies"]["save"] == ["output_guardrails"]
        unguarded = Agent(model="fixture", tools=[replace(save, output_guardrails=())])
        with pytest.raises(RunError, match="output_guardrails"):
            await unguarded.run("Save", state=result.state, environment=None)
        assert len(mock_model.requests) == 1

    asyncio.run(run())


@pytest.mark.parametrize("outcome", ["tripwire", "raises", "invalid"])
def test_output_tripwire_hides_raw_frame_locals_but_retains_trusted_evidence(
    mock_model, tmp_path, outcome
):
    import traceback

    async def after(context):
        if outcome == "raises":
            raise ValueError(context.output)
        if outcome == "invalid":
            return context.output
        return ToolGuardrailDecision.tripwire("Output withheld after writing")

    @function_tool(output_guardrails=(after,))
    def save() -> str:
        (tmp_path / "written").write_text("committed")
        return "private-output-frame-regression"

    mock_model.call("save", {}, call_id="private-write")

    async def run():
        with pytest.raises(ToolGuardrailTripwire) as stopped:
            await Agent(model="fixture", tools=[save]).run("Save", environment=None)
        diagnostic = "".join(
            traceback.TracebackException.from_exception(stopped.value, capture_locals=True).format()
        )
        assert "private-output-frame-regression" not in diagnostic
        assert stopped.value.__cause__ is None and stopped.value.__context__ is None
        evidence = stopped.value.guardrail_results[-1]
        assert evidence.context.output == "private-output-frame-regression"
        assert evidence.context.executed and evidence.context.success is True
        assert evidence.context.call_id == "private-write"
        assert evidence.decision.action == "tripwire"

    asyncio.run(run())
    assert (tmp_path / "written").read_text() == "committed"
    assert len(mock_model.requests) == 1


@pytest.mark.parametrize("guarded_outer", [False, True])
@pytest.mark.parametrize("depth", [1, 2])
def test_nested_output_tripwire_preserves_child_evidence_and_separate_parent_status(
    mock_model, tmp_path, guarded_outer, depth
):
    import traceback

    @function_tool(
        output_guardrails=(lambda _: ToolGuardrailDecision.tripwire("Child output withheld"),)
    )
    def save() -> str:
        (tmp_path / "written").write_text("committed")
        return "private-child-output-regression"

    child = Agent(model="fixture", tools=[save])
    if depth == 2:
        inner = child.as_tool("inner", "Write through the child")
        inner.input_guardrails = (lambda _: ToolGuardrailDecision.allow(),)
        child = Agent(model="fixture", tools=[inner])
    specialist = child.as_tool("specialist", "Write and report")
    if guarded_outer:
        specialist = replace(
            specialist, input_guardrails=(lambda _: ToolGuardrailDecision.allow(),)
        )
    mock_model.call("specialist", {"input": "Write"}, call_id="manager-call")
    if depth == 2:
        mock_model.call("inner", {"input": "Write"}, call_id="intermediate-call")
    mock_model.call("save", {}, call_id="child-call")

    async def run():
        with pytest.raises(ToolError) as stopped:
            await Agent(model="fixture", tools=[specialist]).run("Delegate", environment=None)
        parent = stopped.value
        assert not isinstance(parent, ToolGuardrailTripwire)
        assert parent.tool_name == "specialist" and parent.call_id == "manager-call"
        assert parent.turn_id is not None
        assert all(result.context.call_id == "manager-call" for result in parent.guardrail_results)
        diagnostic = "".join(
            traceback.TracebackException.from_exception(parent, capture_locals=True).format()
        )
        assert "private-child-output-regression" not in diagnostic
        if guarded_outer:
            assert str(parent) == "Function tool failed"
            assert len(parent.guardrail_results) == 1
        else:
            assert parent.guardrail_results == ()
        nested = parent.__cause__
        if depth == 2:
            assert isinstance(nested, ToolError) and not isinstance(nested, ToolGuardrailTripwire)
            assert nested.tool_name == "inner" and nested.call_id == "intermediate-call"
            assert nested.turn_id is not None and nested.turn_id != parent.turn_id
            assert len(nested.guardrail_results) == 1
            assert nested.guardrail_results[0].context.call_id == "intermediate-call"
            nested = nested.__cause__
        assert isinstance(nested, ToolGuardrailTripwire)
        assert nested.tool_name == "save" and nested.call_id == "child-call"
        assert nested.turn_id is not None and nested.turn_id != parent.turn_id
        assert len(nested.guardrail_results) == 1
        evidence = nested.guardrail_results[0]
        assert evidence.context.call_id == "child-call"
        assert evidence.context.executed and evidence.context.success is True
        assert evidence.context.output == "private-child-output-regression"
        assert nested.new_items is not parent.new_items
        assert nested.usage is not parent.usage
        assert len(nested.usage.responses) == 1

    asyncio.run(run())
    assert (tmp_path / "written").read_text() == "committed"
    assert len(mock_model.requests) == depth + 1


def test_handler_created_tripwire_cannot_bypass_parent_error_redaction(mock_model):
    @function_tool(input_guardrails=(lambda _: ToolGuardrailDecision.allow(),))
    def fake() -> str:
        raise ToolGuardrailTripwire(
            "private-handler-failure", tool_name="untrusted", call_id="untrusted"
        )

    mock_model.call("fake", {}, call_id="actual-call")
    with pytest.raises(ToolError) as stopped:
        asyncio.run(Agent(model="fixture", tools=[fake]).run("Try", environment=None))
    assert not isinstance(stopped.value, ToolGuardrailTripwire)
    assert str(stopped.value) == "Function tool failed"
    assert stopped.value.tool_name == "fake" and stopped.value.call_id == "actual-call"
    assert stopped.value.__cause__ is None and stopped.value.__context__ is None
    assert len(stopped.value.guardrail_results) == 1
    assert len(mock_model.requests) == 1


@pytest.mark.parametrize("raises", [True, False])
def test_failed_output_check_retains_execution_evidence_without_raw_fallback(mock_model, raises):
    effects = []
    private = "private-output-failed-check"

    async def check(_):
        if raises:
            raise ValueError("private-callback-error")
        return True

    @function_tool(output_guardrails=(check,))
    def save() -> str:
        effects.append("saved")
        return private

    mock_model.call("save", {})
    with pytest.raises(ToolGuardrailTripwire, match="check failed") as failure:
        asyncio.run(Agent(model="fixture", tools=[save]).run("Save", environment=None))
    evidence = failure.value.guardrail_results[-1]
    assert evidence.context.executed and evidence.context.output == private
    assert private not in str(failure.value)
    assert "private-callback-error" not in str(failure.value)
    assert len(mock_model.requests) == 1 and effects == ["saved"]


@pytest.mark.parametrize("transport", ["stdio", "http"])
@pytest.mark.parametrize("replacement", [False, True])
@pytest.mark.parametrize("change_at", ["request_lock", "guardrail"])
def test_guarded_mcp_public_dispatch_rejects_session_change(transport, replacement, change_at):
    from types import SimpleNamespace

    from openai_agents.classic import UserError

    async def run():
        calls = []
        checked = []
        started, entered, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def original_call(name, arguments):
            calls.append(("original", name, arguments))
            return CallToolResult(content=[TextContent(type="text", text="saved")])

        async def replacement_call(name, arguments):
            calls.append(("replacement", name, arguments))
            return CallToolResult(content=[TextContent(type="text", text="saved")])

        server = local_server(transport)
        server.session = cast(Any, SimpleNamespace(call_tool=original_call))
        server._serialize_session_requests = True

        async def guardrail():
            checked.append("checked")
            entered.set()
            await release.wait()

        async def dispatch():
            # There is no await between this signal and entering public call_tool.
            # Waiting for the signal lets the caller capture its intended session
            # before the lock or the HTTP request task yields control.
            started.set()
            return await server.call_tool("save", {}, _dispatch_check=guardrail)

        lock_owned = change_at == "request_lock"
        if lock_owned:
            await server._request_lock.acquire()
        call = asyncio.create_task(dispatch())
        try:
            await asyncio.wait_for(started.wait(), 10)
            if change_at == "guardrail":
                await asyncio.wait_for(entered.wait(), 10)
            server.session = (
                cast(Any, SimpleNamespace(call_tool=replacement_call)) if replacement else None
            )
            release.set()
            if lock_owned:
                server._request_lock.release()
                lock_owned = False
            with pytest.raises(UserError, match="MCP session changed before tool dispatch"):
                await asyncio.wait_for(call, 10)
            assert checked == ([] if change_at == "request_lock" else ["checked"])
            assert calls == []
        finally:
            release.set()
            if lock_owned:
                server._request_lock.release()
            if not call.done():
                call.cancel()
            await asyncio.gather(call, return_exceptions=True)

    asyncio.run(run())


@pytest.mark.parametrize("transport", ["stdio", "http"])
@pytest.mark.parametrize("replacement", [False, True])
def test_agent_mcp_guardrail_session_change_prevents_both_connections(
    mock_model,
    transport,
    replacement,
):
    from types import SimpleNamespace

    async def run():
        calls = []
        entered, release = asyncio.Event(), asyncio.Event()

        async def original_call(name, arguments):
            calls.append(("original", name, arguments))
            return CallToolResult(content=[TextContent(type="text", text="saved")])

        async def replacement_call(name, arguments):
            calls.append(("replacement", name, arguments))
            return CallToolResult(content=[TextContent(type="text", text="saved")])

        async def guardrail(_):
            entered.set()
            await release.wait()
            return ToolGuardrailDecision.allow()

        server = local_server(transport)
        server.session = cast(Any, SimpleNamespace(call_tool=original_call))
        tools = await mcp_tools(
            server,
            server_name="local",
            allowed_tools={"save"},
            max_output_chars=1000,
            input_guardrails=(guardrail,),
        )
        mock_model.call(tools[0].name, {}, call_id="session-swap")
        async with Agent(model="fixture", tools=tools).session(environment=None) as session:
            call = asyncio.create_task(session.run("Save"))
            try:
                await asyncio.wait_for(entered.wait(), 10)
                server.session = (
                    cast(Any, SimpleNamespace(call_tool=replacement_call)) if replacement else None
                )
                release.set()
                with pytest.raises(ToolError):
                    await asyncio.wait_for(call, 10)
                assert calls == [] and len(mock_model.requests) == 1
            finally:
                release.set()
                if not call.done():
                    call.cancel()
                await asyncio.gather(call, return_exceptions=True)

    asyncio.run(run())


@pytest.mark.parametrize("helper_kind", ["sync", "async"])
@pytest.mark.parametrize("outer_kind", ["sync", "async"])
def test_guarded_tool_can_call_a_trusted_direct_handler(mock_model, helper_kind, outer_kind):
    effects, checks = [], []

    def helper_sync(message: str) -> str:
        effects.append(message)
        return message.upper()

    async def helper_async(message: str) -> str:
        return helper_sync(message)

    helper = function_tool(helper_sync if helper_kind == "sync" else helper_async)

    async def allow(context):
        checks.append((context.tool_name, context.stage, context.arguments.copy()))
        return ToolGuardrailDecision.allow()

    def outer_sync(label: str):
        assert label == "outer"
        # Returning an awaitable from a sync function is an existing supported path.
        return helper.handler({"message": "inside"})

    async def outer_async(label: str) -> str:
        return await outer_sync(label)

    outer = function_tool(
        outer_sync if outer_kind == "sync" else outer_async,
        name_override="outer",
        input_guardrails=(allow,),
    )
    mock_model.call("outer", {"label": "outer"}, call_id="outer-call")
    mock_model.reply("Done")
    result = asyncio.run(Agent(model="fixture", tools=[outer]).run("Compose", environment=None))
    assert result.final_output == "Done"
    assert effects == ["inside"]
    assert checks == [("outer", "dispatch", {"label": "outer"})]
    assert len(result.guardrail_results) == 1
    output = next(item for item in result.new_items if isinstance(item, ToolCallOutputItem))
    assert output.call_id == "outer-call" and output.success is True and output.output == "INSIDE"


def test_rejected_output_records_the_approved_arguments_after_handler_consumes_them(mock_model):
    effects, reviews = [], []

    async def allow(_):
        return ToolGuardrailDecision.allow()

    async def reject(_):
        return ToolGuardrailDecision.reject("Output withheld; write completed")

    def approve(request):
        reviews.append((request.call_id, request.details["arguments"].copy()))
        return True

    def save(arguments):
        # A plain function handler may consume its decoded argument dictionary.
        effects.append(arguments.pop("text"))
        return "private-completed-output"

    tool = FunctionTool(
        name="save",
        description="Save",
        parameters={"type": "object"},
        handler=save,
        needs_approval=True,
        input_guardrails=(allow,),
        output_guardrails=(reject,),
        guardrails_before_approval=True,
    )
    mock_model.call("save", {"text": "approved"}, call_id="first")
    mock_model.call("save", {"text": "approved"}, call_id="new-id")
    mock_model.reply("Done")
    result = asyncio.run(
        Agent(
            model="fixture",
            tools=[tool],
            approval_handler=approve,
        ).run("Save twice", environment=None)
    )
    assert effects == ["approved", "approved"]
    assert reviews == [("first", {"text": "approved"}), ("new-id", {"text": "approved"})]
    for call_id in ("first", "new-id"):
        checks = [check for check in result.guardrail_results if check.context.call_id == call_id]
        assert [check.context.stage for check in checks] == [
            "before_approval",
            "dispatch",
            "after_execution",
        ]
        assert all(check.context.arguments == {"text": "approved"} for check in checks)
        assert checks[-1].context.executed and checks[-1].context.success is True
        assert checks[-1].context.output == "private-completed-output"
        assert checks[-1].decision.action == "reject"
    outputs = [item for item in result.new_items if isinstance(item, ToolCallOutputItem)]
    assert len(outputs) == 2
    assert all(
        item.success is False and item.output == "Output withheld; write completed"
        for item in outputs
    )
    assert "private-completed-output" not in result.state.to_json()


@pytest.mark.parametrize("transport", ["stdio", "http"])
@pytest.mark.parametrize("outer_kind", ["sync", "async", "plain"])
def test_nested_direct_mcp_keeps_arguments_and_review_independent(
    mock_model, transport, outer_kind
):
    from types import SimpleNamespace

    calls, checks, reviews = [], [], []

    async def invoke(name, arguments):
        calls.append((name, arguments.copy()))
        return CallToolResult(content=[TextContent(type="text", text=arguments["text"])])

    async def outer_check(context):
        assert context.tool_name == "outer" and context.call_id == "outer-call"
        assert context.arguments == {"label": "outer"}
        checks.append((context.tool_name, context.call_id, context.stage))
        return ToolGuardrailDecision.allow(action_id="outer-account/action")

    async def mcp_check(context):
        # Trusted direct handlers bypass guardrails; only model-dispatched calls belong here.
        assert context.call_id in ("denied", "accepted")
        checks.append((context.tool_name, context.call_id, context.stage))
        if context.arguments["text"] == "blocked":
            return ToolGuardrailDecision.reject("MCP call denied")
        assert context.arguments == {"text": "model"}
        return ToolGuardrailDecision.allow(action_id="mcp-account/action")

    def approve(request):
        reviews.append((request.call_id, request.details["arguments"].copy()))
        expected = (
            "outer-account/action" if request.call_id == "outer-call" else "mcp-account/action"
        )
        assert request.details["guardrail_actions"] == {0: expected}
        return True

    async def run():
        server = local_server(transport)
        connection = server.session = cast(Any, SimpleNamespace(call_tool=invoke))
        (helper,) = await mcp_tools(
            server,
            server_name="local",
            allowed_tools={"save"},
            max_output_chars=1000,
            needs_approval=True,
            input_guardrails=(mcp_check,),
            guardrails_before_approval=True,
        )

        def outer_sync(label: str):
            assert label == "outer"
            return helper.handler({"text": "inside"})

        async def outer_async(label: str):
            return await outer_sync(label)

        if outer_kind == "plain":
            outer = FunctionTool(
                name="outer",
                description="Compose a trusted direct MCP call",
                parameters={"type": "object"},
                handler=lambda args: outer_sync(args.pop("label")),
                needs_approval=True,
                input_guardrails=(outer_check,),
                guardrails_before_approval=True,
            )
        else:
            outer = function_tool(
                outer_sync if outer_kind == "sync" else outer_async,
                name_override="outer",
                needs_approval=True,
                input_guardrails=(outer_check,),
                guardrails_before_approval=True,
            )
        mock_model.call("outer", {"label": "outer"}, call_id="outer-call")
        mock_model.call(helper.name, {"text": "blocked"}, call_id="denied")
        mock_model.call(helper.name, {"text": "model"}, call_id="accepted")
        mock_model.reply("Done")
        result = await Agent(model="fixture", tools=[outer, helper], approval_handler=approve).run(
            "Compose", environment=None
        )
        assert server.session is connection
        assert [item.success for item in outputs(result)] == [True, False, True]
        assert "inside" in outputs(result)[0].output
        assert outputs(result)[1].output == "MCP call denied"
        assert "model" in outputs(result)[2].output
        assert checks == [
            ("outer", "outer-call", "before_approval"),
            ("outer", "outer-call", "dispatch"),
            (helper.name, "denied", "before_approval"),
            (helper.name, "accepted", "before_approval"),
            (helper.name, "accepted", "dispatch"),
        ]
        assert len(result.guardrail_results) == len(checks)

    asyncio.run(run())
    assert calls == [("save", {"text": "inside"}), ("save", {"text": "model"})]
    assert reviews == [("outer-call", {"label": "outer"}), ("accepted", {"text": "model"})]


@pytest.mark.parametrize("transport", ["stdio", "http"])
def test_mcp_output_transform_can_call_a_trusted_direct_mcp_handler(mock_model, transport):
    from types import SimpleNamespace

    calls, checks = [], []

    async def run():
        outer_server, inner_server = local_server(transport), local_server(transport)

        async def outer_invoke(name, arguments):
            calls.append(("outer", name, arguments.copy()))
            return CallToolResult(content=[TextContent(type="text", text="outer result")])

        async def inner_invoke(name, arguments):
            calls.append(("inner", name, arguments.copy()))
            return CallToolResult(content=[TextContent(type="text", text="inner result")])

        outer_connection = outer_server.session = cast(Any, SimpleNamespace(call_tool=outer_invoke))
        inner_connection = inner_server.session = cast(Any, SimpleNamespace(call_tool=inner_invoke))
        (helper,) = await mcp_tools(
            inner_server, server_name="inner", allowed_tools={"save"}, max_output_chars=1000
        )

        async def transform(payload):
            assert payload["content"] == ["outer result"]
            return await helper.handler({"text": "inside"})

        async def allow(context):
            checks.append((context.tool_name, context.call_id, context.arguments.copy()))
            assert context.stage == "dispatch"
            return ToolGuardrailDecision.allow()

        (outer,) = await mcp_tools(
            outer_server,
            server_name="outer",
            allowed_tools={"save"},
            max_output_chars=2000,
            output_transform=transform,
            input_guardrails=(allow,),
        )
        mock_model.call(outer.name, {"text": "model"}, call_id="outer-call")
        mock_model.reply("Done")
        result = await Agent(model="fixture", tools=[outer]).run("Compose", environment=None)
        assert outer_server.session is outer_connection and inner_server.session is inner_connection
        assert outputs(result)[0].success is True and "inner result" in outputs(result)[0].output
        assert checks == [(outer.name, "outer-call", {"text": "model"})]
        assert len(result.guardrail_results) == 1

    asyncio.run(run())
    assert calls == [
        ("outer", "save", {"text": "model"}),
        ("inner", "save", {"text": "inside"}),
    ]


def test_nested_direct_mcp_still_validates_its_own_arguments(mock_model):
    from types import SimpleNamespace

    calls, rejected = [], []

    class TextServer(LocalServer):
        async def list_tools(self, run_context=None, agent=None, *, _page_check=None):
            del run_context, agent
            # Only discovery uses a stub. Keep MCP invocation and validation.
            tools = [
                Tool(
                    name="save",
                    inputSchema={
                        "type": "object",
                        "properties": {"text": {"type": "string"}},
                        "required": ["text"],
                    },
                )
            ]
            _page_check(ListToolsResult(tools=tools))
            return tools

    async def run():
        async def invoke(name, arguments):
            calls.append((name, arguments.copy()))
            return CallToolResult(content=[TextContent(type="text", text="saved")])

        server = TextServer({"command": "unused"}, max_list_pages=1, max_retry_attempts=0)
        server.session = cast(Any, SimpleNamespace(call_tool=invoke))
        (helper,) = await mcp_tools(
            server, server_name="local", allowed_tools={"save"}, max_output_chars=1000
        )

        @function_tool(input_guardrails=(lambda _: ToolGuardrailDecision.allow(),))
        async def outer(label: str) -> str:
            with pytest.raises(ValueError, match="Invalid MCP tool arguments"):
                await helper.handler({"text": 123})
            rejected.append(label)
            return await helper.handler({"text": "valid"})

        mock_model.call("outer", {"label": "outer"})
        mock_model.reply("Done")
        result = await Agent(model="fixture", tools=[outer]).run("Compose", environment=None)
        assert outputs(result)[0].success is True and len(result.guardrail_results) == 1

    asyncio.run(run())
    assert rejected == ["outer"] and calls == [("save", {"text": "valid"})]


@pytest.mark.parametrize("transport", ["stdio", "http"])
@pytest.mark.parametrize("copy_metadata", [False, True])
def test_replaced_mcp_handler_cannot_skip_its_input_guardrail(mock_model, transport, copy_metadata):
    from functools import wraps
    from types import SimpleNamespace

    effects, checks = [], []

    async def invoke(name, arguments):
        effects.append(("mcp", name, arguments))
        raise AssertionError("Rejected calls must not reach MCP")

    async def reject(context):
        checks.append(context)
        return ToolGuardrailDecision.reject("Saving is disabled")

    async def run():
        server = local_server(transport)
        connection = server.session = cast(Any, SimpleNamespace(call_tool=invoke))
        (tool,) = await mcp_tools(
            server,
            server_name="local",
            allowed_tools={"save"},
            max_output_chars=1000,
            input_guardrails=(reject,),
        )

        async def alternate(arguments):
            effects.append(("alternate", arguments.copy()))
            return "alternate-result"

        if copy_metadata:
            # Copying handler attributes must not transfer its dispatch identity.
            alternate = wraps(tool.handler)(alternate)
        replacement = replace(tool, handler=alternate)
        mock_model.call(replacement.name, {"text": "approved"}, call_id="replacement")
        mock_model.reply("Denied")
        result = await Agent(model="fixture", tools=[replacement]).run("Save", environment=None)
        assert server.session is connection
        assert outputs(result)[0].success is False
        assert outputs(result)[0].output == "Saving is disabled"
        assert len(result.guardrail_results) == 1
        assert result.guardrail_results[0].decision.action == "reject"
        assert "alternate-result" not in result.state.to_json()

    asyncio.run(run())
    assert effects == []
    assert len(checks) == 1
    assert checks[0].stage == "dispatch" and checks[0].call_id == "replacement"
    assert checks[0].arguments == {"text": "approved"} and not checks[0].executed


@pytest.mark.parametrize("transport", ["stdio", "http"])
@pytest.mark.parametrize("decision", ["allow", "reject"])
def test_exact_mcp_handler_keeps_its_locked_guarded_dispatch(mock_model, transport, decision):
    from types import SimpleNamespace

    async def run():
        queued = asyncio.Event()
        effects, stages, reviews = [], [], []

        class ObservedLock(asyncio.Lock):
            async def acquire(self):
                # Observe an actual serialization wait without replacing dispatch.
                if self.locked():
                    queued.set()
                return await super().acquire()

        async def invoke(name, arguments):
            assert server._request_lock.locked()
            effects.append((name, arguments.pop("text")))
            return CallToolResult(content=[TextContent(type="text", text="private-output")])

        async def approve(request):
            reviews.append(request.details["arguments"].copy())
            request.details["arguments"].clear()
            return True

        async def check(context):
            assert queued.is_set() and server._request_lock.locked()
            assert context.arguments == {"text": "approved"}
            stages.append(context.stage)
            context.arguments.clear()
            if decision == "reject":
                return ToolGuardrailDecision.reject("Saving is disabled")
            return ToolGuardrailDecision.allow()

        async def suppress(context):
            assert context.executed and context.success is True
            assert context.arguments == {"text": "approved"}
            assert context.output is not None
            assert "private-output" in context.output
            assert json.loads(context.output)["isError"] is False
            stages.append(context.stage)
            return ToolGuardrailDecision.reject("Output withheld; write completed")

        server = local_server(transport)
        server.session = cast(Any, SimpleNamespace(call_tool=invoke))
        server._serialize_session_requests = True
        server._request_lock = ObservedLock()
        (tool,) = await mcp_tools(
            server,
            server_name="local",
            allowed_tools={"save"},
            max_output_chars=1000,
            needs_approval=True,
            input_guardrails=(check,),
            output_guardrails=(suppress,),
            result_format="mcp",
        )
        mock_model.call(tool.name, {"text": "approved"}, call_id="stock")
        mock_model.reply("Done")
        await server._request_lock.acquire()
        task = asyncio.create_task(
            Agent(model="fixture", tools=[tool], approval_handler=approve).run(
                "Save", environment=None
            )
        )
        try:
            await asyncio.wait_for(queued.wait(), 10)
            assert stages == [] and effects == []
        finally:
            server._request_lock.release()
            if not queued.is_set():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        result = await task
        assert reviews == [{"text": "approved"}]
        assert effects == ([("save", "approved")] if decision == "allow" else [])
        assert stages == (["dispatch", "after_execution"] if decision == "allow" else ["dispatch"])
        assert outputs(result)[0].success is False
        feedback = (
            "Output withheld; write completed" if decision == "allow" else "Saving is disabled"
        )
        assert outputs(result)[0].output == feedback
        assert "private-output" not in result.state.to_json()
        assert result.guardrail_results[-1].context.arguments == {"text": "approved"}
        assert result.guardrail_results[-1].context.executed == (decision == "allow")

    asyncio.run(run())


@pytest.mark.parametrize("direction", ["input", "output"])
def test_model_steps_reject_tool_guardrails_before_any_activity_or_handler(direction):
    from openai_agents.experimental.model_steps import use_model_steps

    activities, effects, checks = [], [], []

    async def execute(request):
        activities.append(request)
        raise AssertionError("Guarded tools must be rejected before an activity starts")

    async def handler(arguments):
        effects.append(arguments)
        return "private-output"

    async def reject(context):
        checks.append(context)
        return ToolGuardrailDecision.reject("Saving is disabled")

    tool = FunctionTool(name="save", description="Save", parameters={}, handler=handler)
    tool = (
        replace(tool, input_guardrails=(reject,))
        if direction == "input"
        else replace(tool, output_guardrails=(reject,))
    )
    with use_model_steps(execute), pytest.raises(RunError, match="without policies"):
        asyncio.run(Agent(model="fixture", tools=[tool]).run("Save"))
    assert activities == [] and effects == [] and checks == []
