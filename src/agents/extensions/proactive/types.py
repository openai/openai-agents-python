"""Values exchanged between the application, the assistant and its worker."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    NonNegativeInt,
    PositiveInt,
    model_validator,
)

from ...exceptions import AgentsException, _mark_error_data_redacted


class TurnRejected(AgentsException):
    """An incomplete, blocked or unapproved run cannot change assistant state."""

    def __init__(self, *args: object) -> None:
        super().__init__(*args)
        _mark_error_data_redacted(self)


class InferenceError(AgentsException):
    """The run failed. retryable indicates a transient connection or HTTP error."""

    def __init__(self, message: str, *, retryable: bool, status_code: int | None = None) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.status_code = status_code
        _mark_error_data_redacted(self)


class Conflict(AgentsException):
    """The request ID, revision or lease is no longer valid. Read current state first."""

    def __init__(self, *args: object) -> None:
        super().__init__(*args)
        _mark_error_data_redacted(self)


class Busy(Conflict):
    """Another foreground turn owns this case. Retry after it finishes."""


def invalid_input(message: str) -> ValueError:
    """Use an SDK-owned message and discard frames that hold personal context."""
    error = ValueError(message)
    _mark_error_data_redacted(error)
    return error


def utf8(value: str) -> str:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise invalid_input("Assistant text must be valid UTF-8") from None
    return value


def identifier(value: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 256 or "\x00" in value:
        raise invalid_input("An identifier must contain 1 to 256 characters and no NUL")
    return utf8(value)


def detail(value: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 2048:
        raise invalid_input("A note, condition or message must contain 1 to 2048 characters")
    return utf8(value)


Id = Annotated[str, AfterValidator(identifier)]
Detail = Annotated[str, AfterValidator(detail)]


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class Scope(_Record):
    """Authenticated application identifiers. Never obtain these from an agent."""

    tenant: Id
    user: Id
    case: Id


class Memory(_Record):
    value: Detail
    source_case: Id
    source_id: Id


class MemoryMatch(Memory):
    """An approved preference, or a case note when key is None."""

    key: Id | None


class Profile(_Record):
    revision: NonNegativeInt
    notes: dict[Id, Memory]


class CaseSummary(_Record):
    """Model output. The store assigns coverage and provenance separately."""

    attempted: tuple[Detail, ...]
    decisions: tuple[Detail, ...]
    open_commitments: tuple[Detail, ...]
    next_actions: tuple[Detail, ...]


class Summary(_Record):
    version: Literal[1] = 1
    through: PositiveInt
    source_ids: tuple[Id, ...]
    content: CaseSummary


CheckState = Literal[
    "pending",
    "cancelled",
    "superseded",
    "denied",
    "silent",
    "sending",
    "uncertain",
    "delivered",
    "suppressed",
]
DeliveryResult = Literal["delivered", "suppressed", "uncertain"]


class Check(_Record):
    id: Id
    revision: PositiveInt
    due_at: datetime
    timezone: Id
    condition: Detail
    supersede_on_reply: bool
    state: CheckState = "pending"
    interval_seconds: Annotated[int, Field(strict=True, gt=0)] | None = None

    @property
    def occurrence_id(self) -> str:
        return f"{self.id}:{self.revision}"


class MemoryEdit(_Record):
    key: Id
    value: Detail | None


class CaseNote(_Record):
    """A note approved for this case by the authenticated app."""

    text: Detail
    independent: Annotated[bool, Field(strict=True)] = False


class Changes(_Record):
    """Explicit edits for host review. A null memory value means forget."""

    memories: tuple[MemoryEdit, ...]
    checks: tuple[Check, ...]
    case_note: Detail | None = None


class Receipt(_Record):
    """The stable result of one committed foreground request."""

    request_id: Id
    sequence: PositiveInt
    output: str
    memory_keys: tuple[Id, ...]
    check_ids: tuple[Id, ...]
    case_note_saved: bool = False


class Observation(_Record):
    """A quiet finding the app approves for later use on this case."""

    source: Id
    observed_at: AwareDatetime
    text: Detail
    independent: Annotated[bool, Field(strict=True)] = False


class Decision(_Record):
    """A proposed message to the owner, or a silent outcome."""

    action: Literal["silent", "notify", "request_approval"]
    message: Detail | None

    @model_validator(mode="after")
    def _consistent_message(self) -> Decision:
        if (self.action == "silent") != (self.message is None):
            raise ValueError("Only silent decisions must have a null message")
        return self


@dataclass(frozen=True)
class CheckView:
    """An authorized snapshot for read-only evaluation. The host adds live facts."""

    scope: Scope
    check: Check
    profile: Profile
    summary: Summary | None
    recent_notes: tuple[str, ...]
    case_revision: int
    _validate: Callable[[], None] | None = field(default=None, repr=False, compare=False)


class Delivery(_Record):
    attempt_id: Id
    scope: Scope
    check: Check
    decision: Decision
    case_revision: NonNegativeInt
    profile_revision: NonNegativeInt

    @property
    def occurrence_id(self) -> str:
        return self.check.occurrence_id


@dataclass(frozen=True)
class Outcome:
    """Result of one due-work attempt. Retry means no outbound call was started."""

    occurrence_id: str
    state: Literal["silent", "denied", "stale", "retry", "delivered", "suppressed", "uncertain"]
    error_type: str | None = None
