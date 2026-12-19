"""Pause for local approval, replace the A2A executor, then resume a reservation."""

import argparse
import asyncio

from a2a.helpers import get_artifact_text
from a2a.server.context import ServerCallContext
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import Task, TaskState

from agents import Agent, RunConfig
from agents.extensions.a2a import A2AExecutor
from agents.testing import ScriptedModel, function_call
from agents.tracing import set_trace_provider
from agents.tracing.provider import DefaultTraceProvider
from examples.a2a.demo import LocalApprovals, local_handler, request, reserve


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reject", action="store_true", help="Reject the reservation locally.")
    args = parser.parse_args()
    model = ScriptedModel([[function_call("reserve", {"quantity": 2}, call_id="order-1")]])
    agent = Agent(
        name="Inventory", model=model, tools=[reserve], tool_use_behavior="stop_on_first_tool"
    )
    approvals = LocalApprovals(agent)
    store = InMemoryTaskStore()
    config = RunConfig(tracing_disabled=True)

    first = A2AExecutor(agent, approvals=approvals, run_config=config)
    async with local_handler(first, store) as handler:
        order = await handler.on_message_send(
            request("Reserve two blue mugs."), ServerCallContext()
        )
        assert isinstance(order, Task) and order.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
        print("Waiting for approval")

    # A new executor can use the same public task store and private checkpoint store.
    second = A2AExecutor(agent, approvals=approvals, run_config=config)
    async with local_handler(second, store) as handler:
        pending = await handler.on_message_send(
            request("Approved", task_id=order.id), ServerCallContext()
        )
        assert (
            isinstance(pending, Task)
            and pending.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
        )
        print("New worker still needs a local decision")

        approvals.decide(order.id, approve=not args.reject)
        done = await handler.on_message_send(
            request("Check decision", task_id=order.id), ServerCallContext()
        )
        assert isinstance(done, Task) and done.status.state == TaskState.TASK_STATE_COMPLETED
        print(get_artifact_text(done.artifacts[0]))


if __name__ == "__main__":
    set_trace_provider(DefaultTraceProvider())
    asyncio.run(main())
