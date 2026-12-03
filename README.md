<a id="openai-agents-sdk"></a>

# OpenAI Agents SDK for Python

In v1 alpha, the **Codex harness** runs the agent loop in your Python app. With one `agent.run()`, your agent can [find a bug in a Python function](#find-a-bug-in-a-python-function).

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
<a id="track-an-order-with-two-tools"></a>

## Find a bug in a Python function

Give your agent a customer report and a Python tool. The model can call the tool but can't see its source code. It chooses which order totals to try.

[Set up the SDK and credentials](docs/v1/quickstart.md), then save this as `check_fees.py`. Each run makes billable model requests.

```python
import asyncio
import os

from openai_agents import Agent, codex


@codex.function_tool
def shipping_fee(total: int) -> str:
    """Quote shipping for a USD total."""
    fee = "free" if total > 50 else "$4.99"
    print(f"Shipping on ${total}: {fee}")
    return fee


agent = Agent(
    model=os.environ["OPENAI_MODEL"],
    tools=[shipping_fee],
)
task = (
    "Orders of $50 or more ship free. "
    "A customer says we charged them "
    "for shipping anyway. Try up to "
    "three totals to reproduce the bug."
)
result = asyncio.run(agent.run(task))
print(result.output_text)
```

Run `python check_fees.py`. Your Python function prints the fee for each call. For example, you might see these lines before the agent's answer.

```text
Shipping on $49: $4.99
Shipping on $50: $4.99
Shipping on $51: free
```

The **$50 order** should ship free. To repeat that check, set `task = "Check shipping on a $50 order."` Change `>` to `>=` and run the script again. Look for `Shipping on $50: free`.

[Follow the agent loop](docs/v1/runtime.md#one-turn-of-the-agent-loop) to see how the model gets each fee.

**Let the agent fix it.** [Get the sandbox examples](examples/codex/README.md) and run `python examples/codex/local_single_turn.py`. The agent edits a temporary project. The script verifies the fix with the original tests.

<a id="start-here"></a>
<a id="choose-your-path"></a>

## Next steps

- [Approve or deny a tool call](docs/v1/tools.md#approve-or-deny-a-call).
- [Continue a conversation](docs/v1/sessions.md) with `agent.session()`.
- [Stream an answer](docs/v1/streaming.md) with `agent.stream()`.
- [Validate a JSON answer](docs/v1/results.md) before using it in Python.
- [Choose where commands run](docs/v1/runtime.md#where-code-runs).

On `v1-alpha`, [agent instructions](docs/v1/runtime.md#set-agent-instructions) replace the default Codex prompt. To append your text as in alpha.3, add `instructions_mode="codex"`.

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
