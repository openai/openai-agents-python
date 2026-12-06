import asyncio
import json
from dataclasses import replace

import pytest

from openai_agents.codex import Agent, RunError, RunResult, SQLiteSessionStorage, function_tool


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
        async with agent.session(storage=storage, call_model_input_filter=correct) as session:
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
    def fail(_data):
        raise ValueError("private app state")

    with pytest.raises(RunError, match="model input filter") as err:
        asyncio.run(Agent(model="gpt-5.4").run("Hello", call_model_input_filter=fail))
    assert "private app state" not in str(err.value)
    assert not mock_model.requests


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

        async with Agent(model="test").session(call_model_input_filter=edit) as session:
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
            first = await agent.run(
                "Original item.", provider=provider, call_model_input_filter=rewrite
            )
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
    import httpx2

    from openai_agents.codex.model_input import _FilteredRequests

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


def test_filter_can_stop_its_own_turn_without_dispatch(mock_model):
    async def run():
        async def stop(data):
            await session.interrupt()
            return data

        async with Agent(model="test").session(call_model_input_filter=stop) as session:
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
    asyncio.run(asyncio.wait_for(agent.run("Delegate.", call_model_input_filter=edit), 30))
    assert len(child.requests) == 1
    assert "Root update." not in str(child.requests)
    assert sum("Root update." in str(request) for request in mock_model.requests) == 2
