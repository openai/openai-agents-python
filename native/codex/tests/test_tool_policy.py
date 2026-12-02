from __future__ import annotations

import asyncio
import json
import traceback
from pathlib import Path
from threading import Event
from typing import Any, cast

import pytest

from openai_agents import Agent, Runner
from openai_agents.codex import ConversationState, Engine, InMemorySessionStorage
from openai_agents.codex.approvals import ApprovalRequest
from openai_agents.codex.errors import RunError, ToolError
from openai_agents.codex.testing import MockModel
from openai_agents.codex.tool import function_tool


def test_async_policies_hold_capacity_while_resisting_cancellation() -> None:
    from openai_agents.codex._tool_policy import _apply_policy

    async def run() -> None:
        loop = asyncio.get_running_loop()
        release = asyncio.Event()
        workers = []

        async def stall(value: str) -> str:
            workers.append(asyncio.current_task())
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()
            return value

        async def invoke(callback, timeout: float):
            return await _apply_policy(
                callback,
                "input",
                deadline=loop.time() + timeout,
                tool_name="bounded",
                call_id="one",
            )

        extra = asyncio.Event()

        async def accept(value: str) -> str:
            extra.set()
            return value

        try:
            outcomes = await asyncio.gather(
                *(invoke(stall, 0.3) for _ in range(32)), return_exceptions=True
            )
            assert len(workers) == 32
            assert all(isinstance(outcome, ToolError) for outcome in outcomes)
            with pytest.raises(ToolError):
                await invoke(accept, 1)
            assert not extra.is_set()
        finally:
            release.set()
            await asyncio.gather(*workers)
        assert await invoke(accept, 1) == "input"
        assert extra.is_set()

    asyncio.run(run())


def test_timed_out_sync_policies_hold_capacity_until_the_worker_exits() -> None:
    from threading import current_thread

    from openai_agents.codex._tool_policy import _apply_policy

    released = Event()
    workers = []

    def stall(value: str) -> str:
        workers.append(current_thread())
        released.wait(10)
        return value

    async def run() -> None:
        loop = asyncio.get_running_loop()

        async def invoke(callback, timeout: float):
            return await _apply_policy(
                callback,
                "input",
                deadline=loop.time() + timeout,
                tool_name="bounded",
                call_id="one",
            )

        extra = Event()
        try:
            outcomes = await asyncio.gather(
                *(invoke(stall, 0.3) for _ in range(32)), return_exceptions=True
            )
            assert all(isinstance(outcome, ToolError) for outcome in outcomes)
            with pytest.raises(ToolError):
                await invoke(lambda _: extra.set(), 1)
            assert not extra.is_set()
            assert 0 < len(workers) <= 32
        finally:
            released.set()
            for worker in workers:
                worker.join(timeout=2)

        assert await invoke(lambda value: value.upper(), 2) == "INPUT"

    asyncio.run(run())


def test_prepared_policy_snapshot_requires_a_capable_reader(mock_model: MockModel) -> None:
    storage = InMemorySessionStorage()

    @function_tool(input_transform=lambda args: args)
    def protected(value: str) -> str:
        return value

    async def run() -> None:
        agent = Agent(model="fixture", tools=[protected])
        async with agent.session(storage=storage, environment=None) as session:
            session_id = session.id
        async with storage.lock(session_id) as record:
            assert record.state is not None
            assert record.state["version"] == record.state["sdk_settings"]["version"] == 2
            assert not mock_model.requests

    asyncio.run(run())


def test_policy_applies_to_an_existing_checkpoint_and_survives_interrupt(
    mock_model: MockModel,
) -> None:
    mock_model.reply("Ready.")
    mock_model.call("pause", {})
    mock_model.reply("Resumed.")

    async def run() -> None:
        started = asyncio.Event()

        async def pause() -> str:
            started.set()
            await asyncio.Future()
            return "Done."

        original = Agent(model="fixture", tools=[function_tool(pause)])
        first = await original.run("Start.", environment=None)
        assert first.state["version"] == 1
        guarded = Agent(model="fixture", tools=[function_tool(pause, policy_timeout=5)])
        async with guarded.session(state=first.state, environment=None) as session:
            prepared = session.snapshot()
            assert prepared is not None and prepared["version"] == 2
            assert first.state["version"] == 1
            turn = asyncio.create_task(session.run("Pause."))
            await asyncio.wait_for(started.wait(), timeout=5)
            await session.interrupt()
            with pytest.raises(RunError):
                await turn
            stopped = session.snapshot()
            assert stopped is not None and stopped["version"] == 2
        with pytest.raises(RunError, match="policy_timeout"):
            await original.run("Resume.", state=stopped, environment=None)
        resumed = await guarded.run("Resume.", state=stopped, environment=None)
        assert resumed.output_text == "Resumed."
        assert stopped["version"] == resumed.state["version"] == 2

    asyncio.run(asyncio.wait_for(run(), timeout=15))


def test_parent_dispatch_deadline_does_not_apply_to_a_child_tool(mock_model: MockModel) -> None:
    calls: list[str] = []

    @function_tool
    def child_action(text: str) -> str:
        calls.append(text)
        return "done"

    @function_tool(policy_timeout=0.15)
    async def parent_call(text: str) -> str:
        # Only the parent's dispatch must occur before its policy deadline.
        await asyncio.sleep(0.22)
        child = Agent(model="fixture", tools=[child_action])
        result = await Runner.run(child, text, environment=None)
        return result.final_output or ""

    mock_model.call("parent_call", {"text": "delegate"})
    mock_model.call("child_action", {"text": "payload"})
    mock_model.reply("Child complete.")
    mock_model.reply("All done.")
    parent = Agent(model="fixture", tools=[parent_call])
    result = asyncio.run(Runner.run(parent, "Go.", environment=None))
    assert result.final_output == "All done."
    assert calls == ["payload"]


def test_saved_policy_requires_rebinding_before_model_or_tool_work(mock_model: MockModel) -> None:
    storage = InMemorySessionStorage()
    calls: list[str] = []

    def publish(text: str) -> str:
        calls.append(text)
        return "PRIVATE_HANDLER_VALUE_831"

    protected = function_tool(
        publish,
        input_transform=lambda args: {"text": "reviewed"},
        output_transform=lambda _: "saved",
    )
    agent = Agent(model="fixture", tools=[protected])
    unprotected = Agent(model="fixture", tools=[function_tool(publish)])
    mock_model.reply("Ready.")
    mock_model.call("publish", {"text": "draft"}, call_id="send")
    mock_model.reply("Done.")

    async def run() -> None:
        first = await agent.run("Prepare.", storage=storage, environment=None)
        assert first.state["sdk_settings"]["version"] == 2
        assert first.state["version"] == 2
        saved = ConversationState.from_json(first.state.to_json())
        async with Engine() as engine:
            with pytest.raises(RunError, match="input_transform"):
                await engine.run(unprotected, "Send.", state=saved, environment=None)
            malformed = ConversationState(saved)
            malformed.pop("sdk_settings")
            with pytest.raises(RunError, match="policy"):
                await engine.run(unprotected, "Send.", state=malformed, environment=None)
        with pytest.raises(RunError, match="input_transform"):
            await unprotected.run(
                "Send.", storage=storage, session_id=first.session_id, environment=None
            )
        with pytest.raises(RunError, match="output_transform"):
            await unprotected.run("Send.", state=first.state, environment=None)
        assert len(mock_model.requests) == 1
        assert not calls
        result = await agent.run(
            "Send.", storage=storage, session_id=first.session_id, environment=None
        )
        assert result.final_output == "Done."
        assert calls == ["reviewed"]
        assert "PRIVATE_HANDLER_VALUE_831" not in result.state.to_json()
        assert "saved" in result.state.to_json()
        assert result.state["version"] == saved["version"] == 2

    asyncio.run(run())


def test_transform_approval_execution_and_output_order(
    mock_model: MockModel, workspace: Path
) -> None:
    steps: list[str] = []
    approved: list[ApprovalRequest] = []

    def scrub(arguments: dict[str, Any]) -> dict[str, Any]:
        steps.append("input")
        return {"value": arguments["value"].split(":")[0]}

    async def replace(output: str) -> str:
        steps.append("output")
        assert output == "safe:private-result"
        return "public-result"

    @function_tool(input_transform=scrub, output_transform=replace, needs_approval=True)
    def protected(value: str) -> str:
        steps.append("execute")
        assert value == "safe"
        return value + ":private-result"

    async def approve(request: ApprovalRequest) -> bool:
        steps.append("approval")
        assert request.details["arguments"] == {"value": "safe"}
        approved.append(request)
        request.details["arguments"]["value"] = "mutated"
        return True

    mock_model.call("protected", {"value": "safe:private-input"}, call_id="policy-call")
    mock_model.reply("Done.")
    result = asyncio.run(
        Runner.run(
            Agent(model="fixture", tools=[protected], approval_handler=approve),
            "Use the function.",
            workspace=workspace,
        )
    )
    assert result.final_output == "Done."
    assert steps == ["input", "approval", "execute", "output"]
    assert approved[0].call_id == "policy-call"
    outputs = [
        item for item in mock_model.requests[-1]["input"] if item["type"] == "function_call_output"
    ]
    assert [(item["call_id"], item["output"]) for item in outputs] == [
        ("policy-call", "public-result")
    ]
    assert "private-result" not in json.dumps(mock_model.requests[-1])


@pytest.mark.parametrize("kind", ["sync", "async", "awaitable"])
def test_direct_function_tool_and_plain_call(
    mock_model: MockModel, workspace: Path, kind: str
) -> None:
    from openai_agents.codex.tool import FunctionTool

    calls: list[dict[str, Any]] = []

    async def transform(arguments: dict[str, Any]) -> dict[str, Any]:
        return {"value": arguments["value"] + 1}

    def handler(arguments: dict[str, Any]) -> str:
        calls.append(arguments)
        return str(arguments["value"])

    async def async_handler(arguments: dict[str, Any]) -> str:
        await asyncio.sleep(0)
        return handler(arguments)

    def returns_awaitable(arguments: dict[str, Any]):
        return async_handler(arguments)

    selected = {"sync": handler, "async": async_handler, "awaitable": returns_awaitable}[kind]
    plain = FunctionTool(
        name="plain", description="Return a value.", parameters={"type": "object"}, handler=selected
    )
    protected = FunctionTool(
        name="protected",
        description="Return a value.",
        parameters={"type": "object"},
        handler=selected,
        input_transform=transform,
        output_transform=lambda output: "replaced:" + output,
    )
    mock_model.call("plain", {"value": 1})
    mock_model.call("protected", {"value": 2})
    mock_model.reply("Done.")
    asyncio.run(
        Runner.run(
            Agent(model="fixture", tools=[plain, protected]), "Use both.", workspace=workspace
        )
    )
    assert calls == [{"value": 1}, {"value": 3}]
    outputs = [
        item["output"]
        for item in mock_model.requests[-1]["input"]
        if item["type"] == "function_call_output"
    ]
    assert outputs == ["1", "replaced:3"]


@pytest.mark.parametrize("stage", ["input", "approval", "output", "handler"])
@pytest.mark.parametrize("failure", ["exception", "cancel", "invalid"])
def test_failures_are_closed_and_sanitized(
    mock_model: MockModel, workspace: Path, stage: str, failure: str
) -> None:
    executed: list[str] = []
    approvals: list[str] = []

    async def fail(value: Any) -> Any:
        if failure == "exception":
            raise ValueError("synthetic-private-error")
        if failure == "cancel":
            raise asyncio.CancelledError("synthetic-private-error")
        return [value]

    async def approve(request: ApprovalRequest) -> bool:
        approvals.append(request.call_id)
        if stage == "approval":
            return cast(bool, await fail(request))
        return True

    @function_tool(
        input_transform=fail if stage == "input" else lambda arguments: arguments,
        output_transform=fail if stage == "output" else None,
        needs_approval=True,
    )
    async def protected(value: str) -> str:
        executed.append(value)
        if stage == "handler":
            # Handler cancellation preserves run cancellation rather than becoming a policy error.
            if failure == "cancel":
                try:
                    raise ValueError("synthetic-private-cause")
                except ValueError as cause:
                    raise asyncio.CancelledError("synthetic-private-error") from cause
            if failure == "exception":
                raise ValueError("synthetic-private-error")
            return cast(str, object())
        return "synthetic-private-result"

    mock_model.call("protected", {"value": "input"}, call_id="failed-call")
    with pytest.raises((ToolError, asyncio.CancelledError)) as caught:
        asyncio.run(
            Runner.run(
                Agent(model="fixture", tools=[protected], approval_handler=approve),
                "Use the function.",
                workspace=workspace,
            )
        )
    if stage == "handler" and failure == "cancel":
        assert isinstance(caught.value, asyncio.CancelledError)
        assert not caught.value.args
    else:
        assert isinstance(caught.value, ToolError)
        assert caught.value.code == "tool_error"
        assert caught.value.tool_name == "protected"
        assert caught.value.call_id == "failed-call"
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert "synthetic-private" not in "".join(traceback.format_exception(caught.value))
    if stage == "output":
        captured = traceback.TracebackException.from_exception(caught.value, capture_locals=True)
        assert "synthetic-private-result" not in "".join(captured.format())
    assert executed == (["input"] if stage in {"output", "handler"} else [])
    assert approvals == ([] if stage == "input" else ["failed-call"])
    assert len(mock_model.requests) == 1


@pytest.mark.parametrize("stage", ["input", "approval", "output"])
@pytest.mark.parametrize("synchronous", [False, True])
def test_deadline_discards_stalled_and_late_callbacks(
    mock_model: MockModel, workspace: Path, stage: str, synchronous: bool
) -> None:
    executed: list[str] = []
    released = Event()
    finished = Event()

    # These callbacks deliberately preserve suspension or a thread across cancellation;
    # they exercise the real callback lifecycle rather than replacing the bridge.
    async def run() -> None:
        entered = asyncio.Event()
        release_async = asyncio.Event()
        finished_async = asyncio.Event()
        loop = asyncio.get_running_loop()

        def late_sync(value: Any) -> Any:
            loop.call_soon_threadsafe(entered.set)
            try:
                assert released.wait(5)
                return True if stage == "approval" else value
            finally:
                finished.set()

        async def late_async(value: Any) -> Any:
            entered.set()
            try:
                try:
                    await release_async.wait()
                except asyncio.CancelledError:
                    await release_async.wait()
                return True if stage == "approval" else value
            finally:
                finished_async.set()

        late = late_sync if synchronous else late_async

        @function_tool(
            input_transform=late if stage == "input" else None,
            output_transform=late if stage == "output" else None,
            needs_approval=stage == "approval",
            policy_timeout=0.1,
        )
        def protected(value: str) -> str:
            executed.append(value)
            return "raw-result"

        agent = Agent(
            model="fixture",
            tools=[protected],
            approval_handler=late if stage == "approval" else None,
        )
        task = asyncio.create_task(Runner.run(agent, "Use the function.", workspace=workspace))
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            with pytest.raises(ToolError) as caught:
                await asyncio.wait_for(task, timeout=3)
            if stage == "output":
                captured = traceback.TracebackException.from_exception(
                    caught.value, capture_locals=True
                )
                assert "raw-result" not in "".join(captured.format())
            assert not finished.is_set() and not finished_async.is_set()
        finally:
            released.set()
            release_async.set()
            if synchronous:
                assert await asyncio.to_thread(finished.wait, 3)
            else:
                await asyncio.wait_for(finished_async.wait(), timeout=3)
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        assert executed == (["input"] if stage == "output" else [])

    mock_model.call("protected", {"value": "input"})
    asyncio.run(asyncio.wait_for(run(), timeout=10))
    assert len(mock_model.requests) == 1


def test_interrupt_discards_late_approval(mock_model: MockModel, workspace: Path) -> None:
    executed: list[str] = []

    async def run() -> None:
        entered = asyncio.Event()
        released = asyncio.Event()
        finished = asyncio.Event()

        async def approve(request: ApprovalRequest) -> bool:
            assert request.call_id == "interrupted-call"
            entered.set()
            try:
                try:
                    await released.wait()
                except asyncio.CancelledError:
                    await released.wait()
                return True
            finally:
                finished.set()

        @function_tool(needs_approval=True, policy_timeout=5)
        def protected(value: str) -> str:
            executed.append(value)
            return "Done."

        agent = Agent(model="fixture", tools=[protected], approval_handler=approve)
        async with agent.session(workspace=workspace) as session:
            task = asyncio.create_task(session.run("Use the function."))
            try:
                await asyncio.wait_for(entered.wait(), timeout=5)
                await session.interrupt()
                with pytest.raises(RunError) as caught:
                    await asyncio.wait_for(task, timeout=3)
                assert caught.value.code == "turn_aborted"
            finally:
                released.set()
                await asyncio.wait_for(finished.wait(), timeout=3)
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
        assert executed == []

    mock_model.call("protected", {"value": "input"}, call_id="interrupted-call")
    asyncio.run(asyncio.wait_for(run(), timeout=10))


@pytest.mark.parametrize("timeout", [0, -1, float("inf"), float("nan")])
def test_invalid_deadlines_fail_at_construction(timeout: float) -> None:
    with pytest.raises(ValueError, match="policy_timeout"):
        function_tool(lambda: "unused", policy_timeout=timeout)


def test_approval_rejection_with_replacement(mock_model: MockModel, workspace: Path) -> None:
    steps: list[str] = []

    def output_transform(output: str) -> str:
        steps.append("output")
        return output

    @function_tool(
        input_transform=lambda arguments: {"value": arguments["value"].upper()},
        output_transform=output_transform,
        needs_approval=True,
    )
    def protected(value: str) -> str:
        steps.append("execute")
        return value

    def reject(request: ApprovalRequest) -> bool:
        assert request.details["arguments"] == {"value": "REJECT"}
        steps.append("approval")
        return False

    mock_model.call("protected", {"value": "reject"})
    mock_model.reply("Done.")
    asyncio.run(
        Runner.run(
            Agent(model="fixture", tools=[protected], approval_handler=reject),
            "Use the function.",
            workspace=workspace,
        )
    )
    assert steps == ["approval"]
    outputs = [
        item["output"]
        for item in mock_model.requests[-1]["input"]
        if item["type"] == "function_call_output"
    ]
    assert outputs == ["Rejected by application"]


def test_policy_can_enforce_call_order(mock_model: MockModel, workspace: Path) -> None:
    completed: list[int] = []

    async def ordered(arguments: dict[str, Any]) -> dict[str, Any]:
        if arguments["step"] != len(completed) + 1:
            raise ValueError("Calls must follow the required order")
        return arguments

    @function_tool(input_transform=ordered)
    async def protected(step: int) -> str:
        completed.append(step)
        return str(step)

    for step in (1, 2, 4):
        mock_model.call("protected", {"step": step}, call_id=f"step-{step}")
    with pytest.raises(ToolError):
        asyncio.run(
            Runner.run(
                Agent(model="fixture", tools=[protected]), "Follow the steps.", workspace=workspace
            )
        )
    assert completed == [1, 2]
    outputs = [
        item["output"]
        for item in mock_model.requests[-1]["input"]
        if item["type"] == "function_call_output"
    ]
    assert outputs == ["1", "2"]


@pytest.mark.parametrize("interrupted", [False, True])
def test_queued_sync_effect_rechecks_authorization(
    mock_model: MockModel, workspace: Path, interrupted: bool
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    executed: list[str] = []
    released = Event()

    async def run() -> None:
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        policy_entered = asyncio.Event()
        # A single occupied worker controls the suspension before the real sync
        # function starts, including the decorator's additional executor hop.
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))

        def occupy() -> None:
            loop.call_soon_threadsafe(entered.set)
            assert released.wait(5)

        blocker = loop.run_in_executor(None, occupy)
        await asyncio.wait_for(entered.wait(), timeout=3)

        async def policy(arguments: dict[str, Any]) -> dict[str, Any]:
            policy_entered.set()
            return arguments

        def effect(value: str) -> str:
            executed.append(value)
            return value

        protected = function_tool(
            effect, name_override="protected", input_transform=policy, policy_timeout=0.1
        )
        agent = Agent(model="fixture", tools=[protected])
        async with agent.session(workspace=workspace) as session:
            task = asyncio.create_task(session.run("Use the function."))
            try:
                await asyncio.wait_for(policy_entered.wait(), timeout=3)
                if interrupted:
                    await session.interrupt()
                else:
                    # The actual deadline, including time queued for execution, is under test.
                    await asyncio.sleep(0.15)
                released.set()
                with pytest.raises(RunError):
                    await asyncio.wait_for(task, timeout=3)
            finally:
                released.set()
                await blocker
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
        assert executed == []

    mock_model.call("protected", {"value": "input"})
    asyncio.run(asyncio.wait_for(run(), timeout=10))


def test_sync_policy_error_has_no_sensitive_cause(mock_model: MockModel, workspace: Path) -> None:
    executed: list[str] = []

    def reject(arguments: dict[str, Any]) -> dict[str, Any]:
        raise ValueError(arguments["value"])

    @function_tool(input_transform=reject)
    def protected(value: str) -> str:
        executed.append(value)
        return value

    mock_model.call("protected", {"value": "synthetic-private-error"})
    with pytest.raises(ToolError) as caught:
        asyncio.run(
            Runner.run(
                Agent(model="fixture", tools=[protected]), "Use the function.", workspace=workspace
            )
        )
    assert executed == []
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert "synthetic-private-error" not in "".join(traceback.format_exception(caught.value))
