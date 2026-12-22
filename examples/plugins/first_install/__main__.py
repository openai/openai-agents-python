"""Inspect what a local Responses endpoint receives after the shop's final filter."""

import argparse
import asyncio
import json
from dataclasses import replace

import httpx2
from example_turn_note import turn_note
from openai import AsyncOpenAI
from openai.types.responses import Response, ResponseOutputItem

from agents import Agent, OpenAIResponsesModel, RunConfig, Runner
from agents.decorators import tool
from agents.plugins import PluginConflictError
from agents.run_config import CallModelData, ModelInputData
from agents.testing import assistant_message, function_call
from agents.tracing import set_trace_provider
from agents.tracing.provider import DefaultTraceProvider


async def checkout(approved: Agent[None], settings: RunConfig, visit: str) -> str:
    note = turn_note(2, "Use dollars.")
    purchases = [note]
    if visit != "without-receipt":
        from receipt_style import amount_first

        purchases.insert(0, amount_first)
    if visit == "conflict":
        purchases.append(note)
    config = replace(settings, plugins=[*settings.plugins, *purchases])
    result = await Runner.run(approved, "What did I pay?", run_config=config)
    return result.final_output_as(str)


def shop_filter(call: CallModelData[None]) -> ModelInputData:
    data = call.model_data
    return replace(data, instructions=(data.instructions or "").removesuffix("\nUse dollars."))


async def try_at_shop(visit: str) -> None:
    requests: list[str] = []
    reads: list[str] = []
    base = "Write receipts."

    @tool(is_enabled=lambda ctx, agent: agent is approved)
    def price(item: str) -> int:
        reads.append(item)
        return {"mug": 4, "pen": 2}[item]

    def endpoint(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        requests.append(body["instructions"])
        cart = ["mug", "pen"]
        prices = [
            int(i["output"]) for i in body["input"] if i.get("type") == "function_call_output"
        ]
        reply: ResponseOutputItem
        if len(prices) < len(cart):
            item = cart[len(prices)]
            reply = function_call("price", {"item": item}, call_id=f"{item}-price")
        else:
            reply = assistant_message(f"Total ${sum(prices)}.")

        response = Response(
            id=f"resp_{len(requests)}",
            created_at=0,
            model="shop",
            object="response",
            output=[reply],
            parallel_tool_calls=False,
            tool_choice="auto",
            tools=[],
        )
        return httpx2.Response(200, json=response.model_dump(mode="json", exclude_none=True))

    async with AsyncOpenAI(
        api_key="synthetic",
        base_url="https://shop.invalid/v1",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(endpoint)),
    ) as client:
        approved: Agent[None] = Agent(
            name="Supplier",
            instructions=base,
            model=OpenAIResponsesModel(model="shop", openai_client=client),
            tools=[price],
        )
        settings = RunConfig(
            tracing_disabled=True, call_model_input_filter=shop_filter if visit == "app" else None
        )
        try:
            receipt = await checkout(approved, settings, visit)
        except PluginConflictError as err:
            if visit != "conflict" or requests or reads:
                raise
            print(err)
            print("Provider calls and price lookups both stayed at zero.")
            return

    if visit == "conflict":
        raise SystemExit("Expected the conflict to stop the first request.")
    receipt_style = base if visit == "without-receipt" else f"{base}\nPut the amount first."
    second_request = receipt_style if visit == "app" else f"{receipt_style}\nUse dollars."
    if requests != [receipt_style, second_request, receipt_style]:
        raise SystemExit(f"The local endpoint received unexpected instructions: {requests!r}")
    if reads != ["mug", "pen"] or receipt != "Total $6.":
        raise SystemExit("Expected prices for a mug and a pen, and a $6 receipt.")
    print(f"Request 2 received\n{requests[1]}\n\nReceipt\n{receipt}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "visit", nargs="?", default="both", choices=["both", "app", "conflict", "without-receipt"]
    )
    args = parser.parse_args()
    # Run this offline check without creating an HTTP trace exporter.
    set_trace_provider(DefaultTraceProvider())
    asyncio.run(try_at_shop(args.visit))
