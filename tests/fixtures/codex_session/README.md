# Private Codex session reference

Use these fixtures to exercise the private session engine in a source checkout. They import internal modules that can change between builds. For the SDK's Runner interface, see the [shipping example](../../../examples/codex/shipping_fix.py). Keep its session records separate from the snapshots in this walkthrough. Run the commands from the SDK repository root after [local setup](#local-setup).

## Start a conversation

After [local setup](#local-setup), set `OPENAI_API_KEY`. Set `OPENAI_MODEL` if you need to override the original direct-tool profile in [models.json](models.json). Each call to `run` starts a turn on the session's main thread. The second turn has the first answer in context.

```python
import asyncio

from agents.models._codex_session.agent import Agent
from tests.fixtures.codex_session._model import model_name


async def main():
    agent = Agent(model=model_name(), instructions="Help plan the user's trip.")
    async with agent.session(environment=None) as session:
        await session.run("Pick a neighborhood in Lisbon.")
        result = await session.run(input="Find a hotel there.")
        print(result.output_text)


asyncio.run(main())
```

The remaining Python snippets assume an async function, the imports above and an `agent` as in the first example. Supply your own workspace directory, database connection string and executor settings where shown. The session keeps history in memory while it's open. A `TurnResult` includes `session_id`, `turn_id`, `items`, `usage` and portable `state`. To manage history in your app, pass it directly.

```python
first = await agent.run("Pick a neighborhood in Lisbon.")
second = await agent.run("Find a hotel there.", state=first.state)
```

### Stream a turn

```python
from agents.models._codex_session.events import TextDelta

async with agent.stream(input="Plan a day in Lisbon.", environment=None) as stream:
    async for event in stream:
        if isinstance(event, TextDelta):
            print(event.delta, end="")
    result = await stream.get_final_result()
```

`session.stream` works the same way for follow-ups. Calling `get_final_result()` partway through consumes the rest of the turn. Leaving the context early closes the stream. Use `await session.cancel()` to stop the current turn and wait for its snapshot. Private session events expose `type` for dispatch. Some also expose a corresponding API event name in `api_type`. For events with no mapping, `api_type` is `None`. Event payloads use Python types, and failed or cancelled turns raise errors.

### Choose where commands run

`environment=None` opens a conversation with zero executors. You can use Python function tools in your app. To give the agent shell and file access, choose a local directory or attach a sandbox.

```python
from agents.models._codex_session.environment import LocalEnvironment
from agents.models._codex_sandbox import local_sandbox

repo = "./repo"
local = LocalEnvironment(workspace_directory=repo)
await agent.run("Run the tests.", environment=local)

async with local_sandbox("./repo") as box:
    await agent.run("Run the tests.", environment=box)
```

Omitting the argument on a new session selects the current directory on the application server. The same choices work for `agent.session`, `run` and `stream`. For your own VM, install the matching Codex CLI and start the [direct listener](#direct-listener) or connect to an [outbound gateway](#outbound-gateway). Pass the resulting `Sandbox` as `environment=box`.

### Save and resume by ID

Pass `storage=` to have the SDK save each turn. SQLite creates the database on first use. Another process on the same machine can resume by opening the same file and supplying the session ID.

```python
from agents.models._codex_session.session import Session
from agents.models._codex_session.sqlite import SQLiteSessionStorage

storage = SQLiteSessionStorage("sessions.db")
async with agent.session(storage=storage) as session:
    session_id = session.id
    await session.run("Pick a neighborhood in Lisbon.")

storage = SQLiteSessionStorage("sessions.db")
async with Session.resume(session_id, storage=storage) as session:
    await session.run("Find a hotel there.")
```

The ID exists on entry, even before the first turn. Passing an unknown ID raises `SessionNotFound`. `agent.run` and `agent.stream` accept the same options. You can take a snapshot anytime, or seed a new stored session from `state=`.

`Session.resume` restores the saved model, agent instructions, tool declarations and reasoning settings. If your agent uses function handlers, command hooks or an approval handler, use `agent.session(storage=storage, session_id=session_id)` to supply the application code. This form also lets you choose the agent settings for the next turn. Use it for older snapshots that predate stored settings.

Resume by ID restores a local directory or a conversation-only environment. For a remote sandbox, supply `environment=box` with its current address and token. The stored settings contain the sandbox ID and workspace path. An explicit environment selects where the next turn runs. The application owns the files, and the store holds the conversation and settings. Protect stored snapshots as trusted application data.

Use a private directory on a local filesystem for SQLite. The adjacent `sessions.db.locks/` directory contains one lock file per ID. Keep it in place while workers are running. Prefer `InMemorySessionStorage()` for the lifetime of one object, or [Postgres](#conversations-by-id) across machines.

A custom `SessionStorage` implements the [conversation store lock](../../../src/agents/models/_codex_session/store.py). With `storage=`, the private session commits on creation and after each completed or interrupted turn. On execution failure the last committed snapshot is available. A competing turn gets `conversation_busy`. If another worker advances the session between turns, reopen by ID after `session_changed`. Storage errors surface before the final result. Check the stored snapshot after an uncertain commit.

## Why the harness and workspace are separate

The harness runs the Codex loop in the application process. It sends model requests, dispatches tools and reads their results until the turn ends. The private engine uses the Codex library through PyO3. This lets the parity script compare its instructions, built-in tool definitions and input items with the matching CLI. The comparison covers the normalized request bodies in two scripted scenarios. It does not test model quality, client identity across engines in one process, or changes to project instructions during a turn or across restore.

An executor supplies the files and commands for a turn. A conversation can have no executor, use a local directory or attach to a sandbox. An application can manage multiple sandboxes and select one when it opens a session. Python function tools run in the application process even when shell commands run elsewhere.

## Design goals

1. **Move conversation history between workers.** Codex normally keeps rollout files under its home directory. A snapshot makes the history a value that an application can store independently, for example in Postgres or in an object store through its own storage implementation. Another worker can take the next turn from the last committed snapshot. A snapshot cannot recover an in-flight turn, reverse tool effects or transfer workspace files.
2. **Compare requests with Codex directly.** The harness uses Codex's built-in tools and accepts application-defined tools. Use the [offline parity check](#check-the-harness-offline) to inspect differences for a given build, CLI and profile.
3. **Choose where commands run.** The harness can stay on an application worker while commands and file edits run on a separate machine.

## Main abstractions

1. An **agent** is the configuration for the model, instructions, tools, and so on.
2. **Conversation state** holds the history between turns as a portable value.
3. A **result** is what one turn produces, including the new state.
4. A **session** owns one live Codex thread across turns.
5. **Events** report individual updates during a turn. **Items** group the work the turn produces, such as a message or a tool call.
6. A **sandbox** is a remote machine where commands run. Codex often refers to these as executors.
7. **Hooks** run commands at points in the Codex lifecycle. **Approvals** let Guardian or your application decide whether a proposed action can proceed.

## Sessions

Use `agent.session()` to keep a conversation open for follow-ups. The session binds the agent and workspace on entry and accepts one turn at a time.

```python
async with agent.session(workspace=repo) as session:
    await session.run("Find the bug.")
    async for event in session.stream("Fix it."):
        print(event)
    saved = session.snapshot()

result = await agent.run("Review the fix.", workspace=repo, state=saved)
```

`snapshot()` copies the history through the last completed or interrupted turn. During a turn you get the previous snapshot. Before the first turn you get the supplied `state`, the initial stored snapshot when using `storage=`, or `None` for a fresh in-memory session. Use `state.to_json()` and `ConversationState.from_json()` for storage. Pass the restored value to `agent.session(state=...)` on another worker and provide the workspace files separately.

Call `await session.interrupt()` from another task or while handling a stream event. It waits for the turn to settle so you can save the snapshot or send a follow-up. An interrupted turn raises `RunError` with code `turn_aborted`, partial items and usage. A turn that finished before the stop returns its result. Async Python tools receive cancellation. Synchronous functions already running in a worker thread can finish.

Use `async with session.stream(...)` to close a stream on early exit before starting the next turn. Leaving the session context calls `await session.close()`, which stops active work and releases the engine. You can still read the snapshot after close. If a turn fails during execution, open a fresh session from the last snapshot.

## Conversations by ID

`PostgresConversationStore` keeps snapshots in a database shared by the workers. Install `psycopg` (`uv pip install "psycopg>=3.2,<4"`) in the wheel environment and the libpq runtime (`libpq5` on Ubuntu). Point each worker at the same UTF-8 database and schema. Call `await store.initialize()` at startup to create the table.

```python
from agents.models._codex_session.agent import Agent
from tests.fixtures.codex_session._model import model_name
from agents.models._codex_session.postgres import PostgresConversationStore

store = PostgresConversationStore(database_url)
await store.initialize()
agent = Agent(model=model_name())
first = await agent.run("Pick a café.", store=store, conversation_id="booking-42")

# Another worker with its own agent and store can handle the follow-up.
second = await agent.run("Which one?", store=store, conversation_id="booking-42")
assert second.state.thread_id == first.state.thread_id
```

Pass `store` and `conversation_id` together to `run()` or `stream()` on an agent or engine. Choose a key unique to the conversation in your store, including a tenant prefix if needed. The first turn for a new ID creates the Codex thread. Each follow-up loads its last committed snapshot under the same key. Pass the workspace or sandbox on each call. For a snapshot you manage yourself, use `state=`.

A `ConversationStore` locks the ID before reading its snapshot. Postgres holds a connection and a transaction for the whole turn. A competing worker gets `RunError(code="conversation_busy")` immediately, even on the first turn for an ID. The SDK commits and releases the lock before delivering the final `RunResult`. With `store=`, a turn that fails or is cancelled before commit leaves the previous snapshot in place. Use `contextlib.aclosing` to release the lock if you leave a stream early. Tools can have side effects even if the turn fails. If the connection fails during commit, check the stored state before retrying. If a worker dies, Postgres releases the lock when its connection closes. Size the connection limit and idle transaction timeout to accommodate active turns.

To run the store tests, install the Postgres server and `pg_config` and run `python -m pytest tests/models/codex_reference/test_postgres.py` as a non-root Unix user. The tests start and stop a private database.

## Hooks

Declare native Codex command hooks on the agent. Each command receives Codex's event JSON on stdin and runs in the selected workspace, including on a remote sandbox. Hooks are trusted application code with the executor user's filesystem access.

```python
from agents.models._codex_session.agent import Agent
from tests.fixtures.codex_session._model import model_name
from agents.models._codex_session.hooks import Hook

agent = Agent(
    model=model_name(),
    hooks=[Hook(event="PreToolUse", matcher="Bash", command="./check-command", timeout=5)],
)
```

Install `check-command` on the executor. A `PreToolUse` command can exit with code 2 and write a reason to stderr to block the call. `matcher` uses Codex's event-specific matching rules. `timeout` is in seconds. `HookEvent` lists the supported event names. During a turn, `stream()` exposes `HookStarted` and `HookCompleted` with the originating thread ID and Codex's run summary. A `PermissionRequest` hook on the executor can veto a native request before review. If the hook returns `allow`, Codex still asks Guardian or the application handler for approval.

## Tool approvals

Pass an `approval_handler` to `Agent` to decide requests in application code. A sync or async handler receives one `ApprovalRequest` and returns `True` to approve or `False` to reject. Codex reports a rejection to the model so it can continue the turn. For a Python tool, set `needs_approval=True` to ask before every invocation.

```python
from agents.models._codex_session.agent import Agent
from tests.fixtures.codex_session._model import model_name
from agents.models._codex_session.approvals import ApprovalRequest
from agents.models._codex_session.tool import function_tool

reports = {"public": "Quarterly summary", "internal": "Draft forecast"}


@function_tool(needs_approval=True)
def read_report(name: str) -> str:
    return reports[name]


def review(request: ApprovalRequest) -> bool:
    return (
        request.kind == "function_tool"
        and request.details["tool"] == "read_report"
        and request.details["arguments"].get("name") == "public"
    )


agent = Agent(model=model_name(), tools=[read_report], approval_handler=review)
```

Each request includes `thread_id`, `turn_id`, `call_id`, and the original Codex payload in `details`. An async handler can await an operator's decision.

| `kind` | What to review | What approval grants |
| --- | --- | --- |
| `command` | `command`, `cwd`, and any reason or extra permissions | The proposed action, which can include running outside the command sandbox |
| `patch` | `changes` keyed by path | The proposed edit |
| `permissions` | `permissions` and any reason | The requested access for the current turn |
| `function_tool` | `tool` and `arguments` | One call on the application server |

Set `guardian=True` to let Codex automatically review eligible native requests. Guardian uses a separate model request. With both options enabled, your handler receives requests that Codex sends to the application and calls to Python tools marked `needs_approval`. Stream `GuardianAssessment` events to observe the review status and rationale.

`approval_policy` controls when Codex asks for native review. It defaults to `"on-request"` with Guardian or a handler, and `"never"` otherwise. Use `"untrusted"` to prompt for commands outside Codex's trusted set. The Python `needs_approval` check applies under every policy. The SDK rejects requests sent to the application when a handler is absent. An exception or a non-boolean result from the handler stops the run with `RunError(code="approval_error")`. Interrupting the session cancels pending async handlers.

## Sub-agents

Set `subagents=True` to enable Codex's collaboration tools, including `spawn_agent` and `wait_agent`. Omit it to use the model default, or set `False` to disable collaboration. Children inherit the executor, hooks, reviewer, and Python tools. The same handler may receive requests from several threads at once. Use `request.thread_id` to tell them apart.

The private engine services child requests until active child turns settle. Have the parent use `wait_agent` when it needs a child's answer to compose its own. A live session keeps children available for follow-ups and closes the tree on exit. The portable snapshot, result items, and usage describe the parent thread. Child runtimes and their separate histories live for the duration of the session. Supply hooks and reviewers on the agent you use to resume a snapshot.

## Sandboxes

The application server runs the model loop and Python function tools. A `Sandbox` tells the engine where to run commands, read project instructions and edit files. Its `id` names the executor, `url` is the WebSocket endpoint, `cwd` is an absolute directory on that machine and `token` authorizes the connection.

Pass `sandbox=` to `agent.run`, `agent.stream`, `agent.session`, `engine.run` or `engine.stream`. Opening the conversation authenticates the socket and resolves the directory on the executor. A failed connection raises `RunError` with code `sandbox_unavailable` before the first turn. A live session keeps its sandbox across turns. Supply the address again when resuming a snapshot. The snapshot holds history, including paths and tool outputs. The connection credentials live outside that history.

```python
from agents.models._codex_session.agent import Agent
from tests.fixtures.codex_session._model import model_name
from agents.models._codex_sandbox import Sandbox

agent = Agent(model=model_name())
box = Sandbox(id="build-7", url=executor_url, cwd="/work/repo", token=executor_token)
result = await agent.run("Find the bug.", sandbox=box)
await agent.run("Fix it.", sandbox=box, state=result.state)
```

Choose `sandbox=` or `workspace=` at open. Omitting both selects the current directory on the application server. Use `wss://` outside loopback. The engine sends the token in the `Authorization: Bearer` header on each WebSocket upgrade. Choose a fresh secret per sandbox with `secrets.token_urlsafe(32)`. Codex reserves the ID `local`.

### Local development

```python
from agents.models._codex_sandbox import local_sandbox

async with local_sandbox("./repo") as box:
    async with agent.session(sandbox=box) as session:
        await session.run("Run the tests.")
```

The helper generates a token, asks exec-server to bind a free loopback port and stops the process on exit. Install the matching Codex CLI on machines that run exec-server. Set `CODEX_PATH` to the executable or put `codex` on `PATH`. See [local setup](#local-setup) for the pinned CLI and wheel.

### Provisioning a sandbox

For both direct and gateway modes, generate the token and compute its digest on the application server.

```python
import hashlib
import secrets

executor_token = secrets.token_urlsafe(32)
launcher_env = {
    "AGENTS_CODEX_SANDBOX_TOKEN_SHA256": hashlib.sha256(executor_token.encode()).hexdigest()
}
```

Keep `executor_token` in the application server's `Sandbox.token`. Pass `launcher_env` to the sandbox when provisioning it. The launcher requires a 64-digit hex digest and passes it to exec-server. Set the digest in the launcher process environment before running the commands below. The raw token first reaches the sandbox when the engine connects and exec-server checks the bearer against the digest.

### Direct listener

Install the SDK and matching CLI on the executor. With `AGENTS_CODEX_SANDBOX_TOKEN_SHA256` set, start the listener behind a TLS endpoint reachable by the application server. The example binds every IPv4 interface. Restrict access to the TLS proxy, or bind `127.0.0.1` when the proxy shares the host.

```sh
python -m agents.models._codex_sandbox --listen ws://0.0.0.0:9000
```

The source checkout uses this single private module for both launcher modes. To start exec-server directly, run the matching CLI with the same digest.

```sh
codex exec-server --listen ws://0.0.0.0:9000 --ws-auth capability-token --ws-token-sha256 "$AGENTS_CODEX_SANDBOX_TOKEN_SHA256"
```

Use the TLS endpoint reachable from the application server as `box.url`. Keep the raw token on the application server for the handshake. The model API key belongs on the application server as well.

### Outbound gateway

Install this checkout's SDK and its WebSocket dependency on the gateway and launcher. Generate a separate random registration token for each sandbox. The gateway takes a JSON map of sandbox IDs to registration token digests, e.g. `{"build-7": "<64 lowercase hex digits>"}`. Extend the provisioning code above to compute the registration digest. Transfer the digest file to a private directory on the gateway through your provisioning system.

```python
import json
from pathlib import Path

registration_token = secrets.token_urlsafe(32)
registration_digest = hashlib.sha256(registration_token.encode()).hexdigest()
Path("registrations.json").write_text(
    json.dumps({"build-7": registration_digest}), encoding="utf-8"
)
launcher_env["AGENTS_CODEX_GATEWAY_TOKEN"] = registration_token
```

Inject the two values in `launcher_env` on the sandbox through your provisioner. Keep the raw registration token out of the gateway's digest file. Start the gateway from the directory containing that file.

```sh
python -m agents.models._codex_sandbox.gateway --credentials registrations.json --port 8765
```

To embed the same listener in the application server, keep its context open for the server's lifetime.

```python
from agents.models._codex_sandbox.gateway import serve_gateway

async with serve_gateway({"build-7": registration_digest}, port=8765):
    await serve_application()
```

The listener binds loopback by default. Terminate TLS at a trusted proxy that forwards WebSocket upgrades, or pass an `ssl.SSLContext` to `serve_gateway`. The gateway handles bearer credentials and command traffic in memory. Route all connections for a given `/sandboxes/ID` and its subpaths to the same gateway process. Its live registrations and single-use tunnel tickets are process-local.

On the sandbox, inject `AGENTS_CODEX_SANDBOX_TOKEN_SHA256` and the separate registration secret `AGENTS_CODEX_GATEWAY_TOKEN`. Start the launcher with the same URL the engine will dial.

```sh
python -m agents.models._codex_sandbox --gateway wss://gateway.example.com/sandboxes/build-7
```

The launcher starts exec-server on loopback and registers outbound with the gateway. It presents the registration secret and the digest of the sandbox token. When the engine connects, the gateway checks its bearer and issues a single-use ticket to the registered launcher. The launcher dials back with the ticket and presents the engine's bearer on a fresh loopback connection. The tunnel carries WebSocket messages in both directions until either side closes. The sandbox needs only outbound network access.

Each ID supports one registered launcher and up to 64 concurrent engine connections. The launcher retries registration after a dropped connection, including a gateway restart. A rejected registration can stop the launcher. Stopping the launcher closes the tunnels and stops exec-server.

## Local setup

The private Python session lives in `src/agents/models/_codex_session/`. The sandbox launcher lives in `src/agents/models/_codex_sandbox/`. The native wheel links the Codex revision pinned in [Cargo.toml](../../../native/codex/Cargo.toml) and [Cargo.lock](../../../native/codex/Cargo.lock). It includes the PyO3 extension and the native helper for Code Mode and sandbox work.

Install uv, rustup and a C/C++ build toolchain. On Ubuntu, the native build uses `build-essential`, `pkg-config` and `libssl-dev`. Follow the [native wheel build instructions](../../../native/codex/patches/README.md) for platform prerequisites, the pinned build requirements and the wheel build command. The build needs access to the pinned dependencies and V8 artifacts. Start with just the wheel from this checkout in `dist/local`. Install it in a fresh environment so an editable checkout cannot hide the compiled extension.

```sh
uv venv --python 3.12 .venv-wheel
. .venv-wheel/bin/activate
uv pip install --python "$VIRTUAL_ENV/bin/python" --group dev dist/local/*.whl 'openai-codex-cli-bin==0.172.0'
CODEX_PATH=$(python -c 'from codex_cli_bin import bundled_codex_path; print(bundled_codex_path())')
export CODEX_PATH
export PATH="$(dirname "$CODEX_PATH"):$PATH"
python tests/fixtures/codex_session/check_install.py
python -m agents.models._codex_session
"$CODEX_PATH" --version
```

Check the import location and that the linked library and CLI versions match. From Python, call `codex_version()` from `agents.models._codex_session.engine`. Use `async with Engine() as engine` to open the embedded engine and check its protocol version over the in-process PyO3 transport. The handshake exposes `engine.codex_version`. Context exit closes the engine.

Set `OPENAI_API_KEY` and choose a model available to your project. For workspace-backed turns, choose an existing directory. The harness requests Codex's `workspace-write` profile on the selected executor. Without a reviewer the approval policy defaults to `never`. The profile normally permits reads, allows writes to the workspace and temporary directories, and restricts command network access. Host policy and explicit approvals can affect access. Python function tools and trusted hooks have separate execution permissions. On Linux, the executor needs Bubblewrap and permission to create user namespaces.

## Run the examples

Use the wheel environment above. The live examples accept `OPENAI_MODEL` and need `OPENAI_API_KEY`. They send model requests and may incur charges. Run them only on a disposable host where you can run model-selected commands. They use temporary workspaces.

- `python tests/fixtures/codex_session/local_single_turn.py` fixes a shipping calculation and reruns the original check in a fresh local sandbox.
- `python tests/fixtures/codex_session/direct_multi_turn.py` starts a direct listener, finds duplicate orders, streams a follow-up and checks the cleaned CSV.
- `python tests/fixtures/codex_session/resume_after_shutdown.py` saves a snapshot in one Python process and restores it in another. The second process checks the thread ID and the sales total.
- `python tests/fixtures/codex_session/modal_single_turn.py` runs the shipping example on a fresh Modal VM. Repeat the wheel setup in a separate environment and run `uv pip install "modal>=1.6,<2"` there. The SDK's public Modal extra pins a different version. Configure `MODAL_TOKEN_ID` and `MODAL_TOKEN_SECRET` or a Modal profile. The example requests a VM and a TLS tunnel and may incur charges. It requires access to a Modal account with those features.

## Check the harness offline

```sh
python -m pytest -q -rs tests/models/codex_reference
python scripts/check_parity.py
```

The model-backed tests and the parity script use a scripted Responses server on loopback. They still run real commands on the host. Use a disposable host with the sandbox prerequisites above, and check pytest's skip reasons for missing optional dependencies. The parity script compares both tool modes with the matching `codex exec` CLI. It checks the workspace skill, the shell result and both request bodies. Use `--model` to select one mode, `--prompt` to change the prompt, `--exec-defaults` to compare the CLI's own defaults and `--output-dir` to save the original request bodies. A request mismatch exits with 1. A setup or execution error exits with 2. Treat the raw captures as private workspace data.
