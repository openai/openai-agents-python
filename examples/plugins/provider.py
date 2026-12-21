"""Inspect two synthetic Responses requests and the plugin that changed one of them."""

from __future__ import annotations

import asyncio
import json
from dataclasses import asdict
from typing import Any

import httpx2
from example_turn_note import turn_note
from openai import AsyncOpenAI
from openai.types.responses import Response

from agents import Agent, OpenAIResponsesModel, PluginEvent, RunConfig, Runner
from agents.decorators import tool
from agents.testing import assistant_message, function_call


@tool
async def price() -> str:
    """Look up the unit price."""
    return "12 credits"


async def main() -> None:
    requests: list[dict[str, Any]] = []
    events: list[PluginEvent] = []

    async def provider(request: httpx2.Request) -> httpx2.Response:
        # Capture the serialized JSON body at the HTTP boundary. Never print authorization headers.
        requests.append(json.loads(request.content))
        turn = len(requests)
        output = (
            function_call("price", {}, call_id="call_price")
            if turn == 1
            else assistant_message("12 credits")
        )
        response = Response(
            id=f"resp_{turn}",
            created_at=0,
            model="simulated-shop",
            object="response",
            output=[output],
            parallel_tool_calls=False,
            tool_choice="auto",
            tools=[],
        )
        body = response.model_dump(mode="json", by_alias=True, exclude_none=True)
        return httpx2.Response(200, json=body)

    async with AsyncOpenAI(
        api_key="synthetic",
        base_url="https://provider.example.test/v1",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(provider)),
        max_retries=0,
    ) as client:
        model = OpenAIResponsesModel(model="simulated-shop", openai_client=client)
        agent = Agent(name="shop", instructions="Quote prices.", model=model, tools=[price])
        plugin = turn_note(1, "Call price once.")
        shop = agent.clone(plugins=[*agent.plugins, plugin])
        config = RunConfig(tracing_disabled=True, on_plugin_event=events.append)
        result = await Runner.run(shop, "How much?", run_config=config)

    first, second = requests
    assert first["instructions"] == "Quote prices.\nCall price once."
    assert second["instructions"] == shop.instructions == agent.instructions == "Quote prices."
    assert second["input"][-1]["output"] == result.final_output == "12 credits"
    assert first["model"] == second["model"] == model.model
    assert not agent.plugins
    (event,) = events
    assert (event.plugin_name, event.plugin_version) == (plugin.name, plugin.version)
    assert (event.turn, event.hook, event.action) == (1, "before_model", "patched")
    assert event.fields == ("append_instructions",)

    # Print full request bodies only with synthetic data.
    report = {
        "provider_requests": requests,
        "plugin_events": [asdict(event)],
        "final_output": result.final_output,
    }
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
