import asyncio
from copy import deepcopy
from typing import Annotated, Literal

import pytest
from pydantic import Field, ValidationError, create_model

from openai_agents.codex import Agent, function_tool


@function_tool
def locate(
    value: Annotated[int, Field(ge=17, le=24, description="Bed number from 17 through 24.")],
    point: tuple[int, int],
    label: Annotated[str, Field(min_length=3, max_length=5, pattern="^A")],
    pair: tuple[int, str] = (0, ""),
) -> str:
    return f"{label} at {point}, bed {value} {pair}"


def test_native_tool_only_adds_numeric_tuple_items(mock_model):
    original = deepcopy(locate.parameters)
    valid = {"value": 19, "point": [1, 2], "label": "ABC"}
    mock_model.call("locate", valid)
    mock_model.reply("Found.")
    asyncio.run(Agent(model="gpt-5.4", tools=[locate]).run("Locate.", environment=None))
    first, second = mock_model.requests
    tool = next(t for t in first["tools"] if t.get("name") == "locate")
    params = tool["parameters"]["properties"]
    assert "enum" not in params["value"]
    assert params["value"]["description"] == "Bed number from 17 through 24."
    assert params["point"]["items"]["type"] == "integer"
    assert params["point"]["minItems"] == 2
    assert "anyOf" not in params["pair"]["items"]
    assert "description" not in params["point"]
    assert "description" not in params["label"]
    assert any(i.get("output") == "ABC at (1, 2), bed 19 (0, '')" for i in second["input"])
    assert locate.parameters == original
    for invalid in ({"value": 25}, {"point": [1, 2, 3]}, {"label": "BBB"}, {"pair": ["x", 2]}):
        with pytest.raises(ValidationError):
            asyncio.run(locate.handler({**valid, **invalid}))


def _code_mode_catalog(mock_model, tool):
    mock_model.reply("Done.")
    asyncio.run(
        Agent(model="gpt-6-sol", tools=[tool], tool_mode="codex").run("Choose.", environment=None)
    )
    (request,) = mock_model.requests
    return next(
        tool["description"]
        for item in request["input"]
        if item["type"] == "additional_tools"
        for ns in item["tools"]
        if ns.get("name") == "functions"
        for tool in ns["tools"]
        if tool.get("name") == "exec"
    )


def test_code_mode_advertises_numeric_tuple(mock_model):
    catalog = _code_mode_catalog(mock_model, locate)
    assert "Bed number from 17 through 24." in catalog
    assert "value: number" in catalog
    assert "point: Array<number>" in catalog


def _sent_parameters(mock_model, tool):
    mock_model.reply("Done.")
    asyncio.run(Agent(model="gpt-5.4", tools=[tool]).run("Choose.", environment=None))
    (request,) = mock_model.requests
    return next(t["parameters"] for t in request["tools"] if t.get("name") == tool.name)


def test_numeric_tuples_keep_nested_types_and_authored_constraints(mock_model):
    readings = create_model("Readings", samples=(list[tuple[float, float]], ...))

    @function_tool
    def record(
        data: readings,
        value: Annotated[int, Field(ge=1, le=2, json_schema_extra={"enum": [1, 2]})],
        flags: tuple[bool, bool],
        mixed: tuple[int, float],
        point: Annotated[tuple[int, int], Field(json_schema_extra={"items": {"type": "number"}})],
    ) -> None:
        pass

    schema = _sent_parameters(mock_model, record)
    samples = schema["$defs"]["Readings"]["properties"]["samples"]
    assert samples["items"]["items"]["type"] == "number"
    params = schema["properties"]
    assert params["value"]["enum"] == [1, 2]
    assert params["point"]["items"] == {"type": "number"}
    assert params["flags"]["items"] != {"type": "boolean"}
    assert "anyOf" not in params["mixed"]["items"]


def test_constrained_tuple_advertises_only_the_shared_numeric_type(mock_model):
    @function_tool
    def plot(
        pixel: tuple[Annotated[int, Field(ge=0)], Annotated[int, Field(ge=1)]],
        location: tuple[
            Annotated[float, Field(ge=-90, le=90)], Annotated[float, Field(ge=-180, le=180)]
        ],
    ) -> None:
        pass

    params = _sent_parameters(mock_model, plot)["properties"]
    assert params["pixel"]["items"] == {"type": "integer"}
    assert params["location"]["items"] == {"type": "number"}
    asyncio.run(plot.handler({"pixel": [0, 1], "location": [45, 120]}))
    with pytest.raises(ValidationError):
        asyncio.run(plot.handler({"pixel": [0, 1], "location": [120, 45]}))


@pytest.mark.parametrize("length, item_type", [(4804, "integer"), (4805, "string")])
def test_numeric_tuple_preserves_description_at_compaction_limit(mock_model, length, item_type):
    # At the compaction boundary, changing "string" to "integer" adds one byte.
    @function_tool
    def locate(
        point: tuple[int, int], note: Annotated[str, Field(description="d" * length)]
    ) -> None:
        pass

    params = _sent_parameters(mock_model, locate)["properties"]
    assert params["note"]["description"] == "d" * length
    assert params["point"]["items"]["type"] == item_type


@pytest.mark.parametrize("pairs", [False, True], ids=["range-enums", "tuple-items"])
def test_code_mode_keeps_signature_when_expanding_shared_types(mock_model, pairs):
    # A small JSON definition can expand into a much larger TypeScript signature.
    field = Field(description="Monthly score. " * 7) if pairs else Field(ge=0, le=15)
    ratings = create_model("Ratings", **{f"score_{i}": (int, field) for i in range(12)})
    monthly = tuple[ratings, ratings] if pairs else ratings
    year = create_model("Year", **{f"month_{i}": (monthly, ...) for i in range(12)})

    @function_tool
    def submit(
        report: year,
        point: tuple[int, int],
        note: Annotated[str, Field(description="Customer note.")],
    ) -> None:
        pass

    catalog = _code_mode_catalog(mock_model, submit)
    assert "Customer note." in catalog
    assert all(f"month_{i}:" in catalog for i in range(12))
    assert "point: Array<number>" in catalog
    if not pairs:
        assert all(catalog.count(f"score_{i}: number;") == 12 for i in range(12))


def test_code_mode_keeps_unrelated_fields_when_tuple_items_use_many_references(mock_model):
    rating = create_model("Rating", quantity=(int, ...))
    report = create_model("Report", **{f"day_{i}": (tuple[rating, rating], ...) for i in range(31)})
    address = create_model("Address", postal_code=(str, ...))

    @function_tool
    def submit(readings: report, shipping: address) -> None:
        pass

    catalog = _code_mode_catalog(mock_model, submit)
    assert "postal_code: string" in catalog
    assert all(f"day_{i}:" in catalog for i in range(31))


def test_code_mode_keeps_numeric_tuple_with_authored_unknown_choice(mock_model):
    @function_tool
    def submit(
        point: tuple[int, int],
        status: Literal["known", "my unknown condition"],
    ) -> None:
        pass

    catalog = _code_mode_catalog(mock_model, submit)
    assert "point: Array<number>" in catalog
    assert 'status: "known" | "my unknown condition"' in catalog
