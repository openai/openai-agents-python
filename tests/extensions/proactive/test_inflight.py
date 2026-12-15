"""Fence additional model calls and settle the local commit even under cancellation."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from agents import (
    Agent,
    RetryDecision,
    RetryPolicyContext,
    RunConfig,
    RunHooks,
    SQLiteSession,
    function_tool,
    tool_namespace,
)
from agents.extensions.proactive import (
    Assistant,
    Check,
    CheckView,
    Conflict,
    Decision,
    Delivery,
    DeliveryResult,
    Outcome,
    Scope,
    decide,
)
from agents.extensions.proactive._store import Store
from agents.run_config import CallModelData, ModelInputData
from agents.testing import ModelCall, ModelStep, ScriptedModel, assistant_message, function_call

OWNER = Scope(tenant="store", user="alice", case="support")
SETTINGS = OWNER.model_copy(update={"case": "settings"})


async def test_deletion_during_a_slow_tool_prevents_the_next_model_call(tmp_path: Path) -> None:
    path = tmp_path / "state"
    assistant, editor = Assistant(path), Assistant(path)
    await assistant.set_memory(OWNER, "pet", "OldName", source_id="initial", expected_revision=0)
    waiting = asyncio.Event()
    resume = asyncio.Event()

    @function_tool
    async def status() -> str:
        waiting.set()
        await resume.wait()
        return "checked"

    model = ScriptedModel(
        [
            [function_call("status", {}, call_id="lookup")],
            [assistant_message("This second call should never run")],
        ]
    )
    task = asyncio.create_task(
        assistant.run(
            Agent(name="Support", model=model, tools=[status]),
            "status?",
            scope=OWNER,
            channel="voice",
            request_id="lookup",
        )
    )
    try:
        await asyncio.wait_for(waiting.wait(), 5)
        assert "OldName" in str(model.calls[0].input)
        await editor.set_memory(SETTINGS, "pet", None, source_id="forget", expected_revision=1)
    finally:
        resume.set()
    with pytest.raises(Conflict):
        await task
    assert len(model.calls) == 1
    assert not await editor.history(OWNER, "voice")


async def test_recheck_when_async_host_filter_yields_to_an_editor(tmp_path: Path) -> None:
    assistant = Assistant(tmp_path / "state")
    await assistant.set_memory(OWNER, "pet", "OldName", source_id="initial", expected_revision=0)

    async def filter_input(call: CallModelData[Any]) -> ModelInputData:
        await assistant.set_memory(SETTINGS, "pet", None, source_id="forget", expected_revision=1)
        return call.model_data

    model = ScriptedModel([[assistant_message("Stale")]])
    with pytest.raises(Conflict):
        await assistant.run(
            Agent(name="Support", model=model),
            "hi",
            scope=OWNER,
            channel="chat",
            request_id="hello",
            run_config=RunConfig(call_model_input_filter=filter_input),
        )
    assert not model.calls


@pytest.mark.parametrize("boundary", ["hook", "retry"])
async def test_each_model_attempt_uses_current_personal_data(tmp_path: Path, boundary: str) -> None:
    assistant = Assistant(tmp_path / "state")
    await assistant.set_memory(OWNER, "pet", "OldName", source_id="initial", expected_revision=0)

    async def forget() -> None:
        await assistant.set_memory(SETTINGS, "pet", None, source_id="forget", expected_revision=1)

    class Editor(RunHooks[Any]):
        async def on_llm_start(self, *args: Any, **kwargs: Any) -> None:
            await forget()

    async def retry(ctx: RetryPolicyContext) -> RetryDecision:
        await forget()
        return RetryDecision(True, delay=0)

    model = ScriptedModel([ConnectionError("transient"), [assistant_message("stale")]])
    with pytest.raises(Conflict):
        await assistant.run(
            Agent(name="Support", model=model),
            "hello",
            scope=OWNER,
            channel="chat",
            request_id="message",
            hooks=Editor() if boundary == "hook" else None,
            run_config={"model_settings": {"retry": {"max_retries": 1, "policy": retry}}},
        )
    assert len(model.calls) == int(boundary == "retry")
    assert not (await assistant.profile(OWNER)).notes
    assert not await assistant.history(OWNER, "chat")


@pytest.mark.parametrize("stream", [False, True])
async def test_nested_model_retry_cannot_resend_a_deleted_preference(
    tmp_path: Path, stream: bool
) -> None:
    assistant = Assistant(tmp_path / "state")
    await assistant.set_memory(OWNER, "pet", "OldName", source_id="initial", expected_revision=0)

    async def retry(ctx: RetryPolicyContext) -> RetryDecision:
        await assistant.set_memory(SETTINGS, "pet", None, source_id="forgot", expected_revision=1)
        return RetryDecision(True, delay=0)

    worker = ScriptedModel([ConnectionError("transient"), [assistant_message("stale")]])
    nested = Agent(
        name="Worker", model=worker, model_settings={"retry": {"policy": retry, "max_retries": 1}}
    )
    model = ScriptedModel([[function_call("check", {"input": "OldName"}, call_id="one")]])
    tool = nested.as_tool("check", "Check", on_stream=(lambda event: None) if stream else None)
    with pytest.raises(Conflict):
        await assistant.run(
            Agent(name="Support", model=model, tools=[tool]),
            "Check my pet",
            scope=OWNER,
            channel="chat",
            request_id="one",
        )
    assert len(worker.calls) == 1
    assert worker.calls[0].streamed == stream
    assert not await assistant.history(OWNER, "chat")


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("binding", ["session", "conversation_id", "previous_response_id"])
async def test_agent_tool_cannot_bind_external_history(
    tmp_path: Path, stream: bool, binding: str
) -> None:
    assistant = Assistant(tmp_path / "state")
    session = SQLiteSession("another-user")
    try:
        await session.add_items([{"role": "user", "content": "private history"}])
        original = await session.get_items()
        worker = ScriptedModel([[assistant_message("child")]])
        tool = Agent(name="Worker", model=worker).as_tool(
            "check",
            "Check",
            session=session if binding == "session" else None,
            conversation_id="other" if binding == "conversation_id" else None,
            previous_response_id="prior" if binding == "previous_response_id" else None,
            on_stream=(lambda event: None) if stream else None,
        )
        parent = ScriptedModel(
            [
                [function_call("check", {"input": "personal"}, call_id="one")],
                [assistant_message("done")],
            ]
        )
        with pytest.raises(ValueError, match="external history"):
            await assistant.run(
                Agent(name="Support", model=parent, tools=[tool]),
                "hello",
                scope=OWNER,
                channel="chat",
                request_id="one",
            )
        assert not parent.calls and not worker.calls
        assert await session.get_items() == original
        assert not await assistant.history(OWNER, "chat")
    finally:
        session.close()


@pytest.mark.parametrize("enabled", [False, True])
async def test_only_enabled_namespaced_agent_tools_must_be_local(
    tmp_path: Path, enabled: bool
) -> None:
    assistant = Assistant(tmp_path / "state")
    child = Agent(name="Worker").as_tool(
        "check", "Check", conversation_id="other", is_enabled=enabled
    )
    tools = tool_namespace(name="data", description="Data", tools=[child])
    model = ScriptedModel([[assistant_message("ok")]])
    run = assistant.run(
        Agent(name="Support", model=model, tools=tools),
        "hello",
        scope=OWNER,
        channel="chat",
        request_id="one",
    )
    if enabled:
        with pytest.raises(ValueError, match="external history"):
            await run
        assert not model.calls
    else:
        assert (await run).output == "ok"


async def test_agent_tool_must_inherit_snapshot_checks(tmp_path: Path) -> None:
    assistant = Assistant(tmp_path / "state")
    worker = ScriptedModel([[assistant_message("unexpected")]])
    tool = Agent(name="Worker", model=worker).as_tool(
        "check", "Check", run_config={"tracing_disabled": True}
    )
    parent = ScriptedModel([[assistant_message("unexpected")]])
    with pytest.raises(ValueError, match="inherit"):
        await assistant.run(
            Agent(name="Support", model=parent, tools=[tool]),
            "hello",
            scope=OWNER,
            channel="chat",
            request_id="one",
        )
    assert not parent.calls and not worker.calls
    assert not await assistant.history(OWNER, "chat")


@pytest.mark.parametrize("cancel", [False, True])
async def test_lease_cleanup_failure_does_not_replace_the_cause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, cancel: bool
) -> None:
    def locked(store: Store, scope: Scope, token: str) -> None:
        raise sqlite3.OperationalError("private failure")

    monkeypatch.setattr(Store, "release", locked)
    assistant = Assistant(tmp_path / "state")

    async def fail(call: ModelCall) -> ModelStep:
        if cancel:
            raise asyncio.CancelledError
        raise RuntimeError("primary failure")

    model = ScriptedModel([ModelStep.respond(fail)])
    with pytest.raises(asyncio.CancelledError if cancel else RuntimeError):
        await assistant.run(
            Agent(name="Support", model=model),
            "hello",
            scope=OWNER,
            channel="chat",
            request_id="one",
        )
    assert "lease" in caplog.text and "private failure" not in caplog.text


async def test_skip_private_model_call_after_an_edit_during_live_lookup(tmp_path: Path) -> None:
    now = datetime(2027, 1, 1, tzinfo=timezone.utc)
    assistant = Assistant(tmp_path / "state", clock=lambda: now)
    await assistant.set_memory(OWNER, "pet", "OldName", source_id="initial", expected_revision=0)
    check = await assistant.schedule(
        OWNER, request_id="wake", when=now + timedelta(seconds=1), timezone="UTC", condition="Check"
    )
    now += timedelta(seconds=2)
    model = ScriptedModel([[assistant_message('{"action":"silent","message":null}')]])

    async def authorize(scope: Scope, job: Check, decision: Decision | None) -> bool:
        return True

    async def evaluate(view: CheckView) -> Decision:
        await assistant.set_memory(SETTINGS, "pet", None, source_id="forget", expected_revision=1)
        return await decide(view, facts={"online": True}, model=model)

    async def deliver(intent: Delivery) -> DeliveryResult:
        pytest.fail("A stale decision cannot be delivered")

    outcomes = await assistant.drain_due(authorize=authorize, evaluate=evaluate, deliver=deliver)
    assert outcomes == [Outcome(check.occurrence_id, "stale")]
    assert not model.calls


@pytest.mark.parametrize("boundary", ["begin", "accept"])
async def test_cancellation_settles_the_sqlite_mutation_and_replay_is_safe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, boundary: str
) -> None:
    path = tmp_path / "state"
    assistant = Assistant(path)
    reached = threading.Event()
    proceed = threading.Event()
    original = getattr(Store, boundary)

    def pause(store: Store, *args: Any, **kwargs: Any) -> Any:
        if boundary == "begin":
            result = original(store, *args, **kwargs)
        reached.set()
        assert proceed.wait(timeout=8)
        return result if boundary == "begin" else original(store, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Store, boundary, pause)
        model = ScriptedModel([[assistant_message("Committed")]])
        task = asyncio.create_task(
            assistant.run(
                Agent(name="Support", model=model),
                "hello",
                scope=OWNER,
                channel="voice",
                request_id="id",
            )
        )
        try:
            assert await asyncio.to_thread(reached.wait, 5)
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
        finally:
            proceed.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    restarted = Assistant(path)
    retry_model = ScriptedModel([[assistant_message("Retried")]])
    receipt = await restarted.run(
        Agent(name="Support", model=retry_model),
        "hello",
        scope=OWNER,
        channel="voice",
        request_id="id",
    )
    assert receipt.sequence == 1
    assert receipt.output == ("Retried" if boundary == "begin" else "Committed")
    assert len(retry_model.calls) == int(boundary == "begin")
    assert len(await restarted.history(OWNER, "voice")) == 2
