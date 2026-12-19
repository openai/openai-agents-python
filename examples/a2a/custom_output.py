"""Publish two client-facing artifacts from one structured result."""

import asyncio

from a2a.helpers import get_artifact_text, get_data_parts, new_data_artifact, new_text_artifact
from a2a.server.agent_execution import RequestContext
from a2a.server.context import ServerCallContext
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import Artifact, Task, TaskState
from pydantic import BaseModel

from agents import Agent, RunConfig, RunResult
from agents.extensions.a2a import A2AExecutor
from agents.testing import ScriptedModel, assistant_message
from agents.tracing import set_trace_provider
from agents.tracing.provider import DefaultTraceProvider
from examples.a2a.demo import local_handler, request


class Stock(BaseModel):
    available: int
    shelf: str


def render_summary(count: int) -> str:
    return f"{count} available"


async def public_stock(result: RunResult, request: RequestContext) -> list[Artifact]:
    stock = result.final_output_as(Stock)
    # Render the report off the event loop, keeping the shelf location private.
    summary = await asyncio.to_thread(render_summary, stock.available)
    return [
        new_text_artifact("Summary", summary, media_type="text/plain"),
        new_data_artifact("Stock", {"available": stock.available}, media_type="application/json"),
    ]


async def main() -> None:
    model = ScriptedModel([[assistant_message('{"available":7,"shelf":"A4"}')]])
    agent = Agent(name="Inventory", model=model, output_type=Stock)
    executor = A2AExecutor(
        agent, output_mapper=public_stock, run_config=RunConfig(tracing_disabled=True)
    )
    async with local_handler(executor, InMemoryTaskStore()) as handler:
        task = await handler.on_message_send(request("Check blue mugs"), ServerCallContext())
        assert isinstance(task, Task) and task.status.state == TaskState.TASK_STATE_COMPLETED
        summary, data = task.artifacts
        print(get_artifact_text(summary))
        print(get_data_parts(data.parts)[0])


if __name__ == "__main__":
    set_trace_provider(DefaultTraceProvider())
    asyncio.run(main())
