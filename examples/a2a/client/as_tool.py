import asyncio
from typing import Literal

from a2a.types import Message

from agents import Agent, ModelSettings, RunConfig, Runner
from agents.decorators import tool

from .connection import warehouse


@tool
async def check_stock(color: Literal["blue", "green"]) -> str:
    """Check how many mugs of this color are available."""
    reply = await warehouse().send_message(f"{color} mugs")
    if isinstance(reply, Message):
        count = reply.parts[0].text
        if count.isascii() and count.isdecimal() and len(count) <= 6:
            return f"{count} mugs available"
    return "Stock unavailable"


async def main() -> None:
    agent = Agent(
        name="Inventory",
        model="gpt-6.2-sol",
        model_settings=ModelSettings(tool_choice="required"),
        tools=[check_stock],
        tool_use_behavior="stop_on_first_tool",
    )
    result = await Runner.run(agent, "Count blue mugs", run_config=RunConfig(tracing_disabled=True))
    print(result.final_output)


if __name__ == "__main__":
    asyncio.run(main())
