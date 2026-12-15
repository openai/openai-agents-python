"""One local SQLite authority. Transactions never include model or host calls."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from uuid import uuid4

from ...items import TResponseInputItem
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
)

_PERSON = "tenant=? AND user=?"
_CASE = _PERSON + " AND case_id=?"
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
    """CREATE TABLE checks (
        id TEXT PRIMARY KEY, tenant TEXT, user TEXT, case_id TEXT, revision INTEGER,
        due REAL, zone TEXT, condition TEXT, supersede INTEGER, state TEXT,
        retry_after REAL DEFAULT 0, original TEXT, delivery TEXT, hold_until REAL DEFAULT 0,
        attempt TEXT)""",
    """CREATE INDEX due ON checks (state, due)""",
    """CREATE INDEX owned ON checks (tenant, user, case_id, state)""",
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
    events: tuple[tuple[int, str, str], ...]

    @property
    def recent_notes(self) -> tuple[str, ...]:
        return tuple(event[2] for event in self.events)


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


def _check(row: sqlite3.Row) -> Check:
    return Check(
        id=row["id"],
        revision=row["revision"],
        due_at=datetime.fromtimestamp(row["due"], timezone.utc),
        timezone=row["zone"],
        condition=row["condition"],
        supersede_on_reply=bool(row["supersede"]),
        state=row["state"],
    )


def _profile(db: sqlite3.Connection, scope: Scope) -> tuple[Profile, int]:
    row = db.execute(
        f"SELECT profile, generation FROM people WHERE {_PERSON}", key(scope)[:2]
    ).fetchone()
    if row is None:
        return Profile(revision=0, notes={}), 0
    return Profile.model_validate_json(row["profile"]), row["generation"]


def _case(db: sqlite3.Connection, scope: Scope) -> sqlite3.Row:
    db.execute(
        "INSERT OR IGNORE INTO people (tenant,user,profile) VALUES (?,?,?)",
        (*key(scope)[:2], Profile(revision=0, notes={}).model_dump_json()),
    )
    db.execute("INSERT OR IGNORE INTO cases (tenant,user,case_id) VALUES (?,?,?)", key(scope))
    row: sqlite3.Row = db.execute(f"SELECT * FROM cases WHERE {_CASE}", key(scope)).fetchone()
    return row


def _snapshot(db: sqlite3.Connection, scope: Scope, *, all_notes: bool = False) -> Snapshot:
    profile, generation = _profile(db, scope)
    row = db.execute(f"SELECT seq, summary FROM cases WHERE {_CASE}", key(scope)).fetchone()
    if row is None:
        return Snapshot(profile, generation, 0, None, ())
    summary = Summary.model_validate_json(row["summary"]) if row["summary"] else None
    events = db.execute(
        f"""SELECT seq,request_id,note FROM turns WHERE {_CASE} AND seq>? AND note IS NOT NULL
            ORDER BY seq DESC LIMIT ?""",
        (*key(scope), summary.through if summary else 0, -1 if all_notes else NOTE_BATCH),
    ).fetchall()
    return Snapshot(
        profile,
        generation,
        row["seq"],
        summary,
        tuple((r[0], r[1], r[2]) for r in reversed(events)),
    )


def _history(
    db: sqlite3.Connection,
    scope: Scope,
    channel: str,
    generation: int | None = None,
) -> list[TResponseInputItem]:
    sql = f"SELECT prompt, receipt FROM turns WHERE {_CASE} AND channel=?"
    args: tuple[str | int, ...] = (*key(scope), channel)
    if generation is not None:
        sql += " AND generation=? AND reusable=1 ORDER BY seq DESC LIMIT 20"
        args += (generation,)
    else:
        sql += " ORDER BY seq DESC"
    items: list[TResponseInputItem] = []
    for row in reversed(db.execute(sql, args).fetchall()):
        items.append({"role": "user", "content": row["prompt"]})
        items.append({"role": "assistant", "content": json.loads(row["receipt"])["output"]})
    return items


def _checks(db: sqlite3.Connection, scope: Scope, pending: bool = False) -> list[Check]:
    sql = f"SELECT * FROM checks WHERE {_CASE}"
    if pending:
        sql += " AND state='pending'"
    return [_check(row) for row in db.execute(sql + " ORDER BY due,id", key(scope))]


def _put(
    db: sqlite3.Connection, scope: Scope, check: Check, now: float, original: str | None = None
) -> None:
    if check.state == "pending" and check.due_at.timestamp() <= now:
        raise ValueError("A check must be scheduled in the future")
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
            db.execute("PRAGMA journal_mode=WAL")

    @contextmanager
    def _transaction(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    def _now(self) -> float:
        return self.clock().timestamp()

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
        if row["owner"] == "turn" and row["expires"] > self._now():
            raise Busy("Another turn is active on this case")

    def begin(
        self, scope: Scope, channel: str, request_id: str, fingerprint: str
    ) -> Turn | Receipt:
        with self._transaction(write=True) as db:
            row = _case(db, scope)
            prior = db.execute(
                f"SELECT fingerprint,receipt,generation FROM turns WHERE {_CASE} AND request_id=?",
                (*key(scope), request_id),
            ).fetchone()
            if prior:
                if (
                    prior["fingerprint"] != fingerprint
                    or prior["generation"] != _profile(db, scope)[1]
                ):
                    raise Conflict(
                        "Request ID reused with different data or an older memory generation"
                    )
                return Receipt.model_validate_json(prior["receipt"])
            self._allow_turn(row)
            # A reply has priority over read-only background evaluation.
            token = self._lease(db, scope, "turn")
            snapshot = _snapshot(db, scope)
            return Turn(
                scope,
                token,
                snapshot,
                _history(db, scope, channel, snapshot.generation),
                _checks(db, scope, pending=True),
            )

    def _require_turn(self, db: sqlite3.Connection, turn: Turn) -> None:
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
        if row is None or _profile(db, turn.scope)[0].revision != turn.snapshot.profile.revision:
            raise Conflict("Turn lease expired or case context changed")

    def require_turn(self, turn: Turn) -> None:
        with self._transaction() as db:
            self._require_turn(db, turn)

    def accept(
        self,
        turn: Turn,
        channel: str,
        fingerprint: str,
        text: str,
        receipt: Receipt,
        note: str | None,
        changes: Changes,
        reusable: bool,
    ) -> None:
        with self._transaction(write=True) as db:
            self._require_turn(db, turn)
            scope, before = turn.scope, turn.snapshot
            _, reset = _apply_memory(
                db, scope, changes.memories, receipt.request_id, before.profile
            )
            db.execute(
                f"""UPDATE checks SET state='superseded'
                    WHERE {_CASE} AND state='pending' AND supersede=1""",
                key(scope),
            )
            for check in changes.checks:
                _put(db, scope, check, self._now())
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
                    None if reset else note,
                    before.generation + int(reset),
                    reusable and not reset,
                ),
            )
            db.execute(
                f"UPDATE cases SET seq=?,lease=NULL,owner=NULL,expires=0 WHERE {_CASE}",
                (receipt.sequence, *key(scope)),
            )

    def history(self, scope: Scope, channel: str) -> list[TResponseInputItem]:
        with self._transaction() as db:
            return _history(db, scope, channel)

    def profile(self, scope: Scope) -> Profile:
        with self._transaction() as db:
            return _profile(db, scope)[0]

    def snapshot(self, scope: Scope, *, all_notes: bool = False) -> Snapshot:
        with self._transaction() as db:
            return _snapshot(db, scope, all_notes=all_notes)

    @staticmethod
    def _require_summary(db: sqlite3.Connection, scope: Scope, before: Snapshot) -> None:
        row = db.execute(f"SELECT seq,summary FROM cases WHERE {_CASE}", key(scope)).fetchone()
        prior = before.summary.model_dump_json() if before.summary else None
        if (
            row is None
            or row["seq"] != before.seq
            or row["summary"] != prior
            or _profile(db, scope)[0].revision != before.profile.revision
        ):
            raise Conflict("Case or profile changed during summarization")

    def require_summary(self, scope: Scope, before: Snapshot) -> None:
        with self._transaction() as db:
            self._require_summary(db, scope, before)

    def save_summary(self, scope: Scope, before: Snapshot, summary: Summary) -> None:
        with self._transaction(write=True) as db:
            self._require_summary(db, scope, before)
            db.execute(
                f"UPDATE cases SET summary=? WHERE {_CASE}",
                (summary.model_dump_json(), *key(scope)),
            )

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
            self._allow_turn(row)
            _put(db, scope, check, self._now(), original)
            return check

    def edit_check(
        self,
        scope: Scope,
        check_id: str,
        revision: int,
        new_time: tuple[datetime, str] | None,
    ) -> Check:
        with self._transaction(write=True) as db:
            self._allow_turn(_case(db, scope))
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
            _put(db, scope, updated, self._now())
            return updated

    def due(self, limit: int) -> list[tuple[str, int]]:
        with self._transaction() as db:
            now = self._now()
            rows = db.execute(
                """SELECT id,revision FROM checks JOIN cases USING (tenant,user,case_id)
                   WHERE state='pending' AND due<=? AND retry_after<=? AND expires<=?
                   ORDER BY max(due,retry_after),id LIMIT ?""",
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
            scope = Scope(tenant=row["tenant"], user=row["user"], case=row["case_id"])
            token = self._lease(db, scope, "check")
            return Ticket(
                scope,
                _check(row),
                token,
                row["seq"],
                _profile(db, scope)[0].revision,
                row["summary"],
            )

    def _current(self, db: sqlite3.Connection, ticket: Ticket) -> bool:
        row = db.execute(
            """SELECT 1 FROM checks JOIN cases USING (tenant,user,case_id)
               WHERE id=? AND revision=? AND state='pending' AND seq=? AND lease=? AND expires>?
                 AND summary IS ?""",
            (
                ticket.check.id,
                ticket.check.revision,
                ticket.seq,
                ticket.token,
                self._now(),
                ticket.summary,
            ),
        ).fetchone()
        return row is not None and _profile(db, ticket.scope)[0].revision == ticket.profile_revision

    def require_check(self, ticket: Ticket) -> None:
        with self._transaction() as db:
            if not self._current(db, ticket):
                raise Conflict("Scheduled check or case context changed")

    def view(self, ticket: Ticket) -> CheckView | None:
        with self._transaction() as db:
            if not self._current(db, ticket):
                return None
            snapshot = _snapshot(db, ticket.scope)
            return CheckView(
                ticket.scope,
                ticket.check,
                snapshot.profile,
                snapshot.summary,
                snapshot.recent_notes,
                snapshot.seq,
                partial(self.require_check, ticket),
            )

    def finish(self, ticket: Ticket, state: str, delivery: Delivery | None = None) -> bool:
        """Fence decisions before reserving a send. Never retry a reserved send on a timer."""
        with self._transaction(write=True) as db:
            if not self._current(db, ticket):
                return False
            now = self._now()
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

    def unresolved(self, scope: Scope) -> list[Delivery]:
        with self._transaction() as db:
            rows = db.execute(
                f"""SELECT delivery FROM checks WHERE {_CASE}
                    AND state IN ('sending','uncertain') AND hold_until<=? ORDER BY due,id""",
                (*key(scope), self._now()),
            )
            return [Delivery.model_validate_json(row[0]) for row in rows]

    def reconcile(self, delivery: Delivery, delivered: bool, *, unstarted: bool = False) -> None:
        with self._transaction(write=True) as db:
            row = db.execute(
                f"""SELECT delivery, supersede, seq, owner, expires
                    FROM checks JOIN cases USING (tenant,user,case_id)
                    WHERE {_CASE} AND id=? AND revision=? AND attempt=?
                      AND state IN ('sending','uncertain')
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
            # An unanswered check may have become obsolete while its send was held.
            stored = Delivery.model_validate_json(row["delivery"])
            if delivered:
                state = "delivered"
            elif row["supersede"] and row["seq"] > stored.case_revision:
                state = "superseded"
            else:
                self._allow_turn(row)
                state = "pending"
            db.execute(
                """UPDATE checks SET state=?,delivery=NULL,attempt=NULL,hold_until=0,retry_after=0
                   WHERE id=?""",
                (state, delivery.check.id),
            )
