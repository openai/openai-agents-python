# OpenAI Agents SDK for Python · v1 preview

Codex runs every agent turn inside your Python worker. Use Python to define tools, handle approvals and store conversation checkpoints. Another worker can resume the next turn by session ID.

## Install

Download one precompiled SDK wheel for Linux x86-64, Linux ARM64, macOS Apple Silicon or Windows x64. Use CPython 3.10 through 3.14. pip installs the matching helper binaries automatically.

- [Install from a release PR](native/codex/README.md#install-from-a-release-pr)
- [Install from a GitHub prerelease](native/codex/README.md#install-from-a-github-prerelease)
- [Build from source](native/codex/README.md#build-from-source)

Check the installation without making an API request.

```sh
python -m agents
```

## Run your first turn

Set `OPENAI_API_KEY` and set `OPENAI_MODEL` to a model your project can use. Save the script as `first_turn.py` and run `python first_turn.py`. The model request can incur charges.

```python
import asyncio
import os

from agents import Agent


async def main():
    agent = Agent(model=os.environ["OPENAI_MODEL"])
    result = await agent.run("Pick a neighborhood in Lisbon.")
    print(result.output_text)


asyncio.run(main())
```

The built-in shell and file tools are disabled by default. [Grant workspace access](native/codex/README.md#choose-where-to-run-commands) or [resume a conversation on another worker](native/codex/README.md#run-and-resume-a-conversation).

## Moving from v0

The v1 preview replaces the Python runner. [Port a v0 workflow](MIGRATION.md) or [use the v0 SDK](https://github.com/openai/openai-agents-python/tree/main).

## Source layout

The v1 sources and tests live in `native/codex/`. From the repository root, run `make sync` and `make check` to develop v1. The `src/agents/`, `tests/`, `docs/` and `examples/` directories belong to the v0 regression suite. The v1 wheel and source distribution exclude them.
