import sys
from unittest.mock import Mock

import pytest

from examples.basic import stream_ws


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "example",
    [
        "stream_ws",
        pytest.param(
            "healthcare_support",
            marks=pytest.mark.skipif(
                sys.platform == "win32", reason="The healthcare demo imports UnixLocalSandbox."
            ),
        ),
    ],
)
@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        pytest.param("", False, id="enter"),
        pytest.param("  ", False, id="whitespace"),
        pytest.param("yes", True, id="approve"),
        pytest.param("n", False, id="reject"),
        pytest.param(None, True, id="auto"),
    ],
)
async def test_example_approval_defaults(
    monkeypatch: pytest.MonkeyPatch, example: str, answer: str | None, expected: bool
) -> None:
    monkeypatch.setenv("EXAMPLES_INTERACTIVE_MODE", "auto" if answer is None else "manual")
    prompt = Mock(return_value=answer)
    monkeypatch.setattr("builtins.input", prompt)

    if example == "stream_ws":
        approved = stream_ws.ask_approval("Approve refund?")
    else:
        from examples.sandbox.healthcare_support import main

        approved = await main._approval_handler({"tool": "route_to_human_queue"})

    assert approved is expected
    if answer is None:
        prompt.assert_not_called()
