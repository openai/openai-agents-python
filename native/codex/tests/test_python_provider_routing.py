"""Python model routing, credential ownership, and pre-dispatch guarantees."""

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import replace

import pytest

from openai_agents import Agent
from openai_agents.classic import ModelSettings, MultiProvider
from openai_agents.classic.models.interface import ModelProvider, ModelTracing
from openai_agents.classic.models.multi_provider import MultiProviderMap
from openai_agents.classic.testing import ModelStep, ScriptedModel, assistant_message, function_call
from openai_agents.codex import (
    ConversationState,
    InMemorySessionStorage,
    ProviderModel,
    PythonProvider,
    RunError,
    function_tool,
)


@pytest.fixture(autouse=True)
def no_native_or_network(monkeypatch):
    def blocked(*_args, **_kwargs):
        pytest.fail("Python providers must not start native execution or use the network")

    monkeypatch.setattr("openai_agents.codex.engine._native", blocked)
    monkeypatch.setattr("socket.socket.connect", blocked)
    monkeypatch.setattr("socket.socket.connect_ex", blocked)


def route(model, **kwargs):
    return PythonProvider(
        implementation=model,
        identity="synthetic-account",
        models=(ProviderModel("fixture"),),
        **kwargs,
    )


class Resolver(ModelProvider):
    def __init__(self, models):
        self.models = models
        self.lookups = []

    def get_model(self, name):
        self.lookups.append(name)
        return self.models[name]


@pytest.mark.parametrize("stream", [False, True])
def test_two_providers_and_scripted_specialists_share_one_workflow(stream):
    manager = ScriptedModel(
        [
            [
                function_call("left", {"input": "question A"}, call_id="left-1"),
                function_call("right", {"input": "question B"}, call_id="right-1"),
            ],
            [assistant_message("complete")],
        ]
    )
    left_model = ScriptedModel([[assistant_message("left answer")]])
    right_model = ScriptedModel([[assistant_message("right answer")]])
    left = Resolver({"manager": manager, "specialist": left_model})
    right = Resolver({"specialist": right_model})
    mapping = MultiProviderMap()
    mapping.add_provider("left", left)
    mapping.add_provider("right", right)
    provider = PythonProvider(
        implementation=MultiProvider(provider_map=mapping),
        identity="two-approved-providers",
        stream=stream,
        models=tuple(
            ProviderModel(name) for name in ("left/manager", "left/specialist", "right/specialist")
        ),
    )
    tools = [
        Agent(model="left/specialist").as_tool("left", "Ask left"),
        Agent(model="right/specialist").as_tool("right", "Ask right"),
    ]

    async def run():
        app = Agent(model="left/manager", tools=tools)
        if not stream:
            return [await app.run("start", provider=provider)]
        events = [event async for event in app.stream("start", provider=provider)]
        return events

    events = asyncio.run(run())
    assert events[-1].final_output == "complete"
    assert left.lookups == ["manager", "specialist"] and right.lookups == ["specialist"]
    assert [
        part["output"]
        for part in manager.calls[1].input
        if part.get("type") == "function_call_output"
    ] == ["left answer", "right answer"]
    assert "question A" in str(left_model.calls[0].input)
    assert "question B" not in str(left_model.calls[0].input)
    assert "question B" in str(right_model.calls[0].input)
    if stream:
        assert "".join(event.delta for event in events if event.type == "text_delta") == "complete"
    for model in (manager, left_model, right_model):
        assert all(
            call.streamed is stream
            and call.tracing == ModelTracing.DISABLED
            and call.model_settings.store is False
            for call in model.calls
        )
        model.assert_complete()


def test_per_run_provider_switch_is_local_to_that_call():
    first = ScriptedModel([[assistant_message("one")], [assistant_message("one again")]])
    second = ScriptedModel([[assistant_message("two")]])
    app = Agent(model="fixture")

    async def run():
        a = route(first)
        b = replace(route(second), identity="second-approved-account")
        results = [
            await app.run("a", provider=a),
            await app.run("b", provider=b),
            await app.run("c", provider=a),
        ]
        return [result.final_output for result in results]

    assert asyncio.run(run()) == ["one", "two", "one again"]
    first.assert_complete()
    second.assert_complete()


@pytest.mark.parametrize("stream", [False, True])
def test_same_model_id_uses_each_specialists_explicit_session_provider(stream):
    manager = ScriptedModel(
        [
            [
                function_call("left", {"input": "A"}, call_id="a"),
                function_call("right", {"input": "B"}, call_id="b"),
            ],
            [assistant_message("done")],
        ]
    )
    left_model = ScriptedModel([[assistant_message("left account")]])
    right_model = ScriptedModel([[assistant_message("right account")]])
    left = Resolver({"fixture": left_model})
    right = Resolver({"fixture": right_model})

    async def run():
        # Session bindings are the existing per-agent provider surface. The shared
        # model ID deliberately cannot distinguish these two application-owned routes.
        async with (
            Agent(model="fixture").session(provider=route(left, stream=stream)) as a,
            Agent(model="fixture").session(
                provider=replace(route(right, stream=stream), identity="right-account")
            ) as b,
        ):

            @function_tool(name_override="left")
            async def ask_left(input: str):
                return (await a.run(input)).final_output

            @function_tool(name_override="right")
            async def ask_right(input: str):
                return (await b.run(input)).final_output

            app = Agent(model="fixture", tools=[ask_left, ask_right])
            if stream:
                events = [
                    event async for event in app.stream("ask", provider=route(manager, stream=True))
                ]
                assert (
                    "".join(event.delta for event in events if event.type == "text_delta") == "done"
                )
                return events[-1]
            return await app.run("ask", provider=route(manager))

    result = asyncio.run(run())
    assert result.final_output == "done"
    assert left.lookups == ["fixture"] and right.lookups == ["fixture"]
    assert [
        item["output"]
        for item in manager.calls[-1].input
        if item.get("type") == "function_call_output"
    ] == ["left account", "right account"]
    assert all(
        call.streamed is stream
        for model in (manager, left_model, right_model)
        for call in model.calls
    )


@pytest.mark.parametrize("stream", [False, True])
def test_approval_remains_on_the_existing_callback_boundary(stream):
    effects = []

    @function_tool(needs_approval=True)
    async def write():
        effects.append("write")
        return "done"

    async def deny(request):
        assert request.details["tool"] == "write"
        return False

    model = ScriptedModel(
        [[function_call("write", {}, call_id="call-1")], [assistant_message("declined")]]
    )
    result = asyncio.run(
        Agent(model="fixture", tools=[write], approval_handler=deny).run(
            "write", provider=route(model, stream=stream)
        )
    )
    assert effects == [] and result.final_output == "declined"
    assert model.calls[1].input[-1]["output"] == "Rejected by application"


@pytest.mark.parametrize(
    "update",
    [
        {"name": "undeclared"},
        {"provider_data": {"tool_authority": "write"}},
        {"arguments": '{"x":0,"x":1}'},
        {"caller": {"type": "program", "id": "untrusted"}},
    ],
)
def test_invalid_batch_never_enters_even_the_first_handler(update):
    effects = []

    @function_tool
    def write(x: int):
        effects.append(x)
        return "done"

    bad = function_call("write", {"x": 1}, call_id="bad").model_copy(update=update)
    model = ScriptedModel([[function_call("write", {"x": 0}, call_id="first"), bad]])
    with pytest.raises(RunError) as error:
        asyncio.run(Agent(model="fixture", tools=[write]).run("start", provider=route(model)))
    assert error.value.code == "invalid_response" and effects == []


@pytest.mark.parametrize(
    "settings",
    [
        ModelSettings(store=True),
        ModelSettings(context_management=[{"type": "compaction"}]),
        ModelSettings(extra_args={"tools": [{"type": "web_search"}]}),
        ModelSettings(extra_headers={"authorization": "synthetic"}),
        ModelSettings(tool_choice="undeclared"),
    ],
)
def test_unsupported_settings_block_before_model_invocation(settings):
    model = ScriptedModel([])
    with pytest.raises(RunError):
        asyncio.run(
            Agent(model="fixture").run("protected", provider=route(model, model_settings=settings))
        )
    assert not model.calls


@pytest.mark.parametrize(
    "provider_error",
    [
        RuntimeError("private provider payload"),
        RunError("private provider payload", code="private-code"),
    ],
)
def test_provider_failures_do_not_export_payloads_or_exception_chains(provider_error):
    model = ScriptedModel([ModelStep.raise_error(provider_error)])
    with pytest.raises(RunError) as error:
        asyncio.run(Agent(model="fixture").run("start", provider=route(model)))
    assert error.value.code == "model_error"
    assert "private" not in str(error.value) + repr(error.value.details)
    assert error.value.__context__ is None and error.value.__cause__ is None


def test_validated_call_metadata_is_replayed_and_model_lifetime_stays_with_caller():
    class OwnedModel(ScriptedModel):
        closed = False

        async def close(self):
            self.closed = True

    @function_tool
    def lookup():
        return "receipt"

    model = OwnedModel(
        [
            [
                function_call("lookup", {}, call_id="signed").model_copy(
                    update={
                        "provider_data": {"thought_signature": "fixture-signature"},
                    }
                )
            ],
            [assistant_message("done")],
        ]
    )
    result = asyncio.run(Agent(model="fixture", tools=[lookup]).run("start", provider=route(model)))
    assert result.final_output == "done" and model.closed is False
    call = next(item for item in model.calls[-1].input if item.get("type") == "function_call")
    assert call["provider_data"] == {"thought_signature": "fixture-signature"}
    asyncio.run(model.close())
    assert model.closed is True


@pytest.mark.parametrize("path", ["session", "state", "store"])
@pytest.mark.parametrize("failure", ["model", "tool"])
def test_failure_preserves_consumed_call_after_restore(path, failure):
    async def run():
        effects = []

        @function_tool
        async def write():
            effects.append("started")
            if failure == "tool":
                raise RuntimeError("write result unknown")
            return "recorded"

        call = function_call("write", {}, call_id="once")
        steps = [[call]]
        if failure == "model":
            steps.append(ModelStep.raise_error(RuntimeError("private provider failure")))
        model = ScriptedModel([*steps, [call], [assistant_message("unexpected repeat")]])
        provider = route(model)
        app = Agent(model="fixture", tools=[write])
        storage = InMemorySessionStorage()
        if path == "session":
            async with app.session(provider=provider, storage=storage) as session:
                with pytest.raises(RunError) as error:
                    await session.run("write")
                retry = {"storage": storage, "session_id": session.id}
        else:
            retry = {"store": storage, "conversation_id": "test"} if path == "store" else {}
            with pytest.raises(RunError) as error:
                await app.run("write", provider=provider, **retry)
            if path == "state":
                assert error.value.state is not None
                retry = {"state": ConversationState.from_json(error.value.state.to_json())}

        assert error.value.code == ("tool_error" if failure == "tool" else "model_error")
        with pytest.raises(RunError) as replay:
            await app.run("again", provider=provider, **retry)
        assert replay.value.code == "invalid_response"
        assert effects == ["started"]
        assert ("recorded" in str(model.calls[-1].input)) == (failure == "model")

    asyncio.run(run())


def test_failed_storage_commit_takes_precedence_over_later_provider_error():
    class RejectCheckpoint(InMemorySessionStorage):
        @asynccontextmanager
        async def lock(self, session_id):
            async with super().lock(session_id) as stored:
                yield stored
                if stored.state and stored.state.get("retired_calls"):
                    raise OSError("commit failed")

    @function_tool
    def write():
        return "recorded"

    async def run():
        model = ScriptedModel(
            [
                [function_call("write", {}, call_id="once")],
                ModelStep.raise_error(RuntimeError("private provider failure")),
            ]
        )
        app = Agent(model="fixture", tools=[write])
        storage = RejectCheckpoint()
        async with app.session(provider=route(model), storage=storage) as session:
            before = session.snapshot()
            with pytest.raises(OSError, match="commit failed") as error:
                await session.run("write")
            assert isinstance(error.value.__cause__, RunError)
            assert error.value.__cause__.code == "model_error"
            async with storage.lock(session.id) as original:
                assert original.state == before

    asyncio.run(run())


def test_cancelled_callback_id_cannot_be_dispatched_again_after_restore():
    async def run():
        entered = asyncio.Event()
        effects = []

        @function_tool
        async def write():
            effects.append("started")
            entered.set()
            await asyncio.Event().wait()
            return "unreachable"

        call = function_call("write", {}, call_id="consumed")
        model = ScriptedModel([[call], [call]])
        provider = route(model)
        app = Agent(model="fixture", tools=[write])
        async with app.session(provider=provider) as session:
            task = asyncio.create_task(session.run("write"))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                state = session.snapshot()
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        with pytest.raises(RunError) as error:
            await app.run("again", provider=provider, state=state)
        assert error.value.code == "invalid_response"
        assert effects == ["started"]

    asyncio.run(run())


def test_model_timeout_waits_for_generation_cleanup():
    async def run():
        closed = asyncio.Event()

        async def blocked(_call):
            try:
                await asyncio.Event().wait()
            finally:
                closed.set()

        model = ScriptedModel([ModelStep.respond(blocked)])
        with pytest.raises(RunError) as error:
            await Agent(model="fixture").run(
                "start", provider=route(model, model_settings=ModelSettings(timeout=0.01))
            )
        assert error.value.code == "model_timeout" and closed.is_set()
        assert len(model.calls) == 1

    asyncio.run(run())


def test_stream_without_a_completed_response_fails_clearly():
    # This intentionally malformed stream is outside ScriptedModel's completion contract.
    class IncompleteModel(ScriptedModel):
        async def stream_response(self, **_kwargs):
            if False:
                yield

    with pytest.raises(RunError) as error:
        asyncio.run(
            Agent(model="fixture").run("start", provider=route(IncompleteModel([]), stream=True))
        )
    assert error.value.code == "incomplete_response"


@pytest.mark.parametrize("failure", ["error", "incomplete_details"])
def test_failed_completion_cannot_dispatch_a_tool(failure):
    from openai.types.responses.response import IncompleteDetails
    from openai.types.responses.response_error import ResponseError

    effects = []

    @function_tool
    def write():
        effects.append("write")
        return "done"

    class FailedCompletion(ScriptedModel):
        async def stream_response(self, **kwargs):
            async for event in super().stream_response(**kwargs):
                if event.type == "response.completed":
                    if failure == "error":
                        event.response.error = ResponseError(
                            code="server_error", message="private provider message"
                        )
                    else:
                        event.response.incomplete_details = IncompleteDetails(
                            reason="max_output_tokens"
                        )
                yield event

    model = FailedCompletion([[function_call("write", {}, call_id="failed")]])
    with pytest.raises(RunError) as error:
        asyncio.run(
            Agent(model="fixture", tools=[write]).run("start", provider=route(model, stream=True))
        )
    assert error.value.code == "incomplete_response"
    assert "private" not in str(error.value) + repr(error.value.details)
    assert not effects and len(model.calls) == 1


@pytest.mark.parametrize("adapter", ["openai", "any-llm"])
@pytest.mark.parametrize("field", ["error", "incomplete_details"])
def test_collected_failure_cannot_dispatch_a_tool(adapter, field, monkeypatch):
    from openai import AsyncOpenAI
    from openai.types.responses import Response

    from openai_agents.classic.models.openai_responses import OpenAIResponsesModel

    effects = []
    calls = []

    @function_tool
    def write():
        effects.append("write")
        return "done"

    async def failed(*_args, **_kwargs):
        calls.append("requested")
        if len(calls) > 1:
            raise AssertionError("a failed terminal response must end the turn")
        return Response.model_construct(
            status="completed",
            id="bad",
            output=[function_call("write", {}, call_id="bad")],
            usage=None,
            **{field: {"message": "private provider failure"}},
        )

    async def run():
        async with AsyncOpenAI(api_key="synthetic", base_url="https://fixture.invalid") as client:
            name = "openai/fixture"
            if adapter == "any-llm":
                pytest.importorskip("any_llm")
                from openai_agents.classic.extensions.models.any_llm_model import AnyLLMModel

                model = AnyLLMModel(name, api="responses", api_key="synthetic")
                monkeypatch.setattr(model, "_fetch_responses_response", failed)
            else:
                model = OpenAIResponsesModel(name, client)
                monkeypatch.setattr(type(client.responses), "create", failed)
            provider = PythonProvider(
                implementation=model, identity="test", models=(ProviderModel(name),)
            )
            try:
                with pytest.raises(RunError) as error:
                    await Agent(model=name, tools=[write]).run("start", provider=provider)
            finally:
                await model.close()
            assert error.value.code == "incomplete_response"
            assert "private" not in str(error.value) + repr(error.value.details)
            assert calls == ["requested"] and not effects

    asyncio.run(run())


def test_provider_http_status_is_preserved_without_its_private_payload():
    import httpx2
    from openai import RateLimitError

    response = httpx2.Response(
        429, request=httpx2.Request("POST", "https://fixture.invalid/private")
    )
    failure = RateLimitError(
        "private provider body", response=response, body={"private": "payload"}
    )
    model = ScriptedModel([ModelStep.raise_error(failure)])
    with pytest.raises(RunError) as error:
        asyncio.run(Agent(model="fixture").run("start", provider=route(model)))
    assert error.value.code == "rate_limit_exceeded" and error.value.http_status_code == 429
    assert error.value.retryable is True
    assert "private" not in str(error.value) + repr(error.value.details)
    assert error.value.__context__ is None and error.value.__cause__ is None


@pytest.mark.parametrize(
    "guarantee",
    [
        {"guardian": True},
        {"subagents": True},
        {"instructions_mode": "codex"},
        {"approval_policy": "untrusted"},
    ],
)
def test_required_native_guarantee_never_falls_back(guarantee):
    model = ScriptedModel([])
    with pytest.raises(RunError) as error:
        asyncio.run(Agent(model="fixture", **guarantee).run("protected", provider=route(model)))
    assert error.value.code == "unsupported_model" and not model.calls
    assert "cannot enforce" in str(error.value)


def test_storage_restore_binds_provider_identity_and_requires_live_tools():
    model = ScriptedModel([[assistant_message("first")], [assistant_message("second")]])

    async def run():
        storage = InMemorySessionStorage()
        provider = route(model)
        app = Agent(model="fixture")
        async with app.session(provider=provider, storage=storage) as session:
            first = await session.run("start")
            session_id = session.id
        assert "synthetic-account" not in first.state.to_json()
        with pytest.raises(RunError, match="Rebind the Python provider"):
            await app.run("private", state=first.state)
        with pytest.raises(RunError, match="Rebind the Python provider"):
            async with app.session(storage=storage, session_id=session_id):
                pytest.fail("Missing provider must block before opening a runtime")
        with pytest.raises(RunError) as error:
            await app.run(
                "private", state=first.state, provider=replace(provider, identity="another-account")
            )
        assert error.value.code == "session_bindings_required"
        assert len(model.calls) == 1
        async with app.session(
            provider=provider, storage=storage, session_id=session_id
        ) as session:
            return await session.run("next")

    assert asyncio.run(run()).final_output == "second"


def test_invalid_restored_settings_do_not_export_private_validation_values():
    model = ScriptedModel([[assistant_message("first")]])
    provider = route(model)
    app = Agent(model="fixture")
    first = asyncio.run(app.run("start", provider=provider))
    state = deepcopy(first.state)
    state["sdk_settings"]["agent"]["model"] = ["private-validation-value"]
    with pytest.raises(RunError) as error:
        asyncio.run(app.run("next", provider=provider, state=state))
    assert error.value.code == "invalid_state" and len(model.calls) == 1
    assert "private" not in str(error.value)
    assert error.value.__context__ is None and error.value.__cause__ is None


@pytest.mark.parametrize("corruption", ["usage", "null", "array", "downgrade", "missing"])
def test_invalid_history_does_not_attach_private_validation_errors(corruption):
    model = ScriptedModel([[assistant_message("first")]])
    provider = route(model)
    app = Agent(model="fixture")
    first = asyncio.run(app.run("start", provider=provider))
    state = ConversationState.from_json(first.state.to_json())
    if corruption == "usage":
        state["usage"] = {"private-validation-value": 99}
    elif corruption == "null":
        state["sdk_settings"] = None
    elif corruption == "array":
        state["sdk_settings"] = ["private-validation-value"]
    elif corruption == "downgrade":
        state["sdk_settings"]["version"] = 1
    else:
        del state["sdk_settings"]
    state = ConversationState.from_json(state.to_json())
    with pytest.raises(RunError) as error:
        asyncio.run(app.run("next", provider=provider, state=state))
    assert error.value.code == "invalid_state" and len(model.calls) == 1
    assert "private" not in str(error.value) + repr(error.value.details)
    assert error.value.__context__ is None and error.value.__cause__ is None


def test_resume_cannot_remove_a_required_tool_approval_before_sending_history():
    @function_tool(needs_approval=True)
    def write():
        return "written"

    async def approve(_request):
        return True

    model = ScriptedModel([[assistant_message("first")]])
    provider = route(model)
    app = Agent(model="fixture", tools=[write], approval_handler=approve)
    first = asyncio.run(app.run("start", provider=provider))
    weaker = Agent(
        model="fixture", tools=[replace(write, needs_approval=False)], approval_handler=approve
    )
    with pytest.raises(RunError, match="needs_approval") as error:
        asyncio.run(weaker.run("private", provider=provider, state=first.state))
    assert error.value.code == "session_bindings_required" and len(model.calls) == 1


def test_streaming_model_can_return_an_iterator_without_aclose():
    class ResponseIterator:
        def __init__(self, events):
            self.events = events

        def __aiter__(self):
            return self

        async def __anext__(self):
            return await anext(self.events)

    class IteratorModel(ScriptedModel):
        def stream_response(self, **kwargs):
            return ResponseIterator(super().stream_response(**kwargs))

    model = IteratorModel([[assistant_message("complete")]])
    result = asyncio.run(Agent(model="fixture").run("hello", provider=route(model, stream=True)))
    assert result.final_output == "complete"
    assert len(model.calls) == 1


def test_interrupt_before_generation_starts_leaves_session_reusable():
    async def run():
        model = ScriptedModel([[assistant_message("next")]])
        async with Agent(model="fixture").session(provider=route(model)) as session:
            task = asyncio.create_task(session.run("wait"))
            # The session has a reader, but it has not bound the turn control yet.
            await asyncio.sleep(0)
            await session.interrupt()
            with pytest.raises(RunError) as error:
                await task
            assert error.value.code == "turn_aborted"
            assert not model.calls
            assert (await session.run("continue")).final_output == "next"

    asyncio.run(run())


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("tool", [False, True])
def test_interrupt_ignores_late_model_responses(stream, tool):
    async def run():
        entered = asyncio.Event()
        effects = []

        @function_tool
        def write():
            effects.append("write")
            return "done"

        async def late(_call):
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                if tool:
                    return [function_call("write", {}, call_id="late-call")]
                return [assistant_message("late answer")]

        model = ScriptedModel([ModelStep.respond(late), [assistant_message("next")]])
        app = Agent(model="fixture", tools=[write])
        async with app.session(provider=route(model, stream=stream)) as session:
            task = asyncio.create_task(session.run("wait"))
            await asyncio.wait_for(entered.wait(), 2)
            await session.interrupt()
            with pytest.raises(RunError) as error:
                await task
            assert error.value.code == "turn_aborted"
            assert not effects
            assert (await session.run("continue")).final_output == "next"
            assert "late-call" not in str(model.calls[1].input)
            assert "late answer" not in str(model.calls[1].input)

    asyncio.run(run())


def test_cancellation_closes_generation_and_leaves_session_reusable():
    async def run():
        entered, closed = asyncio.Event(), asyncio.Event()

        async def blocked(_call):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                closed.set()

        model = ScriptedModel([ModelStep.respond(blocked), [assistant_message("next")]])
        async with Agent(model="fixture").session(provider=route(model)) as session:
            task = asyncio.create_task(session.run("wait"))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                assert closed.is_set()
                assert (await session.run("continue")).final_output == "next"
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())


@pytest.mark.parametrize("adapter", ["litellm", "any-llm"])
def test_optional_prefix_selects_real_adapter_and_checks_settings_before_call(adapter, monkeypatch):
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    monkeypatch.setenv("LITELLM_TELEMETRY", "False")
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic")
    pytest.importorskip("litellm" if adapter == "litellm" else "any_llm")
    resolver = MultiProvider()
    name = adapter + "/openai/fixture"
    model = resolver.get_model(name)
    assert model._provider_adapter()[1] == "openai/fixture"
    calls = []

    async def respond(_self, **kwargs):
        calls.append(kwargs)
        return await ScriptedModel([[assistant_message("routed")]]).get_response(**kwargs)

    monkeypatch.setattr(type(model), "get_response", respond)
    provider = PythonProvider(
        implementation=resolver,
        identity="optional-provider",
        models=(ProviderModel(name, request_model="openai/fixture"),),
    )
    bad = replace(provider, model_settings=ModelSettings(prompt_cache_options={"ttl": "30m"}))
    with pytest.raises(RunError) as error:
        asyncio.run(Agent(model=name).run("private", provider=bad))
    assert error.value.code == "unsupported_model" and calls == []
    result = asyncio.run(Agent(model=name).run("hello", provider=provider))
    assert result.final_output == "routed" and len(calls) == 1
