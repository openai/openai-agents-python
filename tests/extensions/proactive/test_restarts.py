"""Crash a real child process at three distinct boundaries of the local contract."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import NoReturn

import pytest

from agents import Agent
from agents.extensions.proactive import (
    Assistant,
    Busy,
    Changes,
    Check,
    CheckView,
    Decision,
    Delivery,
    DeliveryResult,
    Outcome,
    Scope,
)
from agents.testing import ScriptedModel, assistant_message, function_call
from agents.tracing import set_trace_provider
from agents.tracing.provider import DefaultTraceProvider

OWNER = Scope(tenant="demo", user="pat", case="crash")
START = datetime(2027, 1, 1, tzinfo=timezone.utc)
DUE = START + timedelta(minutes=1)


async def authorize(scope: Scope, job: Check, decision: Decision | None) -> bool:
    return scope == OWNER


async def evaluate(view: CheckView) -> Decision:
    return Decision(action="notify", message="Status changed")


async def child(root: Path, stage: str) -> None:
    provider = DefaultTraceProvider()
    provider.set_disabled(True)
    set_trace_provider(provider)
    assistant = Assistant(root / "state", clock=lambda: DUE, lease_seconds=30)

    async def stop_before_commit(scope: Scope, changes: Changes) -> NoReturn:
        assert changes.memories[0].value == "email"
        os._exit(71)

    async def stop_in_evaluation(view: CheckView) -> NoReturn:
        os._exit(72)

    async def lose_receipt(delivery: Delivery) -> NoReturn:
        (root / "destination").write_text(delivery.occurrence_id)
        os._exit(73)

    if stage == "proposal":
        model = ScriptedModel(
            [
                [function_call("remember", {"key": "contact", "value": "email"}, call_id="save")],
                [assistant_message("Okay")],
            ]
        )
        await assistant.run(
            Agent(name="Support", model=model),
            "prefer email",
            scope=OWNER,
            channel="chat",
            request_id="update",
            approve=stop_before_commit,
        )
    else:
        await assistant.drain_due(
            authorize=authorize,
            evaluate=stop_in_evaluation if stage == "evaluation" else evaluate,
            deliver=lose_receipt,
        )
    raise AssertionError("Child did not reach the expected boundary")


async def crash(root: Path, stage: str, code: int) -> None:
    result = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-B", __file__, str(root), stage],
        capture_output=True,
        text=True,
        timeout=45,
        check=False,
    )
    assert result.returncode == code, result.stderr


async def test_exit_during_approval_does_not_commit_a_partial_turn(tmp_path: Path) -> None:
    await crash(tmp_path, "proposal", 71)
    now = DUE
    assistant = Assistant(tmp_path / "state", clock=lambda: now)
    assert not await assistant.history(OWNER, "chat")
    assert not (await assistant.profile(OWNER)).notes
    agent = Agent(name="Support", model=ScriptedModel([[assistant_message("Retry succeeded")]]))
    with pytest.raises(Busy):
        await assistant.run(agent, "prefer email", scope=OWNER, channel="chat", request_id="update")
    now += timedelta(seconds=31)
    receipt = await assistant.run(
        agent, "prefer email", scope=OWNER, channel="chat", request_id="update"
    )
    assert receipt.sequence == 1 and receipt.output == "Retry succeeded"


@pytest.mark.parametrize("stage,code", [("evaluation", 72), ("delivery", 73)])
async def test_process_exit_before_or_after_external_effect(
    tmp_path: Path, stage: str, code: int
) -> None:
    now = START
    original = Assistant(tmp_path / "state", clock=lambda: now)
    check = await original.schedule(
        OWNER,
        request_id="schedule",
        when=DUE,
        timezone="UTC",
        condition="Status changed",
    )
    await crash(tmp_path, stage, code)
    now = DUE
    worker = Assistant(tmp_path / "state", clock=lambda: now)
    sent: list[str] = []

    async def deliver(intent: Delivery) -> DeliveryResult:
        sent.append(intent.occurrence_id)
        return "delivered"

    async def drain() -> list[Outcome]:
        return await worker.drain_due(authorize=authorize, evaluate=evaluate, deliver=deliver)

    early = await drain()
    assert not early and not await worker.unresolved(OWNER)
    now += timedelta(seconds=31)
    recovery = await drain()
    if stage == "evaluation":
        assert recovery == [Outcome(check.occurrence_id, "delivered")]
        assert sent == [check.occurrence_id]
    else:
        assert not recovery
        (held,) = await worker.unresolved(OWNER)
        assert held.occurrence_id == (tmp_path / "destination").read_text()
        await worker.reconcile(OWNER, held, delivered=True)
        assert not sent
    repeat = await drain()
    assert not repeat and not await worker.unresolved(OWNER)
    assert (await original.checks(OWNER))[0].state == "delivered"


if __name__ == "__main__":
    asyncio.run(child(Path(sys.argv[1]), sys.argv[2]))
