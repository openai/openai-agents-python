"""Use a remote model's structured stock count to plan an order."""

import asyncio

from a2a.types import Task, TaskState
from pydantic import BaseModel, Field

from agents import Agent, ModelSettings, RunConfig, Runner
from agents.decorators import tool
from agents.extensions.a2a import A2AClient


class Stock(BaseModel):
    available: int = Field(ge=0, le=1_000_000)


class OrderPlan(BaseModel):
    available: int
    shortage: int


@tool(failure_error_function=None)
async def check_blue_mugs() -> int:
    """Ask the stock desk how many blue mugs are available."""
    client = A2AClient(
        rpc_url="http://127.0.0.1:8755/rpc",
        card_url="http://127.0.0.1:8755/.well-known/agent-card.json",
    )
    reply = await client.send_message(
        "Count blue mugs.", accepted_output_modes=["application/json"]
    )
    if not isinstance(reply, Task) or reply.status.state != TaskState.TASK_STATE_COMPLETED:
        raise RuntimeError("The stock desk did not complete the lookup")
    (artifact,) = reply.artifacts
    (part,) = artifact.parts
    if not part.HasField("data") or not part.data.HasField("struct_value"):
        raise RuntimeError("Expected a stock report")
    return Stock.model_validate(dict(part.data.struct_value)).available


async def main() -> None:
    buyer = Agent(
        name="Buyer",
        model="gpt-6.2-sol",
        instructions="Look up stock once. Report the available quantity and how many more we need.",
        tools=[check_blue_mugs],
        model_settings=ModelSettings(tool_choice="required", parallel_tool_calls=False),
        output_type=OrderPlan,
    )
    run = await Runner.run(
        buyer, "We need ten blue mugs.", run_config=RunConfig(tracing_disabled=True), max_turns=3
    )
    print(run.final_output.model_dump_json())


if __name__ == "__main__":
    asyncio.run(main())
