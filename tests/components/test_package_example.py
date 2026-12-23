"""Exercise the package example through ordinary model, handoff and approval paths."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from typing import Any

import pytest

from agents import Agent, Runner, RunState, ToolCallOutputItem, UserError
from agents.components import Skill
from agents.testing import ScriptedModel, assistant_message, function_call
from examples.components import package as demo


def snapshot(source: str = "registration") -> demo.Package:
    return demo.Package(
        Skill(
            "status",
            description="Check registration",
            markdown="Prepare event badges.",
            source=source,
        ),
        (
            (demo.SCRIPT, demo.QUERY),
            (demo.LAYOUT, "Admit {count}"),
            ("reference/nested/rules.txt", "a" * demo.PAGE + "exit"),
            ("assets/card.bin", b"opaque-secret"),
            *((f"assets/{i}.txt", str(i)) for i in range(11)),
        ),
        index=True,
    )


def read(p: demo.Package, path: str, offset: int = 0):
    return function_call(
        "read_skill_resource",
        {"revision": p.revision, "path": path, "offset": offset},
        call_id=f"{path}-{offset}",
    )


async def test_read_binding_pages_and_private_attachments() -> None:
    p = snapshot()
    other = snapshot("other")
    assert demo.resource_tools(demo.Package(p.skill, ())) == []
    with pytest.raises(ValueError, match="relative"):
        replace(p, files=(("../secret", "outside"),))
    path = "reference/nested/rules.txt"
    calls = [
        function_call("read_skill", {"skill_name": "registration:status"}, call_id="body"),
        read(p, "."),
        read(p, ".", 10),
        read(p, path),
        read(p, path, demo.PAGE),
        read(p, "assets/card.bin"),
        read(p, "../x"),
        read(p, demo.SCRIPT),
    ]
    model = ScriptedModel([[c] for c in calls] + [[assistant_message("ok")]])
    job = demo.BadgeJob(allowed=True)
    agent = Agent(
        name="Desk",
        model=model,
        skills=[p.document, other.document],
        tools=[*demo.resource_tools(p, other), job.bind(p, 3)],
    )
    result = await Runner.run(agent, "Inspect only")
    outputs = [i.output for i in result.new_items if isinstance(i, ToolCallOutputItem)]
    assert p.revision in outputs[0] and other.revision not in outputs[0]
    assert json.loads(outputs[1])["next_offset"] == 5
    assert "reference/nested/rules.txt" in json.loads(outputs[2])["text"]
    assert json.loads(outputs[3])["next_offset"] == demo.PAGE
    assert json.loads(outputs[4])["text"] == "exit"
    assert json.loads(outputs[4])["next_offset"] is None
    assert "Application-only" in outputs[5] and "Unknown" in outputs[6]
    assert "opaque-secret" not in str(model.calls[-1].input)
    assert json.loads(outputs[7])["text"] == demo.QUERY and not job.events
    changed = replace(p, files=((path, "changed"),))
    revised = agent.clone(
        skills=[changed.document],
        model=ScriptedModel([[read(p, path, demo.PAGE)], [assistant_message("done")]]),
    )
    resumed = await Runner.run(revised, "continue")
    assert "Unavailable revision" in str(resumed.to_input_list())


async def test_handoff_retains_history_without_granting_access() -> None:
    p = snapshot()
    model = ScriptedModel(
        [
            [read(p, demo.LAYOUT)],
            [function_call("transfer_to_next", {}, call_id="handoff")],
            [read(p, demo.SCRIPT)],
            [assistant_message("done")],
        ]
    )
    recipient = Agent(name="Next", model=model, tools=demo.resource_tools(p))
    agent = Agent(
        name="Desk",
        model=model,
        skills=[p.document],
        tools=demo.resource_tools(p),
        handoffs=[recipient],
    )
    result = await Runner.run(agent, "inspect")
    assert result.last_agent is recipient
    assert "Admit" in str(model.calls[-1].input)
    assert "Unavailable revision" in str(model.calls[-1].input)
    assert "SELECT replace" not in str(model.calls[-1].input)


@pytest.mark.parametrize("mode", ["approve", "deny", "revoke", "quantity", "changed"])
async def test_approved_operation_is_pinned(mode: str) -> None:
    p = snapshot()
    job = demo.BadgeJob(allowed=True)
    operation = job.bind(p, 3)
    model = ScriptedModel(
        [
            [
                function_call(
                    operation.name, {"quantity": 4 if mode == "quantity" else 3}, call_id="batch"
                )
            ],
            [assistant_message("done")],
            [assistant_message("done")],
        ]
    )
    agent = Agent(name="Desk", model=model, skills=[p.document], tools=[operation])
    pending = await Runner.run(agent, "render")
    saved = pending.to_state().to_string()
    assert not job.events
    if mode == "changed":
        replacement = replace(p, files=((demo.SCRIPT, demo.QUERY), (demo.LAYOUT, "Other {count}")))
        agent = agent.clone(skills=[replacement.document], tools=[job.bind(replacement, 3)])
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
    task = asyncio.create_task(job.execute("Admit {count}", 3))
    await started.wait()
    if mode == "cancelled":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        await task
    assert closed.is_set() and job.artifact is None
    assert job.events == ["started", mode]
