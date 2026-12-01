"""Typed notifications and terminal values for one private live session turn."""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from typing import Any, ClassVar, Literal, TypeAlias, cast

from .items import (
    CommandExecutionItem as CommandExecutionItem,
    ContextCompactionItem as ContextCompactionItem,
    FileChange as FileChange,
    FileChangeItem as FileChangeItem,
    ImageViewItem as ImageViewItem,
    MessageItem as MessageItem,
    PlanItem as PlanItem,
    ReasoningItem as ReasoningItem,
    RunItem as RunItem,
    ToolCallItem as ToolCallItem,
    ToolCallOutputItem as ToolCallOutputItem,
    UnknownItem as UnknownItem,
    WebSearchItem as WebSearchItem,
    parse_item as parse_item,
)


@dataclass(frozen=True, kw_only=True)
class TokenUsage:
    """Provider counts. Cached and reasoning tokens are subsets of input and output."""

    input_tokens: int
    cached_input_tokens: int
    cache_write_input_tokens: int
    output_tokens: int
    reasoning_output_tokens: int
    total_tokens: int


@dataclass(frozen=True, kw_only=True)
class ResponseUsage:
    response_id: str
    tokens: TokenUsage | None


@dataclass(frozen=True, kw_only=True)
class Usage:
    responses: list[ResponseUsage]
    """One entry per completed model response in this turn, in arrival order."""

    thread: TokenUsage | None = None
    """All reported tokens in the conversation through the completed turn."""

    model_context_window: int | None = None

    @property
    def turn(self) -> TokenUsage | None:
        """Exact total for these responses, when all supplied usage."""
        counts = [response.tokens for response in self.responses if response.tokens is not None]
        if not counts or len(counts) != len(self.responses):
            return None
        return TokenUsage(
            input_tokens=sum(c.input_tokens for c in counts),
            cached_input_tokens=sum(c.cached_input_tokens for c in counts),
            cache_write_input_tokens=sum(c.cache_write_input_tokens for c in counts),
            output_tokens=sum(c.output_tokens for c in counts),
            reasoning_output_tokens=sum(c.reasoning_output_tokens for c in counts),
            total_tokens=sum(c.total_tokens for c in counts),
        )


class ConversationState(dict[str, Any]):
    """Conversation history through a completed or interrupted turn, ready to resume."""

    @property
    def thread_id(self) -> str:
        return cast(str, self["thread_id"])

    @property
    def session_id(self) -> str:
        return cast(str, self.get("session_id", self.thread_id))

    @property
    def codex_revision(self) -> str | None:
        """Codex commit that produced this snapshot, or None for older snapshots."""
        return cast(str | None, self.get("codex_revision"))

    def to_json(self) -> str:
        """Serialize the snapshot for storage or transfer."""
        return json.dumps(self, allow_nan=False)

    @classmethod
    def from_json(cls, data: str | bytes) -> ConversationState:
        """Load a snapshot. The engine validates the history when resuming."""
        state = json.loads(data)
        if (
            not isinstance(state, dict)
            or not isinstance(state.get("thread_id"), str)
            or ("session_id" in state and not isinstance(state["session_id"], str))
            or type(state.get("version")) is not int
            or not isinstance(state.get("items"), list)
            or ("codex_revision" in state and not isinstance(state["codex_revision"], str))
        ):
            raise ValueError("Invalid conversation state")
        return cls(state)


@dataclass(kw_only=True)
class RunResult:
    """Output of one completed turn."""

    api_type: ClassVar[str] = "agent.session.turn.completed"

    turn_id: str
    final_output: str | None
    """The final assistant message, if the turn produced one."""

    new_items: list[RunItem]
    """Completed items from this turn, in stream order."""

    usage: Usage

    state: ConversationState = field(repr=False)
    """Snapshot through the end of this turn, ready to pass to another run."""

    type: Literal["result"] = field(default="result", init=False)

    @property
    def session_id(self) -> str:
        return self.state.session_id

    @property
    def output_text(self) -> str | None:
        return self.final_output

    @property
    def items(self) -> list[RunItem]:
        return self.new_items


TurnResult = RunResult


class EngineError(RuntimeError):
    """The live thread failed or returned an unexpected message."""


class RunError(EngineError):
    """A failed run with the items and usage observed before the failure."""

    def __init__(self, message: str, *, code: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.details = details or {}
        self.turn_id: str | None = None
        self.new_items: list[RunItem] = []
        self.usage = Usage(responses=[])


class ToolError(RunError):
    """A Python handler failed. The original exception is available as __cause__."""

    def __init__(self, message: str, *, tool_name: str, call_id: str) -> None:
        super().__init__(message, code="tool_error")
        self.tool_name = tool_name
        self.call_id = call_id


def _error_info(info: str | dict[str, Any] | None) -> tuple[str, dict[str, Any]]:
    # Codex serializes variants carrying fields as {code: {fields}}.
    if isinstance(info, dict) and info:
        return next(iter(info.items()))
    return (info if isinstance(info, str) else "run_failed"), {}


@dataclass(frozen=True, kw_only=True)
class TurnStarted:
    api_type: ClassVar[str | None] = "agent.session.turn.in_progress"
    turn_id: str
    type: Literal["turn_started"] = field(default="turn_started", init=False)


@dataclass(frozen=True, kw_only=True)
class ItemStarted:
    api_type: ClassVar[str | None] = "agent.session.turn.item.added"
    item: RunItem
    type: Literal["item_started"] = field(default="item_started", init=False)


@dataclass(frozen=True, kw_only=True)
class ItemCompleted:
    api_type: ClassVar[str | None] = "agent.session.turn.item.done"
    item: RunItem
    type: Literal["item_completed"] = field(default="item_completed", init=False)


@dataclass(frozen=True, kw_only=True)
class TextDelta:
    api_type: ClassVar[str | None] = "agent.session.turn.output_text.delta"
    item_id: str
    delta: str
    type: Literal["text_delta"] = field(default="text_delta", init=False)


@dataclass(frozen=True, kw_only=True)
class ReasoningSummaryDelta:
    api_type: ClassVar[str | None] = "agent.session.turn.reasoning_summary_text.delta"
    item_id: str
    delta: str
    summary_index: int
    type: Literal["reasoning_summary_delta"] = field(default="reasoning_summary_delta", init=False)


@dataclass(frozen=True, kw_only=True)
class CommandOutputDelta:
    api_type: ClassVar[str | None] = None
    item_id: str
    delta: str
    type: Literal["command_output_delta"] = field(default="command_output_delta", init=False)


@dataclass(frozen=True, kw_only=True)
class PlanDelta:
    api_type: ClassVar[str | None] = None
    item_id: str
    delta: str
    type: Literal["plan_delta"] = field(default="plan_delta", init=False)


@dataclass(frozen=True, kw_only=True)
class ResponseCompleted:
    api_type: ClassVar[str | None] = None
    response: ResponseUsage
    type: Literal["response_completed"] = field(default="response_completed", init=False)


@dataclass(frozen=True, kw_only=True)
class RunWarning:
    api_type: ClassVar[str | None] = None
    message: str
    type: Literal["warning"] = field(default="warning", init=False)


@dataclass(frozen=True, kw_only=True)
class RunRetrying:
    api_type: ClassVar[str | None] = None
    message: str
    code: str
    additional_details: str | None
    type: Literal["retrying"] = field(default="retrying", init=False)


@dataclass(frozen=True, kw_only=True)
class HookStarted:
    api_type: ClassVar[str | None] = None
    thread_id: str
    turn_id: str | None
    run: dict[str, Any]
    type: Literal["hook_started"] = field(default="hook_started", init=False)


@dataclass(frozen=True, kw_only=True)
class HookCompleted:
    api_type: ClassVar[str | None] = None
    thread_id: str
    turn_id: str | None
    run: dict[str, Any]
    type: Literal["hook_completed"] = field(default="hook_completed", init=False)


@dataclass(frozen=True, kw_only=True)
class GuardianAssessment:
    api_type: ClassVar[str | None] = None
    thread_id: str
    assessment: dict[str, Any]
    type: Literal["guardian_assessment"] = field(default="guardian_assessment", init=False)


RunEvent: TypeAlias = (
    TurnStarted
    | ItemStarted
    | ItemCompleted
    | TextDelta
    | ReasoningSummaryDelta
    | CommandOutputDelta
    | PlanDelta
    | ResponseCompleted
    | RunWarning
    | RunRetrying
    | HookStarted
    | HookCompleted
    | GuardianAssessment
    | RunResult
)


def parse_event(method: str, params: dict[str, Any]) -> RunEvent:
    match method:
        case "hook/started":
            return HookStarted(**params)
        case "hook/completed":
            return HookCompleted(**params)
        case "guardian/assessment":
            return GuardianAssessment(**params)
        case "turn/started":
            return TurnStarted(turn_id=params["turn_id"])
        case "item/started":
            return ItemStarted(item=parse_item(params["item"]))
        case "item/completed" | "tool/item":
            return ItemCompleted(item=parse_item(params["item"], params.get("success")))
        case "item/agentMessage/delta":
            return TextDelta(item_id=params["itemId"], delta=params["delta"])
        case "item/reasoning/summaryTextDelta":
            return ReasoningSummaryDelta(
                item_id=params["itemId"],
                delta=params["delta"],
                summary_index=params["summaryIndex"],
            )
        case "item/commandExecution/outputDelta":
            return CommandOutputDelta(item_id=params["itemId"], delta=params["delta"])
        case "item/plan/delta":
            return PlanDelta(item_id=params["itemId"], delta=params["delta"])
        case "response/completed":
            counts = params["token_usage"]
            return ResponseCompleted(
                response=ResponseUsage(
                    response_id=params["response_id"],
                    tokens=TokenUsage(**counts) if counts is not None else None,
                )
            )
        case "turn/warning":
            return RunWarning(message=params["message"])
        case "turn/retrying":
            code, _ = _error_info(params.get("codex_error_info"))
            return RunRetrying(
                message=params["message"],
                code=code,
                additional_details=params.get("additional_details"),
            )
        case _:
            raise EngineError(f"Unexpected engine event {method!r}")


def parse_result(
    result: dict[str, Any], *, new_items: list[RunItem], responses: list[ResponseUsage]
) -> RunResult:
    """Build the result after the caller has settled the turn and its callbacks."""
    counts = result["thread_usage"]
    return RunResult(
        turn_id=result["turn_id"],
        final_output=result.get("final_output"),
        new_items=new_items,
        usage=Usage(
            responses=responses,
            thread=TokenUsage(**counts) if counts is not None else None,
            model_context_window=result["model_context_window"],
        ),
        state=ConversationState(result["state"]),
    )


def parse_error(error: dict[str, Any]) -> RunError:
    """Decode a native failure before the caller attaches the observed turn history."""
    code, details = _error_info(error.get("data"))
    return RunError(error["message"], code=code, details=details)


class TurnStream(AsyncGenerator[RunEvent, None]):
    """Stream one turn, retaining its final result after delivery."""

    def __init__(self, events: AsyncGenerator[RunEvent, None]) -> None:
        self._events = events
        self._result: RunResult | None = None

    async def __aenter__(self) -> TurnStream:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    def _observe(self, event: RunEvent) -> RunEvent:
        if isinstance(event, RunResult):
            self._result = event
        return event

    async def asend(self, value: None, /) -> RunEvent:
        return self._observe(await self._events.asend(value))

    async def athrow(self, *args: Any) -> RunEvent:
        return self._observe(await self._events.athrow(*args))

    async def aclose(self) -> None:
        await self._events.aclose()

    async def get_final_result(self) -> RunResult:
        """Consume any remaining events and return the completed turn."""
        if self._result is None:
            async for _ in self:
                pass
        if self._result is None:
            raise EngineError("Stream ended before the result")
        return self._result
