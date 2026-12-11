"""Cancel a slow recount while a second request completes."""

import asyncio

from a2a.types import Task, TaskState
from a2a.utils.constants import TERMINAL_TASK_STATES

from agents.extensions.a2a import A2AError
from examples.a2a.client import check_stock
from examples.a2a.connection import connect_over_http, warehouse


async def main() -> None:
    async with warehouse(use_http=connect_over_http()) as client:
        task = await client.send_message("recount blue mugs", return_immediately=True)
        if not isinstance(task, Task):
            raise RuntimeError("Expected a recount task")
        context_id = task.context_id or None
        current = await client.get_task(task.id, context_id=context_id)
        print("Recount", task.id, TaskState.Name(current.status.state))

        # A quick lookup can complete while the recount is still running.
        print("Green mugs available", await check_stock(client, "green mugs"))
        current = await client.get_task(task.id, context_id=context_id)
        if current.status.state in (TaskState.TASK_STATE_SUBMITTED, TaskState.TASK_STATE_WORKING):
            try:
                current = await client.cancel_task(task.id, context_id=context_id)
            except A2AError:
                # The recount may have completed while cancellation was in flight.
                current = await client.get_task(task.id, context_id=context_id)
                if current.status.state not in TERMINAL_TASK_STATES:
                    raise
        print("Recount", task.id, TaskState.Name(current.status.state))


if __name__ == "__main__":
    asyncio.run(main())
