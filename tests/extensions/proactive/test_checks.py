from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from collections.abc import Awaitable, Callable
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pytest
from pydantic import ValidationError

from agents.extensions.proactive import (
    Assistant,
    Busy,
    CaseNote,
    CaseSummary,
    Changes,
    Check,
    CheckView,
    Conflict,
    Decision,
    Delivery,
    DeliveryResult,
    Observation,
    Outcome,
    Scope,
    Summary,
    TurnRejected,
    _store,
    decide,
)
from agents.extensions.proactive._store import Store, Ticket
from agents.items import TResponseOutputItem
from agents.testing import ModelCall, ModelStep, ScriptedModel, assistant_message, function_call

OWNER = Scope(tenant="a/b", user="c", case="phone")
NEIGHBOR = Scope(tenant="a", user="b/c", case="phone")
START = datetime(2027, 1, 1, tzinfo=timezone.utc)
MINUTE = timedelta(minutes=1)
NOTIFY = Decision(action="notify", message="Still offline")
SILENT = Decision(action="silent", message=None)


class Host:
    """Synthetic clock and transport. Every reopened worker uses the same file."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.now = START
        self.sent: list[Delivery] = []
        self.authorizations: list[Decision | Observation | None] = []
        self.observations: list[CheckView] = []
        self.assistant = self.open()

    def open(self) -> Assistant:
        return Assistant(self.path, clock=lambda: self.now, lease_seconds=10)

    async def schedule(
        self, name: str = "check", *, unanswered: bool = False, interval_seconds: int | None = None
    ) -> Check:
        return await self.open().schedule(
            OWNER,
            request_id=name,
            when=START + MINUTE,
            timezone="UTC",
            condition="Still offline",
            supersede_on_reply=unanswered,
            interval_seconds=interval_seconds,
        )

    async def authorize(
        self, scope: Scope, check: Check, decision: Decision | Observation | None
    ) -> bool:
        self.authorizations.append(decision)
        return scope == OWNER

    async def evaluate(self, view: CheckView) -> Decision:
        self.observations.append(view)
        return NOTIFY

    async def deliver(self, delivery: Delivery) -> DeliveryResult:
        self.sent.append(delivery)
        return "delivered"

    async def drain(
        self,
        *,
        authorize: Callable[[Scope, Check, Decision | Observation | None], Awaitable[bool]]
        | None = None,
        evaluate: Callable[[CheckView], Awaitable[Decision | Observation]] | None = None,
        deliver: Callable[[Delivery], Awaitable[DeliveryResult]] | None = None,
        limit: int = 20,
    ) -> list[Outcome]:
        return await self.open().drain_due(
            authorize=authorize or self.authorize,
            evaluate=evaluate or self.evaluate,
            deliver=deliver or self.deliver,
            limit=limit,
        )


async def uncertain(intent: Delivery) -> DeliveryResult:
    return "uncertain"


@pytest.fixture
def host(tmp_path: Path) -> Host:
    return Host(tmp_path / "state")


async def reply(assistant: Assistant, note: str = "Updated") -> None:
    await assistant.run(
        "private reply",
        model=ScriptedModel([[assistant_message("Thanks")]]),
        scope=OWNER,
        channel="chat",
        request_id="incoming",
        case_note=note,
    )


def schedule_call(
    when: datetime, *, call_id: str, interval_seconds: int | None = None
) -> TResponseOutputItem:
    return function_call(
        "schedule_check",
        {
            "when": when.isoformat(),
            "timezone": "UTC",
            "condition": "Still offline",
            "supersede_on_reply": False,
            "interval_seconds": interval_seconds,
        },
        call_id=call_id,
    )


async def test_upgrade_rolls_back_and_preserves_a_held_send_on_retry(tmp_path: Path) -> None:
    path = tmp_path / "previous.sqlite"
    # The schema 1 writer produced these records for host.schedule() and an uncertain send.
    check_id = "33e3412d6513aaba53f56067e803021dcff5bb58bd194dab77b65cd5a078b42b"
    original = "00cdd7a5ee874787dffdd57a40b7b624031f67198fa1d42a37cee80833b9541e"
    attempt = "3a35efc3bced41cb9e693000c6603ec1"
    delivery = (
        f'{{"attempt_id":"{attempt}","scope":{{"tenant":"a/b","user":"c","case":"phone"}},'
        f'"check":{{"id":"{check_id}","revision":1,"due_at":"2027-01-01T00:01:00Z",'
        '"timezone":"UTC","condition":"Still offline",'
        '"supersede_on_reply":false,"state":"pending"},'
        '"decision":{"action":"notify","message":"Still offline"},'
        '"case_revision":0,"profile_revision":0}'
    )
    with closing(sqlite3.connect(path)) as db, db:
        for statement in _store._SCHEMA:
            db.execute(statement)
        db.execute("PRAGMA application_id=0x4150524F")
        db.execute("PRAGMA user_version=1")
        db.execute("""INSERT INTO people VALUES ('a/b','c','{"revision":0,"notes":{}}',0)""")
        db.execute("INSERT INTO cases VALUES ('a/b','c','phone',0,NULL,NULL,NULL,0)")
        db.execute(
            """INSERT INTO checks VALUES (?,'a/b','c','phone',1,1798761660,'UTC',
               'Still offline',0,'uncertain',0,?,?,0,?)""",
            (check_id, original, delivery, attempt),
        )
        # Fail after the first change to the old checks table.
        db.execute("CREATE TABLE observations (id TEXT)")
    with pytest.raises(sqlite3.DatabaseError):
        Assistant(path)
    with closing(sqlite3.connect(path)) as db, db:
        assert db.execute("PRAGMA user_version").fetchone() == (1,)
        assert "interval_seconds" not in {row[1] for row in db.execute("PRAGMA table_info(checks)")}
        db.execute("DROP TABLE observations")

    host = Host(path)
    watch = await host.schedule("watch", interval_seconds=60)
    host.now = watch.due_at
    replay = await host.schedule()
    assert replay.id == check_id and replay.state == "uncertain" and replay.interval_seconds is None
    assert await host.drain() == [Outcome(watch.occurrence_id, "delivered")]
    (held,) = await host.open().unresolved(OWNER)
    assert held.attempt_id == attempt and held.decision == NOTIFY
    await host.open().reconcile(OWNER, held, delivered=True)
    assert (await host.schedule()).state == "delivered"
    assert not await host.drain()


async def test_upgrade_keeps_prior_receipts_out_of_restricted_model_history(tmp_path: Path) -> None:
    path = tmp_path / "previous.sqlite"
    # Schema 2 retained the original writer's exchanges without recording their memory grants.
    with closing(sqlite3.connect(path)) as db, db:
        for statement in (*_store._SCHEMA, *_store._SCHEMA_V2):
            db.execute(statement)
        db.execute("PRAGMA application_id=0x4150524F")
        db.execute("PRAGMA user_version=2")
        db.execute(
            """INSERT INTO people VALUES ('a/b','c',
               '{"revision":1,"notes":{"seat":{"value":"window","source_case":"phone",
               "source_id":"save"}}}',0)"""
        )
        db.execute("INSERT INTO cases VALUES ('a/b','c','phone',1,NULL,NULL,NULL,0)")
        db.execute(
            """INSERT INTO turns VALUES ('a/b','c','phone',1,'chat','old',
               'bea8845738b5147090b8734df8c32095056cd348651f1e67181f8445adc132cc','Seat?',
               '{"request_id":"old","sequence":1,"output":"You prefer a window.",
               "memory_keys":[],"check_ids":[]}',NULL,0,1)"""
        )

    app = Assistant(path)
    replay = await app.run(
        "Seat?",
        model=ScriptedModel([]),
        scope=OWNER,
        channel="chat",
        request_id="old",
        memory_keys="all",
    )
    assert replay.output == "You prefer a window."
    model = ScriptedModel([[assistant_message("Which trip?")]])
    await app.run("Hello", model=model, scope=OWNER, channel="chat", request_id="new")
    assert "window" not in str(model.calls[0].input)
    assert (await app.history(OWNER, "chat"))[1].get("content") == replay.output


@pytest.mark.parametrize("version", [1, 2])
async def test_upgrade_keeps_a_legacy_note_summary_and_receipt(
    tmp_path: Path, version: int
) -> None:
    path = tmp_path / "legacy.sqlite"
    note = "Meet at the kiosk."
    summary = Summary(
        through=1,
        content=CaseSummary(attempted=(), decisions=(), open_commitments=(), next_actions=(note,)),
        source_ids=(),
    )
    with closing(sqlite3.connect(path)) as db, db:
        for statement in _store._SCHEMA:
            db.execute(statement)
        if version == 2:
            for statement in _store._SCHEMA_V2:
                db.execute(statement)
        db.execute("PRAGMA application_id=0x4150524F")
        db.execute(f"PRAGMA user_version={version}")
        db.execute(
            """INSERT INTO people VALUES ('a/b','c',
               '{"revision":1,"notes":{"seat":{"value":"window","source_case":"phone",
               "source_id":"save"}}}',0)"""
        )
        db.execute(
            "INSERT INTO cases VALUES ('a/b','c','phone',1,?,NULL,NULL,0)",
            (summary.model_dump_json(),),
        )
        db.execute(
            """INSERT INTO turns VALUES ('a/b','c','phone',1,'voice','old',
               ?,'Where?', '{"request_id":"old","sequence":1,"output":"At the kiosk.",
               "memory_keys":[],"check_ids":[]}',?,0,1)""",
            (_store.digest("voice", "Where?", note), note),
        )

    app = Assistant(path)
    assert await app.case_note(OWNER, "old") == CaseNote(text=note)
    assert await app.summary(OWNER) == summary.model_copy(update={"source_ids": ("old",)})
    receipt = await app.run(
        "Where?",
        model=ScriptedModel([]),
        scope=OWNER,
        channel="voice",
        request_id="old",
        memory_keys="all",
        case_note=note,
    )
    assert receipt.case_note_saved and receipt.output == "At the kiosk."
    await app.set_memory(OWNER, "seat", "aisle", source_id="correct", expected_revision=1)
    assert await app.case_note(OWNER, "old") is None
    assert await app.summary(OWNER) is None


async def test_reply_holds_the_lease_until_it_supersedes_the_check(host: Host) -> None:
    pending = await host.schedule(unanswered=True)
    host.now = pending.due_at
    model = ScriptedModel([[assistant_message("Done")]])

    async def trigger() -> Check:
        return await host.open().trigger(
            OWNER, source="phone", event_id="change", condition="Check"
        )

    async def read_facts(scope: Scope) -> dict[str, Any]:
        assert not await host.drain()
        assert not host.authorizations
        with pytest.raises(Busy):
            await trigger()
        return {"service": "online"}

    await host.open().run(
        "Checks?",
        model=model,
        read_facts=read_facts,
        scope=OWNER,
        channel="chat",
        request_id="ask",
    )
    assert json.loads(model.calls[0].input[0]["content"])["untrusted_data"]["facts"] == {
        "service": "online"
    }
    (superseded,) = await host.open().checks(OWNER)
    assert superseded.id == pending.id and superseded.state == "superseded"
    assert not await host.drain()
    event = await trigger()
    outcomes = await host.drain()
    assert outcomes == [Outcome(event.occurrence_id, "delivered")]
    replay = await trigger()
    assert replay.state == "delivered"


async def test_event_trigger_is_scoped_and_replayed_across_restarts(host: Host) -> None:
    async def changed(scope: Scope, source: str = "board", condition: str = "Refresh") -> Check:
        return await host.open().trigger(
            scope, source=source, event_id="notice-1", condition=condition
        )

    first, duplicate = await asyncio.gather(changed(OWNER), changed(OWNER))
    assert first == duplicate and first.due_at == START
    outcomes = await host.drain()
    assert outcomes == [Outcome(first.occurrence_id, "delivered")]
    host.now += timedelta(seconds=5)
    replay = await changed(OWNER)
    assert replay.state == "delivered"
    with pytest.raises(Conflict):
        await changed(OWNER, condition="Different")
    assert not await host.drain()

    other_source = await changed(OWNER, "operator")
    other_owner = await changed(NEIGHBOR)
    one_time = await host.schedule("notice-1")
    assert len({c.id for c in (first, other_source, other_owner, one_time)}) == 4
    assert (await host.assistant.checks(NEIGHBOR)) == [other_owner]
    assert len(host.sent) == 1


async def test_fixed_interval_wakes_once_after_a_gap_and_preserves_phase(host: Host) -> None:
    first = await host.schedule(interval_seconds=60)
    assert first.interval_seconds == 60
    with pytest.raises(Conflict):
        await host.schedule(interval_seconds=120)
    assert not await host.drain()
    host.now += 10 * MINUTE + timedelta(seconds=40)

    async def quiet(view: CheckView) -> Decision:
        return SILENT

    result = await host.drain(evaluate=quiet)
    assert result == [Outcome(first.occurrence_id, "silent")]
    second = await host.schedule(interval_seconds=60)
    assert second.due_at == START + 11 * MINUTE
    assert second.revision == first.revision + 10 and second.state == "pending"
    assert not await host.drain()

    host.now = second.due_at
    await asyncio.gather(host.drain(), host.drain())
    assert [s.occurrence_id for s in host.sent] == [second.occurrence_id]
    third = await host.schedule(interval_seconds=60)
    assert third.due_at == START + 12 * MINUTE
    assert third.occurrence_id != second.occurrence_id
    with pytest.raises(Conflict):
        await host.assistant.cancel(OWNER, first.id, first.revision)
    await host.assistant.cancel(OWNER, third.id, third.revision)
    host.now += 30 * MINUTE
    assert not await host.drain()


@pytest.mark.parametrize("interval", [0, -1, True, 1.5, 2**64])
async def test_fixed_interval_requires_positive_whole_seconds(host: Host, interval: Any) -> None:
    with pytest.raises(ValueError):
        await host.schedule(interval_seconds=interval)
    assert not await host.assistant.checks(OWNER)


async def test_schedule_tool_cannot_turn_a_boolean_into_a_one_second_watch(host: Host) -> None:
    reviewed: list[Check] = []
    model = ScriptedModel(
        [
            [schedule_call(START + MINUTE, call_id="watch", interval_seconds=True)],
            [assistant_message("Proposed the watch.")],
        ]
    )

    async def approve(scope: Scope, changes: Changes) -> bool:
        reviewed.extend(changes.checks)
        return False

    with pytest.raises(TurnRejected):
        await host.assistant.run(
            "Watch the service",
            model=model,
            scope=OWNER,
            channel="chat",
            request_id="watch",
            approve=approve,
        )
    assert not reviewed
    assert not await host.open().checks(OWNER)
    assert not await host.open().history(OWNER, "chat")


@pytest.mark.parametrize("state", ["denied", "suppressed"])
async def test_revocation_stops_future_occurrences(
    host: Host, state: Literal["denied", "suppressed"]
) -> None:
    first = await host.schedule(interval_seconds=60)
    host.now = first.due_at

    async def authorize(
        scope: Scope, check: Check, decision: Decision | Observation | None
    ) -> bool:
        return decision is None or state != "denied"

    async def suppress(intent: Delivery) -> DeliveryResult:
        assert state == "suppressed"
        return "suppressed"

    result = await host.drain(authorize=authorize, deliver=suppress)
    assert result == [Outcome(first.occurrence_id, state)]
    host.now += 5 * MINUTE
    assert not await host.drain()
    replay = await host.schedule(interval_seconds=60)
    assert replay.state == state


async def test_fixed_interval_holds_until_delivery_is_known(host: Host) -> None:
    first = await host.schedule(interval_seconds=60)
    host.now = first.due_at

    result = await host.drain(deliver=uncertain)
    assert result == [Outcome(first.occurrence_id, "uncertain")]
    host.now += 4 * MINUTE
    assert not await host.drain()
    (held,) = await host.open().unresolved(OWNER)
    await host.open().reconcile(OWNER, held, delivered=True)
    next_check = await host.schedule(interval_seconds=60)
    assert next_check.due_at == host.now + MINUTE
    host.now += MINUTE
    outcomes = await host.drain()
    assert outcomes == [Outcome(next_check.occurrence_id, "delivered")]


@pytest.mark.parametrize("outcome", ["delivered", "uncertain"])
async def test_fixed_interval_reply_during_delivery_stops_watch(
    host: Host, outcome: DeliveryResult
) -> None:
    first = await host.schedule(unanswered=True, interval_seconds=60)
    host.now = first.due_at

    async def finish_late(intent: Delivery) -> DeliveryResult:
        await reply(host.open())
        return outcome

    await host.drain(deliver=finish_late)
    if outcome == "uncertain":
        (held,) = await host.open().unresolved(OWNER)
        await host.open().reconcile(OWNER, held, delivered=True)
    host.now += MINUTE
    assert not await host.drain()
    replay = await host.schedule(unanswered=True, interval_seconds=60)
    assert replay.state == "delivered"


async def test_rearm_during_a_turn_rejects_the_stale_check_list(host: Host) -> None:
    first = await host.schedule(interval_seconds=60)
    host.now = first.due_at

    await host.drain(deliver=uncertain)
    (held,) = await host.open().unresolved(OWNER)

    async def respond(call: ModelCall) -> ModelStep:
        await host.open().reconcile(OWNER, held, delivered=True)
        return ModelStep(output=[function_call("list_checks", {}, call_id="list")])

    model = ScriptedModel([ModelStep.respond(respond), [assistant_message("No pending checks")]])
    with pytest.raises(Conflict):
        await host.open().run(
            "Checks?",
            model=model,
            scope=OWNER,
            channel="chat",
            request_id="ask",
        )
    assert len(model.calls) == 1
    assert not await host.open().history(OWNER, "chat")
    (pending,) = await host.open().checks(OWNER)
    assert pending.state == "pending" and pending.revision == first.revision + 1
    assert not await host.open().unresolved(OWNER)
    await reply(host.open())


async def record_quiet_check(host: Host, *, recurring: bool) -> Check:
    first = await host.schedule(unanswered=recurring, interval_seconds=60 if recurring else None)
    host.now = first.due_at

    async def quiet(view: CheckView) -> Observation:
        return Observation(source="board", observed_at=host.now, text="Nine minutes")

    outcomes = await host.drain(evaluate=quiet)
    assert outcomes == [Outcome(first.occurrence_id, "silent")]
    return first


def restore_pending(host: Host, check: Check) -> None:
    with closing(sqlite3.connect(host.path)) as db, db:
        db.execute(
            "UPDATE checks SET state='pending', revision=?, due=? WHERE id=?",
            (check.revision, check.due_at.timestamp(), check.id),
        )


@pytest.mark.parametrize("recurring", [True, False])
async def test_worker_cannot_send_for_a_restored_quiet_occurrence(
    host: Host, recurring: bool
) -> None:
    first = await record_quiet_check(host, recurring=recurring)
    restore_pending(host, first)
    with pytest.raises(sqlite3.DatabaseError, match="observation"):
        await host.open().reschedule(
            OWNER, first.id, first.revision, when=host.now + MINUTE, timezone="UTC"
        )
    with pytest.raises(sqlite3.DatabaseError, match="observation"):
        await host.drain()
    assert len(host.authorizations) == 2
    assert not host.sent


async def test_one_time_check_cannot_follow_an_earlier_reading(host: Host) -> None:
    first = await record_quiet_check(host, recurring=False)
    # An earlier writer could reschedule a restored check before a worker claimed it.
    restore_pending(host, first.model_copy(update={"revision": first.revision + 1}))
    with pytest.raises(sqlite3.DatabaseError, match="observation"):
        await host.drain()
    assert len(host.authorizations) == 2 and not host.sent


async def test_correction_cannot_reopen_a_quiet_check_in_another_case(host: Host) -> None:
    other = OWNER.model_copy(update={"case": "billing"})
    await host.assistant.set_memory(other, "city", "London", source_id="a", expected_revision=0)
    first = await record_quiet_check(host, recurring=False)
    restore_pending(host, first)
    with pytest.raises(sqlite3.DatabaseError, match="observation"):
        await host.open().set_memory(other, "city", None, source_id="b", expected_revision=1)
    with pytest.raises(sqlite3.DatabaseError, match="observation"):
        await host.drain()
    assert len(host.authorizations) == 2 and not host.sent


async def test_rescheduling_a_watch_keeps_its_earlier_reading(host: Host) -> None:
    first = await record_quiet_check(host, recurring=True)
    (pending,) = await host.open().checks(OWNER)
    edited = await host.open().reschedule(
        OWNER, pending.id, pending.revision, when=host.now + 2 * MINUTE, timezone="UTC"
    )
    host.now = edited.due_at
    outcomes = await host.drain()
    assert outcomes == [Outcome(edited.occurrence_id, "delivered")]
    latest = await host.open().latest_observation_id(OWNER, first.id)
    assert latest == first.occurrence_id


@pytest.mark.parametrize("correct_memory", [False, True])
async def test_approved_edit_cannot_reopen_a_quiet_occurrence(
    host: Host, correct_memory: bool
) -> None:
    before = await host.assistant.set_memory(
        OWNER, "city", "London", source_id="a", expected_revision=0
    )
    first = await record_quiet_check(host, recurring=True)
    restore_pending(host, first)
    edits = [
        function_call(
            "reschedule_check",
            {
                "check_id": first.id,
                "revision": first.revision,
                "when": (host.now + MINUTE).isoformat(),
                "timezone": "UTC",
            },
            call_id="edit",
        )
    ]
    if correct_memory:
        edits.append(function_call("forget", {"key": "city"}, call_id="forget"))
    model = ScriptedModel([edits, [assistant_message("Proposed the changes.")]])

    async def approve(scope: Scope, changes: Changes) -> bool:
        return True

    with pytest.raises(sqlite3.DatabaseError, match="observation"):
        await host.open().run(
            "Move the check",
            model=model,
            memory_keys=["city"],
            scope=OWNER,
            channel="chat",
            request_id="edit",
            approve=approve,
        )
    profile = await host.open().profile(OWNER)
    assert profile == before
    assert not await host.open().history(OWNER, "chat")
    with pytest.raises(sqlite3.DatabaseError, match="observation"):
        await host.drain()
    assert len(host.authorizations) == 2 and not host.sent


async def test_quiet_reading_can_answer_one_later_question(host: Host) -> None:
    first = await host.schedule(interval_seconds=60)
    host.now = first.due_at
    reading = Observation(source="board", observed_at=host.now, text="Train delayed nine minutes")

    async def quiet(view: CheckView) -> Observation:
        return reading

    results = await host.drain(evaluate=quiet)
    assert results == [Outcome(first.occurrence_id, "silent")]
    assert host.authorizations == [None, reading] and not host.sent
    assert not await host.open().history(OWNER, "chat")
    assert not await host.open().summary(OWNER)
    other_reading = await host.open().observation(NEIGHBOR, first.occurrence_id)
    assert other_reading is None

    async def later(model: ScriptedModel, event: str, selected: str | None = None) -> str:
        receipt = await host.open().run(
            "What did you find?",
            model=model,
            scope=OWNER,
            request_id=event,
            channel="chat",
            observation_id=selected,
        )
        return receipt.output

    # A later reading must not change which one the user selected.
    host.now += MINUTE

    async def updated(view: CheckView) -> Observation:
        return Observation(source="board", observed_at=host.now, text="Back on time")

    (next_result,) = await host.drain(evaluate=updated)
    assert await host.open().latest_observation_id(OWNER, first.id) == next_result.occurrence_id
    retained = await host.open().observation(OWNER, first.occurrence_id)
    assert retained == reading
    model = ScriptedModel([[assistant_message("It was nine minutes late.")]])
    answer = await later(model, "ask", first.occurrence_id)
    assert answer == "It was nine minutes late."
    data = json.loads(model.calls[0].input[0]["content"])["untrusted_data"]
    assert data["observation"] == reading.model_dump(mode="json")
    assert "Back on time" not in str(model.calls[0].input)
    replay = await later(ScriptedModel([]), "ask", first.occurrence_id)
    assert replay == "It was nine minutes late."
    with pytest.raises(Conflict):
        await later(ScriptedModel([]), "ask")
    with pytest.raises(Conflict):
        await later(ScriptedModel([]), "missing", "missing")
    unselected = ScriptedModel([[assistant_message("Which trip?")]])
    await later(unselected, "other")
    assert "nine minutes" not in str(unselected.calls[0].input)
    assert len(await host.assistant.history(OWNER, "chat")) == 4


async def test_last_retained_reading_survives_skipped_ticks_and_restart(host: Host) -> None:
    first = await host.schedule(interval_seconds=60)
    host.now = first.due_at
    latest = await host.open().latest_observation_id(OWNER, first.id)
    assert latest is None
    await host.drain()

    async def record(view: CheckView) -> Observation:
        return Observation(source="board", observed_at=host.now, text="Not enough to alert")

    for missed in (3, 5):
        host.now += missed * MINUTE
        (outcome,) = await host.drain(evaluate=record)
    # A more recent send has no retained reading. The current revision is not the answer.
    host.now += MINUTE
    await host.drain()
    restarted = host.open()
    assert await restarted.latest_observation_id(NEIGHBOR, first.id) is None
    assert await restarted.latest_observation_id(OWNER, first.id) == outcome.occurrence_id
    assert await restarted.observation(OWNER, outcome.occurrence_id) is not None


async def test_quiet_reading_disappears_on_correction_even_after_partial_restore(
    host: Host,
) -> None:
    app = host.assistant
    person = OWNER.model_copy(update={"case": "billing"})
    await app.set_memory(person, "city", "London", source_id="a", expected_revision=0)
    first = await host.schedule()
    host.now = first.due_at

    async def quiet(view: CheckView) -> Observation:
        return Observation(source="station", observed_at=host.now, text="London, on time")

    await app.drain_due(authorize=host.authorize, evaluate=quiet, deliver=host.deliver)
    assert await app.observation(OWNER, first.occurrence_id) is not None
    with closing(sqlite3.connect(host.path)) as db:
        prior = db.execute("SELECT * FROM observations").fetchone()
    await app.set_memory(person, "city", None, source_id="b", expected_revision=1)
    assert not await app.observation(OWNER, first.occurrence_id)
    with closing(sqlite3.connect(host.path)) as db, db:
        db.execute("INSERT INTO observations VALUES (?,?,?,?,?,?,?,?,?)", prior)
    assert not await host.open().observation(OWNER, first.occurrence_id)
    latest = await host.open().latest_observation_id(OWNER, first.id)
    assert latest is None


async def test_quiet_reading_and_check_advance_are_atomic(host: Host) -> None:
    first = await host.schedule(interval_seconds=60)
    host.now = first.due_at

    async def quiet(view: CheckView) -> Observation:
        return Observation(source="board", observed_at=host.now, text="Nine minutes")

    async def stale(view: CheckView) -> Observation:
        await reply(host.open())
        return await quiet(view)

    stale_result = await host.drain(evaluate=stale)
    assert stale_result == [Outcome(first.occurrence_id, "stale")]
    with closing(sqlite3.connect(host.path)) as db, db:
        db.execute("""CREATE TRIGGER fail_reading BEFORE INSERT ON observations
                      BEGIN SELECT RAISE(ABORT,'out of space'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        await host.drain(evaluate=quiet)
    assert not await host.open().observation(OWNER, first.occurrence_id)
    checks = await host.open().checks(OWNER)
    assert checks == [first]
    with closing(sqlite3.connect(host.path)) as db, db:
        db.execute("DROP TRIGGER fail_reading")
    outcomes = await host.drain(evaluate=quiet)
    assert outcomes == [Outcome(first.occurrence_id, "silent")]
    assert not host.sent


@pytest.mark.parametrize("replied", [False, True])
async def test_cancellation_before_dispatch_preserves_pending_work(
    host: Host, monkeypatch: pytest.MonkeyPatch, replied: bool
) -> None:
    check = await host.schedule(unanswered=True)
    host.now = check.due_at
    loop = asyncio.get_running_loop()
    reserved = asyncio.Event()
    resume = threading.Event()
    finish = Store.finish

    # Pause after the reservation commits and before the worker can call the destination.
    def pause(store: Store, ticket: Ticket, state: str, delivery: Delivery) -> bool:
        result = finish(store, ticket, state, delivery)
        loop.call_soon_threadsafe(reserved.set)
        assert resume.wait(timeout=30)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(Store, "finish", pause)
        task = asyncio.create_task(host.drain())
        try:
            await asyncio.wait_for(reserved.wait(), timeout=10)
            assert (await host.open().checks(OWNER))[0].state == "sending"
            if replied:
                await reply(host.open())
        finally:
            task.cancel()
            resume.set()
            with pytest.raises(asyncio.CancelledError):
                await task

    assert not host.sent
    (current,) = await host.open().checks(OWNER)
    assert current.state == ("superseded" if replied else "pending")
    retry = await host.drain()
    assert retry == ([] if replied else [Outcome(check.occurrence_id, "delivered")])
    assert len(host.sent) == (0 if replied else 1)


async def test_idempotency_scoped_edits_and_supersession(host: Host) -> None:
    assistant = host.assistant
    original = await host.schedule()
    same = await host.schedule()
    assert same == original
    with pytest.raises(Conflict):
        await host.schedule(unanswered=True)
    for scope in (NEIGHBOR, OWNER.model_copy(update={"case": "other"})):
        assert not await assistant.checks(scope)
        with pytest.raises(Conflict):
            await assistant.cancel(scope, original.id, original.revision)
    updated = await assistant.reschedule(
        OWNER, original.id, original.revision, when=START + 2 * MINUTE, timezone="UTC"
    )
    assert updated.occurrence_id != original.occurrence_id
    with pytest.raises(Conflict):
        await assistant.cancel(OWNER, original.id, original.revision)
    no_reply = await host.schedule("unanswered", unanswered=True)
    abandoned = await host.schedule("cancel")
    await assistant.cancel(OWNER, abandoned.id, abandoned.revision)
    await reply(assistant)
    states = {c.id: c.state for c in await assistant.checks(OWNER)}
    assert states == {original.id: "pending", no_reply.id: "superseded", abandoned.id: "cancelled"}
    host.now += MINUTE
    assert not await host.drain()
    host.now += MINUTE
    due = await host.drain()
    assert due == [Outcome(updated.occurrence_id, "delivered")]
    assert host.observations[0].recent_notes == ("Updated",)
    assert host.sent[0].occurrence_id == updated.occurrence_id
    assert not await host.drain()
    replay = await host.schedule()
    assert replay.state == "delivered"


async def test_all_check_tools_see_proposals_in_one_turn(host: Host) -> None:
    existing = await host.schedule()
    other = await host.schedule("other")
    before = await host.open().checks(OWNER)
    model = ScriptedModel(
        [
            [
                function_call(
                    "reschedule_check",
                    {
                        "check_id": existing.id,
                        "revision": 1,
                        "when": "2027-01-01T00:09:00Z",
                        "timezone": "UTC",
                    },
                    call_id="edit",
                )
            ],
            [
                function_call(
                    "cancel_check", {"check_id": other.id, "revision": 1}, call_id="cancel"
                ),
                schedule_call(START + 10 * MINUTE, call_id="watch", interval_seconds=60),
            ],
            [function_call("list_checks", {}, call_id="read")],
            [assistant_message("Proposed the change.")],
        ]
    )

    async def approve(scope: Scope, changes: Changes) -> bool:
        assert await host.open().checks(scope) == before
        edits = {c.id: c for c in changes.checks}
        assert edits[existing.id].due_at == START + 9 * MINUTE
        assert edits[other.id].state == "cancelled"
        (watch,) = [c for c in changes.checks if c.interval_seconds is not None]
        assert watch.interval_seconds == 60
        return True

    receipt = await host.assistant.run(
        "Change the reminders",
        model=model,
        scope=OWNER,
        channel="chat",
        request_id="edit",
        approve=approve,
    )
    listed = json.loads(model.calls[-1].input[-1]["output"])
    saved = await host.open().checks(OWNER)
    assert listed == [c.model_dump(mode="json") for c in saved if c.state == "pending"]
    host.now = START + MINUTE
    assert not await host.drain()
    host.now = START + 10 * MINUTE
    (watch_id,) = set(receipt.check_ids) - {existing.id, other.id}
    assert await host.drain() == [
        Outcome(f"{existing.id}:2", "delivered"),
        Outcome(f"{watch_id}:1", "delivered"),
    ]
    (pending,) = [check for check in await host.open().checks(OWNER) if check.state == "pending"]
    assert pending.id == watch_id and pending.due_at == host.now + MINUTE


@pytest.mark.parametrize("reschedule", [False, True])
@pytest.mark.parametrize("during_write", [False, True])
async def test_expired_deadline_rolls_back_the_entire_approved_turn(
    host: Host, reschedule: bool, during_write: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = await host.assistant.profile(OWNER)
    original = await host.schedule(unanswered=True)
    when = host.now + timedelta(seconds=2)
    change = (
        function_call(
            "reschedule_check",
            {"check_id": original.id, "revision": 1, "when": when.isoformat(), "timezone": "UTC"},
            call_id="time",
        )
        if reschedule
        else schedule_call(when, call_id="time")
    )
    model = ScriptedModel(
        [
            [function_call("remember", {"key": "tone", "value": "brief"}, call_id="memory")],
            [change, schedule_call(host.now + MINUTE, call_id="later")],
            [assistant_message("Proposed a reminder")],
        ]
    )

    if during_write:
        put = _store._put

        def write_then_advance(*args: Any, **kwargs: Any) -> None:
            put(*args, **kwargs)
            host.now += timedelta(seconds=3)

        monkeypatch.setattr(_store, "_put", write_then_advance)

    async def approve(scope: Scope, changes: Changes) -> bool:
        if not during_write:
            host.now += timedelta(seconds=3)
        return True

    with pytest.raises(ValueError, match="future"):
        await host.assistant.run(
            "Remind me",
            model=model,
            scope=OWNER,
            channel="chat",
            request_id="edit",
            memory_keys=["tone"],
            approve=approve,
        )
    checks = await host.open().checks(OWNER)
    assert checks == [original]
    assert not await host.open().history(OWNER, "chat")
    profile = await host.open().profile(OWNER)
    assert profile == before


def require_new_york() -> None:
    try:
        ZoneInfo("America/New_York")
    except ZoneInfoNotFoundError:
        pytest.skip("These local times require the America/New_York time zone")


@pytest.mark.parametrize(
    ("when", "zone"),
    [
        ("2027-03-14T02:30:00-05:00", "America/New_York"),
        ("2027-07-01T14:00:00-05:00", "America/New_York"),
        ("2027-07-01T14:00:00", "UTC"),
        ("2026-12-31T18:00:00+00:00", "UTC"),
        ("2027-01-01T18:00:00-05:00", "UTC"),
    ],
)
async def test_invalid_or_past_local_times_do_not_create_checks(
    host: Host, when: str, zone: str
) -> None:
    if zone != "UTC":
        require_new_york()
    with pytest.raises(ValueError):
        await host.assistant.schedule(
            OWNER,
            request_id="invalid",
            when=datetime.fromisoformat(when),
            timezone=zone,
            condition="Check",
        )
    assert not await host.assistant.checks(OWNER)


async def test_unreadable_deadlines_do_not_corrupt_a_case(host: Host) -> None:
    latest = datetime.max.replace(tzinfo=timezone.utc)
    host.now = latest
    with pytest.raises(ValueError, match="timestamp"):
        await host.open().trigger(OWNER, source="board", event_id="update", condition="Check")
    host.now = START
    with pytest.raises(ValueError, match="timestamp"):
        await host.assistant.schedule(
            OWNER, request_id="invalid", when=latest, timezone="UTC", condition="Check"
        )
    original = await host.schedule()
    with pytest.raises(ValueError, match="timestamp"):
        await host.assistant.reschedule(
            OWNER, original.id, original.revision, when=latest, timezone="UTC"
        )
    checks = await host.open().checks(OWNER)
    assert checks == [original]
    await reply(host.open())
    cancelled = await host.open().cancel(OWNER, original.id, original.revision)
    assert cancelled.state == "cancelled"


async def test_fall_back_offsets_select_distinct_instants(host: Host) -> None:
    require_new_york()
    results = [
        await host.assistant.schedule(
            OWNER,
            request_id=offset,
            when=datetime.fromisoformat("2027-11-07T01:30:00" + offset),
            timezone="America/New_York",
            condition="Check",
        )
        for offset in ("-04:00", "-05:00")
    ]
    assert results[1].due_at - results[0].due_at == timedelta(hours=1)
    checks = await host.open().checks(OWNER)
    assert checks == results


@pytest.mark.parametrize("action", ["silent", "notify", "request_approval"])
async def test_fresh_typed_decisions_never_enter_visible_history(host: Host, action: str) -> None:
    check = await host.schedule()
    await host.assistant.set_memory(
        OWNER, "address", "private-marker", source_id="a", expected_revision=0
    )
    await host.assistant.set_memory(OWNER, "tone", "brief", source_id="b", expected_revision=1)
    await reply(host.assistant, note="Test failed")
    before = await host.assistant.history(OWNER, "chat")
    host.now += MINUTE
    answer = {"action": action, "message": None if action == "silent" else "Please check"}
    model = ScriptedModel([[assistant_message(json.dumps(answer))]])

    async def evaluate(view: CheckView) -> Decision:
        return await decide(view, facts={"service": "offline"}, model=model, memory_keys=["tone"])

    outcomes = await host.drain(evaluate=evaluate)
    (call,) = model.calls
    assert call.output_schema and not call.tools and not call.handoffs
    assert len(call.input) == 1 and "private reply" not in str(call.input)
    observed = json.loads(call.input[0]["content"])
    assert observed["preferences"] == {"tone": "brief"}
    assert "private-marker" not in str(call.input)
    assert observed["facts"] == {"service": "offline"}
    assert observed["recent_case_notes"] == ["Test failed"]
    if action == "silent":
        assert host.authorizations == [None, SILENT] and not host.sent
        assert outcomes == [Outcome(check.occurrence_id, "silent")]
    else:
        assert host.authorizations == [None, Decision.model_validate(answer)]
        assert len(host.sent) == 1 and host.sent[0].decision.action == action
        assert outcomes == [Outcome(check.occurrence_id, "delivered")]
    assert await host.assistant.history(OWNER, "chat") == before
    assert not await host.drain()


async def test_forgetting_during_lookup_stops_evaluation_before_inference(host: Host) -> None:
    other = OWNER.model_copy(update={"case": "settings"})
    await host.assistant.set_memory(other, "seat", "aisle", source_id="save", expected_revision=0)
    check = await host.schedule()
    host.now = check.due_at
    model = ScriptedModel([[assistant_message(NOTIFY.model_dump_json())]])

    async def evaluate(view: CheckView) -> Decision:
        await host.open().set_memory(other, "seat", None, source_id="forget", expected_revision=1)
        return await decide(view, facts={"service": "offline"}, model=model, memory_keys=["seat"])

    assert await host.drain(evaluate=evaluate) == [Outcome(check.occurrence_id, "stale")]
    assert not model.calls and not host.sent
    assert host.authorizations == [None]
    assert await host.drain() == [Outcome(check.occurrence_id, "delivered")]
    assert not host.observations[0].profile.notes


async def test_incomplete_decision_cannot_authorize_a_message(host: Host) -> None:
    check = await host.schedule()
    host.now = check.due_at
    partial = assistant_message(NOTIFY.model_dump_json()).model_copy(
        update={"status": "incomplete"}
    )
    model = ScriptedModel([[partial]])

    async def evaluate(view: CheckView) -> Decision:
        return await decide(view, facts={"service": "offline"}, model=model)

    outcomes = await host.drain(evaluate=evaluate)
    assert outcomes == [Outcome(check.occurrence_id, "retry", "TurnRejected")]
    assert host.authorizations == [None] and not host.sent
    assert await host.open().checks(OWNER) == [check]


@pytest.mark.parametrize(
    "action,message",
    [
        ("silent", "leak"),
        ("notify", None),
        ("request_approval", "  "),
        ("purchase", "yes"),
    ],
)
def test_decision_contract(action: str, message: str | None) -> None:
    with pytest.raises(ValidationError):
        Decision.model_validate({"action": action, "message": message})


@pytest.mark.parametrize("revoke_after_review", [True, False])
async def test_revocation_before_read_or_delivery(host: Host, revoke_after_review: bool) -> None:
    await host.assistant.set_memory(
        OWNER, "contact", "email", source_id="initial", expected_revision=0
    )
    check = await host.schedule(interval_seconds=60)
    host.now += MINUTE

    async def authorize(scope: Scope, job: Check, decision: Decision | Observation | None) -> bool:
        if revoke_after_review and decision is None:
            return True
        await host.open().set_memory(
            scope, "contact", None, source_id="revoked", expected_revision=1
        )
        return False

    outcomes = await host.drain(authorize=authorize)
    assert outcomes == [Outcome(check.occurrence_id, "denied")]
    assert len(host.observations) == int(revoke_after_review)
    assert not host.sent
    assert (await host.open().checks(OWNER))[0].state == "denied"
    host.now += MINUTE
    assert not await host.drain()


async def test_denial_cannot_close_a_replacement_revision(host: Host) -> None:
    check = await host.schedule()
    host.now += MINUTE

    async def revoke(scope: Scope, job: Check, decision: Decision | Observation | None) -> bool:
        await host.open().reschedule(
            scope, job.id, job.revision, when=host.now + MINUTE, timezone="UTC"
        )
        return False

    outcomes = await host.drain(authorize=revoke)
    assert outcomes == [Outcome(check.occurrence_id, "stale")]
    (current,) = await host.assistant.checks(OWNER)
    assert current.revision == 2 and current.state == "pending"


async def test_cancel_during_evaluation_discards_the_proposal_before_authorization(
    host: Host,
) -> None:
    check = await host.schedule()
    host.now = check.due_at

    async def evaluate(view: CheckView) -> Decision:
        await host.open().cancel(view.scope, check.id, check.revision)
        return Decision(action="request_approval", message="Obsolete proposal")

    outcomes = await host.drain(evaluate=evaluate)
    assert outcomes == [Outcome(check.occurrence_id, "stale")]
    assert host.authorizations == [None]
    assert not host.sent
    (current,) = await host.open().checks(OWNER)
    assert current.state == "cancelled"


@pytest.mark.parametrize("phase", ["silent", "propose", "authorize", "deny", "retry"])
async def test_clock_rollback_leaves_the_check_pending(host: Host, phase: str) -> None:
    check = await host.schedule()
    host.now = check.due_at
    if phase == "retry":

        async def fail(view: CheckView) -> Decision:
            raise ConnectionError

        result = await host.drain(evaluate=fail)
        assert result == [Outcome(check.occurrence_id, "retry", "ConnectionError")]
        host.now += timedelta(seconds=30)
        host.authorizations.clear()
    eligible = host.now

    async def evaluate(view: CheckView) -> Decision:
        if phase not in ("authorize", "deny"):
            host.now -= timedelta(seconds=1)
        return SILENT if phase == "silent" else NOTIFY

    async def authorize(scope: Scope, job: Check, decision: Decision | Observation | None) -> bool:
        if phase in ("authorize", "deny") and decision is not None:
            host.now -= timedelta(seconds=1)
        permitted = await host.authorize(scope, job, decision)
        return permitted and (phase != "deny" or decision is None)

    outcomes = await host.drain(authorize=authorize, evaluate=evaluate)
    assert outcomes == [Outcome(check.occurrence_id, "stale")]
    assert host.authorizations == ([None, NOTIFY] if phase in ("authorize", "deny") else [None])
    assert not host.sent
    assert not await host.drain()
    host.now = eligible
    retry = await host.drain()
    assert retry == [Outcome(check.occurrence_id, "delivered")]
    assert len(host.sent) == 1


@pytest.mark.parametrize("change", ["reply", "cancel", "reschedule", "profile", "summary"])
async def test_changed_state_before_delivery_discards_stale_evaluation(
    host: Host, change: str
) -> None:
    check = await host.schedule()
    if change == "summary":
        await reply(host.assistant)
    host.now += MINUTE

    async def authorize(scope: Scope, job: Check, decision: Decision | Observation | None) -> bool:
        if decision is not None:
            if change == "reply":
                await reply(host.open())
            elif change == "summary":
                content = CaseSummary(
                    attempted=(), decisions=("Resolved",), open_commitments=(), next_actions=()
                )
                model = ScriptedModel([[assistant_message(content.model_dump_json())]])
                summary = await host.open().summarize(scope, model=model)
                assert summary is not None
            elif change == "cancel":
                await host.open().cancel(scope, job.id, job.revision)
            elif change == "reschedule":
                await host.open().reschedule(
                    scope, job.id, job.revision, when=host.now + MINUTE, timezone="UTC"
                )
            else:
                await host.open().set_memory(
                    scope, "tone", "brief", source_id="p", expected_revision=0
                )
        return True

    result = await host.drain(authorize=authorize)
    assert result == [Outcome(check.occurrence_id, "stale")]
    assert not host.sent
    retry = await host.drain()
    if change in ("cancel", "reschedule"):
        assert not retry
    else:
        assert retry == [Outcome(check.occurrence_id, "delivered")]
        assert len(host.observations) == 2


async def test_competing_workers_and_lease_recovery(host: Host) -> None:
    check = await host.schedule()
    host.now += MINUTE
    started = asyncio.Event()
    resume = asyncio.Event()

    async def delayed(view: CheckView) -> Decision:
        started.set()
        await resume.wait()
        return NOTIFY

    task = asyncio.create_task(host.drain(evaluate=delayed))
    try:
        await asyncio.wait_for(started.wait(), 5)
        assert not await host.drain()
        host.now += timedelta(seconds=11)
        recovered = await host.drain()
        assert recovered == [Outcome(check.occurrence_id, "delivered")]
    finally:
        resume.set()
        original = await task
    assert original == [Outcome(check.occurrence_id, "stale")]
    assert len(host.sent) == 1
    assert not await host.drain()


async def test_duplicate_workers_claim_each_occurrence_once(host: Host) -> None:
    scheduled = [await host.schedule(str(i)) for i in range(5)]
    host.now += MINUTE
    await asyncio.gather(*(host.drain() for _ in scheduled))
    # A scan skips work while another worker holds the case lease.
    await host.drain()
    assert sorted(intent.occurrence_id for intent in host.sent) == sorted(
        check.occurrence_id for check in scheduled
    )
    assert sorted(view.check.id for view in host.observations) == sorted(c.id for c in scheduled)
    assert not await host.drain()


@pytest.mark.parametrize("expired", [False, True])
async def test_a_failing_check_does_not_monopolize_a_small_batch(host: Host, expired: bool) -> None:
    earlier = await host.schedule()
    later = await host.assistant.schedule(
        OWNER,
        request_id="later",
        when=START + MINUTE + timedelta(seconds=1),
        timezone="UTC",
        condition="Check again",
    )
    host.now = later.due_at

    async def evaluate(view: CheckView) -> Decision:
        if view.check == earlier:
            if expired:
                host.now += MINUTE
            raise ConnectionError
        return SILENT

    first = await host.drain(evaluate=evaluate, limit=1)
    assert first == [
        Outcome(earlier.occurrence_id, "stale")
        if expired
        else Outcome(earlier.occurrence_id, "retry", "ConnectionError")
    ]
    host.now += MINUTE
    second = await host.drain(evaluate=evaluate, limit=1)
    assert second == [Outcome(later.occurrence_id, "silent")]


async def test_requeue_after_confirmed_non_delivery_yields_to_other_overdue_work(
    host: Host,
) -> None:
    earlier = await host.schedule()
    later = await host.assistant.schedule(
        NEIGHBOR, request_id="later", when=START + 2 * MINUTE, timezone="UTC", condition="Due"
    )
    host.now = later.due_at

    first = await host.drain(deliver=uncertain, limit=1)
    assert first == [Outcome(earlier.occurrence_id, "uncertain")]
    (held,) = await host.assistant.unresolved(OWNER)
    await host.open().reconcile(OWNER, held, delivered=False)
    second = await host.drain(limit=1)
    assert second == [Outcome(later.occurrence_id, "denied")]
    host.authorizations.clear()
    last = await host.drain()
    assert last == [Outcome(earlier.occurrence_id, "delivered")]
    assert host.authorizations == [None, NOTIFY]
    (sent,) = host.sent
    assert sent.attempt_id != held.attempt_id and sent.occurrence_id == held.occurrence_id


async def test_clock_rollback_cannot_restore_an_expired_turn_after_a_check_edit(host: Host) -> None:
    check = await host.schedule()

    async def respond(call: ModelCall) -> ModelStep:
        host.now += timedelta(seconds=11)
        await host.open().cancel(OWNER, check.id, check.revision)
        host.now -= timedelta(seconds=2)
        return ModelStep(output=[assistant_message("The check is still pending.")])

    with pytest.raises(Conflict):
        await host.assistant.run(
            "Is the check pending?",
            model=ScriptedModel([ModelStep.respond(respond)]),
            scope=OWNER,
            channel="chat",
            request_id="question",
        )
    assert not await host.assistant.history(OWNER, "chat")
    assert (await host.assistant.checks(OWNER))[0].state == "cancelled"


async def test_pre_send_failure_defers_without_starving_other_work(host: Host) -> None:
    scheduled = [await host.schedule(str(i)) for i in range(2)]
    host.now += MINUTE

    async def evaluate(view: CheckView) -> Decision:
        if view.check == scheduled[0]:
            raise ConnectionError("private observation details")
        return SILENT

    outcomes = await host.drain(evaluate=evaluate)
    assert Outcome(scheduled[0].occurrence_id, "retry", "ConnectionError") in outcomes
    assert Outcome(scheduled[1].occurrence_id, "silent") in outcomes
    assert not host.sent
    fresh = await host.assistant.schedule(
        OWNER,
        request_id="fresh",
        when=host.now + timedelta(seconds=30),
        timezone="UTC",
        condition="Check the connection",
    )
    assert not await host.drain()
    host.now = fresh.due_at
    deliveries = await host.drain()
    assert deliveries == [
        Outcome(fresh.occurrence_id, "delivered"),
        Outcome(scheduled[0].occurrence_id, "delivered"),
    ]


async def test_held_delivery_discovery_lists_each_owner_once_without_payloads(host: Host) -> None:
    for scope, request in ((OWNER, "one"), (NEIGHBOR, "one"), (OWNER, "two")):
        await host.assistant.schedule(
            scope, request_id=request, when=START + MINUTE, timezone="UTC", condition="private"
        )
    host.now += MINUTE

    async def authorize(
        scope: Scope, check: Check, decision: Decision | Observation | None
    ) -> bool:
        return scope in (OWNER, NEIGHBOR)

    outcomes = await host.drain(authorize=authorize, deliver=uncertain)
    assert [o.state for o in outcomes] == ["uncertain"] * 3
    scopes = await host.open().unresolved_scopes()
    assert scopes == [NEIGHBOR, OWNER]
    for held in await host.assistant.unresolved(OWNER):
        await host.assistant.reconcile(OWNER, held, delivered=True)
    remaining = await host.open().unresolved_scopes()
    assert remaining == [NEIGHBOR]


@pytest.mark.parametrize("field", ["owner", "attempt", "condition", "future_revision"])
async def test_restored_delivery_must_match_its_row(host: Host, field: str) -> None:
    await host.schedule()
    host.now += MINUTE

    await host.drain(deliver=uncertain)
    (held,) = await host.assistant.unresolved(OWNER)
    data = held.model_dump(mode="json")
    if field == "owner":
        data["scope"] = NEIGHBOR.model_dump()
    elif field == "attempt":
        data["attempt_id"] = "other"
    elif field == "future_revision":
        data["case_revision"] = held.case_revision + 1
    else:
        data["check"]["condition"] = "stored-marker"
    with closing(sqlite3.connect(host.path)) as db, db:
        db.execute("UPDATE checks SET delivery=?", (json.dumps(data),))

    scopes = await host.open().unresolved_scopes()
    assert scopes == [OWNER]
    with pytest.raises(sqlite3.DatabaseError) as caught:
        await host.open().unresolved(OWNER)
    assert "stored-marker" not in str(caught.value)
    with pytest.raises(sqlite3.DatabaseError):
        await host.open().reconcile(OWNER, held, delivered=True)
    assert (await host.assistant.checks(OWNER))[0].state == "uncertain"


async def test_pending_check_cannot_overwrite_a_restored_reservation(host: Host) -> None:
    check = await host.schedule()
    host.now += MINUTE

    await host.drain(deliver=uncertain)
    (held,) = await host.assistant.unresolved(OWNER)
    with closing(sqlite3.connect(host.path)) as db, db:
        db.execute("UPDATE checks SET state='pending'")
    host.authorizations.clear()
    with pytest.raises(sqlite3.DatabaseError):
        await host.drain()
    with pytest.raises(sqlite3.DatabaseError):
        await host.assistant.cancel(OWNER, check.id, check.revision)
    assert not host.authorizations and not host.sent
    with closing(sqlite3.connect(host.path)) as db, db:
        db.execute("UPDATE checks SET state='uncertain'")
    unresolved = await host.open().unresolved(OWNER)
    assert unresolved == [held]


@pytest.mark.parametrize("record", ["check", "profile", "missing_profile", "future_turn"])
async def test_invalid_revision_prevents_reserving_a_send(host: Host, record: str) -> None:
    await host.schedule()
    if record == "future_turn":
        await reply(host.assistant)
    with closing(sqlite3.connect(host.path)) as db, db:
        if record == "check":
            db.execute("UPDATE checks SET revision=0")
        elif record == "missing_profile":
            db.execute("DELETE FROM people")
        elif record == "future_turn":
            db.execute("UPDATE cases SET seq=0")
        else:
            db.execute("UPDATE people SET profile=?", ('{"revision":-1,"notes":{}}',))
    host.now += MINUTE
    with pytest.raises(sqlite3.DatabaseError):
        await host.drain()
    assert not host.authorizations and not host.sent


async def test_invalid_stored_note_stops_worker_before_evaluation(host: Host) -> None:
    await reply(host.assistant)
    await host.schedule()
    with closing(sqlite3.connect(host.path)) as db, db:
        db.execute("UPDATE turns SET note=?", ("x" * 2049,))
    host.now += MINUTE
    (outcome,) = await host.drain()
    assert outcome.state == "retry" and outcome.error_type == "DatabaseError"
    assert not host.observations and not host.sent


async def test_cancellation_after_dispatch_holds_the_send_for_reconciliation(host: Host) -> None:
    check = await host.schedule()
    host.now = check.due_at
    started = asyncio.Event()

    async def deliver(intent: Delivery) -> DeliveryResult:
        host.sent.append(intent)
        started.set()
        await asyncio.Event().wait()
        raise AssertionError("Expected cancellation")

    task = asyncio.create_task(host.drain(deliver=deliver))
    try:
        await asyncio.wait_for(started.wait(), timeout=10)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    (current,) = await host.open().checks(OWNER)
    assert current.state == "uncertain"
    assert not await host.drain()
    assert len(host.sent) == 1
    assert await host.open().unresolved(OWNER) == host.sent


@pytest.mark.parametrize("confirmed", [True, False])
async def test_unknown_send_requires_explicit_reconciliation(host: Host, confirmed: bool) -> None:
    check = await host.schedule()
    host.now += MINUTE

    async def ambiguous(intent: Delivery) -> DeliveryResult:
        if confirmed:
            host.sent.append(intent)
        raise TimeoutError("response lost")

    outcomes = await host.drain(deliver=ambiguous)
    assert outcomes == [Outcome(check.occurrence_id, "uncertain", "TimeoutError")]
    host.now += timedelta(days=1)
    assert not await host.drain()
    assert not await host.open().unresolved(NEIGHBOR)
    (held,) = await host.open().unresolved(OWNER)
    assert held.occurrence_id == check.occurrence_id
    altered = held.model_copy(update={"case_revision": held.case_revision + 1})
    with pytest.raises(Conflict):
        await host.open().reconcile(OWNER, altered, delivered=confirmed)
    with pytest.raises(Conflict):
        await host.open().reconcile(NEIGHBOR, held, delivered=confirmed)
    await host.open().reconcile(OWNER, held, delivered=confirmed)
    with pytest.raises(Conflict):
        await host.open().reconcile(OWNER, held, delivered=confirmed)
    await host.drain()
    assert [sent.occurrence_id for sent in host.sent] == [held.occurrence_id]
    assert not await host.open().unresolved(OWNER)
    assert not await host.drain()


@pytest.mark.parametrize("cancel", [False, True])
async def test_abandoned_send_cannot_overwrite_the_replacement_attempt(
    host: Host, cancel: bool
) -> None:
    check = await host.schedule()
    host.now += MINUTE

    async def slow(original: Delivery) -> DeliveryResult:
        assert not await host.open().unresolved(OWNER)
        host.now += timedelta(seconds=11)
        (held,) = await host.open().unresolved(OWNER)
        assert original == held
        await host.open().reconcile(OWNER, held, delivered=False)
        replacement = await host.drain()
        assert replacement == [Outcome(check.occurrence_id, "delivered")]
        if cancel:
            raise asyncio.CancelledError
        return "uncertain"

    with pytest.raises(asyncio.CancelledError if cancel else Conflict):
        await host.drain(deliver=slow)
    assert len(host.sent) == 1
    assert not await host.open().unresolved(OWNER)
    checks = await host.open().checks(OWNER)
    assert checks[0].state == "delivered"


async def test_requeue_waits_for_the_active_turn_to_finish(host: Host) -> None:
    check = await host.schedule()
    host.now += MINUTE

    await host.drain(deliver=uncertain)
    (held,) = await host.open().unresolved(OWNER)

    async def answer(call: ModelCall) -> ModelStep:
        with pytest.raises(Busy):
            await host.open().reconcile(OWNER, held, delivered=False)
        return ModelStep(output=[assistant_message("No pending checks")])

    model = ScriptedModel([ModelStep.respond(answer)])
    await host.assistant.run("Checks?", model=model, scope=OWNER, channel="chat", request_id="ask")
    await host.open().reconcile(OWNER, held, delivered=False)
    retry = await host.drain()
    assert retry == [Outcome(check.occurrence_id, "delivered")]


async def test_reconciliation_cannot_revive_an_unanswered_check_after_a_reply(host: Host) -> None:
    await host.schedule(unanswered=True)
    host.now += MINUTE

    await host.drain(deliver=uncertain)
    await reply(host.assistant)
    (held,) = await host.open().unresolved(OWNER)
    await host.open().reconcile(OWNER, held, delivered=False)
    assert not await host.drain()
    assert (await host.assistant.checks(OWNER))[0].state == "superseded"
