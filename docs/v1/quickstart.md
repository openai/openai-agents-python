# Install v1 and run your first agent

Steps 1–4 set up v1.0.0-alpha.3 without making a model request. Step 5 runs a history tutor.

The wheel includes the Python SDK and the Codex runtime. You don't need a separate Codex CLI or Rust toolchain.

<a id="1-create-a-separate-environment"></a>

## 1. Choose a Python environment

Use standard 64-bit CPython 3.10 through 3.14. Check for a [wheel for your platform](#2-install-v1) before you start. On macOS, use ARM64 Python on Apple Silicon. Alpha.3 has no Intel Mac wheel.

In a new project directory, create and activate a virtual environment. Keep this terminal open for the rest of the guide.

Both v0 and v1 use the package name `openai-agents`. Installing v1 replaces v0 in the active environment. If you already have a `.venv`, choose a new directory name in both commands.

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

If activation fails, stop here. Before installing, run `python -c "import sys; print(sys.prefix)"` and check that the path points to the environment you just created.

## 2. Install v1

With your [virtual environment](#1-choose-a-python-environment) active, run the command for your platform. Each command verifies the SHA-256 hash of the [alpha.3 wheel](https://github.com/openai/openai-agents-python/releases/tag/v1.0.0-alpha.3). A plain `pip install openai-agents` can select v0.

<details class="install" markdown="1">
<summary>macOS 11 or newer · Apple Silicon</summary>

```sh
python -m pip install --only-binary=:all: "https://github.com/openai/openai-agents-python/releases/download/v1.0.0-alpha.3/openai_agents-1.0.0a3-cp310-abi3-macosx_11_0_arm64.whl#sha256=cceaac9e998f590f91fd37e2292d807e246c3af1f24fbb49c3530f120c279ade"
```

</details>

<details class="install" markdown="1">
<summary>Linux · x86-64 · glibc 2.28 or newer</summary>

```sh
python -m pip install --only-binary=:all: "https://github.com/openai/openai-agents-python/releases/download/v1.0.0-alpha.3/openai_agents-1.0.0a3-cp310-abi3-manylinux_2_28_x86_64.whl#sha256=69aa2d66eb0fa87e480e6e563adb6e4b3676e004c1387833dbb27cf0f1e2d2d8"
```

</details>

<details class="install" markdown="1">
<summary>Linux · ARM64 · glibc 2.28 or newer</summary>

```sh
python -m pip install --only-binary=:all: "https://github.com/openai/openai-agents-python/releases/download/v1.0.0-alpha.3/openai_agents-1.0.0a3-cp310-abi3-manylinux_2_28_aarch64.whl#sha256=476146114344b2495cbd29e74dc9e42f225639575b0fb1af37ea4dcfa1e7c896"
```

</details>

<details class="install" markdown="1">
<summary>Windows · x64</summary>

```powershell
python -m pip install --only-binary=:all: "https://github.com/openai/openai-agents-python/releases/download/v1.0.0-alpha.3/openai_agents-1.0.0a3-cp310-abi3-win_amd64.whl#sha256=a23ef9969f083da80b3ec0d36f2f5451687da57f1ba0ccb40fb2887d0e6e37a9"
```

</details>

## 3. Check the installation

Run the offline check. It needs no API key and makes no model request.

```sh
python -I -m openai_agents.codex
```

Expect `0.172.0`, the version of the embedded Codex runtime. If the check fails, run `python -m pip show openai-agents`. Confirm that the active environment contains SDK version `1.0.0a3`.

<a id="4-run-the-tutor"></a>

## 4. Set your API key and model

Set the model and your [OpenAI API key](https://platform.openai.com/api-keys). Paste the key at the prompt so it stays out of your shell history.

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

The example uses `gpt-5.4`. If your project lacks access, change `OPENAI_MODEL` to another [model](https://developers.openai.com/api/docs/models) that your project can use with Codex.

Setup is complete. In this terminal, you can [fix a bug in a sandbox](index.md#fix-a-failing-test), [investigate it with a Python tool](index.md#find-a-bug-in-a-python-function), or try the tutor below.

## 5. Run the tutor

Save this as `tutor.py`. The tutor needs no access to your shell or files.

```python
import asyncio
import os

from openai_agents import Agent

agent = Agent(
    model=os.environ["OPENAI_MODEL"],
    instructions="Answer history questions clearly and concisely.",
)
question = "When did the Western Roman Empire fall?"
result = asyncio.run(agent.run(question))
print(result.output_text)
```

In alpha.3, [`instructions`](runtime.md#set-agent-instructions) adds to the default Codex prompt. `agent.run()` runs one turn. Read the answer from `result.output_text`.

In an async function or a notebook cell that supports `await`, replace the `asyncio.run()` line with `result = await agent.run(question)`.

The next command makes a billable request. By default, the SDK sends prompts and tool results to OpenAI's Responses API. See [data retention](runtime.md#zero-data-retention) for details.

```sh
python tutor.py
```

Expect an answer such as "The Western Roman Empire fell in 476 CE." Try changing the question and running the script again. If you don't get an answer, [check your setup](#troubleshoot-setup) or [handle a failed turn](runtime.md#when-a-turn-fails).

## Try another turn

<a id="stream-the-answer"></a>
<a id="ask-a-follow-up"></a>

- [Stream a new answer](streaming.md#display-text-as-it-arrives) with `agent.stream()`.
- [Ask a question and a follow-up](sessions.md#keep-a-session-open-for-follow-up-questions) in a single `agent.session()`.
- [Add an order lookup tool](tools.md) or [compare the tutor with v0](migration.md).

<a id="build-from-source"></a>

For a Linux x86-64 source build, follow the [source build instructions](https://github.com/openai/openai-agents-python/blob/v1-alpha/native/codex/README.md#build-from-source).

## Troubleshoot setup

### ModuleNotFoundError

- For `No module named 'openai_agents'`, activate your v1 environment and [check the installed version](#3-check-the-installation). If you have v0, [install v1 in a separate environment](#1-choose-a-python-environment).
- For `No module named 'agents'` with v1 installed, [update your v0 imports](migration.md#keep-an-existing-workflow-on-classic).

### Missing model

If you get `KeyError: 'OPENAI_MODEL'`, [set your model and API key](#4-set-your-api-key-and-model) in the terminal where you run the tutor.

### The wheel is not supported on this platform

Run `python -m pip debug --verbose` and look under **Compatible tags**. [Choose a wheel](#2-install-v1) whose filename ends in a listed tag followed by `.whl`. For example, the Linux x86-64 wheel uses `cp310-abi3-manylinux_2_28_x86_64`.
