from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypeAlias, get_args

from openai_agents.codex.errors import RunError
from openai_agents.codex.items import RunItem
from openai_agents.codex.usage import TokenUsage

if TYPE_CHECKING:
    from openai_agents.codex.agent import Agent


@dataclass(frozen=True, kw_only=True)
class ModelRequest:
    """One attempt to send the active agent's input, after any model input filter."""

    request_id: str
    """The SDK assigns a new ID on every retry."""
    thread_id: str
    turn_id: str
    model: str
    instructions: str | None = field(repr=False)
    input: list[dict[str, Any]] = field(repr=False)
    """A detached copy of the Responses input items, as in `ModelInput`."""
    tools: list[dict[str, Any]] = field(default_factory=list, repr=False)
    """Final top-level Responses tool declarations. Incremental catalogs remain in `input`."""
    request_options: dict[str, Any] = field(default_factory=dict, repr=False)
    """Selected provider-facing request controls, preserving omitted fields.

    Includes `prompt_cache_key`, `prompt_cache_retention`, `prompt_cache_options`,
    `reasoning`, `text`,
    `max_output_tokens`, `temperature`, `top_p`, `tool_choice`,
    `parallel_tool_calls`, `include`, `service_tier`, `store`, `stream`,
    `stream_options`, and `truncation` when present. Excludes arbitrary
    metadata, transport headers, endpoint URLs, and credentials. Values may
    contain sensitive data; the SDK does not log them automatically.
    """


@dataclass(frozen=True, kw_only=True)
class ModelResponse:
    """The model's completed reply to the attempt with the same `request_id`."""

    request_id: str
    thread_id: str
    turn_id: str
    response_id: str
    """The provider's response ID."""
    tokens: TokenUsage | None
    """Counts for this response, if the provider reported them."""
    output: list[RunItem] = field(repr=False)
    """Assistant messages and tool calls from this response in model order."""


@dataclass(frozen=True, kw_only=True)
class ToolArgumentsDelta:
    """A provisional argument fragment from one model request attempt.

    Match fragments by `request_id` and `item_id`. A retry has a new
    `request_id`, even if the provider reuses its item or call IDs. For
    Chat Completions, the SDK derives `item_id` from the output index.
    Discard unfinished attempts. The completed call remains authoritative.
    """

    request_id: str
    thread_id: str
    turn_id: str
    item_id: str
    call_id: str
    name: str
    delta: str = field(repr=False)
    namespace: str | None = None


@dataclass(frozen=True, kw_only=True)
class ToolInvocation:
    """A local tool call. Match its start and end by thread, turn and call ID."""

    name: str
    thread_id: str
    turn_id: str
    call_id: str
    arguments: dict[str, Any] = field(repr=False)
    """A copy of the transformed arguments. Each observer gets its own copy."""


class RunHooks:
    """Observe the active Python agent in a run or session.

    Override the async methods you need. Each receives the object passed as
    `context`. It stays in the application. The SDK ignores callback return
    values. An exception stops the run, including any pending transfer.
    When one agent hands off to another, `on_agent_start` runs for both.
    `on_final_output` runs only for the agent that answers.
    Interrupting a transfer before the target starts closes the session
    and leaves the last committed snapshot intact. Completed tool effects remain.

    Tool observers run for local Python handlers, including MCP adapters and
    calls from native subagents. They can overlap when tools run concurrently.
    The agent owns the handler. Use `call.thread_id` to identify a subagent.
    Separate agent runs have their own hooks. Supply hooks again on resume.

    Model observers cover the main agent and handoff targets. Native children
    and private Guardian reviews are excluded. Match replies to attempts by
    `request_id`. A retry gets a new ID. An attempt can fail without a reply.
    A later request can arrive before you read an earlier response. Changes
    to the copies have no effect on the run. Use `model_input_filter` to
    edit the input.

    With `output_guardrail`, a later request can contain unchecked text from
    an earlier reply. The SDK holds both model observations in memory until
    it accepts and saves the answer. It drops them if the guardrail rejects
    the answer or the turn fails before the save. An observer error after
    the save leaves the checkpoint intact.

    Overriding a model hook uses the same private HTTP listener and 16 MiB
    request limit as a model input filter. See `openai_agents.codex.model_input`
    for proxy and network requirements. Observations can contain sensitive
    conversation data.

    ```python
    from openai_agents.codex import Agent, RunHooks

    class Watch(RunHooks):
        async def on_final_output(self, context, agent, output):
            context.append((agent, output))

    forecast = Agent(name="Forecast", model="gpt-6.2-sol")
    triage = Agent(model="gpt-6.2-sol", handoffs=[forecast])
    answers = []
    result = await triage.run("Will it rain?", hooks=Watch(), context=answers)
    ```
    """

    async def on_agent_start(self, context: Any, agent: Agent) -> None:
        """Called before the agent's first request in a turn or after a transfer."""

    async def on_handoff(self, context: Any, from_agent: Agent, to_agent: Agent) -> None:
        """Called when control passes to another agent, before its start hook."""

    async def on_model_request(self, context: Any, agent: Agent, request: ModelRequest) -> None:
        """Observe input, tools and options before sending, or after a guarded turn."""

    async def on_model_response(self, context: Any, agent: Agent, response: ModelResponse) -> None:
        """Observe a completed reply, or wait for the output guardrail to accept the turn.

        This example counts input items and tokens without logging their content.
        Set `OPENAI_MODEL` and run it in an async function.

        ```python
        import os

        from openai_agents.codex import Agent, ModelRequest, ModelResponse, RunHooks

        class Measure(RunHooks):
            async def on_model_request(self, context, agent, request: ModelRequest):
                context[request.request_id] = len(request.input)

            async def on_model_response(self, context, agent, response: ModelResponse):
                count = context.pop(response.request_id)
                tokens = response.tokens.total_tokens if response.tokens else None
                print(response.response_id, count, tokens)

        agent = Agent(model=os.environ["OPENAI_MODEL"])
        await agent.run("Name a planet.", hooks=Measure(), context={})
        ```
        """

    async def on_tool_start(self, context: Any, agent: Agent, call: ToolInvocation) -> None:
        """Observe a call just before the Python handler runs.

        Approval, input guardrails and argument validation for decorated tools
        come first. The handler can still reject the call or fail.
        """

    async def on_tool_arguments_delta(
        self, context: Any, agent: Agent, event: ToolArgumentsDelta
    ) -> None:
        """Opt into live argument fragments for direct application functions.

        Fragments can contain sensitive, invalid or incomplete JSON. Use them
        for progress only, never to execute tools or authorize side effects.
        The SDK does not synthesize fragments when a provider sends only a
        completed call. Native tools, Code Mode scripts, child generations
        and private Guardian reviews are excluded. Calls to Python functions
        inside a Code Mode script have no model argument fragments.

        This uses the same private HTTP listener and request size limit as
        model hooks. ChatGPT login, output guardrails and structured answers
        cannot expose these live observations. Each retry has a fresh request
        ID, shared with `on_model_request` and `on_model_response`.

        Override this method to enable observation::

            class Progress(RunHooks):
                async def on_tool_arguments_delta(self, context, agent, event):
                    key = (event.request_id, event.item_id)
                    context[key] = context.get(key, "") + event.delta

        Awaited callbacks apply backpressure to the provider stream. Raising
        stops the turn. The event is immutable and contains no request headers
        or credentials. Handle any retained argument text as sensitive data.
        """

    async def on_tool_end(
        self, context: Any, agent: Agent, call: ToolInvocation, output: str
    ) -> None:
        """Observe the text after output checks, including any replacement feedback.

        If the handler fails, the turn stops or a guardrail raises, there may be no
        end callback. Effects of a completed handler remain if an observer raises.
        """

    async def on_final_output(self, context: Any, agent: Agent, output: str) -> None:
        """Observe the final answer after the session saves it. The SDK ignores the return value."""


HookEvent: TypeAlias = Literal[
    "SessionStart",
    "SessionEnd",
    "UserPromptSubmit",
    "PreToolUse",
    "PostToolUse",
    "PermissionRequest",
    "SubagentStart",
    "SubagentStop",
    "Stop",
    "Interrupt",
    "PreCompact",
    "PostCompact",
    "PreModelRequest",
    "PostModelRequest",
]


@dataclass(frozen=True, kw_only=True)
class Hook:
    """A native hook. Supply an executor command or use `Hook.mcp_tool()` for a private check."""

    event: HookEvent
    command: str
    matcher: str | None = None
    timeout: int | None = None
    on_failure: Literal["continue", "block"] = "continue"
    """How to handle a command failure, including a timeout.

    Set ``on_failure="block"`` on a synchronous ``PreToolUse`` hook to deny the
    matching call if the check fails. By default the tool can still run.
    An explicit denial blocks the call under either policy.

    To resume, supply each blocking hook again with the same command, matcher
    and timeout. You can reorder hooks and add new ones. A handoff activates
    the receiving agent's hooks. The SDK checks declarations, not the contents
    of scripts they run.
    """

    def __post_init__(self) -> None:
        if self.event not in get_args(HookEvent):
            raise ValueError(f"Unknown hook event {self.event!r}")
        if not self.command.strip():
            raise ValueError("Hook command is required")
        if self.timeout is not None and (type(self.timeout) is not int or self.timeout <= 0):
            raise ValueError("Hook timeout must be a positive integer")
        if self.on_failure not in ("continue", "block"):
            raise ValueError("on_failure must be 'continue' or 'block'")
        if self.on_failure == "block" and self.event != "PreToolUse":
            raise ValueError("Only PreToolUse hooks can block on failure")

    @staticmethod
    def mcp_tool(
        *,
        command: str | os.PathLike[str],
        tool: str,
        args: Sequence[str] = (),
        matcher: str | None = None,
        timeout: int = 30,
    ) -> Hook:
        """Ask one private stdio MCP tool before a matching call in a local environment.

        Pass a trusted absolute executable path and separate arguments. The SDK
        runs the server without a shell. It uses the app's working directory
        from the time you declare the hook. Keep the server and its dependencies
        outside the agent's control. Never register this tool in `Agent.tools`.
        Sandboxed commands get read-only access to the SDK and its Python
        environment. The SDK rejects a launcher that those commands could
        replace. Keep app tools and other processes from changing that
        environment or the policy server. They can have the same privileges
        as your app.

        The MCP tool receives `tool_name`, `tool_input` and `tool_use_id`.
        Request metadata includes the calling thread ID in `threadId`. Return
        one text item containing `allow` or `deny`. Allow continues normal checks,
        including app approval. Denial, failure, timeout (seconds) and any other
        reply block the call. The SDK never retries a submitted decision.

        To resume, supply the same hook or recreate it in the same working
        directory. The SDK checks the declaration. Your app controls the
        executable and its contents.

        ```python
        import os
        import sys

        from openai_agents.codex import Agent, Hook, LocalEnvironment

        policy = Hook.mcp_tool(
            command=sys.executable,
            args=["/opt/myapp/policy.py"],
            tool="check_write",
            matcher="^Bash$",
            timeout=5,
        )
        agent = Agent(model=os.environ["OPENAI_MODEL"], hooks=[policy])
        result = await agent.run("Run the tests.", environment=LocalEnvironment())
        ```
        """
        if isinstance(args, (str, bytes)):
            raise ValueError("Pass MCP server arguments as a sequence of strings")
        return _MCPToolHook(
            command=os.fspath(command),
            args=tuple(args),
            cwd=os.getcwd(),
            tool=tool,
            matcher=matcher,
            timeout=timeout,
        )

    @staticmethod
    def from_file(path: str | os.PathLike[str], *, trusted_sha256: str | None) -> list[Hook]:
        """Load reviewed command declarations from a personal or project ``hooks.json``.

        Pass an absolute application-owned path and the SHA-256 hex digest of
        bytes you have reviewed. ``None`` skips the file without reading it.
        If you supply a digest, the file must match before the SDK loads it.
        The SDK rechecks the source of each loaded hook when a session opens
        or resumes. A missing or changed file raises ``RunError`` before the
        executor opens. Review the file and supply the current hooks again.
        Saved state cannot grant trust.

        The file uses Codex's ``{"hooks": {"PreToolUse": [{"matcher": "Bash",
        "hooks": [{"type": "command", "command": "exit 2"}]}]}}`` format.
        Use ``"onFailure": "block"`` on a ``PreToolUse`` command to deny a call
        on failure. Unsupported fields raise ``ValueError`` after digest verification.
        Reads are limited to 1 MiB.

        Commands run on the selected executor, as with ordinary ``Hook`` values.
        Paths in a command refer to that executor's filesystem. This method
        verifies declarations, not scripts or other command dependencies. It
        does not discover files, import Codex approval state, or refresh an
        already open session. Review and authorize dependencies separately.
        """
        if trusted_sha256 is None:
            return []
        if len(trusted_sha256) != 64 or any(c not in "0123456789abcdef" for c in trusted_sha256):
            raise ValueError("trusted_sha256 must be a lowercase SHA-256 hex digest")
        source = Path(path)
        if not source.is_absolute():
            raise ValueError("Hook file path must be absolute")
        contents = _verified_hook_file(source, trusted_sha256)
        try:
            document = json.loads(contents, object_pairs_hook=_hook_object)
        except (ValueError, RecursionError):
            # Decoder exceptions retain the source, which can contain private commands.
            document = None
        if not isinstance(document, dict):
            raise ValueError("Invalid trusted hooks.json")
        if set(document) - {"hooks", "description"} or not isinstance(
            document.get("description"), (str, type(None))
        ):
            raise ValueError("Hook file must contain hooks and optional description")
        events = document.get("hooks", {})
        if not isinstance(events, dict):
            raise ValueError("Hook file hooks must be an object")
        result: list[Hook] = []
        for event, groups in events.items():
            if event not in get_args(HookEvent) or not isinstance(groups, list):
                raise ValueError("Unsupported hook file event or groups")
            for group in groups:
                if (
                    not isinstance(group, dict)
                    or set(group) - {"matcher", "hooks"}
                    or not isinstance(group.get("hooks"), list)
                    or not isinstance(group.get("matcher", ""), (str, type(None)))
                ):
                    raise ValueError("Unsupported hook file matcher group")
                for handler in group["hooks"]:
                    if (
                        not isinstance(handler, dict)
                        or set(handler) - {"type", "command", "timeout", "onFailure"}
                        or handler.get("type") != "command"
                        or not isinstance(handler.get("command"), str)
                    ):
                        raise ValueError("Only command hook file handlers are supported")
                    result.append(
                        _FileHook(
                            event=event,
                            matcher=group.get("matcher"),
                            command=handler["command"],
                            timeout=handler.get("timeout"),
                            on_failure=handler.get("onFailure", "continue"),
                            source=source,
                            trusted_sha256=trusted_sha256,
                        )
                    )
        return result


@dataclass(frozen=True, kw_only=True)
class _MCPToolHook(Hook):
    event: HookEvent = field(default="PreToolUse", init=False)
    on_failure: Literal["continue", "block"] = field(default="block", init=False)
    command: str = field(repr=False)
    args: tuple[str, ...] = field(repr=False)
    cwd: str = field(repr=False)
    tool: str = field(repr=False)

    def __post_init__(self) -> None:
        super().__post_init__()
        if not os.path.isabs(self.command) or "\0" in self.command:
            raise ValueError("MCP hook command must be an absolute executable path")
        if not self.tool.strip() or any(not isinstance(a, str) or "\0" in a for a in self.args):
            raise ValueError("MCP hooks require a tool name and valid server arguments")
        if self.timeout is None:
            raise ValueError("MCP hooks require a timeout")

    def registration(self) -> str:
        return json.dumps(
            {
                "command": self.command,
                "args": self.args,
                "cwd": self.cwd,
                "tool": self.tool,
                "timeout": self.timeout,
            }
        )


@dataclass(frozen=True, kw_only=True)
class _FileHook(Hook):
    source: Path
    trusted_sha256: str


def _hook_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate hook file field")
        result[key] = value
    return result


def _read_hook_file(path: Path) -> bytes | None:
    # Nonblocking open avoids hanging on a replaced FIFO. Reject symlink leaves
    # where supported; hash verification remains the declaration trust boundary.
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        with os.fdopen(os.open(path, flags), "rb") as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                return None
            contents = source.read(1024 * 1024 + 1)
    except OSError:
        return None
    return contents if len(contents) <= 1024 * 1024 else None


def _verified_hook_file(path: Path, trusted_sha256: str) -> bytes:
    contents = _read_hook_file(path)
    if contents is None or hashlib.sha256(contents).hexdigest() != trusted_sha256:
        raise RunError(
            "An approved hook file changed or is unavailable. "
            "Review the file and supply hooks again.",
            code="session_bindings_required",
        )
    return contents


def _blocking_hook_ids(hooks: list[Hook]) -> list[str]:
    # A saved session can require a declaration, but must never supply executable commands.
    return [
        hashlib.sha256(
            json.dumps(
                ["mcp_tool", hook.matcher, hook.registration()]
                if isinstance(hook, _MCPToolHook)
                else [hook.event, hook.matcher, hook.command, hook.timeout]
            ).encode()
        ).hexdigest()
        for hook in hooks
        if hook.on_failure == "block"
    ]


def _mcp_hook_servers(hooks: list[Hook]) -> dict[str, Any] | None:
    policies = {
        f"sdk_hook_{index}": hook.registration()
        for index, hook in enumerate(hooks)
        if isinstance(hook, _MCPToolHook)
    }
    if not policies:
        return None
    return {
        "python": sys.executable,
        "runtime_roots": [sys.prefix, sys.base_prefix, str(Path(__file__).parent.parent)],
        "policies": policies,
    }


def _hook_config(hooks: list[Hook]) -> dict[str, list[dict[str, Any]]]:
    config: dict[str, list[dict[str, Any]]] = {}
    verified: set[tuple[Path, str]] = set()
    for index, hook in enumerate(hooks):
        if isinstance(hook, _FileHook):
            key = (hook.source, hook.trusted_sha256)
            if key not in verified:
                _verified_hook_file(hook.source, hook.trusted_sha256)
                verified.add(key)
        if isinstance(hook, _MCPToolHook):
            command: dict[str, Any] = {
                "type": "mcp_tool",
                "server": f"sdk_hook_{index}",
                "tool": "check",
                "timeout": hook.timeout,
                "input": {
                    "tool_name": "${tool_name}",
                    "tool_input": "${tool_input}",
                    "tool_use_id": "${tool_use_id}",
                },
            }
        else:
            command = {"type": "command", "command": hook.command, "timeout": hook.timeout}
        if hook.on_failure == "block":
            command["onFailure"] = "block"
        config.setdefault(hook.event, []).append({"matcher": hook.matcher, "hooks": [command]})
    return config
