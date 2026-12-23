"""Ask for two different representations of the same structured response."""

import asyncio

from a2a.server.context import ServerCallContext
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import Task, TaskState
from pydantic import BaseModel

from agents import Agent, RunConfig
from agents.extensions.a2a import A2AExecutor
from agents.testing import ScriptedModel, assistant_message
from agents.tracing import set_trace_provider
from agents.tracing.provider import DefaultTraceProvider
from examples.a2a.demo import local_handler, request


class Stock(BaseModel):
    count: int


async def main() -> None:
    model = ScriptedModel([[assistant_message('{"count":7}')] for _ in range(2)])
    agent = Agent(name="Inventory", model=model, output_type=Stock)
    executor = A2AExecutor(agent, run_config=RunConfig(tracing_disabled=True))
    async with local_handler(executor, InMemoryTaskStore()) as handler:
        for mode in ("text/plain", "application/json"):
            query = request("Count blue mugs")
            query.configuration.accepted_output_modes.append(mode)
            task = await handler.on_message_send(query, ServerCallContext())
            assert isinstance(task, Task) and task.status.state == TaskState.TASK_STATE_COMPLETED
            part = task.artifacts[0].parts[0]
            print(part.media_type, "text" if part.HasField("text") else "data")


if __name__ == "__main__":
    set_trace_provider(DefaultTraceProvider())
    asyncio.run(main())
