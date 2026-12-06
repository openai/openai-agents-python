"""Exercise configured Agent providers, nested inheritance, and durable rebinding."""

import asyncio
import inspect
import runpy
from dataclasses import replace
from pathlib import Path
from typing import get_type_hints

import pytest
from pydantic import TypeAdapter

from openai_agents import Agent
from openai_agents.classic.models.interface import ModelProvider as ClassicModelProvider
from openai_agents.classic.testing import ScriptedModel, assistant_message, function_call
from openai_agents.classic.tracing.provider import DefaultTraceProvider
from openai_agents.codex import (
    ClassicProvider,
    ConversationState,
    InMemorySessionStorage,
    ModelProvider,
    ModelRoute,
    RunError,
    Session,
)
from openai_agents.codex.provider import Provider


@pytest.fixture(autouse=True)
def offline_only(monkeypatch):
    def blocked(*_args, **_kwargs):
        pytest.fail("Configured Classic agents must not use native execution or the network")

    monkeypatch.setattr("openai_agents.codex.engine._native", blocked)
    monkeypatch.setattr("socket.socket.connect", blocked)
    monkeypatch.setattr("socket.socket.connect_ex", blocked)
    monkeypatch.setattr(
        "openai_agents.classic.tracing.setup.GLOBAL_TRACE_PROVIDER", DefaultTraceProvider()
    )


def bridge(model, name="shared", key="synthetic-parent", stream=False):
    return ClassicProvider.from_model(model, name=name, resume_key=key, stream=stream)


def test_configured_classic_resolver_receives_the_explicit_model_name():
    model = ScriptedModel([[assistant_message("resolved")]])
    lookups = []

    class Resolver(ClassicModelProvider):
        def get_model(self, model_name):
            lookups.append(model_name)
            return model

    provider = ClassicProvider(
        model_provider=Resolver(), resume_key="synthetic-resolver", routes=(ModelRoute("shared"),)
    )
    result = asyncio.run(Agent(model="shared", provider=provider).run("resolve"))
    assert result.final_output == "resolved" and lookups == ["shared"]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("specialist_name", ["shared", "specialist"])
def test_configured_specialist_wins_and_unconfigured_child_inherits(stream, specialist_name):
    async def run():
        manager_model = ScriptedModel(
            [
                [
                    function_call(
                        "specialist", {"input": "private question"}, call_id="specialist"
                    ),
                    function_call("inherited", {"input": "public question"}, call_id="inherited"),
                ],
                [assistant_message("inherited parent answer")],
                [assistant_message("manager done")],
                [assistant_message("default again")],
            ]
        )
        specialist_model = ScriptedModel(
            [
                [assistant_message("specialist answer")],
                [assistant_message("specialist override answer")],
            ]
        )
        override_model = ScriptedModel(
            [
                [
                    function_call(
                        "specialist", {"input": "private override"}, call_id="specialist-override"
                    ),
                    function_call(
                        "inherited", {"input": "public override"}, call_id="inherited-override"
                    ),
                ],
                [assistant_message("inherited override answer")],
                [assistant_message("override answer")],
            ]
        )
        configured = bridge(manager_model, stream=stream)
        specialist = Agent(
            model=specialist_name,
            provider=bridge(
                specialist_model, name=specialist_name, key="synthetic-child", stream=stream
            ),
        )
        inherited = Agent(model="shared")
        app = Agent(
            model="shared",
            provider=configured,
            tools=[
                specialist.as_tool("specialist", "Ask specialist"),
                inherited.as_tool("inherited", "Ask parent route"),
            ],
        )
        if stream:
            events = [event async for event in app.stream("ask both")]
            result = events[-1]
            assert "".join(e.delta for e in events if e.type == "text_delta") == "manager done"
        else:
            result = await app.run("ask both")
        assert result.final_output == "manager done"
        assert [
            part["output"]
            for part in manager_model.calls[2].input
            if part.get("type") == "function_call_output"
        ] == ["specialist answer", "inherited parent answer"]
        assert "private question" in str(specialist_model.calls[0].input)
        assert "public question" not in str(specialist_model.calls[0].input)
        assert len(specialist_model.calls) == 1
        assert len(manager_model.calls) == 3
        assert all(
            call.streamed is stream for call in (*manager_model.calls, *specialist_model.calls)
        )

        override = bridge(override_model, key="synthetic-override", stream=stream)
        if stream:
            assert (
                await app.stream("override once", provider=override).get_final_result()
            ).final_output == "override answer"
            assert (
                await app.stream("default again", provider=None).get_final_result()
            ).final_output == "default again"
        else:
            assert (
                await app.run("override once", provider=override)
            ).final_output == "override answer"
            assert (await app.run("default again", provider=None)).final_output == "default again"
        assert app.provider is configured
        assert specialist.provider is not configured and inherited.provider is None
        assert [
            part["output"]
            for part in override_model.calls[2].input
            if part.get("type") == "function_call_output"
        ] == ["specialist override answer", "inherited override answer"]
        assert len(specialist_model.calls) == 2 and len(override_model.calls) == 3
        assert all(
            call.streamed is stream for call in (*override_model.calls, *specialist_model.calls)
        )
        manager_model.assert_complete()
        specialist_model.assert_complete()
        override_model.assert_complete()

    asyncio.run(run())


@pytest.mark.parametrize("entry", ["agent_session", "direct_session"])
def test_sessions_use_configured_default_and_explicit_override(entry):
    async def run():
        default_model = ScriptedModel([[assistant_message("configured")]])
        override_model = ScriptedModel([[assistant_message("session override")]])
        app = Agent(model="shared", provider=bridge(default_model))
        session = app.session() if entry == "agent_session" else Session(app)
        async with session:
            assert (await session.run("default")).final_output == "configured"
        override = bridge(override_model, key="other-account")
        session = (
            app.session(provider=override)
            if entry == "agent_session"
            else Session(app, provider=override)
        )
        async with session:
            assert (await session.run("override")).final_output == "session override"
        assert app.provider.resume_key == "synthetic-parent"

    asyncio.run(run())


@pytest.mark.parametrize(
    "path", ["state_run", "state_session", "stored_agent", "stored_resume", "missing_binding"]
)
def test_restoration_rejects_mismatched_or_missing_provider_before_dispatch(path):
    async def run():
        first_model = ScriptedModel([[assistant_message("seed")]])
        other_model = ScriptedModel([])
        configured = bridge(first_model)
        other = bridge(other_model, key="different-account")
        app = Agent(model="shared", provider=configured)
        storage = InMemorySessionStorage()
        async with app.session(storage=storage) as session:
            seed = await session.run("seed")
            session_id = session.id
        state = ConversationState.from_json(seed.state.to_json())
        assert state["sdk_settings"]["agent"]["model"] == "shared"
        assert "provider" not in state["sdk_settings"]["agent"]
        with pytest.raises(RunError) as error:
            if path == "state_run":
                await app.run("wrong", state=state, provider=other)
            elif path == "state_session":
                async with Agent(model="shared", provider=other).session(state=state):
                    pytest.fail("Mismatched state binding entered a session")
            elif path == "stored_agent":
                async with Agent(model="shared", provider=other).session(
                    storage=storage, session_id=session_id
                ):
                    pytest.fail("Mismatched stored binding entered a session")
            elif path == "stored_resume":
                async with Session.resume(session_id, storage=storage, provider=other):
                    pytest.fail("Mismatched resume binding entered a session")
            else:
                async with Session.resume(session_id, storage=storage):
                    pytest.fail("Missing binding started native execution")
        assert error.value.code == "session_bindings_required"
        assert not other_model.calls
        assert len(first_model.calls) == 1

    asyncio.run(run())


def test_configured_agent_can_resume_with_a_fresh_matching_provider():
    async def run():
        app = Agent(model="shared")
        seed = await app.run("seed", provider=bridge(ScriptedModel([[assistant_message("seed")]])))
        state = ConversationState.from_json(seed.state.to_json())
        model = ScriptedModel([[assistant_message("continued")]])
        rebound = replace(app, provider=bridge(model))
        assert (await rebound.run("continue", state=state)).final_output == "continued"
        assert "seed" in str(model.calls[0].input)

    asyncio.run(run())


def test_provider_is_typed_keyword_only_and_excluded_from_repr_and_serialization():
    secret = "SYNTHETIC_PROVIDER_SECRET_841"
    endpoint = ModelProvider(base_url="https://example.invalid/v1", api_key=secret)
    app = Agent(model="shared", provider=endpoint)
    parameter = inspect.signature(Agent).parameters["provider"]
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY and parameter.default is None
    assert get_type_hints(Agent)["provider"] == Provider | None
    assert get_type_hints(Agent)["model"] is str
    assert app.provider is endpoint
    assert "provider=" not in repr(app) and secret not in repr(app)
    serialized = TypeAdapter(Agent).dump_json(app).decode()
    assert secret not in serialized and "provider" not in serialized
    assert inspect.signature(Agent.run).parameters["provider"].default is None


def test_invalid_configured_and_per_call_provider_errors_do_not_fall_back():
    with pytest.raises(TypeError, match="provider requires"):
        Agent(model="shared", provider="invalid")
    model = ScriptedModel([])
    app = Agent(model="shared", provider=bridge(model))
    with pytest.raises(TypeError, match="provider requires"):
        asyncio.run(app.run("protected", provider="invalid"))
    with pytest.raises(RunError) as error:
        asyncio.run(replace(app, model="not-allowed").run("protected"))
    assert error.value.code == "unsupported_model" and not model.calls


def test_persisted_provider_data_cannot_supply_live_authority():
    async def run():
        model = ScriptedModel([[assistant_message("seed")]])
        app = Agent(model="shared", provider=bridge(model))
        result = await app.run("seed")
        state = ConversationState.from_json(result.state.to_json())
        state["sdk_settings"]["agent"]["provider"] = {
            "base_url": "https://example.invalid/v1",
            "api_key": "SYNTHETIC_FORGED_SECRET",
        }
        with pytest.raises(RunError) as error:
            await app.run("continue", state=state)
        assert error.value.code == "invalid_state"
        assert "SYNTHETIC_FORGED_SECRET" not in str(error.value)
        assert len(model.calls) == 1

    asyncio.run(run())


def test_configured_provider_example_runs_offline(capsys):
    path = Path(__file__).resolve().parents[3] / "examples/codex/agent_providers.py"
    asyncio.run(runpy.run_path(str(path))["main"]())
    assert capsys.readouterr().out.splitlines() == [
        "Both specialists completed",
        "One call with an override",
        "Back to the configured default",
    ]
