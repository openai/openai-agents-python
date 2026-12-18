"""Exercise the opt-in application's actual callbacks without a hosted model."""

from __future__ import annotations

import json
import sys
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agents.extensions.proactive import Assistant, CaseSummary, Delivery, Scope, TurnRejected
from agents.extensions.proactive._store import Store, Ticket
from agents.testing import ModelCall, ModelStep, ScriptedModel, assistant_message, function_call
from examples.proactive import support, train


@pytest.mark.parametrize(
    "delay, revoked, state, message",
    [
        (9, False, "silent", "No message."),
        (10, False, "delivered", "The 08:40 train is 10 minutes late."),
        (17, True, "denied", "No message."),
    ],
)
async def test_trip_alert(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    delay: int,
    revoked: bool,
    state: str,
    message: str,
) -> None:
    model = train.offline_model()
    path = tmp_path / "trip.sqlite"
    await train.trip(path, model, delay=delay, revoked=revoked)
    model.assert_complete()
    output = capsys.readouterr().out
    assert (
        "Chat: You're booked on the 08:40 train. Seat preference: window. "
        "Collect the ticket at the kiosk." in output
    )
    assert f"Check: {state}\nInbox: {message}" in output
    assert "Remember seat" not in str(model.calls[-1].input)
    app = Assistant(path)
    summary = await app.summary(train.OWNER)
    assert summary is not None and summary.source_ids == ("call-1",)
    assert summary.content.next_actions == ("Collect the ticket at the kiosk.",)
    checks = await app.checks(train.OWNER)
    assert [c.state for c in checks] == [state]


async def test_booking_tool_uses_the_authenticated_traveler_and_skips_replays(
    tmp_path: Path,
) -> None:
    owner = Scope(tenant="other", user="sam", case="train")
    departures = {("demo", "sam", "train"): "08:40", ("other", "sam", "train"): "11:15"}
    lookup = [function_call("current_booking", {}, call_id="ticket")]

    def read_departure(call: ModelCall) -> ModelStep:
        data = json.loads(call.input[0]["content"])["untrusted_data"]
        return ModelStep(output=[assistant_message(data["facts"]["departure"])])

    model = ScriptedModel([lookup, ModelStep.respond(read_departure)] * 2)
    read_facts = train.booking_reader(model, departures)

    async def ask(request_id: str) -> str:
        receipt = await Assistant(tmp_path / "trip.sqlite").run(
            "When is my train?",
            model=model,
            read_facts=read_facts,
            scope=owner,
            channel="chat",
            request_id=request_id,
        )
        return receipt.output

    assert await ask("first") == "11:15"
    departures["other", "sam", "train"] = "12:20"
    assert await ask("first") == "11:15"
    assert await ask("new") == "12:20"
    assert "11:15" not in str(model.calls[-1].input)
    assert "12:20" not in str(model.calls[-1].system_instructions)
    model.assert_complete()


async def test_booking_reader_requires_the_travelers_own_ticket() -> None:
    model = ScriptedModel(
        [
            [function_call("current_booking", {}, call_id="missing")],
            [assistant_message("Your train leaves at 11:45.")],
        ]
    )
    read_facts = train.booking_reader(model, {("demo", "sam", "train"): "08:40"})
    with pytest.raises(TurnRejected):
        await read_facts(Scope(tenant="demo", user="another", case="train"))
    with pytest.raises(TurnRejected):
        await read_facts(train.OWNER)
    model.assert_complete()


@pytest.mark.parametrize("revoked", [False, True])
async def test_trip_watch_answers_from_the_quiet_reading_after_the_board_changes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], revoked: bool
) -> None:
    path = tmp_path / "trip.sqlite"
    model = train.offline_model(watch=True)
    await train.trip(path, model, delay=17, revoked=revoked, watch=True)
    model.assert_complete()
    output = capsys.readouterr().out
    assert "Voice: Shared a new next step. Meet at the ticket office." in output
    assert (
        "Chat: At 08:30 UTC the 08:40 train was 9 minutes late. "
        "You're booked on the 09:10 train. Seat preference: aisle. Meet at the ticket office."
        in output
    )
    assert "After forgetting: You're booked on the 09:10 train. No seat preference saved." in output
    search = next(c for c in model.calls if any(t.name == "search_memory" for t in c.tools))
    data = json.loads(search.input[0]["content"])["untrusted_data"]
    assert data["preferences"] == {} and data["recent_case_notes"] == []
    assert data["case_summary"]["next_actions"] == ["Meet at the ticket office."]
    for private in ("Remember seat", "window", "aisle", "kiosk", "17 minutes"):
        assert private not in str(search.input)
    for forgotten in ("window", "aisle", "ticket office", "08:40"):
        assert forgotten not in str(model.calls[-1].input)
    assert output.count("Watch: silent") == 2
    assert "Event replay: no new work" in output
    assert (
        "The verified board reading survived the preference correction and was withdrawn." in output
    )
    app = Assistant(path)
    assert "seat" not in (await app.profile(train.OWNER)).notes
    assert await app.summary(train.OWNER) is None
    checks = await app.checks(train.OWNER)
    assert len(checks) == 3
    assert not any(c.state == "pending" for c in checks)
    assert any(c.interval_seconds == 300 and c.revision == 4 for c in checks)
    messages = train.read_inbox(path)
    if revoked:
        assert "Event: denied" in output and not messages
    else:
        assert "Event: delivered" in output
        assert messages == ["The 08:40 train is 17 minutes late."]


async def test_console_summarizes_the_approved_proposal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    answers = iter(["Please share the restart with chat", "yes"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    app = Assistant(tmp_path / "state")
    content = CaseSummary(
        attempted=("restart",), decisions=(), open_commitments=(), next_actions=()
    )
    model = ScriptedModel(
        [
            [function_call("share_case_note", {"note": "Restarted"}, call_id="share")],
            [assistant_message("Ready for approval")],
            [assistant_message(content.model_dump_json())],
        ]
    )
    await support.chat(app, model, "voice", "a", None)
    saved = await app.summary(support.OWNER)
    assert saved is not None and saved.content == content and saved.source_ids == ("a",)
    model.assert_complete()


async def test_console_rejects_combined_correction_and_derived_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "state"
    app = Assistant(path)
    await app.set_memory(support.OWNER, "contact", "phone", source_id="old", expected_revision=0)
    text = "Actually, prefer text. Share the restart with chat."
    answers = iter([text])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    model = ScriptedModel(
        [
            [
                function_call("remember", {"key": "contact", "value": "text"}, call_id="edit"),
                function_call("share_case_note", {"note": "Restarted"}, call_id="share"),
            ],
            [assistant_message("I shared the restart.")],
        ]
    )
    with pytest.raises(TurnRejected, match="fresh note"):
        await support.chat(app, model, "voice", "correction", None)
    reopened = Assistant(path)
    assert "I shared the restart" not in capsys.readouterr().out
    assert (await reopened.profile(support.OWNER)).notes["contact"].value == "phone"
    assert not await reopened.search_memory(support.OWNER, "Restarted")
    assert await reopened.summary(support.OWNER) is None
    model.assert_complete()


async def test_voice_speaks_only_approved_replies_and_resumes_in_chat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    np = pytest.importorskip("numpy")
    from agents.voice import OpenAIVoiceModelProvider
    from agents.voice.testing import ScriptedSTTModel, ScriptedTTSModel, pcm16_samples

    # Keep the real pipeline, but avoid loading the terminal and audio device drivers.
    samples = np.array([[0], [0.25], [-0.25]], dtype=np.float32)
    played = bytearray()
    player = SimpleNamespace(add_audio=lambda data: played.extend(data.tobytes()))
    devices = SimpleNamespace(record_audio=lambda: samples, AudioPlayer=lambda: nullcontext(player))
    monkeypatch.setitem(sys.modules, "examples.voice.static.util", devices)
    transcript = "Private ticket 123. Tell chat I restarted the phone."
    stt = ScriptedSTTModel([transcript, transcript])
    audio = pcm16_samples([1, -1, 0])
    tts = ScriptedTTSModel([[audio]])
    monkeypatch.setattr(OpenAIVoiceModelProvider, "get_stt_model", lambda self, name: stt)
    monkeypatch.setattr(OpenAIVoiceModelProvider, "get_tts_model", lambda self, name: tts)

    answers = iter(["no", "yes", "What's next?"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    note = function_call("share_case_note", {"note": "Restarted the phone"}, call_id="share")
    summary = CaseSummary(
        attempted=("Restarted the phone",), decisions=(), open_commitments=(), next_actions=()
    )
    model = ScriptedModel(
        [
            [note],
            [assistant_message("First proposal.")],
            [note],
            [assistant_message("Restart noted.")],
            [assistant_message(summary.model_dump_json())],
            [assistant_message("Try a call with Wi-Fi off.")],
        ]
    )
    path = tmp_path / "state"
    args = ["support", "--model", "scripted", "--db", str(path)]
    monkeypatch.setattr(support, "openai_model", lambda name, *, client: model)
    monkeypatch.setattr(sys, "argv", [*args, "voice", "call-1"])
    with pytest.raises(TurnRejected):
        await support.main()
    assert not played and not tts.calls
    history = await Assistant(path).history(support.OWNER, "voice")
    assert not history

    await support.main()
    assert played == audio
    assert [call.text for call in tts.calls] == ["Restart noted."]
    assert stt.calls[-1].input.buffer.tolist() == samples.tolist()
    reopened = Assistant(path)
    assert (await reopened.history(support.OWNER, "voice"))[0].get("content") == transcript
    monkeypatch.setattr(sys, "argv", [*args, "chat", "text", "chat-1"])
    await support.main()
    assert "Restarted the phone" in str(model.calls[-1].input)
    assert "Private ticket" not in str(model.calls[-1].input)
    stt.assert_complete()
    tts.assert_complete()
    model.assert_complete()


@pytest.mark.parametrize(
    "recovery, expected",
    [
        ("early", "silent"),
        ("evaluation", "denied"),
        ("reservation", "suppressed"),
        ("revoked-after-reservation", "suppressed"),
    ],
)
async def test_console_stays_quiet_after_recovery_or_revocation(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    recovery: str,
    expected: str,
) -> None:
    now = datetime(2027, 1, 1, tzinfo=timezone.utc)
    app = Assistant(tmp_path / "state", clock=lambda: now)
    status = tmp_path / "service"
    status.write_text("online" if recovery == "early" else "offline", encoding="utf-8")
    consent = tmp_path / "consent"
    consent.write_text("allow", encoding="utf-8")
    await app.schedule(
        support.OWNER,
        request_id="check",
        when=now + timedelta(minutes=1),
        timezone="UTC",
        condition="Notify if still offline",
    )

    def recover(call: ModelCall) -> ModelStep:
        if recovery == "evaluation":
            status.write_text("online", encoding="utf-8")
        return ModelStep(
            output=[assistant_message('{"action":"notify","message":"Still offline"}')]
        )

    finish = Store.finish

    def reserve(store: Store, ticket: Ticket, state: str, delivery: Delivery | None = None) -> bool:
        result = finish(store, ticket, state, delivery)
        if state == "sending":
            if recovery == "revoked-after-reservation":
                consent.write_text("deny", encoding="utf-8")
            else:
                status.write_text("online", encoding="utf-8")
        return result

    monkeypatch.setattr(Store, "finish", reserve)
    now += timedelta(minutes=2)
    model = ScriptedModel([] if recovery == "early" else [ModelStep.respond(recover)])
    result = await support.scan(app, model, status, consent)
    assert result[0].state == expected
    output = capsys.readouterr().out
    assert not output
    model.assert_complete()


async def test_interactive_approval_and_separate_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    now = datetime(2027, 1, 1, tzinfo=timezone.utc)
    path = tmp_path / "demo.sqlite"
    status = tmp_path / "service"
    status.write_text("offline", encoding="utf-8")
    consent = tmp_path / "consent"
    consent.write_text("allow", encoding="utf-8")
    answers = iter(["Check later", "no", "Check later", "yes"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    assistant = Assistant(path, clock=lambda: now)
    summary = CaseSummary(
        attempted=("restart",), decisions=(), open_commitments=(), next_actions=()
    )
    proposal = function_call(
        "schedule_check",
        {
            "when": "2027-01-01T00:01:00Z",
            "timezone": "UTC",
            "condition": "Notify if still offline",
            "supersede_on_reply": False,
            "interval_seconds": None,
        },
        call_id="schedule",
    )
    model = ScriptedModel(
        [
            [proposal],
            [assistant_message("Requested")],
            [proposal],
            [assistant_message("Requested")],
            [assistant_message(summary.model_dump_json())],
            [assistant_message('{"action":"notify","message":"Offline at deadline"}')],
        ]
    )
    with pytest.raises(TurnRejected):
        await support.chat(assistant, model, "voice", "a", "Restarted")
    assert not await assistant.checks(support.OWNER)
    await support.chat(assistant, model, "voice", "a", "Restarted")
    restarted = Assistant(path, clock=lambda: now)
    early = await support.scan(restarted, model, status, consent)
    assert not early
    now += timedelta(minutes=2)
    result = await support.scan(restarted, model, status, consent)
    assert result[0].state == "delivered" and "offline" in str(model.calls[-1].input)
    repeat = await support.scan(restarted, model, status, consent)
    assert not repeat
    output = capsys.readouterr().out
    assert output.count("Offline at deadline") == 1
    model.assert_complete()
