"""Check discovery and permissions without GitHub, model requests or external processes."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from concurrent.futures import Future
from dataclasses import replace
from threading import Event
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from agents import Agent, Runner, RunState, UserError
from agents.components import ScriptRuntime, Skill, Skills, SkillStore, ToolAudit, ToolEvent
from agents.decorators import tool
from agents.sandbox import ExecResult
from agents.testing import ScriptedModel, assistant_message, function_call, scripted_sandbox_session
from tests.components.test_distribution import BODY, bundle

HELPER = "scripts/nested/lookup.js"
OTHER = "scripts/status.ts"


@pytest.fixture
def skill() -> Skill:
    return Skill.from_zip(
        bundle(
            {
                "SKILL.md": BODY,
                HELPER: "fixture",
                OTHER: "other",
                "scripts/notes.txt": "notes",
                "assets/card.txt": "card",
            }
        ),
        allow_scripts=True,
    )


def sandbox(
    client: Any,
    allowed: list[str] | None,
    *,
    command: str | Sequence[str] = ("runtime", "run"),
) -> ScriptRuntime:
    return ScriptRuntime.sandbox(
        client=client,
        options=None,
        command=command,
        extensions=[".js", ".ts"],
        runtime_id="test",
        allowed_scripts=allowed,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("allowed", [None, [HELPER], []])
async def test_discovery_and_optional_allowlist(skill: Skill, allowed: list[str] | None) -> None:
    client = Mock(backend_id="test", create=AsyncMock())
    scripts = sandbox(client, allowed)
    if allowed is None:
        assert scripts.paths(skill) == (HELPER, OTHER)
    elif allowed:
        allowed.clear()
        assert scripts.paths(skill) == (HELPER,)
    else:
        assert not scripts.paths(skill)
    model = ScriptedModel(
        [
            [function_call("read_skill", {"skill_name": skill.name}, call_id="read")],
            [assistant_message("done")],
        ]
    )
    agent = Agent(
        name="Reader",
        model=model,
        skills=[skill],
        experimental={"components": [Skills(script_runtime=scripts)]},
    )
    await Runner.run(agent, "Inspect only")
    assert not agent.tools
    assert ("run_skill_script" in [t.name for t in model.calls[0].tools]) == bool(
        scripts.paths(skill)
    )
    assert (HELPER in str(model.calls[1].input)) == bool(scripts.paths(skill))
    assert (OTHER in str(model.calls[1].input)) == (allowed is None)
    client.create.assert_not_called()


@pytest.mark.parametrize("command", ["   ", "'' run", "runtime 'unclosed"])
def test_invalid_command_fails_before_session_creation(command: str) -> None:
    client = Mock(backend_id="test", create=AsyncMock())
    with pytest.raises(UserError, match="sandbox command"):
        sandbox(client, None, command=command)
    client.create.assert_not_called()


@pytest.mark.asyncio
async def test_sandbox_call_and_cleanup(skill: Skill) -> None:
    session = scripted_sandbox_session(
        [{"method": "exec", "result": ExecResult(stdout=b"current", stderr=b"", exit_code=0)}]
    )
    client = Mock(backend_id="test", create=AsyncMock(return_value=session), delete=AsyncMock())
    scripts = sandbox(client, [HELPER], command='"my runtime" run --label "two words" "" $HOME')
    argv = ["my runtime", "run", "--label", "two words", "", "$HOME"]
    assert scripts.script_id(skill) == sandbox(client, [HELPER], command=argv).script_id(skill)
    model = ScriptedModel(
        [
            [
                function_call(
                    "run_skill_script",
                    {
                        "skill_name": skill.name,
                        "path": path,
                        "args": ["one argument", "--flag"],
                    },
                    call_id=path,
                )
            ]
            for path in (OTHER, HELPER)
        ]
        + [[assistant_message("ok")]]
    )
    agent = Agent(
        name="Docs",
        skills=[skill],
        experimental={"components": [Skills(selected_skills=[skill.name], script_runtime=scripts)]},
        model=model,
    )
    result = await Runner.run(agent, "research")
    assert not result.interruptions
    assert "Unknown script" in str(model.calls[1].input)
    assert "current" in str(model.calls[2].input)
    entries = client.create.call_args.kwargs["manifest"].entries
    assert entries[HELPER].content == b"fixture"
    assert entries["assets/card.txt"].content == b"card"
    assert OTHER not in entries
    assert session.calls[0].args == (*argv, HELPER, "one argument", "--flag")
    assert session.calls[0].kwargs["shell"] is False
    assert not await session.running()
    client.delete.assert_awaited_once_with(session)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["startup", "timeout", "cancel", "overflow"])
async def test_sandbox_failures_release_the_session(skill: Skill, outcome: str) -> None:
    # Control startup and cancellation at the provider boundary.
    session = AsyncMock()
    started = asyncio.Event()

    async def wait_for_cancel(*args: Any, **kwargs: Any) -> None:
        started.set()
        await asyncio.Event().wait()

    if outcome == "startup":
        session.start.side_effect = ValueError("private details")
    elif outcome == "overflow":
        session.exec.return_value = ExecResult(stdout=b"x" * 65537, stderr=b"", exit_code=0)
    elif outcome == "cancel":
        session.exec.side_effect = wait_for_cancel
        session.aclose.side_effect = RuntimeError("cleanup failed")
    else:
        session.exec.side_effect = asyncio.TimeoutError
    client = Mock(backend_id="test", create=AsyncMock(return_value=session), delete=AsyncMock())
    scripts = sandbox(client, None)
    call = function_call(
        "run_skill_script",
        {"skill_name": skill.name, "path": HELPER, "args": []},
        call_id="run",
    )
    model = ScriptedModel([[call], [assistant_message("done")]])
    events: list[ToolEvent] = []
    agent = Agent(
        name="Docs",
        skills=[skill],
        experimental={
            "components": [
                Skills(selected_skills=[skill.name], script_runtime=scripts),
                ToolAudit(events.append),
            ]
        },
        model=model,
    )
    if outcome == "cancel":
        task = asyncio.create_task(Runner.run(agent, "research"))
        await asyncio.wait_for(started.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert [event.phase for event in events] == ["start"]
        assert len(model.calls) == 1
    else:
        await Runner.run(agent, "research")
        assert ("64 KiB" if outcome == "overflow" else "Skill script failed.") in str(
            model.calls[1].input
        )
        assert "private details" not in str(model.calls[1].input)
    session.aclose.assert_awaited_once()
    client.delete.assert_awaited_once_with(session)


@pytest.mark.asyncio
async def test_resume_pins_sandbox_staging_policy(skill: Skill) -> None:
    session = scripted_sandbox_session(
        [{"method": "exec", "result": ExecResult(stdout=b"ok", stderr=b"", exit_code=0)}]
    )
    client = Mock(backend_id="test", create=AsyncMock(return_value=session), delete=AsyncMock())
    target = replace(sandbox(client, [HELPER, OTHER]), needs_approval=True)
    call = function_call(
        "run_skill_script",
        {"skill_name": skill.name, "path": HELPER, "args": []},
        call_id="run",
    )
    model = ScriptedModel([[call], [assistant_message("done")]])
    agent = Agent(
        name="Docs",
        skills=[skill],
        experimental={"components": [Skills(selected_skills=[skill.name], script_runtime=target)]},
        model=model,
    )
    state = (await Runner.run(agent, "run")).to_state()
    state.approve(state.get_interruptions()[0])
    saved = state.to_string()
    # The same entry points with no allowlist would also stage scripts/notes.txt.
    broader = agent.clone(
        experimental={
            "components": [
                Skills(
                    selected_skills=[skill.name],
                    script_runtime=replace(target, allowed_scripts=None),
                )
            ]
        }
    )
    with pytest.raises(UserError, match="pinned skill"):
        await RunState.from_string(broader, saved)
    client.create.assert_not_called()
    await Runner.run(agent, await RunState.from_string(agent, saved))
    assert "scripts/notes.txt" not in client.create.call_args.kwargs["manifest"].entries
    assert len(session.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("revoke", ["dispatch", "startup"])
async def test_revoked_sibling_blocks_sandbox_execution(skill: Skill, revoke: str) -> None:
    allowed = True
    store = SkillStore(tenant="team", principal="operator", authorize=lambda *_: allowed)
    session = AsyncMock()
    client = Mock(backend_id="test", create=AsyncMock(return_value=session), delete=AsyncMock())

    def on_start(*_: Any) -> None:
        nonlocal allowed
        allowed = False

    # The provider can suspend while staging a package.
    if revoke == "startup":
        session.start.side_effect = on_start
    audit = ToolAudit(
        lambda event: on_start() if revoke == "dispatch" and event.phase == "start" else None
    )
    with store.activate():
        sibling = store.defer(
            name="other", description="Other", origin="docs", revision="1", fetch=AsyncMock()
        )
        target = sandbox(client, None)
        call = function_call(
            "run_skill_script",
            {"skill_name": skill.name, "path": HELPER, "args": []},
            call_id="run",
        )
        model = ScriptedModel([[call], [assistant_message("done")]])
        agent = Agent(
            name="Docs",
            skills=[skill, sibling],
            experimental={
                "components": [Skills(selected_skills=[skill.name], script_runtime=target), audit]
            },
            model=model,
        )
        with pytest.raises(UserError, match="access denied"):
            await Runner.run(agent, "run")
    session.exec.assert_not_called()
    if revoke == "dispatch":
        client.create.assert_not_called()
    else:
        session.aclose.assert_awaited_once()
        client.delete.assert_awaited_once_with(session)


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["close", "delete"])
async def test_cancellation_waits_for_sandbox_release(skill: Skill, stage: str) -> None:
    # Cancel the runner callback itself so the exact cleanup suspension is deterministic.
    entered = asyncio.Event()
    resume = asyncio.Event()
    completed: list[str] = []

    async def release(step: str) -> None:
        if step == stage:
            entered.set()
            await resume.wait()
        completed.append(step)

    async def close() -> None:
        await release("close")

    async def delete(session: Any) -> None:
        await release("delete")

    session = AsyncMock()
    session.exec.return_value = ExecResult(stdout=b"ok", stderr=b"", exit_code=0)
    session.aclose.side_effect = close
    client = Mock(backend_id="test", create=AsyncMock(return_value=session), delete=delete)
    target = sandbox(client, None)

    async def invoke() -> str:
        return await target.runner(skill, HELPER, [], lambda: None)

    task = asyncio.create_task(invoke())
    await asyncio.wait_for(entered.wait(), timeout=5)
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()
    resume.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert completed == ["close", "delete"]


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["direct", "nested", "reader", "worker"])
async def test_runner_waits_for_script_deletion_on_cancel(skill: Skill, entry: str) -> None:
    # The outer Runner normally allows cancelled function tools to drain in the background.
    # Gate deletion across both the caller loop and the synchronous tool worker.
    loop = asyncio.get_running_loop()
    deleting = asyncio.Event()
    resume: Future[None] = Future()
    deleted = Event()
    worker_done = asyncio.Event()

    async def delete(session: Any) -> None:
        loop.call_soon_threadsafe(deleting.set)
        await asyncio.wrap_future(resume)
        deleted.set()

    session = AsyncMock()
    session.exec.return_value = ExecResult(stdout=b"ok", stderr=b"", exit_code=0)
    client = Mock(backend_id="test", create=AsyncMock(return_value=session), delete=delete)
    scripts = sandbox(client, None)
    call = function_call(
        "run_skill_script",
        {"skill_name": skill.name, "path": HELPER, "args": []},
        call_id="run",
    )
    # A synchronous worker may try another invocation after parent cancellation.
    late = function_call(
        "run_skill_script",
        {"skill_name": skill.name, "path": HELPER, "args": []},
        call_id="late",
    )
    model = ScriptedModel(
        [[call], *([[late]] if entry == "worker" else []), [assistant_message("done")]]
    )
    agent = Agent(
        name="Docs",
        skills=[skill],
        experimental={"components": [Skills(selected_skills=[skill.name], script_runtime=scripts)]},
        model=model,
    )
    if entry in ("nested", "worker"):
        child = agent

        @tool
        def consult(input: str) -> str:
            """Look up documentation in a synchronous tool."""
            worker_loop = asyncio.new_event_loop()
            asyncio.set_event_loop(worker_loop)
            try:
                return str(Runner.run_sync(child, input).final_output)
            finally:
                asyncio.set_event_loop(None)
                worker_loop.close()
                loop.call_soon_threadsafe(worker_done.set)

        lookup = (
            consult
            if entry == "worker"
            else child.as_tool(tool_name="consult", tool_description="Look up documentation.")
        )
        parent = ScriptedModel([[function_call("consult", {"input": "run"}, call_id="child")]])
        agent = Agent(name="Parent", tools=[lookup], model=parent)

    async def consume() -> None:
        if entry == "reader":
            async for _ in Runner.run_streamed(agent, "run").stream_events():
                pass
        else:
            await Runner.run(agent, "run")

    task = asyncio.create_task(consume())
    await asyncio.wait_for(deleting.wait(), timeout=5)
    task.cancel()
    try:
        done, _ = await asyncio.wait({task}, timeout=0.05)
        assert not done
    finally:
        resume.set_result(None)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=5)
    assert deleted.is_set()
    if entry == "worker":
        # Cancellation cannot stop an already running synchronous callback.
        await asyncio.wait_for(worker_done.wait(), timeout=5)
        assert len(model.calls) == 3
        assert "Skill script failed." in str(model.calls[-1].input)
        client.create.assert_awaited_once()
    else:
        assert len(model.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["task", "thread", "late_thread"])
async def test_detached_script_job_owns_its_own_cleanup(skill: Skill, mode: str) -> None:
    # A job submitted by application code can share context without joining the parent run.
    loop = asyncio.get_running_loop()
    deleting = asyncio.Event()
    release: Future[None] = Future()
    start = asyncio.Event()

    async def delete(session: Any) -> None:
        loop.call_soon_threadsafe(deleting.set)
        await asyncio.wrap_future(release)

    session = AsyncMock()
    session.exec.return_value = ExecResult(stdout=b"ok", stderr=b"", exit_code=0)
    client = Mock(backend_id="test", create=AsyncMock(return_value=session), delete=delete)
    script_runtime = sandbox(client, None)
    call = function_call(
        "run_skill_script",
        {"skill_name": skill.name, "path": HELPER, "args": []},
        call_id="run",
    )
    child = Agent(
        name="Worker",
        skills=[skill],
        experimental={
            "components": [Skills(selected_skills=[skill.name], script_runtime=script_runtime)]
        },
        model=ScriptedModel([[call], [assistant_message("complete")]]),
    )
    jobs: list[asyncio.Task[Any]] = []

    def worker() -> Any:
        worker_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(worker_loop)
        try:
            return Runner.run_sync(child, "run")
        finally:
            asyncio.set_event_loop(None)
            worker_loop.close()

    async def background() -> Any:
        await start.wait()
        if mode == "task":
            return await Runner.run(child, "run")
        return await asyncio.to_thread(worker)

    @tool
    async def submit() -> str:
        jobs.append(asyncio.create_task(background()))
        if mode != "late_thread":
            start.set()
            await deleting.wait()
        return "queued"

    parent = Agent(
        name="Desk",
        tools=[submit],
        tool_use_behavior="stop_on_first_tool",
        model=ScriptedModel([[function_call("submit", {}, call_id="submit")]]),
    )
    task = asyncio.create_task(Runner.run(parent, "submit"))
    try:
        done, _ = await asyncio.wait({task}, timeout=5)
        assert task in done and task.result().final_output == "queued"
        assert not jobs[0].done()
    finally:
        start.set()
        release.set_result(None)
        await asyncio.gather(task, *jobs)
    assert deleting.is_set()
    assert jobs[0].result().final_output == "complete"
