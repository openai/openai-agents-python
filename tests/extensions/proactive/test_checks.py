from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import traceback
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pytest
from pydantic import ValidationError

from agents import Agent
from agents.extensions.proactive import (
    Assistant,
    Busy,
    CaseSummary,
    Changes,
    Check,
    CheckView,
    Conflict,
    Decision,
    Delivery,
    DeliveryResult,
    Outcome,
    Scope,
    _store,
    decide,
)
from agents.extensions.proactive._store import Store, Ticket
from agents.testing import ModelCall, ModelStep, ScriptedModel, assistant_message, function_call
from tests.extensions.proactive.test_turns import assert_redacted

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
        self.authorizations: list[Decision | None] = []
        self.observations: list[CheckView] = []
        self.assistant = self.open()

    def open(self) -> Assistant:
        return Assistant(self.path, clock=lambda: self.now, lease_seconds=10)

    async def schedule(self, name: str = "check", *, unanswered: bool = False) -> Check:
        return await self.assistant.schedule(
            OWNER,
            request_id=name,
            when=START + MINUTE,
            timezone="UTC",
            condition="Still offline",
            supersede_on_reply=unanswered,
        )

    async def authorize(self, scope: Scope, check: Check, decision: Decision | None) -> bool:
        self.authorizations.append(decision)
        return scope == OWNER

    async def evaluate(self, view: CheckView) -> Decision:
        self.observations.append(view)
        return NOTIFY

    async def deliver(self, delivery: Delivery) -> DeliveryResult:
        self.sent.append(delivery)
        return "delivered"

    async def drain(self) -> list[Outcome]:
        return await self.open().drain_due(
            authorize=self.authorize,
            evaluate=self.evaluate,
            deliver=self.deliver,
        )


@pytest.fixture
def host(tmp_path: Path) -> Host:
    return Host(tmp_path / "state")


async def reply(assistant: Assistant, note: str = "Updated") -> None:
    await assistant.run(
        Agent(name="Chat", model=ScriptedModel([[assistant_message("Thanks")]])),
        "private reply",
        scope=OWNER,
        channel="chat",
        request_id="incoming",
        case_note=note,
    )


@pytest.mark.parametrize("change", ["none", "reply", "invalid_summary"])
async def test_cancellation_before_dispatch_preserves_pending_work(
    host: Host, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    check = await host.schedule(unanswered=True)
    host.now += MINUTE
    replied = change == "reply"
    invalid = change == "invalid_summary"
    if invalid:
        with closing(sqlite3.connect(host.path)) as db, db:
            db.execute("UPDATE cases SET summary=?", ('{"invalid":"summary-marker"}',))
    reserved, proceed = threading.Event(), threading.Event()
    finish = Store.finish

    def pause(store: Store, ticket: Ticket, state: str, delivery: Delivery | None = None) -> bool:
        result = finish(store, ticket, state, delivery)
        assert result and state == ("retry" if invalid else "sending")
        reserved.set()
        released = proceed.wait(timeout=8)
        assert released
        return result

    with monkeypatch.context() as patch:
        patch.setattr(Store, "finish", pause)
        task = asyncio.create_task(host.drain())
        try:
            ready = await asyncio.to_thread(reserved.wait, 5)
            assert ready
            if replied:
                await reply(host.open())
            task.cancel()
            await asyncio.sleep(0)
        finally:
            proceed.set()
        with pytest.raises(asyncio.CancelledError) as caught:
            await task
        assert_redacted(caught.value, "summary-marker")
    assert not host.sent
    checks = await host.open().checks(OWNER)
    assert checks[0].state == ("superseded" if replied else "pending")
    if invalid:
        with closing(sqlite3.connect(host.path)) as db, db:
            db.execute("UPDATE cases SET summary=NULL")
        host.now += MINUTE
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
    early = await host.drain()
    assert early == []
    host.now += MINUTE
    due = await host.drain()
    assert due == [Outcome(updated.occurrence_id, "delivered")]
    assert host.observations[0].recent_notes == ("Updated",)
    assert host.sent[0].occurrence_id == updated.occurrence_id
    repeat = await host.drain()
    assert repeat == []
    replay = await host.schedule()
    assert replay.state == "delivered"


async def test_all_check_tools_see_proposals_in_one_turn(host: Host) -> None:
    existing = await host.schedule()
    other = await host.schedule("other")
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
                )
            ],
            [function_call("list_checks", {}, call_id="read")],
            [assistant_message("Proposed the change.")],
        ]
    )

    async def approve(scope: Scope, changes: Changes) -> bool:
        assert not changes.memories
        assert [c.revision for c in changes.checks] == [2, 2]
        saved = await host.open().checks(scope)
        assert all(c.revision == 1 for c in saved)
        return True

    await host.assistant.run(
        Agent(name="Chat", model=model),
        "Change the reminders",
        scope=OWNER,
        channel="chat",
        request_id="edit",
        approve=approve,
    )
    listed = json.loads(model.calls[-1].input[-1]["output"])
    saved = await host.open().checks(OWNER)
    assert listed == [c.model_dump(mode="json") for c in saved if c.state == "pending"]
    host.now += MINUTE
    early = await host.drain()
    assert not early
    host.now += 8 * MINUTE
    due = await host.drain()
    assert due == [Outcome(f"{existing.id}:2", "delivered")]


@pytest.mark.parametrize("reschedule", [False, True])
@pytest.mark.parametrize("during_write", [False, True])
async def test_expired_deadline_rolls_back_the_entire_approved_turn(
    host: Host, reschedule: bool, during_write: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = await host.assistant.set_memory(
        OWNER, "private", "profile-marker", source_id="initial", expected_revision=0
    )
    original = await host.schedule(unanswered=True)
    when = (host.now + timedelta(seconds=2)).isoformat()
    change = (
        function_call(
            "reschedule_check",
            {"check_id": original.id, "revision": 1, "when": when, "timezone": "UTC"},
            call_id="time",
        )
        if reschedule
        else function_call(
            "schedule_check",
            {"when": when, "timezone": "UTC", "condition": "Check", "supersede_on_reply": False},
            call_id="time",
        )
    )
    later = function_call(
        "schedule_check",
        {
            "when": (host.now + MINUTE).isoformat(),
            "timezone": "UTC",
            "condition": "Later",
            "supersede_on_reply": False,
        },
        call_id="later",
    )
    model = ScriptedModel(
        [
            [function_call("remember", {"key": "tone", "value": "brief"}, call_id="memory")],
            [change, later],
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

    with pytest.raises(ValueError, match="future") as error:
        await host.assistant.run(
            Agent(name="Chat", model=model),
            "Remind me",
            scope=OWNER,
            channel="chat",
            request_id="edit",
            memory_keys=["tone"],
            approve=approve,
        )
    assert_redacted(error.value, "profile-marker")
    assert_redacted(error.value, "Remind me")
    checks = await host.open().checks(OWNER)
    assert checks == [original]
    history = await host.open().history(OWNER, "chat")
    assert not history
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

    outcomes = await host.open().drain_due(
        authorize=host.authorize,
        evaluate=evaluate,
        deliver=host.deliver,
    )
    (call,) = model.calls
    assert call.output_schema and not call.tools and not call.handoffs
    assert len(call.input) == 1 and "private reply" not in str(call.input)
    observed = json.loads(call.input[0]["content"])
    assert observed["preferences"] == {"tone": "brief"}
    assert "private-marker" not in str(call.input)
    assert observed["facts"] == {"service": "offline"}
    assert observed["recent_case_notes"] == ["Test failed"]
    if action == "silent":
        assert host.authorizations == [None] and not host.sent
        assert outcomes == [Outcome(check.occurrence_id, "silent")]
    else:
        assert host.authorizations == [None, Decision.model_validate(answer)]
        assert len(host.sent) == 1 and host.sent[0].decision.action == action
        assert outcomes == [Outcome(check.occurrence_id, "delivered")]
    assert await host.assistant.history(OWNER, "chat") == before
    repeat = await host.drain()
    assert repeat == []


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
    check = await host.schedule()
    host.now += MINUTE

    async def authorize(scope: Scope, job: Check, decision: Decision | None) -> bool:
        if revoke_after_review and decision is None:
            return True
        await host.open().set_memory(
            scope, "contact", "none", source_id="revoked", expected_revision=0
        )
        return False

    outcomes = await host.open().drain_due(
        authorize=authorize,
        evaluate=host.evaluate,
        deliver=host.deliver,
    )
    assert outcomes == [Outcome(check.occurrence_id, "denied")]
    assert len(host.observations) == int(revoke_after_review)
    assert not host.sent
    repeat = await host.drain()
    assert not repeat


async def test_denial_cannot_close_a_replacement_revision(host: Host) -> None:
    check = await host.schedule()
    host.now += MINUTE

    async def revoke(scope: Scope, job: Check, decision: Decision | None) -> bool:
        await host.open().reschedule(
            scope, job.id, job.revision, when=host.now + MINUTE, timezone="UTC"
        )
        return False

    outcomes = await host.open().drain_due(
        authorize=revoke, evaluate=host.evaluate, deliver=host.deliver
    )
    assert outcomes == [Outcome(check.occurrence_id, "stale")]
    (current,) = await host.assistant.checks(OWNER)
    assert current.revision == 2 and current.state == "pending"


@pytest.mark.parametrize("phase", ["read", "evaluate", "decide", "notify", "deliver"])
async def test_cancelled_worker_stops_after_a_callback_returns(host: Host, phase: str) -> None:
    first = await host.schedule()
    second = await host.schedule("second")
    host.now += MINUTE
    started = asyncio.Event()

    async def wait_for_stop(at: str) -> None:
        if at == phase and not started.is_set():
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return

    async def authorize(scope: Scope, check: Check, decision: Decision | None) -> bool:
        await wait_for_stop("read" if decision is None else "notify")
        return await host.authorize(scope, check, decision)

    async def respond(call: ModelCall) -> ModelStep:
        await wait_for_stop("decide")
        return ModelStep(output=[assistant_message(NOTIFY.model_dump_json())])

    async def evaluate(view: CheckView) -> Decision:
        await wait_for_stop("evaluate")
        if phase == "decide":
            model = ScriptedModel([ModelStep.respond(respond)])
            return await decide(view, facts={"online": False}, model=model)
        return NOTIFY

    async def deliver(intent: Delivery) -> DeliveryResult:
        result = await host.deliver(intent)
        await wait_for_stop("deliver")
        return result

    task = asyncio.create_task(
        host.assistant.drain_due(authorize=authorize, evaluate=evaluate, deliver=deliver)
    )
    await asyncio.wait_for(started.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(host.sent) == int(phase == "deliver")
    unresolved = await host.open().unresolved(OWNER)
    assert not unresolved
    await host.drain()
    assert sorted(d.occurrence_id for d in host.sent) == sorted(
        [first.occurrence_id, second.occurrence_id]
    )
    checks = await host.open().checks(OWNER)
    assert all(check.state == "delivered" for check in checks)


async def test_cancel_during_evaluation_discards_the_proposal_before_authorization(
    host: Host,
) -> None:
    check = await host.schedule()
    host.now = check.due_at

    async def evaluate(view: CheckView) -> Decision:
        await host.open().cancel(view.scope, check.id, check.revision)
        return Decision(action="request_approval", message="Obsolete proposal")

    outcomes = await host.open().drain_due(
        authorize=host.authorize, evaluate=evaluate, deliver=host.deliver
    )
    assert outcomes == [Outcome(check.occurrence_id, "stale")]
    assert host.authorizations == [None]
    assert not host.sent
    (current,) = await host.open().checks(OWNER)
    assert current.state == "cancelled"


@pytest.mark.parametrize("phase", ["silent", "propose", "authorize", "retry"])
async def test_clock_rollback_leaves_the_check_pending(host: Host, phase: str) -> None:
    check = await host.schedule()
    host.now = check.due_at
    if phase == "retry":

        async def fail(view: CheckView) -> Decision:
            raise ConnectionError

        result = await host.open().drain_due(
            authorize=host.authorize, evaluate=fail, deliver=host.deliver
        )
        assert result == [Outcome(check.occurrence_id, "retry", "ConnectionError")]
        host.now += timedelta(seconds=30)
        host.authorizations.clear()
    eligible = host.now

    async def evaluate(view: CheckView) -> Decision:
        if phase != "authorize":
            host.now -= timedelta(seconds=1)
        return SILENT if phase == "silent" else NOTIFY

    async def authorize(scope: Scope, job: Check, decision: Decision | None) -> bool:
        if phase == "authorize" and decision is not None:
            host.now -= timedelta(seconds=1)
        return await host.authorize(scope, job, decision)

    outcomes = await host.open().drain_due(
        authorize=authorize, evaluate=evaluate, deliver=host.deliver
    )
    assert outcomes == [Outcome(check.occurrence_id, "stale")]
    assert host.authorizations == ([None, NOTIFY] if phase == "authorize" else [None])
    assert not host.sent
    early = await host.drain()
    assert not early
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

    async def authorize(scope: Scope, job: Check, decision: Decision | None) -> bool:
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

    result = await host.open().drain_due(
        authorize=authorize, evaluate=host.evaluate, deliver=host.deliver
    )
    assert result == [Outcome(check.occurrence_id, "stale")]
    assert not host.sent
    retry = await host.drain()
    if change in ("cancel", "reschedule"):
        assert not retry
    else:
        assert retry == [Outcome(check.occurrence_id, "delivered")]
        assert len(host.observations) == 2


async def test_active_foreground_turn_delays_due_scan_and_may_supersede_it(host: Host) -> None:
    await host.schedule(unanswered=True)
    host.now += MINUTE

    async def respond(call: ModelCall) -> ModelStep:
        during_turn = await host.drain()
        assert not during_turn
        assert not host.authorizations
        return ModelStep(output=[assistant_message("Okay")])

    await host.assistant.run(
        Agent(name="Chat", model=ScriptedModel([ModelStep.respond(respond)])),
        "reply",
        scope=OWNER,
        channel="chat",
        request_id="active",
    )
    after_turn = await host.drain()
    assert not after_turn
    assert (await host.assistant.checks(OWNER))[0].state == "superseded"


async def test_competing_workers_and_lease_recovery(host: Host) -> None:
    check = await host.schedule()
    host.now += MINUTE
    started = asyncio.Event()
    resume = asyncio.Event()

    async def delayed(view: CheckView) -> Decision:
        started.set()
        await resume.wait()
        return NOTIFY

    task = asyncio.create_task(
        host.open().drain_due(authorize=host.authorize, evaluate=delayed, deliver=host.deliver)
    )
    try:
        await asyncio.wait_for(started.wait(), 5)
        competing = await host.drain()
        assert competing == []
        host.now += timedelta(seconds=11)
        recovered = await host.drain()
        assert recovered == [Outcome(check.occurrence_id, "delivered")]
    finally:
        resume.set()
    original = await task
    assert original == [Outcome(check.occurrence_id, "stale")]
    assert len(host.sent) == 1
    repeat = await host.drain()
    assert not repeat


async def test_duplicate_workers_claim_each_occurrence_once(host: Host) -> None:
    scheduled = [await host.schedule(str(i)) for i in range(5)]
    host.now += MINUTE
    workers = [host.open() for _ in range(5)]
    await asyncio.gather(
        *(
            worker.drain_due(authorize=host.authorize, evaluate=host.evaluate, deliver=host.deliver)
            for worker in workers
        )
    )
    await host.drain()
    assert sorted(intent.occurrence_id for intent in host.sent) == sorted(
        check.occurrence_id for check in scheduled
    )
    assert len(host.observations) == len(scheduled)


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

    async def scan() -> list[Outcome]:
        return await host.open().drain_due(
            authorize=host.authorize, evaluate=evaluate, deliver=host.deliver, limit=1
        )

    first = await scan()
    assert first == [
        Outcome(earlier.occurrence_id, "stale")
        if expired
        else Outcome(earlier.occurrence_id, "retry", "ConnectionError")
    ]
    host.now += MINUTE
    second = await scan()
    assert second == [Outcome(later.occurrence_id, "silent")]


async def test_requeue_after_confirmed_non_delivery_yields_to_other_overdue_work(
    host: Host,
) -> None:
    earlier = await host.schedule()
    later = await host.assistant.schedule(
        NEIGHBOR, request_id="later", when=START + 2 * MINUTE, timezone="UTC", condition="Due"
    )
    host.now = later.due_at

    async def uncertain(intent: Delivery) -> DeliveryResult:
        return "uncertain"

    async def scan() -> list[Outcome]:
        return await host.open().drain_due(
            authorize=host.authorize, evaluate=host.evaluate, deliver=uncertain, limit=1
        )

    first = await scan()
    assert first == [Outcome(earlier.occurrence_id, "uncertain")]
    (held,) = await host.assistant.unresolved(OWNER)
    await host.open().reconcile(OWNER, held, delivered=False)
    second = await scan()
    assert second == [Outcome(later.occurrence_id, "denied")]
    last = await host.drain()
    assert last == [Outcome(earlier.occurrence_id, "delivered")]


async def test_clock_rollback_cannot_restore_an_expired_turn_after_a_check_edit(host: Host) -> None:
    check = await host.schedule()

    async def respond(call: ModelCall) -> ModelStep:
        host.now += timedelta(seconds=11)
        await host.open().cancel(OWNER, check.id, check.revision)
        host.now -= timedelta(seconds=2)
        return ModelStep(output=[assistant_message("The check is still pending.")])

    with pytest.raises(Conflict):
        await host.assistant.run(
            Agent(name="Chat", model=ScriptedModel([ModelStep.respond(respond)])),
            "Is the check pending?",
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

    outcomes = await host.open().drain_due(
        authorize=host.authorize, evaluate=evaluate, deliver=host.deliver
    )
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
    early = await host.drain()
    assert not early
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

    async def authorize(scope: Scope, check: Check, decision: Decision | None) -> bool:
        return scope in (OWNER, NEIGHBOR)

    async def uncertain(intent: Delivery) -> DeliveryResult:
        return "uncertain"

    outcomes = await host.open().drain_due(
        authorize=authorize, evaluate=host.evaluate, deliver=uncertain
    )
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

    async def hold(intent: Delivery) -> DeliveryResult:
        return "uncertain"

    await host.assistant.drain_due(authorize=host.authorize, evaluate=host.evaluate, deliver=hold)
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
    assert_redacted(caught.value, "stored-marker")
    with pytest.raises(sqlite3.DatabaseError):
        await host.open().reconcile(OWNER, held, delivered=True)
    assert (await host.assistant.checks(OWNER))[0].state == "uncertain"


async def test_pending_check_cannot_overwrite_a_restored_reservation(host: Host) -> None:
    check = await host.schedule()
    host.now += MINUTE

    async def hold(intent: Delivery) -> DeliveryResult:
        return "uncertain"

    await host.assistant.drain_due(authorize=host.authorize, evaluate=host.evaluate, deliver=hold)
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


async def test_repeated_cancellation_during_delivery_drops_the_message_and_holds_the_send(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    check = await host.schedule()
    host.now += MINUTE
    started = asyncio.Event()
    loop = asyncio.get_running_loop()
    settle = Store.settle

    async def deliver(intent: Delivery) -> DeliveryResult:
        host.sent.append(intent)
        started.set()
        await asyncio.Event().wait()
        raise AssertionError("Expected cancellation")

    def cancel_again(store: Store, ticket: Ticket, result: DeliveryResult) -> None:
        loop.call_soon_threadsafe(task.cancel)
        settle(store, ticket, result)

    monkeypatch.setattr(Store, "settle", cancel_again)
    task = asyncio.create_task(
        host.open().drain_due(authorize=host.authorize, evaluate=host.evaluate, deliver=deliver)
    )
    await asyncio.wait_for(started.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError) as caught:
        await task
    assert_redacted(caught.value, check.condition)
    error: BaseException | None = caught.value
    while error is not None:
        for frame, _ in traceback.walk_tb(error.__traceback__):
            assert frame.f_code is not deliver.__code__
        error = error.__context__

    checks = await host.open().checks(OWNER)
    assert checks[0].state == "uncertain"
    repeated = await host.drain()
    assert not repeated
    assert len(host.sent) == 1
    unresolved = await host.open().unresolved(OWNER)
    assert unresolved == host.sent


@pytest.mark.parametrize("confirmed", [True, False])
async def test_unknown_send_requires_explicit_reconciliation(host: Host, confirmed: bool) -> None:
    check = await host.schedule()
    host.now += MINUTE

    async def ambiguous(intent: Delivery) -> DeliveryResult:
        if confirmed:
            host.sent.append(intent)
        raise TimeoutError("response lost")

    outcomes = await host.open().drain_due(
        authorize=host.authorize, evaluate=host.evaluate, deliver=ambiguous
    )
    assert outcomes == [Outcome(check.occurrence_id, "uncertain", "TimeoutError")]
    host.now += timedelta(days=1)
    repeat = await host.drain()
    assert not repeat
    others = await host.open().unresolved(NEIGHBOR)
    assert not others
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
    unresolved = await host.open().unresolved(OWNER)
    assert not unresolved
    after_reconciliation = await host.drain()
    assert not after_reconciliation


@pytest.mark.parametrize("cancel", [False, True])
async def test_abandoned_send_cannot_overwrite_the_replacement_attempt(
    host: Host, cancel: bool
) -> None:
    check = await host.schedule()
    host.now += MINUTE

    async def slow(original: Delivery) -> DeliveryResult:
        unresolved = await host.open().unresolved(OWNER)
        assert not unresolved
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
        await host.open().drain_due(authorize=host.authorize, evaluate=host.evaluate, deliver=slow)
    assert len(host.sent) == 1
    unresolved = await host.open().unresolved(OWNER)
    assert not unresolved
    checks = await host.open().checks(OWNER)
    assert checks[0].state == "delivered"


async def test_requeue_waits_for_the_active_turn_to_finish(host: Host) -> None:
    check = await host.schedule()
    host.now += MINUTE

    async def ambiguous(intent: Delivery) -> DeliveryResult:
        return "uncertain"

    await host.assistant.drain_due(
        authorize=host.authorize, evaluate=host.evaluate, deliver=ambiguous
    )
    (held,) = await host.open().unresolved(OWNER)

    async def answer(call: ModelCall) -> ModelStep:
        with pytest.raises(Busy):
            await host.open().reconcile(OWNER, held, delivered=False)
        return ModelStep(output=[assistant_message("No pending checks")])

    model = ScriptedModel([ModelStep.respond(answer)])
    await host.assistant.run(
        Agent(name="Chat", model=model), "Checks?", scope=OWNER, channel="chat", request_id="ask"
    )
    await host.open().reconcile(OWNER, held, delivered=False)
    retry = await host.drain()
    assert retry == [Outcome(check.occurrence_id, "delivered")]


async def test_reconciliation_cannot_revive_an_unanswered_check_after_a_reply(host: Host) -> None:
    await host.schedule(unanswered=True)
    host.now += MINUTE

    async def ambiguous(intent: Delivery) -> DeliveryResult:
        return "uncertain"

    await host.open().drain_due(authorize=host.authorize, evaluate=host.evaluate, deliver=ambiguous)
    await reply(host.assistant)
    (held,) = await host.open().unresolved(OWNER)
    await host.open().reconcile(OWNER, held, delivered=False)
    repeat = await host.drain()
    assert not repeat
    assert (await host.assistant.checks(OWNER))[0].state == "superseded"
