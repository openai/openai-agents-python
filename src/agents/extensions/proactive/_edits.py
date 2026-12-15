"""Tools stage local proposals. Only a verified foreground commit can apply them."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any, NoReturn
from uuid import uuid4
from zoneinfo import ZoneInfo

from ...decorators import tool
from ...exceptions import ModelBehaviorError, _mark_error_data_redacted, _raise_data_redacted_error
from ...run_context import RunContextWrapper
from ...tool import FunctionTool
from .types import Changes, Check, Conflict, MemoryEdit, Profile, identifier


def instant(when: datetime, zone: str, now: datetime | None) -> datetime:
    """Require an explicit offset and a wall time that exists in the named zone."""
    if when.utcoffset() is None:
        raise ValueError("Supply an ISO timestamp with an explicit UTC offset")
    utc = when.astimezone(timezone.utc)
    local = utc if zone == "UTC" else utc.astimezone(ZoneInfo(identifier(zone)))
    if (
        local.replace(tzinfo=None) != when.replace(tzinfo=None)
        or local.utcoffset() != when.utcoffset()
    ):
        raise ValueError("The supplied local time or offset does not match the time zone")
    if now is not None and utc <= now.astimezone(timezone.utc):
        raise ValueError("A check must be scheduled in the future")
    # SQLite stores seconds as a float. Rounding at the datetime boundary can make
    # a pending check unreadable, blocking every subsequent turn on the case.
    try:
        restored = datetime.fromtimestamp(utc.timestamp(), timezone.utc)
    except (OverflowError, OSError, ValueError):
        raise ValueError("The deadline is outside the supported timestamp range") from None
    if restored != utc:
        raise ValueError("The timestamp cannot preserve the supplied precision")
    return utc


def _parse(when: str) -> datetime:
    return datetime.fromisoformat(when.removesuffix("Z") + ("+00:00" if when.endswith("Z") else ""))


def editable(check: Check | None, revision: int) -> Check:
    if check is None or check.state != "pending" or check.revision != revision:
        raise Conflict("Unknown, inactive or superseded check")
    return check


def _reject_proposal(context: RunContextWrapper[Any], error: Exception) -> NoReturn:
    safe = ModelBehaviorError("Invalid assistant tool arguments.")
    _mark_error_data_redacted(safe)
    _raise_data_redacted_error(safe)


class Proposals:
    def __init__(
        self, profile: Profile, checks: list[Check], clock: Callable[[], datetime]
    ) -> None:
        self._profile = {k: note.value for k, note in profile.notes.items()}
        self._checks = {check.id: check for check in checks}
        self._edits: dict[str, MemoryEdit] = {}
        self._changed: dict[str, Check] = {}
        self._clock = clock

    def changes(self) -> Changes:
        return Changes(memories=tuple(self._edits.values()), checks=tuple(self._changed.values()))

    def _stage(self, check: Check) -> str:
        self._checks[check.id] = self._changed[check.id] = check
        return json.dumps({"proposed": check.model_dump(mode="json")})

    def tools(self, *, writable: bool) -> list[FunctionTool]:
        # Each closure is confined to one run. Nothing here accepts owner or case arguments.
        @tool(failure_error_function=_reject_proposal)
        async def recall(key: str) -> str:
            """Look up one personal preference, including this turn's proposed edits."""
            return json.dumps({"value": self._profile.get(identifier(key))})

        @tool(failure_error_function=_reject_proposal)
        async def list_checks() -> str:
            """List pending checks on this case with their IDs and current revisions."""
            return json.dumps(
                [c.model_dump(mode="json") for c in self._checks.values() if c.state == "pending"]
            )

        if not writable:
            return [recall, list_checks]

        @tool(failure_error_function=_reject_proposal)
        async def remember(key: str, value: str) -> str:
            """Propose saving or correcting a personal preference at the user's request."""
            self._edits[key] = MemoryEdit(key=key, value=value)
            self._profile[key] = value
            return "Proposed for review. Changes take effect only after host acceptance."

        @tool(failure_error_function=_reject_proposal)
        async def forget(key: str) -> str:
            """Propose forgetting a personal preference at the user's request."""
            self._edits[key] = MemoryEdit(key=key, value=None)
            self._profile.pop(key, None)
            return "Proposed for review. Changes take effect only after host acceptance."

        @tool(failure_error_function=_reject_proposal)
        async def schedule_check(
            when: str, timezone: str, condition: str, supersede_on_reply: bool
        ) -> str:
            """Propose one check. Use an ISO timestamp with offset and an IANA zone.
            Set supersede_on_reply only for checks conditional on no further reply.
            """
            check = Check(
                id=uuid4().hex,
                revision=1,
                due_at=instant(_parse(when), timezone, self._clock()),
                timezone=timezone,
                condition=condition,
                supersede_on_reply=supersede_on_reply,
            )
            return self._stage(check)

        @tool(failure_error_function=_reject_proposal)
        async def reschedule_check(check_id: str, revision: int, when: str, timezone: str) -> str:
            """Propose a new time with UTC offset and IANA zone for the listed revision."""
            current = editable(self._checks.get(check_id), revision)
            due = instant(_parse(when), timezone, self._clock())
            return self._stage(
                current.model_copy(
                    update={
                        "revision": revision + 1,
                        "due_at": due,
                        "timezone": timezone,
                    }
                )
            )

        @tool(failure_error_function=_reject_proposal)
        async def cancel_check(check_id: str, revision: int) -> str:
            """Propose cancellation of the listed pending revision."""
            current = editable(self._checks.get(check_id), revision)
            return self._stage(
                current.model_copy(
                    update={
                        "revision": revision + 1,
                        "state": "cancelled",
                    }
                )
            )

        return [
            recall,
            list_checks,
            remember,
            forget,
            schedule_check,
            reschedule_check,
            cancel_check,
        ]
