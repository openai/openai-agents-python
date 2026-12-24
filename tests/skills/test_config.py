from __future__ import annotations

from pathlib import Path

import pytest

from agents import Agent, RunContextWrapper, Runner, UserError
from agents.decorators import tool
from agents.plugins import Plugin
from agents.skills import Skill, SkillConfig
from agents.testing import ScriptedModel, assistant_message, function_call


def test_skill_positional_arguments_are_limited_to_primary_inputs() -> None:
    from inspect import Parameter, signature

    from agents.skills import GitSource
    from agents.skills._openai_source import import_skill

    assert signature(import_skill).parameters["version"].default == "default"
    assert signature(Skill.from_openai).parameters["version"].default == "default"
    for factory, positional in (
        (Skill, ["name"]),
        (Plugin, ["name"]),
        (SkillConfig, []),
        (GitSource, []),
        (GitSource.github, ["repo"]),
        (GitSource.archive, ["self", "ref"]),
        (Skill.from_openai, ["skill_id"]),
        (import_skill, ["client", "skill_id"]),
    ):
        parameters = signature(factory).parameters
        assert [
            name for name, param in parameters.items() if param.kind != Parameter.KEYWORD_ONLY
        ] == positional
        assert all(parameters[name].kind == Parameter.POSITIONAL_OR_KEYWORD for name in positional)


def test_public_skill_imports() -> None:
    import agents
    from agents import plugins, skills

    assert set(skills.__all__) == {
        "GitSource",
        "Skill",
        "SkillConfig",
        "SkillConfigDict",
        "ScriptRuntime",
    }
    assert set(plugins.__all__) == {"Plugin", "GitSource"}
    assert agents.Skill is skills.Skill and agents.Plugin is plugins.Plugin
    assert plugins.GitSource is skills.GitSource
    from inspect import signature

    assert "store" not in signature(agents.Skill.from_openai).parameters


def test_agent_skill_fields_follow_released_fields() -> None:
    from dataclasses import fields

    from agents.realtime import RealtimeAgent
    from agents.sandbox import SandboxAgent

    for agent_type in (Agent, SandboxAgent, RealtimeAgent):
        names = [item.name for item in fields(agent_type)]
        expected = ["skills", "plugins"]
        if agent_type is not RealtimeAgent:
            expected.append("skill_config")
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


def test_early_conflicts() -> None:
    model = ScriptedModel()
    base = Agent(name="Desk", model=model)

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
    agent = base.clone(
        skill_config=SkillConfig(catalog="compact"),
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
            skill_config=SkillConfig(catalog="compact"),
            tool_use_behavior="stop_on_first_tool",
        )
        result = await Runner.run(agent, "Can I return this?")
    assert len(warnings) == 1
    assert result.final_output == ("- policy: Check eligibility" if browse else "policy-marker")
    assert len(model.calls) == 1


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


@pytest.mark.parametrize("sandbox", [False, True])
async def test_config_replacement_and_snapshot(sandbox: bool) -> None:
    from agents.sandbox import SandboxAgent
    from agents.skills import SkillConfigDict

    policy = Skill("policy", description="Check eligibility", markdown="Terms", manual_only=True)
    status = Skill("status", description="Track orders", markdown="Status")
    package = Plugin("desk", skills=(policy, status))
    names = ["policy", "desk:policy"]
    config: SkillConfigDict = {"selected_skills": names, "catalog": "compact", "diagnostics": True}
    factory = SandboxAgent if sandbox else Agent
    agent = factory(name="Desk", plugins=[package], skill_config=config)
    twin = agent.clone(skill_config=SkillConfig(**config))
    config.clear()
    names.clear()
    ctx = RunContextWrapper(None)
    expected = await twin.get_system_prompt(ctx)
    assert expected and expected.count("Terms") == 1 and "Track orders" not in expected
    assert await agent.clone().get_system_prompt(ctx) == expected
    assert agent.skill_config == twin.skill_config
    with pytest.raises(UserError, match="without a catalog"):
        agent.clone(plugins=[])
    assert await agent.clone(plugins=[], skill_config=None).get_system_prompt(ctx) is None
    for reset in (
        agent.clone(skill_config=None),
        agent.clone(skill_config={}),
        agent.clone(skill_config={"catalog": "full"}),
    ):
        prompt = await reset.get_system_prompt(ctx)
        assert prompt and "Track orders" in prompt and "Terms" not in prompt
        assert [t.name for t in await reset.get_all_tools(ctx)] == ["read_skill"]
    with pytest.raises(AttributeError, match="clone"):
        agent.skill_config = None


@pytest.mark.parametrize(
    "invalid",
    [
        {"catlog": "compact"},
        {"catalog": "auto"},
        {"selected_skills": "policy"},
        {"diagnostics": 1},
        {"allow_resources": "*"},
        {"allow_scripts": [1]},
        {"script_runtime": {}},
        {"selected_skills": ["*"]},
    ],
)
def test_invalid_settings_rejected_on_construction_and_clone(invalid: dict[str, object]) -> None:
    from typing import Any

    settings: Any = invalid
    with pytest.raises((UserError, TypeError)) as error:
        Agent(name="Desk", skill_config=settings)
    if "catlog" in invalid:
        assert "skill_config" in str(error.value)
    with pytest.raises(type(error.value)):
        Agent(name="Desk").clone(skill_config=settings)


def test_selector_errors_locate_the_setting_without_echoing_inputs() -> None:
    policy = Skill("policy", description="Returns", markdown="body")
    agent = Agent(name="Desk", skills=[policy], plugins=[Plugin("desk", skills=(policy,))])
    with pytest.raises(UserError, match=r"selected_skills\[1\].*ambiguous.*source:name"):
        agent.clone(skill_config={"selected_skills": ["desk:policy", "policy"]})
    with pytest.raises(UserError, match=r"selected_skills\[0\].*unknown") as error:
        agent.clone(skill_config={"selected_skills": ["private-value"]})
    assert "private-value" not in str(error.value)
