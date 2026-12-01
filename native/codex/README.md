# Run an embedded Codex session

Use `agents.codex.Agent` to run the Codex agent loop inside Python. Keep using `agents.Agent` and `agents.Runner` for the Python loop. The two APIs have separate tool and session types.

## Build from this checkout

Use CPython 3.10 or later, Git, and Rust 1.99.1 or later. For Linux, use a C compiler, CMake, pkg-config, and OpenSSL development headers. From the repository root, install both packages into the same virtual environment.

```sh
python -m pip install . ./native/codex
python -m agents.codex
```

Expect `0.172.0`. The optional native package links unmodified Codex core through PyO3. It also installs the matching Codex binaries for sandboxed commands and code mode. Sessions share a Tokio runtime and keep separate histories and callbacks. A native crash can terminate the Python worker. Start workers before opening a session, or use the `spawn` multiprocessing context.

## Run and resume a conversation

Set `OPENAI_API_KEY` in the worker's environment. Expect billable requests for two turns. The example disables shell and file access. It saves the first turn to SQLite and opens a fresh session by ID.

```python
import asyncio

from agents.codex import Agent, Session, SQLiteSessionStorage


async def main():
    storage = SQLiteSessionStorage("sessions.db")
    agent = Agent(model="gpt-5.4", instructions="Help plan a trip.")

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

## Choose where to run commands

**Omitting `environment` on a new session grants access to the worker's current directory.** Choose explicitly when running on an application server.

| Argument | Execution |
| --- | --- |
| `environment=None` | No shell or filesystem executor. Python function tools still run on the worker. |
| `environment=LocalEnvironment(workspace_directory="./repo")` | Local commands in the selected workspace. |
| `environment=Sandbox(id=..., url=..., cwd=..., token=...)` | Commands on a Codex exec server. Use TLS outside loopback and supply the sandbox again on resume. |

Import `LocalEnvironment`, `Sandbox`, and `local_sandbox` from `agents.codex`. For a temporary local exec server, use `async with local_sandbox("./repo") as box` and pass `environment=box`. Linux sandboxing requires user namespaces. Run `python -m agents.codex.sandbox --help` for direct and outbound connections.

## Test without an API key

After installing both packages, run `python -m pip install pytest` and `python -m pytest integration_tests/codex`. These tests use a loopback model server. The PostgreSQL tests also require `psycopg[binary]>=3.2,<4` and local PostgreSQL server tools.
