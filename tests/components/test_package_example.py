"""Exercise the package example through ordinary model, handoff and approval paths."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any

import pytest

from agents import Agent, Runner, RunState, UserError
from agents.components import ScriptRuntime, Skill, Skills
from agents.testing import ScriptedModel, assistant_message, function_call
from examples.components import ASSETS
from examples.components.workflows import badge_approval as demo


def registration(job: demo.BadgeJob) -> tuple[Skill, ScriptRuntime]:
    skill = Skill.from_directory(ASSETS / "skills/badges", allow_scripts=True)
    return skill, ScriptRuntime(
        extensions=[".sql"], runner=job.execute, runtime_id="test", needs_approval=True
    )


@pytest.mark.parametrize("mode", ["approve", "deny", "revoke", "quantity", "changed"])
async def test_approved_operation_is_pinned(mode: str) -> None:
    job = demo.BadgeJob(allowed=True)
    skill, target = registration(job)
    args = ["4" if mode == "quantity" else "3"]
    model = ScriptedModel(
        [
            [
                function_call(
                    "run_skill_script",
                    {"skill_name": skill.name, "path": demo.SCRIPT, "args": args},
                    call_id="batch",
                )
            ],
            [assistant_message("done")],
            [assistant_message("done")],
        ]
    )
    agent = Agent(
        name="Desk",
        model=model,
        skills=[skill],
        experimental={"components": [Skills(selected_skills=[skill.name], script_runtime=target)]},
    )
    pending = await Runner.run(agent, "render")
    saved = pending.to_state().to_string()
    assert not job.events
    if mode == "changed":
        replacement = replace(target, needs_approval=False)
        agent = agent.clone(
            experimental={
                "components": [Skills(selected_skills=[skill.name], script_runtime=replacement)]
            }
        )
        with pytest.raises(UserError, match="pinned skill"):
            await RunState.from_string(agent, saved)
        assert not job.events and job.artifact is None
        return
    if mode == "revoke":
        job.allowed = False
    for _ in range(2 if mode == "approve" else 1):
        state = await RunState.from_string(agent, saved)
        (item,) = state.get_interruptions()
        if mode == "deny":
            state.reject(item)
        else:
            state.approve(item)
        await Runner.run(agent, state)
    assert job.events == (["started", "completed"] if mode == "approve" else [])
    assert job.artifact == (b"Admit 3" if mode == "approve" else None)


@pytest.mark.parametrize("mode", ["timeout", "cancelled", "failed"])
async def test_job_cleanup(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    # Control suspension of the application executor without relying on wall-clock time.
    started = asyncio.Event()
    closed = asyncio.Event()

    async def suspended(*args: Any) -> str:
        try:
            started.set()
            if mode == "timeout":
                raise asyncio.TimeoutError
            if mode == "failed":
                return "missing"
            await asyncio.Event().wait()
            return "unexpected"
        finally:
            closed.set()

    monkeypatch.setattr(demo, "render", suspended)
    job = demo.BadgeJob(allowed=True)
    task = asyncio.create_task(job.execute(registration(job)[0], demo.SCRIPT, ["3"], lambda: None))
    await started.wait()
    if mode == "cancelled":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        await task
    assert closed.is_set() and job.artifact is None
    assert job.events == ["started", mode]
