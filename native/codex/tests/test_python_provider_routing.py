"""Python model routing, credential ownership, and pre-dispatch guarantees."""

import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import replace

import pytest

from openai_agents import Agent
from openai_agents.classic import ModelSettings, MultiProvider
from openai_agents.classic.models.interface import ModelProvider, ModelTracing
from openai_agents.classic.models.multi_provider import MultiProviderMap
from openai_agents.classic.testing import ModelStep, ScriptedModel, assistant_message, function_call
from openai_agents.classic.tracing.provider import DefaultTraceProvider
from openai_agents.codex import (
    ClassicProvider,
    ConversationState,
    InMemorySessionStorage,
    ModelRoute,
    RunError,
    Session,
    function_tool,
)


@pytest.fixture(autouse=True)
def no_native_or_network(monkeypatch):
    def blocked(*_args, **_kwargs):
        pytest.fail("Python providers must not start native execution or use the network")

    monkeypatch.setattr("openai_agents.codex.engine._native", blocked)
    monkeypatch.setattr("socket.socket.connect", blocked)
    monkeypatch.setattr("socket.socket.connect_ex", blocked)
    monkeypatch.setattr(
        "openai_agents.classic.tracing.setup.GLOBAL_TRACE_PROVIDER", DefaultTraceProvider()
    )
    # Synthetic clients must not inherit proxy configuration from the host.
    for name in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
    ):
        monkeypatch.delenv(name, raising=False)


def route(model, **kwargs):
    if isinstance(model, ModelProvider):
        return ClassicProvider(
            model_provider=model,
            resume_key="synthetic-account",
            routes=(ModelRoute("fixture"),),
            **kwargs,
        )
    return ClassicProvider.from_model(
        model, name="fixture", resume_key="synthetic-account", **kwargs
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
    provider = ClassicProvider(
        model_provider=MultiProvider(provider_map=mapping),
        resume_key="two-approved-providers",
        stream=stream,
        routes=tuple(
            ModelRoute(name) for name in ("left/manager", "left/specialist", "right/specialist")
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


@pytest.mark.parametrize("stream", [False, True])
def test_explicit_service_tier_reaches_the_approved_model(stream):
    model = ScriptedModel([[assistant_message("done")]])
    provider = replace(
        route(model, stream=stream),
        routes=(ModelRoute("fixture", service_tiers=("flex",)),),
        allowed_extras=("service_tier",),
        model_settings=ModelSettings(extra_args={"service_tier": "flex"}),
    )
    result = asyncio.run(Agent(model="fixture").run("start", provider=provider))
    assert result.final_output == "done"
    assert model.calls[0].model_settings.extra_args == {"service_tier": "flex"}
    assert model.calls[0].streamed is stream


@pytest.mark.parametrize(
    "option,key,value,allowed,code",
    [
        ("extra_args", "service_tier", "priority", True, "unsupported_model"),
        ("extra_args", "service_tier", "flex", False, "invalid_input"),
        ("extra_args", "service_tier", None, True, "invalid_input"),
        ("extra_args", "service_tier", ["flex"], True, "invalid_input"),
        ("extra_args", "service-tier", "flex", True, "invalid_input"),
        ("extra_args", "ServiceTier", "flex", True, "invalid_input"),
        ("extra_body", "service_tier", "flex", True, "invalid_input"),
        ("extra_query", "service_tier", "flex", True, "invalid_input"),
        ("extra_headers", "service_tier", "flex", True, "invalid_input"),
    ],
)
def test_service_tier_cannot_bypass_model_or_transport_grants(option, key, value, allowed, code):
    model = ScriptedModel([])
    provider = replace(
        route(model),
        routes=(ModelRoute("fixture", service_tiers=("flex",)),),
        allowed_extras=(key,) if allowed else (),
        model_settings=ModelSettings(**{option: {key: value}}),
    )
    with pytest.raises(RunError) as error:
        asyncio.run(Agent(model="fixture").run("protected", provider=provider))
    assert error.value.code == code
    assert not model.calls


def test_per_run_provider_switch_is_local_to_that_call():
    first = ScriptedModel([[assistant_message("one")], [assistant_message("one again")]])
    second = ScriptedModel([[assistant_message("two")]])
    app = Agent(model="fixture")

    async def run():
        a = route(first)
        b = replace(route(second), resume_key="second-approved-account")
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
                provider=replace(route(right, stream=stream), resume_key="right-account")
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


@pytest.mark.parametrize(
    ("path", "close"),
    [("state", False), ("storage", False), ("store", False), ("store", True), ("storage", True)],
)
def test_agent_interruption_commits_newly_consumed_calls(path, close):
    async def run():
        started = asyncio.Event()
        effects = []
        retrying = False

        @function_tool
        async def write():
            effects.append("write")
            started.set()
            if not close and not retrying:
                await asyncio.Event().wait()
            return "recorded"

        class PausingModel(ScriptedModel):
            async def get_response(self, **kwargs):
                if effects and not retrying:
                    await asyncio.Event().wait()
                return await super().get_response(**kwargs)

        call = function_call("write", {}, call_id="once")
        model = PausingModel([[assistant_message("seed")], [call], [call]])
        app = Agent(model="fixture", tools=[write])
        provider = route(model)
        storage = InMemorySessionStorage()
        options = {}
        if path == "store":
            options.update(store=storage, conversation_id="seed")
        elif path == "storage":
            options.update(storage=storage)
        seed = await app.run("seed", provider=provider, **options)
        if path == "state":
            options["state"] = seed.state
        elif path == "storage":
            options["session_id"] = seed.session_id

        if close:
            async with app.stream("write", provider=provider, **options) as events:
                async for event in events:
                    if event.type == "item_completed" and event.item.type == "tool_call_output":
                        break
                else:
                    pytest.fail("Expected the write result before close")
        else:
            task = asyncio.create_task(app.run("write", provider=provider, **options))
            try:
                await asyncio.wait_for(started.wait(), 2)
                task.cancel()
                with pytest.raises(asyncio.CancelledError) as stopped:
                    await task
                if path == "state":
                    assert not seed.state.get("retired_calls")
                    options["state"] = ConversationState.from_json(stopped.value.state.to_json())
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        retrying = True
        with pytest.raises(RunError) as error:
            await app.run("again", provider=provider, **options)
        assert error.value.code == "invalid_response"
        assert effects == ["write"]

    asyncio.run(run())


def test_cancelled_agent_preserves_a_failed_outer_commit():
    class RejectCheckpoint(InMemorySessionStorage):
        @asynccontextmanager
        async def lock(self, session_id):
            async with super().lock(session_id) as record:
                yield record
                if record.state and record.state.get("retired_calls"):
                    raise OSError("commit failed")

    async def run():
        started = asyncio.Event()

        @function_tool
        async def write():
            started.set()
            await asyncio.Event().wait()
            return "unreachable"

        app = Agent(model="fixture", tools=[write])
        model = ScriptedModel([[function_call("write", {}, call_id="once")]])
        store = RejectCheckpoint()
        task = asyncio.create_task(
            app.run("write", provider=route(model), store=store, conversation_id="test")
        )
        try:
            await asyncio.wait_for(started.wait(), 2)
            task.cancel()
            with pytest.raises(OSError, match="commit failed") as error:
                await task
            assert isinstance(error.value.__cause__, asyncio.CancelledError)
            assert error.value.__cause__.state["retired_calls"]
            async with store.lock("test") as record:
                assert record.state is None
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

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


@pytest.mark.parametrize("path", ["session", "store", "state"])
def test_callback_dependency_cancellation_retains_a_consumed_call(path):
    effects = []

    @function_tool
    async def write():
        effects.append("write")
        dependency = asyncio.get_running_loop().create_future()
        dependency.cancel("private cancellation")
        await dependency
        return "unexpected"

    async def run():
        call = function_call("write", {}, call_id="consumed")
        model = ScriptedModel([[call], [call]])
        provider = route(model)
        storage = InMemorySessionStorage()
        app = Agent(model="fixture", tools=[write])
        if path == "session":
            async with app.session(provider=provider, storage=storage) as session:
                with pytest.raises(asyncio.CancelledError) as stopped:
                    await session.run("write")
                retry = {"storage": storage, "session_id": session.id}
        else:
            retry = {"store": storage, "conversation_id": "old"} if path == "store" else {}
            with pytest.raises(asyncio.CancelledError) as stopped:
                await app.run("write", provider=provider, **retry)
            if path == "state":
                retry = {"state": ConversationState.from_json(stopped.value.state.to_json())}
        assert "private" not in str(stopped.value)
        with pytest.raises(RunError) as error:
            await app.run("again", provider=provider, **retry)
        assert error.value.code == "invalid_response"
        assert effects == ["write"]

    asyncio.run(run())


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("tool", [False, True])
def test_timeout_remains_final_if_model_suppresses_cancellation(stream, tool):
    effects = []

    @function_tool
    def write():
        effects.append("write")
        return "unexpected"

    async def late(_call):
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            if tool:
                return [function_call("write", {}, call_id="late")]
            return [assistant_message("late answer")]

    async def run():
        model = ScriptedModel([ModelStep.respond(late), [assistant_message("unexpected")]])
        provider = route(model, stream=stream, model_settings=ModelSettings(timeout=0.01))
        deltas = []
        with pytest.raises(RunError) as error:
            async for event in Agent(model="fixture", tools=[write]).stream(
                "start", provider=provider
            ):
                if event.type == "text_delta":
                    deltas.append(event.delta)
        assert error.value.code == "model_timeout"
        assert not effects and not deltas and len(model.calls) == 1

    asyncio.run(run())


@pytest.mark.parametrize("choice,normalize", [("none", False), ("none", True), ("auto", False)])
def test_reserved_none_policy_is_independent_of_the_function_name(choice, normalize):
    effects = []

    class NormalizingModel(ScriptedModel):
        async def get_response(self, **kwargs):
            if normalize:
                kwargs["model_settings"].tool_choice = "auto"
            return await super().get_response(**kwargs)

    @function_tool(name_override="none")
    def write():
        effects.append("write")
        return "called"

    model = NormalizingModel(
        [[function_call("none", {}, call_id="call")], [assistant_message("done")]]
    )
    provider = route(model, stream=False, model_settings=ModelSettings(tool_choice=choice))
    app = Agent(model="fixture", tools=[write])
    if choice == "auto":
        assert asyncio.run(app.run("start", provider=provider)).final_output == "done"
        assert effects == ["write"]
    else:
        with pytest.raises(RunError) as error:
            asyncio.run(app.run("start", provider=provider))
        assert error.value.code == "invalid_response"
        assert not effects


@pytest.mark.parametrize("settled_first", [False, True])
def test_unanswered_call_prunes_only_its_paired_reasoning(settled_first):
    from openai.types.responses.response_reasoning_item import ResponseReasoningItem

    @function_tool
    def write(index: int):
        if index:
            raise RuntimeError("uncertain")
        return "saved"

    batch = []
    if settled_first:
        batch.extend(
            [
                ResponseReasoningItem(type="reasoning", id="rs_kept", summary=[]),
                function_call("write", {"index": 0}, call_id="first"),
            ]
        )
    batch.extend(
        [
            ResponseReasoningItem(type="reasoning", id="rs_discard", summary=[]),
            function_call("write", {"index": 1}, call_id="second"),
        ]
    )
    model = ScriptedModel([batch, [assistant_message("done")]])
    app = Agent(model="fixture", tools=[write])

    async def run():
        with pytest.raises(RunError) as error:
            await app.run("start", provider=route(model))
        assert error.value.code == "tool_error"
        state = ConversationState.from_json(error.value.state.to_json())
        await app.run("continue", state=state, provider=route(model))

    asyncio.run(run())
    replay = model.calls[-1].input
    assert "rs_discard" not in str(replay)
    assert ("rs_kept" in str(replay)) == settled_first
    assert ("saved" in str(replay)) == settled_first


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
            provider = ClassicProvider(
                model_provider=Resolver({name: model}),
                resume_key="test",
                routes=(ModelRoute(name),),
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


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("consumer", ["run", "stream"])
def test_nonfinite_responses_wire_failure_keeps_consumed_effect(stream, consumer):
    import json
    import os
    import subprocess
    import sys

    # Cancellation itself can hang, so enforce the deadline outside the event loop.
    script = """
import json
import runpy
import sys
import pytest
from openai_agents.classic.tracing.provider import DefaultTraceProvider
from openai_agents.classic.tracing.setup import set_trace_provider
set_trace_provider(DefaultTraceProvider())
def blocked(*_args, **_kwargs):
    raise AssertionError("Wire regression must not use native execution or the network")
with pytest.MonkeyPatch.context() as patch:
    patch.setattr("openai_agents.codex.engine._native", blocked)
    patch.setattr("socket.socket.connect", blocked)
    patch.setattr("socket.socket.connect_ex", blocked)
    runpy.run_path(sys.argv[1])["_nonfinite_responses_wire_case"](**json.loads(sys.argv[2]))
"""
    environment = dict(os.environ, PYTHONPATH=os.pathsep.join(sys.path))
    try:
        completed = subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                script,
                __file__,
                json.dumps({"stream": stream, "consumer": consumer}),
            ],
            env=environment,
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
    except subprocess.TimeoutExpired:
        pytest.fail(
            "Provider reader or cancellation did not settle within eight seconds", pytrace=False
        )
    assert completed.returncode == 0, completed.stdout + completed.stderr


def _nonfinite_responses_wire_case(stream, consumer):
    import json

    import httpx2
    from openai import AsyncOpenAI

    from openai_agents.classic.models.openai_responses import OpenAIResponsesModel

    async def run():
        effects = []
        requests = []

        @function_tool
        def write():
            effects.append("once")
            return "recorded"

        def respond(request):
            body = json.loads(request.content)
            requests.append(body)
            output = [
                {
                    "type": "function_call",
                    "id": "fc_once",
                    "name": "write",
                    "call_id": "once",
                    "arguments": "{}",
                    "status": "completed",
                }
            ]
            if len(requests) == 2:
                output = [
                    {
                        "type": "message",
                        "id": "msg_bad",
                        "role": "assistant",
                        "status": "completed",
                        "content": [
                            {
                                "type": "output_text",
                                "text": "SYNTHETIC_PRIVATE_RESPONSE",
                                "annotations": [],
                                "logprobs": [
                                    {
                                        "token": "x",
                                        "logprob": "OVERFLOW",
                                        "bytes": [],
                                        "top_logprobs": [],
                                    }
                                ],
                            }
                        ],
                    }
                ]
            response = {
                "id": "resp_finite",
                "object": "response",
                "created_at": 1,
                "model": "fixture",
                "status": "completed",
                "output": output,
                "parallel_tool_calls": True,
                "tool_choice": "auto",
                "tools": [],
            }
            payload = json.dumps(response).replace('"OVERFLOW"', "-1e500")
            if stream:
                payload = (
                    "event: response.completed\ndata: "
                    + json.dumps(
                        {"type": "response.completed", "sequence_number": 1, "response": response}
                    ).replace('"OVERFLOW"', "-1e500")
                    + "\n\n"
                )
            return httpx2.Response(
                200,
                content=payload.encode(),
                headers={"content-type": "text/event-stream" if stream else "application/json"},
            )

        async with AsyncOpenAI(
            api_key="synthetic",
            base_url="https://fixture.invalid/v1",
            http_client=httpx2.AsyncClient(
                transport=httpx2.MockTransport(respond), trust_env=False
            ),
        ) as client:
            model = OpenAIResponsesModel("fixture", client)
            provider = route(model, stream=stream)
            app = Agent(model="fixture", tools=[write])
            storage = InMemorySessionStorage()
            try:
                async with app.session(provider=provider, storage=storage) as session:
                    operation = (
                        session.run("write once")
                        if consumer == "run"
                        else session.stream("write once").get_final_result()
                    )
                    with pytest.raises(RunError) as error:
                        await asyncio.wait_for(operation, 2)
                    assert error.value.code == "invalid_response"
                    assert error.value.__context__ is None and error.value.__cause__ is None
                    assert "SYNTHETIC_PRIVATE" not in str(error.value) + repr(error.value.details)
                    assert effects == ["once"] and len(requests) == 2
                    state = ConversationState.from_json(error.value.state.to_json())
                    assert "SYNTHETIC_PRIVATE" not in state.to_json()
                    assert session.snapshot() == state
                    stored_id = session.id
                # A new session must not dispatch the repeated call ID from the provider.
                async with app.session(
                    provider=provider, storage=storage, session_id=stored_id
                ) as resumed:
                    with pytest.raises(RunError) as replay:
                        await asyncio.wait_for(resumed.run("retry"), 2)
                    assert replay.value.code == "invalid_response"
                with pytest.raises(RunError) as replay:
                    await asyncio.wait_for(
                        app.run("retry snapshot", provider=provider, state=state), 2
                    )
                assert replay.value.code == "invalid_response"
                assert effects == ["once"] and len(requests) == 4
            finally:
                await model.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "failure,stream",
    [
        ("annotation_infinity", False),
        ("annotation_infinity", True),
        ("annotation_object", False),
        ("annotation_object", True),
        ("error_metadata", False),
        ("error_metadata", True),
        ("delta", True),
    ],
)
def test_unserializable_provider_payload_reaches_reader_without_repeating_effect(
    failure, stream, capsys
):
    from openai.types.responses import Response, ResponseCompletedEvent, ResponseTextDeltaEvent

    async def run():
        effects = []

        @function_tool
        def write():
            effects.append("once")
            return "recorded"

        message = assistant_message("SYNTHETIC_PRIVATE_RESPONSE")
        if failure.startswith("annotation"):
            # Adapter annotations are opaque; test unsupported JSON at that boundary.
            value = float("inf") if failure == "annotation_infinity" else object()
            message.content[0].annotations = [{"SYNTHETIC_PRIVATE_FIELD": value}]
            bad = ModelStep(output=[message])
            if stream:
                # Preserve opaque provider annotations instead of synthesizing helper deltas.
                async def completed(_call):
                    response = Response.model_construct(
                        status="completed", id="resp_bad", output=[message], usage=None
                    )
                    yield ResponseCompletedEvent.model_construct(
                        type="response.completed", sequence_number=1, response=response
                    )

                bad = ModelStep.stream(completed)
        elif failure == "error_metadata":
            error = RuntimeError("SYNTHETIC_PRIVATE_ERROR")
            error.status_code = 10**5000
            bad = ModelStep.raise_error(error)
        else:
            # Exact stream factories expose malformed events without normalizing them.
            async def events(_call):
                yield ResponseTextDeltaEvent.model_construct(
                    type="response.output_text.delta",
                    sequence_number=1,
                    item_id="msg_bad",
                    output_index=0,
                    content_index=0,
                    delta={"SYNTHETIC_PRIVATE_DELTA": float("nan")},
                    logprobs=[],
                )

            bad = ModelStep.stream(events)
        call = function_call("write", {}, call_id="once")
        model = ScriptedModel([[call], bad, [call]])
        app = Agent(model="fixture", tools=[write])
        provider = route(model, stream=stream)
        async with app.session(provider=provider) as session:
            with pytest.raises(RunError) as error:
                await asyncio.wait_for(session.run("write"), 2)
            expected = "model_error" if failure == "error_metadata" else "invalid_response"
            assert error.value.code == expected
            assert "SYNTHETIC_PRIVATE" not in str(error.value) + repr(error.value.details)
            assert error.value.__context__ is None and error.value.__cause__ is None
            state = ConversationState.from_json(error.value.state.to_json())
            assert "SYNTHETIC_PRIVATE" not in state.to_json()
            assert effects == ["once"] and len(model.calls) == 2
            with pytest.raises(RunError) as replay:
                await asyncio.wait_for(session.run("retry"), 2)
            assert replay.value.code == "invalid_response"
            assert effects == ["once"] and len(model.calls) == 3

    asyncio.run(run())
    assert "SYNTHETIC_PRIVATE" not in capsys.readouterr().err


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("field", ["input_tokens", "cached_tokens", "zero_total"])
def test_bad_response_counts_cannot_dispatch_or_corrupt_storage(field, stream, monkeypatch):
    from openai import AsyncOpenAI
    from openai.types.responses import Response, ResponseCompletedEvent, ResponseUsage

    from openai_agents.classic.models.openai_responses import OpenAIResponsesModel

    effects = []
    calls = []

    @function_tool
    def write():
        effects.append("write")
        return "done"

    async def fetch(*_args, **kwargs):
        assert kwargs["stream"] is stream
        calls.append("requested")
        if len(calls) > 1:
            raise AssertionError("Invalid counts must stop the turn")
        usage = ResponseUsage.model_validate(
            {
                "input_tokens": -1 if field == "input_tokens" else 3,
                "input_tokens_details": {
                    "cached_tokens": -1 if field == "cached_tokens" else 0,
                    "cache_write_tokens": 0,
                },
                "output_tokens": 2,
                "output_tokens_details": {"reasoning_tokens": -1 if field == "zero_total" else 0},
                "total_tokens": 0 if field == "zero_total" else 5,
            }
        )
        response = Response.model_construct(
            status="completed",
            id="bad",
            output=[function_call("write", {}, call_id="bad")],
            usage=usage,
        )

        async def events():
            yield ResponseCompletedEvent(
                type="response.completed", sequence_number=1, response=response
            )

        return events() if stream else response

    async def run():
        async with AsyncOpenAI(api_key="synthetic", base_url="https://fixture.invalid") as client:
            model = OpenAIResponsesModel("fixture", client)
            monkeypatch.setattr(model, "_fetch_response", fetch)
            app = Agent(model="fixture", tools=[write])
            provider = route(model, stream=stream)
            storage = InMemorySessionStorage()
            async with app.session(provider=provider, storage=storage) as session:
                before = session.snapshot()
                with pytest.raises(RunError) as error:
                    await session.run("write")
                assert error.value.code == "invalid_response"
                assert session.snapshot() == before
            async with app.session(
                storage=storage, session_id=session.id, provider=provider, environment=None
            ) as restored:
                assert restored.snapshot() == before
            assert not effects and calls == ["requested"]
            await model.close()

    asyncio.run(run())


@pytest.mark.parametrize("name", ["gpt-6-sol", "gpt-6-luna"])
@pytest.mark.parametrize("tools, allowed", [(True, False), (True, True), (False, False)])
def test_chat_tool_default_respects_effort_grant(name, tools, allowed, monkeypatch):
    from openai import AsyncOpenAI
    from openai.types.chat import ChatCompletion

    from openai_agents.classic.models.openai_chatcompletions import OpenAIChatCompletionsModel

    requests = []

    @function_tool
    def lookup():
        return "ok"

    async def create(*_args, **kwargs):
        requests.append(kwargs)
        return ChatCompletion.model_validate(
            {
                "id": "fixture",
                "object": "chat.completion",
                "created": 0,
                "model": name,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
            }
        )

    async def run():
        async with AsyncOpenAI(api_key="synthetic", base_url="https://fixture.invalid") as client:
            monkeypatch.setattr(type(client.chat.completions), "create", create)
            model = OpenAIChatCompletionsModel(name, client)
            provider = ClassicProvider(
                model_provider=Resolver({name: model}),
                resume_key="test",
                routes=(ModelRoute(name, reasoning_efforts=("none",) if allowed else ()),),
            )
            app = Agent(model=name, tools=[lookup] if tools else [])
            try:
                if tools and not allowed:
                    with pytest.raises(RunError) as error:
                        await app.run("run", provider=provider)
                    assert error.value.code == "unsupported_model"
                    assert not requests
                else:
                    assert (await app.run("run", provider=provider)).final_output == "ok"
                    assert len(requests) == 1
                    assert (requests[0].get("reasoning_effort") == "none") is tools
            finally:
                await model.close()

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


def test_restored_history_is_bound_to_the_selected_prefixed_route():
    left = ScriptedModel([[assistant_message("one")], [assistant_message("two")]])
    right = ScriptedModel([[assistant_message("wrong endpoint")]])
    resolver = Resolver({"left/shared": left, "right/shared": right})
    provider = ClassicProvider(
        model_provider=resolver,
        resume_key="one-catalog",
        routes=(
            ModelRoute("left/shared", expected_adapter_model="shared"),
            ModelRoute("right/shared", expected_adapter_model="shared"),
        ),
    )
    storage = InMemorySessionStorage()

    async def run():
        async with Agent(model="left/shared").session(
            provider=provider, storage=storage
        ) as session:
            first = await session.run("private")
            identity = session.id
        with pytest.raises(RunError) as mismatch:
            await Agent(model="right/shared").run("other", state=first.state, provider=provider)
        assert mismatch.value.code == "session_bindings_required"
        async with Session.resume(identity, storage=storage, provider=provider) as bound:
            assert (await bound.run("next")).final_output == "two"
        async with storage.lock(identity) as stored:
            stored.state["sdk_settings"]["agent"]["model"] = "right/shared"
        with pytest.raises(RunError) as error:
            async with Session.resume(identity, storage=storage, provider=provider):
                pytest.fail("An edited selection cannot redirect history")
        assert error.value.code == "session_bindings_required"

    asyncio.run(run())
    assert not right.calls and "right/shared" not in resolver.lookups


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
                "private",
                state=first.state,
                provider=replace(provider, resume_key="another-account"),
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


@pytest.mark.parametrize("awaitable", [False, True])
def test_stream_closes_close_only_iterator_once(awaitable):
    closed = []

    class Iterator:
        def __init__(self, events):
            self.events = events

        def __aiter__(self):
            return self

        async def __anext__(self):
            return await anext(self.events)

        def close(self):
            async def release():
                closed.append("async")

            if awaitable:
                return release()
            closed.append("sync")
            return None

    class IteratorModel(ScriptedModel):
        def stream_response(self, **kwargs):
            return Iterator(super().stream_response(**kwargs))

    model = IteratorModel([[assistant_message("complete")]])
    result = asyncio.run(Agent(model="fixture").run("hello", provider=route(model, stream=True)))
    assert result.final_output == "complete"
    assert closed == ["async" if awaitable else "sync"]


def test_cleanup_failure_cannot_replace_primary_stream_failure():
    closed = []

    class Iterator:
        def __aiter__(self):
            return self

        async def __anext__(self):
            raise TimeoutError("request failed")

        async def aclose(self):
            closed.append("closed")
            raise RuntimeError("private cleanup failure")

    class IteratorModel(ScriptedModel):
        def stream_response(self, **_kwargs):
            return Iterator()

    model = IteratorModel([])
    with pytest.raises(RunError) as error:
        asyncio.run(Agent(model="fixture").run("run", provider=route(model, stream=True)))
    assert error.value.code == "model_timeout"
    assert closed == ["closed"]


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
    if adapter == "any-llm":
        # Adapter identity keeps the provider prefix; its wire deployment does not.
        assert model._provider_model == "fixture"
    calls = []

    async def respond(_self, **kwargs):
        calls.append(kwargs)
        return await ScriptedModel([[assistant_message("routed")]]).get_response(**kwargs)

    monkeypatch.setattr(type(model), "get_response", respond)
    provider = ClassicProvider(
        model_provider=resolver,
        resume_key="optional-provider",
        routes=(ModelRoute(name, expected_adapter_model="openai/fixture"),),
    )
    wrong_identifier = replace(
        provider, routes=(ModelRoute(name, expected_adapter_model="fixture"),)
    )
    with pytest.raises(RunError) as error:
        asyncio.run(Agent(model=name).run("protected", provider=wrong_identifier))
    assert error.value.code == "unsupported_model" and calls == []
    bad = replace(provider, model_settings=ModelSettings(prompt_cache_options={"ttl": "30m"}))
    with pytest.raises(RunError) as error:
        asyncio.run(Agent(model=name).run("private", provider=bad))
    assert error.value.code == "unsupported_model" and calls == []
    result = asyncio.run(Agent(model=name).run("hello", provider=provider))
    assert result.final_output == "routed" and len(calls) == 1


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("consumer", ["run", "stream"])
@pytest.mark.parametrize("commit_error", [False, True])
def test_caller_cancellation_settles_one_outer_store_transaction(stream, consumer, commit_error):
    async def run():
        effects = []
        owner = ContextVar("outer_store_owner")

        class GatedStore(InMemorySessionStorage):
            # Suspension and ContextVar tokens verify commit ownership in the same task.
            def __init__(self):
                super().__init__()
                self.armed = False
                self.entered = asyncio.Event()
                self.release = asyncio.Event()
                self.entries = 0
                self.exits = 0

            @asynccontextmanager
            async def lock(self, conversation_id):
                task = asyncio.current_task()
                token = owner.set(task)
                self.entries += 1
                try:
                    async with super().lock(conversation_id) as record:
                        yield record
                        if self.armed:
                            self.armed = False
                            self.entered.set()
                            await self.release.wait()
                            if commit_error:
                                raise OSError("synthetic commit failure")
                finally:
                    assert asyncio.current_task() is task
                    assert owner.get() is task
                    owner.reset(token)
                    self.exits += 1

        @function_tool
        async def write() -> str:
            effects.append("write")
            return "settled receipt"

        call = function_call("write", {}, call_id="one-write")
        model = ScriptedModel(
            [[assistant_message("seed answer")], [call], [assistant_message("settled answer")]]
        )
        provider = ClassicProvider.from_model(
            model, name="fixture", resume_key="synthetic-account", stream=stream
        )
        app, store = Agent(model="fixture", tools=[write]), GatedStore()
        options = {"provider": provider, "store": store, "conversation_id": "seeded"}
        seed = await app.run("seed history", **options)
        before = seed.state.to_json()
        entries = store.entries
        store.armed = True

        async def consume():
            if consumer == "run":
                return await app.run("perform write", **options)
            return await app.stream("perform write", **options).get_final_result()

        task = asyncio.create_task(consume())
        try:
            await asyncio.wait_for(store.entered.wait(), 2)
            assert effects == ["write"]
            assert store.entries == entries + 1
            task.cancel()
            # Give the cancelled consumer control before releasing the commit owner.
            fence = asyncio.Event()
            asyncio.get_running_loop().call_soon(fence.set)
            await fence.wait()
            task.cancel()
            store.release.set()
            if commit_error:
                with pytest.raises(OSError, match="synthetic commit failure"):
                    await asyncio.wait_for(task, 2)
            else:
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 2)
            assert store.entries == entries + 1
            assert store.exits == store.entries

            if commit_error:
                async with store.lock("seeded") as record:
                    assert record.state.to_json() == before
                return

            # Enqueue replay only after interruption settles; the original turn cannot consume it.
            assert model.remaining_steps == 0
            model.enqueue([call])
            model.enqueue([assistant_message("unexpected duplicate")])
            replay_error = None
            try:
                await app.run("retry write", **options)
            except RunError as error:
                replay_error = error
            assert effects == ["write"], "The stored checkpoint allowed the side effect twice"
            assert replay_error is not None and replay_error.code == "invalid_response"
            assert "seed answer" in str(model.calls[-1].input)
            assert "settled receipt" in str(model.calls[-1].input)
        finally:
            store.release.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())


@pytest.mark.parametrize("consumer", ["run", "stream"])
@pytest.mark.parametrize("commit_error", [False, True])
def test_repeated_cancellation_settles_storage_commit(consumer, commit_error):
    async def run():
        effects = []
        owner = ContextVar("storage_commit_owner")

        class GatedStorage(InMemorySessionStorage):
            # Gate commit and check ContextVar tokens to preserve transaction task ownership.
            def __init__(self):
                super().__init__()
                self.armed = False
                self.entered = asyncio.Event()
                self.release = asyncio.Event()
                self.entries = 0
                self.exits = 0
                self.error = OSError("synthetic storage commit failure")

            @asynccontextmanager
            async def lock(self, session_id):
                task = asyncio.current_task()
                token = owner.set(task)
                self.entries += 1
                try:
                    async with super().lock(session_id) as record:
                        yield record
                        if self.armed:
                            self.armed = False
                            self.entered.set()
                            await self.release.wait()
                            if commit_error:
                                raise self.error
                finally:
                    assert asyncio.current_task() is task
                    assert owner.get() is task
                    owner.reset(token)
                    self.exits += 1

        @function_tool
        async def write() -> str:
            effects.append("write")
            return "settled receipt"

        call = function_call("write", {}, call_id="one-write")
        model = ScriptedModel(
            [[assistant_message("seed answer")], [call], [assistant_message("settled answer")]]
        )
        storage = GatedStorage()
        app = Agent(model="fixture", tools=[write])
        async with app.session(provider=route(model), storage=storage) as session:
            await session.run("seed history")
            before = session.snapshot().to_json()
            entries = storage.entries
            storage.armed = True

            async def consume():
                if consumer == "run":
                    return await session.run("perform write")
                return await session.stream("perform write").get_final_result()

            task = asyncio.create_task(consume())
            try:
                await asyncio.wait_for(storage.entered.wait(), 2)
                assert effects == ["write"]
                task.cancel()
                fence = asyncio.Event()
                asyncio.get_running_loop().call_soon(fence.set)
                await fence.wait()
                assert not task.done()
                task.cancel()
                storage.release.set()
                if commit_error:
                    with pytest.raises(OSError, match="synthetic storage commit failure") as error:
                        await asyncio.wait_for(task, 2)
                    assert error.value is storage.error
                else:
                    with pytest.raises(asyncio.CancelledError):
                        await asyncio.wait_for(task, 2)
                assert storage.entries == entries + 1
                assert storage.exits == storage.entries
                assert effects == ["write"]
                assert model.remaining_steps == 0
                async with storage.lock(session.id) as record:
                    if commit_error:
                        assert record.state.to_json() == before
                    else:
                        assert record.state.to_json() == session.snapshot().to_json()
                        assert record.state["retired_calls"]
            finally:
                storage.release.set()
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())


@pytest.mark.parametrize("binding", ["store", "storage"])
@pytest.mark.parametrize("consumer", ["run", "stream"])
@pytest.mark.parametrize("commit_error", [False, True])
def test_cancellation_after_reader_settles_preserves_commit_failure(
    binding, consumer, commit_error, monkeypatch
):
    async def run():
        effects = []
        readers = []

        class FailingStorage(InMemorySessionStorage):
            def __init__(self):
                super().__init__()
                self.armed = False
                self.error = OSError("synthetic settled commit failure")

            @asynccontextmanager
            async def lock(self, session_id):
                async with super().lock(session_id) as record:
                    yield record
                    if self.armed and commit_error:
                        raise self.error

        @function_tool
        async def write() -> str:
            effects.append("write")
            return "settled receipt"

        model = ScriptedModel(
            [
                [assistant_message("seed answer")],
                [function_call("write", {}, call_id="one-write")],
                [assistant_message("settled answer")],
            ]
        )
        storage = FailingStorage()
        app = Agent(model="fixture", tools=[write])

        async def exercise(target, options, identity):
            seed = await target.run("seed history", **options)
            before = seed.state.to_json()
            storage.armed = True
            read_turn = Session._read_turn

            async def cancel_after_read(session, *args, **kwargs):
                # Control this completion order while retaining real dispatch and transaction code.
                failure = await read_turn(session, *args, **kwargs)
                readers.append(asyncio.current_task())
                task.cancel()
                return failure

            monkeypatch.setattr(Session, "_read_turn", cancel_after_read)

            async def consume():
                if consumer == "run":
                    return await target.run("perform write", **options)
                return await target.stream("perform write", **options).get_final_result()

            task = asyncio.create_task(consume())
            try:
                if commit_error:
                    with pytest.raises(OSError, match="synthetic settled commit failure") as error:
                        await asyncio.wait_for(task, 2)
                    assert error.value is storage.error
                else:
                    with pytest.raises(asyncio.CancelledError):
                        await asyncio.wait_for(task, 2)
                storage.armed = False
                assert len(readers) == 1 and readers[0].done()
                assert effects == ["write"] and model.remaining_steps == 0
                async with storage.lock(identity) as record:
                    if commit_error:
                        assert record.state.to_json() == before
                    else:
                        assert "settled receipt" in record.state.to_json()
                        assert record.state["retired_calls"]
            finally:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        if binding == "store":
            await exercise(
                app,
                {"provider": route(model), "store": storage, "conversation_id": "seeded"},
                "seeded",
            )
        else:
            async with app.session(provider=route(model), storage=storage) as session:
                await exercise(session, {}, session.id)

    asyncio.run(run())


def test_outer_store_acquisition_remains_cancellable_before_dispatch():
    async def run():
        class WaitingStore(InMemorySessionStorage):
            @asynccontextmanager
            async def lock(self, conversation_id):
                async with super().lock(conversation_id) as record:
                    entered.set()
                    try:
                        await asyncio.Event().wait()
                    finally:
                        released.set()
                    yield record

        entered, released = asyncio.Event(), asyncio.Event()
        model = ScriptedModel([[assistant_message("must not dispatch")]])
        provider = ClassicProvider.from_model(model, name="fixture", resume_key="synthetic-account")
        task = asyncio.create_task(
            Agent(model="fixture").run(
                "wait for store", provider=provider, store=WaitingStore(), conversation_id="waiting"
            )
        )
        try:
            await asyncio.wait_for(entered.wait(), 2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 2)
            assert released.is_set()
            assert not model.calls
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())


@pytest.mark.parametrize("consumer", ["run", "stream"])
@pytest.mark.parametrize("seeded", [False, True])
def test_outer_store_lock_handoff_cancellation_leaves_the_record_unchanged(consumer, seeded):
    async def run():
        caller = None

        class HandoffStore(InMemorySessionStorage):
            # Cancel at the real lock handoff, before the reader can dispatch a model request.
            armed = False

            @asynccontextmanager
            async def lock(self, conversation_id):
                async with super().lock(conversation_id) as record:
                    if self.armed:
                        self.armed = False
                        assert caller is not None
                        asyncio.get_running_loop().call_soon(caller.cancel)
                    yield record

        model = ScriptedModel([[assistant_message("seed")], [assistant_message("next")]])
        app, store = Agent(model="fixture"), HandoffStore()
        options = {"provider": route(model), "store": store, "conversation_id": "handoff"}
        before = (await app.run("seed history", **options)).state if seeded else None
        calls = len(model.calls)
        store.armed = True

        async def consume():
            if consumer == "run":
                return await app.run("abandoned prompt", **options)
            return await app.stream("abandoned prompt", **options).get_final_result()

        caller = asyncio.create_task(consume())
        try:
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(caller, 2)
            assert len(model.calls) == calls
            async with store.lock("handoff") as record:
                assert record.state == before
            await app.run("new prompt", **options)
            assert "abandoned prompt" not in str(model.calls[-1].input)
            if seeded:
                assert "seed history" in str(model.calls[-1].input)
        finally:
            if not caller.done():
                caller.cancel()
            await asyncio.gather(caller, return_exceptions=True)

    asyncio.run(run())


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("consumer", ["run", "stream"])
@pytest.mark.parametrize("seeded", [False, True])
def test_outer_store_cancellation_before_a_response_does_not_save_the_prompt(
    stream, consumer, seeded
):
    async def run():
        entered, closed = asyncio.Event(), asyncio.Event()
        effects = []

        @function_tool
        async def write() -> str:
            effects.append("seed write")
            return "seed receipt"

        async def blocked(_call):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                closed.set()

        steps = []
        if seeded:
            steps.extend(
                [[function_call("write", {}, call_id="seed-write")], [assistant_message("seed")]]
            )
        steps.extend([ModelStep.respond(blocked), [assistant_message("next")]])
        model = ScriptedModel(steps)
        app, store = Agent(model="fixture", tools=[write]), InMemorySessionStorage()
        options = {
            "provider": route(model, stream=stream),
            "store": store,
            "conversation_id": "pending-response",
        }
        before = (await app.run("seed history", **options)).state if seeded else None

        async def consume():
            if consumer == "run":
                return await app.run("abandoned prompt", **options)
            return await app.stream("abandoned prompt", **options).get_final_result()

        task = asyncio.create_task(consume())
        try:
            await asyncio.wait_for(entered.wait(), 2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 2)
            assert closed.is_set()
            async with store.lock("pending-response") as record:
                assert record.state == before
            assert (await app.run("new prompt", **options)).final_output == "next"
            replay = str(model.calls[-1].input)
            assert "abandoned prompt" not in replay
            if seeded:
                assert "seed history" in replay and "seed receipt" in replay
            assert effects == (["seed write"] if seeded else [])
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())


@pytest.mark.parametrize("entry", ["run", "stream", "session_run", "session_stream"])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("batch", [1, 2])
@pytest.mark.parametrize("complete", [False, True])
def test_classic_turn_stops_before_eleventh_request_and_preserves_receipts(
    entry, stream, batch, complete
):
    from openai_agents.classic.usage import Usage as ModelUsage

    async def run():
        effects = []

        @function_tool
        def write(value: int):
            effects.append(value)
            return f"recorded {value}"

        def calls(step):
            return [
                function_call(
                    "write", {"value": step * batch + item}, call_id=f"call_{step}_{item}"
                )
                for item in range(batch)
            ]

        steps = [calls(step) for step in range(9 if complete else 11)]
        steps.append([assistant_message("finished")])
        model = ScriptedModel(
            steps,
            default_usage=ModelUsage(requests=1, input_tokens=2, output_tokens=1, total_tokens=3),
        )
        provider = route(model, stream=stream)
        app = Agent(model="fixture", tools=[write])
        storage = InMemorySessionStorage()

        async def invoke():
            if entry.startswith("session"):
                async with app.session(provider=provider, storage=storage) as session:
                    if entry == "session_stream":
                        return await session.stream("write").get_final_result()
                    return await session.run("write")
            if entry == "stream":
                return await app.stream(
                    "write", provider=provider, storage=storage
                ).get_final_result()
            return await app.run("write", provider=provider, storage=storage)

        if complete:
            result = await asyncio.wait_for(invoke(), 3)
            assert result.final_output == "finished"
        else:
            with pytest.raises(RunError) as exhausted:
                await asyncio.wait_for(invoke(), 3)
            result = exhausted.value
            assert result.code == "turn_aborted"
            assert result.__context__ is None and result.__cause__ is None
        assert len(model.calls) == 10, "A turn must not make an eleventh billable request"
        assert len(effects) == (9 if complete else 10) * batch
        assert all(call.streamed is stream for call in model.calls)
        assert len(result.usage.responses) == 10
        assert result.usage.turn.total_tokens == 30
        state = ConversationState.from_json(result.state.to_json())
        assert state["usage"]["total_tokens"] == 30
        receipts = [item for item in state["items"] if item.get("type") == "function_call_output"]
        assert len(receipts) == len(effects)
        assert len(state["retired_calls"]) == len(effects)
        observed = result.items if complete else result.new_items
        assert sum(item.type == "tool_call_output" for item in observed) == len(effects)
        if not complete:
            async with app.session(
                provider=provider,
                storage=storage,
                session_id=state.get("session_id", state["thread_id"]),
            ) as saved:
                assert saved.snapshot() == state
            replay = ScriptedModel([calls(0)])
            with pytest.raises(RunError) as rejected:
                await app.run(
                    "retry consumed ID", state=state, provider=route(replay, stream=stream)
                )
            assert rejected.value.code == "invalid_response"
            assert len(effects) == 10 * batch and len(replay.calls) == 1

    asyncio.run(run())


def test_classic_session_request_budget_resets_for_each_user_turn():
    async def run():
        @function_tool
        def lookup():
            return "found"

        steps = []
        for turn in range(2):
            steps.extend(
                [[function_call("lookup", {}, call_id=f"{turn}_{step}")] for step in range(9)]
            )
            steps.append([assistant_message("finished")])
        model = ScriptedModel(steps)
        async with Agent(model="fixture", tools=[lookup]).session(provider=route(model)) as session:
            assert (await session.run("first")).final_output == "finished"
            assert (await session.stream("second").get_final_result()).final_output == "finished"
        assert len(model.calls) == 20
        model.assert_complete()

    asyncio.run(run())


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("consumer", ["run", "stream"])
def test_classic_caller_cancellation_at_tenth_tool_keeps_cancellation_and_checkpoint(
    stream, consumer
):
    async def run():
        entered = asyncio.Event()
        effects = []

        @function_tool
        async def write(value: int):
            effects.append(value)
            if value == 9:
                entered.set()
                await asyncio.Event().wait()
            return "recorded"

        steps = [
            [function_call("write", {"value": step}, call_id=f"once_{step}")] for step in range(10)
        ]
        steps.append([assistant_message("must not dispatch")])
        model = ScriptedModel(steps)
        async with Agent(model="fixture", tools=[write]).session(
            provider=route(model, stream=stream)
        ) as session:
            operation = (
                session.run("write")
                if consumer == "run"
                else session.stream("write").get_final_result()
            )
            task = asyncio.create_task(operation)
            try:
                await asyncio.wait_for(entered.wait(), 3)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 3)
                assert len(model.calls) == 10 and effects == list(range(10))
                state = ConversationState.from_json(session.snapshot().to_json())
                assert len(state["retired_calls"]) == 10
                assert (
                    sum(item.get("type") == "function_call_output" for item in state["items"]) == 9
                )
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())
