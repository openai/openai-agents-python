"""The messages, model tool exchanges and sandbox activity produced by a turn."""

import json
from dataclasses import dataclass, field
from typing import Any, Literal, TypeAlias, cast

from typing_extensions import deprecated as _deprecated

ExecutionStatus: TypeAlias = Literal["in_progress", "completed", "failed", "declined"]


@dataclass(frozen=True, kw_only=True)
class FileChange:
    path: str
    kind: Literal["add", "update", "delete"]
    diff: str
    move_path: str | None = None


@dataclass(frozen=True, kw_only=True)
class _Item:
    id: str | None
    """Codex's item identifier, when supplied."""

    raw: dict[str, Any] = field(repr=False)
    """The underlying record, including any extra harness or provider fields."""


@dataclass(frozen=True, kw_only=True)
class MessageItem(_Item):
    role: Literal["user", "assistant"]
    text: str
    phase: Literal["commentary", "final_answer"] | None = None
    type: Literal["message"] = field(default="message", init=False)


@dataclass(frozen=True, kw_only=True)
class ReasoningItem(_Item):
    summary: list[str]
    type: Literal["reasoning"] = field(default="reasoning", init=False)


@dataclass(frozen=True, kw_only=True)
class ToolCallItem(_Item):
    call_id: str | None
    name: str
    arguments: dict[str, Any] | str
    namespace: str | None = None
    type: Literal["tool_call"] = field(default="tool_call", init=False)


@dataclass(frozen=True, kw_only=True)
class ToolCallOutputItem(_Item):
    call_id: str | None
    output: str | list[dict[str, Any]]
    success: bool | None
    type: Literal["tool_call_output"] = field(default="tool_call_output", init=False)


@dataclass(frozen=True, kw_only=True)
class CommandExecutionItem(_Item):
    command: str
    cwd: str
    status: ExecutionStatus
    output: str | None
    exit_code: int | None
    duration_ms: int | None
    process_id: str | None
    type: Literal["command_execution"] = field(default="command_execution", init=False)


@dataclass(frozen=True, kw_only=True)
class FileChangeItem(_Item):
    changes: list[FileChange]
    status: ExecutionStatus
    type: Literal["file_change"] = field(default="file_change", init=False)


@dataclass(frozen=True, kw_only=True)
class WebSearchItem(_Item):
    query: str
    action: dict[str, Any] | None
    results: list[dict[str, Any]] | None
    """Deprecated. Hosted search sets this to `None`. Inspect `query` and `action`."""

    type: Literal["web_search"] = field(default="web_search", init=False)


@_deprecated("Use MessageItem for plan text in assistant messages.", category=None)
@dataclass(frozen=True, kw_only=True)
class PlanItem(_Item):
    """Deprecated. Read plans written as assistant text from `MessageItem.text`."""

    text: str
    type: Literal["plan"] = field(default="plan", init=False)


@dataclass(frozen=True, kw_only=True)
class ImageViewItem(_Item):
    path: str
    type: Literal["image_view"] = field(default="image_view", init=False)


@dataclass(frozen=True, kw_only=True)
class ContextCompactionItem(_Item):
    """Codex compacted the conversation history."""

    type: Literal["context_compaction"] = field(default="context_compaction", init=False)


@dataclass(frozen=True, kw_only=True)
class UnknownItem(_Item):
    """An additional Codex item, accessible through raw."""

    type: Literal["unknown"] = field(default="unknown", init=False)


RunItem: TypeAlias = (
    MessageItem
    | ReasoningItem
    | ToolCallItem
    | ToolCallOutputItem
    | CommandExecutionItem
    | FileChangeItem
    | WebSearchItem
    | PlanItem
    | ImageViewItem
    | ContextCompactionItem
    | UnknownItem
)


def _arguments(value: Any) -> dict[str, Any] | str:
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            return value
        return parsed if isinstance(parsed, dict) else value
    return value if isinstance(value, dict) else json.dumps(value)


def _output(value: str | list[dict[str, Any]]) -> str | list[dict[str, Any]]:
    if (
        isinstance(value, list)
        and len(value) == 1
        and value[0]["type"] in ("input_text", "inputText")
    ):
        return cast(str, value[0]["text"])
    return value


def _parse_item(raw: dict[str, Any], success: bool | None = None) -> RunItem:
    common: dict[str, Any] = {"id": raw.get("id"), "raw": raw}
    call_id = raw.get("call_id")
    match raw["type"]:
        case "userMessage":
            text = "".join(part["text"] for part in raw["content"] if part["type"] == "text")
            return MessageItem(**common, role="user", text=text)
        case "agentMessage":
            return MessageItem(**common, role="assistant", text=raw["text"], phase=raw.get("phase"))
        case "reasoning":
            return ReasoningItem(**common, summary=raw["summary"])
        case "function_call" | "custom_tool_call":
            return ToolCallItem(
                **common,
                call_id=call_id,
                name=raw["name"],
                namespace=raw.get("namespace"),
                arguments=raw["input"] if "input" in raw else _arguments(raw["arguments"]),
            )
        case "local_shell_call":
            return ToolCallItem(
                **common,
                call_id=call_id or raw.get("id"),
                name="local_shell",
                arguments=raw["action"],
            )
        case "tool_search_call":
            return ToolCallItem(
                **common,
                call_id=call_id,
                name="tool_search",
                arguments=_arguments(raw["arguments"]),
            )
        case "tool_search_output":
            return ToolCallOutputItem(
                **common, call_id=call_id, output=raw["tools"], success=raw["status"] == "completed"
            )
        case "function_call_output" | "custom_tool_call_output":
            return ToolCallOutputItem(
                **common, call_id=call_id, output=_output(raw["output"]), success=success
            )
        case "commandExecution":
            return CommandExecutionItem(
                **common,
                command=raw["command"],
                cwd=raw["cwd"],
                status=_status(raw),
                output=raw["aggregatedOutput"],
                exit_code=raw["exitCode"],
                duration_ms=raw["durationMs"],
                process_id=raw["processId"],
            )
        case "fileChange":
            changes = [
                FileChange(
                    path=c["path"],
                    kind=c["kind"]["type"],
                    diff=c["diff"],
                    move_path=c["kind"].get("move_path"),
                )
                for c in raw["changes"]
            ]
            return FileChangeItem(**common, changes=changes, status=_status(raw))
        case "webSearch":
            return WebSearchItem(
                **common, query=raw["query"], action=raw.get("action"), results=raw.get("results")
            )
        case "plan":
            return PlanItem(**common, text=raw["text"])
        case "imageView":
            return ImageViewItem(**common, path=raw["path"])
        case "contextCompaction":
            return ContextCompactionItem(**common)
        case _:
            return UnknownItem(**common)


def _status(raw: dict[str, Any]) -> ExecutionStatus:
    return "in_progress" if raw["status"] == "inProgress" else raw["status"]
