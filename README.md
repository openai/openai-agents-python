<a id="openai-agents-sdk"></a>

# OpenAI Agents SDK for Python

In v1 alpha, the **Codex harness** runs the agent loop in your Python app. [Track an order with two tools](#track-an-order-with-two-tools) in one `agent.run()`.

## Why Codex?

- **Open source.** [See how Codex](https://github.com/openai/codex) calls your tools and sends results to the model.
- **Proven in production.** Use the same loop as the [Codex app, CLI, and IDE extension](https://developers.openai.com/blog/codex-as-a-platform).
- **Frontier model performance.** With supported models, Codex can retain reasoning across tool calls and compact long conversations. In a [Responses API experiment](https://openai.com/index/how-two-settings-tripled-our-arc-agi-3-scores/), combining the two raised scores and reduced output tokens.

<a id="install"></a>
<a id="installation"></a>

- [Run your first agent](docs/v1/quickstart.md) with the [alpha.3 release](https://github.com/openai/openai-agents-python/releases/tag/v1.0.0-alpha.3).
- [Migrate from v0](MIGRATION.md) to keep the Python loop or switch to Codex.
- Browse the [v1 guides and API reference](https://openai.github.io/openai-agents-python/beta/v1/).

<a id="hello-world-example"></a>
<a id="example"></a>
<a id="run-your-first-agent"></a>
<a id="run-an-agent-with-a-python-tool"></a>

## Track an order with two tools

One tool finds an order's tracking number. The other uses that number to look up the delivery day.

Complete the [quickstart](docs/v1/quickstart.md), then save this as `track_order.py`. The script uses sample data and makes billable model requests.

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

## Next steps

- [Approve or deny a tool call](docs/v1/tools.md#approve-or-deny-a-call).
- [Continue a conversation](docs/v1/sessions.md) with `agent.session()`.
- [Stream an answer](docs/v1/streaming.md) with `agent.stream()`.
- [Validate a JSON answer](docs/v1/results.md) before using it in Python.
- [Choose where commands run](docs/v1/runtime.md#where-code-runs) or explore the [sandbox examples](examples/codex/README.md).

With a [development build](native/codex/README.md#build-from-source), you can also [call a specialist agent as a tool](examples/codex/README.md#trace-a-reviewed-result-offline) or [choose which MCP tools to expose](examples/codex/tool_access.md#expose-selected-mcp-tools).

<a id="choose-an-interface"></a>
<a id="choose-an-agent-product"></a>

## Where the agent runs

We recommend the [Agents SDK](docs/v1/quickstart.md) for most Python agents. Your app runs the loop and can require approval for actions like changing a delivery address.

Use the [Agents API](https://developers.openai.com/api/docs/guides/agents-api/overview) for an OpenAI-hosted loop and managed sessions. Use the [Responses API](https://developers.openai.com/api/reference/resources/responses/methods/create/) to call a model directly or build your own loop.

## Hosting and data retention

- **On your infrastructure.** Host both the agent and a Responses-compatible model endpoint to keep model requests on your network.
- **With OpenAI.** By default, the SDK sends prompts and tool results to the Responses API. For [Zero Data Retention (ZDR)](https://developers.openai.com/api/docs/guides/your-data), get OpenAI's approval, enable ZDR for your organization or project, and use eligible features.

In either setup, [manage retention](docs/v1/runtime.md#zero-data-retention) for your app's checkpoints, logs, and traces.

## Moving from v0

v1 imports start with `openai_agents`, with no `agents` alias. Keep Python workflows on `openai_agents.classic` while migrating, or use `openai_agents.realtime` for speech-to-speech applications. Classic support during v1.x focuses on major bugs and security fixes.
