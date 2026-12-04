<a id="openai-agents-sdk"></a>

# OpenAI Agents SDK for Python

In v1 alpha, the **Codex harness** runs the agent loop in your Python app. Give the agent a task and a tool. Codex handles the calls between the model and your code.

[Try the example](#find-a-meeting-time) · **[Install v1 alpha](#installation)** · [Read the docs](https://openai.github.io/openai-agents-python/beta/v1/)

## Why Codex?

- **Open source.** [See how Codex](https://github.com/openai/codex) calls your tools and sends results to the model.
- **Proven in production.** Use the same loop as the [Codex app, CLI, and IDE extension](https://developers.openai.com/blog/codex-as-a-platform).
- **Frontier model performance.** With supported models, Codex can retain reasoning across tool calls and compact long conversations. In a [Responses API experiment](https://openai.com/index/how-two-settings-tripled-our-arc-agi-3-scores/), combining the two raised scores and reduced output tokens.

<a id="hello-world-example"></a>
<a id="example"></a>
<a id="run-your-first-agent"></a>
<a id="run-an-agent-with-a-python-tool"></a>

## Find a meeting time

One `agent.run()` lets the agent check two calendars and find a time that works for both people. The tool uses sample data, so you don't need a calendar account.

```python
import asyncio
import os

from openai_agents import Agent, codex


@codex.function_tool
def open_slots(person: str) -> list[str]:
    """List today's free times in UTC."""
    calendars = {
        "Ana": ["10:00", "11:00"],
        "Ben": ["11:00", "14:00"],
    }
    return calendars[person.title()]


agent = Agent(
    model=os.environ["OPENAI_MODEL"],
    tools=[open_slots],
)
task = "When can Ana and Ben both meet?"
result = asyncio.run(agent.run(task))
print(result.output_text)
```

**11:00 UTC** is the only time both people are free. The model gets the times by calling `open_slots` for each person. [See how the agent loop works](docs/v1/runtime.md#one-turn-of-the-agent-loop).

<a id="install"></a>

## Installation

Use standard 64-bit CPython 3.10–3.14. The [alpha.3 wheel](https://github.com/openai/openai-agents-python/releases/tag/v1.0.0-alpha.3) includes the Codex runtime. A plain `pip install openai-agents` can install v0.

Open a terminal in a new folder. Choose your platform to create a virtual environment, install the SDK, and check it offline. The macOS wheel requires Apple Silicon.

<details class="install" markdown="1">
<summary>macOS 11 or newer · Apple Silicon</summary>

```sh
python3 -m venv .venv
.venv/bin/python -m pip install --only-binary=:all: "https://github.com/openai/openai-agents-python/releases/download/v1.0.0-alpha.3/openai_agents-1.0.0a3-cp310-abi3-macosx_11_0_arm64.whl#sha256=cceaac9e998f590f91fd37e2292d807e246c3af1f24fbb49c3530f120c279ade"
.venv/bin/python -I -m openai_agents.codex
```

</details>

<details class="install" markdown="1">
<summary>Linux · x86-64 · glibc 2.28 or newer</summary>

```sh
python3 -m venv .venv
.venv/bin/python -m pip install --only-binary=:all: "https://github.com/openai/openai-agents-python/releases/download/v1.0.0-alpha.3/openai_agents-1.0.0a3-cp310-abi3-manylinux_2_28_x86_64.whl#sha256=69aa2d66eb0fa87e480e6e563adb6e4b3676e004c1387833dbb27cf0f1e2d2d8"
.venv/bin/python -I -m openai_agents.codex
```

</details>

<details class="install" markdown="1">
<summary>Linux · ARM64 · glibc 2.28 or newer</summary>

```sh
python3 -m venv .venv
.venv/bin/python -m pip install --only-binary=:all: "https://github.com/openai/openai-agents-python/releases/download/v1.0.0-alpha.3/openai_agents-1.0.0a3-cp310-abi3-manylinux_2_28_aarch64.whl#sha256=476146114344b2495cbd29e74dc9e42f225639575b0fb1af37ea4dcfa1e7c896"
.venv/bin/python -I -m openai_agents.codex
```

</details>

<details class="install" markdown="1">
<summary>Windows · x64</summary>

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --only-binary=:all: "https://github.com/openai/openai-agents-python/releases/download/v1.0.0-alpha.3/openai_agents-1.0.0a3-cp310-abi3-win_amd64.whl#sha256=a23ef9969f083da80b3ec0d36f2f5451687da57f1ba0ccb40fb2887d0e6e37a9"
.\.venv\Scripts\python.exe -I -m openai_agents.codex
```

</details>

The last command should print `0.172.0`, the Codex runtime version. If a command fails, [troubleshoot setup](docs/v1/quickstart.md#troubleshoot-setup) before continuing.

### Run the example

Save [the example](#find-a-meeting-time) as `meeting.py` in that folder. In the same terminal, set `OPENAI_API_KEY` and `OPENAI_MODEL`.

<details class="install" markdown="1">
<summary>Set your API key and model</summary>

Paste your [OpenAI API key](https://platform.openai.com/api-keys) at the prompt. If your project can't use `gpt-5.4`, choose another [model](https://developers.openai.com/api/docs/models) it can use with Codex.

**macOS or Linux (Bash or Zsh)**

```sh
export OPENAI_MODEL="gpt-5.4"
export OPENAI_API_KEY
printf 'OpenAI API key: ' && read -rs OPENAI_API_KEY && echo
```

**Windows PowerShell**

```powershell
$env:OPENAI_MODEL = "gpt-5.4"
$key = Read-Host "OpenAI API key" -AsSecureString
$env:OPENAI_API_KEY = [Net.NetworkCredential]::new("", $key).Password
```

</details>

Run the script with your virtual environment's Python. It sends the prompt and tool results to OpenAI and makes billable model requests.

- **macOS or Linux** `.venv/bin/python meeting.py`
- **Windows PowerShell** `.\.venv\Scripts\python.exe meeting.py`

<a id="start-here"></a>
<a id="choose-your-path"></a>
<a id="moving-from-v0"></a>

## Next steps

- [Follow the quickstart](docs/v1/quickstart.md) or [migrate from v0](MIGRATION.md).
- [Require approval for a tool call](docs/v1/tools.md#approve-or-deny-a-call).
- [Continue a conversation](docs/v1/sessions.md) with `agent.session()`.
- [Stream an answer](docs/v1/streaming.md) with `agent.stream()`.
- [Validate a JSON answer](docs/v1/results.md) before using it in Python.
- [Choose where commands run](docs/v1/runtime.md#where-code-runs).

The [v1 guides](https://openai.github.io/openai-agents-python/beta/v1/) use alpha.3. The [API reference](https://openai.github.io/openai-agents-python/beta/v1/ref/codex/) follows `v1-alpha`, where [agent instructions](docs/v1/runtime.md#set-agent-instructions) replace the default Codex prompt. To append your text as in alpha.3, add `instructions_mode="codex"`.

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
