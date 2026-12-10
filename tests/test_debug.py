import logging
import os
from unittest.mock import patch

import pytest

from agents import _debug
from agents._debug import _load_dont_log_model_data, _load_dont_log_tool_data
from agents.logger import log_model_action_error, log_tool_action_error


@pytest.mark.parametrize("value", ["", "yes", " 0 ", "false "])
def test_unknown_settings_keep_diagnostics_redacted(
    value: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("OPENAI_AGENTS_DONT_LOG_MODEL_DATA", value)
    monkeypatch.setenv("OPENAI_AGENTS_DONT_LOG_TOOL_DATA", value)
    monkeypatch.setattr(_debug, "DONT_LOG_MODEL_DATA", _load_dont_log_model_data())
    monkeypatch.setattr(_debug, "DONT_LOG_TOOL_DATA", _load_dont_log_tool_data())

    logger = logging.getLogger(__name__)
    log_model_action_error(logger, "Model failed", ValueError("model detail"))
    log_tool_action_error(logger, "Tool failed", ValueError("tool detail"))

    assert caplog.messages == ["Model failed", "Tool failed"]
    assert all(record.exc_info is None for record in caplog.records)


@patch.dict(os.environ, {})
def test_dont_log_model_data():
    assert _load_dont_log_model_data() is True


@patch.dict(os.environ, {"OPENAI_AGENTS_DONT_LOG_MODEL_DATA": "0"})
def test_dont_log_model_data_0():
    assert _load_dont_log_model_data() is False


@patch.dict(os.environ, {"OPENAI_AGENTS_DONT_LOG_MODEL_DATA": "1"})
def test_dont_log_model_data_1():
    assert _load_dont_log_model_data() is True


@patch.dict(os.environ, {"OPENAI_AGENTS_DONT_LOG_MODEL_DATA": "true"})
def test_dont_log_model_data_true():
    assert _load_dont_log_model_data() is True


@patch.dict(os.environ, {"OPENAI_AGENTS_DONT_LOG_MODEL_DATA": "false"})
def test_dont_log_model_data_false():
    assert _load_dont_log_model_data() is False


@patch.dict(os.environ, {})
def test_dont_log_tool_data():
    assert _load_dont_log_tool_data() is True


@patch.dict(os.environ, {"OPENAI_AGENTS_DONT_LOG_TOOL_DATA": "0"})
def test_dont_log_tool_data_0():
    assert _load_dont_log_tool_data() is False


@patch.dict(os.environ, {"OPENAI_AGENTS_DONT_LOG_TOOL_DATA": "1"})
def test_dont_log_tool_data_1():
    assert _load_dont_log_tool_data() is True


@patch.dict(os.environ, {"OPENAI_AGENTS_DONT_LOG_TOOL_DATA": "true"})
def test_dont_log_tool_data_true():
    assert _load_dont_log_tool_data() is True


@patch.dict(os.environ, {"OPENAI_AGENTS_DONT_LOG_TOOL_DATA": "false"})
def test_dont_log_tool_data_false():
    assert _load_dont_log_tool_data() is False
