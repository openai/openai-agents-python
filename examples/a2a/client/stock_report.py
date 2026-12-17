import asyncio

from pydantic import BaseModel

from agents import Agent, ModelSettings, RunConfig, Runner

from .as_tool import check_stock


class StockReport(BaseModel):
    color: str
    available: int
    shortage: int


async def main() -> None:
    agent = Agent(
        name="Stock planner",
        model="gpt-6.2-sol",
        instructions="Check stock first. Then report the color, available units and missing units.",
        tools=[check_stock],
        model_settings=ModelSettings(tool_choice="required", parallel_tool_calls=False),
        output_type=StockReport,
    )
    result = await Runner.run(
        agent, "We need 8 green mugs.", run_config=RunConfig(tracing_disabled=True), max_turns=3
    )
    print(result.final_output.model_dump_json())


if __name__ == "__main__":
    asyncio.run(main())
