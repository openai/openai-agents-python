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
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import TypeVar
from uuid import uuid4

from pydantic import BaseModel, ValidationError

from ...exceptions import _mark_error_data_redacted
from ...items import TResponseInputItem
from ...memory import SQLiteSession
from ._edits import editable
from .types import (
    Busy,
    Changes,
    Check,
    CheckView,
    Conflict,
    Delivery,
    DeliveryResult,
    Memory,
    MemoryEdit,
    Profile,
    Receipt,
    Scope,
    Summary,
    detail,
    identifier,
    invalid_input,
)

_PERSON = "tenant=? AND user=?"
_CASE = _PERSON + " AND case_id=?"
# A partial restore can bring back a note cleared by a correction or deletion.
_CURRENT_NOTES = f"""turns JOIN people USING (tenant, user, generation)
                     WHERE {_CASE} AND note IS NOT NULL"""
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


@dataclass(frozen=True)
class Ticket:
    scope: Scope
    check: Check
    token: str
    seq: int
    profile_revision: int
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
        if name in ("seq", "generation", "revision") and (not isinstance(value, int) or value < 0):
            raise sqlite3.DatabaseError("Invalid stored revision.")
        if name in ("expires", "due", "retry_after", "hold_until") and (
            not isinstance(value, (float, int)) or not math.isfinite(value)
        ):
            raise sqlite3.DatabaseError("Invalid stored time.")
        if name == "supersede" and value not in (0, 1):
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
    tables = ("cases", "turns", "checks") if person else ("turns", "checks")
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
    # The first edit adds a note. Only replacing or deleting a note advances generation.
    if (generation and generation >= profile.revision) or (
        not generation and bool(profile.revision) != bool(profile.notes)
    ):
        raise sqlite3.DatabaseError("Inconsistent stored memory profile.")
    return profile, generation


def _profile(db: sqlite3.Connection, scope: Scope) -> tuple[Profile, int]:
    # A newer turn or reservation in any case proves that this profile rolled back.
    # Check when loading the snapshot. Dispatch checks only need the live revision.
    profile, generation = _read_profile(db, scope)
    if db.execute(
        f"SELECT 1 FROM turns WHERE {_PERSON} AND generation>? LIMIT 1",
        (*key(scope)[:2], generation),
    ).fetchone():
        raise sqlite3.DatabaseError("Stored turn is newer than the memory generation.")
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


def _summary(db: sqlite3.Connection, scope: Scope, row: sqlite3.Row) -> Summary | None:
    if row["summary"] is None:
        return None
    summary = _decode(Summary, row["summary"])
    if summary.through > row["seq"]:
        raise sqlite3.DatabaseError("Stored summary exceeds the case sequence.")
    source = db.execute(
        f"SELECT 1 FROM {_CURRENT_NOTES} AND seq=?", (*key(scope), summary.through)
    ).fetchone()
    if source is None:
        raise sqlite3.DatabaseError("Stored summary has no current source note.")
    return summary


def _with_sources(db: sqlite3.Connection, scope: Scope, summary: Summary | None) -> Summary | None:
    if summary is None:
        return None
    # The accepted notes already record provenance. Rebuild it only for public reads.
    rows = db.execute(
        f"SELECT request_id FROM {_CURRENT_NOTES} AND seq<=? ORDER BY seq",
        (*key(scope), summary.through),
    )
    return summary.model_copy(update={"source_ids": tuple(row[0] for row in rows)})


def _snapshot(
    db: sqlite3.Connection,
    scope: Scope,
    *,
    for_summary: bool = False,
    memory_keys: frozenset[str] | None = None,
) -> Snapshot:
    profile, generation = _profile(db, scope)
    # Keep excluded values out of the turn, including callback and exception frames.
    allowed = frozenset() if for_summary else memory_keys
    if allowed is not None:
        notes = {k: v for k, v in profile.notes.items() if k in allowed}
        profile = Profile(revision=profile.revision, notes=notes)
    row = db.execute(f"SELECT seq, summary FROM cases WHERE {_CASE}", key(scope)).fetchone()
    if row is None:
        _require_empty(db, scope, person=False)
        return Snapshot(profile, generation, 0, None, ())
    _check_sequence(db, scope, row["seq"])
    summary = _summary(db, scope, row)
    # Summaries advance from the oldest uncovered note. A turn needs the most recent notes.
    order = "ASC" if for_summary else "DESC"
    rows = db.execute(
        f"SELECT seq,note FROM {_CURRENT_NOTES} AND seq>? ORDER BY seq {order} LIMIT ?",
        (*key(scope), summary.through if summary else 0, NOTE_BATCH),
    )
    events = tuple((r[0], r[1]) for r in rows)
    if for_summary and not events:
        summary = _with_sources(db, scope, summary)
    return Snapshot(
        profile, generation, row["seq"], summary, events if for_summary else events[::-1]
    )


def _history(
    db: sqlite3.Connection,
    scope: Scope,
    channel: str,
    generation: int | None = None,
) -> list[TResponseInputItem]:
    sql = f"SELECT prompt, request_id, seq, receipt FROM turns WHERE {_CASE} AND channel=?"
    args: tuple[str | int, ...] = (*key(scope), channel)
    if generation is not None:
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


def _put(db: sqlite3.Connection, scope: Scope, check: Check, original: str | None = None) -> None:
    db.execute(
        """INSERT INTO checks (id,tenant,user,case_id,revision,due,zone,condition,
                               supersede,state,original)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)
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
        ),
    )
    if db.execute("SELECT changes()").fetchone()[0] != 1:
        raise Conflict("Check no longer editable")


def _apply_memory(
    db: sqlite3.Connection,
    scope: Scope,
    edits: tuple[MemoryEdit, ...],
    source: str,
    profile: Profile,
) -> tuple[Profile, bool]:
    notes = profile.notes.copy()
    reset = False
    for edit in edits:
        previous = notes.get(edit.key)
        if previous is not None and previous.value != edit.value:
            reset = True
        if edit.value is None:
            notes.pop(edit.key, None)
        else:
            notes[edit.key] = Memory(value=edit.value, source_id=source, source_case=scope.case)
    if notes == profile.notes:
        return profile, False
    updated = Profile(revision=profile.revision + 1, notes=notes)
    person = key(scope)[:2]
    db.execute(
        f"UPDATE people SET profile=?, generation=generation+? WHERE {_PERSON}",
        (updated.model_dump_json(), int(reset), *person),
    )
    if reset:
        # Free text has no reliable per-fact lineage. Invalidate all derived views for the person.
        db.execute(f"UPDATE cases SET summary=NULL WHERE {_PERSON}", person)
        db.execute(f"UPDATE turns SET note=NULL WHERE {_PERSON} AND note IS NOT NULL", person)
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
                db.execute("PRAGMA user_version=1")
            elif (app_id, version) != (_APP_ID, 1):
                raise ValueError(
                    "Use an empty file or a proactive assistant database with schema version 1"
                )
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
                if (
                    prior["fingerprint"] != fingerprint
                    or prior["generation"] != _profile(db, scope)[1]
                ):
                    raise Conflict(
                        "Request ID reused with different data or an older memory generation"
                    )
                return _receipt(prior).model_copy(update={"case_note_saved": bool(prior["saved"])})
            self._allow_turn(row)
            # A reply has priority over read-only background evaluation.
            token = self._lease(db, scope, "turn")
            snapshot = _snapshot(db, scope, memory_keys=memory_keys)
            return Turn(
                scope,
                token,
                snapshot,
                _history(db, scope, channel, snapshot.generation),
                _checks(db, scope, pending=True),
            )

    def _require_turn(self, db: sqlite3.Connection, turn: Turn) -> Profile:
        summary = turn.snapshot.summary
        row = db.execute(
            f"""SELECT 1 FROM cases WHERE {_CASE}
                AND lease=? AND expires>? AND seq=? AND summary IS ?""",
            (
                *key(turn.scope),
                turn.token,
                self._now(),
                turn.snapshot.seq,
                summary.model_dump_json() if summary else None,
            ),
        ).fetchone()
        profile, generation = _read_profile(db, turn.scope)
        if (
            row is None
            or profile.revision != turn.snapshot.profile.revision
            or generation != turn.snapshot.generation
        ):
            raise Conflict("Turn lease expired or case context changed")
        return profile

    def require_turn(self, turn: Turn) -> None:
        with self._transaction() as db:
            self._require_turn(db, turn)

    def accept(
        self,
        turn: Turn,
        channel: str,
        fingerprint: str,
        text: str,
        request_id: str,
        output: str,
        note: str | None,
        changes: Changes,
        reusable: bool,
    ) -> Receipt:
        with self._transaction(write=True) as db:
            scope, before = turn.scope, turn.snapshot
            # Keep the full profile out of the frame that calls the host clock.
            reset = _apply_memory(
                db, scope, changes.memories, request_id, self._require_turn(db, turn)
            )[1]
            if reset:
                note = None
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
                   receipt,note,generation,reusable) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    *key(scope),
                    receipt.sequence,
                    channel,
                    receipt.request_id,
                    fingerprint,
                    text,
                    receipt.model_dump_json(),
                    note,
                    before.generation + int(reset),
                    reusable and not reset,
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

    def summary(self, scope: Scope) -> Summary | None:
        with self._transaction() as db:
            row = db.execute(f"SELECT seq, summary FROM cases WHERE {_CASE}", key(scope)).fetchone()
            if row is None:
                return None
            _check_sequence(db, scope, row["seq"])
            _profile(db, scope)
            return _with_sources(db, scope, _summary(db, scope, row))

    def summary_batch(self, scope: Scope) -> Snapshot:
        with self._transaction() as db:
            return _snapshot(db, scope, for_summary=True)

    def _require_summary(self, db: sqlite3.Connection, scope: Scope, before: Snapshot) -> None:
        row = db.execute(f"SELECT * FROM cases WHERE {_CASE}", key(scope)).fetchone()
        prior = before.summary.model_dump_json() if before.summary else None
        if (
            row is None
            or row["seq"] != before.seq
            or row["summary"] != prior
            or _read_profile(db, scope)[0].revision != before.profile.revision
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
                f"UPDATE cases SET summary=? WHERE {_CASE}",
                (summary.model_dump_json(), *key(scope)),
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

    def checks(self, scope: Scope) -> list[Check]:
        with self._transaction() as db:
            return _checks(db, scope)

    def schedule(self, scope: Scope, check: Check, original: str) -> Check:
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
            scope = _scope(row)
            _check_sequence(db, scope, row["seq"])
            token = self._lease(db, scope, "check")
            # Keep the occurrence eligible, behind other overdue work if the claim goes stale.
            db.execute("UPDATE checks SET retry_after=? WHERE id=?", (now, check_id))
            return Ticket(
                scope,
                _check(row),
                token,
                row["seq"],
                _profile(db, scope)[0].revision,
                row["summary"],
            )

    def _current(
        self, db: sqlite3.Connection, ticket: Ticket, now: float, *, require_context: bool = True
    ) -> bool:
        row = db.execute(
            """SELECT seq,summary,due,retry_after FROM checks JOIN cases USING (tenant,user,case_id)
               WHERE id=? AND revision=? AND state='pending' AND lease=? AND expires>?
                 AND delivery IS NULL AND attempt IS NULL AND hold_until=0""",
            (ticket.check.id, ticket.check.revision, ticket.token, now),
        ).fetchone()
        if row is None:
            return False
        return not require_context or (
            row["due"] <= now
            and row["retry_after"] <= now
            and row["seq"] == ticket.seq
            and row["summary"] == ticket.summary
            and _read_profile(db, ticket.scope)[0].revision == ticket.profile_revision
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
                _with_sources(db, ticket.scope, snapshot.summary),
                snapshot.recent_notes,
                snapshot.seq,
                partial(self.require_check, ticket),
            )

    def finish(self, ticket: Ticket, state: str, delivery: Delivery | None = None) -> bool:
        """Fence decisions before reserving a send. Never retry a reserved send on a timer."""
        with self._transaction(write=True) as db:
            now = self._now()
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
            db.execute(
                f"UPDATE cases SET lease=NULL,owner=NULL,expires=0 WHERE {_CASE}", key(ticket.scope)
            )
            return True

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
