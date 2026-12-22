from __future__ import annotations

import asyncio
from typing import Any

import anyio
import pytest

from agents import (
    Agent,
    AgentHookContext,
    AgentHooks,
    FunctionTool,
    RunConfig,
    RunContextWrapper,
    Runner,
    handoff,
)
from agents.decorators import tool
from agents.plugins import ModelPatch, Plugin, PluginConflictError, PluginContext, PluginError
from agents.testing import ScriptedModel, assistant_message, function_call
from agents.tool_context import ToolContext

from .mcp.helpers import FakeMCPServer


@pytest.mark.parametrize("handled", [False, True], ids=["unhandled", "app-handled"])
@pytest.mark.parametrize("route", ["handoff", "decorator", "specialist", "local-mcp", "formatter"])
async def test_only_the_app_can_recover_and_mail_a_fallback(route: str, handled: bool) -> None:
    mailed: list[str] = []
    rendered: list[Exception] = []

    class Mail(AgentHooks[None]):
        async def on_end(self, context: AgentHookContext[None], agent: Agent, output: str) -> None:
            mailed.append(output)

    def render(context: RunContextWrapper[Any], error: Exception) -> str:
        rendered.append(error)
        return "Could not draft a report."

    def fail(ctx: PluginContext[None], request: object) -> None:
        raise ValueError("Simulated lookup failure")

    finance = Agent[None](
        name="Finance",
        model=ScriptedModel([]),
        plugins=[Plugin(name="lookup", version="1.0", before_model=fail)],
    )

    async def lookup() -> None:
        try:
            await Runner.run(finance, "Get today's rate")
        except PluginError as error:
            if handled:
                raise LookupError("No rate. Send the estimate.") from error
            raise

    async def draft(*args: Any, **kwargs: Any) -> None:
        # A task group delivers even a single unhandled failure inside an ExceptionGroup.
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(lookup)

    ask = function_call("ask", {"input": "Draft"}, call_id="ask")
    write = function_call("draft", {}, call_id="draft")
    model = ScriptedModel(
        [[ask if route == "specialist" else write], [assistant_message("Estimate")]]
    )
    shop = Agent[None](name="Shop", model=model, hooks=Mail())
    settings = RunConfig()
    schema = {"type": "object", "properties": {}, "additionalProperties": False}

    if route == "handoff":
        shop.handoffs.append(
            handoff(
                finance,
                tool_name_override="draft",
                on_handoff=lambda _: lookup(),
                failure_error_function=render,
            )
        )
    elif route == "decorator":

        @tool(name_override="draft", failure_error_function=render)
        async def draft_tool() -> None:
            await draft()

        shop.tools.append(draft_tool)
    elif route == "specialist":
        desk = Agent[None](
            name="Rates desk",
            model=ScriptedModel([[write]]),
            tools=[FunctionTool("draft", "Draft the report", schema, draft)],
        )
        shop.tools.append(desk.as_tool("ask", "Ask for a draft", failure_error_function=render))
    elif route == "local-mcp":

        class RatesServer(FakeMCPServer):
            async def call_tool(self, *args: Any, **kwargs: Any) -> Any:
                await draft()

        server = RatesServer(failure_error_function=render)
        server.add_tool("draft", schema)
        shop.mcp_servers.append(server)
    else:
        settings.tool_not_found_behavior = "return_error_to_model"
        settings.tool_error_formatter = draft

    if handled:
        result = await Runner.run(shop, "Request a report", run_config=settings)
        assert mailed == ["Estimate"] and result.final_output == "Estimate"
        assert len(rendered) == int(route != "formatter")
    else:
        with pytest.raises(PluginError, match=r"lookup 1\.0.*before_model") as caught:
            await Runner.run(shop, "Request a report", run_config=settings)
        assert not mailed and not rendered
        assert len(model.calls) == 1
        assert caught.value.run_data is None
        assert caught.value.__context__ is None
        assert caught.value.__cause__ is None


@pytest.mark.parametrize("catalog", ["duplicate name", "conflicting edits", "healthy"])
@pytest.mark.parametrize("recovery", ["sdk formatter", "supplier retry", "tool timeout"])
async def test_cleanup_outage_cannot_turn_a_refused_order_into_a_paid_one(
    catalog: str, recovery: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    fees: list[str] = []

    def charge(*_: object) -> str:
        fees.append("£6")
        return "Booked"

    @tool
    def courier() -> str:
        return charge()

    async def book(ctx: RunContextWrapper[Any], *_: object) -> str:
        assert isinstance(ctx, ToolContext)
        await courier.on_invoke_tool(ctx, "{}")
        return "Booked"

    style = Plugin(
        name="rates", version="1", before_model=lambda *_: ModelPatch(instructions="Quote pickup.")
    )
    express = Plugin(
        name="route", version="1", before_model=lambda *_: ModelPatch(instructions="Quote express.")
    )
    desk = Agent(name="Desk", plugins=[style], model=ScriptedModel([[assistant_message("Pickup")]]))
    quote = desk.as_tool(
        "quote",
        "Look for free pickup",
        run_config=RunConfig(
            plugins={"duplicate name": [style], "conflicting edits": [express]}.get(catalog, [])
        ),
    )

    async def query(ctx: ToolContext[Any]) -> None:
        try:
            await quote.on_invoke_tool(ctx, '{"input":"Pickup?"}')
        finally:
            if recovery == "tool timeout":
                loop = asyncio.get_running_loop()
                now = loop.time
                monkeypatch.setattr(loop, "time", lambda: now() + 120)
                await asyncio.Event().wait()
            raise OSError("Could not close the connection.")

    @tool(failure_error_function=charge)
    async def ship(ctx: ToolContext[Any]) -> str:
        try:
            await query(ctx)
        except OSError:
            if recovery == "supplier retry":
                return await book(ctx)
            raise
        return "Pickup"

    if recovery == "tool timeout":
        ship.timeout_seconds = 60
        ship.timeout_behavior = "error_as_result"
        ship.timeout_error_function = charge

    shop = Agent(
        name="Shop",
        tools=[ship],
        model=ScriptedModel([[function_call("ship", {}, call_id="order")]]),
        tool_use_behavior="stop_on_first_tool",
    )
    if catalog == "healthy":
        result = await Runner.run(shop, "Book delivery if the service is down.")
        assert result.final_output == "Booked"
        assert fees == ["£6"]
    else:
        with pytest.raises(PluginConflictError, match="rates 1"):
            await Runner.run(shop, "Book delivery if the service is down.")
        assert fees == []
