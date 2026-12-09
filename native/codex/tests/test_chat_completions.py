"""Script provider-wire chunks because the Responses fixture cannot speak Chat Completions."""

import asyncio
import json
from collections import deque
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from importlib.metadata import version
from threading import Thread

import pytest

from openai_agents.codex import ChatCompletionsProvider


@contextmanager
def chat_server(*replies):
    requests, headers, paths = [], [], []
    pending = deque(replies)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            headers.append({k.lower(): v for k, v in self.headers.items()})
            paths.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for chunk in pending.popleft():
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        try:
            yield (
                ChatCompletionsProvider(
                    base_url=f"http://127.0.0.1:{server.server_port}/v1",
                    api_key="synthetic-chat-key",
                ),
                requests,
                headers,
                paths,
            )
        finally:
            server.shutdown()
            worker.join()


def completion(text):
    return [
        {
            "id": "chatcmpl_test",
            "created": 1,
            "object": "chat.completion.chunk",
            "model": "test",
            "choices": [
                {"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": None}
            ],
        },
        {
            "id": "chatcmpl_test",
            "created": 1,
            "object": "chat.completion.chunk",
            "model": "test",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
        },
    ]


def test_adapter_converts_request_and_terminal_usage(monkeypatch):
    monkeypatch.setenv("OPENAI_ORG_ID", "ambient-org")
    monkeypatch.setenv("OPENAI_PROJECT_ID", "ambient-project")
    with chat_server(completion("Answer.")) as (provider, requests, headers, paths):

        async def run():
            return [
                event
                async for event in provider.adapter(
                    {
                        "model": "test",
                        "input": [{"role": "user", "content": "Question."}],
                        "instructions": "Be brief.",
                        "tools": [],
                    }
                )
            ]

        events = asyncio.run(run())
    assert paths == ["/v1/chat/completions"]
    assert requests[0]["messages"] == [
        {"role": "system", "content": "Be brief."},
        {"role": "user", "content": "Question."},
    ]
    assert headers[0]["authorization"] == "Bearer synthetic-chat-key"
    assert headers[0]["user-agent"] == f"Agents/Python {version('openai-agents')}"
    assert "openai-organization" not in headers[0]
    assert "openai-project" not in headers[0]
    terminal = events[-1]
    assert terminal["type"] == "response.completed"
    assert terminal["response"]["output"][0]["content"][0]["text"] == "Answer."
    assert terminal["response"]["usage"]["total_tokens"] == 5


@pytest.mark.parametrize(
    "extra",
    [
        {"tools": [{"type": "custom", "name": "exec"}]},
        {"tools": [{"type": "web_search"}]},
        {"tools": [{"type": "function", "name": "x", "namespace": "tools"}]},
        {"previous_response_id": "resp_old"},
    ],
)
def test_unsupported_protocol_never_reaches_provider(extra):
    with chat_server() as (provider, requests, _headers, _paths):

        async def run():
            return [
                event async for event in provider.adapter({"model": "test", "input": [], **extra})
            ]

        with pytest.raises(ValueError):
            asyncio.run(run())
        assert requests == []


def test_agent_routes_chat_stream_and_resume_without_global_changes(mock_model):
    from openai_agents.codex import (
        Agent,
        InMemorySessionStorage,
        RunResult,
        Session,
    )

    with chat_server(completion("First."), completion("Second.")) as (
        provider,
        requests,
        _headers,
        _paths,
    ):

        async def run():
            storage = InMemorySessionStorage()
            agent = Agent(model="test", subagents=False)
            first = await agent.run("Start.", provider=provider, storage=storage)
            assert first.output_text == "First."
            async with Session.resume(
                first.session_id, storage=storage, provider=provider
            ) as session:
                events = [event async for event in session.stream("Continue.")]
                assert isinstance(events[-1], RunResult)
                assert events[-1].output_text == "Second."

        asyncio.run(run())
        assert len(requests) == 2
        assert "First." in json.dumps(requests[1]["messages"])
        assert not mock_model.requests


def test_argument_hook_distinguishes_interleaved_chat_calls(mock_model):
    from openai_agents.codex import Agent, RunHooks, function_tool

    observed, executed = [], []

    class Progress(RunHooks):
        async def on_tool_arguments_delta(self, _context, _agent, event):
            observed.append(event)

    @function_tool
    def render(text: str) -> str:
        executed.append(text)
        return text

    # The Chat converter reuses a placeholder item ID, even for message events.
    first, done = completion("Checking.")
    first["choices"][0]["delta"]["tool_calls"] = [
        {
            "index": index,
            "id": f"call_{text}",
            "type": "function",
            "function": {"name": "render", "arguments": '{"text":"'},
        }
        for index, text in enumerate(("A", "B"))
    ]
    rest = [
        {"index": index, "function": {"arguments": text + '"}'}}
        for index, text in ((1, "B"), (0, "A"))
    ]
    second = {**first, "choices": [{"index": 0, "delta": {"tool_calls": rest}}]}
    done["choices"][0]["finish_reason"] = "tool_calls"
    with chat_server([first, second, done], completion("Done.")) as (provider, requests, _, _):
        agent = Agent(model="test", tools=[render], tool_mode="direct", subagents=False)
        result = asyncio.run(agent.run("Render both.", provider=provider, hooks=Progress()))
    assert result.output_text == "Done."
    assert len(requests) == 2 and not mock_model.requests
    assert sorted(executed) == ["A", "B"]
    assert [event.call_id for event in observed] == ["call_A", "call_B", "call_B", "call_A"]
    assert len({event.item_id for event in observed}) == 2
    for text in ("A", "B"):
        parts = [event for event in observed if event.call_id == f"call_{text}"]
        assert len({(event.request_id, event.item_id) for event in parts}) == 1
        assert json.loads("".join(event.delta for event in parts)) == {"text": text}


def test_agent_function_round_trip(mock_model):
    from openai_agents.codex import Agent, function_tool

    @function_tool
    def add(a: int, b: int) -> int:
        return a + b

    call = completion("")
    call[0]["choices"][0]["delta"] = {
        "tool_calls": [
            {
                "index": 0,
                "id": "call_add",
                "type": "function",
                "function": {"name": "add", "arguments": '{"a":2,"b":3}'},
            }
        ]
    }
    call[1]["choices"][0]["finish_reason"] = "tool_calls"
    with chat_server(call, completion("Five.")) as (provider, requests, _headers, _paths):
        result = asyncio.run(
            Agent(model="test", tools=[add], subagents=False).run("Add.", provider=provider)
        )
        assert result.output_text == "Five."
        assert requests[0]["tools"][0]["function"]["name"] == "add"
        assert any(
            m["role"] == "tool" and m["tool_call_id"] == "call_add" and m["content"] == "5"
            for m in requests[1]["messages"]
        )
        assert not mock_model.requests


def test_agent_structured_output_uses_chat_json_schema(mock_model):
    from dataclasses import dataclass

    from openai_agents.codex import Agent

    @dataclass
    class Answer:
        value: int

    with chat_server(completion('{"response":{"value":5}}')) as (
        provider,
        requests,
        _headers,
        _paths,
    ):
        result = asyncio.run(
            Agent(model="test", subagents=False).run(
                "Return five.", output_type=Answer, provider=provider
            )
        )
        assert result.final_output == Answer(value=5)
        assert requests[0]["response_format"]["type"] == "json_schema"
        assert (
            requests[0]["response_format"]["json_schema"]["schema"]["$defs"]["Answer"][
                "properties"
            ]["value"]["type"]
            == "integer"
        )
        assert not mock_model.requests


def test_adapter_rejects_truncated_chat_stream():
    chunks = completion("Partial.")[:1]
    with chat_server(chunks) as (provider, _requests, _headers, _paths):

        async def run():
            return [event async for event in provider.adapter({"model": "test", "input": []})]

        with pytest.raises(Exception, match="finish_reason"):
            asyncio.run(run())


@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
def test_receiver_selects_chat_without_changing_sender(mock_model, stream):
    from openai_agents.codex import Agent

    with chat_server(completion("Specialist.")) as (provider, requests, _headers, _paths):
        target = Agent(
            name="Specialist",
            model="receiver",
            provider=provider,
            subagents=False,
            tool_mode="direct",
        )
        sender = Agent(model="sender", handoffs=[target], subagents=False, tool_mode="direct")
        mock_model.call("transfer_to_specialist", {})

        async def run():
            if stream:
                async with sender.stream("Transfer.") as events:
                    return await events.get_final_result()
            return await sender.run("Transfer.")

        result = asyncio.run(run())
        assert result.output_text == "Specialist."
        assert [r["model"] for r in mock_model.requests] == ["sender"]
        assert [r["model"] for r in requests] == ["receiver"]
        assert "synthetic-chat-key" not in result.state.to_json()
