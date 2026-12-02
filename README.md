# OpenAI Agents SDK

Build Python agents that can call your functions, act on the results, and continue conversations. The SDK runs the Codex agent loop inside your Python worker while your application controls its tools, approvals, and storage.

## Install

Follow the [installation guide](native/codex/README.md#install-v1) and choose a v1 build from [GitHub Releases](https://github.com/openai/openai-agents-python/releases) whose example imports `openai_agents`. The release wheel includes the compiled engine. Copy the pip command for your platform from the release notes and run it in a virtual environment. Existing users can jump to [Moving from v0](#moving-from-v0).

## Run your first agent

Set `OPENAI_API_KEY` and `OPENAI_MODEL` in your environment. Save this as `agent.py` and run `python agent.py`. The model request can incur charges.

```python
import asyncio
import os

from openai_agents import Agent
from openai_agents.codex import function_tool


@function_tool
def delivery_days(postal_code: str) -> int:
    """Look up the delivery time for a postal code."""
    return 2 if postal_code.startswith("10") else 5


async def main():
    agent = Agent(
        model=os.environ["OPENAI_MODEL"],
        instructions="Use delivery_days to answer delivery questions.",
        tools=[delivery_days],
    )
    result = await agent.run("How long will delivery to 10001 take?")
    print(result.output_text)


asyncio.run(main())
```

Expect an answer of two days, though the wording can vary.

## Why Codex?

The v1 SDK embeds the engine used by the Codex CLI in your Python worker without running an App Server. When `delivery_days` returns `2`, Codex adds the result to the conversation and asks the model for the next step. With workspace access, it can use a failing test's output to guide an edit and rerun.

Codex can also [compact growing context](https://openai.com/index/unrolling-the-codex-agent-loop/), delegate to child agents, and save checkpoints so another worker can resume the conversation. As SDK versions adopt [Codex loop improvements](https://developers.openai.com/blog/codex-as-a-platform), your application gets them without reimplementing the loop in Python.

See how to [resume a conversation](native/codex/README.md#run-and-resume-a-conversation), [grant workspace access](native/codex/README.md#choose-where-to-run-commands), [add optional dependencies](native/codex/README.md#install-optional-dependencies), or [build from source](native/codex/README.md#build-from-source).

## Choose an interface

| Interface | Task | Who runs the loop or workflow | Example |
| --- | --- | --- | --- |
| [Agents SDK](#install) | Build an agent with your Python tools. | Your Python worker runs Codex. | Estimate delivery time. |
| [Agents API](https://developers.openai.com/api/docs/guides/agents-api/overview) | Let OpenAI run an agent. | OpenAI runs the loop and manages session state. | Investigate an alert and resume the session. |
| [Codex SDK](https://learn.chatgpt.com/docs/codex-sdk) | Automate Codex for coding tasks. | Its Python library controls a local App Server. | Diagnose a failing CI job. |
| [Responses API](https://developers.openai.com/api/reference/resources/responses/methods/create/) | Call a model directly. | Your application manages workflow steps and custom tool calls. | Classify a support ticket. |
| [Codex App Server](https://learn.chatgpt.com/docs/app-server) | Build a custom Codex client. | App Server runs Codex while your client handles the interface. | Build an editor chat with approvals and streamed events. |

Consider the Agents SDK for an on-premises loop or a Zero Data Retention (ZDR) configuration. Model requests still go to the configured provider, and ZDR requires approval and eligible endpoints and features. See [hosting and data retention](native/codex/README.md#hosting-and-data-retention) for the conditions.

## Moving from v0

The distribution name remains `openai-agents`, but v1 imports start with `openai_agents`. There is no `agents` alias or automatic migration. Existing workflows can keep the Python loop under Classic, and speech-to-speech applications can use Realtime. Classic support during v1.x focuses on major bugs and security fixes.

To keep the Python loop, [update your imports](MIGRATION.md#update-existing-imports) or [copy the migration prompt](MIGRATION.md#migration-prompt). The guide also shows how to [split mixed Classic and Realtime imports](MIGRATION.md#split-mixed-imports) and [port a text turn to Codex](MIGRATION.md#port-a-text-turn-to-codex). Historical v0 examples can still use `agents` imports, so apply the mapping before using them with v1.
