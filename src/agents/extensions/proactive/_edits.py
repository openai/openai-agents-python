"""Validate check times and revisions before writing local state."""

from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .types import (
    Check,
    Conflict,
    identifier,
    invalid_input,
)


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


def editable(check: Check | None, revision: int) -> Check:
    if check is None or check.state != "pending" or check.revision != revision:
        raise Conflict("Unknown, inactive or superseded check")
    return check
