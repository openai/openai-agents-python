# OpenAI Agents SDK

Build a Python agent powered by the **Codex harness**. Use v1 of the Agents SDK to run the agent loop in your Python process. Try the [order lookup](#run-an-agent-with-a-python-tool) to see Codex call your Python function and send the delivery date back to the model.

## Why Codex?

- **Open source.** Inspect the [code behind the agent loop](https://github.com/openai/codex). Choose your own tools, approval rules, and session storage in Python.
- **Proven in production.** Reuse the [agent loop behind the Codex app, CLI, and IDE extension](https://developers.openai.com/blog/codex-as-a-platform). Get updates through the SDK without running a separate Codex service.
- **Performance on long tasks.** Codex can retain reasoning across tool calls and [compact long conversations](https://openai.com/index/unrolling-the-codex-agent-loop/) to help the model build on earlier work. See [OpenAI's Responses API study](https://openai.com/index/how-two-settings-tripled-our-arc-agi-3-scores/) for an example of GPT-5.6 Sol scoring higher on ARC-AGI-3 with fewer output tokens.

<a id="install"></a>

## Installation

1. Use your project's Python environment, or [create one](native/codex/README.md#create-an-environment).
2. Choose a v1 release from [GitHub Releases](https://github.com/openai/openai-agents-python/releases) whose example imports `openai_agents`.
3. Run the pip command for your platform from the release notes. The wheel includes the compiled Codex engine.
4. Set `OPENAI_API_KEY` and `OPENAI_MODEL` as shown below.

<details>
<summary>Set the API key and model</summary>

Replace `your_api_key_here` with your [OpenAI API key](https://platform.openai.com/docs/quickstart#create-and-export-an-api-key) and `your_model_id_here` with a model ID available to your project.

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

For source builds or optional dependencies, see the [installation guide](native/codex/README.md#install-v1).

For v0 applications, see [Moving from v0](#moving-from-v0).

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

Run the script. It makes billable model requests.

```sh
python orders.py
```

The answer should report Friday as the delivery day.

<a id="start-here"></a>
<a id="choose-your-path"></a>

## Next steps

- Give an agent [access to files or commands](native/codex/README.md#choose-where-to-run-commands).
- Continue or resume a conversation with [sessions and checkpoints](native/codex/README.md#run-and-resume-a-conversation).

<a id="choose-an-interface"></a>

## Choose an agent product

**Start with the [Agents SDK](#installation) for most Python agents.** Use it to define your agent's instructions, tools, and approval rules. Reserve the [Codex SDK](https://learn.chatgpt.com/docs/codex-sdk) for controlling the existing Codex coding agent. For example, use it to start or resume a local Codex thread from an IDE or on a devbox.

| Product | When to use it | Who runs the agent loop | Example |
| --- | --- | --- | --- |
| [Agents SDK](#installation) | Build a custom agent in Python. | Your Python process, with the Codex harness. | Look up an order and require approval before changing the delivery address. |
| [Agents API](https://developers.openai.com/api/docs/guides/agents-api/overview) | Have OpenAI run your agent and manage its sessions. | OpenAI, even with a [self-hosted sandbox](https://developers.openai.com/api/docs/guides/agents-api/environments/self-hosted). | Investigate an alert and resume the same session later. |
| [Codex SDK](https://learn.chatgpt.com/docs/codex-sdk) | Give Codex a coding task in a local repository. | A local Codex process, controlled from your app. | Ask Codex to fix a failing test and rerun it. |

To call a model directly or write your own agent loop, use the [Responses API](https://developers.openai.com/api/reference/resources/responses/methods/create/).

## Hosting and data retention

Run the agent loop and Python tools on your own infrastructure, including on premises. By default, the v1 Codex runtime sends model requests to the OpenAI Responses API. Those requests include prompts and tool results, such as the delivery date from the order lookup.

**Zero Data Retention (ZDR).** To use ZDR with the Responses API, get OpenAI's approval, enable ZDR for your organization or project, and use [eligible endpoints and features](https://developers.openai.com/api/docs/guides/your-data). Manage retention for your own saved sessions, tool data, logs, and traces separately.

For Classic, set `OPENAI_AGENTS_DISABLE_TRACING=1` before startup to disable Python tracing. Configure any Codex telemetry separately. See [hosting and data retention](native/codex/README.md#hosting-and-data-retention) for details.

## Moving from v0

- v1 imports start with `openai_agents`. There is no `agents` alias.
- Keep existing Python workflows on `openai_agents.classic`, or use `openai_agents.realtime` for speech-to-speech applications.
- Follow the [migration guide](MIGRATION.md) to update imports and move one workflow at a time.
