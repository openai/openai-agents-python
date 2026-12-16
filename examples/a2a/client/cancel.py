import asyncio

from a2a.types import Task, TaskState

from .connection import warehouse


async def main() -> None:
    task = await warehouse().send_message("recount", return_immediately=True)
    if isinstance(task, Task):
        # A different worker can use these stored IDs with the same peer.
        client = warehouse()
        current = await client.get_task(task.id, context_id=task.context_id)
        print(TaskState.Name(current.status.state))
        if current.status.state == TaskState.TASK_STATE_WORKING:
            result = await client.cancel_task(task.id, context_id=task.context_id)
            print(TaskState.Name(result.status.state))


if __name__ == "__main__":
    asyncio.run(main())
