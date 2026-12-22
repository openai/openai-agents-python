from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest

from agents import Agent, RunContextWrapper, Runner, UserError
from agents.components import Plugin, Skill
from agents.components.internal.contributions import AgentComponent, Contributions
from agents.decorators import tool
from agents.experimental.components import SkillLoader, ToolEvent
from agents.testing import ScriptedModel, assistant_message, function_call


def test_component_positional_arguments_are_limited_to_primary_inputs() -> None:
    from inspect import Parameter, signature

    from agents.components import Plugin
    from agents.components.internal.openai_source import import_skill
    from agents.components.sources import GitSource

    assert signature(import_skill).parameters["version"].default == "default"
    assert signature(Skill.from_openai).parameters["version"].default == "default"
    for factory, positional in (
        (Skill, ["name"]),
        (Plugin, ["name"]),
        (ToolEvent, ["phase"]),
        (GitSource, []),
        (GitSource.github, ["client", "repo"]),
        (GitSource.archive, ["self", "ref"]),
        (Skill.from_openai, ["client", "skill_id"]),
        (import_skill, ["client", "skill_id"]),
    ):
        parameters = signature(factory).parameters
        assert [
            name for name, param in parameters.items() if param.kind != Parameter.KEYWORD_ONLY
        ] == positional
        assert all(parameters[name].kind == Parameter.POSITIONAL_OR_KEYWORD for name in positional)


def test_public_component_types_are_defined_outside_internal_modules() -> None:
    from agents import components, experimental
    from agents.components import sources
    from agents.experimental import components as builtins

    for module in (components, sources, experimental, builtins):
        for name in module.__all__:
            cls = getattr(module, name)
            assert "internal" not in cls.__module__.split(".")
            assert not cls.__module__.split(".")[-1].startswith("_")


def test_agent_component_fields_follow_released_fields() -> None:
    from dataclasses import fields

    from agents.realtime import RealtimeAgent
    from agents.sandbox import SandboxAgent

    for agent_type in (Agent, SandboxAgent, RealtimeAgent):
        names = [item.name for item in fields(agent_type)]
        expected = ["skills", "plugins"]
        if agent_type is not RealtimeAgent:
            expected.append("experimental")
        assert names[-len(expected) :] == expected


def test_directory_snapshot(tmp_path: Path) -> None:
    document = tmp_path / "SKILL.md"
    document.write_text(
        "---\nname: policy\ndescription: >\n  Check\n  eligibility\n---\nPrivate marker"
    )
    skill = Skill.from_directory(tmp_path)
    document.write_text("---\nname: missing-description\n---")
    assert skill.description == "Check eligibility"
    assert "Private marker" in skill.markdown
    assert "Private marker" not in repr(skill)
    with pytest.raises(UserError):
        Skill.from_directory(tmp_path)
    nested = tmp_path / "nested"
    nested.mkdir()
    (nested / "SKILL.md").symlink_to(document)
    with pytest.raises(UserError, match="regular file"):
        Skill.from_directory(nested)


class Bundle(AgentComponent):
    def __init__(self, events: list[ToolEvent]):
        self.events = events

    def configure(self) -> Contributions:
        return Contributions(loader=SkillLoader("compact"), observers=(self.events.append,))


def test_early_conflicts() -> None:
    model = ScriptedModel()
    base = Agent(name="Desk", model=model)
    for pair in ([Bundle([]), SkillLoader()], [SkillLoader(), Bundle([])]):
        with pytest.raises(UserError, match=r"components\[0\].*components\[1\]"):
            base.clone(experimental={"components": pair})
    with pytest.raises(TypeError, match="component"):
        Agent(name="Desk", experimental={"components": [cast(Any, Contributions())]})

    @tool
    def read_skill() -> str:
        return "another tool"

    policy = Skill("policy", description="Returns", markdown="body")
    assert Agent(
        name="Desk", skills=[{"name": "policy", "description": "Returns", "markdown": "body"}]
    ).skills == (policy,)
    with pytest.raises(UserError, match="conflicts"):
        base.clone(skills=[policy], tools=[read_skill])
    with pytest.raises(UserError, match="Duplicate"):
        base.clone(skills=[policy, policy])
    assert not model.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
async def test_select_and_clone(streamed: bool) -> None:
    model = ScriptedModel(
        [
            [function_call("list_skills", {}, call_id="browse")],
            [function_call("read_skill", {"skill_name": "status"}, call_id="ambiguous")],
            [function_call("read_skill", {"skill_name": "returns:status"}, call_id="right")],
            [assistant_message("done")],
        ]
    )
    skills = [
        Skill("status", description="Check a refund", markdown="refund-marker", source="returns"),
        Skill(
            "status", description="Track delivery", markdown="shipping-marker", source="shipping"
        ),
        Skill("policy", description="Check eligibility", markdown="policy-marker"),
    ]
    base = Agent(name="Desk", instructions="Help", skills=skills, model=model)
    events: list[ToolEvent] = []
    agent = base.clone(
        experimental={"components": [Bundle(events)]},
        instructions=lambda ctx, current: current.name,
        tools=[],
    )
    skills.clear()
    if streamed:
        stream = Runner.run_streamed(agent, "Refund?")
        async for _ in stream.stream_events():
            pass
    else:
        await Runner.run(agent, "Refund?")
    first, listing, ambiguous, selected = model.calls
    assert first.system_instructions and first.system_instructions.startswith("Desk\n")
    assert "Check a refund" not in first.system_instructions
    assert "returns:status" in first.system_instructions
    assert "shipping:status" in first.system_instructions
    assert "standalone:policy" not in first.system_instructions
    assert "Check a refund" in str(listing.input)
    assert "Ambiguous" in str(ambiguous.input)
    assert "marker" not in str(ambiguous.input)
    assert "refund-marker" in str(selected.input)
    assert "shipping-marker" not in str(selected.input)
    assert [t.name for t in selected.tools] == ["read_skill", "list_skills"]
    assert all("marker" not in str(call.system_instructions) for call in model.calls)
    context = RunContextWrapper(context=None)
    assert [t.name for t in await base.get_all_tools(context)] == ["read_skill"]
    assert "Check a refund" in (await base.get_system_prompt(context) or "")
    assert not await agent.clone(skills=[]).get_all_tools(context)
    assert not base.tools
    assert [e.call_id for e in events if e.phase == "end"] == ["browse", "ambiguous", "right"]


@pytest.mark.asyncio
@pytest.mark.parametrize("browse", [False, True])
@pytest.mark.parametrize("packaged", [False, True])
async def test_stop_on_first_tool_returns_the_tool_payload(browse: bool, packaged: bool) -> None:
    skill = Skill("policy", description="Check eligibility", markdown="policy-marker")
    call = (
        function_call("list_skills", {}, call_id="list")
        if browse
        else function_call("read_skill", {"skill_name": "policy"}, call_id="read")
    )
    model = ScriptedModel([[call]])
    with pytest.warns(UserWarning, match="stop_on_first_tool") as warnings:
        agent = Agent(
            name="Desk",
            model=model,
            skills=[] if packaged else [skill],
            plugins=[Plugin("returns", skills=(skill,))] if packaged else [],
            experimental={"components": [SkillLoader("compact")]},
            tool_use_behavior="stop_on_first_tool",
        )
        result = await Runner.run(agent, "Can I return this?")
    assert len(warnings) == 1
    assert result.final_output == ("- policy: Check eligibility" if browse else "policy-marker")
    assert len(model.calls) == 1


@pytest.mark.asyncio
async def test_live_examples_require_service_account(monkeypatch: pytest.MonkeyPatch) -> None:
    from examples.components import (
        package,
        returns_audit,
        sandbox_bridge,
        skill_sources,
        standalone,
    )

    monkeypatch.delenv("OPENAI_API_KEY_SOURCE", raising=False)
    monkeypatch.setattr(Runner, "run", lambda *a, **kw: pytest.fail("Unexpected live run"))
    for example in (standalone, skill_sources, returns_audit, sandbox_bridge, package):
        with pytest.raises(SystemExit, match="service-account"):
            await example.main()


@pytest.mark.parametrize("sandbox", [False, True])
async def test_experimental_snapshot_and_clone(sandbox: bool) -> None:
    from inspect import Parameter, signature

    from agents.experimental import ExperimentalAgentConfig
    from agents.experimental.components import ToolAudit
    from agents.sandbox import SandboxAgent

    build = SandboxAgent if sandbox else Agent
    params = signature(build).parameters
    assert params["experimental"].kind is Parameter.KEYWORD_ONLY
    assert params["skills"].kind is Parameter.KEYWORD_ONLY
    assert "components" not in params
    events: list[ToolEvent] = []
    items = [SkillLoader("compact"), ToolAudit(events.append)]
    config: ExperimentalAgentConfig = {"components": items}
    policy = Skill("policy", description="Check eligibility", markdown="eligible")
    base = build(name="Desk", skills=[policy], experimental=config)
    config.clear()
    items.clear()
    retained = base.clone(name="Retained")
    replaced = base.clone(experimental={"components": [ToolAudit(events.append)]})
    context = RunContextWrapper(context=None)
    for current in (base, retained):
        assert [t.name for t in await current.get_all_tools(context)] == [
            "read_skill",
            "list_skills",
        ]
        assert "Check eligibility" not in (await current.get_system_prompt(context) or "")
    for current in (
        replaced,
        base.clone(experimental=None),
        base.clone(experimental={}),
        base.clone(experimental={"components": []}),
    ):
        assert [t.name for t in await current.get_all_tools(context)] == ["read_skill"]
        assert "Check eligibility" in (await current.get_system_prompt(context) or "")
    assert retained.experimental is not base.experimental
    with pytest.raises(TypeError, match="components"):
        base.clone(components=[])
    with pytest.raises(AttributeError, match="clone"):
        base.experimental = None


def test_experimental_exports_and_invalid_settings() -> None:
    from agents import components
    from agents.experimental import components as experimental
    from agents.sandbox import SandboxAgent

    assert components.__all__ == ["Plugin", "Skill"]
    assert set(experimental.__all__) == {"SkillLoader", "ToolAudit", "ToolEvent"}
    for name in experimental.__all__:
        assert not hasattr(components, name)
    for build in (Agent, SandboxAgent):
        with pytest.raises(UserError, match="Unknown"):
            build(name="Desk", experimental=cast(Any, {"component": []}))
        for invalid in ([], False, {"components": None}, {"components": ""}, {"components": [1]}):
            with pytest.raises(TypeError):
                build(name="Desk", experimental=cast(Any, invalid))
        with pytest.raises(UserError, match="loader"):
            build(name="Desk", experimental={"components": [SkillLoader(), SkillLoader()]})


async def test_skill_warning_only_applies_to_blanket_stops() -> None:
    import warnings

    skill = Skill("policy", description="Returns", markdown="policy-body")
    with warnings.catch_warnings():
        warnings.simplefilter("error", UserWarning)
        Agent(name="Empty", plugins=[Plugin("empty")], tool_use_behavior="stop_on_first_tool")
        for selected in (False, True):
            model = ScriptedModel(
                [
                    [function_call("read_skill", {"skill_name": "policy"}, call_id="one")],
                    [assistant_message("answer")],
                ]
            )
            agent = Agent(name="Desk", skills=[skill], model=model)
            if selected:
                agent = agent.clone(tool_use_behavior={"stop_at_tool_names": ["refund"]})
            assert (await Runner.run(agent, "policy")).final_output == "answer"
            assert "policy-body" in str(model.calls[1].input)
