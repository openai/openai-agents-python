import logging
from unittest.mock import AsyncMock

import pytest

from agents.realtime.model_inputs import RealtimeModelSendInterrupt
from agents.realtime.openai_realtime import OpenAIRealtimeWebSocketModel


@pytest.mark.asyncio
@pytest.mark.parametrize("suppress_data", [True, False])
@pytest.mark.parametrize("branch", ["missing-position", "negative-position", "complete-playback"])
async def test_item_diagnostics_respect_data_logging_policy(
    monkeypatch, caplog, suppress_data, branch
):
    model = OpenAIRealtimeWebSocketModel()
    item_id = "synthetic-item\n\t\u2028" + "x" * 140 + "omitted-tail"
    model._audio_state_tracker.on_audio_delta(item_id, 0, b"\x00\x00")
    elapsed = {"missing-position": None, "negative-position": -1, "complete-playback": 1}[branch]
    monkeypatch.setattr(
        model,
        "_get_playback_state",
        lambda: {
            "current_item_id": item_id,
            "current_item_content_index": 0,
            "elapsed_ms": elapsed,
        },
    )
    monkeypatch.setattr(model, "_send_raw_message", AsyncMock())
    monkeypatch.setattr("agents.realtime.openai_realtime._debug.DONT_LOG_MODEL_DATA", suppress_data)

    with caplog.at_level(logging.DEBUG, logger="openai.agents"):
        if branch == "complete-playback":
            await model._handle_ws_event(
                {
                    "type": "input_audio_buffer.speech_started",
                    "event_id": "event_synthetic",
                    "audio_start_ms": 0,
                    "item_id": "user_synthetic",
                }
            )
        else:
            await model.send_event(RealtimeModelSendInterrupt(playback_only=True))

    messages = [
        r.getMessage()
        for r in caplog.records
        if "Skipping" in r.getMessage() or "Didn't" in r.getMessage()
    ]
    assert len(messages) == 1
    message = messages[0]
    assert "\n" not in message and "\t" not in message and "\u2028" not in message
    assert "omitted-tail" not in message
    if suppress_data:
        assert "synthetic-item" not in message
        assert "Item id:" not in message
    else:
        assert ascii(item_id[:128]) in message
