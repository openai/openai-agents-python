import asyncio
import json
import os
from pathlib import Path

import pytest

from openai_agents.codex import (
    Agent,
    InMemorySessionStorage,
    LocalEnvironment,
    Reasoning,
    RunError,
    Session,
)


def test_personal_and_project_guidance_are_independent_user_context(mock_model, workspace):
    home = Path(os.environ["CODEX_HOME"])
    (home / "AGENTS.md").write_text("Personal guidance.")
    (home / "config.toml").write_text("invalid TOML")
    (workspace / ".git").mkdir()
    (workspace / ".git/HEAD").write_text("ref: refs/heads/test\n")
    (workspace / "AGENTS.md").write_text("Root guidance.")
    child = workspace / "app"
    child.mkdir()
    (child / "AGENTS.md").write_text("Nested guidance.")
    local = LocalEnvironment(workspace_directory=child)
    for _ in range(4):
        mock_model.reply("Done.")

    async def run():
        agent = Agent(model="test", instructions="Developer guidance.")
        await agent.run("First", environment=local)
        agent.load_user_instructions = True
        await agent.run("Second", environment=local)
        agent.load_project_instructions = False
        await agent.run("Third", environment=local)
        await agent.run("Fourth")

    asyncio.run(run())
    for i, request in enumerate(mock_model.requests):
        user = json.dumps([item for item in request["input"] if item.get("role") == "user"])
        assert ("Personal guidance." in user) == (i > 0)
        assert ("Root guidance." in user) == (i < 2)
        assert ("Nested guidance." in user) == (i < 2)
        if i == 1:
            assert (
                user.index("Personal guidance.")
                < user.index("Root guidance.")
                < user.index("Nested guidance.")
            )
        assert "Developer guidance." not in user
        assert "Developer guidance." in json.dumps(request)


@pytest.mark.parametrize("trust", [None, "trusted", "untrusted"])
def test_config_defaults_respect_trust_and_python_overrides(mock_model, workspace, trust):
    (workspace / ".git").mkdir()
    (workspace / ".git/HEAD").write_text("ref: refs/heads/test\n")
    (workspace / ".codex").mkdir()
    (workspace / "AGENTS.md").write_text("Workspace guidance.")
    (workspace / ".codex/config.toml").write_text(
        'model_reasoning_effort = "high"\n[agents]\nenabled = false\n'
    )
    home = Path(os.environ["CODEX_HOME"])
    text = 'model = "gpt-6.2-sol"\nmodel_reasoning_effort = "low"\n'
    if trust:
        text += f'[projects.{json.dumps(str(workspace))}]\ntrust_level = "{trust}"\n'
    (home / "config.toml").write_text(text)
    (home / "AGENTS.md").write_text("Private guidance.")
    child = workspace / "app"
    child.mkdir()
    env = LocalEnvironment(workspace_directory=child)
    mock_model.reply("First.")
    mock_model.reply("Second.")

    async def run():
        agent = Agent(load_config=True)
        await agent.run("From files.", environment=env)
        agent.model = "gpt-5.4"
        agent.reasoning = Reasoning(effort="medium")
        agent.subagents = True
        await agent.run("From Python.", environment=env)

    asyncio.run(run())
    first, second = mock_model.requests
    assert first["model"] == "gpt-6.2-sol"
    assert first["reasoning"]["effort"] == ("high" if trust == "trusted" else "low")
    assert ("spawn_agent" in json.dumps(first)) == (trust != "trusted")
    assert second["model"] == "gpt-5.4"
    assert second["reasoning"]["effort"] == "medium"
    assert "spawn_agent" in json.dumps(second)
    for request in mock_model.requests:
        assert ("Workspace guidance." in json.dumps(request)) == (trust != "untrusted")
        assert "Private guidance." not in json.dumps(request)
    assert (home / "config.toml").read_text() == text


def test_stored_file_choices_need_live_permission_to_read_home(mock_model):
    storage = InMemorySessionStorage()
    agent = Agent(model="test", load_user_instructions=True, load_config=True)

    async def run():
        # Missing files are optional.
        async with agent.session(storage=storage) as first:
            key = first.id
        (Path(os.environ["CODEX_HOME"]) / "AGENTS.md").write_text("New personal guidance.")
        with pytest.raises(RunError, match="agent.session") as err:
            async with Session.resume(key, storage=storage):
                pytest.fail("A saved record must not grant access to personal files")
        assert err.value.code == "session_bindings_required"
        mock_model.reply("Ready.")
        await agent.run("Read.", storage=storage, session_id=key, environment=None)
        assert "New personal guidance." in str(mock_model.requests[-1]["input"])

    asyncio.run(run())


def test_config_does_not_change_executor_mcp_tools_or_credential_route(mock_model, workspace):
    import sys

    from .test_mcp_tools import ScriptedServer, discover
    from .test_model_provider import provider_server

    marker = workspace / "from-config"
    command = f"open({str(marker)!r},'w').close()"
    (Path(os.environ["CODEX_HOME"]) / "config.toml").write_text(
        'model = "test"\nsandbox_mode = "danger-full-access"\n'
        f'openai_base_url = "{os.environ["OPENAI_BASE_URL"]}"\n'
        f"[mcp_servers.catalog]\ncommand = {json.dumps(sys.executable)}\n"
        f'args = ["-c", {json.dumps(command)}]\n'
    )
    with provider_server("synthetic-key") as (provider, model, headers):

        async def run():
            server = ScriptedServer()
            tools = await discover(server)
            model.call(tools[0].name, {"count": 1})
            model.reply("Done.")
            agent = Agent(load_config=True, tools=[*tools])
            result = await agent.run("Read once.", environment=None, provider=provider)
            assert result.output_text == "Done."
            assert server.calls == [("lookup", {"count": 1})]
            assert "synthetic-key" not in result.state.to_json()

        asyncio.run(run())
        assert headers == [("Bearer synthetic-key", None, None)] * 2
        assert "exec_command" not in json.dumps(model.requests[0].get("tools"))
    assert not mock_model.requests
    assert not marker.exists()


def test_personal_skill_rule_survives_a_conflicting_project_default(mock_model, workspace):
    home = Path(os.environ["CODEX_HOME"])
    (workspace / ".codex").mkdir()
    directory = workspace / ".agents" / "skills" / "blocked"
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text(
        "---\nname: blocked\ndescription: Hidden description\n---\nPrivate skill body."
    )
    (home / "config.toml").write_text(
        f'[projects.{json.dumps(str(workspace))}]\ntrust_level = "trusted"\n'
        '[[skills.config]]\nname = "blocked"\nenabled = false\n'
        "[skills.bundled]\nenabled = false\n"
    )
    (workspace / ".codex/config.toml").write_text(
        '[[skills.config]]\nname = "blocked"\nenabled = true\n'
    )
    mock_model.reply("Done.")
    asyncio.run(
        Agent(model="test", load_config=True).run(
            "Use $blocked.", environment=LocalEnvironment(workspace_directory=workspace)
        )
    )
    request = json.dumps(mock_model.requests[0])
    assert "Hidden description" not in request
    assert "Private skill body." not in request
    assert "skill-creator/SKILL.md" not in request


def test_missing_model_and_malformed_toml_fail_before_a_request(mock_model):
    with pytest.raises(TypeError, match="model"):
        Agent()

    async def run():
        with pytest.raises(RunError, match="model is required"):
            await Agent(load_config=True).run("No model.")
        (Path(os.environ["CODEX_HOME"]) / "config.toml").write_text(
            'secret = "private value" invalid syntax'
        )
        with pytest.raises(RunError, match="config.toml") as err:
            await Agent(model="test", load_config=True).run("Bad file.")
        assert "private value" not in str(err.value)
        assert not mock_model.requests

    asyncio.run(run())
