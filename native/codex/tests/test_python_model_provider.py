import asyncio
import json
from dataclasses import replace

import pytest

from openai_agents.codex import (
    Agent,
    Engine,
    InMemorySessionStorage,
    PythonModelProvider,
    RunError,
    RunHooks,
    RunResult,
    TextDelta,
    function_tool,
)


def response_events(text, *, item=None):
    # The wire adapter boundary needs raw Responses events, not an HTTP fixture.
    yield {"type": "response.created", "response": {"id": "resp_python"}}
    if item is None:
        yield {
            "type": "response.output_item.added",
            "output_index": 0,
            "item": {"id": "item_python", "type": "message", "role": "assistant", "content": []},
        }
        yield {"type": "response.output_text.delta", "delta": text}
        item = {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": text}],
        }
    yield {
        "type": "response.output_item.done",
        "output_index": 0,
        "item": {"id": "item_python", **item},
    }
    yield {
        "type": "response.completed",
        "response": {
            "id": "resp_python",
            "usage": {"input_tokens": 3, "output_tokens": 2, "total_tokens": 5},
        },
    }


@pytest.mark.parametrize("caller", ["run", "stream", "engine"])
def test_python_provider_drives_real_runner_and_stream_without_http_upstream(mock_model, caller):
    requests = []

    async def adapter(request):
        requests.append(request)
        for event in response_events("Python answer."):
            yield event

    async def run():
        agent = Agent(model="offline-python", subagents=False)
        provider = PythonModelProvider(adapter=adapter)
        assert repr(provider) == "PythonModelProvider()"
        if caller == "engine":
            async with Engine() as engine:
                return await engine.run(agent, "Hello.", provider=provider)
        if caller == "run":
            return await agent.run("Hello.", provider=provider)
        events = [event async for event in agent.stream("Hello.", provider=provider)]
        assert any(
            isinstance(event, TextDelta) and event.delta == "Python answer." for event in events
        )
        assert isinstance(events[-1], RunResult)
        return events[-1]

    result = asyncio.run(asyncio.wait_for(run(), 15))
    assert result.output_text == "Python answer."
    tokens = result.usage.responses[0].tokens
    assert tokens is not None and tokens.input_tokens == 3
    assert len(requests) == 1
    assert requests[0]["model"] == "offline-python"
    assert "Hello." in json.dumps(requests[0]["input"])
    assert not mock_model.requests


def test_python_provider_preserves_tools_filters_hooks_and_resume_binding(mock_model):
    requests, observed, completed = [], [], []

    @function_tool
    def sensor() -> str:
        return "24"

    class Hooks(RunHooks):
        async def on_model_request(self, _context, _agent, request):
            observed.append(request)

        async def on_model_response(self, _context, _agent, response):
            completed.append(response)

    async def adapter(request):
        requests.append(request)
        item = None
        if len(requests) == 1:
            item = {
                "type": "function_call",
                "name": "sensor",
                "arguments": "{}",
                "call_id": "sensor_1",
            }
        for event in response_events("Done.", item=item):
            yield event

    def edit(request):
        return replace(request, input=[*request.input, {"role": "user", "content": "Temporary."}])

    async def run():
        storage = InMemorySessionStorage()
        agent = Agent(model="offline-python", tools=[sensor], tool_mode="direct", subagents=False)
        provider = PythonModelProvider(adapter=adapter)
        first = await agent.run(
            "Read sensor.",
            provider=provider,
            storage=storage,
            model_input_filter=edit,
            hooks=Hooks(),
        )
        assert first.output_text == "Done."
        assert "Temporary." not in first.state.to_json()
        assert "adapter" not in first.state.to_json()
        assert "base_url" not in first.state.to_json()
        assert "api_key" not in first.state.to_json()
        with pytest.raises(RunError, match="Supply provider="):
            async with agent.session(session_id=first.session_id, storage=storage):
                pytest.fail("Missing provider must fail before generation.")
        assert len(requests) == 2
        async with agent.session(
            session_id=first.session_id, storage=storage, provider=provider
        ) as resumed:
            assert (await resumed.run("Continue.")).output_text == "Done."
        return first

    result = asyncio.run(asyncio.wait_for(run(), 15))
    assert len(result.usage.responses) == 2
    assert len(requests) == 3
    assert len(observed) == len(completed) == 2
    assert any(
        item.get("type") == "function_call_output" and item["output"] == "24"
        for item in requests[1]["input"]
    )
    assert all("Temporary." in json.dumps(request["input"]) for request in requests[:2])
    assert "Temporary." not in json.dumps(requests[2]["input"])
    assert not mock_model.requests


def test_python_provider_inherits_into_agent_tools(mock_model):
    requests = []
    child = Agent(model="offline-child", subagents=False)
    parent = Agent(
        model="offline-parent",
        tools=[child.as_tool("specialist", "Ask the specialist.")],
        tool_mode="direct",
        subagents=False,
    )

    async def adapter(request):
        requests.append(request)
        item = None
        if len(requests) == 1:
            item = {
                "type": "function_call",
                "name": "specialist",
                "arguments": json.dumps({"input": "Help."}),
                "call_id": "child_1",
            }
        for event in response_events("Nested answer.", item=item):
            yield event

    result = asyncio.run(parent.run("Delegate.", provider=PythonModelProvider(adapter=adapter)))
    assert result.output_text == "Nested answer."
    assert [request["model"] for request in requests] == [
        "offline-parent",
        "offline-child",
        "offline-parent",
    ]
    assert not mock_model.requests


def test_python_provider_interrupt_closes_generator_before_next_turn(mock_model):
    async def run():
        started, cleaned = asyncio.Event(), asyncio.Event()

        async def adapter(_request):
            if not started.is_set():
                started.set()
                try:
                    await asyncio.Future()
                finally:
                    cleaned.set()
            for event in response_events("Continued."):
                yield event

        async with Agent(model="offline-python").session(
            provider=PythonModelProvider(adapter=adapter)
        ) as session:
            first = asyncio.create_task(session.run("Wait."))
            await started.wait()
            await session.interrupt()
            with pytest.raises(RunError):
                await first
            assert cleaned.is_set()
            assert (await session.run("Continue.")).output_text == "Continued."

    asyncio.run(asyncio.wait_for(run(), 15))
    assert not mock_model.requests


def test_python_provider_failure_keeps_callback_details_private(mock_model):
    calls = []

    async def adapter(_request):
        calls.append(True)
        raise ValueError("synthetic-private-provider-key")
        yield

    with pytest.raises(RunError) as error:
        asyncio.run(
            Agent(model="offline-python").run(
                "Hello.", provider=PythonModelProvider(adapter=adapter)
            )
        )
    assert calls == [True]
    assert "synthetic-private-provider-key" not in str(error.value)
    assert "synthetic-private-provider-key" not in repr(error.value)
    assert error.value.__cause__ is None
    assert not mock_model.requests


def test_python_provider_rejects_non_callable_adapter():
    with pytest.raises(TypeError, match="must be callable"):
        PythonModelProvider(adapter=json.loads("null"))


@pytest.mark.parametrize("observe", [False, True])
def test_python_provider_handles_native_subagent_requests_without_actor_filter(mock_model, observe):
    requests, observed, filtered = [], [], []
    parent_calls = 0

    class Hooks(RunHooks):
        async def on_model_request(self, _context, _agent, request):
            observed.append(request.thread_id)

    def edit(request):
        filtered.append(request)
        return request

    async def adapter(request):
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
                        {"task_name": "guide", "message": "Pick a city.", "fork_turns": "none"}
                        if parent_calls == 1
                        else {}
                    ),
                }
        for event in response_events("Lisbon.", item=item):
            yield event

    async def run():
        return await Agent(model="offline-python", subagents=True).run(
            "Ask a guide.",
            provider=PythonModelProvider(adapter=adapter),
            hooks=Hooks() if observe else None,
            model_input_filter=edit,
        )

    result = asyncio.run(asyncio.wait_for(run(), 15))
    assert result.output_text == "Lisbon."
    assert len(requests) == 4
    assert (
        sum(bool(request["client_metadata"].get("x-openai-subagent")) for request in requests) == 1
    )
    assert len(filtered) == 3
    assert observed == [result.state.thread_id] * (3 if observe else 0)
    assert not mock_model.requests


def test_reused_engine_does_not_keep_the_previous_python_provider(mock_model):
    calls = []

    async def adapter(_request):
        calls.append(True)
        for event in response_events("Python."):
            yield event

    async def run():
        agent = Agent(model="offline-python")
        async with Engine() as engine:
            first = await engine.run(agent, "First.", provider=PythonModelProvider(adapter=adapter))
            assert first.output_text == "Python."
            mock_model.reply("Endpoint.")
            assert (await engine.run(agent, "Second.")).output_text == "Endpoint."

    asyncio.run(asyncio.wait_for(run(), 15))
    assert calls == [True]
    assert len(mock_model.requests) == 1


@pytest.mark.parametrize("invalid", ["empty", "not-an-event"])
def test_python_provider_rejects_invalid_event_stream_without_upstream(mock_model, invalid):
    async def adapter(_request):
        if invalid == "not-an-event":
            yield {"synthetic-private": "not an event"}

    with pytest.raises(RunError, match="Python model adapter"):
        asyncio.run(
            Agent(model="offline-python").run(
                "Hello.", provider=PythonModelProvider(adapter=adapter)
            )
        )
    assert not mock_model.requests
