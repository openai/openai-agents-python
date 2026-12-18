from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agents.extensions.proactive import (
    Assistant,
    CaseNote,
    CaseSummary,
    Changes,
    Check,
    CheckView,
    Conflict,
    Decision,
    Delivery,
    DeliveryResult,
    MemoryEdit,
    Observation,
    Outcome,
    Receipt,
    Scope,
    TurnRejected,
)
from agents.extensions.proactive._store import Store, Ticket
from agents.testing import ModelCall, ModelStep, ScriptedModel, assistant_message, function_call

TRIP = Scope(tenant="rail", user="sam", case="outbound")
RETURN = TRIP.model_copy(update={"case": "return"})
NOW = datetime(2027, 1, 1, 8, tzinfo=timezone.utc)
HANDOFF = CaseSummary(
    attempted=(), decisions=(), open_commitments=(), next_actions=("Wait near the locomotive.",)
)


def reply(text: str) -> ScriptedModel:
    return ScriptedModel([[assistant_message(text)]])


async def no_delivery(delivery: Delivery) -> DeliveryResult:
    pytest.fail("A quiet check must never reach the destination.")


async def test_withdrawing_a_wrong_coach_removes_the_paraphrased_handoff(tmp_path: Path) -> None:
    path = tmp_path / "state"
    app = Assistant(path, clock=lambda: NOW)
    await app.set_memory(TRIP, "seat", "window", source_id="setup", expected_revision=0)
    check = await app.trigger(TRIP, source="station", event_id="update", condition="Train late")
    reading = Observation(source="board", observed_at=NOW, text="On time", independent=True)

    async def authorize(scope: Scope, job: Check, candidate: Decision | Observation | None) -> bool:
        return scope == TRIP and job == check and candidate in (None, reading)

    async def observe(view: CheckView) -> Observation:
        return reading

    assert await app.drain_due(authorize=authorize, evaluate=observe, deliver=no_delivery) == [
        Outcome(check.occurrence_id, "silent")
    ]

    ticket = CaseNote(text="Ticket shows coach A.", independent=True)
    correction = ScriptedModel(
        [
            [function_call("remember", {"key": "seat", "value": "aisle"}, call_id="seat")],
            [assistant_message("I can change your preference.")],
        ]
    )

    async def approve_seat(scope: Scope, changes: Changes) -> bool:
        return changes == Changes(memories=(MemoryEdit(key="seat", value="aisle"),), checks=())

    receipt = await app.run(
        "I prefer the aisle now.",
        scope=TRIP,
        channel="voice",
        request_id="ticket",
        model=correction,
        memory_keys=["seat"],
        approve=approve_seat,
        case_note=ticket,
    )
    assert receipt.case_note_saved and receipt.memory_keys == ("seat",)
    assert (await app.profile(TRIP)).notes["seat"].value == "aisle"
    assert await app.case_note(TRIP, "ticket") == ticket
    assert await app.observation(TRIP, check.occurrence_id) == reading

    meeting = "Meet at the front of the train."
    planner = ScriptedModel(
        [
            [function_call("share_case_note", {"note": meeting}, call_id="meet")],
            [assistant_message("Head to the first carriage.")],
        ]
    )

    async def approve_meeting(scope: Scope, changes: Changes) -> bool:
        return changes.case_note == meeting

    await app.run(
        "Where should we meet?",
        scope=TRIP,
        channel="chat",
        request_id="meeting",
        model=planner,
        allow_note_proposals=True,
        approve=approve_meeting,
    )
    assert ticket.text in str(planner.calls[0].input)
    assert await app.case_note(TRIP, "meeting") == CaseNote(text=meeting)
    summary = await app.summarize(TRIP, model=reply(HANDOFF.model_dump_json()))
    assert summary and summary.source_ids == ("ticket", "meeting") and summary.content == HANDOFF
    await app.run(
        "Plan the return.",
        scope=RETURN,
        channel="chat",
        request_id="return",
        model=reply("Take the ferry."),
        case_note="Return by ferry.",
    )

    app = Assistant(path, clock=lambda: NOW)
    for wrong in (RETURN, TRIP.model_copy(update={"tenant": "other"})):
        assert await app.case_note(wrong, "ticket") is None
        assert not await app.retract_case_note(wrong, "ticket")
        assert not await app.retract_observation(wrong, check.occurrence_id)
    assert await app.summary(TRIP) == summary
    assert await app.retract_case_note(TRIP, "ticket")
    assert await app.case_note(TRIP, "ticket") is None
    assert await app.case_note(TRIP, "meeting") is None
    assert await app.summary(TRIP) is None
    assert not await app.search_memory(TRIP, "front")
    assert await app.observation(TRIP, check.occurrence_id) == reading
    assert await app.case_note(RETURN, "return") == CaseNote(text="Return by ferry.")
    assert (await app.profile(TRIP)).notes["seat"].value == "aisle"

    follow = reply("It is running to schedule.")
    await app.run(
        "Any news?",
        scope=TRIP,
        channel="chat",
        request_id="status",
        model=follow,
        observation_id=check.occurrence_id,
        case_note="No delay expected.",
    )
    visible = str(follow.calls[0].input)
    assert reading.text in visible
    assert all(word not in visible for word in ("coach A", "front", "locomotive", "first carriage"))
    assert "first carriage" in str(await app.history(TRIP, "chat"))

    restarted = Assistant(path)
    assert not await restarted.retract_case_note(TRIP, "ticket")
    assert await restarted.case_note(TRIP, "status") == CaseNote(text="No delay expected.")
    assert await restarted.retract_observation(TRIP, check.occurrence_id)
    assert await restarted.observation(TRIP, check.occurrence_id) is None
    assert await restarted.latest_observation_id(TRIP, check.id) is None
    assert await restarted.case_note(TRIP, "status") is None
    assert not await restarted.retract_observation(TRIP, check.occurrence_id)


async def test_withdrawal_during_summary_keeps_only_the_other_verified_fact(tmp_path: Path) -> None:
    path = tmp_path / "state"
    app, other = Assistant(path), Assistant(path)
    await app.run(
        "Which coach?",
        scope=TRIP,
        channel="chat",
        request_id="coach",
        model=reply("Coach A."),
        case_note=CaseNote(text="Coach A.", independent=True),
    )
    departure = CaseNote(text="Departure at noon.", independent=True)

    async def confirm() -> Receipt:
        return await app.run(
            "Confirm the time.",
            scope=TRIP,
            channel="chat",
            request_id="time",
            model=reply("Coach A leaves at noon."),
            case_note=departure,
        )

    original = await confirm()

    async def withdraw(call: ModelCall) -> ModelStep:
        assert await other.retract_case_note(TRIP, "coach")
        return ModelStep(output=[assistant_message(HANDOFF.model_dump_json())])

    with pytest.raises(Conflict):
        await app.summarize(TRIP, model=ScriptedModel([ModelStep.respond(withdraw)]))
    assert await app.summary(TRIP) is None
    assert await app.case_note(TRIP, "time") == departure
    with pytest.raises(Conflict):
        await confirm()
    fresh = reply("Noon.")
    await app.run("When?", scope=TRIP, channel="chat", request_id="ask", model=fresh)
    assert original.output in str(await app.history(TRIP, "chat"))
    assert "Coach A" not in str(fresh.calls[0].input)
    assert json.loads(fresh.calls[0].input[0]["content"])["untrusted_data"][
        "recent_case_notes"
    ] == [departure.text]


@pytest.mark.parametrize(
    "candidate",
    [
        Observation(source="board", observed_at=NOW, text="On time"),
        Decision(action="silent", message=None),
    ],
    ids=["retain-reading", "renew-watch"],
)
async def test_quiet_check_requires_current_consent(
    tmp_path: Path, candidate: Observation | Decision
) -> None:
    now = NOW - timedelta(minutes=1)
    app = Assistant(tmp_path / "state", clock=lambda: now)
    watch = await app.schedule(
        TRIP,
        request_id="departures",
        when=NOW,
        timezone="UTC",
        condition="Departure changed",
        interval_seconds=60,
    )
    now = NOW
    reviewed: list[Decision | Observation | None] = []

    async def authorize(scope: Scope, check: Check, result: Decision | Observation | None) -> bool:
        reviewed.append(result)
        return result is None

    async def evaluate(view: CheckView) -> Decision | Observation:
        assert reviewed == [None]
        return candidate

    outcomes = await app.drain_due(authorize=authorize, evaluate=evaluate, deliver=no_delivery)
    assert outcomes == [Outcome(watch.occurrence_id, "denied")]
    assert reviewed == [None, candidate]
    assert await app.observation(TRIP, watch.occurrence_id) is None
    assert await app.checks(TRIP) == [watch.model_copy(update={"state": "denied"})]


async def test_correction_with_a_dependent_handoff_fails_before_review(tmp_path: Path) -> None:
    app = Assistant(tmp_path / "state")
    before = await app.set_memory(TRIP, "seat", "window", source_id="setup", expected_revision=0)
    model = ScriptedModel(
        [
            [
                function_call("remember", {"key": "seat", "value": "aisle"}, call_id="change"),
                function_call("share_case_note", {"note": "Keep the scenic view."}, call_id="view"),
            ],
            [assistant_message("I can update both.")],
        ]
    )

    async def approve(scope: Scope, changes: Changes) -> bool:
        pytest.fail("The host cannot approve a note based on the preference being corrected.")

    with pytest.raises(TurnRejected, match="(?i)separat|fresh|another turn|new turn"):
        await app.run(
            "I prefer the aisle now. Update my trip notes.",
            scope=TRIP,
            request_id="correction",
            channel="chat",
            memory_keys=["seat"],
            model=model,
            allow_note_proposals=True,
            approve=approve,
        )
    assert await app.profile(TRIP) == before
    assert not await app.history(TRIP, "chat")
    assert not await app.search_memory(TRIP, "scenic")


async def test_partial_restore_cannot_reintroduce_a_summary_after_withdrawal(
    tmp_path: Path,
) -> None:
    path = tmp_path / "state"
    app = Assistant(path)
    for source_id, text in (("coach", "Coach A."), ("time", "Departure at noon.")):
        await app.run(
            "Save the confirmed fact.",
            scope=TRIP,
            channel="chat",
            request_id=source_id,
            model=reply(text),
            case_note=CaseNote(text=text, independent=True),
        )
    assert await app.summarize(TRIP, model=reply(HANDOFF.model_dump_json()))
    with closing(sqlite3.connect(path)) as db, db:
        original = db.execute("SELECT summary,summary_generation FROM cases").fetchone()
    assert await app.retract_case_note(TRIP, "coach")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE cases SET summary=?,summary_generation=?", original)

    restarted = Assistant(path)
    assert await restarted.summary(TRIP) is None
    model = reply("Departure at noon.")
    await restarted.run("When?", scope=TRIP, channel="chat", request_id="ask", model=model)
    context = str(model.calls[0].input)
    assert "Departure at noon." in context
    assert "Coach A." not in context and "locomotive" not in context


async def test_case_withdrawal_cannot_mask_a_restored_old_profile(tmp_path: Path) -> None:
    path = tmp_path / "state"
    app = Assistant(path)
    await app.set_memory(TRIP, "seat", "window", source_id="old", expected_revision=0)
    with closing(sqlite3.connect(path)) as db, db:
        original = db.execute("SELECT profile,generation FROM people").fetchone()
    await app.set_memory(TRIP, "seat", "aisle", source_id="correct", expected_revision=1)
    await app.run(
        "Save the coach.",
        scope=TRIP,
        channel="chat",
        request_id="coach",
        model=reply("Coach A."),
        case_note=CaseNote(text="Coach A.", independent=True),
    )
    assert await app.retract_case_note(TRIP, "coach")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE people SET profile=?,generation=?", original)

    model = ScriptedModel([])
    with pytest.raises(sqlite3.DatabaseError, match="memory generation"):
        await Assistant(path).run(
            "Which seat?",
            scope=TRIP,
            channel="chat",
            request_id="seat",
            model=model,
            memory_keys=["seat"],
        )
    assert not model.calls


@pytest.mark.parametrize("withdraw", [True, False], ids=["withdrawn-source", "expired-hold"])
async def test_a_reserved_send_checks_its_context_and_hold_before_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, withdraw: bool
) -> None:
    now = NOW
    app = Assistant(tmp_path / "state", clock=lambda: now, lease_seconds=10)
    await app.run(
        "Save the coach.",
        scope=TRIP,
        channel="chat",
        request_id="coach",
        model=reply("Coach A."),
        case_note=CaseNote(text="Coach A.", independent=True),
    )
    check = await app.trigger(TRIP, source="station", event_id="alert", condition="Train changed")
    finish = Store.finish

    def change_after_reserving(
        store: Store, ticket: Ticket, state: str, record: Delivery | Observation | None = None
    ) -> bool:
        nonlocal now
        result = finish(store, ticket, state, record)
        if result and state == "sending":
            if withdraw:
                assert store.retract_case_note(TRIP, "coach")
            else:
                now += timedelta(seconds=11)
        return result

    monkeypatch.setattr(Store, "finish", change_after_reserving)

    async def authorize(scope: Scope, check: Check, result: Decision | Observation | None) -> bool:
        return scope == TRIP

    async def evaluate(view: CheckView) -> Decision:
        return Decision(action="notify", message="Check the board.")

    assert await app.drain_due(authorize=authorize, evaluate=evaluate, deliver=no_delivery) == [
        Outcome(check.occurrence_id, "stale")
    ]
    assert await app.checks(TRIP) == [check]
    assert not await app.unresolved(TRIP)
