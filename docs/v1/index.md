<a id="openai-agents-sdk"></a>

# OpenAI Agents SDK for Python

In v1 alpha, the **Codex harness** runs the agent loop in your Python app. [Track an order with two tools](#track-an-order-with-two-tools) in one `agent.run()`.

## Why Codex?

- **Open source.** [See how Codex](https://github.com/openai/codex) calls your tools and sends results to the model.
- **Proven in production.** Use the same loop as the [Codex app, CLI, and IDE extension](https://developers.openai.com/blog/codex-as-a-platform).
- **Frontier model performance.** With supported models, Codex can retain reasoning across tool calls and compact long conversations. In a [Responses API experiment](https://openai.com/index/how-two-settings-tripled-our-arc-agi-3-scores/), combining the two raised scores and reduced output tokens.

<a id="installation"></a>

<div class="guide-links" markdown="1">

- [Quickstart](quickstart.md) Install the SDK and run your first agent.
- [Migrate from v0](migration.md) Keep the Python loop or switch to Codex.

</div>

<a id="hello-world-example"></a>
<a id="example"></a>
<a id="run-an-agent"></a>
<a id="run-an-agent-with-a-python-tool"></a>

## Track an order with two tools

One tool finds an order's tracking number. The other uses that number to look up the delivery day.

Complete the [quickstart](quickstart.md), then save this as `track_order.py`. The script uses sample data and makes billable model requests.

```python
import asyncio
import os

from openai_agents import Agent
from openai_agents.codex import function_tool


@function_tool
def find_tracking_number(order_id: str) -> str:
    """Find the tracking number for an order."""
    return {"A12": "PK47"}.get(order_id, "Unknown order")


@function_tool
def find_delivery_day(tracking: str) -> str:
    """Find the delivery day using a tracking number."""
    return {"PK47": "Friday"}.get(tracking, "Unknown package")


agent = Agent(
    model=os.environ["OPENAI_MODEL"],
    instructions="Check both records. Report any missing data.",
    tools=[find_tracking_number, find_delivery_day],
)
result = asyncio.run(agent.run("When will order A12 arrive?"))
print(result.output_text)
```

Run `python track_order.py`. The agent should find tracking number `PK47` for order `A12` and tell you the package arrives **Friday**. Try changing `"Friday"` and running it again.

In a real application, check the customer's access before reading order data.

<a id="start-here"></a>
<a id="choose-your-path"></a>
<a id="next-steps"></a>

## Build your agent

- [Require approval for a tool call](tools.md#approve-or-deny-a-call) before an order lookup.
- [Continue a conversation](sessions.md) with `agent.session()`.
- [Stream an answer](streaming.md) with `agent.stream()`.
- [Validate a JSON answer](results.md) before using it in Python.
- [Choose an execution environment](runtime.md#where-code-runs) for commands and file access.
- [Try a sandbox example](https://github.com/openai/openai-agents-python/blob/v1-alpha/examples/codex/README.md) to fix a bug in a disposable workspace.

These guides use [v1.0.0-alpha.3](https://github.com/openai/openai-agents-python/releases/tag/v1.0.0-alpha.3). The [API reference](https://openai.github.io/openai-agents-python/beta/v1/ref/codex/) follows the `v1-alpha` development branch.

With a development build, you can also [call a specialist agent as a tool](https://github.com/openai/openai-agents-python/blob/v1-alpha/examples/codex/README.md#trace-a-reviewed-result-offline) or [choose which MCP tools to expose](https://github.com/openai/openai-agents-python/blob/v1-alpha/examples/codex/tool_access.md#expose-selected-mcp-tools).

<a id="choose-an-interface"></a>
<a id="choose-an-agent-product"></a>

## Where the agent runs

We recommend the [Agents SDK](quickstart.md) for most Python agents. Your app runs the loop and can require approval for actions like changing a delivery address.

Use the [Agents API](https://developers.openai.com/api/docs/guides/agents-api/overview) for an OpenAI-hosted loop and managed sessions. Use the [Responses API](https://developers.openai.com/api/reference/resources/responses/methods/create/) to call a model directly or build your own loop.

## Hosting and data retention

- **On your infrastructure.** Host both the agent and a Responses-compatible model endpoint to keep model requests on your network.
- **With OpenAI.** By default, the SDK sends prompts and tool results to the Responses API. For [Zero Data Retention (ZDR)](https://developers.openai.com/api/docs/guides/your-data), get OpenAI's approval, enable ZDR for your organization or project, and use eligible features.

In either setup, [manage retention](runtime.md#zero-data-retention) for your app's checkpoints, logs, and traces.
