"""Exercise the troubleshooting example against local responses and tools."""

import asyncio
import json
import runpy
from collections.abc import AsyncGenerator
from pathlib import Path

import pytest

from openai_agents.codex import Agent, RunEvent, RunWarning, TextDelta, function_tool
from openai_agents.codex.stream import TurnStream
from openai_agents.codex.testing import MockModel

EXAMPLE = Path(__file__).resolve().parents[3] / "examples" / "codex" / "diagnose_turn.py"


def test_example_checks_read_only_tool_and_structured_answer(
    mock_model: MockModel, capsys: pytest.CaptureFixture[str]
) -> None:
    example = runpy.run_path(str(EXAMPLE))
    mock_model.call("read_status", {})
    mock_model.reply('{"status":"ready"}')
    asyncio.run(example["run"]("fixture", chatgpt=False, timeout=10, heartbeat=1))
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert records[0]["status"] == "started"
    assert records[-1]["status"] == "completed"
    assert len(mock_model.requests) == 2
    assert all('"status":"ready"' not in json.dumps(record) for record in records)


def test_deadline_reports_wait_and_cleans_up_tool_without_retry(
    mock_model: MockModel, capsys: pytest.CaptureFixture[str]
) -> None:
    example = runpy.run_path(str(EXAMPLE))
    mock_model.call("read_private_record", {})

    async def exercise() -> None:
        started, cleaned = asyncio.Event(), asyncio.Event()

        @function_tool
        async def read_private_record() -> str:
            started.set()
            try:
                await asyncio.Future[None]()
            finally:
                cleaned.set()
            return "private-tool-output"

        agent = Agent(
            model="fixture", tools=[read_private_record], tool_mode="direct", subagents=False
        )
        async with agent.session(environment=None) as session:
            with pytest.raises(asyncio.TimeoutError):
                await example["diagnose"](
                    session.stream("private-input"), timeout=1, heartbeat=0.05
                )
            assert started.is_set()
            assert cleaned.is_set()
            assert session.snapshot() is not None

    asyncio.run(asyncio.wait_for(exercise(), timeout=15))
    output = capsys.readouterr().out
    records = [json.loads(line) for line in output.splitlines()]
    assert any(record["status"] == "waiting" for record in records)
    assert records[-1]["status"] == "timed_out"
    assert records[-1]["deadline_exceeded"] is True
    assert len(mock_model.requests) == 1
    assert "private-input" not in output
    assert "read_private_record" not in output
    assert "private-tool-output" not in output


@pytest.mark.parametrize("ending", ["failure", "timeout_error", "cancel"])
def test_diagnostics_omit_payloads_and_preserve_failure_or_cancellation(
    capsys: pytest.CaptureFixture[str], ending: str
) -> None:
    example = runpy.run_path(str(EXAMPLE))
    failure = (
        asyncio.TimeoutError("private-exception-message")
        if ending == "timeout_error"
        else ValueError("private-exception-message")
    )

    async def exercise() -> None:
        cleaned = False
        yielded = asyncio.Event()

        async def events() -> AsyncGenerator[RunEvent, None]:
            nonlocal cleaned
            try:
                yield RunWarning(message="private-warning")
                yield TextDelta(item_id="private-id", delta="private-answer")
                yielded.set()
                if ending != "cancel":
                    raise failure
                await asyncio.Future[None]()
            finally:
                cleaned = True

        task = asyncio.create_task(
            example["diagnose"](TurnStream(events()), timeout=10, heartbeat=1)
        )
        await yielded.wait()
        if ending == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(type(failure)) as caught:
                await task
            assert caught.value is failure
        assert cleaned
        # The heartbeat task must also be gone after the turn ends.
        assert not [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]

    asyncio.run(asyncio.wait_for(exercise(), timeout=15))
    output = capsys.readouterr().out
    assert "private-" not in output
    assert json.loads(output.splitlines()[-1])["status"] == (
        "cancelled" if ending == "cancel" else "failed"
    )
