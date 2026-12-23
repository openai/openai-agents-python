"""Compare the internal adapter with the same application-owned package choices."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from mcp.types import Tool as MCPTool

from agents import (
    Agent,
    FunctionTool,
    Plugin,
    RunContextWrapper,
    Runner,
    RunState,
    Skill,
    ToolCallOutputItem,
    UserError,
    handoff,
)
from agents._run_state_agent_identity import _agent_identity_signature
from agents.components import ScriptRuntime, Skills, ToolAudit, ToolEvent
from agents.components.internal.contributions import PluginOrigin
from agents.components.internal.plugins import Plugins
from agents.extensions.visualization import draw_graph
from agents.mcp import MCPServerStreamableHttp
from agents.testing import ScriptedModel, assistant_message, function_call
from tests.components.test_distribution import BODY, FILES, SHA, bundle
from tests.components.test_skill_scripts import PATH, call, echo


class OnlyStatus(Plugins):
    def include_skill(self, origin: PluginOrigin, skill: Skill) -> bool:
        return skill.name == "status"


def client(name: str) -> MCPServerStreamableHttp:
    return MCPServerStreamableHttp(params={"url": "https://example.invalid/mcp"}, name=name)


def test_owners_checked_before_adaptation_and_requirements() -> None:
    invalid = Plugin("orders", skipped=("private declaration",))
    with pytest.raises(UserError, match="plugin adapter"):
        Agent(
            name="Desk",
            plugins=[invalid],
            experimental={"components": [Plugins(strict=True), Plugins()]},
        )
    with pytest.raises(UserError, match="skill loader"):
        Agent(
            name="Desk",
            plugins=[invalid],
            experimental={"components": [Skills(), Plugins(strict=True), Skills()]},
        )
    with pytest.raises(UserError, match="skipped") as error:
        Agent(name="Desk", plugins=[invalid], experimental={"components": [Plugins(strict=True)]})
    assert "private declaration" not in str(error.value)
    assert invalid.skipped == ("private declaration",)
    requirement = Plugins(required_skills=frozenset({"orders:status"}))
    for packages in ([], [Plugin("orders")]):
        with pytest.raises(UserError, match="Missing required plugin skill"):
            Agent(name="Desk", plugins=packages, experimental={"components": [requirement]})
    server = client("required")
    with pytest.raises(UserError, match="Missing required plugin MCP"):
        Agent(
            name="Desk",
            mcp_servers=[server],
            plugins=[Plugin("orders", servers=(server,))],
            experimental={"components": [Plugins(skills_only=True, required_clients=(server,))]},
        )


@pytest.mark.asyncio
async def test_implicit_and_explicit_adapters_keep_both_sources_and_observers() -> None:
    package = Plugin.from_zip(bundle(FILES), alias="desk", revision=SHA)
    shipping = Skill(
        "status", description="Shipping", markdown="Shipment status", source="shipping"
    )
    agent = Agent(name="Desk", plugins=[package], skills=[shipping])

    async def surface(candidate: Agent[Any]) -> tuple[Any, ...]:
        ctx: RunContextWrapper[None] = RunContextWrapper(None)
        tools = await candidate.get_all_tools(ctx)
        return (
            await candidate.get_system_prompt(ctx),
            [(t.name, t.params_json_schema) for t in tools if isinstance(t, FunctionTool)],
            _agent_identity_signature(candidate),
        )

    adapter = Plugins(approved_revisions=frozenset({("returns", SHA)}))
    loader = Skills()
    expected = await surface(agent)
    assert "desk:status" in expected[0] and "shipping:status" in expected[0]
    assert [name for name, _ in expected[1]] == ["read_skill"]
    for components in ([adapter], [adapter, loader], [loader, adapter]):
        assert await surface(agent.clone(experimental={"components": components})) == expected
    with pytest.raises(UserError, match="revision"):
        agent.clone(
            plugins=[Plugin.from_zip(bundle(FILES), alias="desk", revision="new")],
            experimental={"components": [adapter]},
        )
    # An application can narrow the import without changing which manifest it approved.
    filtered = replace(package, skills=tuple(s for s in package.skills if s.name == "status"))
    projected = agent.clone(plugins=[filtered], experimental={"components": [adapter]})
    assert await surface(projected) == expected
    alias_only = Plugins(approved_revisions=frozenset({("desk", SHA)}))
    with pytest.raises(UserError, match="revision"):
        projected.clone(experimental={"components": [alias_only]})

    events: list[tuple[str, str]] = []

    def observer(label: str) -> ToolAudit:
        return ToolAudit(lambda event: events.append((label, event.phase)))

    model = ScriptedModel(
        [
            [function_call("read_skill", {"skill_name": "desk:status"}, call_id="read")],
            [assistant_message("done")],
        ]
    )
    compact = agent.clone(
        model=model,
        experimental={"components": [observer("a"), Skills("compact"), adapter, observer("b")]},
    )
    await Runner.run(compact.clone(), "check")
    assert [t.name for t in model.calls[0].tools] == ["read_skill", "list_skills"]
    assert "Refund marker" in str(model.calls[1].input)
    assert events == [("a", "start"), ("b", "start"), ("a", "end"), ("b", "end")]


@pytest.mark.asyncio
async def test_filtered_plugins_and_mcp_only_do_not_install_a_loader() -> None:
    other = Skill("other", description="other", markdown="drop")
    server = client("orders")
    agent = Agent(
        name="Desk",
        plugins=[Plugin("orders", skills=(other,), servers=(server,))],
        experimental={"components": [OnlyStatus()]},
    )
    assert agent._component_plan.skills is None
    assert agent._all_mcp_servers() == [server]
    empty = agent.clone(experimental={"components": [OnlyStatus(skills_only=True)]})
    assert empty._component_plan.skills is None and not empty._all_mcp_servers()
    assert _agent_identity_signature(empty) == _agent_identity_signature(Agent(name="Desk"))
    assert (
        empty.clone(
            plugins=[Plugin("only", servers=(server,))], experimental=None
        )._component_plan.skills
        is None
    )
    direct = empty.clone(skills=[other])
    assert direct._component_plan.selection == ("default", "full")
    assert [t.name for t in await direct.get_all_tools(RunContextWrapper(None))] == ["read_skill"]
    with pytest.raises(UserError, match="without a catalog"):
        empty.clone(experimental={"components": [OnlyStatus(), Skills(selected_skills=["other"])]})


@pytest.mark.asyncio
async def test_mcp_filter_matches_app_wrapper_on_handoff(monkeypatch: pytest.MonkeyPatch) -> None:
    primary, secondary, denied = client("primary"), client("secondary"), client("denied")
    # The real MCP discovery boundary observes client identity and application ownership.
    probes = []
    for server in (primary, secondary, denied):
        discover = AsyncMock(
            return_value=[MCPTool(name=server.name, inputSchema={"type": "object"})]
        )
        connect, cleanup = AsyncMock(), AsyncMock()
        monkeypatch.setattr(server, "list_tools", discover)
        monkeypatch.setattr(server, "connect", connect)
        monkeypatch.setattr(server, "cleanup", cleanup)
        probes.append((discover, connect, cleanup))
    package = Plugin(
        "orders", servers=(primary, secondary, denied), skills=(Skill.from_markdown(BODY),)
    )
    repeated = Plugin("other", servers=(primary,))
    adapter = Plugins(allowed_clients=(primary, secondary), required_clients=(secondary,))
    agent = Agent(
        name="Desk",
        plugins=[package, repeated],
        mcp_servers=[primary],
        experimental={"components": [adapter]},
    )
    # The control chooses the same clients before constructing the agent.
    wrapped = agent.clone(
        plugins=[replace(package, servers=(primary, secondary)), repeated], experimental=None
    )
    assert _agent_identity_signature(agent) == _agent_identity_signature(wrapped)
    for candidate in (agent.clone(), wrapped):
        graph = draw_graph(Agent(name="Entry", handoffs=[handoff(candidate)])).source
        assert "denied" not in graph
        assert all(name in graph for name in ("primary", "secondary", "read_skill"))
        tools = await candidate.get_all_tools(RunContextWrapper(None))
        assert [t.name for t in tools] == ["primary", "secondary", "read_skill"]
    for (discover, connect, cleanup), count in zip(probes, (2, 2, 0), strict=True):
        assert discover.await_count == count
        connect.assert_not_awaited()
        cleanup.assert_not_awaited()
    # A client removed from a package can still be supplied independently by the application.
    agent.mcp_servers.append(denied)
    assert agent._all_mcp_servers() == [primary, denied, secondary]
    assert agent.clone(
        experimental={"components": [Plugins(skills_only=True)]}
    )._all_mcp_servers() == [primary, denied]


@pytest.mark.asyncio
async def test_local_grants_do_not_cross_import_routes(tmp_path: Path) -> None:
    for key, body in {**FILES, "skills/status/" + PATH: "print('ok')"}.items():
        path = tmp_path / key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)
    package = Plugin.from_directory(tmp_path, alias="store", allow_scripts=True)
    direct = Skill.from_directory(tmp_path / "skills/status", source="store", allow_scripts=True)

    async def runnable(agent: Agent[Any]) -> bool:
        return any(
            t.name == "run_skill_script" for t in await agent.get_all_tools(RunContextWrapper(None))
        )

    base = Agent(name="Store", experimental={"components": [OnlyStatus()]})
    assert await runnable(base.clone(plugins=[package]))
    assert await runnable(base.clone(skills=[direct]))
    assert not await runnable(base.clone(skills=package.skills))
    assert not await runnable(base.clone(plugins=[Plugin("store", skills=(direct,))]))


@pytest.mark.asyncio
async def test_wrapper_and_adapter_can_resume_only_the_same_effective_approval() -> None:
    runtime = ScriptRuntime(extensions=[".py"], needs_approval=True, runtime_id="test", runner=echo)
    files = {**FILES, "skills/status/" + PATH: "report"}
    extra = "---\nname: extra\ndescription: Ignored\n---\nOther"
    package = Plugin.from_zip(
        bundle({**files, "skills/extra/SKILL.md": extra}), revision=SHA, allow_scripts=True
    )
    # The wrapper filters the same package without flattening its grant or changing its revision.
    wrapped = replace(package, skills=tuple(s for s in package.skills if s.name == "status"))
    model = ScriptedModel(
        [
            [function_call("transfer", {}, call_id="handoff")],
            [function_call("read_skill", {"skill_name": "status"}, call_id="read")],
            [call("status")],
            [assistant_message("done")],
        ]
    )
    events: list[ToolEvent] = []
    loader = Skills(script_runtime=runtime)
    audit = ToolAudit(events.append)
    child = Agent(
        name="Desk",
        model=model,
        plugins=[package],
        experimental={"components": [OnlyStatus(), loader, audit]},
    )

    def graph(target: Agent[Any]) -> Agent[Any]:
        return Agent(
            name="Entry", model=model, handoffs=[handoff(target, tool_name_override="transfer")]
        )

    pending = await Runner.run(graph(child), "Run report")
    saved = pending.to_state().to_string()
    control = child.clone(plugins=[wrapped], experimental={"components": [loader, audit]})
    for changed in (
        control.clone(plugins=[replace(wrapped, revision="changed")]),
        control.clone(
            experimental={"components": [Skills(script_runtime=replace(runtime, runtime_id="new"))]}
        ),
        control.clone(plugins=[]),
    ):
        with pytest.raises(UserError, match="pinned skill"):
            await RunState.from_string(graph(changed), saved)
    entry = graph(control)
    state = await RunState.from_string(entry, saved)
    (request,) = state.get_interruptions()
    state.approve(request)
    result = await Runner.run(entry, state)
    assert result.final_output == "done"
    assert [item.output for item in result.new_items if isinstance(item, ToolCallOutputItem)][
        -1
    ] == "report"
    assert [e.tool_name for e in events if e.phase == "start"] == ["read_skill", "run_skill_script"]


@pytest.mark.asyncio
@pytest.mark.parametrize("revision", ["v1", "v2"])
async def test_handoff_keeps_a_read_only_for_the_same_package_revision(revision: str) -> None:
    runtime = ScriptRuntime(extensions=[".py"], runtime_id="report", runner=echo)
    skill = Skill.from_zip(bundle({"SKILL.md": BODY, PATH: "result"}), allow_scripts=True)
    package = Plugin("returns", skills=(skill,), revision="v1")
    model = ScriptedModel(
        [
            [function_call("read_skill", {"skill_name": "status"}, call_id="read")],
            [function_call("transfer", {}, call_id="route")],
            [call("status")],
            [assistant_message("done")],
        ]
    )
    source = Agent(
        name="Source",
        model=model,
        plugins=[package],
        experimental={"components": [Skills(script_runtime=runtime)]},
    )
    target = source.clone(name="Target", plugins=[replace(package, revision=revision)])
    entry = source.clone(handoffs=[handoff(target, tool_name_override="transfer")])
    result = await Runner.run(entry, "Run the report")
    outputs = [item.output for item in result.new_items if isinstance(item, ToolCallOutputItem)]
    if revision == "v1":
        assert outputs[-1] == "result"
    else:
        assert "Unknown script" in outputs[-1]
