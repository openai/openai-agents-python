import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import FrozenInstanceError

import pytest

from openai_agents.codex import (
    Agent,
    CallbackProvider,
    ChatGPTProvider,
    ResponsesProvider,
    RunHooks,
    ToolArgumentsDelta,
    function_tool,
)


def function_events(*, complete=True, prefix="", name="render", namespace=None):
    # Raw provider events preserve the argument-fragment and disconnect boundary.
    item = {
        "id": "fn_same",
        "type": "function_call",
        "call_id": "call_same",
        "name": name,
        "arguments": "",
    }
    if namespace is not None:
        item["namespace"] = namespace
    yield {"type": "response.created", "response": {"id": "resp_same"}}
    yield {"type": "response.output_item.added", "output_index": 0, "item": item}
    for delta in [prefix or '{"text":', '"héllo"}'] if complete else [prefix or '{"text":']:
        yield {
            "type": "response.function_call_arguments.delta",
            "item_id": item["id"],
            "output_index": 0,
            "delta": delta,
        }
    if complete:
        yield {
            "type": "response.output_item.done",
            "output_index": 0,
            "item": {**item, "arguments": '{"text":"héllo"}'},
        }
        yield completed()


def completed():
    return {
        "type": "response.completed",
        "response": {
            "id": "resp_same",
            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
        },
    }


def answer_events():
    yield {"type": "response.created", "response": {"id": "resp_final"}}
    yield {
        "type": "response.output_item.done",
        "output_index": 0,
        "item": {
            "id": "msg_final",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "Done."}],
        },
    }
    yield completed()


@asynccontextmanager
async def http_provider(adapter, *, fragment=False):
    tasks = set()

    async def respond(reader, writer):
        task = asyncio.current_task()
        tasks.add(task)
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            length = next(
                int(line.split(b":", 1)[1])
                for line in head.split(b"\r\n")
                if line.lower().startswith(b"content-length:")
            )
            request = json.loads(await reader.readexactly(length))
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n"
                + (b"Transfer-Encoding: chunked\r\n" if fragment else b"")
                + b"\r\n"
            )
            async for event in adapter(request):
                data = ("data: " + json.dumps(event, ensure_ascii=False) + "\r\n\r\n").encode()
                # Split UTF-8, line delimiters and JSON across actual HTTP writes.
                chunks = [data[i : i + 1] for i in range(len(data))] if fragment else [data]
                for chunk in chunks:
                    writer.write(b"1\r\n" + chunk + b"\r\n" if fragment else chunk)
                    await writer.drain()
            if fragment:
                writer.write(b"0\r\n\r\n")
            writer.close()
        finally:
            writer.close()
            await writer.wait_closed()
            tasks.discard(task)

    server = await asyncio.start_server(respond, "127.0.0.1", 0)
    try:
        port = server.sockets[0].getsockname()[1]
        yield ResponsesProvider(base_url=f"http://127.0.0.1:{port}/v1", api_key="test-key")
    finally:
        server.close()
        for task in list(tasks):
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await server.wait_closed()


@pytest.mark.parametrize("transport", ["callback", "http"])
def test_fragments_arrive_before_completion_with_correlated_immutable_payload(
    mock_model, transport
):
    async def run():
        fragments, requests, replies, calls = [], [], [], []
        seen, release = asyncio.Event(), asyncio.Event()

        @function_tool
        def render(text: str) -> str:
            calls.append(text)
            return text

        class Hooks(RunHooks):
            async def on_model_request(self, _context, _agent, request):
                requests.append(request)
                # Observers receive detached request copies.
                request.tools.clear()
                request.input.clear()

            async def on_model_response(self, _context, _agent, response):
                replies.append(response)

            async def on_tool_arguments_delta(self, _context, _agent, event):
                assert _context is fragments
                assert isinstance(event, ToolArgumentsDelta)
                fragments.append(event)
                with pytest.raises(FrozenInstanceError):
                    event.delta = "changed"  # pyright: ignore[reportAttributeAccessIssue]
                assert event.delta not in repr(event)
                seen.set()

        received = []

        async def adapter(_request):
            received.append(_request)
            if len(received) == 1:
                assert _request["tools"] and _request["input"]
                for event in function_events():
                    yield event
                    if event["type"] == "response.function_call_arguments.delta":
                        await release.wait()
            else:
                for event in answer_events():
                    yield event

        @asynccontextmanager
        async def provider():
            if transport == "callback":
                yield CallbackProvider(adapter=adapter)
            else:
                async with http_provider(adapter, fragment=True) as endpoint:
                    yield endpoint

        async with provider() as endpoint:
            agent = Agent(model="test", tools=[render], tool_mode="direct", subagents=False)
            task = asyncio.create_task(
                agent.run("Render a greeting.", provider=endpoint, hooks=Hooks(), context=fragments)
            )
            try:
                await seen.wait()
                assert not task.done() and not calls and len(fragments) == 1
                release.set()
                result = await task
            finally:
                release.set()
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        assert result.output_text == "Done."
        assert calls == ["héllo"]
        assert [event.delta for event in fragments] == ['{"text":', '"héllo"}']
        first = fragments[0]
        assert (first.item_id, first.call_id, first.name, first.namespace) == (
            "fn_same",
            "call_same",
            "render",
            None,
        )
        assert all(event.request_id == requests[0].request_id for event in fragments)
        assert first.request_id == replies[0].request_id
        assert first.turn_id == result.turn_id
        assert first.thread_id == result.state["thread_id"]
        assert "test-key" not in repr(first)

    asyncio.run(asyncio.wait_for(run(), 20))
    assert not mock_model.requests


@pytest.mark.parametrize("transport", ["callback", "http"])
def test_retry_reused_item_and_call_ids_keep_attempts_separate(mock_model, transport):
    async def run():
        fragments, requests, count = [], [], 0

        @function_tool
        def render(text: str) -> str:
            return text

        class Hooks(RunHooks):
            async def on_model_request(self, _context, _agent, request):
                requests.append(request)

            async def on_tool_arguments_delta(self, _context, _agent, event):
                fragments.append(event)

        async def adapter(_request):
            nonlocal count
            count += 1
            events = (
                function_events(complete=False, prefix="abandoned")
                if count == 1
                else function_events()
                if count == 2
                else answer_events()
            )
            for event in events:
                yield event

        @asynccontextmanager
        async def provider():
            if transport == "callback":
                yield CallbackProvider(adapter=adapter)
            else:
                async with http_provider(adapter, fragment=True) as endpoint:
                    yield endpoint

        async with provider() as endpoint:
            result = await Agent(
                model="test", tools=[render], tool_mode="direct", subagents=False
            ).run("Render.", provider=endpoint, hooks=Hooks())
        assert result.output_text == "Done."
        assert [event.delta for event in fragments] == ["abandoned", '{"text":', '"héllo"}']
        assert fragments[0].request_id == requests[0].request_id
        assert fragments[1].request_id == fragments[2].request_id == requests[1].request_id
        assert fragments[0].request_id != fragments[1].request_id

    asyncio.run(asyncio.wait_for(run(), 20))
    assert not mock_model.requests


def test_argument_hook_alone_filters_internal_calls_and_does_not_synthesize_fragments(mock_model):
    async def run():
        fragments, count = [], 0

        @function_tool
        def render(text: str) -> str:
            return text

        class Hooks(RunHooks):
            async def on_tool_arguments_delta(self, _context, _agent, event):
                fragments.append(event)

        async def adapter(_request):
            nonlocal count
            count += 1
            if count == 1:
                # Added-only native/internal calls must never escape through the hook.
                for name, namespace in [
                    ("exec_command", None),
                    ("render", "internal"),
                    ("render", "direct_tools"),
                ]:
                    for event in function_events(complete=False, name=name, namespace=namespace):
                        if event["type"] == "response.output_item.added":
                            event["item"]["id"] = name + str(namespace)
                        if event["type"] == "response.function_call_arguments.delta":
                            event["item_id"] = name + str(namespace)
                        yield event
                for event in function_events(namespace="functions"):
                    yield event
            else:
                for event in answer_events():
                    yield event

        agent = Agent(model="test", tools=[render], tool_mode="direct", subagents=False)
        result = await agent.run(
            "Render.", provider=CallbackProvider(adapter=adapter), hooks=Hooks()
        )
        assert result.output_text == "Done."
        assert [event.name for event in fragments] == ["render", "render"]
        assert [event.namespace for event in fragments] == ["functions", "functions"]
        fragments.clear()
        count = 0

        async def completed_only(_request):
            nonlocal count
            count += 1
            for event in function_events() if count == 1 else answer_events():
                if event["type"] not in (
                    "response.output_item.added",
                    "response.function_call_arguments.delta",
                ):
                    yield event

        await agent.run("Render.", provider=CallbackProvider(adapter=completed_only), hooks=Hooks())
        assert fragments == []

    asyncio.run(asyncio.wait_for(run(), 20))
    assert not mock_model.requests


@pytest.mark.parametrize("transport", ["callback", "http"])
def test_cancel_blocked_argument_observer_closes_provider_and_allows_other_sessions(
    mock_model, transport
):
    async def run():
        entered, observer_closed, provider_closed = (
            asyncio.Event(),
            asyncio.Event(),
            asyncio.Event(),
        )

        @function_tool
        def render(text: str) -> str:
            assert isinstance(text, str)
            pytest.fail("Cancellation must prevent tool execution")

        class Hooks(RunHooks):
            async def on_tool_arguments_delta(self, _context, _agent, _event):
                entered.set()
                try:
                    await asyncio.Future()
                finally:
                    observer_closed.set()

        async def adapter(_request):
            try:
                for event in function_events():
                    yield event
                await asyncio.Future()
            finally:
                provider_closed.set()

        @asynccontextmanager
        async def provider():
            if transport == "callback":
                yield CallbackProvider(adapter=adapter)
            else:
                async with http_provider(adapter) as endpoint:
                    yield endpoint

        async with provider() as endpoint:
            agent = Agent(model="test", tools=[render], tool_mode="direct", subagents=False)
            task = asyncio.create_task(agent.run("Render.", provider=endpoint, hooks=Hooks()))
            try:
                await entered.wait()

                # A separate session stays independent of this blocked observer.
                async def canary(_request):
                    for event in answer_events():
                        yield event

                answer = await Agent(model="test", subagents=False).run(
                    "Canary.", provider=CallbackProvider(adapter=canary)
                )
                assert answer.output_text == "Done."
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                await observer_closed.wait()
                if transport == "callback":
                    await provider_closed.wait()
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    asyncio.run(asyncio.wait_for(run(), 20))
    assert not mock_model.requests


def test_argument_hook_failure_stops_the_turn_before_tool_execution(mock_model):
    async def run():
        closed = asyncio.Event()

        @function_tool
        def render(text: str) -> str:
            assert isinstance(text, str)
            pytest.fail("A failed observer must prevent execution")

        class FailedObserver(Exception):
            pass

        class Hooks(RunHooks):
            async def on_tool_arguments_delta(self, _context, _agent, _event):
                raise FailedObserver("Application observer failed")

        async def adapter(_request):
            try:
                for event in function_events():
                    yield event
            finally:
                closed.set()

        with pytest.raises(FailedObserver, match="Application observer failed"):
            await Agent(model="test", tools=[render], tool_mode="direct", subagents=False).run(
                "Render.", provider=CallbackProvider(adapter=adapter), hooks=Hooks()
            )
        assert closed.is_set()

    asyncio.run(asyncio.wait_for(run(), 20))
    assert not mock_model.requests


@pytest.mark.parametrize("guard", ["output_guardrail", "output_type", "chatgpt"])
def test_unsupported_live_observations_fail_before_provider_work(mock_model, guard):
    async def run():
        calls = []

        class Hooks(RunHooks):
            async def on_tool_arguments_delta(self, _context, _agent, _event):
                pytest.fail("Unsupported observation must fail before generation")

        async def adapter(_request):
            calls.append(_request)
            for event in answer_events():
                yield event

        options = {"hooks": Hooks(), "provider": CallbackProvider(adapter=adapter)}
        if guard == "output_guardrail":
            options[guard] = lambda text: True
        elif guard == "output_type":
            options[guard] = list[str]
        else:
            options["provider"] = ChatGPTProvider()
        with pytest.raises(ValueError, match="tool argument|guarded or structured"):
            await Agent(model="test", subagents=False).run("Render.", **options)
        assert not calls and not mock_model.requests

    asyncio.run(asyncio.wait_for(run(), 20))
    assert not mock_model.requests


def test_default_path_does_not_construct_argument_observer(mock_model, monkeypatch):
    from openai_agents.codex import _tool_arguments

    def unexpected(*_args, **_kwargs):
        pytest.fail("Argument observation must be opt-in")

    monkeypatch.setattr(_tool_arguments, "_ToolArgumentsObserver", unexpected)

    async def run():
        async def adapter(_request):
            for event in answer_events():
                yield event

        result = await Agent(model="test", subagents=False).run(
            "Answer.", provider=CallbackProvider(adapter=adapter), hooks=RunHooks()
        )
        assert result.output_text == "Done."

    asyncio.run(asyncio.wait_for(run(), 20))
    assert not mock_model.requests


def test_handoff_observes_active_agents_functions_and_preserves_turn_identity(mock_model):
    @function_tool
    def render(text: str) -> str:
        return text

    target = Agent(model="test", name="Reader", tools=[render], tool_mode="direct", subagents=False)
    sender = Agent(model="test", handoffs=[target], tool_mode="direct", subagents=False)
    observed, requests = [], []

    class Hooks(RunHooks):
        async def on_model_request(self, _context, agent, request):
            requests.append((agent, request))

        async def on_tool_arguments_delta(self, _context, agent, event):
            observed.append((agent, event))

    mock_model.call("transfer_to_reader", {})
    mock_model.events(*function_events())
    mock_model.reply("Done.")
    result = asyncio.run(asyncio.wait_for(sender.run("Render.", hooks=Hooks()), 20))
    assert result.output_text == "Done."
    assert len(observed) == 2
    assert all(agent is target for agent, _ in observed)
    assert all(event.request_id == requests[1][1].request_id for _, event in observed)
    assert all(event.turn_id == result.turn_id for _, event in observed)
    assert requests[0][0] is sender and requests[1][0] is target


def test_child_function_fragments_stay_private(mock_model):
    from .test_subagents import collaborate

    @function_tool
    def render(text: str) -> str:
        return text

    observed = []

    class Hooks(RunHooks):
        async def on_tool_arguments_delta(self, _context, _agent, event):
            observed.append(event)

    collaborate(mock_model, "spawn_agent", {"task_name": "helper", "message": "Render."})
    collaborate(mock_model, "wait_agent", {})
    mock_model.events(*function_events())
    mock_model.reply("Done.")
    child = mock_model.subagent()
    child.events(*function_events())
    child.reply("Done.")
    result = asyncio.run(
        asyncio.wait_for(
            Agent(model="test", tools=[render], tool_mode="direct", subagents=True).run(
                "Delegate, then render.", hooks=Hooks()
            ),
            20,
        )
    )
    assert result.output_text == "Done."
    assert len(observed) == 2
    assert all(event.thread_id == result.state.thread_id for event in observed)
    assert any(
        request["client_metadata"].get("x-openai-subagent") for request in mock_model.requests
    )


def test_compaction_cannot_publish_arguments_and_restores_the_turn_hook(mock_model):
    from openai_agents.codex import InMemorySessionStorage

    fragments, executed = [], []

    @function_tool
    def render(text: str) -> str:
        executed.append(text)
        return text

    class Hooks(RunHooks):
        async def on_tool_arguments_delta(self, _context, _agent, event):
            fragments.append(event.delta)

    mock_model.reply("First.")
    # A compaction response can contain a provisional call before the summary.
    mock_model.events(
        *function_events(complete=False, prefix="private-compaction"),
        {
            "type": "response.output_item.done",
            "output_index": 1,
            "item": {"type": "compaction", "id": "summary", "encrypted_content": "safe"},
        },
        completed(),
    )
    mock_model.events(*function_events())
    mock_model.reply("Done.")

    async def run():
        agent = Agent(model="test", tools=[render], tool_mode="direct", subagents=False)
        async with agent.session(
            environment=None, storage=InMemorySessionStorage(), hooks=Hooks()
        ) as session:
            await session.run("First.")
            await session.compact()
            assert not executed
            result = await session.run("Render.")
            assert result.output_text == "Done."

    asyncio.run(asyncio.wait_for(run(), 20))
    assert any(i.get("type") == "compaction_trigger" for i in mock_model.requests[1]["input"])
    assert fragments == ['{"text":', '"héllo"}']
    assert executed == ["héllo"]


def test_interleaved_calls_keep_their_own_item_and_call_id(mock_model):
    async def run():
        observed, executed, count = [], [], 0

        @function_tool
        def render(text: str) -> str:
            executed.append(text)
            return text

        class Hooks(RunHooks):
            async def on_tool_arguments_delta(self, _context, _agent, event):
                observed.append(event)

        async def adapter(_request):
            nonlocal count
            count += 1
            if count > 1:
                for event in answer_events():
                    yield event
                return
            items = [
                {
                    "id": f"fn_{name}",
                    "type": "function_call",
                    "name": "render",
                    "call_id": f"call_{name}",
                    "arguments": "",
                }
                for name in ("A", "B")
            ]
            yield {"type": "response.created", "response": {"id": "resp_parallel"}}
            for index, item in enumerate(items):
                yield {"type": "response.output_item.added", "output_index": index, "item": item}
            for index, delta in [(0, '{"text":"'), (1, '{"text":"B"}'), (0, 'A"}')]:
                yield {
                    "type": "response.function_call_arguments.delta",
                    "item_id": items[index]["id"],
                    "output_index": index,
                    "delta": delta,
                }
            for index, item in enumerate(items):
                yield {
                    "type": "response.output_item.done",
                    "output_index": index,
                    "item": {**item, "arguments": json.dumps({"text": ["A", "B"][index]})},
                }
            yield completed()

        await Agent(model="test", tools=[render], tool_mode="direct", subagents=False).run(
            "Render twice.", provider=CallbackProvider(adapter=adapter), hooks=Hooks()
        )
        assert [(event.item_id, event.call_id, event.delta) for event in observed] == [
            ("fn_A", "call_A", '{"text":"'),
            ("fn_B", "call_B", '{"text":"B"}'),
            ("fn_A", "call_A", 'A"}'),
        ]
        assert sorted(executed) == ["A", "B"]

    asyncio.run(asyncio.wait_for(run(), 20))
    assert not mock_model.requests


@pytest.mark.parametrize("duplicate", [False, True])
def test_uncorrelated_fragment_fails_without_observing_or_executing(mock_model, duplicate):
    from openai_agents.codex import RunError

    async def run():
        class Hooks(RunHooks):
            async def on_tool_arguments_delta(self, _context, _agent, _event):
                pytest.fail("An uncorrelated fragment must not be delivered")

        async def adapter(_request):
            if duplicate:
                # An ordinary callback must supply distinct IDs, even at different indices.
                _, added, _ = function_events(complete=False)
                yield added
                yield {**added, "output_index": 1}
            yield {
                "type": "response.function_call_arguments.delta",
                "item_id": "fn_same" if duplicate else "unknown",
                "delta": "private-invalid-fragment",
            }

        @function_tool
        def render() -> str:
            pytest.fail("An uncorrelated fragment must not execute")

        with pytest.raises(RunError) as error:
            await Agent(model="test", tools=[render], tool_mode="direct", subagents=False).run(
                "Answer.", provider=CallbackProvider(adapter=adapter), hooks=Hooks()
            )
        assert "private-invalid-fragment" not in str(error.value)

    asyncio.run(asyncio.wait_for(run(), 20))
    assert not mock_model.requests
