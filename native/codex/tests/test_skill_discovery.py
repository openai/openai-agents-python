import asyncio
import json
import os
import re
from pathlib import Path

import pytest

from openai_agents.codex import (
    Agent,
    InMemorySessionStorage,
    LocalEnvironment,
    ModelProvider,
    RunError,
    RunResult,
    Session,
    Skill,
    function_tool,
    local_sandbox,
)
from openai_agents.codex.testing import MockModel


def write_skill(root: Path, name: str) -> Path:
    path = root / name / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text(f"---\nname: {name}\ndescription: Help with {name}.\n---\nBody of {name}.\n")
    return path


def test_local_legacy_roots_end_at_repo_boundary(mock_model: MockModel, workspace: Path) -> None:
    repo = workspace / "app"
    (repo / ".git").mkdir(parents=True)
    nested = repo / "src"
    write_skill(Path(os.environ["CODEX_HOME"]) / "skills", "personal")
    write_skill(workspace / ".codex/skills", "outside")
    write_skill(repo / ".codex/skills", "repo")
    write_skill(nested / ".codex/skills", "nested")
    write_skill(nested / ".agents/skills", "modern")
    mock_model.reply("OK")
    asyncio.run(
        Agent(model="fixture-model").run(
            "$personal $repo $nested $modern $outside",
            environment=LocalEnvironment(workspace_directory=nested),
        )
    )
    prompt = json.dumps(mock_model.requests[0]["input"])
    for name in ("personal", "repo", "nested", "modern"):
        assert f"Help with {name}." in prompt
        assert f"Body of {name}." in prompt
    assert "Help with outside." not in prompt
    assert "Body of outside." not in prompt


def test_explicit_skills_replace_discovery(mock_model: MockModel, workspace: Path) -> None:
    write_skill(workspace / ".agents/skills", "ambient")
    single = write_skill(workspace / "manual", "picked")
    write_skill(workspace / "manual", "other")
    write_skill(workspace / "reports", "weekly")
    write_skill(workspace / "reports", "monthly")
    text = "Include the date and report rainfall in millimeters."
    agent = Agent(
        model="fixture-model",
        skills=[
            Skill(name="rain-report", description="Format a forecast.", content=text),
            single,
            workspace / "reports",
        ],
    )
    mock_model.reply("OK")
    mock_model.reply("OK")

    async def check() -> Path:
        async with agent.session(environment=LocalEnvironment(workspace_directory=workspace)) as s:
            await s.run("What can you do?")
            catalog = json.dumps(mock_model.requests[0]["input"])
            assert catalog.count("Format a forecast.") == 1 and text not in catalog
            assert "rain-report" in catalog and "SKILL.md" in catalog
            for name in ("picked", "weekly", "monthly"):
                assert f"Help with {name}." in catalog
            for name in ("ambient", "other", "skill-creator"):
                assert f"{name}/SKILL.md" not in catalog
            await s.run("$rain-report $picked $weekly $monthly $other $ambient")
            prompt = json.dumps(mock_model.requests[1]["input"])
            assert text in prompt
            for name in ("picked", "weekly", "monthly"):
                assert f"Body of {name}." in prompt
            assert "Body of other." not in prompt and "Body of ambient." not in prompt
            match = re.search(r"<path>([^<]*rain-report[/\\]+SKILL\.md)</path>", prompt)
            assert match
            path = Path(json.loads('"' + match[1] + '"'))
            assert await asyncio.to_thread(path.read_text) == text
            return path

    assert not asyncio.run(check()).exists()


def test_sandbox_gets_only_selected_content(mock_model: MockModel, workspace: Path) -> None:
    write_skill(Path(os.environ["HOME"]) / ".agents/skills", "private")
    rain = Skill(name="rain", description="Format a report.", content="Include millimeters.")
    mock_model.reply("OK")

    async def chat() -> None:
        async with local_sandbox(workspace) as box:
            await Agent(model="fixture-model", skills=[rain]).run("$rain $private", environment=box)

    asyncio.run(chat())
    prompt = json.dumps(mock_model.requests[0]["input"])
    assert prompt.count("Format a report.") == 1
    assert "Include millimeters." in prompt and "Body of private." not in prompt
    assert "skill://" in prompt and "/inline/" not in prompt


def test_model_can_read_an_inline_skill_without_a_shell(mock_model: MockModel) -> None:
    rain = Skill(name="rain", description="Format a report.", content="Include millimeters.")
    mock_model.respond(
        {
            "type": "function_call",
            "namespace": "skills",
            "name": "read",
            "arguments": json.dumps({"package": "skill://agent/0"}),
            "call_id": "read_skill",
        }
    )
    mock_model.reply("OK")
    asyncio.run(Agent(model="fixture-model", skills=[rain]).run("Format a report."))
    first, second = mock_model.requests
    assert "Include millimeters." not in json.dumps(first["input"])
    assert "Include millimeters." in json.dumps(second["input"])
    assert "exec_command" not in json.dumps(first["tools"])


@pytest.mark.parametrize("mode", ["off", "hidden", "unbundled"])
def test_skill_visibility_and_invocation(mock_model: MockModel, workspace: Path, mode: str) -> None:
    write_skill(workspace / ".agents/skills", "report")
    write_skill(Path(os.environ["HOME"]) / ".agents/skills", "style")
    agent = Agent(
        model="fixture-model",
        skills=[] if mode == "off" else None,
        include_skill_catalog=mode != "hidden",
        bundled_skills=mode != "unbundled",
    )
    mock_model.reply("OK")
    mock_model.reply("OK")

    async def chat() -> None:
        async with agent.session(environment=LocalEnvironment(workspace_directory=workspace)) as s:
            await s.run("What can you do?")
            await s.run("$report $style $skill-creator")

    asyncio.run(chat())
    ordinary, explicit = (json.dumps(request["input"]) for request in mock_model.requests)
    for name in ("report", "style"):
        assert (f"Help with {name}." in ordinary) == (mode == "unbundled")
        assert (f"Body of {name}." in explicit) == (mode != "off")
    assert "skill-creator/SKILL.md" not in ordinary
    assert ("# Skill Creator" in explicit) == (mode == "hidden")


@pytest.mark.parametrize("explicit", [True, False])
def test_deny_by_name_and_path_wins_over_selection(
    mock_model: MockModel, workspace: Path, explicit: bool
) -> None:
    root = workspace / ".agents/skills"
    write_skill(root, "first")
    blocked = write_skill(root, "second")
    write_skill(root, "third")
    agent = Agent(
        model="fixture-model",
        skills=[root] if explicit else None,
        disabled_skills=["first", blocked],
    )
    mock_model.reply("OK")
    asyncio.run(
        agent.run(
            f"$first $second [$second]({blocked}) $third",
            environment=LocalEnvironment(workspace_directory=workspace),
        )
    )
    prompt = json.dumps(mock_model.requests[0]["input"])
    for name in ("first", "second"):
        assert f"Body of {name}." not in prompt
        assert f"Help with {name}." not in prompt
    assert "Body of third." in prompt


@pytest.mark.skipif(os.name == "nt", reason="Needs permission to create symlinks")
@pytest.mark.parametrize("explicit", [True, False])
def test_cached_skill_cannot_redirect_to_a_disabled_file(
    mock_model: MockModel, workspace: Path, explicit: bool
) -> None:
    root = workspace / ".codex/skills"
    blocked = write_skill(root, "first")
    selected = write_skill(root, "second")
    alias = workspace / "alias"
    alias.symlink_to(blocked.parent, target_is_directory=True)
    agent = Agent(
        model="fixture-model", disabled_skills=[alias], skills=[root] if explicit else None
    )
    mock_model.reply("OK")
    mock_model.reply("OK")

    def redirect() -> None:
        selected.unlink()
        selected.symlink_to(blocked)

    async def chat() -> None:
        async with agent.session(environment=LocalEnvironment(workspace_directory=workspace)) as s:
            await s.run("Show $first")
            await asyncio.to_thread(redirect)
            await s.run("Use $second")

    asyncio.run(chat())
    assert "Help with second." in json.dumps(mock_model.requests[0]["input"])
    assert "Body of first." not in json.dumps(mock_model.requests[-1]["input"])


def test_resume_cannot_load_an_explicit_source_from_storage(
    mock_model: MockModel, workspace: Path
) -> None:
    path = write_skill(workspace, "invoice")
    storage = InMemorySessionStorage()
    agent = Agent(model="fixture-model", skills=[path])
    mock_model.reply("Ready")
    mock_model.reply("Done")

    async def chat() -> None:
        first = await agent.run("Start", storage=storage)
        assert first.state["version"] == first.state["sdk_settings"]["version"] == 4
        assert str(path) not in json.dumps(first.state["sdk_settings"])
        with pytest.raises(RunError, match="skills"):
            async with Session.resume(first.session_id, storage=storage):
                pytest.fail("Storage granted file access")
        with pytest.raises(RunError, match="skills"):
            await Agent(model="fixture-model").run("Resume", state=first.state)
        await agent.run("$invoice", session_id=first.session_id, storage=storage)
        assert "Body of invoice." in json.dumps(mock_model.requests[-1]["input"])
        async with storage.lock(first.session_id) as record:
            assert record.state
            record.state["sdk_settings"]["agent"]["skills"] = [str(path)]
        with pytest.raises(RunError) as error:
            async with Session.resume(first.session_id, storage=storage):
                pytest.fail("A forged path granted file access")
        assert error.value.code == "invalid_state"

    asyncio.run(chat())


def test_agent_config_accepts_the_public_catalog_name() -> None:
    from pydantic import TypeAdapter

    adapter = TypeAdapter(Agent)
    agent = Agent(model="test", include_skill_catalog=False)
    assert adapter.validate_json(adapter.dump_json(agent)).include_skill_catalog is False


@pytest.mark.parametrize("include_catalog", [False, True, None])
def test_stored_skill_choices_survive_reopening_without_an_agent(
    mock_model: MockModel, include_catalog: bool | None
) -> None:
    storage = InMemorySessionStorage()
    agent = Agent(
        model="fixture-model", disabled_skills=["map"], include_skill_catalog=include_catalog
    )
    mock_model.reply("Done")

    async def chat() -> None:
        async with agent.session(storage=storage) as session:
            prepared = session.snapshot()
            assert prepared is not None and prepared["version"] == 4
            # Existing version 4 snapshots must keep the original wire key.
            saved = prepared["sdk_settings"]["agent"]
            assert saved["include_skill_instructions"] is include_catalog
            assert "include_skill_catalog" not in saved
        async with Session.resume(session.id, storage=storage) as resumed:
            result = await resumed.run("Hello")
            assert result.state["sdk_settings"]["agent"]["disabled_skills"] == ["map"]
            assert (
                result.state["sdk_settings"]["agent"]["include_skill_instructions"]
                is include_catalog
            )

    asyncio.run(chat())


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "agent",
    [
        Agent(
            model="test",
            skills=[Skill(name="map", description="Directions", content="Use landmarks.")],
        ),
        Agent(model="test", skills=[]),
        Agent(model="test", disabled_skills=["map"]),
        Agent(model="test", include_skill_catalog=False),
        Agent(model="test", bundled_skills=False),
    ],
    ids=["selected", "off", "disabled", "hidden", "unbundled"],
)
def test_returned_state_protects_skill_choices_without_storage(
    mock_model: MockModel, agent: Agent, stream: bool
) -> None:
    async def chat() -> None:
        mock_model.reply("First.")
        if stream:
            events = [event async for event in agent.stream("Start.")]
            result = events[-1]
            assert isinstance(result, RunResult)
        else:
            result = await agent.run("Start.")
        state = result.state
        assert state["version"] == state["sdk_settings"]["version"] == 4
        if agent.skills:
            with pytest.raises(RunError, match=r"skills=\[\]"):
                await Agent(model="test", disabled_skills=["other"]).run("$map", state=state)
        mock_model.reply("Second.")
        await agent.run("$map", state=state)

    asyncio.run(chat())
    assert len(mock_model.requests) == 2
    prompt = json.dumps(mock_model.requests[-1]["input"])
    assert ("Use landmarks." in prompt) == bool(agent.skills)


def test_skill_snapshot_still_requires_the_provider_and_tool_policies(
    mock_model: MockModel,
) -> None:
    def report() -> str:
        return "Rain"

    guarded = function_tool(report, policy_timeout=10)
    agent = Agent(model="fixture-model", skills=[], tools=[guarded])
    provider = ModelProvider(api_key="mock-skill-key", base_url=os.environ["OPENAI_BASE_URL"])
    mock_model.reply("First")
    mock_model.reply("Second")

    async def chat() -> None:
        first = await agent.run("Start", provider=provider)
        saved = first.state
        assert saved["version"] == saved["sdk_settings"]["version"] == 4
        assert provider.api_key not in saved.to_json()
        with pytest.raises(RunError, match="provider="):
            await agent.run("Continue", state=saved)
        with pytest.raises(RunError, match="policy_timeout"):
            plain = Agent(model="fixture-model", skills=[], tools=[function_tool(report)])
            await plain.run("Continue", state=saved, provider=provider)
        result = await agent.run("Continue", state=saved, provider=provider)
        assert result.output_text == "Second"
        del saved["sdk_settings"]["needs_provider"]
        with pytest.raises(RunError) as error:
            await agent.run("Continue", state=saved)
        assert error.value.code == "invalid_state"

    asyncio.run(chat())


@pytest.mark.parametrize("local", [True, False])
@pytest.mark.parametrize("selection", ["replace", "deny", "off"])
def test_reopening_replaces_the_catalog_but_keeps_history(
    mock_model: MockModel, workspace: Path, local: bool, selection: str
) -> None:
    env = LocalEnvironment(workspace_directory=workspace) if local else None
    old = Skill(name="map", description="Retired catalog entry.", content="Previous input.")
    new = Skill(name="directions", description="Current catalog entry.", content="Use landmarks.")
    mock_model.reply("First answer.")
    mock_model.reply("Second answer.")

    async def chat() -> None:
        first = await Agent(model="fixture-model", skills=[old]).run("Use $map.", environment=env)
        current = Agent(
            model="fixture-model",
            skills={"replace": [new], "deny": [old], "off": []}[selection],
            disabled_skills=["map"] if selection == "deny" else [],
        )
        await current.run("Use $map and $directions.", state=first.state, environment=env)

    asyncio.run(chat())
    prompt = json.dumps(mock_model.requests[1]["input"])
    assert "First answer." in prompt and prompt.count("Previous input.") == 1
    assert "Retired catalog entry." not in prompt
    assert prompt.count("Current catalog entry.") == int(selection == "replace")
    assert ("Use landmarks." in prompt) == (selection == "replace")


@pytest.mark.parametrize("restriction", ["hide", "deny", "unbundle"])
def test_reopening_with_fewer_discovered_skills_removes_stale_listings(
    mock_model: MockModel, workspace: Path, restriction: str
) -> None:
    write_skill(workspace / ".agents/skills", "map")
    env = LocalEnvironment(workspace_directory=workspace)
    mock_model.reply("First answer.")
    mock_model.reply("Second answer.")

    async def chat() -> None:
        first = await Agent(model="fixture-model").run("Start.", environment=env)
        current = Agent(
            model="fixture-model",
            include_skill_catalog=restriction != "hide",
            disabled_skills=["map"] if restriction == "deny" else [],
            bundled_skills=restriction != "unbundle",
        )
        await current.run("Use $map.", state=first.state, environment=env)

    asyncio.run(chat())
    prompt = json.dumps(mock_model.requests[1]["input"])
    assert ("<skills_instructions>" in prompt) == (restriction != "hide")
    assert ("Help with map." in prompt) == (restriction != "deny")
    assert ("Body of map." in prompt) == (restriction != "deny")
    assert ("skill-creator/SKILL.md" in prompt) == (restriction == "deny")


def test_hidden_inline_skills_still_obey_name_blocks(mock_model: MockModel) -> None:
    active = Skill(name="active", description="Active catalog entry.", content=b"Active body.")
    blocked = Skill(name="blocked", description="Blocked catalog entry.", content="Blocked body.")
    agent = Agent(
        model="fixture-model",
        skills=(active, blocked),
        disabled_skills=("blocked",),
        include_skill_catalog=False,
    )
    mock_model.reply("OK")
    asyncio.run(agent.run("$active $blocked"))
    prompt = json.dumps(mock_model.requests[0]["input"])
    assert "Active body." in prompt
    assert "Blocked body." not in prompt
    assert "catalog entry." not in prompt


def test_a_single_skill_name_or_path_is_not_split_into_characters(mock_model: MockModel) -> None:
    for agent in (
        Agent(model="test", skills="reports"),
        Agent(model="test", disabled_skills="rain"),
    ):
        with pytest.raises(TypeError, match="as a sequence"):
            asyncio.run(agent.run("Hello"))
    assert not mock_model.requests


@pytest.mark.parametrize("skills", [["reports"], []])
def test_experimental_model_steps_reject_skill_settings(skills: list[str]) -> None:
    from openai_agents.experimental.model_steps import use_model_steps

    async def dispatch(*_args: object) -> dict[str, object]:
        pytest.fail("A skill source was sent to an activity worker")

    with use_model_steps(dispatch), pytest.raises(RunError, match="skill settings"):
        asyncio.run(Agent(model="test", skills=skills).run("Hi"))
