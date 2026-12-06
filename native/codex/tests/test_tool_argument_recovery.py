from __future__ import annotations

import asyncio
import json
from typing import Annotated

import pytest
from pydantic import BaseModel, Field, ValidationError, field_validator

from openai_agents.codex import Agent, ToolError, function_tool


@pytest.mark.parametrize("code_mode", [False, True])
def test_invalid_model_arguments_allow_correction_without_running_invalid_tool(
    mock_model, workspace, code_mode
):
    executed = []

    @function_tool
    def record(value: Annotated[int, Field(ge=17, le=24)]) -> str:
        executed.append(value)
        return f"Recorded {value}."

    for value in (25, 19):
        if code_mode:
            mock_model.respond(
                {
                    "type": "custom_tool_call",
                    "name": "exec",
                    "call_id": f"exec_{value}",
                    # The script deliberately discards the nested result.
                    "input": f"await tools.record({{value: {value}}});",
                }
            )
        else:
            mock_model.call("record", {"value": value})
    mock_model.reply("Done.")
    result = asyncio.run(
        Agent(
            model="gpt-6-sol" if code_mode else "gpt-5.4",
            tools=[record],
            tool_mode="codex" if code_mode else "direct",
        ).run("Record a valid value.", workspace=workspace)
    )

    assert result.final_output == "Done."
    assert executed == [19]
    assert len(mock_model.requests) == 3
    history = json.dumps(mock_model.requests[1]["input"])
    assert "Invalid tool arguments" in history
    if code_mode:
        assert "<tool_validation>" in history
    else:
        assert "for record" in history
    assert "input_value" not in history


def test_nested_validation_reaches_first_request_after_compaction_once(mock_model):
    @function_tool
    def record(value: Annotated[int, Field(le=24)]) -> str:
        pytest.fail(f"Invalid arguments dispatched: {value}")

    # Force real native compaction before the continuation. Scripted usage
    # avoids a live request and the need for an oversized prompt.
    mock_model.events(
        {"type": "response.created", "response": {"id": "resp_first"}},
        {
            "type": "response.output_item.done",
            "output_index": 0,
            "item": {
                "id": "item_1",
                "type": "custom_tool_call",
                "name": "exec",
                "call_id": "bad",
                "input": "await tools.record({value:25});",
            },
        },
        {
            "type": "response.completed",
            "response": {
                "id": "resp_first",
                "usage": {"input_tokens": 990000, "output_tokens": 5, "total_tokens": 990005},
            },
        },
    )
    mock_model.respond({"type": "compaction", "encrypted_content": "summary"})
    mock_model.reply("Done.")
    mock_model.reply("Again.")

    async def run():
        async with Agent(model="gpt-6-sol", tools=[record], tool_mode="codex").session(
            environment=None
        ) as session:
            assert (await session.run("Record.")).final_output == "Done."
            assert (await session.run("Next.")).final_output == "Again."

    asyncio.run(run())
    _, compact, continuation, following = mock_model.requests
    assert any(item["type"] == "compaction_trigger" for item in compact["input"])
    for request in (continuation, following):
        assert json.dumps(request["input"]).count("<tool_validation>") == 1


def test_recovery_does_not_publish_custom_validator_error_text(mock_model):
    class SecretInput(BaseModel):
        value: int

        @field_validator("value")
        @classmethod
        def reject(cls, value):
            raise ValueError("private-validator-secret")

    # Define the callable without a deferred local annotation.
    def record(item):
        pytest.fail(f"Invalid arguments dispatched: {item}")

    record.__annotations__["item"] = SecretInput
    tool = function_tool(record)
    mock_model.call("record", {"item": {"value": 25}})
    mock_model.reply("Done.")
    asyncio.run(Agent(model="gpt-5.4", tools=[tool]).run("Record.", environment=None))
    history = json.dumps(mock_model.requests[1]["input"])
    assert "Invalid tool arguments" in history
    assert "private-validator-secret" not in history


@pytest.mark.parametrize(
    "policy",
    [
        pytest.param({"needs_approval": True}, id="approval"),
        pytest.param({"input_transform": lambda args: args}, id="input_transform"),
        pytest.param({"output_transform": lambda output: output}, id="output_transform"),
        pytest.param({"policy_timeout": 5}, id="policy_timeout"),
    ],
)
def test_policy_argument_validation_remains_terminal(mock_model, policy):
    @function_tool(**policy)
    def record(value: Annotated[int, Field(le=24)]) -> str:
        pytest.fail(f"Invalid arguments dispatched: {value}")

    mock_model.call("record", {"value": 25})
    agent = Agent(model="gpt-5.4", tools=[record], approval_handler=lambda request: True)
    with pytest.raises(ToolError):
        asyncio.run(agent.run("Record.", environment=None))
    assert len(mock_model.requests) == 1


def test_direct_handler_calls_and_handler_validation_errors_remain_strict(mock_model):
    class Payload(BaseModel):
        value: int

    @function_tool
    def record(value: int) -> str:
        Payload.model_validate({"value": f"invalid-handler-result-{value}"})
        return "unreachable"

    assert record.handler is not None
    with pytest.raises(ValidationError):
        asyncio.run(record.handler({"value": "invalid-input"}))
    mock_model.call("record", {"value": 19})
    with pytest.raises(ToolError) as error:
        asyncio.run(Agent(model="gpt-5.4", tools=[record]).run("Record.", environment=None))
    assert isinstance(error.value.__cause__, ValidationError)
