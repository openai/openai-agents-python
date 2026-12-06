import asyncio
import json
from copy import deepcopy
from dataclasses import replace

import pytest

from openai_agents import Agent, Runner
from openai_agents.codex import ConversationState, FunctionTool, RunError, RunResult, function_tool
from openai_agents.experimental.model_steps import (
    _pack_records,
    _read_records,
    run_model_step,
    use_model_steps,
)


def test_agent_and_runner_replay_the_same_model_and_tool_calls(mock_model):
    # The host records JSON inputs and outcomes, never the agent or its callbacks.
    history = []
    lookups = []

    async def workflow(*, replay):
        recorded = iter(history)

        async def activity(name, request):
            if replay:
                saved_name, saved_request, response = next(recorded)
                assert (name, request) == (saved_name, saved_request)
            else:
                if name == "model":
                    response = await run_model_step(json.loads(json.dumps(request)))
                else:
                    lookups.append(request["fruit"])
                    response = "green"
                history.append((name, deepcopy(request), response))
            return json.loads(json.dumps(response))

        async def lookup(arguments):
            return await activity("lookup", arguments)

        tool = FunctionTool(
            name="lookup",
            description="Look up a color.",
            parameters={"type": "object", "properties": {"fruit": {"type": "string"}}},
            handler=lookup,
        )
        agent = Agent(model="test", tools=[tool])
        with use_model_steps(lambda request: activity("model", request)):
            if replay:
                return await agent.run("What color?")
            return await Runner.run(agent, text="What color?")

    mock_model.call("lookup", {"fruit": "kiwi"}, call_id="call_1")
    mock_model.reply("green")
    result = asyncio.run(workflow(replay=False))
    replayed = asyncio.run(workflow(replay=True))
    assert replayed == result and replayed.state.to_json() == result.state.to_json()
    assert len(mock_model.requests) == 2 and lookups == ["kiwi"]
    assert [name for name, _, _ in history] == ["model", "lookup", "model"]
    assert isinstance(result, RunResult) and result.output_text == "green"
    assert result.state.thread_id == mock_model.requests[0]["prompt_cache_key"]
    assert [r.response_id for r in result.usage.responses] == ["resp_1", "resp_2"]
    assert [item.call_id for item in result.items if hasattr(item, "call_id")] == [
        "call_1",
        "call_1",
    ]
    assert any(
        item.get("type") == "function_call_output" and item.get("output") == "green"
        for item in mock_model.requests[-1]["input"]
    )


def test_scope_restores_after_cancel_and_does_not_leak_to_other_tasks(mock_model):
    agent = Agent(model="test")
    mock_model.reply("outside")
    mock_model.reply("restored")

    async def main():
        entered = asyncio.Event()
        calls = []

        async def blocked(_request):
            entered.set()
            await asyncio.Future()

        async def outer(request):
            calls.append("outer")
            return await run_model_step(request)

        async def scoped():
            with use_model_steps(outer):
                with pytest.raises(asyncio.CancelledError), use_model_steps(blocked):
                    await Runner.run(agent, "cancel")
                return await Runner.run(agent, "again")

        task = asyncio.create_task(scoped())
        await asyncio.wait_for(entered.wait(), 5)
        direct = await Runner.run(agent, "direct", environment=None)
        assert direct.output_text == "outside"
        task.cancel()
        assert (await task).output_text == "restored"
        assert calls == ["outer"]

    asyncio.run(asyncio.wait_for(main(), 30))


def test_unsupported_options_fail_before_dispatch():
    async def unexpected(*_args):
        raise AssertionError("Validation must precede dispatch")

    tool = FunctionTool(name="lookup", description="", parameters={}, handler=unexpected)
    agent = Agent(model="test", tools=[tool])
    with use_model_steps(unexpected):
        with pytest.raises(RunError, match="fresh conversation"):
            asyncio.run(Runner.run(agent, "hi", workspace="."))
        with pytest.raises(RunError, match="policy"):
            asyncio.run(Runner.run(replace(agent, guardian=True), "hi"))
        with pytest.raises(RunError, match="instructions_mode"):
            asyncio.run(replace(agent, instructions_mode="unknown").run("hi"))
        with pytest.raises(RunError, match="duplicate"):
            asyncio.run(Runner.run(replace(agent, tools=[tool, tool]), "hi"))
        with pytest.raises(RunError, match="without policies"):
            protected = replace(tool, needs_approval=True)
            asyncio.run(Runner.run(replace(agent, tools=[protected]), "hi"))
        with pytest.raises(RunError, match="defer_loading"):
            deferred = replace(tool, defer_loading=True)
            asyncio.run(Runner.run(replace(agent, tools=[deferred]), "hi"))

        @function_tool
        def blocking() -> str:
            return "never"

        with pytest.raises(RunError, match="manual async"):
            asyncio.run(Runner.run(replace(agent, tools=[blocking]), "hi"))
    with pytest.raises(ValueError, match="Invalid model step"):
        asyncio.run(run_model_step({"settings": {"workspace": "."}}))


def test_plain_classic_activity_tool_keeps_its_callback_and_id(mock_model):
    from openai_agents.classic import FunctionTool as ClassicTool

    calls = []

    async def schedule(ctx, arguments):
        calls.append((ctx.tool_name, ctx.tool_call_id, json.loads(arguments)))
        return "green"

    tool = ClassicTool(
        name="lookup",
        description="Look up a key.",
        params_json_schema={"type": "object", "properties": {"key": {"type": "string"}}},
        on_invoke_tool=schedule,
    )
    relaxed = replace(tool, name="other", strict_json_schema=False)
    mock_model.respond(_call("kiwi"))
    mock_model.reply("done")
    with use_model_steps(run_model_step):
        with pytest.raises(RunError, match="policy"):
            protected = replace(tool, needs_approval=True)
            asyncio.run(Agent(model="test", tools=[protected]).run("Look up a key."))
        assert not mock_model.requests and not calls
        result = asyncio.run(Agent(model="test", tools=[tool, relaxed]).run("Look up a key."))
    assert result.final_output == "done"
    assert calls == [("lookup", "kiwi", {"key": "kiwi"})]
    assert len(mock_model.requests) == 2
    for request in mock_model.requests:
        tools = {spec["name"]: spec for spec in request["tools"]}
        assert tools["lookup"]["strict"] is True
        assert tools["lookup"]["parameters"]["additionalProperties"] is False
        assert tools["lookup"]["parameters"]["required"] == ["key"]
        assert tools["other"]["strict"] is False


def test_missing_strict_arguments_allow_one_correction_before_the_batch_runs(mock_model):
    from openai_agents.classic import FunctionTool as ClassicTool

    async def unexpected(*_args):
        pytest.fail("A rejected batch must not run any callbacks.")

    tool = ClassicTool(
        name="lookup",
        description="Look up a key.",
        params_json_schema={"type": "object", "properties": {"key": {"type": "string"}}},
        on_invoke_tool=unexpected,
    )
    mock_model.respond(_call("valid"), {**_call("invalid"), "arguments": "{}"})
    mock_model.call("lookup", {}, call_id="still_missing")
    with use_model_steps(run_model_step), pytest.raises(RunError, match="Missing required"):
        asyncio.run(Agent(model="test", tools=[tool]).run("Look up two keys."))
    first, retry = mock_model.requests
    assert first["tools"] == retry["tools"]
    errors = [item for item in retry["input"] if item["type"] == "function_call_output"]
    assert [item["call_id"] for item in errors] == ["valid", "invalid"]
    assert all("required arguments" in item["output"] for item in errors)


@pytest.mark.parametrize("response", ["unknown", "empty", "reasoning"])
def test_unsupported_output_cannot_trigger_repair_inference(mock_model, response):
    if response == "unknown":
        mock_model.call("not_registered", {})
    elif response == "empty":
        mock_model.respond()
    else:
        mock_model.respond({"type": "reasoning", "summary": []})
    with use_model_steps(run_model_step), pytest.raises(RunError) as failure:
        asyncio.run(Runner.run(Agent(model="test"), "Test an unsupported call."))
    assert failure.value.code == "unsupported_step"
    assert len(mock_model.requests) == 1


@pytest.mark.parametrize("code", ["invalid_prompt", "server_overloaded"])
def test_model_error_reaches_the_dispatcher_once(mock_model, code):
    mock_model.events(
        {
            "type": "response.failed",
            "response": {"id": "failed", "error": {"code": code, "message": "Provider failure"}},
        }
    )
    with (
        use_model_steps(run_model_step),
        pytest.raises(RunError, match="Provider failure") as failure,
    ):
        asyncio.run(Runner.run(Agent(model="test"), "Test a failed step."))
    assert len(mock_model.requests) == 1
    assert failure.value.code != "unsupported_step"
    if code == "invalid_prompt":
        assert failure.value.retryable is False
    else:
        assert failure.value.retryable is not False


def test_settled_refusal_preserves_completed_work(mock_model):
    calls = []

    async def lookup(args):
        calls.append(args)
        return "receipt"

    mock_model.respond(_call("first"))
    mock_model.events(
        {"type": "response.created", "response": {"id": "refused"}},
        {
            "type": "response.failed",
            "response": {
                "id": "refused",
                "error": {"code": "cyber_policy", "message": "Synthetic refusal"},
            },
        },
    )
    agent = _agent(lookup)
    with use_model_steps(run_model_step), pytest.raises(RunError) as failure:
        asyncio.run(agent.run("Look up a key."))
    error = failure.value
    assert error.code == "cyber_policy" and error.details["response_id"] == "refused"
    assert error.usage.thread.total_tokens == 2
    assert error.state is not None
    mock_model.reply("continued")
    result = asyncio.run(agent.run("Continue.", state=error.state))
    assert result.output_text == "continued"
    assert "receipt" in json.dumps(mock_model.requests[-1]["input"])
    assert len(mock_model.requests) == 3 and calls == [{"key": "first"}]


def _call(key, *, name="lookup", call_id=None):
    return {
        "type": "function_call",
        "name": name,
        "arguments": json.dumps({"key": key}),
        "call_id": call_id or key,
    }


@pytest.mark.parametrize("configuration", ["omitted", "finite", "default", "uncapped"])
def test_completed_worker_checkpoint_keeps_its_limit_on_resume(
    mock_model, monkeypatch, configuration
):
    from openai_agents.codex import Engine, InMemorySessionStorage, RunLimits, Session

    maximum = {"omitted": 10, "finite": 1, "default": 10, "uncapped": None}[configuration]
    agent = Agent(
        model="test",
        limits=None if configuration == "omitted" else RunLimits(max_steps=maximum),
    )
    replies = []
    contexts = []
    request = Engine._request

    async def observe(self, method, params):
        if method == "model_step" and params["input"]["kind"] == "context":
            contexts.append(params)
        return await request(self, method, params)

    monkeypatch.setattr(Engine, "_request", observe)

    async def dispatch(request):
        assert "limits" not in request["settings"]
        response = await run_model_step(request)
        replies.append((deepcopy(request), deepcopy(response)))
        return json.loads(json.dumps(response))

    async def run():
        with use_model_steps(dispatch):
            result = await agent.run("Produce a checkpoint.")
        saved = ConversationState.from_json(result.state.to_json())
        original = saved.to_json()
        assert "sdk_settings" not in replies[0][1]["state"]
        assert saved["version"] == (0 if configuration == "omitted" else 4)
        if configuration == "omitted":
            assert "sdk_settings" not in saved
        else:
            assert saved["sdk_settings"]["version"] == 4
            assert saved["sdk_settings"]["agent"]["limits"] == {"max_steps": maximum}
            conflicts = [
                RunLimits(max_steps=2),
                RunLimits(max_steps=None) if maximum == 10 else None,
            ]
            for conflict in conflicts:
                weak = replace(agent, limits=conflict)
                with pytest.raises(RunError) as denied:
                    async with weak.session(state=saved, environment=None):
                        pytest.fail("The completed checkpoint must retain its configured limit")
                assert denied.value.code == "session_bindings_required"
                async with Engine() as engine:
                    with pytest.raises(RunError) as direct:
                        await engine.run(
                            weak, "Rejected continuation.", state=saved, environment=None
                        )
                assert direct.value.code == "session_bindings_required"
            assert not contexts

        async def replay(request):
            assert request == replies[0][0]
            return json.loads(json.dumps(replies[0][1]))

        with use_model_steps(replay):
            replayed = await agent.run("Produce a checkpoint.")
        assert replayed.state.to_json() == original

        # An unconfigured legacy result may acquire its first binding on materialization.
        bound_maximum = None if configuration == "omitted" else maximum
        bound = replace(
            agent,
            limits=None if configuration == "default" else RunLimits(max_steps=bound_maximum),
        )
        storage = InMemorySessionStorage()
        async with bound.session(state=saved, storage=storage, environment=None) as session:
            session_id = session.id
            materialized = ConversationState.from_json(session.snapshot().to_json())
        assert len(contexts) == 1
        assert saved.to_json() == original
        assert materialized["version"] == 4 and "_step_context" not in materialized
        assert materialized["sdk_settings"]["agent"]["limits"] == {"max_steps": bound_maximum}
        assert len(mock_model.requests) == 1
        with pytest.raises(RunError) as stored:
            async with replace(bound, limits=RunLimits(max_steps=2)).session(
                storage=storage, session_id=session_id, environment=None
            ):
                pytest.fail("Storage must retain the worker's binding")
        assert stored.value.code == "session_bindings_required"
        async with bound.session(state=materialized, environment=None) as reopened:
            assert reopened.snapshot()["sdk_settings"] == materialized["sdk_settings"]
        async with Session.resume(session_id, storage=storage) as resumed:
            mock_model.reply("continued checkpoint")
            continued = await resumed.run("Continue the saved conversation.")
        assert continued.final_output == "continued checkpoint"
        assert continued.usage.steps == (None if bound_maximum is None else 1)
        assert continued.state["sdk_settings"]["agent"]["limits"] == {"max_steps": bound_maximum}
        assert len(contexts) == 1 and len(mock_model.requests) == 2

    mock_model.reply("completed checkpoint")
    asyncio.run(run())


@pytest.mark.parametrize("parent_limits", [None, 3, "uncapped"])
def test_nested_completed_worker_checkpoint_keeps_inherited_limit(mock_model, parent_limits):
    from openai_agents.codex import RunLimits

    child = Agent(model="test")
    children = []

    async def consult(_arguments):
        result = await child.run("Record the child's checkpoint.")
        children.append(ConversationState.from_json(result.state.to_json()))
        return result.final_output

    parent = Agent(
        model="test",
        limits=None
        if parent_limits is None
        else RunLimits(max_steps=None if parent_limits == "uncapped" else parent_limits),
        tools=[
            FunctionTool(
                name="consult",
                description="Consult the child.",
                handler=consult,
                parameters={"type": "object", "properties": {}},
            )
        ],
    )

    async def run():
        with use_model_steps(run_model_step):
            result = await parent.run("Consult the child and finish.")
        maximum = 10 if parent_limits is None else None if parent_limits == "uncapped" else 3
        saved = children[0]
        assert saved["version"] == 4
        assert saved["sdk_settings"]["agent"]["limits"] == {"max_steps": maximum}
        assert result.final_output == "parent checkpoint"
        assert result.usage.steps == (None if maximum is None else 3)
        with pytest.raises(RunError) as denied:
            async with replace(child, limits=RunLimits(max_steps=2)).session(
                state=saved, environment=None
            ):
                pytest.fail("A child checkpoint must keep the inherited configuration")
        assert denied.value.code == "session_bindings_required"
        async with replace(child, limits=RunLimits(max_steps=maximum)).session(
            state=saved, environment=None
        ) as reopened:
            assert reopened.snapshot()["sdk_settings"]["agent"]["limits"] == {"max_steps": maximum}
        assert child.limits is None and len(mock_model.requests) == 3

    mock_model.call("consult", {}, call_id="consult_checkpoint")
    mock_model.reply("child checkpoint")
    mock_model.reply("parent checkpoint")
    asyncio.run(run())


@pytest.mark.parametrize("tool_kind", ["native", "classic"])
def test_bounded_worker_checkpoint_rebinds_plain_function_tools(mock_model, tool_kind):
    from openai_agents.classic import FunctionTool as ClassicTool
    from openai_agents.codex import RunLimits

    invoked = []

    async def lookup(arguments):
        invoked.append(arguments)
        agent.limits = RunLimits(max_steps=None)
        return "green"

    native = _agent(lookup)
    agent = replace(native, limits=RunLimits(max_steps=2))
    if tool_kind == "classic":

        async def classic(_context, arguments):
            return await lookup(json.loads(arguments))

        agent = replace(
            agent,
            tools=[
                ClassicTool(
                    name="lookup",
                    description="Look up a key.",
                    params_json_schema=native.tools[0].parameters,
                    on_invoke_tool=classic,
                )
            ],
        )
        native = replace(
            native, tools=[replace(native.tools[0], parameters=agent.tools[0].params_json_schema)]
        )

    async def run():
        with use_model_steps(run_model_step):
            result = await agent.run("Look up a key and save the checkpoint.")
        saved = ConversationState.from_json(result.state.to_json())
        assert saved["sdk_settings"]["agent"]["limits"] == {"max_steps": 2}
        with pytest.raises(RunError) as missing:
            async with replace(agent, limits=RunLimits(max_steps=2), tools=[]).session(
                state=saved, environment=None
            ):
                pytest.fail("Restoring a worker must require its function handler")
        assert missing.value.code == "session_bindings_required"
        assert "lookup" in str(missing.value)
        async with replace(native, limits=RunLimits(max_steps=2)).session(
            state=saved, environment=None
        ) as resumed:
            assert resumed.snapshot()["sdk_settings"]["agent"]["limits"] == {"max_steps": 2}
        assert agent.limits == RunLimits(max_steps=None)
        assert invoked == [{"key": "kiwi"}] and len(mock_model.requests) == 2

    mock_model.respond(_call("kiwi"))
    mock_model.reply("function checkpoint")
    asyncio.run(run())


def _agent(handler):
    return Agent(
        model="test",
        tools=[
            FunctionTool(
                name="lookup",
                description="Look up a key.",
                parameters={"type": "object", "properties": {"key": {"type": "string"}}},
                handler=handler,
            )
        ],
    )


def test_sequential_and_parallel_steps_keep_model_order(mock_model):
    finished = []
    fast_done = asyncio.Event()

    async def lookup(args):
        key = args["key"]
        if key == "slow":
            await asyncio.wait_for(fast_done.wait(), 3)
        elif key == "fast":
            fast_done.set()
        finished.append(key)
        return key.upper()

    pieces = []
    turns = []

    async def dispatch(request):
        if pieces:
            previous = [
                item for batch in pieces for item in batch if item["type"] == "response_item"
            ]
            assert len(request["history"]["items"]) == len(previous)
            encoded = json.dumps(request)
            for omitted in (
                "token_usage_record",
                "thread_token_usage",
                "retained_source",
                "user_message",
            ):
                assert omitted not in encoded
        calls_before = len(mock_model.requests)
        reply = await run_model_step(json.loads(json.dumps(request)))
        assert len(mock_model.requests) == calls_before + 1
        turns.append(reply["turn_id"])
        step = request["input"]
        pending = step.get("outputs", [])
        assert all(entry["output"] not in json.dumps(reply) for entry in pending)
        expanded = _read_records(reply, pending)
        assert [e["method"] for e in expanded["events"]].count("response/completed") == 1
        if "history" in expanded:
            batch = expanded["history"]["items"]
            assert not {"session_meta", "world_state", "turn_context"} & {i["type"] for i in batch}
            assert sum(i["type"] == "token_usage_record" for i in batch) == 1
            pieces.append(batch)
        return json.loads(json.dumps(reply))

    mock_model.respond(_call("first"))
    mock_model.respond(_call("slow"), _call("fast"))
    mock_model.respond(_call("last"))
    mock_model.reply("done")
    with use_model_steps(dispatch):
        result = asyncio.run(Runner.run(_agent(lookup), "Run all lookups."))
    assert len(pieces) == 3 and set(turns) == {result.turn_id}
    assert [
        i["payload"]["call_id"]
        for batch in pieces
        for i in batch
        if i["payload"].get("type") == "function_call"
    ] == ["first", "slow", "fast", "last"]
    for key in ("session_id", "thread_id", "root_turn_id", "turn_id", "context_window_id"):
        assert (
            len(
                {
                    json.loads(req["client_metadata"]["x-codex-turn-metadata"])[key]
                    for req in mock_model.requests
                }
            )
            == 1
        )
    saved = result.state["items"]
    assert [r for r in saved if r["type"] == "response_item" and r["payload"].get("call_id")][
        :-1
    ] == [
        r
        for batch in pieces
        for r in batch
        if r["type"] == "response_item" and r["payload"].get("call_id")
    ]
    assert [
        r["payload"]["thread_token_usage"]["total_tokens"]
        for r in saved
        if r["type"] == "token_usage_record"
    ] == [2, 4, 6, 8]
    assert result.final_output == "done"
    assert finished == ["first", "fast", "slow", "last"]
    assert len(result.usage.responses) == len(mock_model.requests) == 4
    assert result.usage.turn.total_tokens == result.usage.thread.total_tokens == 8
    assert [item.call_id for item in result.items if hasattr(item, "call_id")] == [
        "first",
        "first",
        "slow",
        "fast",
        "slow",
        "fast",
        "last",
        "last",
    ]
    for request, keys in zip(
        mock_model.requests,
        [[], ["first"], ["first", "slow", "fast"], ["first", "slow", "fast", "last"]],
        strict=True,
    ):
        assert [
            (item["call_id"], item["output"])
            for item in request["input"]
            if item["type"] == "function_call_output"
        ] == [(k, k.upper()) for k in keys]


@pytest.mark.parametrize(
    "bad",
    [
        _call("b", call_id="a"),
        _call("b", name="unknown"),
        {**_call("b"), "namespace": "other"},
        {**_call("b"), "arguments": "bad-json"},
        {"type": "custom_tool_call", "call_id": "x", "name": "unknown", "input": "x"},
        {"type": "function_call_output", "call_id": "a", "output": "spoof"},
    ],
)
def test_invalid_batch_fails_before_any_callback(mock_model, bad):
    async def unexpected(_args):
        raise AssertionError("No member of an invalid batch should run")

    mock_model.respond(_call("a"), bad, _call("c"))
    with use_model_steps(run_model_step), pytest.raises(RunError) as failure:
        asyncio.run(Runner.run(_agent(unexpected), "Test an ambiguous batch."))
    assert failure.value.code == "unsupported_step"
    assert len(mock_model.requests) == 1


@pytest.mark.parametrize("bad", ["missing", "reordered", "duplicate"])
def test_mismatched_results_rejected_before_resampling(mock_model, bad):
    async def lookup(args):
        return args["key"]

    async def corrupt(request):
        if request["input"]["kind"] == "resume":
            outputs = request["input"]["outputs"]
            if bad == "missing":
                outputs.pop()
            elif bad == "reordered":
                outputs.reverse()
            else:
                outputs[1] = outputs[0]
        return await run_model_step(request)

    mock_model.respond(_call("a"), _call("b"))
    with use_model_steps(corrupt), pytest.raises(RunError, match="do not match"):
        asyncio.run(Runner.run(_agent(lookup), "Check the output IDs."))
    assert len(mock_model.requests) == 1


@pytest.mark.parametrize("cancel", [False, True])
def test_failed_or_cancelled_batch_drains_siblings(mock_model, cancel):
    started = asyncio.Event()
    stopped = []

    async def lookup(args):
        key = args["key"]
        try:
            if key == "slow":
                started.set()
            else:
                await started.wait()
                if not cancel:
                    raise RuntimeError("tool failed")
            await asyncio.Future()
        finally:
            stopped.append(key)

    async def main():
        with use_model_steps(run_model_step):
            pending = asyncio.create_task(Runner.run(_agent(lookup), "Stop the batch."))
            await started.wait()
            if cancel:
                pending.cancel()
            with pytest.raises(asyncio.CancelledError if cancel else RuntimeError):
                await pending
            assert sorted(stopped) == ["other", "slow"]

    mock_model.respond(_call("slow"), _call("other"))
    asyncio.run(asyncio.wait_for(main(), 10))
    assert len(mock_model.requests) == 1


def test_call_id_reused_in_later_batch_stops_before_callbacks(mock_model):
    seen = []

    async def lookup(args):
        seen.append(args["key"])
        return "ok"

    mock_model.respond(_call("first"))
    mock_model.respond(_call("second"), _call("duplicate", call_id="first"))
    with use_model_steps(run_model_step), pytest.raises(RunError) as failure:
        asyncio.run(Runner.run(_agent(lookup), "Look up the keys."))
    assert failure.value.code == "unsupported_step"
    assert seen == ["first"] and len(mock_model.requests) == 2


def test_restore_keeps_reasoning_and_resumes_final_state(mock_model):
    async def lookup(args):
        return args["key"]

    agent = _agent(lookup)
    mock_model.respond(
        {"type": "reasoning", "summary": [], "encrypted_content": "opaque-fixture"}, _call("first")
    )
    mock_model.respond(_call("next"))
    mock_model.reply("done")
    with use_model_steps(run_model_step):
        result = asyncio.run(Runner.run(agent, "Look up two keys."))
    mock_model.reply("resumed")
    resumed = asyncio.run(Runner.run(agent, "Continue.", state=result.state, environment=None))
    assert resumed.output_text == "resumed"
    assert resumed.state.thread_id == result.state.thread_id
    assert len(mock_model.requests) == 4
    for request in mock_model.requests[1:]:
        assert [i["encrypted_content"] for i in request["input"] if i["type"] == "reasoning"] == [
            "opaque-fixture"
        ]


@pytest.mark.parametrize("missing", [None, 0, 1, 2])
def test_workflow_owns_cumulative_usage_and_final_state(mock_model, missing):
    async def lookup(args):
        return args["key"]

    agent = _agent(lookup)
    for i in range(3):
        item = (
            _call(f"key_{i}")
            if i < 2
            else {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "done"}],
            }
        )
        response = {"id": f"unique_{i}"}
        usage = {
            "input_tokens": 10 + i,
            "output_tokens": 3 + i,
            "total_tokens": 13 + 2 * i,
            "input_tokens_details": {"cached_tokens": i},
            "output_tokens_details": {"reasoning_tokens": i + 1},
        }
        mock_model.events(
            {"type": "response.created", "response": response},
            {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {"id": f"item_{i}", **item},
            },
            {
                "type": "response.completed",
                "response": {**response, **({"usage": usage} if i != missing else {})},
            },
        )

    replies = []

    async def dispatch(request):
        assert "unique_" not in json.dumps(request)
        reply = await run_model_step(json.loads(json.dumps(request)))
        replies.append(reply)
        return json.loads(json.dumps(reply))

    with use_model_steps(dispatch):
        result = asyncio.run(Runner.run(agent, "Check usage."))
    assert len(mock_model.requests) == 3
    assert [r.response_id for r in result.usage.responses] == [f"unique_{i}" for i in range(3)]
    reported = [i for i in range(3) if i != missing]
    total = sum(13 + 2 * i for i in reported)
    assert result.usage.thread.total_tokens == total
    assert result.usage.thread.cached_input_tokens == sum(reported)
    assert result.usage.thread.reasoning_output_tokens == sum(i + 1 for i in reported)
    assert (result.usage.turn is None) == (missing is not None)
    rows = [r["payload"] for r in result.state["items"] if r["type"] == "token_usage_record"]
    assert [r["response_id"] for r in rows] == [f"unique_{i}" for i in reported]
    for index, record in enumerate(rows):
        assert record["thread_token_usage"] == record["turn_token_usage"]
        assert record["thread_token_usage"]["total_tokens"] == sum(
            13 + 2 * i for i in reported[: index + 1]
        )
    assert len(replies[-1]["state"]["items"]) < len(result.state["items"])
    assert not any(row["type"] == "token_usage_record" for row in replies[-1]["state"]["items"])
    assert [
        r["payload"]["info"]["total_token_usage"]["total_tokens"]
        for r in result.state["items"]
        if r["type"] == "event_msg"
        and r["payload"]["type"] == "token_count"
        and r["payload"]["info"]
    ] in ([], [total])
    mock_model.reply("resumed")
    resumed = asyncio.run(
        Runner.run(
            agent,
            "Continue.",
            environment=None,
            state=ConversationState.from_json(result.state.to_json()),
        )
    )
    assert resumed.usage.thread.total_tokens == total + 2
    assert resumed.usage.turn.total_tokens == 2
    assert resumed.state.thread_id == result.state.thread_id
    assert len(mock_model.requests) == 4


def test_restore_preserves_tool_payloads_and_long_output_limits(mock_model):
    long_text = "123456 🍐 " * 50_000
    sizes = []

    async def lookup(args):
        return args["key"] + long_text

    async def dispatch(request):
        encoded = json.dumps(request)
        sizes.append(len(encoded))
        return await run_model_step(json.loads(encoded))

    mock_model.respond(_call("first"))
    mock_model.respond(_call("second"))
    mock_model.respond(_call("third"))
    mock_model.reply("done")
    with use_model_steps(dispatch):
        result = asyncio.run(Runner.run(_agent(lookup), "Check all three lookups."))

    def tool_items(request):
        return [
            row
            for row in request["input"]
            if row["type"] in ("function_call", "function_call_output")
        ]

    old = tool_items(mock_model.requests[1])
    assert len(old) == 2 and len(old[1]["output"]) < len(long_text)
    assert tool_items(mock_model.requests[2])[:2] == tool_items(mock_model.requests[3])[:2] == old
    assert max(sizes) < 2 * 1024 * 1024
    assert [item.call_id for item in result.items if item.type == "tool_call"] == [
        "first",
        "second",
        "third",
    ]
    expected = [key + long_text for key in ("first", "second", "third")]
    assert [item.output for item in result.items if item.type == "tool_call_output"] == expected
    assert [
        row["payload"]["output"]
        for row in result.state["items"]
        if row["payload"].get("type") == "function_call_output"
    ] == expected


@pytest.mark.parametrize(
    "has_tools,mode,instructions",
    [
        (False, "custom", "Historical prompt."),
        (True, "custom", "Historical prompt."),
        (True, "codex", "Historical prompt."),
        (True, "custom", None),
        (True, "custom", ""),
        (True, "codex", ""),
    ],
)
def test_deferred_context_expands_on_session_open_without_inference(
    mock_model, has_tools, mode, instructions
):
    invoked = []

    async def lookup(args):
        invoked.append(args)
        return "green"

    agent = replace(_agent(lookup), instructions=instructions, instructions_mode=mode)
    replies = []

    async def dispatch(request):
        reply = await run_model_step(request)
        replies.append(reply)
        return json.loads(json.dumps(reply))

    if has_tools:
        mock_model.respond(_call("kiwi"))
    mock_model.reply("done")
    with use_model_steps(dispatch):
        result = asyncio.run(Runner.run(agent, "Look up the color."))
    payload = json.dumps(replies[-1])
    assert "Historical prompt." not in payload
    assert all(key not in payload for key in ("world_state", "turn_context", "session_meta"))
    raw = result.state.to_json()
    saved = ConversationState.from_json(raw)
    assert result.session_id == saved.thread_id
    assert saved["version"] == 0
    calls = 2 if has_tools else 1

    async def materialize():
        async with agent.session(state=saved, environment=None) as session:
            return session.snapshot()

    first = asyncio.run(materialize())
    second = asyncio.run(materialize())
    assert first.to_json() == second.to_json()
    assert first.thread_id == saved.thread_id and first["version"] == 1
    prompt = first["items"][0]["payload"]["base_instructions"]["text"]
    for request in mock_model.requests:
        if prompt:
            assert request["input"][0]["content"][0]["text"] == prompt
    assert first["items"][1] == saved["items"][0]
    assert first["items"][-len(saved["items"]) + 1 :] == saved["items"][1:]
    assert saved.to_json() == raw and len(mock_model.requests) == calls
    mock_model.reply("continued")
    resumed = asyncio.run(Runner.run(agent, "Continue.", environment=None, state=first))
    assert resumed.usage.thread.total_tokens == 2 * (calls + 1)
    assert len(mock_model.requests) == calls + 1
    assert invoked == ([{"key": "kiwi"}] if has_tools else [])

    # Compare with an ordinary run so the workflow and session use the same base prompt.
    mock_model.reply("ordinary")
    ordinary = asyncio.run(agent.run("Look up the color.", environment=None))
    assert ordinary.state["items"][0]["payload"]["base_instructions"]["text"] == prompt


def test_deferred_state_refuses_drift_and_corruption_before_inference(mock_model):
    agent = Agent(model="test", instructions="Original settings.")
    mock_model.reply("done")
    with use_model_steps(run_model_step):
        result = asyncio.run(Runner.run(agent, "Save the original settings."))
    original = result.state.to_json()
    for change in ("instructions", "mode", "revision", "hash", "policy", "layout", "metadata"):
        current = agent
        saved = ConversationState.from_json(original)
        if change == "instructions":
            current = replace(agent, instructions="Changed settings.")
        elif change == "mode":
            current = replace(agent, instructions_mode="codex")
        elif change == "revision":
            saved["codex_revision"] = "unsupported"
        elif change == "hash":
            saved["_step_context"]["sha256"] = "invalid"
        elif change == "policy":
            saved["version"] = 2
        elif change == "layout":
            saved["_step_context"]["direct_functions"] = "false"
        else:
            saved["_step_context"]["messages"] = []
        with pytest.raises(RunError) as failure:
            asyncio.run(Runner.run(current, "Continue.", environment=None, state=saved))
        assert failure.value.code == "invalid_state"
        assert len(mock_model.requests) == 1
    assert result.state.to_json() == original


def test_step_results_reuse_outputs_by_id_and_keep_every_unmatched_field(mock_model):
    outputs = {"a": "pear 🍐", "b": "", "c": "pear 🍐"}

    async def lookup(args):
        return outputs[args["key"]]

    saved = []

    async def dispatch(request):
        reply = json.loads(json.dumps(await run_model_step(request)))
        saved.append(reply)
        return reply

    mock_model.respond(*(_call(k) for k in outputs))
    mock_model.reply("done")
    with use_model_steps(dispatch):
        result = asyncio.run(Runner.run(_agent(lookup), "Check all three."))
    assert len(mock_model.requests) == 2
    assert [(i.call_id, i.output) for i in result.items if i.type == "tool_call_output"] == list(
        outputs.items()
    )
    wire = saved[-1]
    original = json.dumps(wire)
    assert "pear" not in original and "token_usage_record" not in original
    pending = [{"call_id": k, "output": v} for k, v in reversed(list(outputs.items()))]
    decoded = _read_records(wire, pending)
    assert json.dumps(wire) == original
    rows = decoded["tail"]
    tools = [r for r in rows if r["payload"].get("type") == "function_call_output"]
    assert [r["payload"]["output"] for r in tools] == list(outputs.values())
    with pytest.raises(RunError, match="Invalid model result reference"):
        _read_records(wire, pending[:-1])

    # A transformed output, new metadata or different usage must survive
    # even when the native call and completion IDs still match.
    tools[0]["payload"]["output"] = "transformed"
    tools[1]["metadata"]["extra"] = {"flag": True}
    usage = next(r for r in rows if r["type"] == "token_usage_record")
    usage["payload"]["usage"] = {**usage["payload"]["usage"], "cached_input_tokens": 1}
    decoded["events"][-1]["extra"] = None
    expected = json.dumps(decoded)
    packed = deepcopy(decoded)
    _pack_records(packed, pending)
    assert tools[0] in packed["tail"] and tools[1] in packed["tail"] and usage in packed["tail"]
    assert json.dumps(_read_records(json.loads(json.dumps(packed)), pending)) == expected
