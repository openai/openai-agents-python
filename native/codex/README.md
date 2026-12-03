# Install v1 and run a Codex session

The `openai-agents` wheel includes the compiled Codex engine. pip installs the matching helper binaries for commands and code mode.

## Install v1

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

### Install from a GitHub Release

Open the latest v1 release on [GitHub Releases](https://github.com/openai/openai-agents-python/releases).

Copy the install command for your platform from the release notes and run it in your activated environment. The command pins the wheel URL and SHA-256 digest. pip checks the digest, then installs the wheel and its dependencies. [Check the installation](#check-the-installation) before running an example.

### Install optional dependencies

Extras add dependencies for optional features. To add extras to a release installation, copy the quoted wheel URL from the release's installation command, including its `#sha256=` digest. Replace `WHEEL_URL` below with that complete URL and choose the extras you need.

```sh
python -m pip install "openai-agents[voice,litellm] @ WHEEL_URL"
```

An unpinned install by distribution name can select v0. For a source installation, run `python -m pip install ".[voice,litellm]"` from the repository root. Use `any-llm` for the AnyLLM adapter or `postgres` for Codex PostgreSQL storage. See the full list in [pyproject.toml](../../pyproject.toml). Some optional dependencies have their own Python and platform requirements.

For Modal, choose one extra per environment.

- `modal` installs Modal 1.4.3 for Classic, including the file API for bounded reads.
- `codex-modal` installs Modal 1.6.4 for `openai_agents.codex.extensions.modal.modal_sandbox`. It runs a VM with Linux user namespaces.

These Modal releases expose different sandbox APIs. Use separate virtual environments if your application needs both integrations.

### Check the installation

```sh
python -I -m openai_agents.codex
```

The command loads the native extension and prints the linked Codex version. It needs no API key and makes no model request.

## Run your first turn

Set `OPENAI_API_KEY` in your application environment. For the examples below, set `OPENAI_MODEL` to a model ID your project can use.

Save this as `first_turn.py` and run `python first_turn.py`. Expect a billable model request and a printed reply. The built-in shell and file tools are disabled by default.

```python
import asyncio
import os

from openai_agents import Agent


async def main():
    agent = Agent(model=os.environ["OPENAI_MODEL"])
    result = await agent.run("Pick a neighborhood in Lisbon.")
    print(result.output_text)


asyncio.run(main())
```

Use `agent.stream(prompt)` for live events or `agent.session()` to keep a conversation open across turns. Other Codex helpers live under `openai_agents.codex`. To port a v0 workflow, follow the [migration guide](../../MIGRATION.md).

For Python application patterns on `v1-alpha`, see the [application workflow examples](./../../examples/codex/README.md#application-workflows).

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

Keep the database and its adjacent `sessions.db.locks/` directory private on a local filesystem. SQLite holds an exclusive lock per ID throughout each turn. A shared guard protects opening and removing temporary lock files. Normally, only the fixed gate file remains while the store is idle. Abrupt worker death releases ownership. The next owner of that ID can reclaim any unused file left behind. Upgrade all Codex workers sharing the database together.

Treat snapshots as trusted application data. They include conversation history and can include instructions and a local workspace path. For multiple hosts, use a shared `SessionStorage` implementation with an exclusive lock per ID.

To resume by ID with a workspace or sandbox, use `agent.session(storage=..., session_id=..., environment=...)`. Supply the current agent's approval policy, tools, hooks and Guardian settings in application code. Use `Session.resume(..., environment=None)` for a conversation without an executor or application callbacks.

To transfer state without a store, pass `result.state` to `agent.session(state=..., environment=...)`. Snapshots include the histories of open child agents. A fresh worker can address those children by name. Snapshots contain no workspace files.

During a turn, `session.snapshot()` returns the previous checkpoint. Use `await session.interrupt()` to stop a turn and wait for its checkpoint. Interrupt and close wait for synchronous tools and approval handlers to return. Set timeouts inside blocking callbacks.

Sessions share a Tokio runtime and keep separate histories and callbacks. A native crash can terminate the Python worker. Start workers before opening a session, or use the `spawn` multiprocessing context.

See [configure concurrent sessions](../../docs/v1/runtime.md#configure-concurrent-sessions) for temporary Codex homes, process-wide credentials, and endpoint settings.

## Choose where to run commands

New sessions start without shell or file access. To grant access to the worker's current directory, pass `environment=LocalEnvironment()`. On resume by ID, supply the executor again or pass `environment=None` to disable it.

| Argument | Execution |
| --- | --- |
| `environment=None` | No shell or filesystem executor. Python function tools still run on the worker. |
| `environment=LocalEnvironment(workspace_directory="./repo")` | Local commands in the selected workspace. |
| `environment=Sandbox(id=..., url=..., cwd=..., token=...)` | Commands on a Codex exec server. Use TLS outside loopback and supply the sandbox again on resume. |

Import `LocalEnvironment`, `Sandbox`, and `local_sandbox` from `openai_agents.codex`. For a temporary local exec server, use `async with local_sandbox("./repo") as box` and pass `environment=box`. Linux sandboxing requires user namespaces. Run `python -I -m openai_agents.codex.sandbox --help` for direct and outbound connections.

See [where code runs](../../docs/v1/runtime.md#where-code-runs) for local workspace permissions and Python function access.

See the [runnable sandbox examples](../../examples/codex/README.md) for local and Modal edits, a direct two-turn stream, and a checkpoint passed between Python processes.

### Start a direct listener

Set `AGENTS_CODEX_SANDBOX_TOKEN_SHA256` on the executor to the SHA-256 hex digest of a random sandbox token, then start the listener.

```sh
python -I -m openai_agents.codex.sandbox --listen ws://127.0.0.1:9000
```

Keep the raw token on the application worker and pass it as `Sandbox.token`. For access outside loopback, put the listener behind a TLS endpoint and use its `wss://` URL.

### Connect through an outbound gateway

Generate a random sandbox token and a separate registration token. Keep the raw sandbox token on the application worker. On the executor, set `AGENTS_CODEX_SANDBOX_TOKEN_SHA256` to its SHA-256 hex digest and `AGENTS_CODEX_GATEWAY_TOKEN` to the registration token. Put the registration token's SHA-256 digest in a JSON file on the gateway, keyed by sandbox ID.

Start the gateway behind a TLS proxy that forwards WebSocket upgrades.

```sh
python -m openai_agents.codex.sandbox.gateway --credentials registrations.json --port 8765
```

To embed the gateway in an application, keep `serve_gateway` open for the application's lifetime.

```python
from openai_agents.codex.sandbox.gateway import serve_gateway

async with serve_gateway({"build-7": registration_digest}, port=8765):
    await serve_application()
```

Here, `registration_digest` is the registration token's SHA-256 hex digest, and `serve_application` is your application's async entry point. The listener binds to loopback by default. You can also provide an `ssl.SSLContext` through `ssl` when serving TLS directly.

Start the executor with the same public URL that the application uses.

```sh
python -I -m openai_agents.codex.sandbox --gateway wss://gateway.example.com/sandboxes/build-7
```

Pass `Sandbox(id="build-7", url="wss://gateway.example.com/sandboxes/build-7", cwd="/work/repo", token=executor_token)` as the agent's `environment`. Route a sandbox ID and its subpaths to the same gateway process. Keep registration secrets and model API keys out of agent workspaces.

## Store sessions in Postgres

Install the `postgres` extra as described under [optional dependencies](#install-optional-dependencies). Initialize the store at application startup. Workers can resume a session using the same database and session ID.

```python
import asyncio
import os

from openai_agents import Agent
from openai_agents.codex.postgres import PostgresConversationStore


async def main():
    storage = PostgresConversationStore(os.environ["DATABASE_URL"])
    await storage.initialize()
    agent = Agent(model=os.environ["OPENAI_MODEL"])
    async with agent.session(storage=storage) as session:
        session_id = session.id
        # Save session_id in your application before starting the first turn.
        await session.run("Pick a cafe in Lisbon.")
    result = await agent.run("Why that one?", storage=storage, session_id=session_id)
    print(result.output_text)


asyncio.run(main())
```

The store holds a transaction and connection for each lock. If another worker holds the lock, the SDK raises `RunError` with code `conversation_busy`. If worker A opens a session and worker B updates it before worker A starts its turn, worker A receives `RunError` with code `session_changed`. Reopen the session by ID to read the latest checkpoint. If a commit fails, inspect the stored state before retrying because tools may already have performed side effects.

## Hooks, approvals, and child agents

### Run command hooks on the executor

Configure command hooks on the agent. Hook commands receive event JSON on stdin and run with the executor user's access.

Install the hook command in the selected execution environment. Use a trusted absolute path outside agent-writable directories. Set ownership and permissions so agents and untrusted contributors cannot modify or replace the executable or any parent directory.

```python
import os

from openai_agents import Agent
from openai_agents.codex import Hook

agent = Agent(
    model=os.environ["OPENAI_MODEL"],
    hooks=[
        Hook(
            event="PreToolUse",
            matcher="Bash",
            command="/opt/agent-hooks/check-command",
            timeout=5,
        )
    ],
)
```

A `PreToolUse` hook can deny a covered call by exiting with code 2 and writing a reason to stderr. A command hook timeout can let the command proceed, so do not use hooks as the sole authorization control. A `PermissionRequest` hook can veto a native request before review. An allow result still proceeds to Guardian or your approval handler.

Branch examples can also use `PreModelRequest` and `PostModelRequest` around logical model request attempts, rather than every HTTP retry. Use `SubagentStart` and `SubagentStop` for child lifecycle hooks. A `Stop` hook can provide feedback that requests continuation. Your application remains responsible for execution limits.

### Transform and approve Python tool calls

For Python tools, request approval with `needs_approval=True` and provide a handler that returns a boolean. The handler runs on the Python worker, even when command hooks run on a remote executor.

Return `False` from `approval_handler` to deny one call and let the agent continue. On this branch, the handler reviews the arguments after `input_transform`. Raising an exception in `input_transform` stops the turn with `ToolError`.

In this example, the handler approves `" public "` after normalization and rejects `"internal"` before `read_report` runs.

```python
import os
from typing import Any

from openai_agents import Agent
from openai_agents.codex import ApprovalRequest, function_tool

reports = {"public": "Quarterly summary", "internal": "Draft forecast"}

def normalize(arguments: dict[str, Any]) -> dict[str, Any]:
    return {"name": arguments["name"].strip().lower()}

@function_tool(needs_approval=True, input_transform=normalize)
def read_report(name: str) -> str:
    return reports[name]

def review(request: ApprovalRequest) -> bool:
    return (
        request.kind == "function_tool"
        and request.details["tool"] == "read_report"
        and request.details["arguments"].get("name") == "public"
    )

agent = Agent(model=os.environ["OPENAI_MODEL"], tools=[read_report], approval_handler=review)
```

A handler can be synchronous or async. For MCP tools on this branch, pass `needs_approval=True` to `openai_agents.codex.extensions.mcp.mcp_tools(...)` and check the returned tool name in your approval handler. Without transforms or `policy_timeout`, a handler exception or non-boolean return stops the turn with `RunError(code="approval_error")`. Interrupting a session cancels pending async handlers.

On this branch, `input_transform` replaces arguments before review and execution. `output_transform` filters returned text before Codex receives it. The original model call remains in history and events.

The input transform and approval share one `policy_timeout` deadline, which also bounds dispatch to the function. The output transform gets a separate deadline after the function returns. Both deadlines use the same duration, which defaults to 30 seconds when transforms are enabled. Policy failures stop the turn with `ToolError`. Keep policy callbacks free of protected side effects because a timeout cannot stop all callback code.

### Review native requests

For native command, patch, or permission requests, inspect the request's `kind` and `details`. Set `guardian=True` for automatic review of eligible native requests. Guardian makes a separate model request. Stream `GuardianAssessment` events to observe its decision. Use `approval_policy="untrusted"` to request review for commands outside Codex's trusted set. The default native approval policy is `on-request` with a handler or Guardian and `never` otherwise.

For an unattended worker, return `False` for requests the application cannot approve. The native `never` policy suppresses approval requests rather than denying every command. Commands allowed by the execution profile can still run. Python functions marked `needs_approval=True` require their own handler decision regardless of the native policy.

### Observe streamed items

Stream events report activity without authorizing calls. `HookStarted` and `HookCompleted` describe hook runs. A `PostToolUse` command hook receives JSON after a covered call, but its payload does not provide a structured command exit code. Match `CommandOutputDelta.item_id` to the completed `CommandExecutionItem.id` to associate output with a command. The completed item's `exit_code` can be `None`. With the report agent above, observe command status without logging command content or output.

```python
import asyncio

from openai_agents.codex import (
    CommandExecutionItem,
    CommandOutputDelta,
    ItemCompleted,
    LocalEnvironment,
)

async def observe():
    async with agent.stream(
        "Run the tests.", environment=LocalEnvironment(workspace_directory="./repo")
    ) as events:
        async for event in events:
            if isinstance(event, CommandOutputDelta):
                print("Command output received", event.item_id)
            elif isinstance(event, ItemCompleted) and isinstance(event.item, CommandExecutionItem):
                print("Command completed", event.item.id, event.item.exit_code)

asyncio.run(observe())
```

### Validate final text after the turn

The branch helper `accept_output` from `openai_agents.codex.extensions.output` checks settled text after the turn and returns the accepted text. Rejection does not undo history or tool effects. See the offline trace example in the application workflows linked above.

### Configure child agents

Set `subagents=True` on the agent to enable Codex collaboration tools. Native children share the execution environment and inherit hooks, the reviewer, and Python tools. They can call those Python tools on the worker. A handler can receive concurrent requests from multiple threads, so use `request.thread_id` to distinguish them. The parent stream omits most child events, including child text and command output, although hook and Guardian events can include child thread IDs.

The parent can use `wait_agent` to collect a child's answer and send follow-ups while the session remains open. Closing the session closes the child tree. Checkpoints retain child histories. Supply current tools, hooks, and permissions again when resuming. As a branch example, expose a separately configured specialist through `Agent.as_tool()`.

## Hosting and data retention

### Run the loop on your infrastructure

You can run the Agents SDK entirely on your own infrastructure. By default, the SDK keeps Codex session history in memory and doesn't retain it after your Python process exits. To keep that history, [save a checkpoint or use a persistent session store](#run-and-resume-a-conversation).

The Codex loop and Python function tools run in your Python worker. The tools use your application's permissions. A workspace or sandbox selects where shell commands and file operations run.

With the hosted [Agents API](https://developers.openai.com/api/docs/guides/agents-api/overview), OpenAI runs the loop and manages session state. With a [self-hosted sandbox](https://developers.openai.com/api/docs/guides/agents-api/environments/self-hosted), your executor runs commands on your infrastructure while OpenAI continues to run the loop.

### Zero Data Retention

If your application requires **Zero Data Retention (ZDR)**, you can use the Agents SDK in two ways.

- **Run the Agents SDK on your own infrastructure.** For the Codex runtime, set `OPENAI_BASE_URL` to the base URL of a Responses-compatible endpoint you host. Set `OPENAI_API_KEY` to a key for that endpoint. Configure the endpoint to discard prompts and outputs after processing.
- **Use the Agents SDK with a [ZDR-eligible OpenAI endpoint](https://developers.openai.com/api/docs/guides/your-data), such as the Responses API.** With OpenAI's approval, enable ZDR for your organization or project and use eligible features.

By default, the SDK sends prompts and tool results to OpenAI's Responses API, even when you host the agent loop yourself. The same ZDR requirements apply to those requests.

In either case, check what your tools and application save, including checkpoints, logs, and traces.

For Classic runs, set `OPENAI_AGENTS_DISABLE_TRACING=1` before application startup and keep [Python tracing](https://openai.github.io/openai-agents-python/tracing/) disabled in your code. Configure Codex telemetry separately, including any OpenTelemetry exporters in your application.

## Build from source

To try unreleased changes on Linux x86-64, use Git, Rust 1.99.1 or later with Cargo, a C/C++ compiler, CMake, pkg-config and OpenSSL development headers. Allow access to GitHub, crates.io and your Python package index.

Choose a v1 tag or branch that contains `src/openai_agents/`. Replace `V1_REF` with that tag or branch name.

```sh
git clone --depth 1 --branch V1_REF https://github.com/openai/openai-agents-python.git
cd openai-agents-python
```

In a [fresh virtual environment](#create-an-environment), run the following commands from the repository root. The first installation compiles the Rust extension.

```sh
python -m pip install .
python -I -m openai_agents.codex
```

## Test without an API key

From the repository root with the v1 SDK installed, run `python -m pip install pytest` and `python -I -m pytest native/codex/tests`. These tests use a loopback model server. The PostgreSQL tests also require `psycopg[binary]>=3.2,<4` and local PostgreSQL server tools.
