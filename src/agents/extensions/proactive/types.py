"""Values exchanged between the application, the assistant and its worker."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, model_validator

from ...exceptions import _mark_error_data_redacted
from ...models._run_context import _CheckedModelError


class TurnRejected(_CheckedModelError):
    """An incomplete, blocked or unapproved run cannot change assistant state."""

    def __init__(self, *args: object) -> None:
        # Keep the rejection intact across agent tools, without retaining run data.
        super().__init__(*args)
        _mark_error_data_redacted(self)


class Conflict(RuntimeError):
    """The request ID, revision or lease is no longer valid. Read current state first."""


class Busy(Conflict):
    """Another foreground turn owns this case. Retry after it finishes."""


def identifier(value: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 256 or "\x00" in value:
        raise ValueError("An identifier must contain 1 to 256 characters and no NUL")
    return value


def _detail(value: str) -> str:
    if not value.strip() or len(value) > 2048:
        raise ValueError("A note, condition or message must contain 1 to 2048 characters")
    return value


Id = Annotated[str, AfterValidator(identifier)]
Detail = Annotated[str, AfterValidator(_detail)]


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Scope(_Record):
    """Authenticated application identifiers. Never obtain these from an agent."""

    tenant: Id
    user: Id
    case: Id


class Memory(_Record):
    value: Detail
    source_case: Id
    source_id: Id


class Profile(_Record):
    revision: int
    notes: dict[str, Memory]


class CaseSummary(_Record):
    """Model output. The store assigns coverage and provenance separately."""

    attempted: tuple[Detail, ...]
    decisions: tuple[Detail, ...]
    open_commitments: tuple[Detail, ...]
    next_actions: tuple[Detail, ...]


class Summary(_Record):
    version: Literal[1] = 1
    through: int
    source_ids: tuple[str, ...]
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
    revision: int
    due_at: datetime
    timezone: Id
    condition: Detail
    supersede_on_reply: bool
    state: CheckState = "pending"

    @property
    def occurrence_id(self) -> str:
        return f"{self.id}:{self.revision}"


class MemoryEdit(_Record):
    key: Id
    value: Detail | None


class Changes(_Record):
    """Explicit edits for host review. A null memory value means forget."""

    memories: tuple[MemoryEdit, ...]
    checks: tuple[Check, ...]


class Receipt(_Record):
    """The stable result of one committed foreground request."""

    request_id: Id
    sequence: int
    output: str
    memory_keys: tuple[str, ...]
    check_ids: tuple[str, ...]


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
    attempt_id: str
    scope: Scope
    check: Check
    decision: Decision
    case_revision: int
    profile_revision: int

    @property
    def occurrence_id(self) -> str:
        return self.check.occurrence_id


@dataclass(frozen=True)
class Outcome:
    """Result of one due-work attempt. Retry means no outbound call was started."""

    occurrence_id: str
    state: Literal["silent", "denied", "stale", "retry", "delivered", "suppressed", "uncertain"]
    error_type: str | None = None
