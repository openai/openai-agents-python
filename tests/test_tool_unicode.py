from __future__ import annotations

import json
from contextlib import closing
from typing import Any

import httpx2
import pytest
from openai import AsyncOpenAI
from pydantic import BaseModel, Field, field_validator

from agents import (
    Agent,
    Runner,
    ShellCallOutcome,
    ShellCommandOutput,
    ShellResult,
    ShellTool,
    SQLiteSession,
    ToolCallOutputItem,
    ToolGuardrailFunctionOutput,
    ToolOutputFileContent,
    ToolOutputGuardrailData,
    ToolOutputText,
)
from agents.decorators import tool
from agents.models.openai_responses import OpenAIResponsesModel
from agents.testing import ScriptedModel, assistant_message, function_call
from agents.tool_guardrails import tool_output_guardrail
from tests.mcp.helpers import FakeMCPServer
from tests.mcp.model_compat import CallToolResult, Tool
from tests.model_test_helpers import get_response_obj
from tests.utils.hitl import make_shell_call


class TextArgs(BaseModel):
    text: str


class DescribedTextArgs(BaseModel):
    text: str = Field(description="説明")


class Filename(BaseModel):
    text: str

    @field_validator("text")
    @classmethod
    def resolve(cls, value: str) -> str:
        return (
            b"caf\xc3\xa9-\xff.txt".decode("utf-8", "surrogateescape") if value == "file" else value
        )


UNICODE_TEXT = 'Москва 東京 😀 {"city":"\\u6771"} \u2028\u2029 \x7f\u202e می\u200cروم 👩\u200d💻'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("parameters", "include_schema"),
    [(TextArgs, False), (DescribedTextArgs, False), (DescribedTextArgs, True)],
    ids=["json-input", "schema-summary", "full-schema"],
)
async def test_agent_tool_unicode_reaches_nested_model(
    parameters: type[BaseModel], include_schema: bool
) -> None:
    child = ScriptedModel([[assistant_message("ok")]])
    tool = Agent(name="child", model=child).as_tool(
        "lookup", "fixture", parameters=parameters, include_input_schema=include_schema
    )
    parent = ScriptedModel(
        [
            [function_call("lookup", {"text": UNICODE_TEXT}, call_id="c1")],
            [assistant_message("done")],
        ]
    )
    await Runner.run(Agent(name="parent", model=parent, tools=[tool]), "go")

    assert child.first_call is not None
    assert isinstance(child.first_call.input, list)
    first_input = child.first_call.input[0]
    assert isinstance(first_input, dict)
    rendered = first_input.get("content")
    assert isinstance(rendered, str)
    data = (
        rendered if parameters is TextArgs else rendered.split("```\n", 1)[1].split("\n```", 1)[0]
    )
    assert json.loads(data) == {"text": UNICODE_TEXT}
    assert "Москва 東京 😀" in data
    assert r"\u2028\u2029" in data
    assert r"\u007f\u202e" in data
    assert "می\u200cروم 👩\u200d💻" in data
    assert "\\\\u6771" in data
    if include_schema:
        assert '"description": "説明"' in rendered
    parent.assert_complete()
    child.assert_complete()


@pytest.mark.asyncio
@pytest.mark.parametrize("include_schema", [False, True], ids=["json-input", "full-schema"])
@pytest.mark.parametrize("value", ["東京", "file"], ids=["unicode", "filename"])
async def test_agent_validator_input_remains_transportable(
    include_schema: bool, value: str
) -> None:
    child = ScriptedModel([[assistant_message("ok")]])
    tool = Agent(name="child", model=child).as_tool(
        "read", "local sample", parameters=Filename, include_input_schema=include_schema
    )
    parent = ScriptedModel(
        [[function_call("read", {"text": value}, call_id="a")], [assistant_message("ok")]]
    )
    await Runner.run(Agent(name="parent", model=parent, tools=[tool]), "go")

    assert child.first_call is not None
    assert isinstance(child.first_call.input, list)
    item = child.first_call.input[0]
    assert isinstance(item, dict)
    content = item.get("content")
    assert isinstance(content, str)
    encoded = json.dumps(content, ensure_ascii=False).encode("utf-8")
    assert json.loads(encoded) == content
    data = content.split("```\n", 1)[1].split("\n```", 1)[0] if include_schema else content
    expected = "café-\udcff.txt" if value == "file" else value
    assert json.loads(data) == {"text": expected}
    parent.assert_complete()
    child.assert_complete()


class StructuredServer(FakeMCPServer):
    def __init__(self, text: str = UNICODE_TEXT) -> None:
        super().__init__(
            tools=[Tool(name="lookup", inputSchema={"type": "object", "properties": {}})]
        )
        self.use_structured_content = True
        self.text = text

    async def call_tool(
        self, tool_name: str, arguments: dict[str, Any] | None, meta: dict[str, Any] | None = None
    ) -> CallToolResult:
        return CallToolResult(content=[], structuredContent={"text": self.text})


@pytest.mark.asyncio
async def test_mcp_unicode_reaches_next_model_call() -> None:
    @tool_output_guardrail
    def check_output_format(data: ToolOutputGuardrailData) -> ToolGuardrailFunctionOutput:
        if not isinstance(data.output, str) or r"\u202e" not in data.output:
            return ToolGuardrailFunctionOutput.reject_content("Unexpected result format")
        return ToolGuardrailFunctionOutput.allow()

    server = StructuredServer()
    server.tool_output_guardrails = [check_output_format]
    model = ScriptedModel(
        [[function_call("lookup", {}, call_id="c1")], [assistant_message("done")]]
    )
    await Runner.run(Agent(name="parent", model=model, mcp_servers=[server]), "go")

    assert model.last_call is not None
    assert isinstance(model.last_call.input, list)
    output = next(
        item["output"]
        for item in model.last_call.input
        if isinstance(item, dict) and item.get("type") == "function_call_output"
    )
    assert isinstance(output, str)
    assert json.loads(output) == {"text": UNICODE_TEXT}
    assert "Москва 東京 😀" in output
    assert r"\u2028\u2029" in output
    assert r"\u007f\u202e" in output
    assert "می\u200cروم 👩\u200d💻" in output
    assert "\\\\u6771" in output
    model.assert_complete()


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "surrogate", ["\ud800", "\udc00", "\ud83d\ude00"], ids=["high", "low", "pair"]
)
async def test_in_process_mcp_surrogate_remains_transportable(surrogate: str) -> None:
    """Exercise provider UTF-8 encoding, which ScriptedModel does not perform."""
    text = "Москва " + surrogate + r" \u6771"
    requests: list[dict[str, Any]] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        items = (
            [function_call("lookup", {}, call_id="c1")]
            if len(requests) == 1
            else [assistant_message("done")]
        )
        return httpx2.Response(200, json=get_response_obj(items).model_dump(mode="json"))

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:
        async with AsyncOpenAI(
            api_key="offline-placeholder", http_client=http, max_retries=0
        ) as client:
            model = OpenAIResponsesModel(model="offline-fixture", openai_client=client)
            result = await Runner.run(
                Agent(name="parent", model=model, mcp_servers=[StructuredServer(text)]), "go"
            )

    assert result.final_output == "done"
    assert len(requests) == 2
    output = next(
        item["output"]
        for item in requests[-1]["input"]
        if item.get("type") == "function_call_output"
    )
    assert json.loads(output) == json.loads(json.dumps({"text": text}))
    assert surrogate not in output
    output.encode("utf-8")


@pytest.mark.allow_call_model_methods
@pytest.mark.asyncio
@pytest.mark.parametrize("structured", [False, True], ids=["plain", "structured"])
async def test_undecodable_tool_filename_survives_session_replay(structured: bool) -> None:
    """Exercise the client's UTF-8 request encoding, which ScriptedModel skips."""
    filename = b"caf\xc3\xa9-\xff.pdf".decode("utf-8", "surrogateescape")

    def expected_output(name: str) -> str | list[dict[str, str]]:
        if structured:
            return [
                {"type": "input_text", "text": name},
                {"type": "input_file", "file_data": "YQ==", "filename": name},
            ]
        return name

    @tool
    def lookup() -> str | list[ToolOutputText | ToolOutputFileContent]:
        if structured:
            return [
                ToolOutputText(text=filename),
                ToolOutputFileContent(file_data="YQ==", filename=filename),
            ]
        return filename

    requests: list[dict[str, Any]] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        item = (
            function_call("lookup", {}, call_id="c1")
            if len(requests) == 1
            else assistant_message("done")
        )
        return httpx2.Response(200, json=get_response_obj([item]).model_dump(mode="json"))

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:
        async with AsyncOpenAI(
            api_key="offline-placeholder", http_client=http, max_retries=0
        ) as client:
            model = OpenAIResponsesModel(model="offline-fixture", openai_client=client)
            agent = Agent(name="parent", model=model, tools=[lookup])
            with closing(SQLiteSession("receipts")) as session:
                result = await Runner.run(agent, "Find the receipt", session=session)
                saved = await session.get_items()
                await Runner.run(agent, "Thanks", session=session)

    expected = expected_output(r"café-\udcff.pdf")
    assert len(requests) == 3
    for items in (saved, requests[1]["input"], requests[2]["input"]):
        assert [item["output"] for item in items if item.get("type") == "function_call_output"] == [
            expected
        ]
    recorded = next(item for item in result.new_items if isinstance(item, ToolCallOutputItem))
    assert isinstance(recorded.raw_item, dict)
    assert recorded.raw_item.get("output") == expected_output(filename)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("limit", "expected_stderr"),
    [(None, r"truncated \ud83d"), (20, "truncated")],
    ids=["uncapped", "capped"],
)
async def test_shell_output_escapes_surrogates_only_on_replay(
    limit: int | None, expected_stderr: str
) -> None:
    command = ShellCommandOutput(
        stdout="東京 😀 \udcff",
        stderr="truncated \ud83d",
        outcome=ShellCallOutcome(type="exit", exit_code=0),
    )
    shell = ShellTool(
        executor=lambda request: ShellResult(output=[command], max_output_length=limit)
    )
    model = ScriptedModel([[make_shell_call("s1")], [assistant_message("done")]])
    with closing(SQLiteSession("shell")) as session:
        result = await Runner.run(
            Agent(name="shell", model=model, tools=[shell]), "go", session=session
        )
        saved = await session.get_items()

    recorded = next(item for item in result.new_items if isinstance(item, ToolCallOutputItem))
    assert isinstance(recorded.raw_item, dict)
    assert model.last_call is not None and isinstance(model.last_call.input, list)
    for items in (model.last_call.input, saved):
        sent = next(item for item in items if item.get("type") == "shell_call_output")
        assert sent.get("output") == [
            {
                "stdout": r"東京 😀 \udcff",
                "stderr": expected_stderr,
                "outcome": {"type": "exit", "exit_code": 0},
            }
        ]
    assert recorded.raw_item.get("output") == [
        {
            "stdout": "東京 😀 \udcff",
            "stderr": "truncated \ud83d",
            "outcome": {"type": "exit", "exit_code": 0},
        }
    ]
