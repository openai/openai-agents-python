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

The v1 Agents SDK runs the same engine as Codex inside your Python app without starting an App Server. That engine can call tools such as `delivery_days`, save checkpoints, and delegate to child agents for work beyond coding.

See how to [resume a conversation](native/codex/README.md#run-and-resume-a-conversation), [grant workspace access](native/codex/README.md#choose-where-to-run-commands), [add optional dependencies](native/codex/README.md#install-optional-dependencies), or [build from source](native/codex/README.md#build-from-source).

## Choose an interface

- Use this SDK to embed the Codex loop in your Python worker.
- Use the hosted [Agents API](https://developers.openai.com/api/docs/guides/agents-api/overview) when OpenAI should run the loop and manage session state, context compaction, and recovery. You can still choose a self-hosted execution environment.
- Use the [Codex SDK](https://learn.chatgpt.com/docs/codex-sdk) to drive Codex programmatically for coding tasks such as CI and repository automation. Its Python library controls a local Codex App Server over JSON-RPC.
- Use [Codex App Server](https://learn.chatgpt.com/docs/app-server) to build a custom Codex client with authentication, history, approvals, and streamed events.

## Moving from v0

The distribution name remains `openai-agents`, but v1 imports start with `openai_agents`. There is no `agents` alias or automatic migration. Existing workflows can keep the Python loop under Classic, and speech-to-speech applications can use Realtime. Classic support during v1.x focuses on major bugs and security fixes.

To keep the Python loop, [update your imports](MIGRATION.md#update-existing-imports) or [copy the migration prompt](MIGRATION.md#migration-prompt). The guide also shows how to [split mixed Classic and Realtime imports](MIGRATION.md#split-mixed-imports) and [port a text turn to Codex](MIGRATION.md#port-a-text-turn-to-codex). Historical v0 examples can still use `agents` imports, so apply the mapping before using them with v1.
