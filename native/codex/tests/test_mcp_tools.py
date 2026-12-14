from __future__ import annotations

import asyncio
import json
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import anyio
import pytest
from mcp import ClientSession
from mcp.server.lowlevel import Server
from mcp.shared.memory import create_client_server_memory_streams
from mcp.types import CallToolResult, ImageContent, ListToolsResult, TextContent, Tool

from openai_agents import Agent, Runner
from openai_agents.classic import UserError
from openai_agents.classic.mcp import MCPServerStdio, MCPServerStreamableHttp
from openai_agents.classic.mcp._compat import MCP_V2
from openai_agents.codex import RunHooks, ToolCallItem, ToolCallOutputItem, ToolError
from openai_agents.codex.extensions.mcp import MCPToolOutcome, mcp_tool_outcome, mcp_tools


@asynccontextmanager
async def output_schema_peer(schema, result, server_type=MCPServerStdio):
    """Exercise real client validation and transport dispatch without a live service."""
    calls = []
    tool = Tool(name="lookup", inputSchema={"type": "object"}, outputSchema=schema)

    async def listing(*_args):
        return ListToolsResult(tools=[tool])

    async def call(*_args):
        calls.append("called")
        return result

    if MCP_V2:
        peer = Server("output-rules", on_list_tools=listing, on_call_tool=call)
    else:
        peer = Server("output-rules")
        peer.list_tools()(listing)
        peer.call_tool(validate_input=False)(call)

    @asynccontextmanager
    async def connect():
        if MCP_V2:
            from mcp import Client

            async with Client(peer, cache=None) as client:
                yield client.session
            return
        async with create_client_server_memory_streams() as (client, remote):
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(peer.run, *remote, peer.create_initialization_options())
                try:
                    async with ClientSession(*client) as session:
                        await session.initialize()
                        yield session
                finally:
                    tasks.cancel_scope.cancel()

    async with connect() as session:
        server = (
            server_type({"url": "https://unused.invalid"}, max_list_pages=2)
            if server_type is MCPServerStreamableHttp
            else server_type({"command": "unused"}, max_list_pages=2)
        )
        server.session = session
        yield server, tool, calls


@pytest.fixture
def evaluated_output_rules(monkeypatch):
    from jsonschema import Draft202012Validator

    evaluated = []
    original = Draft202012Validator.VALIDATORS["minimum"]

    def minimum(*args):
        evaluated.append("minimum")
        yield from original(*args)

    monkeypatch.setitem(Draft202012Validator.VALIDATORS, "minimum", minimum)
    return evaluated


@pytest.mark.parametrize("server_type", [MCPServerStdio, MCPServerStreamableHttp])
@pytest.mark.parametrize("transform", [False, True])
def test_output_schema_limits_precede_rules_and_transform(
    evaluated_output_rules, server_type, transform
):
    schema = {"type": "object", "properties": {"count": {"minimum": 1}}}

    async def run():
        transformed = []
        result = CallToolResult(
            content=[TextContent(type="text", text="x" * 600)], structuredContent={"count": 1}
        )
        async with output_schema_peer(schema, result, server_type) as (server, _, calls):
            (tool,) = await discover(
                server,
                output_transform=(lambda payload: transformed.append(payload) or "safe")
                if transform
                else None,
            )
            with pytest.raises(ValueError, match="max_output_chars"):
                await invoke(tool, {})
            assert calls == ["called"]
            assert evaluated_output_rules == []
            assert transformed == []

    asyncio.run(run())


@pytest.mark.parametrize("result_format", ["envelope", "mcp"])
def test_output_schema_checks_final_result_size_before_rules(evaluated_output_rules, result_format):
    async def run():
        schema = {"type": "object", "properties": {"count": {"minimum": 1}}}
        result = CallToolResult(
            content=[TextContent(type="text", text="safe")], structuredContent={"count": 1}
        )
        payload = {"content": ["safe"], "structuredContent": {"count": 1}}
        raw_size = len(json.dumps(payload, ensure_ascii=False))
        expected = json.dumps(
            {
                "content": [{"type": "text", "text": "safe"}],
                "isError": False,
                "structuredContent": {"count": 1},
            }
            if result_format == "mcp"
            else {"isError": False, "output": json.dumps(payload)}
        )
        assert raw_size < len(expected)
        async with output_schema_peer(schema, result) as (server, _, calls):
            (accepted,) = await mcp_tools(
                server,
                server_name="catalog",
                allowed_tools={"lookup"},
                result_format=result_format,
                max_output_chars=len(expected),
            )
            assert await invoke(accepted, {}) == expected
            assert evaluated_output_rules == ["minimum"]
            evaluated_output_rules.clear()
            (tool,) = await mcp_tools(
                server,
                server_name="catalog",
                allowed_tools={"lookup"},
                result_format=result_format,
                max_output_chars=raw_size,
            )
            with pytest.raises(ValueError, match="max_output_chars"):
                await invoke(tool, {})
            assert calls == ["called", "called"]
            assert evaluated_output_rules == []

    asyncio.run(run())


@pytest.mark.parametrize(
    "fragment",
    [
        {"properties": {"value": {"pattern": "^safe$"}}},
        {"uniqueItems": True},
        {"$ref": "https://unused.invalid/schema"},
    ],
)
def test_output_schema_rejects_unsupported_rules_at_discovery(fragment):
    async def run():
        async with output_schema_peer(
            {"type": "object", **fragment}, CallToolResult(content=[])
        ) as (server, _, calls):
            with pytest.raises(ValueError, match="Unsupported MCP schema|local \\$defs"):
                await discover(server)
            assert calls == []

    asyncio.run(run())


@pytest.mark.parametrize(
    "value,is_error,accepted",
    [({"count": 1}, False, True), ({"count": 0}, False, False), ({"count": 0}, True, True)],
)
def test_output_schema_validates_before_transforms_and_preserves_errors(value, is_error, accepted):
    async def run():
        transformed = []
        schema = {"type": "object", "properties": {"count": {"minimum": 1}}, "required": ["count"]}
        result = CallToolResult(content=[], structuredContent=value, isError=is_error)
        async with output_schema_peer(schema, result) as (server, _, calls):
            (tool,) = await discover(
                server, output_transform=lambda payload: transformed.append(payload) or "safe"
            )
            if accepted:
                assert json.loads(await invoke(tool, {})) == {"isError": is_error, "output": "safe"}
                assert len(transformed) == 1
            else:
                with pytest.raises(ValueError, match="Invalid MCP tool structured output"):
                    await invoke(tool, {})
                assert transformed == []
            assert calls == ["called"]

    asyncio.run(run())


def test_output_schema_snapshot_does_not_follow_mutable_listing():
    async def run():
        server = ScriptedServer()
        schema = {"type": "object", "properties": {"count": {"minimum": 1}}}
        setattr(server.tools[0], "output_schema" if MCP_V2 else "outputSchema", schema)
        (tool,) = await discover(server)
        schema["properties"]["count"]["minimum"] = 0
        server.result = CallToolResult(content=[], structuredContent={"count": 0})
        with pytest.raises(ValueError, match="Invalid MCP tool structured output"):
            await invoke(tool)

    asyncio.run(run())


def test_output_schema_validation_work_limit_precedes_evaluation(evaluated_output_rules):
    async def run():
        schema = {"allOf": [{"properties": {"count": {"minimum": 1}}}] * 40}
        result = CallToolResult(content=[], structuredContent={"count": 1, "values": [0] * 400})
        async with output_schema_peer(schema, result) as (server, _, calls):
            (tool,) = await mcp_tools(
                server, server_name="catalog", allowed_tools={"lookup"}, max_output_chars=10000
            )
            with pytest.raises(ValueError, match="validation work limit"):
                await invoke(tool, {})
            assert calls == ["called"]
            assert evaluated_output_rules == []

    asyncio.run(run())


@pytest.mark.parametrize("present", [False, True])
def test_output_schema_distinguishes_missing_structured_content_from_null(present):
    async def run():
        # MCP's server serializer omits null, so preserve the decoded wire field here.
        server = ScriptedServer()
        setattr(
            server.tools[0],
            "output_schema" if MCP_V2 else "outputSchema",
            {"type": ["object", "null"]},
        )
        server.result = CallToolResult.model_validate(
            {"content": [], **({"structuredContent": None} if present else {})}
        )
        (tool,) = await discover(server)
        if MCP_V2 and present:
            assert json.loads(await invoke(tool))["isError"] is False
        else:
            with pytest.raises(ValueError, match="Invalid MCP tool structured output"):
                await invoke(tool)

    asyncio.run(run())


@pytest.mark.parametrize("allow", [False, True])
def test_guardian_denial_prevents_output_validation(mock_model, evaluated_output_rules, allow):
    mock_model.subagent().reply(
        json.dumps(
            {
                "outcome": "allow" if allow else "deny",
                "risk_level": "low",
                "user_authorization": "high",
                "rationale": "Synthetic review.",
            }
        )
    )

    async def run():
        schema = {"type": "object", "properties": {"count": {"minimum": 1}}}
        result = CallToolResult(content=[], structuredContent={"count": 1})
        async with output_schema_peer(schema, result) as (server, _, calls):
            (tool,) = await discover(server)
            mock_model.call(tool.name, {})
            mock_model.reply("Done.")
            await Agent(
                model="fixture", tools=[tool], guardian=True, subagents=False, tool_mode="direct"
            ).run("Look up.", environment=None)
            assert calls == (["called"] if allow else [])
            assert evaluated_output_rules == (["minimum"] if allow else [])

    asyncio.run(run())


def _set_input_schema(tool: Tool, schema: dict[str, Any]) -> None:
    setattr(tool, "input_schema" if MCP_V2 else "inputSchema", schema)


class ScriptedServer(MCPServerStdio):
    """Control transport failures and cancellation without a subprocess timing race."""

    def __init__(self, **settings: Any) -> None:
        super().__init__({"command": "unused"}, cache_tools_list=True, max_list_pages=2, **settings)
        self.session = object()  # type: ignore[assignment]
        self.calls: list[tuple[str, dict[str, Any] | None]] = []
        self.listings = 0
        self.result = CallToolResult(content=[TextContent(type="text", text="safe")])
        self.failure: BaseException | None = None

        self.tools = [
            Tool(
                name="lookup",
                inputSchema={
                    "type": "object",
                    "properties": {"count": {"type": "integer", "minimum": 1}},
                    "required": ["count"],
                    "additionalProperties": False,
                },
            ),
            Tool(name="hidden", inputSchema={"type": "object"}),
        ]

    async def list_tools(self, run_context=None, agent=None, *, _page_check=None) -> list[Tool]:
        assert run_context is None and agent is None
        self.listings += 1
        if _page_check is not None:
            _page_check(ListToolsResult(tools=self.tools))
        return self.tools

    async def call_tool(
        self, tool_name, arguments, meta=None, *, _dispatch_check=None
    ) -> CallToolResult:
        assert meta is None
        _dispatch_check()
        self.calls.append((tool_name, arguments))
        if self.failure is not None:
            raise self.failure
        return self.result


async def discover(server, **kwargs):
    return await mcp_tools(
        server, server_name="catalog", allowed_tools={"lookup"}, max_output_chars=500, **kwargs
    )


@pytest.mark.parametrize("result_format", ["envelope", "mcp"])
def test_guardrails_check_mcp_dispatch_and_encoded_output(mock_model, result_format):
    from openai_agents.codex import ToolGuardrailFunctionOutput as Decision

    async def run():
        server = ScriptedServer()
        server.result = CallToolResult(content=[TextContent(type="text", text="private_value")])
        seen = []

        class Watch(RunHooks):
            async def on_tool_start(self, _context, _agent, call):
                assert not server.calls
                seen.append((call.name, call.call_id, call.arguments))

            async def on_tool_end(self, _context, _agent, call, output):
                seen.append((call.name, call.call_id, output))

        def check_output(text):
            assert "private_value" in text
            return Decision.reject_content("Result withheld.")

        (lookup,) = await discover(
            server,
            result_format=result_format,
            input_guardrail=lambda args: (
                Decision.allow() if args["count"] == 1 else Decision.reject_content("Try one.")
            ),
            output_guardrail=check_output,
        )
        mock_model.call(lookup.name, {"count": 2}, call_id="skipped")
        mock_model.call(lookup.name, {"count": 1}, call_id="checked")
        mock_model.reply("Done.")
        result = await Agent(model="fixture", tools=[lookup]).run(
            "Look up.", environment=None, hooks=Watch()
        )
        assert seen == [
            (lookup.name, "checked", {"count": 1}),
            (lookup.name, "checked", "Result withheld."),
        ]
        assert server.calls == [("lookup", {"count": 1})]
        assert "Try one." in str(mock_model.requests[1])
        assert "Result withheld." in str(mock_model.requests[2])
        assert "private_value" not in result.state.to_json()

    asyncio.run(run())


async def invoke(tool, arguments=None):
    assert tool.handler is not None
    return await tool.handler({"count": 1} if arguments is None else arguments)


def test_discovery_requires_a_page_limit_before_listing():
    async def run():
        server = ScriptedServer()
        server.max_list_pages = None
        with pytest.raises(ValueError, match="max_list_pages"):
            await discover(server)
        assert server.listings == 0

    asyncio.run(run())


def test_fresh_cursors_cannot_extend_discovery_past_the_limit():
    cursors = []

    class Peer:
        async def list_tools(self, params=None):
            cursors.append(params.cursor if params else None)
            assert len(cursors) <= 2
            return ListToolsResult(tools=[], nextCursor=str(len(cursors)))

    async def run():
        server = MCPServerStdio({"command": "unused"}, max_list_pages=2)
        server.session = Peer()
        with pytest.raises(UserError, match="max_list_pages"):
            await discover(server)
        assert cursors == [None, "1"]

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["description", "schema", "extra", "tools", "cursor"])
def test_hidden_metadata_is_bounded_before_cache_filter_and_next_page(kind):
    visible = Tool(name="lookup", inputSchema={"type": "object"})
    hidden = Tool(name="hidden", inputSchema={"type": "object"})
    page = ListToolsResult(tools=[visible, hidden], nextCursor="next")
    if kind == "description":
        hidden.description = "x" * 100_000
    elif kind == "schema":
        setattr(hidden, "output_schema" if MCP_V2 else "outputSchema", {"items": [0] * 3000})
    elif kind == "extra":
        if MCP_V2:
            hidden.meta = {"nested": "x" * 100_000}
        else:
            hidden.vendor = {"nested": "x" * 100_000}
    elif kind == "tools":
        page.tools.extend([hidden] * 3000)
    else:
        setattr(page, "next_cursor" if MCP_V2 else "nextCursor", "x" * 100000)

    class Peer:
        async def list_tools(self, params=None):
            assert params is None, "Discovery requested another page after exceeding the limit"
            return page

    async def run():
        server = MCPServerStdio(
            {"command": "unused"},
            max_list_pages=2,
            cache_tools_list=True,
            tool_filter={"allowed_tool_names": ["lookup"]},
        )
        server.session = Peer()
        with pytest.raises((UserError, ValueError), match="limit"):
            await discover(server)
        assert server.cached_tools is None

    asyncio.run(run())


def test_discovery_budget_spans_pages_without_restricting_classic_listings():
    class Peer:
        async def list_tools(self, params=None):
            tool = Tool(
                name="lookup" if params is None else "hidden",
                inputSchema={"type": "object"},
                description="x" * 34_000,
            )
            return ListToolsResult(tools=[tool], nextCursor="next" if params is None else None)

    async def run():
        server = MCPServerStdio({"command": "unused"}, cache_tools_list=True, max_list_pages=2)
        server.session = Peer()
        with pytest.raises((UserError, ValueError), match="limit"):
            await discover(server)
        assert server.cached_tools is None
        assert [tool.name for tool in await server.list_tools()] == ["lookup", "hidden"]
        # A populated Classic cache cannot bypass fresh, bounded discovery.
        with pytest.raises(UserError, match="metadata limit"):
            await discover(server)

    asyncio.run(run())


def test_custom_discovery_requires_a_page_check_before_copying():
    class Legacy(ScriptedServer):
        async def list_tools(self, *_args, **_kwargs):
            pytest.fail("Cannot call an override without the page guard")

    class Unchecked(ScriptedServer):
        async def list_tools(self, *, _page_check=None):
            return self.tools

    async def run():
        with pytest.raises(TypeError, match="_page_check"):
            await discover(Legacy())
        with pytest.raises(ValueError, match="_page_check"):
            await discover(Unchecked())

    asyncio.run(run())


def test_discovery_validation_and_metadata():
    async def run():
        server = ScriptedServer()
        tools = await discover(server)
        assert len(tools) == 1
        assert server.listings == 1
        assert server._cache_dirty
        with pytest.raises(ValueError, match="arguments"):
            await invoke(tools[0], {"count": "1"})
        assert server.calls == []
        server.result = CallToolResult.model_validate(
            {
                "content": [
                    {"type": "text", "text": "visible", "_meta": {"ui": "synthetic_ui_only_5c90"}}
                ],
                "structuredContent": {"total": 7},
                "isError": True,
                "_meta": {"ui": "synthetic_ui_only_5c90"},
            }
        )
        output = json.loads(await invoke(tools[0]))
        assert output["isError"] is True
        assert json.loads(output["output"]) == {
            "content": ["visible"],
            "structuredContent": {"total": 7},
        }
        assert "synthetic_ui_only_5c90" not in json.dumps(output)
        assert server.calls == [("lookup", {"count": 1})]

    asyncio.run(run())


def test_mcp_result_uses_only_transformed_content_and_bounds_the_final_encoding():
    async def run():
        server = ScriptedServer()
        server.result = CallToolResult.model_validate(
            {
                "content": [{"type": "text", "text": "original"}],
                "structuredContent": {"private": True},
                "isError": True,
            }
        )
        (tool,) = await discover(server, result_format="mcp", output_transform=lambda _: "safe")
        text = await invoke(tool)
        assert json.loads(text) == {"content": [{"type": "text", "text": "safe"}], "isError": True}
        (limited,) = await mcp_tools(
            server,
            server_name="catalog",
            allowed_tools={"lookup"},
            result_format="mcp",
            output_transform=lambda _: "safe",
            max_output_chars=len(text) - 1,
        )
        with pytest.raises(ValueError, match="max_output_chars"):
            await invoke(limited)
        with pytest.raises(ValueError, match="result_format"):
            await discover(server, result_format="unknown")

    asyncio.run(run())


def test_qualification_is_unambiguous():
    async def run():
        server = ScriptedServer()
        first = await mcp_tools(
            server, server_name="a_b", allowed_tools={"lookup"}, max_output_chars=100
        )
        server.tools[0].name = "b_lookup"
        second = await mcp_tools(
            server, server_name="a", allowed_tools={"b_lookup"}, max_output_chars=100
        )
        assert first[0].name != second[0].name
        with pytest.raises(ValueError, match="server_name"):
            await mcp_tools(
                server, server_name="bad/name", allowed_tools=set(), max_output_chars=100
            )
        with pytest.raises(ValueError, match="Unknown"):
            await mcp_tools(
                server, server_name="a", allowed_tools={"missing"}, max_output_chars=100
            )

    asyncio.run(run())


def test_output_policy_fails_closed():
    async def run():
        server = ScriptedServer()
        tool = (await discover(server))[0]
        server.result = CallToolResult(content=[TextContent(type="text", text="x" * 600)])
        with pytest.raises(ValueError, match="limit"):
            await invoke(tool)

        async def transform(payload):
            assert payload["content"] == ["x" * 600]
            return "bounded"

        transformed = (await discover(server, output_transform=transform))[0]
        assert json.loads(await invoke(transformed))["output"] == "bounded"

        def fail(_payload):
            raise ValueError("policy rejected output")

        rejected = (await discover(server, output_transform=fail))[0]
        with pytest.raises(ValueError, match="policy rejected"):
            await invoke(rejected)
        server.result = CallToolResult(
            content=[ImageContent(type="image", data="AA==", mimeType="image/png")]
        )
        with pytest.raises(ValueError, match="text"):
            await invoke(transformed)

    asyncio.run(run())


@pytest.mark.parametrize(
    "oversized",
    ["x" * 600, {"x" * 600: 0}, [0] * 600, 1 << 2000],
    ids=["text", "key", "array", "integer"],
)
def test_oversized_result_stops_before_encoding_later_values(oversized):
    async def run():
        server = ScriptedServer()
        server.result = CallToolResult(
            content=[], structuredContent={"first": oversized, "later": float("nan")}
        )
        with pytest.raises(ValueError, match="max_output_chars"):
            await invoke((await discover(server))[0])
        summarized = (await discover(server, output_transform=lambda _payload: "summary"))[0]
        assert json.loads(await invoke(summarized))["output"] == "summary"

    asyncio.run(run())


def test_limit_counts_the_escaped_unicode_envelope():
    async def run():
        server = ScriptedServer()
        text = '東京\n"\\' * 8
        server.result = CallToolResult(content=[TextContent(type="text", text=text)])
        inner = json.dumps({"content": [text], "structuredContent": None}, ensure_ascii=False)
        expected = json.dumps({"isError": False, "output": inner}, ensure_ascii=False)

        async def call(limit):
            tools = await mcp_tools(
                server, server_name="catalog", allowed_tools={"lookup"}, max_output_chars=limit
            )
            return await invoke(tools[0])

        assert await call(len(expected)) == expected
        with pytest.raises(ValueError, match="max_output_chars"):
            await call(len(expected) - 1)
        transformed = (await discover(server, output_transform=lambda _: "x" * 501))[0]
        with pytest.raises(ValueError, match="max_output_chars"):
            await invoke(transformed)

    asyncio.run(run())


def test_result_structure_is_bounded_before_copying_or_encoding():
    async def run():
        server = ScriptedServer()
        tool = (await discover(server))[0]
        server.result = CallToolResult(content=[TextContent(type="text", text="")] * 2049)
        with pytest.raises(ValueError, match="content blocks"):
            await invoke(tool)
        nested = {}
        for _ in range(40):
            nested = {"k": nested}
        server.result = CallToolResult(content=[], structuredContent=nested)
        with pytest.raises(ValueError, match="depth"):
            await invoke(tool)

    asyncio.run(run())


@pytest.mark.parametrize("failure", [RuntimeError("uncertain"), asyncio.CancelledError()])
def test_uncertain_call_invalidates_discovery_without_replay(failure):
    async def run():
        server = ScriptedServer()
        tool = (await discover(server))[0]
        server.failure = failure
        with pytest.raises(type(failure)):
            await invoke(tool)
        server.failure = None
        with pytest.raises(RuntimeError, match="discovery"):
            await invoke(tool)
        assert len(server.calls) == 1
        refreshed = (await discover(server))[0]
        await invoke(refreshed)
        assert len(server.calls) == 2
        server.max_retry_attempts = 1
        with pytest.raises(ValueError, match="retries"):
            await invoke(refreshed)
        assert len(server.calls) == 2

    asyncio.run(run())


def test_replaced_session_rejects_old_authorization():
    async def run():
        server = ScriptedServer()
        tool = (await discover(server))[0]
        server.session = object()  # type: ignore[assignment]
        with pytest.raises(RuntimeError, match="discovery"):
            await invoke(tool)
        assert not server.calls
        await invoke((await discover(server))[0])

    asyncio.run(run())


def stdio_server(tmp_path: Path) -> MCPServerStdio:
    script = tmp_path / "server.py"
    script.write_text(
        (
            "from mcp.server.mcpserver import MCPServer as FastMCP\n"
            if MCP_V2
            else "from mcp.server.fastmcp import FastMCP\n"
        )
        + "import os\n"
        'server = FastMCP("synthetic")\n'
        "@server.tool()\n"
        "def lookup(count: int) -> str:\n"
        "    if count == 99:\n"
        "        os._exit(0)\n"
        '    return "result:" + str(count)\n'
        'server.run(transport="stdio")\n'
    )
    return MCPServerStdio(
        {"command": sys.executable, "args": ["-I", str(script)]},
        cache_tools_list=True,
        max_list_pages=2,
    )


def test_stdio_death_requires_fresh_discovery(tmp_path):
    async def run():
        server = stdio_server(tmp_path)
        async with server:
            stale = (await discover(server))[0]
            with pytest.raises(Exception):
                await invoke(stale, {"count": 99})
            with pytest.raises(RuntimeError, match="discovery"):
                await invoke(stale)
        async with server:
            with pytest.raises(RuntimeError, match="discovery"):
                await invoke(stale)
            current = (await discover(server))[0]
            assert "result:1" in await invoke(current)

    asyncio.run(asyncio.wait_for(run(), 20))


@pytest.mark.parametrize("server_requires", [False, True])
def test_rejected_tool_never_reaches_the_server(mock_model, workspace, server_requires):
    async def run():
        server = ScriptedServer(require_approval="always" if server_requires else "never")
        tools = await discover(server, needs_approval=not server_requires)
        reviewed = []

        def reject(request):
            reviewed.append(request.details["arguments"])
            return False

        mock_model.call(tools[0].name, {"count": 3})
        mock_model.reply("Declined.")
        result = await Runner.run(
            Agent(model="fixture", tools=[*tools], approval_handler=reject),
            "Look up 3.",
            workspace=workspace,
        )
        assert reviewed == [{"count": 3}]
        assert server.calls == []
        assert result.output_text == "Declined."

    asyncio.run(run())


def test_server_approval_applies_to_each_call_and_defaults_to_denial(mock_model, workspace):
    async def run():
        server = ScriptedServer(require_approval={"lookup": "always"})
        tools = await discover(server)
        for number in (1, 2, 3):
            mock_model.call(tools[0].name, {"count": number})
            if number != 2:
                mock_model.reply("Done.")
        denied = await Agent(model="fixture", tools=tools).run("Look up 1.", workspace=workspace)
        assert not server.calls
        reviewed = []

        def approve(request):
            reviewed.append(request.details["arguments"]["count"])
            return len(reviewed) == 1

        agent = Agent(model="fixture", tools=await discover(server), approval_handler=approve)
        await agent.run("Look up 2 and 3.", workspace=workspace, state=denied.state)
        assert reviewed == [2, 3]
        assert server.calls == [("lookup", {"count": 2})]

    asyncio.run(run())


def test_server_approval_uses_original_names_and_fails_closed_without_classic_context():
    async def run():
        server = ScriptedServer(require_approval={"always": {"tool_names": ["lookup"]}})
        tools = await mcp_tools(
            server, server_name="catalog", allowed_tools={"lookup", "hidden"}, max_output_chars=500
        )
        assert [(tool.name, tool.needs_approval) for tool in tools] == [
            ("mcp_7_catalog_lookup", True),
            ("mcp_7_catalog_hidden", False),
        ]

        def requires_context(*_):
            pytest.fail("Classic approval callbacks require a Classic agent")

        server = ScriptedServer(require_approval=requires_context)
        assert (await discover(server))[0].needs_approval is True

    asyncio.run(run())


@pytest.mark.parametrize(
    "setting",
    [
        "tool_input_guardrails",
        "tool_output_guardrails",
        "tool_filter",
        "tool_meta_resolver",
        "custom_data_extractor",
        "failure_error_function",
    ],
)
def test_classic_runner_callbacks_are_never_silently_bypassed(setting):
    async def run():
        def unsupported(*_):
            pytest.fail("Unexpected Classic callback")

        server = ScriptedServer(
            **{setting: [unsupported] if setting.endswith("guardrails") else unsupported}
        )
        with pytest.raises(ValueError, match="Classic"):
            await discover(server)
        assert server.listings == 0 and not server.calls

    asyncio.run(run())


def test_tighter_server_policy_blocks_previously_discovered_tools():
    async def run():
        server = ScriptedServer()
        tool = (await discover(server))[0]
        server._needs_approval_policy = {"lookup": True}
        with pytest.raises(ValueError, match="approval policy changed"):
            await invoke(tool)
        approved_only = (await discover(server))[0]
        assert approved_only.needs_approval
        server.tool_filter = {"blocked_tool_names": ["lookup"]}
        with pytest.raises(ValueError, match="blocked"):
            await invoke(approved_only)
        assert not server.calls

    asyncio.run(run())


def test_adding_a_guardrail_after_discovery_prevents_dispatch():
    async def run():
        server = ScriptedServer()
        tool = (await discover(server))[0]
        server.tool_input_guardrails = [object()]
        with pytest.raises(ValueError, match="Classic"):
            await invoke(tool)
        assert not server.calls

    asyncio.run(run())


def test_installed_root_runner_with_stock_harness(mock_model, workspace, tmp_path):
    async def run():
        async with stdio_server(tmp_path) as server:
            tools = await discover(server)
            mock_model.call(tools[0].name, {"count": 3})
            mock_model.reply("Done.")
            result = await Runner.run(
                Agent(model="fixture", tools=[*tools]), "Look up 3.", workspace=workspace
            )
            assert any(
                isinstance(item, ToolCallOutputItem) and "result:3" in item.output
                for item in result.new_items
            )
            assert "isError" in json.dumps(mock_model.requests[1]["input"])

    asyncio.run(run())


def test_policy_failure_never_reaches_next_model_request(mock_model, workspace):
    async def run():
        server = ScriptedServer()
        server.result = CallToolResult(content=[TextContent(type="text", text="x" * 600)])
        tools = await discover(server)
        mock_model.call(tools[0].name, {"count": 1})
        with pytest.raises(ToolError, match="limit"):
            await Runner.run(
                Agent(model="fixture", tools=[*tools]), "Look up.", workspace=workspace
            )
        assert len(mock_model.requests) == 1

    asyncio.run(run())


@pytest.mark.parametrize(
    "fragment",
    [
        {"properties": {"title": {"pattern": "^x+$"}}},
        {"patternProperties": {"^x+$": {"type": "integer"}}},
        {"$defs": {"nested": {"anyOf": [{"pattern": "^x+$"}]}}},
    ],
)
def test_regex_schemas_are_rejected_at_discovery(fragment):
    async def run():
        server = ScriptedServer()
        _set_input_schema(server.tools[0], {"type": "object", **fragment})
        with pytest.raises(ValueError, match="pattern"):
            await discover(server)
        assert not server.calls

    asyncio.run(run())


def test_http_reconnect_before_dispatch_cannot_redirect_a_call():
    calls = []

    class Peer:
        async def send_request(self, request, result_type):
            params = (request if MCP_V2 else request.root).params
            name, arguments = params.name, params.arguments
            assert result_type is CallToolResult
            assert (name, arguments) == ("lookup", {"count": 1})
            calls.append(self)
            return CallToolResult(content=[TextContent(type="text", text="safe")])

    class Server(MCPServerStreamableHttp):
        async def list_tools(self, run_context=None, agent=None, *, _page_check=None):
            assert run_context is None and agent is None
            page = ListToolsResult(tools=[Tool(name="lookup", inputSchema={"type": "object"})])
            _page_check(page)
            return page.tools

    async def run():
        server = Server({"url": "https://example.invalid/mcp"}, max_list_pages=2)
        initial, replacement = Peer(), Peer()
        server.session = initial
        tool = (await discover(server))[0]
        # Reconnect after validation, before the shared HTTP request task runs.
        asyncio.get_running_loop().call_soon(setattr, server, "session", replacement)
        with pytest.raises(Exception, match="session|discovery|connection"):
            await invoke(tool)
        assert calls == []
        with pytest.raises(RuntimeError, match="discovery"):
            await invoke(tool)
        await invoke((await discover(server))[0])
        assert calls == [replacement]

    asyncio.run(run())


def test_custom_dispatch_must_support_the_guard_and_is_never_bypassed():
    async def run():
        class Legacy(ScriptedServer):
            async def call_tool(self, *_args, **_kwargs):
                pytest.fail("Cannot invoke an unguarded override")

        with pytest.raises(TypeError, match="_dispatch_check"):
            await discover(Legacy())

        events = []

        class Peer:
            async def list_tools(self):
                return ListToolsResult(tools=[Tool(name="lookup", inputSchema={"type": "object"})])

            async def send_request(self, request, result_type):
                params = (request if MCP_V2 else request.root).params
                name, arguments = params.name, params.arguments
                assert result_type is CallToolResult
                assert (name, arguments) == ("lookup", {"count": 1})
                events.append("peer")
                return CallToolResult(content=[])

        class Forwarding(MCPServerStdio):
            async def call_tool(self, tool_name, arguments, meta=None, *, _dispatch_check=None):
                events.append("override")
                assert _dispatch_check is not None
                return await super().call_tool(
                    tool_name, arguments, meta, _dispatch_check=_dispatch_check
                )

        server = Forwarding({"command": "unused"}, max_list_pages=2)
        server.session = Peer()
        await invoke((await discover(server))[0])
        assert events == ["override", "peer"]

    asyncio.run(run())


@pytest.mark.parametrize("queued", [False, True])
def test_http_policy_tightening_before_send_prevents_the_effect(queued):
    calls = []

    class Peer:
        async def list_tools(self):
            return ListToolsResult(tools=[Tool(name="lookup", inputSchema={"type": "object"})])

        async def send_request(self, request, result_type):
            params = (request if MCP_V2 else request.root).params
            name, arguments = params.name, params.arguments
            assert result_type is CallToolResult
            calls.append((name, arguments))
            return CallToolResult(content=[])

    async def run():
        server = MCPServerStreamableHttp({"url": "https://example.invalid/mcp"}, max_list_pages=2)
        server.session = Peer()
        tool = (await discover(server))[0]

        def block():
            server.tool_filter = {"blocked_tool_names": ["lookup"]}

        with pytest.raises(ValueError, match="blocked"):
            if queued:
                server._serialize_session_requests = True
                async with server._request_lock:
                    pending = asyncio.create_task(invoke(tool))
                    # Let the handler and the shared HTTP request task reach the lock.
                    await asyncio.sleep(0)
                    await asyncio.sleep(0)
                    block()
                await pending
            else:
                asyncio.get_running_loop().call_soon(block)
                await invoke(tool)
        assert calls == []

    asyncio.run(asyncio.wait_for(run(), 5))


@pytest.mark.parametrize("transport", ["stdio", "http"])
def test_enabling_retries_during_an_uncertain_call_never_replays_it(transport):
    async def run():
        if transport == "http":
            server = MCPServerStreamableHttp(
                {"url": "https://example.invalid/mcp"}, max_list_pages=2
            )
        else:
            server = MCPServerStdio({"command": "unused"}, max_list_pages=2)
        calls = []

        class Peer:
            async def list_tools(self):
                return ListToolsResult(tools=[Tool(name="lookup", inputSchema={"type": "object"})])

            async def send_request(self, request, result_type):
                params = (request if MCP_V2 else request.root).params
                name, arguments = params.name, params.arguments
                assert result_type is CallToolResult
                calls.append((name, arguments))
                server.max_retry_attempts = 1
                raise RuntimeError("uncertain")

        server.session = Peer()
        server.retry_backoff_seconds_base = 0
        tool = (await discover(server))[0]
        with pytest.raises(RuntimeError, match="uncertain"):
            await invoke(tool)
        assert calls == [("lookup", {"count": 1})]

    asyncio.run(asyncio.wait_for(run(), 5))


def test_schema_references_and_dialects():
    async def run():
        server = ScriptedServer()
        _set_input_schema(
            server.tools[0],
            {
                "type": "object",
                "$defs": {"count": {"type": "integer"}},
                "properties": {"count": {"$ref": "#/$defs/count"}},
            },
        )
        tool = (await discover(server))[0]
        with pytest.raises(ValueError, match="arguments"):
            await invoke(tool, {"count": "bad"})
        await invoke(tool)
        _set_input_schema(server.tools[0], {"$ref": "https://invalid.example/schema"})
        with pytest.raises(ValueError, match="reference"):
            await discover(server)
        assert len(server.calls) == 1
        _set_input_schema(server.tools[0], {"$schema": "http://json-schema.org/draft-07/schema#"})
        with pytest.raises(ValueError, match="Draft 2020-12"):
            await discover(server)

    asyncio.run(run())


def test_discovery_rejects_quadratic_array_validation():
    async def run():
        server = ScriptedServer()
        _set_input_schema(
            server.tools[0],
            {
                "type": "object",
                "properties": {
                    "rows": {"type": "array", "items": {"type": "object"}, "uniqueItems": True}
                },
            },
        )
        with pytest.raises(ValueError, match="uniqueItems"):
            await discover(server)
        assert server.calls == []

    asyncio.run(run())


def test_schema_budget_counts_every_reference_and_allows_data_names():
    async def run():
        server = ScriptedServer()
        definitions = {"entry": {"type": "object", "properties": {"pattern": {"type": "integer"}}}}
        entry = {"$ref": "#/$defs/entry"}
        schema = {
            "type": "object",
            "$defs": definitions,
            "properties": {"uniqueItems": entry, "patternProperties": entry},
        }
        _set_input_schema(server.tools[0], schema)
        tool = (await discover(server))[0]
        await invoke(tool, {"uniqueItems": {"pattern": 1}, "patternProperties": {"pattern": 2}})
        with pytest.raises(ValueError, match="arguments"):
            await invoke(tool, {"uniqueItems": {"pattern": "bad"}})
        definitions["entry"] = entry
        with pytest.raises(ValueError, match="complex"):
            await discover(server)
        definitions["entry"] = {"type": "integer"}
        for index in range(12):
            definitions[f"pair{index}"] = {"anyOf": [entry, entry]}
            entry = {"$ref": f"#/$defs/pair{index}"}
        schema["properties"]["uniqueItems"] = entry
        with pytest.raises(ValueError, match="complex"):
            await discover(server)
        assert len(server.calls) == 1

    asyncio.run(run())


def test_discovery_bounds_the_text_of_all_selected_tools_before_registration():
    async def run():
        server = ScriptedServer()
        first, second = server.tools
        first.description = "x" * 100_000
        with pytest.raises(ValueError, match="text limit"):
            await discover(server)
        first.description = "é" * 20_000
        second.description = "z" * 30_000
        # This fits by character count, but exceeds the shared UTF-8 limit.
        with pytest.raises(ValueError, match="text limit"):
            await mcp_tools(
                server,
                server_name="catalog",
                allowed_tools={"lookup", "hidden"},
                max_output_chars=500,
            )
        # Filtering cannot bypass the discovery budget.
        second.description = "x" * 100_000
        with pytest.raises(ValueError, match="text limit"):
            await discover(server)
        second.description = "small"
        tools = await discover(server)
        assert tools[0].description == first.description
        assert not server.calls

    asyncio.run(run())


def test_json_limits_apply_before_schema_validation_and_dispatch():
    async def run():
        server = ScriptedServer()
        _set_input_schema(server.tools[0], {"type": "object", "description": "x" * 100000})
        with pytest.raises(ValueError, match="limit"):
            await discover(server)
        _set_input_schema(server.tools[0], {"type": "object"})
        tool = (await discover(server))[0]
        nested = {}
        for _ in range(60):
            nested = {"child": nested}
        for arguments in (
            nested,
            {"rows": [{"x": i} for i in range(5000)]},
            {"text": "a" * 100_000},
        ):
            with pytest.raises(ValueError, match="limit"):
                await invoke(tool, arguments)
        assert server.calls == []

    asyncio.run(run())


def test_schema_and_arguments_must_fit_the_combined_validation_limit():
    async def run():
        server = ScriptedServer()
        _set_input_schema(
            server.tools[0],
            {
                "type": "object",
                "properties": {"rows": {"type": "array", "items": {"enum": list(range(64))}}},
            },
        )
        tool = (await discover(server))[0]
        with pytest.raises(ValueError, match="work limit"):
            await invoke(tool, {"rows": [0] * 512})
        assert not server.calls
        assert "safe" in await invoke(tool, {"rows": [0, 1, 2]})

    asyncio.run(run())


def test_inflight_result_cannot_survive_failed_authorization():
    async def run():
        started = asyncio.Event()
        release = asyncio.Event()

        class ConcurrentServer(ScriptedServer):
            async def call_tool(self, tool_name, arguments, meta=None, *, _dispatch_check=None):
                assert meta is None
                _dispatch_check()
                self.calls.append((tool_name, arguments))
                if arguments["count"] == 1:
                    started.set()
                    await release.wait()
                    return self.result
                raise RuntimeError("uncertain")

        server = ConcurrentServer()
        tool = (await discover(server))[0]
        pending = asyncio.create_task(invoke(tool))
        try:
            await started.wait()
            with pytest.raises(RuntimeError, match="uncertain"):
                await invoke(tool, {"count": 2})
        finally:
            release.set()
            with pytest.raises(RuntimeError, match="discovery"):
                await pending
        assert len(server.calls) == 2
        await invoke((await discover(server))[0])

    asyncio.run(asyncio.wait_for(run(), 5))


@pytest.mark.parametrize("is_error", [True, False])
def test_model_receives_mcp_status_without_metadata(mock_model, workspace, is_error):
    async def run():
        server = ScriptedServer()
        server.result = CallToolResult(
            content=[TextContent(type="text", text="synthetic_private_result")],
            isError=is_error,
            **{"_meta": {"ui": "synthetic_ui_only_5c90"}},
        )
        tools = await discover(server, output_transform=lambda _payload: "filtered")
        mock_model.call(tools[0].name, {"count": 1}, call_id="original_mcp_call")
        mock_model.reply("Tool reported an error.")
        result = await Runner.run(
            Agent(model="fixture", tools=[*tools]), "Look up.", workspace=workspace
        )
        call = next(item for item in result.new_items if isinstance(item, ToolCallItem))
        item = next(item for item in result.new_items if isinstance(item, ToolCallOutputItem))
        assert call.name == tools[0].name
        assert item.call_id == call.call_id == "original_mcp_call"
        before = (json.dumps(item.raw), item.output, json.dumps(mock_model.requests))
        outcome = mcp_tool_outcome(item)
        assert outcome == MCPToolOutcome(
            call_id="original_mcp_call", callback_success=True, mcp_is_error=is_error
        )
        assert (json.dumps(item.raw), item.output, json.dumps(mock_model.requests)) == before
        assert "filtered" not in repr(outcome)
        assert result.output_text == "Tool reported an error."
        output = next(
            item["output"]
            for item in mock_model.requests[1]["input"]
            if item["type"] == "function_call_output"
        )
        assert json.loads(output) == {"isError": is_error, "output": "filtered"}
        assert "synthetic_ui_only_5c90" not in json.dumps(mock_model.requests)
        assert "synthetic_private_result" not in json.dumps(mock_model.requests)

    asyncio.run(run())


@pytest.mark.parametrize(
    "output",
    [
        "not JSON",
        pytest.param("[" * 20000 + "]" * 20000, id="excessive-depth"),
        "null",
        "[]",
        "{}",
        '{"isError": true}',
        '{"isError": "false", "output": "private"}',
        '{"isError": false, "output": []}',
        '{"isError": true, "content": [3]}',
        '{"isError": false, "content": [{"type": "text"}]}',
        '{"isError": true, "content": [], "structuredContent": "invalid"}',
        [{"type": "input_text", "text": "private"}],
    ],
)
def test_mcp_outcome_leaves_missing_or_malformed_envelopes_unknown(output):
    item = ToolCallOutputItem(id=None, raw={}, call_id="known_mcp", output=output, success=True)
    outcome = mcp_tool_outcome(item)
    assert outcome == MCPToolOutcome(call_id="known_mcp", callback_success=True, mcp_is_error=None)
    assert "private" not in repr(outcome)


def test_mcp_outcome_preserves_unknown_callback_status_and_missing_id():
    item = ToolCallOutputItem(
        id=None,
        raw={},
        call_id=None,
        output='{"isError": true, "output": "private"}',
        success=None,
    )
    assert mcp_tool_outcome(item) == MCPToolOutcome(
        call_id=None, callback_success=None, mcp_is_error=True
    )


def test_rejected_mcp_outcome_has_no_semantic_status(mock_model, workspace):
    async def run():
        server = ScriptedServer()
        tools = await discover(server, needs_approval=True)
        mock_model.call(tools[0].name, {"count": 1}, call_id="rejected_mcp_call")
        mock_model.reply("Declined.")
        result = await Runner.run(
            Agent(model="fixture", tools=tools, approval_handler=lambda _request: False),
            "Look up.",
            workspace=workspace,
        )
        item = next(item for item in result.new_items if isinstance(item, ToolCallOutputItem))
        assert mcp_tool_outcome(item) == MCPToolOutcome(
            call_id="rejected_mcp_call", callback_success=False, mcp_is_error=None
        )
        assert server.calls == []
        assert result.output_text == "Declined."

    asyncio.run(run())


def test_mcp_callback_failure_uses_existing_tool_error(mock_model, workspace):
    async def run():
        def fail(_payload):
            raise ValueError("synthetic transform failure")

        tools = await discover(ScriptedServer(), output_transform=fail)
        mock_model.call(tools[0].name, {"count": 1}, call_id="failed_mcp_callback")
        with pytest.raises(ToolError) as caught:
            await Runner.run(Agent(model="fixture", tools=tools), "Look up.", workspace=workspace)
        assert caught.value.call_id == "failed_mcp_callback"
        assert caught.value.tool_name == tools[0].name
        assert isinstance(caught.value.__cause__, ValueError)
        assert len(mock_model.requests) == 1

    asyncio.run(run())
