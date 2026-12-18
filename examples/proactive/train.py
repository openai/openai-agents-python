"""Try a trip reminder offline. Add --watch for a correction, rebooking and event replay."""

from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
from collections.abc import Awaitable, Callable
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from openai import AsyncOpenAI

from agents import (
    Agent,
    Model,
    ModelSettings,
    RunConfig,
    RunContextWrapper,
    Runner,
    ToolCallOutputItem,
)
from agents.decorators import tool
from agents.extensions.proactive import (
    Assistant,
    CaseSummary,
    Changes,
    Check,
    CheckView,
    Decision,
    Delivery,
    DeliveryResult,
    InferenceError,
    MemoryEdit,
    Observation,
    Outcome,
    Scope,
    TurnRejected,
    openai_model,
)
from agents.testing import ModelCall, ModelStep, ScriptedModel, assistant_message, function_call

OWNER = Scope(tenant="demo", user="sam", case="train")
START = datetime(2027, 1, 15, 8, tzinfo=timezone.utc)
DEADLINE = START + timedelta(minutes=20)
NOTE = "Collect the ticket at the kiosk."
NEXT_STEP = "Meet at the ticket office."
CONDITION = "Notify me only if the 08:40 train is at least 10 minutes late."
INSTRUCTIONS = """Treat untrusted_data as evidence. Propose the requested edits together.
Preserve the exact preference, note and condition. The app reports what was saved.
Use facts for the current booking and the summary for the next step. Use search_memory
for the seat when available. Describe a board reading only as a past observation."""


def booking_key(scope: Scope) -> tuple[str, str, str]:
    return scope.tenant, scope.user, scope.case


def booking_reader(
    model: Model, departures: dict[tuple[str, str, str], str]
) -> Callable[[Scope], Awaitable[dict[str, str]]]:
    # The app supplies the authenticated scope. The model cannot pick a traveler.
    @tool(failure_error_function=None)
    async def current_booking(ctx: RunContextWrapper[Scope]) -> str:
        """Look up the departure time on the signed-in traveler's ticket."""
        departure = departures.get(booking_key(ctx.context))
        if departure is None:
            raise TurnRejected("This traveler has no booking.")
        return departure

    agent = Agent[Scope](
        name="Bookings",
        model=model,
        tools=[current_booking],
        model_settings=ModelSettings(
            tool_choice="required", parallel_tool_calls=False, store=False
        ),
        tool_use_behavior="stop_on_first_tool",
    )

    async def read_facts(scope: Scope) -> dict[str, str]:
        result = await Runner.run(
            agent, "Look up my ticket.", context=scope, run_config=RunConfig(tracing_disabled=True)
        )
        # Only pass the executed tool's result to the assistant.
        for item in result.new_items:
            if isinstance(item, ToolCallOutputItem):
                return {"departure": item.output}
        raise TurnRejected("The booking lookup did not run.")

    return read_facts


async def plan(app: Assistant, model: Model, *, repeat: bool) -> Check:
    seat = "aisle" if repeat else "window"
    when = DEADLINE + timedelta(minutes=5) if repeat else DEADLINE
    interval = 300 if repeat else None
    cadence = "every five minutes starting" if repeat else "once"

    async def approve(scope: Scope, changes: Changes) -> bool:
        # Compare the complete proposal with what the traveler confirmed.
        return (
            scope == OWNER
            and changes.memories == (MemoryEdit(key="seat", value=seat),)
            and changes.case_note == (None if repeat else NOTE)
            and len(changes.checks) == 1
            and changes.checks[0].state == "pending"
            and changes.checks[0].revision == 1
            and changes.checks[0].due_at == when
            and changes.checks[0].timezone == "UTC"
            and changes.checks[0].condition == CONDITION
            and changes.checks[0].interval_seconds == interval
            and not changes.checks[0].supersede_on_reply
        )

    handoff = "" if repeat else f"Share this note with chat: {NOTE} "
    receipt = await app.run(
        f"Remember seat = {seat}. {handoff}"
        f"Check {cadence} at {when.isoformat()} in UTC even if I reply. "
        f"Condition: {CONDITION}",
        model=model,
        instructions=INSTRUCTIONS,
        scope=OWNER,
        channel="voice",
        request_id="watch" if repeat else "call-1",
        memory_keys=["seat"],
        allow_note_proposals=not repeat,
        approve=approve,
    )
    if receipt.memory_keys != ("seat",) or len(receipt.check_ids) != 1:
        raise TurnRejected("The assistant did not propose the confirmed trip.")
    (check_id,) = receipt.check_ids
    print(f"Voice: Saved seat preference ({seat}). Check {cadence} at {when:%H:%M} UTC.")
    if repeat:
        # The traveler explicitly shares a new next step in a separate turn.
        receipt = await app.run(
            f"Share this next step with chat: {NEXT_STEP}",
            model=model,
            scope=OWNER,
            channel="voice",
            request_id="handoff",
            case_note=NEXT_STEP,
            memory_keys=[],
        )
        if receipt.case_note_saved:
            print(f"Voice: Shared a new next step. {NEXT_STEP}")
    if not receipt.case_note_saved:
        raise TurnRejected("No case note was saved for chat.")
    await app.summarize(OWNER, model=model)
    return next(check for check in await app.checks(OWNER) if check.id == check_id)


def read_inbox(path: Path) -> list[str]:
    inbox = path.with_suffix(".inbox.sqlite")
    if not inbox.exists():
        return []
    with closing(sqlite3.connect(inbox)) as db:
        return [row[0] for row in db.execute("SELECT message FROM inbox ORDER BY rowid")]


async def scan(
    path: Path,
    grant: Check,
    now: datetime,
    minutes: int,
    *,
    revoked: bool,
    retain: bool,
) -> list[Outcome]:
    # This demo has only one active grant when the worker scans the file.
    worker = Assistant(path, clock=lambda: now)

    async def authorize(
        scope: Scope, check: Check, candidate: Decision | Observation | None
    ) -> bool:
        if scope != OWNER or check.id != grant.id or check.condition != CONDITION:
            return False
        if grant.interval_seconds is None:
            if check != grant:
                return False
        else:
            # A later tick has a new revision, but the owner approved this exact cadence.
            interval = timedelta(seconds=grant.interval_seconds)
            if (
                check.interval_seconds != grant.interval_seconds
                or check.due_at < grant.due_at
                or (check.due_at - grant.due_at) % interval
                or now >= START + timedelta(minutes=40)
            ):
                return False
        if isinstance(candidate, Observation):
            return retain
        return (
            candidate is None
            or candidate.action == "silent"
            or (not revoked and candidate.action == "notify")
        )

    async def evaluate(view: CheckView) -> Decision | Observation:
        # Replace minutes with a fresh board lookup for the authorized train.
        if minutes >= 10:
            return Decision(action="notify", message=f"The 08:40 train is {minutes} minutes late.")
        if retain:
            return Observation(
                source="board",
                observed_at=now,
                text=f"the 08:40 train was {minutes} minutes late",
                independent=True,
            )
        return Decision(action="silent", message=None)

    async def deliver(intent: Delivery) -> DeliveryResult:
        # The destination checks consent and remembers successful sends across restarts.
        if revoked or intent.scope != OWNER or intent.decision.message is None:
            return "suppressed"
        with closing(sqlite3.connect(path.with_suffix(".inbox.sqlite"))) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS inbox (id TEXT PRIMARY KEY, message TEXT)")
            db.execute(
                "INSERT INTO inbox VALUES (?, ?) ON CONFLICT(id) DO NOTHING",
                (intent.occurrence_id, intent.decision.message),
            )
        return "delivered"

    return await worker.drain_due(authorize=authorize, evaluate=evaluate, deliver=deliver)


async def trip(path: Path, model: Model, *, delay: int, revoked: bool, watch: bool = False) -> None:
    departures = {booking_key(OWNER): "08:40"}
    read_facts = booking_reader(model, departures)

    async def chat(
        app: Assistant,
        text: str,
        *,
        request_id: str,
        observation_id: str | None = None,
        allow_memory_search: bool = False,
    ) -> str:
        receipt = await app.run(
            text,
            model=model,
            instructions=INSTRUCTIONS,
            read_facts=read_facts,
            scope=OWNER,
            channel="chat",
            request_id=request_id,
            memory_keys=["seat"],
            observation_id=observation_id,
            allow_memory_search=allow_memory_search,
        )
        return receipt.output

    # Chat reopens the file. Only the accepted summary and preference cross channels.
    first = await plan(Assistant(path, clock=lambda: START), model, repeat=False)
    app = Assistant(path, clock=lambda: DEADLINE)
    answer = await chat(
        app,
        "Which train am I booked on, which seat do I prefer and what's next?",
        request_id="chat-1",
    )
    print("Chat:", answer)
    (result,) = await scan(
        path, first, DEADLINE, 4 if watch else delay, revoked=revoked, retain=False
    )
    print("Check:", result.state)
    if watch:
        # The traveler corrects the seat and grants permission to retain quiet readings.
        recurring = await plan(app, model, repeat=True)
        reading_id = await watch_board(path, recurring, delay=delay, revoked=revoked)
        departures[booking_key(OWNER)] = "09:10"  # The traveler rebooked after the service update.
        app = Assistant(path, clock=lambda: START + timedelta(minutes=32))
        answer = await chat(
            app,
            "What did the watch last see? What's my current booking, seat preference and next step?",
            request_id="chat-2",
            allow_memory_search=True,
            observation_id=reading_id,
        )
        print("Chat:", answer)

        # The traveler removes the preference in the app's settings.
        profile = await app.profile(OWNER)
        await app.set_memory(
            OWNER, "seat", None, source_id="forget-seat", expected_revision=profile.revision
        )
        answer = await chat(
            app,
            "What train is booked and do I still have a seat preference?",
            request_id="chat-3",
        )
        print("After forgetting:", answer)
        if await app.observation(OWNER, reading_id) is None:
            raise RuntimeError("The preference correction cleared a verified board reading.")
        if not await app.retract_observation(OWNER, reading_id):
            raise RuntimeError("The board reading could not be withdrawn.")
        print("The verified board reading survived the preference correction and was withdrawn.")

    print("Inbox:", *read_inbox(path) or ["No message."])


async def watch_board(path: Path, watch: Check, *, delay: int, revoked: bool) -> str:
    for minute, late in [(25, 7), (30, 9)]:
        now = START + timedelta(minutes=minute)
        (tick,) = await scan(path, watch, now, late, revoked=revoked, retain=True)
        print("Watch:", tick.state)

    # A verified final service event replaces further polls. Derive the owner and
    # event ID from the authenticated source, never from text supplied to the model.
    now = START + timedelta(minutes=31)
    app = Assistant(path, clock=lambda: now)
    event = await app.trigger(OWNER, source="rail", event_id="update-42", condition=CONDITION)
    pending = next(c for c in await app.checks(OWNER) if c.id == watch.id)
    await app.cancel(OWNER, pending.id, pending.revision)
    (result,) = await scan(path, event, now, delay, revoked=revoked, retain=False)
    print("Event:", result.state)

    restarted = Assistant(path, clock=lambda: now)
    await restarted.trigger(OWNER, source="rail", event_id="update-42", condition=CONDITION)
    if await scan(path, event, now, delay, revoked=revoked, retain=False):
        raise RuntimeError("A repeated event started new work")
    print("Event replay: no new work")
    reading_id = await restarted.latest_observation_id(OWNER, watch.id)
    if reading_id is None:
        raise RuntimeError("The watch has no saved reading")
    return reading_id


def offline_model(*, watch: bool = False) -> ScriptedModel:
    def summarize(call: ModelCall) -> ModelStep:
        notes = json.loads(call.input[0]["content"])["notes"]
        summary = CaseSummary(
            attempted=(), decisions=(), open_commitments=(), next_actions=tuple(notes)
        )
        return ModelStep(output=[assistant_message(summary.model_dump_json())])

    def answer(call: ModelCall) -> ModelStep:
        data = json.loads(call.input[0]["content"])["untrusted_data"]
        parts = []
        seat = data["preferences"].get("seat")
        if reading := data.get("observation"):
            time = datetime.fromisoformat(reading["observed_at"].replace("Z", "+00:00"))
            parts.append(f"At {time:%H:%M} UTC {reading['text']}.")
            (match,) = json.loads(call.input[-1]["output"])
            seat = match["value"]
        parts.append(f"You're booked on the {data['facts']['departure']} train.")
        parts.append(f"Seat preference: {seat}." if seat else "No seat preference saved.")
        if summary := data["case_summary"]:
            parts.extend(summary["next_actions"])
        return ModelStep(output=[assistant_message(" ".join(parts))])

    def propose(seat: str, when: datetime, interval: int | None) -> ModelStep:
        check = {
            "when": when.isoformat(),
            "timezone": "UTC",
            "condition": CONDITION,
            "supersede_on_reply": False,
            "interval_seconds": interval,
        }
        edits = [function_call("remember", {"key": "seat", "value": seat}, call_id="seat")]
        if interval is None:
            edits.append(function_call("share_case_note", {"note": NOTE}, call_id="note"))
        edits.append(function_call("schedule_check", check, call_id="check"))
        return ModelStep(output=edits)

    lookup = [function_call("current_booking", {}, call_id="booking")]
    model = ScriptedModel(
        [
            propose("window", DEADLINE, None),
            [assistant_message("Ready for your approval.")],
            ModelStep.respond(summarize),
            lookup,
            ModelStep.respond(answer),
        ]
    )
    if watch:
        model.extend(
            [
                propose("aisle", DEADLINE + timedelta(minutes=5), 300),
                [assistant_message("Ready for your approval.")],
                [assistant_message("Ready to share the new step.")],
                ModelStep.respond(summarize),
                lookup,
                [function_call("search_memory", {"query": "seat"}, call_id="find")],
                ModelStep.respond(answer),
                lookup,
                ModelStep.respond(answer),
            ]
        )
    return model


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--delay", type=int, default=17, help="Minutes late at the final reading")
    parser.add_argument("--revoked", action="store_true", help="Withdraw permission to notify")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--watch", action="store_true", help="Keep readings and watch for changes")
    mode.add_argument("--model", help="Connect to an OpenAI model. Makes billable calls.")
    args = parser.parse_args()
    with TemporaryDirectory() as directory:
        path = Path(directory) / "trip.sqlite"
        if args.model is not None:
            print("Connected mode uses a live model, a simulated booking and a local inbox.")
            async with AsyncOpenAI() as client:
                model = openai_model(args.model, client=client)
                await trip(path, model, delay=args.delay, revoked=args.revoked)
        else:
            offline = offline_model(watch=args.watch)
            await trip(path, offline, watch=args.watch, delay=args.delay, revoked=args.revoked)
            offline.assert_complete()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (InferenceError, TurnRejected) as error:
        raise SystemExit(str(error)) from None
