"""Crash a real child process at three distinct boundaries of the local contract."""

from __future__ import annotations

import asyncio
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import NoReturn

import pytest

from agents.extensions.proactive import (
    Assistant,
    Busy,
    Changes,
    Check,
    CheckView,
    Decision,
    Delivery,
    DeliveryResult,
    Observation,
    Outcome,
    Receipt,
    Scope,
)
from agents.testing import ScriptedModel, assistant_message, function_call

OWNER = Scope(tenant="demo", user="pat", case="crash")
START = datetime(2027, 1, 1, tzinfo=timezone.utc)
DUE = START + timedelta(minutes=1)


async def authorize(scope: Scope, job: Check, decision: Decision | Observation | None) -> bool:
    return scope == OWNER


async def evaluate(view: CheckView) -> Decision:
    return Decision(action="notify", message="Status changed")


async def child(root: Path, stage: str) -> None:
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
            "prefer email",
            model=model,
            scope=OWNER,
            channel="chat",
            request_id="update",
            memory_keys=["contact"],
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
        env={**os.environ, "OPENAI_AGENTS_DISABLE_TRACING": "1"},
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
    model = ScriptedModel([[assistant_message("Retry succeeded")]])

    async def retry() -> Receipt:
        return await assistant.run(
            "prefer email",
            model=model,
            scope=OWNER,
            channel="chat",
            request_id="update",
            memory_keys=["contact"],
        )

    with pytest.raises(Busy):
        await retry()
    assert not model.calls
    now += timedelta(seconds=31)
    assert (await retry()).sequence == 1
    assert await assistant.history(OWNER, "chat") == [
        {"role": "user", "content": "prefer email"},
        {"role": "assistant", "content": "Retry succeeded"},
    ]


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

    assert not await drain()
    assert not await worker.unresolved(OWNER)
    assert not await worker.unresolved_scopes()
    now += timedelta(seconds=31)
    recovery = await drain()
    if stage == "evaluation":
        assert recovery == [Outcome(check.occurrence_id, "delivered")]
        assert sent == [check.occurrence_id]
    else:
        assert not recovery
        (owner,) = await worker.unresolved_scopes()
        assert owner == OWNER
        (held,) = await worker.unresolved(owner)
        assert held.occurrence_id == check.occurrence_id == (tmp_path / "destination").read_text()
        await worker.reconcile(OWNER, held, delivered=True)
        assert not sent
    assert not await drain()
    assert not await worker.unresolved(OWNER)
    assert not await worker.unresolved_scopes()
    assert (await original.checks(OWNER))[0].state == "delivered"


async def test_interrupted_send_detects_a_profile_rollback_across_cases(tmp_path: Path) -> None:
    path = tmp_path / "state"
    now = START
    app = Assistant(path, clock=lambda: now)
    chat = OWNER.model_copy(update={"case": "chat"})
    model = ScriptedModel([[assistant_message("Email")]])

    async def ask(request_id: str) -> None:
        await app.run(
            "How should I contact you?",
            model=model,
            scope=chat,
            channel="chat",
            request_id=request_id,
            memory_keys=["contact"],
        )

    await app.set_memory(chat, "contact", "email", source_id="save", expected_revision=0)
    await ask("old")
    with closing(sqlite3.connect(path)) as db:
        before = db.execute("SELECT profile, generation FROM people").fetchone()
    await app.set_memory(chat, "contact", None, source_id="forget", expected_revision=1)
    await app.schedule(
        OWNER, request_id="check", when=DUE, timezone="UTC", condition="Status changed"
    )
    await crash(tmp_path, "delivery", 73)
    now = DUE + timedelta(seconds=31)
    (held,) = await app.unresolved(OWNER)

    # Only the reservation records a newer profile. No turn followed the deletion.
    with closing(sqlite3.connect(path)) as db, db:
        current = db.execute("SELECT profile, generation FROM people").fetchone()
        db.execute("UPDATE people SET profile=?, generation=?", before)
    app = Assistant(path, clock=lambda: now)
    with pytest.raises(sqlite3.DatabaseError):
        await app.unresolved(OWNER)
    for delivered in (False, True):
        with pytest.raises(sqlite3.DatabaseError):
            await app.reconcile(OWNER, held, delivered=delivered)
    for request_id in ("old", "new"):
        with pytest.raises(sqlite3.DatabaseError):
            await ask(request_id)
    assert len(model.calls) == 1

    # A later edit can legitimately make the held attempt older than the profile.
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE people SET profile=?, generation=?", current)
    await app.set_memory(chat, "contact", "sms", source_id="update", expected_revision=2)
    assert await app.unresolved(OWNER) == [held]
    await app.reconcile(OWNER, held, delivered=True)
    assert (await app.checks(OWNER))[0].state == "delivered"


if __name__ == "__main__":
    asyncio.run(child(Path(sys.argv[1]), sys.argv[2]))
