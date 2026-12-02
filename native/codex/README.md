# Install the v1 preview and run a Codex session

The v1 `openai-agents` wheel contains the Python SDK and the compiled Codex engine. `openai_agents.Agent` and `openai_agents.Runner` run the Codex loop inside your Python worker. The wheel also includes the earlier Python loop under `openai_agents.classic` and speech-to-speech support under `openai_agents.realtime`. pip installs the matching helper binaries for commands and code mode. You only need Python and pip.

## Install the preview

Choose a platform, create an environment, then [install from the alpha.3 release PR](#install-from-a-release-pr). After publication, use the [GitHub prerelease](#install-from-a-github-prerelease). For earlier previews, follow the [migration guide](../../MIGRATION.md).

### Choose a platform

Use standard 64-bit CPython 3.10 through 3.14. Choose the wheel for the system running Python.

| System | Platform tag |
| --- | --- |
| Linux x86-64, glibc 2.28 or newer | `manylinux_2_28_x86_64` |
| Linux ARM64, glibc 2.28 or newer | `manylinux_2_28_aarch64` |
| macOS 11 or newer on Apple Silicon | `macosx_11_0_arm64` |
| Windows x64 | `win_amd64` |

### Create an environment

On Linux or macOS, open a terminal in your application directory.

```sh
python3 -m venv .venv
. .venv/bin/activate
```

On Windows, open PowerShell in your application directory.

```powershell
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
```

### Install from a GitHub prerelease

Once a prerelease with this package layout has been published, use its notes. Until then, use the release PR or build from source. In those prerelease notes, copy the `python -m pip install` command for your platform. Run it in the activated environment. The command pins the wheel by URL and SHA-256 digest. pip verifies the download and installs the dependencies from your package index. Continue to [Check the installation](#check-the-installation).

### Install from a release PR

On GitHub, sign in and open [draft PR #6322](https://github.com/openai/openai-agents-python/pull/6322), or a later release PR that includes this package layout. Choose a commit that includes the `src/openai_agents/` layout; older artifacts use different imports. Under **Checks**, open the successful **Codex release wheels** run for that commit. In the run summary, download the `codex-<platform>-<commit>-<attempt>` artifact for your platform. These artifacts expire after 14 days.

Extract the ZIP into an empty directory. With your virtual environment active, change to that directory. You should see one `openai_agents-*.whl` and a file named `SHA256SUMS`. Verify the checksum before installing.

On Linux, run `sha256sum -c SHA256SUMS`. On macOS, run `shasum -a 256 -c SHA256SUMS`. If the checksum matches, run the following command.

```sh
python -m pip install --only-binary=:all: ./*.whl
```

On Windows, compare the output of `Get-FileHash *.whl -Algorithm SHA256` to `SHA256SUMS`. If the checksum matches, run the following command in PowerShell.

```powershell
python -m pip install --only-binary=:all: (Get-ChildItem -Name *.whl)
```

### Install optional dependencies

Extras add dependencies for optional features. Use the same verified wheel for this step. An unpinned install by distribution name can select v0.

In the directory containing the wheel, replace the sample filename with the exact filename you downloaded and choose the extras you need.

```sh
python -m pip install "./openai_agents-1.0.0a3-cp310-abi3-manylinux_2_28_x86_64.whl[voice,litellm]"
```

For a source installation, run `python -m pip install ".[voice,litellm]"` from the repository root. Use `any-llm` for the AnyLLM adapter or `postgres` for Codex PostgreSQL storage. See the full list in [pyproject.toml](../../pyproject.toml). Some optional dependencies have their own Python and platform requirements.

For Modal, choose one extra per environment.

- `modal` installs Modal 1.4.3 for Classic, including the file API for bounded reads.
- `codex-modal` installs Modal 1.6.4 for `openai_agents.codex.extensions.modal.modal_sandbox`. It runs a VM with Linux user namespaces.

These Modal releases expose different sandbox APIs. Use separate virtual environments if your application needs both integrations.

### Check the installation

```sh
python -I -m openai_agents.codex
```

Expect `0.172.0`, the version of Codex linked through PyO3. This check loads the extension without an API key or a model request.

## Run your first turn

Set `OPENAI_API_KEY` in your application environment. For the examples below, set `OPENAI_MODEL` to a model ID your project can use, such as `gpt-5.4`.

Save this as `first_turn.py` and run `python first_turn.py`. Expect a billable model request and a printed reply. The built-in shell and file tools are disabled by default.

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

`await agent.run(...)` accepts the same run arguments and returns the same result as `await Runner.run(agent, ...)`. Both run Codex. Other Codex helpers live under `openai_agents.codex`. Classic uses its own `Agent`, `Runner`, and tools. See the [migration guide](../../MIGRATION.md).

## Run and resume a conversation

Save this as `resume.py` and run `python resume.py` with the same environment variables. Expect two billable turns. The example saves the first turn to SQLite and opens a fresh session by ID.

```python
import asyncio
import os

from openai_agents import Agent
from openai_agents.codex import Session, SQLiteSessionStorage


async def main():
    storage = SQLiteSessionStorage("sessions.db")
    agent = Agent(model=os.environ["OPENAI_MODEL"], instructions="Help plan a trip.")

    async with agent.session(environment=None, storage=storage) as session:
        session_id = session.id
        await session.run("Pick a neighborhood in Lisbon.")

    async with Session.resume(session_id, storage=storage, environment=None) as session:
        result = await session.run("Suggest a walk through that neighborhood.")
        print(result.output_text)


asyncio.run(main())
```

Keep the database and its adjacent `sessions.db.locks/` directory private on a local filesystem. Treat snapshots as trusted application data. They include conversation history and can include instructions and a local workspace path. For multiple hosts, use a shared `SessionStorage` implementation with an exclusive lock per ID.

To resume by ID with a workspace or sandbox, use `agent.session(storage=..., session_id=..., environment=...)`. Supply the current agent's approval policy, tools, hooks and Guardian settings in application code. Use `Session.resume(..., environment=None)` for a conversation without an executor or application callbacks.

To transfer state without a store, pass `result.state` to `agent.session(state=..., environment=...)`. Snapshots include the histories of open child agents. A fresh worker can address those children by name. Snapshots contain no workspace files.

During a turn, `session.snapshot()` returns the previous checkpoint. Use `await session.interrupt()` to stop a turn and wait for its checkpoint. Interrupt and close wait for synchronous tools and approval handlers to return. Set timeouts inside blocking callbacks.

Sessions share a Tokio runtime and keep separate histories and callbacks. A native crash can terminate the Python worker. Start workers before opening a session, or use the `spawn` multiprocessing context.

## Choose where to run commands

New sessions start without shell or file access. To grant access to the worker's current directory, pass `environment=LocalEnvironment()`. On resume by ID, supply the executor again or pass `environment=None` to disable it.

| Argument | Execution |
| --- | --- |
| `environment=None` | No shell or filesystem executor. Python function tools still run on the worker. |
| `environment=LocalEnvironment(workspace_directory="./repo")` | Local commands in the selected workspace. |
| `environment=Sandbox(id=..., url=..., cwd=..., token=...)` | Commands on a Codex exec server. Use TLS outside loopback and supply the sandbox again on resume. |

Import `LocalEnvironment`, `Sandbox`, and `local_sandbox` from `openai_agents.codex`. For a temporary local exec server, use `async with local_sandbox("./repo") as box` and pass `environment=box`. Linux sandboxing requires user namespaces. Run `python -I -m openai_agents.codex.sandbox --help` for direct and outbound connections.

## Build from source

To try unreleased changes on Linux x86-64, use Git, Rust 1.99.1 or later with Cargo, a C/C++ compiler, CMake, pkg-config and OpenSSL development headers. Allow access to GitHub, crates.io and your Python package index.

Clone the branch for release PR #6322.

```sh
git clone --depth 1 --branch release/v1.0.0-alpha.3 https://github.com/openai/openai-agents-python.git
cd openai-agents-python
```

In a [fresh virtual environment](#create-an-environment), run the following commands from the repository root. The first installation compiles the Rust extension.

```sh
python -m pip install .
python -I -m openai_agents.codex
```

## Test without an API key

From the repository root with the v1 SDK installed, run `python -m pip install pytest` and `python -I -m pytest native/codex/tests`. These tests use a loopback model server. The PostgreSQL tests also require `psycopg[binary]>=3.2,<4` and local PostgreSQL server tools.
