# Run an embedded Codex session

Use `agents.codex.Agent` to run the Codex agent loop inside Python. Keep using `agents.Agent` and `agents.Runner` for the Python loop. The two APIs have separate tool and session types.

## Install the preview

Use a matching pair of wheels from the same build. `openai-agents` provides `agents.codex`. `openai-agents-codex-native` provides the compiled extension and installs the matching Codex helper binaries. You only need Python and pip on the machine that runs your application.

**Availability.** Look for both package names in the assets of an [SDK prerelease](https://github.com/openai/openai-agents-python/releases). The older single-wheel previews use a different API. Before the first two-wheel release, use a [release PR build](#install-from-a-release-pr) or [build from source](#build-from-source).

### Choose a platform

Use standard 64-bit CPython 3.10 through 3.14. Choose the native wheel for the system running Python. The `py3-none-any` SDK wheel works on all four targets.

| System | Native wheel tag |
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

In the prerelease notes, copy the `python -m pip install` command for your platform. Run it in the activated environment. The command supplies two wheel URLs and their SHA-256 digests. pip verifies both downloads and installs the dependencies from your package index. Continue to [Check the installation](#check-the-installation).

### Install from a release PR

On GitHub, sign in and open the release PR into `v1-alpha`. Under **Checks**, open the successful **Codex release wheels** run for the commit you want. In the run summary, download the `codex-<platform>-<commit>-<attempt>` artifact for your platform. These artifacts expire after 14 days. Ordinary PRs only build the extension for tests.

Extract the ZIP into an empty directory. With your virtual environment active, change to that directory. Check both wheels against `SHA256SUMS` before installing them.

On Linux, run `sha256sum -c SHA256SUMS`. On macOS, run `shasum -a 256 -c SHA256SUMS`. If both checks pass, run the following command.

```sh
python -m pip install --only-binary=:all: ./*.whl
```

On Windows, compare the output of `Get-FileHash *.whl -Algorithm SHA256` to `SHA256SUMS`. If both hashes match, run the following command in PowerShell.

```powershell
python -m pip install --only-binary=:all: (Get-ChildItem -Name *.whl)
```

### Check the installation

```sh
python -m agents.codex
```

Expect `0.172.0`, the version of Codex linked through PyO3. This check loads the extension without an API key or a model request.

## Run your first turn

Set `OPENAI_API_KEY` in your application environment. For the examples below, set `OPENAI_MODEL` to a model ID your project can use, such as `gpt-5.4`.

Save this as `first_turn.py` and run `python first_turn.py`. Expect a billable model request and a printed reply. `environment=None` disables the built-in shell and file tools.

```python
import asyncio
import os

from agents.codex import Agent


async def main():
    agent = Agent(model=os.environ["OPENAI_MODEL"])
    result = await agent.run("Pick a neighborhood in Lisbon.", environment=None)
    print(result.output_text)


asyncio.run(main())
```

## Run and resume a conversation

Save this as `resume.py` and run `python resume.py` with the same environment variables. Expect two billable turns. The example saves the first turn to SQLite and opens a fresh session by ID.

```python
import asyncio
import os

from agents.codex import Agent, Session, SQLiteSessionStorage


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

Import `LocalEnvironment`, `Sandbox`, and `local_sandbox` from `agents.codex`. For a temporary local exec server, use `async with local_sandbox("./repo") as box` and pass `environment=box`. Linux sandboxing requires user namespaces. Run `python -m agents.codex.sandbox --help` for direct and outbound connections.

## Build from source

To try unreleased changes on Linux x86-64, use Git, Rust 1.99.1 or later with Cargo, a C/C++ compiler, CMake, pkg-config and OpenSSL development headers. Allow access to GitHub, crates.io and your Python package index.

Clone the branch containing this guide. For an open PR, substitute its source branch for `v1-alpha` in the first command. For the initial preview, use `--branch feat/v1-alpha-pyo3` until it merges.

```sh
git clone --depth 1 --branch v1-alpha https://github.com/openai/openai-agents-python.git
cd openai-agents-python
```

In a [fresh virtual environment](#create-an-environment), run the following commands from the repository root. The first installation compiles the Rust extension.

```sh
python -m pip install . ./native/codex
python -m agents.codex
```

## Test without an API key

From the repository root with both packages installed, run `python -m pip install pytest` and `python -m pytest integration_tests/codex`. These tests use a loopback model server. The PostgreSQL tests also require `psycopg[binary]>=3.2,<4` and local PostgreSQL server tools.
