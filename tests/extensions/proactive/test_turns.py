from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from agents import Agent, Runner
from agents.decorators import tool
from agents.extensions.proactive import (
    Assistant,
    Busy,
    CaseSummary,
    Changes,
    Conflict,
    MemoryEdit,
    Receipt,
    Scope,
    TurnRejected,
    _edits,
)
from agents.testing import ModelCall, ModelStep, ScriptedModel, assistant_message, function_call

OWNER = Scope(tenant="north", user="sam", case="outbound")
RETURN_TRIP = OWNER.model_copy(update={"case": "return"})
NOW = datetime(2027, 1, 1, 8, tzinfo=timezone.utc)
NOTE = "Booked the express. Check the platform."
SUMMARY = CaseSummary(
    attempted=(),
    decisions=("Booked the express",),
    open_commitments=(),
    next_actions=("Check the platform",),
)


def reply(text: str = "Okay") -> ScriptedModel:
    return ScriptedModel([[assistant_message(text)]])


def context(model: ScriptedModel) -> dict[str, Any]:
    return dict(json.loads(model.calls[0].input[0]["content"])["untrusted_data"])


async def allow(scope: Scope, changes: Changes) -> bool:
    return True


async def watch_trip(
    app: Assistant,
    approve: Callable[[Scope, Changes], Awaitable[bool]],
    *,
    interval_seconds: int | None = None,
    max_turns: int = 2,
) -> Receipt:
    model = ScriptedModel(
        [
            [
                function_call("remember", {"key": "seat", "value": "aisle"}, call_id="seat"),
                function_call("share_case_note", {"note": NOTE}, call_id="note"),
                function_call(
                    "schedule_check",
                    {
                        "when": "2027-01-01T08:10:00Z",
                        "timezone": "UTC",
                        "condition": "The departure changed",
                        "supersede_on_reply": False,
                        "interval_seconds": interval_seconds,
                    },
                    call_id="watch",
                ),
            ],
            [assistant_message("I can watch your train.")],
        ]
    )
    return await app.run(
        "Private ticket number 123. Remember my aisle seat and watch this train.",
        model=model,
        scope=OWNER,
        channel="voice",
        request_id="booking",
        memory_keys=["seat"],
        allow_note_proposals=True,
        approve=approve,
        max_turns=max_turns,
    )


async def test_approved_trip_survives_a_voice_to_chat_handoff(tmp_path: Path) -> None:
    path = tmp_path / "state"
    voice = Assistant(path, clock=lambda: NOW)
    reviewed: list[Changes] = []

    async def approve(scope: Scope, changes: Changes) -> bool:
        assert scope == OWNER
        assert not (await voice.profile(scope)).notes
        assert not await voice.checks(scope)
        assert not await voice.history(scope, "voice")
        reviewed.append(changes)
        return True

    receipt = await watch_trip(voice, approve, interval_seconds=300)
    (changes,) = reviewed
    assert changes.memories == (MemoryEdit(key="seat", value="aisle"),)
    assert changes.case_note == NOTE and receipt.case_note_saved
    (check,) = changes.checks
    assert check.due_at == NOW + timedelta(minutes=10)
    assert check.interval_seconds == 300 and check.condition == "The departure changed"
    assert receipt.check_ids == (check.id,) and receipt.memory_keys == ("seat",)

    summarizer = reply(SUMMARY.model_dump_json())
    summary = await voice.summarize(OWNER, model=summarizer)
    assert summary and summary.content == SUMMARY and summary.source_ids == ("booking",)
    assert json.loads(summarizer.calls[0].input[0]["content"]) == {
        "previous": None,
        "notes": [NOTE],
    }

    chat = Assistant(path, clock=lambda: NOW)
    assert await watch_trip(chat, approve, interval_seconds=300) == receipt
    assert len(reviewed) == 1
    assert await chat.checks(OWNER) == [check]
    await chat.set_memory(
        OWNER, "address", "private address", source_id="settings", expected_revision=1
    )
    model = ScriptedModel(
        [
            [function_call("recall", {"key": "address"}, call_id="address")],
            [assistant_message("Check the platform.")],
        ]
    )
    await chat.run(
        "What's next?",
        model=model,
        scope=OWNER,
        channel="chat",
        request_id="next",
        memory_keys=["seat"],
    )
    data = context(model)
    assert data["preferences"] == {"seat": "aisle"}
    assert data["case_summary"] == SUMMARY.model_dump(mode="json")
    assert data["recent_case_notes"] == []
    visible = str(model.calls[-1].input)
    assert "private address" not in visible and "Private ticket" not in visible
    assert receipt.output not in visible
    assert {t.name for t in model.calls[0].tools} == {"recall", "list_checks"}
    assert await chat.summary(RETURN_TRIP) is None


async def test_search_only_shares_selected_preferences_and_approved_case_notes(
    tmp_path: Path,
) -> None:
    app = Assistant(tmp_path / "state")
    await app.set_memory(RETURN_TRIP, "seat", "aisle", source_id="settings", expected_revision=0)
    await app.set_memory(OWNER, "private", "aisle secret", source_id="hidden", expected_revision=1)
    await app.run(
        "Private aisle request",
        model=reply(),
        scope=OWNER,
        channel="voice",
        request_id="booking",
        memory_keys=["seat"],
        case_note=f"Aisle seat reserved. {NOTE}",
    )
    await app.summarize(OWNER, model=reply(SUMMARY.model_dump_json()))
    hits = await app.search_memory(OWNER, "AISLE", memory_keys=["seat"])
    assert [(h.key, h.value, h.source_case, h.source_id) for h in hits] == [
        ("seat", "aisle", RETURN_TRIP.case, "settings"),
        (None, f"Aisle seat reserved. {NOTE}", OWNER.case, "booking"),
    ]
    assert not await app.search_memory(RETURN_TRIP, "reserved")
    assert not await app.search_memory(OWNER.model_copy(update={"user": "lee"}), "aisle")
    assert not await app.search_memory(OWNER.model_copy(update={"tenant": "south"}), "aisle")

    model = ScriptedModel(
        [
            [function_call("remember", {"key": "table", "value": "aisle table"}, call_id="edit")],
            [function_call("search_memory", {"query": "aisle"}, call_id="find")],
            [assistant_message("You reserved an aisle seat.")],
        ]
    )
    receipt = await app.run(
        "Look up my reservation",
        model=model,
        scope=OWNER,
        channel="chat",
        request_id="search",
        memory_keys=["seat", "table"],
        allow_memory_search=True,
        approve=allow,
    )
    assert receipt.memory_keys == ("table",)
    assert context(model)["preferences"] == {}
    assert json.loads(model.calls[-1].input[-1]["output"]) == [
        {"key": "seat", "value": "aisle"},
        {"key": None, "value": f"Aisle seat reserved. {NOTE}"},
    ]
    follow = reply()
    await app.run("Hi", model=follow, scope=OWNER, channel="chat", request_id="hi", memory_keys=[])
    assert "aisle" not in str(follow.calls[0].input)
    assert {t.name for t in follow.calls[0].tools} == {"list_checks"}


async def test_correction_and_forgetting_clear_derived_context_across_cases(tmp_path: Path) -> None:
    app = Assistant(tmp_path / "state")
    await app.set_memory(OWNER, "seat", "window", source_id="settings", expected_revision=0)
    await app.run(
        "A window please",
        model=reply("Window requested"),
        scope=RETURN_TRIP,
        channel="chat",
        request_id="first",
        case_note=f"Prefer a window. {NOTE}",
    )
    assert await app.summarize(RETURN_TRIP, model=reply(SUMMARY.model_dump_json()))
    correction = ScriptedModel(
        [
            [function_call("remember", {"key": "seat", "value": "aisle"}, call_id="change")],
            [assistant_message("Changed from window to aisle.")],
        ]
    )
    receipt = await app.run(
        "Change my seat",
        model=correction,
        scope=OWNER,
        channel="chat",
        request_id="change",
        memory_keys=["seat"],
        approve=allow,
    )
    assert not receipt.case_note_saved
    assert await app.summary(RETURN_TRIP) is None
    assert not await app.search_memory(RETURN_TRIP, "window")
    assert "window" in str(await app.history(RETURN_TRIP, "chat"))

    forget = ScriptedModel(
        [
            [function_call("forget", {"key": "seat"}, call_id="forget")],
            [assistant_message("Removed aisle.")],
        ]
    )
    await app.run(
        "Forget my seat",
        model=forget,
        scope=RETURN_TRIP,
        channel="chat",
        request_id="forget",
        memory_keys=["seat"],
        approve=allow,
    )
    assert context(forget)["preferences"] == {"seat": "aisle"}
    assert "window" not in str(forget.calls[0].input)
    assert not (await app.profile(OWNER)).notes
    follow = reply()
    await app.run("Hi", model=follow, scope=RETURN_TRIP, channel="chat", request_id="after")
    assert "aisle" not in str(follow.calls[0].input)


async def test_read_facts_is_private_and_replay_skips_the_app_and_model(tmp_path: Path) -> None:
    path = tmp_path / "state"
    app = Assistant(path, clock=lambda: NOW)
    await app.run("Travel plans", model=reply(), scope=OWNER, channel="chat", request_id="start")

    @tool
    async def departure() -> str:
        return "08:40"

    lookup = ScriptedModel([[function_call("departure", {}, call_id="lookup")]])
    booking = Agent[None](
        name="Booking",
        tools=[departure],
        tool_use_behavior="stop_on_first_tool",
        model=lookup,
    )
    planner = reply("Your train leaves at 08:40.")

    async def read_facts(scope: Scope) -> dict[str, Any]:
        assert scope == OWNER
        result = await Runner.run(booking, "Look up the booking")
        return {"train": {"departure": result.final_output}}

    async def ask(app: Assistant, text: str) -> Receipt:
        return await app.run(
            text,
            model=planner,
            instructions="Use the timetable.",
            read_facts=read_facts,
            scope=OWNER,
            channel="chat",
            request_id="lookup",
            case_note=NOTE,
        )

    question = "When does my train leave?"
    first = await ask(app, question)
    assert context(planner)["facts"] == {"train": {"departure": "08:40"}}
    instructions = planner.calls[0].system_instructions
    assert instructions and "Use the timetable." in instructions and "08:40" not in instructions
    assert "departure" not in {t.name for t in planner.calls[0].tools}

    reopened = Assistant(path, clock=lambda: NOW)
    assert await ask(reopened, question) == first
    with pytest.raises(Conflict):
        await ask(reopened, "A different question")
    assert len(lookup.calls) == len(planner.calls) == 1
    assert await reopened.history(OWNER, "chat") == [
        {"role": "user", "content": "Travel plans"},
        {"role": "assistant", "content": "Okay"},
        {"role": "user", "content": question},
        {"role": "assistant", "content": "Your train leaves at 08:40."},
    ]
    summarizer = reply(SUMMARY.model_dump_json())
    await reopened.summarize(OWNER, model=summarizer)
    assert json.loads(summarizer.calls[0].input[0]["content"]) == {
        "previous": None,
        "notes": [NOTE],
    }
    follow = reply()
    await reopened.run("Hi", model=follow, scope=OWNER, channel="chat", request_id="after")
    visible = str(follow.calls[0].input)
    assert "Travel plans" in visible
    assert question not in visible and "08:40" not in visible


@pytest.mark.parametrize(("budget", "reviews"), [(1, 0), (2, 1)], ids=["interrupted", "denied"])
async def test_unapproved_turn_preserves_pending_work_and_can_retry(
    tmp_path: Path, budget: int, reviews: int
) -> None:
    app = Assistant(tmp_path / "state", clock=lambda: NOW)
    pending = await app.schedule(
        OWNER,
        request_id="reminder",
        when=NOW + timedelta(minutes=1),
        timezone="UTC",
        condition="No reply",
        supersede_on_reply=True,
    )
    reviewed: list[Changes] = []

    async def deny(scope: Scope, changes: Changes) -> bool:
        reviewed.append(changes)
        return False

    reason = "max_turns" if budget == 1 else "approve"
    with pytest.raises(TurnRejected, match=reason):
        await watch_trip(app, deny, max_turns=budget)
    assert len(reviewed) == reviews
    assert not await app.history(OWNER, "voice")
    assert not (await app.profile(OWNER)).notes
    assert not await app.search_memory(OWNER, "express")
    assert await app.checks(OWNER) == [pending]
    retry = await watch_trip(app, allow)
    assert retry.sequence == 1
    checks = {check.id: check for check in await app.checks(OWNER)}
    assert checks[pending.id].state == "superseded"
    assert checks[retry.check_ids[0]].interval_seconds is None


async def test_profile_change_while_reading_facts_stops_before_inference(tmp_path: Path) -> None:
    path = tmp_path / "state"
    app, other = Assistant(path), Assistant(path)
    await app.set_memory(OWNER, "seat", "aisle", source_id="booking", expected_revision=0)
    model = reply()

    async def read_facts(scope: Scope) -> dict[str, Any]:
        await other.set_memory(RETURN_TRIP, "seat", None, source_id="forget", expected_revision=1)
        return {"train": "express"}

    with pytest.raises(Conflict):
        await app.run(
            "My seat?",
            model=model,
            read_facts=read_facts,
            scope=OWNER,
            channel="chat",
            request_id="seat",
        )
    assert not model.calls
    assert not (await app.profile(OWNER)).notes
    assert not await app.history(OWNER, "chat")


async def test_profile_change_during_approval_wins_over_stale_proposals(tmp_path: Path) -> None:
    path = tmp_path / "state"
    app = Assistant(path, clock=lambda: NOW)
    other = Assistant(path, clock=lambda: NOW)

    async def unexpected_read(scope: Scope) -> dict[str, Any]:
        pytest.fail("The competing turn read facts before acquiring the lease.")

    async def approve(scope: Scope, changes: Changes) -> bool:
        with pytest.raises(Busy):
            await other.run(
                "Check my seat",
                model=reply(),
                scope=scope,
                channel="chat",
                request_id="competing",
                read_facts=unexpected_read,
            )
        await other.set_memory(
            RETURN_TRIP, "seat", "window", source_id="settings", expected_revision=0
        )
        return True

    with pytest.raises(Conflict):
        await watch_trip(app, approve)
    assert (await app.profile(OWNER)).notes["seat"].value == "window"
    assert not await app.checks(OWNER)
    assert not await app.history(OWNER, "voice")
    retry = reply()
    await app.run(
        "My seat?",
        model=retry,
        scope=OWNER,
        channel="chat",
        request_id="competing",
        memory_keys=["seat"],
    )
    assert context(retry)["preferences"] == {"seat": "window"}
    assert context(retry)["recent_case_notes"] == []


async def test_narrowing_access_also_narrows_model_history_after_restart(tmp_path: Path) -> None:
    path = tmp_path / "state"
    app = Assistant(path)

    async def ask(client: Assistant, request_id: str, answer: str, **options: Any) -> str:
        model = reply(answer)
        await client.run(
            "What do you know?",
            model=model,
            scope=OWNER,
            channel="chat",
            request_id=request_id,
            **options,
        )
        return str(model.calls[0].input)

    await app.set_memory(OWNER, "seat", "window", source_id="settings", expected_revision=0)
    await ask(app, "hi", "Where do you want to go?")
    assert "window" in await ask(app, "seat", "The window is yours.", memory_keys=["seat"])

    chat = Assistant(path)
    same = await ask(chat, "again", "Yes.", memory_keys=["seat", "seat"])
    assert "The window is yours." in same
    restricted = await ask(chat, "preamble", "Hi")
    assert "window" not in restricted
    assert "Where do you want to go?" in restricted
    assert "The window is yours." in str(await chat.history(OWNER, "chat"))
    full = await ask(chat, "check", "Okay", memory_keys="all")
    assert "The window is yours." in full and "Where do you want to go?" in full


async def test_profile_change_during_inference_stops_local_proposals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = Assistant(tmp_path / "state", clock=lambda: NOW)

    def unexpected_schedule(*args: object) -> None:
        pytest.fail("A stale proposal reached the scheduler.")

    monkeypatch.setattr(_edits, "instant", unexpected_schedule)

    async def propose(call: ModelCall) -> ModelStep:
        await app.set_memory(
            RETURN_TRIP, "seat", "window", source_id="settings", expected_revision=0
        )
        return ModelStep(
            output=[
                function_call(
                    "schedule_check",
                    {
                        "when": "2027-01-01T09:00:00Z",
                        "timezone": "UTC",
                        "condition": "Train late",
                        "supersede_on_reply": False,
                    },
                    call_id="check",
                )
            ]
        )

    with pytest.raises(Conflict):
        await app.run(
            "Check my train.",
            scope=OWNER,
            channel="chat",
            request_id="stale",
            model=ScriptedModel([ModelStep.respond(propose)]),
            approve=allow,
        )
    assert not await app.checks(OWNER)
