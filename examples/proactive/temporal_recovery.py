"""Stop and reopen a local Temporal server and its worker while a check is pending."""

from __future__ import annotations

import asyncio
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from temporalio.client import Client, WorkflowHandle
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from agents.extensions.proactive import (
    Assistant,
    Check,
    CheckView,
    Decision,
    Delivery,
    DeliveryResult,
    Outcome,
    Scope,
    decide,
)
from agents.extensions.proactive.temporal import PollActivity, PollWorkflow, poll_workflow_runner
from agents.testing import ScriptedModel, assistant_message
from agents.tracing import set_trace_provider
from agents.tracing.provider import DefaultTraceProvider


async def wait_for_timer(handle: WorkflowHandle[PollWorkflow, None]) -> None:
    async for event in handle.fetch_history_events(wait_new_event=True):
        if event.HasField("timer_started_event_attributes"):
            return
    raise RuntimeError("The workflow finished without a timer")


async def recover(root: Path, cli: str) -> None:
    path = root / "assistant.sqlite"
    now = datetime(2027, 1, 1, tzinfo=timezone.utc)
    owner = Scope(tenant="example", user="private-user", case="private-case")
    job = await Assistant(path, clock=lambda: now).schedule(
        owner,
        request_id="test",
        when=now + timedelta(minutes=10),
        timezone="UTC",
        condition="Let me know if service is still down.",
    )
    log: list[str] = []
    scans: list[list[Outcome]] = []

    async def authorize(scope: Scope, check: Check, decision: Decision | None) -> bool:
        return scope == owner and check == job and (decision is None or decision.action == "notify")

    async def evaluate(view: CheckView) -> Decision:
        model = ScriptedModel(
            [[assistant_message('{"action":"notify","message":"Still offline"}')]]
        )
        return await decide(view, facts={"online": False}, model=model)

    async def deliver(intent: Delivery) -> DeliveryResult:
        log.append(intent.occurrence_id)
        return "delivered"

    async def scan() -> None:
        # On a replacement worker, open the same durable file on the same host.
        assistant = Assistant(path, clock=lambda: now)
        scans.append(
            await assistant.drain_due(
                authorize=authorize,
                evaluate=evaluate,
                deliver=deliver,
            )
        )

    async def server() -> WorkflowEnvironment:
        return await WorkflowEnvironment.start_local(
            dev_server_existing_path=cli,
            dev_server_database_filename=str(root / "temporal.sqlite"),
            dev_server_log_level="error",
        )

    def worker(client: Client) -> Worker:
        return Worker(
            client,
            task_queue="local-checks",
            workflows=[PollWorkflow],
            activities=[PollActivity(scan).poll],
            workflow_runner=poll_workflow_runner(),
        )

    async with await server() as env, worker(env.client):
        handle = await env.client.start_workflow(
            PollWorkflow.run,
            args=[4, 2],
            id="local-demo",
            task_queue="local-checks",
        )
        await asyncio.wait_for(wait_for_timer(handle), timeout=25)
        run_id = handle.first_execution_run_id
        assert run_id and scans == [[]]
    print("Stopped the local Temporal worker and server after the first scan.")
    now += timedelta(minutes=11)

    async with await server() as env:
        # Recover the original run. Starting a new workflow would hide a lost timer.
        resumed = env.client.get_workflow_handle("local-demo", run_id=run_id)
        async with worker(env.client):
            await asyncio.wait_for(resumed.result(), timeout=30)
        history = await resumed.fetch_history()
        assert any(e.HasField("timer_fired_event_attributes") for e in history.events)
        for event in history.events:
            wire = event.SerializeToString()
            assert b"private-user" not in wire and job.id.encode() not in wire
            assert b"Still offline" not in wire
    assert scans == [[], [Outcome(job.occurrence_id, "delivered")]]
    assert log == [job.occurrence_id]
    await scan()
    assert scans[-1] == [] and len(log) == 1
    print("The original workflow recovered the overdue check. The local log has one entry.")


async def main() -> None:
    cli = shutil.which("temporal")
    if not cli:
        raise RuntimeError("Install the Temporal CLI and put it on PATH")
    provider = DefaultTraceProvider()
    provider.set_disabled(True)
    set_trace_provider(provider)
    with TemporaryDirectory() as root:
        await asyncio.wait_for(recover(Path(root), cli), timeout=90)


if __name__ == "__main__":
    asyncio.run(main())
