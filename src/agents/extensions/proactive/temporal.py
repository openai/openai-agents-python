"""Wake the host's due-check scan with a durable Temporal timer.

Register workflows=[PollWorkflow], activities=[PollActivity(drain).poll] and
workflow_runner=poll_workflow_runner() on the same Worker. The host owns all
check data, leases and delivery decisions. It must tolerate repeated scans.
"""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from ...exceptions import _copy_data_redacted_process_control_error

try:
    from temporalio import activity, workflow
    from temporalio.common import RetryPolicy
    from temporalio.exceptions import (
        ActivityError,
        ApplicationError,
        CancelledError,
        is_cancelled_exception,
    )
    from temporalio.worker.workflow_sandbox import SandboxedWorkflowRunner, SandboxRestrictions
except ModuleNotFoundError as exc:
    if exc.name != "temporalio":
        raise
    raise ImportError("Install openai-agents[temporal] to run the polling workflow.") from exc


# Temporal's JSON decoder coerces floats and booleans to int. Keep their original
# types until run() validates them, while requiring int at typed call sites.
if TYPE_CHECKING:
    _Integer = int
else:
    _Integer = Any


# Temporal caps server timers at 100 years. Reject longer intervals before the first scan.
_MAX_INTERVAL_SECONDS = 100 * 365 * 24 * 60 * 60


def poll_workflow_runner() -> SandboxedWorkflowRunner:
    """Keep the workflow sandboxed while the parent SDK imports its HTTP clients."""
    return SandboxedWorkflowRunner(
        restrictions=SandboxRestrictions.default.with_passthrough_modules("openai", "httpx2")
    )


async def _heartbeat() -> None:
    while True:
        await asyncio.sleep(1)
        activity.heartbeat()


class PollActivity:
    """Bind the host callback on the worker so no records cross the activity boundary."""

    def __init__(self, drain: Callable[[], Awaitable[object]]) -> None:
        self._drain = drain

    @activity.defn(name="agents.extensions.proactive.poll")
    async def poll(self) -> None:
        heartbeat = asyncio.create_task(_heartbeat())
        try:
            try:
                await self._drain()
            finally:
                heartbeat.cancel()
                await asyncio.gather(heartbeat, return_exceptions=True)
            return
        except CancelledError:
            error: BaseException = asyncio.CancelledError()
        except BaseException as cause:
            control = _copy_data_redacted_process_control_error(cause)
            error = control if control is not None else ApplicationError("Host scan failed")
        # Temporal serializes exception chains. Raise outside the handler to drop host context.
        raise error


@workflow.defn
class PollWorkflow:
    """Scan immediately, then wait a full interval between scans, even across runs."""

    @workflow.run
    async def run(self, interval_seconds: _Integer, max_polls: _Integer | None = None) -> None:
        """Count each scheduled scan once. If the final scan exhausts its retries, fail the run."""
        if type(interval_seconds) is not int or not 1 <= interval_seconds <= _MAX_INTERVAL_SECONDS:
            raise ApplicationError(
                f"interval_seconds must be an integer between 1 and {_MAX_INTERVAL_SECONDS}",
                non_retryable=True,
            )
        if max_polls is not None and (type(max_polls) is not int or max_polls <= 0):
            raise ApplicationError("max_polls must be a positive integer", non_retryable=True)

        while True:
            try:
                await workflow.execute_activity_method(
                    PollActivity.poll,
                    start_to_close_timeout=timedelta(minutes=1),
                    schedule_to_close_timeout=timedelta(minutes=4),
                    heartbeat_timeout=timedelta(seconds=5),
                    cancellation_type=workflow.ActivityCancellationType.WAIT_CANCELLATION_COMPLETED,
                    retry_policy=RetryPolicy(maximum_attempts=3),
                )
            except ActivityError as error:
                if is_cancelled_exception(error) or max_polls == 1:
                    raise
                workflow.logger.warning("Host scan failed. Polling resumes after the interval.")

            if max_polls is not None:
                max_polls -= 1
                if max_polls == 0:
                    return
            await workflow.sleep(interval_seconds)
            info = workflow.info()
            if info.is_continue_as_new_suggested() or info.get_current_history_length() >= 5_000:
                workflow.continue_as_new(args=[interval_seconds, max_polls])
