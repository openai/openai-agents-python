from collections.abc import AsyncGenerator, Sequence
from contextlib import aclosing
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, ClassVar, Literal, TypeAlias, TypeVar

from typing_extensions import deprecated as _deprecated

from openai_agents.codex.errors import EngineError, _error_info, _retryable
from openai_agents.codex.items import RunItem, _parse_item
from openai_agents.codex.result import RunResult
from openai_agents.codex.usage import ResponseUsage, TokenUsage

if TYPE_CHECKING:
    from openai_agents.codex.extensions.skills import SkillInput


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


@_deprecated("Use TextDelta for streamed plan text.", category=None)
@dataclass(frozen=True, kw_only=True)
class PlanDelta:
    """Deprecated. Plans written as assistant text stream as `TextDelta` events."""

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
    details: dict[str, Any] = field(default_factory=dict, repr=False, hash=False)
    type: Literal["retrying"] = field(default="retrying", init=False)

    @property
    def http_status_code(self) -> int | None:
        """The structured HTTP status supplied by Codex, when available."""
        status = self.details.get("http_status_code")
        return status if type(status) is int else None

    @property
    def retryable(self) -> bool | None:
        """Get retryability advice from the retry event's code and HTTP status.

        True indicates a recognized transient failure. False indicates a recognized
        client or request failure. None indicates insufficient or conflicting evidence,
        including when a retry is already underway. This advice leaves automatic
        retries unchanged. The application owns decisions about safe replay.
        """
        return _retryable(self.code, self.http_status_code)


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


def _parse_event(method: str, params: dict[str, Any]) -> RunEvent:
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
            return ItemStarted(item=_parse_item(params["item"]))
        case "item/completed" | "tool/item":
            return ItemCompleted(item=_parse_item(params["item"], params.get("success")))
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
            code, details = _error_info(params.get("codex_error_info"))
            return RunRetrying(
                message=params["message"],
                code=code,
                additional_details=params.get("additional_details"),
                details=details,
            )
        case _:
            raise EngineError(f"Unexpected engine event {method!r}")


_Input = TypeVar("_Input", bound="str | SkillInput | Sequence[str | SkillInput]")


def _turn_input(input: _Input | None, text: str | None) -> _Input | str:
    if input is not None and text is not None:
        raise TypeError("Pass either input or text")
    if input is not None:
        return input
    if text is None:
        raise TypeError("Missing turn input")
    return text


async def _drain(stream: AsyncGenerator[RunEvent, None]) -> RunResult:
    async with aclosing(stream):
        async for event in stream:
            if isinstance(event, RunResult):
                return event
    raise EngineError("Stream ended before the result")
