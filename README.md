# OpenAI Agents SDK

Build agents in Python with the Codex harness.

v1 embeds the Codex CLI's agent loop in your Python process. Your application supplies its tools and access controls.

<a id="install"></a>

## Installation

[Install v1](native/codex/README.md#install-v1) in your project's Python environment. Choose a v1 release from [GitHub Releases](https://github.com/openai/openai-agents-python/releases) whose example imports `openai_agents`. Its wheel includes the compiled Codex engine. If you are starting fresh, [create a virtual environment](native/codex/README.md#create-an-environment). Then [copy the pip command for your platform](native/codex/README.md#install-from-a-github-release). Set `OPENAI_API_KEY` to your API key and `OPENAI_MODEL` to an OpenAI model ID your project can use.

For an existing v0 application, see [Moving from v0](#moving-from-v0).

<details>
<summary>Set the API key and model</summary>

Replace `your_api_key_here` with your [OpenAI API key](https://platform.openai.com/docs/quickstart#create-and-export-an-api-key) and `your_model_id_here` with a model ID your project can use.

**macOS or Linux**

```sh
export OPENAI_API_KEY="your_api_key_here"
export OPENAI_MODEL="your_model_id_here"
```

**Windows PowerShell**

```powershell
$env:OPENAI_API_KEY = "your_api_key_here"
$env:OPENAI_MODEL = "your_model_id_here"
```

</details>

<a id="hello-world-example"></a>
<a id="example"></a>
<a id="run-your-first-agent"></a>

## Run an agent with a Python tool

Save this order lookup as `orders.py`.

```python
import asyncio
import os

from openai_agents import Agent, Runner
from openai_agents.codex import function_tool


@function_tool
def delivery_date(order_id: str) -> str:
    """Look up the expected delivery date for an order."""
    return {"A12": "Friday"}.get(order_id, "Unknown order")


agent = Agent(
    model=os.environ["OPENAI_MODEL"],
    instructions="Use delivery_date to check the order before you answer.",
    tools=[delivery_date],
)
result = asyncio.run(Runner.run(agent, "When will order A12 arrive?"))
print(result.output_text)
```

The run makes billable model requests. Run the script.

```sh
python orders.py
```

Check that the answer reports Friday as the delivery day.

<a id="start-here"></a>
<a id="choose-your-path"></a>

## Next steps

- Give an agent access to files or commands by choosing [where commands run](native/codex/README.md#choose-where-to-run-commands).
- Continue a conversation or resume it later with [sessions and checkpoints](native/codex/README.md#run-and-resume-a-conversation).
- For a v0 workflow, start with [Moving from v0](MIGRATION.md). If it uses a Python model adapter such as LiteLLM, keep it on the supported **Classic** subpackage, `openai_agents.classic`, while you migrate.
- For a local build or optional features, see [build from source](native/codex/README.md#build-from-source) and [optional dependencies](native/codex/README.md#install-optional-dependencies).

## Why Codex?

We chose the [Codex harness](https://developers.openai.com/blog/codex-as-a-platform) so your Python agent can use the same loop Codex uses to carry long tasks through multiple steps.

- **React to tool results.** With [workspace access](native/codex/README.md#choose-where-to-run-commands), an agent can investigate a failing test, use the failure output to guide an edit, and rerun the test.
- **Keep working on long tasks.** Codex can [compact a growing conversation](https://openai.com/index/unrolling-the-codex-agent-loop/) before its history exceeds the model's context window.
- **Pick up where work stopped.** Your app can save a checkpoint and resume the conversation on another worker.

As SDK releases adopt improvements to the Codex loop, your app can use them without rewriting those improvements in Python. Your app controls its tools, data, access checks, and storage. See [what runs where](native/codex/README.md#hosting-and-data-retention).

<a id="choose-an-interface"></a>

## Choose an agent product

Use the [Agents SDK](native/codex/README.md#install-v1) to build your own agent on the Codex runtime. Use the [Codex SDK](https://learn.chatgpt.com/docs/codex-sdk) to run the Codex coding agent from your app.

For example, suppose a CI job fails.

- With the **Agents SDK**, create an `Agent` with your instructions and Python tools for reading logs, then define retry rules and approval steps in your application.
- With the **Codex SDK**, start a Codex thread in the repository and ask Codex to inspect the failure, edit the code, and rerun tests.

| Product | When to use it | Who manages the runtime | Example |
| --- | --- | --- | --- |
| [Agents SDK](native/codex/README.md#install-v1) | Define and host your own agent and tools in Python. | Your Python process runs the shared Codex engine. | Look up a customer's order with a Python tool. |
| [Agents API](https://developers.openai.com/api/docs/guides/agents-api/overview) | Configure your own agent for OpenAI to run. | OpenAI runs the loop and maintains session state. | Investigate an alert and resume the same session. |
| [Codex SDK](https://learn.chatgpt.com/docs/codex-sdk) | Give the existing Codex coding agent a task. | You run Codex locally through its Python library and [App Server](https://learn.chatgpt.com/docs/app-server). | Diagnose a failing CI job in a repository. |

To call a model directly or implement your own agent loop, use the [Responses API](https://developers.openai.com/api/reference/resources/responses/methods/create/).

**Running on premises.** Choose the [Agents SDK](native/codex/README.md#install-v1) to run the agent loop on your infrastructure. By default, the v1 Codex runtime sends model requests to the [OpenAI Responses API](https://developers.openai.com/api/reference/resources/responses/methods/create/). Select an OpenAI model by ID. With the [Agents API](https://developers.openai.com/api/docs/guides/agents-api/overview), you can host the [sandbox](https://developers.openai.com/api/docs/guides/agents-api/environments/self-hosted), but OpenAI runs the loop and manages session state.

**Zero Data Retention (ZDR).** The [Agents API](https://developers.openai.com/api/docs/guides/agents-api/overview) does not support ZDR at this time. Use the [Agents SDK](native/codex/README.md#install-v1) with ZDR enabled for an approved organization or project and [eligible endpoints and features](https://developers.openai.com/api/docs/guides/your-data). For Classic, set `OPENAI_AGENTS_DISABLE_TRACING=1` before application startup and do not re-enable tracing in code. See the [v0 tracing guide](https://openai.github.io/openai-agents-python/tracing/). This setting does not configure Codex telemetry. See [hosting and data retention](native/codex/README.md#hosting-and-data-retention) for details about local state and telemetry.

## Moving from v0

The distribution name remains `openai-agents`, but v1 imports start with `openai_agents`. There is no `agents` alias or automatic migration. Existing workflows can keep the Python loop under Classic, and speech-to-speech applications can use Realtime. Classic support during v1.x focuses on major bugs and security fixes.

To keep the Python loop, [update your imports](MIGRATION.md#update-existing-imports) or [copy the migration prompt](MIGRATION.md#migration-prompt). The guide also shows how to [split mixed Classic and Realtime imports](MIGRATION.md#split-mixed-imports) and [port a text turn to Codex](MIGRATION.md#port-a-text-turn-to-codex). Historical v0 examples can still use `agents` imports, so apply the mapping before using them with v1.
