<a id="openai-agents-sdk"></a>

# OpenAI Agents SDK for Python

<a id="why-codex"></a>

In **v1 alpha**, [Codex](https://github.com/openai/codex) runs the agent loop inside your Python application. It sends model requests and calls the functions you provide. You decide which calls need approval.

<a id="install"></a>
<a id="installation"></a>

- [Run your first agent](docs/v1/quickstart.md) with the [alpha.3 release](https://github.com/openai/openai-agents-python/releases/tag/v1.0.0-alpha.3).
- [Migrate from v0](MIGRATION.md) to keep the Python loop or switch to Codex.
- Browse the [v1 guides and API reference](https://openai.github.io/openai-agents-python/beta/v1/).

<a id="hello-world-example"></a>
<a id="example"></a>
<a id="run-your-first-agent"></a>

## Run an agent with a Python tool

After setting `OPENAI_API_KEY` and `OPENAI_MODEL` in the quickstart, save this example as `orders.py`. It makes billable model requests and looks up a sample order.

```python
import asyncio
import os

from openai_agents import Agent
from openai_agents.codex import function_tool


@function_tool
def delivery_date(order_id: str) -> str:
    """Look up the expected delivery date for an order."""
    return {"A12": "Friday"}.get(order_id, "Unknown order")


agent = Agent(
    model=os.environ["OPENAI_MODEL"],
    instructions="Check the order with delivery_date first.",
    tools=[delivery_date],
)
result = asyncio.run(agent.run("When will order A12 arrive?"))
print(result.output_text)
```

Run `python orders.py`. The answer should say Friday. In a real application, check the current user's access before reading an order.

<a id="start-here"></a>
<a id="choose-your-path"></a>

## Next steps

- [Approve or deny a tool call](docs/v1/tools.md#approve-or-deny-a-call).
- [Continue a conversation](docs/v1/sessions.md) or [stream an answer](docs/v1/streaming.md).
- [Validate a JSON answer](docs/v1/results.md) before using it in Python.
- [Choose where commands run](docs/v1/runtime.md#where-code-runs) or explore the [sandbox examples](examples/codex/README.md).

With a [development build](native/codex/README.md#build-from-source), you can also [call a specialist agent as a tool](examples/codex/README.md#trace-a-reviewed-result-offline) or [choose which MCP tools to expose](examples/codex/tool_access.md#expose-selected-mcp-tools).

<a id="choose-an-interface"></a>

## Choose an agent product

Use the SDK when your Python application owns the loop and tools. Choose the [Agents API](https://developers.openai.com/api/docs/guides/agents-api/overview) for an OpenAI-hosted loop and managed sessions, or the [Responses API](https://developers.openai.com/api/reference/resources/responses/methods/create/) for direct model calls. Learn how the shared Codex core works in [Codex as a platform](https://developers.openai.com/blog/codex-as-a-platform) and [the Codex agent loop](https://openai.com/index/unrolling-the-codex-agent-loop/).

## Hosting and data retention

The SDK sends model requests to the configured endpoint even when you host the loop. Review the [runtime and data retention guidance](docs/v1/runtime.md#zero-data-retention) for endpoint requirements, logs, and traces.

## Moving from v0

v1 imports start with `openai_agents`, with no `agents` alias. Keep Python workflows on `openai_agents.classic` while migrating, or use `openai_agents.realtime` for speech-to-speech applications. Classic support during v1.x focuses on major bugs and security fixes.
