from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from agents import Agent, RunConfig, Runner, UserError, handoff
from agents.components import Skill
from agents.decorators import tool
from agents.experimental.components import ToolAudit, ToolEvent
from agents.sandbox import Manifest, SandboxAgent
from agents.sandbox.capabilities import (
    Capability,
    LazySkillSource,
    Shell,
    Skill as WorkspaceSkill,
    SkillMetadata,
    Skills,
)
from agents.testing import ScriptedModel, assistant_message, function_call, scripted_sandbox_session


@pytest.mark.asyncio
@pytest.mark.parametrize("selection", ["default", "shell", "empty"])
async def test_bridge_refresh(selection: str) -> None:
    base = SandboxAgent(name="Desk", instructions="Follow policy")
    if selection == "shell":
        base = base.clone(capabilities=[Shell()])
    elif selection == "empty":
        base = base.clone(capabilities=[])

    events: list[ToolEvent] = []
    config = RunConfig(sandbox={"session": scripted_sandbox_session()})
    control = ScriptedModel([[assistant_message("baseline")]])
    await Runner.run(base.clone(model=control), "hello", run_config=config)
    expected = [t.name for t in control.calls[0].tools]
    assert ("exec_command" in expected) == (selection != "empty")
    assert ("apply_patch" in expected) == (selection == "default")
    model = ScriptedModel(
        [
            [function_call("read_skill", {"skill_name": "policy"}, call_id="policy")],
            [assistant_message("done")],
        ]
    )
    agent = base.clone(
        model=model,
        skills=[Skill("policy", description="Refund rules", markdown="refund-marker")],
        experimental={"components": [ToolAudit(events.append)]},
    )
    session = scripted_sandbox_session()
    result = Runner.run_streamed(agent, "hello", run_config=RunConfig(sandbox={"session": session}))
    async for _ in result.stream_events():
        pass
    assert result.last_agent is agent
    for call in model.calls:
        assert [t.name for t in call.tools] == [*expected, "read_skill"]
        prompt = call.system_instructions or ""
        assert prompt.count("Refund rules") == 1
        assert (
            prompt.index("Follow policy")
            < prompt.index("Refund rules")
            < prompt.index("# Filesystem")
        )
        assert call.model_settings == control.calls[0].model_settings
    assert "refund-marker" in str(model.calls[1].input)
    assert [event.phase for event in events] == ["start", "end"]
    assert not agent.tools and not session.calls


class WorkspaceSource(LazySkillSource):
    name: str = "local"

    def list_skill_metadata(self, **kwargs: Any) -> list[SkillMetadata]:
        return [SkillMetadata(self.name, "Workspace guide", Path(".agents") / self.name)]

    async def load_skill(self, *, skill_name: str, **kwargs: Any) -> dict[str, str]:
        return {"status": "loaded", "path": f".agents/{skill_name}", "skill_name": skill_name}


@pytest.mark.asyncio
async def test_workspace_delivery_and_direct_delivery() -> None:
    model = ScriptedModel(
        [
            [function_call("load_skill", {"skill_name": "local"}, call_id="stage")],
            [function_call("read_skill", {"skill_name": "policy"}, call_id="read")],
            [assistant_message("done")],
        ]
    )
    agent = SandboxAgent(
        name="Desk",
        model=model,
        skills=[Skill("policy", description="Check policy", markdown="direct-marker")],
        capabilities=[Shell(), Skills(lazy_from=WorkspaceSource())],
    )
    await Runner.run(
        agent, "help", run_config=RunConfig(sandbox={"session": scripted_sandbox_session()})
    )
    assert ".agents/local" in str(model.calls[1].input)
    assert "direct-marker" not in str(model.calls[1].input)
    assert "direct-marker" in str(model.calls[2].input)
    assert [t.name for t in model.calls[0].tools] == ["exec_command", "load_skill", "read_skill"]


@pytest.mark.asyncio
async def test_reject_workspace_overlap_before_model_call() -> None:
    model = ScriptedModel()
    agent = SandboxAgent(
        name="Desk",
        model=model,
        skills=[Skill("local", description="Direct", markdown="marker")],
        capabilities=[Skills(lazy_from=WorkspaceSource())],
    )
    with pytest.raises(UserError, match="overlap"):
        await Runner.run(
            agent, "help", run_config=RunConfig(sandbox={"session": scripted_sandbox_session()})
        )
    with pytest.raises(UserError, match="overlap"):
        agent.clone(
            capabilities=[
                Skills(skills=[WorkspaceSkill(name="local", description="Guide", content="test")])
            ]
        )
    assert not model.calls


@pytest.mark.asyncio
async def test_custom_capability_keeps_its_bound_instance() -> None:
    class Stateful(Capability):
        type: str = "stateful"
        turns: int = 0

        def process_context(self, context: Any) -> Any:
            assert self.session is not None
            self.turns += 1
            return context

        async def instructions(self, manifest: Any) -> str:
            return f"Bound turn {self.turns}"

    custom = Stateful()
    model = ScriptedModel(
        [
            [function_call("read_skill", {"skill_name": "policy"}, call_id="read")],
            [assistant_message("done")],
        ]
    )
    agent = SandboxAgent(
        name="Desk",
        model=model,
        skills=[Skill("policy", description="Check", markdown="marker")],
        capabilities=[custom],
    )
    await Runner.run(
        agent,
        [{"role": "user", "content": "help"}],
        run_config=RunConfig(sandbox={"session": scripted_sandbox_session()}),
    )
    assert "Bound turn 1" in str(model.calls[0].system_instructions)
    assert "Bound turn 2" in str(model.calls[1].system_instructions)
    assert custom.turns == 0 and custom.session is None


@pytest.mark.asyncio
@pytest.mark.parametrize("conflict", ["workspace", "tool", "handoff"])
async def test_mutated_declarations_fail_before_sandbox_creation(conflict: str) -> None:
    # A scripted session cannot observe the provider's creation boundary.
    from tests.sandbox._runtime_fakes import _FakeClient, _FakeSession, _sandbox_run_config

    @tool
    def read_skill() -> str:
        return "unrelated"

    capabilities: list[Capability] = []
    model = ScriptedModel()
    agent = SandboxAgent(
        name="Desk",
        model=model,
        capabilities=capabilities,
        skills=[Skill("policy", description="Direct", markdown="marker")],
    )
    if conflict == "workspace":
        capabilities.append(
            Skills(skills=[WorkspaceSkill(name="policy", description="Guide", content="test")])
        )
    elif conflict == "handoff":
        agent.handoffs.append(handoff(Agent(name="Worker"), tool_name_override="read_skill"))
    else:
        agent.tools.append(read_skill)
    client = _FakeClient(_FakeSession(Manifest(root="/workspace")))
    with pytest.raises(UserError, match="overlap|conflicts"):
        await Runner.run(agent, "help", run_config=_sandbox_run_config(client))
    assert client.create_kwargs is None
    assert not model.calls


@pytest.mark.asyncio
async def test_handoff_predicate_sees_public_sandbox_declarations() -> None:
    seen: list[Agent[Any]] = []

    def enabled(ctx: Any, current: Agent[Any]) -> bool:
        seen.append(current)
        return bool(
            current.skills and current.experimental and current.experimental.get("components")
        )

    model = ScriptedModel([[assistant_message("ready")]])
    agent = SandboxAgent(
        name="Desk",
        model=model,
        capabilities=[],
        skills=[Skill("policy", description="Direct", markdown="marker")],
        experimental={"components": [ToolAudit(print)]},
        handoffs=[
            handoff(Agent(name="Worker"), is_enabled=enabled),
            handoff(Agent(name="Off"), tool_name_override="read_skill", is_enabled=False),
        ],
    )
    await Runner.run(
        agent, "help", run_config=RunConfig(sandbox={"session": scripted_sandbox_session()})
    )
    assert seen and all(current is agent for current in seen)
    assert [h.agent_name for h in model.calls[0].handoffs] == ["Worker"]


async def test_concurrent_sandbox_setup_failure_leaves_other_binding_alive() -> None:
    import asyncio

    # Scripted sessions do not expose the provider deletion or shutdown counters.
    from tests.sandbox._runtime_fakes import _FakeClient, _FakeSession, _sandbox_run_config

    entered = asyncio.Event()
    release = asyncio.Event()
    owned = _FakeSession(Manifest(root="/workspace"))
    client = _FakeClient(owned)
    borrowed = _FakeSession(Manifest(root="/workspace"))

    class Gate(Capability):
        type: str = "gate"

        async def instructions(self, manifest: Any) -> str:
            if entered.is_set() and not release.is_set():
                raise ValueError("setup failed")
            session = self.session
            entered.set()
            await asyncio.wait_for(release.wait(), timeout=5)
            assert session is not None and self.session is session
            return "Borrowed session"

    events: list[ToolEvent] = []
    model = ScriptedModel(
        [
            [function_call("read_skill", {"skill_name": "policy"}, call_id="ok")],
            [assistant_message("done")],
        ]
    )
    agent = SandboxAgent(
        name="Desk",
        model=model,
        capabilities=[Gate()],
        skills=[Skill("policy", description="Returns", markdown="refund-marker")],
        experimental={"components": [ToolAudit(events.append)]},
    )
    survivor = asyncio.create_task(
        Runner.run(agent, "help", run_config=RunConfig(sandbox={"session": borrowed}))
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        with pytest.raises(RuntimeError, match="cannot be reused concurrently"):
            await Runner.run(agent, "help", run_config=_sandbox_run_config(client))
        assert client.create_kwargs is None
        with pytest.raises(ValueError, match="setup failed"):
            await Runner.run(agent.clone(), "help", run_config=_sandbox_run_config(client))
    finally:
        release.set()
        await survivor
    assert owned.stop_calls == owned.shutdown_calls == client.delete_calls == 1
    assert borrowed.stop_calls == borrowed.shutdown_calls == 0
    assert [e.phase for e in events] == ["start", "end"]
    assert "refund-marker" in str(model.calls[-1].input)
    assert all([t.name for t in call.tools] == ["read_skill"] for call in model.calls)
