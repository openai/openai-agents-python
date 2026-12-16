"""Provide application data to a tool without adding it to the model input."""

import asyncio
from dataclasses import dataclass

from a2a.server.agent_execution import RequestContext

from agents import Agent, RunConfig, RunContextWrapper
from agents.decorators import tool
from agents.extensions.a2a import A2AExecutor, A2ARunOptions
from agents.testing import ScriptedModel, function_call
from agents.tracing import set_trace_provider
from agents.tracing.provider import DefaultTraceProvider
from examples.a2a.progress import show_updates


@dataclass
class Warehouse:
    location: str


def prepare(request: RequestContext) -> A2ARunOptions[Warehouse]:
    # A real application could look up the authenticated user's preferred store.
    return {"context": Warehouse(location="Central")}


@tool
async def pickup(ctx: RunContextWrapper[Warehouse]) -> str:
    return f"Pickup at {ctx.context.location}."


async def main() -> None:
    model = ScriptedModel([[function_call("pickup", {}, call_id="store")]])
    agent = Agent[Warehouse](
        name="Inventory", model=model, tools=[pickup], tool_use_behavior="stop_on_first_tool"
    )
    executor = A2AExecutor(agent, run_config=RunConfig(tracing_disabled=True), prepare=prepare)
    await show_updates(executor, "Where can I collect my order?")


if __name__ == "__main__":
    set_trace_provider(DefaultTraceProvider())
    asyncio.run(main())
