# Agent2Agent (A2A)

[Agent2Agent (A2A)](https://a2a-protocol.org/v1.0.0/topics/what-is-a2a/) lets independently deployed agents exchange messages, track work, and deliver results. For example, a purchasing agent can ask a warehouse agent to count stock without knowing which model, tools, or framework the warehouse uses.

| I want to... | Start here |
| --- | --- |
| Call an existing A2A service from Python or from a tool | [Client](client.md) |
| Make an Agents SDK agent available to A2A clients | [Executor](executor.md) |

You can use either side independently. To try both together, start the [warehouse service](executor.md#quickstart) and run the [client lookup](client.md#quickstart). The example uses a scripted model and needs no OpenAI API key.

## When to use A2A

Choose how to connect components based on who controls the work.

| Goal | Integration |
| --- | --- |
| Transfer control of a run to another agent in the same application | [Handoffs](../handoffs.md) |
| Let a manager agent call a specialist and use the result in its own response | [Agents as tools](../multi_agent.md) |
| Give an agent access to a server's tools and resources | [Model Context Protocol (MCP)](../mcp.md) |
| Delegate work to an independent service that controls how it completes the task | A2A |

These approaches work together. The purchasing agent can call a function tool that sends an A2A message. The warehouse agent can use an MCP tool to query its inventory database. See [A2A and MCP](https://a2a-protocol.org/v1.0.0/topics/a2a-and-mcp/).

## Install the extension

```bash
pip install 'openai-agents[a2a]'
```

The extension includes the [official A2A Python SDK](https://github.com/a2aproject/a2a-python). Import the Agents SDK integration from `agents.extensions.a2a` and protocol types such as `Message` and `Task` from `a2a.types`.

## How a request works

```text
Purchasing application                     Warehouse service
A2AClient                                  A2A request handler
    |----- Fetch Agent Card --------------------->|
    |<---- Skills and supported interfaces -------|
    |----- SendMessage("blue mugs") ------------->|-- A2AExecutor
    |                                             |       |
    |                                             |   Runner.run()
    |<---- Completed task with stock report ------|<------+
```

The warehouse returns a task with a structured result. Other services can reply immediately with a message or ask for more input. The [A2A core concepts](https://a2a-protocol.org/v1.0.0/topics/key-concepts/) describe the objects exchanged at each step.

| Protocol concept | What it means for the warehouse lookup |
| --- | --- |
| Agent Card | Describes the warehouse's skills, endpoints, and supported formats. The application chooses which endpoint to trust. |
| Message and Part | A message contains one or more parts. The request has a text part. A reply can include structured data. |
| Task | A unit of work with an ID and a status. A recount might still be in progress when the caller gets the ID. |
| Artifact | A result produced by a task. The stock report contains a JSON data part with the product and available quantity. |
| Context | Groups related interactions. Two stock checks can share a `context_id` while each has its own task ID. |

To decide what to do next, inspect the [task lifecycle](https://a2a-protocol.org/v1.0.0/topics/life-of-a-task/). For example, [answer an input request](client.md#respond-to-an-input-request) on the same task, or [start another task in the same conversation](client.md#continue-a-conversation) after the first one completes.

## Supported protocol features

The [client](../ref/extensions/a2a/client.md) uses **A2A 1.0 over JSON-RPC**. It validates an Agent Card and supports `SendMessage`, `GetTask`, and `CancelTask`. It can poll for updates. For streaming subscriptions, push notifications, required extensions, tenant-specific interfaces, or other bindings, use the official A2A Python SDK directly.

The [executor](../ref/extensions/a2a/executor.md) connects one agent to the official SDK's request handler. The handler serves the protocol and manages public tasks. The executor runs the agent and can [publish progress and artifacts](executor.md#publish-progress-and-artifacts) to the handler's event stream. Your application controls authentication, authorization, and private run state.

See the [A2A 1.0 specification](https://a2a-protocol.org/v1.0.0/specification/) for the complete set of operations and wire formats.
