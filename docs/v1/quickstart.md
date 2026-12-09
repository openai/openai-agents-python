# Install v1 and run your first agent

Steps 1–4 set up the OpenAI Agents SDK without making a model request. Step 5 runs a history tutor.

The wheel includes the Python SDK and the Codex runtime. You don't need a separate Codex CLI or Rust toolchain.

<a id="1-create-a-separate-environment"></a>

## 1. Choose a Python environment

Use standard 64-bit CPython 3.10 through 3.14. Check for a [wheel for your platform](#2-install-v1) before you start. On macOS, use ARM64 Python on Apple Silicon. The release has no Intel Mac wheel.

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

With your [virtual environment](#1-choose-a-python-environment) active, run the command for your platform. Each command verifies the SHA-256 hash of its [alpha.6 release wheel](https://github.com/openai/openai-agents-python/releases/tag/v1.0.0-alpha.6). A plain `pip install openai-agents` can select v0.

<details class="install" markdown="1">
<summary>macOS 11 or newer (Apple Silicon)</summary>

```sh
python -m pip install --only-binary=:all: "https://github.com/openai/openai-agents-python/releases/download/v1.0.0-alpha.6/openai_agents-1.0.0a6-cp310-abi3-macosx_11_0_arm64.whl#sha256=d5c33cfc5e437daa2b6c14100fdb7404a2d828163615425bbd9c7d4055e4b9bb"
```

</details>

<details class="install" markdown="1">
<summary>Linux x86-64 (glibc 2.28 or newer)</summary>

```sh
python -m pip install --only-binary=:all: "https://github.com/openai/openai-agents-python/releases/download/v1.0.0-alpha.6/openai_agents-1.0.0a6-cp310-abi3-manylinux_2_28_x86_64.whl#sha256=413ba61eddf2dc6a1a8162c72f6e9c803ecf93687c5b51f1fda4151856552f8d"
```

</details>

<details class="install" markdown="1">
<summary>Linux ARM64 (glibc 2.28 or newer)</summary>

```sh
python -m pip install --only-binary=:all: "https://github.com/openai/openai-agents-python/releases/download/v1.0.0-alpha.6/openai_agents-1.0.0a6-cp310-abi3-manylinux_2_28_aarch64.whl#sha256=39eee4ebb696b41abc56a9b642cbeaa2b33988737f792a96879b0beacb8d199f"
```

</details>

<details class="install" markdown="1">
<summary>Windows x64</summary>

```powershell
python -m pip install --only-binary=:all: "https://github.com/openai/openai-agents-python/releases/download/v1.0.0-alpha.6/openai_agents-1.0.0a6-cp310-abi3-win_amd64.whl#sha256=d8aac749b7dd75c0b41b8f599709d0f79b6909b2225a0c28e7cbba4b62aecb99"
```

</details>

## 3. Check the installation

Check the SDK and the embedded Codex runtime separately. Neither command needs an API key or makes a model request.

```sh
python -I -c "from openai_agents import __version__; print(__version__)"
python -I -m openai_agents.codex
```

Expect `1.0.0a6` for the SDK and `0.173.0` for Codex. Different SDK releases can include the same Codex version.

In alpha.6, Codex has no default limit on model calls. To keep the [10-call limit from alpha.5](runtime.md#set-the-model-call-limit), pass `max_turns=10` each time you call `run()` or `stream()`.

If either check fails, run `python -m pip show openai-agents` to see the installed version and location. If the SDK version differs, [install the wheel for your platform](#2-install-v1) in the active environment and check again.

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

Setup is complete. In this terminal, you can run the [meeting assistant](index.md#find-a-meeting-time) with `python meeting.py` or try the tutor below.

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

The tutor's [`instructions`](runtime.md#set-agent-instructions) replace the default Codex prompt. `agent.run()` runs one turn. Read the answer from `result.output_text`.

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
