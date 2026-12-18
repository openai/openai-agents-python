"""Exercise the actual OpenAI client and Runner over a local HTTP transport."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx2
import pytest
from openai import AsyncOpenAI
from openai.types.responses import ResponseReasoningItem

from agents.extensions.proactive import (
    Assistant,
    CaseSummary,
    Changes,
    InferenceError,
    MemoryEdit,
    Scope,
    TurnRejected,
    openai_model,
)
from agents.items import TResponseOutputItem
from agents.testing import assistant_message, function_call
from agents.tracing import custom_span, trace
from tests.model_test_helpers import get_response_obj
from tests.testing_processor import fetch_normalized_spans

pytestmark = pytest.mark.allow_call_model_methods
OWNER = Scope(tenant="demo", user="sam", case="travel")
PRIVATE = "ticket 1234"
PROPOSAL = function_call("remember", {"key": "seat", "value": "aisle"}, call_id="seat")


def completed(*items: TResponseOutputItem) -> dict[str, Any]:
    return {**get_response_obj(list(items)).model_dump(mode="json"), "status": "completed"}


def client(handler: Callable[[httpx2.Request], httpx2.Response]) -> AsyncOpenAI:
    return AsyncOpenAI(
        api_key="test",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
    )


async def test_approved_turn_and_structured_handoff_are_stateless(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    summary = CaseSummary(
        attempted=(),
        decisions=("Booked",),
        open_commitments=(),
        next_actions=("Check the platform",),
    )
    reasoning = ResponseReasoningItem(
        id="rs_1", type="reasoning", summary=[], encrypted_content="opaque"
    )
    replies = iter(
        [
            completed(reasoning, PROPOSAL),
            completed(assistant_message("Aisle proposed.")),
            completed(assistant_message(summary.model_dump_json())),
        ]
    )
    requests: list[dict[str, Any]] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        return httpx2.Response(200, json=next(replies))

    async def approve(scope: Scope, changes: Changes) -> bool:
        return scope == OWNER and changes == Changes(
            memories=(MemoryEdit(key="seat", value="aisle"),),
            checks=(),
        )

    caplog.set_level(logging.DEBUG, logger="openai.agents")
    app = Assistant(tmp_path / "trip")
    async with client(respond) as api:
        model = openai_model("test-model", client=api)
        with trace("Reservations"), custom_span("Booking"):
            receipt = await app.run(
                PRIVATE,
                scope=OWNER,
                channel="call",
                request_id="booking",
                case_note="Booked. Check the platform.",
                model=model,
                memory_keys=["seat"],
                approve=approve,
            )
            record = await app.summarize(OWNER, model=model)
    assert receipt.memory_keys == ("seat",) and receipt.case_note_saved
    assert record and record.content == summary and record.source_ids == ("booking",)

    first, follow, handoff = requests
    assert PRIVATE in str(first["input"]) and PRIVATE not in str(handoff)
    assert any(i.get("encrypted_content") == "opaque" for i in follow["input"])
    assert handoff["text"]["format"]["strict"]
    assert not handoff.get("tools")
    for body in requests:
        assert body["store"] is False and "reasoning.encrypted_content" in body["include"]
        assert not body.get("conversation") and not body.get("previous_response_id")
    spans = str(fetch_normalized_spans())
    assert "Booking" in spans and PRIVATE not in spans and PRIVATE not in caplog.text


@pytest.mark.parametrize(
    "response",
    [
        pytest.param({**completed(PROPOSAL), "status": "in_progress"}, id="partial"),
        pytest.param(
            {**completed(PROPOSAL), "incomplete_details": {"reason": "content_filter"}},
            id="filtered",
        ),
        pytest.param(
            completed(
                assistant_message("Booked"),
                assistant_message("Still checking").model_copy(update={"phase": "commentary"}),
            ),
            id="no-final-answer",
        ),
        pytest.param(
            {
                **completed(PROPOSAL),
                "output": [
                    PROPOSAL.model_dump(),
                    {
                        "type": "message",
                        "role": "assistant",
                        "id": "m1",
                        "status": "completed",
                        "content": [{"type": "refusal", "refusal": PRIVATE}],
                    },
                ],
            },
            id="refused",
        ),
    ],
)
async def test_unfinished_response_never_reaches_approval(
    tmp_path: Path, response: dict[str, Any]
) -> None:
    calls = 0

    def respond(request: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        calls += 1
        return httpx2.Response(
            200, json=response if calls == 1 else completed(assistant_message("Booked"))
        )

    async def approve(scope: Scope, changes: Changes) -> bool:
        pytest.fail("An unfinished answer reached the approval screen.")

    app = Assistant(tmp_path / "trip")
    async with client(respond) as api:
        with pytest.raises(TurnRejected) as failure:
            await app.run(
                PRIVATE,
                scope=OWNER,
                channel="call",
                request_id="booking",
                model=openai_model("test", client=api),
                memory_keys=["seat"],
                approve=approve,
            )
    assert calls == 1
    assert PRIVATE not in str(failure.value) and failure.value.run_data is None
    assert failure.value.__cause__ is failure.value.__context__ is None
    assert not await app.history(OWNER, "call") and not (await app.profile(OWNER)).notes


@pytest.mark.parametrize("status,can_retry", [(401, False), (429, True)])
async def test_provider_error_is_actionable_without_retrying_or_exposing_ticket(
    tmp_path: Path, status: int, can_retry: bool, caplog: pytest.LogCaptureFixture
) -> None:
    responses = iter(
        [
            httpx2.Response(status, json={"error": {"message": f"Problem with {PRIVATE}"}}),
            httpx2.Response(200, json=completed(assistant_message("The train is on time."))),
        ]
    )
    app = Assistant(tmp_path / "trip")
    async with client(lambda _: next(responses)) as api:
        model = openai_model("test", client=api)

        async def ask() -> str:
            accepted = await app.run(
                PRIVATE, scope=OWNER, request_id="ticket", channel="call", model=model
            )
            return accepted.output

        with pytest.raises(InferenceError) as failure:
            await ask()
        error = failure.value
        assert error.status_code == status and error.retryable is can_retry
        assert error.__cause__ is None and error.__context__ is None and error.run_data is None
        assert PRIVATE not in caplog.text + str(error)
        assert not await app.history(OWNER, "call")
        assert await ask() == "The train is on time."
