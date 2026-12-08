# Install v1 and run a Codex session

The [OpenAI Agents SDK GitHub release](https://github.com/openai/openai-agents-python/releases/tag/v1.0.0-alpha.5) provides platform wheels with the Codex engine. pip installs the matching helper binaries.

- [Install v1](#install-v1) and [run a first turn](#run-your-first-turn).
- [Save conversations](#run-and-resume-a-conversation) and [choose an executor](#choose-where-to-run-commands).
- [Configure hooks and approvals](#hooks-approvals-and-child-agents) and [review data retention](#hosting-and-data-retention).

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

v1 replaces v0 in the active Python environment. [Create and activate a separate virtual environment](../../docs/v1/quickstart.md#1-choose-a-python-environment) before installing v1.

### Install from a GitHub Release

Run [your platform's install command](../../docs/v1/quickstart.md#2-install-v1) in the new environment. It downloads the release wheel and checks its SHA-256 hash. Then [check the installation](#check-the-installation).

### Install optional dependencies

To add extras, copy the wheel URL from [your platform's command](../../docs/v1/quickstart.md#2-install-v1). Include the full `#sha256=` digest and omit the quotation marks. Replace `WHEEL_URL` in the command below and choose the extras you need.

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
python -I -c "from openai_agents import __version__; print(__version__)"
python -I -m openai_agents.codex
```

The first command prints the SDK version, `1.0.0a5`. The second loads the native extension and prints the Codex version, `0.172.0`. Neither command needs an API key or makes a model request.

## Run your first turn

[Set your API key and model](../../docs/v1/quickstart.md#4-set-your-api-key-and-model) and save this script as `first_turn.py`.

Running `python first_turn.py` sends a billable model request. Shell and file tools are disabled by default.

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

Expect the name of a neighborhood, such as Alfama. Use [`agent.stream()`](../../docs/v1/streaming.md) for live events or `agent.session()` for follow-up turns.

In alpha.5, custom `instructions` replace the default Codex prompt. Omit `instructions` or pass `None` to keep the default. To append your instructions to the default prompt, set `instructions_mode="codex"`.

### Use your ChatGPT plan

Install a build from this branch in a virtual environment. ChatGPT sign-in is unavailable in alpha.5.

If you already signed in to Codex with ChatGPT, reuse that login. Otherwise, sign in through a browser with the CLI included in the SDK. Use Python's isolated mode (`-I`) so Python ignores the current directory and `PYTHONPATH` when it loads the SDK and CLI.

```sh
python -I -m openai_agents.codex login
```

On a machine without a browser, run `python -I -m openai_agents.codex login --device-auth` and follow the instructions on another device.

Run `python -I -m openai_agents.codex login status` to check the sign-in method. Look for `Logged in using ChatGPT`. A saved API key can also produce a successful status, but it cannot authorize `ChatGPTProvider()`.

Set `OPENAI_MODEL` to a model your plan supports. Pass `ChatGPTProvider()` to use your plan's Codex allowance for a local run. Signing in leaves the default API-key behavior unchanged.

```python
import asyncio
import os

from openai_agents.codex import Agent, ChatGPTProvider


async def main():
    agent = Agent(model=os.environ["OPENAI_MODEL"])
    result = await agent.run("Pick a neighborhood in Lisbon.", provider=ChatGPTProvider())
    print(result.output_text)


asyncio.run(main())
```

You can also pass `provider=ChatGPTProvider()` to `stream()`. Pass it again when you resume a saved session. Codex stores and refreshes your login. If you set `codex_home` in Python, set `CODEX_HOME` to the same directory before signing in or checking status.

### Limit model calls

Codex defaults to 10 model calls per run only in alpha.5. Builds from this
branch default to `max_turns=None`, so runs have no model call limit, as in
alpha.4. To remove the limit on alpha.5, pass `max_turns=None` explicitly.
The Classic runner still defaults to 10.

If your app accepts untrusted prompts, set a finite limit. A tool or handoff
loop can keep incurring charges. For example, to limit a run to 10 model
calls, use `await agent.run(prompt, max_turns=10)`. You
can also pass `max_turns` to `agent.stream()`, `session.run()`, or
`session.stream()`. Set it on each run you want to limit.

One model response can request several tools and still count as one call.
Handoffs share the limit. If the model needs another call after it reaches
the limit, the SDK raises `MaxTurnsExceeded` before sending the request.
Check what the tools already did before you retry.

## Run and resume a conversation

Save this as `resume.py` and run `python resume.py` with the same environment variables. The example sends two billable requests and writes conversation data to SQLite. Keep `sessions.db` and its adjacent `sessions.db.locks/` directory private on a local filesystem.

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

SQLite holds an exclusive lock per ID throughout each turn. A worker can reclaim unused lock files left by another worker that exited unexpectedly. Upgrade all workers sharing the database together.

Treat snapshots as trusted application data. They include conversation history and can include instructions and a local workspace path. For multiple hosts, use a shared `SessionStorage` implementation with an exclusive lock per ID.

To resume by ID with a workspace or sandbox, use `agent.session(storage=..., session_id=..., environment=...)`. Supply the current agent's approval policy, tools, hooks and Guardian settings in application code. Use `Session.resume(..., environment=None)` for a conversation without an executor or application callbacks.

To transfer state without a store, pass `result.state` to `agent.session(state=..., environment=...)`. Snapshots include the histories of open child agents. A fresh worker can address those children by name. Snapshots contain no workspace files.

During a turn, `session.snapshot()` returns the previous checkpoint. Use `await session.interrupt()` to stop a turn and wait for its checkpoint. Interrupt and close wait for synchronous tools and approval handlers to return. Set timeouts inside blocking callbacks.

Sessions share a Tokio runtime and keep separate histories and callbacks. A native crash can terminate the Python worker. Start workers before opening a session, or use the `spawn` multiprocessing context.

Try [reopening a SQLite session after Python exits](../../docs/v1/sessions.md#reopen-a-session-with-sqlite) or [compare storage options](../../docs/v1/sessions.md#choose-how-to-continue-later). See [configure concurrent sessions](../../docs/v1/runtime.md#configure-concurrent-sessions) for temporary Codex homes, process-wide credentials, and endpoint settings.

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

Set `AGENTS_CODEX_SANDBOX_TOKEN_SHA256` on the executor to the SHA-256 hex digest of a random sandbox token. The following command starts a network listener that can execute commands with the executor user's permissions.

```sh
python -I -m openai_agents.codex.sandbox --listen ws://127.0.0.1:9000
```

Keep the raw token on the application worker and pass it as `Sandbox.token`. For access outside loopback, put the listener behind a TLS endpoint and use its `wss://` URL.

### Connect through an outbound gateway

Generate a random sandbox token and a separate registration token. Keep the raw sandbox token on the application worker. On the executor, set `AGENTS_CODEX_SANDBOX_TOKEN_SHA256` to its SHA-256 hex digest and `AGENTS_CODEX_GATEWAY_TOKEN` to the registration token. Put the registration token's SHA-256 digest in a JSON file on the gateway, keyed by sandbox ID.

The gateway accepts executor registrations and routes command traffic. Start it behind a TLS proxy that forwards WebSocket upgrades.

```sh
python -m openai_agents.codex.sandbox.gateway --credentials registrations.json --port 8765
```

To embed the gateway in an application, keep `serve_gateway` open for the application's lifetime.

```python
from openai_agents.codex.sandbox.gateway import serve_gateway


async def run_server(registration_digest, serve_application):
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

Install the [`postgres` extra](#install-optional-dependencies), set `DATABASE_URL` to a private test database, and [set your API key and model](../../docs/v1/quickstart.md#4-set-your-api-key-and-model).

Save this as `booking.py`. The script creates the `agents_codex_conversations` table if needed. It makes billable model requests and saves both turns.

```python
import asyncio
import os

from openai_agents import Agent
from openai_agents.codex.postgres import PostgresConversationStore


async def main():
    storage = PostgresConversationStore(os.environ["DATABASE_URL"])
    await storage.initialize()
    agent = Agent(model=os.environ["OPENAI_MODEL"])

    async with agent.session(storage=storage, environment=None) as session:
        session_id = session.id
        print("Session ID:", session_id, flush=True)
        await session.run("I booked a table at Elm Cafe.")

    result = await agent.run(
        "Which cafe did I book?",
        storage=storage,
        session_id=session_id,
        environment=None,
    )
    print(result.output_text)


asyncio.run(main())
```

Run `python booking.py`. Expect an answer naming Elm Cafe. Each run starts a new session.

Initialize storage at application startup. Save `session.id` in your application before starting the first turn. Workers can resume using the same database and SDK session ID. Keep credentials and history private. Check the authenticated caller's access before opening a session.

The store holds a connection and transaction for each lock. Handle `RunError` according to its code.

- `conversation_busy` means another worker holds the lock. Retry after that worker releases it.
- `session_changed` means another worker updated the checkpoint after your session opened. Reopen by ID to read the latest checkpoint.

If a commit fails, inspect the stored state and any tool effects before retrying.

## Hooks, approvals, and child agents

- Configure [command hooks](#run-command-hooks-on-the-executor), [Python tool approvals](../../docs/v1/tools.md#approve-or-deny-a-call), and [native approvals](#review-native-requests).
- Use [tool transforms](#transform-tool-calls), [output validation](#validate-final-text-after-the-turn), and [specialist agents as tools](../../examples/codex/README.md#trace-a-reviewed-result-offline). You can also [observe commands](#observe-streamed-items) and [configure child agents](#configure-child-agents).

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

Use `PreModelRequest` and `PostModelRequest` around a model request. These hooks do not run for every HTTP retry. Use `SubagentStart` and `SubagentStop` for child agents. A `Stop` hook can ask Codex to continue. Set execution limits in your application.

### Read an exit code in a Bash hook

With `LocalEnvironment` or `Sandbox`, a Bash `PostToolUse` command receives
`tool_exit_code` on stdin when the SDK can match a completed command. The field
is an integer. Zero means success. The command's text stays in `tool_response`.
A command can print any text, so use the numeric field to check the result.

For example, save this script as `check_exit.py` in a trusted location on the
executor. It tells the model about a failure and leaves unknown results alone.

```python
import json
import sys

event = json.load(sys.stdin)
code = event.get("tool_exit_code")
if code is not None and code != 0:
    print(f"The command failed with exit code {code}.", file=sys.stderr)
    sys.exit(2)
```

Set `OPENAI_MODEL` to a model available to your account. Adjust both paths
for the executor, then pass the hook to your agent.

```python
import os

from openai_agents.codex import Agent, Hook

hook = Hook(
    event="PostToolUse",
    matcher="Bash",
    command="/usr/bin/python3 /opt/hooks/check_exit.py",
)
agent = Agent(model=os.environ["OPENAI_MODEL"], hooks=[hook])
```

The hook runs after the command, including when `write_stdin` collects the
result later. Exiting 2 sends feedback to the model. It cannot undo the command.
Treat a missing field as unknown. The SDK can omit it if the process has no
status, the call ID is ambiguous, or the result is no longer available.

For a local hook, the application's Python interpreter reads the status from
a temporary file in the SDK's user cache. The SDK removes the session's
directory on close. Local workspace commands have read-only access to the
SDK cache, even if the workspace includes it. If the SDK cannot store the
status safely, the hook still runs without the field. Use a trusted user
cache and treat the exit code as diagnostic information.

A local session cannot start if the path to the SDK's `openai-agents` cache
includes a symlink that workspace commands can replace. This rule also
applies to sessions without hooks because an earlier command can stay active
while a hook runs. Repair the link or move the user cache outside paths that
commands can write to.

For a sandbox, the SDK adds the field in memory before sending hook input
over the existing executor connection. Neither path opens a listener for
hooks. Keep your sandbox and gateway settings.

### Transform and approve Python tool calls

For Python tools, request approval with `needs_approval=True` and provide a handler that returns a boolean. The handler runs on the Python worker, even when command hooks run on a remote executor.

Return `False` from `approval_handler` to deny one call and let the agent continue. A handler can be synchronous or async. Without a transform or policy timeout, an exception or a non-boolean return stops the turn with `RunError(code="approval_error")`. Interrupting a session cancels pending async handlers.

<a id="transform-tool-calls-on-the-development-branch"></a>

#### Transform tool calls

Use `input_transform`, `output_transform`, and `policy_timeout` to control Python tool calls. With an input transform, the approval handler reviews the modified arguments. Raising an exception in the transform stops the turn with `ToolError`.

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

By default, the model can correct invalid arguments to a function decorated with `@function_tool` in the same turn. If you set `needs_approval=True`, `input_transform`, `output_transform`, or `policy_timeout`, argument validation failures stop the turn with `ToolError`.

For MCP tools, pass `needs_approval=True` to [`mcp_tools()`](#review-local-mcp-calls) and check the qualified tool name in your handler.

`input_transform` replaces arguments before review and execution. `output_transform` filters returned text before Codex receives it. The original model call remains in history and events.

The input transform, approval, and dispatch to the function share one `policy_timeout` deadline. The output transform gets a separate deadline after the function returns. Both use the same duration, which defaults to 30 seconds with transforms enabled.

With transforms or a timeout, policy failures stop the turn with `ToolError`. Otherwise, a handler exception or a non-boolean return still raises `RunError(code="approval_error")`. Keep protected actions out of these callbacks. A timeout cannot stop all callback code.

### Review local MCP calls

Set `Agent(guardian=True)` to give each call from `mcp_tools()` a fresh private Guardian review. This adds a model request per call. Guardian sees the conversation, the server and tool names, and the arguments after any input transform. Agent instructions guide the agent. Use your app's approval handler for rules that must always block a write.

For example, suppose your connected MCP server offers `lookup` and `save`. If you trust `lookup` to be read-only, you can skip its review. Use the original names from the server.

```python
import os

from openai_agents import Agent
from openai_agents.codex.extensions.mcp import mcp_tools

async def ledger_agent(server):
    tools = await mcp_tools(
        server,
        server_name="ledger",
        allowed_tools={"lookup", "save"},
        max_output_chars=4096,
        guardian={"lookup": False, "save": True},
    )
    return Agent(model=os.environ["OPENAI_MODEL"], tools=[*tools], guardian=True)
```

A `True` entry requires a Guardian-enabled agent. Omitted tools follow the agent setting, even if the server marks them read-only. The app can still require separate approval. If the app denies a call or a required handler is missing, the SDK skips Guardian and blocks the call.

If Guardian denies a call or cannot reach a decision, the tool returns a rejection. The review stays out of model hooks, stream events and saved history. To resume, supply an agent with the required reviews and approval checks. After a reconnect, call `mcp_tools()` again on the new connection.

### Review native requests

For native command, patch, or permission requests, inspect the request's `kind` and `details`. Set `guardian=True` for automatic review of eligible native requests. Guardian makes a separate model request. Stream `GuardianAssessment` events to observe its decision. Use `approval_policy="untrusted"` to request review for commands outside Codex's trusted set. The default native approval policy is `on-request` with a handler or Guardian and `never` otherwise.

For an unattended worker, return `False` for requests the application cannot approve. The native `never` policy suppresses approval requests. It does not deny every command. Commands allowed by the execution profile can still run. Python functions marked `needs_approval=True` require their own handler decision regardless of the native policy.

### Observe streamed items

Stream events report command activity. They don't grant permission to run a command. This example prints IDs, status, and exit codes. It omits the command and its output.

After [setting your API key and model](../../docs/v1/quickstart.md#4-set-your-api-key-and-model), save this as `observe.py`. Put a disposable project with tests in `./repo-copy`. The agent can modify that directory and may be able to read outside it. Review [local workspace permissions](../../docs/v1/runtime.md#where-code-runs) before running the script.

```python
import asyncio
import os

from openai_agents import Agent
from openai_agents.codex import (
    CommandExecutionItem,
    CommandOutputDelta,
    ItemCompleted,
    LocalEnvironment,
)


async def observe():
    agent = Agent(model=os.environ["OPENAI_MODEL"])
    workspace = LocalEnvironment(workspace_directory="./repo-copy")
    async with agent.stream("Run the tests.", environment=workspace) as events:
        async for event in events:
            if isinstance(event, CommandOutputDelta):
                print("Command output received", event.item_id)
            elif isinstance(event, ItemCompleted):
                item = event.item
                if isinstance(item, CommandExecutionItem):
                    print("Command", item.id, item.status, item.exit_code)


asyncio.run(observe())
```

Run `python observe.py` from the directory containing `repo-copy`. It makes billable model requests. If the agent runs a command, match `CommandOutputDelta.item_id` to the completed item's `id` when present. If `exit_code` is `None`, don't assume the command succeeded.

`HookStarted` and `HookCompleted` describe hook runs. To show the model's reply, [stream the text](../../docs/v1/streaming.md).

### Validate final text after the turn

Pass a stream or a run awaitable to `accept_output` from `openai_agents.codex.extensions.output`. It waits for the completed turn, rejects missing text or trailing commentary, and runs your async `check` function. On success, read `text` from the returned `AcceptedOutput`. Rejection leaves history and tool effects in place.

Try [checking a JSON answer offline](../../docs/v1/results.md#try-json-validation-offline) or [tracing an accepted answer](../../examples/codex/README.md#trace-a-reviewed-result-offline).

### Configure child agents

Set `subagents=True` on the agent to enable Codex collaboration tools. Native children share the execution environment and inherit hooks, the reviewer, and Python tools. They can call those Python tools on the worker. A handler can receive concurrent requests from multiple threads, so use `request.thread_id` to distinguish them. The parent stream omits most child events, including child text and command output, although hook and Guardian events can include child thread IDs.

The parent can use `wait_agent` to collect a child's answer and send follow-ups while the session remains open. Closing the session closes the child tree. Checkpoints retain child histories. Supply current tools, hooks, and permissions again when resuming. Use `Agent.as_tool()` to expose a separately configured specialist.

## Hosting and data retention

### Run the loop on your infrastructure

You can run the OpenAI Agents SDK entirely on your own infrastructure. By default, the SDK keeps Codex session history in memory and does not retain it after your Python process exits. To keep that history, [save a checkpoint or use a persistent session store](#run-and-resume-a-conversation).

The Codex loop and Python function tools run in your Python worker. The tools use your application's permissions. A workspace or sandbox selects where shell commands and file operations run.

With the hosted [Agents API](https://developers.openai.com/api/docs/guides/agents-api/overview), OpenAI runs the loop and manages session state. With a [self-hosted sandbox](https://developers.openai.com/api/docs/guides/agents-api/environments/self-hosted), your executor runs commands on your infrastructure while OpenAI continues to run the loop.

### Zero Data Retention

If your application requires **Zero Data Retention (ZDR)**, you can use the OpenAI Agents SDK in two ways.

- **Run the SDK on your own infrastructure.** For the Codex runtime, set `OPENAI_BASE_URL` to the base URL of a Responses-compatible endpoint you host. Set `OPENAI_API_KEY` to a key for that endpoint. Configure the endpoint to discard prompts and outputs after processing.
- **Use the SDK with a [ZDR-eligible OpenAI endpoint](https://developers.openai.com/api/docs/guides/your-data), such as the Responses API.** With OpenAI's approval, enable ZDR for your organization or project and use eligible features.

By default, the SDK sends prompts and tool results to OpenAI's Responses API, even when you host the agent loop yourself. The same ZDR requirements apply to those requests.

In either case, check what your tools and application save, including checkpoints, logs, and traces.

For Classic runs, set `OPENAI_AGENTS_DISABLE_TRACING=1` before application startup and keep [Python tracing](https://openai.github.io/openai-agents-python/beta/tracing/) disabled in your code. Configure Codex telemetry separately, including any OpenTelemetry exporters in your application.

## Build from source

To try unreleased changes on Linux x86-64, use Git, Rust 1.99.1 or later with Cargo, a C/C++ compiler, CMake, pkg-config and OpenSSL development headers. Allow access to GitHub, crates.io and your Python package index.

Clone the development branch. To build a specific release, replace `v1-alpha` with its v1 tag.

```sh
git clone --depth 1 --branch v1-alpha https://github.com/openai/openai-agents-python.git
cd openai-agents-python
```

In a [fresh virtual environment](#create-an-environment), run the following commands from the repository root. The first installation compiles the Rust extension.

```sh
python -m pip install .
python -I -m openai_agents.codex
```

## Test without an API key

Use a checkout that matches the installed SDK. From the repository root, run `python -m pip install pytest` and `python -I -m pytest native/codex/tests`. These tests use a local model server. The PostgreSQL tests also require `psycopg[binary]>=3.2,<4` and local PostgreSQL server tools.

For smaller examples, [trace a run or reconnect to a live session offline](../../examples/codex/README.md#application-workflows).
