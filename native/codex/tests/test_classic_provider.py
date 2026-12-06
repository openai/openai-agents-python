"""Verify the Classic bridge's caller-facing names, authority and restart binding."""

import asyncio
import runpy
from dataclasses import replace
from pathlib import Path

import pytest

from openai_agents import Agent
from openai_agents.classic import ModelSettings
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
)


@pytest.fixture(autouse=True)
def offline_only(monkeypatch):
    def blocked(*_args, **_kwargs):
        pytest.fail("Classic bridge checks must not use native execution or the network")

    monkeypatch.setattr("openai_agents.codex.engine._native", blocked)
    monkeypatch.setattr("socket.socket.connect", blocked)
    monkeypatch.setattr("socket.socket.connect_ex", blocked)
    monkeypatch.setattr(
        "openai_agents.classic.tracing.setup.GLOBAL_TRACE_PROVIDER", DefaultTraceProvider()
    )


@pytest.mark.parametrize("stream", [False, True])
def test_prebuilt_model_has_one_explicit_name_and_can_restart(stream):
    class OwnedModel(ScriptedModel):
        closed = False

        async def close(self):
            self.closed = True

    async def run():
        first_model = OwnedModel([[assistant_message("first answer")]])
        first = ClassicProvider.from_model(
            first_model, name="assistant", resume_key="synthetic-account", stream=stream
        )
        app = Agent(model="assistant")
        initial = await app.run("first question", provider=first)
        assert initial.state["sdk_settings"]["agent"]["model"] == "assistant"
        state = ConversationState.from_json(initial.state.to_json())
        second_model = OwnedModel([[assistant_message("second answer")]])
        rebound = ClassicProvider.from_model(
            second_model, name="assistant", resume_key="synthetic-account", stream=stream
        )
        result = await app.run("continue", state=state, provider=rebound)
        assert result.final_output == "second answer"
        assert "first answer" in str(second_model.calls[0].input)
        assert result.state["sdk_settings"]["agent"]["model"] == "assistant"
        assert not first_model.closed and not second_model.closed
        assert "synthetic-account" not in state.to_json()

    asyncio.run(run())


def test_unlisted_name_is_rejected_before_resolver_or_model_activity():
    class Resolver(ClassicModelProvider):
        def get_model(self, model_name):
            pytest.fail(f"Unlisted route reached the resolver: {model_name}")

    bridge = ClassicProvider(
        model_provider=Resolver(), resume_key="synthetic-account", routes=(ModelRoute("allowed"),)
    )
    with pytest.raises(RunError) as error:
        asyncio.run(Agent(model="unlisted").run("protected", provider=bridge))
    assert error.value.code == "unsupported_model"


def test_single_model_factory_does_not_accept_another_name():
    model = ScriptedModel([])
    bridge = ClassicProvider.from_model(model, name="allowed", resume_key="synthetic-account")
    with pytest.raises(RunError) as error:
        asyncio.run(Agent(model="other").run("protected", provider=bridge))
    assert error.value.code == "unsupported_model" and not model.calls
    with pytest.raises(KeyError):
        bridge.model_provider.get_model("other")


@pytest.mark.parametrize(
    "changed", ["resume_key", "capabilities", "expected_adapter_model", "allowed_extras"]
)
def test_restart_rejects_changed_identity_or_route_policy_before_dispatch(changed):
    async def run():
        model = ScriptedModel([[assistant_message("seed")]])
        bridge = ClassicProvider.from_model(model, name="assistant", resume_key="account-a")
        seed = await Agent(model="assistant").run("seed", provider=bridge)
        untouched = ScriptedModel([])
        rebound = ClassicProvider.from_model(untouched, name="assistant", resume_key="account-a")
        if changed == "resume_key":
            rebound = replace(rebound, resume_key="account-b")
        elif changed == "capabilities":
            rebound = replace(rebound, routes=(ModelRoute("assistant", reasoning_efforts=()),))
        elif changed == "expected_adapter_model":
            rebound = replace(
                rebound, routes=(ModelRoute("assistant", expected_adapter_model="other"),)
            )
        else:
            rebound = replace(rebound, allowed_extras=("service_tier",))
        with pytest.raises(RunError) as error:
            await Agent(model="assistant").run("protected", state=seed.state, provider=rebound)
        assert error.value.code == "session_bindings_required" and not untouched.calls

    asyncio.run(run())


@pytest.mark.parametrize(
    "change,by_id,stream",
    [
        ("add", False, False),
        ("add", True, True),
        ("reorder", False, True),
        ("reorder", True, False),
    ],
)
def test_restart_ignores_unrelated_routes_and_route_order(change, by_id, stream):
    class Resolver(ClassicModelProvider):
        def __init__(self, model):
            self.model = model
            self.lookups = []

        def get_model(self, name):
            self.lookups.append(name)
            assert name == "assistant"
            return self.model

    async def run():
        model = ScriptedModel([[assistant_message("seed")], [assistant_message("continued")]])
        resolver = Resolver(model)
        bridge = ClassicProvider(
            model_provider=resolver,
            resume_key="synthetic-account",
            routes=(ModelRoute("assistant"), ModelRoute("unused")),
            stream=stream,
        )
        app = Agent(model="assistant")
        storage = InMemorySessionStorage()
        async with app.session(provider=bridge, storage=storage) as session:
            seed = await session.run("private seed")
            session_id = session.id
        routes = (
            (*bridge.routes, ModelRoute("another-unused"))
            if change == "add"
            else tuple(reversed(bridge.routes))
        )
        rebound = replace(bridge, routes=routes)
        if by_id:
            async with app.session(
                provider=rebound, storage=storage, session_id=session_id
            ) as resumed:
                result = await resumed.run("continue")
        else:
            result = await app.run("continue", provider=rebound, state=seed.state)
        assert result.final_output == "continued"
        assert "private seed" in str(model.calls[-1].input)
        assert "seed" in str(model.calls[-1].input)
        assert resolver.lookups == ["assistant", "assistant"]
        assert all(
            call.streamed is stream and call.model_settings.store is False for call in model.calls
        )
        assert "synthetic-account" not in result.state.to_json()
        assert "another-unused" not in result.state.to_json()

    asyncio.run(run())


def test_catalog_extension_preserves_replay_retirement_and_child_route_binding():
    async def run():
        children = []
        manager = ScriptedModel(
            [
                [function_call("ask", {"input": "child task"}, call_id="already-consumed")],
                [assistant_message("seed complete")],
                [function_call("ask", {"input": "repeat"}, call_id="already-consumed")],
            ]
        )
        child = ScriptedModel([[assistant_message("child answer")]])

        class Resolver(ClassicModelProvider):
            def get_model(self, name):
                return {"manager": manager, "child": child}[name]

        bridge = ClassicProvider(
            model_provider=Resolver(),
            resume_key="synthetic-account",
            routes=(ModelRoute("manager"), ModelRoute("child")),
        )

        def capture(result):
            children.append(result.state)
            return result.final_output

        approvals = []

        async def approve(request):
            approvals.append(request.call_id)
            return True

        app = Agent(
            model="manager",
            approval_handler=approve,
            tools=[
                Agent(model="child").as_tool(
                    "ask", "Ask", needs_approval=True, custom_output_extractor=capture
                )
            ],
        )
        first = await app.run("root private input", provider=bridge)
        assert first.final_output == "seed complete" and len(children) == 1
        extended = replace(bridge, routes=(*bridge.routes, ModelRoute("unused")))
        weaker = replace(app, tools=[replace(app.tools[0], needs_approval=False)])
        with pytest.raises(RunError) as policy:
            await weaker.run("continue", state=first.state, provider=extended)
        assert policy.value.code == "session_bindings_required" and len(manager.calls) == 2
        with pytest.raises(RunError) as repeated:
            await app.run("continue", state=first.state, provider=extended)
        assert repeated.value.code == "invalid_response"
        assert len(child.calls) == 1 and approvals == ["already-consumed"]
        assert "child answer" in str(manager.calls[-1].input)
        changed_child = replace(
            extended,
            routes=(
                ModelRoute("manager"),
                ModelRoute("child", reasoning_efforts=()),
                ModelRoute("unused"),
            ),
        )
        with pytest.raises(RunError) as mismatch:
            await Agent(model="child").run("continue", state=children[0], provider=changed_child)
        assert mismatch.value.code == "session_bindings_required" and len(child.calls) == 1

    asyncio.run(run())


@pytest.mark.parametrize("changed", ["adapter_resume_key", "privacy_settings", "route_mapping"])
def test_restart_retains_adapter_identity_and_request_privacy_boundaries(changed):
    async def run():
        seed_model = ScriptedModel([[assistant_message("seed")]])
        bridge = ClassicProvider.from_model(
            seed_model, name="assistant", resume_key="synthetic-account"
        )
        seed = await Agent(model="assistant").run("private history", provider=bridge)
        untouched = ScriptedModel([])
        rebound = ClassicProvider.from_model(
            untouched, name="assistant", resume_key="synthetic-account"
        )
        if changed == "adapter_resume_key":
            # The application owns adapter/account changes through its verified resume key.
            rebound = replace(rebound, resume_key="synthetic-other-adapter")
        elif changed == "route_mapping":
            rebound = replace(
                rebound,
                routes=(ModelRoute("assistant", expected_adapter_model="different-adapter-model"),),
            )
        else:
            rebound = replace(rebound, model_settings=ModelSettings(store=True))
        with pytest.raises(RunError) as error:
            await Agent(model="assistant").run("continue", state=seed.state, provider=rebound)
        expected = (
            "unsupported_storage" if changed == "privacy_settings" else "session_bindings_required"
        )
        assert error.value.code == expected and not untouched.calls
        assert "private history" not in str(error.value)
        assert error.value.__context__ is None and error.value.__cause__ is None

    asyncio.run(run())


def test_resolver_and_route_declarations_are_explicit_and_text_only():
    model = ScriptedModel([])
    with pytest.raises(TypeError, match="from_model"):
        ClassicProvider(model_provider=model, resume_key="account", routes=(ModelRoute("allowed"),))
    bridge = ClassicProvider.from_model(model, name="allowed", resume_key="account")
    with pytest.raises(ValueError, match="unique"):
        replace(bridge, routes=())
    with pytest.raises(ValueError, match="unique"):
        replace(bridge, routes=(ModelRoute("allowed"), ModelRoute("allowed")))
    with pytest.raises(TypeError):
        ModelRoute(name="allowed", inputs=("text",))
    with pytest.raises(RunError):
        asyncio.run(
            Agent(model="allowed").run(
                [{"type": "input_image", "image_url": "data:"}], provider=bridge
            )
        )
    assert not model.calls


def test_endpoint_model_provider_retains_its_existing_constructor():
    endpoint = ModelProvider(base_url="https://example.invalid/v1", api_key="synthetic")
    assert endpoint.base_url == "https://example.invalid/v1"
    assert endpoint.api_key == "synthetic"


def test_bridge_exports_use_the_same_public_classes():
    from openai_agents import codex
    from openai_agents.codex import provider

    assert codex.ClassicProvider is provider.ClassicProvider
    assert codex.ModelRoute is provider.ModelRoute
    assert {"ClassicProvider", "ModelRoute"}.issubset(codex.__all__)


def test_checkpoint_restores_with_equivalent_factory_and_resolver_routes():
    class IdentifiedModel(ScriptedModel):
        # This double exposes adapter identity without optional provider dependencies.
        def _provider_adapter(self):
            return "chat_completions", "implementation"

    class Resolver(ClassicModelProvider):
        def __init__(self, model):
            self.model = model

        def get_model(self, name):
            assert name == "assistant"
            return self.model

    async def run():
        provider = ClassicProvider.from_model(
            IdentifiedModel([[assistant_message("seed")]]),
            name="assistant",
            expected_adapter_model="implementation",
            resume_key="synthetic-account",
        )
        result = await Agent(model="assistant", provider=provider).run("seed")
        saved = ConversationState.from_json(result.state.to_json())
        model = IdentifiedModel([[assistant_message("continued")]])
        rebound = ClassicProvider(
            model_provider=Resolver(model),
            resume_key="synthetic-account",
            routes=(ModelRoute("assistant", expected_adapter_model="implementation"),),
        )
        continued = await Agent(model="assistant", provider=rebound).run("continue", state=saved)
        assert continued.final_output == "continued" and len(model.calls) == 1
        assert "seed" in str(model.calls[0].input)
        assert (
            continued.state["sdk_settings"]["provider_identity"]
            == saved["sdk_settings"]["provider_identity"]
        )
        assert continued.state["sdk_settings"]["agent"]["model"] == "assistant"

    asyncio.run(run())


@pytest.mark.parametrize("example", ["single_model", "multi_provider", "restart"])
def test_runnable_examples_use_the_public_bridge(example):
    path = Path(__file__).resolve().parents[3] / "examples/codex/classic_provider.py"
    namespace = runpy.run_path(str(path))
    assert asyncio.run(namespace[example]()) == "Offline answer"


@pytest.mark.parametrize("factory", [False, True])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("dictionary", [False, True])
def test_settings_inputs_normalize_at_construction_and_reach_the_model(factory, stream, dictionary):
    settings = {"temperature": 0.2, "reasoning": {"effort": "low"}}
    typed = ModelSettings(**settings)
    supplied = settings if dictionary else typed
    model = ScriptedModel([[assistant_message("configured")]])
    if factory:
        provider = ClassicProvider.from_model(
            model, name="assistant", resume_key="settings", model_settings=supplied, stream=stream
        )
    else:

        class Resolver(ClassicModelProvider):
            def get_model(self, model_name):
                assert model_name == "assistant"
                return model

        provider = ClassicProvider(
            model_provider=Resolver(),
            resume_key="settings",
            routes=(ModelRoute("assistant"),),
            model_settings=supplied,
            stream=stream,
        )
    assert isinstance(provider.model_settings, ModelSettings)
    assert provider.model_settings.temperature == 0.2
    assert provider.model_settings.reasoning.effort == "low"
    if not dictionary:
        assert provider.model_settings is typed

    async def run():
        app = Agent(model="assistant", provider=provider)
        result = await app.stream("check").get_final_result() if stream else await app.run("check")
        assert result.final_output == "configured"

    asyncio.run(run())
    assert model.calls[0].model_settings.temperature == 0.2
    assert model.calls[0].streamed is stream
    assert settings == {"temperature": 0.2, "reasoning": {"effort": "low"}}


@pytest.mark.parametrize("factory", [False, True])
@pytest.mark.parametrize(
    "settings",
    [
        {"SYNTHETIC_PRIVATE_FIELD": "SYNTHETIC_PRIVATE_VALUE"},
        {"temperature": "SYNTHETIC_PRIVATE_VALUE"},
        {"reasoning": {"effort": "SYNTHETIC_PRIVATE_VALUE"}},
        "SYNTHETIC_PRIVATE_VALUE",
    ],
)
def test_malformed_settings_fail_at_construction_without_private_arguments(factory, settings):
    model = ScriptedModel([])

    class Resolver(ClassicModelProvider):
        def get_model(self, _model_name):
            pytest.fail("Invalid settings reached a resolver")

    with pytest.raises(TypeError) as error:
        if factory:
            ClassicProvider.from_model(
                model, name="assistant", resume_key="settings", model_settings=settings
            )
        else:
            ClassicProvider(
                model_provider=Resolver(),
                resume_key="settings",
                routes=(ModelRoute("assistant"),),
                model_settings=settings,
            )
    assert "model_settings" in str(error.value)
    assert "SYNTHETIC_PRIVATE" not in str(error.value) + repr(error.value.args)
    assert error.value.__context__ is None and error.value.__cause__ is None
    assert not model.calls


def test_public_adapter_assertion_and_deprecated_engine_signatures():
    import inspect

    from openai_agents.codex import Engine

    expected = (
        (
            ModelRoute,
            (
                "name",
                "context_window",
                "reasoning_efforts",
                "default_reasoning_effort",
                "service_tiers",
                "supports_reasoning_summary",
                "supports_verbosity",
                "expected_adapter_model",
            ),
        ),
        (
            ClassicProvider.from_model,
            (
                "model",
                "name",
                "resume_key",
                "expected_adapter_model",
                "model_settings",
                "stream",
                "reset_tool_choice",
                "allowed_extras",
            ),
        ),
    )
    for target, names in expected:
        params = inspect.signature(target).parameters
        assert tuple(params) == names
        assert params["expected_adapter_model"].default is None
    for target in (Engine.run, Engine.stream):
        param = inspect.signature(target).parameters["provider"]
        assert str(param.annotation) == "ModelProvider | None" and param.default is None
        assert "Classic" in target.__doc__ and "Agent" in target.__doc__
    with pytest.raises(ValueError, match="adapter"):
        ModelRoute("assistant", expected_adapter_model=" ")
