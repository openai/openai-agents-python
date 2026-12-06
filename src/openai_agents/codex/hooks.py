from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, TypeAlias, get_args

if TYPE_CHECKING:
    from openai_agents.codex.agent import Agent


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

    async def on_tool_start(self, context: Any, agent: Agent, call: ToolInvocation) -> None:
        """Observe a call just before the Python handler runs.

        Approval, input guardrails and argument validation for decorated tools
        come first. The handler can still reject the call or fail.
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
    """A native Codex command hook on the agent's executor. Timeout is in seconds."""

    event: HookEvent
    command: str
    matcher: str | None = None
    timeout: int | None = None

    def __post_init__(self) -> None:
        if self.event not in get_args(HookEvent):
            raise ValueError(f"Unknown hook event {self.event!r}")
        if not self.command.strip():
            raise ValueError("Hook command is required")
        if self.timeout is not None and (type(self.timeout) is not int or self.timeout <= 0):
            raise ValueError("Hook timeout must be a positive integer")


def _hook_config(hooks: list[Hook]) -> dict[str, list[dict[str, Any]]]:
    config: dict[str, list[dict[str, Any]]] = {}
    for hook in hooks:
        config.setdefault(hook.event, []).append(
            {
                "matcher": hook.matcher,
                "hooks": [{"type": "command", "command": hook.command, "timeout": hook.timeout}],
            }
        )
    return config
