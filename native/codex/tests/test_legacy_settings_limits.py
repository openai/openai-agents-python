"""Version-4 compaction policy cannot be imported from a legacy settings record."""

import asyncio
from copy import deepcopy
from dataclasses import asdict

import pytest

from openai_agents.codex import (
    Agent,
    ConversationState,
    InMemorySessionStorage,
    ModelProvider,
    RunError,
    RunLimits,
    Session,
    function_tool,
)


async def snapshot(version):
    """Produce an empty, genuine settings record without any model work."""

    @function_tool(input_transform=lambda args: args)
    def echo(value: str) -> str:
        return value

    agent = Agent(model="fixture", tools=[echo] if version == 2 else [])
    provider = (
        ModelProvider(base_url="http://127.0.0.1:1/v1", api_key="synthetic-key")
        if version == 3
        else None
    )
    storage = InMemorySessionStorage()
    async with agent.session(storage=storage, provider=provider, environment=None) as session:
        state = ConversationState.from_json(session.snapshot().to_json())
        session_id = session.id
    assert state["sdk_settings"]["version"] == version
    return agent, provider, storage, session_id, state


async def restore(route, agent, provider, storage, session_id, state):
    if route == "explicit":
        return agent.session(state=state, provider=provider, environment=None)
    async with storage.lock(session_id) as record:
        record.state = deepcopy(state)
    if route == "unbound":
        return Session.resume(session_id, storage=storage, provider=provider, environment=None)
    return agent.session(
        storage=storage, session_id=session_id, provider=provider, environment=None
    )


@pytest.mark.parametrize("version", [1, 2, 3])
@pytest.mark.parametrize("route", ["explicit", "bound"])
@pytest.mark.parametrize(
    "limits",
    [{}, asdict(RunLimits(auto_compact=True)), "wrong", {"auto_compact": "true"}],
    ids=["non-null-defaults", "automatic", "malformed", "coercible"],
)
def test_legacy_limits_rejected_before_restore_or_model_work(mock_model, version, route, limits):
    async def run():
        agent, provider, storage, key, state = await snapshot(version)
        state["sdk_settings"]["agent"]["limits"] = deepcopy(limits)
        original = deepcopy(state)
        session = await restore(route, agent, provider, storage, key, state)
        with pytest.raises(RunError) as error:
            async with session:
                pass
        assert error.value.code == "invalid_state"
        assert state == original and agent.limits is None

    asyncio.run(run())
    assert not mock_model.requests


@pytest.mark.parametrize("version", [1, 3])
def test_unbound_legacy_restore_rejects_limits_before_binding(mock_model, version):
    async def run():
        agent, provider, storage, key, state = await snapshot(version)
        state["sdk_settings"]["agent"]["limits"] = asdict(RunLimits(auto_compact=True))
        session = await restore("unbound", agent, provider, storage, key, state)
        with pytest.raises(RunError) as error:
            async with session:
                pass
        assert error.value.code == "invalid_state"

    asyncio.run(run())
    assert not mock_model.requests


@pytest.mark.parametrize("version", [1, 2, 3])
@pytest.mark.parametrize("route", ["explicit", "bound"])
@pytest.mark.parametrize("field", ["missing", "null"])
@pytest.mark.parametrize(
    "host_limits",
    [None, RunLimits(auto_compact=True, auto_compact_token_limit=1000)],
    ids=["omitted-host", "explicit-host"],
)
def test_authentic_legacy_limits_and_current_host_configuration_are_preserved(
    mock_model, version, route, field, host_limits
):
    async def run():
        agent, provider, storage, key, state = await snapshot(version)
        if field == "missing":
            state["sdk_settings"]["agent"].pop("limits", None)
        else:
            state["sdk_settings"]["agent"]["limits"] = None
        original = deepcopy(state)
        agent.limits = host_limits
        session = await restore(route, agent, provider, storage, key, state)
        async with session:
            saved = session.snapshot()["sdk_settings"]
            assert saved["agent"].get("limits") == (asdict(host_limits) if host_limits else None)
            assert saved["version"] == (4 if host_limits else version)
        assert agent.limits is host_limits and state == original

    asyncio.run(run())
    assert not mock_model.requests


@pytest.mark.parametrize("version", [1, 3])
@pytest.mark.parametrize("field", ["missing", "null"])
def test_authentic_unbound_legacy_restore_stays_supported(mock_model, version, field):
    async def run():
        agent, provider, storage, key, state = await snapshot(version)
        if field == "missing":
            state["sdk_settings"]["agent"].pop("limits", None)
        session = await restore("unbound", agent, provider, storage, key, state)
        async with session:
            assert session.snapshot()["sdk_settings"]["agent"].get("limits") is None

    asyncio.run(run())
    assert not mock_model.requests


@pytest.mark.parametrize("route", ["explicit", "bound", "unbound"])
@pytest.mark.parametrize("host_limits", [None, RunLimits()], ids=["inherit", "explicit-disable"])
def test_real_version_four_keeps_saved_policy_or_current_override(mock_model, route, host_limits):
    async def run():
        saved_limits = RunLimits(auto_compact=True)
        agent = Agent(model="fixture", limits=saved_limits)
        storage = InMemorySessionStorage()
        async with agent.session(storage=storage, environment=None) as original:
            key, state = original.id, original.snapshot()
        assert state["sdk_settings"]["version"] == 4
        current = Agent(model="fixture", limits=host_limits)
        session = await restore(route, current, None, storage, key, state)
        async with session:
            expected = saved_limits if route == "unbound" or host_limits is None else host_limits
            assert session.snapshot()["sdk_settings"]["agent"]["limits"] == asdict(expected)
        assert current.limits is host_limits

    asyncio.run(run())
    assert not mock_model.requests


@pytest.mark.parametrize("version", [1, 2, 3])
def test_explicit_host_limits_do_not_repair_incompatible_stored_limits(mock_model, version):
    async def run():
        agent, provider, storage, key, state = await snapshot(version)
        state["sdk_settings"]["agent"]["limits"] = asdict(RunLimits(auto_compact=True))
        host_limits = RunLimits()
        agent.limits = host_limits
        session = await restore("bound", agent, provider, storage, key, state)
        with pytest.raises(RunError) as error:
            async with session:
                pass
        assert error.value.code == "invalid_state" and agent.limits is host_limits

    asyncio.run(run())
    assert not mock_model.requests


@pytest.mark.parametrize(
    "entry",
    ["run", "stream", "runner", "engine-run", "engine-stream", "legacy-run", "legacy-stream"],
)
def test_oldest_explicit_binding_rejects_before_public_turn_dispatch(mock_model, entry):
    from openai_agents.codex import Engine, Runner

    async def consume(events):
        async with events:
            await events.get_final_result()

    async def run():
        agent, provider, storage, key, state = await snapshot(1)
        state["sdk_settings"]["agent"]["limits"] = asdict(RunLimits(auto_compact=True))
        with pytest.raises(RunError) as error:
            if entry == "run":
                await agent.run("Must not be submitted", state=state)
            elif entry == "stream":
                await consume(agent.stream("Must not be submitted", state=state))
            elif entry == "runner":
                await Runner.run(agent, "Must not be submitted", state=state)
            elif entry.startswith("engine-"):
                async with Engine() as engine:
                    if entry == "engine-run":
                        await engine.run(agent, "Must not be submitted", state=state)
                    else:
                        await consume(engine.stream(agent, "Must not be submitted", state=state))
            else:
                async with storage.lock(key) as record:
                    record.state = deepcopy(state)
                if entry == "legacy-run":
                    await agent.run("Must not be submitted", store=storage, conversation_id=key)
                else:
                    await consume(
                        agent.stream("Must not be submitted", store=storage, conversation_id=key)
                    )
        assert error.value.code == "invalid_state" and agent.limits is None

    asyncio.run(run())
    assert not mock_model.requests
