"""Turn an attached UTF-8 picking list into structured model input."""

import asyncio

from a2a.helpers import new_raw_message
from a2a.server.context import ServerCallContext
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import Message, Role, SendMessageRequest, Task, TaskState

from agents import Agent, RunConfig, TResponseInputItem
from agents.extensions.a2a import A2AExecutor
from agents.testing import ScriptedModel, assistant_message
from agents.tracing import set_trace_provider
from agents.tracing.provider import DefaultTraceProvider
from examples.a2a.demo import local_handler


def picking_list(message: Message) -> list[TResponseInputItem]:
    (part,) = message.parts
    if part.media_type != "text/plain" or not part.raw:
        raise ValueError("Expected one text attachment")
    return [
        {"role": "user", "content": line} for line in part.raw.decode().splitlines() if line.strip()
    ]


async def main() -> None:
    model = ScriptedModel([[assistant_message("Both items are available.")]])
    executor = A2AExecutor(
        Agent(name="Inventory", model=model),
        input_mapper=picking_list,
        run_config=RunConfig(tracing_disabled=True),
    )
    message = new_raw_message(
        b"blue mugs\ngreen mugs", filename="order.txt", media_type="text/plain", role=Role.ROLE_USER
    )
    async with local_handler(executor, InMemoryTaskStore()) as handler:
        task = await handler.on_message_send(
            SendMessageRequest(message=message), ServerCallContext()
        )
        assert isinstance(task, Task) and task.status.state == TaskState.TASK_STATE_COMPLETED
        assert model.last_call
        print(model.last_call.input)


if __name__ == "__main__":
    set_trace_provider(DefaultTraceProvider())
    asyncio.run(main())
