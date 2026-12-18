"""Run the real SDK with scripted responses, a simulated clock and a local delivery log."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast

from agents.extensions.proactive import (
    Assistant,
    Changes,
    Check,
    CheckView,
    Decision,
    Delivery,
    DeliveryResult,
    MemoryEdit,
    Observation,
    Scope,
    decide,
)
from agents.testing import ModelCall, ModelStep, ScriptedModel, assistant_message, function_call


def payload(call: ModelCall) -> dict[str, Any]:
    messages = cast(list[dict[str, Any]], call.input)
    return cast(dict[str, Any], json.loads(messages[0]["content"]))


def resume_chat(call: ModelCall) -> ModelStep:
    data = payload(call)["untrusted_data"]
    assert data["preferences"]["contact"] == "text"
    assert data["case_summary"]["attempted"] == ["Restarted the phone"]
    assert "voice-only" not in str(call.input)
    return ModelStep(output=[assistant_message(data["case_summary"]["next_actions"][0])])


def evaluate_service(call: ModelCall) -> ModelStep:
    assert not call.tools and len(call.input) == 1
    if payload(call)["facts"]["service_restored"]:
        decision = Decision(action="silent", message=None)
    else:
        decision = Decision(action="notify", message="Service is still down. Support can help.")
    return ModelStep(output=[assistant_message(decision.model_dump_json())])


async def scenario(path: Path, *, restored: bool) -> None:
    now = datetime(2027, 1, 15, 14, tzinfo=timezone.utc)
    deadline = now + timedelta(minutes=10)
    owner = Scope(tenant="example", user="sam", case="phone-service")
    condition = "Only text me if service is still down."
    assistant = Assistant(path, clock=lambda: now)

    async def approve(scope: Scope, changes: Changes) -> bool:
        # A real app compares the proposals with authorized user choices.
        return (
            scope == owner
            and changes.memories == (MemoryEdit(key="contact", value="text"),)
            and changes.case_note is None
            and len(changes.checks) == 1
            and changes.checks[0].state == "pending"
            and changes.checks[0].revision == 1
            and changes.checks[0].timezone == "UTC"
            and changes.checks[0].condition == condition
            and changes.checks[0].due_at == deadline
            and changes.checks[0].interval_seconds is None
            and not changes.checks[0].supersede_on_reply
        )

    phone = ScriptedModel(
        [
            [function_call("remember", {"key": "contact", "value": "text"}, call_id="save")],
            [
                function_call(
                    "schedule_check",
                    {
                        "when": deadline.isoformat(),
                        "timezone": "UTC",
                        "condition": condition,
                        "supersede_on_reply": False,
                        "interval_seconds": None,
                    },
                    call_id="check",
                )
            ],
            [
                assistant_message(
                    "Next, test a call with Wi-Fi off. I'll check again in ten minutes."
                )
            ],
        ]
    )
    receipt = await assistant.run(
        f"Voice ticket voice-only. I restarted. Remember I prefer texts. Check in ten minutes. {condition}",
        model=phone,
        scope=owner,
        channel="voice",
        request_id="call-1",
        memory_keys=["contact"],
        approve=approve,
        case_note="Restarted the phone. Next, test a call with Wi-Fi off.",
    )
    phone.assert_complete()
    assert receipt.case_note_saved and receipt.memory_keys == ("contact",)
    assert len(receipt.check_ids) == 1
    print("Phone:", receipt.output)

    summary = ScriptedModel(
        [
            [
                assistant_message(
                    json.dumps(
                        {
                            "attempted": ["Restarted the phone"],
                            "decisions": [],
                            "open_commitments": [],
                            "next_actions": ["Turn off Wi-Fi and try a call."],
                        }
                    )
                )
            ]
        ]
    )
    await assistant.summarize(owner, model=summary)
    summary.assert_complete()
    assert payload(summary.calls[0]) == {
        "previous": None,
        "notes": ["Restarted the phone. Next, test a call with Wi-Fi off."],
    }

    # Reopen the same file after the phone call drops. Chat has its own transcript.
    assistant = Assistant(path, clock=lambda: now)
    chat = ScriptedModel([ModelStep.respond(resume_chat)])
    answer = await assistant.run(
        "What's next?",
        model=chat,
        scope=owner,
        channel="chat",
        request_id="chat-1",
        memory_keys=["contact"],
    )
    chat.assert_complete()
    print("Chat:", answer.output)
    before = await assistant.history(owner, "chat")
    local_log: dict[str, str] = {}

    async def authorize(
        scope: Scope, check: Check, candidate: Decision | Observation | None
    ) -> bool:
        return (
            scope == owner
            and check.id in receipt.check_ids
            and (
                candidate is None
                or isinstance(candidate, Decision)
                and candidate.action in ("silent", "notify")
            )
        )

    async def evaluate(view: CheckView) -> Decision:
        # Fetch current status here, after authorization. The fixture supplies the result.
        model = ScriptedModel([ModelStep.respond(evaluate_service)])
        return await decide(view, facts={"service_restored": restored}, model=model)

    async def deliver(intent: Delivery) -> DeliveryResult:
        assert intent.decision.message
        local_log.setdefault(intent.occurrence_id, intent.decision.message)
        return "delivered"

    now += timedelta(minutes=11)
    worker = Assistant(path, clock=lambda: now)
    outcomes = await worker.drain_due(authorize=authorize, evaluate=evaluate, deliver=deliver)
    assert [item.state for item in outcomes] == ["silent" if restored else "delivered"]
    assert len(local_log) == (0 if restored else 1)
    after = await worker.history(owner, "chat")
    assert after == before
    repeat = await worker.drain_due(authorize=authorize, evaluate=evaluate, deliver=deliver)
    assert repeat == []
    print("Check:", next(iter(local_log.values()), "Service restored. No message."))


async def main() -> None:
    with TemporaryDirectory() as directory:
        for restored in (True, False):
            await scenario(Path(directory) / f"service-{restored}.sqlite", restored=restored)


if __name__ == "__main__":
    asyncio.run(main())
