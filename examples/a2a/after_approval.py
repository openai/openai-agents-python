"""Check the order record after an approved reservation loses its confirmation."""

import asyncio

from a2a.server.context import ServerCallContext
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import Task, TaskState

from agents import Agent, RunConfig, RunContextWrapper
from agents.decorators import tool
from agents.extensions.a2a import A2AExecutor
from agents.testing import ScriptedModel, function_call
from agents.tracing import set_trace_provider
from agents.tracing.provider import DefaultTraceProvider
from examples.a2a.demo import LocalApprovals, local_handler, request


async def main() -> None:
    # The application knows which order belongs to this customer.
    order_id = "order-7"
    warehouse: dict[str, int] = {}

    @tool(needs_approval=True, failure_error_function=None)
    async def reserve(ctx: RunContextWrapper[str], quantity: int) -> str:
        warehouse[ctx.context] = quantity
        raise ConnectionError("The warehouse did not return a receipt.")

    model = ScriptedModel([[function_call("reserve", {"quantity": 2}, call_id="reservation")]])
    agent = Agent[str](name="Inventory", model=model, tools=[reserve])
    decisions = LocalApprovals(agent)
    executor = A2AExecutor(
        agent,
        run_config=RunConfig(tracing_disabled=True),
        prepare=lambda request: {"context": order_id},
        approvals=decisions,
    )
    async with local_handler(executor, InMemoryTaskStore()) as handler:
        order = await handler.on_message_send(request("Reserve two mugs"), ServerCallContext())
        assert isinstance(order, Task) and order.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
        decisions.decide(order.id, approve=True)
        result = await handler.on_message_send(
            request("Check decision", task_id=order.id), ServerCallContext()
        )
        assert isinstance(result, Task) and result.status.state == TaskState.TASK_STATE_FAILED
        print(TaskState.Name(result.status.state))

    # Reconcile the original order before considering another request.
    print(f"The warehouse reserved {warehouse[order_id]} mugs for {order_id}.")


if __name__ == "__main__":
    set_trace_provider(DefaultTraceProvider())
    asyncio.run(main())
