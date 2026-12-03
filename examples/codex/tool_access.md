# Control tool access and handle failures

These recipes use APIs added after alpha.3. [Build `v1-alpha` from source](../../native/codex/README.md#build-from-source), then copy the functions you need into your application.

- [Send a request to an approved agent](#dispatch-to-an-approved-a2a-agent).
- [Expose a single MCP tool](#expose-selected-mcp-tools) on the worker or a [sandbox executor](#run-the-stdio-server-on-a-sandbox-executor).
- [Choose which project files to load](#load-explicit-project-guidance).
- [Check HTTP status during a retry or failure](#handle-structured-gateway-status).

## Dispatch to an approved A2A agent

For each Agent2Agent (A2A) peer, store the agent card as JSON bytes and the approved RPC URL in a trusted registry. Choose the registry key in your application. Never let the card or the model choose the destination.

Supply two nonblocking functions. `entitled(url)` checks the caller's current access. `fresh_token(url)` returns a token for that URL.

```python
from collections.abc import Callable, Mapping
from uuid import uuid4

from openai_agents.codex.extensions.a2a import A2AClient


def approved_client(
    registry: Mapping[str, tuple[bytes, str]],
    key: str,
    entitled: Callable[[str], bool],
    fresh_token: Callable[[str], str],
) -> A2AClient:
    card, url = registry[key]

    def credential() -> str:
        if not entitled(url):
            raise PermissionError("Access revoked")
        return fresh_token(url)

    return A2AClient(card_json=card, rpc_url=url, rpc_token_provider=credential)


async def dispatch(client: A2AClient, text: str) -> dict:
    return await client.send_message(text, message_id=uuid4().hex)


async def status(client: A2AClient, owned_task: dict) -> dict:
    return await client.refresh_task(owned_task)
```

Create the client with `approved_client(...)`, then call `await dispatch(client, text)`. The client checks that the card lists the approved JSON-RPC interface and sends the message once. The reply is a message or task dictionary.

For a task, call `await status(client, owned_task)` with the same client and authenticated owner. The peer must enforce ownership. The client checks access again before each request.

Handle `A2AError.reason` without logging private peer data. After a timeout or connection failure, the peer may still have received the message. If you have a task reference, check its status before sending again.

## Expose selected MCP tools

Choose a Model Context Protocol (MCP) server that provides `lookup`. Before connecting `MCPServerStdio`, set `max_retry_attempts=0` and a positive `max_list_pages`.

For local stdio, supply a transport with a read limit through `streams_factory`. The [sandbox transport](#run-the-stdio-server-on-a-sandbox-executor) limits each line to 8 MiB.

```python
from collections.abc import Callable

from openai_agents import Agent
from openai_agents.classic.mcp import MCPServerStdio
from openai_agents.codex import ApprovalRequest
from openai_agents.codex.extensions.mcp import mcp_tools


async def lookup_agent(
    server: MCPServerStdio,
    model: str,
    entitled: Callable[[str], bool],
) -> Agent:
    tools = await mcp_tools(
        server,
        server_name="catalog",
        allowed_tools={"lookup"},
        max_output_chars=4096,
        needs_approval=True,
    )
    lookup_name = tools[0].name

    def approve(request: ApprovalRequest) -> bool:
        return (
            request.kind == "function_tool"
            and request.details.get("tool") == lookup_name
            and entitled(lookup_name)
        )

    return Agent(model=model, tools=tools, approval_handler=approve)
```

Open and close the server in the same async task. While connected, call `await lookup_agent(server, model, entitled)` and run the returned agent.

- **Discovery.** Use the original tool name, `lookup`, in `allowed_tools`. The SDK reads the metadata before filtering. Hidden tools count toward the limits too. If discovery exceeds them, reduce the tool list on the server.
- **Approval.** Check the returned name, `mcp_7_catalog_lookup`, and the caller's current permission. The handler denies other requests. Check access to each record in the lookup service before reading or returning data.
- **Output.** The 4,096-character limit applies to the whole JSON response, including the error flag. The transport reads the data before this check.

After a failed or cancelled call or a reconnect, discard the old tools and call `lookup_agent` again.

### Run the stdio server on a sandbox executor

Add this function to the `lookup_agent` example. The executor needs Python and a trusted `/opt/catalog/server.py` that exposes `lookup`.

The server starts before tool approval, with the executor's privileges. It inherits the executor's core environment and any values you pass in `env`. Use an isolated executor for untrusted workloads. `local_sandbox` runs on the application host.

```python
from openai_agents.codex import Sandbox
from openai_agents.codex.extensions.mcp import sandbox_stdio_server


async def lookup_in_sandbox(
    sandbox: Sandbox, model: str, entitled: Callable[[str], bool]
) -> str | None:
    async with sandbox_stdio_server(
        sandbox, command="python", args=["/opt/catalog/server.py"], max_list_pages=2
    ) as server:
        agent = await lookup_agent(server, model, entitled)
        result = await agent.run("Look up the latest entry.", environment=sandbox)
        return result.output_text
```

Call `await lookup_in_sandbox(sandbox, model, entitled)`. The server starts in the executor's working directory. Built-in commands use the same sandbox. Leaving the block stops the server. A failed connection never falls back to a host launch.

## Load explicit project guidance

Put reviewed guidance in `APP_GUIDE.md` files between the project root and the working directory. Use trusted absolute paths without `..` or symlinks. The working directory must be inside the root.

```python
from pathlib import Path

from openai_agents import Agent
from openai_agents.codex.extensions.project_instructions import load_project_instructions


def project_agent(model: str, root: Path, cwd: Path, user_file: Path) -> Agent:
    snapshot = load_project_instructions(
        root=root,
        cwd=cwd,
        user_file=user_file,
        filenames=("APP_GUIDE.md",),
        max_bytes=32768,
    )
    return Agent(model=model, instructions=snapshot.instructions)
```

Call `project_agent(model, root, cwd, user_file)` with an existing user file. The loader reads that file first, then each matching file from `root` to `cwd`. It returns a `ProjectInstructions` snapshot with source paths and hashes.

If the files exceed 32 KiB in total, the call fails. Imports stay disabled unless your application enables them and grants access to each imported file.

To limit project guidance to the snapshot, use `await agent.run(prompt, environment=None)`. A native workspace can also load `AGENTS.md`, outside the loader's file list and byte limit. Python can't disable that separate discovery. The snapshot doesn't restrict tools.

## Handle structured gateway status

This example requires a development build. In alpha.3, neither `RunRetrying` nor `RunError` exposes `http_status_code`.

Use `http_status_code` to classify retries and failures without parsing error messages. The status can be `None`.

```python
from openai_agents.codex import RunError, RunRetrying, Session


def category(value: RunError | RunRetrying) -> str:
    status = value.http_status_code
    if status in (401, 403):
        return "authorization"
    if status == 429:
        return "rate_limit"
    if status is not None and 500 <= status < 600:
        return "gateway"
    return "unknown"


async def observe(session: Session, prompt: str) -> list[tuple[str, str]]:
    observations = []
    try:
        async for event in session.stream(prompt):
            if isinstance(event, RunRetrying):
                observations.append(("retry", category(event)))
    except RunError as error:
        observations.append(("failure", category(error)))
    return observations
```

Call `await observe(session, prompt)` with an open session. A 401 response can produce `[("failure", "authorization")]` even if the engine made several HTTP requests. The stream doesn't report every attempt. Keep prompts, tool arguments, and raw errors out of logs.

On `RunRetrying`, keep reading the stream. The engine is already retrying. If the turn fails, check for completed writes or tool calls even when the status is unknown. Retry only operations you can safely repeat, and limit the number of attempts.
