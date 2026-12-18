from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import AsyncGenerator, Coroutine
from contextlib import aclosing
from contextvars import ContextVar
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel, field_validator, model_validator

from agents import (
    Agent,
    AgentHooks,
    AgentOutputSchema,
    AgentToolStreamEvent,
    ComputerProvider,
    ComputerTool,
    GuardrailFunctionOutput,
    InputGuardrail,
    InputGuardrailTripwireTriggered,
    ModelRetryAdviceRequest,
    ModelRetrySettings,
    ModelSettings,
    OutputGuardrail,
    RetryDecision,
    RunConfig,
    RunContextWrapper,
    RunErrorHandlers,
    RunHooks,
    Runner,
    Tool,
    ToolGuardrailFunctionOutput,
    ToolsToFinalOutputResult,
    ToolTimeoutError,
    UserError,
    handoff,
    retry_policies,
)
from agents.decorators import tool, tool_output_guardrail
from agents.exceptions import BaseExceptionGroup
from agents.run_internal.run_cancellation import _run_with_cancellation
from agents.run_internal.tool_execution import _FunctionToolBatchExecutor
from agents.sandbox import Manifest, SandboxAgent
from agents.sandbox.capabilities import Capability
from agents.sandbox.session.base_sandbox_session import BaseSandboxSession
from agents.sandbox.session.sandbox_session import SandboxSession
from agents.testing import ModelCall, ModelStep, ScriptedModel, assistant_message, function_call
from agents.tool_context import ToolContext
from tests.test_computer_tool_lifecycle import FakeComputer
from tests.utils.run_cancellation import (
    after_tool_is_collected,
    assert_still_waiting,
    control_deadline,
    when_current_run_joins,
    when_sibling_failure_is_selected,
)
from tests.utils.simple_session import SimpleListSession

from ._runtime_fakes import _BlockingClient, _FakeClient, _FakeSession, _sandbox_run_config


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["model", "hook", "save", "delete"])
async def test_cancellation_waits_for_release_and_allows_reuse(stage: str) -> None:
    entered = asyncio.Event()
    closing, release, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    next_hook, finish = asyncio.Event(), asyncio.Event()

    async def block() -> None:
        try:
            entered.set()
            await finish.wait()
        finally:
            closing.set()
            await release.wait()
            closed.set()

    async def separate_hook() -> None:
        next_hook.set()
        await finish.wait()

    class Session(_FakeSession):
        async def stop(self) -> None:
            await super().stop()
            if stage == "save":
                await block()

    async def respond(call: ModelCall) -> ModelStep:
        if stage == "model":
            await block()
        return ModelStep(output=[assistant_message("first")])

    session = Session(Manifest())
    client = _BlockingClient(session)
    if stage == "hook":
        client.session.register_pre_stop_hook(block)
        client.session.register_pre_stop_hook(separate_hook)
    agent = SandboxAgent(
        name="worker",
        model=ScriptedModel([ModelStep.respond(respond), [assistant_message("second")]]),
    )
    task = asyncio.create_task(
        _run_with_cancellation(
            lambda: Runner.run(agent, "go", run_config=_sandbox_run_config(client))
        )
    )
    try:
        await asyncio.wait_for((client.deleting if stage == "delete" else entered).wait(), 3)
        task.cancel("first")
        if stage != "delete":
            await asyncio.wait_for(closing.wait(), 3)
            task.cancel()
            await asyncio.sleep(0)
            release.set()
        if stage == "hook":
            await asyncio.wait_for(next_hook.wait(), 3)
            task.cancel()
        await asyncio.wait_for(client.deleting.wait(), 3)
        task.cancel("second")
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        release.set()
        finish.set()
        client.release.set()
        with pytest.raises(
            asyncio.CancelledError, match="first" if sys.version_info >= (3, 11) else None
        ):
            await asyncio.wait_for(task, 3)
    assert client.deleted and client.delete_calls == 1
    assert closed.is_set() == (stage != "delete")
    assert session.shutdown_calls == session.close_dependency_calls == 1
    assert session.stop_calls == int(stage in ("save", "delete"))
    other = _FakeClient(_FakeSession(Manifest()))
    result = await Runner.run(agent, "again", run_config=_sandbox_run_config(other))
    assert result.final_output == "second"
    assert other.inner_session.stop_calls == other.delete_calls == 1


@pytest.mark.asyncio
async def test_stop_drains_processes_before_skipping_snapshot() -> None:
    draining = asyncio.Event()
    release = asyncio.Event()
    jobs = ["first", "second"]
    events: list[str] = []

    # UnixLocal detaches all jobs before waiting for each process's output pumps.
    class Session(_FakeSession):
        async def stop(self) -> None:
            await BaseSandboxSession.stop(self)

        async def pty_terminate_all(self) -> None:
            pending = jobs.copy()
            jobs.clear()
            for job in pending:
                events.append(job)
                draining.set()
                await release.wait()

        async def _persist_snapshot(self) -> None:
            events.append("saved")

        async def shutdown(self) -> None:
            await BaseSandboxSession.shutdown(self)
            events.append("shutdown")

    client = _FakeClient(Session(Manifest()))
    agent = SandboxAgent(name="worker", model=ScriptedModel([[assistant_message("done")]]))
    task = asyncio.create_task(
        _run_with_cancellation(
            lambda: Runner.run(agent, "go", run_config=_sandbox_run_config(client))
        )
    )
    try:
        await asyncio.wait_for(draining.wait(), 3)
        task.cancel()
        await asyncio.sleep(0)
        assert events == ["first"]
        assert not task.done()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
    assert events == ["first", "second", "shutdown"]
    assert client.delete_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["input", "output", "hook"])
@pytest.mark.parametrize("already_deleting", [False, True])
async def test_parent_stop_waits_for_independent_callback_cleanup(
    kind: str, already_deleting: bool
) -> None:
    client = _BlockingClient(_FakeSession(Manifest()))
    started = client.deleting if already_deleting else asyncio.Event()
    returned = False

    async def pending(call: ModelCall) -> ModelStep:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    async def hold(call: ModelCall) -> ModelStep:
        if already_deleting:
            return ModelStep(output=[assistant_message("ok")])
        started.set()
        return await pending(call)

    async def validate(*args: Any) -> GuardrailFunctionOutput:
        nonlocal returned
        worker = SandboxAgent(name="validator", model=ScriptedModel([ModelStep.respond(hold)]))
        await Runner.run(worker, "check", run_config=_sandbox_run_config(client))
        returned = True
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    async def reject(*args: Any) -> GuardrailFunctionOutput:
        await started.wait()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    class LocalHooks(AgentHooks[Any]):
        async def on_start(self, *args: Any, **kwargs: Any) -> None:
            await validate()

    class GlobalHooks(RunHooks[Any]):
        async def on_agent_start(self, *args: Any, **kwargs: Any) -> None:
            await started.wait()
            raise ValueError("sibling failed")

    agent = Agent(
        name="outer",
        model=ScriptedModel(
            [[assistant_message("done")]] if kind == "output" else [ModelStep.respond(pending)]
        ),
        input_guardrails=[InputGuardrail(guardrail_function=f) for f in (validate, reject)]
        if kind == "input"
        else [],
        output_guardrails=[OutputGuardrail(guardrail_function=f) for f in (validate, reject)]
        if kind == "output"
        else [],
        hooks=LocalHooks() if kind == "hook" else None,
    )
    hooks = GlobalHooks() if kind == "hook" else None
    task = asyncio.create_task(_run_with_cancellation(lambda: Runner.run(agent, "go", hooks=hooks)))
    try:
        await asyncio.wait_for(client.deleting.wait(), 3)
        task.cancel()
        # Let the wrapper request the stop and the run cancel its pending coordinator.
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        client.release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
    assert not returned
    assert client.inner_session.stop_calls == 1
    assert client.deleted and client.delete_calls == 1
    assert client.inner_session.close_dependency_calls == 1


@pytest.mark.asyncio
async def test_cancel_joins_end_hook_publishing_to_async_generator() -> None:
    client = _BlockingClient(_FakeSession(Manifest()))
    worker = SandboxAgent(name="check", model=ScriptedModel([[assistant_message("ok")]]))
    published: list[str] = []

    async def publish() -> AsyncGenerator[None, str]:
        message = yield
        await Runner.run(worker, message, run_config=_sandbox_run_config(client))
        published.append(message)
        yield

    async with aclosing(publish()) as sink:
        await anext(sink)

        class Hooks(RunHooks[Any]):
            def on_agent_end(
                self, context: Any, agent: Any, output: Any
            ) -> Coroutine[Any, Any, None]:
                return sink.asend(output)

        outer = Agent(name="outer", model=ScriptedModel([[assistant_message("submit")]]))
        task = asyncio.create_task(
            _run_with_cancellation(lambda: Runner.run(outer, "go", hooks=Hooks()))
        )
        try:
            await asyncio.wait_for(client.deleting.wait(), 3)
            task.cancel()
            await assert_still_waiting(task)
        finally:
            client.release.set()
            await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3)
    assert task.cancelled() and not published
    assert client.deleted and client.delete_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["caller", "rejection"])
async def test_cancel_reaches_end_hook_started_while_joining(
    monkeypatch: pytest.MonkeyPatch, stop: str
) -> None:
    extracting, joining, closing = asyncio.Event(), asyncio.Event(), asyncio.Event()
    release = asyncio.Event()
    events: list[str] = []

    async def record(ctx: Any) -> None:
        extracting.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            await joining.wait()

    @tool(custom_data_extractor=record)
    async def save() -> str:
        return "saved"

    class Hooks(RunHooks):
        async def on_tool_end(self, *args: Any, **kwargs: Any) -> None:
            try:
                await release.wait()
            except asyncio.CancelledError:
                events.append("closing")
                closing.set()
                await release.wait()
                events.append("closed")

    class Client(_FakeClient):
        async def delete(self, session: SandboxSession) -> SandboxSession:
            events.append("delete")
            return await super().delete(session)

    worker = SandboxAgent(
        name="worker", tools=[save], model=ScriptedModel([[function_call("save", {}, call_id="s")]])
    )

    async def reject(*args: Any) -> GuardrailFunctionOutput:
        await extracting.wait()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    if stop == "rejection":
        worker.input_guardrails = [InputGuardrail(guardrail_function=reject)]
    config = _sandbox_run_config(Client(_FakeSession(Manifest())))

    async def run() -> None:
        when_current_run_joins(monkeypatch, joining.set)
        await Runner.run(worker, "go", hooks=Hooks(), run_config=config)

    task = asyncio.create_task(_run_with_cancellation(run))
    try:
        await asyncio.wait_for(extracting.wait(), 3)
        if stop == "caller":
            task.cancel()
        await asyncio.wait_for(closing.wait(), 3)
        if stop == "caller":
            task.cancel()
        await assert_still_waiting(task)
    finally:
        release.set()
        joining.set()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3)

    if stop == "caller":
        assert task.cancelled()
    else:
        assert isinstance(task.exception(), InputGuardrailTripwireTriggered)
    assert events == ["closing", "closed", "delete"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["hook", "guardrail", "output_guardrail", "extract"])
async def test_cancel_waits_for_independent_runner_in_tool_callback(stage: str) -> None:
    from agents.tool_guardrails import ToolGuardrailFunctionOutput, tool_input_guardrail

    client = _BlockingClient(_FakeSession(Manifest()))
    failed = asyncio.Event()
    closing = asyncio.Event()
    worker = SandboxAgent(
        name="validator",
        model=ScriptedModel([[assistant_message("checked")], [assistant_message("reused")]]),
    )

    async def validate() -> None:
        await Runner.run(worker, "go", run_config=_sandbox_run_config(client))
        raise AssertionError("The stopped callback must not resume.")

    async def check(data: Any) -> ToolGuardrailFunctionOutput:
        await validate()
        return ToolGuardrailFunctionOutput.allow()

    async def extract(data: Any) -> None:
        await validate()

    @tool(
        tool_input_guardrails=[tool_input_guardrail(check)] if stage == "guardrail" else None,
        tool_output_guardrails=[tool_output_guardrail(check)]
        if stage == "output_guardrail"
        else None,
        custom_data_extractor=extract if stage == "extract" else None,
    )
    async def write() -> str:
        assert stage in ("extract", "output_guardrail")
        return "ok"

    class LocalHooks(AgentHooks[Any]):
        async def on_tool_start(self, *args: Any, **kwargs: Any) -> None:
            await validate()

    class GlobalHooks(RunHooks[Any]):
        async def on_tool_start(self, *args: Any, **kwargs: Any) -> None:
            await client.deleting.wait()
            failed.set()
            raise ValueError("sibling failed")

    agent = Agent(
        name="outer",
        model=ScriptedModel([[function_call("write", {}, call_id="write")]]),
        hooks=LocalHooks() if stage == "hook" else None,
        tools=[write],
    )

    async def run() -> None:
        try:
            await Runner.run(agent, "go", hooks=GlobalHooks() if stage == "hook" else None)
        finally:
            closing.set()

    task = asyncio.create_task(_run_with_cancellation(run))
    try:
        await asyncio.wait_for((failed if stage == "hook" else client.deleting).wait(), 3)
        task.cancel()
        await assert_still_waiting(task)
        assert not closing.is_set()
    finally:
        client.release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
    assert client.deleted and client.delete_calls == 1
    assert client.inner_session.stop_calls == client.inner_session.close_dependency_calls == 1
    other = _FakeClient(_FakeSession(Manifest()))
    result = await Runner.run(worker, "again", run_config=_sandbox_run_config(other))
    assert result.final_output == "reused"


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["validator", "metadata", "tripwire", "sibling"])
async def test_tool_result_callbacks_distinguish_run_stop_from_sibling_failure(stage: str) -> None:
    checking, waiting, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    effects: list[str] = []

    @tool_output_guardrail
    async def pause(data: Any) -> ToolGuardrailFunctionOutput:
        checking.set()
        await release.wait()
        return ToolGuardrailFunctionOutput.allow()

    @tool_output_guardrail
    async def validate(data: Any) -> ToolGuardrailFunctionOutput:
        effects.append("validate")
        return ToolGuardrailFunctionOutput.reject_content("filtered")

    def extract(data: Any) -> dict[str, str]:
        effects.append("metadata")
        return {"status": "processed"}

    @tool(
        tool_output_guardrails=[pause] if stage == "metadata" else [pause, validate],
        custom_data_extractor=extract,
    )
    async def write() -> str:
        effects.append("write")
        return "raw"

    @tool(failure_error_function=None)
    async def fail() -> str:
        await checking.wait()
        await waiting.wait()
        raise ValueError("sibling failure")

    @tool
    async def pending() -> None:
        waiting.set()
        try:
            await asyncio.Event().wait()
        finally:
            # Teardown has selected the sibling failure before the next validator starts.
            release.set()

    async def reject(*args: Any) -> GuardrailFunctionOutput:
        await checking.wait()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    async def pending_check(*args: Any) -> GuardrailFunctionOutput:
        try:
            return await _pending_guardrail(*args)
        finally:
            # The rejection reaches the tool batch before the turn finishes draining.
            release.set()

    tools = [write, fail, pending] if stage == "sibling" else [write]
    model = ScriptedModel([[function_call(t.name, {}, call_id=t.name) for t in tools]])
    agent = Agent(name="worker", tools=list(tools), model=model)
    if stage == "tripwire":
        agent.input_guardrails = [
            InputGuardrail(guardrail_function=reject),
            InputGuardrail(guardrail_function=pending_check),
        ]
    task = asyncio.create_task(_run_with_cancellation(lambda: Runner.run(agent, "go")))
    try:
        await asyncio.wait_for(checking.wait(), 3)
        if stage == "sibling":
            with pytest.raises(UserError, match="sibling failure") as caught:
                await asyncio.wait_for(task, 3)
            assert caught.value.run_data is not None
            outputs = [
                i for i in caught.value.run_data.new_items if i.type == "tool_call_output_item"
            ]
            assert [i.output for i in outputs] == ["filtered"]
            assert effects == ["write", "validate", "metadata"]
        elif stage == "tripwire":
            with pytest.raises(InputGuardrailTripwireTriggered):
                await asyncio.wait_for(task, 3)
            assert effects == ["write"]
        else:
            task.cancel()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 3)
            assert effects == ["write"]
    finally:
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("pause_in_tool", [True, False])
async def test_stop_prevents_typed_tool_output_validation(pause_in_tool: bool) -> None:
    ready, release = asyncio.Event(), asyncio.Event()
    validated: list[str] = []

    class Value(BaseModel):
        value: str

        @model_validator(mode="after")
        def check(self) -> Value:
            validated.append(self.value)
            return self

    @tool_output_guardrail
    async def allow(data: Any) -> ToolGuardrailFunctionOutput:
        ready.set()
        await release.wait()
        return ToolGuardrailFunctionOutput.allow()

    @tool(output_type=Value, tool_output_guardrails=[allow])
    async def write() -> dict[str, str]:
        if pause_in_tool:
            ready.set()
            await release.wait()
        return {"value": "written"}

    model = ScriptedModel([[function_call("write", {}, call_id="write")]])
    agent = Agent(name="worker", tools=[write], model=model)
    task = asyncio.create_task(_run_with_cancellation(lambda: Runner.run(agent, "go")))
    try:
        await asyncio.wait_for(ready.wait(), 3)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
    finally:
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert validated == ([] if pause_in_tool else ["written"])


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["extractor", "hook", "queued", "local", "refused"])
async def test_post_invoke_stop_preserves_sibling_settlement(
    monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    from agents.run_internal import tool_execution

    loop = asyncio.get_running_loop()
    reports: list[dict[str, Any]] = []
    started = asyncio.Event()
    finalizing = asyncio.Event()
    release = asyncio.Event()
    finish = asyncio.Event()
    finished = asyncio.Event()
    effects: list[str] = []

    class Model(ScriptedModel):
        async def _cleanup_on_run_end(self, owner: object) -> None:
            started.set()
            await release.wait()

    @tool
    async def write() -> str:
        effects.append("write")
        return "ok"

    class StartHooks(RunHooks[Any]):
        async def on_tool_start(self, context: Any, agent: Any, tool: Any) -> None:
            started.set()
            await release.wait()

    async def validate(data: Any) -> None:
        if stage == "refused":
            started.set()
            try:
                await finish.wait()
            except asyncio.CancelledError:
                effects.append("check stopped")
                raise
            raise AssertionError("Expected the check to stop after input rejection.")
        if stage == "local":
            started.set()
            await release.wait()
            raise asyncio.CancelledError
        if stage == "queued":
            model = ScriptedModel(
                [[function_call("write", {}, call_id="write")], [assistant_message("ok")]]
            )
            await Runner.run(
                Agent(name="inner", tools=[write], model=model), "go", hooks=StartHooks()
            )
        else:
            await Runner.run(Agent(name="inner", model=Model([[assistant_message("ok")]])), "go")
        effects.append("continued")

    class Hooks(RunHooks[Any]):
        async def on_tool_end(self, context: Any, agent: Any, tool: Any, result: Any) -> None:
            if stage == "hook" and tool.name == "check":
                await validate(result)

    async def finalize(data: Any) -> None:
        finalizing.set()
        try:
            await finish.wait()
        except asyncio.CancelledError:
            if stage != "refused":
                raise
            await finish.wait()
        finished.set()
        raise ValueError("post-invoke failure")

    @tool(custom_data_extractor=None if stage == "hook" else validate)
    async def check() -> str:
        return "ok"

    @tool(custom_data_extractor=finalize)
    async def slow() -> str:
        return "ok"

    @tool(failure_error_function=None)
    async def fail() -> str:
        await started.wait()
        await finalizing.wait()
        effects.append("failed")
        raise RuntimeError("first failure")

    when_sibling_failure_is_selected(monkeypatch, release.set)
    after_tool_is_collected(monkeypatch, check.name, finish.set)
    monkeypatch.setattr(tool_execution, "_FUNCTION_TOOL_POST_INVOKE_WAIT_SECONDS", 3.0)
    calls = [function_call(name, {}, call_id=name) for name in ("check", "fail", "slow")]
    agent = Agent(name="outer", tools=[check, fail, slow], model=ScriptedModel([calls]))
    if stage == "refused":

        async def reject(*args: Any) -> GuardrailFunctionOutput:
            await release.wait()
            return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

        agent.input_guardrails = [InputGuardrail(guardrail_function=reject)]

    original = loop.get_exception_handler()
    loop.set_exception_handler(lambda _, context: reports.append(context))
    run = asyncio.create_task(
        _run_with_cancellation(lambda: Runner.run(agent, "go", hooks=Hooks()))
    )
    try:
        with pytest.raises(UserError, match="post-invoke failure"):
            await asyncio.wait_for(asyncio.shield(run), 5)
        assert finished.is_set()
    finally:
        release.set()
        finish.set()
        try:
            await asyncio.wait_for(asyncio.gather(run, return_exceptions=True), 3)
        finally:
            loop.set_exception_handler(original)
    assert effects == (["failed", "check stopped"] if stage == "refused" else ["failed"])
    assert not reports


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["parent", "sibling"])
async def test_stop_precedes_ready_function_callback(
    monkeypatch: pytest.MonkeyPatch, stop: str
) -> None:
    effects: list[str] = []

    # Suspend both successful and failed runs at the same provider deletion boundary.
    class Session(_FakeSession):
        async def start(self) -> None:
            if stop == "sibling":
                raise ValueError("startup failed")
            await super().start()

    client = _BlockingClient(Session(Manifest()))
    worker = SandboxAgent(name="validator", model=ScriptedModel([[assistant_message("ok")]]))

    @tool(timeout=10 if stop == "sibling" else None)
    async def write() -> str:
        try:
            await Runner.run(worker, "go", run_config=_sandbox_run_config(client))
        except Exception:
            effects.append("retry")
        else:
            effects.append("write")
        return "unexpected"

    @tool(failure_error_function=None)
    async def fail() -> str:
        await client.deleting.wait()
        raise ValueError("sibling failed")

    calls = [function_call("write", {}, call_id="write")]
    if stop == "sibling":
        calls.append(function_call("fail", {}, call_id="fail"))
        propagate = _FunctionToolBatchExecutor._raise_failure_after_draining_siblings

        # Queue deletion ahead of the shield waiter at the exact point of failure selection.
        async def select(batch: _FunctionToolBatchExecutor, failure: Any) -> None:
            client.release.set()
            await propagate(batch, failure)

        monkeypatch.setattr(
            _FunctionToolBatchExecutor, "_raise_failure_after_draining_siblings", select
        )

    agent = Agent(name="outer", tools=[write, fail], model=ScriptedModel([calls]))
    task = asyncio.create_task(_run_with_cancellation(lambda: Runner.run(agent, "go")))
    try:
        if stop == "parent":
            await asyncio.wait_for(client.deleting.wait(), 3)
            task.cancel()
            client.release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 3)
        else:
            with pytest.raises(UserError, match="sibling failed"):
                await asyncio.wait_for(task, 3)
    finally:
        client.release.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    assert effects == []
    assert client.deleted and client.delete_calls == 1
    assert client.inner_session.close_dependency_calls == 1


@pytest.mark.asyncio
async def test_parallel_guardrail_failure_stops_ready_agent_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agents.run_internal.run_cancellation import _cancel_and_drain_turn_tasks

    # Sandbox startup can fail before the child waits for the parent's input guardrails.
    class Session(_FakeSession):
        async def start(self) -> None:
            raise ValueError("startup failed")

    client = _BlockingClient(Session(Manifest()))
    effects: list[str] = []

    async def validate(*args: Any) -> GuardrailFunctionOutput:
        await client.deleting.wait()
        raise ValueError("guardrail failed")

    async def recover(context: Any, error: Exception) -> str:
        effects.append("retry")
        return "unexpected"

    # Complete deletion before cancellation can propagate through the model task's waiters.
    async def select(*tasks: asyncio.Task[Any]) -> None:
        client.release.set()
        await _cancel_and_drain_turn_tasks(*tasks)

    monkeypatch.setattr("agents.run._cancel_and_drain_turn_tasks", select)
    worker = SandboxAgent(name="worker", model=ScriptedModel([]))
    delegated = worker.as_tool(
        "ask", "Ask", run_config=_sandbox_run_config(client), failure_error_function=recover
    )
    agent = Agent(
        name="outer",
        model=ScriptedModel([[function_call("ask", {"input": "go"}, call_id="ask")]]),
        tools=[delegated],
        input_guardrails=[InputGuardrail(guardrail_function=validate)],
    )
    try:
        with pytest.raises(ValueError, match="guardrail failed"):
            await asyncio.wait_for(_run_with_cancellation(lambda: Runner.run(agent, "go")), 3)
    finally:
        client.release.set()
    assert (
        client.deleted and client.delete_calls == client.inner_session.close_dependency_calls == 1
    )
    assert effects == []


@pytest.mark.asyncio
async def test_model_failure_stops_ready_parallel_guardrail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agents.run_internal.run_cancellation import _cancel_and_drain_turn_tasks

    client = _BlockingClient(_FakeSession(Manifest()))
    worker = SandboxAgent(name="validator", model=ScriptedModel([[assistant_message("ok")]]))
    effects: list[str] = []

    async def validate(*args: Any) -> GuardrailFunctionOutput:
        await Runner.run(worker, "go", run_config=_sandbox_run_config(client))
        effects.append("continued")
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    async def fail(call: ModelCall) -> ModelStep:
        await client.deleting.wait()
        raise ValueError("model failed")

    # Make the guardrail runnable before its coordinator receives cancellation.
    async def select(*tasks: asyncio.Task[Any]) -> None:
        client.release.set()
        await _cancel_and_drain_turn_tasks(*tasks)

    monkeypatch.setattr("agents.run._cancel_and_drain_turn_tasks", select)
    agent = Agent(
        name="outer",
        model=ScriptedModel([ModelStep.respond(fail)]),
        input_guardrails=[InputGuardrail(guardrail_function=validate)],
    )
    try:
        with pytest.raises(ValueError, match="model failed"):
            await asyncio.wait_for(_run_with_cancellation(lambda: Runner.run(agent, "go")), 3)
    finally:
        client.release.set()
    assert effects == []
    assert client.deleted and client.delete_calls == 1
    assert client.inner_session.stop_calls == client.inner_session.close_dependency_calls == 1


@pytest.mark.asyncio
@pytest.mark.skipif(not hasattr(asyncio, "eager_task_factory"), reason="Requires Python 3.12+.")
async def test_eager_guardrail_waits_for_failed_start_cleanup() -> None:
    # The first suspension must be deletion, before the eager task factory returns.
    class Session(_FakeSession):
        async def start(self) -> None:
            raise ValueError("startup failed")

    client = _BlockingClient(Session(Manifest()))
    rejected = asyncio.Event()
    retries: list[str] = []

    async def validate(*args: Any) -> GuardrailFunctionOutput:
        worker = SandboxAgent(name="validator", model=ScriptedModel([]))
        try:
            await Runner.run(worker, "check", run_config=_sandbox_run_config(client))
        except Exception:
            retries.append("retry")
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    async def reject(*args: Any) -> GuardrailFunctionOutput:
        await client.deleting.wait()
        rejected.set()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    agent = Agent(
        name="outer",
        model=ScriptedModel([[assistant_message("done")]]),
        input_guardrails=[
            InputGuardrail(guardrail_function=f, run_in_parallel=False) for f in (validate, reject)
        ],
    )
    loop = asyncio.get_running_loop()
    previous = loop.get_task_factory()
    loop.set_task_factory(asyncio.eager_task_factory)
    try:
        task = asyncio.create_task(_run_with_cancellation(lambda: Runner.run(agent, "go")))
        try:
            await asyncio.wait_for(rejected.wait(), 3)
            # Let the coordinator process the verdict while deletion is blocked.
            await asyncio.sleep(0)
            assert not task.done()
        finally:
            client.release.set()
            with pytest.raises(InputGuardrailTripwireTriggered):
                await asyncio.wait_for(task, 3)
    finally:
        loop.set_task_factory(previous)
    assert not retries
    assert client.deleted and client.delete_calls == 1
    assert client.inner_session.close_dependency_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("deadline", [False, True], ids=["sibling", "deadline then sibling"])
async def test_next_pre_stop_hook_can_receive_a_new_stop(
    deadline: bool, streamed: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    printing, mailing, sent = asyncio.Event(), asyncio.Event(), asyncio.Event()
    notices: list[str] = []

    async def print_copy() -> None:
        printing.set()
        await sent.wait()

    async def send_receipt() -> None:
        mailing.set()
        await sent.wait()
        notices.append("mailed")

    @tool(failure_error_function=None)
    async def check_inbox() -> None:
        await (mailing if deadline else printing).wait()
        raise UserError("Inbox offline")

    session = _FakeSession(Manifest())
    client = _FakeClient(session)
    client.session.register_pre_stop_hook(print_copy)
    client.session.register_pre_stop_hook(send_receipt)
    child = SandboxAgent(name="shop", model=ScriptedModel([[assistant_message("paid")]]))
    pay = child.as_tool(
        "pay",
        "Pay.",
        run_config=_sandbox_run_config(client),
        on_stream=(lambda event: None) if streamed else None,
    )
    pay.timeout_seconds = 123
    both = [
        function_call("pay", {"input": "go"}, call_id="p"),
        function_call("check_inbox", {}, call_id="i"),
    ]
    parent = Agent(name="cashier", tools=[pay, check_inbox], model=ScriptedModel([both]))

    async def purchase() -> None:
        # With only the sibling stop, we're still mailing the receipt as the seller joins.
        if not deadline:
            when_current_run_joins(monkeypatch, sent.set)
        await Runner.run(parent, "go")

    expire = control_deadline(monkeypatch)
    task = asyncio.create_task(_run_with_cancellation(purchase))
    try:
        if deadline:
            await asyncio.wait_for(printing.wait(), 3)
            expire()
        with pytest.raises(UserError, match="Inbox offline"):
            await asyncio.wait_for(asyncio.shield(task), 3)
    finally:
        sent.set()
        mailing.set()
        printing.set()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3)
    assert notices == ([] if deadline else ["mailed"])
    assert client.delete_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
async def test_a_single_input_rejection_does_not_interrupt_the_refund(
    streamed: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reserved, ready = asyncio.Event(), asyncio.Event()
    refunds: list[str] = []

    class Room(_FakeSession):
        async def start(self) -> None:
            await super().start()
            reserved.set()

    async def refund() -> None:
        await ready.wait()
        refunds.append("returned")

    async def reject(*args: Any) -> GuardrailFunctionOutput:
        await reserved.wait()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    client = _FakeClient(Room(Manifest()))
    client.session.register_pre_stop_hook(refund)
    desk = ScriptedModel([[assistant_message("held")]])
    hotel = SandboxAgent(name="hotel", model=desk)
    reserve = hotel.as_tool(
        "reserve",
        "Reserve a room.",
        run_config=_sandbox_run_config(client),
        on_stream=(lambda event: None) if streamed else None,
    )
    call = function_call("reserve", {"input": "One night"}, call_id="r")
    parent = Agent(
        name="travel",
        tools=[reserve],
        model=ScriptedModel([[call]]),
        input_guardrails=[InputGuardrail(guardrail_function=reject)],
    )

    async def purchase() -> None:
        when_current_run_joins(monkeypatch, ready.set)
        await Runner.run(parent, "Book")

    task = asyncio.create_task(_run_with_cancellation(purchase))
    try:
        with pytest.raises(InputGuardrailTripwireTriggered):
            await asyncio.wait_for(asyncio.shield(task), 3)
    finally:
        reserved.set()
        ready.set()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3)

    assert not desk.calls
    assert refunds == ["returned"]
    assert client.delete_calls == 1


@pytest.mark.asyncio
async def test_repeated_stop_drains_run_awaited_by_pre_stop_hook() -> None:
    started = asyncio.Event()
    closing = asyncio.Event()
    release = asyncio.Event()
    events: list[str] = []

    async def respond(call: ModelCall) -> ModelStep:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            closing.set()
            await release.wait()
            events.append("released")
        raise AssertionError("unreachable")

    # Observe provider release, model teardown and deletion as separate lifecycle boundaries.
    class Model(ScriptedModel):
        async def _cleanup_on_run_end(self, owner: object) -> None:
            events.append("closed")

    class Client(_FakeClient):
        async def delete(self, session: SandboxSession) -> SandboxSession:
            events.append("deleted")
            return await super().delete(session)

    async def hook() -> None:
        await Runner.run(Agent(name="nested", model=Model([ModelStep.respond(respond)])), "go")

    client = Client(_FakeSession(Manifest()))
    client.session.register_pre_stop_hook(hook)
    agent = SandboxAgent(name="worker", model=ScriptedModel([[assistant_message("done")]]))
    task = asyncio.create_task(
        _run_with_cancellation(
            lambda: Runner.run(agent, "go", run_config=_sandbox_run_config(client))
        )
    )
    try:
        await asyncio.wait_for(started.wait(), 3)
        task.cancel()
        await asyncio.wait_for(closing.wait(), 3)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        assert not events
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
    assert events == ["released", "closed", "deleted"]
    assert client.inner_session.stop_calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["cache", "invalid", "cancelled", "parent_cancelled"])
async def test_timed_tool_can_return_a_validated_cache_entry(
    monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    expire = control_deadline(monkeypatch)
    started, timed_out, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    validated = asyncio.Event()

    class Entry(BaseModel):
        value: str

        @model_validator(mode="before")
        @classmethod
        def check(cls, value: Any) -> Any:
            validated.set()
            return value

    @tool(
        timeout=123,
        timeout_behavior="raise_exception",
        output_type=Entry,
        failure_error_function=None,
    )
    async def lookup() -> dict[str, str | None]:
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            timed_out.set()
            if outcome == "cancelled":
                raise
            await release.wait()
        return {"value": None if outcome == "invalid" else "cache"}

    model = ScriptedModel(
        [[function_call("lookup", {}, call_id="read")], [assistant_message("ok")]]
    )
    agent = Agent(name="parent", tools=[lookup], model=model)
    task = asyncio.create_task(_run_with_cancellation(lambda: Runner.run(agent, "go")))
    try:
        await asyncio.wait_for(started.wait(), 3)
        expire()
        await asyncio.wait_for(timed_out.wait(), 3)
        if outcome == "parent_cancelled":
            task.cancel()
    finally:
        release.set()
        (result,) = await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3)

    assert validated.is_set() == (outcome in ("cache", "invalid"))
    if outcome == "cache":
        assert not isinstance(result, BaseException)
        assert result.final_output == "ok"
        receipt = result.new_items[1].to_input_item().get("output")
        assert isinstance(receipt, str)
        assert json.loads(receipt) == {"value": "cache"}
        return

    assert len(model.calls) == 1
    if outcome == "invalid":
        assert isinstance(result, UserError)
        assert "does not match its declared output type" in str(result)
    elif outcome == "cancelled":
        assert isinstance(result, ToolTimeoutError)
    else:
        assert isinstance(result, asyncio.CancelledError)


async def _pending_guardrail(context: Any, agent: Any, input: Any) -> GuardrailFunctionOutput:
    await asyncio.Event().wait()
    raise AssertionError("unreachable")


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["handoff", "parallel_handoff", "timed_model"])
async def test_stop_waits_for_first_turn_runner_deletion(stage: str) -> None:
    client = _BlockingClient(_FakeSession(Manifest()))
    worker = SandboxAgent(name="worker", model=ScriptedModel([[assistant_message("ok")]]))
    effects: list[str] = []

    async def delegate(context: Any) -> None:
        await Runner.run(worker, "go", run_config=_sandbox_run_config(client))
        effects.append("continued")

    async def respond(call: ModelCall) -> ModelStep:
        await delegate(call)
        return ModelStep(output=[assistant_message("unexpected")])

    target = Agent(name="target", model=ScriptedModel([]))
    transfer = handoff(target, on_handoff=delegate)
    parent = Agent(
        name="parent",
        model=ScriptedModel([ModelStep.respond(respond)])
        if stage == "timed_model"
        else ScriptedModel([[function_call(transfer.tool_name, {}, call_id="transfer")]]),
        model_settings=ModelSettings(timeout=123 if stage == "timed_model" else None),
        handoffs=[transfer],
        input_guardrails=[InputGuardrail(guardrail_function=_pending_guardrail)]
        if stage == "parallel_handoff"
        else [],
    )
    task = asyncio.create_task(_run_with_cancellation(lambda: Runner.run(parent, "go")))
    try:
        await asyncio.wait_for(client.deleting.wait(), 3)
        task.cancel()
        # Let the scope stop the first turn while the independent run is still deleting.
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        client.release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
    assert effects == []
    assert client.deleted and client.delete_calls == 1
    assert client.inner_session.stop_calls == client.inner_session.close_dependency_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stage, cancel", [("first", True), ("later", True), ("later", False), ("owner", True)]
)
async def test_nested_handoff_delivers_stop_before_startup_error(stage: str, cancel: bool) -> None:
    # Hold deletion after startup fails so the caller can stop before the error escapes.
    class Session(_FakeSession):
        async def start(self) -> None:
            raise ValueError("startup failed")

    client = _BlockingClient(Session(Manifest()))
    worker = SandboxAgent(name="worker", model=ScriptedModel([]))
    recovered: list[Exception] = []

    async def start(context: RunContextWrapper[Any]) -> None:
        try:
            await Runner.run(worker, "go", run_config=_sandbox_run_config(client))
        except Exception as error:
            recovered.append(error)

    @tool
    async def prepare() -> str:
        return "ready"

    target = Agent(name="target", model=ScriptedModel([[assistant_message("ok")]]))
    inner = handoff(target, on_handoff=start)
    # Later turns invoke the second handoff on the first handoff's task.
    calls = [[function_call("prepare", {}, call_id="prepare")]] if stage != "first" else []
    calls.append([function_call(inner.tool_name, {}, call_id="inner")])
    middle = Agent(name="middle", model=ScriptedModel(calls), tools=[prepare], handoffs=[inner])

    async def delegate(context: RunContextWrapper[Any]) -> None:
        await Runner.run(middle, "go")

    outer = handoff(
        Agent(name="end", model=ScriptedModel([[assistant_message("done")]])), on_handoff=delegate
    )
    parent = Agent(
        name="parent",
        model=ScriptedModel([[function_call(outer.tool_name, {}, call_id="outer")]]),
        handoffs=[outer],
    )
    # A later turn can run on the root owner or on an already registered callback.
    agent = middle if stage == "owner" else parent
    task = asyncio.create_task(_run_with_cancellation(lambda: Runner.run(agent, "go")))
    try:
        await asyncio.wait_for(client.deleting.wait(), 3)
        if cancel:
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
    finally:
        client.release.set()
        if cancel:
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 3)
        else:
            assert (await asyncio.wait_for(task, 3)).final_output == "done"
    assert (
        client.deleted and client.delete_calls == client.inner_session.close_dependency_calls == 1
    )
    if cancel:
        assert recovered == []
    else:
        assert len(recovered) == 1 and "startup failed" in str(recovered[0])


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_handoff_failure_rechecks_stop_before_recovery(cancel: bool) -> None:
    entered = asyncio.Event()
    release = asyncio.Event()
    formatted: list[Exception] = []
    failure = ValueError("handoff failed")

    async def transfer(context: RunContextWrapper[Any]) -> None:
        entered.set()
        await release.wait()
        raise failure

    async def guard(context: Any, agent: Any, input: Any) -> GuardrailFunctionOutput:
        await release.wait()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    def recover(context: Any, error: Exception) -> str:
        formatted.append(error)
        return "retry"

    target = Agent(name="target", model=ScriptedModel([]))
    delegate = handoff(target, on_handoff=transfer, failure_error_function=recover)
    parent = Agent(
        name="parent",
        model=ScriptedModel(
            [
                [function_call(delegate.tool_name, {}, call_id="transfer")],
                [assistant_message("recovered")],
            ]
        ),
        handoffs=[delegate],
        input_guardrails=[InputGuardrail(guardrail_function=guard)],
    )
    task = asyncio.create_task(_run_with_cancellation(lambda: Runner.run(parent, "go")))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        if cancel:
            task.cancel()
        # Queue the failure before the model task receives the parent's stop.
        release.set()
        if cancel:
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 3)
        else:
            assert (await asyncio.wait_for(task, 3)).final_output == "recovered"
    finally:
        release.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert formatted == ([] if cancel else [failure])


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["refusal", "invalid", "value", "recovered"])
async def test_stop_prevents_result_validation_and_recovery(
    monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    from agents.run_internal import turn_resolution
    from tests.test_responses import get_refusal_message

    ready = asyncio.Event()
    resume = asyncio.Event()
    effects: list[str] = []
    execute = turn_resolution._execute_tool_plan

    # No public hook runs between the empty tool plan and final output validation.
    async def finish_plan(**kwargs: Any) -> Any:
        result = await execute(**kwargs)
        if stage != "recovered":
            ready.set()
            await resume.wait()
        return result

    class Answer(BaseModel):
        value: str

        @field_validator("value")
        @classmethod
        def check_value(cls, value: str) -> str:
            effects.append("validate")
            return value

    class Schema(AgentOutputSchema):
        def is_plain_text(self) -> bool:
            effects.append("inspect")
            return super().is_plain_text()

    async def recover(data: Any) -> dict[str, Any]:
        effects.append("recovery")
        if stage == "recovered":
            ready.set()
            await resume.wait()
        return {"final_output": {"value": "fallback"}}

    monkeypatch.setattr(turn_resolution, "_execute_tool_plan", finish_plan)
    message = (
        get_refusal_message("declined")
        if stage == "refusal"
        else assistant_message('{"value":"ok"}' if stage == "value" else "invalid")
    )
    agent = Agent(name="worker", model=ScriptedModel([[message]]), output_type=Schema(Answer))
    task = asyncio.create_task(
        _run_with_cancellation(
            lambda: Runner.run(
                agent,
                "go",
                error_handlers={"invalid_final_output": recover, "model_refusal": recover},
            )
        )
    )
    try:
        await asyncio.wait_for(ready.wait(), 3)
        task.cancel()
        resume.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
    finally:
        resume.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert effects == (["inspect", "recovery"] if stage == "recovered" else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_after", ["transfer", "hooks", None])
async def test_stop_during_handoff_preparation(stop_after: str | None) -> None:
    events: list[str] = []

    async def transfer(context: RunContextWrapper[Any]) -> None:
        events.append("transfer")
        if stop_after == "transfer":
            task.cancel()

    class Hooks(RunHooks[Any]):
        async def on_handoff(self, *args: Any, **kwargs: Any) -> None:
            events.append("global")
            if stop_after == "hooks":
                # Put the stop between completed hooks and their waiter's next step.
                loop = asyncio.get_running_loop()
                loop.call_soon(loop.call_soon, task.cancel)

    class LocalHooks(AgentHooks[Any]):
        async def on_handoff(self, *args: Any, **kwargs: Any) -> None:
            events.append("local")

    def filter_input(data: Any) -> Any:
        events.append("filter")
        return data

    model = ScriptedModel([[assistant_message("done")]])
    target = Agent(name="target", model=model)
    delegate = handoff(target, on_handoff=transfer, input_filter=filter_input)
    source = Agent(
        name="source",
        model=ScriptedModel([[function_call(delegate.tool_name, {}, call_id="transfer")]]),
        handoffs=[delegate],
        hooks=LocalHooks(),
    )
    task = asyncio.create_task(
        _run_with_cancellation(lambda: Runner.run(source, "go", hooks=Hooks()))
    )
    if stop_after is None:
        assert (await asyncio.wait_for(task, 3)).final_output == "done"
    else:
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
    expected = ["transfer"]
    if stop_after != "transfer":
        expected.extend(["global", "local"])
    if stop_after is None:
        expected.append("filter")
    assert events == expected
    assert len(model.calls) == int(stop_after is None)


@pytest.mark.asyncio
@pytest.mark.parametrize("next_call", ["handoff", "missing", "policy"])
async def test_scoped_stop_during_missing_tool_formatter_prevents_dispatch(next_call: str) -> None:
    formatting = asyncio.Event()
    resume = asyncio.Event()
    dispatched: list[str] = []

    async def formatter(args: Any) -> str:
        dispatched.append(args.call_id)
        formatting.set()
        await resume.wait()
        return "unknown tool"

    async def transfer(context: RunContextWrapper[Any]) -> None:
        dispatched.append("transfer")

    @tool
    async def known() -> str:
        dispatched.append("known")
        return "ok"

    def decide(context: RunContextWrapper[Any], results: list[Any]) -> ToolsToFinalOutputResult:
        dispatched.append("policy")
        return ToolsToFinalOutputResult(is_final_output=True, final_output="done")

    target = Agent(name="target", model=ScriptedModel([[assistant_message("done")]]))
    delegate = handoff(target, on_handoff=transfer)
    next_tool = {"handoff": delegate.tool_name, "missing": "missing2", "policy": known.name}
    agent = Agent(
        name="worker",
        model=ScriptedModel(
            [
                [
                    function_call("unknown", {}, call_id="missing"),
                    function_call(next_tool[next_call], {}, call_id="next"),
                ]
            ]
        ),
        handoffs=[delegate],
        tools=[known],
        tool_use_behavior=decide,
        input_guardrails=[InputGuardrail(guardrail_function=_pending_guardrail)],
    )
    config = RunConfig(
        tool_not_found_behavior="return_error_to_model", tool_error_formatter=formatter
    )
    task = asyncio.create_task(
        _run_with_cancellation(lambda: Runner.run(agent, "go", run_config=config))
    )
    try:
        await asyncio.wait_for(formatting.wait(), 3)
        task.cancel()
        resume.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert dispatched == (["known", "missing"] if next_call == "policy" else ["missing"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stop",
    [
        "timeout",
        "parallel_timeout",
        "tripwire",
        "tripwire_transition",
        "guardrail_error",
        "handoff_timeout",
        "handoff_tripwire",
    ],
)
async def test_scoped_cancel_waits_for_provider_cleanup(
    monkeypatch: pytest.MonkeyPatch,
    stop: str,
) -> None:
    expire = control_deadline(monkeypatch) if stop.endswith("timeout") else None
    entered = asyncio.Event()
    cleaning = asyncio.Event()
    release = asyncio.Event()
    events: list[str] = []

    if stop == "tripwire_transition":
        from agents.run_internal.guardrails import track_input_guardrail_task

        # Public hooks cannot stop the run immediately after the guardrail task finishes.
        def track_and_stop(guardrail_task: asyncio.Task[Any]) -> None:
            track_input_guardrail_task(guardrail_task)
            loop = asyncio.get_running_loop()
            guardrail_task.add_done_callback(
                lambda _: loop.call_soon(lambda: loop.call_soon(task.cancel))
            )

        monkeypatch.setattr("agents.run.track_input_guardrail_task", track_and_stop)

    async def reject(context: Any, agent: Any, input: Any) -> GuardrailFunctionOutput:
        await entered.wait()
        if stop == "guardrail_error":
            raise RuntimeError("guardrail failed")
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    async def respond(call: ModelCall) -> ModelStep:
        entered.set()
        try:
            await release.wait()
        finally:
            cleaning.set()
            await release.wait()
            events.append("attempt finished")
        raise AssertionError("unreachable")

    # Observe run-level resource release independently of the provider attempt's finally block.
    class Model(ScriptedModel):
        async def _cleanup_on_run_end(self, owner: object) -> None:
            events.append("model closed")
            cleaning.set()

    guardrails: list[InputGuardrail[Any]] = []
    if stop == "parallel_timeout":
        guardrails.append(InputGuardrail(guardrail_function=_pending_guardrail))
    elif expire is None:
        guardrails.append(InputGuardrail(guardrail_function=reject))
    worker = SandboxAgent(
        name="worker",
        model=Model([ModelStep.respond(respond)]),
        model_settings=ModelSettings(timeout=123 if expire is not None else None),
        input_guardrails=guardrails,
    )
    client = _FakeClient(_FakeSession(Manifest()))

    async def delegate(context: RunContextWrapper[Any]) -> None:
        await Runner.run(worker, "go", run_config=_sandbox_run_config(client))
        events.append("continued")

    transfer = handoff(Agent(name="target", model=ScriptedModel([])), on_handoff=delegate)
    agent = (
        Agent(
            name="outer",
            model=ScriptedModel([[function_call(transfer.tool_name, {}, call_id="transfer")]]),
            handoffs=[transfer],
        )
        if stop.startswith("handoff")
        else Agent(
            name="worker",
            model=worker.model,
            model_settings=worker.model_settings,
            input_guardrails=guardrails,
        )
    )
    task = asyncio.create_task(_run_with_cancellation(lambda: Runner.run(agent, "go")))
    try:
        if expire is not None:
            await asyncio.wait_for(entered.wait(), 3)
            if stop == "handoff_timeout":
                # Interrupt the independent runner during its deadline's first cleanup yield.
                task.cancel()
                expire()
            else:
                expire()
                task.cancel()
        elif stop != "tripwire_transition":
            # Guardrail rejection has already cancelled the provider once.
            await asyncio.wait_for(cleaning.wait(), 3)
            task.cancel()
        await asyncio.wait_for(cleaning.wait(), 3)
        await asyncio.sleep(0)
        assert not task.done()
        assert events == []
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
    assert events == ["attempt finished", "model closed"]
    if stop.startswith("handoff"):
        assert client.inner_session.stop_calls == client.delete_calls == 1
        assert client.inner_session.close_dependency_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stage", ["retry", "function", "timed_function", "failure", "late_failure"]
)
async def test_handoff_stop_prevents_independent_dispatch(
    stage: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    effects: list[str] = []
    client = _BlockingClient(_FakeSession(Manifest()))
    failed = asyncio.Event()
    release_failure = asyncio.Event()

    async def fail(call: ModelCall) -> ModelStep:
        raise RuntimeError("retry")

    async def retry(context: Any) -> RetryDecision:
        # The retry is queued before the outer stop and starts one event loop turn later.
        task.cancel()
        return RetryDecision(retry=True, delay=0)

    def recover(context: Any, error: Exception) -> str:
        effects.append("recovered")
        return "unexpected"

    @tool(timeout=123 if stage == "timed_function" else None, failure_error_function=recover)
    async def write() -> str:
        if stage.endswith("failure") and not task.done():
            task.cancel()
            if stage == "late_failure":
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    failed.set()
                    await release_failure.wait()
            else:
                await asyncio.sleep(0)
            raise ValueError("failed")
        effects.append("write")
        return "done"

    # The last public hook runs before the SDK queues the invocation.
    invoke = _FunctionToolBatchExecutor._invoke_tool_and_run_post_invoke

    async def pause_entry(batch: _FunctionToolBatchExecutor, **kwargs: Any) -> Any:
        if stage in ("function", "timed_function") and not task.done():
            task.cancel()
            if stage == "function":
                await asyncio.sleep(0)
        return await invoke(batch, **kwargs)

    monkeypatch.setattr(_FunctionToolBatchExecutor, "_invoke_tool_and_run_post_invoke", pause_entry)
    call = function_call("write", {}, call_id="write")
    model = ScriptedModel(
        [ModelStep.respond(fail) if stage == "retry" else [call], [assistant_message("ok")]]
    )
    worker = SandboxAgent(
        name="worker",
        tools=[write],
        model=model,
        model_settings=ModelSettings(
            timeout=123, retry=ModelRetrySettings(max_retries=1, policy=retry)
        )
        if stage == "retry"
        else ModelSettings(),
    )

    async def delegate(context: RunContextWrapper[Any]) -> None:
        await Runner.run(worker, "go", run_config=_sandbox_run_config(client))
        effects.append("continued")

    transfer = handoff(Agent(name="target", model=ScriptedModel([])), on_handoff=delegate)
    parent = Agent(
        name="outer",
        model=ScriptedModel([[function_call(transfer.tool_name, {}, call_id="transfer")]]),
        handoffs=[transfer],
    )
    task = asyncio.create_task(_run_with_cancellation(lambda: Runner.run(parent, "go")))
    try:
        if stage == "late_failure":
            await asyncio.wait_for(failed.wait(), 3)
            await assert_still_waiting(task)
            assert not client.deleting.is_set()
    finally:
        release_failure.set()
        client.release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
    assert len(model.calls) == 1
    assert effects == []
    assert client.inner_session.stop_calls == client.delete_calls == 1
    assert client.inner_session.close_dependency_calls == 1

    worker.model = ScriptedModel(
        [[function_call("write", {}, call_id="next")], [assistant_message("ok")]]
    )
    result = await Runner.run(worker, "again", run_config=_sandbox_run_config(client))
    assert result.final_output == "ok"
    assert effects == ["write"]


@pytest.mark.asyncio
async def test_guardrail_stop_reaches_queued_timed_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    from agents.run_internal.run_cancellation import _cancel_and_drain_turn_tasks

    deciding = asyncio.Event()
    resume = asyncio.Event()
    closed = asyncio.Event()

    async def policy(context: Any) -> RetryDecision:
        deciding.set()
        await resume.wait()
        return RetryDecision(retry=True, delay=0)

    async def reject(*args: Any) -> GuardrailFunctionOutput:
        await deciding.wait()
        raise ValueError("guardrail failed")

    # Queue the timed provider attempt just before the guardrail stops its coordinator.
    async def select(*tasks: asyncio.Task[Any]) -> None:
        resume.set()
        await asyncio.sleep(0)
        await _cancel_and_drain_turn_tasks(*tasks)

    # Observe run-level model release after the failed guardrail.
    class Model(ScriptedModel):
        async def _cleanup_on_run_end(self, owner: object) -> None:
            closed.set()

    monkeypatch.setattr("agents.run._cancel_and_drain_turn_tasks", select)
    model = Model([ModelStep.raise_error(RuntimeError("retry")), [assistant_message("unexpected")]])
    agent = Agent(
        name="worker",
        model=model,
        input_guardrails=[InputGuardrail(guardrail_function=reject)],
        model_settings=ModelSettings(
            timeout=123, retry=ModelRetrySettings(max_retries=1, policy=policy)
        ),
    )
    with pytest.raises(ValueError, match="guardrail failed"):
        await asyncio.wait_for(_run_with_cancellation(lambda: Runner.run(agent, "go")), 3)
    assert closed.is_set()
    assert len(model.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["agent", "model", "active"])
async def test_stop_before_queued_start_hooks(stage: str) -> None:
    events: list[str] = []

    class GlobalHooks(RunHooks[Any]):
        async def on_agent_start(self, *args: Any, **kwargs: Any) -> None:
            events.append("global_agent")

        async def on_llm_start(self, *args: Any, **kwargs: Any) -> None:
            events.append("global_model")

    class LocalHooks(AgentHooks[Any]):
        async def on_start(self, *args: Any, **kwargs: Any) -> None:
            events.append("local_agent")

        async def on_llm_start(self, *args: Any, **kwargs: Any) -> None:
            events.append("local_model")

    async def validate(*args: Any) -> GuardrailFunctionOutput:
        events.append("guardrail")
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    def filter_input(data: Any) -> Any:
        events.append("filter")
        if stage == "model":
            task.cancel()
        return data.model_data

    model = ScriptedModel([[assistant_message("done")]])
    agent = Agent(
        name="worker",
        model=model,
        hooks=LocalHooks(),
        input_guardrails=[InputGuardrail(guardrail_function=validate)] if stage == "agent" else [],
    )

    async def run() -> str:
        if stage == "agent":
            # Queue the stop behind the first turn and ahead of its start callbacks.
            asyncio.get_running_loop().call_soon(task.cancel)
        config = RunConfig(call_model_input_filter=filter_input)
        return (await Runner.run(agent, "go", hooks=GlobalHooks(), run_config=config)).final_output

    task = asyncio.create_task(_run_with_cancellation(run))
    if stage == "active":
        assert await asyncio.wait_for(task, 3) == "done"
    else:
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
    expected = [] if stage == "agent" else ["global_agent", "local_agent", "filter"]
    if stage == "active":
        expected.extend(["global_model", "local_model"])
    assert events == expected
    assert len(model.calls) == (1 if stage == "active" else 0)


@pytest.mark.asyncio
async def test_stop_before_queued_output_guardrail(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.testing_processor import SPAN_PROCESSOR_TESTING

    validated: list[str] = []

    async def validate(ctx: Any, agent: Any, output: str) -> GuardrailFunctionOutput:
        validated.append(output)
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    model = ScriptedModel([[assistant_message("first")], [assistant_message("second")]])
    agent = Agent(
        name="worker", model=model, output_guardrails=[OutputGuardrail(guardrail_function=validate)]
    )
    record_end = SPAN_PROCESSOR_TESTING.on_span_end

    def end_span(span: Any) -> None:
        record_end(span)
        if span.span_data.type == "turn":
            # The validator is queued before the runner yields to the cancelled wrapper.
            task.cancel()

    with monkeypatch.context() as patch:
        patch.setattr(SPAN_PROCESSOR_TESTING, "on_span_end", end_span)
        task = asyncio.create_task(_run_with_cancellation(lambda: Runner.run(agent, "go")))
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
    assert len(model.calls) == 1
    assert validated == []

    result = await _run_with_cancellation(lambda: Runner.run(agent, "again"))
    assert result.final_output == "second"
    assert validated == ["second"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stop_after", ["start", "enabled", "create", "instructions", "handoff", None]
)
async def test_stop_during_turn_preparation(stop_after: str | None) -> None:
    events: list[str] = []

    def record(stage: str) -> None:
        events.append(stage)
        if stop_after == stage:
            # Let the current callback settle and queue the stop ahead of the next stage.
            loop = asyncio.get_running_loop()
            loop.call_soon(loop.call_soon, task.cancel)

    class Hooks(RunHooks[Any]):
        async def on_agent_start(self, *args: Any, **kwargs: Any) -> None:
            record("start")

    def enabled(*args: Any) -> bool:
        # Response processing can independently refresh the tool inventory.
        if not model.calls:
            record("enabled")
        return True

    @tool(is_enabled=enabled)
    async def echo() -> str:
        return "ok"

    def create(*, run_context: Any) -> FakeComputer:
        record("create")
        return FakeComputer()

    async def dispose(*, run_context: Any, computer: FakeComputer) -> None:
        events.append("dispose")

    def instructions(context: Any, agent: Any) -> str:
        record("instructions")
        return "Answer briefly."

    def can_transfer(*args: Any) -> bool:
        record("handoff")
        return True

    def filter_input(data: Any) -> Any:
        record("filter")
        return data.model_data

    class CatalogAgent(Agent[Any]):
        async def get_all_tools(self, run_context: RunContextWrapper[Any]) -> list[Tool]:
            record("catalog")
            return await super().get_all_tools(run_context)

    model = ScriptedModel([[assistant_message("done")]])
    agent = CatalogAgent(
        name="worker",
        model=model,
        instructions=instructions,
        tools=[echo, ComputerTool(computer=ComputerProvider(create=create, dispose=dispose))],
        handoffs=[handoff(Agent(name="target", model=model), is_enabled=can_transfer)],
    )
    config = RunConfig(call_model_input_filter=filter_input)
    task = asyncio.create_task(
        _run_with_cancellation(lambda: Runner.run(agent, "go", hooks=Hooks(), run_config=config))
    )
    expected = ["start", "catalog", "enabled", "create", "instructions", "handoff", "filter"]
    if stop_after is None:
        assert (await asyncio.wait_for(task, 3)).final_output == "done"
    else:
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
        expected = expected[: expected.index(stop_after) + 1]
    if "create" in expected:
        expected.append("dispose")
    assert events == expected
    assert len(model.calls) == (1 if stop_after is None else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["create", "start", "failed_start"])
async def test_stop_during_independent_sandbox_acquisition(stage: str) -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    bound: list[BaseSandboxSession] = []

    async def pause() -> None:
        entered.set()
        await release.wait()

    # Return the acquired resource before the outer waiter can interrupt the hook.
    class Client(_FakeClient):
        async def create(self, **kwargs: Any) -> SandboxSession:
            if stage == "create":
                await pause()
            return await super().create(**kwargs)

    class Session(_FakeSession):
        async def start(self) -> None:
            if stage == "start":
                await pause()
            elif stage == "failed_start":
                raise ValueError("failed startup")
            await super().start()

    class RecordingCapability(Capability):
        def bind(self, session: BaseSandboxSession) -> None:
            bound.append(session)
            super().bind(session)

    model = ScriptedModel([[assistant_message("done")]])
    worker = SandboxAgent(
        name="worker", model=model, capabilities=[RecordingCapability(type="record")]
    )
    session = Session(Manifest())
    client = Client(session)
    if stage == "failed_start":
        client.session.register_pre_stop_hook(pause)

    class Hooks(RunHooks[Any]):
        async def on_agent_start(self, *args: Any, **kwargs: Any) -> None:
            await Runner.run(worker, "go", run_config=_sandbox_run_config(client))

    agent = Agent(name="parent", model=model)
    task = asyncio.create_task(
        _run_with_cancellation(lambda: Runner.run(agent, "go", hooks=Hooks()))
    )
    try:
        await asyncio.wait_for(entered.wait(), 3)
    finally:
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
    assert not bound and not model.calls
    assert session.start_calls == session.stop_calls == int(stage == "start")
    assert session.shutdown_calls == session.close_dependency_calls == client.delete_calls == 1
    other = _FakeClient(_FakeSession(Manifest()))
    assert (
        await Runner.run(worker, "again", run_config=_sandbox_run_config(other))
    ).final_output == "done"
    assert bound == [other.session]
    assert other.inner_session.stop_calls == other.delete_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_after", ["base", "first"])
async def test_stop_during_sandbox_prompt_composition(stop_after: str) -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    calls: list[str] = []

    async def fragment(name: str) -> str:
        calls.append(name)
        if name == stop_after:
            entered.set()
            await release.wait()
        return name

    class PromptCapability(Capability):
        async def instructions(self, manifest: Manifest) -> str:
            return await fragment(self.type)

    model = ScriptedModel([[assistant_message("done")]])
    agent = SandboxAgent(
        name="worker",
        model=model,
        base_instructions=lambda ctx, agent: fragment("base"),
        instructions=lambda ctx, agent: fragment("agent"),
        capabilities=[PromptCapability(type=name) for name in ("first", "last")],
    )
    client = _FakeClient(_FakeSession(Manifest()))
    task = asyncio.create_task(
        _run_with_cancellation(
            lambda: Runner.run(agent, "go", run_config=_sandbox_run_config(client))
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), 3)
    finally:
        # Make the prompt runnable just after the outer waiter selects the stop.
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
    expected = ["base", "agent", "first", "last"]
    assert calls == expected[: expected.index(stop_after) + 1]
    assert not model.calls
    assert client.delete_calls == 1

    calls.clear()
    other = _FakeClient(_FakeSession(Manifest()))
    result = await _run_with_cancellation(
        lambda: Runner.run(agent, "again", run_config=_sandbox_run_config(other))
    )
    assert result.final_output == "done"
    assert calls == expected
    assert len(model.calls) == other.delete_calls == 1


class _ParallelInputRejection:
    """Resume an in-flight callback after a veto while a second input check is still closing."""

    def __init__(self) -> None:
        self.ready = asyncio.Event()
        self.closing = asyncio.Event()
        self.returned = asyncio.Event()

    async def wait(self) -> None:
        self.ready.set()
        await self.closing.wait()
        self.returned.set()

    async def run(
        self,
        agent: Agent[Any],
        *,
        error_handlers: RunErrorHandlers[Any] | None = None,
        before_release: asyncio.Event | None = None,
    ) -> None:
        checking, release, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def reject(*args: Any) -> GuardrailFunctionOutput:
            await checking.wait()
            await self.ready.wait()
            return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

        async def check(*args: Any) -> GuardrailFunctionOutput:
            checking.set()
            try:
                await release.wait()
            finally:
                self.closing.set()
                await release.wait()
                closed.set()
            return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

        veto = InputGuardrail(guardrail_function=reject)
        agent.input_guardrails = [veto, InputGuardrail(guardrail_function=check)]
        task = asyncio.create_task(
            _run_with_cancellation(lambda: Runner.run(agent, "go", error_handlers=error_handlers))
        )
        try:
            await asyncio.wait_for(self.returned.wait(), 3)
            if before_release is not None:
                await asyncio.wait_for(before_release.wait(), 3)
            assert not task.done()
        finally:
            release.set()
            await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3)
        with pytest.raises(InputGuardrailTripwireTriggered) as caught:
            await task
        assert caught.value.guardrail_result.guardrail is veto
        assert closed.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("callback", ["handoff", "custom", "nested_check"])
async def test_rejected_input_reaches_an_active_callback_run(callback: str) -> None:
    from openai.types.responses import ResponseCustomToolCall

    from agents import CustomTool

    rejection = _ParallelInputRejection()
    finished = asyncio.Event()
    effects: list[str] = []
    clients: list[_FakeClient] = []

    @tool
    async def pay() -> str:
        effects.append("paid")
        return "receipt"

    async def answer(call: ModelCall) -> ModelStep:
        await rejection.wait()
        return ModelStep(output=[function_call("pay", {}, call_id="rejected")])

    child = SandboxAgent(
        name="worker",
        tools=[pay],
        tool_use_behavior="stop_on_first_tool",
        model=ScriptedModel(
            [ModelStep.respond(answer), [function_call("pay", {}, call_id="live")]]
        ),
    )

    async def invoke() -> str:
        client = _FakeClient(_FakeSession(Manifest()))
        clients.append(client)
        try:
            result = await Runner.run(child, "go", run_config=_sandbox_run_config(client))
            return str(result.final_output)
        finally:
            finished.set()

    if callback != "custom":

        async def transfer(context: RunContextWrapper[Any]) -> None:
            if callback == "handoff":
                await invoke()
                return

            async def check(*args: Any) -> GuardrailFunctionOutput:
                verdict = await invoke()
                return GuardrailFunctionOutput(output_info=verdict, tripwire_triggered=False)

            worker = Agent(
                name="middle",
                model=ScriptedModel([[assistant_message("checked")]]),
                input_guardrails=[InputGuardrail(guardrail_function=check, run_in_parallel=False)],
            )
            await Runner.run(worker, "check")

        target = Agent(name="target", model=ScriptedModel([[assistant_message("ok")]]))
        route = handoff(target, on_handoff=transfer)
        agent = Agent(
            name="parent",
            handoffs=[route],
            model=ScriptedModel(
                [[function_call(route.tool_name, {}, call_id=c)] for c in ("a", "b")]
            ),
        )
    else:
        native = CustomTool(
            name="book", description="Book", on_invoke_tool=lambda ctx, text: invoke()
        )
        calls = [
            ResponseCustomToolCall(name="book", input="go", type="custom_tool_call", call_id=c)
            for c in ("a", "b")
        ]
        agent = Agent(
            name="parent",
            tools=[native],
            model=ScriptedModel([[calls[0]], [calls[1]], [assistant_message("ok")]]),
        )

    await rejection.run(agent, before_release=finished)
    assert effects == []
    assert len(clients) == 1
    assert clients[0].delete_calls == clients[0].inner_session.stop_calls == 1

    agent.input_guardrails.clear()
    result = await _run_with_cancellation(lambda: Runner.run(agent, "retry"))
    assert result.final_output == "ok"
    assert effects == ["paid"]
    assert len(clients) == 2
    assert clients[1].delete_calls == clients[1].inner_session.stop_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("queued", [False, True])
async def test_rejected_input_prevents_handoff_recovery(queued: bool) -> None:
    rejection = _ParallelInputRejection()
    effects: list[str] = []

    async def transfer(context: RunContextWrapper[Any]) -> None:
        effects.append("transfer")
        if not queued:
            await rejection.wait()
        raise ValueError("offline")

    def recover(context: Any, error: Exception) -> str:
        effects.append("recover")
        raise UserError("unexpected recovery")

    target = Agent(name="target", model=ScriptedModel([]))
    route = handoff(target, on_handoff=transfer, failure_error_function=recover)
    if queued:
        # A capacity wrapper can resume before the SDK's own handoff callback has started.
        invoke = route.on_invoke_handoff

        async def wait_for_capacity(context: RunContextWrapper[Any], args: str) -> Agent[Any]:
            await rejection.wait()
            return await invoke(context, args)

        route.on_invoke_handoff = wait_for_capacity

    agent = Agent(
        name="worker",
        model=ScriptedModel([[function_call(route.tool_name, {}, call_id="transfer")]]),
        handoffs=[route],
    )
    await rejection.run(agent)
    assert effects == ([] if queued else ["transfer"])


@pytest.mark.asyncio
async def test_rejected_input_survives_invalid_output_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agents import _debug

    monkeypatch.setattr(_debug, "DONT_LOG_MODEL_DATA", True)
    rejection = _ParallelInputRejection()
    effects: list[str] = []

    class Answer(BaseModel):
        value: str

        @field_validator("value")
        @classmethod
        def validate_value(cls, value: str) -> str:
            effects.append("validate")
            return value

    async def recover(data: Any) -> dict[str, Any]:
        effects.append("recover")
        await rejection.wait()
        return {"final_output": {"value": "cache"}}

    agent = Agent(
        name="worker", model=ScriptedModel([[assistant_message("invalid")]]), output_type=Answer
    )
    await rejection.run(agent, error_handlers={"invalid_final_output": recover})
    assert effects == ["recover"]


@pytest.mark.asyncio
async def test_independent_rejection_inside_recovery_remains_a_handler_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agents import _debug

    monkeypatch.setattr(_debug, "DONT_LOG_MODEL_DATA", True)
    checks: list[str] = []

    async def reject(*args: Any) -> GuardrailFunctionOutput:
        checks.append("judge")
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    judge = Agent(
        name="judge",
        model=ScriptedModel([]),
        input_guardrails=[InputGuardrail(guardrail_function=reject, run_in_parallel=False)],
    )

    async def recover(data: Any) -> Any:
        return (await Runner.run(judge, "check")).final_output

    agent = Agent(
        name="worker", model=ScriptedModel([[assistant_message("invalid")]]), output_type=int
    )
    with pytest.raises(UserError, match="Error details are redacted"):
        await _run_with_cancellation(
            lambda: Runner.run(agent, "go", error_handlers={"invalid_final_output": recover})
        )
    assert checks == ["judge"]


@pytest.mark.asyncio
@pytest.mark.parametrize("during_policy", [False, True])
async def test_rejected_input_prevents_model_recovery_during_guardrail_cleanup(
    during_policy: bool,
) -> None:
    rejection = _ParallelInputRejection()
    decisions: list[str] = []

    async def fail(call: ModelCall) -> ModelStep:
        if not during_policy:
            await rejection.wait()
        raise ValueError("offline")

    # Observe provider consultation separately from invocation of the application policy.
    class Model(ScriptedModel):
        def get_retry_advice(self, request: ModelRetryAdviceRequest) -> None:
            decisions.append("provider")

    async def policy(context: Any) -> RetryDecision:
        decisions.append("policy")
        await rejection.wait()
        return RetryDecision(retry=True, delay=0)

    def charge(context: Any) -> bool:
        decisions.append("charge")
        raise RuntimeError("unexpected recovery")

    model = Model([ModelStep.respond(fail)])
    agent = Agent(
        name="worker",
        model=model,
        model_settings=ModelSettings(
            retry=ModelRetrySettings(max_retries=1, policy=retry_policies.all(policy, charge))
        ),
    )
    await rejection.run(agent)
    assert len(model.calls) == 1
    assert decisions == (["provider", "policy"] if during_policy else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["failure", "policy", "timed", "composed"])
async def test_scoped_cancel_prevents_queued_model_retry(stage: str) -> None:
    ready = asyncio.Event()
    decisions: list[str] = []
    resume = asyncio.Event()

    async def fail(call: ModelCall) -> ModelStep:
        if stage == "failure":
            ready.set()
            await resume.wait()
        raise RuntimeError("retry")

    async def policy(context: Any) -> RetryDecision:
        decisions.append("policy")
        ready.set()
        await resume.wait()
        return RetryDecision(retry=True, delay=0)

    def charge(context: Any) -> bool:
        decisions.append("charge")
        return True

    model = ScriptedModel([ModelStep.respond(fail), [assistant_message("ok")]])
    agent = Agent(
        name="worker",
        model=model,
        input_guardrails=[InputGuardrail(guardrail_function=_pending_guardrail)],
        model_settings=ModelSettings(
            timeout=123 if stage == "timed" else None,
            retry=ModelRetrySettings(
                max_retries=1,
                policy=retry_policies.any(retry_policies.all(policy, charge), charge)
                if stage == "composed"
                else policy,
            ),
        ),
    )
    task = asyncio.create_task(_run_with_cancellation(lambda: Runner.run(agent, "go")))
    try:
        await asyncio.wait_for(ready.wait(), 3)
        if stage != "timed":
            task.cancel()
            resume.set()
        else:
            # Queue the timed attempt before the owner stops but let it enter afterwards.
            resume.set()
            task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert decisions == ([] if stage == "failure" else ["policy"])
    assert len(model.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("deadline", [False, True])
async def test_parent_stop_prevents_ready_function_recovery(
    deadline: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    expire = control_deadline(monkeypatch)
    client = _BlockingClient(_FakeSession(Manifest()))
    child = SandboxAgent(name="worker", model=ScriptedModel([[assistant_message("done")]]))
    ready = asyncio.Event()
    release = asyncio.Event()
    effects: list[str] = []

    def recover(context: Any, error: Exception) -> str:
        effects.append("recovered")
        return "unexpected"

    @tool(
        timeout=123 if deadline else None,
        timeout_error_function=recover if deadline else None,
        failure_error_function=recover,
    )
    async def check() -> str:
        if deadline:
            await Runner.run(child, "go", run_config=_sandbox_run_config(client))
            effects.append("continued")
        else:
            ready.set()
            await release.wait()
        raise ValueError("tool failed")

    parent = Agent(
        name="parent",
        tools=[check],
        model=ScriptedModel([[function_call("check", {}, call_id="check")]]),
    )
    task = asyncio.create_task(_run_with_cancellation(lambda: Runner.run(parent, "go")))
    try:
        await asyncio.wait_for((client.deleting if deadline else ready).wait(), 3)
        if deadline:
            expire()
            # Let the timer select the timeout while deletion is still pending.
            await asyncio.sleep(0)
        task.cancel()
        client.release.set()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
    finally:
        client.release.set()
        release.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert effects == []
    if deadline:
        assert client.deleted and client.delete_calls == 1
        assert client.inner_session.stop_calls == client.inner_session.close_dependency_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("later", [False, True], ids=["first", "later"])
@pytest.mark.parametrize("stop", ["deadline", "parent", "sibling"])
async def test_handoff_keeps_application_saves_and_stops_delegated_saves(
    later: bool, stop: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    expire = control_deadline(monkeypatch)
    started = asyncio.Event()
    effects: list[str] = []

    # Observe the actual snapshot boundary separately from process drain and deletion.
    class Session(_FakeSession):
        async def stop(self) -> None:
            await BaseSandboxSession.stop(self)

        async def _persist_snapshot(self) -> None:
            effects.append("parent" if self is parent_client.inner_session else "child")

    child_client = _FakeClient(Session(Manifest()))
    parent_client = _FakeClient(Session(Manifest()))

    async def respond(call: ModelCall) -> ModelStep:
        started.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    def recover(ctx: Any, error: Exception) -> str:
        assert isinstance(error, ToolTimeoutError)
        assert child_client.delete_calls == child_client.inner_session.close_dependency_calls == 1
        effects.append("timeout")
        return "expired"

    @tool(failure_error_function=None)
    async def fail() -> str:
        await started.wait()
        raise RuntimeError("sibling failed")

    child = SandboxAgent(name="child", model=ScriptedModel([ModelStep.respond(respond)]))
    delegated = child.as_tool("ask", "Ask", run_config=_sandbox_run_config(child_client))
    calls = [function_call("ask", {"input": "go"}, call_id="ask")]
    if stop == "deadline":
        delegated.timeout_seconds = 123
        delegated.timeout_error_function = recover
    if stop == "sibling":
        calls.append(function_call("fail", {}, call_id="fail"))
    parent = SandboxAgent(
        name="parent",
        tools=[delegated, fail],
        model=ScriptedModel([calls, [assistant_message("done")]]),
    )

    async def delegate(ctx: RunContextWrapper[Any]) -> None:
        await Runner.run(parent, "go", run_config=_sandbox_run_config(parent_client))

    @tool
    async def prepare() -> str:
        return "ready"

    target = Agent(name="target", model=ScriptedModel([[assistant_message("ok")]]))
    transfer = handoff(target, on_handoff=delegate)
    turns = [[function_call("prepare", {}, call_id="prepare")]] if later else []
    turns.append([function_call(transfer.tool_name, {}, call_id="transfer")])
    outer = Agent(name="outer", tools=[prepare], handoffs=[transfer], model=ScriptedModel(turns))
    task = asyncio.create_task(_run_with_cancellation(lambda: Runner.run(outer, "go")))
    try:
        await asyncio.wait_for(started.wait(), 3)
        if stop == "deadline":
            expire()
            assert (await asyncio.wait_for(task, 3)).final_output == "ok"
        elif stop == "parent":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 3)
        else:
            with pytest.raises(UserError, match="sibling failed"):
                await asyncio.wait_for(task, 3)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert effects == (["timeout", "parent"] if stop == "deadline" else ["parent"])
    for client in (parent_client, child_client):
        assert client.delete_calls == client.inner_session.close_dependency_calls == 1


@pytest.mark.asyncio
async def test_rejected_input_does_not_block_returning_the_workspace_lease() -> None:
    from agents.mcp import MCPUtil
    from tests.mcp.helpers import FakeMCPServer
    from tests.mcp.model_compat import Tool as MCPTool

    started = asyncio.Event()
    leases = FakeMCPServer()

    class Client(_FakeClient):
        async def delete(self, session: SandboxSession) -> SandboxSession:
            await MCPUtil.invoke_mcp_tool(
                leases,
                MCPTool(name="release", inputSchema={}),
                RunContextWrapper(context=None),
                "{}",
            )
            return await super().delete(session)

    async def hold(call: ModelCall) -> ModelStep:
        started.set()
        await asyncio.Event().wait()
        raise AssertionError("The rejected request cannot finish.")

    async def reject(*args: Any) -> GuardrailFunctionOutput:
        await started.wait()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    client = Client(_FakeSession(Manifest()))
    worker = SandboxAgent(
        name="worker",
        model=ScriptedModel([ModelStep.respond(hold)]),
        input_guardrails=[InputGuardrail(guardrail_function=reject)],
    )
    with pytest.raises(InputGuardrailTripwireTriggered):
        await asyncio.wait_for(
            _run_with_cancellation(
                lambda: Runner.run(worker, "go", run_config=_sandbox_run_config(client))
            ),
            3,
        )
    assert leases.tool_calls == ["release"]
    assert client.delete_calls == client.inner_session.close_dependency_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("via_http", [False, True])
async def test_mcp_deadline_then_sibling_failure_waits_for_deletion(
    monkeypatch: pytest.MonkeyPatch, via_http: bool
) -> None:
    from mcp.types import CallToolResult

    from agents.mcp import MCPUtil
    from tests.mcp.helpers import FakeMCPServer
    from tests.mcp.model_compat import Tool as MCPTool
    from tests.mcp.test_client_session_retries import DummyStreamableHttpServer

    expire = control_deadline(monkeypatch)
    started = asyncio.Event()
    leases = FakeMCPServer()
    failed = asyncio.Event()

    class Client(_BlockingClient):
        async def delete(self, session: SandboxSession) -> SandboxSession:
            result = await super().delete(session)
            await MCPUtil.invoke_mcp_tool(
                leases,
                MCPTool(name="release", inputSchema={}),
                RunContextWrapper(context=None),
                "{}",
            )
            return result

    client = Client(_FakeSession(Manifest()))

    async def wait(call: ModelCall) -> ModelStep:
        started.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    worker = SandboxAgent(name="worker", model=ScriptedModel([ModelStep.respond(wait)]))

    class Server(FakeMCPServer):
        async def call_tool(self, *args: Any, **kwargs: Any) -> CallToolResult:
            await Runner.run(worker, "go", run_config=_sandbox_run_config(client))
            return CallToolResult(content=[])

    server = Server()
    invoke = MCPUtil.to_function_tool(
        MCPTool(name="work", inputSchema={}),
        DummyStreamableHttpServer(server, server) if via_http else server,
        False,
    )
    invoke.timeout_seconds = 123

    @tool(failure_error_function=None)
    async def fail() -> str:
        await started.wait()
        expire()
        await client.deleting.wait()
        failed.set()
        raise ValueError("sibling failure")

    parent_client = _FakeClient(_FakeSession(Manifest()))
    agent = SandboxAgent(
        name="parent",
        tools=[invoke, fail],
        model=ScriptedModel([[function_call(t.name, {}, call_id=t.name) for t in (invoke, fail)]]),
    )

    config = _sandbox_run_config(parent_client)
    task = asyncio.create_task(
        _run_with_cancellation(lambda: Runner.run(agent, "go", run_config=config))
    )
    try:
        await asyncio.wait_for(failed.wait(), 3)
        await assert_still_waiting(task)
        assert parent_client.delete_calls == 0
    finally:
        client.release.set()
        with pytest.raises(UserError, match="sibling failure"):
            await asyncio.wait_for(task, 3)
    assert parent_client.delete_calls == 1
    assert leases.tool_calls == ["release"]
    assert client.deleted
    assert client.delete_calls == client.inner_session.close_dependency_calls == 1


@pytest.mark.asyncio
async def test_mcp_metadata_before_tool_returns_still_receives_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agents.mcp import MCPUtil
    from tests.mcp.helpers import FakeMCPServer

    expire = control_deadline(monkeypatch)
    release = asyncio.Event()

    async def metadata(context: Any) -> None:
        expire()
        await release.wait()

    server = FakeMCPServer(custom_data_extractor=metadata)
    server.add_tool("read", {"type": "object", "properties": {}})
    (definition,) = await server.list_tools()
    read = MCPUtil.to_function_tool(definition, server, False)
    read.timeout_seconds = 123
    read.timeout_behavior = "raise_exception"
    worker = Agent(
        name="reader",
        model=ScriptedModel([[function_call("read", {}, call_id="r")]]),
        tools=[read],
        tool_use_behavior="stop_on_first_tool",
    )
    task = asyncio.create_task(_run_with_cancellation(lambda: Runner.run(worker, "go")))
    try:
        with pytest.raises(ToolTimeoutError):
            await asyncio.wait_for(asyncio.shield(task), 3)
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3)


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["timed_tool", "judge"])
async def test_lease_return_after_nested_run_survives_another_stop(
    monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    from agents.run_internal.tool_execution import _FunctionToolBatchExecutor

    started, closing, selected, release = (asyncio.Event() for _ in range(4))
    events: list[str] = []
    expire = control_deadline(monkeypatch)
    select = _FunctionToolBatchExecutor._stop_pending_tools

    def observe(batch: _FunctionToolBatchExecutor, *, sibling_failure: bool) -> Any:
        pending = select(batch, sibling_failure=sibling_failure)
        if sibling_failure:
            selected.set()
        return pending

    monkeypatch.setattr(_FunctionToolBatchExecutor, "_stop_pending_tools", observe)

    class Client(_FakeClient):
        async def delete(self, session: SandboxSession) -> SandboxSession:
            result = await super().delete(session)
            events.append("child deleted" if self is child_client else "parent deleted")
            return result

    child_client = Client(_FakeSession(Manifest()))
    parent_client = Client(_FakeSession(Manifest()))

    async def hold(call: ModelCall) -> ModelStep:
        started.set()
        await release.wait()
        raise AssertionError("The stop must stop this call.")

    child = SandboxAgent(name="child", model=ScriptedModel([ModelStep.respond(hold)]))

    async def use_lease() -> None:
        try:
            await Runner.run(child, "go", run_config=_sandbox_run_config(child_client))
        finally:
            closing.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                events.append("return interrupted")
                raise
            events.append("lease returned")

    @tool_output_guardrail
    async def check(data: Any) -> ToolGuardrailFunctionOutput:
        await use_lease()
        return ToolGuardrailFunctionOutput.allow()

    timed = stage == "timed_tool"

    @tool(timeout=123 if timed else None, tool_output_guardrails=None if timed else [check])
    async def borrow() -> str:
        if timed:
            await use_lease()
        return "receipt"

    @tool(failure_error_function=None)
    async def fail() -> None:
        await (closing if timed else started).wait()
        raise ValueError("sibling failed")

    calls = [function_call(t.name, {}, call_id=t.name) for t in (borrow, fail)]
    parent = SandboxAgent(name="parent", model=ScriptedModel([calls]), tools=[borrow, fail])

    async def run() -> None:
        try:
            await Runner.run(parent, "go", run_config=_sandbox_run_config(parent_client))
        finally:
            events.append("caller resumed")

    task = asyncio.create_task(_run_with_cancellation(run))
    try:
        await asyncio.wait_for(started.wait(), 3)
        if timed:
            expire()
        await asyncio.wait_for(selected.wait(), 3)
        await asyncio.wait_for(closing.wait(), 3)
        if not timed:
            task.cancel()
        await assert_still_waiting(task)
        assert events == ["child deleted"]
    finally:
        release.set()
        with (
            pytest.raises(UserError, match="sibling failed")
            if timed
            else pytest.raises(asyncio.CancelledError)
        ):
            await asyncio.wait_for(task, 3)
    assert events == ["child deleted", "lease returned", "parent deleted", "caller resumed"]


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_delegated_extractor_checks_for_stop_after_final_notification(cancel: bool) -> None:
    reporting, release = asyncio.Event(), asyncio.Event()
    effects: list[str] = []

    async def notify(payload: AgentToolStreamEvent) -> None:
        if payload["event"].type == "run_item_stream_event":
            reporting.set()
            await release.wait()

    async def extract(result: Any) -> str:
        effects.append(result.final_output)
        return "receipt"

    child = Agent(name="worker", model=ScriptedModel([[assistant_message("done")]]))
    parent = Agent(
        name="parent",
        model=ScriptedModel([[function_call("ask", {"input": "go"}, call_id="ask")]]),
        tools=[child.as_tool("ask", "Ask", on_stream=notify, custom_output_extractor=extract)],
        tool_use_behavior="stop_on_first_tool",
    )
    task = asyncio.create_task(_run_with_cancellation(lambda: Runner.run(parent, "go")))
    try:
        await asyncio.wait_for(reporting.wait(), 3)
        await assert_still_waiting(task)
        if cancel:
            task.cancel()
    finally:
        # Make the last report runnable in the same turn as the caller's stop.
        release.set()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3)
    if cancel:
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        assert (await task).final_output == "receipt"
    assert effects == ([] if cancel else ["done"])


@pytest.mark.asyncio
async def test_stopped_input_builder_cannot_start_delegated_stream() -> None:
    building, caught = asyncio.Event(), asyncio.Event()

    async def build(data: Any) -> str:
        building.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            caught.set()
        return "fallback"

    model = ScriptedModel([[assistant_message("unexpected")]])
    child = Agent(name="child", model=model)
    delegated = child.as_tool("ask", "Ask", input_builder=build, on_stream=lambda event: None)
    parent = Agent(
        name="parent",
        tools=[delegated],
        model=ScriptedModel([[function_call("ask", {"input": "go"}, call_id="ask")]]),
    )
    task = asyncio.create_task(_run_with_cancellation(lambda: Runner.run(parent, "go")))
    try:
        await asyncio.wait_for(building.wait(), 3)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
    assert caught.is_set()
    assert not model.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["input_guardrail", "stream_handler", "timed_model"])
async def test_delegated_stream_joins_callback_run_before_returning(where: str) -> None:
    started, stopped, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    client = _BlockingClient(_FakeSession(Manifest()))

    async def block(call: ModelCall) -> ModelStep:
        if where == "input_guardrail":
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                stopped.set()
                raise
        return ModelStep(output=[assistant_message("done")])

    async def use_workspace() -> None:
        child = SandboxAgent(name="worker", model=ScriptedModel([ModelStep.respond(block)]))
        await Runner.run(child, "work", run_config=_sandbox_run_config(client))

    async def check(*args: Any) -> GuardrailFunctionOutput:
        await use_workspace()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    async def handle(event: Any) -> None:
        if where == "stream_handler":
            await use_workspace()

    async def respond(call: ModelCall) -> ModelStep:
        if where == "timed_model":
            await use_workspace()
        await release.wait()
        return ModelStep(output=[assistant_message("done")])

    worker = Agent(
        name="delegate",
        model=ScriptedModel([ModelStep.respond(respond)]),
        model_settings=ModelSettings(timeout=60 if where == "timed_model" else None),
        input_guardrails=[InputGuardrail(guardrail_function=check)]
        if where == "input_guardrail"
        else [],
    )
    parent = Agent(
        name="parent",
        tools=[worker.as_tool("ask", "Ask", on_stream=handle)],
        model=ScriptedModel([[function_call("ask", {"input": "go"}, call_id="ask")]]),
    )
    task = asyncio.create_task(_run_with_cancellation(lambda: Runner.run(parent, "go")))
    try:
        await asyncio.wait_for(
            (started if where == "input_guardrail" else client.deleting).wait(), 3
        )
        task.cancel()
        if where == "input_guardrail":
            await asyncio.wait_for(stopped.wait(), 3)
        await asyncio.wait_for(client.deleting.wait(), 3)
        await assert_still_waiting(task)
    finally:
        release.set()
        client.release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
    assert client.deleted
    assert client.delete_calls == client.inner_session.close_dependency_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stage",
    ["model", "delete", "approval", "function", "stream_model", "stream_delete", "stream_approval"],
)
async def test_timeout_waits_for_cleanup_and_preserves_sibling(
    stage: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    expire = control_deadline(monkeypatch)
    during_model = stage in ("model", "stream_model")
    started = asyncio.Event()
    deadline_fired = asyncio.Event()
    recovered = asyncio.Event()
    slow = _BlockingClient(_FakeSession(Manifest()))
    other = _FakeClient(_FakeSession(Manifest()))
    events: list[str] = []

    @tool(needs_approval=True)
    async def reserve() -> str:
        raise AssertionError("Approval required")

    async def extract(result: Any) -> str:
        events.append("extract")
        return "unexpected"

    async def respond(call: ModelCall) -> ModelStep:
        started.set()
        if stage in ("approval", "stream_approval"):
            return ModelStep(output=[function_call("reserve", {}, call_id="approval")])
        if during_model:
            await asyncio.Event().wait()
        return ModelStep(output=[assistant_message("done")])

    async def sibling(call: ModelCall) -> ModelStep:
        await (started if during_model else slow.deleting).wait()
        expire()
        deadline_fired.set()
        await recovered.wait()
        events.append("sibling")
        return ModelStep(output=[assistant_message("healthy")])

    def recover(ctx: Any, error: Exception) -> str:
        assert isinstance(error, ToolTimeoutError)
        assert slow.deleted and slow.inner_session.close_dependency_calls == 1
        events.append("timeout")
        recovered.set()
        return "unavailable"

    child = SandboxAgent(
        name="slow", tools=[reserve], model=ScriptedModel([ModelStep.respond(respond)])
    )
    healthy = SandboxAgent(name="other", model=ScriptedModel([ModelStep.respond(sibling)]))

    @tool(name_override="slow")
    async def validate(input: str) -> str:
        await Runner.run(child, input, run_config=_sandbox_run_config(slow))
        raise AssertionError("The expired function must not resume.")

    timed = (
        validate
        if stage == "function"
        else child.as_tool(
            "slow",
            "Slow",
            run_config=_sandbox_run_config(slow),
            custom_output_extractor=extract,
            on_stream=(lambda event: None) if stage.startswith("stream_") else None,
        )
    )
    timed.timeout_seconds = 123
    timed.timeout_error_function = recover
    parent = Agent(
        name="parent",
        tools=[timed, healthy.as_tool("other", "Other", run_config=_sandbox_run_config(other))],
        model=ScriptedModel(
            [
                [function_call(name, {"input": "go"}, call_id=name) for name in ("slow", "other")],
                [assistant_message("ok")],
            ]
        ),
    )
    task = asyncio.create_task(_run_with_cancellation(lambda: Runner.run(parent, "go")))
    try:
        await asyncio.wait_for(deadline_fired.wait(), 3)
        await asyncio.wait_for(slow.deleting.wait(), 3)
        await assert_still_waiting(task)
        assert not recovered.is_set()
    finally:
        slow.release.set()
    result = await asyncio.wait_for(task, 3)
    assert result.final_output == "ok" and not result.interruptions
    assert events == ["timeout", "sibling"]
    assert slow.inner_session.stop_calls == int(not during_model)
    assert slow.delete_calls == other.inner_session.stop_calls == other.delete_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["model", "save"])
@pytest.mark.parametrize("cancel_parent", [False, True])
async def test_sibling_failure_stops_child_before_late_deadline(
    stage: str, cancel_parent: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered = asyncio.Event()
    expire = control_deadline(monkeypatch)
    interrupted = asyncio.Event()

    async def block() -> None:
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            interrupted.set()
            raise

    class Session(_FakeSession):
        async def stop(self) -> None:
            await super().stop()
            await block()

    async def respond(call: ModelCall) -> ModelStep:
        if stage == "model":
            await block()
        return ModelStep(output=[assistant_message("done")])

    @tool(failure_error_function=None)
    async def fail() -> str:
        await entered.wait()
        raise RuntimeError("sibling failed")

    client = _BlockingClient(Session(Manifest()))
    child = SandboxAgent(name="child", model=ScriptedModel([ModelStep.respond(respond)]))
    delegated = child.as_tool("delegate", "Delegate", run_config=_sandbox_run_config(client))
    delegated.timeout_seconds = 123
    delegated.timeout_behavior = "raise_exception"
    parent = Agent(
        name="parent",
        tools=[delegated, fail],
        model=ScriptedModel(
            [
                [
                    function_call("delegate", {"input": "go"}, call_id="child"),
                    function_call("fail", {}, call_id="fail"),
                ]
            ]
        ),
    )
    task = asyncio.create_task(_run_with_cancellation(lambda: Runner.run(parent, "go")))
    try:
        await asyncio.wait_for(client.deleting.wait(), 3)
        assert interrupted.is_set()
        if cancel_parent:
            task.cancel()
        expire()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        client.release.set()
    if cancel_parent:
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
    else:
        with pytest.raises(UserError, match="sibling failed"):
            await asyncio.wait_for(task, 3)
    assert (
        client.deleted and client.delete_calls == client.inner_session.close_dependency_calls == 1
    )
    assert client.inner_session.stop_calls == int(stage == "save")


@pytest.mark.asyncio
async def test_timed_agent_preserves_local_cancellation_for_formatter() -> None:
    async def extract(result: Any) -> str:
        raise asyncio.CancelledError("extractor stopped")

    async def formatted_reason(scoped: bool) -> str:
        reasons: list[str] = []

        def recover(ctx: Any, error: Exception) -> str:
            reasons.append(str(error))
            return "handled"

        child = Agent(name="child", model=ScriptedModel([[assistant_message("done")]]))
        timed = child.as_tool(
            "ask", "Ask", custom_output_extractor=extract, failure_error_function=recover
        )
        timed.timeout_seconds = 10
        parent = Agent(
            name="parent",
            tools=[timed],
            model=ScriptedModel(
                [[function_call("ask", {"input": "go"}, call_id="ask")], [assistant_message("ok")]]
            ),
        )
        if scoped:
            await _run_with_cancellation(lambda: Runner.run(parent, "go"))
        else:
            await Runner.run(parent, "go")
        (reason,) = reasons
        return reason

    # Python versions differ in how they propagate a task's cancellation message.
    assert await formatted_reason(True) == await formatted_reason(False)


@pytest.mark.asyncio
@pytest.mark.parametrize("extractor_error", [False, True])
async def test_timed_agent_keeps_extractor_context_and_errors_local(extractor_error: bool) -> None:
    marker = ContextVar("marker", default="outer")
    seen = []

    async def extract(result: Any) -> str:
        marker.set("inner")
        if extractor_error:
            raise asyncio.TimeoutError("extractor failed")
        return "ok"

    class Hooks(RunHooks[Any]):
        async def on_tool_end(self, *args: Any, **kwargs: Any) -> None:
            seen.append(marker.get())

    child = Agent(name="child", model=ScriptedModel([[assistant_message("done")]]))
    timed = child.as_tool(
        "ask", "Ask", custom_output_extractor=extract, failure_error_function=None
    )
    timed.timeout_seconds = 10
    parent = Agent(
        name="parent",
        tools=[timed],
        model=ScriptedModel(
            [
                [function_call("ask", {"input": "go"}, call_id="call")],
                [assistant_message("finished")],
            ]
        ),
    )
    run = _run_with_cancellation(lambda: Runner.run(parent, "go", hooks=Hooks()))
    if extractor_error:
        with pytest.raises(UserError, match="extractor failed") as error:
            await run
        assert isinstance(error.value.__cause__, asyncio.TimeoutError)
    else:
        assert (await run).final_output == "finished"
        assert seen == ["outer"]


@pytest.mark.asyncio
async def test_protected_computer_disposal_can_delegate_to_an_agent_tool() -> None:
    disposed: list[str] = []
    delegate = Agent(name="delegate", model=ScriptedModel([[assistant_message("cleaned")]]))
    cleanup = Agent(
        name="cleanup",
        tools=[delegate.as_tool("clean", "Clean")],
        model=ScriptedModel(
            [
                [function_call("clean", {"input": "go"}, call_id="clean")],
                [assistant_message("done")],
            ]
        ),
    )

    async def dispose(*, run_context: Any, computer: FakeComputer) -> None:
        if computer.label == "first":
            result = await Runner.run(cleanup, "go")
            disposed.append(result.final_output)
        disposed.append(computer.label)

    def screen(label: str) -> ComputerTool:
        return ComputerTool(
            computer=ComputerProvider[FakeComputer](
                create=AsyncMock(return_value=FakeComputer(label)), dispose=dispose
            )
        )

    second = Agent(
        name="second", tools=[screen("second")], model=ScriptedModel([[assistant_message("ok")]])
    )
    first = Agent(
        name="first",
        tools=[screen("first")],
        handoffs=[second],
        model=ScriptedModel([[function_call("transfer_to_second", {}, call_id="handoff")]]),
    )
    result = await _run_with_cancellation(lambda: Runner.run(first, "go"))
    assert result.final_output == "ok"
    assert disposed == ["done", "first", "second"]


@pytest.mark.asyncio
async def test_cancellation_during_save_waits_for_computer_disposal() -> None:
    saving = asyncio.Event()
    disposing = asyncio.Event()
    release = asyncio.Event()
    disposed = []

    class Session(_FakeSession):
        async def stop(self) -> None:
            saving.set()
            await asyncio.Event().wait()

    async def dispose(*, run_context: Any, computer: FakeComputer) -> None:
        disposing.set()
        await release.wait()
        disposed.append(computer)

    computer = FakeComputer("screen")
    provider = ComputerProvider[FakeComputer](
        create=AsyncMock(return_value=computer), dispose=dispose
    )
    agent = SandboxAgent(
        name="worker",
        tools=[ComputerTool(computer=provider)],
        model=ScriptedModel([[assistant_message("done")]]),
    )
    client = _FakeClient(Session(Manifest()))
    task = asyncio.create_task(
        _run_with_cancellation(
            lambda: Runner.run(agent, "go", run_config=_sandbox_run_config(client))
        )
    )
    try:
        await asyncio.wait_for(saving.wait(), 3)
        task.cancel()
        await asyncio.wait_for(disposing.wait(), 3)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
    assert client.delete_calls == 1 and disposed == [computer]


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="The filesystem test session requires Unix.")
@pytest.mark.parametrize("stage", ["model", "rollout_read", "before_flush"])
async def test_cancelled_memory_skips_new_work_without_undoing_writes(stage: str) -> None:
    import io
    from pathlib import Path

    from agents.sandbox import SandboxRunConfig
    from agents.sandbox.memory.manager import _MEMORY_GENERATION_MANAGERS

    from ._filesystem_test_session import (
        FilesystemTestSandboxClient,
        FilesystemTestSandboxSession,
    )
    from .test_memory import _memory_config, _phase_one_message

    entered = asyncio.Event()
    files: list[Path] = []
    unregistered: list[bool] = []

    async def block() -> None:
        entered.set()
        await asyncio.Event().wait()

    prior = io.BytesIO()

    class Session(FilesystemTestSandboxSession):
        async def read(self, path: Path, **kwargs: Any) -> io.IOBase:
            if stage == "rollout_read" and path.suffix == ".jsonl":
                # The provider finishes the read when cancellation arrives.
                try:
                    await block()
                except asyncio.CancelledError:
                    return prior
            return await super().read(path, **kwargs)

    # Register a hook before the memory manager, and inspect persisted files before deletion.
    class Client(FilesystemTestSandboxClient):
        session_class = Session

        async def create(self, **kwargs: Any) -> SandboxSession:
            session = await super().create(**kwargs)
            if stage == "before_flush":
                session.register_pre_stop_hook(block)
            return session

        async def delete(self, session: SandboxSession) -> SandboxSession:
            files.extend(Path(session.state.manifest.root).rglob("*.jsonl"))
            unregistered.append(session not in _MEMORY_GENERATION_MANAGERS)
            return await super().delete(session)

    async def respond(call: ModelCall) -> ModelStep:
        if stage == "model":
            await block()
        return ModelStep(output=[assistant_message("done")])

    first = ScriptedModel([[_phase_one_message()]])
    second = ScriptedModel([[assistant_message("consolidated")]])
    agent = SandboxAgent(
        name="worker",
        model=ScriptedModel([ModelStep.respond(respond)]),
        capabilities=[_memory_config(phase_one_model=first, phase_two_model=second)],
    )
    config = RunConfig(sandbox=SandboxRunConfig(client=Client()))
    task = asyncio.create_task(
        _run_with_cancellation(lambda: Runner.run(agent, "go", run_config=config))
    )
    try:
        await asyncio.wait_for(entered.wait(), 3)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
    if stage == "rollout_read":
        assert prior.closed
    assert unregistered == [True]
    assert bool(files) == (stage == "before_flush")
    assert not first.calls and not second.calls


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="The filesystem test session requires Unix.")
@pytest.mark.parametrize("started", [False, True])
async def test_independent_memory_requires_successful_startup(
    started: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pathlib import Path

    from agents.sandbox import SandboxRunConfig

    from ._filesystem_test_session import FilesystemTestSandboxClient
    from .test_memory import _memory_config, _phase_one_message

    entered, release = asyncio.Event(), asyncio.Event()
    rollouts: list[int] = []

    @tool
    async def echo() -> str:
        return "ok"

    # Suspend acquisition or the second turn's status check without replacing memory I/O.
    class Client(FilesystemTestSandboxClient):
        async def create(self, **kwargs: Any) -> SandboxSession:
            if not started:
                entered.set()
                await release.wait()
            session = await super().create(**kwargs)
            running = session.running

            async def check_running() -> bool:
                if model.calls and not entered.is_set():
                    entered.set()
                    await asyncio.Event().wait()
                return await running()

            monkeypatch.setattr(session, "running", check_running)
            return session

        async def delete(self, session: SandboxSession) -> SandboxSession:
            rollouts.append(len(list(Path(session.state.manifest.root).rglob("*.jsonl"))))
            return await super().delete(session)

    model = ScriptedModel([[function_call("echo", {}, call_id="echo")]])
    first = ScriptedModel([[_phase_one_message()]])
    second = ScriptedModel([[assistant_message("consolidated")]])
    worker = SandboxAgent(
        name="worker",
        model=model,
        tools=[echo],
        capabilities=[_memory_config(phase_one_model=first, phase_two_model=second)],
    )

    class Hooks(RunHooks[Any]):
        async def on_agent_start(self, *args: Any, **kwargs: Any) -> None:
            await Runner.run(
                worker, "go", run_config=RunConfig(sandbox=SandboxRunConfig(client=Client()))
            )

    parent = Agent(name="parent", model=ScriptedModel([]))
    task = asyncio.create_task(
        _run_with_cancellation(lambda: Runner.run(parent, "go", hooks=Hooks()))
    )
    try:
        await asyncio.wait_for(entered.wait(), 3)
    finally:
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
    assert rollouts == [int(started)]
    assert len(model.calls) == len(first.calls) == len(second.calls) == int(started)


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="The filesystem test session requires Unix.")
async def test_memory_worker_observes_parent_stop_before_queued_retry() -> None:
    from agents.sandbox import SandboxRunConfig

    from ._filesystem_test_session import FilesystemTestSandboxClient
    from .test_memory import _memory_config, _phase_one_message

    deciding = asyncio.Event()
    resume = asyncio.Event()

    async def policy(context: Any) -> RetryDecision:
        deciding.set()
        await resume.wait()
        return RetryDecision(retry=True, delay=0)

    first = ScriptedModel([ModelStep.raise_error(RuntimeError("retry")), [_phase_one_message()]])
    second = ScriptedModel([[assistant_message("consolidated")]])
    memory = _memory_config(phase_one_model=first, phase_two_model=second)
    assert memory.generate is not None
    memory.generate.phase_one_model_settings = ModelSettings(
        retry=ModelRetrySettings(max_retries=1, policy=policy)
    )
    agent = SandboxAgent(
        name="worker", model=ScriptedModel([[assistant_message("done")]]), capabilities=[memory]
    )
    config = RunConfig(sandbox=SandboxRunConfig(client=FilesystemTestSandboxClient()))
    task = asyncio.create_task(
        _run_with_cancellation(lambda: Runner.run(agent, "go", run_config=config))
    )
    try:
        await asyncio.wait_for(deciding.wait(), 3)
        task.cancel()
        resume.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert len(first.calls) == 1
    assert not second.calls


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="The filesystem test session requires Unix.")
@pytest.mark.parametrize("stage", ["inference", "cleanup", "phase_two"])
async def test_cancellation_drains_memory_model_before_deletion(stage: str) -> None:
    from agents.sandbox import SandboxRunConfig

    from ._filesystem_test_session import FilesystemTestSandboxClient
    from .test_memory import _memory_config, _phase_one_message

    started = asyncio.Event()
    closing = asyncio.Event()
    release = asyncio.Event()
    events: list[str] = []

    async def respond(call: ModelCall) -> ModelStep:
        started.set()
        if stage == "inference":
            await asyncio.Event().wait()
        return ModelStep(output=[_phase_one_message()])

    # Hold phase-one model cleanup open so deletion cannot race past it unnoticed.
    class PhaseOneModel(ScriptedModel):
        async def _cleanup_on_run_end(self, owner: object) -> None:
            closing.set()
            await release.wait()
            events.append("closed")

    class Client(FilesystemTestSandboxClient):
        async def delete(self, session: SandboxSession) -> SandboxSession:
            events.append("deleted")
            return await super().delete(session)

    async def consolidate(call: ModelCall) -> ModelStep:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            closing.set()
            await release.wait()
            events.append("closed")
        raise AssertionError("unreachable")

    if stage == "phase_two":
        first = ScriptedModel([[_phase_one_message()]])
        second = ScriptedModel([ModelStep.respond(consolidate)])
    else:
        first = PhaseOneModel([ModelStep.respond(respond)])
        second = ScriptedModel([[assistant_message("consolidated")]])
    agent = SandboxAgent(
        name="worker",
        model=ScriptedModel([[assistant_message("done")]]),
        capabilities=[_memory_config(phase_one_model=first, phase_two_model=second)],
    )
    config = RunConfig(sandbox=SandboxRunConfig(client=Client()))
    task = asyncio.create_task(
        _run_with_cancellation(lambda: Runner.run(agent, "go", run_config=config))
    )
    try:
        await asyncio.wait_for((closing if stage == "cleanup" else started).wait(), 3)
        task.cancel()
        await asyncio.wait_for(closing.wait(), 3)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        assert not events
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
    assert events == ["closed", "deleted"]
    assert len(first.calls) == 1
    assert len(second.calls) == (1 if stage == "phase_two" else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["runner", "tool", "discovery"])
async def test_background_runner_does_not_join_inherited_scope(entry: str) -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    background: list[asyncio.Task[Any]] = []

    async def respond(call: ModelCall) -> ModelStep:
        started.set()
        await release.wait()
        return ModelStep(output=[assistant_message("survived")])

    child = Agent(name="child", model=ScriptedModel([ModelStep.respond(respond)]))
    other = Agent(
        name="other",
        tools=[child.as_tool("ask", "Ask")],
        model=ScriptedModel(
            [
                [function_call("ask", {"input": "go"}, call_id="call")],
                [assistant_message("finished")],
            ]
        ),
    )

    async def outside() -> Any:
        if entry == "discovery":

            async def enabled(*args: Any) -> bool:
                return (await Runner.run(child, "check")).final_output == "survived"

            agent = Agent(name="lookup", tools=[child.as_tool("ask", "Ask", is_enabled=enabled)])
            tools = await agent.get_all_tools(RunContextWrapper(context=None))
            return [tool.name for tool in tools]
        if entry == "tool":
            args = '{"input":"go"}'
            ctx = ToolContext(
                context=None, tool_name="ask", tool_call_id="outside", tool_arguments=args
            )
            return await child.as_tool("ask", "Ask").on_invoke_tool(ctx, args)
        return (await Runner.run(other, "other")).final_output

    async def launch(call: ModelCall) -> ModelStep:
        background.append(asyncio.create_task(outside()))
        if entry == "discovery":
            await started.wait()
            return ModelStep(output=[assistant_message("done")])
        await asyncio.Event().wait()
        raise AssertionError

    parent = Agent(name="parent", model=ScriptedModel([ModelStep.respond(launch)]))
    task = asyncio.create_task(_run_with_cancellation(lambda: Runner.run(parent, "go")))
    try:
        await asyncio.wait_for(started.wait(), 3)
        if entry == "discovery":
            assert (await asyncio.wait_for(task, 3)).final_output == "done"
        else:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 3)
        assert not background[0].done()
    finally:
        release.set()
        await asyncio.gather(*background, return_exceptions=True)
    assert (
        background[0].result()
        == {"runner": "finished", "tool": "survived", "discovery": ["ask"]}[entry]
    )


@pytest.mark.asyncio
async def test_parent_cancellation_does_not_format_child_failure() -> None:
    saving = asyncio.Event()
    failures: list[BaseException] = []

    class Session(_FakeSession):
        async def stop(self) -> None:
            saving.set()
            await asyncio.Event().wait()

    def format_error(ctx: Any, exc: BaseException) -> str:
        failures.append(exc)
        return "unexpected feedback"

    client = _FakeClient(Session(Manifest()))
    child = SandboxAgent(name="child", model=ScriptedModel([[assistant_message("done")]]))
    parent = Agent(
        name="parent",
        tools=[
            child.as_tool(
                "ask",
                "Ask",
                run_config=_sandbox_run_config(client),
                failure_error_function=format_error,
            )
        ],
        model=ScriptedModel([[function_call("ask", {"input": "go"}, call_id="call")]]),
    )
    task = asyncio.create_task(_run_with_cancellation(lambda: Runner.run(parent, "go")))
    try:
        await asyncio.wait_for(saving.wait(), 3)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
    assert client.delete_calls == 1
    assert not failures


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    ["timeout", "cancelled", "exception", "handoff_timeout", "handoff_exception", "later_handoff"],
)
async def test_outer_handler_can_immediately_reuse_nested_sandbox(
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    timeout = failure.endswith("timeout")
    expire = control_deadline(monkeypatch)
    client = _BlockingClient(_FakeSession(Manifest()))
    leaf = SandboxAgent(
        name="leaf", model=ScriptedModel([[assistant_message("one")], [assistant_message("two")]])
    )
    middle_stopping = asyncio.Event()
    failed = asyncio.Event()

    # Nested deletion must finish while the middle run still owns its model.
    class MiddleModel(ScriptedModel):
        async def _cleanup_on_run_end(self, *args: Any, **kwargs: Any) -> None:
            middle_stopping.set()

    @tool(failure_error_function=None)
    async def stop() -> str:
        await client.deleting.wait()
        failed.set()
        if not timeout and failure != "cancelled":
            raise RuntimeError("sibling failed")
        raise asyncio.CancelledError

    calls = [function_call("leaf", {"input": "go"}, call_id="leaf")]
    if not timeout:
        calls.append(function_call("stop", {}, call_id="stop"))
    middle = Agent(
        name="middle",
        tools=[leaf.as_tool("leaf", "Leaf", run_config=_sandbox_run_config(client)), stop],
        model=MiddleModel([calls]),
    )
    reused: list[str] = []

    async def recover(ctx: Any, error: Exception) -> str:
        assert isinstance(error, ToolTimeoutError) == timeout
        if not timeout and failure != "cancelled":
            assert "sibling failed" in str(error)
        assert client.deleted and client.inner_session.close_dependency_calls == 1
        other = _FakeClient(_FakeSession(Manifest()))
        result = await Runner.run(leaf, "retry", run_config=_sandbox_run_config(other))
        reused.append(result.final_output)
        return "retried"

    delegate = middle.as_tool("ask", "Ask", failure_error_function=recover)
    if timeout:
        delegate.timeout_seconds = 123
        delegate.timeout_error_function = recover
    parent = Agent(
        name="parent",
        tools=[delegate],
        model=ScriptedModel(
            [[function_call("ask", {"input": "go"}, call_id="middle")], [assistant_message("ok")]]
        ),
    )

    async def run_parent(context: RunContextWrapper[Any]) -> None:
        await Runner.run(parent, "go")

    target = Agent(name="target", model=ScriptedModel([[assistant_message("ok")]]))
    transfer = handoff(target, on_handoff=run_parent)
    outer = Agent(
        name="outer",
        model=ScriptedModel([[function_call(transfer.tool_name, {}, call_id="transfer")]]),
        handoffs=[transfer],
    )
    if failure == "later_handoff":
        # A later handoff awaits the middle run on the parent task without a tool wrapper.
        @tool
        async def prepare() -> str:
            return "ready"

        async def run_middle(context: RunContextWrapper[Any]) -> None:
            # An explicit config avoids a separate provider close task before recovery.
            await Runner.run(middle, "go", run_config=RunConfig())

        direct = handoff(target, on_handoff=run_middle, failure_error_function=recover)
        agent = Agent(
            name="direct",
            tools=[prepare],
            handoffs=[direct],
            model=ScriptedModel(
                [
                    [function_call("prepare", {}, call_id="prepare")],
                    [function_call(direct.tool_name, {}, call_id="transfer")],
                    [assistant_message("ok")],
                ]
            ),
        )
    else:
        agent = outer if failure.startswith("handoff") else parent
    task = asyncio.create_task(_run_with_cancellation(lambda: Runner.run(agent, "go")))
    try:
        await asyncio.wait_for(client.deleting.wait(), 3)
        if timeout:
            expire()
        else:
            await asyncio.wait_for(failed.wait(), 3)
        await assert_still_waiting(task)
        assert not middle_stopping.is_set()
    finally:
        client.release.set()
    assert (await asyncio.wait_for(task, 3)).final_output == "ok"
    assert reused == ["two"]
    assert middle_stopping.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_during", ["delete", "timeout_handler", "failure_handler"])
async def test_parent_stop_drains_agent_invocation(
    cancel_during: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    expire = control_deadline(monkeypatch)
    client = _BlockingClient(_FakeSession(Manifest()))
    started = asyncio.Event()
    recovering = asyncio.Event()
    finishing = asyncio.Event()
    release = asyncio.Event()
    finished = asyncio.Event()

    async def respond(call: ModelCall) -> ModelStep:
        started.set()
        if cancel_during == "failure_handler":
            raise asyncio.CancelledError
        await asyncio.Event().wait()
        raise AssertionError

    async def recover(ctx: Any, error: Exception) -> str:
        recovering.set()
        try:
            await asyncio.Event().wait()
        finally:
            finishing.set()
            await release.wait()
            finished.set()
        raise AssertionError

    child = SandboxAgent(name="child", model=ScriptedModel([ModelStep.respond(respond)]))
    delegate = child.as_tool(
        "ask", "Ask", run_config=_sandbox_run_config(client), failure_error_function=recover
    )
    if cancel_during != "failure_handler":
        delegate.timeout_seconds = 123
        delegate.timeout_error_function = recover
    parent = Agent(
        name="parent",
        tools=[delegate],
        model=ScriptedModel([[function_call("ask", {"input": "go"}, call_id="ask")]]),
    )
    task = asyncio.create_task(_run_with_cancellation(lambda: Runner.run(parent, "go")))
    try:
        await asyncio.wait_for(started.wait(), 3)
        if cancel_during != "failure_handler":
            expire()
        await asyncio.wait_for(client.deleting.wait(), 3)
        if cancel_during != "delete":
            client.release.set()
            await asyncio.wait_for(recovering.wait(), 3)
        task.cancel()
        if cancel_during != "delete":
            await asyncio.wait_for(finishing.wait(), 3)
        await assert_still_waiting(task)
    finally:
        client.release.set()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
    assert client.deleted and client.delete_calls == 1
    assert recovering.is_set() == finished.is_set() == (cancel_during != "delete")


@pytest.mark.asyncio
@pytest.mark.parametrize("builder", [False, True])
async def test_agent_tool_deadline_stops_recovery_in_application_callbacks(
    builder: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fail before the deadline, but let the deadline expire before deletion completes.
    class Session(_FakeSession):
        async def start(self) -> None:
            raise ValueError("startup failed")

    client = _BlockingClient(Session(Manifest()))
    worker = SandboxAgent(name="worker", model=ScriptedModel([]))
    expire = control_deadline(monkeypatch)
    effects: list[str] = []

    async def transform(data: Any) -> str:
        try:
            await Runner.run(worker, "go", run_config=_sandbox_run_config(client))
        except Exception:
            effects.append("retry")
        return "unexpected"

    child = Agent(name="child", model=ScriptedModel([[assistant_message("result")]]))
    delegated = child.as_tool(
        "ask",
        "Ask",
        input_builder=transform if builder else None,
        custom_output_extractor=None if builder else transform,
    )
    delegated.timeout_seconds = 123
    delegated.timeout_behavior = "raise_exception"
    parent = Agent(
        name="parent",
        tools=[delegated],
        model=ScriptedModel([[function_call("ask", {"input": "go"}, call_id="ask")]]),
    )
    task = asyncio.create_task(_run_with_cancellation(lambda: Runner.run(parent, "go")))
    try:
        await asyncio.wait_for(client.deleting.wait(), 3)
        expire()
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        client.release.set()
        with pytest.raises(ToolTimeoutError):
            await asyncio.wait_for(task, 3)
    assert (
        client.deleted and client.delete_calls == client.inner_session.close_dependency_calls == 1
    )
    assert effects == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["parent", "deadline", "handoff_deadline", "none"])
async def test_child_failure_during_protected_delete(
    stop: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _BlockingClient(_FakeSession(Manifest()))
    failure = RuntimeError("child failed")
    formatted: list[Exception] = []

    async def fail(call: ModelCall) -> ModelStep:
        raise failure

    async def format_error(ctx: Any, error: Exception) -> str:
        formatted.append(error)
        return "handled"

    child = SandboxAgent(name="child", model=ScriptedModel([ModelStep.respond(fail)]))
    delegated = child.as_tool(
        "ask", "Ask", run_config=_sandbox_run_config(client), failure_error_function=format_error
    )
    expire = control_deadline(monkeypatch)
    if stop.endswith("deadline"):
        delegated.timeout_seconds = 123
        delegated.timeout_error_function = format_error
    parent = Agent(
        name="parent",
        tools=[delegated],
        model=ScriptedModel(
            [
                [function_call("ask", {"input": "go"}, call_id="ask")],
                [assistant_message("ok")],
            ]
        ),
    )

    async def delegate(context: RunContextWrapper[Any]) -> None:
        await Runner.run(parent, "go")

    transfer = handoff(
        Agent(name="target", model=ScriptedModel([[assistant_message("done")]])),
        on_handoff=delegate,
    )
    outer = Agent(
        name="outer",
        model=ScriptedModel([[function_call(transfer.tool_name, {}, call_id="transfer")]]),
        handoffs=[transfer],
    )
    agent = outer if stop == "handoff_deadline" else parent
    task = asyncio.create_task(_run_with_cancellation(lambda: Runner.run(agent, "go")))
    try:
        await asyncio.wait_for(client.deleting.wait(), 3)
        if stop == "parent":
            task.cancel()
        elif stop.endswith("deadline"):
            expire()
        # Let the stop request reach the owner while deletion is still suspended.
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        client.release.set()
    if stop == "parent":
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
    elif stop.endswith("deadline"):
        with pytest.raises(UserError) as error:
            await asyncio.wait_for(task, 3)
        assert error.value.__cause__ is failure
    else:
        assert (await asyncio.wait_for(task, 3)).final_output == "ok"
    assert formatted == ([failure] if stop == "none" else [])
    assert (
        client.deleted and client.delete_calls == client.inner_session.close_dependency_calls == 1
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["deadline", "sibling", "sibling_with_timer"])
async def test_stopped_agent_tool_keeps_grouped_session_failure_redacted(
    stop: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    failed = asyncio.Event()
    entered = asyncio.Event()
    release = asyncio.Event()
    expire = control_deadline(monkeypatch)
    loop = asyncio.get_running_loop()
    reported = asyncio.Event()
    reports: list[dict[str, Any]] = []

    def record_error(loop: asyncio.AbstractEventLoop, ctx: dict[str, Any]) -> None:
        reports.append(ctx)
        reported.set()

    # Suspend teardown after a rejected terminal output has triggered session persistence.
    class ChildModel(ScriptedModel):
        async def _cleanup_on_run_end(self, owner: object) -> None:
            entered.set()
            await release.wait()

    class Session(SimpleListSession):
        async def add_items(self, items: list[Any]) -> None:
            if any(
                isinstance(item, dict) and item.get("type") == "function_call_output"
                for item in items
            ):
                raise BaseExceptionGroup("session failure", [RuntimeError("private output")])
            await super().add_items(items)

    @tool
    def terminal() -> str:
        return "private output"

    @tool(failure_error_function=None)
    async def fail() -> str:
        await entered.wait()
        failed.set()
        raise RuntimeError("sibling failed")

    def reject(
        ctx: RunContextWrapper[Any], agent: Agent[Any], output: Any
    ) -> GuardrailFunctionOutput:
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    child = Agent(
        name="child",
        model=ChildModel([[function_call("terminal", {}, call_id="terminal")]]),
        tools=[terminal],
        tool_use_behavior="stop_on_first_tool",
        output_guardrails=[OutputGuardrail(guardrail_function=reject)],
    )
    delegated = child.as_tool("ask", "Ask", session=Session())
    calls = [function_call("ask", {"input": "private input"}, call_id="ask")]
    if stop != "sibling":
        delegated.timeout_seconds = 123
    if stop != "deadline":
        calls.append(function_call("fail", {}, call_id="fail"))
    parent = Agent(name="parent", tools=[delegated, fail], model=ScriptedModel([calls]))

    previous = loop.get_exception_handler()
    if stop != "deadline":
        loop.set_exception_handler(record_error)
    task = asyncio.create_task(_run_with_cancellation(lambda: Runner.run(parent, "go")))
    try:
        if stop == "deadline":
            await asyncio.wait_for(entered.wait(), 3)
            expire()
        else:
            await asyncio.wait_for(failed.wait(), 3)
        await assert_still_waiting(task)
        release.set()
        with pytest.raises(UserError) as caught:
            await asyncio.wait_for(task, 3)
        if stop != "deadline":
            assert "sibling failed" in str(caught.value)
            await asyncio.wait_for(reported.wait(), 3)
            (report,) = reports
            # A failed task can restore its saved traceback when the handler calls result().
            assert "task" not in report and "future" not in report
            error = report["exception"]
            assert error.__traceback__ is None
        else:
            error = caught.value
    finally:
        release.set()
        loop.set_exception_handler(previous)
        await asyncio.gather(task, return_exceptions=True)
    assert isinstance(error, UserError)
    assert str(error) == "Error details are redacted."
    assert error.run_data is None
    assert error.__cause__ is None
    assert error.__context__ is None


@pytest.mark.asyncio
@pytest.mark.parametrize("timed", [False, True])
@pytest.mark.parametrize("stop", ["sibling", "deadline"])
async def test_cancellation_stops_queued_function_tool_before_first_write(
    monkeypatch: pytest.MonkeyPatch,
    timed: bool,
    stop: str,
) -> None:
    expire = control_deadline(monkeypatch)
    queued = asyncio.Event()
    resume = asyncio.Event()
    writes: list[str] = []

    @tool(timeout=10 if timed else None)
    async def write() -> str:
        writes.append("started")
        return "done"

    @tool(failure_error_function=None)
    async def fail() -> str:
        await queued.wait()
        raise RuntimeError("sibling failed")

    # Public hooks run before dispatch. Pause only the first write at the queued task boundary.
    invoke = _FunctionToolBatchExecutor._invoke_tool_and_run_post_invoke
    propagate = _FunctionToolBatchExecutor._raise_failure_after_draining_siblings

    async def pause_entry(batch: _FunctionToolBatchExecutor, **kwargs: Any) -> Any:
        if kwargs["func_tool"].name == "write" and not queued.is_set():
            queued.set()
            if stop == "deadline":
                expire()
                # The timed wrapper already yields once before its callback starts.
                if not timed:
                    await asyncio.sleep(0)
            else:
                await resume.wait()
        return await invoke(batch, **kwargs)

    async def resume_then_cancel(batch: _FunctionToolBatchExecutor, failure: Any) -> None:
        resume.set()
        if timed:
            # Let the timed wrapper queue its separate callback task before teardown.
            await asyncio.sleep(0)
        await propagate(batch, failure)

    monkeypatch.setattr(_FunctionToolBatchExecutor, "_invoke_tool_and_run_post_invoke", pause_entry)
    calls = [function_call("write", {}, call_id="write")]
    if stop == "sibling":
        monkeypatch.setattr(
            _FunctionToolBatchExecutor, "_raise_failure_after_draining_siblings", resume_then_cancel
        )
        calls.append(function_call("fail", {}, call_id="fail"))
    worker = Agent(
        name="worker",
        tools=[write, fail],
        model=ScriptedModel(
            [calls, [function_call("write", {}, call_id="retry")], [assistant_message("ok")]]
        ),
    )
    if stop == "deadline":
        delegate = worker.as_tool("ask", "Ask")
        delegate.timeout_seconds = 123
        delegate.timeout_behavior = "raise_exception"
        parent = Agent(
            name="parent",
            tools=[delegate],
            model=ScriptedModel([[function_call("ask", {"input": "go"}, call_id="ask")]]),
        )
        with pytest.raises(ToolTimeoutError) as caught:
            await asyncio.wait_for(_run_with_cancellation(lambda: Runner.run(parent, "go")), 3)
        assert caught.value.tool_name == "ask"
    else:
        with pytest.raises(UserError, match="sibling failed"):
            await asyncio.wait_for(_run_with_cancellation(lambda: Runner.run(worker, "go")), 3)
        assert resume.is_set()
    assert queued.is_set()
    assert writes == []

    result = await _run_with_cancellation(lambda: Runner.run(worker, "retry"))
    assert result.final_output == "ok"
    assert writes == ["started"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["hook", "delete"])
async def test_sibling_stop_precedes_ready_child_continuation(
    stage: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _BlockingClient(_FakeSession(Manifest()))
    entered = asyncio.Event()
    resume = asyncio.Event()
    formatted: list[Exception] = []

    async def hook() -> None:
        entered.set()
        await resume.wait()

    async def respond(call: ModelCall) -> ModelStep:
        if stage == "delete":
            raise RuntimeError("child failed")
        return ModelStep(output=[assistant_message("done")])

    async def format_error(ctx: Any, error: Exception) -> str:
        formatted.append(error)
        return "handled"

    @tool(failure_error_function=None)
    async def fail() -> str:
        await (client.deleting if stage == "delete" else entered).wait()
        raise RuntimeError("sibling failed")

    if stage == "hook":
        client.session.register_pre_stop_hook(hook)
        client.release.set()

    # Queue the child just before batch teardown wakes the outer waiter.
    # The public API cannot order these two callbacks within the same loop turn.
    cancel = _FunctionToolBatchExecutor._cancel_tasks_once

    def release_then_cancel(
        batch: _FunctionToolBatchExecutor,
        tasks: set[asyncio.Task[Any]],
        *,
        allow_result: bool = False,
    ) -> None:
        if tasks:
            (client.release if stage == "delete" else resume).set()
        cancel(batch, tasks, allow_result=allow_result)

    monkeypatch.setattr(_FunctionToolBatchExecutor, "_cancel_tasks_once", release_then_cancel)
    child = SandboxAgent(name="child", model=ScriptedModel([ModelStep.respond(respond)]))
    delegated = child.as_tool(
        "ask", "Ask", run_config=_sandbox_run_config(client), failure_error_function=format_error
    )
    parent = Agent(
        name="parent",
        tools=[delegated, fail],
        model=ScriptedModel(
            [
                [
                    function_call("ask", {"input": "go"}, call_id="ask"),
                    function_call("fail", {}, call_id="fail"),
                ]
            ]
        ),
    )
    with pytest.raises(UserError, match="sibling failed"):
        await asyncio.wait_for(_run_with_cancellation(lambda: Runner.run(parent, "go")), 3)
    assert formatted == []
    assert client.inner_session.stop_calls == int(stage == "delete")
    assert (
        client.deleted and client.delete_calls == client.inner_session.close_dependency_calls == 1
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("active_hook", [False, True])
async def test_sync_delegation_is_independent_of_scoped_runner(active_hook: bool) -> None:
    release = asyncio.Event()
    background: list[asyncio.Task[str]] = []

    def run_sync() -> str:
        child = Agent(name="child", model=ScriptedModel([[assistant_message("child result")]]))
        agent = Agent(
            name="worker",
            tools=[child.as_tool("ask", "Ask")],
            model=ScriptedModel(
                [
                    [function_call("ask", {"input": "go"}, call_id="ask")],
                    [assistant_message("finished")],
                ]
            ),
        )
        loop = asyncio.new_event_loop()
        try:
            asyncio.set_event_loop(loop)
            return str(Runner.run_sync(agent, "go").final_output)
        finally:
            asyncio.set_event_loop(None)
            loop.close()

    async def outside() -> str:
        await release.wait()
        return await asyncio.to_thread(run_sync)

    async def launch(call: ModelCall) -> ModelStep:
        # This task inherits the run context, but its worker starts only after the run exits.
        background.append(asyncio.create_task(outside()))
        return ModelStep(output=[assistant_message("done")])

    if active_hook:

        class Hooks(RunHooks[Any]):
            async def on_agent_start(self, *args: Any, **kwargs: Any) -> None:
                assert await asyncio.to_thread(run_sync) == "finished"

        model = ScriptedModel([[assistant_message("done")]])
        parent = Agent(name="parent", model=model)
        result = await _run_with_cancellation(lambda: Runner.run(parent, "go", hooks=Hooks()))
        assert result.final_output == "done"
        assert len(model.calls) == 1
        return

    parent = Agent(name="parent", model=ScriptedModel([ModelStep.respond(launch)]))
    try:
        result = await _run_with_cancellation(lambda: Runner.run(parent, "go"))
        assert result.final_output == "done"
    finally:
        release.set()
        await asyncio.gather(*background, return_exceptions=True)
    assert background[0].result() == "finished"
