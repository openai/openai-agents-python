"""Require a weather lookup and choose how to use its result.

The agent has one tool, `get_weather`. Setting `tool_choice="required"` forces a lookup on the first turn.

- `default` sends the result back to the model. The SDK resets tool choice to automatic after the call, so the model can answer without another lookup.
- `first_tool` uses the first tool result as the final output.
- `custom` formats the weather data in Python and returns it as the final output.

Run any of these commands from the repository root.

    python -m examples.agent_patterns.forcing_tool_use -t default
    python -m examples.agent_patterns.forcing_tool_use -t first_tool
    python -m examples.agent_patterns.forcing_tool_use -t custom
"""

from __future__ import annotations

import asyncio
from typing import Any, Literal

from pydantic import BaseModel

from agents import (
    Agent,
    FunctionToolResult,
    ModelSettings,
    RunContextWrapper,
    Runner,
    ToolsToFinalOutputFunction,
    ToolsToFinalOutputResult,
)
from agents.decorators import tool
from examples.auto_mode import is_auto_mode


class Weather(BaseModel):
    city: str
    temperature_range: str
    conditions: str


@tool
def get_weather(city: str) -> Weather:
    print("[debug] get_weather called")
    return Weather(city=city, temperature_range="14-20C", conditions="Sunny with wind")


async def custom_tool_use_behavior(
    context: RunContextWrapper[Any], results: list[FunctionToolResult]
) -> ToolsToFinalOutputResult:
    weather: Weather = results[0].output
    return ToolsToFinalOutputResult(
        is_final_output=True, final_output=f"{weather.city} is {weather.conditions}."
    )


async def main(tool_use_behavior: Literal["default", "first_tool", "custom"] = "default"):
    if tool_use_behavior == "default":
        behavior: Literal["run_llm_again", "stop_on_first_tool"] | ToolsToFinalOutputFunction = (
            "run_llm_again"
        )
    elif tool_use_behavior == "first_tool":
        behavior = "stop_on_first_tool"
    elif tool_use_behavior == "custom":
        behavior = custom_tool_use_behavior

    agent = Agent(
        name="Weather agent",
        instructions="You are a helpful agent.",
        tools=[get_weather],
        tool_use_behavior=behavior,
        model_settings=ModelSettings(tool_choice="required"),
    )

    result = await Runner.run(agent, input="What's the weather in Tokyo?")
    print(result.final_output)


async def auto_demo() -> None:
    for behavior in ("default", "first_tool", "custom"):
        print(f"=== {behavior} ===")
        await main(behavior)
        print()


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Require a weather lookup before answering.")
    parser.add_argument(
        "-t",
        "--tool-use-behavior",
        type=str,
        default="default",
        choices=["default", "first_tool", "custom"],
        help=(
            "default lets the model answer after the lookup, first_tool returns the tool "
            "result directly, and custom formats the result in Python."
        ),
    )
    args = parser.parse_args()
    if is_auto_mode():
        asyncio.run(auto_demo())
    else:
        asyncio.run(main(args.tool_use_behavior))
