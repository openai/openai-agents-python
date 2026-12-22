from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from mcp.types import Tool as MCPTool

from agents import Agent, RunConfig, RunContextWrapper, Runner, UserError
from agents.components import Plugin, Skill
from agents.experimental.components import SkillLoader, ToolAudit, ToolEvent
from agents.mcp import MCPServerStreamableHttp
from agents.realtime import RealtimeAgent, RealtimeRunner
from agents.realtime.testing import ScriptedRealtimeModel
from agents.sandbox import SandboxAgent
from agents.testing import ScriptedModel, assistant_message, function_call, scripted_sandbox_session

SCHEMA = "https://agent-plugins.org/schemas/1.1.0/"
MANIFEST = {"$schema": SCHEMA + "plugin.schema.json", "name": "returns"}
BODY = "---\nname: status\ndescription: Check refund progress\n---\nrefund-marker"


@pytest.fixture
def package(tmp_path: Path) -> Path:
    root = tmp_path / "returns"
    skill = root / "skills/status"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_bytes(BODY.encode("utf-8"))
    (root / "plugin.json").write_text(json.dumps(MANIFEST))
    return root


@pytest.mark.parametrize(
    "data",
    [
        {},
        {**MANIFEST, "$schema": "unsupported"},
        {**MANIFEST, "name": "A/B"},
        {**MANIFEST, "keywords": ["a", 1]},
        {**MANIFEST, "author": {"command": "unused"}},
        {**MANIFEST, "extensions": {"org.example": []}},
    ],
)
def test_invalid_manifest_stops_discovery(package: Path, data: object) -> None:
    (package / "plugin.json").write_text(json.dumps(data))
    with pytest.raises(UserError):
        Plugin.from_directory(package)


def test_package_boundaries_and_partial_loading(package: Path) -> None:
    (package / "plugin.json").write_text(json.dumps({**MANIFEST, "skills": "../other"}))
    (package / "hooks.json").write_text("unused")
    (package / "mcp.json").write_text("invalid")
    for key in ("wrong", "linked", "bad"):
        (package / "skills" / key).mkdir()
    (package / "skills/wrong/SKILL.md").write_bytes(BODY.encode("utf-8"))
    (package / "skills/bad/SKILL.md").write_text("missing metadata")
    outside = package.parent / "external"
    outside.mkdir()
    (outside / "SKILL.md").write_text(BODY.replace("status", "external"))
    (package / "skills/external").symlink_to(outside, target_is_directory=True)
    (package / "skills/linked/SKILL.md").symlink_to(outside / "SKILL.md")
    plugin = Plugin.from_directory(package)
    assert [s.name for s in plugin.skills] == ["status"]
    assert len(plugin.skipped) == 7
    assert not plugin.servers
    (package / "skills/status/SKILL.md").write_text("changed")
    assert plugin.skills[0].markdown == BODY
    (package / "plugin.json").rename(outside / "plugin.json")
    (package / "plugin.json").symlink_to(outside / "plugin.json")
    with pytest.raises(UserError):
        Plugin.from_directory(package)


@pytest.mark.asyncio
@pytest.mark.parametrize("sandbox", [False, True])
async def test_single_loader_and_observer_for_both_sources(package: Path, sandbox: bool) -> None:
    plugins = [Plugin.from_directory(package)]
    events: list[ToolEvent] = []
    model = ScriptedModel(
        [
            [function_call("list_skills", {}, call_id="browse")],
            [function_call("read_skill", {"skill_name": "returns:status"}, call_id="refund")],
            [function_call("read_skill", {"skill_name": "standalone:status"}, call_id="ship")],
            [assistant_message("done")],
        ]
    )
    base = SandboxAgent(name="Support", capabilities=[]) if sandbox else Agent(name="Support")
    agent = base.clone(
        skills=[Skill("status", description="Delivery progress", markdown="shipping-marker")],
        plugins=plugins,
        model=model,
        experimental={"components": [ToolAudit(events.append), SkillLoader("compact")]},
    )
    plugins.clear()
    run_config = RunConfig(sandbox={"session": scripted_sandbox_session()}) if sandbox else None
    await Runner.run(agent.clone(), "Order status", run_config=run_config)
    first, listing, refund, ship = model.calls
    assert [t.name for t in first.tools] == ["read_skill", "list_skills"]
    assert "returns:status" in str(first.system_instructions)
    assert "Check refund progress" not in str(first.system_instructions)
    assert "Check refund progress" in str(listing.input)
    assert "refund-marker" in str(refund.input) and "shipping-marker" not in str(refund.input)
    assert "shipping-marker" in str(ship.input)
    assert [e.phase for e in events] == ["start", "end"] * 3
    assert not agent.clone(plugins=[], skills=[]).plugins
    with pytest.raises(UserError, match="Duplicate"):
        agent.clone(plugins=[*agent.plugins, Plugin.from_directory(package)])
    alias = Plugin.from_directory(package, alias="another")
    other = agent.clone(plugins=[*agent.plugins, alias])
    assert "another:status" in str(await other.get_system_prompt(RunContextWrapper(None)))


@pytest.mark.asyncio
async def test_explicit_client_binding_reuses_discovery_and_keeps_ownership(
    package: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = "https://orders.example.invalid/mcp"
    declaration = {"type": "streamable-http", "url": url}
    (package / "mcp.json").write_text(
        json.dumps(
            {
                "$schema": SCHEMA + "mcp.schema.json",
                "mcpServers": {
                    "orders": declaration,
                    "wrong": {**declaration, "url": url + "/other"},
                    "command": {"type": "stdio", "command": "unused"},
                },
            }
        )
    )
    client = MCPServerStreamableHttp(params={"url": url}, name="orders")
    # A scripted model cannot observe connection ownership or discovery on an existing client.
    discover = AsyncMock(return_value=[MCPTool(name="lookup", inputSchema={"type": "object"})])
    connect, cleanup = AsyncMock(), AsyncMock()
    monkeypatch.setattr(client, "list_tools", discover)
    monkeypatch.setattr(client, "connect", connect)
    monkeypatch.setattr(client, "cleanup", cleanup)
    assert not Plugin.from_directory(package).servers
    plugin = Plugin.from_directory(
        package, servers={"orders": client, "wrong": client, "command": client}
    )
    assert plugin.servers == (client,) and len(plugin.skipped) == 2
    discover.assert_not_awaited()
    voice = RealtimeAgent(name="Support", plugins=[plugin])
    model = ScriptedRealtimeModel(strict=False)
    async with await RealtimeRunner(voice, model=model).run() as session:
        tools = model.connect_calls[0]["initial_model_settings"]["tools"]
        assert [t.name for t in tools] == ["lookup", "read_skill"]
        await session.update_agent(voice.clone(plugins=[]))
    discover.assert_awaited_once()
    connect.assert_not_awaited()
    cleanup.assert_not_awaited()
    discover.return_value = [MCPTool(name="read_skill", inputSchema={"type": "object"})]
    with pytest.raises(UserError, match="conflicts"):
        await Agent(name="Support", plugins=[plugin]).get_all_tools(RunContextWrapper(None))


@pytest.mark.asyncio
@pytest.mark.parametrize("packaged", [False, True])
async def test_sandbox_discovers_clients_after_the_public_start_hook(packaged: bool) -> None:
    from typing import Any

    from agents import AgentHooks, ModelBehaviorError
    from tests.mcp.helpers import FakeMCPServer

    class RemoveClient(AgentHooks[Any]):
        async def on_start(self, context: Any, agent: Agent[Any]) -> None:
            agent.mcp_servers.clear()

    server = FakeMCPServer()
    server.add_tool("lookup", {})
    skill = Skill("status", description="Check", markdown="body", source="orders")
    model = ScriptedModel(
        [
            [function_call("lookup", {}, call_id="removed")],
            [assistant_message("done")],
        ]
    )
    agent = SandboxAgent(
        name="Orders",
        model=model,
        mcp_servers=[server],
        capabilities=[],
        hooks=RemoveClient(),
        skills=[] if packaged else [skill],
        plugins=[Plugin("orders", skills=(skill,))] if packaged else [],
    )
    with pytest.raises(ModelBehaviorError):
        await Runner.run(
            agent, "Check", run_config=RunConfig(sandbox={"session": scripted_sandbox_session()})
        )
    assert [t.name for t in model.calls[0].tools] == ["read_skill"]
    assert not server.tool_calls
