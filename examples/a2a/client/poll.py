import asyncio

from a2a.types import Task, TaskState

from .connection import warehouse


async def main() -> None:
    client = warehouse()
    task = await client.send_message("report", return_immediately=True)
    if isinstance(task, Task):
        for _ in range(5):
            if task.status.state != TaskState.TASK_STATE_WORKING:
                break
            await asyncio.sleep(0.1)
            task = await client.refresh_task(task)
        if task.status.state == TaskState.TASK_STATE_COMPLETED:
            print(task.artifacts[0].parts[0].text)
        else:
            print("Last observed state:", TaskState.Name(task.status.state))


if __name__ == "__main__":
    asyncio.run(main())
