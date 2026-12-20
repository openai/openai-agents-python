"""Cancel a running task and observe the terminal event on its original stream."""

import asyncio

from a2a.server.context import ServerCallContext
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import CancelTaskRequest, TaskState, TaskStatusUpdateEvent

from agents import Agent, RunConfig
from agents.extensions.a2a import A2AExecutor
from agents.testing import ModelCall, ModelStep, ScriptedModel, assistant_message
from agents.tracing import set_trace_provider
from agents.tracing.provider import DefaultTraceProvider
from examples.a2a.demo import local_handler, request


async def recount(call: ModelCall) -> ModelStep:
    # Simulate a long inventory check so we can cancel it while it is running.
    await asyncio.sleep(10)
    return ModelStep(output=[assistant_message("Recount finished.")])


async def main() -> None:
    model = ScriptedModel([ModelStep.respond(recount)])
    executor = A2AExecutor(
        Agent(name="Inventory", model=model), run_config=RunConfig(tracing_disabled=True)
    )
    async with local_handler(executor, InMemoryTaskStore()) as handler:
        async for event in handler.on_message_send_stream(
            request("Recount blue mugs."), ServerCallContext()
        ):
            if not isinstance(event, TaskStatusUpdateEvent):
                continue
            print(event.task_id, TaskState.Name(event.status.state))
            if event.status.state == TaskState.TASK_STATE_WORKING:
                await handler.on_cancel_task(
                    CancelTaskRequest(id=event.task_id), ServerCallContext()
                )


if __name__ == "__main__":
    set_trace_provider(DefaultTraceProvider())
    asyncio.run(main())
