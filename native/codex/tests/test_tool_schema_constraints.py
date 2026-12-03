import asyncio
from copy import deepcopy
from typing import Annotated

import pytest
from pydantic import Field, ValidationError

from openai_agents.codex import Agent, function_tool


@function_tool
def locate(
    value: Annotated[int, Field(ge=17, le=24, description="Bed number.")],
    point: tuple[int, int],
    label: Annotated[str, Field(min_length=3, max_length=5, pattern="^A")],
    pair: tuple[int, str] = (0, ""),
) -> str:
    return f"{label} at {point}, bed {value} {pair}"


def test_native_tool_keeps_small_range_and_tuple_element_type(mock_model):
    original = deepcopy(locate.parameters)
    valid = {"value": 19, "point": [1, 2], "label": "ABC"}
    mock_model.call("locate", valid)
    mock_model.reply("Found.")
    asyncio.run(Agent(model="gpt-5.4", tools=[locate]).run("Locate.", environment=None))
    first, second = mock_model.requests
    tool = next(t for t in first["tools"] if t.get("name") == "locate")
    params = tool["parameters"]["properties"]
    assert params["value"]["enum"] == list(range(17, 25))
    assert params["value"]["description"] == "Bed number."
    assert params["point"]["items"]["type"] == "integer"
    assert params["point"]["minItems"] == 2
    assert params["pair"]["items"]["anyOf"] == [{"type": "integer"}, {"type": "string"}]
    assert "description" not in params["point"]
    assert "description" not in params["label"]
    assert any(i.get("output") == "ABC at (1, 2), bed 19 (0, '')" for i in second["input"])
    assert locate.parameters == original
    for invalid in ({"value": 25}, {"point": [1, 2, 3]}, {"label": "BBB"}, {"pair": ["x", 2]}):
        with pytest.raises(ValidationError):
            asyncio.run(locate.handler({**valid, **invalid}))


def test_code_mode_advertises_numeric_literals_and_numeric_tuple(mock_model):
    mock_model.reply("Done.")
    asyncio.run(Agent(model="gpt-6-sol", tools=[locate]).run("Locate.", environment=None))
    (request,) = mock_model.requests
    catalog = next(
        tool["description"]
        for item in request["input"]
        if item["type"] == "additional_tools"
        for ns in item["tools"]
        if ns.get("name") == "functions"
        for tool in ns["tools"]
        if tool.get("name") == "exec"
    )
    assert "value: 17 | 18 | 19 | 20 | 21 | 22 | 23 | 24" in catalog
    assert "point: Array<number>" in catalog
    assert "pair?: Array<number | string>" in catalog


def test_only_small_contiguous_integer_ranges_become_enums(mock_model):
    @function_tool
    def choose(
        values: list[Annotated[int, Field(gt=-8, lt=9)]],
        large: Annotated[int, Field(ge=0, le=16)],
        sparse: Annotated[int, Field(ge=1, le=8, multiple_of=2)],
        open_end: Annotated[int, Field(ge=17)],
        decimal: Annotated[float, Field(ge=1, le=3)],
        unsafe: Annotated[int, Field(ge=2**53, le=2**53 + 1)],
    ) -> None:
        pass

    mock_model.reply("Done.")
    asyncio.run(Agent(model="gpt-5.4", tools=[choose]).run("Choose.", environment=None))
    (request,) = mock_model.requests
    tool = next(t for t in request["tools"] if t.get("name") == "choose")
    params = tool["parameters"]["properties"]
    assert params["values"]["items"]["enum"] == list(range(-7, 9))
    assert all(
        "enum" not in params[k] for k in ("large", "sparse", "open_end", "decimal", "unsafe")
    )
