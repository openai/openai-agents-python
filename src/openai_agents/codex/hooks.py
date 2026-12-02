from dataclasses import dataclass
from typing import Any, Literal, TypeAlias, get_args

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
