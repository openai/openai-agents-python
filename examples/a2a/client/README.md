# Call an A2A agent

These examples use an A2A 1.0 JSON-RPC warehouse on loopback. The direct client examples need no model. The tool examples use the OpenAI API. The warehouse uses the official SDK's server routes and implements only the three operations used here. It keeps simulated tasks in memory for one user. A recount stays active until canceled. Restarting the server clears the tasks.

From the repository root, run `make sync` and start the demo in one terminal.

```sh
uv run python -m uvicorn examples.a2a.client.server:app --host 127.0.0.1 --port 8754
```

## Run without a model

Run any of these examples in a second terminal from the same directory. No API key is needed.

| Command | Expected result |
| --- | --- |
| `uv run python -m examples.a2a.client.direct` | A direct message reports 7 blue mugs. |
| `uv run python -m examples.a2a.client.conversation` | The second request uses the same context and prints `Same conversation: True`. |
| `uv run python -m examples.a2a.client.structured` | The warehouse asks for a site. A data part selects east and the JSON artifact reports 7.0. |
| `uv run python -m examples.a2a.client.cancel` | A second client reads `TASK_STATE_WORKING` and requests cancellation. The warehouse returns `TASK_STATE_CANCELED`. |
| `uv run python -m examples.a2a.client.discovery` | Inspect the advertised skills and use a card snapshot to look up 3 green mugs. |
| `uv run python -m examples.a2a.client.authenticated` | Anonymous discovery fails. Separate clients supply demo headers for the card and RPC and retrieve 7 blue mugs. |
| `uv run python -m examples.a2a.client.poll` | Request a report and poll up to five times for the artifact `10 mugs`. |
| `uv run python -m examples.a2a.client.parallel_requests` | Run two independent requests concurrently. One returns 7 blue mugs and the other returns a task in `TASK_STATE_FAILED`. |
| `uv run python -m examples.a2a.client.reconcile` | A response hook simulates a lost cancellation reply. A fresh read confirms `TASK_STATE_CANCELED` without sending another cancellation. |

The demo headers are fixed labels for illustrating credential separation. They provide no access control for a production service.

## Run with a model

Keep the same warehouse running and set `OPENAI_API_KEY` in the client terminal. These examples make billable calls to `gpt-6.2-sol` with tracing disabled. The application chooses the endpoint and limits the actions available to each tool. Model output can vary.

| Command | Expected result |
| --- | --- |
| `uv run python -m examples.a2a.client.as_tool` | The model calls a regular `@tool`. The run stops at the first tool result, `7 mugs available`. |
| `uv run python -m examples.a2a.client.stock_report` | The model uses the same tool and returns a typed report for an order of 8 green mugs. Expect 3 available and a shortage of 5. |

## Confirm a reservation once

Use the same local warehouse and set `OPENAI_API_KEY` in the client terminal. Each command starts a separate simulated order and makes a billable call to `gpt-6.2-sol`.

```sh
uv run python -m examples.a2a.client.reservation
uv run python -m examples.a2a.client.reservation --lose-reply
```

The first run prints `Reservation confirmed`. The second drops the confirmation reply after the warehouse has processed it. The app reads the original task and prints `Observed: TASK_STATE_COMPLETED`.

The app prepares the task before starting the agent. The tool can confirm only that reservation. Parallel tool calls are disabled and the run stops after the first tool result. By default, a tool failure can become a model-visible error and the model can call the tool again. `@tool(failure_error_function=None)` propagates the exception to the application. When `outcome_unknown` is true, the application checks the existing task without repeating the confirmation.

These controls apply to one run. For real orders, authorize the action and persist its business identifier and task IDs before confirmation. If the read fails or the state is inconclusive, leave the order pending for reconciliation. Retrying safely across runs or processes requires deduplication by the service performing the operation. Reusing a message ID alone cannot ensure this.

## Delegate between two live agents

This pair uses a separate stock desk on port 8755. It requires an SDK with `A2AExecutor` on the server and an SDK with `A2AClient` on the caller. The two processes can use different installations. The client alone cannot host the executor. Both terminals need `OPENAI_API_KEY`. Both agents use `gpt-6.2-sol` with tracing disabled and make billable API requests.

Run the server only on a trusted machine. Any local process that can reach this unauthenticated demo can trigger model calls. Stop it with Ctrl+C immediately after the example.

From the client repository root, set `EXECUTOR_PROJECT` to the path of a Python Agents SDK checkout that includes the executor. Use `.` if the same checkout provides both classes.

```sh
uv run --project "$EXECUTOR_PROJECT" --no-dev --extra a2a python -m examples.a2a.client.live_server
```

From a second terminal at the client repository root, run the buyer.

```sh
uv run python -m examples.a2a.client.live_delegation
```

The buyer calls a regular tool. The tool asks the remote agent for a JSON inventory report, validates the count and passes only that number back to the buyer. For ten requested mugs and seven in stock, expect `{"available":7,"shortage":3}`. Model output can vary.

## Connect to your own peer

Install `openai-agents[a2a]` for the client. The `warehouse()` helper in `connection.py` belongs to these examples. In an application, configure a trusted endpoint directly.

```python
from agents.extensions.a2a import A2AClient

client = A2AClient(
    rpc_url="https://inventory.example/rpc",
    card_url="https://inventory.example/.well-known/agent-card.json",
    timeout=30,
)
```

Use HTTPS in production. Only literal loopback addresses 127.0.0.1 and ::1 also allow HTTP. Keep credentials, query parameters and fragments out of URLs. With `card_url`, the client retrieves the same-origin card before each RPC and checks the exact configured interface. Use `await client.discover()` to inspect the card separately. Treat the returned metadata as untrusted data and keep the endpoint under application control. It rejects redirects, tenants and required extensions. For offline discovery, supply a trusted official `AgentCard` via `card=...` instead of `card_url`. The client validates and copies the snapshot at construction. Calling `discover()` returns a copy without network access. Create a new client when refreshing the snapshot.

For authentication or connection pooling, pass a dedicated `httpx2.AsyncClient` as `http_client` for RPCs. Card retrieval is anonymous by default. For private discovery with `card_url`, pass a separate `card_http_client`. Keep credentials scoped to the intended endpoint and close both clients after all calls finish. Any authentication or response hooks that read the body own that buffering before the client can enforce its size limit. Configure each client without retries or authentication flows that replay requests. Internal clients ignore environment proxies and close after each HTTP request. The size limits are 64 KiB per serialized request and 1 MiB per uncompressed response, including cards. Compressed responses are unsupported. For streaming, push notifications, extensions or other bindings, use the official A2A SDK directly.

## Keep task ownership in the application

- `send_message` takes text or a sequence of official `Part` objects. Use a data part for a JSON object. JSON encoded as text stays text. Both send methods accept `accepted_output_modes` as a sequence of media types. Validate returned parts before using them or sharing anything with a model.
- Save the peer, user, context ID and task ID together. Authorize access and decide retention in your application. A context ID can be absent. Supply it when known. Passing only `context_id` starts another request in the conversation.
- `continue_task` checks for `TASK_STATE_INPUT_REQUIRED` with `GetTask` before sending. The peer can still change state between calls. Serialize competing answers in your application. A remote request for input grants no approval to run local tools.
- By default the peer waits for completion or interruption. Set `return_immediately=True` to request an early task and schedule your own reads. Use `refresh_task(task)` with a task from the same peer to check its ID and any known context, or `get_task(task_id, context_id=...)` to resume from stored IDs. Either send method can return a direct `Message`. Inspect a returned `Task` even for failed, rejected or canceled states. Only `cancel_task` asks the peer to stop. It checks a supplied context before requesting cancellation.

## Handle an uncertain result

One timeout covers all HTTP waits in a public operation, including card refreshes and preliminary task reads. After a failure, cleanup gets up to one additional second per owned resource, capped at the configured timeout. The default operation timeout is 30 seconds and overrides an injected client's HTTP timeout. A timeout raises `A2AError`. External cancellation propagates to the caller. Neither stops remote work or triggers a retry.

Use `error.reason` for handling and `error.outcome_unknown` to decide whether to reconcile. Invalid local arguments can raise `ValueError` before the exchange.

| Reason | Meaning |
| --- | --- |
| `request` | The serialized request is too large or the task is not waiting for input. |
| `authorization` | The card or RPC endpoint returned HTTP 401 or 403. |
| `timeout` | The deadline elapsed or the transport reported a timeout. |
| `transport` | The HTTP client reported another request error. |
| `protocol` | The exchange could not be validated, for example because of a redirect, an incompatible card or a mismatched ID. |
| `remote` | The peer returned another HTTP error status or a JSON-RPC error. |

See `reconcile.py` for recovery when you know the task ID. `outcome_unknown` conservatively flags a potentially dispatched send or cancellation, including an RPC error after dispatch. A read can fail or show a task still waiting. That alone cannot prove the previous answer was lost. After external cancellation, reconcile in a separate operation. If the first response never arrived, you may have no task ID to read. For a peer with a documented request lookup, use the stored request ID there and retry only under that peer's explicit deduplication contract. Otherwise pause for manual reconciliation. An automatically generated or caller-supplied `message_id` alone provides no idempotency guarantee.
