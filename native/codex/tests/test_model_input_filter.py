import asyncio
import json
from dataclasses import replace

import httpx2
import pytest

from openai_agents.codex import (
    Agent,
    RunError,
    RunHooks,
    RunResult,
    SQLiteSessionStorage,
    function_tool,
)


def test_filter_is_available_on_each_run_entry_point(mock_model):
    from typing import get_args, get_type_hints

    from openai_agents.codex import InMemorySessionStorage, ModelInput, ModelInputFilter, Session

    def append_note(request: ModelInput) -> ModelInput:
        return replace(request, input=[*request.input, {"role": "user", "content": "Note."}])

    for entry_point in (Agent.run, Agent.stream, Agent.session, Session.resume):
        assert ModelInputFilter in get_args(get_type_hints(entry_point)["model_input_filter"])

    async def run():
        storage = InMemorySessionStorage()
        agent = Agent(model="test")
        mock_model.reply("First.")
        key = None
        async for result in agent.stream("Start", storage=storage, model_input_filter=append_note):
            if isinstance(result, RunResult):
                key = result.session_id
        assert key
        async with Session.resume(key, storage=storage, model_input_filter=append_note) as session:
            mock_model.reply("Second.")
            last = await session.run("Continue")
            assert "Note." not in last.state.to_json()

    asyncio.run(run())
    assert [json.dumps(req["input"]).count("Note.") for req in mock_model.requests] == [1, 1]


@pytest.mark.parametrize("model", ["gpt-5.4", "gpt-6.2-sol"])
def test_one_request_correction_stays_out_of_sqlite_and_later_requests(mock_model, tmp_path, model):
    correction = "Use metric units for this request only."
    calls = []

    @function_tool
    def read_sensor() -> str:
        return "24"

    async def correct(data):
        calls.append(data.instructions)
        if len(calls) == 2:
            return replace(
                data,
                instructions="Temporary instructions.",
                input=[*data.input, {"role": "user", "content": correction}],
            )
        return data

    for n in range(2):
        if model == "gpt-6.2-sol":
            mock_model.respond(
                {
                    "type": "custom_tool_call",
                    "name": "exec",
                    "call_id": f"exec_{n}",
                    "input": "text(await tools.read_sensor({}));",
                }
            )
        else:
            mock_model.call("read_sensor", {})
    mock_model.reply("Done.")
    agent = Agent(model=model, instructions="Original instructions.", tools=[read_sensor])
    storage = SQLiteSessionStorage(tmp_path / "conversation.db")

    async def run():
        async with agent.session(storage=storage, model_input_filter=correct) as session:
            events = [event async for event in session.stream("Check two readings.")]
            result = events[-1]
            assert isinstance(result, RunResult)
            assert result.output_text == "Done."
            assert len(result.usage.responses) == 3
            key = session.id
        async with storage.lock(key) as record:
            assert record.state is not None
            assert correction not in record.state.to_json()
            assert "Temporary instructions." not in record.state.to_json()

    asyncio.run(run())
    assert calls == ["Original instructions."] * 3
    for index, request in enumerate(mock_model.requests):
        payload = json.dumps(request)
        assert (correction in payload) == (index == 1)
        assert ("Temporary instructions." in payload) == (index == 1)
        assert ("Original instructions." in payload) == (index != 1)
        assert "Check two readings." in payload


def test_filter_failure_sends_no_request_and_keeps_details_private(mock_model):
    attempts = 0

    def fail(_data):
        nonlocal attempts
        attempts += 1
        raise httpx2.ConnectError("private app state")

    with pytest.raises(RunError, match="model input filter") as err:
        asyncio.run(Agent(model="gpt-5.4").run("Hello", model_input_filter=fail))
    assert "private app state" not in str(err.value)
    assert attempts == 1
    assert not mock_model.requests


def test_filtered_run_recovers_from_a_provider_disconnect(tmp_path, monkeypatch):
    from openai_agents.codex import testing

    attempts, completed = [], []

    class Watch(RunHooks):
        async def on_model_request(self, _context, _agent, request):
            attempts.append(request.request_id)

        async def on_model_response(self, _context, _agent, response):
            completed.append(response.request_id)

    # A scripted response cannot close the provider connection before sending headers.
    scripted_handler = testing._handler

    def handler(model):
        base_handler = scripted_handler(model)

        class DisconnectOnce(base_handler):
            def do_POST(self):
                model.requests.append(
                    json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                )
                self.close_connection = True
                self.server.RequestHandlerClass = base_handler

        return DisconnectOnce

    monkeypatch.setattr(testing, "_handler", handler)
    with testing.mock_responses(tmp_path) as model:
        model.reply("Recovered.")
        result = asyncio.run(
            Agent(model="test").run("Hello", model_input_filter=lambda d: d, hooks=Watch())
        )
        assert result.final_output == "Recovered."
        assert len(model.requests) == len(set(attempts)) == 2
        assert completed == attempts[1:]


def test_interrupted_filter_finishes_cleanup_before_session_continues(mock_model):
    async def run():
        started, cleaned = asyncio.Event(), asyncio.Event()

        async def edit(data):
            if not started.is_set():
                started.set()
                try:
                    await asyncio.Future()
                finally:
                    await asyncio.sleep(0.05)
                    cleaned.set()
            return data

        async with Agent(model="test").session(model_input_filter=edit) as session:
            first = asyncio.create_task(session.run("Wait."))
            await started.wait()
            await session.interrupt()
            with pytest.raises(RunError):
                await first
            assert cleaned.is_set()
            assert not mock_model.requests
            mock_model.reply("Continued.")
            assert (await session.run("Continue.")).output_text == "Continued."

    asyncio.run(asyncio.wait_for(run(), 15))


def test_filter_uses_only_the_live_provider_and_cannot_rewrite_history(mock_model, monkeypatch):
    from .test_model_provider import provider_server

    def rewrite(data):
        data.instructions = None
        data.input[:] = [{"role": "user", "content": "Replacement."}]
        return data

    monkeypatch.setenv("OPENAI_PROJECT", "ambient-project")
    agent = Agent(model="test", instructions="Original prompt.")
    with provider_server("synthetic-key") as (provider, model, headers):
        model.reply("First.")
        model.reply("Second.")

        async def run():
            first = await agent.run("Original item.", provider=provider, model_input_filter=rewrite)
            saved = first.state.to_json()
            assert "Original item." in saved
            assert "Replacement." not in saved
            assert "synthetic-key" not in saved
            assert provider.base_url not in saved
            await agent.run("Continue.", state=first.state, provider=provider)

        asyncio.run(run())
        assert headers == [("Bearer synthetic-key", None, None)] * 2
        assert model.requests[0]["input"] == [{"role": "user", "content": "Replacement."}]
        assert "instructions" not in model.requests[0]
        assert "Original item." in str(model.requests[1]["input"])
        assert "Replacement." not in str(model.requests[1])
    assert not mock_model.requests


def test_private_endpoint_rejects_wrong_keys_and_paths(mock_model):
    from openai_agents.codex._filtered_requests import _FilteredRequests

    async def probe():
        relay = await _FilteredRequests.open(lambda data: data, None)
        try:
            url = relay.connection["base_url"]
            async with httpx2.AsyncClient(trust_env=False) as client:
                for path, key in [
                    ("/responses", "wrong"),
                    ("/responses?endpoint=other", relay.token),
                    ("/models", relay.token),
                ]:
                    response = await client.post(
                        url + path, headers={"Authorization": f"Bearer {key}"}, json={}
                    )
                    assert response.status_code == 403
        finally:
            await relay.close()

    asyncio.run(probe())
    assert not mock_model.requests


def test_private_endpoint_accepts_the_limit_and_rejects_larger_requests_from_headers(mock_model):
    from openai_agents.codex._filtered_requests import _FilteredRequests

    limit = 16 * 1024 * 1024
    calls = []

    def observe(data):
        calls.append(data)
        return data

    async def probe():
        relay = await _FilteredRequests.open(observe, None)
        relay.thread_id = "test"
        try:
            mock_model.reply("OK")
            body = b'{"client_metadata":{"thread_id":"test"},"input":[],"store":false}'
            async with httpx2.AsyncClient(trust_env=False) as client:
                accepted = await client.post(
                    relay.connection["base_url"] + "/responses",
                    headers={"Authorization": f"Bearer {relay.token}"},
                    content=body.ljust(limit),
                )
                assert accepted.status_code == 200

            port = relay.server.sockets[0].getsockname()[1]
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            try:
                # Send only headers to prove the relay rejects the size before buffering the body.
                writer.write(
                    b"POST /v1/responses HTTP/1.1\r\nHost: localhost\r\n"
                    + f"Authorization: Bearer {relay.token}\r\n".encode()
                    + f"Content-Length: {limit + 1}\r\n\r\n".encode()
                )
                response = await asyncio.wait_for(reader.read(), timeout=5)
                assert response.startswith(b"HTTP/1.1 413 ")
                assert b"16 MiB" in response
            finally:
                writer.close()
                await writer.wait_closed()
        finally:
            await relay.close()

    asyncio.run(probe())
    assert len(mock_model.requests) == len(calls) == 1


def test_filter_can_stop_its_own_turn_without_dispatch(mock_model):
    async def run():
        async def stop(data):
            await session.interrupt()
            return data

        async with Agent(model="test").session(model_input_filter=stop) as session:
            with pytest.raises(RunError) as err:
                await session.run("Stop.")
            assert err.value.code == "turn_aborted"

    asyncio.run(asyncio.wait_for(run(), 15))
    assert not mock_model.requests


def test_native_child_does_not_consume_a_main_agent_correction(mock_model):
    from .test_subagents import collaborate

    child = mock_model.subagent()
    collaborate(
        mock_model, "spawn_agent", {"message": "Read.", "task_name": "reader", "fork_turns": "none"}
    )
    child.reply("Read.")
    mock_model.reply("Done.")

    def edit(data):
        data.input.append({"role": "user", "content": "Root update."})
        return data

    agent = Agent(model="gpt-5.4", subagents=True)
    asyncio.run(asyncio.wait_for(agent.run("Delegate.", model_input_filter=edit), 30))
    assert len(child.requests) == 1
    assert "Root update." not in str(child.requests)
    assert sum("Root update." in str(request) for request in mock_model.requests) == 2
