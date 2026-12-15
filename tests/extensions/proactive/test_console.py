"""Exercise the opt-in application's actual callbacks without a hosted model."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agents.extensions.proactive import Assistant, CaseSummary, TurnRejected
from agents.testing import ScriptedModel, assistant_message, function_call
from examples.proactive import support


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
    assert capsys.readouterr().out.count("Offline at deadline") == 1
    model.assert_complete()
