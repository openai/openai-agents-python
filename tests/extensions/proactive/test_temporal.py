from __future__ import annotations

import asyncio
import shutil
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path

import pytest

pytest.importorskip("temporalio")

from temporalio import workflow
from temporalio.api.enums.v1 import EventType
from temporalio.api.failure.v1 import Failure
from temporalio.client import Client, WorkflowFailureError, WorkflowHandle
from temporalio.converter import DataConverter
from temporalio.exceptions import ApplicationError, CancelledError
from temporalio.testing import ActivityEnvironment, WorkflowEnvironment
from temporalio.worker import Worker

from agents.exceptions import BaseExceptionGroup
from agents.extensions.proactive.temporal import PollActivity, PollWorkflow, poll_workflow_runner


async def test_poll_calls_the_host_once_and_discards_its_records() -> None:
    calls = 0

    async def drain() -> object:
        nonlocal calls
        calls += 1
        return [{"message": "private record"}]

    poll: Callable[[], Awaitable[object]] = PollActivity(drain).poll
    result = await ActivityEnvironment().run(poll)
    assert result is None
    assert calls == 1


@pytest.mark.parametrize("grouped", [False, True])
async def test_poll_hides_exception_details_and_causes(grouped: bool) -> None:
    async def drain() -> None:
        if grouped:
            raise BaseExceptionGroup(
                "host-only group", [asyncio.CancelledError(), RuntimeError("host-only detail")]
            )
        raise ApplicationError("host-only message", "host-only details") from ValueError(
            "host-only cause"
        )

    with pytest.raises(ApplicationError) as error:
        await ActivityEnvironment().run(PollActivity(drain).poll)

    assert error.value.__context__ is None and error.value.__cause__ is None
    failure = Failure()
    await DataConverter.default.encode_failure(error.value, failure)
    assert not failure.application_failure_info.non_retryable
    assert not failure.HasField("cause")
    assert b"host-only" not in failure.SerializeToString()


@pytest.mark.parametrize(
    "control", [asyncio.CancelledError, GeneratorExit, SystemExit, KeyboardInterrupt]
)
async def test_poll_propagates_process_control_without_host_details(
    control: type[BaseException],
) -> None:
    async def drain() -> None:
        raise control("private message")

    with pytest.raises(control) as error:
        await PollActivity(drain).poll()
    assert error.value.__context__ is None and error.value.__cause__ is None
    failure = Failure()
    await DataConverter.default.encode_failure(error.value, failure)
    assert b"private message" not in failure.SerializeToString()


@pytest.mark.parametrize(
    ("interval", "limit"),
    [(0, None), (-1, 1), (True, 1), (1.5, 1), (1, 0), (1, -1), (1, True), (1, 1.5)],
)
async def test_poll_requires_positive_integers(interval: int, limit: int | None) -> None:
    with pytest.raises(ApplicationError) as error:
        await PollWorkflow().run(interval, limit)
    assert error.value.non_retryable


@pytest.fixture
async def temporal_client(tmp_path: Path) -> AsyncIterator[Client]:
    cli = shutil.which("temporal")
    if cli is None:
        pytest.skip("The local Temporal CLI is not installed")
    async with await WorkflowEnvironment.start_local(
        dev_server_existing_path=cli,
        dev_server_database_filename=str(tmp_path / "temporal.sqlite"),
        dev_server_log_level="error",
    ) as env:
        yield env.client


def _worker(client: Client, drain: Callable[[], Awaitable[object]]) -> Worker:
    return Worker(
        client,
        task_queue="test-poll",
        workflows=[PollWorkflow],
        activities=[PollActivity(drain).poll],
        workflow_runner=poll_workflow_runner(),
    )


async def _wait_for_event(
    handle: WorkflowHandle[PollWorkflow, None], expected: EventType.ValueType
) -> None:
    async for event in handle.fetch_history_events(wait_new_event=True):
        if event.event_type == expected:
            return
    pytest.fail(f"Workflow ended before {EventType.Name(expected)}")


@pytest.mark.review_optional
async def test_replacement_worker_handles_timer_that_fired_while_offline(
    temporal_client: Client,
) -> None:
    calls: list[str] = []

    async def first() -> object:
        calls.append("first")
        return [{"message": "host-only record"}]

    async def replacement() -> object:
        calls.append("replacement")
        return {"id": "host-only identifier"}

    async with _worker(temporal_client, first) as worker:
        handle = await temporal_client.start_workflow(
            PollWorkflow.run, args=[4, 2], id="recover", task_queue=worker.task_queue
        )
        await asyncio.wait_for(_wait_for_event(handle, EventType.EVENT_TYPE_TIMER_STARTED), 20)

    history = await handle.fetch_history()
    assert not any(e.HasField("timer_fired_event_attributes") for e in history.events)
    await asyncio.wait_for(_wait_for_event(handle, EventType.EVENT_TYPE_TIMER_FIRED), 20)
    assert calls == ["first"]

    async with _worker(temporal_client, replacement):
        await asyncio.wait_for(handle.result(), 20)

    assert calls == ["first", "replacement"]
    for event in (await handle.fetch_history()).events:
        assert b"host-only" not in event.SerializeToString()
        if event.HasField("activity_task_scheduled_event_attributes"):
            assert not event.activity_task_scheduled_event_attributes.input.payloads
        if event.HasField("activity_task_completed_event_attributes"):
            result = event.activity_task_completed_event_attributes.result.payloads
            assert await temporal_client.data_converter.decode(result) == [None]


@pytest.mark.review_optional
async def test_exhausted_retries_wait_then_resume_with_remaining_count(
    temporal_client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Force the server's rollover hint without accumulating thousands of events.
    monkeypatch.setattr(workflow.Info, "is_continue_as_new_suggested", lambda self: True)
    attempts = 0

    async def drain() -> None:
        nonlocal attempts
        attempts += 1
        if attempts <= 3:
            raise RuntimeError("private exception")

    async with _worker(temporal_client, drain) as worker:
        handle = await temporal_client.start_workflow(
            PollWorkflow.run, args=[1, 2], id="retry", task_queue=worker.task_queue
        )
        await asyncio.wait_for(handle.result(), 20)

    assert attempts == 4
    first = temporal_client.get_workflow_handle(handle.id, run_id=handle.first_execution_run_id)
    history = await first.fetch_history()
    assert any(e.HasField("activity_task_failed_event_attributes") for e in history.events)
    assert any(e.HasField("timer_fired_event_attributes") for e in history.events)
    assert history.events[-1].HasField("workflow_execution_continued_as_new_event_attributes")
    assert all(b"private exception" not in e.SerializeToString() for e in history.events)


@pytest.mark.review_optional
async def test_last_failed_poll_fails_the_workflow_without_host_details(
    temporal_client: Client,
) -> None:
    async def drain() -> None:
        raise RuntimeError("host-only error")

    async with _worker(temporal_client, drain) as worker:
        handle = await temporal_client.start_workflow(
            PollWorkflow.run, args=[1, 1], id="final-failure", task_queue=worker.task_queue
        )
        with pytest.raises(WorkflowFailureError):
            await asyncio.wait_for(handle.result(), 20)

    history = await handle.fetch_history()
    assert history.events[-1].HasField("workflow_execution_failed_event_attributes")
    assert all(b"host-only error" not in e.SerializeToString() for e in history.events)


@pytest.mark.review_optional
async def test_worker_rejects_invalid_inputs_before_scanning(temporal_client: Client) -> None:
    calls = 0

    async def drain() -> None:
        nonlocal calls
        calls += 1

    async with _worker(temporal_client, drain) as worker:
        for index, args in enumerate(((1.5, 1), (1, True), (2**63, 2))):
            handle = await temporal_client.start_workflow(
                PollWorkflow.run, args=args, id=f"invalid-{index}", task_queue=worker.task_queue
            )
            with pytest.raises(WorkflowFailureError) as error:
                await asyncio.wait_for(handle.result(), 20)
            assert isinstance(error.value.cause, ApplicationError)
            assert error.value.cause.non_retryable
    assert calls == 0


@pytest.mark.review_optional
async def test_default_polling_continues_until_cancelled(temporal_client: Client) -> None:
    calls = 0
    second_scan = asyncio.Event()
    cancelled = asyncio.Event()

    async def drain() -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            second_scan.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

    async with _worker(temporal_client, drain) as worker:
        handle = await temporal_client.start_workflow(
            PollWorkflow.run, 1, id="continuous", task_queue=worker.task_queue
        )
        await asyncio.wait_for(second_scan.wait(), 20)
        await handle.cancel()
        with pytest.raises(WorkflowFailureError) as error:
            await asyncio.wait_for(handle.result(), 20)
        assert isinstance(error.value.cause, CancelledError)
        assert cancelled.is_set()
        assert calls == 2
