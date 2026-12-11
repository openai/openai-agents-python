"""Ask another agent for a stock count directly from Python."""

import asyncio

from a2a.helpers.proto_helpers import get_data_parts
from a2a.types import Task, TaskState
from pydantic import BaseModel, Field

from agents.extensions.a2a import A2AClient
from examples.a2a.connection import connect_over_http, warehouse


class StockResult(BaseModel):
    product: str
    available: int = Field(ge=0)


async def check_stock(client: A2AClient, product: str) -> int:
    """Read only the expected data part from this service's completed task."""
    reply = await client.send_message(product)
    if not isinstance(reply, Task) or reply.status.state != TaskState.TASK_STATE_COMPLETED:
        raise RuntimeError("The warehouse did not return a completed task")
    (artifact,) = reply.artifacts
    (data,) = get_data_parts(artifact.parts)
    stock = StockResult.model_validate(data)
    if stock.product != product:
        raise ValueError("Unexpected product in warehouse reply")
    return stock.available


async def main() -> None:
    async with warehouse(use_http=connect_over_http()) as client:
        print("Blue mugs available", await check_stock(client, "blue mugs"))


if __name__ == "__main__":
    asyncio.run(main())
