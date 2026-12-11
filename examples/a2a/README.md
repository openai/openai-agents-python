# Connect agents with A2A

| Goal | Start here | What to observe |
| --- | --- | --- |
| Call another agent | [client.py](client.py) and [as_tool.py](as_tool.py) | Compare a direct request with a model-selected tool that returns only an order decision. |
| Publish an existing Agent | [server.py](server.py) | Fetch the Agent Card and stream a task from a separate process with curl. |
| Manage work that outlives one request | [conversation.py](conversation.py), [cancel.py](cancel.py) and [demo.py](demo.py) | Reuse history across tasks, cancel a recount or resume a reservation after approval. |

Run the commands from the repository root. All examples use scripted models and local data. No API key is required. The default commands run the real A2A JSON-RPC routes in memory. Only the separate-server walkthrough opens a listening socket.

Use `pip install 'openai-agents[a2a]'` with a release containing the extension. The extra includes the [official A2A SDK](https://github.com/a2aproject/a2a-python) with HTTP server support. The examples use its Agent Card resolver, transport, request handler, task store and protocol types. Applications that do not use A2A can keep their base installation.

## 1. Choose who initiates a request

Run these independently.

```sh
uv run --extra a2a python -m examples.a2a.client
uv run --extra a2a python -m examples.a2a.as_tool
```

```text
Blue mugs available 7
2 green mugs - In stock
3 green mugs - Insufficient stock
```

[connection.py](connection.py) contains the shared setup for the warehouse examples. Its `warehouse()` helper resolves the Agent Card and opens an HTTP client. In your own application, import `A2AClient` from `agents.extensions.a2a` and pass it your Agent Card, approved RPC URL and HTTP client.

In [client.py](client.py), Python code chooses the service and asks for a stock count. The warehouse returns a structured artifact. The client checks the task state, validates the artifact against its own schema and checks the product name before using the quantity.

In [as_tool.py](as_tool.py), a shop assistant calls a normal `@tool` with the product and order quantity. The tool uses the same client. It compares the requested quantity with the two green mugs in stock. The agent uses `stop_on_first_tool` to return the decision directly. The script controls tool selection so you can reproduce both outcomes without a live model.

The application fixes the RPC URL and resolves the Agent Card separately. The model cannot select a destination. When adapting this pattern, choose the exposed arguments, any approval requirement and the fields that may be returned to the model.

## 2. Run a service and a separate caller

In one terminal, start the [warehouse service](server.py). It has no authentication. Keep it on loopback and use it only with local test data.

```sh
uv run --extra a2a --with uvicorn python -m uvicorn examples.a2a.server:create_app --factory --host 127.0.0.1 --port 8765
```

The service wraps an existing `Agent` with `A2AExecutor`. A model provider gives every request its own deterministic script so a slow request can run alongside a quick one. The official `DefaultRequestHandler` manages the task store. Starlette serves the public card and RPC routes and closes the handler at shutdown.

In another terminal, use a plain HTTP client to inspect the public interface and watch the task events.

```sh
curl --noproxy '*' -sS http://127.0.0.1:8765/.well-known/agent-card.json
curl --noproxy '*' -sSN http://127.0.0.1:8765/rpc \
  -H 'Content-Type: application/json' -H 'A2A-Version: 1.0' \
  -d '{"jsonrpc":"2.0","id":1,"method":"SendStreamingMessage","params":{"message":{"role":"ROLE_USER","messageId":"lookup-1","parts":[{"text":"green mugs"}]}}}'
```

Look for the submitted task, working status, artifact with `available` equal to 2, and completed status. The server streams these events through the official handler. The extension's client offers snapshot reads.

Run the clients with `--http` to connect to this process. Stop the server with Ctrl+C when done.

```sh
uv run --extra a2a python -m examples.a2a.client --http
uv run --extra a2a python -m examples.a2a.as_tool --http
uv run --extra a2a python -m examples.a2a.cancel --http
```

## 3. Manage a task across requests

### Continue a conversation in a new task

```sh
uv run --extra a2a python -m examples.a2a.conversation
```

[conversation.py](conversation.py) sends a JSON message, then asks "Which item?" with just the previous `context_id`. The tasks have different IDs. The server resolves the same SQLite session, so the second model call can read the first input and print `You asked about {"product": "blue mugs"}`. The ID selects the conversation. The session supplies the history.

### Cancel a background recount

```sh
uv run --extra a2a python -m examples.a2a.cancel
```

The client requests a slow recount with `return_immediately=True`, records its task ID and reads its status. A separate lookup returns two green mugs while the recount is in progress. The client checks the recount again and requests cancellation if it is still active. The first observation can be `SUBMITTED` or `WORKING`. Expect the same ID on the final `CANCELED` line when cancellation succeeds. If cancellation raises an exchange error, the example reads the task once more. It prints a terminal result if the service already finished and propagates the error if the outcome is still uncertain.

### Resume a reservation after replacing the executor

[demo.py](demo.py) runs a separate reservation service entirely in memory. Run it twice to compare decisions.

```sh
uv run --extra a2a python examples/a2a/demo.py
uv run --extra a2a python examples/a2a/demo.py --reject
```

```text
Waiting for approval
New worker still needs a local decision
Reserved 2 blue mugs.
```

With `--reject`, the final line becomes `Tool execution was not approved.` The tool body is skipped.

| Step | Public A2A operation | Private application state |
| --- | --- | --- |
| Reserve two mugs | Send a new message. | The agent requests a protected tool. |
| Pause | Receive a task in `INPUT_REQUIRED`. | Save a serialized `RunState` before publishing the waiting status. |
| Replace the worker | Send "Approved" with the original reservation's `task_id`. | A fresh executor and handler reuse the stores. Without a local decision, the task stays paused. |
| Decide and resume | Send a follow-up with the same `task_id` and read the result. | Claim the local decision, restore the checkpoint and apply it to the pending tool. |

Both workers run in the same process. The stores survive handler replacement and disappear on process exit. See the deployment notes below for cross-process recovery.

## Adapter reference

The smallest adapter is `A2AExecutor(agent)`. Supply a card that describes the capabilities you want to publish. The executor does not infer a public description from private instructions or register individual tools as skills.

Call `await handler.aclose()` at shutdown. The official handler assigns IDs, manages active tasks, persists public events and handles cancellation. Its streaming endpoint can report submitted, working, interrupted and terminal states. Each model start produces a generic working update. A resumed run also reports working before executing an approved tool. Only the final mapped output becomes an artifact. Model deltas, tool calls and approval details are omitted from progress events. An agent can still include sensitive material in its final answer. Apply your publication policy in `output_mapper`.

The defaults join text and serialized JSON parts in order with newlines. File and URI input require an application mapper. Strings become text artifacts. Pydantic models and JSON-compatible values become data parts. Protobuf numbers have double precision. Use strings for exact large identifiers on both sides. An output that loses numeric precision during conversion fails the task. A failed task can follow successful tool execution, so check external effects before issuing another request.

Use these optional arguments when integrating with an application.

| Argument | When to use it |
| --- | --- |
| `run_config`, `max_turns` | Pass runner configuration and turn limits. The demo disables tracing for its local runs. |
| `context_factory` | Build trusted application context asynchronously from each new request. A resumed run uses its restored context. |
| `session_factory` | Resolve an SDK session asynchronously for each request, including resume. Close sessions in the application. Without a factory, conversation IDs alone do not restore history. |
| `input_mapper` | Convert a new user `Message` to nonempty model input text. Validate any application-specific data before using it. |
| `output_mapper` | Select a nonempty list of A2A `Part` objects from the final output. |
| `approvals` | Provide the two methods of `A2AApprovalHandler`. An interruption without a handler fails the task without running the protected tool. |

## Call a service

The application chooses a trusted RPC URL and obtains its card separately. Use a dedicated, caller-owned HTTP client with the credentials and connection policy for that peer. The URL must match an advertised, tenant-free JSON-RPC 1.0 interface exactly. Use HTTPS, or HTTP on 127.0.0.1 or ::1 during local development. Keep redirects disabled and credentials out of URLs.

- A peer may return a direct agent message or a task. Inspect the result even for a blocking request. A task can be waiting for input, canceled, rejected or failed.
- Send text with `context_id` to ask a new question in the same conversation. Supply `task_id` to continue an interrupted task. A peer may omit the context ID. For structured input or a caller-chosen message ID, pass a user `Message` with its identifiers already set.
- Use `await client.get_task(task_id)` to read a snapshot. The client requests zero history. Set a deadline and a polling interval appropriate for the service. Use the official A2A streaming client if you need live updates.
- Use `await client.cancel_task(task_id, context_id=known_context)` to request cancellation. Supplying a context triggers a read to check it before sending the cancellation. Check the returned state. Cancellation cannot undo a tool's previous effects.
- A timeout, lost reply or local coroutine cancellation can leave the remote outcome unknown. The extension makes no automatic retries. Keep retries disabled in your own transport. Reconcile by known task ID or an application operation record before deciding whether to send again. An `A2AError` is an exchange failure. A returned failed task is a remote result.

## Before deploying

These examples assume one trusted user. They configure a process-wide trace provider without exporters for offline execution. Keep your own tracing configuration in a deployed service. The in-memory examples may print dispatcher warnings from a2a-sdk 1.4.0 when the handler closes immediately after the last reply.

1. Authenticate incoming requests before the handler and authorize every operation, including reads, subscriptions and cancellations. Scope session and task lookups to the authenticated owner. A caller-supplied ID is a lookup key. It conveys no permission. Serialize turns that write the same conversation.
2. Keep public task history, private conversation history and private approval snapshots separate. Protect all three. The task store may retain incoming messages even when a response requests no history. Review A2A and SDK logging, telemetry and retention independently.
3. In `save`, persist the paused `RunState` under its owner, task, context and approval generation before returning. In `resume`, verify ownership and liveness and atomically claim the matching decision once. Return `None` while waiting. Restore only trusted snapshots with the correct agent, context and dependencies, then apply the decisions to the actual interruptions. Never deserialize state supplied by the peer.
4. Coordinate task termination with checkpoint invalidation, including cancellation while waiting. Arrange recovery for a worker that exits between claiming a decision and completing a tool. Use durable stores and idempotent side effects where required. A shared task store alone cannot stop a process executing elsewhere. Route active cancellation to the worker that owns the run.
5. Use application-specific schemas and handle peer results as untrusted data. The extension delegates protocol parsing to the official transport. It does not implement card discovery, transport negotiation, push notifications, distributed scheduling or cross-service identity management.

For executable coverage of worker replacement, parallel cancellation, progress events and failure handling, see [the executor tests](../../tests/extensions/a2a/test_executor.py) and [the client tests](../../tests/extensions/a2a/test_client.py).
