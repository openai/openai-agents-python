<a id="openai-agents-sdk"></a>

# OpenAI Agents SDK for Python

<a id="why-codex"></a>

In **v1 alpha**, Codex runs the agent loop inside your Python application. It sends model requests and calls the functions you provide. You decide which calls need approval.

<a id="installation"></a>

<div class="guide-links" markdown="1">

- [Quickstart](quickstart.md) Install the SDK and run your first agent.
- [Migrate from v0](migration.md) Keep the Python loop or switch to Codex.

</div>

<a id="hello-world-example"></a>
<a id="example"></a>

## Run an agent

After setup, save this as `tutor.py`. The agent sends a billable model request and prints the answer.

```python
import asyncio
import os

from openai_agents import Agent

agent = Agent(model=os.environ["OPENAI_MODEL"])
question = "When did the Western Roman Empire fall?"
result = asyncio.run(agent.run(question))
print(result.output_text)
```

Run `python tutor.py`. The answer should identify 476 CE.

<a id="start-here"></a>
<a id="choose-your-path"></a>
<a id="next-steps"></a>
<a id="run-an-agent-with-a-python-tool"></a>

## Build your agent

- [Add a Python tool](tools.md) to look up orders and approve individual calls.
- [Keep a session open](sessions.md) for follow-up questions or save it for later.
- [Stream an answer](streaming.md) to display text as it arrives.
- [Validate a JSON answer](results.md) before using it in Python.
- [Choose an execution environment](runtime.md#where-code-runs) for commands and file access.
- [Try a sandbox example](https://github.com/openai/openai-agents-python/blob/v1-alpha/examples/codex/README.md) to fix a bug in a disposable workspace.

These guides use [v1.0.0-alpha.3](https://github.com/openai/openai-agents-python/releases/tag/v1.0.0-alpha.3). The [API reference](https://openai.github.io/openai-agents-python/beta/v1/ref/codex/) follows the `v1-alpha` development branch.

With a development build, you can also [call a specialist agent as a tool](https://github.com/openai/openai-agents-python/blob/v1-alpha/examples/codex/README.md#trace-a-reviewed-result-offline) or [choose which MCP tools to expose](https://github.com/openai/openai-agents-python/blob/v1-alpha/examples/codex/tool_access.md#expose-selected-mcp-tools).

<a id="choose-an-interface"></a>
<a id="choose-an-agent-product"></a>

## Where the agent runs

Use the SDK when your Python application owns the agent loop and tools. Choose the [Agents API](https://developers.openai.com/api/docs/guides/agents-api/overview) for an OpenAI-hosted loop and managed sessions, or the [Responses API](https://developers.openai.com/api/reference/resources/responses/methods/create/) for direct model calls.

<a id="hosting-and-data-retention"></a>

By default, the SDK sends prompts and tool results to OpenAI. Review [data retention](runtime.md#zero-data-retention) for both the model endpoint and your application.
