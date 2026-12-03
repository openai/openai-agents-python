# Control tool access and handle failures

Use these recipes with a `v1-alpha` installation that provides the extension imports. See [Application workflows](README.md#application-workflows) for setup. The functions below accept application-owned inputs and can be copied into an application.

## Dispatch to an approved A2A agent

Keep the card bytes and approved RPC URL in a trusted registry. Select one registry entry using an application-approved key. Do not derive the destination from a URL supplied by the card or by a model. Supply a nonblocking credential callback. On every request, it checks the caller's current entitlement and obtains a fresh token for the approved URL.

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

The client verifies that the card advertises the approved JSON-RPC interface. Its credential callback runs before dispatch and status requests, so revocation stops subsequent requests. Keep task references bound to the same client and authenticated owner. The peer must enforce task ownership. Handle `A2AError.reason` without logging private peer data. A timeout or transport failure can leave delivery uncertain. Reconcile using an owned task reference when available instead of blindly sending the message again.

## Expose selected MCP tools

This example exposes one tool, `lookup`, from a connected `MCPServerStdio`. Open and close the server in the same async task. Set `max_retry_attempts=0` and a positive `max_list_pages` before connecting.

Limit how much data the transport can read. For a local stdio server, supply a transport with a read limit through `streams_factory`. The [sandbox transport](#run-the-stdio-server-on-a-sandbox-executor) limits each line to 8 MiB.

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

The allowlist uses the original MCP name, `lookup`. The adapter exposes it as `mcp_7_catalog_lookup`. The handler matches the request to the returned tool's `name` and checks the caller's current permission to use it. Other requests that reach this handler are denied.

Tool approval alone doesn't authorize access to a catalog record. Enforce that check in the lookup service before reading or returning data.

Discovery is eager and reads the server's tool metadata before applying the allowlist. Page and metadata limits also count tools hidden by a client filter. Configure the server to return only the required tools when discovery is too large. After a failed or cancelled call or a reconnect, discard the returned tools and discover them again.

### Run the stdio server on a sandbox executor

Pass a `Sandbox` to `sandbox_stdio_server` to launch the server in the executor's working directory. The example uses `lookup_agent` above and assumes the executor has Python and a trusted `/opt/catalog/server.py` that provides `lookup`. Pass the same sandbox to `agent.run` to run built-in commands there too.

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

The command starts before tool approval and runs with the executor's privileges. Use an isolated executor for untrusted workloads. `local_sandbox` runs on the application host. The child inherits the executor's core environment and any values you pass in `env`. A failed connection never falls back to a host launch. Leaving the block stops the server.

## Load explicit project guidance

Choose trusted absolute paths for the project root, working directory, and optional user guidance. Review project files before treating their contents as instructions. The loader returns a `ProjectInstructions` snapshot containing `instructions`, `sources`, and hashes.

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

Place reviewed application guidance in `APP_GUIDE.md` under the selected root. The loader reads matching files from root to cwd, after the explicit user file. Imports remain disabled unless the application enables them and grants each imported file explicitly. Paths must not contain symlink components, and cwd must be under root.

A workspace can independently discover `AGENTS.md` through the native engine. Passing the same file through `Agent.instructions` would duplicate it. The custom filename above avoids that duplication. The snapshot records what the loader read and does not attest to the engine's separate discovery settings.

## Handle structured gateway status

This example requires a development build. In alpha.3, neither `RunRetrying` nor `RunError` exposes `http_status_code`.

Use `RunRetrying` to observe engine retries and `RunError` to handle a failed turn. Read `http_status_code` to classify the failure. The value can be `None`. Avoid parsing exception messages or logging prompts, tool arguments, or raw errors.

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

A retry event reports an engine retry already in progress. It does not authorize another application request. Treat an unknown status as an uncertain outcome. If a turn can write data or invoke tools, reconcile its side effects before retrying. Limit retries to operations that can safely be repeated, and bound the number of attempts.
