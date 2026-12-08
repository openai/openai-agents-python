import asyncio
import json

import pytest

from openai_agents.codex import (
    Agent,
    CallbackProvider,
    ConversationState,
    InMemorySessionStorage,
    ResponsesProvider,
    RunError,
    RunHooks,
    RunResult,
    Session,
)

from .test_callback_provider import response_events


@pytest.mark.parametrize("legacy_first", [True, False])
def test_responses_provider_and_model_provider_share_saved_sessions(mock_model, legacy_first):
    from .test_model_provider import provider_server

    with provider_server("synthetic-legacy") as (legacy, model, headers):
        current = ResponsesProvider(base_url=legacy.base_url, api_key="synthetic-current")
        assert repr(current) == "ResponsesProvider()"
        first, second = (legacy, current) if legacy_first else (current, legacy)
        model.reply("First answer.")
        model.reply("Second answer.")

        async def run():
            storage = InMemorySessionStorage()
            agent = Agent(model="test", subagents=False)
            result = await agent.run("Start.", provider=first, storage=storage)
            assert result.output_text == "First answer."
            assert first.api_key not in result.state.to_json()
            assert first.base_url not in result.state.to_json()
            async with agent.stream(
                "Continue.", provider=second, storage=storage, session_id=result.session_id
            ) as stream:
                resumed = await stream.get_final_result()
            assert resumed.output_text == "Second answer."
            assert second.api_key not in resumed.state.to_json()

        asyncio.run(run())
        assert "First answer." in json.dumps(model.requests[1]["input"])
        assert headers == [(f"Bearer {p.api_key}", None, None) for p in (first, second)]
        assert not mock_model.requests


@pytest.mark.parametrize("python_first", [False, True])
@pytest.mark.parametrize("streaming", [False, True])
def test_handoff_uses_each_agents_provider_and_returns_to_session_default(
    mock_model, python_first, streaming
):
    python_requests = []
    python_calls = 0
    observed = []

    class Hooks(RunHooks):
        async def on_model_request(self, _context, agent, request):
            observed.append((agent.model, request.model))

    async def adapter(request):
        nonlocal python_calls
        python_calls += 1
        python_requests.append(request)
        transfer = not python_first or python_calls == 1
        item = None
        if transfer:
            item = {
                "type": "function_call",
                "name": "transfer_to_default",
                "call_id": "to_default",
                "arguments": "{}",
            }
        for event in response_events("Python answer.", item=item):
            yield event

    default = Agent(name="Default", model="default-model", tool_mode="direct", subagents=False)
    specialist = Agent(
        name="Python",
        model="python-model",
        provider=CallbackProvider(adapter=adapter),
        tool_mode="direct",
        subagents=False,
    )
    default.handoffs = [specialist]
    specialist.handoffs = [default]
    if not python_first:
        mock_model.call("transfer_to_python", {})
        mock_model.reply("Default answer.")
    else:
        mock_model.call("transfer_to_python", {})

    async def run():
        initial = specialist if python_first else default
        if streaming:
            events = [
                event async for event in initial.stream("Switch providers twice.", hooks=Hooks())
            ]
            result = events[-1]
            assert isinstance(result, RunResult)
        else:
            result = await initial.run("Switch providers twice.", hooks=Hooks())
        assert result.output_text == ("Python answer." if python_first else "Default answer.")
        assert "provider" not in result.state["sdk_settings"]["agent"]
        assert "api_key" not in result.state.to_json()
        return result

    asyncio.run(asyncio.wait_for(run(), 15))
    assert len(python_requests) == (2 if python_first else 1)
    assert len(mock_model.requests) == (1 if python_first else 2)
    assert all(request["model"] == "python-model" for request in python_requests)
    assert all(request["model"] == "default-model" for request in mock_model.requests)
    expected = (
        ["python-model", "default-model", "python-model"]
        if python_first
        else ["default-model", "python-model", "default-model"]
    )
    assert observed == [(model, model) for model in expected]


def test_agent_provider_overrides_explicit_default_but_handoff_restores_it(mock_model):
    from .test_model_provider import provider_server

    async def adapter(_request):
        for event in response_events(
            "",
            item={
                "type": "function_call",
                "name": "transfer_to_default",
                "call_id": "to_default",
                "arguments": "{}",
            },
        ):
            yield event

    target = Agent(name="Default", model="endpoint", subagents=False)
    agent = Agent(
        model="python",
        provider=CallbackProvider(adapter=adapter),
        handoffs=[target],
        subagents=False,
    )
    with provider_server("synthetic-default-key") as (provider, model, headers):
        model.reply("Explicit default.")
        result = asyncio.run(agent.run("Transfer.", provider=provider))
        assert result.output_text == "Explicit default."
        assert headers == [("Bearer synthetic-default-key", None, None)]
        assert len(model.requests) == 1
        assert provider.api_key not in result.state.to_json()
        assert provider.base_url not in result.state.to_json()
        assert not mock_model.requests


def test_agent_provider_resume_requires_fresh_binding_and_never_saves_callback(mock_model):
    calls = []

    async def adapter(request):
        calls.append(request)
        for event in response_events("Bound."):
            yield event

    async def run():
        storage = InMemorySessionStorage()
        agent = Agent(model="python", provider=CallbackProvider(adapter=adapter))
        assert "adapter" not in repr(agent)
        result = await agent.run("Start.", storage=storage)
        assert "provider" not in result.state["sdk_settings"]["agent"]
        with pytest.raises(RunError, match="Supply provider="):
            async with Session.resume(result.session_id, storage=storage):
                pytest.fail("Stored settings cannot bind a provider.")
        assert len(calls) == 1
        async with agent.session(storage=storage, session_id=result.session_id) as resumed:
            async with resumed.stream("Continue.") as stream:
                assert (await stream.get_final_result()).output_text == "Bound."
        raw = ConversationState.from_json(result.state.to_json())
        assert (await agent.run("Continue raw.", state=raw)).output_text == "Bound."

    asyncio.run(asyncio.wait_for(run(), 15))
    assert len(calls) == 3
    assert not mock_model.requests


@pytest.mark.parametrize("explicit_agent", [True, False], ids=["agent", "stored"])
def test_stored_agent_cannot_choose_provider_or_echo_its_credentials(mock_model, explicit_agent):
    mock_model.reply("Original.")

    async def run():
        storage = InMemorySessionStorage()
        agent = Agent(model="test")
        result = await agent.run("Start.", storage=storage)
        state = result.state
        assert state["version"] == 1
        state["sdk_settings"]["agent"]["provider"] = {
            "base_url": "https://synthetic-private.example/v1",
            "api_key": "synthetic-private-key",
        }
        async with storage.lock(result.session_id) as record:
            record.state = state
        with pytest.raises(RunError, match="cannot grant model providers") as error:
            if explicit_agent:
                await agent.run("Continue.", state=state)
            else:
                async with Session.resume(result.session_id, storage=storage):
                    pytest.fail("Stored state must never select a provider.")
        assert error.value.code == "invalid_state"
        assert "synthetic-private" not in str(error.value)

    asyncio.run(run())
    assert len(mock_model.requests) == 1


def test_native_child_uses_its_parents_provider_when_sibling_has_the_same_model(mock_model):
    requests, actor_requests = [], []
    parent_calls = 0

    async def sibling_adapter(_request):
        pytest.fail("Model IDs cannot select another agents provider.")
        yield

    sibling = Agent(
        name="Sibling", model="parent-model", provider=CallbackProvider(adapter=sibling_adapter)
    )

    class Hooks(RunHooks):
        async def on_model_request(self, _context, _agent, request):
            actor_requests.append(request.model)

    async def parent_adapter(request):
        nonlocal parent_calls
        requests.append(request)
        item = None
        if not request["client_metadata"].get("x-openai-subagent"):
            parent_calls += 1
            if parent_calls <= 2:
                item = {
                    "type": "function_call",
                    "namespace": "collaboration",
                    "name": "spawn_agent" if parent_calls == 1 else "wait_agent",
                    "call_id": f"collaboration_{parent_calls}",
                    "arguments": json.dumps(
                        {
                            "task_name": "child",
                            "message": "Answer.",
                            "fork_turns": "none",
                        }
                        if parent_calls == 1
                        else {}
                    ),
                }
        for event in response_events("Parent route.", item=item):
            yield event

    async def run():
        agent = Agent(
            model="parent-model",
            provider=CallbackProvider(adapter=parent_adapter),
            subagents=True,
            handoffs=[sibling],
        )
        async with agent.session(hooks=Hooks(), storage=InMemorySessionStorage()) as session:
            result = await session.run("Ask a child.")
            assert result.output_text == "Parent route."
            saved = result.state.to_json()
            relay = session._engine._filter
            assert relay is not None
            assert relay.token not in saved
            for route in relay.routes:
                assert route.decode() not in saved
            assert "provider" not in result.state["sdk_settings"]["agent"]
            assert "base_url" not in saved
            assert "api_key" not in saved

    asyncio.run(asyncio.wait_for(run(), 15))
    assert len(requests) == 4
    child = [r for r in requests if r["client_metadata"].get("x-openai-subagent")]
    assert len(child) == 1 and child[0]["model"] == "parent-model"
    assert actor_requests == ["parent-model"] * 3
    assert not mock_model.requests


def test_mixed_handoff_resume_requires_the_session_default_before_any_request(mock_model):
    from .test_model_provider import provider_server

    requests = []

    async def adapter(request):
        requests.append(request)
        item = None
        if len(requests) == 2:
            item = {
                "type": "function_call",
                "name": "transfer_to_default",
                "call_id": "to_default",
                "arguments": "{}",
            }
        for event in response_events("Python first.", item=item):
            yield event

    default = Agent(name="Default", model="endpoint", subagents=False)
    specialist = Agent(
        name="Python",
        model="python",
        provider=CallbackProvider(adapter=adapter),
        subagents=False,
    )
    default.handoffs = [specialist]
    specialist.handoffs = [default]
    with provider_server("synthetic-original-default") as (provider, model, headers):
        model.call("transfer_to_python", {})
        model.reply("Returned to the explicit default.")

        async def run():
            storage = InMemorySessionStorage()
            first = await default.run("Switch.", provider=provider, storage=storage)
            assert first.output_text == "Python first."
            for candidate in (
                specialist.session(storage=storage, session_id=first.session_id),
                specialist.session(state=ConversationState.from_json(first.state.to_json())),
            ):
                with pytest.raises(RunError, match="Supply provider=.*handoffs"):
                    async with candidate:
                        pytest.fail("An override cannot replace the missing session default.")
            assert len(requests) == 1 and len(model.requests) == 1
            async with specialist.session(
                storage=storage,
                session_id=first.session_id,
                provider=provider,
            ) as resumed:
                result = await resumed.run("Return.")
                assert result.output_text == "Returned to the explicit default."
                saved = result.state.to_json()
                assert provider.api_key not in saved and provider.base_url not in saved
                relay = resumed._engine._filter
                assert relay is not None
                assert relay.token not in saved
                for path in relay.routes:
                    assert path.decode() not in saved

        asyncio.run(asyncio.wait_for(run(), 15))
        assert len(requests) == len(model.requests) == 2
        assert headers == [("Bearer synthetic-original-default", None, None)] * 2
        assert not mock_model.requests


def test_model_steps_reject_agent_provider_before_dispatch(mock_model):
    from openai_agents.experimental.model_steps import use_model_steps

    async def adapter(_request):
        pytest.fail("Unsupported workflows must not call the model adapter.")
        yield

    async def execute(_request):
        pytest.fail("Unsupported workflows must not dispatch a worker.")

    async def run():
        with use_model_steps(execute):
            await Agent(model="python", provider=CallbackProvider(adapter=adapter)).run("Start.")

    with pytest.raises(RunError, match="Model steps do not support agent provider overrides"):
        asyncio.run(run())
    assert not mock_model.requests


def test_mixed_graph_requires_a_resume_default_before_the_first_handoff(mock_model):
    import os

    async def adapter(_request):
        pytest.fail("The root did not transfer to this provider.")
        yield

    specialist = Agent(name="Python", model="python", provider=CallbackProvider(adapter=adapter))
    root = Agent(model="default", handoffs=[specialist], subagents=False)
    mock_model.reply("No transfer.")
    mock_model.reply("Still default.")

    async def run():
        first = await root.run("Stay here.")
        assert first.state["sdk_settings"]["version"] == 3
        with pytest.raises(RunError, match="Supply provider=.*handoffs"):
            await root.run("Continue.", state=first.state)
        assert len(mock_model.requests) == 1
        provider = ResponsesProvider(
            base_url=os.environ["OPENAI_BASE_URL"],
            api_key="synthetic-restated-default",
        )
        second = await root.run("Continue.", state=first.state, provider=provider)
        assert second.output_text == "Still default."

    asyncio.run(asyncio.wait_for(run(), 15))
    assert len(mock_model.requests) == 2
