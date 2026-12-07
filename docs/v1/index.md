<a id="openai-agents-sdk-for-python"></a>

# OpenAI Agents SDK

In v1 alpha, the **Codex harness** runs the agent loop in your Python app. Give the agent a task and a tool. Codex handles the calls between the model and your code.

[Try the example](#find-a-meeting-time) | **[Install v1 alpha](#installation)**

## Why Codex?

- **Open source.** [See how Codex](https://github.com/openai/codex) calls your tools and sends results to the model.
- **Proven in production.** Use the same loop as the [Codex app, CLI, and IDE extension](https://developers.openai.com/blog/codex-as-a-platform).
- **Frontier model performance.** With supported models, Codex can retain reasoning across tool calls and compact long conversations. In a [Responses API experiment](https://openai.com/index/how-two-settings-tripled-our-arc-agi-3-scores/), combining the two raised scores and reduced output tokens.

<a id="hello-world-example"></a>
<a id="example"></a>
<a id="run-an-agent"></a>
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

**11:00 UTC** is the only time both people are free. The model gets the times by calling `open_slots` for each person. [See how the agent loop works](runtime.md#one-turn-of-the-agent-loop).

## Installation

Use standard 64-bit CPython 3.10–3.14. Install the OpenAI Agents SDK from the [GitHub release wheels](https://github.com/openai/openai-agents-python/releases/tag/v1.0.0-alpha.5), which include the Codex runtime. A plain `pip install openai-agents` can install v0.

Open a terminal in a new folder. Choose your platform to create a virtual environment, install the SDK, and check it offline. The macOS wheel requires Apple Silicon.

<details class="install" markdown="1">
<summary>macOS 11 or newer (Apple Silicon)</summary>

```sh
python3 -m venv .venv
.venv/bin/python -m pip install --only-binary=:all: "https://github.com/openai/openai-agents-python/releases/download/v1.0.0-alpha.5/openai_agents-1.0.0a5-cp310-abi3-macosx_11_0_arm64.whl#sha256=a020465f056e8e5fcd31b0d5cf88b5b472c91b6d86344c88ef59b2e0a5f42355"
.venv/bin/python -I -c "from openai_agents import __version__; print(__version__)"
.venv/bin/python -I -m openai_agents.codex
```

</details>

<details class="install" markdown="1">
<summary>Linux x86-64 (glibc 2.28 or newer)</summary>

```sh
python3 -m venv .venv
.venv/bin/python -m pip install --only-binary=:all: "https://github.com/openai/openai-agents-python/releases/download/v1.0.0-alpha.5/openai_agents-1.0.0a5-cp310-abi3-manylinux_2_28_x86_64.whl#sha256=71a21c645ad38d2604cdc7edf4b23cdd50d93b73e63c4393e541e1d19f925537"
.venv/bin/python -I -c "from openai_agents import __version__; print(__version__)"
.venv/bin/python -I -m openai_agents.codex
```

</details>

<details class="install" markdown="1">
<summary>Linux ARM64 (glibc 2.28 or newer)</summary>

```sh
python3 -m venv .venv
.venv/bin/python -m pip install --only-binary=:all: "https://github.com/openai/openai-agents-python/releases/download/v1.0.0-alpha.5/openai_agents-1.0.0a5-cp310-abi3-manylinux_2_28_aarch64.whl#sha256=2126cf2648a3850fc25f65f5fd649dec98f02212dbd8ebd8441d779bc069c604"
.venv/bin/python -I -c "from openai_agents import __version__; print(__version__)"
.venv/bin/python -I -m openai_agents.codex
```

</details>

<details class="install" markdown="1">
<summary>Windows x64</summary>

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --only-binary=:all: "https://github.com/openai/openai-agents-python/releases/download/v1.0.0-alpha.5/openai_agents-1.0.0a5-cp310-abi3-win_amd64.whl#sha256=60b1a0d786c72f73a483e0f4838b3321cd086a4592f4db24e5df86f0bb5a4dbc"
.\.venv\Scripts\python.exe -I -c "from openai_agents import __version__; print(__version__)"
.\.venv\Scripts\python.exe -I -m openai_agents.codex
```

</details>

The last two commands should print `1.0.0a5` for the SDK and `0.172.0` for the Codex runtime. If a command fails, [troubleshoot setup](quickstart.md#troubleshoot-setup) before continuing.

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

## Next steps

<div class="guide-links" markdown="1">

- [Quickstart](quickstart.md) Walk through setup and run your first agent.
- [Migrate from v0](migration.md) Keep the Python loop or switch to Codex.

</div>

- [Require approval for a tool call](tools.md#approve-or-deny-a-call).
- [Continue a conversation](sessions.md) with `agent.session()`.
- [Stream an answer](streaming.md) with `agent.stream()`.
- [Validate a JSON answer](results.md) before using it in Python.
- [Choose where commands run](runtime.md#where-code-runs).
- [Call a specialist agent as a tool](https://github.com/openai/openai-agents-python/blob/v1-alpha/examples/codex/README.md#trace-a-reviewed-result-offline).
- [Choose which MCP tools to expose](https://github.com/openai/openai-agents-python/blob/v1-alpha/examples/codex/tool_access.md#expose-selected-mcp-tools).

In alpha.5, [custom instructions](runtime.md#set-agent-instructions) replace the default Codex prompt. To append your instructions to that prompt, set `instructions_mode="codex"`. See the [Codex API reference](https://openai.github.io/openai-agents-python/beta/v1/ref/codex/) for details.

<a id="choose-an-interface"></a>
<a id="choose-an-agent-product"></a>

## Where the agent runs

We recommend the [OpenAI Agents SDK](quickstart.md) for most Python agents. Your app runs the loop and can require approval for actions like changing a delivery address.

Use the [Agents API](https://developers.openai.com/api/docs/guides/agents-api/overview) for an OpenAI-hosted loop and managed sessions. Use the [Responses API](https://developers.openai.com/api/reference/resources/responses/methods/create/) to call a model directly or build your own loop.

## Hosting and data retention

- **On your infrastructure.** Host both the agent and a Responses-compatible model endpoint to keep model requests on your network.
- **With OpenAI.** By default, the SDK sends prompts and tool results to the Responses API. For [Zero Data Retention (ZDR)](https://developers.openai.com/api/docs/guides/your-data), get OpenAI's approval, enable ZDR for your organization or project, and use eligible features.

In either setup, [manage retention](runtime.md#zero-data-retention) for your app's checkpoints, logs, and traces.
