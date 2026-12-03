# OpenAI Agents SDK

Build a Python agent powered by the **Codex harness**. Give your agent an [order lookup](#run-an-agent-with-a-python-tool) so it can answer "When will order A12 arrive?" The v1 Agents SDK runs the harness inside your Python app to handle calls between the model and your function.

## Why Codex?

- **Open agent harness.** Explore the [open-source code](https://github.com/openai/codex) to see how Codex calls tools and manages conversation history.
- **Battle-tested in production.** Your agent uses the [same core loop as the Codex app, CLI, and IDE extension](https://developers.openai.com/blog/codex-as-a-platform).
- **Frontier model performance.** Codex can retain reasoning across tool calls and [compact long conversations](https://openai.com/index/unrolling-the-codex-agent-loop/) so the model can build on earlier work. In [a separate Responses API experiment](https://openai.com/index/how-two-settings-tripled-our-arc-agi-3-scores/), these techniques raised GPT-5.6 Sol's score on the public ARC-AGI-3 tasks from 13.3% to 38.3% while using one-sixth as many output tokens.

<a id="install"></a>

## Installation

1. Use your project's Python environment, or [create one](native/codex/README.md#create-an-environment).
2. Find the latest v1 release on [GitHub Releases](https://github.com/openai/openai-agents-python/releases).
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

from openai_agents import Agent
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
result = asyncio.run(agent.run("When will order A12 arrive?"))
print(result.output_text)
```

Run the script. It makes billable model requests.

```sh
python orders.py
```

The answer should report Friday as the delivery day.

In source builds, pass `instructions` to replace the default [Codex prompt](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/models-manager/models.json) or add `instructions_mode="codex"` to append your text to it.

<a id="start-here"></a>
<a id="choose-your-path"></a>

## Next steps

- Use `agent.stream(prompt)` for live output or `agent.session()` for follow-up questions. Try the [quickstart examples](docs/v1/quickstart.md#stream-the-answer).
- Give an agent [access to files or commands](native/codex/README.md#choose-where-to-run-commands).
- Continue or resume a conversation with [sessions and checkpoints](native/codex/README.md#run-and-resume-a-conversation).

<a id="choose-an-interface"></a>

## Choose an agent product

**We recommend the [Agents SDK](#installation) for most Python agents.**

| Product | When to use it | Who runs the agent loop | Example |
| --- | --- | --- | --- |
| [Agents SDK](#installation) | Build a custom agent in Python. | Your Python process, with the Codex harness. | Look up an order and require approval before changing the delivery address. |
| [Agents API](https://developers.openai.com/api/docs/guides/agents-api/overview) | Have OpenAI run your agent and manage its sessions. | OpenAI, even with a [self-hosted sandbox](https://developers.openai.com/api/docs/guides/agents-api/environments/self-hosted). | Investigate an alert and resume the same session later. |

To call a model directly or write your own agent loop, use the [Responses API](https://developers.openai.com/api/reference/resources/responses/methods/create/).

## Hosting and data retention

If your application requires **Zero Data Retention (ZDR)**, you can use the Agents SDK in two ways.

- **Run the Agents SDK on your own infrastructure.** To keep model requests on your network, use a compatible model endpoint you host.
- **Use the Agents SDK with a [ZDR-eligible OpenAI endpoint](https://developers.openai.com/api/docs/guides/your-data), such as the Responses API.** With OpenAI's approval, enable ZDR for your organization or project and use eligible features.

[Review ZDR requirements and tracing settings](native/codex/README.md#zero-data-retention).

## Moving from v0

- v1 imports start with `openai_agents`. There is no `agents` alias.
- Keep existing Python workflows on `openai_agents.classic`, or use `openai_agents.realtime` for speech-to-speech applications.
- Follow the [migration guide](MIGRATION.md) to update imports and move one workflow at a time.
