import asyncio

from a2a.types import Part, Task, TaskState
from google.protobuf.struct_pb2 import Value

from .connection import warehouse


async def main() -> None:
    client = warehouse()
    modes = ["application/json"]
    task = await client.send_message("select warehouse", accepted_output_modes=modes)
    if isinstance(task, Task) and task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED:
        answer = Value()
        answer.struct_value.update({"site": "east"})
        result = await client.continue_task(
            [Part(data=answer)],
            task_id=task.id,
            context_id=task.context_id,
            accepted_output_modes=modes,
        )
        if isinstance(result, Task) and result.status.state == TaskState.TASK_STATE_COMPLETED:
            print(result.artifacts[0].parts[0].data.struct_value["available"])


if __name__ == "__main__":
    asyncio.run(main())
