import asyncio
import json
from dataclasses import replace

import pytest

from openai_agents.codex import (
    Agent,
    ConversationState,
    InMemorySessionStorage,
    MessageItem,
    ModelRequest,
    ModelResponse,
    Reasoning,
    RunError,
    RunHooks,
    ToolCallItem,
    function_tool,
)


class Watch(RunHooks):
    async def on_model_request(self, context, agent, request):
        context.append((agent, request))

    async def on_model_response(self, context, agent, response):
        context.append((agent, response))


async def turn(agent, stream, prompt, **options):
    if stream:
        async with agent.stream(prompt, **options) as events:
            return await events.get_final_result()
    return await agent.run(prompt, **options)


@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
@pytest.mark.parametrize("guarded", [False, True], ids=["live", "guarded"])
def test_model_observations_match_attempts_across_retry_handoff_and_resume(
    mock_model, stream, guarded
):
    seen = []
    target = Agent(model="test", name="Reader")
    sender = Agent(model="test", name="Sender", handoffs=[target])
    mock_model.events({"type": "response.created", "response": {"id": "incomplete"}})
    mock_model.call("transfer_to_reader", {})
    mock_model.reply("First.")
    mock_model.reply("Second.")

    def edit(data):
        return replace(
            data,
            instructions="One request only.",
            input=[*data.input, {"role": "user", "content": "Filtered note."}],
        )

    async def run():
        options = {
            "hooks": Watch(),
            "context": seen,
            "model_input_filter": edit,
            "output_guardrail": (lambda _: True) if guarded else None,
        }
        first = await turn(sender, stream, "Transfer.", **options)
        resumed = ConversationState.from_json(first.state.to_json())
        second = await turn(target, stream, "Continue.", state=resumed, **options)
        return first, second

    first, second = asyncio.run(run())
    requests = [(a, v) for a, v in seen if isinstance(v, ModelRequest)]
    replies = [(a, v) for a, v in seen if isinstance(v, ModelResponse)]
    assert [a for a, _ in requests] == [sender, sender, target, target]
    assert [a for a, _ in replies] == [sender, target, target]
    assert len({r.request_id for _, r in requests}) == len(mock_model.requests) == 4
    for (_, request), sent in zip(requests, mock_model.requests, strict=True):
        assert request.model == sent["model"]
        assert request.tools == sent.get("tools", [])
        assert request.request_options["prompt_cache_key"] == sent["prompt_cache_key"]
        for key, value in request.request_options.items():
            assert value == sent[key]
        assert "client_metadata" not in request.request_options
        assert request.instructions == "One request only."
        assert (
            request.input[-1] == sent["input"][-1] == {"role": "user", "content": "Filtered note."}
        )
        assert "agents_sdk_generation" not in str(sent)
        assert request.request_id not in second.state.to_json()
    counts = first.usage.responses + second.usage.responses
    for (_, request), (_, response), usage, result in zip(
        requests[1:], replies, counts, [first, first, second], strict=True
    ):
        assert request.request_id == response.request_id
        assert request.thread_id == response.thread_id == result.state.thread_id
        assert request.turn_id == response.turn_id == result.turn_id
        assert response.response_id == usage.response_id
        assert response.tokens == usage.tokens
    call = replies[0][1].output[0]
    assert isinstance(call, ToolCallItem) and call.name == "transfer_to_reader"
    assert [
        item.text for _, r in replies for item in r.output if isinstance(item, MessageItem)
    ] == ["First.", "Second."]
    assert "Filtered note." not in second.state.to_json()


@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
def test_model_observers_cannot_edit_the_run(mock_model, stream):
    seen = []

    @function_tool
    def record(values: list[int]) -> str:
        seen.append(values)
        return "Recorded."

    class Edit(RunHooks):
        async def on_model_request(self, _context, _agent, request):
            user = next(item for item in request.input if item.get("role") == "user")
            user["content"][0]["text"] = "observation-only"
            request.input.clear()
            if request.tools:
                request.tools[0].setdefault("parameters", {})["observation-only"] = True
            request.tools.clear()
            request.request_options["reasoning"]["effort"] = "observation-only"
            request.request_options.clear()
            return False

        async def on_model_response(self, _context, _agent, response):
            (item,) = response.output
            if isinstance(item, ToolCallItem):
                assert isinstance(item.arguments, dict)
                item.arguments["values"].append(99)
            item.raw.clear()
            response.output.clear()
            return "observation-only"

    agent = Agent(model="test", tools=[record], reasoning=Reasoning(effort="low"))
    mock_model.call("record", {"values": [42]})
    mock_model.reply("Done.")
    result = asyncio.run(turn(agent, stream, "Record.", hooks=Edit()))
    assert seen == [[42]]
    assert all(request["reasoning"]["effort"] == "low" for request in mock_model.requests)
    assert result.final_output == "Done."
    assert "observation-only" not in str(mock_model.requests) + result.state.to_json()
    assert all(item.raw for item in result.new_items)
    assert result.usage.turn.total_tokens == 4


@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
def test_rejected_answer_stays_out_of_both_hooks_and_resume(mock_model, stream):
    seen, calls = [], []
    storage = InMemorySessionStorage()
    secret = "Private candidate."

    @function_tool
    def book() -> str:
        calls.append("book")
        return "Confirmed."

    # The next request also contains the unchecked text.
    mock_model.respond(
        {
            "type": "message",
            "role": "assistant",
            "phase": "commentary",
            "content": [{"type": "output_text", "text": secret}],
        },
        {"type": "function_call", "name": "book", "call_id": "book", "arguments": "{}"},
    )
    mock_model.reply(secret)
    mock_model.reply("Approved.")
    agent = Agent(model="test", tools=[book])

    async def check(text):
        assert not seen
        return text != secret

    async def run():
        options = {"hooks": Watch(), "context": seen, "output_guardrail": check, "storage": storage}
        with pytest.raises(RunError) as rejected:
            await turn(agent, stream, "Book.", **options)
        assert rejected.value.code == "output_rejected" and not seen
        assert secret not in repr(vars(rejected.value))
        assert rejected.value.state is not None
        return await turn(
            agent, stream, "Summarize.", session_id=rejected.value.state.session_id, **options
        )

    result = asyncio.run(run())
    assert secret in json.dumps(mock_model.requests[1]["input"])
    (_, request), (_, response) = seen
    assert isinstance(request, ModelRequest) and isinstance(response, ModelResponse)
    assert secret not in str(request.input) + str(response.output) + result.state.to_json()
    assert request.request_id == response.request_id
    assert isinstance(response.output[0], MessageItem)
    assert response.output[0].text == result.final_output == "Approved."
    assert calls == ["book"]


@pytest.mark.parametrize("phase", ["request", "response"])
def test_model_observer_failure_stops_the_turn(mock_model, phase):
    failure = ValueError("observer failed")

    class Fail(RunHooks):
        async def on_model_request(self, *_args):
            if phase == "request":
                raise failure

        async def on_model_response(self, *_args):
            raise failure

    if phase == "response":
        mock_model.reply("Done.")
    with pytest.raises(ValueError) as caught:
        asyncio.run(Agent(model="test").run("Go.", hooks=Fail()))
    assert caught.value is failure
    assert len(mock_model.requests) == int(phase == "response")


def test_request_observer_can_interrupt_its_own_turn(mock_model):
    async def run():
        class Stop(RunHooks):
            async def on_model_request(self, *_args):
                await session.interrupt()

        async with Agent(model="test").session(hooks=Stop()) as session:
            with pytest.raises(RunError) as err:
                await session.run("Stop.")
            assert err.value.code == "turn_aborted"

    asyncio.run(asyncio.wait_for(run(), 10))
    assert not mock_model.requests


def test_response_hook_can_interrupt_before_handoff(mock_model):
    async def run():
        # On Python 3.12+, enter the observer as soon as its task is created.
        loop = asyncio.get_running_loop()
        loop.set_task_factory(getattr(asyncio, "eager_task_factory", None))

        class Stop(RunHooks):
            async def on_model_response(self, *_args):
                await session.interrupt()

        target = Agent(model="test", name="Reader")
        sender = Agent(model="test", handoffs=[target])
        mock_model.call("transfer_to_reader", {})
        async with sender.session(hooks=Stop()) as session:
            with pytest.raises(RunError) as err:
                await session.run("Transfer.")
            assert err.value.code == "turn_aborted"

    asyncio.run(asyncio.wait_for(run(), 10))
    assert len(mock_model.requests) == 1


def test_slow_reader_pairs_parent_responses_even_if_provider_ids_repeat(mock_model):
    from .test_subagents import collaborate, reply_with_usage

    collaborate(mock_model, "spawn_agent", {"task_name": "guide", "message": "Pick a city."})
    reply_with_usage(mock_model.subagent(), "child", 7)
    reply_with_usage(mock_model, "resp_1", None)
    requests, responses = [], []

    async def run():
        second = asyncio.Event()

        class Track(RunHooks):
            async def on_model_request(self, _context, _agent, request):
                requests.append(request)
                if len(requests) == 2:
                    second.set()

            async def on_model_response(self, _context, _agent, response):
                responses.append(response)

        agent = Agent(model="test", subagents=True)
        async with agent.stream("Ask a guide.", hooks=Track()) as events:
            await anext(events)
            await second.wait()
            return await events.get_final_result()

    result = asyncio.run(asyncio.wait_for(run(), 30))
    assert len(mock_model.requests) == 3
    assert [r.thread_id for r in requests] == [result.state.thread_id] * 2
    assert [r.request_id for r in responses] == [r.request_id for r in requests]
    assert [r.response_id for r in responses] == ["resp_1", "resp_1"]
    assert responses[0].output[0].name == "spawn_agent"
    assert responses[1].output[0].text == "Lisbon."
    assert responses[1].tokens is None


def test_response_only_observer_and_failed_guardrail(mock_model):
    class Replies(RunHooks):
        async def on_model_response(self, context, _agent, response):
            context.append(response)

    seen = []
    agent = Agent(model="test")
    mock_model.reply("Visible.")
    mock_model.reply("Private.")

    def broken(candidate):
        raise ValueError(candidate)

    async def run():
        await agent.run("First.", hooks=Replies(), context=seen)
        with pytest.raises(RunError) as err:
            await agent.run("Next.", hooks=Replies(), context=seen, output_guardrail=broken)
        assert err.value.code == "output_guardrail_failed"
        assert "Private." not in repr(vars(err.value))

    asyncio.run(run())
    assert len(seen) == 1 and seen[0].output[0].text == "Visible."


@pytest.mark.parametrize("with_options", [False, True], ids=["omitted", "configured"])
def test_request_observation_exposes_only_selected_wire_controls(monkeypatch, caplog, with_options):
    import httpx2

    from openai_agents.codex import CallbackProvider
    from openai_agents.codex._filtered_requests import _FilteredRequests

    # Supply optional fields and unrelated metadata at the relay boundary.
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    seen, forwarded = [], []
    options = (
        {
            "prompt_cache_key": "private-cache-identity",
            "prompt_cache_options": {"mode": "explicit", "ttl": "12h"},
            "reasoning": {"effort": "low"},
            "text": {"format": {"type": "text"}},
            "tool_choice": "auto",
            "parallel_tool_calls": False,
            "include": ["reasoning.encrypted_content"],
            "service_tier": "auto",
            "max_output_tokens": 128,
        }
        if with_options
        else {}
    )
    tools = [{"type": "function", "name": "private_tool", "parameters": {"type": "object"}}]
    body = {
        "model": "test",
        "input": [{"role": "user", "content": "Original input."}],
        "instructions": "Original instructions.",
        "tools": tools,
        "store": False,
        "stream": True,
        "client_metadata": {
            "thread_id": "main",
            "turn_id": "turn",
            "agents_sdk_generation": "generation",
            "private": "private-metadata",
        },
        "unknown_extension": "private-extension",
        **options,
    }

    def edit(data):
        return replace(data, instructions="Filtered instructions.")

    async def observe(generation, request):
        assert generation == "generation"
        seen.append(request)

    async def adapter(request):
        forwarded.append(request)
        yield {"type": "response.completed", "response": {"id": "reply"}}

    async def run():
        relay = await _FilteredRequests.open(edit, CallbackProvider(adapter=adapter))
        relay.thread_id = "main"
        relay.observe = observe
        try:
            connection = relay.connection
            async with httpx2.AsyncClient(trust_env=False) as client:
                response = await client.post(
                    connection["base_url"] + "/responses",
                    headers={"authorization": "Bearer " + connection["api_key"]},
                    json=body,
                )
                assert response.status_code == 200
                assert connection["api_key"] not in str(vars(seen[0])) + caplog.text
        finally:
            await relay.close()

    asyncio.run(asyncio.wait_for(run(), 10))
    (request,) = seen
    (sent,) = forwarded
    assert request.instructions == sent["instructions"] == "Filtered instructions."
    assert request.input == sent["input"]
    assert request.tools == sent["tools"] == tools
    assert request.request_options == {"store": False, "stream": True, **options}
    assert "private-metadata" not in str(vars(request))
    assert "private-extension" not in str(vars(request))
    assert "private" not in repr(request)
    assert "Filtered instructions." not in repr(request)
    assert "private" not in caplog.text
