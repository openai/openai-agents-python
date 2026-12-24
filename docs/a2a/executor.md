# Serving agents with A2A

Use [`A2AExecutor`](../ref/extensions/a2a/executor.md#agents.extensions.a2a.executor.A2AExecutor) to serve an existing `Agent` through the official A2A Python SDK. A caller can submit work, check its status, and read results without access to your agent's tools or private run state.

## Quickstart

[Install the extension](index.md#install-the-extension) and run the [warehouse service](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/server.py) with [uv](https://docs.astral.sh/uv/) from the [Agents SDK repository](https://github.com/openai/openai-agents-python) root. It uses a [scripted model](../testing.md) with a fixed inventory and needs no OpenAI API key. Keep this unauthenticated demo on loopback.

```bash
uv run --extra a2a --with uvicorn python -m uvicorn examples.a2a.server:create_app --factory --host 127.0.0.1 --port 8765
```

Run the [client lookup](client.md#quickstart) in a second terminal, keeping just one copy of the server running. The client sends `blue mugs`. The executor returns a completed task with a JSON artifact containing `{"product": "blue mugs", "available": 7}`.

To try the executor without opening a port, run `uv run --extra a2a python -m examples.a2a.basic`. The [in-process example](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/basic.py) uses a text result and prints `Seven blue mugs available.`

## How the executor works

| Component | Responsibility |
| --- | --- |
| Your application | Choose the agent, publish its card, authorize requests, and manage storage and shared resources. |
| A2A request handler | Dispatch protocol operations, store public tasks, and deliver events to subscribers. |
| `A2AExecutor` | Map a new message to agent input, prepare a run, and publish the status and artifacts. |
| [`Runner.run()`](../running_agents.md) | Run the agent, including tools, guardrails, and interruptions. |

Each executor uses one fixed agent. A new task starts with a user message. A valid follow-up to a paused task checks for a private approval decision. The [task lifecycle](https://a2a-protocol.org/v1.0.0/topics/life-of-a-task/) describes what the caller can observe.

## Publish an Agent Card and serve requests

[Agent discovery](https://a2a-protocol.org/v1.0.0/topics/agent-discovery/) starts with an Agent Card. Describe the skills, input and output formats, and capabilities your service actually supports. The warehouse advertises the `inventory` skill, text input, JSON output, and streaming. Its `supported_interfaces` entry points to `http://127.0.0.1:8765/rpc` with binding `JSONRPC` and protocol version `1.0`.

The following app reuses the [example card, output type, and model provider](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/server.py). To adapt it, replace those definitions with your own and make sure the advertised URL matches the deployed route.

```python
from contextlib import asynccontextmanager

from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore
from starlette.applications import Starlette

from agents import Agent, RunConfig
from agents.extensions.a2a import A2AExecutor
from agents.tracing import set_trace_provider
from agents.tracing.provider import DefaultTraceProvider
from examples.a2a.server import CARD, Stock, WarehouseModels

set_trace_provider(DefaultTraceProvider())
agent = Agent(name="Warehouse", output_type=Stock)
config = RunConfig(model_provider=WarehouseModels(), tracing_disabled=True)
executor = A2AExecutor(agent, run_config=config)
handler = DefaultRequestHandler(
    agent_executor=executor,
    task_store=InMemoryTaskStore(),
    agent_card=CARD,
)


@asynccontextmanager
async def lifespan(app):
    try:
        yield
    finally:
        await handler.aclose()


app = Starlette(
    routes=[*create_agent_card_routes(CARD), *create_jsonrpc_routes(handler, "/rpc")],
    lifespan=lifespan,
)
```

Save the app as `warehouse.py` in the repository root. Stop the original server, then run `uv run --extra a2a --with uvicorn python -m uvicorn warehouse:app --host 127.0.0.1 --port 8765`. Inspect the card with `curl http://127.0.0.1:8765/.well-known/agent-card.json`. Repeat the client lookup to verify that the advertised interface works.

## Map messages to agent input

By default, the executor joins text parts and JSON-encoded data parts with newlines. For example, the text part `blue mugs` becomes the input string passed to the Runner. Use `input_mapper` when you need to validate a custom format, accept an attachment, or produce a list of model input items.

This example limits a new task to a single text part. Replace the executor construction above with the following code before creating the handler.

```python
from a2a.types import Message


def product_name(message: Message) -> str:
    if len(message.parts) != 1 or not message.parts[0].HasField("text"):
        raise ValueError("Expected one product name")
    return message.parts[0].text.strip()


executor = A2AExecutor(agent, run_config=config, input_mapper=product_name)
```

An empty result or a `ValueError` rejects the input before the run. The executor skips this mapper on approval resumption. See [mapping attachments](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/custom_input.py).

## Return results as artifacts

The default mapper turns the final output into one artifact. When the caller accepts both formats, a string produces a `text/plain` part and a structured result produces an `application/json` data part. If the caller accepts only text, the executor can encode a structured result as JSON text.

Use `output_mapper(result, request)` to select public fields or return several artifacts. A custom mapper is responsible for honoring the requested output modes. Give each artifact a unique ID within the task and at least one part. The [custom output example](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/custom_output.py) returns a summary and a stock count while keeping the shelf location private.

The executor calls this mapper only after successful completion. Return an empty list only if the task already has an artifact. See [output mode selection](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/output_modes.py).

## Prepare context, sessions, and hooks

Pass `prepare(request)` to resolve application data for each valid attempt. The callback receives an A2A `RequestContext` and returns an [`A2ARunOptions`](../ref/extensions/a2a/executor.md#agents.extensions.a2a.executor.A2ARunOptions) dictionary. The input mapper, preparation callback, and output mapper can each be synchronous or asynchronous.

| Option | Use it for |
| --- | --- |
| `context` | [Local data](../context.md) for tools, such as an authorized store location or connection factory. |
| `session` | An SDK `Session` that supplies conversation history. |
| `hooks` | Run-level hooks, for example to announce when a tool starts. |

Preparation also runs before each approval check, even while a decision is pending. Keep it safe to repeat. Your application owns the resources it supplies. For example, [a tool can open and close its own connection](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/tool_resources.py) using a shared factory.

### Maintain conversation history

When a client [reuses a context ID](client.md#continue-a-conversation), the service can associate a new task with a previous conversation. To supply the history to the agent, resolve a [Session](../sessions/index.md) for the authenticated owner and context in `prepare`. Verify ownership before using a caller-provided ID to access saved data.

Run `uv run --extra a2a python -m examples.a2a.conversation`. The [conversation example](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/conversation.py) creates two tasks with different IDs. Both use the same SQLite session, so the second run can recall the first product.

## Publish progress and artifacts

The A2A handler can [stream task events](https://a2a-protocol.org/v1.0.0/topics/streaming-and-async/) while the executor uses `Runner.run()`. The stream carries public task updates and complete artifacts. The executor does not forward model tokens or `Runner.run_streamed()` events.

Use [`with_publisher()`](../ref/extensions/a2a/executor.md#agents.extensions.a2a.executor.with_publisher) in `prepare` to give hooks or tool context an [`A2APublisher`](../ref/extensions/a2a/executor.md#agents.extensions.a2a.A2APublisher) for this run. For an agent that calls a stock lookup tool, attach this hook before constructing the handler.

```python
from agents import RunHooks
from agents.extensions.a2a import A2APublisher, with_publisher


class Progress(RunHooks):
    def __init__(self, publish: A2APublisher):
        self.publish = publish

    async def on_tool_start(self, context, agent, tool):
        await self.publish("Checking stock")


executor = A2AExecutor(
    agent,
    run_config=config,
    prepare=lambda request: {"hooks": with_publisher(Progress)},
)
```

The quickstart model answers directly. To see the hook run with an actual tool, run `uv run --extra a2a python -m examples.a2a.progress`. The [progress example](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/progress.py) publishes a status message and a receipt before the final answer.

Await each update during the run. A successful call queues the event. Storage and delivery happen separately. Keep the publisher out of saved state and bind a fresh one on resume. See [publishing from a tool](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/publish_from_tool.py). Use a streaming-capable A2A client to observe individual events.

## Handle approvals and resume tasks

The executor can resume tool approvals. If the model pauses at a [reasoning deadline](../running_agents.md#persistent-reasoning) or another checkpoint, the executor marks the task as failed. It doesn't send the checkpoint to the approval handler.

For a tool that requires [human approval](../human_in_the_loop.md), supply `approvals=...` when constructing the executor. Without an approval handler, an interrupted run fails. Implement the two async methods of [`A2AApprovalHandler`](../ref/extensions/a2a/executor.md#agents.extensions.a2a.executor.A2AApprovalHandler).

1. **Save the pause.** In `save(request, state)`, privately store the `RunState` with its authenticated owner, task, context, and approval generation. The executor reports `INPUT_REQUIRED` after saving succeeds.
2. **Record a decision.** Use a trusted application flow to approve or reject the actual interruption. A remote message saying "Approved" provides no authority to run a tool.
3. **Check for the decision.** A [client follow-up](client.md#respond-to-an-input-request) triggers `prepare` and then `claim(request)`. The executor skips the input mapper and does not send the follow-up text to the model. Have `claim(request)` return `None` while the decision is pending.
4. **Resume once.** Verify ownership and task liveness. Atomically claim the current decision and return the restored `RunState` with the decision applied. The run can complete or pause again.

Try `uv run --extra a2a python -m examples.a2a.approval` and repeat with `--reject`. The [reservation example](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/approval.py) replaces the executor while the task is paused. The replacement uses the same application stores.

If the application knows that a temporary outage occurred before it consumed a decision, [`A2ARetryableResumeError`](../ref/extensions/a2a/executor.md#agents.extensions.a2a.executor.A2ARetryableResumeError) can keep the task paused. If the outcome of a claim or tool call is uncertain, reconcile saved decisions and external effects before retrying. Compare [a temporary outage](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/retryable_resume.py) with [failure after approval](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/after_approval.py).

## Handle cancellation and failures

A client can [request cancellation](client.md#monitor-and-cancel-tasks). Closing a subscription only stops delivery to that subscriber. The Runner stops work cooperatively. A client may see `CANCELED` while a tool is still releasing resources. Completed writes and previously published artifacts can survive cancellation or failure.

Run `uv run --extra a2a python -m examples.a2a.cancel` to see a [cancellation event](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/cancel.py) on the original stream.

## Before deploying

- Authenticate callers and authorize access to each task and context. Keep credentials, private checkpoints, and internal tool output out of public events.
- Replace the in-memory task store when tasks must survive restarts. Keep private approval state in trusted storage and invalidate stale decisions when tasks end.
- Use one executor per task ID namespace. Process only one follow-up at a time for each task. Route active cancellations to the worker and event loop running that task.
- Give blocking work deadlines. Keep shared resources available until their users finish, close the handler during shutdown, and reconcile unfinished work after a restart.

See the [executor API reference](../ref/extensions/a2a/executor.md) and [all executor examples](https://github.com/openai/openai-agents-python/tree/main/examples/a2a).
