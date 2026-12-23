"""Test script dispatch through discovery, approval, handoffs and restored state."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest

from agents import Agent, RunConfig, Runner, RunState, ToolCallOutputItem, UserError
from agents.components import Plugin, ScriptRuntime, Skill, Skills, SkillStore, ToolAudit, ToolEvent
from agents.decorators import tool
from agents.sandbox import SandboxAgent
from agents.testing import ScriptedModel, assistant_message, function_call, scripted_sandbox_session
from tests.components.test_distribution import BODY, FILES, bundle

PATH = "scripts/report.py"
FILES_WITH_SCRIPT = {"SKILL.md": BODY, PATH: "source", "assets/card.txt": "data"}


def snapshot() -> Skill:
    return Skill.from_zip(bundle(FILES_WITH_SCRIPT), allow_scripts=True)


async def echo(skill: Skill, path: str, args: list[str], check_access: Callable[[], None]) -> str:
    return skill.resource_bytes(path).decode()


def call(name: str, *, path: str = PATH, call_id: str = "script") -> Any:
    return function_call(
        "run_skill_script",
        {"skill_name": name, "path": path, "args": []},
        call_id=call_id,
    )


def test_registration_is_explicit_and_bound_to_one_active_snapshot() -> None:
    skill = snapshot()
    allowed = [PATH]
    target = ScriptRuntime(
        extensions=[".py"], runtime_id="sandbox", runner=echo, allowed_scripts=allowed
    )
    allowed.clear()
    assert target.paths(skill) == (PATH,)
    with pytest.raises(UserError, match="scripts/"):
        replace(target, allowed_scripts=["assets/card.txt"])
    with pytest.raises(UserError, match="scripts/"):
        replace(target, allowed_scripts=["scripts/../assets/card.txt"])
    agent = Agent(
        name="Desk", skills=[skill], experimental={"components": [Skills(script_runtime=target)]}
    )
    with pytest.raises(UserError, match="one explicit"):
        agent.clone(
            experimental={
                "components": [Skills(script_runtime=target), Skills(script_runtime=target)]
            }
        )

    @tool
    def run_skill_script() -> str:
        return "unrelated"

    with pytest.raises(UserError, match="conflicts"):
        agent.clone(tools=[run_skill_script])


@pytest.mark.asyncio
@pytest.mark.parametrize("sandbox", [False, True])
async def test_script_approval_preserves_completed_reads_and_audit(sandbox: bool) -> None:
    plugin = Plugin.from_zip(
        bundle({**FILES, "skills/status/" + PATH: "report"}), allow_scripts=True
    )
    skill = plugin.skills[0]
    target = ScriptRuntime(extensions=[".py"], needs_approval=True, runtime_id="test", runner=echo)
    events: list[ToolEvent] = []
    model = ScriptedModel(
        [
            [function_call("read_skill", {"skill_name": "status"}, call_id="body")],
            [
                function_call("read_skill", {"skill_name": "status"}, call_id="again"),
                call(skill.name),
            ],
            [assistant_message("done")],
        ]
    )
    build = SandboxAgent if sandbox else Agent
    agent = build(
        name="Desk",
        plugins=[plugin],
        model=model,
        experimental={"components": [Skills(script_runtime=target), ToolAudit(events.append)]},
    )

    def config() -> RunConfig:
        return RunConfig(sandbox={"session": scripted_sandbox_session()} if sandbox else None)

    result = await Runner.run(agent, "Run the report", run_config=config())
    assert "Use skill_name status" in str(model.calls[1].input)
    assert not any(event.tool_name == "run_skill_script" for event in events)
    if sandbox:
        state = result.to_state()
    else:
        saved = result.to_state().to_string()
        assert "scripts/report.py" in saved
        for replacement in [
            agent.clone(experimental=None),
            agent.clone(
                experimental={
                    "components": [Skills(script_runtime=replace(target, runtime_id="other"))]
                }
            ),
        ]:
            with pytest.raises(UserError, match="pinned skill"):
                await RunState.from_string(replacement, saved)
        state = await RunState.from_string(agent, saved)
    (request,) = state.get_interruptions()
    state.approve(request)
    result = await Runner.run(agent, state, run_config=config())
    assert result.final_output == "done"
    assert [e.call_id for e in events if e.phase == "start"] == ["body", "again", "script"]
    assert [e.phase for e in events if e.call_id == "script"] == ["start", "end"]
    outputs = [item.output for item in result.new_items if isinstance(item, ToolCallOutputItem)]
    assert len(outputs) == 3 and outputs[-1] == "report"


@pytest.mark.asyncio
async def test_script_source_and_history_do_not_grant_execution_after_handoff() -> None:
    skill = snapshot()
    target = ScriptRuntime(extensions=[".py"], runner=echo, runtime_id="original")
    model = ScriptedModel(
        [
            [function_call("read_skill", {"skill_name": "status"}, call_id="body")],
            [function_call("transfer_to_next", {}, call_id="transfer")],
            [assistant_message("done")],
        ]
    )
    next_agent = Agent(name="Next", model=model, skills=[skill])
    agent = Agent(
        name="Desk",
        skills=[skill],
        model=model,
        handoffs=[next_agent],
        experimental={"components": [Skills(script_runtime=target)]},
    )
    result = await Runner.run(agent, "inspect")
    assert result.last_agent is next_agent
    assert "Use skill_name status" in str(model.calls[-1].input)
    assert "run_skill_script" in [t.name for t in model.calls[0].tools]
    assert "run_skill_script" not in [t.name for t in model.calls[-1].tools]
    assert not result.interruptions


@pytest.mark.asyncio
async def test_script_rechecks_deferred_access_before_resume() -> None:
    allowed = True
    ran = False
    store = SkillStore(tenant="team", principal="operator", authorize=lambda *_: allowed)

    async def fetch(revision: str) -> str:
        return BODY

    async def execute(
        skill: Skill, path: str, args: list[str], check_access: Callable[[], None]
    ) -> str:
        nonlocal ran
        ran = True
        return "done"

    with store.activate():
        skill = store.defer(
            name="status",
            description="Check refunds",
            origin="docs",
            revision="1",
            resources={PATH: b"source"},
            allow_scripts=True,
            fetch=fetch,
        )
        target = ScriptRuntime(
            extensions=[".py"], needs_approval=True, runner=execute, runtime_id="pinned"
        )
        agent = Agent(
            name="Desk",
            skills=[skill],
            model=ScriptedModel(
                [
                    [function_call("read_skill", {"skill_name": "status"}, call_id="read")],
                    [call(skill.name)],
                ]
            ),
            experimental={"components": [Skills(script_runtime=target)]},
        )
        pending = await Runner.run(agent, "run")
        state = pending.to_state()
        saved = state.to_string()
        allowed = False
        with pytest.raises(UserError, match="access denied"):
            await RunState.from_string(agent, saved)
        state.approve(state.get_interruptions()[0])
        with pytest.raises(UserError, match="access denied"):
            await Runner.run(agent, state)
        assert not ran


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["path", "failure", "cancel"])
async def test_script_failure_boundary(mode: str) -> None:
    started = asyncio.Event()
    closed = asyncio.Event()

    async def execute(
        skill: Skill, path: str, args: list[str], check_access: Callable[[], None]
    ) -> str:
        started.set()
        try:
            if mode == "cancel":
                await asyncio.Event().wait()
            raise RuntimeError("private runner details")
        finally:
            closed.set()

    skill = snapshot()
    target = ScriptRuntime(extensions=[".py"], runner=execute, runtime_id="test")
    model = ScriptedModel(
        [
            [function_call("read_skill", {"skill_name": "status"}, call_id="read")],
            [call(skill.name, path="../other" if mode == "path" else PATH)],
            [assistant_message("done")],
        ]
    )
    agent = Agent(
        name="Desk",
        skills=[skill],
        model=model,
        experimental={"components": [Skills(script_runtime=target)]},
    )
    if mode == "cancel":
        task = asyncio.create_task(Runner.run(agent, "run"))
        await asyncio.wait_for(started.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert closed.is_set()
    else:
        result = await Runner.run(agent, "run")
        assert started.is_set() == (mode == "failure")
        assert "private runner details" not in str(result.to_input_list())
        assert ("Unknown script" if mode == "path" else "Skill script failed") in str(
            model.calls[-1].input
        )


@pytest.mark.asyncio
async def test_skills_defaults_overrides_and_read_only_sibling() -> None:
    calls: list[tuple[str, str]] = []

    def runtime(name: str) -> ScriptRuntime:
        async def execute(
            skill: Skill, path: str, args: list[str], check_access: Callable[[], None]
        ) -> str:
            calls.append((name, skill.source))
            if name == "restricted":
                raise RuntimeError("unavailable")
            return "completed"

        return ScriptRuntime(extensions=[".py"], runtime_id=name, runner=execute)

    shared = runtime("shared")
    restricted = runtime("restricted")
    data = bundle(FILES_WITH_SCRIPT)
    ordinary = Skill.from_zip(data, source="ordinary")
    private = Skill.from_zip(
        data, source="private", allow_scripts=True, script_runtime=restricted, allow_resources=False
    )
    read_only = Plugin.from_zip(
        bundle({**FILES, "skills/status/" + PATH: "report"}),
        allow_scripts=False,
        allow_resources=True,
    )
    base = Agent(name="Desk", skills=[ordinary, private], plugins=[read_only])
    settings = Skills(
        catalog="compact", allow_resources=False, allow_scripts=True, script_runtime=shared
    )
    model = ScriptedModel(
        [
            [function_call("read_skill", {"skill_name": name + ":status"}, call_id=name)]
            for name in ("ordinary", "private", "returns")
        ]
        + [
            [call("ordinary:status", call_id="default")],
            [call("private:status", call_id="override")],
            [call("status", call_id="wrong")],
            [call("returns:status", call_id="denied")],
            [assistant_message("done")],
        ]
    )
    agent = base.clone(experimental={"components": [settings]}, model=model)
    result = await Runner.run(agent, "Run the reports")
    outputs = [
        str(item.output) for item in result.new_items if isinstance(item, ToolCallOutputItem)
    ]
    assert "list_skills" in [tool.name for tool in model.calls[0].tools]
    assert "skill_name ordinary:status" in outputs[0] and "read_skill_resource" not in outputs[0]
    assert "skill_name private:status" in outputs[1] and "read_skill_resource" not in outputs[1]
    assert "skill_name returns:status" in outputs[2] and "run_skill_script" not in outputs[2]
    assert outputs[3:5] == ["completed", "Skill script failed."]
    assert all("Unknown script" in output for output in outputs[5:])
    assert calls == [("shared", "ordinary"), ("restricted", "private")]


@pytest.mark.asyncio
async def test_runtime_alone_grants_nothing_and_resources_default_to_readable() -> None:
    script_runtime = ScriptRuntime(extensions=[".py"], runtime_id="test", runner=echo)
    data = bundle(FILES_WITH_SCRIPT)
    skill = Skill.from_zip(data)
    with pytest.raises(UserError, match="requires a script_runtime"):
        Skills(allow_scripts=True)
    with pytest.raises(UserError, match="requires allow_scripts"):
        Skill.from_zip(data, script_runtime=script_runtime)
    agent = Agent(name="Desk", skills=[skill])
    for config, expected in [
        (None, ["read_skill", "read_skill_resource"]),
        (Skills(script_runtime=script_runtime), ["read_skill", "read_skill_resource"]),
        (Skills(allow_resources=False), ["read_skill"]),
    ]:
        model = ScriptedModel([[assistant_message("ok")]])
        await Runner.run(
            agent.clone(model=model, experimental={"components": [config] if config else []}),
            "Hello",
        )
        assert [t.name for t in model.calls[0].tools] == expected
    assert skill.resource_bytes(PATH) == b"source"


@pytest.mark.asyncio
async def test_named_followups_require_current_selection_after_handoff() -> None:
    ran: list[str] = []

    async def run(skill: Skill, path: str, args: list[str], check: Callable[[], None]) -> str:
        ran.append(skill.resource_bytes(path).decode())
        return "complete"

    runtime = ScriptRuntime(extensions=[".py"], runner=run, needs_approval=True, runtime_id="test")
    settings = Skills(script_runtime=runtime)
    old = snapshot()
    new = Skill.from_zip(bundle({**FILES_WITH_SCRIPT, PATH: "replacement"}), allow_scripts=True)
    assert old._pin != new._pin and old.name == new.name

    def resource(call_id: str) -> Any:
        return function_call(
            "read_skill_resource",
            {"skill_name": "status", "path": PATH, "offset": 0},
            call_id=call_id,
        )

    model = ScriptedModel(
        [
            [function_call("read_skill", {"skill_name": "status"}, call_id="first")],
            [function_call("transfer_to_next", {}, call_id="transfer")],
            [resource("stale"), call("status", call_id="stale-script")],
            [function_call("read_skill", {"skill_name": "status"}, call_id="second")],
            [resource("current")],
            [call("status")],
            [assistant_message("done")],
        ]
    )
    next_agent = Agent(
        name="Next", skills=[new], model=model, experimental={"components": [settings]}
    )
    agent = Agent(
        name="Desk",
        skills=[old],
        model=model,
        handoffs=[next_agent],
        experimental={"components": [settings]},
    )
    pending = await Runner.run(agent, "Run", run_config=RunConfig(tracing_disabled=True))
    assert not ran
    assert "Unknown package" in str(model.calls[3].input)
    assert "Unknown script" in str(model.calls[3].input)
    assert "replacement" in str(model.calls[5].input)
    assert all(
        secret not in str(model.calls[5].input)
        for secret in (old._pin, new._pin, runtime.script_id(new))
    )
    saved = pending.to_state().to_string()
    with pytest.raises(UserError, match="pinned skill"):
        await RunState.from_string(agent.clone(handoffs=[next_agent.clone(skills=[old])]), saved)
    state = await RunState.from_string(agent, saved)
    (request,) = state.get_interruptions()
    assert request.raw_item.call_id == "script"
    state.approve(request)
    result = await Runner.run(agent, state)
    assert result.final_output == "done" and ran == ["replacement"]


@pytest.mark.asyncio
async def test_parallel_qualified_reads_do_not_select_a_last_package() -> None:
    skills = [
        Skill.from_zip(bundle({**FILES_WITH_SCRIPT, PATH: name}), source=name)
        for name in ("one", "two")
    ]
    model = ScriptedModel(
        [
            [
                function_call("read_skill", {"skill_name": name + ":status"}, call_id=name)
                for name in ("one", "two")
            ],
            [
                function_call(
                    "read_skill_resource",
                    {"skill_name": name, "path": PATH, "offset": 0},
                    call_id="file" + str(i),
                )
                for i, name in enumerate(("two:status", "status", "one:status"))
            ],
            [assistant_message("done")],
        ]
    )
    result = await Runner.run(Agent(name="Desk", model=model, skills=skills), "Read both")
    outputs = [item.output for item in result.new_items if isinstance(item, ToolCallOutputItem)]
    assert '"two"' in outputs[2] and "Unknown package" in outputs[3] and '"one"' in outputs[4]


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
async def test_wrapper_reuse_does_not_select_a_script_in_a_new_run(streamed: bool) -> None:
    from agents import RunContextWrapper

    wrapper = RunContextWrapper(context=None)
    model = ScriptedModel(
        [
            [function_call("read_skill", {"skill_name": "status"}, call_id="first")],
            [assistant_message("done")],
            [call("status", call_id="before-read")],
            [function_call("read_skill", {"skill_name": "status"}, call_id="second")],
            [call("status", call_id="after-read")],
            [assistant_message("done")],
        ]
    )
    runtime = ScriptRuntime(extensions=[".py"], runtime_id="test", runner=echo)
    agent = Agent(
        name="Desk",
        skills=[snapshot()],
        model=model,
        experimental={"components": [Skills(script_runtime=runtime)]},
    )
    first = await Runner.run(agent, "Read", context=wrapper)
    history = first.to_input_list()
    history.append({"role": "user", "content": "Run"})
    if streamed:
        stream = Runner.run_streamed(agent, history, context=wrapper)
        async for _ in stream.stream_events():
            pass
        items = stream.new_items
    else:
        items = (await Runner.run(agent, history, context=wrapper)).new_items
    before, _, after = [item.output for item in items if isinstance(item, ToolCallOutputItem)]
    assert "Unknown script" in before and "call read_skill" in before and "in this run" in before
    assert after == FILES_WITH_SCRIPT[PATH]
