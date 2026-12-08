import asyncio
import json
import re
from dataclasses import replace

import pytest

from openai_agents.codex import (
    Agent,
    CallbackProvider,
    InMemorySessionStorage,
    Session,
    ToolCallOutputItem,
    function_tool,
)

from .test_callback_provider import response_events
from .test_function_tool import greeting_agent as greeting_agent

_PAYLOAD = "abcde " * 10_000


def _output_text(output):
    if isinstance(output, str):
        return output
    return "\n".join(item.get("text", "") for item in output)


@pytest.mark.parametrize(
    ("budget", "explicit", "complete"),
    [
        (None, None, False),
        (20_000, None, True),
        (20_000, 32, False),
        (20_000, 0, False),
        (0, None, False),
        (32, 20_000, True),
    ],
)
def test_exec_output_budget_reaches_the_model(
    greeting_agent, mock_model, budget, explicit, complete
):
    mock_model.respond(
        {
            "type": "custom_tool_call",
            "name": "exec",
            "call_id": "emit",
            "input": (
                "" if explicit is None else f'// @exec: {{"max_output_tokens": {explicit}}}\n'
            )
            + f"text({json.dumps(_PAYLOAD)})",
        }
    )
    mock_model.reply("Done.")
    asyncio.run(
        Agent(
            model=greeting_agent.model,
            code_mode_max_output_tokens=budget,
            tool_output_token_limit=20_000,
        ).run("Emit the output.")
    )
    output = next(
        item["output"]
        for item in mock_model.requests[-1]["input"]
        if item["type"] == "custom_tool_call_output" and item["call_id"] == "emit"
    )
    assert (_PAYLOAD in str(output)) is complete
    assert ("truncat" in str(output).lower()) is not complete


@pytest.mark.parametrize("explicit", [None, 20_000])
@pytest.mark.usefixtures("mock_model")
def test_wait_output_budget_reaches_the_model(greeting_agent, explicit):
    requests = []
    release = asyncio.Event()

    @function_tool
    async def pending() -> str:
        await release.wait()
        return "Ready."

    async def adapter(request):
        requests.append(request)
        if len(requests) == 1:
            item = {
                "type": "custom_tool_call",
                "name": "exec",
                "call_id": "start",
                "input": '// @exec: {"yield_time_ms": 1}\n'
                + f"await tools.pending({{}}); text({json.dumps(_PAYLOAD)})",
            }
        elif len(requests) == 2:
            output = next(
                item["output"]
                for item in request["input"]
                if item["type"] == "custom_tool_call_output" and item["call_id"] == "start"
            )
            match = re.search(r"Script running with cell ID ([^\s]+)", _output_text(output))
            assert match is not None
            arguments = {"cell_id": match[1]}
            if explicit is not None:
                arguments["max_tokens"] = explicit
            release.set()
            item = {
                "type": "function_call",
                "name": "wait",
                "call_id": "observe",
                "arguments": json.dumps(arguments),
            }
        else:
            item = None
        for event in response_events("Done.", item=item):
            yield event

    asyncio.run(
        Agent(
            model=greeting_agent.model,
            tools=[pending],
            code_mode_max_output_tokens=32,
            tool_output_token_limit=20_000,
        ).run("Emit the output after waiting.", provider=CallbackProvider(adapter=adapter))
    )
    output = next(
        item["output"]
        for item in requests[-1]["input"]
        if item["type"] == "function_call_output" and item["call_id"] == "observe"
    )
    assert (_PAYLOAD in str(output)) is (explicit is not None)


@pytest.mark.parametrize("field", ["code_mode_max_output_tokens", "tool_output_token_limit"])
def test_output_budgets_survive_reopen_and_current_agent_override(
    greeting_agent, mock_model, field
):
    storage = InMemorySessionStorage()
    mock_model.reply("Done.")
    for call_id in ("resumed", "overridden"):
        mock_model.respond(
            {
                "type": "custom_tool_call",
                "name": "exec",
                "call_id": call_id,
                "input": f"text({json.dumps(_PAYLOAD)})",
            }
        )
        mock_model.reply("Done.")

    async def run():
        agent = Agent(
            model=greeting_agent.model,
            code_mode_max_output_tokens=20_000,
            tool_output_token_limit=20_000,
        )
        setattr(agent, field, 32)
        first = await agent.run("Start.", storage=storage)
        async with Session.resume(first.session_id, storage=storage) as session:
            await session.run("Continue.")
        async with replace(agent, **{field: 20_000}).session(
            storage=storage, session_id=first.session_id
        ) as session:
            await session.run("Continue with a larger budget.")

    asyncio.run(run())
    outputs = {
        item["call_id"]: str(item["output"])
        for item in mock_model.requests[-1]["input"]
        if item["type"] == "custom_tool_call_output"
    }
    assert _PAYLOAD not in outputs["resumed"]
    assert _PAYLOAD in outputs["overridden"]


def test_cell_budget_does_not_raise_the_default_history_limit(greeting_agent, mock_model):
    mock_model.respond(
        {
            "type": "custom_tool_call",
            "name": "exec",
            "call_id": "emit",
            "input": f"text({json.dumps(_PAYLOAD)})",
        }
    )
    mock_model.reply("Done.")
    result = asyncio.run(
        Agent(model=greeting_agent.model, code_mode_max_output_tokens=20_000).run(
            "Emit the output."
        )
    )
    emitted = next(
        item.output
        for item in result.items
        if isinstance(item, ToolCallOutputItem) and item.call_id == "emit"
    )
    retained = next(
        item["output"]
        for item in mock_model.requests[-1]["input"]
        if item["type"] == "custom_tool_call_output" and item["call_id"] == "emit"
    )
    assert _PAYLOAD in str(emitted)
    assert _PAYLOAD not in str(retained)
    assert "tokens truncated" in str(retained)


@pytest.mark.parametrize("budget", [32, 20_000])
def test_history_budget_applies_to_direct_function_results(mock_model, budget):
    @function_tool
    def read_report() -> str:
        return _PAYLOAD

    mock_model.call("read_report", {}, call_id="read")
    mock_model.reply("Done.")
    asyncio.run(
        Agent(
            model="test",
            tools=[read_report],
            tool_mode="direct",
            tool_output_token_limit=budget,
        ).run("Read the report.")
    )
    retained = next(
        item["output"]
        for item in mock_model.requests[-1]["input"]
        if item["type"] == "function_call_output" and item["call_id"] == "read"
    )
    assert (_PAYLOAD in str(retained)) is (budget == 20_000)


def test_cell_output_budget_settings_roundtrip_and_older_default():
    from openai_agents.codex._settings import SessionSettings, settings_for
    from openai_agents.codex.engine import _prepare_session

    saved = settings_for(
        Agent(model="test", code_mode_max_output_tokens=32, tool_output_token_limit=20_000),
        None,
    )
    restored = SessionSettings.read(saved).bind(None)
    assert _prepare_session(restored, None, None)[0]["code_mode_max_output_tokens"] == 32
    assert _prepare_session(restored, None, None)[0]["tool_output_token_limit"] == 20_000
    saved["agent"].pop("code_mode_max_output_tokens")
    saved["agent"].pop("tool_output_token_limit")
    older = SessionSettings.read(saved).bind(None)
    assert _prepare_session(older, None, None)[0]["code_mode_max_output_tokens"] is None
    assert _prepare_session(older, None, None)[0]["tool_output_token_limit"] is None


@pytest.mark.parametrize("budget", [-1, True, 2**53])
def test_invalid_cell_output_budget_fails_before_model_request(mock_model, budget):
    with pytest.raises(ValueError, match="code_mode_max_output_tokens"):
        asyncio.run(Agent(model="test", code_mode_max_output_tokens=budget).run("Hi."))
    assert not mock_model.requests


@pytest.mark.parametrize("budget", [-1, True, 2**63])
def test_invalid_history_budget_fails_before_model_request(mock_model, budget):
    with pytest.raises(ValueError, match="tool_output_token_limit"):
        asyncio.run(Agent(model="test", tool_output_token_limit=budget).run("Hi."))
    assert not mock_model.requests
