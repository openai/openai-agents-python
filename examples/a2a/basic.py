"""Send one request to a local agent using the official A2A handler."""

import asyncio

from a2a.helpers import get_artifact_text
from a2a.server.context import ServerCallContext
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import Task, TaskState

from agents import Agent, RunConfig
from agents.extensions.a2a import A2AExecutor
from agents.testing import ScriptedModel, assistant_message
from agents.tracing import set_trace_provider
from agents.tracing.provider import DefaultTraceProvider
from examples.a2a.demo import local_handler, request


async def main() -> None:
    model = ScriptedModel([[assistant_message("Seven blue mugs available.")]])
    agent = Agent(name="Inventory", model=model)
    executor = A2AExecutor(agent, run_config=RunConfig(tracing_disabled=True))

    async with local_handler(executor, InMemoryTaskStore()) as handler:
        task = await handler.on_message_send(request("Check blue mugs"), ServerCallContext())
        assert isinstance(task, Task) and task.status.state == TaskState.TASK_STATE_COMPLETED
        print(get_artifact_text(task.artifacts[0]))


if __name__ == "__main__":
    set_trace_provider(DefaultTraceProvider())
    asyncio.run(main())
