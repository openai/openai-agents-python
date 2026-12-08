import asyncio
import json
import os

import pytest

from openai_agents.codex import (
    Agent,
    Hook,
    InMemorySessionStorage,
    LocalEnvironment,
    RunError,
    Session,
)


def test_concurrent_sessions_select_personal_home_without_changing_environment(
    mock_model, workspace
):
    original = os.environ["CODEX_HOME"]
    homes = [workspace / "first-home", workspace / "second-home"]
    for index, home in enumerate(homes):
        home.mkdir()
        (home / "AGENTS.md").write_text(f"Personal marker {index}.")
        (home / "config.toml").write_text(f'model = "home-model-{index}"\n')
        skill = home / "skills" / f"skill-{index}" / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text(
            f"---\nname: skill-{index}\ndescription: Catalog marker {index}.\n"
            f"---\nBody marker {index}.\n"
        )
    mock_model.reply("Done.")
    mock_model.reply("Done.")

    async def run():
        agent = Agent(load_config=True, load_user_instructions=True)
        async with (
            agent.session(
                codex_home=homes[0], environment=LocalEnvironment(workspace_directory=workspace)
            ) as first,
            agent.session(
                codex_home=homes[1], environment=LocalEnvironment(workspace_directory=workspace)
            ) as second,
        ):
            await asyncio.gather(first.run("$skill-0"), second.run("$skill-1"))
        assert os.environ["CODEX_HOME"] == original

    asyncio.run(run())
    assert {request["model"] for request in mock_model.requests} == {"home-model-0", "home-model-1"}
    for request in mock_model.requests:
        index = int(request["model"][-1])
        prompt = json.dumps(request["input"])
        assert f"Personal marker {index}." in prompt
        assert f"Catalog marker {index}." in prompt
        assert f"Body marker {index}." in prompt
        assert f"Personal marker {1 - index}." not in prompt
        assert f"Catalog marker {1 - index}." not in prompt
    for home in homes:
        assert sorted(p.name for p in home.iterdir()) == ["AGENTS.md", "config.toml", "skills"]


def test_explicit_home_requires_current_resume_binding_and_is_not_saved(mock_model, tmp_path):
    home = tmp_path / "private-home"
    home.mkdir()
    (home / "AGENTS.md").write_text("Selected personal guidance.")
    current = tmp_path / "current-home"
    current.mkdir()
    (current / "AGENTS.md").write_text("Current personal guidance.")
    storage = InMemorySessionStorage()
    agent = Agent(model="test", load_user_instructions=True)
    mock_model.reply("Done.")
    mock_model.reply("Again.")

    async def run():
        async with agent.session(storage=storage, codex_home=home) as session:
            key = session.id
            result = await session.run("Read.")
            assert str(home) not in result.state.to_json()
        with pytest.raises(RunError, match="codex_home") as error:
            async with agent.session(storage=storage, session_id=key, environment=None):
                pytest.fail("Resume must require trusted home selection.")
        assert error.value.code == "session_bindings_required"
        await agent.run(
            "Again.", storage=storage, session_id=key, environment=None, codex_home=current
        )
        with pytest.raises(RunError, match="agent.session"):
            async with Session.resume(key, storage=storage, codex_home=home):
                pytest.fail("The home does not authorize personal file reads.")

    asyncio.run(run())
    assert "Selected personal guidance." in json.dumps(mock_model.requests[0]["input"])
    assert "Current personal guidance." in json.dumps(mock_model.requests[1]["input"])


def test_invalid_personal_home_never_falls_back_to_other_files(mock_model, tmp_path):
    file = tmp_path / "file"
    file.touch()
    for home in ("", file, tmp_path / "missing"):
        with pytest.raises(ValueError, match="codex_home"):
            asyncio.run(Agent(model="test", load_config=True).run("Read.", codex_home=home))
    assert not mock_model.requests


def test_home_selection_keeps_personal_file_reads_opt_in(mock_model, tmp_path):
    home = tmp_path / "selected"
    home.mkdir()
    (home / "AGENTS.md").write_text("Do not load this personal marker.")
    (home / "config.toml").write_text("invalid TOML")
    mock_model.reply("Done.")
    asyncio.run(Agent(model="test").run("Read.", codex_home=home))
    assert "Do not load this personal marker." not in json.dumps(mock_model.requests[0])


def test_agent_tool_inherits_current_home_without_mutating_reusable_tool(mock_model, tmp_path):
    home = tmp_path / "selected"
    home.mkdir()
    (home / "AGENTS.md").write_text("Selected child guidance.")
    child = Agent(model="test", load_user_instructions=True)
    tool = child.as_tool("specialist", "Ask the specialist.")
    manager = Agent(model="test", tools=[tool])
    mock_model.call("specialist", {"input": "Read guidance."})
    mock_model.reply("Child done.")
    mock_model.reply("Manager done.")
    mock_model.reply("Independent done.")

    async def run():
        await manager.run("Delegate.", codex_home=home)
        await child.run("Independent.")

    asyncio.run(run())
    assert "Selected child guidance." in json.dumps(mock_model.requests[1]["input"])
    assert "Selected child guidance." not in json.dumps(mock_model.requests[-1]["input"])


def test_handoff_inherits_current_home(mock_model, tmp_path):
    home = tmp_path / "selected"
    home.mkdir()
    (home / "AGENTS.md").write_text("Selected handoff guidance.")
    specialist = Agent(name="specialist", model="test", load_user_instructions=True)
    manager = Agent(model="test", handoffs=[specialist])
    mock_model.call("transfer_to_specialist", {})
    mock_model.reply("Done.")
    asyncio.run(manager.run("Transfer.", codex_home=home))
    assert "Selected handoff guidance." in json.dumps(mock_model.requests[-1]["input"])


def test_resume_requires_both_personal_home_and_blocking_hooks(mock_model, workspace, tmp_path):
    from dataclasses import replace

    hook = Hook(event="PreToolUse", command="check", on_failure="block")
    agent = Agent(model="test", hooks=[hook])
    env = LocalEnvironment(workspace_directory=workspace)
    mock_model.reply("Ready.")
    mock_model.reply("Resumed.")

    async def run():
        state = (await agent.run("Start.", environment=env, codex_home=tmp_path)).state
        with pytest.raises(RunError, match="codex_home"):
            await agent.run("Missing home.", environment=env, state=state)
        with pytest.raises(RunError, match="blocking"):
            await replace(agent, hooks=[Hook(event="PreToolUse", command="check")]).run(
                "Downgrade.", environment=env, state=state, codex_home=tmp_path
            )
        assert len(mock_model.requests) == 1
        result = await agent.run("Continue.", environment=env, state=state, codex_home=tmp_path)
        assert result.output_text == "Resumed."

    asyncio.run(run())
