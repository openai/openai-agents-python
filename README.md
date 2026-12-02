# OpenAI Agents SDK for Python · v1

Use `openai_agents.Agent` and `openai_agents.Runner` to run the Codex agent loop inside your Python worker. Python defines tools, handles approvals, and stores conversation checkpoints. Another worker can resume a conversation by session ID.

The v1 package also includes the earlier Python agent loop under `openai_agents.classic` and speech-to-speech agents under `openai_agents.realtime`. Classic support during v1.x focuses on major bugs and security fixes. [Choose an API and update v0 imports](MIGRATION.md) before running existing code.

## Install

Use CPython 3.10 through 3.14 on Linux x86-64, Linux ARM64, macOS Apple Silicon, or Windows x64. For a published build, open [GitHub Releases](https://github.com/openai/openai-agents-python/releases) and choose a v1 release whose examples import `openai_agents`. Copy the install command for your platform from its notes and run it in a virtual environment. The wheel includes the compiled Codex engine, and pip installs the matching helper binaries.

- [Set up an environment and install a GitHub Release](native/codex/README.md#install-v1)
- [Build from source](native/codex/README.md#build-from-source)
- [Add optional dependencies](native/codex/README.md#install-optional-dependencies)

Check the installation without making an API request.

```sh
python -I -m openai_agents.codex
```

## Run your first turn

Set `OPENAI_API_KEY` and set `OPENAI_MODEL` to a model your project can use. Save the script as `first_turn.py` and run `python first_turn.py`. The model request can incur charges.

```python
import asyncio
import os

from openai_agents import Agent, Runner


async def main():
    agent = Agent(model=os.environ["OPENAI_MODEL"])
    result = await Runner.run(agent, "Pick a neighborhood in Lisbon.")
    print(result.output_text)


asyncio.run(main())
```

`await agent.run(...)` accepts the same run arguments and returns the same result as `await Runner.run(agent, ...)`. Both use Codex. Import other Codex helpers, such as `function_tool` and `Session`, from `openai_agents.codex`.

The built-in shell and file tools are disabled by default. [Grant workspace access](native/codex/README.md#choose-where-to-run-commands) or [resume a conversation on another worker](native/codex/README.md#run-and-resume-a-conversation).

## Moving from v0

The distribution name remains `openai-agents`, but v1 imports start with `openai_agents`. The package provides no `agents` import alias or automatic migration.

To keep the Python loop, [update your imports](MIGRATION.md#update-existing-imports) or [copy the migration prompt for a coding agent](MIGRATION.md#migration-prompt). See how to [split mixed Classic and Realtime imports](MIGRATION.md#split-mixed-imports).

To switch a workflow to Codex, [port a text turn](MIGRATION.md#port-a-text-turn-to-codex).

## Source layout

The Python package lives in `src/openai_agents/`: `codex/` contains the native SDK, `classic/` contains the earlier Python loop, and `realtime/` contains speech-to-speech support. Native build sources and tests live in `native/codex/`. From the repository root, run `make sync` and `make check` to develop the SDK.

The repository also retains historical v0 documentation, examples, and tests. Those files can still show `agents` imports. Apply the [migration mapping](MIGRATION.md#update-existing-imports) before using their examples with v1.
