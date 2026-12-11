# Call a remote agent from a function tool

Use `A2AClient` to send text to a remote agent over Agent2Agent (A2A) 1.0 JSON-RPC. Your application chooses the remote agent (the peer) and credentials. A function tool controls what the model can ask and see.

## Run the inventory example

From the root of this checkout, run the following command with [uv](https://docs.astral.sh/uv/).

```sh
uv run python examples/tools/a2a.py
```

You should see `7 blue mugs are available.` A scripted model calls `check_stock` with a product name. The tool checks the peer's Agent Card, which lists its endpoints. It sends an HTTP request to the local inventory agent and returns the answer. The example needs no API key or extra package. See [the complete v0 agent and local peer](a2a.py).

## Check work that takes longer than one request

A normal send waits until the peer finishes or needs input or authorization. If the work can outlast the client's deadline (10 seconds by default), set `return_immediately=True`. You can still receive a direct `A2AMessage`. An `A2ATask` has a task ID, a status, and sometimes a conversation ID (`contextId`). Both reply types preserve the peer's dictionary keys.

Run the same tool with the background option.

```sh
uv run python examples/tools/a2a.py --background
```

The local peer returns a task without a context ID and finishes on the first status check. You should see the following output.

```text
The inventory request is pending.
TASK_STATE_WORKING
TASK_STATE_COMPLETED
7 blue mugs are available.
```

The tool uses `isinstance(reply, A2ATask)` to recognize a task. It keeps unfinished tasks in a list for this run and returns a short acknowledgment. The run ends before the application calls `await inventory.refresh_task(task)`. Each call checks progress once.

A real peer can take longer. The client waits for the peer to acknowledge the send. Your application decides when to check progress and how to notify the user when work finishes.

## Connect your own peer

For a public Agent Card and a private RPC endpoint, set `INVENTORY_TOKEN` in your application's environment. In [a2a.py](a2a.py), replace the `with local_inventory()` block inside `main()` with the following code. Use the HTTPS URLs your application approves. Adapt `stock_answer` to the peer's response format. Save unfinished task IDs before you check progress.

```python
import os

inventory = A2AClient(
    rpc_url="https://inventory.example.com/a2a",
    card_url="https://inventory.example.com/.well-known/agent-card.json",
    rpc_token_provider=lambda: os.environ["INVENTORY_TOKEN"],
)
answer, pending = await run_agent(inventory, background=background)
print(answer)
```

The card must list the exact RPC URL for A2A 1.0 JSON-RPC. The client accepts numeric patch versions such as `1.0.1`. It rejects interfaces that require a tenant and cards that require an extension.

The card URL must share the RPC URL's scheme, host, and port. If you already have a trusted card, pass its bytes as `card_json` instead of `card_url`. If the card requires a bearer token, supply a separate `card_token_provider`. The client checks the card before each RPC. Token providers run synchronously and must return a current token without blocking.

Keep credentials, URLs, and task IDs out of model arguments. Use `@tool(needs_approval=True, failure_error_function=None)` when an action requires approval. Treat peer content as untrusted. Select the fields your tool needs before passing data to a model, trace, or session.

## Save unfinished work

Keep task references with the authenticated user and the approved peer. After `run_agent` returns, save the IDs from `pending` before checking progress. This example uses an application-owned dictionary named `saved`. Supply `user_id` from your authentication layer. Use durable storage if the work must survive a restart.

```python
for task in pending:
    saved[user_id, "inventory", task["id"]] = task.get("contextId") or None
```

## Resume or stop a task

Check access again when you load the IDs for this user and peer. The peer must also enforce ownership. Store `None` when the peer omits the context ID or sends an empty string.

In an async function, use the same `inventory` client and the saved `task_id` and `context_id`. Import `uuid4` from `uuid` and give each message a fresh ID.

| What you need | What to call |
| --- | --- |
| Check progress | `await inventory.get_task(task_id=task_id, context_id=context_id)` |
| Request a stop | `await inventory.cancel_task(task_id=task_id, context_id=context_id)` and check for `TASK_STATE_CANCELED` |
| Ask a new `question` after completion | `await inventory.send_message(question, message_id=uuid4().hex, context_id=context_id)` to reuse a known conversation. Omit `context_id` for a fresh start. |

If the task reports `TASK_STATE_INPUT_REQUIRED`, collect the user's text in `answer` and call `continue_task`. The client checks the task's identity and current state before it sends the answer.

```python
reply = await inventory.continue_task(
    answer,
    message_id=uuid4().hex,
    task_id=task_id,
    context_id=context_id,
    return_immediately=True,
)
if isinstance(reply, A2ATask):
    task_id, context_id = reply["id"], reply.get("contextId") or None
    state = reply["status"]["state"]
else:
    parts = reply["parts"]
```

Save the updated IDs for a task. For a direct message, keep the original task reference and read only the parts your application expects. Use artifacts only after successful completion. Handle failed, rejected, or canceled tasks in your application. For `TASK_STATE_AUTH_REQUIRED`, use your application's approved sign-in flow and call `get_task` again. Use `continue_task` only for `TASK_STATE_INPUT_REQUIRED`.

The client sends text only. It cannot send structured approval decisions, stream events, or host an A2A server.

## Handle a lost reply

Import `A2AError` from `agents.extensions.a2a`. With `failure_error_function=None`, your application can catch `A2AError` around `Runner.run`. Inspect `error.reason` and avoid logging private run data. A timeout or local cancellation can leave remote work running. The client never retries a send.

If you have a task ID, check its status. If the initial reply never arrived, check delivery with the peer before sending again. A fresh message ID alone cannot prevent duplicate work.
