import asyncio
import json
from dataclasses import asdict, replace

import pytest
from pydantic import BaseModel, field_validator

from openai_agents.codex import (
    Agent,
    RunError,
    RunHooks,
    Session,
    SQLiteSessionStorage,
    function_tool,
)


class Forecast(BaseModel):
    probability: float

    @field_validator("probability")
    @classmethod
    def valid_probability(cls, value: float) -> float:
        # This application rule does not appear in the model's JSON Schema.
        if not 0 <= value <= 1:
            raise ValueError(f"Bad forecast: {value}")
        return value


async def turn(owner, streaming, prompt, events, **options):
    if not streaming:
        return await owner.run(prompt, **options)
    async with owner.stream(prompt, **options) as stream:
        async for event in stream:
            events.append(asdict(event))
        return await stream.get_final_result()


def answer_format(request):
    return request.get("text", {}).get("format")


@pytest.mark.parametrize("streaming", [False, True], ids=["run", "stream"])
def test_default_and_turn_override(mock_model, streaming, tmp_path):
    text = '{ "probability": 0.6 }'
    schema = {"type": "object", "properties": {"city": {"type": "string"}}}
    for reply in [text, '{"city":"Lima"}', "Plain", text, "Plain again"]:
        mock_model.reply(reply)

    async def run():
        db = SQLiteSessionStorage(tmp_path / "sessions.db")
        agent = Agent(model="test", output_type=Forecast)
        async with agent.session(storage=db, environment=None) as session:
            first = await turn(session, streaming, "Forecast", [])
            assert isinstance(first.final_output, Forecast)
            assert first.final_output.probability == 0.6
            assert first.output_text == text
            city = await turn(session, streaming, "Where?", [], output_type=schema)
            assert city.final_output == {"city": "Lima"}
            assert "required" not in schema
            plain = await turn(session, streaming, "Spell it", [], output_type=str)
            assert plain.final_output == plain.output_text == "Plain"
        with pytest.raises(RunError, match="output_type"):
            async with Session.resume(first.session_id, storage=db):
                pytest.fail("Lost default output type")
        resumed = await turn(
            agent,
            streaming,
            "Forecast again",
            [],
            storage=db,
            session_id=first.session_id,
            environment=None,
        )
        assert resumed.final_output == first.final_output
        plain = await turn(Agent(model="test"), streaming, "Text", [], environment=None)
        assert plain.final_output == "Plain again"

    asyncio.run(run())
    first, override, plain, resumed, last = map(answer_format, mock_model.requests)
    assert first == resumed and first["strict"] is True and first["type"] == "json_schema"
    assert first["schema"]["required"] == ["probability"]
    assert first["schema"]["additionalProperties"] is False
    assert override["strict"] is True and override["schema"]["required"] == ["city"]
    assert plain is last is None


@pytest.mark.parametrize("streaming", [False, True], ids=["run", "stream"])
def test_invalid_answer_is_private_and_resume_keeps_tool_receipt(mock_model, streaming, tmp_path):
    writes, checked, observed, events = [], [], [], []

    @function_tool
    def record() -> str:
        writes.append(1)
        return "forecast saved"

    class Watch(RunHooks):
        async def on_model_request(self, _context, _agent, request):
            observed.append(asdict(request))

        async def on_model_response(self, _context, _agent, response):
            observed.append(asdict(response))

        async def on_final_output(self, _context, _agent, output):
            observed.append(output)

    def accept(text):
        checked.append(text)
        return True

    invalid = '{"probability":1.4}'
    accepted = '{"probability":0.6}'
    mock_model.call("record", {}, call_id="written")
    message = {"type": "message", "id": "answer", "role": "assistant", "content": []}
    mock_model.events(
        {"type": "response.created", "response": {"id": "bad"}},
        {"type": "response.output_item.added", "output_index": 0, "item": message},
        {"type": "response.output_text.delta", "item_id": "answer", "delta": invalid},
        {
            "type": "response.output_item.done",
            "output_index": 0,
            "item": {**message, "content": [{"type": "output_text", "text": invalid}]},
        },
        {"type": "response.completed", "response": {"id": "bad"}},
    )
    mock_model.reply(accepted)
    mock_model.reply("Text")

    async def run():
        agent = Agent(model="test", tools=[record], tool_mode="direct")
        db = SQLiteSessionStorage(tmp_path / "history.db")
        options = {"environment": None, "storage": db, "hooks": Watch()}
        with pytest.raises(RunError) as err:
            await turn(
                agent, streaming, "Save and forecast", events, output_type=Forecast, **options
            )
        failure = err.value
        assert failure.code == "output_rejected" and failure.__context__ is None
        assert failure.state is not None
        assert not checked and not observed
        assert "forecast saved" in failure.state.to_json()
        assert "probability" not in str([events, failure, failure.new_items, failure.state])
        options["session_id"] = failure.state.session_id
        options["output_guardrail"] = accept
        result = await turn(agent, streaming, "Correct it", events, output_type=Forecast, **options)
        assert result.final_output == Forecast(probability=0.6)
        assert observed[-1] == accepted and checked == [accepted]
        assert writes == [1]
        assert invalid not in str([events, observed, result.state, mock_model.requests])
        plain = await turn(agent, streaming, "Reply in text", events, **options)
        assert plain.output_text == plain.final_output == "Text"

    asyncio.run(run())
    assert all(answer_format(r)["strict"] is True for r in mock_model.requests[:3])
    assert "forecast saved" in json.dumps(mock_model.requests[2])
    assert answer_format(mock_model.requests[3]) is None


def test_guardrails_are_independent_of_the_default_type(mock_model):
    mock_model.reply('{"probability":0.5}')

    async def run():
        agent = Agent(model="test", output_type=Forecast)
        with pytest.raises(RunError) as error:
            await agent.run(
                "Forecast", input_guardrail=lambda _: True, output_guardrail=lambda _: False
            )
        assert error.value.code == "output_rejected"
        state = error.value.state
        assert state is not None
        assert "probability" not in state.to_json()
        with pytest.raises(RunError, match="input_guardrail"):
            await agent.run("Again", state=state, output_guardrail=lambda _: True)
        with pytest.raises(RunError, match="output_guardrail"):
            await agent.run("Again", state=state, input_guardrail=lambda _: True)
        with pytest.raises(RunError, match="output_type"):
            await replace(agent, output_type=None).run(
                "Again",
                state=state,
                input_guardrail=lambda _: True,
                output_guardrail=lambda _: True,
            )

    asyncio.run(run())
    assert len(mock_model.requests) == 1


@pytest.mark.parametrize("streaming", [False, True], ids=["run", "stream"])
def test_handoffs_fail_before_dispatch_and_agent_tools_return_text(mock_model, streaming):
    specialist = Agent(name="forecast", model="test", output_type=Forecast)
    plain = Agent(name="plain", model="test")
    answer = '{ "probability": 0.6 }'

    async def run():
        for owner, target in [(specialist, plain), (plain, specialist)]:
            agent = replace(owner, handoffs=[target])
            with pytest.raises(ValueError, match="as_tool"):
                await turn(agent, streaming, "Forecast", [], environment=None)
        assert not mock_model.requests
        tool = specialist.as_tool("forecast", "Get a forecast", environment=None)
        mock_model.call("forecast", {"input": "Tomorrow?"}, call_id="specialist")
        mock_model.reply(answer)
        mock_model.reply("Likely")
        result = await turn(
            replace(plain, tools=[tool], tool_mode="direct"),
            streaming,
            "Ask the specialist",
            [],
            environment=None,
        )
        assert result.final_output == "Likely"

    asyncio.run(run())
    assert answer_format(mock_model.requests[1])["strict"] is True
    assert answer in str(mock_model.requests[2]["input"])


def test_strict_schema_rejects_extra_fields_and_scalar_types_unwrap(mock_model):
    mock_model.reply('{"count":3,"unexpectedFieldMarker":true}')
    mock_model.reply('{"response":8}')

    async def run():
        agent = Agent(model="test")
        schema = {"type": "object", "properties": {"count": {"type": "integer"}}}
        with pytest.raises(ValueError, match="object root"):
            await agent.run("Count", output_type={"type": "array"})
        with pytest.raises(RunError) as rejected:
            await agent.run("Count", output_type=schema)
        assert rejected.value.code == "output_rejected"
        assert rejected.value.state is not None
        assert "unexpectedFieldMarker" not in rejected.value.state.to_json()
        result = await agent.run("Count", output_type=int)
        assert result.final_output == 8
        assert result.output_text == '{"response":8}'

    asyncio.run(run())
    assert len(mock_model.requests) == 2
