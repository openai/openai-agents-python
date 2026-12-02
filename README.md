# OpenAI Agents SDK

Build agents in Python with the Codex harness. v1 reuses the Codex CLI's agent loop for tool calls and long-running work inside your Python process.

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

## Why Codex?

The [Codex harness](https://developers.openai.com/blog/codex-as-a-platform) gives Python agents the same loop Codex uses for multi-step work.

- **React to tool results.** Use a failing test's output to guide an edit, then rerun the test.
- **Handle long tasks.** [Compact a growing conversation](https://openai.com/index/unrolling-the-codex-agent-loop/) before it exceeds the model's context window.
- **Resume work.** Save a checkpoint and continue the conversation on another worker.

SDK upgrades can bring improvements to that shared loop. Your app controls tools, access checks, approvals, and storage.

<a id="choose-an-interface"></a>

## Choose an agent product

| Product | Use it to | Runtime | Example |
| --- | --- | --- | --- |
| Agents SDK | Build your own Python agent. | Your process runs the Codex loop. | Order lookup |
| [Agents API](https://developers.openai.com/api/docs/guides/agents-api/overview) | Configure a hosted agent. | OpenAI runs the loop and manages sessions. | Alert investigation |
| [Codex SDK](https://learn.chatgpt.com/docs/codex-sdk) | Automate Codex coding tasks. | The Python library controls a local [App Server](https://learn.chatgpt.com/docs/app-server). | Fix a failing test |

**A failing CI job**

- With the **Agents SDK**, supply Python tools to read logs and define your own retry rules and approvals.
- With the **Codex SDK**, ask Codex to inspect the repository, edit the code, and rerun tests.

To call a model directly or write your own loop, use the [Responses API](https://developers.openai.com/api/reference/resources/responses/methods/create/).

- **On premises.** The SDK runs the loop on your infrastructure and sends model requests to OpenAI by default. OpenAI runs the Agents API loop even if you host its sandbox.
- **Zero Data Retention (ZDR).** The Agents API does not support ZDR. For ZDR with the SDK, enable it for an approved organization or project and use eligible endpoints and features. Disable Classic tracing before startup for those runs.

See [hosting and data retention](native/codex/README.md#hosting-and-data-retention) for the conditions and setup.

## Moving from v0

- v1 imports start with `openai_agents`. There is no `agents` alias.
- Keep existing Python workflows on `openai_agents.classic`, or use `openai_agents.realtime` for speech-to-speech applications.
- [Copy the migration prompt](MIGRATION.md#migration-prompt) or [split mixed imports](MIGRATION.md#split-mixed-imports).
