"""Keep tool presentation separate from native capability grants."""

import asyncio
from copy import deepcopy

import pytest

from openai_agents import Agent
from openai_agents.codex import ConversationState, Engine, RunError, function_tool
from openai_agents.codex._settings import SessionSettings, settings_for
from openai_agents.codex.engine import _prepare_session


@pytest.mark.parametrize("mode", ["direct", "codex"])
@pytest.mark.parametrize("native", [False, True])
def test_presentation_and_native_grants_are_independent(mode, native):
    @function_tool(name_override="exec")
    def application(value: int) -> str:
        return str(value)

    agent = Agent(model="fixture", tools=[application], tool_mode=mode, codex_tools=native)
    params, functions = _prepare_session(agent, None, None)
    assert params["local_scripts"] == (mode == "codex")
    assert params["codex_tools"] is native
    assert functions == {"exec": application}
    assert params["dynamic_tools"][0]["name"] == "exec"


def test_default_is_direct_without_native_grants():
    agent = Agent(model="fixture")
    assert agent.tool_mode == "direct" and agent.codex_tools is False
    params, _ = _prepare_session(agent, None, None)
    assert params["local_scripts"] is False and params["codex_tools"] is False


@pytest.mark.parametrize("grant", [{"tool_mode": "codex"}, {"codex_tools": True}])
def test_saved_settings_cannot_supply_a_current_grant(grant):
    saved = SessionSettings.read(settings_for(Agent(model="fixture", **grant), None))
    with pytest.raises(RunError) as failure:
        saved.bind(None)
    assert failure.value.code == "session_bindings_required"
    current = Agent(model="fixture")
    assert saved.bind(current) is current
    params, _ = _prepare_session(current, None, None)
    assert params["local_scripts"] is False and params["codex_tools"] is False


def test_explicit_current_agent_can_revoke_a_saved_function():
    @function_tool
    def previous(value: int) -> str:
        return str(value)

    saved = SessionSettings.read(settings_for(Agent(model="fixture", tools=[previous]), None))
    with pytest.raises(RunError, match="previous"):
        saved.bind(None)
    current = Agent(model="fixture", tools=[])
    assert saved.bind(current) is current
    params, functions = _prepare_session(current, None, None)
    assert params["dynamic_tools"] == [] and functions == {}


@pytest.mark.parametrize("cached_catalog", [False, True])
def test_open_preserves_historical_declarations_with_current_grants(monkeypatch, cached_catalog):
    history = [
        {"type": "response_item", "payload": {"type": kind, "tools": [{"name": "old"}]}}
        for kind in ("additional_tools", "tool_search_output")
    ]
    if cached_catalog:
        history.append(
            {
                "type": "world_state",
                "payload": {"state": {"top_level_tools": "old", "other": "kept"}},
            }
        )
    state = ConversationState({"version": 1, "thread_id": "thread", "items": history})
    before = deepcopy(state)
    sent = []

    async def request(_self, method, params):
        assert method == "open"
        sent.append(params)
        return {"thread_id": "thread"}

    monkeypatch.setattr(Engine, "_request", request)
    asyncio.run(Engine()._open_session(Agent(model="fixture"), None, state))
    assert sent[0]["state"] == before
    assert state == before
    assert sent[0]["codex_tools"] is False and sent[0]["local_scripts"] is False


@pytest.mark.parametrize("grant", [{"tool_mode": "codex"}, {"codex_tools": True}])
def test_model_steps_reject_native_or_script_grants_before_inference(grant):
    from openai_agents.experimental.model_steps import use_model_steps

    async def generate(_):
        pytest.fail("An unsupported grant must not schedule inference")

    with use_model_steps(generate), pytest.raises(RunError) as failure:
        asyncio.run(Agent(model="fixture", **grant).run("Run"))
    assert failure.value.code == "invalid_step"


def test_direct_application_exec_survives_native_compatibility_grant(mock_model, workspace):
    effects = []

    @function_tool(name_override="exec")
    def application(value: int) -> str:
        effects.append(value)
        return "application function"

    mock_model.call("exec", {"value": 7})
    mock_model.reply("Done")
    result = asyncio.run(
        Agent(model="gpt-6.2-sol", tools=[application], codex_tools=True).run(
            "Call the application", workspace=workspace
        )
    )
    assert effects == [7]
    assert result.final_output == "Done"
