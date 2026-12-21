"""Focused offline checks for the delivery example. See README.md for the wheel setup."""

import json
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from split_secret_redactor import redact
from turn_instructions import turn_instructions

from agents.plugins import ModelRequest


def test_standalone_delivery() -> None:
    # The standalone app owns its process-wide tracing provider.
    run = subprocess.run(
        [sys.executable, str(Path(__file__).parent)], check=True, capture_output=True, text=True
    )
    proof = json.loads(run.stdout)
    assert [body["instructions"] for body in proof["request_bodies"]] == [
        "Read the gauge. Use metric units.",
        "Help with the gauge. Use metric units.",
    ]
    assert [change["turn"] for change in proof["changes"]] == [1]
    assert proof["conflict"]["sends"] == 0
    assert proof["client_chunks"] == ["Reading 21 C. [REDACTED]."]
    assert (
        proof["session_assistant_text"] == proof["app_final_output"] == "Reading 21 C. [REDACTED]."
    )
    assert proof["trace"]["contains_literal"] is False
    assert set(proof["refusal"].values()) == {"I cannot share [REDACTED]. Try support."}
    assert "DEMO-SECRET" not in run.stdout
    assert proof["trace"]["model_payloads"] == []


async def chunks(*parts: str) -> AsyncIterator[str]:
    for part in parts:
        yield part


async def test_unspecified_turn_leaves_instructions_alone() -> None:
    plugin = turn_instructions({2: "Wrap up."})
    assert plugin.before_model is not None
    request = ModelRequest(turn=1, instructions="Original", context=None, agent_name="Demo")
    assert await plugin.before_model(request) is None


@pytest.mark.parametrize("split", range(len("DEMO-SECRET") + 1))
async def test_every_split_and_adjacent_matches(split: int) -> None:
    token = "DEMO-SECRET"
    source = chunks("a" + token[:split], "", token[split:] + token + "b")
    assert "".join([part async for part in redact(source)]) == "a[REDACTED][REDACTED]b"


async def test_release_safe_text_before_reading_ahead() -> None:
    consumed = []

    async def source() -> AsyncIterator[str]:
        for chunk in ("hello DEM", "XDEMO-", "SE", "CRET!"):
            consumed.append(chunk)
            yield chunk

    output = redact(source())
    assert await anext(output) == "hello "
    assert consumed == ["hello DEM"]
    assert await anext(output) == "DEMX"
    assert consumed == ["hello DEM", "XDEMO-"]
    assert [part async for part in output] == ["[REDACTED]!"]


async def test_flush_incomplete_match_only_on_clean_end() -> None:
    assert [part async for part in redact(chunks("ok DEMO-", "SEC"))] == ["ok ", "DEMO-SEC"]

    async def failed() -> AsyncIterator[str]:
        yield "ok DEMO-"
        yield "SEC"
        raise RuntimeError("synthetic interruption")

    delivered = []
    with pytest.raises(RuntimeError, match="synthetic interruption"):
        async for part in redact(failed()):
            delivered.append(part)
    assert delivered == ["ok "]
