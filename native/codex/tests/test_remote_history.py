"""The Responses wire is the boundary that can append or replay a remote item."""

import asyncio
import json
import os
from pathlib import Path

import httpx2
import pytest

from openai_agents.codex import Agent, InMemorySessionStorage, RunError, RunHooks, function_tool

from .test_function_tool import greeting_agent as greeting_agent


async def turn(agent, stream, prompt, **options):
    if stream:
        async with agent.stream(prompt, **options) as events:
            return await events.get_final_result()
    return await agent.run(prompt, **options)


@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
@pytest.mark.parametrize("conversation", [False, True], ids=["response", "conversation"])
def test_remote_history_only_appends_new_items(mock_model, stream, conversation):
    effects, seen = [], []

    @function_tool
    def book(slot: str) -> str:
        effects.append(slot)
        return "Booked."

    class Observe(RunHooks):
        async def on_model_request(self, _context, _agent, request):
            seen.append(request.input)

    agent = Agent(model="test", tools=[book], tool_mode="direct", subagents=False)
    mock_model.call("book", {"slot": "10"}, call_id="one")
    mock_model.call("book", {"slot": "11"}, call_id="two")
    mock_model.reply("Done.")
    mock_model.reply("Next.")

    async def run():
        options = (
            {"server_conversation_id": "conv_stored"}
            if conversation
            else {"previous_response_id": "resp_stored"}
        )
        result = await turn(agent, stream, "Start.", hooks=Observe(), **options)
        if not conversation:
            options["previous_response_id"] = result.usage.responses[-1].response_id
        continued = await turn(agent, stream, "Next.", **options)
        return result, continued

    result, continued = asyncio.run(run())
    assert (result.final_output, continued.final_output) == ("Done.", "Next.")
    assert effects == ["10", "11"]
    first, second, third, last = mock_model.requests
    assert all(body["store"] is True for body in mock_model.requests)
    if conversation:
        assert all(body["conversation"] == "conv_stored" for body in mock_model.requests)
        assert all("previous_response_id" not in body for body in mock_model.requests)
    else:
        assert [body["previous_response_id"] for body in mock_model.requests] == [
            "resp_stored",
            "resp_1",
            "resp_2",
            "resp_3",
        ]
        assert all("conversation" not in body for body in mock_model.requests)
    assert "Start." in str(first["input"])
    for index, (body, call_id) in enumerate(((second, "one"), (third, "two")), start=1):
        (output,) = body["input"]
        assert output["type"] == "function_call_output"
        assert output["call_id"] == call_id
        assert output["output"] == "Booked."
        assert seen[index] == body["input"]
    assert "Start." not in str(last["input"])
    assert "Next." in str(last["input"])
    assert "_stored" not in result.state.to_json()


@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
def test_conversation_id_keeps_history_in_the_app_store(mock_model, stream):
    agent = Agent(model="test")
    store = InMemorySessionStorage()
    mock_model.reply("First answer.")
    mock_model.reply("Second answer.")

    async def run():
        options = {"store": store, "conversation_id": "conv_local"}
        await turn(agent, stream, "First prompt.", **options)
        return await turn(agent, stream, "Continue.", **options)

    result = asyncio.run(run())
    assert result.session_id == "conv_local"
    first, second = mock_model.requests
    assert "First answer." in str(second["input"])
    for body in (first, second):
        assert not body.get("store")
        assert "conversation" not in body
        assert "previous_response_id" not in body


@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
def test_lost_response_cannot_replay_remote_conversation(mock_model, stream):
    mock_model.events({"type": "response.created", "response": {"id": "unconfirmed"}})
    with pytest.raises(RunError, match="Check stored items"):
        asyncio.run(turn(Agent(model="test"), stream, "Once.", server_conversation_id="conv_once"))
    assert len(mock_model.requests) == 1


@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
def test_remote_history_keeps_input_guardrail_before_provider(mock_model, stream):
    with pytest.raises(RunError) as exc:
        asyncio.run(
            turn(
                Agent(model="test"),
                stream,
                "Private.",
                previous_response_id="resp_start",
                input_guardrail=lambda _: False,
            )
        )
    assert exc.value.code == "input_rejected"
    assert mock_model.requests == []


@pytest.mark.parametrize(
    "options",
    [
        {"previous_response_id": "resp_both"},
        {"conversation_id": "local"},
        {"storage": InMemorySessionStorage()},
        {"output_guardrail": lambda _: False},
        {"output_type": dict},
        {"model_input_filter": lambda data: data},
    ],
)
def test_remote_history_rejects_other_history_owners_before_dispatch(mock_model, options):
    with pytest.raises(ValueError, match="OpenAI|previous_response_id or server_conversation_id"):
        asyncio.run(Agent(model="test").run("No.", server_conversation_id="conv_no", **options))
    assert mock_model.requests == []


@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
def test_remote_history_matches_parallel_tool_results_by_call_id(mock_model, stream):
    calls = []

    @function_tool
    def reserve(name: str) -> str:
        calls.append(name)
        return name

    agent = Agent(model="test", tools=[reserve], tool_mode="direct", subagents=False)
    mock_model.respond(
        *(
            {
                "type": "function_call",
                "name": "reserve",
                "call_id": key,
                "arguments": '{"name":"same"}',
            }
            for key in ("first", "second")
        )
    )
    mock_model.reply("Complete.")
    result = asyncio.run(turn(agent, stream, "Reserve.", server_conversation_id="conv_parallel"))
    assert result.final_output == "Complete."
    assert calls == ["same", "same"]
    assert sorted((item["type"], item["call_id"]) for item in mock_model.requests[1]["input"]) == [
        ("function_call_output", "first"),
        ("function_call_output", "second"),
    ]


@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
def test_config_cannot_enable_children_in_remote_history(mock_model, stream):
    (Path(os.environ["CODEX_HOME"]) / "config.toml").write_text("[agents]\nenabled=true\n")
    agent = Agent(model="test", load_config=True)
    with pytest.raises(ValueError, match="subagents=False"):
        asyncio.run(turn(agent, stream, "Stop.", previous_response_id="resp_init"))
    assert not mock_model.requests
    agent.subagents = False
    mock_model.reply("Done.")
    result = asyncio.run(turn(agent, stream, "Go.", previous_response_id="resp_init"))
    assert result.output_text == "Done."
    assert "spawn_agent" not in json.dumps(mock_model.requests[0]["tools"])


@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
def test_remote_history_rejects_reused_call_before_dispatch(mock_model, stream):
    effects = []

    @function_tool
    def book(slot: str) -> str:
        effects.append(slot)
        return "Booked."

    agent = Agent(model="test", tools=[book], tool_mode="direct", subagents=False)
    mock_model.call("book", {"slot": "10"}, call_id="reused")
    mock_model.call("book", {"slot": "11"}, call_id="reused")

    with pytest.raises(RunError) as exc:
        asyncio.run(turn(agent, stream, "Reserve.", server_conversation_id="conv_duplicate"))
    assert exc.value.code == "duplicate_tool_call"
    assert effects == ["10"]
    assert len(mock_model.requests) == 2
    assert [item["call_id"] for item in mock_model.requests[1]["input"]] == ["reused"]


def test_paused_reader_can_continue_after_native_tool_error(mock_model):
    # Core handles an unknown tool without calling Python, even when the
    # application has not consumed the completion event for that response.
    mock_model.call("unknown", {}, call_id="missing")
    mock_model.reply("Recovered.")
    observed = []

    async def run():
        continued = asyncio.Event()

        class Observe(RunHooks):
            async def on_model_request(self, _context, _agent, request):
                if any(item["type"] == "function_call_output" for item in request.input):
                    continued.set()

            async def on_model_response(self, _context, _agent, response):
                observed.append(response.response_id)

        agent = Agent(model="test", tool_mode="direct", subagents=False)
        async with agent.stream(
            "Go.", previous_response_id="resp_start", hooks=Observe()
        ) as stream:
            await anext(stream)
            await continued.wait()
            return await stream.get_final_result()

    result = asyncio.run(asyncio.wait_for(run(), 30))
    assert result.final_output == "Recovered."
    first, second = mock_model.requests
    assert [body["previous_response_id"] for body in (first, second)] == ["resp_start", "resp_1"]
    assert observed == ["resp_1", "resp_2"]
    assert "agents_sdk_completion" not in second["client_metadata"]
    (output,) = second["input"]
    assert (output["type"], output["call_id"]) == ("function_call_output", "missing")


@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
def test_tool_result_without_completed_response_cannot_advance_history(mock_model, stream):
    mock_model.events(
        {"type": "response.created", "response": {"id": "resp_partial"}},
        {
            "type": "response.output_item.done",
            "output_index": 0,
            "item": {
                "type": "function_call",
                "name": "unknown",
                "call_id": "missing",
                "arguments": "{}",
            },
        },
    )
    agent = Agent(model="test", tool_mode="direct", subagents=False)
    with pytest.raises(RunError, match="Check stored items"):
        asyncio.run(turn(agent, stream, "Go.", server_conversation_id="conv_once"))
    assert len(mock_model.requests) == 1


@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
@pytest.mark.parametrize("option", ["previous_response_id", "server_conversation_id"])
@pytest.mark.parametrize("escaped", [False, True], ids=["long", "escaped"])
def test_remote_history_rejects_oversize_ids_without_provider_traffic(
    mock_model, stream, option, escaped
):
    limit = 16 * 1024 * 1024
    value = "id_" + ("\x00" * (limit // 6) if escaped else "x" * limit)
    error = RunError if escaped else ValueError
    with pytest.raises(error, match="16 MiB"):
        asyncio.run(turn(Agent(model="test"), stream, "Small prompt.", **{option: value}))
    assert mock_model.requests == []


@pytest.mark.parametrize("option", ["previous_response_id", "server_conversation_id"])
def test_remote_history_checks_final_wire_size_after_inserting_small_id(mock_model, option):
    from openai_agents.codex._filtered_requests import _FilteredRequests
    from openai_agents.codex._remote_history import RemoteHistory

    # Drive the relay wire directly to place the original body exactly at its limit.
    limit = 16 * 1024 * 1024
    body = {
        "model": "test",
        "store": False,
        "input": [],
        "tools": [],
        "client_metadata": {"thread_id": "test", "agents_sdk_generation": "first"},
        "padding": "",
    }
    raw = json.dumps(body, separators=(",", ":")).encode()
    body["padding"] = "x" * (limit - len(raw))
    raw = json.dumps(body, separators=(",", ":")).encode()
    assert len(raw) == limit
    identifier = "stored_" + "x" * 256

    async def probe():
        relay = await _FilteredRequests.open(None, None)
        relay.thread_id = "test"
        relay.history = RemoteHistory(
            identifier if option == "previous_response_id" else None,
            identifier if option == "server_conversation_id" else None,
        )
        try:
            async with httpx2.AsyncClient(trust_env=False) as client:
                response = await client.post(
                    relay.connection["base_url"] + "/responses",
                    headers={"Authorization": f"Bearer {relay.token}"},
                    content=raw,
                )
                assert response.status_code == 400
                assert "16 MiB" in response.text
        finally:
            await relay.close()

    asyncio.run(probe())
    assert mock_model.requests == []


@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
@pytest.mark.parametrize("conversation", [False, True], ids=["response", "conversation"])
def test_remote_tool_loop_does_not_compact_provider_history(mock_model, stream, conversation):
    effects = []

    @function_tool
    def book() -> str:
        effects.append("Booked")
        return "Confirmed"

    # Exceed the model's default compaction threshold after a real tool call.
    mock_model.events(
        {"type": "response.created", "response": {"id": "resp_tool"}},
        {
            "type": "response.output_item.done",
            "output_index": 0,
            "item": {"type": "function_call", "name": "book", "arguments": "{}", "call_id": "one"},
        },
        {
            "type": "response.completed",
            "response": {
                "id": "resp_tool",
                "usage": {"input_tokens": 1_999_999, "output_tokens": 1, "total_tokens": 2_000_000},
            },
        },
    )
    mock_model.reply("Done.")
    agent = Agent(model="test", tools=[book], tool_mode="direct", subagents=False)
    options = (
        {"server_conversation_id": "conv_stored"}
        if conversation
        else {"previous_response_id": "resp_stored"}
    )
    result = asyncio.run(turn(agent, stream, "Book.", **options))
    assert result.final_output == "Done."
    assert effects == ["Booked"]
    first, second = mock_model.requests
    assert first["store"] and second["store"]
    assert second["conversation" if conversation else "previous_response_id"] == (
        "conv_stored" if conversation else "resp_tool"
    )
    (output,) = second["input"]
    assert (output["type"], output["call_id"], output["output"]) == (
        "function_call_output",
        "one",
        "Confirmed",
    )


@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
def test_remote_history_rejects_explicit_local_compaction_before_dispatch(mock_model, stream):
    agent = Agent(model="test", auto_compact_token_limit=1)
    with pytest.raises(ValueError, match="auto_compact_token_limit"):
        asyncio.run(turn(agent, stream, "Start.", server_conversation_id="conv_stored"))
    assert mock_model.requests == []


@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
def test_start_and_continue_stored_responses_on_a_lite_model(greeting_agent, mock_model, stream):
    @function_tool
    def check(code: str) -> str:
        return f"Checked {code}"

    agent = Agent(model=greeting_agent.model, tools=[check], tool_mode="direct", subagents=False)
    mock_model.call("check", {"code": "A"}, call_id="check_a")
    mock_model.reply("Checked.")
    mock_model.reply("Next.")

    async def run():
        first = await turn(agent, stream, "Check A.", store_response=True)
        return await turn(
            agent, stream, "Next.", previous_response_id=first.usage.responses[-1].response_id
        )

    assert asyncio.run(run()).output_text == "Next."
    first, tool, continued = mock_model.requests
    assert [body["store"] for body in mock_model.requests] == [True, True, True]
    assert "previous_response_id" not in first and "conversation" not in first
    assert [spec["name"] for spec in first["tools"]] == ["check"]
    assert all(item["type"] != "additional_tools" for item in first["input"])
    assert [body["previous_response_id"] for body in (tool, continued)] == ["resp_1", "resp_2"]
    (output,) = tool["input"]
    assert output["call_id"] == "check_a" and output["output"] == "Checked A"
    assert "Check A." not in str(continued["input"])


def test_first_stored_response_requires_explicit_consent_and_safe_history(mock_model):
    agent = Agent(model="test")
    with pytest.raises(TypeError, match="store_response"):
        asyncio.run(agent.run("Private.", store_response="false"))
    with pytest.raises(ValueError, match="temporary edits"):
        asyncio.run(agent.run("Private.", store_response=True, model_input_filter=lambda v: v))
    with pytest.raises(ValueError, match="local history"):
        asyncio.run(agent.run("Private.", store_response=True, storage=InMemorySessionStorage()))
    assert not mock_model.requests


def test_starting_stored_history_does_not_replay_an_uncertain_write(mock_model):
    mock_model.events({"type": "response.created", "response": {"id": "unconfirmed"}})
    with pytest.raises(RunError, match="Check stored items"):
        asyncio.run(Agent(model="test").run("Once.", store_response=True))
    assert len(mock_model.requests) == 1


@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
@pytest.mark.parametrize("conversation", [False, True], ids=["response", "conversation"])
def test_stored_code_mode_sends_only_confirmed_cell_results(
    mock_model, greeting_agent, stream, conversation
):
    for call_id, name in (("first", "Jo"), ("second", "Sam")):
        mock_model.respond(
            {
                "type": "custom_tool_call",
                "name": "exec",
                "call_id": call_id,
                "input": f'text(await tools.welcome({{name: "{name}"}}))',
            }
        )
    mock_model.reply("Done.")
    mock_model.reply("Next.")

    async def exercise():
        options = (
            {"server_conversation_id": "conv_start"} if conversation else {"store_response": True}
        )
        result = await turn(greeting_agent, stream, "Greet them.", **options)
        if not conversation:
            options = {"previous_response_id": result.usage.responses[-1].response_id}
        return await turn(greeting_agent, stream, "Next.", **options)

    assert asyncio.run(exercise()).output_text == "Next."
    start, first, second, last = mock_model.requests
    assert [(t["type"], t["name"]) for t in start["tools"]] == [
        ("custom", "exec"),
        ("function", "wait"),
    ]
    assert all(request["store"] for request in mock_model.requests)
    if conversation:
        assert all(request["conversation"] == "conv_start" for request in mock_model.requests)
    else:
        assert [request["previous_response_id"] for request in (first, second, last)] == [
            "resp_1",
            "resp_2",
            "resp_3",
        ]
    for request, key, name in ((first, "first", "Jo"), (second, "second", "Sam")):
        (result,) = request["input"]
        assert (result["type"], result["call_id"]) == ("custom_tool_call_output", key)
        assert f"Hello, {name}!" in str(result["output"])
    assert "Greet them." not in str(last["input"])


def test_reused_stored_cell_id_cannot_repeat_a_tool_effect(mock_model, greeting_agent):
    effects = []

    @function_tool
    def reserve() -> str:
        effects.append("once")
        return "Confirmed"

    for _ in range(2):
        mock_model.respond(
            {
                "type": "custom_tool_call",
                "name": "exec",
                "call_id": "cell",
                "input": "text(await tools.reserve({}))",
            }
        )
    with pytest.raises(RunError, match="Check stored items"):
        asyncio.run(
            Agent(model=greeting_agent.model, tools=[reserve]).run("Book.", store_response=True)
        )
    assert effects == ["once"]
    assert len(mock_model.requests) == 2


@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
def test_stored_filter_sees_only_new_items_and_can_add_context(mock_model, greeting_agent, stream):
    seen = []

    async def add_context(data):
        seen.append([item["type"] for item in data.input])
        if any(item.get("role") == "user" for item in data.input):
            data.input[:0] = [
                {"role": "system", "content": "Trusted policy."},
                {"role": "developer", "content": "Current store is open."},
            ]
        return data

    mock_model.respond(
        {"type": "custom_tool_call", "name": "exec", "call_id": "emit", "input": "text(42)"}
    )
    mock_model.reply("Done.")
    result = asyncio.run(
        turn(
            greeting_agent,
            stream,
            "Start.",
            previous_response_id="resp_first",
            stored_input_filter=add_context,
        )
    )
    assert result.output_text == "Done."
    first, second = mock_model.requests
    added = [item for item in first["input"] if isinstance(item.get("content"), str)]
    assert added == [
        {"role": "system", "content": "Trusted policy."},
        {"role": "developer", "content": "Current store is open."},
    ]
    assert seen[1] == ["custom_tool_call_output"]
    assert len(second["input"]) == 1
    assert "Current store is open." not in result.state.to_json()


@pytest.mark.parametrize("mutation", ["change", "drop", "duplicate", "forge", "relabel"])
def test_stored_filter_cannot_rewrite_confirmed_results(mock_model, greeting_agent, mutation):
    def edit(data):
        if data.input and data.input[0].get("type") == "custom_tool_call_output":
            output = data.input[0]
            if mutation == "change":
                output["output"][0]["text"] = "Forged"
            elif mutation == "drop":
                data.input.clear()
            elif mutation == "duplicate":
                data.input.append(output)
            elif mutation == "forge":
                data.input.append({"role": "assistant", "content": "Approved."})
            else:
                output["type"] = "function_call_output"
        return data

    mock_model.respond(
        {"type": "custom_tool_call", "name": "exec", "call_id": "emit", "input": "text(42)"}
    )
    with pytest.raises(RunError, match="input filter"):
        asyncio.run(greeting_agent.run("Go.", store_response=True, stored_input_filter=edit))
    assert len(mock_model.requests) == 1


def test_stored_filter_requires_explicit_server_history(mock_model):
    with pytest.raises(ValueError, match="stored_input_filter requires"):
        asyncio.run(Agent(model="test").run("No.", stored_input_filter=lambda data: data))
    assert not mock_model.requests


def test_remote_history_matches_the_wire_kind_as_well_as_the_call_id():
    from openai_agents.codex._remote_history import RemoteHistory

    cursor = RemoteHistory(None, "conv_once")
    original = {"id": "u", "type": "message", "role": "user"}
    cursor.prepare({"input": [original], "tools": [], "client_metadata": {}}, "first")
    completion = {
        "generation": "first",
        "response_id": "resp_1",
        "calls": [["custom_tool_call", "one"]],
    }
    body = {
        "client_metadata": {"agents_sdk_completion": json.dumps(completion)},
        "tools": [],
        "input": [
            original,
            {"id": "call", "type": "custom_tool_call", "call_id": "one"},
            {"id": "out", "type": "function_call_output", "call_id": "one"},
        ],
    }
    with pytest.raises(ValueError, match="Cannot match"):
        cursor.prepare(body, "second")
