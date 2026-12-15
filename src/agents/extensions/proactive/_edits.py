"""Tools stage local proposals. Only a verified foreground commit can apply them."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, NoReturn
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ...decorators import tool
from ...exceptions import ModelBehaviorError, _mark_error_data_redacted, _raise_data_redacted_error
from ...run_context import RunContextWrapper
from ...run_internal.turn_preparation import _CheckedInputFilter
from ...tool import FunctionTool
from ...tool_context import ToolContext
from .types import Changes, Check, Conflict, MemoryEdit, detail, identifier, invalid_input


def instant(when: datetime, zone: str, now: datetime | None) -> datetime:
    """Require an explicit offset and a wall time that exists in the named zone."""
    if when.utcoffset() is None:
        raise invalid_input("Supply an ISO timestamp with an explicit UTC offset")
    try:
        utc = when.astimezone(timezone.utc)
        local = utc if zone == "UTC" else utc.astimezone(ZoneInfo(identifier(zone)))
    except (ValueError, ZoneInfoNotFoundError):
        raise invalid_input("Supply a valid IANA time zone available on this host") from None
    except (OSError, OverflowError):
        raise invalid_input("The deadline is outside the supported timestamp range") from None
    if (
        local.replace(tzinfo=None) != when.replace(tzinfo=None)
        or local.utcoffset() != when.utcoffset()
    ):
        raise invalid_input("The supplied local time or offset does not match the time zone")
    if now is not None and utc <= now.astimezone(timezone.utc):
        raise invalid_input("A check must be scheduled in the future")
    # SQLite stores seconds as a float. Rounding at the datetime boundary can make
    # a pending check unreadable, blocking every subsequent turn on the case.
    try:
        restored = datetime.fromtimestamp(utc.timestamp(), timezone.utc)
    except (OverflowError, OSError, ValueError):
        raise invalid_input("The deadline is outside the supported timestamp range") from None
    if restored != utc:
        raise invalid_input("The timestamp cannot preserve the supplied precision")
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


@dataclass
class TurnFilter(_CheckedInputFilter):
    """Only the active foreground agent can reach the turn's proposed edits."""

    is_foreground: Callable[[object], bool]
    proposals: Proposals | None


def _current(ctx: ToolContext[Any]) -> Proposals:
    active = ctx.run_config.call_model_input_filter if ctx.run_config is not None else None
    if (
        not isinstance(active, TurnFilter)
        or not active.is_foreground(ctx.agent)
        or active.proposals is None
    ):
        raise ValueError("Assistant tools require the active foreground turn.")
    return active.proposals


class Proposals:
    def __init__(
        self,
        preferences: dict[str, str],
        keys: frozenset[str] | None,
        checks: list[Check],
        clock: Callable[[], datetime],
    ) -> None:
        self._profile = preferences.copy()
        self._keys = keys
        self._checks = {check.id: check for check in checks}
        self._edits: dict[str, MemoryEdit] = {}
        self._changed: dict[str, Check] = {}
        self._note: str | None = None
        self._clock = clock

    def changes(self) -> Changes:
        return Changes(
            memories=tuple(self._edits.values()),
            checks=tuple(self._changed.values()),
            case_note=self._note,
        )

    def _stage(self, check: Check) -> str:
        self._checks[check.id] = self._changed[check.id] = check
        return json.dumps({"proposed": check.model_dump(mode="json")})

    def _edit(self, edit: MemoryEdit) -> str:
        if self._keys is not None and edit.key not in self._keys:
            raise ValueError("This preference is unavailable for the current turn.")
        if edit.key in self._edits:
            raise ValueError("Propose only one change to each preference per turn.")
        if edit.value is None:
            del self._profile[edit.key]
        else:
            self._profile[edit.key] = edit.value
        self._edits[edit.key] = edit
        return "Proposed for review. Changes take effect only after host acceptance."

    def tools(self, *, writable: bool, allow_note_proposals: bool) -> list[FunctionTool]:
        # Agent.clone() can copy tools into another run. Never close over personal data here.
        @tool(failure_error_function=_reject_proposal)
        async def recall(ctx: ToolContext[Any], key: str) -> str:
            """Look up one personal preference, including this turn's proposed edits."""
            return json.dumps({"value": _current(ctx)._profile.get(identifier(key))})

        @tool(failure_error_function=_reject_proposal)
        async def list_checks(ctx: ToolContext[Any]) -> str:
            """List pending checks on this case with their IDs and current revisions."""
            return json.dumps(
                [
                    c.model_dump(mode="json")
                    for c in _current(ctx)._checks.values()
                    if c.state == "pending"
                ]
            )

        personal = self._keys is None or bool(self._keys)
        tools = [recall, list_checks] if personal else [list_checks]
        if not writable:
            return tools

        @tool(failure_error_function=_reject_proposal)
        async def remember(ctx: ToolContext[Any], key: str, value: str) -> str:
            """Propose one edit per key. Limit keys to 256 and values to 2048 characters."""
            return _current(ctx)._edit(MemoryEdit(key=key, value=value))

        @tool(failure_error_function=_reject_proposal)
        async def forget(ctx: ToolContext[Any], key: str) -> str:
            """Propose forgetting an existing preference. Use its exact key only once this turn."""
            return _current(ctx)._edit(MemoryEdit(key=key, value=None))

        @tool(failure_error_function=_reject_proposal)
        async def schedule_check(
            ctx: ToolContext[Any],
            when: str,
            timezone: str,
            condition: str,
            supersede_on_reply: bool,
        ) -> str:
            """Propose one check. Use an ISO timestamp with offset and an IANA zone.
            Set supersede_on_reply only for checks conditional on no further reply.
            """
            state = _current(ctx)
            check = Check(
                id=uuid4().hex,
                revision=1,
                due_at=instant(_parse(when), timezone, state._clock()),
                timezone=timezone,
                condition=condition,
                supersede_on_reply=supersede_on_reply,
            )
            return state._stage(check)

        @tool(failure_error_function=_reject_proposal)
        async def reschedule_check(
            ctx: ToolContext[Any], check_id: str, revision: int, when: str, timezone: str
        ) -> str:
            """Propose a new time with UTC offset and IANA zone for the listed revision."""
            state = _current(ctx)
            current = editable(state._checks.get(check_id), revision)
            due = instant(_parse(when), timezone, state._clock())
            return state._stage(
                current.model_copy(
                    update={
                        "revision": revision + 1,
                        "due_at": due,
                        "timezone": timezone,
                    }
                )
            )

        @tool(failure_error_function=_reject_proposal)
        async def cancel_check(ctx: ToolContext[Any], check_id: str, revision: int) -> str:
            """Propose cancellation of the listed pending revision."""
            state = _current(ctx)
            current = editable(state._checks.get(check_id), revision)
            return state._stage(
                current.model_copy(
                    update={
                        "revision": revision + 1,
                        "state": "cancelled",
                    }
                )
            )

        if personal:
            tools.extend([remember, forget])
        tools.extend([schedule_check, reschedule_check, cancel_check])
        if allow_note_proposals:

            @tool(failure_error_function=_reject_proposal)
            async def share_case_note(ctx: ToolContext[Any], note: str) -> str:
                """Propose one fact for other channels on this case. Use up to 2048 characters.
                Exclude private details and unconfirmed actions. The host must approve the note.
                """
                state = _current(ctx)
                if state._note is not None:
                    raise ValueError("Propose at most one case note per turn.")
                state._note = detail(note)
                return "Proposed for host review."

            tools.append(share_case_note)
        return tools
