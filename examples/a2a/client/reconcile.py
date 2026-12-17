import asyncio
import json

import httpx2
from a2a.types import Task, TaskState

from agents.extensions.a2a import A2AClient, A2AError

from .connection import BASE_URL, warehouse


async def lose_cancel_reply(response: httpx2.Response) -> None:
    # Simulate a read failure after the demo peer has accepted the cancellation.
    if json.loads(response.request.content)["method"] == "CancelTask":
        await response.aclose()
        raise httpx2.ReadError("Lost the cancellation reply")


async def main() -> None:
    client = warehouse()
    task = await client.send_message("recount", return_immediately=True)
    if not isinstance(task, Task):
        return

    async with httpx2.AsyncClient(
        event_hooks={"response": [lose_cancel_reply]}, trust_env=False
    ) as http:
        worker = A2AClient(
            rpc_url=f"{BASE_URL}/rpc", card=await client.discover(), http_client=http
        )
        try:
            current = await worker.cancel_task(task.id, context_id=task.context_id)
        except A2AError as error:
            if not error.outcome_unknown:
                raise
            print("Outcome unknown:", error.reason)
            current = await client.refresh_task(task)
        print("Observed:", TaskState.Name(current.status.state))


if __name__ == "__main__":
    asyncio.run(main())
