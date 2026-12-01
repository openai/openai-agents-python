from __future__ import annotations

import asyncio
import json
import sys

import pytest
from pydantic import BaseModel

from agents.models._codex_session.agent import Agent
from agents.models._codex_session.items import ToolCallOutputItem
from agents.models._codex_session.tool import function_tool, tool
from tests.fixtures.codex_session._model import CODE_MODEL, DIRECT_MODEL


def test_missing_docstring_parser_explains_install(monkeypatch):
    monkeypatch.setitem(sys.modules, "docstring_parser", None)

    def greet(name: str) -> str:
        return f"Hello, {name}!"

    with pytest.raises(ModuleNotFoundError) as exc:
        function_tool(greet)
    assert exc.value.name == "docstring_parser"
    assert 'uv pip install "docstring-parser>=0.16"' in str(exc.value)


class LineItem(BaseModel):
    price: int
    quantity: int


def test_model_sees_the_signature_and_receives_the_result(mock_model, workspace):
    @tool
    def quote(items: list[LineItem], /, *, shipping: int = 5) -> dict[str, int]:
        """Calculate the total price.

        Args:
            items: Products in the cart.
        """
        return {"total": sum(item.price * item.quantity for item in items) + shipping}

    mock_model.call("quote", {"items": [{"price": 10, "quantity": 2}]})
    mock_model.reply("It costs 25.")
    agent = Agent(model=DIRECT_MODEL, tools=[quote])
    asyncio.run(agent.run("Price my cart.", workspace=workspace))

    first, second = mock_model.requests
    spec = next(t for t in first["tools"] if t.get("name") == "quote")
    assert spec["description"] == "Calculate the total price."
    params = spec["parameters"]
    assert params["required"] == ["items"]
    assert params["properties"]["items"]["type"] == "array"
    assert params["properties"]["items"]["description"] == "Products in the cart."
    assert params["properties"]["shipping"]["type"] == "integer"
    output = next(i["output"] for i in second["input"] if i["type"] == "function_call_output")
    assert json.loads(output) == {"total": 25}


def test_code_mode_can_call_an_async_tool_by_its_public_name(mock_model, workspace):
    @function_tool(name_override="welcome")
    async def greet(name: str) -> str:
        return f"Hello, {name}!"

    mock_model.respond(
        {
            "type": "custom_tool_call",
            "name": "exec",
            "call_id": "call_welcome",
            "input": 'text(await tools.welcome({name: "Jo"}))',
        }
    )
    mock_model.reply("Done.")
    agent = Agent(model=CODE_MODEL, tools=[greet])
    result = asyncio.run(agent.run("Welcome Jo.", workspace=workspace))
    assert any(
        isinstance(item, ToolCallOutputItem) and item.output == "Hello, Jo!"
        for item in result.new_items
    )
