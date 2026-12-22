# Calling remote agents with A2A

Use [`A2AClient`](../ref/extensions/a2a/client.md#agents.extensions.a2a.client.A2AClient) to call a remote agent from Python. You can make a request directly or expose a specific operation to a local agent through a [function tool](#call-a-remote-agent-from-a-tool).

## Quickstart

[Install the A2A extension](index.md#install-the-extension). For this local demo, use [uv](https://docs.astral.sh/uv/) from the root of the [Agents SDK repository](https://github.com/openai/openai-agents-python). Start the [example warehouse](executor.md#quickstart) in one terminal. The demo runs on loopback without authentication. Use only local test data.

```bash
uv run --extra a2a --with uvicorn python -m uvicorn examples.a2a.server:create_app --factory --host 127.0.0.1 --port 8765
```

Save this code as `lookup.py` in the repository root. The warehouse accepts a product name and returns a task with one JSON stock report. Check the task status before reading the report.

```python
import asyncio

from a2a.helpers import get_data_parts, get_message_text
from a2a.types import Message, TaskState
from pydantic import BaseModel, Field

from agents.extensions.a2a import A2AClient


class Stock(BaseModel):
    product: str
    available: int = Field(ge=0)


client = A2AClient(
    rpc_url="http://127.0.0.1:8765/rpc",
    card_url="http://127.0.0.1:8765/.well-known/agent-card.json",
)


async def main():
    reply = await client.send_message("blue mugs", accepted_output_modes=["application/json"])
    if isinstance(reply, Message):
        print(get_message_text(reply))
    elif reply.status.state == TaskState.TASK_STATE_COMPLETED:
        report = Stock.model_validate(get_data_parts(reply.artifacts[0].parts)[0])
        print(f"{report.product}: {report.available} available")
    else:
        print(reply.id, TaskState.Name(reply.status.state))


if __name__ == "__main__":
    asyncio.run(main())
```

In a second terminal at the repository root, run `uv run --extra a2a python lookup.py`. You should see `blue mugs: 7 available`. Keep the service running for the next examples. Stop it with Ctrl+C when you finish.

## Discover an agent

An [Agent Card](https://a2a-protocol.org/v1.0.0/topics/agent-discovery/) advertises the service's skills, interfaces, and capabilities. Get the endpoint URLs from a trusted source. With `card_url`, the client retrieves the card before each RPC and checks that it advertises the configured A2A 1.0 JSON-RPC endpoint. You can also inspect it explicitly.

The following snippets use the definitions from `lookup.py`. Run statements that use `await` inside `main()`.

```python
card = await client.discover()
print(card.name, [skill.id for skill in card.skills])
```

The warehouse advertises the `inventory` skill. Treat card text as remote data. Keep the choice of endpoint and credentials in application code. To reuse a trusted snapshot, pass `card=card` instead of `card_url` when constructing a new client. Replace that client when you refresh the snapshot.

## Send a message and read the result

[`send_message()`](../ref/extensions/a2a/client.md#agents.extensions.a2a.client.A2AClient.send_message) implements the protocol's [Send Message](https://a2a-protocol.org/v1.0.0/specification/#311-send-message) operation. Pass text or a sequence of `Part` objects. Use a data part for a JSON value. Sending a JSON string creates a text part.

`accepted_output_modes` describes the formats you can read. Check the returned parts against the service's contract before using them. The quickstart expects a single data part from this specific warehouse. Other services can return multiple artifacts or reply directly.

| Response | Next step |
| --- | --- |
| `Message` | Read the message parts. There may be no task to poll. |
| `Task` in `SUBMITTED` or `WORKING` | Keep the task ID and [check for updates](#monitor-and-cancel-tasks). |
| `Task` in `INPUT_REQUIRED` | Check what the service needs and [continue the task](#respond-to-an-input-request). |
| `Task` in `AUTH_REQUIRED` | Follow the service's authentication flow. Keep credentials out of messages. |
| `Task` in `COMPLETED` | Read the artifacts. |
| `Task` in `FAILED`, `REJECTED`, or `CANCELED` | Handle the terminal outcome. A successful RPC can return an unsuccessful task. |

## Continue a conversation

To ask about another product, send a new message with the previous `context_id`. The warehouse creates another task. The service decides what history it retains for that context.

```python
first = await client.send_message("blue mugs")
if first.context_id:
    second = await client.send_message("green mugs", context_id=first.context_id)
    print(second.context_id == first.context_id)
```

A context ID can be absent. Store any IDs you keep with the service and authenticated user that own them. See [Multi-Turn Interactions](https://a2a-protocol.org/v1.0.0/specification/#34-multi-turn-interactions) and [server-side conversation history](executor.md#maintain-conversation-history).

## Respond to an input request

When a service asks for more information on an existing task, use [`continue_task()`](../ref/extensions/a2a/client.md#agents.extensions.a2a.client.A2AClient.continue_task). It calls `GetTask` to check for `INPUT_REQUIRED`, then sends a new message with the task ID. Another caller can change the task between those operations. Coordinate concurrent replies in your application.

For example, a service might ask which warehouse to search. This function answers with a structured part when your application has verified that the task is waiting for a site selection.

```python
from a2a.types import Part, Task
from google.protobuf.struct_pb2 import Value


async def select_site(peer: A2AClient, task: Task):
    site = Value()
    site.struct_value.update({"site": "east"})
    return await peer.continue_task(
        [Part(data=site)],
        task_id=task.id,
        context_id=task.context_id or None,
        accepted_output_modes=["application/json"],
    )
```

Try [the structured input example](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/client/structured.py) with its [separate demo service on port 8754](https://github.com/openai/openai-agents-python/tree/main/examples/a2a/client). The quickstart service on port 8765 never asks for a site. A service using [Executor approvals](executor.md#handle-approvals-and-resume-tasks) can also report `INPUT_REQUIRED`. In that case a follow-up checks for a decision made by the service's application.

## Monitor and cancel tasks

For long operations, request an early response with `return_immediately=True`. The service may already have finished. Use `refresh_task()` with a task from the same peer, or `get_task()` with stored IDs. Both perform a single [Get Task](https://a2a-protocol.org/v1.0.0/specification/#313-get-task) operation.

The quickstart service simulates a slow recount. This example checks its status for up to three polling intervals and then requests cancellation if the recount is still active.

```python
from a2a.types import Task

reply = await client.send_message("recount blue mugs", return_immediately=True)
active = {TaskState.TASK_STATE_SUBMITTED, TaskState.TASK_STATE_WORKING}
if isinstance(reply, Task):
    for _ in range(3):
        if reply.status.state not in active:
            break
        await asyncio.sleep(0.5)
        reply = await client.refresh_task(reply)
    if reply.status.state in active:
        reply = await client.cancel_task(reply.id, context_id=reply.context_id or None)
    print(TaskState.Name(reply.status.state))
```

Only [`cancel_task()`](../ref/extensions/a2a/client.md#agents.extensions.a2a.client.A2AClient.cancel_task) sends [Cancel Task](https://a2a-protocol.org/v1.0.0/specification/#315-cancel-task). Check the returned state. Work may finish before the request arrives. A local timeout or cancellation does not ask the service to stop.

## Call a remote agent from a tool

Give the model a narrow operation. Keep the service URL and authorization in your application. This tool uses the quickstart's `client` and `Stock` definitions and returns only a validated count for the requested product.

```python
from typing import Literal

from agents import Agent
from agents.decorators import tool


@tool
async def check_stock(color: Literal["blue", "green"]) -> int:
    """Return the available mug count for the selected color."""
    product = f"{color} mugs"
    reply = await client.send_message(product, accepted_output_modes=["application/json"])
    if isinstance(reply, Message) or reply.status.state != TaskState.TASK_STATE_COMPLETED:
        raise ValueError("No completed stock report")
    report = Stock.model_validate(get_data_parts(reply.artifacts[0].parts)[0])
    if report.product != product:
        raise ValueError("Unexpected product")
    return report.available


buyer = Agent(name="Buyer", tools=[check_stock])
```

See [the tool example](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/client/as_tool.py) for a full run against the separate demo service. Running the buyer with a live model requires an OpenAI API key and incurs usage charges.

## Configure authentication and HTTP clients

Use HTTPS in production. For private services, supply an `httpx2.AsyncClient` as `http_client` for RPC credentials. Card retrieval is anonymous by default. If it requires authentication, use a separate `card_http_client`. Scope credentials to the intended endpoint, disable retries and authentication flows that replay requests, and close both clients after use. See [authenticated discovery](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/client/authenticated.py).

## Handle errors and uncertain outcomes

Catch [`A2AError`](../ref/extensions/a2a/client.md#agents.extensions.a2a.client.A2AError) for exchange failures. Use `reason` to classify the failure and `outcome_unknown` to decide whether to check for side effects. For example, a timeout can occur after a warehouse accepts a reservation.

- If you know the task ID, call `get_task(task_id, context_id=context_id)` on the same client and reconcile the result with your application. A task still waiting for input does not prove that the previous request was lost.
- If the first reply never arrived, use the service's own request lookup if available. Otherwise, pause for manual reconciliation. Reusing a `message_id` alone cannot prevent a duplicate reservation.
- If your caller was canceled, check the task in a separate operation. The client propagates cancellation and never automatically retries the request.

See [recovery after a lost response](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/client/reconcile.py) and the [client API reference](../ref/extensions/a2a/client.md) for deadlines, limits, and error reasons.
