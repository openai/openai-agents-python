from __future__ import annotations

import asyncio
import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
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
    decide,
)
from agents.extensions.proactive._store import Store, Ticket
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


@pytest.mark.parametrize("replied", [False, True])
async def test_cancellation_before_dispatch_releases_only_an_unstarted_send(
    host: Host, monkeypatch: pytest.MonkeyPatch, replied: bool
) -> None:
    check = await host.schedule(unanswered=True)
    host.now += MINUTE
    reserved, proceed = threading.Event(), threading.Event()
    finish = Store.finish

    def pause(store: Store, ticket: Ticket, state: str, delivery: Delivery | None = None) -> bool:
        result = finish(store, ticket, state, delivery)
        assert result and state == "sending"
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
        with pytest.raises(asyncio.CancelledError):
            await task
    assert not host.sent
    checks = await host.open().checks(OWNER)
    assert checks[0].state == ("superseded" if replied else "pending")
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
async def test_expired_deadline_rolls_back_the_entire_approved_turn(
    host: Host, reschedule: bool
) -> None:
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
    model = ScriptedModel(
        [
            [function_call("remember", {"key": "tone", "value": "brief"}, call_id="memory")],
            [change],
            [assistant_message("Proposed a reminder")],
        ]
    )

    async def approve(scope: Scope, changes: Changes) -> bool:
        host.now += timedelta(seconds=3)
        return True

    with pytest.raises(ValueError, match="future"):
        await host.assistant.run(
            Agent(name="Chat", model=model),
            "Remind me",
            scope=OWNER,
            channel="chat",
            request_id="edit",
            approve=approve,
        )
    checks = await host.open().checks(OWNER)
    assert checks == [original]
    history = await host.open().history(OWNER, "chat")
    assert not history
    profile = await host.open().profile(OWNER)
    assert not profile.notes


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
    await reply(host.assistant, note="Test failed")
    before = await host.assistant.history(OWNER, "chat")
    host.now += MINUTE
    answer = {"action": action, "message": None if action == "silent" else "Please check"}
    model = ScriptedModel([[assistant_message(json.dumps(answer))]])

    async def evaluate(view: CheckView) -> Decision:
        return await decide(view, facts={"service": "offline"}, model=model)

    outcomes = await host.open().drain_due(
        authorize=host.authorize,
        evaluate=evaluate,
        deliver=host.deliver,
    )
    (call,) = model.calls
    assert call.output_schema and not call.tools and not call.handoffs
    assert len(call.input) == 1 and "private reply" not in str(call.input)
    observed = json.loads(call.input[0]["content"])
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
        return revoke_after_review and decision is None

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


async def test_a_failing_check_does_not_monopolize_a_small_batch(host: Host) -> None:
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
            raise ConnectionError
        return SILENT

    async def scan() -> list[Outcome]:
        return await host.open().drain_due(
            authorize=host.authorize, evaluate=evaluate, deliver=host.deliver, limit=1
        )

    first = await scan()
    assert first == [Outcome(earlier.occurrence_id, "retry", "ConnectionError")]
    host.now += MINUTE
    second = await scan()
    assert second == [Outcome(later.occurrence_id, "silent")]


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
    early = await host.drain()
    assert not early
    host.now += timedelta(seconds=30)
    retry = await host.drain()
    assert retry == [Outcome(scheduled[0].occurrence_id, "delivered")]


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
