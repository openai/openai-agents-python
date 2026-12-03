import asyncio
from copy import deepcopy
from typing import Annotated, Literal

import pytest
from pydantic import Field, ValidationError, create_model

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


def _code_mode_catalog(mock_model, tool):
    mock_model.reply("Done.")
    asyncio.run(Agent(model="gpt-6-sol", tools=[tool]).run("Choose.", environment=None))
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


def test_code_mode_advertises_numeric_literals_and_numeric_tuple(mock_model):
    catalog = _code_mode_catalog(mock_model, locate)
    assert "value: 17 | 18 | 19 | 20 | 21 | 22 | 23 | 24" in catalog
    assert "point: Array<number>" in catalog
    assert "pair?: Array<number | string>" in catalog


def _sent_parameters(mock_model, tool):
    mock_model.reply("Done.")
    asyncio.run(Agent(model="gpt-5.4", tools=[tool]).run("Choose.", environment=None))
    (request,) = mock_model.requests
    return next(t["parameters"] for t in request["tools"] if t.get("name") == tool.name)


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

    params = _sent_parameters(mock_model, choose)["properties"]
    assert params["values"]["items"]["enum"] == list(range(-7, 9))
    assert all(
        "enum" not in params[k] for k in ("large", "sparse", "open_end", "decimal", "unsafe")
    )


@pytest.mark.parametrize(
    "count,minimum,description",
    [(65, 0, None), (23, 1_700_000_000, None), (26, 0, "Rating. " * 12)],
)
def test_large_tools_skip_generated_enums_first(mock_model, count, minimum, description):
    # Expanding these ranges would cost the nested fields or their descriptions.
    ratings = create_model(
        "Ratings",
        **{
            f"score_{i}": (int, Field(ge=minimum, le=minimum + 15, description=description))
            for i in range(count)
        },
    )

    @function_tool
    def rate(
        data: ratings,
        point: tuple[int, int],
        group: Literal["east", "west"],
    ) -> str:
        return f"{group} at {point} scored {data.score_0}"

    schema = _sent_parameters(mock_model, rate)
    fields = schema["$defs"]["Ratings"]["properties"]
    assert set(fields) == set(ratings.model_fields)
    assert all(field.get("description") == description for field in fields.values())
    assert all("enum" not in field for field in fields.values())
    assert schema["properties"]["group"]["enum"] == ["east", "west"]
    assert schema["properties"]["point"]["items"]["type"] == "integer"


def test_keep_original_schema_when_tuple_items_would_erase_a_description(mock_model):
    @function_tool
    def record(
        value: Annotated[int, Field(ge=1, le=2, description="Bed number.")],
        pair: tuple[Annotated[int, Field(description="First reading. " * 400)], str],
    ) -> None:
        pass

    original = deepcopy(record.parameters)
    params = _sent_parameters(mock_model, record)["properties"]
    assert params["value"] == {"type": "integer", "description": "Bed number."}
    assert "anyOf" not in params["pair"]["items"]
    assert record.parameters == original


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
    if not pairs:
        assert "point: Array<number>" in catalog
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


def test_code_mode_keeps_types_with_an_authored_unknown_choice(mock_model):
    rating = create_model("Rating", score=(int, Field(ge=1, le=3)))

    @function_tool
    def submit(
        readings: tuple[rating, rating],
        status: Annotated[Literal["known", "unknown"], Field(description="Use unknown if unsure.")],
    ) -> None:
        pass

    catalog = _code_mode_catalog(mock_model, submit)
    assert "readings: Array<{ score: 1 | 2 | 3; }>" in catalog
    assert 'status: "known" | "unknown"' in catalog
    assert "Use unknown if unsure." in catalog
