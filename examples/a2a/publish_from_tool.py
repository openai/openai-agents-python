"""Publish complete reports while a tool runs, without exposing its return value."""

import asyncio
from dataclasses import dataclass

from a2a.helpers import new_text_artifact

from agents import Agent, RunConfig, RunContextWrapper
from agents.decorators import tool
from agents.extensions.a2a import A2AExecutor, A2APublisher, with_publisher
from agents.testing import ScriptedModel, function_call
from agents.tracing import set_trace_provider
from agents.tracing.provider import DefaultTraceProvider
from examples.a2a.progress import show_updates


@dataclass
class Job:
    publish: A2APublisher


@tool
async def export_stock(ctx: RunContextWrapper[Job]) -> str:
    for color, count in [("blue", 7), ("green", 2)]:
        await ctx.context.publish(f"Checking {color} mugs")
        await ctx.context.publish(new_text_artifact(color, f"{count} available"))
    return "Internal export finished"


async def main() -> None:
    model = ScriptedModel([[function_call("export_stock", {}, call_id="export")]])
    agent = Agent[Job](
        name="Inventory", model=model, tools=[export_stock], tool_use_behavior="stop_on_first_tool"
    )

    # Both reports are already public. There is no additional final artifact.
    executor = A2AExecutor(
        agent,
        run_config=RunConfig(tracing_disabled=True),
        prepare=lambda request: {"context": with_publisher(Job)},
        output_mapper=lambda result, request: [],
    )
    await show_updates(executor, "Export stock")


if __name__ == "__main__":
    set_trace_provider(DefaultTraceProvider())
    asyncio.run(main())
