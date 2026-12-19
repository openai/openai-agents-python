"""Retry an approval lookup that failed before consuming the decision."""

import asyncio
from typing import Any

from a2a.helpers import get_artifact_text, get_message_text
from a2a.server.agent_execution import RequestContext
from a2a.server.context import ServerCallContext
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import Task, TaskState

from agents import Agent, RunConfig, RunState
from agents.extensions.a2a import A2AExecutor, A2ARetryableResumeError
from agents.testing import ScriptedModel, function_call
from agents.tracing import set_trace_provider
from agents.tracing.provider import DefaultTraceProvider
from examples.a2a.demo import LocalApprovals, local_handler, request, reserve


class Approvals(LocalApprovals):
    available = False

    async def claim(self, request: RequestContext) -> RunState[Any, Any] | None:
        if not self.available:
            # The store is offline. No claim was attempted.
            raise A2ARetryableResumeError("Decision store unavailable")
        return await super().claim(request)


async def main() -> None:
    model = ScriptedModel([[function_call("reserve", {"quantity": 2}, call_id="order")]])
    agent = Agent(
        name="Inventory", model=model, tools=[reserve], tool_use_behavior="stop_on_first_tool"
    )
    decisions = Approvals(agent)
    executor = A2AExecutor(agent, approvals=decisions, run_config=RunConfig(tracing_disabled=True))
    async with local_handler(executor, InMemoryTaskStore()) as handler:
        order = await handler.on_message_send(request("Reserve two mugs"), ServerCallContext())
        assert isinstance(order, Task) and order.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
        decisions.decide(order.id, approve=True)

        waiting = await handler.on_message_send(
            request("Check", task_id=order.id), ServerCallContext()
        )
        assert (
            isinstance(waiting, Task)
            and waiting.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
        )
        print(get_message_text(waiting.status.message))

        decisions.available = True
        done = await handler.on_message_send(
            request("Check again", task_id=order.id), ServerCallContext()
        )
        assert isinstance(done, Task) and done.status.state == TaskState.TASK_STATE_COMPLETED
        print(get_artifact_text(done.artifacts[0]))


if __name__ == "__main__":
    set_trace_provider(DefaultTraceProvider())
    asyncio.run(main())
