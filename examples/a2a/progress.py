"""Report tool progress using run hooks without changing the tool."""

import asyncio

from a2a.helpers import get_artifact_text, get_message_text, new_text_artifact
from a2a.server.context import ServerCallContext
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import TaskArtifactUpdateEvent, TaskState, TaskStatusUpdateEvent

from agents import Agent, RunConfig, RunContextWrapper, RunHooks, Tool
from agents.decorators import tool
from agents.extensions.a2a import A2AExecutor, A2APublisher, with_publisher
from agents.testing import ScriptedModel, assistant_message, function_call
from agents.tracing import set_trace_provider
from agents.tracing.provider import DefaultTraceProvider
from examples.a2a.demo import local_handler, request


@tool
async def lookup() -> str:
    return "Seven mugs on shelf A4"


class Progress(RunHooks[None]):
    def __init__(self, publish: A2APublisher):
        self.publish = publish

    async def on_tool_start(
        self, context: RunContextWrapper[None], agent: Agent[None], tool: Tool
    ) -> None:
        await self.publish("Checking stock")

    async def on_tool_end(
        self,
        context: RunContextWrapper[None],
        agent: Agent[None],
        tool: Tool,
        result: object,
    ) -> None:
        await self.publish(new_text_artifact("Receipt", "Stock check performed"))


async def show_updates(executor: A2AExecutor, text: str) -> None:
    """Display the public event stream from an in-memory A2A service."""
    async with local_handler(executor, InMemoryTaskStore()) as handler:
        async for event in handler.on_message_send_stream(request(text), ServerCallContext()):
            if isinstance(event, TaskStatusUpdateEvent):
                print(TaskState.Name(event.status.state), get_message_text(event.status.message))
                if event.status.state == TaskState.TASK_STATE_FAILED:
                    raise RuntimeError("Task failed")
            elif isinstance(event, TaskArtifactUpdateEvent):
                print(event.artifact.name, get_artifact_text(event.artifact))


async def main() -> None:
    model = ScriptedModel(
        [[function_call("lookup", {}, call_id="check")], [assistant_message("Seven available.")]]
    )
    agent = Agent[None](name="Inventory", model=model, tools=[lookup])

    executor = A2AExecutor(
        agent,
        run_config=RunConfig(tracing_disabled=True),
        prepare=lambda request: {"hooks": with_publisher(Progress)},
    )
    await show_updates(executor, "Check blue mugs")


if __name__ == "__main__":
    set_trace_provider(DefaultTraceProvider())
    asyncio.run(main())
