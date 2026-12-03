# Install v1 and run your first agent

Install v1.0.0-alpha.3 and run a history tutor. The release wheel includes the Python SDK and compiled Codex runtime. You do not need a separate Codex CLI or Rust toolchain.

<a id="1-create-a-separate-environment"></a>

## 1. Choose a Python environment

Use standard 64-bit CPython 3.10 through 3.14. Create and activate a virtual environment in a new project directory.

Both v0 and v1 use the package name `openai-agents`. Installing v1 replaces v0 in the active environment. If your project already has a `.venv`, use a different directory name in both commands.

**macOS or Linux**

```sh
python3 -m venv .venv
. .venv/bin/activate
```

**Windows PowerShell**

```powershell
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
```

## 2. Install v1

Copy the pip command for your platform from the [alpha.3 release notes](https://github.com/openai/openai-agents-python/releases/tag/v1.0.0-alpha.3) and run it in your active environment. The command verifies the wheel's SHA-256 hash. A plain `pip install openai-agents` can select v0.

Wheels are available for Linux x86-64 and ARM64 with glibc 2.28 or newer, Apple Silicon on macOS 11 or newer, and Windows x64.

## 3. Check the installation

Run the offline check.

```sh
python -I -m openai_agents.codex
```

For alpha.3, expect `0.172.0`, the version of the embedded Codex runtime. The check needs no API key and makes no model request.

If the import fails, run `python -m pip show openai-agents`. Check that the active environment contains SDK version `1.0.0a3`.

## 4. Run the tutor

Replace the placeholders with your [OpenAI API key](https://platform.openai.com/api-keys) and a [model ID](https://developers.openai.com/api/docs/models) your project can use with Codex, such as `gpt-5.4`. The examples read the model ID from `OPENAI_MODEL`.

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

The next script makes a billable model request. It does not need shell or filesystem permissions. Save it as `tutor.py`.

```python
import asyncio
import os

from openai_agents import Agent

agent = Agent(
    model=os.environ["OPENAI_MODEL"],
    instructions="Answer history questions clearly and concisely.",
)
result = asyncio.run(agent.run("When did the Western Roman Empire fall?"))
print(result.output_text)
```

Run `python tutor.py`. Expect an answer that identifies 476 CE. The exact wording can vary.

Next, [add an order lookup tool](tools.md), or [compare the tutor with v0](migration.md).

<a id="build-from-source"></a>

For a Linux x86-64 source build, follow the [source build instructions](https://github.com/openai/openai-agents-python/blob/v1-alpha/native/codex/README.md#build-from-source).
