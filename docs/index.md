# OpenAI Agents SDK

The [OpenAI Agents SDK](https://github.com/openai/openai-agents-python) enables you to build agentic AI apps in a lightweight, easy-to-use package with very few abstractions. It's a production-ready upgrade of our previous experimentation for agents, [Swarm](https://github.com/openai/swarm/tree/main). The Agents SDK has a very small set of primitives:

-   **Agents**, which are LLMs equipped with instructions and tools
-   **Agents as tools / Handoffs**, which allow agents to delegate to other agents for specific tasks
-   **Guardrails**, which enable validation of agent inputs and outputs

In combination with Python, these primitives are powerful enough to express complex relationships between tools and agents, and allow you to build real-world applications without a steep learning curve. In addition, the SDK comes with built-in **tracing** that lets you visualize and debug your agentic flows, as well as evaluate them and even fine-tune models for your application.

## Why use the Agents SDK

The SDK has two driving design principles:

1. Enough features to be worth using, but few enough primitives to make it quick to learn.
2. Works great out of the box, but you can customize exactly what happens.

Here are the main features of the SDK:

-   **Agents**: Build agents with instructions, tools, guardrails, handoffs, and a built-in loop that continues until the task is complete.
-   **Sandbox agents**: Run specialists inside real isolated workspaces. Sandbox agents support manifest-defined files, sandbox client selection, and resumable sandbox sessions.
-   **Realtime agents**: Build powerful voice agents with `gpt-realtime-2.1`, automatic interruption detection, context management, guardrails, and more.
-   **Voice agents**: Build voice pipelines that combine speech-to-text, an agent workflow, and text-to-speech.
-   **Python-first**: Use built-in language features to orchestrate and chain agents, rather than needing to learn new abstractions.
-   **Agents as tools / Handoffs**: A powerful mechanism for coordinating and delegating work across multiple agents.
-   **Guardrails**: Run input validation and safety checks in parallel with agent execution, and fail fast when checks do not pass.
-   **Function tools**: Turn any Python function into a tool with automatic schema generation and Pydantic-powered validation.
-   **MCP server tool calling**: Built-in integration that exposes remote MCP tools to agents alongside function tools.
-   **Sessions**: A persistent memory layer for maintaining working context within an agent loop.
-   **Human in the loop**: Built-in mechanisms for involving humans during agent runs.
-   **Tracing**: Built-in tracing for visualizing, debugging, and monitoring workflows, with support for the OpenAI suite of evaluation, fine-tuning, and distillation tools.

<a id="agents-sdk-or-responses-api"></a>

## Choose an agent product

Use the [Agents SDK](quickstart.md) to build your own agent. Use the [Codex SDK](https://learn.chatgpt.com/docs/codex-sdk) to run Codex from your app.

For example, suppose a CI job fails.

- With the **Agents SDK**, create an `Agent` with your instructions, Python tools for reading logs, retry rules, and approval steps.
- With the **Codex SDK**, start a Codex thread in the repository and ask Codex to inspect the failure, edit the code, and rerun tests.

<div class="product-choice-table" markdown="1">

| Product | When to use it | Who manages the runtime | Example |
| --- | --- | --- | --- |
| [Agents SDK](quickstart.md) | Define and host your own agent and tools in Python. | Your Python process runs the v0 Python loop. | Route a billing question to a specialist and check the answer with a guardrail. |
| [Agents API](https://developers.openai.com/api/docs/guides/agents-api/overview) | Configure your own agent for OpenAI to run. | OpenAI runs the loop and maintains session state. | Investigate an alert and resume the same session. |
| [Codex SDK](https://learn.chatgpt.com/docs/codex-sdk) | Give the existing Codex coding agent a task. | You run Codex locally through its Python library and App Server. | Diagnose a failing CI job in a repository. |

</div>

To call a model directly or implement your own agent loop, use the [Responses API](https://developers.openai.com/api/reference/resources/responses/methods/create/).

**Running on premises.** Choose the [Agents SDK](quickstart.md) to run the agent loop on your infrastructure. With the default OpenAI provider, model requests go to OpenAI. You can also use [other model providers](models/index.md#non-openai-models). With the [Agents API](https://developers.openai.com/api/docs/guides/agents-api/overview), you can host the [sandbox](https://developers.openai.com/api/docs/guides/agents-api/environments/self-hosted), but OpenAI runs the loop and manages session state.

**Zero Data Retention (ZDR).** The [Agents API](https://developers.openai.com/api/docs/guides/agents-api/overview) does not support ZDR at this time. Use the [Agents SDK](quickstart.md) with ZDR enabled for an approved organization or project and [eligible endpoints and features](https://developers.openai.com/api/docs/guides/your-data). Disable tracing before a ZDR run with `OPENAI_AGENTS_DISABLE_TRACING=1`. See [Tracing](tracing.md).

The v0 [Agents SDK](quickstart.md) uses the [Responses API](https://developers.openai.com/api/reference/resources/responses/methods/create/) by default for OpenAI models. For workspace tasks, see [Sandbox agents](sandbox_agents.md).

## Installation

```bash
pip install openai-agents
```

## Hello world example

```python
from agents import Agent, Runner

agent = Agent(name="Assistant", instructions="You are a helpful assistant")

result = Runner.run_sync(agent, "Write a haiku about recursion in programming.")
print(result.final_output)

# Code within the code,
# Functions calling themselves,
# Infinite loop's dance.
```

(_If running this, ensure you set the `OPENAI_API_KEY` environment variable_)

```bash
export OPENAI_API_KEY=sk-...
```

## Start here

-   Build your first text-based agent with the [Quickstart](quickstart.md).
-   Then decide how you want to carry state across turns in [Running agents](running_agents.md#choose-a-memory-strategy).
-   If the task depends on real files, repos, or isolated per-agent workspace state, read the [Sandbox agents quickstart](sandbox_agents.md).
-   If you are deciding between handoffs and manager-style orchestration, read [Agent orchestration](multi_agent.md).

## Choose your path

Use this table when you know the job you want to do, but not which page explains it.

| Goal | Start here |
| --- | --- |
| Build the first text agent and see one complete run | [Quickstart](quickstart.md) |
| Add function tools, hosted tools, or agents as tools | [Tools](tools.md) |
| Run a coding, review, or document agent inside a real isolated workspace | [Sandbox agents quickstart](sandbox_agents.md) and [Sandbox clients](sandbox/clients.md) |
| Decide between handoffs and manager-style orchestration | [Agent orchestration](multi_agent.md) |
| Keep memory across turns | [Running agents](running_agents.md#choose-a-memory-strategy) and [Sessions](sessions/index.md) |
| Use OpenAI models, websocket transport, or non-OpenAI providers | [Models](models/index.md) |
| Review outputs, run items, interruptions, and resume state | [Results](results.md) |
| Build a low-latency voice agent with `gpt-realtime-2.1` | [Realtime agents quickstart](realtime/quickstart.md) and [Realtime transport](realtime/transport.md) |
| Build a speech-to-text / agent / text-to-speech pipeline | [Voice pipeline quickstart](voice/quickstart.md) |
