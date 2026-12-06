"""Public restoration rejects settings outside T01's published contract.

Each checkpoint starts with a genuine completed presentation turn. Foreign field
groups are data, not imports or implementations of the sibling features.
"""

import asyncio
import os
from copy import deepcopy
from dataclasses import replace

import pytest

from openai_agents.codex import (
    Agent,
    ConversationState,
    Engine,
    InMemorySessionStorage,
    ModelProvider,
    RunError,
    Session,
    function_tool,
)


@function_tool
def previous() -> str:
    return "Previous handler."


@function_tool
def current() -> str:
    return "Current handler."


async def saved_turn(mock_model, version, *, native=False):
    tool = replace(previous, input_transform=lambda arguments: arguments)
    agent = Agent(
        model="fixture",
        tools=[tool] if version in (5, 6) else [previous] if native else [],
        tool_mode="codex" if native else "direct",
        codex_tools=native,
    )
    provider = (
        ModelProvider(base_url=os.environ["OPENAI_BASE_URL"], api_key="synthetic-provider-key")
        if version == 6
        else None
    )
    storage = InMemorySessionStorage()
    mock_model.reply("Original history.")
    result = await agent.run("Start.", storage=storage, environment=None, provider=provider)
    assert result.state["version"] == result.state["sdk_settings"]["version"] == version
    return agent, provider, storage, result


def watch_opens(monkeypatch):
    opens = []
    request = Engine._request

    async def observed(engine, method, params):
        if method == "open":
            opens.append(deepcopy(params))
        return await request(engine, method, params)

    monkeypatch.setattr(Engine, "_request", observed)
    return opens


def damage_settings(settings, damage):
    if damage == "missing_mode":
        del settings["agent"]["tool_mode"]
    elif damage == "missing_grant":
        del settings["agent"]["codex_tools"]
    elif damage == "missing_functions":
        del settings["agent"]["tools"]
    elif damage == "missing_binding_flag":
        del settings["needs_approval_handler"]
    elif damage == "coerced_grant":
        settings["agent"]["codex_tools"] = 0
    elif damage == "foreign_agent_only":
        settings["agent"]["limits"] = {"max_steps": 3}
    elif damage == "foreign_root_only":
        settings["needs_provider"] = True
    elif damage == "foreign_steps":
        settings["agent"]["limits"] = {"max_steps": 3}
        settings["needs_provider"] = True
        settings["needs_tool_policies"] = False
    elif damage == "foreign_compaction":
        settings["agent"]["limits"] = {"auto_compact": True}
        settings["agent"]["should_trigger_compaction"] = None
        settings["needs_compaction_decision"] = True
    elif damage == "foreign_checks":
        settings["agent"]["checks"] = []
        settings["needs_checks"] = True
        settings["needs_run_checks"] = True
    else:
        raise AssertionError(damage)


@pytest.mark.parametrize("route", ["raw", "stored"])
@pytest.mark.parametrize("version", [4, 5, 6])
@pytest.mark.parametrize(
    "damage",
    [
        "missing_mode",
        "missing_grant",
        "missing_functions",
        "missing_binding_flag",
        "coerced_grant",
        "foreign_agent_only",
        "foreign_root_only",
        "foreign_steps",
        "foreign_compaction",
        "foreign_checks",
    ],
)
def test_reject_missing_or_foreign_presentation_contract(
    mock_model, monkeypatch, route, version, damage
):
    async def run():
        agent, provider, storage, first = await saved_turn(mock_model, version)
        state = ConversationState.from_json(first.state.to_json())
        damage_settings(state["sdk_settings"], damage)
        original = deepcopy(state)
        async with storage.lock(first.session_id) as record:
            record.state = state
        opens = watch_opens(monkeypatch)
        options = (
            {"state": state}
            if route == "raw"
            else {
                "session_id": first.session_id,
                "storage": storage,
            }
        )
        session = agent.session(environment=None, provider=provider, **options)
        with pytest.raises(RunError) as invalid:
            async with session:
                pytest.fail("A foreign or incomplete contract entered the native session")
        assert invalid.value.code == "invalid_state"
        assert not opens and len(mock_model.requests) == 1
        assert session._engine._native is None
        assert state == original
        async with storage.lock(first.session_id) as record:
            assert record.state == original
        assert first.state["sdk_settings"]["agent"]["tool_mode"] == "direct"
        assert agent.tool_mode == "direct" and agent.codex_tools is False

    asyncio.run(asyncio.wait_for(run(), 20))


@pytest.mark.parametrize("route", ["raw", "stored"])
@pytest.mark.parametrize("version", [4, 5, 6])
def test_genuine_presentation_contract_preserves_live_requirements(
    mock_model, monkeypatch, route, version
):
    async def run():
        agent, provider, storage, first = await saved_turn(mock_model, version)
        opens = watch_opens(monkeypatch)
        options = (
            {"state": first.state}
            if route == "raw"
            else {
                "session_id": first.session_id,
                "storage": storage,
            }
        )
        if version in (5, 6):
            with pytest.raises(RunError, match="input_transform") as policy:
                async with replace(agent, tools=[previous]).session(
                    environment=None, provider=provider, **options
                ):
                    pytest.fail("A presentation record still requires its live tool policy")
            assert policy.value.code == "session_bindings_required"
            assert not opens
        if version == 6:
            with pytest.raises(RunError, match="provider") as missing:
                async with agent.session(environment=None, **options):
                    pytest.fail("Version 6 requires the current provider")
            assert missing.value.code == "session_bindings_required"
            assert not opens
        async with agent.session(environment=None, provider=provider, **options) as session:
            assert session.snapshot()["sdk_settings"] == first.state["sdk_settings"]
        assert len(opens) == 1
        assert opens[0]["local_scripts"] is False and opens[0]["codex_tools"] is False
        assert ("provider" in opens[0]) == (version == 6)
        assert len(mock_model.requests) == 1

    asyncio.run(asyncio.wait_for(run(), 20))


@pytest.mark.parametrize("route", ["raw", "stored"])
def test_current_caller_keeps_tool_authority_on_valid_restore(mock_model, monkeypatch, route):
    async def run():
        _, _, storage, first = await saved_turn(mock_model, 4, native=True)
        before = deepcopy(first.state)
        agent = Agent(model="fixture", tools=[current])
        opens = watch_opens(monkeypatch)
        options = (
            {"state": first.state}
            if route == "raw"
            else {
                "session_id": first.session_id,
                "storage": storage,
            }
        )
        async with agent.session(environment=None, **options) as session:
            saved = session.snapshot()["sdk_settings"]["agent"]
            assert saved["tool_mode"] == "direct" and saved["codex_tools"] is False
            assert [tool["name"] for tool in saved["tools"]] == ["current"]
        assert len(opens) == 1
        assert opens[0]["local_scripts"] is False and opens[0]["codex_tools"] is False
        assert [tool["name"] for tool in opens[0]["dynamic_tools"]] == ["current"]
        assert first.state == before
        assert agent.tools == [current] and agent.codex_tools is False
        assert len(mock_model.requests) == 1

    asyncio.run(asyncio.wait_for(run(), 20))


@pytest.mark.parametrize("route", ["raw", "stored"])
@pytest.mark.parametrize("version", [1, 2, 3])
def test_legacy_contract_still_accepts_missing_presentation_fields(
    mock_model, monkeypatch, route, version
):
    async def run():
        agent, provider, storage, first = await saved_turn(mock_model, version + 3)
        state = ConversationState.from_json(first.state.to_json())
        # Recreate the documented pre-presentation shape using its common writer fields.
        state["version"] = state["sdk_settings"]["version"] = version
        del state["sdk_settings"]["agent"]["tool_mode"]
        del state["sdk_settings"]["agent"]["codex_tools"]
        before = deepcopy(state)
        async with storage.lock(first.session_id) as record:
            record.state = state
        opens = watch_opens(monkeypatch)
        options = (
            {"state": state}
            if route == "raw"
            else {
                "session_id": first.session_id,
                "storage": storage,
            }
        )
        if version == 3:
            with pytest.raises(RunError, match="provider"):
                async with agent.session(environment=None, **options):
                    pytest.fail("Legacy version 3 still requires a provider")
            assert not opens
        async with agent.session(environment=None, provider=provider, **options) as session:
            assert session.snapshot()["version"] == version + 3
        assert len(opens) == 1 and state == before
        assert opens[0]["local_scripts"] is False and opens[0]["codex_tools"] is False
        assert ("provider" in opens[0]) == (version == 3)
        assert len(mock_model.requests) == 1

    asyncio.run(asyncio.wait_for(run(), 20))


@pytest.mark.parametrize("damage", ["foreign_steps", "foreign_compaction", "foreign_checks"])
def test_unbound_stored_resume_rejects_foreign_requirements(mock_model, monkeypatch, damage):
    async def run():
        _, _, storage, first = await saved_turn(mock_model, 4)
        async with storage.lock(first.session_id) as record:
            damage_settings(record.state["sdk_settings"], damage)
            before = deepcopy(record.state)
        opens = watch_opens(monkeypatch)
        session = Session.resume(first.session_id, storage=storage, environment=None)
        with pytest.raises(RunError) as invalid:
            async with session:
                pytest.fail("Default process credentials cannot waive foreign bindings")
        assert invalid.value.code == "invalid_state"
        assert not opens and len(mock_model.requests) == 1
        assert session._engine._native is None
        async with storage.lock(first.session_id) as record:
            assert record.state == before

    asyncio.run(asyncio.wait_for(run(), 20))


def test_valid_stored_native_grant_still_requires_a_current_agent(mock_model, monkeypatch):
    async def run():
        _, _, storage, first = await saved_turn(mock_model, 4, native=True)
        opens = watch_opens(monkeypatch)
        with pytest.raises(RunError) as missing:
            async with Session.resume(first.session_id, storage=storage, environment=None):
                pytest.fail("A stored native grant cannot replace the caller's authority")
        assert missing.value.code == "session_bindings_required"
        assert not opens and len(mock_model.requests) == 1

    asyncio.run(asyncio.wait_for(run(), 20))
