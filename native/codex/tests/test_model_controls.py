import asyncio
import json
import os
import re
import sys
from pathlib import Path

import pytest

from openai_agents.codex import (
    Agent,
    ConversationState,
    InMemorySessionStorage,
    LocalEnvironment,
    Reasoning,
    Runner,
    Session,
    ToolCallOutputItem,
    function_tool,
    local_sandbox,
)
from openai_agents.codex.testing import MockModel


def _write_skill(root: Path, name: str) -> None:
    directory = root / ".agents" / "skills" / name
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: Run {name} checks.\n---\nInstructions for {name}.\n"
    )


def test_resume_reuses_unchanged_skill_instructions(mock_model: MockModel, workspace: Path) -> None:
    _write_skill(workspace, "buildcheck")
    _write_skill(Path(os.environ["HOME"]), "hostonly")
    for _ in range(3):
        mock_model.reply("OK.")

    async def chat() -> None:
        agent = Agent(model="fixture-model", instructions="")
        storage = InMemorySessionStorage()
        env = LocalEnvironment(workspace_directory=workspace)
        first = await agent.run("Start.", environment=env, storage=storage)
        await agent.run(
            "Use $skill-creator and $hostonly.",
            environment=env,
            storage=storage,
            session_id=first.session_id,
        )
        _write_skill(workspace, "lintcheck")
        await agent.run(
            "Check again.", environment=env, storage=storage, session_id=first.session_id
        )

    asyncio.run(asyncio.wait_for(chat(), timeout=30))
    first, resumed, changed = (json.dumps(request["input"]) for request in mock_model.requests)
    for prompt in (first, resumed):
        assert prompt.count("<skills_instructions>") == 1
        assert "skill-creator/SKILL.md" in prompt
        assert "hostonly/SKILL.md" in prompt
        assert "buildcheck" in prompt
        assert "lintcheck" not in prompt
    assert "# Skill Creator" in resumed
    assert "Instructions for hostonly." in resumed
    assert "lintcheck" in changed


@pytest.mark.parametrize("changed", [False, True])
def test_first_resume_of_alpha4_skill_instructions(
    mock_model: MockModel, workspace: Path, changed: bool
) -> None:
    _write_skill(workspace, "buildcheck")
    old_root = "/tmp/.tmpAb12cd/skills/.system"
    literal = f"Keep the original path `{old_root}` in the report."
    for _ in range(3):
        mock_model.reply("OK.")

    async def chat() -> None:
        agent = Agent(model="fixture-model", instructions="")
        env = LocalEnvironment(workspace_directory=workspace)
        first = await agent.run(literal, environment=env)
        # alpha.4 saved the temporary root in both the developer message and world state.
        saved = first.state.to_json()
        root = re.search(r"= `([^`]+/skills/\.system)`", saved)
        assert root is not None
        legacy = ConversationState.from_json(saved.replace(root[1], old_root))
        if changed:
            _write_skill(workspace, "lintcheck")
        resumed = await agent.run("Use $skill-creator.", environment=env, state=legacy)
        await agent.run("Continue.", environment=env, state=resumed.state)

    asyncio.run(asyncio.wait_for(chat(), timeout=30))
    first, resumed, reopened = mock_model.requests
    original = first["input"][0]["content"]
    for request in (resumed, reopened):
        prompt = json.dumps(request["input"])
        assert prompt.count("<skills_instructions>") == (2 if changed else 1)
        assert ("lintcheck/SKILL.md" in prompt) == changed
        assert request["input"][0]["content"] == original
        assert literal in prompt
        assert "# Skill Creator" in prompt


@pytest.mark.skipif(sys.platform != "linux", reason="Uses the XDG cache directory")
def test_local_workspace_skills_survive_an_unusable_bundle_cache(
    mock_model: MockModel, workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = workspace / "cache"
    cache.touch()
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    _write_skill(workspace, "buildcheck")
    mock_model.reply("OK.")
    asyncio.run(
        Agent(model="fixture-model").run(
            "Use $buildcheck.", environment=LocalEnvironment(workspace_directory=workspace)
        )
    )
    prompt = json.dumps(mock_model.requests[0]["input"])
    assert "Instructions for buildcheck." in prompt
    assert "skill-creator/SKILL.md" not in prompt


def test_sandbox_only_advertises_workspace_skills(mock_model: MockModel, workspace: Path) -> None:
    _write_skill(workspace, "buildcheck")
    _write_skill(Path(os.environ["HOME"]), "hostonly")
    mock_model.reply("OK.")
    mock_model.reply("OK.")

    async def chat() -> None:
        agent = Agent(model="fixture-model")
        async with local_sandbox(workspace) as box:
            first = await agent.run("Start.", environment=box)
            await agent.run(
                "Use $buildcheck, $hostonly and $skill-creator.", environment=box, state=first.state
            )

    asyncio.run(asyncio.wait_for(chat(), timeout=30))
    first, resumed = (json.dumps(request["input"]) for request in mock_model.requests)
    for prompt in (first, resumed):
        assert prompt.count("<skills_instructions>") == 1
        assert "buildcheck/SKILL.md" in prompt
        assert "hostonly/SKILL.md" not in prompt
        assert "skill-creator/SKILL.md" not in prompt
        assert "skills/.system" not in prompt
    assert "Instructions for buildcheck." in resumed
    assert "Instructions for hostonly." not in resumed
    assert "# Skill Creator" not in resumed


def test_instructions_mode_survives_resume(mock_model: MockModel) -> None:
    for _ in range(3):
        mock_model.reply("OK.")

    async def chat() -> None:
        storage = InMemorySessionStorage()
        agent = Agent(
            model="fixture-model",
            instructions_mode="codex",
            instructions="Use metric units.",
        )
        first = await agent.run("Plan a walk.", storage=storage, environment=None)
        async with Session.resume(first.session_id, storage=storage) as session:
            await session.run("Continue.")
        await Agent(model=agent.model, instructions=agent.instructions).run(
            "Continue.", storage=storage, session_id=first.session_id, environment=None
        )

    asyncio.run(asyncio.wait_for(chat(), timeout=30))
    first, resumed, replacement = mock_model.requests
    for request in (first, resumed):
        message = request["input"][0]
        assert message["role"] == "developer"
        assert message["content"][0]["text"].startswith("You are an AI agent. ")
        assert message["content"][0]["text"].endswith("\n\nUse metric units.")
    message = replacement["input"][0]
    assert message["role"] == "developer"
    assert message["content"] == [{"type": "input_text", "text": "Use metric units."}]
    assert "You are an AI agent." not in json.dumps(replacement)


@pytest.mark.parametrize("model", ["fixture-model", "gpt-6.2-sol"])
def test_instructions_mode_selects_the_base_prompt(mock_model: MockModel, model: str) -> None:
    text = "You are Codex, an agent based on GPT-6. Use metric units."

    async def chat() -> None:
        for agent in (
            Agent(model=model),
            Agent(model=model, instructions=""),
            Agent(model=model, instructions=text),
            Agent(model=model, instructions_mode="codex", instructions=""),
            Agent(model=model, instructions_mode="codex", instructions=text),
        ):
            mock_model.reply("OK.")
            await agent.run("Plan a walk.", environment=None)

    asyncio.run(asyncio.wait_for(chat(), timeout=30))
    prompts = []
    for request in mock_model.requests:
        messages = [
            item
            for item in request["input"]
            if item["type"] == "message" and item["role"] == "developer"
        ]
        assert "<permissions instructions>" in json.dumps(messages)
        prompts.append(messages[0]["content"][0]["text"])
    default, empty, custom, codex_empty, combined = prompts
    assert default.startswith("You are an AI agent. ")
    assert empty.startswith("<permissions instructions>")
    assert custom == text
    assert codex_empty == default
    assert combined == f"{default}\n\n{text}"


def test_prompt_cache_identity_survives_turns_and_reopen(mock_model: MockModel) -> None:
    for text in ("First.", "Second.", "Third.", "Fourth.", "Left.", "Right."):
        mock_model.reply(text)

    async def chat() -> None:
        agent = Agent(model="fixture-model")
        storage = InMemorySessionStorage()
        async with agent.session(environment=None, storage=storage) as session:
            first = await session.run("Start.")
            second = await session.run("Continue.")
            assert first.session_id == second.session_id == session.id
            session_id = session.id

        third = await Runner.run(
            agent, "Reopen.", environment=None, storage=storage, session_id=session_id
        )
        fourth = await Runner.run(
            agent, "Reopen again.", environment=None, storage=storage, session_id=session_id
        )
        assert third.session_id == fourth.session_id == session_id
        async with (
            agent.session(environment=None) as left,
            agent.session(environment=None) as right,
        ):
            results = await asyncio.gather(left.run("Left."), right.run("Right."))
            assert results[0].session_id != results[1].session_id

    asyncio.run(asyncio.wait_for(chat(), timeout=30))
    keys = [request["prompt_cache_key"] for request in mock_model.requests]
    assert len(keys) == 6
    assert all(isinstance(key, str) and key for key in keys)
    assert keys[:4] == [keys[0]] * 4
    assert len({keys[0], *keys[4:]}) == 3


def test_application_search_uses_only_the_selected_backend(mock_model: MockModel) -> None:
    calls: list[str] = []

    @function_tool
    async def search_catalog(query: str) -> dict[str, str]:
        """Search the application's selected catalog."""
        calls.append(query)
        return {"title": "Fixture result", "url": "https://example.invalid/result"}

    mock_model.call("search_catalog", {"query": "Fixture query"}, call_id="search_fixture")
    mock_model.reply("Fixture answer.")
    result = asyncio.run(
        asyncio.wait_for(
            Runner.run(
                Agent(model="fixture-model", tools=[search_catalog]),
                "Search the catalog.",
                environment=None,
            ),
            timeout=20,
        )
    )
    assert result.output_text == "Fixture answer."
    assert calls == ["Fixture query"]
    first, second = mock_model.requests
    assert first["model"] == second["model"] == "fixture-model"
    assert first["prompt_cache_key"] == second["prompt_cache_key"]
    for request in mock_model.requests:
        assert not any(tool["type"].startswith("web_search") for tool in request["tools"])
    spec = next(tool for tool in first["tools"] if tool.get("name") == "search_catalog")
    assert spec["type"] == "function"
    output = next(item for item in result.items if isinstance(item, ToolCallOutputItem))
    assert output.call_id == "search_fixture"
    assert isinstance(output.output, str)
    assert json.loads(output.output) == {
        "title": "Fixture result",
        "url": "https://example.invalid/result",
    }
    forwarded = next(item for item in second["input"] if item["type"] == "function_call_output")
    assert forwarded["call_id"] == "search_fixture"
    assert json.loads(forwarded["output"]) == json.loads(output.output)


@pytest.mark.parametrize("model", ["fixture-model", "deployment/fixture"])
def test_reasoning_settings_survive_reopen_and_explicit_agent_override(
    mock_model: MockModel, model: str
) -> None:
    for text in ("First.", "Resumed.", "Updated."):
        mock_model.reply(text)

    async def chat() -> None:
        storage = InMemorySessionStorage()
        agent = Agent(model=model, reasoning=Reasoning(effort="low", summary="detailed"))
        first = await Runner.run(agent, "Start.", storage=storage, environment=None)
        async with Session.resume(first.session_id, storage=storage) as session:
            await session.run("Resume stored settings.")
        agent.reasoning = Reasoning(effort="high", summary="concise")
        await Runner.run(
            agent,
            "Use explicit settings.",
            storage=storage,
            session_id=first.session_id,
            environment=None,
        )

    asyncio.run(asyncio.wait_for(chat(), timeout=30))
    first, resumed, updated = mock_model.requests
    assert first["model"] == resumed["model"] == updated["model"] == model
    assert first["reasoning"] == resumed["reasoning"] == {"effort": "low", "summary": "detailed"}
    assert updated["reasoning"] == {"effort": "high", "summary": "concise"}
    assert first["prompt_cache_key"] == resumed["prompt_cache_key"] == updated["prompt_cache_key"]


def test_embedded_sessions_ignore_inherited_config_without_changing_home(
    mock_model: MockModel, workspace: Path
) -> None:
    home = os.environ["CODEX_HOME"]
    inherited = 'developer_instructions = "INHERITED_CONFIG_SENTINEL"\n'
    (Path(home) / "config.toml").write_text(inherited)
    project_config = workspace / ".codex"
    project_config.mkdir()
    (project_config / "config.toml").write_text(inherited)
    mock_model.reply("Left.")
    mock_model.reply("Right.")

    async def chat() -> None:
        agent = Agent(model="fixture-model")
        async with (
            agent.session(environment=None) as left,
            agent.session(workspace=workspace) as right,
        ):
            assert os.environ["CODEX_HOME"] == home
            results = await asyncio.gather(left.run("Left."), right.run("Right."))
            assert all(result.output_text in ("Left.", "Right.") for result in results)
            assert os.environ["CODEX_HOME"] == home

    asyncio.run(asyncio.wait_for(chat(), timeout=30))
    assert os.environ["CODEX_HOME"] == home
    for request in mock_model.requests:
        assert "INHERITED_CONFIG_SENTINEL" not in json.dumps(request)
        assert request["store"] is False
