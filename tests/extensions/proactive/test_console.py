"""Exercise the opt-in application's actual callbacks without a hosted model."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agents.extensions.proactive import Assistant, CaseSummary, Delivery, TurnRejected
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
    assert "Chat: Sam booked the 08:40 train. You prefer a window seat." in output
    assert f"Check: {state}\nInbox: {message}" in output
    assert "Remember seat" not in str(model.calls[-1].input)
    checks = await Assistant(path).checks(train.OWNER)
    assert [c.state for c in checks] == [state]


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


@pytest.mark.parametrize(
    "recovery, expected",
    [("early", "silent"), ("evaluation", "denied"), ("reservation", "suppressed")],
)
async def test_console_stays_quiet_if_service_recovers(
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
            status.write_text("online", encoding="utf-8")
        return result

    monkeypatch.setattr(Store, "finish", reserve)
    now += timedelta(minutes=2)
    model = ScriptedModel([] if recovery == "early" else [ModelStep.respond(recover)])
    result = await support.scan(app, model, status)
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
    early = await support.scan(restarted, model, status)
    assert not early
    now += timedelta(minutes=2)
    result = await support.scan(restarted, model, status)
    assert result[0].state == "delivered" and "offline" in str(model.calls[-1].input)
    repeat = await support.scan(restarted, model, status)
    assert not repeat
    output = capsys.readouterr().out
    assert output.count("Offline at deadline") == 1
    model.assert_complete()
