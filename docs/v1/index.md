# OpenAI Agents SDK

Build a Python agent powered by the **Codex harness**. Give your agent an [order lookup](#run-an-agent-with-a-python-tool) so it can answer "When will order A12 arrive?" The v1 Agents SDK runs the harness inside your Python app to handle calls between the model and your function.

## Why Codex?

- **Open agent harness.** Explore the [open-source code](https://github.com/openai/codex) to see how Codex calls tools and manages conversation history.
- **Battle-tested in production.** Your agent uses the [same core loop as the Codex app, CLI, and IDE extension](https://developers.openai.com/blog/codex-as-a-platform).
- **Frontier model performance.** Codex can retain reasoning across tool calls and [compact long conversations](https://openai.com/index/unrolling-the-codex-agent-loop/) so the model can build on earlier work. In [a separate Responses API experiment](https://openai.com/index/how-two-settings-tripled-our-arc-agi-3-scores/), these techniques raised GPT-5.6 Sol's score on the public ARC-AGI-3 tasks from 13.3% to 38.3% while using one-sixth as many output tokens.

## Installation

[Install v1](quickstart.md#2-install-v1) in your project's Python environment. If you are starting fresh, you can [create a virtual environment](quickstart.md#1-choose-a-python-environment). Set `OPENAI_API_KEY` to your API key and `OPENAI_MODEL` to an OpenAI model ID your project can use.

??? note "Set the API key and model"

    Replace `your_api_key_here` with your [OpenAI API key](https://platform.openai.com/docs/quickstart#create-and-export-an-api-key).

    **macOS or Linux**

    ```sh
    export OPENAI_API_KEY="your_api_key_here"
    export OPENAI_MODEL="gpt-5.4"
    ```

    **Windows PowerShell**

    ```powershell
    $env:OPENAI_API_KEY = "your_api_key_here"
    $env:OPENAI_MODEL = "gpt-5.4"
    ```

<a id="hello-world-example"></a>
<a id="example"></a>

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

The run makes billable model requests. Run the script.

```sh
python orders.py
```

Check that the answer reports Friday as the delivery day. To see each step, [follow the order lookup through one turn](runtime.md#follow-an-order-lookup-through-one-turn).

<a id="start-here"></a>
<a id="choose-your-path"></a>

## Next steps

- [Stream the answer](quickstart.md#stream-the-answer) with `agent.stream(prompt)` or [ask a follow-up](quickstart.md#ask-a-follow-up) with `agent.session()`.
- Give an agent access to files or commands by choosing [where code runs](runtime.md#where-code-runs).
- Continue a conversation or resume it later with [sessions and checkpoints](runtime.md#what-survives-the-turn).
- For an earlier v1 preview, check the [deprecated Codex APIs and their replacements](migration.md#migrate-an-earlier-codex-preview).
- For a v0 workflow, start with [Compare v0 and v1](migration.md). If it uses a Python model adapter such as LiteLLM, keep it on the supported **Classic** subpackage, `openai_agents.classic`, while you migrate.

<a id="choose-an-interface"></a>

## Choose an agent product

**We recommend the [Agents SDK](quickstart.md) for most Python agents.**

<div class="product-choice-table" markdown="1">

| Product | When to use it | Who runs the agent loop | Example |
| --- | --- | --- | --- |
| [Agents SDK](quickstart.md) | Build a custom agent in Python. | Your Python process, with the Codex harness. | Look up an order and require approval before changing the delivery address. |
| [Agents API](https://developers.openai.com/api/docs/guides/agents-api/overview) | Have OpenAI run your agent and manage its sessions. | OpenAI, even with a [self-hosted sandbox](https://developers.openai.com/api/docs/guides/agents-api/environments/self-hosted). | Investigate an alert and resume the same session later. |

</div>

To call a model directly or write your own agent loop, use the [Responses API](https://developers.openai.com/api/reference/resources/responses/methods/create/).

## Hosting and data retention

If your application requires **Zero Data Retention (ZDR)**, you can use the Agents SDK in two ways.

- **Run the Agents SDK on your own infrastructure.** To keep model requests on your network, use a compatible model endpoint you host.
- **Use the Agents SDK with a [ZDR-eligible OpenAI endpoint](https://developers.openai.com/api/docs/guides/your-data), such as the Responses API.** With OpenAI's approval, enable ZDR for your organization or project and use eligible features.

[Review ZDR requirements and tracing settings](runtime.md#zero-data-retention).
