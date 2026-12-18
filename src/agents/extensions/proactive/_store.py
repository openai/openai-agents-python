"""One local SQLite authority. Transactions never include model or host calls."""

from __future__ import annotations

import hashlib
import json
import math
import os
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from typing import TypeVar, cast
from uuid import uuid4

from pydantic import BaseModel, ValidationError

from ...exceptions import _mark_error_data_redacted
from ...items import TResponseInputItem
from ...memory import SQLiteSession
from ._edits import editable, instant
from .types import (
    Busy,
    CaseNote,
    Changes,
    Check,
    CheckView,
    Conflict,
    Delivery,
    DeliveryResult,
    Memory,
    MemoryEdit,
    MemoryMatch,
    Observation,
    Profile,
    Receipt,
    Scope,
    Summary,
    TurnRejected,
    detail,
    identifier,
    invalid_input,
)

_PERSON = "tenant=? AND user=?"
_CASE = _PERSON + " AND case_id=?"
# An independent note may outlive the turn that recorded it.
_CURRENT_NOTES = f"""turns WHERE {_CASE} AND note IS NOT NULL
                     AND coalesce(note_generation,generation)=?"""
_HELD = "state IN ('sending','uncertain')"
T = TypeVar("T", bound=BaseModel)
NOTE_BATCH = 32
_APP_ID = 0x4150524F
_SCHEMA = (
    """CREATE TABLE people (
        tenant TEXT, user TEXT, profile TEXT NOT NULL, generation INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (tenant, user))""",
    """CREATE TABLE cases (
        tenant TEXT, user TEXT, case_id TEXT, seq INTEGER NOT NULL DEFAULT 0, summary TEXT,
        lease TEXT, owner TEXT, expires REAL NOT NULL DEFAULT 0,
        PRIMARY KEY (tenant, user, case_id))""",
    """CREATE TABLE turns (
        tenant TEXT, user TEXT, case_id TEXT, seq INTEGER, channel TEXT, request_id TEXT,
        fingerprint TEXT, prompt TEXT, receipt TEXT, note TEXT,
        generation INTEGER, reusable INTEGER,
        PRIMARY KEY (tenant, user, case_id, request_id), UNIQUE (tenant, user, case_id, seq))""",
    """CREATE INDEX history ON turns (tenant, user, case_id, channel, seq)""",
    """CREATE INDEX generations ON turns
        (tenant, user, generation, case_id, channel, reusable, seq)""",
    """CREATE INDEX eligible_notes ON turns
        (tenant, user, case_id, generation, seq) WHERE note IS NOT NULL""",
    """CREATE TABLE checks (
        id TEXT PRIMARY KEY, tenant TEXT, user TEXT, case_id TEXT, revision INTEGER,
        due REAL, zone TEXT, condition TEXT, supersede INTEGER, state TEXT,
        retry_after REAL DEFAULT 0, original TEXT, delivery TEXT, hold_until REAL DEFAULT 0,
        attempt TEXT)""",
    # Match the worker's ordering and retain a state lookup for held deliveries.
    f"""CREATE INDEX due ON checks (state, max(due,retry_after), retry_after, id)
        WHERE state='pending' OR {_HELD}""",
    """CREATE INDEX owned ON checks (tenant, user, case_id, state)""",
    """CREATE INDEX reservations ON checks (tenant, user) WHERE delivery IS NOT NULL""",
)

_SCHEMA_V2 = (
    "ALTER TABLE checks ADD COLUMN interval_seconds INTEGER",
    """CREATE TABLE observations (
        tenant TEXT, user TEXT, case_id TEXT, occurrence_id TEXT, check_id TEXT NOT NULL,
        revision INTEGER NOT NULL, generation INTEGER NOT NULL, observation TEXT NOT NULL,
        PRIMARY KEY (tenant, user, case_id, occurrence_id))""",
    "CREATE INDEX observation_generations ON observations (tenant, user, generation)",
    "CREATE UNIQUE INDEX observed_checks ON observations (check_id, revision)",
)


def digest(*parts: str | None) -> str:
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


def key(scope: Scope) -> tuple[str, str, str]:
    return scope.tenant, scope.user, scope.case


@dataclass(frozen=True)
class Snapshot:
    profile: Profile
    generation: int
    seq: int
    summary: Summary | None
    events: tuple[tuple[int, str], ...]

    @property
    def recent_notes(self) -> tuple[str, ...]:
        return tuple(note for _, note in self.events)


@dataclass(frozen=True)
class Turn:
    scope: Scope
    token: str
    snapshot: Snapshot
    history: list[TResponseInputItem]
    pending: list[Check]
    observation: Observation | None
    memory_grant: str | None


@dataclass(frozen=True)
class Ticket:
    scope: Scope
    check: Check
    token: str
    seq: int
    profile_revision: int
    generation: int
    summary: str | None


def _stored_text(data: bytes) -> str:
    # SQLite's default decoder can include the contents of a damaged column in the error.
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise sqlite3.DatabaseError("Invalid stored text.") from None


def _stored_row(cursor: sqlite3.Cursor, values: tuple[object, ...]) -> sqlite3.Row:
    """Check SQLite storage classes before using raw columns in prompts or decisions."""
    row = sqlite3.Row(cursor, values)
    for name, value in zip(row.keys(), values, strict=True):
        # SQLite accepts BLOBs even in TEXT columns and skips text_factory for them.
        if isinstance(value, bytes):
            raise sqlite3.DatabaseError("Unexpected binary value in the assistant database.")
        if name == "prompt" and (not isinstance(value, str) or not value.strip()):
            raise sqlite3.DatabaseError("Invalid stored prompt.")
        try:
            if name == "request_id":
                identifier(row[name])
            elif name == "note" and value is not None:
                detail(row[name])
        except ValueError:
            raise sqlite3.DatabaseError("Invalid stored turn text.") from None
        if (
            name in ("seq", "generation", "context_generation", "revision")
            or (name in ("summary_generation", "note_generation") and value is not None)
        ) and (not isinstance(value, int) or value < 0):
            raise sqlite3.DatabaseError("Invalid stored revision.")
        if name in ("expires", "due", "retry_after", "hold_until") and (
            not isinstance(value, (float, int)) or not math.isfinite(value)
        ):
            raise sqlite3.DatabaseError("Invalid stored time.")
        if name in ("supersede", "independent") and value not in (0, 1):
            raise sqlite3.DatabaseError("Invalid stored flag.")
    return row


def _scope(row: sqlite3.Row) -> Scope:
    try:
        return Scope(tenant=row["tenant"], user=row["user"], case=row["case_id"])
    except ValidationError:
        raise sqlite3.DatabaseError("Invalid stored scope.") from None


def _check(row: sqlite3.Row) -> Check:
    if row["state"] == "pending" and (
        row["delivery"] is not None or row["attempt"] is not None or row["hold_until"] != 0
    ):
        raise sqlite3.DatabaseError("Pending check has a delivery reservation.")
    try:
        return Check(
            id=row["id"],
            revision=row["revision"],
            due_at=datetime.fromtimestamp(row["due"], timezone.utc),
            timezone=row["zone"],
            condition=row["condition"],
            supersede_on_reply=row["supersede"],
            state=row["state"],
            interval_seconds=row["interval_seconds"],
        )
    except (TypeError, ValueError, OverflowError, OSError):
        raise sqlite3.DatabaseError("Invalid stored check.") from None


def _decode(record: type[T], data: str) -> T:
    try:
        return record.model_validate_json(data, strict=True)
    except ValidationError:
        # The parser can retain the complete stored record in errors().
        raise sqlite3.DatabaseError(f"Invalid stored {record.__name__} record.") from None


def _receipt(row: sqlite3.Row) -> Receipt:
    receipt = _decode(Receipt, row["receipt"])
    if (
        receipt.request_id != row["request_id"]
        or receipt.sequence != row["seq"]
        or not receipt.output.strip()
    ):
        raise sqlite3.DatabaseError("Invalid stored receipt for this turn.")
    return receipt


def _check_delivery_profile(reservation: Delivery | Ticket, profile_revision: int) -> None:
    if reservation.profile_revision > profile_revision:
        raise sqlite3.DatabaseError("Stored delivery is newer than the profile.")


def _held_delivery(row: sqlite3.Row, profile_revision: int) -> Delivery:
    delivery = _decode(Delivery, row["delivery"])
    _check_delivery_profile(delivery, profile_revision)
    # The reservation captures the pending check before changing its state.
    if (
        delivery.scope != _scope(row)
        or delivery.attempt_id != row["attempt"]
        or delivery.check != _check(row).model_copy(update={"state": "pending"})
        or delivery.decision.action == "silent"
        or delivery.case_revision > row["seq"]
    ):
        raise sqlite3.DatabaseError("Invalid stored delivery for this check.")
    return delivery


def _require_empty(db: sqlite3.Connection, scope: Scope, *, person: bool) -> None:
    # A missing owner in a partial restore must not reset the history generation
    # or case sequence. All three lookups use the existing scope indexes.
    where, args = (_PERSON, key(scope)[:2]) if person else (_CASE, key(scope))
    tables: tuple[str, ...] = ("turns", "checks", "observations")
    if person:
        tables += ("cases",)
    for table in tables:
        if db.execute(f"SELECT 1 FROM {table} WHERE {where} LIMIT 1", args).fetchone():
            raise sqlite3.DatabaseError("Missing profile or case for stored assistant data.")


def _check_sequence(db: sqlite3.Connection, scope: Scope, seq: int) -> None:
    # Earlier turns may be absent. Use both ends of the case's sequence
    # index to reject out-of-range turns without scanning the transcript.
    for order in ("ASC", "DESC"):
        row = db.execute(
            f"SELECT seq FROM turns WHERE {_CASE} ORDER BY seq {order} LIMIT 1", key(scope)
        ).fetchone()
        if row is None:
            return
        if not 1 <= row["seq"] <= seq:
            raise sqlite3.DatabaseError("Stored turn is outside the case sequence.")


def _read_profile(db: sqlite3.Connection, scope: Scope) -> tuple[Profile, int]:
    row = db.execute(
        f"SELECT profile, generation FROM people WHERE {_PERSON}", key(scope)[:2]
    ).fetchone()
    if row is None:
        _require_empty(db, scope, person=True)
        return Profile(revision=0, notes={}), 0
    profile, generation = _decode(Profile, row["profile"]), row["generation"]
    # A correction requires at least one prior edit, even when the profile is now empty.
    if (generation and profile.revision < 2) or (
        not generation and bool(profile.revision) != bool(profile.notes)
    ):
        raise sqlite3.DatabaseError("Inconsistent stored memory profile.")
    return profile, generation


def _profile(db: sqlite3.Connection, scope: Scope) -> tuple[Profile, int]:
    # A newer turn or reservation in any case proves that this profile rolled back.
    # Check when loading the snapshot. Dispatch checks only need the live revision.
    profile, generation = _read_profile(db, scope)
    if db.execute(
        f"SELECT 1 FROM cases WHERE {_PERSON} AND profile_generation>? LIMIT 1",
        (*key(scope)[:2], generation),
    ).fetchone():
        raise sqlite3.DatabaseError("Stored case is newer than the memory generation.")
    for table, what in (("turns", "turn"), ("observations", "observation")):
        if db.execute(
            f"""SELECT 1 FROM {table} LEFT JOIN cases USING (tenant,user,case_id)
                WHERE {_PERSON} AND generation>?
                  AND generation>coalesce(context_generation,0) LIMIT 1""",
            (*key(scope)[:2], generation),
        ).fetchone():
            raise sqlite3.DatabaseError(f"Stored {what} is newer than the memory generation.")
    # An active send can be the only record of an edit made outside a turn.
    for row in db.execute(
        f"SELECT delivery FROM checks WHERE {_PERSON} AND delivery IS NOT NULL", key(scope)[:2]
    ):
        _check_delivery_profile(_decode(Delivery, row["delivery"]), profile.revision)
    return profile, generation


def _case(db: sqlite3.Connection, scope: Scope) -> sqlite3.Row:
    person = db.execute(
        "INSERT OR IGNORE INTO people (tenant,user,profile) VALUES (?,?,?)",
        (*key(scope)[:2], Profile(revision=0, notes={}).model_dump_json()),
    )
    if person.rowcount:
        _require_empty(db, scope, person=True)
    case = db.execute(
        "INSERT OR IGNORE INTO cases (tenant,user,case_id) VALUES (?,?,?)", key(scope)
    )
    if case.rowcount and not person.rowcount:
        _require_empty(db, scope, person=False)
    row: sqlite3.Row = db.execute(f"SELECT * FROM cases WHERE {_CASE}", key(scope)).fetchone()
    return row


def _generation(floor: int, row: sqlite3.Row) -> int:
    return max(floor, cast(int, row["context_generation"]))


def _summary(
    db: sqlite3.Connection, scope: Scope, row: sqlite3.Row, generation: int
) -> Summary | None:
    if row["summary"] is None:
        return None
    if row["summary_generation"] is None or row["summary_generation"] > generation:
        raise sqlite3.DatabaseError("Invalid stored summary generation.")
    if row["summary_generation"] < generation:
        return None
    summary = _decode(Summary, row["summary"])
    if summary.through > row["seq"]:
        raise sqlite3.DatabaseError("Stored summary exceeds the case sequence.")
    source = db.execute(
        f"SELECT 1 FROM {_CURRENT_NOTES} AND seq=?", (*key(scope), generation, summary.through)
    ).fetchone()
    if source is None:
        raise sqlite3.DatabaseError("Stored summary has no current source note.")
    return summary


def _with_sources(
    db: sqlite3.Connection, scope: Scope, summary: Summary | None, generation: int
) -> Summary | None:
    if summary is None:
        return None
    # The accepted notes already record provenance. Rebuild it only for public reads.
    rows = db.execute(
        f"SELECT request_id FROM {_CURRENT_NOTES} AND seq<=? ORDER BY seq",
        (*key(scope), generation, summary.through),
    )
    return summary.model_copy(update={"source_ids": tuple(row[0] for row in rows)})


def _observation(
    db: sqlite3.Connection, scope: Scope, occurrence_id: str, generation: int
) -> Observation | None:
    row = db.execute(
        """SELECT o.*, c.revision AS current_revision, c.state, c.interval_seconds
           FROM observations o LEFT JOIN checks c
             ON c.tenant=o.tenant AND c.user=o.user AND c.case_id=o.case_id AND c.id=o.check_id
           WHERE o.tenant=? AND o.user=? AND o.case_id=? AND occurrence_id=? AND generation=?""",
        (*key(scope), occurrence_id, generation),
    ).fetchone()
    if row is None:
        return None
    # A recurring check can have advanced since the worker saved this reading.
    current = row["current_revision"]
    if (
        f"{row['check_id']}:{row['revision']}" != occurrence_id
        or not isinstance(current, int)
        or current < row["revision"]
        or (current == row["revision"] and row["state"] != "silent")
        or (current > row["revision"] and row["interval_seconds"] is None)
    ):
        raise sqlite3.DatabaseError("Observation does not match a completed check.")
    reading = _decode(Observation, row["observation"])
    return reading.model_copy(update={"independent": bool(row["independent"])})


def _snapshot(
    db: sqlite3.Connection,
    scope: Scope,
    *,
    for_summary: bool = False,
    memory_keys: frozenset[str] | None = None,
) -> Snapshot:
    profile, floor = _profile(db, scope)
    # Keep excluded values out of the turn, including callback and exception frames.
    allowed = frozenset() if for_summary else memory_keys
    if allowed is not None:
        notes = {k: v for k, v in profile.notes.items() if k in allowed}
        profile = Profile(revision=profile.revision, notes=notes)
    row = db.execute(f"SELECT * FROM cases WHERE {_CASE}", key(scope)).fetchone()
    if row is None:
        _require_empty(db, scope, person=False)
        return Snapshot(profile, floor, 0, None, ())
    generation = _generation(floor, row)
    _check_sequence(db, scope, row["seq"])
    summary = _summary(db, scope, row, generation)
    # Summaries advance from the oldest uncovered note. A turn needs the most recent notes.
    order = "ASC" if for_summary else "DESC"
    rows = db.execute(
        f"SELECT seq,note FROM {_CURRENT_NOTES} AND seq>? ORDER BY seq {order} LIMIT ?",
        (*key(scope), generation, summary.through if summary else 0, NOTE_BATCH),
    )
    events = tuple((r[0], r[1]) for r in rows)
    if for_summary and not events:
        summary = _with_sources(db, scope, summary, generation)
    return Snapshot(
        profile, generation, row["seq"], summary, events if for_summary else events[::-1]
    )


def _history(
    db: sqlite3.Connection,
    scope: Scope,
    channel: str,
    generation: int | None = None,
    memory_grant: str | None = None,
) -> list[TResponseInputItem]:
    sql = f"SELECT prompt, request_id, seq, receipt FROM turns WHERE {_CASE} AND channel=?"
    args: tuple[str | int, ...] = (*key(scope), channel)
    if generation is not None:
        # A restricted turn cannot recover a preference from a more privileged reply.
        # NULL covers unrestricted and older turns whose grant we cannot establish.
        if memory_grant is not None:
            sql += " AND memory_grant=?"
            args += (memory_grant,)
        sql += " AND generation=? AND reusable=1 ORDER BY seq DESC LIMIT 20"
        args += (generation,)
    else:
        sql += " ORDER BY seq DESC"
    items: list[TResponseInputItem] = []
    for row in reversed(db.execute(sql, args).fetchall()):
        items.append({"role": "user", "content": row["prompt"]})
        items.append({"role": "assistant", "content": _receipt(row).output})
    return items


def _checks(db: sqlite3.Connection, scope: Scope, pending: bool = False) -> list[Check]:
    sql = f"SELECT * FROM checks WHERE {_CASE}"
    if pending:
        sql += " AND state='pending'"
    return [_check(row) for row in db.execute(sql + " ORDER BY due,id", key(scope))]


def _check_pending_observations(db: sqlite3.Connection, where: str, args: tuple[str, ...]) -> None:
    # Only a recurring check can run after a quiet reading, and only at a later revision.
    if db.execute(
        f"""SELECT 1 FROM checks WHERE {where} AND EXISTS (
                SELECT 1 FROM observations WHERE check_id=checks.id
                AND revision>=CASE WHEN checks.interval_seconds IS NULL THEN 0
                                   ELSE checks.revision END
            ) LIMIT 1""",
        args,
    ).fetchone():
        raise sqlite3.DatabaseError("Stored check conflicts with a quiet observation.")


def _put(db: sqlite3.Connection, scope: Scope, check: Check, original: str | None = None) -> None:
    if check.revision > 1:
        # Compare the reading with the stored revision before an edit advances it.
        _check_pending_observations(db, "id=?", (check.id,))
    if check.interval_seconds is not None and check.state == "pending":
        if _next_slot(check, check.due_at) is None:
            raise invalid_input("The next check falls outside the supported time range")
    db.execute(
        """INSERT INTO checks (id,tenant,user,case_id,revision,due,zone,condition,
                               supersede,state,original,interval_seconds)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(id) DO UPDATE SET revision=excluded.revision, due=excluded.due,
             zone=excluded.zone, state=excluded.state, retry_after=0
           WHERE checks.tenant=excluded.tenant AND checks.user=excluded.user
             AND checks.case_id=excluded.case_id AND checks.state IN ('pending', 'superseded')
             AND checks.revision<excluded.revision""",
        (
            check.id,
            *key(scope),
            check.revision,
            check.due_at.timestamp(),
            check.timezone,
            check.condition,
            check.supersede_on_reply,
            check.state,
            original,
            check.interval_seconds,
        ),
    )
    if db.execute("SELECT changes()").fetchone()[0] != 1:
        raise Conflict("Check no longer editable")


def _next_slot(check: Check, now: datetime) -> tuple[datetime, int] | None:
    """Advance on the original UTC grid, skipping slots missed while the worker was away."""
    if check.interval_seconds is None:
        return None
    try:
        step = timedelta(seconds=check.interval_seconds)
        slots = max(1, (now - check.due_at) // step + 1)
        return instant(check.due_at + slots * step, "UTC", None), check.revision + slots
    except (OverflowError, ValueError):
        # A confirmed send must remain settled even at the last representable instant.
        return None


def _advance(db: sqlite3.Connection, check: Check, case_revision: int, now: datetime) -> None:
    following = _next_slot(check, now)
    if following is None:
        return
    due, revision = following
    # A reply can supersede the series during delivery or while a receipt is missing.
    # Keep that receipt and never disturb a foreground turn's lease.
    db.execute(
        """UPDATE checks SET state='pending', due=?, revision=?, retry_after=0
           WHERE id=? AND revision=? AND (supersede=0 OR EXISTS (
              SELECT 1 FROM cases WHERE tenant=checks.tenant AND user=checks.user
              AND case_id=checks.case_id AND seq=?))""",
        (due.timestamp(), revision, check.id, check.revision, case_revision),
    )


def _replaces_memory(profile: Profile, edits: tuple[MemoryEdit, ...]) -> bool:
    return any(
        edit.key in profile.notes and profile.notes[edit.key].value != edit.value for edit in edits
    )


def _invalidate_sources(
    db: sqlite3.Connection, scope: Scope, generation: int, *, person: bool
) -> None:
    where, args = (_PERSON, key(scope)[:2]) if person else (_CASE, key(scope))
    # Clearing readings must not reopen a completed occurrence.
    _check_pending_observations(db, f"{where} AND (state='pending' OR {_HELD})", args)
    # Drop stale and derived records before advancing the surviving independent sources.
    old_generation = """(SELECT max(p.generation,c.context_generation) FROM cases c
                          JOIN people p USING (tenant,user)
                          WHERE c.tenant=source.tenant AND c.user=source.user
                            AND c.case_id=source.case_id)"""
    db.execute(
        f"""UPDATE turns AS source SET note=NULL,note_generation=NULL
            WHERE {where} AND note IS NOT NULL AND note_generation IS NOT {old_generation}""",
        args,
    )
    db.execute(
        f"UPDATE turns SET note_generation=? WHERE {where} AND note IS NOT NULL",
        (generation, *args),
    )
    db.execute(
        f"""DELETE FROM observations AS source WHERE {where}
            AND (generation IS NOT {old_generation} OR independent=0)""",
        args,
    )
    db.execute(f"UPDATE observations SET generation=? WHERE {where}", (generation, *args))
    db.execute(f"UPDATE cases SET summary=NULL,summary_generation=NULL WHERE {where}", args)


def _apply_memory(
    db: sqlite3.Connection,
    scope: Scope,
    edits: tuple[MemoryEdit, ...],
    source: str,
    profile: Profile,
) -> tuple[Profile, bool]:
    notes = profile.notes.copy()
    reset = _replaces_memory(profile, edits)
    for edit in edits:
        if edit.value is None:
            notes.pop(edit.key, None)
        else:
            notes[edit.key] = Memory(value=edit.value, source_id=source, source_case=scope.case)
    if notes == profile.notes:
        return profile, False
    updated = Profile(revision=profile.revision + 1, notes=notes)
    person = key(scope)[:2]
    if reset:
        floor = _read_profile(db, scope)[1]
        latest_case = db.execute(
            f"SELECT max(context_generation) FROM cases WHERE {_PERSON}", person
        ).fetchone()[0]
        generation = max(floor, latest_case) + 1
        _invalidate_sources(db, scope, generation, person=True)
        # A case withdrawal can outrun the profile floor. Keep evidence of the
        # correction separately so an older restored profile cannot pass that case's fence.
        db.execute(f"UPDATE cases SET profile_generation=? WHERE {_PERSON}", (generation, *person))
        db.execute(f"UPDATE people SET generation=? WHERE {_PERSON}", (generation, *person))
    db.execute(f"UPDATE people SET profile=? WHERE {_PERSON}", (updated.model_dump_json(), *person))
    return updated, reset


class Store:
    def __init__(
        self, path: str | Path, clock: Callable[[], datetime], lease_seconds: float
    ) -> None:
        if not str(path) or str(path) == ":memory:":
            raise ValueError("Use a dedicated persistent SQLite file")
        self.path = Path(path).absolute()
        self.clock = clock
        self.lease_seconds = lease_seconds
        try:
            os.close(os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600))
        except FileExistsError:
            # Keep the host's permissions on reopen. The transaction below checks the schema.
            pass
        with self._transaction(write=True) as db:
            app_id = db.execute("PRAGMA application_id").fetchone()[0]
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if (
                app_id == 0
                and version == 0
                and not db.execute("SELECT 1 FROM sqlite_master").fetchone()
            ):
                for ddl in _SCHEMA:
                    db.execute(ddl)
                db.execute(f"PRAGMA application_id={_APP_ID}")
                version = 1
            elif app_id != _APP_ID or version not in (1, 2, 3):
                raise ValueError("Use an empty file or a supported proactive assistant database")
            if version == 1:
                for ddl in _SCHEMA_V2:
                    db.execute(ddl)
            if version < 3:
                db.execute("ALTER TABLE turns ADD COLUMN memory_grant TEXT")
                db.execute("ALTER TABLE turns ADD COLUMN note_generation INTEGER")
                db.execute(
                    "ALTER TABLE observations ADD COLUMN independent INTEGER NOT NULL DEFAULT 0"
                )
                db.execute(
                    "ALTER TABLE cases ADD COLUMN context_generation INTEGER NOT NULL DEFAULT 0"
                )
                db.execute("ALTER TABLE cases ADD COLUMN summary_generation INTEGER")
                db.execute(
                    "ALTER TABLE cases ADD COLUMN profile_generation INTEGER NOT NULL DEFAULT 0"
                )
                db.execute(
                    """UPDATE cases SET profile_generation=coalesce((
                           SELECT generation FROM people
                           WHERE tenant=cases.tenant AND user=cases.user
                       ),0)"""
                )
                db.execute(
                    """UPDATE cases SET summary_generation=profile_generation
                       WHERE summary IS NOT NULL"""
                )
                db.execute("PRAGMA user_version=3")
        with closing(sqlite3.connect(self.path)) as db:
            SQLiteSession._configure_connection(db)

    @contextmanager
    def _transaction(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        try:
            with closing(sqlite3.connect(self.path, isolation_level=None)) as db, db:
                db.row_factory = _stored_row
                db.text_factory = _stored_text
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield db
        except sqlite3.Error as error:
            # Keep SQLite's error code, but drop frames holding the full profile or receipt.
            _mark_error_data_redacted(error)
            raise

    def _now(self) -> float:
        return self.clock().timestamp()

    def _check_deadlines(self, checks: tuple[Check, ...]) -> None:
        # Use one clock reading after all writes, so a later edit cannot
        # commit an earlier proposal that expired during the transaction.
        earliest = min((c.due_at for c in checks if c.state == "pending"), default=None)
        if earliest is not None and earliest <= self.clock():
            raise invalid_input("A check must be scheduled in the future")

    def _lease(self, db: sqlite3.Connection, scope: Scope, owner: str) -> str:
        token = uuid4().hex
        db.execute(
            f"UPDATE cases SET lease=?,owner=?,expires=? WHERE {_CASE}",
            (token, owner, self._now() + self.lease_seconds, *key(scope)),
        )
        return token

    def release(self, scope: Scope, token: str) -> None:
        with self._transaction(write=True) as db:
            db.execute(
                f"UPDATE cases SET lease=NULL,owner=NULL,expires=0 WHERE {_CASE} AND lease=?",
                (*key(scope), token),
            )

    def _allow_turn(self, row: sqlite3.Row) -> None:
        if row["owner"] not in (None, "turn", "check") or (row["owner"] is None) != (
            row["lease"] is None
        ):
            raise sqlite3.DatabaseError("Invalid stored lease owner.")
        if row["owner"] == "turn" and row["expires"] > self._now():
            raise Busy("Another turn is active on this case")

    def _allow_check_edit(self, db: sqlite3.Connection, scope: Scope, row: sqlite3.Row) -> None:
        self._allow_turn(row)
        if row["owner"] == "turn":
            # A backward clock adjustment must not restore the expired turn's old check list.
            db.execute(
                f"UPDATE cases SET lease=NULL,owner=NULL,expires=0 WHERE {_CASE}", key(scope)
            )

    def begin(
        self,
        scope: Scope,
        channel: str,
        request_id: str,
        fingerprint: str,
        memory_keys: frozenset[str] | None,
        observation_id: str | None,
    ) -> Turn | Receipt:
        with self._transaction(write=True) as db:
            row = _case(db, scope)
            prior = db.execute(
                f"""SELECT fingerprint,request_id,seq,receipt,generation,note IS NOT NULL AS saved
                    FROM turns WHERE {_CASE} AND request_id=?""",
                (*key(scope), request_id),
            ).fetchone()
            if prior:
                _check_sequence(db, scope, row["seq"])
                generation = _generation(_profile(db, scope)[1], row)
                if prior["fingerprint"] != fingerprint or prior["generation"] != generation:
                    raise Conflict(
                        "Request ID reused with different data or an older memory generation"
                    )
                receipt = _receipt(prior)
                if "case_note_saved" not in receipt.model_fields_set and prior["saved"]:
                    # Legacy receipts omitted the flag even when the turn saved a note.
                    return receipt.model_copy(update={"case_note_saved": True})
                return receipt
            self._allow_turn(row)
            # A reply has priority over read-only background evaluation.
            token = self._lease(db, scope, "turn")
            snapshot = _snapshot(db, scope, memory_keys=memory_keys)
            observation = None
            if observation_id is not None:
                observation = _observation(db, scope, observation_id, snapshot.generation)
                if observation is None:
                    raise Conflict("No current observation for this occurrence")
            grant = None if memory_keys is None else digest(*sorted(memory_keys))
            return Turn(
                scope,
                token,
                snapshot,
                _history(db, scope, channel, snapshot.generation, grant),
                _checks(db, scope, pending=True),
                observation,
                grant,
            )

    def _require_turn(self, db: sqlite3.Connection, turn: Turn) -> Profile:
        summary = turn.snapshot.summary
        # Only a confirmed recurring send can add a pending check during this lease.
        row = db.execute(
            f"""SELECT context_generation FROM cases WHERE {_CASE}
                AND lease=? AND expires>? AND seq=?
                AND (CASE WHEN summary_generation=? THEN summary END) IS ?
                AND (SELECT count(*) FROM checks WHERE {_CASE} AND state='pending')=?""",
            (
                *key(turn.scope),
                turn.token,
                self._now(),
                turn.snapshot.seq,
                turn.snapshot.generation,
                summary.model_dump_json() if summary else None,
                *key(turn.scope),
                len(turn.pending),
            ),
        ).fetchone()
        profile, floor = _read_profile(db, turn.scope)
        if (
            row is None
            or profile.revision != turn.snapshot.profile.revision
            or _generation(floor, row) != turn.snapshot.generation
        ):
            raise Conflict("Turn lease expired or case context changed")
        return profile

    def require_turn(self, turn: Turn) -> None:
        with self._transaction() as db:
            self._require_turn(db, turn)

    def review_changes(self, turn: Turn, changes: Changes, note: CaseNote | None) -> None:
        with self._transaction() as db:
            profile = self._require_turn(db, turn)
            if (
                note is not None
                and not note.independent
                and _replaces_memory(profile, changes.memories)
            ):
                raise TurnRejected(
                    "A correction clears derived case context. "
                    "Confirm a fresh note in another turn."
                )

    def accept(
        self,
        turn: Turn,
        channel: str,
        fingerprint: str,
        text: str,
        request_id: str,
        output: str,
        note: CaseNote | None,
        changes: Changes,
        reusable: bool,
    ) -> Receipt:
        with self._transaction(write=True) as db:
            scope, before = turn.scope, turn.snapshot
            # Keep the full profile out of the frame that calls the host clock.
            reset = _apply_memory(
                db, scope, changes.memories, request_id, self._require_turn(db, turn)
            )[1]
            generation = _read_profile(db, scope)[1] if reset else before.generation
            receipt = Receipt(
                request_id=request_id,
                sequence=before.seq + 1,
                output=output,
                memory_keys=tuple(edit.key for edit in changes.memories),
                check_ids=tuple(check.id for check in changes.checks),
                case_note_saved=note is not None,
            )
            db.execute(
                f"""UPDATE checks SET state='superseded'
                    WHERE {_CASE} AND state='pending' AND supersede=1""",
                key(scope),
            )
            for check in changes.checks:
                _put(db, scope, check)
            db.execute(
                """INSERT INTO turns (tenant,user,case_id,seq,channel,request_id,fingerprint,prompt,
                   receipt,note,generation,reusable,memory_grant,note_generation)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    *key(scope),
                    receipt.sequence,
                    channel,
                    receipt.request_id,
                    fingerprint,
                    text,
                    receipt.model_dump_json(),
                    note.text if note is not None else None,
                    generation,
                    reusable and not reset,
                    turn.memory_grant,
                    generation if note is not None and note.independent else None,
                ),
            )
            db.execute(
                f"UPDATE cases SET seq=?,lease=NULL,owner=NULL,expires=0 WHERE {_CASE}",
                (receipt.sequence, *key(scope)),
            )
            self._check_deadlines(changes.checks)
            return receipt

    def history(self, scope: Scope, channel: str) -> list[TResponseInputItem]:
        with self._transaction() as db:
            return _history(db, scope, channel)

    def profile(self, scope: Scope) -> Profile:
        with self._transaction() as db:
            return _profile(db, scope)[0]

    def case_note(self, scope: Scope, source_id: str) -> CaseNote | None:
        with self._transaction() as db:
            generation = _snapshot(db, scope, memory_keys=frozenset()).generation
            row = db.execute(
                f"SELECT note,note_generation FROM {_CURRENT_NOTES} AND request_id=?",
                (*key(scope), generation, source_id),
            ).fetchone()
            if row is None:
                return None
            return CaseNote(text=row["note"], independent=row["note_generation"] is not None)

    def retract_case_note(self, scope: Scope, source_id: str) -> bool:
        with self._transaction(write=True) as db:
            generation = _snapshot(db, scope, memory_keys=frozenset()).generation
            removed = db.execute(
                f"""UPDATE turns SET note=NULL,note_generation=NULL
                    WHERE {_CASE} AND request_id=? AND note IS NOT NULL
                      AND coalesce(note_generation,generation)=?""",
                (*key(scope), source_id, generation),
            )
            if not removed.rowcount:
                return False
            self._withdraw(db, scope, generation)
            return True

    def _withdraw(self, db: sqlite3.Connection, scope: Scope, generation: int) -> None:
        following = generation + 1
        _invalidate_sources(db, scope, following, person=False)
        db.execute(f"UPDATE cases SET context_generation=? WHERE {_CASE}", (following, *key(scope)))

    def summary(self, scope: Scope) -> Summary | None:
        with self._transaction() as db:
            snapshot = _snapshot(db, scope, memory_keys=frozenset())
            return _with_sources(db, scope, snapshot.summary, snapshot.generation)

    def summary_batch(self, scope: Scope) -> Snapshot:
        with self._transaction() as db:
            return _snapshot(db, scope, for_summary=True)

    def _require_summary(self, db: sqlite3.Connection, scope: Scope, before: Snapshot) -> None:
        row = db.execute(f"SELECT * FROM cases WHERE {_CASE}", key(scope)).fetchone()
        prior = before.summary.model_dump_json() if before.summary else None
        profile, floor = _read_profile(db, scope)
        if (
            row is None
            or row["seq"] != before.seq
            or _generation(floor, row) != before.generation
            or (row["summary"] if row["summary_generation"] == before.generation else None) != prior
            or profile.revision != before.profile.revision
        ):
            raise Conflict("Case or profile changed during summarization")
        self._allow_turn(row)

    def require_summary(self, scope: Scope, before: Snapshot) -> None:
        with self._transaction() as db:
            self._require_summary(db, scope, before)

    def save_summary(self, scope: Scope, before: Snapshot, summary: Summary) -> Snapshot:
        with self._transaction(write=True) as db:
            self._require_summary(db, scope, before)
            db.execute(
                f"UPDATE cases SET summary=?,summary_generation=? WHERE {_CASE}",
                (summary.model_dump_json(), before.generation, *key(scope)),
            )
            return _snapshot(db, scope, for_summary=True)

    def set_memory(
        self, scope: Scope, edit: MemoryEdit, source_id: str, expected_revision: int
    ) -> Profile:
        with self._transaction(write=True) as db:
            _case(db, scope)
            profile, _ = _profile(db, scope)
            if profile.revision != expected_revision:
                raise Conflict("Personal memory changed")
            return _apply_memory(db, scope, (edit,), source_id, profile)[0]

    def search_memory(
        self,
        scope: Scope,
        query: str,
        memory_keys: frozenset[str] | None,
        limit: int,
        turn: Turn | None = None,
    ) -> list[MemoryMatch]:
        needle = query.casefold()
        hits: list[MemoryMatch] = []
        with self._transaction() as db:
            if turn is not None:
                self._require_turn(db, turn)
                snapshot = turn.snapshot
            else:
                snapshot = _snapshot(db, scope, memory_keys=memory_keys)
            profile = snapshot.profile
            for name in sorted(profile.notes):
                memory = profile.notes[name]
                if needle in name.casefold() or needle in memory.value.casefold():
                    hits.append(MemoryMatch(key=name, **memory.model_dump()))
                    if len(hits) == limit:
                        return hits
            # Include older notes already covered by a summary, never the transcript.
            rows = db.execute(
                f"SELECT note,request_id FROM {_CURRENT_NOTES} ORDER BY seq DESC",
                (*key(scope), snapshot.generation),
            )
            for row in rows:
                if needle in row["note"].casefold():
                    hits.append(
                        MemoryMatch(
                            key=None,
                            value=row["note"],
                            source_case=scope.case,
                            source_id=row["request_id"],
                        )
                    )
                    if len(hits) == limit:
                        break
        return hits

    def latest_observation_id(self, scope: Scope, check_id: str) -> str | None:
        with self._transaction() as db:
            generation = _snapshot(db, scope, memory_keys=frozenset()).generation
            row = db.execute(
                f"""SELECT revision FROM observations
                    WHERE {_CASE} AND check_id=? AND generation=? ORDER BY revision DESC LIMIT 1""",
                (*key(scope), check_id, generation),
            ).fetchone()
            if row is None:
                return None
            occurrence = f"{check_id}:{row['revision']}"
            if _observation(db, scope, occurrence, generation) is None:
                raise sqlite3.DatabaseError("Invalid stored observation identifier.")
            return occurrence

    def observation(self, scope: Scope, occurrence_id: str) -> Observation | None:
        with self._transaction() as db:
            snapshot = _snapshot(db, scope, memory_keys=frozenset())
            return _observation(db, scope, occurrence_id, snapshot.generation)

    def retract_observation(self, scope: Scope, occurrence_id: str) -> bool:
        with self._transaction(write=True) as db:
            generation = _snapshot(db, scope, memory_keys=frozenset()).generation
            if _observation(db, scope, occurrence_id, generation) is None:
                return False
            db.execute(
                f"DELETE FROM observations WHERE {_CASE} AND occurrence_id=?",
                (*key(scope), occurrence_id),
            )
            self._withdraw(db, scope, generation)
            return True

    def checks(self, scope: Scope) -> list[Check]:
        with self._transaction() as db:
            return _checks(db, scope)

    def schedule(self, scope: Scope, check: Check, original: str, triggered: bool = False) -> Check:
        with self._transaction(write=True) as db:
            row = _case(db, scope)
            prior = db.execute(
                f"SELECT * FROM checks WHERE {_CASE} AND id=?", (*key(scope), check.id)
            ).fetchone()
            if prior is not None:
                if prior["original"] != original:
                    raise Conflict("Schedule ID reused with different data")
                return _check(prior)
            self._allow_check_edit(db, scope, row)
            _put(db, scope, check, original)
            if not triggered:
                self._check_deadlines((check,))
            return check

    def edit_check(
        self,
        scope: Scope,
        check_id: str,
        revision: int,
        new_time: tuple[datetime, str] | None,
    ) -> Check:
        with self._transaction(write=True) as db:
            self._allow_check_edit(db, scope, _case(db, scope))
            row = db.execute(
                f"SELECT * FROM checks WHERE {_CASE} AND id=?", (*key(scope), check_id)
            ).fetchone()
            current = editable(_check(row) if row else None, revision)
            if new_time is None:
                updated = current.model_copy(
                    update={"revision": revision + 1, "state": "cancelled"}
                )
            else:
                due, zone = new_time
                updated = current.model_copy(
                    update={"revision": revision + 1, "due_at": due, "timezone": zone}
                )
            _put(db, scope, updated)
            self._check_deadlines((updated,))
            return updated

    def due(self, limit: int) -> list[tuple[str, int]]:
        with self._transaction() as db:
            now = self._now()
            # The separate due bound also uses the (state, due) index on earlier files.
            rows = db.execute(
                """SELECT id,revision FROM checks JOIN cases USING (tenant,user,case_id)
                   WHERE state='pending' AND max(due,retry_after)<=? AND due<=? AND expires<=?
                   ORDER BY max(due,retry_after),retry_after,id LIMIT ?""",
                (now, now, now, limit),
            )
            return [(r[0], r[1]) for r in rows]

    def claim(self, check_id: str, revision: int) -> Ticket | None:
        with self._transaction(write=True) as db:
            now = self._now()
            row = db.execute(
                """SELECT * FROM checks JOIN cases USING (tenant,user,case_id)
                   WHERE id=? AND revision=? AND state='pending' AND due<=?
                     AND retry_after<=? AND expires<=?""",
                (check_id, revision, now, now, now),
            ).fetchone()
            if row is None:
                return None
            _check_pending_observations(db, "id=?", (check_id,))
            scope = _scope(row)
            _check_sequence(db, scope, row["seq"])
            token = self._lease(db, scope, "check")
            # Keep the occurrence eligible, behind other overdue work if the claim goes stale.
            db.execute("UPDATE checks SET retry_after=? WHERE id=?", (now, check_id))
            profile, floor = _profile(db, scope)
            return Ticket(
                scope,
                _check(row),
                token,
                row["seq"],
                profile.revision,
                _generation(floor, row),
                row["summary"],
            )

    def _current(
        self, db: sqlite3.Connection, ticket: Ticket, now: float, *, require_context: bool = True
    ) -> bool:
        row = db.execute(
            """SELECT seq,summary,context_generation,due,retry_after
               FROM checks JOIN cases USING (tenant,user,case_id)
               WHERE id=? AND revision=? AND state='pending' AND lease=? AND expires>?
                 AND delivery IS NULL AND attempt IS NULL AND hold_until=0""",
            (ticket.check.id, ticket.check.revision, ticket.token, now),
        ).fetchone()
        if row is None or row["due"] > now or row["retry_after"] > now:
            return False
        if not require_context:
            return True
        profile, floor = _read_profile(db, ticket.scope)
        return (
            _generation(floor, row) == ticket.generation
            and row["seq"] == ticket.seq
            and row["summary"] == ticket.summary
            and profile.revision == ticket.profile_revision
        )

    def require_check(self, ticket: Ticket) -> None:
        with self._transaction() as db:
            if not self._current(db, ticket, self._now()):
                raise Conflict("Scheduled check or case context changed")

    def view(self, ticket: Ticket) -> CheckView | None:
        with self._transaction() as db:
            if not self._current(db, ticket, self._now()):
                return None
            snapshot = _snapshot(db, ticket.scope)
            return CheckView(
                ticket.scope,
                ticket.check,
                snapshot.profile,
                _with_sources(db, ticket.scope, snapshot.summary, snapshot.generation),
                snapshot.recent_notes,
                snapshot.seq,
                partial(self.require_check, ticket),
            )

    def finish(
        self,
        ticket: Ticket,
        state: str,
        record: Delivery | Observation | None = None,
    ) -> bool:
        """Fence decisions before reserving a send. Never retry a reserved send on a timer."""
        delivery = record if isinstance(record, Delivery) else None
        with self._transaction(write=True) as db:
            finished = self.clock()
            now = finished.timestamp()
            # A denial closes the owned revision even if revocation also changed the profile.
            if not self._current(db, ticket, now, require_context=state != "denied"):
                return False
            db.execute(
                """UPDATE checks SET state=?,retry_after=?,delivery=?,hold_until=?,attempt=?
                   WHERE id=?""",
                (
                    "pending" if state == "retry" else state,
                    now + 30 if state == "retry" else 0,
                    delivery.model_dump_json() if delivery else None,
                    now + self.lease_seconds if delivery else 0,
                    ticket.token if delivery else None,
                    ticket.check.id,
                ),
            )
            if state == "silent":
                if isinstance(record, Observation):
                    db.execute(
                        """INSERT INTO observations
                            (tenant, user, case_id, occurrence_id, check_id, revision,
                             generation, observation, independent) VALUES (?,?,?,?,?,?,?,?,?)""",
                        (
                            *key(ticket.scope),
                            ticket.check.occurrence_id,
                            ticket.check.id,
                            ticket.check.revision,
                            ticket.generation,
                            record.model_dump_json(exclude={"independent"}),
                            record.independent,
                        ),
                    )
                _advance(db, ticket.check, ticket.seq, finished)
            db.execute(
                f"UPDATE cases SET lease=NULL,owner=NULL,expires=0 WHERE {_CASE}", key(ticket.scope)
            )
            return True

    def can_deliver(self, ticket: Ticket) -> bool:
        with self._transaction() as db:
            row = db.execute(
                """SELECT seq,summary,context_generation FROM checks
                   JOIN cases USING (tenant,user,case_id)
                   WHERE id=? AND revision=? AND attempt=? AND state='sending' AND hold_until>?""",
                (ticket.check.id, ticket.check.revision, ticket.token, self._now()),
            ).fetchone()
            if row is None:
                return False
            profile, floor = _read_profile(db, ticket.scope)
            return (
                profile.revision == ticket.profile_revision
                and _generation(floor, row) == ticket.generation
                and row["seq"] == ticket.seq
                and row["summary"] == ticket.summary
            )

    def settle(self, ticket: Ticket, result: DeliveryResult) -> None:
        with self._transaction(write=True) as db:
            row = db.execute(
                """UPDATE checks SET state=?,hold_until=0,
                     delivery=CASE WHEN ?='uncertain' THEN delivery END,
                     attempt=CASE WHEN ?='uncertain' THEN attempt END
                   WHERE id=? AND revision=? AND attempt=? AND state='sending'""",
                (result, result, result, ticket.check.id, ticket.check.revision, ticket.token),
            )
            if row.rowcount != 1:
                raise Conflict("Delivery was already reconciled")
            if result != "uncertain":
                # Roll back the settlement before it can erase evidence of a newer profile.
                _check_delivery_profile(ticket, _read_profile(db, ticket.scope)[0].revision)
            if result == "delivered" and ticket.check.interval_seconds is not None:
                _advance(db, ticket.check, ticket.seq, self.clock())

    def unresolved_scopes(self) -> list[Scope]:
        with self._transaction() as db:
            rows = db.execute(
                f"""SELECT DISTINCT tenant,user,case_id FROM checks WHERE {_HELD} AND hold_until<=?
                    ORDER BY tenant,user,case_id""",
                (self._now(),),
            )
            return [_scope(row) for row in rows]

    def unresolved(self, scope: Scope) -> list[Delivery]:
        with self._transaction() as db:
            rows = db.execute(
                f"""SELECT checks.*, seq FROM checks LEFT JOIN cases USING (tenant,user,case_id)
                    WHERE {_CASE} AND {_HELD} AND hold_until<=? ORDER BY due,id""",
                (*key(scope), self._now()),
            ).fetchall()
            if not rows:
                return []
            revision = _read_profile(db, scope)[0].revision
            return [_held_delivery(row, revision) for row in rows]

    def reconcile(self, delivery: Delivery, delivered: bool, *, unstarted: bool = False) -> None:
        with self._transaction(write=True) as db:
            row = db.execute(
                f"""SELECT checks.*, seq, owner, lease, expires
                    FROM checks JOIN cases USING (tenant,user,case_id)
                    WHERE {_CASE} AND id=? AND revision=? AND attempt=?
                      AND {_HELD}
                      AND (hold_until<=? OR (? AND state='sending'))""",
                (
                    *key(delivery.scope),
                    delivery.check.id,
                    delivery.check.revision,
                    delivery.attempt_id,
                    self._now(),
                    unstarted,
                ),
            ).fetchone()
            if row is None:
                raise Conflict("Delivery is still active, unknown or already reconciled")
            stored = _held_delivery(row, _read_profile(db, delivery.scope)[0].revision)
            if stored != delivery:
                raise Conflict("Delivery does not match the reserved attempt")
            # An unanswered check may have become obsolete while its send was held.
            if delivered:
                state = "delivered"
            elif row["supersede"] and row["seq"] > stored.case_revision:
                state = "superseded"
            else:
                self._allow_check_edit(db, delivery.scope, row)
                state = "pending"
            db.execute(
                """UPDATE checks SET state=?,delivery=NULL,attempt=NULL,hold_until=0,retry_after=?
                   WHERE id=?""",
                (state, self._now() if state == "pending" else 0, delivery.check.id),
            )
            if delivered and stored.check.interval_seconds is not None:
                _advance(db, stored.check, stored.case_revision, self.clock())
