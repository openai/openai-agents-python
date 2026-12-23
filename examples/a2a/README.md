# Serve an Agent over A2A

Use `A2AExecutor(agent)` to run a local Agents SDK agent behind the official Agent2Agent (A2A) request handler. Start with [basic.py](basic.py). Add mappers to choose what crosses the protocol boundary. Use `prepare` to provide application context, a session or hooks for the current request. See [client](client/) for calling a remote service.

Run these examples from the repository root. They use scripted models, local data and the real A2A handler. No OpenAI API key is required. Only [server.py](server.py) listens on a socket. For an installed release containing this extension, use `pip install 'openai-agents[a2a]'`. The extra installs the [official A2A SDK](https://github.com/a2aproject/a2a-python) with its protocol types, HTTP routes, task store and request handler.

```sh
uv run --extra a2a python -m examples.a2a.basic
```

The result is `Seven blue mugs available.` To try another example, replace `basic` with the module name below. The server has its own command in the next section.

| Module | When to use it | What to observe |
| --- | --- | --- |
| [basic](basic.py) | Wrap an existing agent | A single request produces one text artifact. |
| [application_context](application_context.py) | Supply a store location to a tool | The tool reads application data from the run context. |
| [custom_input](custom_input.py) | Accept a UTF-8 attachment | Two lines become two model input items. |
| [custom_output](custom_output.py) | Select public fields in an async mapper | A text summary and JSON data omit the shelf location. |
| [output_modes](output_modes.py) | Let the caller select a format | The same stock count arrives in a text part or a data part. |
| [progress](progress.py) | Report progress through run hooks | A status message and a receipt precede the final answer. |
| [publish_from_tool](publish_from_tool.py) | Report progress inside a tool | The tool publishes two completed reports. Its internal return value stays private. |
| [tool_resources](tool_resources.py) | Share an application-owned connection factory | The tool closes its own database connection before returning. |
| [conversation](conversation.py) | Reuse an application-owned session | A new task sees the previous turn. |
| [recovery](recovery.py) | Recover a lost first reply or interrupted reservation | Look up a task without its ID and check the warehouse receipt before retrying. |
| [approval](approval.py) | Resume a protected tool | A replacement executor waits for a local decision. Try `--reject` too. |
| [approval_progress](approval_progress.py) | Publish from an approved tool | The resumed tool uses the new execution's publisher. |
| [retryable_resume](retryable_resume.py) | Handle a temporary approval-store outage | The decision remains available for another request. |
| [after_approval](after_approval.py) | Reconcile a failure after approval | The task fails, but the warehouse has already reserved the items. |
| [cancel](cancel.py) | Stop work | The original stream receives a cancellation event. |
| [server](server.py) | Publish over HTTP | Fetch the Agent Card and read a structured result from the event stream. |

## What each layer owns

| Layer | Responsibility |
| --- | --- |
| Official A2A request handler | Route requests, store public task events and stream updates to subscribers. |
| `A2AExecutor` | Check each request, prepare one non-streaming run of a fixed agent and publish its status and complete artifacts. Stop a canceled follow-up before it can claim a decision. |
| Agents SDK Runner | Cooperatively stop SDK-owned work, including non-streaming agent tools, and release Runner-owned resources. |
| Your application | Authenticate callers, authorize task access, manage shared resources and serialize follow-ups. Atomically claim private approvals and reconcile uncertain outcomes. |

Use one executor per task ID namespace. Route active cancellations to the same worker and event loop as the task. A local stop also covers an execution plugin that delays dispatch and catches cancellation. Once `claim()` starts, only your approval store can coordinate consumption with cancellation across workers.

## Serve an agent over HTTP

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

Look for the submitted task, working status, artifact with `available` equal to 2, and completed status. The server streams these events through the official handler. Stop the server with Ctrl+C when done.

## Continue a conversation in a new task

```sh
uv run --extra a2a python -m examples.a2a.conversation
```

[conversation.py](conversation.py) sends a JSON message, then asks "Which item?" with just the previous `context_id`. The tasks have different IDs. The server resolves the same SQLite session, so the second model call can read the first input and print `You asked about {"product": "blue mugs"}`. The ID selects the conversation. The session supplies the history.

## Recover a lost first reply

The [client reconciliation example](client/reconcile.py) starts with a task ID. If the first reply never arrives, the client may have no task ID to pass to `GetTask`. [recovery.py](recovery.py) shows how a service can provide its own lookup.

```sh
uv run --extra a2a python -m examples.a2a.recovery
```

```text
Recovered without resending: Reserved 2 blue mugs.
Reservations after replay: 1
Recovered from receipt: Reserved 2 blue mugs.
Needs review: order-9
```

The example discards the first reply and reopens a temporary SQLite database. The service gets the owner from its authentication layer, simulated here by a fixed user. Before the agent runs, the service binds the owner, context ID and message ID to a task ID, quantity and input revision in one transaction. The client can then look up the task with the same context and message IDs. A matching replay returns the existing task. Changing the quantity or revision under the same key raises an error.

The official handler uses an in-memory task store. The service keeps its own request records and reservation receipts in SQLite. Reusing a message ID alone gives no protection against duplicate writes on another service.

The example also simulates a worker stopping before it saves two replies. A `WORKING` status cannot tell you whether the worker is alive or the reservation succeeded. Even if the agent reports a failure, the warehouse may have saved a reservation. The service saves only completed replies. It shows unresolved requests as `WORKING` until it can confirm the outcome.

Only call `recover()` after a supervisor confirms which worker stopped. Recovery uses the following evidence for each of that worker's unfinished requests.

| Evidence | Action |
| --- | --- |
| The worker never dispatched the reservation. | Allow a new worker to claim the same task on replay. |
| The warehouse recorded a receipt. | Rebuild the result without reserving again. |
| The worker recorded dispatch but has no receipt. | Leave the request for manual review. |

For an external warehouse, check its records before retrying. A local SQLite transaction cannot tell you whether a remote write succeeded. The [restart tests](../../tests/extensions/a2a/test_recovery_example.py) exercise each case.

## Cancel a running task

```sh
uv run --extra a2a python -m examples.a2a.cancel
```

The example starts a slow recount with `on_message_send_stream`. When the handler reports `TASK_STATE_WORKING`, the example requests cancellation by task ID. Look for `TASK_STATE_CANCELED` with the same ID on the original stream. The client can observe `CANCELED` while a tool is rolling back or a synchronous worker is still using a connection. Keep shared services available until their users finish. Give blocking operations their own deadlines. A worker that never returns can delay shutdown indefinitely.

When Runner observes a stop request, the run and its non-streaming agent tools skip new sandbox memory generation and workspace snapshots. An in-flight save can be interrupted. Unsaved changes since the last snapshot can be lost. Save work you need to keep before requesting cancellation. The executor does not roll back session writes, published artifacts or tool effects.

A sibling tool can fail while a delegated agent is closing its sandbox. The task stays in `WORKING` until Runner finishes. An unhandled failure then gives the caller `FAILED`. A parent that handles the error can still return a successful result. If the handler accepts a cancellation during cleanup, the task stays `CANCELED` even after Runner exits.

Runner waits for SDK-owned sandbox shutdown, deletion and computer disposal. If a parallel tool fails and a child agent is still saving when the parent exits, Runner interrupts that save and waits for the child to release its resources. This can happen even without a `CancelTask` request. A subsequent shutdown request can interrupt a blocked pre-stop hook. Give hooks their own deadlines.

Closing a subscription only stops delivery to that subscriber. Closing the server's request handler can interrupt runs without recording a terminal task status. On restart, reconcile unfinished tasks and invalidate stale approval checkpoints in your application.

## Resume a reservation after replacing the executor

[approval.py](approval.py) runs a separate reservation service entirely in memory. Run it twice to compare decisions.

```sh
uv run --extra a2a python -m examples.a2a.approval
uv run --extra a2a python -m examples.a2a.approval --reject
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
| Decide and resume | Send a follow-up with the same `task_id` and read the result. | Restore the checkpoint, apply the local decision and claim that generation once. |

Both workers run in the same process. The stores survive handler replacement and disappear on process exit. See the deployment notes below for cross-process recovery.

## Configure one agent

The executor calls `Runner.run()` with a fixed agent. Pass `run_config` and `max_turns` to the constructor. The constructor checks configuration dictionaries using Runner's normal configuration rules. Treat the agent and its shared settings as fixed while serving requests. Use `prepare` for values that change between requests. Keep the default input and output mappers unless you need a custom representation. Supply `approvals` if a tool can pause the run.

For example, [progress.py](progress.py) adds hooks to an existing agent. This leaves the tool and application context unchanged.

```python
from agents.extensions.a2a import A2AExecutor, with_publisher
from examples.a2a.progress import Progress

executor = A2AExecutor(
    agent,
    prepare=lambda request: {"hooks": with_publisher(Progress)},
)
```

The executor intentionally does not support `Runner.run_streamed()` or model event forwarding. It owns a single Runner invocation so that cancellation reaches that run and its agent tools. The A2A handler can still stream status and complete artifacts. For a custom workflow that controls Runner calls directly, implement the official A2A SDK's `AgentExecutor`.

```sh
uv run --extra a2a python -m examples.a2a.progress
uv run --extra a2a python -m examples.a2a.publish_from_tool
```

The first example uses `on_tool_start` and `on_tool_end` to send a progress message and a receipt. The tool needs no changes and its private shelf location stays out of the stream. The second example sends two separate reports while the tool is still running. Both finish with `TASK_STATE_COMPLETED`.

### Preparation and cleanup

`prepare(request)` receives the official `RequestContext` after the executor checks the requested output formats. Return an `A2ARunOptions` dictionary with any subset of `context`, `session` and `hooks`. Use a `Session` object for `session` and run-scoped hooks for `hooks`. Unknown keys, a session ID in place of a session or agent-scoped hooks fail the task before `claim()`. The session check covers the SDK protocol. Check ownership and backend availability in your application. The application owns these values. The executor never enters or closes them. Plain callable values pass through unchanged.

```python
from a2a.server.agent_execution import RequestContext
from agents.extensions.a2a import A2ARunOptions


def prepare(request: RequestContext) -> A2ARunOptions[Warehouse]:
    return {"context": Warehouse(location="Central")}
```

See [application_context.py](application_context.py) for the tool that reads this value and [conversation.py](conversation.py) for an asynchronous session lookup.

For example, [tool_resources.py](tool_resources.py) passes a connection factory through the run context. The synchronous tool opens and closes its connection on the worker thread. For a shared pool, acquire a connection inside the tool or callback that needs it and release it there after any rollback. A cancellation response can arrive before the worker releases its connection. If your tool launches independent background work, your application must stop it and wait for it separately.

```sh
uv run --extra a2a python -m examples.a2a.tool_resources
```

### Decide when a paused task can resume

Implement the two async methods of `A2AApprovalHandler`. The executor calls `save(request, state)` before reporting `INPUT_REQUIRED`. It calls `claim(request)` on a valid follow-up after preparing the run. A follow-up checks the private decision. Its text is never passed to the model as new input. Preparation can run repeatedly while waiting, so avoid irreversible work there.

| Application outcome | Public result |
| --- | --- |
| No local decision yet | Return `None` from `claim`. The task stays in `INPUT_REQUIRED`. |
| Decision available | Apply approval or rejection to the restored `RunState`, atomically claim the matching generation and return the state. The executor resumes with fresh options. |
| Temporary failure known to precede consumption | Raise `A2ARetryableResumeError` from `prepare`, a publisher factory or `claim`. The paused task stays in `INPUT_REQUIRED` with a generic retry message. Send another request when ready. |
| Unknown commit outcome or unexpected exception | The task fails. Reconcile the decision and any side effects in the application. |

Return a restored `RunState` or `None` from `claim()`. A serialized checkpoint fails the task before Runner can interpret it as new model input. If your store already consumed the decision, the executor cannot undo that write.

The executor never retries automatically. A new task has no checkpoint to retry. Errors from the run, checkpoint save or final output mapping also fail the task, even if they use the retry exception.

Compare two failures with different recovery steps.

```sh
uv run --extra a2a python -m examples.a2a.retryable_resume
uv run --extra a2a python -m examples.a2a.after_approval
```

- In [retryable_resume.py](retryable_resume.py), the store is unavailable before the claim. Check the same task again when the store is back online.
- In [after_approval.py](after_approval.py), the warehouse reserves the mugs but the confirmation is lost. The task reports `FAILED`. Look up the order in the warehouse before deciding whether to submit new work.

A run can pause again for another approval. Save the new state before returning from `save()`. If that fails, propagate the error. Restoring the earlier checkpoint could repeat a tool that already ran. Runner can refuse to serialize a state when saving would lose information about an interrupted operation. Keep any such state private for application-level reconciliation. The executor cannot recover it from the public task.

Keep live objects such as publishers and connections out of checkpoints. [approval_progress.py](approval_progress.py) supplies a new publisher on resume. Its single-user [demo store](demo.py) deliberately omits the whole application context during serialization. Preserve any durable fields your application needs.

### Map inputs and final results

Both mappers and ordinary preparation accept synchronous functions and awaitables. Keep synchronous callbacks short. They run on the event loop.

| Callback | Input and return value |
| --- | --- |
| `input_mapper(message)` | Convert a new user message to nonempty text or a nonempty list of `TResponseInputItem`. Raise `ValueError` for unsupported input. Runs before preparation and is skipped on resume. |
| `output_mapper(result, request)` | Receive the full run result after successful completion. Return a list of completed artifacts. Return `[]` only if the task already has an artifact. Interrupted runs skip this callback. |

The default input mapper joins text and serialized JSON parts in order with newlines. File and URI input require an application mapper. The executor never fetches a URI. Authorize requests before input mapping and enforce your application limits on attachments.

By default strings become text, and models, dataclasses and other JSON-compatible values become data. If the caller accepts only `text/plain`, the default mapper serializes structured output to JSON text. With only `application/json`, a string becomes a JSON string. Protobuf data uses double precision. Use strings for exact large identifiers. The default mapper fails on a lossy numeric conversion.

Omit `acceptedOutputModes` or include at least one of `text/plain` and `application/json` when using the default mapper. For example, a request for only `image/png` fails a new task before preparation, model calls or tool execution. A paused task stays in `INPUT_REQUIRED` with a message asking for a supported format. Send a new message on the same task with a supported format. The approval decision remains available and the task history can include the unsuccessful attempt. A custom `output_mapper` owns format selection and bypasses this check.

### Publish from a tool or run hook

Use `with_publisher(factory)` in the `context` or `hooks` field. The executor calls each synchronous factory with the same fresh `A2APublisher` before claiming a decision. Await asynchronous setup in `prepare` and return a ready value from the factory. Only publish during the run. Calling the publisher during setup raises `RuntimeError`. Use `await publish("Checking stock")` to send progress or `await publish(artifact)` to send a complete result. Awaiting publication registers an event in the queue. It does not confirm storage or client receipt. Parallel tools and run hooks share one serialized publication path. The publisher expires when the run ends.

Each artifact needs a unique nonempty ID within the task and at least one part. The official artifact helpers generate IDs by default. The executor sends whole artifacts with `append=False` and `last_chunk=True`. It does not send chunks of the same file. Only map public data. Intermediate events can reach the caller before final guardrails, approval or cleanup. A later failure or cancellation cannot retract published data or undo tool effects. Avoid returning raw model events, tool arguments, private checkpoints or internal errors.

The executor reports `WORKING` before starting a run, including an approved tool on resume. Only explicit progress and artifacts are published during execution. Without an approval handler, an interruption fails the task. Close the handler with `await handler.aclose()` at shutdown.

### Streaming after approval

With `a2a-sdk` 1.4.0 and 1.4.1, `SendStreamingMessage` on an existing task can start with a status update and omit the initial task snapshot. Re-enqueuing the paused task in the executor can drop the follow-up message from history or return a stale `INPUT_REQUIRED` state to a blocking caller. See [a2a-python issue 1285](https://github.com/a2aproject/a2a-python/issues/1285).

If you only need the result, resume with a blocking `SendMessage`. For progress, [approval_progress.py](approval_progress.py) resumes with `SendMessage` and `returnImmediately: true`, then calls `SubscribeToTask` while the task is working. The subscription starts with a task snapshot. A fast tool may finish before you subscribe. If the server rejects the subscription because the task is already terminal, read the result with `GetTask`. Resending the operation could repeat a side effect.

## Before deploying

These examples assume one trusted user. They configure a process-wide trace provider without exporters for offline execution. Keep your own tracing configuration in a deployed service. The in-memory examples may print dispatcher warnings from a2a-sdk 1.4.0 when the handler closes immediately after the last reply.

1. Authenticate incoming requests before the handler and authorize every operation, including reads, subscriptions and cancellations. Scope session and task lookups to the authenticated owner. A caller-supplied ID is a lookup key. It conveys no permission. Serialize requests for the same task across workers, including approval checks, and serialize turns that write the same conversation.
2. Keep public task history, private conversation history and private approval snapshots separate. Protect all three. The task store may retain incoming messages even when a response requests no history. Review A2A and SDK logging, telemetry and retention independently.
3. In `save`, persist the paused `RunState` under its owner, task, context and approval generation before returning. In `claim`, verify ownership and liveness and atomically claim the matching decision once. Return `None` while waiting. Restore only trusted snapshots with the correct agent, context and dependencies, then apply the decisions to the actual interruptions. Never deserialize state supplied by the peer.
4. Coordinate task termination with checkpoint invalidation, including cancellation while waiting. Arrange recovery for a worker that exits between claiming a decision and completing a tool. Use durable stores and idempotent side effects where required. A shared task store alone cannot stop a process executing elsewhere. Route active cancellation to the worker that owns the run.
5. Choose which outputs to publish. The default mapper uses the result type. To tailor a response to a caller, implement `output_mapper(result, request)` and inspect `request.configuration.accepted_output_modes` when a configuration is present.

See [the executor tests](../../tests/extensions/a2a/test_executor.py) for JSON-RPC requests through the official A2A transport, parallel cancellation, session recovery and error handling.
